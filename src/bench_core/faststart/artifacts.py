"""faststart artifacts: two layers, all self-explanatory.

Per batch (trial dir): ``ops.jsonl`` (raw truth, one row per timed call),
``summary.json`` (this batch's FULL row -- every percentile; the parent
projects the run-root summary.csv/stats.csv from it), ``sandboxes.csv``
(this batch's per-sandbox rows).
Run root: ``summary.csv`` (the overall summary, same slim schema),
``stats.csv`` (the full percentile set: min/p50/p90/p95/p99/avg/max),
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
# (column prefix, summary dict key) for the timing calibers. ``api`` is the
# OPERATION's own API call time -- for a create trial it is the creation call,
# for a snapshot trial the snapshot call, and so on for every operation.
# Column names carry no unit; every duration is in seconds.
_CALIBERS = (
    ("api", "api_sec"),  # the operation's own API call (create/snapshot/restore/clone/pause/resume)
    ("usable", "usable_sec"),  # creation -> first probe success (total boot time)
    ("alive", "sandbox_alive_sec"),  # creation -> kill (the sandbox's total execution time)
    ("dispose", "dispose_sec"),  # per-call recycle teardown (delete/kill after the timed window)
)
# The main summary is deliberately slim: identity, then p50/p95/p99/avg per
# caliber, then tps / counts / window totals -- the numbers people scan for.
# The full percentile set (min/p90/max included) lives in stats.csv and
# report.txt, so the main table never forces a 52-column horizontal scroll.
_SUMMARY_PERCENTILES = ("p50", "p95", "p99", "avg")
# Identity covers every axis the planner can pin: a multi-body / template-axis
# trial can share operation+concurrency+requests+repeat+template with another,
# so body_index and trial_id are part of the identity -- never only trial_dir.
_SUMMARY_IDENTITY = (
    "operation",
    "concurrency",
    "requests",
    "repeat",
    "template",
    "body_index",
    "trial_id",
)
SUMMARY_COLUMNS = (
    *_SUMMARY_IDENTITY,
    # Every duration column carries the _s suffix (seconds): pandas/cut/csvcut
    # friendly and consistent between summary.csv, stats.csv and sandboxes.csv.
    *(f"{prefix}_{stat}_s" for prefix, _ in _CALIBERS for stat in _SUMMARY_PERCENTILES),
    "tps",
    "attempted",
    "succeeded",
    "failed",
    "total_s",
    "s_per_sandbox",
    "setup_s",
    "teardown_s",
    "sandbox_count",
    "probe_count",
    "probe_s_sum",
    "dispose_error_count",
    "usable_native_count",
    "usable_fallback_count",
    "usable_native_fraction",
    "scoped_cleanup",
    "leak_risk",
    "valid",
    "invalid_reason",
    "trial_dir",
)
# The full-percentile companion table (one row per trial, same identity).
STATS_COLUMNS = (
    *_SUMMARY_IDENTITY,
    *(f"{prefix}_{stat}_s" for prefix, _ in _CALIBERS for stat in _STAT_KEYS),
    "total_s",
    "warmup_enabled",
    "warmup_concurrency",
    "warmup_requests",
    "warmup_sec",
    "warmup_status",
    "trial_dir",
)


def _flat_stats(summary: dict) -> dict:
    """Flatten the caliber percentile dicts into api_min/... columns.

    Accepts BOTH summary shapes: the in-process aggregate (nested ``api_sec``
    etc.) and the subprocess child's flat ``summary.json`` (which already
    carries ``api_min`` etc. at the top level) -- the latter passes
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


