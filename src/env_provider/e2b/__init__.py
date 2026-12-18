"""E2B :class:`EnvironmentProvider` adapter.

Wraps :class:`env_provider.e2b.manager.SandboxManager` behind the kernel's
:class:`env_provider.EnvironmentProvider` contract. The manager owns the
E2B SDK handles (``SandboxState.sandbox_obj``); the adapter translates those
into host-agnostic :class:`SandboxInstance` objects and routes ``exec`` calls
back through the manager's handle table -- the kernel never sees an SDK type.

This is the only e2b-specific code the kernel ever loads. It is lazy-imported
by ``bench_core.bench._build_provider`` (and by ``e2b_bench.bench.main``), so
``bench_core`` itself never depends on the e2b SDK -- the layering rule
(kernel must not import provider packages) holds.
"""
from __future__ import annotations

import logging
import threading
from collections.abc import Mapping
from typing import Any

from bench_core.config import KernelConfig
from env_provider import (
    CommandResult,
    CreationMetrics,
    CreateProfile,
    EnvironmentProvider,
    SandboxInstance,
    SandboxStatus,
)
from env_provider._base import BackendSandboxStatus

from .config import Config, numa_node_for_index
from .manager import SandboxManager
from .schemas import SandboxState
from .schemas import SandboxStatus as E2BSandboxStatus

logger = logging.getLogger(__name__)

# e2b SandboxStatus -> kernel SandboxStatus. e2b's PORT_READY / PORT_FAILED are
# workflow-neutralised to READY / READY_FAILED: the kernel report renders the
# workflow-specific label ("port" for browser, "command" for coding), so the
# status name itself stays host-agnostic. Keyed by the enum's value string
# (not by member identity) so the lookup stays correct when the SandboxStatus
# enum class is re-bound across the provider/state module boundary.
_STATUS_MAP: dict[str, SandboxStatus] = {
    E2BSandboxStatus.PENDING.value: SandboxStatus.PENDING,
    E2BSandboxStatus.CREATING.value: SandboxStatus.CREATING,
    E2BSandboxStatus.CREATED.value: SandboxStatus.CREATED,
    E2BSandboxStatus.PORT_READY.value: SandboxStatus.READY,
    E2BSandboxStatus.ACTIVE.value: SandboxStatus.ACTIVE,
    E2BSandboxStatus.FAILED.value: SandboxStatus.FAILED,
    E2BSandboxStatus.PORT_FAILED.value: SandboxStatus.READY_FAILED,
    E2BSandboxStatus.OFFLINE.value: SandboxStatus.OFFLINE,
    E2BSandboxStatus.KILLED.value: SandboxStatus.KILLED,
}


