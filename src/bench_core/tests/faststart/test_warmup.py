"""Warm-up: per-trial, same-operation pre-phase excluded from measured statistics."""
from __future__ import annotations

import csv
import json

import pytest

from bench_core.faststart.artifacts import aggregate_trials, flat_stats_row, write_report, write_trial_artifacts
from bench_core.faststart.config import expand_plan, load_suite, resolve_warmup, validate_suite
from bench_core.faststart.executor import run_trial
from bench_core.faststart.model import (
    OPERATIONS,
    Readiness,
    Timeouts,
    Verification,
    Warmup,
    Workload,
)
from bench_core.faststart.verbs import ProviderVerbs
from env_provider import CreateProfile
from env_provider.fake import FakeProvider

WARM_INDEX_BASE = 1_000_000


def _verbs(p, operation="create"):
    return ProviderVerbs(
        p, CreateProfile(template="t1"), {"managed_by": "faststart-bench"}, Readiness(), operation=operation
    )


def _suite(tmp_path, warmup_yaml, ops_yaml="  create: {concurrency: [2], requests: [4]}"):
    path = tmp_path / "suite.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "provider: fake\nfake: {template: t1}\n" + (warmup_yaml + "\n" if warmup_yaml else "")
    text += "operations:\n" + ops_yaml + "\n"
    path.write_text(text, encoding="utf-8")
    suite = load_suite(path)
    validate_suite(suite)
    return suite


# --------------------------------------------------------------------- config
def test_warmup_code_default_is_off(tmp_path):
    suite = _suite(tmp_path, "")
    trial = expand_plan(suite)[0]
    assert trial.warmup == Warmup()
    assert trial.warmup.enabled is False


def test_warmup_block_enables_and_resolves_auto(tmp_path):
    suite = _suite(tmp_path, "warmup: {enabled: true, requests: auto, concurrency: auto}")
    trial = expand_plan(suite)[0]  # concurrency 2, requests 4
    assert trial.warmup.enabled is True
    assert trial.warmup.requests == 4
    assert trial.warmup.concurrency == 2


def test_warmup_shorthand_bool_and_zero_requests(tmp_path):
    assert expand_plan(_suite(tmp_path / "a", "warmup: true"))[0].warmup.enabled is True
    # requests: 0 disables even with enabled: true
    suite = _suite(tmp_path / "b", "warmup: {enabled: true, requests: 0}")
    assert expand_plan(suite)[0].warmup.enabled is False


def test_warmup_rejects_unknown_or_invalid_values(tmp_path):
    with pytest.raises(ValueError, match="warmup"):
        _suite(tmp_path / "a", "warmup: {enabled: true, mode: create}")
    with pytest.raises(ValueError, match="warmup.requests"):
        _suite(tmp_path / "b", "warmup: {requests: -1}")
    with pytest.raises(ValueError, match="warmup.concurrency"):
        _suite(tmp_path / "c", "warmup: {concurrency: 0}")


def test_resolve_warmup_auto_and_off():
    base = Warmup(enabled=True, requests="auto", concurrency="auto")
    resolved = resolve_warmup(base, 5, 3)
    assert (resolved.requests, resolved.concurrency) == (5, 3)
    assert resolve_warmup(Warmup(enabled=False), 5, 3).enabled is False
    assert resolve_warmup(Warmup(enabled=True, requests=0), 5, 3).enabled is False


# --------------------------------------------------------------------- executor
def test_create_warmup_runs_same_op_and_is_excluded():
    p = FakeProvider()
    verbs = _verbs(p)
    wl = Workload(concurrency=2, slots=0, requests=4)
    result = run_trial(
        OPERATIONS["create"], wl, verbs, Timeouts(trial_sec=10), Readiness(), Verification(), Warmup(True, 2, 2)
    )
    assert result.valid is True
    assert result.warmup_status == "ok"
    assert len(result.warmup_results) == 2
    assert result.attempted == 4  # measured only
    assert result.succeeded == 4
    assert p.dispose_calls >= 2  # warm-up products were recycled immediately
    origins = [entry["origin"] for entry in verbs.lifetimes()]
    assert origins.count("warmup") == 2
    summary = aggregate_trials([result], operation="create", concurrency=2, requests=4, lifetimes=verbs.lifetimes())
    assert summary["warmup"]["enabled"] is True
    assert summary["warmup"]["status"] == "ok"
    assert summary["warmup"]["succeeded"] == 2
    assert summary["sandbox_count"] == 4  # warm-up sandboxes never counted as measured
    assert summary["attempted"] == 4


def test_pause_warmup_uses_dedicated_source_and_keeps_measured_state():
    p = FakeProvider()
    verbs = _verbs(p, "pause")
    wl = Workload(concurrency=1, slots=1, requests=1)
    result = run_trial(
        OPERATIONS["pause"], wl, verbs, Timeouts(trial_sec=10), Readiness(), Verification(), Warmup(True, 1, 1)
    )
    assert result.valid is True
    assert result.warmup_status == "ok"
    assert [r.operation for r in result.warmup_results] == ["pause"]
    origins = [entry["origin"] for entry in verbs.lifetimes()]
    # One throwaway warm-up source + the measured source.
    assert origins.count("warmup_source") == 1
    assert origins.count("prepare") == 1


