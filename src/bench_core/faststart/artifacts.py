"""faststart artifacts: ops.jsonl (truth) + summary/CSV/report projections + sandbox lifetimes.

Every artifact is a pure projection of the per-call :class:`OpResult` rows and
the trial-level :class:`TrialResult`; nothing recomputes timings. The per-
sandbox execution-time ledger (:meth:`ProviderVerbs.lifetimes`) projects into
``sandbox-lifetimes.jsonl`` -- one row per sandbox with its full execution
window -- plus lifetime percentiles in the trial summary.
"""
from __future__ import annotations

import csv
import json
from pathlib import Path

from bench_core.faststart.executor import TrialResult
from bench_core.faststart.model import VerifyStatus
from bench_core.utils import _atomic_write_text, calc_percentiles


def _op_row(result) -> dict:
    return {
        "operation": result.operation,
        "profile": result.profile,
        "concurrency": result.concurrency,
        "request": result.request,
        "slot": result.slot,
        "sandbox_id": result.sandbox_id,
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


def write_trial_artifacts(
    trial_dir: Path,
    operation: str,
    profile: str,
    concurrency: int,
    requests: int,
    repeat: int,
    result: TrialResult,
    *,
    lifetimes: list[dict] | None = None,
    verify_mode: str = "none",
) -> Path:
    """Write ``ops.jsonl`` + ``summary.json`` (+ ``sandbox-lifetimes.jsonl``) for one trial."""
    trial_dir.mkdir(parents=True, exist_ok=True)
    with open(trial_dir / "ops.jsonl", "w", encoding="utf-8") as handle:
        for item in result.results:
            item.operation = operation
            item.profile = profile
            item.concurrency = concurrency
            handle.write(json.dumps(_op_row(item), ensure_ascii=False) + "\n")
    summary = aggregate_trials(
        [result],
        operation=operation,
        profile=profile,
        concurrency=concurrency,
        requests=requests,
        repeat=repeat,
        lifetimes=lifetimes,
        verify_mode=verify_mode,
    )
    path = trial_dir / "summary.json"
    _atomic_write_text(path, json.dumps(summary, indent=2, ensure_ascii=False) + "\n")
    if lifetimes is not None:
        write_sandbox_lifetimes(trial_dir, lifetimes)
    return path


def write_sandbox_lifetimes(trial_dir: Path, lifetimes: list[dict]) -> Path:
    """One row per sandbox: created_at / killed_at / alive_sec / origin / kill_status.

    This is the "execution time of every sandbox" record the run guarantees:
    written even when the trial is invalid, so a partially torn-down run still
    accounts for every sandbox it created.
    """
    trial_dir.mkdir(parents=True, exist_ok=True)
    with open(trial_dir / "sandbox-lifetimes.jsonl", "w", encoding="utf-8") as handle:
        for entry in lifetimes:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return trial_dir / "sandbox-lifetimes.jsonl"


# ------------------------------------------------------------------ sandbox tables
# One row per sandbox for the whole run: the lifetime record joined with the
# call that created it, so "this sandbox's creation time / usable time / total
# lifetime" is one flat filterable table instead of a manual jsonl join.
_SANDBOXES_CSV_COLUMNS = [
    "run_id",
    "trial_id",
    "operation",
    "profile",
    "concurrency",
    "repeat",
    "sandbox_id",
    "origin",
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
    "probe_sec",
    "op_status",
    "kill_status",
]


def sandbox_rows_for_trial(
    trial_dir: Path,
    *,
    run_id: str,
    trial_id: str,
    operation: str,
    profile: str,
    concurrency: int,
    repeat: int,
) -> list[dict]:
    """One row per sandbox: lifetime record + its creating call's timings.

    ``create_sec`` (the bare provider call) and ``usable_sec`` (create -> first
    probe success) come from the ops.jsonl row of the call that created the
    sandbox (``origin=request``). Prepare-sourced sandboxes (pause/resume/
    rollback sources, ``origin=prepare``) were created untimed before the
    window, so those columns stay empty for them; ``alive_sec`` is always the
    sandbox's own creation->kill window.
    """
    lifetimes_path = trial_dir / "sandbox-lifetimes.jsonl"
    if not lifetimes_path.exists():
        return []
    lifetimes = [json.loads(line) for line in lifetimes_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    ops_path = trial_dir / "ops.jsonl"
    ops = (
        [json.loads(line) for line in ops_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        if ops_path.exists()
        else []
    )
    created_ops = {row["sandbox_id"]: row for row in ops if row.get("sandbox_id")}
    rows = []
    for entry in lifetimes:
        sandbox_id = entry.get("sandbox_id", "")
        creating = created_ops.get(sandbox_id) if entry.get("origin") == "request" else None
        wave = (creating or {}).get("wave")
        rows.append(
            {
                "run_id": run_id,
                "trial_id": trial_id,
                "operation": operation,
                "profile": profile,
                "concurrency": concurrency,
                "repeat": repeat,
                "sandbox_id": sandbox_id,
                "origin": entry.get("origin"),
                "image": (creating or {}).get("image"),
                "replica": (creating or {}).get("replica"),
                "wave": wave,
                "cold_warm": ("cold" if wave == 0 else "warm") if wave is not None else "",
                "created_at": entry.get("created_at"),
                "killed_at": entry.get("killed_at"),
                "alive_sec": entry.get("alive_sec"),
                "create_sec": (creating or {}).get("api_sec"),
                "usable_sec": (creating or {}).get("usable_sec"),
                "probe_count": (creating or {}).get("probe_count"),
                "probe_sec": (creating or {}).get("probe_sec"),
                "op_status": (creating or {}).get("status"),
                "kill_status": entry.get("kill_status"),
            }
        )
    return rows


def write_sandboxes_csv(path: Path, rows: list[dict]) -> None:
    """The per-sandbox table for a run (one row per sandbox, all trials)."""
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=_SANDBOXES_CSV_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


_STATS_KEYS = ["min", "p50", "p90", "p95", "p99", "avg", "max"]
_SANDBOX_STATS_COLUMNS = (
    ["operation", "profile", "concurrency", "repeat", "sandbox_count"]
    + [f"create_sec_{key}" for key in _STATS_KEYS]
    + [f"usable_sec_{key}" for key in _STATS_KEYS]
    + [f"alive_sec_{key}" for key in _STATS_KEYS]
)


def sandbox_stats_rows(summaries: list[dict]) -> list[dict]:
    """Flatten each summary's create/usable/alive percentile dicts into one wide row per trial.

    Three calibers, each with min/p50/p90/p95/p99/avg/max: ``create_sec`` (the
    sandbox creation API call), ``usable_sec`` (creation -> usable), and
    ``alive_sec`` (creation -> kill, the sandbox's total execution time).
    """
    rows = []
    for summary in summaries:
        row = {
            "operation": summary.get("operation"),
            "profile": summary.get("profile"),
            "concurrency": summary.get("concurrency"),
            "repeat": summary.get("repeat"),
            "sandbox_count": summary.get("sandbox_count"),
        }
        for prefix, key in (
            ("create_sec", "api_sec"),
            ("usable_sec", "usable_sec"),
            ("alive_sec", "sandbox_alive_sec"),
        ):
            percentiles = summary.get(key) or {}
            for stat in _STATS_KEYS:
                row[f"{prefix}_{stat}"] = percentiles.get(stat)
        rows.append(row)
    return rows


def write_sandbox_stats_csv(path: Path, rows: list[dict]) -> None:
    """The per-trial percentile table (create/usable/alive, all stats as columns)."""
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=_SANDBOX_STATS_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def _lifetime_percentiles(lifetimes: list[dict]) -> dict:
    alive = [entry["alive_sec"] for entry in lifetimes if entry.get("alive_sec") is not None]
    return calc_percentiles(alive) if alive else {}


def aggregate_trials(
    trials: list[TrialResult],
    *,
    operation: str = "",
    profile: str = "",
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
        "profile": profile,
        "concurrency": concurrency,
        "requests": requests,
        "repeat": repeat,
        "attempted": attempted,
        "succeeded": succeeded,
        "failed": failed,
        "api_sec": calc_percentiles(api) if api else {},
        "usable_sec": calc_percentiles(usable) if usable else {},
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
        "valid": trials[0].valid if trials else False,
        "invalid_reason": trials[0].invalid_reason if trials else None,
    }


_TRIALS_CSV_COLUMNS = [
    "operation",
    "profile",
    "concurrency",
    "requests",
    "repeat",
    "attempted",
    "succeeded",
    "failed",
    "api_p50_sec",
    "api_p99_sec",
    "usable_p50_sec",
    "usable_native_fraction",
    "probe_count",
    "dispose_error_count",
    "sandbox_count",
    "throughput_ops_per_sec",
    "valid",
    "invalid_reason",
]


def _trial_row(summary: dict) -> dict:
    row = {key: summary.get(key) for key in _TRIALS_CSV_COLUMNS}
    row["api_p50_sec"] = (summary.get("api_sec") or {}).get("p50")
    row["api_p99_sec"] = (summary.get("api_sec") or {}).get("p99")
    row["usable_p50_sec"] = (summary.get("usable_sec") or {}).get("p50")
    return row


def write_trials_csv(path: Path, summaries: list[dict]) -> None:
    """One row per trial (per summary dict), the matrix-level view."""
    rows = [_trial_row(summary) for summary in summaries]
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=_TRIALS_CSV_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


_MULTI_IMAGE_COLUMNS = [
    "image",
    "replica",
    "wave",
    "batch_in_wave",
    "cold_warm",
    "api_sec",
    "usable_sec",
    "status",
]


def write_multi_image_csv(path: Path, rows: list[dict]) -> None:
    """Cold/warm detail for multi_image: wave 0 = cold, wave >= 1 = warm."""
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=_MULTI_IMAGE_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            out = dict(row)
            out["cold_warm"] = "cold" if int(row.get("wave", 0)) == 0 else "warm"
            writer.writerow(out)


def write_capability_matrix(path: Path, matrix: dict) -> None:
    _atomic_write_text(path, json.dumps(matrix, indent=2, ensure_ascii=False) + "\n")


def write_report(path: Path, summaries: list[dict], matrix: dict) -> None:
    """Human-readable run report: per-trial lines with full stats + risk flags + matrix."""
    lines = ["=" * 70, "faststart-bench report", "=" * 70]
    for summary in summaries:
        lines.append(
            f"{summary['operation']:12} {summary['profile'] or '-':6} c={summary['concurrency']!s:<4} "
            f"ok={summary['succeeded']}/{summary['attempted']} "
            f"tps={summary.get('throughput_ops_per_sec')} valid={summary.get('valid')}"
        )
        # The full caliber set per trial: min / p50 / p95 / p99 / max for each
        # timing (create = the API call, usable = creation -> first probe
        # success, alive = creation -> kill, the sandbox's total execution time).
        stats = []
        for label, key in (("create", "api_sec"), ("usable", "usable_sec"), ("alive", "sandbox_alive_sec")):
            pct = summary.get(key) or {}
            if pct:
                stats.append(
                    f"{label}: min={pct.get('min')} p50={pct.get('p50')} "
                    f"p95={pct.get('p95')} p99={pct.get('p99')} max={pct.get('max')}"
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
                f"  {summary['operation']}/{summary['profile']}/c{summary['concurrency']}: "
                f"invalid_reason={summary.get('invalid_reason')} "
                f"dispose_errors={summary.get('dispose_error_count')} "
                f"fallback_usable={summary.get('usable_fallback_count')}"
            )
    lines.append("")
    lines.append(f"capability matrix: {json.dumps(matrix, ensure_ascii=False)}")
    _atomic_write_text(path, "\n".join(lines) + "\n")
