"""Docker :class:`EnvironmentProvider` adapter.

Wraps :class:`env_provider.docker.manager.SandboxManager` behind the
kernel's :class:`env_provider.EnvironmentProvider` contract. The manager
owns the Docker SDK handles (``ContainerState.docker_container``); the adapter
translates those into host-agnostic :class:`SandboxInstance` objects and routes
``exec`` calls back through the manager's handle table -- the kernel never sees
an SDK type.

This is the only docker-specific code the kernel ever loads. It is
lazy-imported by ``bench_core.bench._build_provider`` (the
``python -m bench_core --provider docker`` smoke path), so ``bench_core``
itself never depends on the Docker SDK -- the layering rule (kernel must not
import provider packages) holds.

Scope note: this adapter exposes the contract; ``docker_bench.bench``'s own
``run_benchmark`` (the 4-step ``agent-browser`` workflow + QPS report) is
intentionally left intact for now. Routing docker's single-test entry through
the host-agnostic kernel is a deliberate, separately-reviewed follow-up -- the
adapter is the prerequisite, so that migration is a wiring change there, not an
adapter change here.
"""
from __future__ import annotations

import logging
import shlex
import subprocess
import threading
from collections.abc import Mapping
from dataclasses import replace

from bench_core.config import KernelConfig
from env_provider import (
    CommandResult,
    CreationMetrics,
    CreateProfile,
    EnvironmentProvider,
    ProviderConfigError,
    SandboxInstance,
    SandboxStatus,
)
from env_provider._base import BackendSandboxStatus

from .config import Config
from .manager import SandboxManager
from .schemas import ContainerState
from .schemas import ContainerStatus as DockerStatus

logger = logging.getLogger(__name__)

# docker ContainerStatus -> kernel SandboxStatus. docker's PORT_READY /
# PORT_FAILED are workflow-neutralised to READY / READY_FAILED, mirroring the
# e2b adapter: the kernel report renders the workflow-specific label ("port"),
# so the status name itself stays host-agnostic. Keyed by the enum's value
# string (not by member identity) so the lookup stays correct when the
# ContainerStatus enum class is re-bound across the provider/state boundary.
_STATUS_MAP: dict[str, SandboxStatus] = {
    DockerStatus.PENDING.value: SandboxStatus.PENDING,
    DockerStatus.CREATING.value: SandboxStatus.CREATING,
    DockerStatus.CREATED.value: SandboxStatus.CREATED,
    DockerStatus.PORT_READY.value: SandboxStatus.READY,
    DockerStatus.ACTIVE.value: SandboxStatus.ACTIVE,
    DockerStatus.FAILED.value: SandboxStatus.FAILED,
    DockerStatus.PORT_FAILED.value: SandboxStatus.READY_FAILED,
    DockerStatus.OFFLINE.value: SandboxStatus.OFFLINE,
    DockerStatus.KILLED.value: SandboxStatus.KILLED,
}


def _to_text(stream: bytes | str | None) -> str:
    """Normalise a docker SDK exec stream (bytes/str/None) to text."""
    if stream is None:
        return ""
    if isinstance(stream, bytes):
        return stream.decode("utf-8", errors="ignore")
    return stream


