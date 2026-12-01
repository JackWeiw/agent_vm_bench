"""faststart-bench CLI: suite planning, capability preflight, dual isolation, artifacts.

Parent process: load + validate the suite, expand the trial plan, preflight
provider capabilities (never constructing a provider for ``--dry-run`` /
``--estimate``), then run trials -- in-process for trusted backends
(fake/docker) or in a per-trial subprocess for remote ones. Child process
(``--run-trial``) executes exactly one resolved trial and writes its artifacts.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import statistics
import sys
import time
from collections import defaultdict
from pathlib import Path

from bench_core.faststart.artifacts import (
    _trial_row,
    aggregate_trials,
    sandbox_rows_for_trial,
    sandbox_stats_rows,
    write_capability_matrix,
    write_multi_image_csv,
    write_report,
    write_sandboxes_csv,
    write_sandbox_stats_csv,
    write_trial_artifacts,
    write_trials_csv,
)
from bench_core.faststart.config import (
    expand_plan,
    load_suite,
    op_body,
    resolve_isolation,
    validate_suite,
    workload_for,
)
from bench_core.faststart.model import (
    Isolation,
    OPERATIONS,
    Readiness,
    Timeouts,
    Trial,
    Verification,
    Workload,
)
from bench_core.faststart.process import run_child
from bench_core.faststart.verbs import ProviderVerbs
from bench_core.utils import _atomic_write_text, setup_logging
from env_provider import ScopedCleanupCapable

logger = logging.getLogger(__name__)

# Crude per-operation wall estimate for --estimate (documented as a bound, not a promise).
_ESTIMATED_SEC_PER_OP = 0.5


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="faststart-bench")
    p.add_argument("--suite", help="suite YAML (required unless --run-trial)")
    p.add_argument("--provider", help="override the suite's provider (roster name)")
    p.add_argument("--operations", help="comma list filter, e.g. create,restore")
    p.add_argument("--profiles", help="comma list filter over the suite's profiles")
    p.add_argument("--concurrency", help="comma list filter over concurrency points")
    p.add_argument("--repeats", type=int, help="override every operation's repeats")
    p.add_argument("--isolation", choices=["auto", "process", "inprocess"], default=None)
    p.add_argument("--output-root", default=None, help="run output directory")
    p.add_argument("--verify-stateful", action="store_true", help="bump stateful ops' verify default to sample")
    p.add_argument("--dangerous-cleanup-all", action="store_true", help="global cleanup_existing() after the suite")
    p.add_argument("--strict", action="store_true", help="fail on unsupported operations / profile fields")
    p.add_argument("--estimate", action="store_true", help="print plan size / live peak / requests; no provider calls")
    p.add_argument("--max-live", type=int, default=None, help="fail when the estimated live peak exceeds N")
    p.add_argument("--dry-run", action="store_true", help="validate + plan + preflight only; no provider calls")
    p.add_argument("--run-trial", help="INTERNAL: run one resolved trial JSON as a child process")
    p.add_argument("--no-vm-monitor", action="store_true", help="reserved for the P5 host-monitor bracket")
    p.add_argument("--log-level", default="info", choices=["debug", "info", "warning"])
    return p


def _csv_list(value: str | None) -> list[str] | None:
    return [x.strip() for x in value.split(",") if x.strip()] if value else None


def _int_list(value: str | None) -> list[int] | None:
    vals = _csv_list(value)
    return [int(v) for v in vals] if vals else None


def _estimate(suite, plan: list[Trial]) -> dict:
    """Rough plan size / live peak / request total (trials run serially, so peak = max).

    Operations that keep their products (recycle off -- multi_image by default,
    any op overridden) accumulate one live sandbox per REQUEST, not per worker:
    the peak must count all of them or the --max-live guard undercounts.
    """
    live = 0
    for trial in plan:
        op = OPERATIONS[trial.operation]
        body = op_body(suite, trial)
        recycle = body.get("recycle")
        keeps_products = not (recycle if recycle is not None else op.default_recycle)
        products = trial.requests if keeps_products else min(trial.requests, trial.concurrency)
        peak = trial.slots + products if trial.slots else products
        live = max(live, peak)
    requests = sum(t.requests for t in plan)
    return {
        "trials": len(plan),
        "live_peak": live,
        "total_requests": requests,
        "estimated_sec": round(requests * _ESTIMATED_SEC_PER_OP, 1),
    }


def _provider_class(name: str):
    from bench_core.bench import _PROVIDERS

    import importlib

    module_path, class_name = _PROVIDERS[name]
    return getattr(importlib.import_module(module_path), class_name)


def _build_provider(name: str, suite):
    """Construct the provider exactly the way the bench kernel does (one config shape)."""
    import yaml

    from bench_core.bench import build_provider
    from bench_core.config import KernelConfig

    cfg = KernelConfig(total_count=1, workflow_type="coding")
    # BaseSandboxManager validates the kernel config against the workflow
    # registry, and faststart deliberately does not register a workflow --
    # "coding" is a placeholder label that passes the gate. Nothing dispatches
    # on it: faststart always calls create paths with probe_ready=False, so no
    # workflow-driven readiness probe ever runs.
    raw = {}
    if suite.base_config:
        base = Path(suite.base_config)
        if not base.exists() and suite.path is not None:
            # Relative base_config resolves against the suite's directory
            # (mirrors _load_images), not the driver's CWD.
            base = suite.path.parent / suite.base_config
        raw = yaml.safe_load(base.read_text(encoding="utf-8")) or {}
    # Provider blocks may also live directly in the suite YAML (the
    # self-contained form the shipped suites use); inline wins over base.
    from bench_core.bench import _PROVIDERS

    raw.update({key: value for key, value in suite.raw.items() if key in _PROVIDERS})
    provider = build_provider(name, cfg, raw)
    # The bench kernel calls prepare_env() before any provider use (it exports
    # the E2B_*/OPEN_SANDBOX_* credentials and validates the backend config) --
    # faststart must do the same or the SDKs run unauthenticated.
    provider.prepare_env()
    return provider


def _capability_matrix(suite, plan: list[Trial]) -> dict:
    """operation -> support + semantics, derived from class-level capabilities (no construction)."""
    from bench_core.faststart.model import requires

    provider_cls = _provider_class(suite.provider)
    matrix = {}
    for name in {t.operation for t in plan}:
        op = OPERATIONS[name]
        caps = requires(op)
        supported = all(issubclass(provider_cls, cap) for cap in caps)
        matrix[name] = {
            "supported": supported,
            "required_capabilities": [cap.__name__ for cap in caps],
            "profile_fields": sorted(getattr(provider_cls, "supported_profile_fields", [])),
            "resources_supported": getattr(provider_cls, "resources_supported", False),
            "scoped_cleanup": issubclass(provider_cls, ScopedCleanupCapable),
            "snapshot_kind": getattr(provider_cls, "snapshot_kind", "unknown"),
            "restore_kind": getattr(provider_cls, "restore_kind", "unknown"),
            "clone_kind": getattr(provider_cls, "clone_kind", "unknown"),
            "pause_kind": getattr(provider_cls, "pause_kind", "unknown"),
            "concurrent_restore_same_snapshot": getattr(provider_cls, "concurrent_restore_same_snapshot", False),
        }
    return matrix


def _preflight_profiles(suite, provider_cls, *, strict: bool) -> list[str]:
    """Drop (or reject) profiles whose fields the provider cannot honor; returns usable labels."""
    supported = getattr(provider_cls, "supported_profile_fields", frozenset())
    resources_supported = getattr(provider_cls, "resources_supported", False)
    usable: list[str] = []
    for label, profile in suite.profiles.items():
        problems: list[str] = []
        if profile.template and "template" not in supported:
            problems.append("template")
        if profile.image and "image" not in supported:
            problems.append("image")
        if profile.resources and ("resources" not in supported or not resources_supported):
            problems.append("resources")
        if not problems:
            usable.append(label)
        elif strict:
            raise SystemExit(
                f"profile {label!r} uses fields unsupported by provider "
                f"{suite.provider!r}: {problems} (supported: {sorted(supported)})"
            )
        else:
            logger.warning("dropping profile %r: unsupported fields %s", label, problems)
    if not usable:
        raise SystemExit("no usable profiles after the provider-field preflight")
    return usable


def _preflight_semantics(suite, plan: list[Trial], provider_cls) -> None:
    """restore_source=shared needs concurrent restores of one snapshot; fail fast otherwise."""
    if "restore" not in suite.operations:
        return
    for body_index, body in enumerate(suite.operations["restore"]):
        if body.get("restore_source", "shared") != "shared":
            continue
        for trial in plan:
            if trial.operation != "restore" or trial.body_index != body_index:
                continue
            if trial.requests > trial.slots and not getattr(provider_cls, "concurrent_restore_same_snapshot", False):
                raise SystemExit(
                    "restore_source=shared requires concurrent_restore_same_snapshot=True; "
                    "use restore_source=independent or a provider that supports it"
                )


def _median_of(entries: list[dict], key: str) -> float | None:
    values = [g[key] for g in entries if g.get(key) is not None]
    return round(statistics.median(values), 3) if values else None


def _suite_summary_rows(summaries: list[dict]) -> list[dict]:
    """Median across repeats per (operation, profile, concurrency) -- the suite-level view.

    ``summaries`` are the raw aggregate dicts; the latency keys live on the
    flattened trial row (``_trial_row``), so flatten first or the median
    columns read keys that never exist.
    """
    flat = [_trial_row(s) for s in summaries]
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for s in flat:
        groups[(s["operation"], s.get("profile", ""), s["concurrency"])].append(s)
    rows = []
    for (operation, profile, concurrency), group in sorted(groups.items()):
        rows.append(
            {
                "operation": operation,
                "profile": profile,
                "concurrency": concurrency,
                "repeats": len(group),
                "attempted": sum(g["attempted"] for g in group),
                "succeeded": sum(g["succeeded"] for g in group),
                "failed": sum(g["failed"] for g in group),
                "api_p50_sec_median": _median_of(group, "api_p50_sec"),
                "api_p99_sec_median": _median_of(group, "api_p99_sec"),
                "usable_p50_sec_median": _median_of(group, "usable_p50_sec"),
                "throughput_median": _median_of(group, "throughput_ops_per_sec"),
                "valid": all(g.get("valid") for g in group),
            }
        )
    return rows


def _write_suite_summary_csv(path: Path, rows: list[dict]) -> None:
    import csv

    if not rows:
        return
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    setup_logging(level=getattr(logging, args.log_level.upper()))
    if args.run_trial:
        return _run_single(Path(args.run_trial))
    if not args.suite:
        logger.error("--suite is required unless --run-trial is used")
        return 2
    suite = load_suite(args.suite)
    if args.provider:
        suite.provider = args.provider
    if args.isolation:
        suite.isolation = args.isolation
    if args.max_live is not None:
        suite.max_live = args.max_live
    if args.verify_stateful:
        for name, bodies in suite.operations.items():
            if OPERATIONS[name].verify_check.value != "none":
                for body in bodies:
                    body.setdefault("verify", "sample")
    validate_suite(suite)
    # Profile-field preflight runs BEFORE expansion so the plan reflects the
    # usable profiles only (fail-fast under --strict, drop+warn otherwise).
    provider_cls = _provider_class(suite.provider)
    usable_profiles = _preflight_profiles(suite, provider_cls, strict=args.strict)
    if usable_profiles != list(suite.profiles):
        suite.profiles = {label: suite.profiles[label] for label in usable_profiles}
    plan = expand_plan(
        suite,
        operations=_csv_list(args.operations),
        profiles=_csv_list(args.profiles),
        concurrency=_int_list(args.concurrency),
        repeats=args.repeats,
    )
    if not plan:
        logger.error("plan is empty: check --operations/--profiles/--concurrency filters")
        return 2
    estimate = _estimate(suite, plan)
    if suite.max_live is not None and estimate["live_peak"] > suite.max_live:
        logger.error("estimated live peak %s exceeds max_live %s", estimate["live_peak"], suite.max_live)
        return 2
    out = Path(args.output_root or f"results/faststart/run-{time.strftime('%Y%m%d-%H%M%S')}")
    out.mkdir(parents=True, exist_ok=True)

    matrix = _capability_matrix(suite, plan)
    supported = {name for name, info in matrix.items() if info["supported"]}
    unsupported = sorted({t.operation for t in plan} - supported)
    if unsupported:
        if args.strict:
            logger.error("unsupported operations for %s: %s", suite.provider, unsupported)
            return 2
        logger.warning("skipping unsupported operations for %s: %s", suite.provider, unsupported)
        plan = [t for t in plan if t.operation in supported]
    # Preflight AFTER the skip filter: a restore preflight failure must not
    # hard-fail a run whose restore trials were going to be skipped anyway.
    _preflight_semantics(suite, plan, provider_cls)
    # plan.json reflects what will actually run (post-filter).
    _atomic_write_text(out / "plan.json", json.dumps([t.__dict__ for t in plan], indent=2, default=str) + "\n")
    write_capability_matrix(out / "capability-matrix.json", matrix)
    if args.estimate:
        logger.info("estimate: %s", estimate)
        return 0
    if args.dry_run:
        logger.info("dry-run: %d trials, %s", len(plan), estimate)
        return 0
    if args.no_vm_monitor:
        logger.info("--no-vm-monitor accepted; host monitoring is a P5 bracket and not wired yet")
    rc = _run_plan(suite, plan, out, args, estimate)
    if args.dangerous_cleanup_all:
        logger.warning("--dangerous-cleanup-all: running the provider's global cleanup_existing()")
        provider = _build_provider(suite.provider, suite)
        provider.cleanup_existing()
    return rc


def _run_plan(suite, plan: list[Trial], out: Path, args, estimate: dict) -> int:
    run_id = out.name
    summaries: list[dict] = []
    multi_rows: list[dict] = []
    sandbox_rows: list[dict] = []
    for index, trial in enumerate(plan, 1):
        trial_id = f"{trial.operation}-{trial.profile}-c{trial.concurrency}-r{trial.requests}-rep{trial.repeat}"
        trial_dir = (
            out
            / trial.operation
            / trial.profile
            / f"c{trial.concurrency}"
            / f"r{trial.requests}"
            / f"repeat-{trial.repeat:02d}"
        )
        logger.info(
            "[%d/%d] %s %s c=%d requests=%d",
            index,
            len(plan),
            trial.operation,
            trial.profile,
            trial.concurrency,
            trial.requests,
        )
        try:
            if trial.isolation is Isolation.PROCESS:
                summary = _run_trial_subprocess(suite, trial, trial_dir, run_id, trial_id, args)
            else:
                summary = _run_trial_inprocess(suite, trial, trial_dir, run_id, trial_id)
        except Exception as exc:  # noqa: BLE001 -- one broken trial must not lose the run's summaries
            logger.error("trial %s crashed the driver: %s: %s", trial_id, type(exc).__name__, exc)
            summary = {
                "operation": trial.operation,
                "profile": trial.profile,
                "concurrency": trial.concurrency,
                "requests": trial.requests,
                "repeat": trial.repeat,
                "attempted": 0,
                "succeeded": 0,
                "failed": 0,
                "api_sec": {},
                "usable_sec": {},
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
        summaries.append(summary)
        if trial.operation == "multi_image" and (trial_dir / "ops.jsonl").exists():
            multi_rows.extend(_multi_rows_from_ops(trial_dir))
        if (trial_dir / "sandbox-lifetimes.jsonl").exists():
            sandbox_rows.extend(
                sandbox_rows_for_trial(
                    trial_dir,
                    run_id=run_id,
                    trial_id=trial_id,
                    operation=trial.operation,
                    profile=trial.profile,
                    concurrency=trial.concurrency,
                    repeat=trial.repeat,
                )
            )
    write_trials_csv(out / "trials.csv", summaries)
    _write_suite_summary_csv(out / "suite-summary.csv", _suite_summary_rows(summaries))
    if multi_rows:
        write_multi_image_csv(out / "multi_image.csv", multi_rows)
    if sandbox_rows:
        # One row per sandbox across the whole run (creation time / usable
        # time / total lifetime joined into one flat table).
        write_sandboxes_csv(out / "sandboxes.csv", sandbox_rows)
    if summaries:
        write_sandbox_stats_csv(out / "sandbox-stats.csv", sandbox_stats_rows(summaries))
    write_report(out / "report.txt", summaries, _capability_matrix(suite, plan))
    logger.info("estimate was: %s", estimate)
    failed_trials = sum(1 for s in summaries if not s.get("valid"))
    if failed_trials:
        logger.warning("%d/%d trials invalid; see trials.csv / report.txt", failed_trials, len(summaries))
        return 1
    return 0


def _trial_payload(suite, trial: Trial, run_id: str, trial_id: str) -> dict:
    body = op_body(suite, trial)
    return {
        "operation": trial.operation,
        "profile": trial.profile,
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
        "template": suite.profiles[trial.profile].template,
        "image": suite.profiles[trial.profile].image,
        "resources": suite.profiles[trial.profile].resources,
        "timeouts": trial.timeouts.__dict__,
        "readiness": trial.readiness.__dict__,
        "verification": trial.verification.__dict__,
        "hold_sec": float(body.get("hold_sec", 0.0) or 0.0),
        "rounds": int(body.get("rounds", 1)),
        "recycle": body.get("recycle"),
        "restore_source": body.get("restore_source", "shared"),
        "images": list(workload_for(suite, trial).images),
        "replicas": int(body.get("replicas", 1)),
    }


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


def _run_trial_subprocess(suite, trial: Trial, trial_dir: Path, run_id: str, trial_id: str, args) -> dict:
    trial_dir.mkdir(parents=True, exist_ok=True)
    payload = _trial_payload(suite, trial, run_id, trial_id)
    trial_file = trial_dir / "trial.json"
    _atomic_write_text(trial_file, json.dumps(payload, indent=2) + "\n")
    cmd = [sys.executable, "-m", "bench_core.faststart.cli", "--run-trial", str(trial_file)]
    # PYTHONPATH guards against a site-installed bench_core shadowing this
    # checkout's tree (the child must run THIS code, not another checkout's).
    env = dict(os.environ)
    src_root = str(Path(__file__).resolve().parents[2])
    env["PYTHONPATH"] = src_root + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    rc = run_child(
        cmd,
        trial_dir / "driver.log",
        trial.timeouts.trial_sec + trial.timeouts.child_startup_sec,
        trial.timeouts.interrupt_grace_sec,
        env=env,
    )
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
        "profile": trial.profile,
        "concurrency": trial.concurrency,
        "requests": trial.requests,
        "repeat": trial.repeat,
        "attempted": 0,
        "succeeded": 0,
        "failed": 0,
        "api_sec": {},
        "usable_sec": {},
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
    from bench_core.faststart.executor import run_trial

    provider = _build_provider(suite.provider, suite)
    profile = suite.profiles[trial.profile]
    verbs = ProviderVerbs(
        provider,
        profile,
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
    )
    write_trial_artifacts(
        trial_dir,
        trial.operation,
        trial.profile,
        trial.concurrency,
        trial.requests,
        trial.repeat,
        result,
        lifetimes=verbs.sandbox_lifetimes,
        verify_mode=trial.verification.mode,
    )
    return {
        **aggregate_trials(
            [result],
            operation=trial.operation,
            profile=trial.profile,
            concurrency=trial.concurrency,
            requests=trial.requests,
            repeat=trial.repeat,
            lifetimes=verbs.sandbox_lifetimes,
            verify_mode=trial.verification.mode,
        ),
        **_cleanup_flags(suite),
    }


def _multi_rows_from_ops(trial_dir: Path) -> list[dict]:
    rows = []
    for line in (trial_dir / "ops.jsonl").read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def _run_single(path: Path) -> int:
    """Child entry (``--run-trial``): execute one resolved trial JSON in this process."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    from bench_core.faststart.executor import run_trial

    trial = Trial(
        operation=raw["operation"],
        profile=raw.get("profile", "s1"),
        concurrency=int(raw["concurrency"]),
        slots=int(raw.get("slots", 0)),
        requests=int(raw["requests"]),
        repeat=int(raw.get("repeat", 0)),
        isolation=Isolation.INPROCESS,
        timeouts=Timeouts(**raw.get("timeouts", {})),
        readiness=Readiness(**raw.get("readiness", {})),
        verification=Verification(**raw.get("verification", {})),
        body_index=int(raw.get("body_index", 0)),
    )
    provider_name = raw.get("provider", "fake")
    if provider_name == "fake":
        from env_provider.fake import FakeProvider

        provider = FakeProvider()
    else:
        suite = load_suite(raw["suite"])
        if raw.get("base_config"):
            suite.base_config = raw["base_config"]
        provider = _build_provider(provider_name, suite)
    run_id = raw.get("run_id", "local")
    trial_id = raw.get("trial_id", "trial")
    # First line in driver.log: what this child is about to hit (a blank log
    # during a hung first request is undebuggable).
    logger.info(
        "child %s: provider=%s suite=%s base_config=%s api_url=%s",
        trial_id,
        provider_name,
        raw.get("suite", "-"),
        raw.get("base_config", "-"),
        os.environ.get("E2B_API_URL", "-"),
    )
    verbs = ProviderVerbs(
        provider,
        _create_profile_for(raw),
        {"managed_by": "faststart-bench", "run_id": run_id, "trial_id": trial_id},
        trial.readiness,
        operation=trial.operation,
        run_id=run_id,
        trial_id=trial_id,
    )
    workload = Workload(
        concurrency=trial.concurrency,
        slots=trial.slots,
        requests=trial.requests,
        rounds=int(raw.get("rounds", 1)),
        hold_sec=float(raw.get("hold_sec", 0.0) or 0.0),
        recycle=raw.get("recycle"),
        restore_source=raw.get("restore_source", "shared"),
        verify=trial.verification.mode,
        images=tuple(raw.get("images", ())),
        replicas=int(raw.get("replicas", 1)),
    )
    result = run_trial(
        OPERATIONS[trial.operation], workload, verbs, trial.timeouts, trial.readiness, trial.verification
    )
    write_trial_artifacts(
        path.parent,
        trial.operation,
        trial.profile,
        trial.concurrency,
        trial.requests,
        trial.repeat,
        result,
        lifetimes=verbs.sandbox_lifetimes,
        verify_mode=trial.verification.mode,
    )
    logger.info(
        "trial %s: %d/%d ok, valid=%s (%s)",
        trial_id,
        result.succeeded,
        result.attempted,
        result.valid,
        result.invalid_reason,
    )
    return 0 if result.valid else 1


def _create_profile_for(raw: dict):
    """The child's boot profile from the resolved trial payload (resources included)."""
    from env_provider import CreateProfile

    return CreateProfile(template=raw.get("template"), image=raw.get("image"), resources=raw.get("resources"))


if __name__ == "__main__":
    # Entry for `python -m bench_core.faststart.cli` -- the pyproject script
    # goes through main() directly; the -m form is what the per-trial child
    # processes use, so this guard is load-bearing for process isolation.
    sys.exit(main())
