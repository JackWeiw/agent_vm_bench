"""Provider verb adapter: timed capability calls, driver readiness probe, sandbox ledger.

Every faststart call goes through :class:`ProviderVerbs` so the three timing
calibers stay consistent across backends: ``api_sec`` is the provider call
itself (providers are always invoked with ``probe_ready=False`` here),
``usable_sec`` is the first success of the DRIVER's tight readiness probe
(:class:`~bench_core.faststart.model.Readiness`), and dispose/verify time is
measured separately by the executor.

The adapter also owns the **sandbox lifetime ledger**: every sandbox the verbs
create is stamped at creation, and every ``kill`` closes the stamp — so each
sandbox's execution window (created_at / killed_at / alive_sec) is recorded
even when the trial dies mid-flight and teardown only partially succeeds. The
artifacts writer projects the ledger into ``sandbox-lifetimes.jsonl``.
"""
from __future__ import annotations

import logging
import time
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from bench_core.faststart.model import OpResult, Readiness, Status

from env_provider import CreateProfile, SandboxInstance

logger = logging.getLogger(__name__)


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


# Sandbox ids the provider import-fallbacks return when the backend SDK is not
# installed (e2b / sandboxsched / cubesandbox mocks all use "mock_sandbox_id").
# A faststart run against a mock would silently measure nothing -- the create
# "succeeds" instantly and the readiness probe burns its whole budget -- so the
# verbs fail fast with the fix in the message instead.
_MOCK_SANDBOX_ID_PREFIX = "mock_"


def _ensure_real(inst, verb: str) -> None:
    sandbox_id = str(getattr(inst, "id", "") or "")
    if sandbox_id.startswith(_MOCK_SANDBOX_ID_PREFIX):
        raise RuntimeError(
            f"{verb} returned mock sandbox id {sandbox_id!r}: the backend SDK is "
            "not installed, so the provider is running against its import mock "
            "and any measurement would be meaningless. Install the pinned SDK "
            "(e.g. pip install 'e2b==2.46.0' -- the version pin matters, newer "
            "e2b breaks the AENV create shape) and rerun."
        )


