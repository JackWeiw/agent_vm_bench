"""Tests for the faststart CLI: dry-run, estimate, preflight, isolation, --run-trial."""
from __future__ import annotations

import csv
import json

from bench_core.faststart.cli import build_arg_parser, main


def _suite(tmp_path, operations=None):
    suite = tmp_path / "suite.yaml"
    suite.write_text(
        f"""
provider: fake
fake: {{template: t1}}
operations:
{operations or "  create: {concurrency: [1, 2], requests: [3]}"}
""",
        encoding="utf-8",
    )
    return suite


def test_dry_run_writes_plan_without_provider_calls(tmp_path):
    suite = _suite(tmp_path)
    out = tmp_path / "out"
    rc = main(["--suite", str(suite), "--provider", "fake", "--dry-run", "--output-root", str(out)])
    assert rc == 0
    assert (out / "plan.json").exists()
    plan = json.loads((out / "plan.json").read_text(encoding="utf-8"))
    assert len(plan) == 2  # 2 concurrency points x 1 requests
    assert (out / "report.txt").exists()
    report = (out / "report.txt").read_text(encoding="utf-8")
    matrix = json.loads(report.split("capability matrix: ", 1)[1])
    assert matrix["create"]["supported"] is True
    assert "EphemeralCapable" in matrix["create"]["required_capabilities"]


def test_estimate_returns_before_any_provider_call(tmp_path):
    suite = _suite(tmp_path)
    out = tmp_path / "out-est"
    rc = main(["--suite", str(suite), "--provider", "fake", "--estimate", "--output-root", str(out)])
    assert rc == 0
    assert (out / "plan.json").exists()
    assert not (out / "summary.csv").exists()


def test_max_live_guard_fails_fast(tmp_path):
    suite = _suite(tmp_path)
    rc = main(["--suite", str(suite), "--provider", "fake", "--estimate", "--max-live", "1"])
    assert rc == 2


def test_strict_rejects_unsupported_operation(tmp_path):
    # e2b (mocked SDK) does not satisfy CheckpointCapable -> snapshot unsupported.
    suite = tmp_path / "suite.yaml"
    suite.write_text(
        "provider: e2b\n" "e2b: {template: t1}\n" "operations:\n  snapshot: {concurrency: [1]}\n",
        encoding="utf-8",
    )
    rc = main(["--suite", str(suite), "--provider", "e2b", "--dry-run", "--strict"])
    assert rc == 2


def test_non_strict_skips_unsupported_operation(tmp_path):
    # e2b (mocked SDK) satisfies EphemeralCapable -> create runs in a real
    # subprocess child (auto isolation). Without the e2b SDK the provider's
    # import mock returns mock_sandbox_id, the verbs fail fast, and every
    # request errors immediately: the child still runs end to end, writes its
    # own summary, and the trial lands invalid (CI-honest).
    suite = tmp_path / "suite.yaml"
    suite.write_text(
        """
provider: e2b
readiness: {interval_start_ms: 5, interval_max_ms: 20, timeout_sec: 1}
timeouts: {request_sec: 5, trial_sec: 30, teardown_sec: 5, interrupt_grace_sec: 1, child_startup_sec: 10}
e2b: {template: t1}
operations:
  create: {concurrency: [1], requests: [2]}
""",
        encoding="utf-8",
    )
    out = tmp_path / "out-skip"
    rc = main(["--suite", str(suite), "--output-root", str(out)])
    assert rc == 1
    assert (out / "summary.csv").exists()
    # The child must have actually run (not exited 0 silently): a real summary
    # exists under the trial dir with the fast-fail error classification.
    summaries = [p for p in out.rglob("summary.json")]
    assert summaries, "process-isolated child must write its own summary.json"
    summary = json.loads(summaries[0].read_text(encoding="utf-8"))
    assert summary["attempted"] == 2
    assert summary["succeeded"] == 0
    assert summary["sandbox_count"] == 0  # mock guard: nothing was created
    assert summary["failed"] == 2  # per-request error detail lives in ops.jsonl


def test_child_payload_carries_boot_resources():
    from bench_core.faststart.child import _boot_for

    boot = _boot_for({"template": "t", "image": "img", "resources": {"cpu": "2"}})
    assert boot.template == "t"
    assert boot.image == "img"
    assert boot.resources == {"cpu": "2"}