class DockerProvider(EnvironmentProvider):
    """EnvironmentProvider backed by a Docker :class:`SandboxManager`.

    The adapter holds the docker :class:`Config` plus the stop event. The
    :class:`SandboxManager` (and its Docker SDK client) is constructed lazily
    on first use -- so the kernel can run host-side preflight and the header
    print before any SDK client is built. The kernel never sees the manager or
    SDK types directly.
    """

    name = "docker"

    # --- faststart capability semantics: the template slot IS the image ref ---
    supported_profile_fields = frozenset({"image"})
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

    @property
    def manager(self) -> SandboxManager:
        """The wrapped SandboxManager, constructed on first access.

        Lazy so the kernel's prepare_env / header-print can run before any SDK
        client is built. Tests inject a mock by setting ``_manager`` directly.
        """
        if self._manager is None:
            self._manager = SandboxManager(self._kernel_config, self._config, self._stop_event)
        return self._manager

    def _require_manager(self) -> SandboxManager:
        """Manager access that turns a bad pin config into a clean config error.

        Manager construction validates the pin (format + host topology); every
        entry point that drives creation must surface that as a typed error so
        the CLI exits non-zero instead of silently doing nothing.
        """
        try:
            return self.manager
        except ValueError as exc:
            raise ProviderConfigError(f"invalid docker pin config: {exc}") from None

    # ------------------------------------------------------------------ lifecycle
    def create_all(self, *, templates: dict[int, str | None] | None = None) -> Mapping[int, SandboxInstance]:
        return self._translate(self._require_manager().create_all(templates=templates))

    def detect_existing(self) -> Mapping[int, SandboxInstance]:
        return self._translate(self._require_manager().detect_existing())

    def check_alive(self, inst: SandboxInstance) -> bool:
        state = self._require_manager().container_states.get(inst.index)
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
        # Delegate to the manager's list->attach->remove path, which skips the
        # readiness probe (a service-down container must not stall teardown on
        # the 300s port wait).
        try:
            mgr = self.manager
        except ValueError as exc:
            # The pin config only shapes CREATION; teardown must still work so
            # a YAML typo cannot trap leftover containers. Retry with the pin
            # cleared -- removing containers does not need it.
            logger.warning("[docker] ignoring invalid pin config for cleanup: %s", exc)
            mgr = SandboxManager(
                self._kernel_config,
                replace(self._config, pin_cpus=None, pin_mems=None),
                self._stop_event,
            )
            self._manager = mgr
        return mgr.cleanup_existing()

    # ------------------------------------------------------------------ setup hooks
    def prepare_env(self) -> None:
        # Docker needs no host-side environment setup (no SDK env vars); the
        # daemon socket is resolved by the SDK from the standard env.
        return None

    def prepare(self, inst: SandboxInstance) -> None:
        """Start the browser backend + clear cache before warmup.

        Only meaningful once docker routes through the kernel (a follow-up);
        the kernel does not call this yet. Implemented for contract compliance
        so the future migration is a wiring change, not an adapter change.
        """
        state = self._require_manager().container_states.get(inst.index)
        if state is None:
            return
        self.manager.clear_browser_cache(state)
        self.manager.start_browser_backend(state)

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
        """Create a single container on demand (faststart create / multi_image).

        Mirrors the single-sandbox path of ``_create_batch_concurrent``: build a
        state, run ``_create_single`` with the resolved image, run the base
        readiness probe unless ``probe_ready=False`` (faststart probes itself),
        and map the result via ``_apply_ready``. ``profile.image`` wins over the
        legacy ``template`` kwarg (docker's template slot is an image ref);
        ``metadata`` is forwarded as container labels for operator visibility.
        """
        mgr = self._require_manager()
        state = mgr._new_state(index)
        mgr._states[index] = state
        resolved = (profile.image or profile.template) if profile is not None else template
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
        """Remove a single container (faststart dispose).

        Same torn_down bookkeeping as the e2b/aenv adapters: a successful kill
        marks the state so cleanup_all skips it; a failed one stays False so
        cleanup retries. The passed instance always flips dead.
        """
        state = self._require_manager().container_states.get(inst.index)
        if state is None:
            return  # never created (finally-path safety)
        try:
            if self.manager._handle_of(state) is not None:
                self.manager._kill_one(state)
                state.torn_down = True
        finally:
            inst.is_alive = False
            state.is_alive = False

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
        state = self._require_manager().container_states.get(inst.index)
        if state is None or state.docker_container is None:
            raise RuntimeError(f"No Docker handle for sandbox index {inst.index}")
        cmd = self._wrap_command(command, cwd=cwd, env=env)
        if timeout is None:
            return self._exec(state, cmd)
        # nsenter exec has a native subprocess timeout; the raised TimeoutError
        # message lets the kernel's runners classify the failure (they catch
        # Exception and match "timed out").
        return self._exec_with_timeout(state, cmd, timeout)

    # ------------------------------------------------------------------ translation
    def _translate(self, states: Mapping[int, ContainerState]) -> dict[int, SandboxInstance]:
        """Translate ``{index: ContainerState}`` -> ``{index: SandboxInstance}``."""
        return {index: self._to_instance(state) for index, state in states.items()}

    def _to_instance(self, state: ContainerState) -> SandboxInstance:
        cm = state.creation_metrics
        status = _STATUS_MAP.get(cm.status.value, SandboxStatus.FAILED)
        # docker's stable identifier is the container name; the numeric
        # container_id is the kernel index. NUMA binding is a host-level
        # concern docker does not apply.
        return SandboxInstance(
            id=state.container_name,
            index=state.container_id,
            numa_node=None,
            ready=(status == SandboxStatus.READY),
            is_alive=state.is_alive,
            warmup_done=state.browser_started,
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
            template=self.manager._slot_templates.get(state.container_id),
        )

    # ------------------------------------------------------------------ internals
    @staticmethod
    def _wrap_command(command: str, *, cwd: str | None, env: dict[str, str] | None) -> str:
        """Wrap a command for cwd/env (docker exec_run has no native kwargs).

        ``env`` prefixes the command itself (so the vars apply to it, not to a
        preceding ``cd``); ``cwd`` runs ``cd`` first so both apply to the
        command. No wrapping when neither is set.
        """
        if cwd is None and not env:
            return command
        env_prefix = " ".join(f"{k}={shlex.quote(v)}" for k, v in (env or {}).items())
        full = f"{env_prefix} {command}".strip()
        if cwd is not None:
            return f"cd {shlex.quote(cwd)} && {full}"
        return full

    def _exec(self, state: ContainerState, command: str) -> CommandResult:
        # nsenter bypass: directly enter the container's namespaces via
        # ``nsenter``, avoiding the ~70ms per-call overhead of ``docker exec``
        # (Docker SDK -> HTTP API -> daemon -> runc -> namespace entry).
        # nsenter uses the kernel ``setns()`` syscall, adding <1ms.
        #
        # nsenter does NOT inherit the container's environment variables (set
        # via Dockerfile ``ENV``), so read them from ``/proc/PID/environ`` and
        # prepend as ``export`` statements. The provider contract is a shell
        # command line (runners rely on ``cd ... && ...``, heredocs, $(...)),
        # so wrap it in ``/bin/sh -c``.
        container = state.docker_container
        container.reload()
        pid = container.attrs["State"]["Pid"]

        # Read container env from /proc/PID/environ (NUL-separated KEY=VAL).
        # This picks up Dockerfile ENV directives (e.g. PYTHONPATH) that
        # docker exec would inject automatically but nsenter does not.
        try:
            with open(f"/proc/{pid}/environ", "rb") as f:
                raw_env = f.read().decode("utf-8", errors="ignore")
            env_vars = [line for line in raw_env.split("\x00") if line.strip()]
            env_prefix = " ".join(f"export {line};" for line in env_vars)
        except OSError:
            env_prefix = ""

        full_command = f"{env_prefix} {command}".strip()
        proc = subprocess.run(
            ["nsenter", "-t", str(pid), "-m", "-u", "-i", "-n", "-p", "/bin/sh", "-c", full_command],
            capture_output=True,
        )
        return CommandResult(
            exit_code=proc.returncode,
            stdout=_to_text(proc.stdout),
            stderr=_to_text(proc.stderr),
        )

    def _exec_with_timeout(self, state: ContainerState, command: str, timeout: int) -> CommandResult:
        # nsenter version: use subprocess.run's native timeout (SIGKILL on
        # timeout). The container-side process may keep running (nsenter
        # cannot interrupt it), same as docker exec.
        container = state.docker_container
        container.reload()
        pid = container.attrs["State"]["Pid"]

        try:
            with open(f"/proc/{pid}/environ", "rb") as f:
                raw_env = f.read().decode("utf-8", errors="ignore")
            env_vars = [line for line in raw_env.split("\x00") if line.strip()]
            env_prefix = " ".join(f"export {line};" for line in env_vars)
        except OSError:
            env_prefix = ""

        full_command = f"{env_prefix} {command}".strip()
        try:
            proc = subprocess.run(
                ["nsenter", "-t", str(pid), "-m", "-u", "-i", "-n", "-p", "/bin/sh", "-c", full_command],
                capture_output=True,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            raise TimeoutError(f"nsenter exec timed out after {timeout}s: {command[:80]}") from None
        return CommandResult(
            exit_code=proc.returncode,
            stdout=_to_text(proc.stdout),
            stderr=_to_text(proc.stderr),
        )


def from_config(kernel_config: KernelConfig, config: Config, stop_event: threading.Event) -> DockerProvider:
    """Build a :class:`DockerProvider` from a KernelConfig + docker Config.

    The SandboxManager is constructed lazily on first use, so this is cheap
    and does not talk to the Docker daemon yet.
    """
    return DockerProvider(kernel_config, config, stop_event)


def build_provider(config: KernelConfig, raw_config: dict) -> DockerProvider:
    """Construct a :class:`DockerProvider` from a raw YAML dict (kernel smoke path).

    ``config`` is the already-built :class:`KernelConfig` (shared stress params
    from :meth:`KernelConfig.from_raw`); the docker backend Config is rebuilt
    here from the ``docker:`` block of the same raw dict. Both are passed to the
    provider: the kernel drives ``config``, the manager reads backend knobs from
    the docker Config.
    """
    stop_event = threading.Event()
    docker_config = Config.from_raw(raw_config) if raw_config else Config()
    return from_config(config, docker_config, stop_event)