def _full_row(summary: dict, trial_dir: str = "") -> dict:
    """Every field a trial summary carries: metrics + the FULL percentile set.

    This is the IPC truth written to each batch's ``summary.json`` (the
    subprocess child must hand the parent all percentiles, or process-isolated
    trials would lose min/p90/max). Run-root tables are projections of it:
    ``summary.csv`` keeps the slim set, ``stats.csv`` the full set.
    """
    row = {
        "operation": summary.get("operation"),
        "concurrency": summary.get("concurrency"),
        "requests": summary.get("requests"),
        "repeat": summary.get("repeat"),
        "template": summary.get("template"),
        "body_index": summary.get("body_index"),
        "trial_id": summary.get("trial_id"),
        "warmup": summary.get("warmup") or {},
        "total_sec": summary.get("total_sec"),
        "sec_per_sandbox": summary.get("sec_per_sandbox"),
        "tps": summary.get("tps", summary.get("throughput_ops_per_sec")),
        "attempted": summary.get("attempted"),
        "succeeded": summary.get("succeeded"),
        "failed": summary.get("failed"),
        "setup_sec": summary.get("setup_sec"),
        "teardown_sec": summary.get("teardown_sec"),
        "sandbox_count": summary.get("sandbox_count"),
        "probe_count": summary.get("probe_count"),
        "probe_sec_sum": summary.get("probe_sec_sum"),
        "dispose_error_count": summary.get("dispose_error_count"),
        "usable_native_count": summary.get("usable_native_count"),
        "usable_fallback_count": summary.get("usable_fallback_count"),
        "usable_native_fraction": summary.get("usable_native_fraction"),
        "scoped_cleanup": summary.get("scoped_cleanup"),
        "leak_risk": summary.get("leak_risk"),
        "valid": summary.get("valid"),
        "invalid_reason": summary.get("invalid_reason"),
        "trial_dir": trial_dir,
    }
    row.update(_flat_stats(summary))
    return row


def _csv_row(full: dict) -> dict:
    """Map the full row to the CSV naming: ``_s`` suffix, seconds everywhere."""
    row = {key: full.get(key) for key in _SUMMARY_IDENTITY}
    for prefix, _ in _CALIBERS:
        for stat in _STAT_KEYS:
            row[f"{prefix}_{stat}_s"] = full.get(f"{prefix}_{stat}")
    warmup = full.get("warmup") or {}
    row.update(
        {
            "tps": full.get("tps"),
            "attempted": full.get("attempted"),
            "succeeded": full.get("succeeded"),
            "failed": full.get("failed"),
            "total_s": full.get("total_sec"),
            "s_per_sandbox": full.get("sec_per_sandbox"),
            "setup_s": full.get("setup_sec"),
            "teardown_s": full.get("teardown_sec"),
            "sandbox_count": full.get("sandbox_count"),
            "probe_count": full.get("probe_count"),
            "probe_s_sum": full.get("probe_sec_sum"),
            "dispose_error_count": full.get("dispose_error_count"),
            "usable_native_count": full.get("usable_native_count"),
            "usable_fallback_count": full.get("usable_fallback_count"),
            "usable_native_fraction": full.get("usable_native_fraction"),
            "scoped_cleanup": full.get("scoped_cleanup"),
            "leak_risk": full.get("leak_risk"),
            "warmup_enabled": warmup.get("enabled"),
            "warmup_concurrency": warmup.get("concurrency"),
            "warmup_requests": warmup.get("requests"),
            "warmup_sec": warmup.get("sec"),
            "warmup_status": warmup.get("status"),
            "valid": full.get("valid"),
            "invalid_reason": full.get("invalid_reason"),
            "trial_dir": full.get("trial_dir"),
        }
    )
    return row


def flat_trial_row(summary: dict, trial_dir: str = "") -> dict:
    """One slim row per trial (SUMMARY_COLUMNS) for summary.csv / --dry-run.

    Identity (operation/concurrency/requests/repeat/template/body/trial_id),
    then the slim percentile set p50/p95/p99/avg per caliber (all `_s` =
    seconds), then tps / counts / window totals. Full min/p90/max live in
    stats.csv.
    """
    row = _csv_row(_full_row(summary, trial_dir=trial_dir))
    return {key: row.get(key) for key in SUMMARY_COLUMNS}


def flat_stats_row(summary: dict, trial_dir: str = "") -> dict:
    """The full-percentile companion row (STATS_COLUMNS): min/p50/p90/p95/p99/avg/max."""
    row = _csv_row(_full_row(summary, trial_dir=trial_dir))
    return {key: row.get(key) for key in STATS_COLUMNS}


