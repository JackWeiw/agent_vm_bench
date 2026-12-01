"""Tests for aenv's faststart surface: profile/probe_ready create_one, no unverified clone."""
from __future__ import annotations

import inspect

from env_provider import CloneCapable, CreateProfile, EphemeralCapable, LifecycleCapable
from env_provider.aenv import AenvProvider


def test_create_one_signature_is_contract_shaped():
    sig = inspect.signature(AenvProvider.create_one)
    assert "profile" in sig.parameters
    assert "probe_ready" in sig.parameters
    assert "metadata" in sig.parameters


def test_capabilities_are_ephemeral_plus_lifecycle_only():
    """aenv has no verified checkpoint/clone SDK surface: only pause/resume + ephemeral."""
    assert issubclass(AenvProvider, EphemeralCapable)
    assert issubclass(AenvProvider, LifecycleCapable)
    assert not issubclass(AenvProvider, CloneCapable)
    assert AenvProvider.snapshot_kind == "unknown"
    # The E2B SDK ships no snapshot/fork API in the installed surface; clone is
    # only declared once a real fork method is confirmed on a host with the SDK.
    assert not hasattr(AenvProvider, "clone")
    assert not hasattr(AenvProvider, "snapshot")


def test_semantics_default_template_boot():
    assert AenvProvider.supported_profile_fields == frozenset({"template"})


def test_probe_ready_false_skips_backend_readiness():
    """With probe_ready=False the provider must not run the workflow readiness probe."""

    class _ReadyProbeRecorder:
        calls = 0

        def __init__(self, provider):
            self.provider = provider

        def __call__(self):
            type(self).calls += 1
            raise AssertionError("probe_ready=False must not reach the backend readiness probe")

    import env_provider.aenv as mod

    provider = AenvProvider.__new__(AenvProvider)  # bypass __init__: no SDK/config needed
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
            return getattr(state, "sandbox_obj", None)

        def _create_single(self, state, *, metadata=None, template=None):  # noqa: ARG002
            from env_provider._base import BackendSandboxStatus

            state.sandbox_obj = type("H", (), {"sandbox_id": "sbx-1"})()
            state.creation_metrics.status = BackendSandboxStatus.CREATED
            return {"success": True, "create_elapsed": 0.01, "error": "", "template": template}

        def _ready_checker(self):
            recorded.append(1)
            raise AssertionError("readiness probe must be skipped when probe_ready=False")

        def _apply_ready(self, state, ready, *, create_elapsed=None):  # noqa: ARG002
            raise AssertionError("readiness mapping must be skipped when probe_ready=False")

    provider._manager = _FakeManager()
    provider._kernel_config = type("K", (), {"workflow_type": "coding", "cleanup_only": False, "numa_bind": None})()
    provider._config = type("C", (), {"pin_cpus": None, "ccl_bind": False, "numa_bind": None})()
    inst = provider.create_one(1, profile=CreateProfile(template="t1"), probe_ready=False)
    assert inst.template == "t1"
    assert not recorded
