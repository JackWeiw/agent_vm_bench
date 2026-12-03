"""faststart artifacts: two layers, all self-explanatory.

Per batch (trial dir): ``ops.jsonl`` (raw truth, one row per timed call),
``summary.json`` (this batch's summary -- flat min/p50/p90/p95/p99/avg/max for
every caliber), ``sandboxes.csv`` (this batch's per-sandbox startup times).
Run root: ``summary.csv`` (the overall summary -- one flat row per trial),
``sandboxes.csv`` (every sandbox of the run), ``report.txt`` (human summary).

Every artifact is a projection of the per-call :class:`OpResult` rows and the
trial-level :class:`TrialResult`; nothing recomputes timings.
"""
from __future__ import annotations

import csv
import json
from pathlib import Path

from bench_core.faststart.executor import TrialResult
from bench_core.faststart.model import VerifyStatus
from bench_core.utils import _atomic_write_text, calc_percentiles

# Percentile keys every caliber carries (calc_percentiles order).
_STAT_KEYS = ("min", "p50", "p90", "p95", "p99", "avg", "max")
# (column prefix, summary dict key) for the timing calibers. ``op_sec`` is the
# OPERATION's own API call time -- for a create trial it is the creation call,
# for a snapshot trial the snapshot call, and so on for every operation.
_CALIBERS = (
    ("op_sec", "api_sec"),  # the operation's own API call (create/snapshot/restore/clone/pause/resume)
    ("usable_sec", "usable_sec"),  # creation -> first probe success (total boot time)
    ("alive_sec", "sandbox_alive_sec"),  # creation -> kill (the sandbox's total execution time)
    ("dispose_sec", "dispose_sec"),  # per-call recycle teardown (delete/kill after the timed window)
)


def _flat_stats(summary: dict) -> dict:
    """Flatten the caliber percentile dicts into op_sec_min/... columns.

    Accepts BOTH summary shapes: the in-process aggregate (nested ``api_sec``
    etc.) and the subprocess child's flat ``summary.json`` (which already
    carries ``op_sec_min`` etc. at the top level) -- the latter passes
    through untouched, so the run-root summary.csv keeps the child's numbers.
    """
    out: dict = {}
    for prefix, key in _CALIBERS:
        percentiles = summary.get(key)
        if percentiles is None:
            percentiles = {stat: summary.get(f"{prefix}_{stat}") for stat in _STAT_KEYS}
        for stat in _STAT_KEYS:
            out[f"{prefix}_{stat}"] = percentiles.get(stat)
    return out


def flat_trial_row(summary: dict, trial_dir: str = "") -> dict:
    """One flat row per trial: meta + all calibers + outcome -- the summary shape.

    Used for both the per-batch ``summary.json`` and the run-root
    ``summary.csv`` so the two surfaces read identically. Column order is
    deliberate: the identity (operation/concurrency/requests), the operation's
    own percentiles, the test-window total and the per-sandbox amortized time
    come first; everything else (other calibers, success counts, flags)
    follows.
    """
    stats = _flat_stats(summary)
    row = {
        "operation": summary.get("operation"),
        "concurrency": summary.get("concurrency"),
        "requests": summary.get("requests"),
    }
    for stat in _STAT_KEYS:
        row[f"op_sec_{stat}"] = stats.get(f"op_sec_{stat}")
    row["total_sec"] = summary.get("total_sec")
    row["sec_per_sandbox"] = summary.get("sec_per_sandbox")
    row.update(
        {
            "repeat": summary.get("repeat"),
            "attempted": summary.get("attempted"),
            "succeeded": summary.get("succeeded"),
            "failed": summary.get("failed"),
            "throughput_ops_per_sec": summary.get("throughput_ops_per_sec"),
            # Whole-trial wall clocks (unrelated to the per-op percentiles).
            "setup_sec": summary.get("setup_sec"),
            "phase_wall_sec": summary.get("phase_wall_sec"),
            "teardown_sec": summary.get("teardown_sec"),
            "probe_count": summary.get("probe_count"),
            "probe_sec_sum": summary.get("probe_sec_sum"),
            "dispose_error_count": summary.get("dispose_error_count"),
            "usable_native_count": summary.get("usable_native_count"),
            "usable_fallback_count": summary.get("usable_fallback_count"),
            "usable_native_fraction": summary.get("usable_native_fraction"),
            "sandbox_count": summary.get("sandbox_count"),
            "scoped_cleanup": summary.get("scoped_cleanup"),
            "leak_risk": summary.get("leak_risk"),
            "valid": summary.get("valid"),
            "invalid_reason": summary.get("invalid_reason"),
            "trial_dir": trial_dir,
        }
    )
    for prefix, _key in _CALIBERS:
        if prefix == "op_sec":
            continue
        for stat in _STAT_KEYS:
            row[f"{prefix}_{stat}"] = stats.get(f"{prefix}_{stat}")
    return row