def _op_row(result, *, warmup: bool = False) -> dict:
    return {
        "operation": result.operation,
        "concurrency": result.concurrency,
        "request": result.request,
        "slot": result.slot,
        "warmup": warmup,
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
    template: str | None = None,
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
    measured_lifetimes = [entry for entry in lifetimes if entry.get("origin") != "warmup"]
    first = trials[0] if trials else None
    warmup_results = list(first.warmup_results) if first is not None else []
    warmup = {
        "enabled": bool(first.warmup_enabled) if first is not None else False,
        "requests": first.warmup_requests if first is not None else 0,
        "concurrency": first.warmup_concurrency if first is not None else 0,
        "status": first.warmup_status if first is not None else "disabled",
        "sec": round(first.warmup_sec, 3) if first is not None else 0.0,
        "error": first.warmup_error if first is not None else None,
        "attempted": len(warmup_results),
        "succeeded": sum(1 for r in warmup_results if r.status.value == "ok"),
        "failed": sum(1 for r in warmup_results if r.status.value != "ok"),
    }
    verify_count = sum(1 for r in results if r.verify_status is not VerifyStatus.NONE)
    return {
        "operation": operation,
        "concurrency": concurrency,
        "requests": requests,
        "repeat": repeat,
        "template": template,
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
        "warmup": warmup,
        "sandbox_count": len(measured_lifetimes),
        "sandbox_alive_sec": _lifetime_percentiles(measured_lifetimes),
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
        "sec_per_sandbox": (
            round(trials[0].phase_wall_sec / len(measured_lifetimes), 3) if trials and measured_lifetimes else None
        ),
        "valid": trials[0].valid if trials else False,
        "invalid_reason": trials[0].invalid_reason if trials else None,
    }


def _lifetime_percentiles(lifetimes: list[dict]) -> dict:
    alive = [entry["alive_sec"] for entry in lifetimes if entry.get("alive_sec") is not None]
    return calc_percentiles(alive) if alive else {}


# ---------------------------------------------------------------- per-batch artifacts
def _sandbox_rows(results, lifetimes: list[dict]) -> list[dict]:
    """Join each sandbox's lifetime record with the call that produced it.

    ``create_s`` / ``usable_s`` come from the producing OpResult
    (origin=request|warmup) and are the API time of THAT operation -- create
    for a created sandbox, restore/clone/resume for a restored/cloned/resumed
    one. Prepare-sourced sandboxes (origin=prepare) and warm-up sources
    (origin=warmup_source) were created untimed before the window, so those
    columns stay empty -- ``alive_s`` is always the sandbox's own
    creation->kill window.
    """
    created = {r.sandbox_id: r for r in results if r.sandbox_id}
    rows = []
    for entry in lifetimes:
        sandbox_id = entry.get("sandbox_id", "")
        origin = entry.get("origin")
        creating = created.get(sandbox_id) if origin in ("request", "warmup") else None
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
                "alive_s": entry.get("alive_sec"),
                "create_s": creating.api_sec if creating is not None else None,
                "usable_s": creating.usable_sec if creating is not None else None,
                "probe_count": creating.probe_count if creating is not None else None,
                "op_status": creating.status.value if creating is not None else None,
                "kill_status": entry.get("kill_status"),
            }
        )
    return rows


_SANDBOXES_COLUMNS = [
    # Trial context (filled by the run-root concatenation; blank in a batch's
    # own table where the directory already identifies the trial), then the
    # sandbox identity, its performance columns, and only then timestamps/status.
    "operation",
    "concurrency",
    "repeat",
    "body_index",
    "trial_id",
    "sandbox_id",
    "origin",
    "template",
    "image",
    "replica",
    "wave",
    "cold_warm",
    "create_s",
    "usable_s",
    "alive_s",
    "created_at",
    "killed_at",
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
    template: str | None = None,
    lifetimes: list[dict] | None = None,
    verify_mode: str = "none",
) -> Path:
    """Write this batch's three artifacts: ops.jsonl, summary.json, sandboxes.csv."""
    trial_dir.mkdir(parents=True, exist_ok=True)
    lifetimes = lifetimes if lifetimes is not None else []
    with open(trial_dir / "ops.jsonl", "w", encoding="utf-8") as handle:
        # Warm-up calls come first (they ran first) and are flagged so no
        # downstream consumer mistakes them for measured requests.
        for item in result.warmup_results:
            item.operation = operation
            item.concurrency = result.warmup_concurrency
            handle.write(json.dumps(_op_row(item, warmup=True), ensure_ascii=False) + "\n")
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
        template=template,
        lifetimes=lifetimes,
        verify_mode=verify_mode,
    )
    # The batch summary is the FULL row: the parent rebuilds both the slim
    # summary.csv and the full stats.csv from it, so a process-isolated trial
    # must hand every percentile (min/p90/max) across the child boundary.
    _atomic_write_text(
        trial_dir / "summary.json",
        json.dumps(_full_row(summary), indent=2, ensure_ascii=False) + "\n",
    )
    write_sandboxes_csv(
        trial_dir / "sandboxes.csv", _sandbox_rows(list(result.results) + list(result.warmup_results), lifetimes)
    )
    return trial_dir / "summary.json"


