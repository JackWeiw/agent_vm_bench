"""Tests for cubesandbox's faststart surface: profile/probe_ready create, no unverified snapshot."""
from __future__ import annotations

import inspect

from env_provider import (
    CheckpointCapable,
    CreateProfile,
    EphemeralCapable,
    LifecycleCapable,
    RollbackCapable,
)
from env_provider.cubesandbox import CubesandboxProvider


def test_declares_only_verified_capabilities():
    """Cube pause/resume is native (LifecycleCapable); snapshot/rollback stay undeclared until
    the SDK surface is confirmed on a host with the extra installed."""
    assert issubclass(CubesandboxProvider, EphemeralCapable)
    assert issubclass(CubesandboxProvider, LifecycleCapable)
    assert not issubclass(CubesandboxProvider, CheckpointCapable)
    assert not issubclass(CubesandboxProvider, RollbackCapable)
    assert not hasattr(CubesandboxProvider, "rollback")
    assert not hasattr(CubesandboxProvider, "snapshot")


def test_create_one_signature_is_contract_shaped():
    sig = inspect.signature(CubesandboxProvider.create_one)
    assert "profile" in sig.parameters
    assert "probe_ready" in sig.parameters


def test_semantics():
    assert CubesandboxProvider.supported_profile_fields == frozenset({"template"})
    assert CubesandboxProvider.pause_kind == "vm_suspend"
    assert CubesandboxProvider.concurrent_restore_same_snapshot is False


def test_probe_ready_false_skips_backend_readiness():
    provider = CubesandboxProvider.__new__(CubesandboxProvider)
    recorded = []

    class _FakeManager:
        _noun = "Sandbox"

        def __init__(self):
            self._states = {}
            self._slot_templates = {}

        @property
        def sandbox_states(self):
            return self._states

        def _new_state(self, index, *, batch_id=-1, external_id=""):  # noqa: ARG002
            from env_provider._base import BackendCreationMetrics

            state = type("S", (), {})()
            state.sandbox_id = index
            state.creation_metrics = BackendCreationMetrics()
            state.is_alive = True
            state.warmup_done = False
            return state

        def _handle_of(self, state):
            return getattr(state, "cube_sandbox", None)

        def _create_single(self, state, *, metadata=None, template=None):  # noqa: ARG002
            from env_provider._base import BackendSandboxStatus

            state.cube_sandbox = type("H", (), {"sandbox_id": "cube-1"})()
            state.creation_metrics.status = BackendSandboxStatus.CREATED
            return {"success": True, "create_elapsed": 0.01, "error": "", "template": template}

        def _ready_checker(self):
            recorded.append(1)
            raise AssertionError("readiness probe must be skipped when probe_ready=False")

        def _apply_ready(self, state, ready, *, create_elapsed=None):  # noqa: ARG002
            raise AssertionError("readiness mapping must be skipped when probe_ready=False")

    provider._manager = _FakeManager()
    provider._kernel_config = type("K", (), {"workflow_type": "coding", "numa_bind": None})()
    inst = provider.create_one(1, profile=CreateProfile(image="img-1"), probe_ready=False)
    assert inst.template == "img-1"
    assert not recorded