def test_warmup_failure_skips_every_measured_request():
    p = FakeProvider()
    original = p.create_one

    def failing(index, **kwargs):
        if index >= WARM_INDEX_BASE:
            raise RuntimeError("warmup boom")
        return original(index, **kwargs)

    p.create_one = failing  # type: ignore[method-assign]
    verbs = _verbs(p)
    wl = Workload(concurrency=1, slots=0, requests=3)
    result = run_trial(
        OPERATIONS["create"], wl, verbs, Timeouts(trial_sec=10), Readiness(), Verification(), Warmup(True, 1, 1)
    )
    assert result.valid is False
    assert str(result.invalid_reason).startswith("warmup_failed")
    assert result.warmup_status == "failed"
    assert result.attempted == 0  # no measured request started


def test_multi_image_warmup_round_robins_images():
    p = FakeProvider()
    verbs = _verbs(p)
    wl = Workload(concurrency=2, slots=0, requests=4, images=("a", "b"), replicas=2, flat=True)
    result = run_trial(
        OPERATIONS["multi_image"],
        wl,
        verbs,
        Timeouts(trial_sec=10),
        Readiness(),
        Verification(),
        Warmup(True, 2, 2),
    )
    assert result.valid is True
    assert {r.image for r in result.warmup_results} == {"a", "b"}
    assert result.attempted == 4


def test_disabled_warmup_keeps_legacy_trial_shape():
    p = FakeProvider()
    verbs = _verbs(p)
    wl = Workload(concurrency=1, slots=0, requests=2)
    result = run_trial(OPERATIONS["create"], wl, verbs, Timeouts(trial_sec=10), Readiness(), Verification(), Warmup())
    assert result.warmup_enabled is False
    assert result.warmup_results == []
    assert result.warmup_status == "disabled"
    assert result.attempted == 2


# --------------------------------------------------------------------- artifacts
def test_warmup_artifacts_and_stats_columns(tmp_path):
    p = FakeProvider()
    verbs = _verbs(p)
    wl = Workload(concurrency=2, slots=0, requests=4)
    result = run_trial(
        OPERATIONS["create"], wl, verbs, Timeouts(trial_sec=10), Readiness(), Verification(), Warmup(True, 2, 2)
    )
    write_trial_artifacts(tmp_path, "create", 2, 4, 0, result, template="t1", lifetimes=verbs.lifetimes())
    rows = [json.loads(line) for line in (tmp_path / "ops.jsonl").read_text(encoding="utf-8").splitlines()]
    assert sum(1 for row in rows if row["warmup"]) == 2
    assert sum(1 for row in rows if not row["warmup"]) == 4
    summary = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
    assert summary["warmup"]["enabled"] is True
    assert summary["warmup"]["requests"] == 2
    assert summary["warmup"]["status"] == "ok"
    stats = flat_stats_row(summary)
    assert stats["warmup_enabled"] is True
    assert stats["warmup_requests"] == 2
    assert stats["warmup_status"] == "ok"
    sandboxes = list(csv.DictReader(open(tmp_path / "sandboxes.csv", encoding="utf-8")))
    assert sum(1 for row in sandboxes if row["origin"] == "warmup") == 2
    assert sum(1 for row in sandboxes if row["origin"] == "request") == 4


def test_report_shows_warmup_line(tmp_path):
    p = FakeProvider()
    verbs = _verbs(p)
    wl = Workload(concurrency=1, slots=0, requests=1)
    result = run_trial(
        OPERATIONS["create"], wl, verbs, Timeouts(trial_sec=10), Readiness(), Verification(), Warmup(True, 1, 1)
    )
    summary = aggregate_trials([result], operation="create", concurrency=1, requests=1, lifetimes=verbs.lifetimes())
    path = tmp_path / "report.txt"
    write_report(path, [summary], {})
    text = path.read_text(encoding="utf-8")
    assert "warmup: ok create" in text
    assert "excluded" in text


# --------------------------------------------------------------------- child / CLI
def test_child_payload_runs_warmup(tmp_path):
    from bench_core.faststart.cli import main

    trial = tmp_path / "trial.json"
    trial.write_text(
        json.dumps(
            {
                "operation": "create",
                "concurrency": 1,
                "slots": 0,
                "requests": 2,
                "repeat": 0,
                "provider": "fake",
                "warmup": {"enabled": True, "requests": 1, "concurrency": 1},
                "timeouts": {"trial_sec": 10},
                "readiness": {"enabled": False},
            }
        ),
        encoding="utf-8",
    )
    assert main(["--run-trial", str(trial), "--provider", "fake"]) == 0
    summary = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
    assert summary["attempted"] == 2  # measured only
    assert summary["warmup"]["enabled"] is True
    assert summary["warmup"]["succeeded"] == 1


def test_cli_warmup_overrides(tmp_path):
    from bench_core.faststart.cli import main

    suite = _suite(tmp_path, "warmup: {enabled: true, requests: 1, concurrency: 1}")

    def plan_for(*extra):
        out = tmp_path / ("out-" + "-".join(extra or ["none"]))
        rc = main(["--suite", str(suite.path), "--provider", "fake", "--dry-run", "--output-root", str(out), *extra])
        assert rc == 0
        return json.loads((out / "plan.json").read_text(encoding="utf-8"))[0]["warmup"]

    assert plan_for("--no-warmup")["enabled"] is False
    tuned = plan_for("--warmup", "3")
    assert tuned["enabled"] is True and tuned["requests"] == 3
    assert plan_for("--warmup", "0")["enabled"] is False
