"""In-memory :class:`EnvironmentProvider` -- the ``--provider fake`` smoke path
and a reference double for kernel unit tests.

``FakeProvider`` lets the benchmark kernel be exercised end-to-end with no e2b
or docker backend. Instances live in a dict; ``exec`` returns a canned
:class:`CommandResult` (echoing the command's last token by default, or a
caller-configured result for a given command). It is intentionally simple --
production providers wrap real SDKs; this one wraps nothing, so it doubles as
the minimal template for adding a new provider submodule alongside this one.
"""
from __future__ import annotations

from collections.abc import Mapping

from env_provider import (
    CommandResult,
    CreationMetrics,
    CreateProfile,
    EnvironmentProvider,
    SandboxInstance,
    SandboxStatus,
)


class FakeProvider(EnvironmentProvider):
    """A fake sandbox backend for tests.

    Parameters
    ----------
    count:
        Number of instances ``create_all`` materialises.
    exec_results:
        Optional map from command string to the :class:`CommandResult` to
        return for that exact command. Unmatched commands echo their last
        token on stdout with exit code 0.
    """

    name = "fake"

    # --- faststart capability semantics (the fake implements everything) ---
    supported_profile_fields = frozenset({"template", "image", "resources"})
    resources_supported = True
    snapshot_kind = "memory"
    restore_kind = "memory"
    clone_kind = "cow"
    pause_kind = "vm_suspend"
    concurrent_restore_same_snapshot = True

    def __init__(
        self,
        count: int = 2,
        *,
        exec_results: Mapping[str, CommandResult] | None = None,
    ) -> None:
        self._count = count
        self._exec_results: dict[str, CommandResult] = dict(exec_results or {})
        self._instances: dict[int, SandboxInstance] = {}
        self._meta_log: dict[int, dict[str, str] | None] = {}
        self.cleanup_called = False
        self.prepare_env_calls = 0
        self.prepare_calls = 0
        self.save_ids_calls = 0
        # --- faststart verb bookkeeping ---
        self.snapshot_parent: dict[str, int] = {}  # snapshot ref -> source index
        self._snapshots: dict[str, int] = {}  # live snapshot refs
        self._snapshot_seq = 0
        self.last_action = ""  # last lifecycle verb applied (rollback/pause/resume)
        self.dispose_calls = 0

    def metadata_of(self, index: int) -> dict[str, str] | None:
        """The metadata a test / driver tagged ``create_one`` with (or None)."""
        return self._meta_log.get(index)

    # --- lifecycle ---
    def create_all(self, *, templates: dict[int, str | None] | None = None) -> dict[int, SandboxInstance]:
        self._instances = {
            i: SandboxInstance(
                id=f"fake-{i}",
                index=i,
                ready=True,
                is_alive=True,
                creation_metrics=CreationMetrics(status=SandboxStatus.READY),
                template=templates.get(i) if templates else None,
            )
            for i in range(self._count)
        }
        return dict(self._instances)

    def detect_existing(self) -> dict[int, SandboxInstance]:
        return dict(self._instances)

    def check_alive(self, inst: SandboxInstance) -> bool:
        return inst.is_alive

    def cleanup_all(self) -> None:
        self.cleanup_called = True
        for inst in self._instances.values():
            inst.is_alive = False

    # --- ephemeral lifecycle (exec_ephemeral mode; EphemeralCapable) ---
    def create_one(
        self,
        index: int,
        *,
        profile: CreateProfile | None = None,
        template: str | None = None,
        metadata: dict[str, str] | None = None,
        probe_ready: bool = True,
    ) -> SandboxInstance:
        """Create a single in-memory sandbox on demand.

        ``profile.template or profile.image`` resolves the concrete template so
        faststart profiles flow through unchanged. ``probe_ready=False`` returns
        immediately with a CREATED (not READY) instance: the faststart driver
        owns readiness probing, so the fake must not pre-bake it.
        """
        resolved = (profile.template or profile.image) if profile is not None else template
        self._meta_log[index] = dict(metadata) if metadata else None
        inst = SandboxInstance(
            id=f"fake-{index}",
            index=index,
            ready=probe_ready,
            is_alive=True,
            creation_metrics=CreationMetrics(
                create_elapsed=0.001,
                total_elapsed=0.002 if probe_ready else 0.0,
                status=SandboxStatus.READY if probe_ready else SandboxStatus.CREATED,
            ),
            template=resolved,
        )
        self._instances[index] = inst
        return inst

    def kill_one(self, inst: SandboxInstance) -> None:
        """Tear down a single sandbox (exec_ephemeral mode). No-op if never created.

        Faithful to a real EphemeralCapable provider (aenv ``__init__.py:281``):
        flip the passed ``inst`` dead, not just the stored handle. The replay
        runner discards ``create_one``'s return value and passes its OWN slot
        state (``self.state`` -- a distinct object from the handle ``create_one``
        stored) to ``kill_one``; stats_collector / ``check_alive`` read
        ``is_alive`` off that passed instance, so a provider that only mutates
        its internal copy leaves the runner's slot reporting alive on a dead
        sandbox. (The 2026-10-16 N384 multiplier regression shipped because an
        earlier loop guard then gated between-trajectory continuation on that
        stale ``is_alive``; the runner now gates on ``consecutive_failures``
        via ``_slot_continuable`` -- but the fake must still model the real
        contract so the gap shows up in tests, not just in production.)
        """
        self.dispose_calls += 1
        existing = self._instances.get(inst.index)
        if existing is None:
            return  # never created (aenv returns early here too; no inst mutation)
        existing.is_alive = False
        inst.is_alive = False

    # --- checkpoint lifecycle (CheckpointCapable) ---
    def snapshot(self, inst: SandboxInstance) -> str:
        """Take a checkpoint of a running sandbox; the source keeps running."""
        self._snapshot_seq += 1
        ref = f"snap-{inst.index}-{self._snapshot_seq}"
        self._snapshots[ref] = inst.index
        self.snapshot_parent[ref] = inst.index
        return ref

    def create_from_snapshot(
        self,
        snapshot_ref: str,
        index: int,
        *,
        profile: CreateProfile | None = None,
        metadata: dict[str, str] | None = None,
        probe_ready: bool = True,
    ) -> SandboxInstance:
        """Restore a checkpoint into a NEW sandbox (the source is untouched)."""
        if snapshot_ref not in self._snapshots:
            raise KeyError(snapshot_ref)
        return self.create_one(index, profile=profile, metadata=metadata, probe_ready=probe_ready)

    def delete_snapshot(self, snapshot_ref: str) -> None:
        self._snapshots.pop(snapshot_ref, None)

    def clone(
        self,
        inst: SandboxInstance,
        index: int,
        *,
        profile: CreateProfile | None = None,
        metadata: dict[str, str] | None = None,
        probe_ready: bool = True,
    ) -> SandboxInstance:
        """Fork a running sandbox into a new one."""
        return self.create_one(index, profile=profile, metadata=metadata, probe_ready=probe_ready)

    # --- in-place revert / suspend (RollbackCapable / LifecycleCapable) ---
    def rollback(self, inst: SandboxInstance, snapshot_ref: str) -> None:
        if snapshot_ref not in self._snapshots:
            raise KeyError(snapshot_ref)
        self.last_action = "rollback"

    def pause(self, inst: SandboxInstance) -> None:
        inst.ready = False
        self.last_action = "pause"

    def resume(self, inst: SandboxInstance) -> None:
        inst.ready = True
        self.last_action = "resume"

    # --- scoped cleanup (ScopedCleanupCapable) ---
    def cleanup_managed(self, tags) -> int:
        """Kill only the instances whose stored metadata matches every tag."""
        killed = 0
        for index, meta in list(self._meta_log.items()):
            if meta and all(meta.get(key) == value for key, value in tags.items()):
                inst = self._instances.get(index)
                if inst is not None and inst.is_alive:
                    inst.is_alive = False
                    killed += 1
        return killed

    # --- setup hooks (record calls so tests can assert wiring) ---
    def prepare_env(self) -> None:
        self.prepare_env_calls += 1

    def prepare(self, inst: SandboxInstance) -> None:
        self.prepare_calls += 1

    # --- id persistence (default no-op; tests assert the spine calls it) ---
    def save_ids(self, instances, ids_file=None) -> None:  # type: ignore[override]
        self.save_ids_calls += 1

    # --- command exec ---
    def exec(
        self,
        inst: SandboxInstance,
        command: str,
        *,
        timeout: int | None = None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
    ) -> CommandResult:
        if command in self._exec_results:
            return self._exec_results[command]
        token = command.strip().split()[-1] if command.strip() else ""
        return CommandResult(exit_code=0, stdout=f"{token}\n", stderr="")
