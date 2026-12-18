"""Tests for FakeProvider's faststart verbs (checkpoint/rollback/clone/pause/cleanup)."""
from __future__ import annotations

from env_provider import CreateProfile
from env_provider.fake import FakeProvider


def test_fake_create_one_honors_profile_and_metadata() -> None:
    p = FakeProvider()
    inst = p.create_one(1, profile=CreateProfile(template="t1"), metadata={"run_id": "r1"}, probe_ready=False)
    assert inst.template == "t1"
    # probe_ready=False: the driver owns readiness probing, so no pre-baked READY.
    assert inst.ready is False
    assert inst.creation_metrics.status.value == "created"
    assert p.metadata_of(1) == {"run_id": "r1"}


def test_fake_snapshot_restore_clone_rollback_pause_resume() -> None:
    p = FakeProvider()
    src = p.create_one(1, profile=CreateProfile(template="t1"))
    ref = p.snapshot(src)
    restored = p.create_from_snapshot(ref, 2)
    clone = p.clone(src, 3)
    p.rollback(src, ref)
    p.pause(src)
    p.resume(src)
    assert restored.id != src.id
    assert clone.id != src.id
    assert p.snapshot_parent[ref] == 1
    assert p.last_action == "resume"


def test_fake_delete_snapshot_removes_ref() -> None:
    p = FakeProvider()
    src = p.create_one(1)
    ref = p.snapshot(src)
    p.delete_snapshot(ref)
    try:
        p.create_from_snapshot(ref, 2)
        raise AssertionError("create_from_snapshot on a deleted ref must raise KeyError")
    except KeyError:
        pass


def test_fake_cleanup_managed_scopes_by_tag() -> None:
    p = FakeProvider()
    p.create_one(1, metadata={"managed_by": "faststart-bench", "run_id": "r1"})
    p.create_one(2, metadata={"managed_by": "other", "run_id": "r1"})
    killed = p.cleanup_managed({"managed_by": "faststart-bench", "run_id": "r1"})
    assert killed == 1
    assert p._instances[1].is_alive is False
    assert p._instances[2].is_alive is True
