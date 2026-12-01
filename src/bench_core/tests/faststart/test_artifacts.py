"""Tests for faststart artifacts: ops.jsonl, summary, trials CSV, multi-image CSV, lifetimes."""
from __future__ import annotations

import json

import pytest

from bench_core.faststart.artifacts import (
    aggregate_trials,
    write_multi_image_csv,
    write_sandbox_lifetimes,
    write_trial_artifacts,
    write_trials_csv,
)
from bench_core.faststart.executor import TrialResult
from bench_core.faststart.model import OpResult, Status


def _results():
    return [
        OpResult(
            "create",
            "s1",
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


def test_aggregate_trials_computes_percentiles(tmp_path):
    tr = TrialResult(_results(), 5, 5, 0, 0.0, 0.0, 1.0, True)
    write_trial_artifacts(tmp_path, "create", "s1", 2, 5, 0, tr)
    assert (tmp_path / "ops.jsonl").exists()
    assert (tmp_path / "summary.json").exists()
    summary = aggregate_trials([tr])
    assert summary["attempted"] == 5
    assert summary["succeeded"] == 5
    assert summary["api_sec"]["p50"] == pytest.approx(0.3)
    assert summary["usable_sec"]["p99"] == pytest.approx(1.0)
    assert summary["usable_native_fraction"] == 1.0
    assert summary["throughput_ops_per_sec"] == 5.0
    assert summary["probe_count"] == 10


def test_ops_rows_carry_sandbox_ids(tmp_path):
    tr = TrialResult(_results(), 5, 5, 0, 0.0, 0.0, 1.0, True)
    write_trial_artifacts(tmp_path, "create", "s1", 2, 5, 0, tr)
    rows = [json.loads(line) for line in (tmp_path / "ops.jsonl").read_text(encoding="utf-8").splitlines()]
    # OpResult built without a target -> sandbox_id None; the column still exists.
    assert all("sandbox_id" in row for row in rows)
    assert all(row["sandbox_id"] is None for row in rows)


def test_sandbox_lifetimes_written_and_summarized(tmp_path):
    lifetimes = [
        {
            "sandbox_id": "fake-0",
            "origin": "request",
            "created_at": "t0",
            "killed_at": "t1",
            "alive_sec": 1.0,
            "kill_status": "ok",
        },
        {
            "sandbox_id": "fake-1",
            "origin": "prepare",
            "created_at": "t0",
            "killed_at": "t1",
            "alive_sec": 3.0,
            "kill_status": "ok",
        },
        {
            "sandbox_id": "fake-2",
            "origin": "request",
            "created_at": "t0",
            "killed_at": "t1",
            "alive_sec": None,
            "kill_status": "error",
        },
    ]
    tr = TrialResult(_results(), 5, 5, 0, 0.0, 0.0, 1.0, True)
    write_trial_artifacts(tmp_path, "create", "s1", 2, 5, 0, tr, lifetimes=lifetimes)
    assert (tmp_path / "sandbox-lifetimes.jsonl").exists()
    rows = [
        json.loads(line) for line in (tmp_path / "sandbox-lifetimes.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(rows) == 3
    summary = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
    assert summary["sandbox_count"] == 3
    # None alive_sec entries are excluded from the percentiles.
    assert summary["sandbox_alive_sec"]["max"] == 3.0


def test_trials_csv_roundtrip(tmp_path):
    tr = TrialResult(_results(), 5, 5, 0, 0.0, 0.0, 1.0, True)
    summary = aggregate_trials([tr], operation="create", profile="s1", concurrency=2, requests=5)
    write_trials_csv(tmp_path / "trials.csv", [summary])
    text = (tmp_path / "trials.csv").read_text(encoding="utf-8")
    assert "create" in text and "api_p99_sec" in text and "sandbox_count" in text


def test_multi_image_csv_groups_cold_warm(tmp_path):
    rows = [
        {"image": "a", "replica": 0, "wave": 0, "batch_in_wave": 0, "usable_sec": 1.0},
        {"image": "a", "replica": 1, "wave": 1, "batch_in_wave": 0, "usable_sec": 0.5},
    ]
    write_multi_image_csv(tmp_path / "multi_image.csv", rows)
    text = (tmp_path / "multi_image.csv").read_text(encoding="utf-8")
    assert "cold" in text and "warm" in text


def test_report_flags_risky_trials(tmp_path):
    tr = TrialResult(_results(), 5, 5, 0, 0.0, 0.0, 1.0, False, invalid_reason="verification_failed")
    summary = aggregate_trials([tr], operation="restore", profile="s1", concurrency=1, requests=5)
    write_trial_artifacts(tmp_path, "restore", "s1", 1, 5, 0, tr)
    from bench_core.faststart.artifacts import write_report

    write_report(tmp_path / "report.txt", [summary], {"create": {"supported": True}})
    text = (tmp_path / "report.txt").read_text(encoding="utf-8")
    assert "verification_failed" in text


# ------------------------------------------------------------------ per-sandbox tables
def test_sandbox_rows_join_the_creating_call(tmp_path):
    import json as jsonlib

    from bench_core.faststart.artifacts import sandbox_rows_for_trial, write_sandboxes_csv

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
    ops = [
        {
            "operation": "create",
            "sandbox_id": "fake-0",
            "api_sec": 0.42,
            "usable_sec": 0.77,
            "probe_count": 3,
            "probe_sec": 0.02,
            "status": "ok",
            "image": None,
            "replica": None,
            "wave": 0,
        },
    ]
    (tmp_path / "sandbox-lifetimes.jsonl").write_text(
        "".join(jsonlib.dumps(e) + "\n" for e in lifetimes), encoding="utf-8"
    )
    (tmp_path / "ops.jsonl").write_text("".join(jsonlib.dumps(r) + "\n" for r in ops), encoding="utf-8")
    rows = sandbox_rows_for_trial(
        tmp_path, run_id="run-1", trial_id="tid", operation="create", profile="s1", concurrency=1, repeat=0
    )
    assert len(rows) == 2
    by_id = {row["sandbox_id"]: row for row in rows}
    created = by_id["fake-0"]
    assert created["create_sec"] == 0.42
    assert created["usable_sec"] == 0.77
    assert created["alive_sec"] == 1.5
    assert created["cold_warm"] == "cold"  # wave 0
    # prepare-sourced sandbox: creation was untimed -> empty timing columns.
    source = by_id["fake-src"]
    assert source["create_sec"] is None
    assert source["alive_sec"] == 9.0
    write_sandboxes_csv(tmp_path / "sandboxes.csv", rows)
    assert "fake-0" in (tmp_path / "sandboxes.csv").read_text(encoding="utf-8")


def test_sandbox_stats_flatten_percentiles():
    from bench_core.faststart.artifacts import sandbox_stats_rows

    summary = {
        "operation": "create",
        "profile": "s1",
        "concurrency": 4,
        "repeat": 0,
        "sandbox_count": 4,
        "api_sec": {"min": 0.1, "p50": 0.2, "p90": 0.3, "p95": 0.35, "p99": 0.4, "avg": 0.22, "max": 0.4},
        "usable_sec": {"p50": 0.5, "p99": 0.9},
        "sandbox_alive_sec": {"p50": 1.0, "p99": 2.0},
    }
    rows = sandbox_stats_rows([summary])
    row = rows[0]
    assert row["create_sec_p50"] == 0.2
    assert row["create_sec_p99"] == 0.4
    assert row["usable_sec_p50"] == 0.5
    assert row["alive_sec_p99"] == 2.0
    assert row["sandbox_count"] == 4
    # Missing percentile dicts flatten to None cells, not crashes.
    empty = sandbox_stats_rows([{"operation": "x", "profile": "", "concurrency": 1, "repeat": 0, "sandbox_count": 0}])[
        0
    ]
    assert empty["create_sec_p50"] is None
