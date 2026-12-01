"""Tests for e2b/docker faststart surface: profile/probe_ready create, docker gains create_one."""
from __future__ import annotations

import inspect

from env_provider import (
    CheckpointCapable,
    CreateProfile,
    EphemeralCapable,
    LifecycleCapable,
)
from env_provider.docker import DockerProvider
from env_provider.e2b import E2BProvider


def test_e2b_create_one_signature_has_profile_and_probe_ready():
    sig = inspect.signature(E2BProvider.create_one)
    assert "profile" in sig.parameters
    assert "probe_ready" in sig.parameters
    assert "template" in E2BProvider.supported_profile_fields


def test_e2b_is_ephemeral_only():
    assert issubclass(E2BProvider, EphemeralCapable)
    assert not issubclass(E2BProvider, CheckpointCapable)
    assert not issubclass(E2BProvider, LifecycleCapable)
    assert E2BProvider.concurrent_restore_same_snapshot is False


def test_docker_is_ephemeral_with_image_profiles():
    assert issubclass(DockerProvider, EphemeralCapable)
    assert not issubclass(DockerProvider, CheckpointCapable)
    assert DockerProvider.supported_profile_fields == frozenset({"image"})
    sig = inspect.signature(DockerProvider.create_one)
    assert "profile" in sig.parameters
    assert "probe_ready" in sig.parameters


def _e2b_with_fake_manager(probe_ready, recorded):
    provider = E2BProvider.__new__(E2BProvider)
    from env_provider._base import BackendCreationMetrics, BackendSandboxStatus

    class _FakeManager:
        _noun = "Sandbox"

        def __init__(self):
            self._states = {}
            self._slot_templates = {}

        @property
        def sandbox_states(self):
            return self._states

        def _new_state(self, index, *, batch_id=-1, external_id=""):  # noqa: ARG002
            state = type("S", (), {})()
            state.sandbox_id = index
            state.creation_metrics = BackendCreationMetrics()
            state.is_alive = True
            state.warmup_done = False
            return state

        def _handle_of(self, state):
            return getattr(state, "sandbox_obj", None)

        def _create_single(self, state, *, metadata=None, template=None):
            state.sandbox_obj = type("H", (), {"sandbox_id": "sbx-1"})()
            state.creation_metrics.status = BackendSandboxStatus.CREATED
            return {"success": True, "create_elapsed": 0.01, "error": "", "template": template}

        def _ready_checker(self):
            recorded.append("ready-check")
            raise AssertionError("probe_ready=False must not run the backend readiness probe")

        def _apply_ready(self, state, ready, *, create_elapsed=None):  # noqa: ARG002
            raise AssertionError("probe_ready=False must not map a readiness result")

    provider._manager = _FakeManager()
    provider._kernel_config = type("K", (), {"workflow_type": "coding", "numa_bind": None})()
    provider._config = type("Cfg", (), {"numa_bind": None})()
    return provider


def test_e2b_probe_ready_false_returns_created_instance():
    recorded: list = []
    provider = _e2b_with_fake_manager(False, recorded)
    inst = provider.create_one(1, profile=CreateProfile(template="t9"), metadata={"run_id": "r1"}, probe_ready=False)
    assert inst.template == "t9"
    assert inst.ready is False  # CREATED, not READY: the driver owns probing
    assert inst.creation_metrics.status.value == "created"
    assert recorded == []


def test_e2b_probe_ready_true_maps_readiness():
    recorded: list = []
    provider = E2BProvider.__new__(E2BProvider)
    from env_provider._base import BackendCreationMetrics, BackendSandboxStatus

    class _FakeManager:
        _noun = "Sandbox"

        def __init__(self):
            self._states = {}
            self._slot_templates = {}

        @property
        def sandbox_states(self):
            return self._states

        def _new_state(self, index, *, batch_id=-1, external_id=""):  # noqa: ARG002
            state = type("S", (), {})()
            state.sandbox_id = index
            state.creation_metrics = BackendCreationMetrics()
            state.is_alive = True
            state.warmup_done = False
            return state

        def _handle_of(self, state):
            return getattr(state, "sandbox_obj", None)

        def _create_single(self, state, *, metadata=None, template=None):  # noqa: ARG002
            state.sandbox_obj = type("H", (), {"sandbox_id": "sbx-1"})()
            state.creation_metrics.status = BackendSandboxStatus.CREATED
            return {"success": True, "create_elapsed": 0.01, "error": "", "template": template}

        def _ready_checker(self):
            class _R:
                def check(self, handle, workflow, label):  # noqa: ARG002
                    return {"success": True, "wait_elapsed": 0.2, "error": ""}

            return _R()

        def _apply_ready(self, state, ready, *, create_elapsed=None):  # noqa: ARG002
            state.creation_metrics.status = BackendSandboxStatus.PORT_READY

    provider._manager = _FakeManager()
    provider._kernel_config = type("K", (), {"workflow_type": "coding", "numa_bind": None})()
    provider._config = type("Cfg", (), {"numa_bind": None})()
    inst = provider.create_one(1)
    assert inst.ready is True
    assert inst.creation_metrics.status.value == "ready"