def test_run_trial_child_writes_summary(tmp_path):
    trial = tmp_path / "trial.json"
    trial.write_text(
        json.dumps(
            {
                "operation": "create",
                "concurrency": 1,
                "slots": 0,
                "requests": 2,
                "repeat": 0,
            }
        ),
        encoding="utf-8",
    )
    rc = main(["--run-trial", str(trial), "--provider", "fake"])
    assert rc == 0
    summary = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
    assert summary["succeeded"] == 2
    assert summary["sandbox_count"] == 2
    assert (tmp_path / "sandboxes.csv").exists()
    sandboxes = list(csv.DictReader(open(tmp_path / "sandboxes.csv", encoding="utf-8")))
    assert len(sandboxes) == 2
    assert all(entry["alive_s"] not in (None, "") for entry in sandboxes)


def test_full_fake_run_writes_all_artifacts(tmp_path):
    suite = _suite(tmp_path, operations="  create: {concurrency: [1], requests: [2]}")
    out = tmp_path / "out-full"
    rc = main(["--suite", str(suite), "--provider", "fake", "--output-root", str(out)])
    assert rc == 0
    for name in ("summary.csv", "stats.csv", "sandboxes.csv", "report.txt", "plan.json"):
        assert (out / name).exists(), name
    ops = list((out / "create").rglob("ops.jsonl"))
    assert len(ops) == 1
    header = (out / "summary.csv").read_text(encoding="utf-8").splitlines()[0]
    assert "valid" in header and "api_p99_s" in header


def test_help_mentions_faststart_knobs():
    help_text = build_arg_parser().format_help()
    assert "--estimate" in help_text
    assert "--verify-stateful" in help_text
    assert "--dangerous-cleanup-all" in help_text
    assert "--max-live" in help_text


def test_public_build_provider_exists():
    from bench_core.bench import build_provider, _build_provider

    assert callable(build_provider)
    assert _build_provider is build_provider


def test_provider_builds_through_public_builder():
    from bench_core.bench import build_provider
    from bench_core.config import KernelConfig
    from env_provider.fake import FakeProvider

    provider = build_provider("fake", KernelConfig(total_count=2), {})
    assert isinstance(provider, FakeProvider)


def test_build_provider_exports_provider_env(tmp_path, monkeypatch):
    """Review C1 regression pin: _build_provider must run the provider's
    prepare_env() (the bench kernel does), or the SDK env vars -- credentials
    and endpoints from the suite's base_config -- never reach the SDK."""
    import os

    from bench_core.faststart.cli import _build_provider
    from bench_core.faststart.config import SuiteConfig

    base = tmp_path / "base.yaml"
    base.write_text(
        'aenv:\n  template: t1\n  env:\n    E2B_API_URL: "http://marker-host:1234"\n',
        encoding="utf-8",
    )
    suite = SuiteConfig(provider="aenv", base_config=str(base))
    monkeypatch.delenv("E2B_API_URL", raising=False)
    provider = _build_provider("aenv", suite)
    assert provider is not None
    assert os.environ.get("E2B_API_URL") == "http://marker-host:1234"


def test_suite_inline_provider_block_reaches_the_provider(tmp_path, monkeypatch):
    """The self-contained suite form: the provider block lives directly in the
    suite YAML and reaches the provider (no base_config file needed)."""
    import os

    from bench_core.faststart.cli import _build_provider
    from bench_core.faststart.config import load_suite

    suite_yaml = tmp_path / "suite.yaml"
    suite_yaml.write_text(
        'provider: aenv\naenv:\n  template: t1\n  env:\n    E2B_API_URL: "http://inline-host:1234"\n',
        encoding="utf-8",
    )
    suite = load_suite(suite_yaml)
    monkeypatch.delenv("E2B_API_URL", raising=False)
    _build_provider("aenv", suite)
    assert os.environ.get("E2B_API_URL") == "http://inline-host:1234"


def test_base_config_resolves_relative_to_suite(tmp_path, monkeypatch):
    """Review I4: a relative base_config resolves against the suite's directory,
    not the driver's CWD (mirrors image_list_file)."""
    import os

    from bench_core.faststart.cli import _build_provider
    from bench_core.faststart.config import SuiteConfig

    (tmp_path / "base.yaml").write_text(
        'aenv:\n  template: t1\n  env:\n    E2B_API_URL: "http://rel-host:1234"\n',
        encoding="utf-8",
    )
    suite = SuiteConfig(provider="aenv", base_config="base.yaml", path=tmp_path / "suite.yaml")
    monkeypatch.delenv("E2B_API_URL", raising=False)
    monkeypatch.chdir(tmp_path.parent)  # NOT the suite's directory
    _build_provider("aenv", suite)
    assert os.environ.get("E2B_API_URL") == "http://rel-host:1234"


