"""Tests for the faststart operation table and capability derivation."""
from __future__ import annotations

from bench_core.faststart.model import (
    OPERATIONS,
    VERB_CAPABILITY,
    OpRequest,
    Verb,
    Workload,
    requires,
)
from env_provider import CheckpointCapable, CloneCapable, EphemeralCapable, LifecycleCapable, RollbackCapable


def test_operation_table_has_eight_operations() -> None:
    assert set(OPERATIONS) == {
        "create",
        "multi_image",
        "snapshot",
        "restore",
        "rollback",
        "clone",
        "pause",
        "resume",
    }


def test_every_verb_maps_to_a_capability() -> None:
    for op in OPERATIONS.values():
        assert VERB_CAPABILITY[op.verb] is not None


def test_requires_rollback_is_derived_from_source_verb_dispose() -> None:
    caps = set(requires(OPERATIONS["rollback"]))
    assert caps == {EphemeralCapable, CheckpointCapable, RollbackCapable}


def test_requires_clone_is_ephemeral_plus_clone() -> None:
    assert set(requires(OPERATIONS["clone"])) == {EphemeralCapable, CloneCapable}


def test_requires_snapshot_is_ephemeral_plus_checkpoint() -> None:
    assert set(requires(OPERATIONS["snapshot"])) == {EphemeralCapable, CheckpointCapable}


def test_pause_resume_need_lifecycle_and_consume_one_source() -> None:
    for name in ("pause", "resume"):
        op = OPERATIONS[name]
        assert op.source_uses == 1
        assert set(requires(op)) == {EphemeralCapable, LifecycleCapable}


def test_create_and_multi_image_have_no_source() -> None:
    assert OPERATIONS["create"].source_uses is None
    assert OPERATIONS["create"].source.value == "none"
    assert OPERATIONS["multi_image"].schedule.value == "image_waves"


def test_snapshot_disposes_its_checkpoint_but_not_the_source() -> None:
    op = OPERATIONS["snapshot"]
    assert op.verb is Verb.SNAPSHOT
    assert op.dispose.value == "delete_snapshot"
    # Products are kept until the batch teardown by default (in-window recycle
    # would skew the other in-flight measurements).
    assert op.default_recycle is False
    assert op.usable is False


def test_no_operation_recycles_inside_the_timed_window_by_default() -> None:
    for op in OPERATIONS.values():
        assert op.default_recycle is False, op.name


def test_op_request_slot_sentinel() -> None:
    req = OpRequest(index=3)
    assert req.slot == -1


def test_workload_defaults() -> None:
    wl = Workload(concurrency=4)
    assert wl.slots == 0
    assert wl.iterations == 1
    assert wl.recycle is None
    assert wl.verify == "none"
    assert wl.images == ()


def test_image_waves_first_wave_is_one_per_image():
    from bench_core.faststart.model import image_waves

    waves = image_waves(["a", "b"], replicas=2, concurrency=10)
    assert [w[0].replica for w in waves] == [0, 1]
    assert [len(w) for w in waves] == [2, 2]
    # wave 0 is the cold boot of each image; wave 1 fills the second replica.
    assert all(req.wave == 0 for req in waves[0])
    assert all(req.image == "b" for req in waves[0] if req.index == 1)
    assert waves[0][0].batch_in_wave == 0
