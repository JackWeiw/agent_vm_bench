"""End-to-end tests for the host-agnostic benchmark spine.

Drives :func:`run_benchmark` with a :class:`FakeProvider` (no e2b/docker needed)
across the four exit shapes: round-robin benchmark, fixed benchmark, create-only,
and warmup-only. Plus the no-ready-sandboxes early exit.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from bench_core.bench import run_benchmark
from bench_core.config import KernelConfig
from bench_core.task_runner.browser import BrowserConfig
from bench_core.task_runner.replay import ReplayConfig
from env_provider import CommandResult, CreationMetrics, EnvironmentProvider, SandboxStatus
from env_provider.fake import FakeProvider

REPLAY_FIXTURES = Path(__file__).parent / "fixtures" / "replay"


class _ExecOnlyProvider(EnvironmentProvider):
    """Exec-only double: the minimal contract surface, no lifecycle verbs.

    FakeProvider implements every faststart verb now, so tests that need a
    deliberately non-capable provider use this one.
    """

    name = "exec-only-double"

    def create_all(self, *, templates=None):
        return {}

    def detect_existing(self):
        return {}

    def check_alive(self, inst):
        return False

    def cleanup_all(self):
        return None

    def exec(self, inst, command, *, timeout=None, cwd=None, env=None):
        return CommandResult()


class _NoReadyProvider(FakeProvider):
    """A FakeProvider whose instances never reach ready state."""

    def create_all(self, *, templates=None):
        instances = super().create_all(templates=templates)
        for inst in instances.values():
            inst.ready = False
            inst.is_alive = False
            inst.creation_metrics = CreationMetrics(status=SandboxStatus.FAILED)
        return instances


class TestRunBenchmarkRoundRobin:
    def test_round_robin_completes_and_writes_report(self, tmp_path):
        config = KernelConfig(
            workflow_type="browser",
            total_count=3,
            benchmark_mode="round_robin",
            round_count=1,
            round_size=2,
            round_interval=0,
            test_duration=60,
            workflow_config=BrowserConfig(browser_urls=["http://x"]),
            output_dir=str(tmp_path),
            filename_prefix="rr",
        )
        provider = FakeProvider(count=3)

        result = run_benchmark(config, provider)

        assert result["filepath"]
        assert os.path.isfile(result["filepath"])
        assert "Performance Report" in result["report"]
        assert "Browser Task Statistics" in result["report"]
        # Sandboxes were created (not detected) -> cleaned up at the end.
        assert provider.cleanup_called is True
        assert provider.prepare_env_calls == 1


class TestRunBenchmarkFixed:
    def test_fixed_mode_completes(self, tmp_path):
        config = KernelConfig(
            workflow_type="browser",
            total_count=2,
            benchmark_mode="fixed",
            test_duration=1,
            workflow_config=BrowserConfig(browser_urls=["http://x"]),
            output_dir=str(tmp_path),
            filename_prefix="fixed",
        )
        provider = FakeProvider(count=2)

        result = run_benchmark(config, provider)

        assert os.path.isfile(result["filepath"])
        assert "Performance Report" in result["report"]
        assert provider.cleanup_called is True


class TestRunBenchmarkCreateOnly:
    def test_create_only_emits_timing_report_and_leaves_running(self, tmp_path):
        config = KernelConfig(
            workflow_type="browser",
            total_count=2,
            create_only=True,
            output_dir=str(tmp_path),
        )
        provider = FakeProvider(count=2)

        result = run_benchmark(config, provider)

        assert result["filepath"] is None
        assert "Creation Timing Report" in result["report"]
        # IDs persisted (provider hook fired once); sandboxes left running.
        assert provider.save_ids_calls == 1
        assert provider.cleanup_called is False


class TestRunBenchmarkWarmupOnly:
    def test_warmup_only_returns_early_and_persists_ids(self, tmp_path):
        config = KernelConfig(
            workflow_type="browser",
            total_count=2,
            warmup_only=True,
            workflow_config=BrowserConfig(warmup_urls=["http://x"], warmup_delay=0, warmup_loops=1),
            output_dir=str(tmp_path),
        )
        provider = FakeProvider(count=2)

        result = run_benchmark(config, provider)

        assert result["filepath"] is None
        assert "Warmup-only" in result["report"]
        assert provider.save_ids_calls == 1
        assert provider.cleanup_called is False


class TestRunBenchmarkCleanup:
    def test_cleanup_only_lists_kills_and_exits(self, tmp_path):
        # Simulate sandboxes left running by a prior --create-only / --detect run.
        config = KernelConfig(
            workflow_type="browser",
            total_count=2,
            cleanup_only=True,
            output_dir=str(tmp_path),
        )
        provider = FakeProvider(count=2)
        provider.create_all()  # populate the instances a prior run left running

        result = run_benchmark(config, provider)

        assert result["filepath"] is None
        assert "tore down 2" in result["report"]
        assert provider.prepare_env_calls == 1
        # The default cleanup_existing detect+kill path fired cleanup_all.
        assert provider.cleanup_called is True
        assert all(not inst.is_alive for inst in provider._instances.values())


class TestRunBenchmarkNoReady:
    def test_no_ready_sandboxes_returns_empty(self, tmp_path):
        config = KernelConfig(
            workflow_type="browser",
            total_count=2,
            output_dir=str(tmp_path),
        )
        provider = _NoReadyProvider(count=2)

        result = run_benchmark(config, provider)

        assert result == {}
        # Never reached the cleanup phase.
        assert provider.cleanup_called is False


def test_build_arg_parser_includes_replay_choice():
    from bench_core.bench import build_arg_parser

    args = build_arg_parser().parse_args(["--workflow-type", "replay"])
    assert args.workflow_type == "replay"


def test_load_config_replay_yaml():
    from bench_core.bench import load_config

    config, raw = load_config("config/common/replay.yaml")
    assert config.workflow_type == "replay"
    assert config.workflow_config.replay_trajectory_dir == "trajectories/swe-bench"
    # replay.yaml ships as the explicit lifecycle 1:1 baseline (aenv default,
    # set explicitly so the same config is unambiguous on any provider).
    assert config.workflow_config.replay_mode == "lifecycle"


class TestRunBenchmarkReplayRoundRobin:
    def test_replay_round_robin_completes_and_writes_report(self, tmp_path):
        config = KernelConfig(
            workflow_type="replay",
            total_count=2,
            benchmark_mode="round_robin",
            round_count=1,
            round_size=2,
            round_interval=0,
            test_duration=60,
            workflow_config=ReplayConfig(
                replay_trajectory_dir=str(REPLAY_FIXTURES),
                replay_mode="exec_only",
                replay_delay_scale=0.0,
            ),
            output_dir=str(tmp_path),
            filename_prefix="rr_replay",
        )
        provider = FakeProvider(count=2)

        result = run_benchmark(config, provider)

        assert result["filepath"]
        assert os.path.isfile(result["filepath"])
        assert "Performance Report" in result["report"]
        assert "Replay Task Statistics" in result["report"]
        assert provider.cleanup_called is True
        assert provider.prepare_env_calls == 1


class TestRunBenchmarkReplayFixed:
    def test_replay_fixed_mode_completes(self, tmp_path):
        config = KernelConfig(
            workflow_type="replay",
            total_count=2,
            benchmark_mode="fixed",
            test_duration=1,
            workflow_config=ReplayConfig(
                replay_trajectory_dir=str(REPLAY_FIXTURES),
                replay_mode="exec_only",
                replay_delay_scale=0.0,
            ),
            output_dir=str(tmp_path),
            filename_prefix="fixed_replay",
        )
        provider = FakeProvider(count=2)

        result = run_benchmark(config, provider)

        assert os.path.isfile(result["filepath"])
        assert "Performance Report" in result["report"]
        assert "Replay Task Statistics" in result["report"]
        assert provider.cleanup_called is True


class _LifecycleCapableFake(FakeProvider):
    """FakeProvider that satisfies LifecycleCapable (pause/resume no-ops)."""

    def pause(self, inst):
        return None

    def resume(self, inst):
        return None


class TestRunBenchmarkReplayLifecycleStartup:
    def test_lifecycle_on_non_capable_provider_raises(self, tmp_path):
        config = KernelConfig(
            workflow_type="replay",
            total_count=1,
            benchmark_mode="fixed",
            test_duration=1,
            workflow_config=ReplayConfig(
                replay_trajectory_dir=str(REPLAY_FIXTURES),
                replay_mode="lifecycle",
                replay_delay_scale=0.0,
            ),
            output_dir=str(tmp_path),
            filename_prefix="lc_fail",
        )
        # FakeProvider implements every faststart verb (pause/resume included)
        # since the faststart contract landed, so the non-capable fixture here
        # is an explicit exec-only double, not the fake.
        provider = _ExecOnlyProvider()
        with pytest.raises(ValueError, match="LifecycleCapable"):
            run_benchmark(config, provider)

    def test_lifecycle_on_capable_fake_resolves_and_runs(self, tmp_path):
        config = KernelConfig(
            workflow_type="replay",
            total_count=1,
            benchmark_mode="fixed",
            test_duration=1,
            workflow_config=ReplayConfig(
                replay_trajectory_dir=str(REPLAY_FIXTURES),
                replay_mode=None,  # sentinel -> resolve to provider default
                replay_delay_scale=0.0,
            ),
            output_dir=str(tmp_path),
            filename_prefix="lc_resolve",
        )
        provider = _LifecycleCapableFake(count=1)
        # default_replay_mode is exec_only (inherited) -> resolves to exec_only,
        # so lifecycle validation passes and the run completes.
        result = run_benchmark(config, provider)
        assert "Replay Task Statistics" in result["report"]
        assert config.workflow_config.replay_mode == "exec_only"  # resolved from provider default


def test_build_arg_parser_includes_aenv_provider():
    from bench_core.bench import build_arg_parser

    args = build_arg_parser().parse_args(["--provider", "aenv"])
    assert args.provider == "aenv"


def test_provider_choices_match_roster():
    """argparse --provider choices derive from _PROVIDERS (no drift): every rostered
    name is accepted, and any other name is rejected."""
    from bench_core.bench import _PROVIDERS, build_arg_parser

    parser = build_arg_parser()
    for name in _PROVIDERS:
        assert parser.parse_args(["--provider", name]).provider == name
    with pytest.raises(SystemExit):
        parser.parse_args(["--provider", "nonexistent"])


def test_capability_hint_lists_capable_providers():
    """_capability_hint names providers implementing the Protocol, not a hardcoded name."""
    from bench_core.bench import _capability_hint
    from env_provider import EphemeralCapable, LifecycleCapable

    lifecycle = _capability_hint(LifecycleCapable)
    assert "aenv" in lifecycle
    # The faststart fake implements pause/resume, so it qualifies; e2b/docker
    # stay exec-only for pause/resume (they gained create_one/kill_one for
    # faststart, not pause/resume).
    assert "fake" in lifecycle
    for exec_only in ("e2b", "docker"):
        assert exec_only not in lifecycle

    ephemeral = _capability_hint(EphemeralCapable)
    assert "aenv" in ephemeral
    assert "fake" in ephemeral  # FakeProvider implements create_one/kill_one
    # e2b/docker implement create_one/kill_one since the faststart contract
    # moved the ephemeral verbs up to E2BProvider (and added docker's).
    assert "e2b" in ephemeral
    assert "docker" in ephemeral


def test_main_exits_nonzero_on_provider_config_error(monkeypatch, tmp_path):
    """A bad backend config (e.g. an invalid pin) must exit 2, not 0.

    Returning an empty mapping from create_all would route into the
    "No sandboxes ready" early exit and look like a successful no-op run.
    """
    from bench_core import bench
    from env_provider import ProviderConfigError

    monkeypatch.setattr("sys.argv", ["bench-core", "--provider", "fake"])
    monkeypatch.setattr(bench, "setup_logging", lambda **kw: None)
    monkeypatch.setattr(
        bench,
        "load_config",
        lambda *a, **kw: (KernelConfig(total_count=1, output_dir=str(tmp_path)), {}),
    )
    monkeypatch.setattr(bench, "_build_provider", lambda *a, **kw: object())

    def _boom(config, provider):  # noqa: ARG001
        raise ProviderConfigError("invalid aenv pin_cpus: bad token")

    monkeypatch.setattr(bench, "run_benchmark", _boom)

    with pytest.raises(SystemExit) as exc:
        bench.main()
    assert exc.value.code == 2


def test_load_config_replay_yaml_has_aenv_block():
    from bench_core.bench import load_config

    config, raw = load_config("config/common/replay.yaml")
    assert "aenv" in raw
    assert raw["aenv"]["env"]["E2B_API_URL"] == "http://127.0.0.1:8000"
    # replay.yaml sets mode explicitly (lifecycle 1:1 baseline).
    assert raw["replay"]["mode"] == "lifecycle"