def test_shipped_suites_dry_run_clean(tmp_path):
    """Review T3: every shipped suite x its provider must plan cleanly. Dry-run
    never constructs a provider, so this costs nothing and catches suite rot
    (placeholder drift, renamed config keys, unsupported boot fields)."""
    from bench_core.faststart.cli import main

    for suite, provider in (
        ("config/faststart/smoke.yaml", "fake"),
        ("config/faststart/suite.yaml", "fake"),
        ("config/faststart/suite.yaml", "aenv"),
    ):
        out = tmp_path / (suite.replace("/", "_") + "_" + provider)
        rc = main(["--suite", suite, "--provider", provider, "--dry-run", "--output-root", str(out)])
        assert rc == 0, f"{suite} x {provider} dry-run failed"
        assert (out / "plan.json").exists()


def test_provider_override_rederives_boot_from_that_block(tmp_path):
    """The shipped suite defaults to fake; --provider X must derive the boot
    spec from X's block (docker here: image), not keep fake's template."""
    suite = tmp_path / "suite.yaml"
    suite.write_text(
        "provider: fake\n"
        "fake: {template: fake-tpl}\n"
        "docker: {image: 'busybox:latest'}\n"
        "operations:\n  create: {concurrency: [1], requests: [1]}\n",
        encoding="utf-8",
    )
    out = tmp_path / "out"
    rc = main(["--suite", str(suite), "--provider", "docker", "--dry-run", "--output-root", str(out)])
    assert rc == 0


def test_boot_spec_derives_from_provider_block(tmp_path, monkeypatch):
    """The boot template comes from the selected provider block (there is no
    profiles section)."""
    import os

    from bench_core.faststart.cli import _build_provider
    from bench_core.faststart.config import load_suite

    suite_yaml = tmp_path / "suite.yaml"
    suite_yaml.write_text(
        'provider: aenv\naenv:\n  template: derived-tpl\n  env:\n    E2B_API_URL: "http://derived:1234"\n'
        "operations:\n  create: {concurrency: [1], requests: [1]}\n",
        encoding="utf-8",
    )
    suite = load_suite(suite_yaml)
    assert suite.boot.template == "derived-tpl"
    monkeypatch.delenv("E2B_API_URL", raising=False)
    _build_provider("aenv", suite)
    assert os.environ.get("E2B_API_URL") == "http://derived:1234"


