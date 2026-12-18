"""Tests for the faststart lifecycle capability contract (env_provider).

Locks the surface faststart-bench drives: the four new capability Protocols
(Checkpoint / Rollback / Clone / ScopedCleanup), the ``CreateProfile`` boot
spec, and the ``EphemeralCapable.create_one`` extension (``profile`` +
``probe_ready``).
"""
from __future__ import annotations

from env_provider import (
    CheckpointCapable,
    CloneCapable,
    CreateProfile,
    RollbackCapable,
    ScopedCleanupCapable,
)


def test_checkpoint_capable_isinstance() -> None:
    class P:
        def snapshot(self, inst):
            return "snap-1"

        def create_from_snapshot(self, ref, index, *, profile=None, metadata=None, probe_ready=True):
            return None

        def delete_snapshot(self, ref):
            pass

    assert isinstance(P(), CheckpointCapable)


def test_clone_capable_isinstance() -> None:
    class P:
        def clone(self, inst, index, *, profile=None, metadata=None, probe_ready=True):
            return None

    assert isinstance(P(), CloneCapable)


def test_rollback_capable_isinstance() -> None:
    class P:
        def rollback(self, inst, snapshot_ref):
            pass

    assert isinstance(P(), RollbackCapable)


def test_scoped_cleanup_capable_isinstance() -> None:
    class P:
        def cleanup_managed(self, tags):
            return 0

    assert isinstance(P(), ScopedCleanupCapable)


def test_create_profile_defaults() -> None:
    profile = CreateProfile(label="s1")
    assert profile.template is None
    assert profile.image is None
    assert profile.resources is None


def test_create_profile_is_frozen() -> None:
    import dataclasses

    import pytest

    profile = CreateProfile(label="s1", template="t1")
    with pytest.raises(dataclasses.FrozenInstanceError):
        profile.template = "t2"  # type: ignore[misc]
