"""Tests for faststart artifacts: ops.jsonl, flat summary.json, per-batch sandboxes.csv, run-root summary.csv."""
from __future__ import annotations

import json

import pytest

from bench_core.faststart.artifacts import (
    _sandbox_rows,
    flat_stats_row,
    flat_trial_row,
    write_stats_csv,
    write_summary_csv,
    write_trial_artifacts,
)
from bench_core.faststart.executor import TrialResult
from bench_core.faststart.model import OpResult, Status


def _results():
    return [
        OpResult(
            "create",
            2,
            i,
            -1,
            api_sec=0.1 * (i + 1),
            usable_sec=0.2 * (i + 1),
            usable_source="native",
            probe_count=2,
            probe_sec=0.01,
            status=Status.OK,
            error_type=None,
            error=None,
        )
        for i in range(5)
    ]


def test_write_trial_artifacts_writes_the_batch_trio(tmp_path):
    tr = TrialResult(_results(), 5, 5, 0, 0.0, 0.0, 1.0, True)
    write_trial_artifacts(tmp_path, "create", 2, 5, 0, tr)
    for name in ("ops.jsonl", "summary.json", "sandboxes.csv"):
        assert (tmp_path / name).exists(), name
    summary = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
    # The batch summary is the FULL row (IPC truth): every percentile is there.
    assert summary["attempted"] == 5
    assert summary["api_min"] == pytest.approx(0.1)
    assert summary["api_p50"] == pytest.approx(0.3)
    assert summary["api_p99"] == pytest.approx(0.5)
    assert summary["api_max"] == pytest.approx(0.5)
    assert summary["usable_p50"] == pytest.approx(0.6)
    assert summary["valid"] is True
    # total_sec = the timed window only (phase=1.0; setup/teardown excluded).
    assert summary["total_sec"] == pytest.approx(1.0)


def test_sandbox_rows_join_the_creating_call():
    """Request-origin sandboxes get create/usable timings from their creating
    call; prepare-origin sources carry empty timings (created untimed)."""
    lifetimes = [
        {
            "sandbox_id": "fake-0",
            "origin": "request",
            "created_at": "t0",
            "killed_at": "t1",
            "alive_sec": 1.5,
            "kill_status": "ok",
        },
        {
            "sandbox_id": "fake-src",
            "origin": "prepare",
            "created_at": "t-1",
            "killed_at": "t1",
            "alive_sec": 9.0,
            "kill_status": "ok",
        },
    ]

    class _T:
        id = "fake-0"

    results = [
        OpResult(
            "create",
            1,
            0,
            -1,
            api_sec=0.42,
            usable_sec=0.77,
            usable_source="native",
            probe_count=3,
            probe_sec=0.02,
            status=Status.OK,
            error_type=None,
            error=None,
            wave=0,
            target=_T(),
        )
    ]
    rows = _sandbox_rows(results, lifetimes)
    by_id = {row["sandbox_id"]: row for row in rows}
    created = by_id["fake-0"]
    assert created["create_s"] == 0.42
    assert created["usable_s"] == 0.77
    assert created["alive_s"] == 1.5
    assert created["cold_warm"] == "cold"  # wave 0
    source = by_id["fake-src"]
    assert source["create_s"] is None  # prepare origin: created untimed
    assert source["alive_s"] == 9.0


def test_open_sandboxes_appear_with_kill_status_open(tmp_path):
    lifetimes = [
        {
            "sandbox_id": "fake-9",
            "origin": "request",
            "created_at": "t0",
            "killed_at": None,
            "alive_sec": None,
            "kill_status": "open",
        },
    ]
    write_trial_artifacts(tmp_path, "create", 1, 1, 0, TrialResult(), lifetimes=lifetimes)
    assert "open" in (tmp_path / "sandboxes.csv").read_text(encoding="utf-8")