def _op_row(result) -> dict:
    return {
        "operation": result.operation,
        "concurrency": result.concurrency,
        "request": result.request,
        "slot": result.slot,
        "sandbox_id": result.sandbox_id,
        "template": result.template,
        "image": result.image,
        "replica": result.replica,
        "wave": result.wave,
        "batch_in_wave": result.batch_in_wave,
        "api_sec": round(result.api_sec, 6),
        "usable_sec": None if result.usable_sec is None else round(result.usable_sec, 6),
        "usable_source": result.usable_source,
        "probe_count": result.probe_count,
        "probe_sec": round(result.probe_sec, 6),
        "verify_status": result.verify_status.value,
        "verify_sec": round(result.verify_sec, 6),
        "dispose_sec": round(result.dispose_sec, 6),
        "dispose_status": result.dispose_status,
        "status": result.status.value,
        "error_type": result.error_type,
        "error": result.error,
    }


def aggregate_trials(
    trials: list[TrialResult],
    *,
    operation: str = "",
    concurrency: int | None = None,
    requests: int | None = None,
    repeat: int = 0,
    lifetimes: list[dict] | None = None,
    verify_mode: str = "none",
) -> dict:
    """Aggregate one or more repeat-trials into a summary dict (the raw facts)."""
    results = [r for trial in trials for r in trial.results]
    api = [r.api_sec for r in results if r.status.value == "ok"]
    usable = [r.usable_sec for r in results if r.usable_sec is not None]
    dispose = [r.dispose_sec for r in results if r.dispose_status == "ok"]
    succeeded = sum(1 for r in results if r.status.value == "ok")
    failed = len(results) - succeeded
    attempted = len(results)
    errors: dict[str, int] = {}
    for r in results:
        if r.status.value != "ok":
            key = r.status.value
            errors[key] = errors.get(key, 0) + 1
    lifetimes = lifetimes if lifetimes is not None else []
    verify_count = sum(1 for r in results if r.verify_status is not VerifyStatus.NONE)
    return {
        "operation": operation,
        "concurrency": concurrency,
        "requests": requests,
        "repeat": repeat,
        "attempted": attempted,
        "succeeded": succeeded,
        "failed": failed,
        "api_sec": calc_percentiles(api) if api else {},
        "usable_sec": calc_percentiles(usable) if usable else {},
        "dispose_sec": calc_percentiles(dispose) if dispose else {},
        "usable_native_count": sum(1 for r in results if r.usable_source == "native"),
        "usable_fallback_count": sum(1 for r in results if r.usable_source == "fallback"),
        "usable_native_fraction": (
            sum(1 for r in results if r.usable_source == "native") / succeeded if succeeded else 0.0
        ),
        "probe_count": sum(r.probe_count for r in results),
        "probe_sec_sum": round(sum(r.probe_sec for r in results), 3),
        "verification": {
            "mode": verify_mode,
            "count": verify_count,
            "failed_count": sum(1 for r in results if r.verify_status is VerifyStatus.FAILED),
            "sec": round(sum(r.verify_sec for r in results), 3),
        },
        "dispose_error_count": sum(1 for r in results if r.dispose_status == "error"),
        "errors": errors,
        "sandbox_count": len(lifetimes),
        "sandbox_alive_sec": _lifetime_percentiles(lifetimes),
        "throughput_ops_per_sec": round(succeeded / trials[0].phase_wall_sec, 3)
        if trials and trials[0].phase_wall_sec
        else None,
        "setup_sec": round(trials[0].setup_sec, 3) if trials else 0.0,
        "teardown_sec": round(trials[0].teardown_sec, 3) if trials else 0.0,
        "phase_wall_sec": round(trials[0].phase_wall_sec, 3) if trials else 0.0,
        # Start-to-end of the TEST PHASE only; preparation and cleanup are
        # separate phases and stay out of this number.
        "total_sec": round(trials[0].phase_wall_sec, 3) if trials else 0.0,
        # Amortized cost of one sandbox: the test window divided by the number
        # of sandboxes the trial actually handled (created + prepared sources).
        "sec_per_sandbox": (round(trials[0].phase_wall_sec / len(lifetimes), 3) if trials and lifetimes else None),
        "valid": trials[0].valid if trials else False,
        "invalid_reason": trials[0].invalid_reason if trials else None,
    }


