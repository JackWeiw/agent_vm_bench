"""Tests for sandboxsched's faststart verbs (create/snapshot/restore/delete/cleanup) — mock manager."""
from __future__ import annotations

import inspect

import pytest

from env_provider import (
    CheckpointCapable,
    CreateProfile,
    EphemeralCapable,
    ScopedCleanupCapable,
)
from env_provider.sandboxsched import SandboxSchedProvider
from env_provider.sandboxsched.manager import SandboxManager


class _FakeState:
    def __init__(self, index):
        from env_provider._base import BackendCreationMetrics

        self.sandbox_id = index
        self.creation_metrics = BackendCreationMetrics()
        self.is_alive = True
        self.warmup_done = False
        self.torn_down = False
        self.sandbox_obj = None


class _FakeHandle:
    id = "sbx-1"

    async def create_snapshot(self, name=None):  # noqa: ARG002
        return type("Info", (), {"id": "snap-1"})()


class _FakeManager:
    """Minimal manager double covering the adapter surface the verbs touch."""

    _noun = "Sandbox"

    def __init__(self):
        self._states = {}
        self._slot_templates = {}
        self.created_kwargs = []
        self.cleanup_calls = []
        self.deleted_snapshots = []
        self.ready_checker_called = False

    @property
    def sandbox_states(self):
        return self._states

    def _new_state(self, index, *, batch_id=-1, external_id=""):  # noqa: ARG002
        return _FakeState(index)

    def _handle_of(self, state):
        return state.sandbox_obj

    def _create_single(self, state, *, metadata=None, template=None, snapshot_id=None, resource=None):
        self.created_kwargs.append(
            {"template": template, "metadata": metadata, "snapshot_id": snapshot_id, "resource": resource}
        )
        state.sandbox_obj = _FakeHandle()
        from env_provider._base import BackendSandboxStatus

        state.creation_metrics.status = BackendSandboxStatus.CREATED
        return {"success": True, "create_elapsed": 0.01, "error": "", "template": template or "default-tpl"}

    def _ready_checker(self):
        self.ready_checker_called = True
        raise AssertionError("probe_ready=False must not run the backend readiness probe")

    def _apply_ready(self, state, ready, *, create_elapsed=None):  # noqa: ARG002
        raise AssertionError("probe_ready=False must not map a readiness result")

    def submit(self, coro):
        return coro  # the fake handle's create_snapshot is a coroutine; drive it here

    def cleanup_managed(self, tags):
        self.cleanup_calls.append(dict(tags))
        return 3

    def delete_snapshot(self, snapshot_id):
        self.deleted_snapshots.append(snapshot_id)


def _provider():
    from bench_core.config import KernelConfig

    provider = SandboxSchedProvider(KernelConfig(total_count=1), type("C", (), {})(), __import__("threading").Event())
    provider._manager = _FakeManager()
    return provider


def test_declares_faststart_capabilities():
    assert issubclass(SandboxSchedProvider, EphemeralCapable)
    assert issubclass(SandboxSchedProvider, CheckpointCapable)
    assert issubclass(SandboxSchedProvider, ScopedCleanupCapable)
    assert SandboxSchedProvider.snapshot_kind == "disk"
    assert SandboxSchedProvider.concurrent_restore_same_snapshot is True


def test_create_one_honors_profile_and_skips_ready_when_probe_ready_false():
    provider = _provider()
    inst = provider.create_one(
        1, profile=CreateProfile(template="img-1", resources={"cpu": "2"}), metadata={"run_id": "r1"}, probe_ready=False
    )
    assert inst.id == "sbx-1"
    fake = provider._manager
    assert fake.created_kwargs[0]["template"] == "img-1"
    assert fake.created_kwargs[0]["resource"] == {"cpu": "2"}
    assert fake.created_kwargs[0]["metadata"] == {"run_id": "r1"}
    assert fake.ready_checker_called is False


def test_create_one_with_probe_ready_true_runs_ready_check():
    provider = _provider()
    fake = provider._manager

    class _ReadyFake(_FakeManager):
        def _ready_checker(self):
            self.ready_checker_called = True

            class _R:
                def check(self, handle, workflow, label):  # noqa: ARG002
                    return {"success": True, "wait_elapsed": 0.1, "error": ""}

            return _R()

        def _apply_ready(self, state, ready, *, create_elapsed=None):  # noqa: ARG002
            pass

    provider._manager = _ReadyFake()
    provider.create_one(1)
    assert provider._manager.ready_checker_called is True


def test_manager_create_single_forwards_snapshot_id_and_none_image():
    """The SDK seam passes snapshot_id with image=None on the restore path."""
    import asyncio

    import env_provider.sandboxsched.manager as mod

    captured: dict = {}

    class _RecordingSandbox:
        @staticmethod
        async def create(image=None, **kwargs):  # noqa: ARG004
            captured["image"] = image
            captured.update(kwargs)

            class _Sbx:
                id = "sbx-9"

            return _Sbx()

    async def _await(coro):
        return await coro

    mgr = SandboxManager.__new__(SandboxManager)  # bypass __init__ (no SDK client)
    mgr.submit = lambda coro: asyncio.run(_await(coro))  # type: ignore[method-assign]
    mgr.config = type(
        "C",
        (),
        {
            "template": "tpl",
            "sandbox_group": "g1",
            "resource": {"cpu": "1"},
            "create_timeout": 10,
            "sandbox_ttl": 10,
            "skip_health_check": False,
            "ready_timeout": 10,
        },
    )()
    mgr._connection = lambda: None  # type: ignore[method-assign]

    original = mod.Sandbox
    mod.Sandbox = _RecordingSandbox
    try:
        result = SandboxManager._create_single(mgr, _FakeState(0), snapshot_id="snap-7")
    finally:
        mod.Sandbox = original
    assert result["success"] is True
    assert captured["image"] is None
    assert captured["snapshot_id"] == "snap-7"


def test_snapshot_returns_info_id():
    import asyncio

    provider = _provider()
    state = _FakeState(1)
    state.sandbox_obj = _FakeHandle()
    provider._manager._states[1] = state

    async def _await(coro):
        return await coro

    provider._manager.submit = lambda coro: asyncio.run(_await(coro))  # type: ignore[method-assign]
    ref = provider.snapshot(type("I", (), {"index": 1})())
    assert ref == "snap-1"


def test_delete_and_cleanup_delegate_to_manager():
    provider = _provider()
    provider.delete_snapshot("snap-9")
    assert provider._manager.deleted_snapshots == ["snap-9"]
    killed = provider.cleanup_managed({"managed_by": "faststart-bench", "run_id": "r1"})
    assert killed == 3
    assert provider._manager.cleanup_calls == [{"managed_by": "faststart-bench", "run_id": "r1"}]


def test_create_one_signature_is_contract_shaped():
    sig = inspect.signature(SandboxSchedProvider.create_one)
    assert "profile" in sig.parameters
    assert "probe_ready" in sig.parameters


def test_create_failure_raises_runtime_error():
    provider = _provider()

    class _FailFake(_FakeManager):
        def _create_single(self, state, **kwargs):  # noqa: ARG002
            return {"success": False, "create_elapsed": 0.0, "error": "boom", "template": None}

    provider._manager = _FailFake()
    with pytest.raises(RuntimeError, match="create_one\\(1\\) failed"):
        provider.create_one(1, probe_ready=False)