def test_flat_trial_row_carries_all_calibers():
    summary = {
        "operation": "create",
        "concurrency": 4,
        "requests": 8,
        "repeat": 0,
        "attempted": 8,
        "succeeded": 8,
        "failed": 0,
        "throughput_ops_per_sec": 9.0,
        "probe_count": 16,
        "probe_sec_sum": 0.1,
        "dispose_error_count": 0,
        "usable_native_count": 8,
        "usable_fallback_count": 0,
        "usable_native_fraction": 1.0,
        "sandbox_count": 8,
        "scoped_cleanup": True,
        "leak_risk": False,
        "valid": True,
        "invalid_reason": None,
        "total_sec": 2.0,
        "sec_per_sandbox": 0.25,
        "body_index": 1,
        "trial_id": "create-b1-c4-r8-rep0",
        "api_sec": {"min": 0.1, "p50": 0.2, "p90": 0.3, "p95": 0.35, "p99": 0.4, "avg": 0.22, "max": 0.4},
        "usable_sec": {"p50": 0.5, "p99": 0.9},
        "sandbox_alive_sec": {"p50": 1.0, "p99": 2.0},
    }
    row = flat_trial_row(summary, trial_dir="create/b1/c4/r8/repeat-00")
    keys = list(row)
    # Identity includes body_index/trial_id (two bodies can share everything
    # else), then the slim percentile set with the _s (seconds) suffix.
    assert keys[:7] == [
        "operation",
        "concurrency",
        "requests",
        "repeat",
        "template",
        "body_index",
        "trial_id",
    ]
    assert keys[7:11] == ["api_p50_s", "api_p95_s", "api_p99_s", "api_avg_s"]
    assert "api_min" not in row
    assert "api_min_s" not in row
    assert keys[11:15] == ["usable_p50_s", "usable_p95_s", "usable_p99_s", "usable_avg_s"]
    tps_index = keys.index("tps")
    assert tps_index > keys.index("dispose_avg_s")
    assert keys.index("total_s") > tps_index
    assert row["total_s"] == 2.0
    assert row["s_per_sandbox"] == 0.25
    assert row["api_p50_s"] == 0.2
    assert row["api_p95_s"] == 0.35
    assert row["api_p99_s"] == 0.4
    assert row["tps"] == 9.0
    assert row["usable_p50_s"] == 0.5
    assert row["alive_p99_s"] == 2.0
    assert row["body_index"] == 1
    assert row["trial_id"] == "create-b1-c4-r8-rep0"
    assert row["trial_dir"] == "create/b1/c4/r8/repeat-00"

    stats = flat_stats_row(summary, trial_dir="create/b1/c4/r8/repeat-00")
    assert stats["api_min_s"] == 0.1
    assert stats["api_p90_s"] == 0.3
    assert stats["api_max_s"] == 0.4
    assert stats["usable_p99_s"] == 0.9


def test_write_summary_csv_is_the_overall_summary(tmp_path):
    summary = {
        "operation": "create",
        "concurrency": 2,
        "requests": 5,
        "repeat": 0,
        "attempted": 5,
        "succeeded": 5,
        "failed": 0,
        "api_sec": {"min": 0.1, "p50": 0.3, "p99": 0.5},
        "usable_sec": {"p50": 0.6},
        "sandbox_alive_sec": {"p50": 0.1},
        "throughput_ops_per_sec": 5.0,
        "probe_count": 10,
        "dispose_error_count": 0,
        "usable_fallback_count": 0,
        "usable_native_fraction": 1.0,
        "sandbox_count": 5,
        "valid": True,
        "invalid_reason": None,
        "total_sec": 1.5,
        "sec_per_sandbox": 0.3,
        "body_index": 0,
        "trial_id": "create-b0-c2-r5-rep0",
    }
    write_summary_csv(tmp_path / "summary.csv", [summary], ["create/b0/c2/r5/repeat-00"])
    text = (tmp_path / "summary.csv").read_text(encoding="utf-8")
    header = text.splitlines()[0]
    # The slim overall summary: identity (incl. body/trial id), the _s-suffixed
    # p50/p95/p99/avg per caliber, then tps/counts/window totals/metadata.
    assert "api_p99_s" in text and "alive_p50_s" in text and "trial_dir" in text
    assert "0.5" in text  # usable_p50_s value from the sample summary
    assert header.startswith(
        "operation,concurrency,requests,repeat,template,body_index,trial_id,"
        "api_p50_s,api_p95_s,api_p99_s,api_avg_s,usable_p50_s,usable_p95_s,usable_p99_s,usable_avg_s,"
        "alive_p50_s,alive_p95_s,alive_p99_s,alive_avg_s,dispose_p50_s,dispose_p95_s,dispose_p99_s,dispose_avg_s,"
        "tps,attempted,succeeded,failed,total_s"
    )
    assert "api_min" not in header
    assert header.index("total_s") > header.index("tps")
    assert header.endswith("trial_dir")

    write_stats_csv(tmp_path / "stats.csv", [summary], ["create/b0/c2/r5/repeat-00"])
    stats_header = (tmp_path / "stats.csv").read_text(encoding="utf-8").splitlines()[0]
    assert stats_header.startswith(
        "operation,concurrency,requests,repeat,template,body_index,trial_id,"
        "api_min_s,api_p50_s,api_p90_s,api_p95_s,api_p99_s,api_avg_s,api_max_s"
    )
    assert stats_header.index("total_s") < stats_header.index("trial_dir")
    assert stats_header.endswith("trial_dir")