def _lifetime_percentiles(lifetimes: list[dict]) -> dict:
    alive = [entry["alive_sec"] for entry in lifetimes if entry.get("alive_sec") is not None]
    return calc_percentiles(alive) if alive else {}


# ---------------------------------------------------------------- per-batch artifacts
def _sandbox_rows(results, lifetimes: list[dict]) -> list[dict]:
    """Join each sandbox's lifetime record with the call that created it.

    ``create_sec`` / ``usable_sec`` come from the creating OpResult
    (origin=request); prepare-sourced sandboxes (pause/resume/rollback
    sources, origin=prepare) were created untimed before the window, so those
    columns stay empty -- ``alive_sec`` is always the sandbox's own
    creation->kill window.
    """
    created = {r.sandbox_id: r for r in results if r.sandbox_id}
    rows = []
    for entry in lifetimes:
        sandbox_id = entry.get("sandbox_id", "")
        origin = entry.get("origin")
        creating = created.get(sandbox_id) if origin == "request" else None
        wave = creating.wave if creating is not None else None
        rows.append(
            {
                "sandbox_id": sandbox_id,
                "origin": origin,
                "template": creating.template if creating is not None else None,
                "image": creating.image if creating is not None else None,
                "replica": creating.replica if creating is not None else None,
                "wave": wave,
                "cold_warm": ("cold" if wave == 0 else "warm") if wave is not None and wave >= 0 else "",
                "created_at": entry.get("created_at"),
                "killed_at": entry.get("killed_at"),
                "alive_sec": entry.get("alive_sec"),
                "create_sec": creating.api_sec if creating is not None else None,
                "usable_sec": creating.usable_sec if creating is not None else None,
                "probe_count": creating.probe_count if creating is not None else None,
                "op_status": creating.status.value if creating is not None else None,
                "kill_status": entry.get("kill_status"),
            }
        )
    return rows


_SANDBOXES_COLUMNS = [
    # Trial context (filled by the run-root concatenation; blank in a batch's
    # own table where the directory already identifies the trial).
    "operation",
    "concurrency",
    "repeat",
    "sandbox_id",
    "origin",
    "template",
    "image",
    "replica",
    "wave",
    "cold_warm",
    "created_at",
    "killed_at",
    "alive_sec",
    "create_sec",
    "usable_sec",
    "probe_count",
    "op_status",
    "kill_status",
]


def write_sandboxes_csv(path: Path, rows: list[dict]) -> None:
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=_SANDBOXES_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def write_trial_artifacts(
    trial_dir: Path,
    operation: str,
    concurrency: int,
    requests: int,
    repeat: int,
    result: TrialResult,
    *,
    lifetimes: list[dict] | None = None,
    verify_mode: str = "none",
) -> Path:
    """Write this batch's three artifacts: ops.jsonl, summary.json, sandboxes.csv."""
    trial_dir.mkdir(parents=True, exist_ok=True)
    lifetimes = lifetimes if lifetimes is not None else []
    with open(trial_dir / "ops.jsonl", "w", encoding="utf-8") as handle:
        for item in result.results:
            item.operation = operation
            item.concurrency = concurrency
            handle.write(json.dumps(_op_row(item), ensure_ascii=False) + "\n")
    summary = aggregate_trials(
        [result],
        operation=operation,
        concurrency=concurrency,
        requests=requests,
        repeat=repeat,
        lifetimes=lifetimes,
        verify_mode=verify_mode,
    )
    # The batch summary: one flat row (same shape as the run-root summary.csv
    # row) so both summary surfaces read identically.
    _atomic_write_text(
        trial_dir / "summary.json",
        json.dumps(flat_trial_row(summary), indent=2, ensure_ascii=False) + "\n",
    )
    write_sandboxes_csv(trial_dir / "sandboxes.csv", _sandbox_rows(result.results, lifetimes))
    return trial_dir / "summary.json"


# ---------------------------------------------------------------- run-root artifacts
_SUMMARY_COLUMNS = [
    "operation",
    "concurrency",
    "requests",
    # The operation's own percentiles first (min/p50/p90/p95/p99/avg/max),
    # then the test-window total and the per-sandbox amortized time.
    *[f"op_sec_{stat}" for stat in _STAT_KEYS],
    "total_sec",
    "sec_per_sandbox",
    "repeat",
    "attempted",
    "succeeded",
    "failed",
    "throughput_ops_per_sec",
    "setup_sec",
    "phase_wall_sec",
    "teardown_sec",
    "sandbox_count",
    "usable_native_fraction",
    "usable_fallback_count",
    "dispose_error_count",
    "probe_count",
    "valid",
    "invalid_reason",
    "trial_dir",
]
_SUMMARY_COLUMNS += [f"{prefix}_{stat}" for prefix, _ in _CALIBERS if prefix != "op_sec" for stat in _STAT_KEYS]