class ProviderVerbs:
    """One trial's timed view over a provider (one operation, one boot spec, one tag set).

    ``tags`` are stamped onto every created sandbox as metadata
    (``managed_by`` / ``run_id`` / ``trial_id``) so scoped cleanup can reap
    this trial's resources after a crash.
    """

    def __init__(
        self,
        provider: Any,
        boot: CreateProfile,
        tags: Mapping[str, str],
        readiness: Readiness,
        *,
        operation: str = "",
        run_id: str = "",
        trial_id: str = "",
    ) -> None:
        self.provider = provider
        self.boot = boot
        self.tags = dict(tags)
        self.readiness = readiness
        self.operation = operation
        self.run_id = run_id
        self.trial_id = trial_id
        # Sandbox lifetime ledger: id -> creation stamps, closed by kill().
        # One record per sandbox id: a failed kill keeps the stamps so a
        # teardown retry updates the SAME row instead of appending a duplicate.
        self._created_perf: dict[str, float] = {}
        self._created_wall: dict[str, str] = {}
        self._origin: dict[str, str] = {}
        self._lifetime_index: dict[str, dict] = {}
        self.sandbox_lifetimes: list[dict] = []

    # ------------------------------------------------------------------ ledger
    def record_created(self, inst: SandboxInstance | None, origin: str) -> None:
        """Stamp a sandbox into the lifetime ledger (executor-created verify targets included)."""
        sandbox_id = str(getattr(inst, "id", "") or "") if inst is not None else ""
        if not sandbox_id:
            return
        self._created_perf[sandbox_id] = time.perf_counter()
        self._created_wall[sandbox_id] = _now_iso()
        self._origin[sandbox_id] = origin

    def _record_killed(self, sandbox_id: str, kill_status: str) -> None:
        if not sandbox_id:
            return
        # One row per sandbox id. A failed kill keeps the creation stamps, so a
        # teardown retry recomputes alive_sec from the ORIGINAL creation and
        # updates this same record instead of appending a duplicate row.
        created_perf = self._created_perf.get(sandbox_id)
        created_wall = self._created_wall.get(sandbox_id)
        origin = self._origin.get(sandbox_id, "unknown")
        alive_sec = None if created_perf is None else time.perf_counter() - created_perf
        entry = self._lifetime_index.get(sandbox_id)
        if entry is None:
            entry = {
                "sandbox_id": sandbox_id,
                "operation": self.operation,
                "run_id": self.run_id,
                "trial_id": self.trial_id,
                "origin": origin,
                "created_at": created_wall,
            }
            self._lifetime_index[sandbox_id] = entry
            self.sandbox_lifetimes.append(entry)
        entry.update(
            {
                "origin": origin,
                "created_at": entry.get("created_at") or created_wall,
                "killed_at": _now_iso(),
                "alive_sec": None if alive_sec is None else round(alive_sec, 6),
                "kill_status": kill_status,
            }
        )
        if kill_status == "ok":
            self._created_perf.pop(sandbox_id, None)
            self._created_wall.pop(sandbox_id, None)
            self._origin.pop(sandbox_id, None)

    def lifetimes(self) -> list[dict]:
        """Closed lifetime records; open (never-killed) sandboxes are appended by the caller."""
        return list(self.sandbox_lifetimes)

    def flush_open_lifetimes(self, kill_status: str = "open") -> None:
        """Record sandboxes still open after teardown.

        ``kill_status='open'``: the kill was abandoned with nothing in flight.
        ``kill_status='abandoned'``: teardown timed out while kill workers were
        still running -- the state is genuinely unknown, so it must not
        masquerade as a clean "open" record. Every created sandbox stays
        accounted for, and a record already written for the same id is updated
        in place instead of duplicated.
        """
        for sandbox_id in list(self._created_perf):
            entry = self._lifetime_index.get(sandbox_id)
            if entry is None:
                entry = {
                    "sandbox_id": sandbox_id,
                    "operation": self.operation,
                    "run_id": self.run_id,
                    "trial_id": self.trial_id,
                    "origin": self._origin.get(sandbox_id, "unknown"),
                    "created_at": self._created_wall.get(sandbox_id),
                }
                self._lifetime_index[sandbox_id] = entry
                self.sandbox_lifetimes.append(entry)
            entry.update({"killed_at": None, "alive_sec": None, "kill_status": kill_status})
            self._created_perf.pop(sandbox_id, None)
            self._created_wall.pop(sandbox_id, None)
            self._origin.pop(sandbox_id, None)

    # ------------------------------------------------------------------ probe
    def _probe(self, inst: SandboxInstance, t0: float) -> tuple[float | None, int, float]:
        """Tight readiness loop: exec ``probe_command`` until it exits 0.

        Returns ``(usable_sec_from_t0, probe_count, cumulative_probe_sec)``;
        ``usable_sec`` is ``None`` when the probe budget expires. Probe time is
        recorded, never hidden -- at high concurrency the probe is real load.
        The success rule is exit code only (the default probe ``true`` produces
        no stdout -- requiring output here would burn the whole budget on a
        perfectly healthy sandbox).
        """
        if not self.readiness.enabled:
            return None, 0, 0.0
        interval = self.readiness.interval_start_sec
        count = 0
        spent = 0.0
        while True:
            elapsed = time.perf_counter() - t0
            if elapsed > self.readiness.timeout_sec:
                return None, count, spent
            # Bound the single exec too: a hung exec (docker/SDK network) would
            # otherwise pin the worker past the probe budget.
            remaining = max(1, int(self.readiness.timeout_sec - elapsed))
            started = time.perf_counter()
            try:
                result = self.provider.exec(inst, self.readiness.probe_command, timeout=remaining)
                spent += time.perf_counter() - started
                count += 1
                if result.exit_code == 0:
                    return time.perf_counter() - t0, count, spent
                logger.debug(
                    "probe %d on %s exited %s: %s",
                    count,
                    getattr(inst, "id", "?"),
                    result.exit_code,
                    (result.stderr or "").strip()[:160],
                )
            except Exception as exc:  # noqa: BLE001 -- probe retries any failure
                spent += time.perf_counter() - started
                count += 1
                logger.debug(
                    "probe %d on %s raised %s: %s",
                    count,
                    getattr(inst, "id", "?"),
                    type(exc).__name__,
                    str(exc)[:160],
                )
            time.sleep(interval)
            interval = min(interval * self.readiness.backoff, self.readiness.interval_max_sec)

    # ------------------------------------------------------------------ result
    def _result(
        self,
        request: int,
        slot: int,
        *,
        t0: float,
        api_sec: float,
        inst: SandboxInstance | None = None,
        usable: bool = False,
    ) -> OpResult:
        usable_sec: float | None = None
        probe_count = 0
        probe_sec = 0.0
        status = Status.OK
        error_type: str | None = None
        error: str | None = None
        if usable and inst is not None:
            if self.readiness.enabled:
                usable_sec, probe_count, probe_sec = self._probe(inst, t0)
                if usable_sec is None:
                    status = Status.TIMEOUT
                    error_type = "readiness_probe"
                    error = f"readiness probe did not succeed within {self.readiness.timeout_sec}s"
            # readiness disabled: the caliber is unmeasurable -> fallback, still OK.
        usable_source = "native" if usable_sec is not None else ("fallback" if usable else None)
        return OpResult(
            operation=self.operation,
            template=self.boot.template,
            concurrency=0,
            request=request,
            slot=slot,
            api_sec=api_sec,
            usable_sec=usable_sec,
            usable_source=usable_source,
            probe_count=probe_count,
            probe_sec=probe_sec,
            status=status,
            error_type=error_type,
            error=error,
            target=inst,
        )

    # ------------------------------------------------------------------ verbs
    def create(
        self,
        request: int,
        slot: int = -1,
        *,
        profile: CreateProfile | None = None,
        origin: str = "request",
    ) -> OpResult:
        t0 = time.perf_counter()
        inst = self.provider.create_one(
            request,
            profile=profile or self.boot,
            metadata=self.tags,
            probe_ready=False,
        )
        _ensure_real(inst, "create_one")
        api = time.perf_counter() - t0
        self.record_created(inst, origin)
        return self._result(request, slot, t0=t0, api_sec=api, inst=inst, usable=True)

    def restore(self, request: int, ref: str, slot: int = -1, *, origin: str = "request") -> OpResult:
        t0 = time.perf_counter()
        inst = self.provider.create_from_snapshot(
            ref, request, profile=self.boot, metadata=self.tags, probe_ready=False
        )
        _ensure_real(inst, "create_from_snapshot")
        api = time.perf_counter() - t0
        self.record_created(inst, origin)
        return self._result(request, slot, t0=t0, api_sec=api, inst=inst, usable=True)

    def clone(self, request: int, inst: SandboxInstance, slot: int = -1, *, origin: str = "request") -> OpResult:
        t0 = time.perf_counter()
        clone = self.provider.clone(inst, request, profile=self.boot, metadata=self.tags, probe_ready=False)
        _ensure_real(clone, "clone")
        api = time.perf_counter() - t0
        self.record_created(clone, origin)
        return self._result(request, slot, t0=t0, api_sec=api, inst=clone, usable=True)

    def snapshot(self, request: int, inst: SandboxInstance) -> OpResult:
        t0 = time.perf_counter()
        ref = self.provider.snapshot(inst)
        result = self._result(request, inst.index, t0=t0, api_sec=time.perf_counter() - t0)
        result.target = ref  # type: ignore[assignment]
        return result

    def rollback(self, request: int, inst: SandboxInstance, ref: str) -> OpResult:
        t0 = time.perf_counter()
        self.provider.rollback(inst, ref)
        result = self._result(request, inst.index, t0=t0, api_sec=time.perf_counter() - t0)
        result.target = inst
        return result

    def pause(self, request: int, inst: SandboxInstance) -> OpResult:
        t0 = time.perf_counter()
        self.provider.pause(inst)
        result = self._result(request, inst.index, t0=t0, api_sec=time.perf_counter() - t0)
        result.target = inst
        return result

    def resume(self, request: int, inst: SandboxInstance) -> OpResult:
        t0 = time.perf_counter()
        self.provider.resume(inst)
        result = self._result(request, inst.index, t0=t0, api_sec=time.perf_counter() - t0, inst=inst, usable=True)
        result.target = inst
        return result

    def kill(self, inst: SandboxInstance) -> None:
        """Kill a sandbox and close its lifetime record; errors propagate (teardown owns retries)."""
        sandbox_id = str(getattr(inst, "id", "") or "")
        kill_status = "ok"
        try:
            self.provider.kill_one(inst)
        except Exception:
            kill_status = "error"
            raise
        finally:
            self._record_killed(sandbox_id, kill_status)

    def delete_snapshot(self, ref: str) -> None:
        self.provider.delete_snapshot(ref)

    def cleanup_managed(self) -> int:
        """Scoped cleanup of this trial's resources (0 when the provider cannot scope)."""
        cleanup = getattr(self.provider, "cleanup_managed", None)
        return cleanup(self.tags) if cleanup else 0
