"""Tests for the ProviderVerbs adapter: timing calibers, readiness probe, lifetime ledger."""
from __future__ import annotations

from bench_core.faststart.model import Readiness, Status, VerifyStatus
from bench_core.faststart.verbs import ProviderVerbs
from env_provider import CreateProfile
from env_provider.fake import FakeProvider


def test_create_honors_probe_ready_false_and_ready_probe():
    p = FakeProvider()
    verbs = ProviderVerbs(
        p, CreateProfile(template="t1"), {"managed_by": "faststart-bench"}, Readiness(), operation="create"
    )
    result = verbs.create(1, slot=-1)
    assert result.status is Status.OK
    assert result.api_sec >= 0
    assert result.usable_sec is not None
    assert result.usable_source == "native"
    assert result.operation == "create"
    assert p.metadata_of(1)["managed_by"] == "faststart-bench"
    # probe_ready=False was forwarded: the fake returned a CREATED instance.
    assert p._instances[1].creation_metrics.status.value == "created"


def test_snapshot_returns_ref():
    p = FakeProvider()
    src = p.create_one(1)
    verbs = ProviderVerbs(p, CreateProfile(template="t1"), {}, Readiness())
    result = verbs.snapshot(1, src)
    assert result.status is Status.OK
    assert result.target and str(result.target) in p.snapshot_parent
    assert result.usable_sec is None  # snapshot has no usable caliber


def test_restore_clone_record_lifetimes_on_kill():
    p = FakeProvider()
    src = p.create_one(1)
    ref = p.snapshot(src)
    verbs = ProviderVerbs(p, CreateProfile(template="t1"), {}, Readiness(), operation="restore", run_id="r1")
    restored = verbs.restore(2, ref).target
    cloned = verbs.clone(3, src).target
    verbs.kill(restored)
    verbs.kill(cloned)
    lifetimes = verbs.lifetimes()
    assert {entry["sandbox_id"] for entry in lifetimes} == {restored.id, cloned.id}
    assert all(entry["alive_sec"] is not None and entry["alive_sec"] >= 0 for entry in lifetimes)
    assert all(entry["kill_status"] == "ok" for entry in lifetimes)
    assert all(entry["origin"] == "request" for entry in lifetimes)
    assert lifetimes[0]["run_id"] == "r1"
    # Every created sandbox got a closed record: no open stamps left.
    assert not verbs._created_perf


def test_kill_error_still_closes_lifetime_and_reraises():
    p = FakeProvider()

    def boom(inst):
        raise RuntimeError("kill failed")

    p.kill_one = boom  # type: ignore[method-assign]
    verbs = ProviderVerbs(p, CreateProfile(template="t1"), {}, Readiness(), operation="create")
    inst = verbs.create(1).target
    try:
        verbs.kill(inst)
        raise AssertionError("kill must propagate provider errors")
    except RuntimeError:
        pass
    entry = verbs.lifetimes()[-1]
    assert entry["kill_status"] == "error"
    assert entry["sandbox_id"] == inst.id


def test_prepare_origin_is_recorded():
    p = FakeProvider()
    verbs = ProviderVerbs(p, CreateProfile(template="t1"), {}, Readiness(), operation="pause")
    inst = verbs.create(0, slot=0, origin="prepare").target
    verbs.kill(inst)
    assert verbs.lifetimes()[0]["origin"] == "prepare"


def test_readiness_disabled_marks_fallback():
    p = FakeProvider()
    verbs = ProviderVerbs(p, CreateProfile(template="t1"), {}, Readiness(enabled=False), operation="create")
    result = verbs.create(1)
    assert result.status is Status.OK
    assert result.usable_sec is None
    assert result.usable_source == "fallback"
    assert result.verify_status is VerifyStatus.NONE


def test_cleanup_managed_delegates_when_supported():
    p = FakeProvider()
    verbs = ProviderVerbs(
        p, CreateProfile(template="t1"), {"managed_by": "faststart-bench", "run_id": "r1"}, Readiness()
    )
    verbs.create(1)
    verbs.create(2)
    assert verbs.cleanup_managed() == 2


def test_create_fails_fast_on_mock_sandbox_id():
    """A provider whose backend SDK is missing falls back to its import mock and
    returns mock_sandbox_id instantly -- the run must fail fast with the fix in
    the message instead of silently measuring nothing."""
    p = FakeProvider()
    original = p.create_one

    def mock_create(index, **kwargs):
        inst = original(index, **kwargs)
        inst.id = "mock_sandbox_id"
        return inst

    p.create_one = mock_create  # type: ignore[method-assign]
    verbs = ProviderVerbs(p, CreateProfile(template="t1"), {}, Readiness(), operation="create")
    try:
        verbs.create(1)
        raise AssertionError("mock sandbox id must fail fast")
    except RuntimeError as exc:
        assert "SDK is not installed" in str(exc)


def test_real_ids_pass_the_mock_guard():
    p = FakeProvider()
    verbs = ProviderVerbs(p, CreateProfile(template="t1"), {}, Readiness(), operation="create")
    result = verbs.create(1)
    assert result.status is Status.OK  # fake-1 is not a mock id


def test_probe_bounds_each_exec_with_a_timeout():
    """Every readiness exec gets the remaining probe budget as a timeout, so a
    single hung exec cannot pin the worker past the probe deadline."""

    class RecordingFake(FakeProvider):
        def __init__(self):
            super().__init__()
            self.exec_timeouts = []

        def exec(self, inst, command, **kwargs):
            self.exec_timeouts.append(kwargs.get("timeout"))
            return super().exec(inst, command, **kwargs)

    p = RecordingFake()
    verbs = ProviderVerbs(p, CreateProfile(template="t1"), {}, Readiness(timeout_sec=5), operation="create")
    result = verbs.create(0, slot=-1)
    assert result.status is Status.OK
    assert result.usable_sec is not None
    assert p.exec_timeouts
    assert all(timeout is not None and timeout >= 1 for timeout in p.exec_timeouts)
