"""Trial runner: plan estimation, per-trial dispatch (in-process / subprocess), run-root artifacts.

The parent owns the WHOLE-RUN surfaces: ``summary.csv`` (the overall summary,
one flat row per trial), ``sandboxes.csv`` (every sandbox of the run),
``report.txt`` (human summary). Each batch directory carries its own
``summary.json`` + ``sandboxes.csv`` + ``ops.jsonl`` (+ ``driver.log`` for
process-isolated trials) -- written by :func:`write_trial_artifacts`.
"""
from __future__ import annotations

import csv
import json
import logging
import os
import sys
import time
from collections import defaultdict
from dataclasses import replace
from pathlib import Path

from bench_core.faststart.artifacts import (
    write_report,
    write_sandboxes_csv,
    write_stats_csv,
    write_summary_csv,
    write_trial_artifacts,
)
from bench_core.faststart.config import op_body, workload_for
from bench_core.faststart.model import Isolation, OPERATIONS, Trial
from bench_core.faststart.preflight import _build_provider, _capability_matrix, _provider_class
from bench_core.faststart.process import run_child
from bench_core.faststart.verbs import ProviderVerbs
from bench_core.utils import _atomic_write_text
from env_provider import ScopedCleanupCapable

logger = logging.getLogger(__name__)

# Crude per-operation wall estimate for --estimate (documented as a bound, not a promise).
_ESTIMATED_SEC_PER_OP = 0.5


def _estimate(suite, plan: list[Trial]) -> dict:
    """Rough plan size / live peak / request total (trials run serially, so peak = max).

    Operations that keep their products (recycle off -- multi_image by default,
    any op overridden) accumulate one live sandbox per REQUEST, not per worker:
    the peak must count all of them or the --max-live guard undercounts.
    Warm-up requests are real requests too (counted) and their throwaway
    sources/products add a transient peak before the measured phase.
    """
    live = 0
    warmup_requests = 0
    for trial in plan:
        op = OPERATIONS[trial.operation]
        body = op_body(suite, trial)
        recycle = body.get("recycle")
        keeps_products = not (recycle if recycle is not None else op.default_recycle)
        products = trial.requests if keeps_products else min(trial.requests, trial.concurrency)
        peak = trial.slots + products if trial.slots else products
        if trial.warmup.enabled and trial.warmup.requests > 0:
            warmup_requests += int(trial.warmup.requests)
            if op.source.value != "none":
                warm_slots = (
                    int(trial.warmup.requests)
                    if op.source_uses == 1
                    else max(1, min(int(trial.warmup.requests), int(trial.warmup.concurrency)))
                )
            else:
                warm_slots = 0
            peak = max(peak, warm_slots + min(int(trial.warmup.requests), int(trial.warmup.concurrency)))
        live = max(live, peak)
    requests = sum(t.requests for t in plan) + warmup_requests
    return {
        "trials": len(plan),
        "live_peak": live,
        "total_requests": requests,
        "warmup_requests": warmup_requests,
        "estimated_sec": round(requests * _ESTIMATED_SEC_PER_OP, 1),
    }


def _print_plan_table(suite, plan: list[Trial]) -> None:
    """Human-readable plan table for --dry-run / --estimate (one row per trial)."""
    logger.info(
        "%-12s %-10s %-4s %-6s %-6s %-9s %-11s %-9s %-7s",
        "operation",
        "template",
        "body",
        "conc",
        "slots",
        "requests",
        "iterations",
        "warmup",
        "repeat",
    )
    for trial in plan:
        body = op_body(suite, trial)
        warmup = f"{trial.warmup.requests}/{trial.warmup.concurrency}" if trial.warmup.enabled else "-"
        logger.info(
            "%-12s %-10s %-4s %-6s %-6s %-9s %-11s %-9s %-7s",
            trial.operation,
            trial.template or "-",
            trial.body_index,
            trial.concurrency,
            trial.slots,
            trial.requests,
            int(body.get("iterations", 1)),
            warmup,
            trial.repeat,
        )


