"""Tier 0 smoke: the fake provider drives the full suite end to end (no SDK)."""
from __future__ import annotations

from bench_core.faststart.cli import main


def test_fake_smoke_runs_all_operations(tmp_path):
    rc = main(["--suite", "config/faststart/smoke.yaml", "--provider", "fake", "--output-root", str(tmp_path)])
    assert rc == 0
    assert (tmp_path / "trials.csv").exists()
    assert (tmp_path / "suite-summary.csv").exists()
    assert (tmp_path / "multi_image.csv").exists()
    assert (tmp_path / "capability-matrix.json").exists()
    assert (tmp_path / "report.txt").exists()
    # Every one of the 8 operations ran (fake supports them all).
    plan = (tmp_path / "plan.json").read_text(encoding="utf-8")
    for operation in ("create", "multi_image", "snapshot", "restore", "rollback", "clone", "pause", "resume"):
        assert operation in plan, operation
    # Every trial's sandbox got a lifetime record.
    lifetime_files = list(tmp_path.rglob("sandbox-lifetimes.jsonl"))
    assert lifetime_files, "every trial writes a sandbox-lifetimes.jsonl"


def test_fake_smoke_verify_stateful_marks_checks(tmp_path):
    rc = main(
        [
            "--suite",
            "config/faststart/smoke.yaml",
            "--provider",
            "fake",
            "--verify-stateful",
            "--output-root",
            str(tmp_path),
        ]
    )
    # The plain fake echoes commands, so marker reads never match: the stateful
    # checks run and FAIL, strict mode invalidates those trials, and the run
    # exits non-zero (CI-honest) with the reasons in trials.csv / report.txt.
    assert rc == 1
    summaries = (tmp_path / "trials.csv").read_text(encoding="utf-8")
    assert "restore" in summaries


def test_fake_smoke_writes_per_sandbox_tables(tmp_path):
    rc = main(["--suite", "config/faststart/smoke.yaml", "--provider", "fake", "--output-root", str(tmp_path)])
    assert rc == 0
    sandboxes = (tmp_path / "sandboxes.csv").read_text(encoding="utf-8").splitlines()
    # One row per sandbox across the whole run. Sources count too: create 10
    # products; snapshot/rollback/pause/resume 1 source each; restore 1 source
    # + 3 products; clone 1 source + 1 product; multi_image 4 -> 24 rows.
    assert len(sandboxes) == 25  # header + 24 rows
    for column in ("sandbox_id", "create_sec", "usable_sec", "alive_sec", "cold_warm"):
        assert column in sandboxes[0]
    stats_header = (tmp_path / "sandbox-stats.csv").read_text(encoding="utf-8").splitlines()[0]
    for column in ("create_sec_p50", "create_sec_p99", "usable_sec_p99", "alive_sec_p99"):
        assert column in stats_header
    assert len((tmp_path / "sandbox-stats.csv").read_text(encoding="utf-8").splitlines()) == 10  # header + 9 trials