# ---------------------------------------------------------------- run-root artifacts
def write_stats_csv(path: Path, summaries: list[dict], trial_dirs: list[str]) -> None:
    """stats.csv: one row per trial with the FULL percentile set per caliber.

    summary.csv stays slim (p50/p95/p99/avg); this companion keeps min/p90/max
    available in machine-readable form alongside report.txt.
    """
    rows = [flat_stats_row(summary, trial_dir=trial_dir) for summary, trial_dir in zip(summaries, trial_dirs)]
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=STATS_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def write_summary_csv(path: Path, summaries: list[dict], trial_dirs: list[str]) -> None:
    """The run-root overall summary: one flat row per trial (SUMMARY_COLUMNS).

    This is the ONLY summary writer (the runner calls it after every trial), so
    the column schema can never drift between batching and final flush.
    """
    rows = []
    for summary, trial_dir in zip(summaries, trial_dirs):
        rows.append(flat_trial_row(summary, trial_dir=trial_dir))
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=SUMMARY_COLUMNS, extrasaction="ignore")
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
        tps = summary.get("tps", summary.get("throughput_ops_per_sec"))
        lines.append(
            f"{summary['operation']:12} c={summary['concurrency']!s:<4} "
            f"{ok_token} "
            f"tps={tps} valid={summary.get('valid')}"
        )
        # Every operation's own timing set: min / p50 / p90 / p95 / p99 / avg / max for
        #   api    = the operation's API call (create/snapshot/restore/clone/pause/resume call)
        #   usable= creation -> first probe success (create/restore/clone/resume only)
        #   alive = creation -> kill (the sandbox's total execution time)
        #   dispose = the per-call recycle teardown after the timed window
        # Read through the FULL row: process-isolated trials come back as the
        # child's full summary.json (all api_* at top level), in-process ones
        # as the nested aggregate -- _full_row accepts both.
        flat = _full_row(summary)
        stats = []
        for label, prefix in (
            ("api", "api"),
            ("usable", "usable"),
            ("alive", "alive"),
            ("dispose", "dispose"),
        ):
            pct = {stat: flat.get(f"{prefix}_{stat}") for stat in _STAT_KEYS}
            if any(value is not None for value in pct.values()):
                stats.append(
                    f"{label}: min={_fmt_sec(pct.get('min'))} p50={_fmt_sec(pct.get('p50'))} "
                    f"p95={_fmt_sec(pct.get('p95'))} p99={_fmt_sec(pct.get('p99'))} "
                    f"max={_fmt_sec(pct.get('max'))}"
                )
        if flat.get("total_sec") is not None:
            stats.append(
                f"trial: prep={_fmt_sec(flat.get('setup_sec'))}s "
                f"test={_fmt_sec(flat.get('total_sec'))}s teardown={_fmt_sec(flat.get('teardown_sec'))}s "
                f"per_sandbox={_fmt_sec(flat.get('sec_per_sandbox'))}s"
                "  (test = start-to-end of the timed window; prep + cleanup excluded)"
            )
        warm = summary.get("warmup") or {}
        if warm.get("enabled"):
            stats.append(
                f"warmup: {warm.get('status')} {summary['operation']} "
                f"c={warm.get('concurrency')} requests={warm.get('requests')} "
                f"{_fmt_sec(warm.get('sec'))}s (excluded from all measured statistics)"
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