def _trial_dir_of(out: Path, trial: Trial) -> Path:
    # body_index is part of the path: bodies are free-form lists, so two bodies
    # of one operation can share operation/concurrency/requests/repeat. The
    # template segment appears only when the suite declares a template axis.
    segments = [out, trial.operation, f"b{trial.body_index}"]
    if trial.template_index >= 0:
        segments.append(f"t{trial.template_index}")
    segments += [f"c{trial.concurrency}", f"r{trial.requests}", f"repeat-{trial.repeat:02d}"]
    path = segments[0]
    for segment in segments[1:]:
        path = path / segment
    return path


def _trial_id_of(trial: Trial) -> str:
    template = f"-t{trial.template_index}" if trial.template_index >= 0 else ""
    return f"{trial.operation}-b{trial.body_index}{template}-c{trial.concurrency}-r{trial.requests}-rep{trial.repeat}"


def _cleanup_flags(suite) -> dict:
    """scoped_cleanup / leak_risk for the summary: can this backend reap by tags at all?"""
    try:
        scoped = issubclass(_provider_class(suite.provider), ScopedCleanupCapable)
    except Exception:  # noqa: BLE001 -- a broken provider import must not kill the run
        scoped = False
    return {"scoped_cleanup": scoped, "leak_risk": not scoped}


def _scoped_cleanup(provider_name: str, suite, tags: dict) -> None:
    """Best-effort scoped reap after a killed/failed child (provider-handle-free)."""
    try:
        provider = _build_provider(provider_name, suite)
        cleanup = getattr(provider, "cleanup_managed", None)
        if cleanup is None:
            logger.warning("provider %s has no cleanup_managed; leak risk for tags %s", provider_name, tags)
            return
        killed = cleanup(tags)
        logger.info("scoped cleanup reclaimed %d resource(s) for %s", killed, tags)
    except Exception as exc:  # noqa: BLE001 -- cleanup must never mask the trial result
        logger.error("scoped cleanup failed for %s: %s", tags, exc)