def test_profiles_section_is_rejected(tmp_path):
    """A leftover profiles section fails fast with a pointer to the new shape."""
    import pytest

    from bench_core.faststart.config import load_suite

    suite_yaml = tmp_path / "suite.yaml"
    suite_yaml.write_text(
        "provider: fake\n"
        "fake: {template: t1}\n"
        "profiles: {s1: {template: t1}}\n"
        "operations:\n  create: {concurrency: [1], requests: [1]}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="no longer supported"):
        load_suite(suite_yaml)


def test_aenv_go_inherits_the_aenv_template(tmp_path):
    """aenv-go inherits the aenv block key-by-key; an empty aenv_go block must
    still boot from the aenv template."""
    from bench_core.faststart.config import load_suite

    suite_yaml = tmp_path / "suite.yaml"
    suite_yaml.write_text(
        "provider: aenv-go\n"
        'aenv: {template: "inherited-tpl"}\n'
        "aenv_go: {}\n"
        "operations:\n  create: {concurrency: [1], requests: [1]}\n",
        encoding="utf-8",
    )
    suite = load_suite(suite_yaml)
    assert suite.boot.template == "inherited-tpl"


def test_aenv_go_template_override_in_its_own_block(tmp_path):
    """An explicit template in aenv_go: overrides the inherited aenv one."""
    from bench_core.faststart.config import load_suite

    suite_yaml = tmp_path / "suite.yaml"
    suite_yaml.write_text(
        "provider: aenv-go\n"
        'aenv: {template: "base-tpl"}\n'
        'aenv_go: {template: "go-tpl"}\n'
        "operations:\n  create: {concurrency: [1], requests: [1]}\n",
        encoding="utf-8",
    )
    suite = load_suite(suite_yaml)
    assert suite.boot.template == "go-tpl"


def test_cooldown_between_trials(tmp_path, monkeypatch):
    """Each trial is followed by a calm-down (recycle churn of the previous
    batch must not skew the next measurement); the duration is configurable
    via cooldown_sec and --cooldown-sec."""
    import time as _time

    from bench_core.faststart.cli import main

    suite = tmp_path / "suite.yaml"
    suite.write_text(
        "provider: fake\n"
        "cooldown_sec: 0.05\n"
        "fake: {template: t1}\n"
        "operations:\n  create: {concurrency: [1, 2], requests: [1]}\n",
        encoding="utf-8",
    )
    out = tmp_path / "out-cd"
    t0 = _time.perf_counter()
    rc = main(["--suite", str(suite), "--provider", "fake", "--output-root", str(out)])
    elapsed = _time.perf_counter() - t0
    assert rc == 0
    # 2 trials -> exactly one inter-trial cooldown (not after the last).
    assert elapsed >= 0.05
    assert elapsed < 0.05 + 5.0


def test_cooldown_sec_must_be_non_negative(tmp_path):
    import pytest

    from bench_core.faststart.config import load_suite, validate_suite

    suite_yaml = tmp_path / "suite.yaml"
    suite_yaml.write_text(
        "provider: fake\ncooldown_sec: -1\nfake: {template: t1}\n"
        "operations:\n  create: {concurrency: [1], requests: [1]}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="cooldown_sec"):
        validate_suite(load_suite(suite_yaml))


def test_templates_axis_reaches_artifacts(tmp_path):
    """The optional template axis pins each trial to one template: the column
    and the per-template trial dirs both show it."""
    suite = tmp_path / "suite.yaml"
    suite.write_text(
        "provider: fake\nfake: {template: t0}\ntemplates: [alpha, beta]\n"
        "operations:\n  create: {concurrency: [1], requests: [1]}\n",
        encoding="utf-8",
    )
    out = tmp_path / "out"
    rc = main(["--suite", str(suite), "--provider", "fake", "--output-root", str(out)])
    assert rc == 0
    rows = list(csv.DictReader(open(out / "summary.csv", encoding="utf-8")))
    assert {row["template"] for row in rows} == {"alpha", "beta"}
    assert (out / "create" / "b0" / "t0").is_dir()
    assert (out / "create" / "b0" / "t1").is_dir()


def test_completed_trials_survive_a_later_crash(tmp_path, monkeypatch):
    """Run-root artifacts are flushed after EVERY trial: a driver crash mid-run
    must leave the already-finished trials in summary.csv/report.txt."""
    from bench_core.faststart import runner as runner_mod

    suite = tmp_path / "suite.yaml"
    suite.write_text(
        "provider: fake\nfake: {template: t1}\n" "operations:\n  create: {concurrency: [1, 2], requests: [1]}\n",
        encoding="utf-8",
    )
    original = runner_mod._run_trial_inprocess
    calls = {"n": 0}

    def flaky(*args, **kwargs):
        if calls["n"]:
            raise RuntimeError("boom")
        calls["n"] += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(runner_mod, "_run_trial_inprocess", flaky)
    out = tmp_path / "out"
    rc = main(["--suite", str(suite), "--provider", "fake", "--output-root", str(out)])
    assert rc == 1
    rows = list(csv.DictReader(open(out / "summary.csv", encoding="utf-8")))
    assert len(rows) == 2
    assert rows[0]["valid"] == "True"  # the finished trial is still there
    assert "driver_error" in (rows[1]["invalid_reason"] or "")
    assert (out / "report.txt").exists()


def test_bench_cli_imports_first_without_a_cycle():
    """The gitcode tree re-exports build_provider from bench_cli through
    bench.__getattr__; importing bench_cli FIRST (its console entry) must not
    hit a partially-initialized-module cycle."""
    import os
    import subprocess
    import sys

    import pytest

    pytest.importorskip("bench_core.bench_cli")
    proc = subprocess.run(
        [sys.executable, "-c", "import bench_core.bench_cli"],
        capture_output=True,
        text=True,
        timeout=60,
        env=dict(os.environ),
    )
    assert proc.returncode == 0, proc.stderr
