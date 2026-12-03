"""Tier 0 smoke: the fake provider drives the full suite end to end (no SDK)."""
from __future__ import annotations

from bench_core.faststart.cli import main


def test_fake_smoke_runs_all_operations(tmp_path):
    rc = main(["--suite", "config/faststart/smoke.yaml", "--provider", "fake", "--output-root", str(tmp_path)])
    assert rc == 0
    # The run-root overall summary + every-sandbox table + the two metadata files.
    for name in ("summary.csv", "sandboxes.csv", "report.txt", "plan.json"):
        assert (tmp_path / name).exists(), name
    plan = (tmp_path / "plan.json").read_text(encoding="utf-8")
    for operation in ("create", "multi_image", "snapshot", "restore", "rollback", "clone", "pause", "resume"):
        assert operation in plan, operation
    # Every batch directory carries its own summary + per-sandbox table.
    batch_summaries = list(tmp_path.rglob("summary.json"))
    assert len(batch_summaries) == 9  # 9 trials
    batch_sandbox_tables = [p for p in tmp_path.rglob("sandboxes.csv") if p.parent != tmp_path]
    assert len(batch_sandbox_tables) == 9
    # Every sandbox got a row in its batch table (the run-root table concatenates them).
    total = sum(len(p.read_text(encoding="utf-8").splitlines()) - 1 for p in batch_sandbox_tables)
    assert total == 24  # create 10; snapshot/rollback/pause/resume 1 source each; restore 1+3; clone 1+1; multi 4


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
    # exits non-zero (CI-honest) with the reasons in summary.csv / report.txt.
    assert rc == 1
    summaries = (tmp_path / "summary.csv").read_text(encoding="utf-8")
    assert "restore" in summaries


def test_fake_smoke_writes_per_sandbox_tables(tmp_path):
    rc = main(["--suite", "config/faststart/smoke.yaml", "--provider", "fake", "--output-root", str(tmp_path)])
    assert rc == 0
    # The run-root sandboxes.csv: one row per sandbox across the whole run.
    sandboxes = (tmp_path / "sandboxes.csv").read_text(encoding="utf-8").splitlines()
    assert len(sandboxes) == 25  # header + 24 rows (sources count too)
    for column in ("sandbox_id", "create_s", "usable_s", "alive_s", "cold_warm"):
        assert column in sandboxes[0]
    # The overall summary.csv is slim: p50/p95/p99/avg per caliber.
    stats_header = (tmp_path / "summary.csv").read_text(encoding="utf-8").splitlines()[0]
    for column in ("api_p50_s", "api_p95_s", "api_p99_s", "api_avg_s", "alive_p99_s"):
        assert column in stats_header
    assert "api_min_s" not in stats_header
    assert len((tmp_path / "summary.csv").read_text(encoding="utf-8").splitlines()) == 10  # header + 9 trials
    # stats.csv keeps the full percentile set (min/p90/max included).
    full_header = (tmp_path / "stats.csv").read_text(encoding="utf-8").splitlines()[0]
    for column in (
        "api_min_s",
        "api_p50_s",
        "api_p90_s",
        "api_p95_s",
        "api_p99_s",
        "api_avg_s",
        "api_max_s",
        "total_s",
    ):
        assert column in full_header