def _run_plan(suite, plan: list[Trial], out: Path, args, estimate: dict) -> int:
    run_id = out.name
    summaries: list[dict] = []
    trial_dirs: list[str] = []
    sandbox_rows: list[dict] = []
    matrix = _capability_matrix(suite, plan)

    def _flush() -> None:
        """Rewrite the run-root surfaces with every completed trial.

        Called after EACH trial and once in finally: a driver crash, Ctrl+C or
        a hung child must not lose the trials that already finished.
        """
        try:
            write_sandboxes_csv(out / "sandboxes.csv", sandbox_rows)
            write_summary_csv(out / "summary.csv", summaries, trial_dirs)
            write_stats_csv(out / "stats.csv", summaries, trial_dirs)
            write_report(out / "report.txt", summaries, matrix)
        except Exception:  # noqa: BLE001 -- a flush failure must not mask the trial outcome
            logger.exception("incremental artifact flush failed")

    try:
        for index, trial in enumerate(plan, 1):
            trial_id = _trial_id_of(trial)
            trial_dir = _trial_dir_of(out, trial)
            logger.info(
                "[%d/%d] %s b=%d c=%d requests=%d",
                index,
                len(plan),
                trial.operation,
                trial.body_index,
                trial.concurrency,
                trial.requests,
            )
            try:
                if trial.isolation is Isolation.PROCESS:
                    summary = _run_trial_subprocess(
                        suite, trial, trial_dir, run_id, trial_id, log_level=getattr(args, "log_level", "info")
                    )
                else:
                    summary = _run_trial_inprocess(suite, trial, trial_dir, run_id, trial_id)
            except Exception as exc:  # noqa: BLE001 -- one broken trial must not lose the run's summaries
                logger.error("trial %s crashed the driver: %s: %s", trial_id, type(exc).__name__, exc)
                summary = {
                    "operation": trial.operation,
                    "concurrency": trial.concurrency,
                    "requests": trial.requests,
                    "repeat": trial.repeat,
                    "attempted": 0,
                    "succeeded": 0,
                    "failed": 0,
                    "api_sec": {},
                    "usable_sec": {},
                    "sandbox_alive_sec": {},
                    "usable_native_fraction": 0.0,
                    "usable_fallback_count": 0,
                    "probe_count": 0,
                    "dispose_error_count": 0,
                    "sandbox_count": 0,
                    "throughput_ops_per_sec": None,
                    "valid": False,
                    "invalid_reason": f"driver_error: {type(exc).__name__}: {exc}"[:120],
                }
                summary.update(_cleanup_flags(suite))
            # Identity fields the planner knows and the child summary cannot:
            # assign (never setdefault -- the child's full row carries the keys
            # with None, which would win over setdefault).
            summary["template"] = summary.get("template") or getattr(trial, "template", None) or suite.boot.template
            summary["body_index"] = trial.body_index
            summary["trial_id"] = trial_id
            summaries.append(summary)
            trial_dirs.append(str(trial_dir.relative_to(out)))
            batch_sandboxes = trial_dir / "sandboxes.csv"
            if batch_sandboxes.exists():
                # The whole-run sandbox table concatenates every batch's own
                # sandboxes.csv (already joined per batch by the trial writer),
                # tagging each row with its trial context.
                with open(batch_sandboxes, encoding="utf-8", newline="") as handle:
                    for row in csv.DictReader(handle):
                        row["operation"] = trial.operation
                        row["concurrency"] = trial.concurrency
                        row["repeat"] = trial.repeat
                        row["body_index"] = trial.body_index
                        row["trial_id"] = trial_id
                        sandbox_rows.append(row)
            _flush()
            # Calm-down between trials: the batch teardown (whole-run products
            # are reaped there) needs to settle before the next measurement.
            cooldown = float(getattr(suite, "cooldown_sec", 0.0) or 0.0)
            if cooldown > 0 and index < len(plan):
                logger.info("cooldown %.1fs after %s before the next trial", cooldown, trial_id)
                time.sleep(cooldown)
    finally:
        # Runs on normal exit, a raised exception, or Ctrl+C.
        _flush()
    logger.info("estimate was: %s", estimate)
    failed_trials = sum(1 for s in summaries if not s.get("valid"))
    if failed_trials:
        logger.warning("%d/%d trials invalid; see summary.csv / report.txt", failed_trials, len(summaries))
        return 1
    return 0


def _trial_payload(suite, trial: Trial, run_id: str, trial_id: str) -> dict:
    body = op_body(suite, trial)
    return {
        "operation": trial.operation,
        "concurrency": trial.concurrency,
        "slots": trial.slots,
        "requests": trial.requests,
        "repeat": trial.repeat,
        "body_index": trial.body_index,
        "provider": suite.provider,
        "suite": str(suite.path),
        "base_config": suite.base_config,
        "run_id": run_id,
        "trial_id": trial_id,
        "template": trial.template or suite.boot.template,
        "image": suite.boot.image,
        "resources": suite.boot.resources,
        "timeouts": trial.timeouts.__dict__,
        "readiness": trial.readiness.__dict__,
        "verification": trial.verification.__dict__,
        "warmup": {
            "enabled": trial.warmup.enabled,
            "requests": trial.warmup.requests,
            "concurrency": trial.warmup.concurrency,
        },
        "hold_sec": float(body.get("hold_sec", 0.0) or 0.0),
        "iterations": int(body.get("iterations", 1)),
        "recycle": body.get("recycle"),
        "restore_source": body.get("restore_source", "shared"),
        "images": list(workload_for(suite, trial).images),
        "replicas": trial.replicas,
        "flat": workload_for(suite, trial).flat,
    }