def write_summary_csv(path: Path, summaries: list[dict], trial_dirs: list[str]) -> None:
    """The run-root overall summary: one flat row per trial (all calibers)."""
    rows = []
    for summary, trial_dir in zip(summaries, trial_dirs):
        row = flat_trial_row(summary, trial_dir=trial_dir)
        rows.append({key: row.get(key) for key in _SUMMARY_COLUMNS})
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=_SUMMARY_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def _fmt_sec(value) -> str:
    """Compact seconds for the human report (4 significant digits)."""
    if value is None:
        return "-"
    return f"{value:.4g}"


def write_report(path: Path, summaries: list[dict], matrix: dict) -> None:
    """Human-readable run report: per-trial lines with full stats + risk flags + matrix."""
    lines = ["=" * 70, "faststart-bench report", "=" * 70]
    for summary in summaries:
        # A trial that never dispatched (e.g. prepare failed) reads as
        # "ok=- (invalid: ...)" instead of the ambiguous "ok=0/0".
        if summary.get("attempted") == 0 and summary.get("invalid_reason"):
            ok_token = f"ok=- (invalid: {str(summary['invalid_reason'])[:60]})"
        else:
            ok_token = f"ok={summary['succeeded']}/{summary['attempted']}"
        lines.append(
            f"{summary['operation']:12} c={summary['concurrency']!s:<4} "
            f"{ok_token} "
            f"tps={summary.get('throughput_ops_per_sec')} valid={summary.get('valid')}"
        )
        # Every operation's own timing set: min / p50 / p95 / p99 / max for
        #   op    = the operation's API call (create/snapshot/restore/clone/pause/resume call)
        #   usable= creation -> first probe success (create/restore/clone/resume only)
        #   alive = creation -> kill (the sandbox's total execution time)
        #   dispose = the per-call recycle teardown after the timed window
        # Read through the flattened row: process-isolated trials come back as
        # the child's flat summary.json (op_sec_* at top level), in-process
        # ones as the nested aggregate -- flat_trial_row accepts both.
        flat = flat_trial_row(summary)
        stats = []
        for label, prefix in (
            ("op", "op_sec"),
            ("usable", "usable_sec"),
            ("alive", "alive_sec"),
            ("dispose", "dispose_sec"),
        ):
            pct = {stat: flat.get(f"{prefix}_{stat}") for stat in _STAT_KEYS}
            if any(value is not None for value in pct.values()):
                stats.append(
                    f"{label}: min={_fmt_sec(pct.get('min'))} p50={_fmt_sec(pct.get('p50'))} "
                    f"p95={_fmt_sec(pct.get('p95'))} p99={_fmt_sec(pct.get('p99'))} "
                    f"max={_fmt_sec(pct.get('max'))}"
                )
        if flat.get("phase_wall_sec") is not None:
            phase = flat.get("phase_wall_sec") or 0.0
            total = flat.get("total_sec")
            total = phase if total is None else total
            stats.append(
                f"trial: prep={_fmt_sec(flat.get('setup_sec'))}s "
                f"test={_fmt_sec(total)}s teardown={_fmt_sec(flat.get('teardown_sec'))}s "
                f"per_sandbox={_fmt_sec(flat.get('sec_per_sandbox'))}s"
                "  (test = start-to-end of the timed window; prep + cleanup excluded)"
            )
        for stat_line in stats:
            lines.append(f"    {stat_line}")
    risky = [
        summary
        for summary in summaries
        if summary.get("invalid_reason") or summary.get("dispose_error_count") or summary.get("usable_fallback_count")
    ]
    if risky:
        lines.append("")
        lines.append("[flags]")
        for summary in risky:
            lines.append(
                f"  {summary['operation']}/c{summary['concurrency']}: "
                f"invalid_reason={summary.get('invalid_reason')} "
                f"dispose_errors={summary.get('dispose_error_count')} "
                f"fallback_usable={summary.get('usable_fallback_count')}"
            )
    lines.append("")
    lines.append(f"capability matrix: {json.dumps(matrix, ensure_ascii=False)}")
    _atomic_write_text(path, "\n".join(lines) + "\n")