class E2BProvider(EnvironmentProvider):
    """EnvironmentProvider backed by an E2B :class:`SandboxManager`.

    The adapter holds the kernel's :class:`KernelConfig` (shared stress params)
    plus the e2b :class:`Config` (for env-var setup, the IDs-file path, and
    NUMA) plus the stop event. The :class:`SandboxManager` is constructed
    lazily on first use -- so the kernel can run host-side preflight (e.g.
    document scene-recipe validation) and fail before any SDK client is built.
    The kernel never sees the manager or SDK types directly.
    """

    name = "e2b"
    vmm_type = "firecracker"  # E2B sandboxes are Firecracker microVMs

    # --- faststart capability semantics: template-only boot, no checkpoints/clone ---
    supported_profile_fields = frozenset({"template"})
    resources_supported = False
    snapshot_kind = "unknown"
    restore_kind = "unknown"
    clone_kind = "unknown"
    pause_kind = "unknown"
    concurrent_restore_same_snapshot = False

    def __init__(self, kernel_config: KernelConfig, config: Config, stop_event: threading.Event) -> None:
        self._kernel_config = kernel_config
        self._config = config
        self._stop_event = stop_event
        self._manager: SandboxManager | None = None
        # Lazy-init guard: concurrent creates must share ONE manager. Without
        # it a second thread builds a rival manager, overwrites _manager, and
        # the first thread's sandbox states become unreachable (probes then
        # fail with "No E2B handle for sandbox index N").
        self._manager_lock = threading.Lock()

    @property
    def manager(self) -> SandboxManager:
        """The wrapped SandboxManager, constructed on first access.

        Lazy so the kernel's preflight / prepare_env / header-print can run (and
        fail) before any SDK client is built. Tests inject a mock by setting
        ``_manager`` directly.
        """
        if self._manager is None:
            with self._manager_lock:
                if self._manager is None:
                    self._manager = SandboxManager(self._kernel_config, self._config, self._stop_event)
        return self._manager

    # ------------------------------------------------------------------ lifecycle
    def create_all(self, *, templates: dict[int, str | None] | None = None) -> Mapping[int, SandboxInstance]:
        return self._translate(self.manager.create_all(templates=templates))

    def detect_existing(self) -> Mapping[int, SandboxInstance]:
        return self._translate(self.manager.detect_existing())

    def list_sandbox_states(self) -> Mapping[str, int] | None:
        # No manager = nothing was ever created (preflight/cleanup-only runs):
        # building one here would construct the SDK just to poll a monitor series.
        if self._manager is None:
            return None
        return self.manager.list_states()

    def detect_from_ids(self, ids_file: str | None = None) -> Mapping[int, SandboxInstance] | None:
        path = ids_file or self._config.sandbox_ids_file
        if not path:
            return None
        return self._translate(self.manager.detect_from_file(path))

    def check_alive(self, inst: SandboxInstance) -> bool:
        state = self.manager.sandbox_states.get(inst.index)
        if state is None:
            return False
        return self.manager.check_alive(state)

    def cleanup_all(self) -> None:
        # If the manager was never built (e.g. preflight failed before create),
        # there is nothing to tear down.
        if self._manager is None:
            return
        self._manager.cleanup_all()

    def cleanup_existing(self) -> int:
        # Delegate to the manager's list->connect->kill path, which skips the
        # readiness probe (a dead sandbox must not stall teardown on uname).
        return self.manager.cleanup_existing()

    # ------------------------------------------------------------------ setup hooks
    def prepare_env(self) -> None:
        self._config.setup_e2b_env()

    # ------------------------------------------------------------------ command exec
    def exec(
        self,
        inst: SandboxInstance,
        command: str,
        *,
        timeout: int | None = None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
    ) -> CommandResult:
        state = self.manager.sandbox_states.get(inst.index)
        if state is None or state.sandbox_obj is None:
            raise RuntimeError(f"No E2B handle for sandbox index {inst.index}")
        # Only forward kwargs the e2b SDK accepts; user/cwd/env are passed
        # through when the kernel sets them (it currently sets only timeout).
        kwargs: dict[str, Any] = {"user": "root"}
        if timeout is not None:
            kwargs["timeout"] = timeout
        if cwd is not None:
            kwargs["cwd"] = cwd
        if env is not None:
            kwargs["env"] = env
        try:
            result = state.sandbox_obj.commands.run(command, **kwargs)
        except Exception as exc:
            # The E2B SDK raises on command timeout and (for some SDK variants)
            # on nonzero exit, but carries stdout/stderr/exit_code on the
            # exception. Mirror replay-aenv-main's _dispatch_command /
            # result_fields: surface those as a normal CommandResult so the
            # runner records a failed step with partial output and continues,
            # instead of propagating and aborting the slice. A timeout that
            # carries output but no integer exit code is mapped to 124 (the
            # timeout(1) convention) so the runner can bucket it as timed_out.
            stdout = getattr(exc, "stdout", "") or ""
            stderr = getattr(exc, "stderr", "") or ""
            exit_code = None
            for name in ("exit_code", "return_code", "exit_status", "code"):
                value = getattr(exc, name, None)
                if isinstance(value, int):
                    exit_code = value
                    break
            if exit_code is None and not (stdout or stderr):
                raise  # genuine transport error with no command output -> propagate
            if exit_code is None:
                exit_code = 124  # timeout with partial output, no exit code
            return CommandResult(exit_code=exit_code, stdout=stdout, stderr=stderr)
        return CommandResult(
            exit_code=result.exit_code,
            stdout=result.stdout,
            stderr=result.stderr,
        )

    # ------------------------------------------------------------------ id persistence
    def save_ids(self, instances: Mapping[int, SandboxInstance], ids_file: str | None = None) -> None:
        path = ids_file or self._config.sandbox_ids_file
        if not path:
            return
        entries = [(inst.id, inst.template) for inst in instances.values() if inst.ready and inst.id]
        if not entries:
            logger.warning(f"No ready sandbox IDs to save to {path}")
            return
        # Overwrite: each kernel run owns the file (wave-append is a
        # batch-scheduler concern, deferred to a follow-on phase).
        # Persist ``<id>\t<template>`` when a concrete template was bound
        # (multi-template replay); bare ``<id>`` otherwise. detect_from_file
        # recovers the template so affinity routing survives the
        # create->detect boundary (without it, detected sandboxes have
        # template=None and orphan-skip out of every manifest trajectory).
        with open(path, "w") as handle:
            for sid, template in entries:
                if template:
                    handle.write(f"{sid}\t{template}\n")
                else:
                    handle.write(f"{sid}\n")
        logger.info(f"Saved {len(entries)} sandbox IDs to: {path}")

    # ------------------------------------------------------------------ ephemeral (EphemeralCapable)
    def create_one(
        self,
        index: int,
        *,
        profile: CreateProfile | None = None,
        template: str | None = None,
        metadata: dict[str, str] | None = None,
        probe_ready: bool = True,
    ) -> SandboxInstance:
        """Create a single sandbox on demand (exec_ephemeral mode / faststart create).

        Mirrors the single-sandbox path of ``_create_batch_concurrent``: build a
        state, run ``_create_single`` (forwarding ``metadata`` + the resolved
        template), run the base readiness probe unless ``probe_ready=False``
        (faststart probes itself so ``usable_sec`` is not quantized by the
        backend's poll interval), and map the result via ``_apply_ready`` --
        so timing stays consistent with ``create_all``.
        ``profile.template`` wins over the legacy ``template`` kwarg.
        """
        mgr = self.manager
        state = mgr._new_state(index)
        mgr._states[index] = state
        resolved = (profile.template or profile.image) if profile is not None else template
        result = mgr._create_single(state, metadata=metadata, template=resolved)
        label = f"{mgr._noun}{index}"
        if result["success"]:
            mgr._slot_templates[index] = result.get("template")
            if probe_ready:
                ready = mgr._ready_checker().check(mgr._handle_of(state), self._kernel_config.workflow_type, label)
                mgr._apply_ready(state, ready, create_elapsed=result["create_elapsed"])
        else:
            state.creation_metrics.status = BackendSandboxStatus.FAILED
            state.creation_metrics.error_msg = result["error"]
            state.is_alive = False
            raise RuntimeError(f"create_one({index}) failed: {result['error']}")
        return self._to_instance(state)

    def kill_one(self, inst: SandboxInstance) -> None:
        """Tear down a single sandbox (exec_ephemeral mode / faststart dispose).

        On a successful server-side kill the state is marked ``torn_down`` so
        the final ``cleanup_all`` skips it (re-killing an already-dead sandbox
        only yields misleading "not found" warnings). A failed kill leaves the
        flag False so cleanup retries it -- no leak. The handle is kept either
        way for ``check_alive`` / post-mortem diagnostics.
        """
        state = self.manager.sandbox_states.get(inst.index)
        if state is None:
            return  # never created (runner finally-path safety)
        try:
            if self.manager._handle_of(state) is not None:
                self.manager._kill_one(state)
                state.torn_down = True
        finally:
            inst.is_alive = False
            state.is_alive = False

    # ------------------------------------------------------------------ translation
    def _translate(self, states: Mapping[int, SandboxState]) -> dict[int, SandboxInstance]:
        """Translate ``{index: SandboxState}`` -> ``{index: SandboxInstance}``."""
        return {index: self._to_instance(state) for index, state in states.items()}

    def _to_instance(self, state: SandboxState) -> SandboxInstance:
        cm = state.creation_metrics
        sbx_id = ""
        if state.sandbox_obj is not None:
            sbx_id = str(getattr(state.sandbox_obj, "sandbox_id", "") or "")
        status = _STATUS_MAP.get(cm.status.value, SandboxStatus.FAILED)
        # Mirror the manager's own NUMA convention (0-based index into the
        # numa_bind list); informational only -- the real binding happened at
        # creation time inside the manager.
        numa_node = numa_node_for_index(state.sandbox_id - 1, self._config.numa_bind)
        return SandboxInstance(
            id=sbx_id,
            index=state.sandbox_id,
            numa_node=numa_node,
            ready=(status == SandboxStatus.READY),
            is_alive=state.is_alive,
            warmup_done=state.warmup_done,
            creation_metrics=CreationMetrics(
                submit_time=cm.submit_time,
                ready_time=cm.port_ready_time,
                create_elapsed=cm.create_elapsed,
                ready_check_elapsed=cm.port_wait_elapsed,
                total_elapsed=cm.total_elapsed,
                status=status,
                error=cm.error_msg,
                ready_check_error=cm.port_check_error,
            ),
            template=self.manager._slot_templates.get(state.sandbox_id),
        )


def from_config(kernel_config: KernelConfig, config: Config, stop_event: threading.Event) -> E2BProvider:
    """Build an :class:`E2BProvider` from a KernelConfig + e2b Config.

    The SandboxManager is constructed lazily on first use, so this is cheap and
    does not talk to the e2b SDK yet.
    """
    return E2BProvider(kernel_config, config, stop_event)


def build_provider(config: KernelConfig, raw_config: dict) -> E2BProvider:
    """Construct an :class:`E2BProvider` from a raw YAML dict (kernel smoke path).

    ``config`` is the already-built :class:`KernelConfig` (shared stress params
    from :meth:`KernelConfig.from_raw`); the e2b backend Config is rebuilt here
    from the ``e2b:`` block of the same raw dict. Both are passed to the
    provider: the kernel drives ``config``, the manager reads backend knobs
    from the e2b Config.
    """
    stop_event = threading.Event()
    e2b_config = Config.from_raw(raw_config) if raw_config else Config()
    return from_config(config, e2b_config, stop_event)