def _run_trial_subprocess(
    suite, trial: Trial, trial_dir: Path, run_id: str, trial_id: str, *, log_level: str = "info"
) -> dict:
    trial_dir.mkdir(parents=True, exist_ok=True)
    payload = _trial_payload(suite, trial, run_id, trial_id)
    # IPC only: the resolved trial is handed to the child through a temp file
    # that is removed once the child exits (the run-root plan.json already
    # records every trial's resolved fields).
    trial_file = trial_dir / ".trial.json"
    _atomic_write_text(trial_file, json.dumps(payload, indent=2) + "\n")
    cmd = [
        sys.executable,
        "-m",
        "bench_core.faststart.cli",
        "--run-trial",
        str(trial_file),
        "--log-level",
        log_level,
    ]
    # PYTHONPATH guards against a site-installed bench_core shadowing this
    # checkout's tree (the child must run THIS code, not another checkout's).
    env = dict(os.environ)
    src_root = str(Path(__file__).resolve().parents[2])
    env["PYTHONPATH"] = src_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    try:
        rc = run_child(
            cmd,
            trial_dir / "driver.log",
            trial.timeouts.trial_sec + trial.timeouts.child_startup_sec,
            trial.timeouts.interrupt_grace_sec,
            env=env,
        )
    finally:
        trial_file.unlink(missing_ok=True)
    summary_path = trial_dir / "summary.json"
    if summary_path.exists():
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        summary["valid"] = bool(summary.get("valid")) and rc == 0
        if rc != 0 and summary.get("valid") is False:
            summary["invalid_reason"] = summary.get("invalid_reason") or f"child_exit_{rc}"
        summary.update(_cleanup_flags(suite))
        return summary
    logger.error("trial %s: child exited rc=%s without a summary; reaping by tags", trial_id, rc)
    _scoped_cleanup(
        suite.provider,
        suite,
        {"managed_by": "faststart-bench", "run_id": run_id, "trial_id": trial_id},
    )
    return {
        "operation": trial.operation,
        "concurrency": trial.concurrency,
        "requests": trial.requests,
        "repeat": trial.repeat,
        "attempted": 0,
        "succeeded": 0,
        "failed": 0,
        "api_sec": {},
        "usable_sec": {},
        "sandbox_alive_sec": {},
        "usable_native_fraction": 0.0,
        "usable_fallback_count": 0,
        "probe_count": 0,
        "dispose_error_count": 0,
        "sandbox_count": 0,
        "throughput_ops_per_sec": None,
        "valid": False,
        "invalid_reason": f"child_exit_{rc}",
        **_cleanup_flags(suite),
    }


def _run_trial_inprocess(suite, trial: Trial, trial_dir: Path, run_id: str, trial_id: str) -> dict:
    from bench_core.faststart.artifacts import aggregate_trials
    from bench_core.faststart.executor import run_trial

    provider = _build_provider(suite.provider, suite)
    # A trial pinned by the optional template axis boots from that template;
    # otherwise the suite's provider-block boot spec applies.
    boot = suite.boot if trial.template is None else replace(suite.boot, template=trial.template)
    verbs = ProviderVerbs(
        provider,
        boot,
        {"managed_by": "faststart-bench", "run_id": run_id, "trial_id": trial_id},
        trial.readiness,
        operation=trial.operation,
        run_id=run_id,
        trial_id=trial_id,
    )
    result = run_trial(
        OPERATIONS[trial.operation],
        workload_for(suite, trial),
        verbs,
        trial.timeouts,
        trial.readiness,
        trial.verification,
        trial.warmup,
    )
    write_trial_artifacts(
        trial_dir,
        trial.operation,
        trial.concurrency,
        trial.requests,
        trial.repeat,
        result,
        template=trial.template or suite.boot.template,
        lifetimes=verbs.sandbox_lifetimes,
        verify_mode=trial.verification.mode,
    )
    return {
        **aggregate_trials(
            [result],
            operation=trial.operation,
            concurrency=trial.concurrency,
            requests=trial.requests,
            repeat=trial.repeat,
            template=trial.template or suite.boot.template,
            lifetimes=verbs.sandbox_lifetimes,
            verify_mode=trial.verification.mode,
        ),
        **_cleanup_flags(suite),
    }
