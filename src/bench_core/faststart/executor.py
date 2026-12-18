"""Generic trial executor: SourcePool, bounded pump, dispose, opt-in verification.

One executor drives every operation -- it contains no per-operation branches.
The :data:`~bench_core.faststart.model.OPERATIONS` table says what each row
needs (source shape, verb, dispose, hold, schedule); this module turns that
into prepare -> pump -> verify -> teardown around a :class:`SourcePool`, which
owns every resource the trial created and reaps it even on partial failure.

Timelines are kept separate on purpose: ``setup_sec`` / ``teardown_sec`` /
``verify_sec`` / ``dispose_sec`` never contaminate ``api_sec`` / ``usable_sec``.
"""
from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from dataclasses import dataclass, field, replace

from bench_core.faststart.model import (
    Dispose,
    Hold,
    Op,
    OpRequest,
    OpResult,
    Readiness,
    Schedule,
    Source,
    Status,
    Timeouts,
    TrialResult,
    Verification,
    VerifyCheck,
    VerifyStatus,
    Warmup,
    Workload,
)
from bench_core.faststart.verbs import ProviderVerbs
from env_provider import CreateProfile

logger = logging.getLogger(__name__)

# Warm-up calls use indices far above every measured/prepare index. Providers
# key state (and docker names containers) by index; a dedicated range means a
# warm-up product that lingers for a moment can never overwrite a measured
# sandbox's entry or container name.
_WARMUP_INDEX_BASE = 1_000_000

# Marker file used by the opt-in verification checks (written during prepare,
# checked inside the produced sandbox). A provider that "restores" without
# carrying the filesystem state fails the check -- that is the point.
MARKER_PATH = "/tmp/faststart-marker"


# --------------------------------------------------------------------- markers
def write_marker(verbs: ProviderVerbs, inst, token: str) -> None:
    result = verbs.provider.exec(inst, f"sh -c 'printf {token} > {MARKER_PATH}'")
    if result.exit_code != 0:
        raise RuntimeError(f"marker write failed on {getattr(inst, 'id', '?')}: exit {result.exit_code}")


def check_marker(verbs: ProviderVerbs, inst, token: str) -> bool:
    result = verbs.provider.exec(inst, f"cat {MARKER_PATH}")
    return result.exit_code == 0 and result.stdout.strip() == token


# --------------------------------------------------------------------- SourcePool
@dataclass
class SourceSlot:
    """One source slot: the running instance plus its checkpoint / pause state."""

    slot: int
    instance: object | None = None
    snapshot_ref: str | None = None
    paused: bool = False
    consumed: bool = False  # source_uses=1 operations mark their slot after the call


@dataclass
class SourcePool:
    """Ownership container for one trial's resources (sources, targets, checkpoints).

    Teardown runs targets -> checkpoints -> sources so a recycled product never
    lingers behind its source; every step is best-effort and returns the error
    list instead of raising, so a mid-trial crash still unwinds cleanly.
    """

    slots: int
    sources: list[SourceSlot] = field(default_factory=list)
    targets: list[object] = field(default_factory=list)
    checkpoints: list[str] = field(default_factory=list)
    # True when teardown gave up with kill workers still running: their result
    # is unknown, so the ledger must say "abandoned", not "open".
    abandoned: bool = False

    def __post_init__(self) -> None:
        self.sources = [SourceSlot(i) for i in range(self.slots)]
        # One lock per source: calls that mutate or checkpoint a source must
        # not run concurrently on it (AENV refuses a fork while the source is
        # in forking state with HTTP 409 "sandbox cannot be forked from
        # forking state"). Requests > slots map several calls onto one source,
        # so the driver queues them per source instead of racing.
        self._slot_locks = [threading.Lock() for _ in range(self.slots)]

    def source(self, slot: int) -> SourceSlot:
        return self.sources[slot]

    def slot_guard(self, slot: int):
        """Serialize source-mutating calls per slot (no-op for an unknown slot)."""
        lock = self._slot_locks[slot] if 0 <= slot < len(self._slot_locks) else None
        return lock if lock is not None else nullcontext()

    def add_target(self, target) -> None:
        self.targets.append(target)

    def add_checkpoint(self, ref: str) -> None:
        self.checkpoints.append(ref)

    def mark_consumed(self, slot: int) -> None:
        if 0 <= slot < len(self.sources):
            self.sources[slot].consumed = True

    def teardown(self, verbs: ProviderVerbs, *, timeout_sec: float = 300, concurrency: int = 32) -> list[str]:
        """Reap all tracked resources; returns error strings (never raises)."""
        errors: list[str] = []

        def _kill(target) -> None:
            try:
                verbs.kill(target)
            except Exception as exc:  # noqa: BLE001 -- teardown is best-effort
                errors.append(f"kill {getattr(target, 'id', target)}: {exc}")

        if self.targets:
            pool = ThreadPoolExecutor(max_workers=max(1, concurrency))
            futures = [pool.submit(_kill, target) for target in self.targets]
            try:
                for future in as_completed(futures, timeout=max(0.001, timeout_sec)):
                    future.result()
            except TimeoutError:
                errors.append(f"target teardown exceeded {timeout_sec}s; abandoning the rest")
                # Short grace: some "hung" kills finish right after the
                # deadline. Wait a bounded moment so a kill that DOES complete
                # is recorded as a real kill instead of a phantom "abandoned".
                grace = min(5.0, max(1.0, timeout_sec * 0.05))
                grace_deadline = time.monotonic() + grace
                for future in futures:
                    if future.done():
                        continue
                    remaining = grace_deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    try:
                        future.result(timeout=remaining)
                    except TimeoutError:
                        break
                    except Exception:  # noqa: BLE001 -- _kill already collected it
                        pass
                if any(not future.done() for future in futures):
                    self.abandoned = True
            finally:
                pool.shutdown(wait=False)
        for ref in reversed(self.checkpoints):
            try:
                verbs.delete_snapshot(ref)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"delete_snapshot {ref}: {exc}")
        for slot in reversed(self.sources):
            if slot.instance is not None:
                try:
                    verbs.kill(slot.instance)
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"kill source slot {slot.slot}: {exc}")
        self.targets.clear()
        self.checkpoints.clear()
        return errors


# --------------------------------------------------------------------- prepare
def prepare(
    source: Source,
    wl: Workload,
    verbs: ProviderVerbs,
    pool: SourcePool,
    token: str,
    *,
    origin: str = "prepare",
    index_base: int = 0,
) -> None:
    """Create (and checkpoint/pause) the source fleet; untimed, marker-stamped.

    Raises on the first failed slot so run_trial can mark the trial invalid and
    let teardown reap the sources that did get created. ``origin`` and
    ``index_base`` let the warm-up phase build its own throwaway source fleet
    in a separate index range.
    """
    for i in range(wl.slots):
        result = verbs.create(index_base + i, i, origin=origin)
        inst = result.target
        pool.source(i).instance = inst
        if result.status is not Status.OK or inst is None:
            raise RuntimeError(f"prepare failed for slot {i}: {result.error_type}: {result.error}")
        if source is not Source.NONE:
            write_marker(verbs, inst, token)
        if source is Source.RUNNING_SNAPSHOT:
            ref = verbs.provider.snapshot(inst)
            pool.source(i).snapshot_ref = ref
            pool.add_checkpoint(ref)
        elif source is Source.PAUSED:
            verbs.provider.pause(inst)
            pool.source(i).paused = True
    if source is Source.PAUSED and wl.hold_sec > 0:
        # resume's Hold.PREPARE dwell: sources sit paused before the timed window.
        time.sleep(wl.hold_sec)


# --------------------------------------------------------------------- invoke / dispose
def _invoke(
    op: Op, req: OpRequest, wl: Workload, verbs: ProviderVerbs, pool: SourcePool, origin: str = "request"
) -> OpResult:
    slot = pool.source(req.slot) if 0 <= req.slot < len(pool.sources) else None
    verb = op.verb
    if verb.value == "create":
        profile = CreateProfile(template=None, image=req.image) if req.image else None
        return verbs.create(req.index, req.slot, profile=profile, origin=origin)
    if verb.value == "snapshot":
        with pool.slot_guard(req.slot):
            return verbs.snapshot(req.index, slot.instance)
    if verb.value == "restore":
        return verbs.restore(req.index, slot.snapshot_ref, req.slot, origin=origin)
    if verb.value == "rollback":
        with pool.slot_guard(req.slot):
            return verbs.rollback(req.index, slot.instance, slot.snapshot_ref)
    if verb.value == "clone":
        with pool.slot_guard(req.slot):
            return verbs.clone(req.index, slot.instance, req.slot, origin=origin)
    if verb.value == "pause":
        result = verbs.pause(req.index, slot.instance)
        pool.mark_consumed(req.slot)
        return result
    if verb.value == "resume":
        result = verbs.resume(req.index, slot.instance)
        pool.mark_consumed(req.slot)
        return result
    raise ValueError(f"unsupported verb: {verb}")


def _classify_error(exc: Exception) -> Status:
    name = type(exc).__name__.lower()
    text = f"{name}: {exc}".lower()
    # Timeout-like first: SDK deadline/HTTP timeout exceptions are often named
    # ReadTimeout/ConnectTimeout and also carry "timeout" in the text, so the
    # transport check below would otherwise swallow them.
    if (
        isinstance(exc, TimeoutError)
        or "timeout" in name
        or "timeout" in text
        or "timed out" in text
        or "deadline" in text
    ):
        return Status.TIMEOUT
    if "connect" in text or "transport" in text or "unreachable" in text or "network" in text:
        return Status.TRANSPORT
    if "quota" in text or "rate limit" in text or "403" in text or "429" in text:
        return Status.QUOTA
    return Status.SERVER


def _error_result(op: Op, req: OpRequest, wl: Workload, verbs: ProviderVerbs, t0: float, exc: Exception) -> OpResult:
    finished_at = time.perf_counter()
    return OpResult(
        operation=op.name,
        template=verbs.boot.template,
        concurrency=wl.concurrency,
        request=req.index,
        slot=req.slot,
        api_sec=finished_at - t0,
        usable_sec=None,
        usable_source=None,
        probe_count=0,
        probe_sec=0.0,
        status=_classify_error(exc),
        error_type=type(exc).__name__,
        error=str(exc)[:200],
        image=req.image,
        replica=req.replica,
        wave=req.wave,
        batch_in_wave=req.batch_in_wave,
        finished_at=finished_at,
    )


def _register_for_teardown(op: Op, result: OpResult, pool: SourcePool) -> None:
    """Track an undisposed product so teardown reaps it (fresh products only).

    rollback/pause/resume return the SOURCE (already owned by the pool) -- those
    are skipped, or teardown would kill the same sandbox twice.
    """
    if result.target is None:
        return
    if op.verb.value in ("create", "restore", "clone"):
        pool.add_target(result.target)
    elif op.verb.value == "snapshot":
        pool.add_checkpoint(result.target)


def _dispose(op: Op, result: OpResult, wl: Workload, verbs: ProviderVerbs, pool: SourcePool) -> OpResult:
    """Recycle the product synchronously when the workload asks for it (independent timing)."""
    recycle = wl.recycle if wl.recycle is not None else op.default_recycle
    if result.status is not Status.OK or result.target is None or not recycle:
        _register_for_teardown(op, result, pool)
        return result
    started = time.perf_counter()
    try:
        if op.dispose is Dispose.KILL:
            verbs.kill(result.target)
        elif op.dispose is Dispose.DELETE_SNAPSHOT:
            verbs.delete_snapshot(result.target)
        result.dispose_status = "ok"
    except Exception:  # noqa: BLE001 -- dispose failure never fails the operation
        result.dispose_status = "error"
        # A failed dispose would leak the product -- teardown must retry it.
        _register_for_teardown(op, result, pool)
    result.dispose_sec = time.perf_counter() - started
    return result


def _apply(
    op: Op,
    req: OpRequest,
    wl: Workload,
    verbs: ProviderVerbs,
    pool: SourcePool,
    timeouts: Timeouts,
    origin: str = "request",
) -> OpResult:
    t0 = time.perf_counter()
    try:
        result = _invoke(op, req, wl, verbs, pool, origin=origin)
    except Exception as exc:  # noqa: BLE001 -- one failure must not abort the trial
        logger.warning("[%s] request %d failed: %s: %s", op.name, req.index, type(exc).__name__, str(exc)[:120])
        return _error_result(op, req, wl, verbs, t0, exc)
    result.finished_at = time.perf_counter()
    result.image = req.image
    if req.image:
        # multi_image boots from the request's image, not the suite template.
        result.template = None
    result.replica = req.replica
    result.wave = req.wave
    result.batch_in_wave = req.batch_in_wave
    if result.status is Status.OK and result.api_sec + result.probe_sec > timeouts.request_sec:
        result.status = Status.TIMEOUT
        result.error_type = "request_watchdog"
        result.error = f"request exceeded request_sec={timeouts.request_sec}"
    return _dispose(op, result, wl, verbs, pool)


# --------------------------------------------------------------------- pump
def pump(
    requests: list[OpRequest],
    concurrency: int,
    trial_deadline: float,
    fn,
    executor: ThreadPoolExecutor | None = None,
) -> tuple[list[OpResult], bool]:
    """Run the request list under a bounded pool; the trial deadline never raises.

    ``executor`` lets a trial share one (already primed) pool between its
    warm-up and every measured wave, so worker-thread creation never runs
    inside the timed window; without it pump owns a pool for this call.
    Requests still pending when the deadline passes are synthesized as TIMEOUT
    results (their futures cancelled), so the caller always receives exactly
    one result per request and teardown can proceed. Returns
    ``(results, timed_out)``.
    """
    if not requests:
        return [], False
    results: list[OpResult] = []
    timed_out = False
    pool = executor if executor is not None else ThreadPoolExecutor(max_workers=max(1, concurrency))
    try:
        futures: dict[Future, OpRequest] = {pool.submit(fn, req): req for req in requests}
        pending = dict(futures)
        try:
            for future in as_completed(futures, timeout=max(0.001, trial_deadline - time.monotonic())):
                req = futures[future]
                try:
                    results.append(future.result())
                except Exception as exc:  # noqa: BLE001 -- _apply should not raise; never lose the request
                    logger.warning("request %d crashed the worker: %s", req.index, exc)
                    results.append(
                        OpResult(
                            operation="",
                            concurrency=concurrency,
                            request=req.index,
                            slot=req.slot,
                            api_sec=0.0,
                            usable_sec=None,
                            usable_source=None,
                            probe_count=0,
                            probe_sec=0.0,
                            status=Status.SERVER,
                            error_type=type(exc).__name__,
                            error=str(exc)[:200],
                            image=req.image,
                            replica=req.replica,
                            wave=req.wave,
                            batch_in_wave=req.batch_in_wave,
                        )
                    )
                pending.pop(future, None)
        except TimeoutError:
            timed_out = True
            for future in pending:
                future.cancel()
            logger.warning(
                "trial deadline hit with %d request(s) unfinished; they are recorded as timeout", len(pending)
            )
            # Join in-flight workers before we synthesize (the old `with` pool
            # context did this), so a straggler that actually finished still
            # lands instead of double-reporting. The deadline is gone, so this
            # trial dispatches no further waves: shut the shared pool down too.
            pool.shutdown(wait=True)
            pool = None
        for future, req in pending.items():
            if future.done() and not future.cancelled():
                try:
                    results.append(future.result())
                    continue
                except Exception:  # noqa: BLE001 -- synthesized below
                    pass
            results.append(
                OpResult(
                    operation="",
                    concurrency=concurrency,
                    request=req.index,
                    slot=req.slot,
                    api_sec=0.0,
                    usable_sec=None,
                    usable_source=None,
                    probe_count=0,
                    probe_sec=0.0,
                    status=Status.TIMEOUT,
                    error_type="trial_deadline",
                    error="trial deadline exceeded before the request completed",
                    image=req.image,
                    replica=req.replica,
                    wave=req.wave,
                    batch_in_wave=req.batch_in_wave,
                )
            )
    finally:
        if pool is not None and executor is None:
            pool.shutdown(wait=True)
    return results, timed_out


def _prime_executor(executor: ThreadPoolExecutor, threads: int) -> None:
    """Grow a shared pool to ``threads`` workers before the timed window opens.

    ThreadPoolExecutor spawns a thread per submit only while it has no idle
    worker, so a barrier-sized batch forces the pool to its declared width up
    front; the measured window then pays queue wake-ups, not thread creation,
    for the concurrency it asks for.
    """
    if threads <= 0:
        return
    gate = threading.Barrier(threads)
    futures = [executor.submit(gate.wait) for _ in range(threads)]
    for future in futures:
        future.result()


def _measured_window_end(results: list[OpResult], timed_out: bool, wall_end: float) -> float:
    """The window ends at the last operation call's return (a deadline keeps the wall).

    The pool join and result collection that follow the last call are client
    bookkeeping, not operation latency; a synthesized (never started) result
    carries no finish stamp and falls back to the real wall.
    """
    if not timed_out:
        finishes = [r.finished_at for r in results if r.finished_at > 0.0]
        if finishes:
            return max(finishes)
    return wall_end


# --------------------------------------------------------------------- verification
def verify_trial(
    op: Op,
    wl: Workload,
    results: list[OpResult],
    verbs: ProviderVerbs,
    verification: Verification,
    token: str,
) -> None:
    """Opt-in correctness check (marker / restore+marker / resume+marker); untimed from api_sec."""
    if verification.mode == "none" or op.verify_check is VerifyCheck.NONE:
        return
    targets = [r for r in results if r.status is Status.OK and r.target is not None]
    if verification.mode == "sample":
        targets = targets[: verification.samples]
    if not targets:
        return
    started = time.perf_counter()
    for result in targets:
        try:
            ok = _verify_one(op, result, verbs, token)
        except Exception as exc:  # noqa: BLE001 -- a crashed check is a failed check
            logger.warning("verify failed for request %d: %s", result.request, exc)
            ok = False
        result.verify_status = VerifyStatus.OK if ok else VerifyStatus.FAILED
    per_result = (time.perf_counter() - started) / max(1, len(targets))
    for result in targets:
        result.verify_sec = per_result


def _verify_one(op: Op, result: OpResult, verbs: ProviderVerbs, token: str) -> bool:
    if op.verify_check is VerifyCheck.MARKER:
        return check_marker(verbs, result.target, token)
    if op.verify_check is VerifyCheck.RESTORE:
        # snapshot op: restore the produced checkpoint, marker-check the copy, kill it.
        ref = result.target
        if not isinstance(ref, str):
            return False
        inst = verbs.provider.create_from_snapshot(
            ref, 1_000_000 + result.request, metadata=verbs.tags, probe_ready=False
        )
        try:
            verbs.record_created(inst, "verify")
            return check_marker(verbs, inst, token)
        finally:
            try:
                verbs.kill(inst)
            except Exception:  # noqa: BLE001 -- teardown also reaps via targets? No: verify-only copy
                logger.warning("verify restore copy %s could not be killed", getattr(inst, "id", "?"))
    if op.verify_check is VerifyCheck.RESUME:
        # pause op: resume the paused source (destroys the paused state), then marker-check.
        verbs.resume(result.request, result.target)
        return check_marker(verbs, result.target, token)
    return False


# --------------------------------------------------------------------- run_trial
def _maybe_relax_recycle_for_verification(op: Op, wl: Workload, verification: Verification) -> Workload:
    """Verification checks the PRODUCT (snapshot/restore/clone): keep it alive until verify.

    With the default recycle the product is killed/deleted inside the timed
    window, before verify_trial runs -- the check would hit a dead sandbox or
    a deleted checkpoint. With verification on, per-request recycle is
    suppressed for those operations and teardown reaps after the checks;
    verify runs are therefore never dispose-comparable to verify: none runs.
    """
    if verification.mode == "none" or op.verb.value not in ("snapshot", "restore", "clone"):
        return wl
    recycle = wl.recycle if wl.recycle is not None else op.default_recycle
    if not recycle:
        return wl
    logger.info(
        "verify=%s on %s: suppressing per-request recycle so the product survives to verification",
        verification.mode,
        op.name,
    )
    return replace(wl, recycle=False)


def _build_waves(op: Op, wl: Workload) -> list[list[OpRequest]]:
    """The dispatch schedule: one flat wave, multi_image's serial cold/warm
    waves, or multi_image's concurrency-driven flat queue."""
    from bench_core.faststart.model import flat_image_requests, image_waves

    if op.schedule is Schedule.IMAGE_WAVES and wl.images:
        if wl.flat:
            return [flat_image_requests(list(wl.images), wl.replicas)]
        return image_waves(list(wl.images), wl.replicas, wl.concurrency)
    # For source-based operations, offset request indices past the prepare
    # source indices (0..slots-1) so the request targets never overwrite the
    # source's state in the manager's table.
    offset = wl.slots if op.source is not Source.NONE else 0
    return [[OpRequest(index=i + offset, slot=(i % wl.slots) if wl.slots else -1) for i in range(wl.requests or 0)]]


# --------------------------------------------------------------------- warm-up
@dataclass
class WarmupOutcome:
    """Result of the untimed same-operation warm-up inside one trial."""

    status: str
    sec: float
    error: str | None
    results: list[OpResult]
    requests: int
    concurrency: int


def _warmup_workload(op: Op, wl: Workload, warmup: Warmup) -> Workload:
    """The warm-up's load shape: the trial's operation at warmup requests/concurrency.

    Source-based operations get a throwaway source fleet: one source per
    request where a call consumes its source (pause/resume), otherwise
    min(requests, concurrency) sources shared exactly like the measured trial.
    Products are recycled immediately, so live sandboxes stay bounded by the
    in-flight count.
    """
    requests = max(1, int(warmup.requests))
    concurrency = max(1, min(int(warmup.concurrency), requests))
    if op.source is Source.NONE:
        slots = 0
    elif op.source_uses == 1:
        slots = requests
    else:
        slots = max(1, min(requests, concurrency))
    return Workload(
        concurrency=concurrency,
        slots=slots,
        requests=requests,
        hold_sec=0.0,
        recycle=True,
        schedule=wl.schedule,
        restore_source=wl.restore_source,
        verify="none",
        images=wl.images,
        replicas=wl.replicas,
        flat=wl.flat,
    )


def _warmup_requests(op: Op, wl: Workload, wlw: Workload) -> list[OpRequest]:
    """Warm-up requests in the dedicated index range (never colliding with
    measured/prepare indices); multi_image images round-robin."""
    n = wlw.requests or 0
    if op.source is Source.NONE:
        if wl.images:
            images = list(wl.images)
            return [
                OpRequest(
                    index=_WARMUP_INDEX_BASE + i,
                    image=images[i % len(images)],
                    replica=i // len(images),
                    wave=-1 if wl.flat else 0,
                )
                for i in range(n)
            ]
        return [OpRequest(index=_WARMUP_INDEX_BASE + i) for i in range(n)]
    return [OpRequest(index=_WARMUP_INDEX_BASE + wlw.slots + i, slot=i % wlw.slots) for i in range(n)]


def run_warmup(
    op: Op,
    warmup: Warmup,
    wl: Workload,
    verbs: ProviderVerbs,
    timeouts: Timeouts,
    token: str,
    executor: ThreadPoolExecutor | None = None,
) -> WarmupOutcome:
    """One untimed same-operation warm-up, excluded from every measured statistic.

    Like the reference lifecycle benchmark, the warm-up must fully succeed
    before a measured request starts; it warms the client connections, the
    worker threads (the shared ``executor``) and the backend path in the SAME
    process the timed window will use. Warm-up products are recycled as they
    complete; its dedicated sources/checkpoints are torn down here so the
    measured trial starts from a clean namespace.
    """
    started = time.perf_counter()
    wlw = _warmup_workload(op, wl, warmup)
    pool = SourcePool(wlw.slots)
    results: list[OpResult] = []
    status = "ok"
    error: str | None = None

    def _fail(message: str) -> None:
        nonlocal status, error
        status = "failed"
        if error is None:
            error = message

    try:
        try:
            prepare(op.source, wlw, verbs, pool, token, origin="warmup_source", index_base=_WARMUP_INDEX_BASE)
        except Exception as exc:  # noqa: BLE001 -- a failed warm-up invalidates the trial
            _fail(f"prepare: {type(exc).__name__}: {exc}")
        if status == "ok":
            requests = _warmup_requests(op, wl, wlw)
            deadline = time.monotonic() + timeouts.trial_sec
            results, timed_out = pump(
                requests,
                wlw.concurrency,
                deadline,
                lambda req: _apply(op, req, wlw, verbs, pool, timeouts, origin="warmup"),
                executor=executor,
            )
            failed = [r for r in results if r.status is not Status.OK]
            if timed_out or failed or len(results) != len(requests):
                if failed:
                    first = failed[0]
                    _fail(f"{first.status.value}: {first.error_type}: {first.error}")
                elif timed_out:
                    _fail("warm-up deadline exceeded")
                else:
                    _fail("warm-up requests missing")
    except Exception as exc:  # noqa: BLE001 -- never let warm-up machinery abort the trial silently
        logger.exception("warm-up crashed")
        _fail(f"crash: {type(exc).__name__}: {exc}")
    finally:
        teardown_errors = pool.teardown(verbs, timeout_sec=timeouts.teardown_sec)
        if teardown_errors:
            # Unreaped warm-up resources share the namespace the measured
            # trial is about to use; that makes the measurement untrustworthy.
            _fail(f"teardown: {teardown_errors[0]}")
    return WarmupOutcome(
        status=status,
        sec=time.perf_counter() - started,
        error=None if error is None else str(error)[:300],
        results=results,
        requests=int(warmup.requests),
        concurrency=int(warmup.concurrency),
    )


def run_trial(
    op: Op,
    wl: Workload,
    verbs: ProviderVerbs,
    timeouts: Timeouts,
    readiness: Readiness,
    verification: Verification,
    warmup: Warmup | None = None,
) -> TrialResult:
    """One trial: warm-up -> prepare -> pump -> verify -> teardown, every phase timed separately."""
    wl = _maybe_relax_recycle_for_verification(op, wl, verification)
    pool = SourcePool(wl.slots)
    result = TrialResult()
    token = f"faststart-{time.time_ns()}"
    # One pool for the whole trial (warm-up included), so worker threads are
    # client scaffolding that already exists when the timed window opens.
    executor = ThreadPoolExecutor(max_workers=max(1, wl.concurrency))
    try:
        if warmup is not None and warmup.enabled and int(warmup.requests) > 0:
            outcome = run_warmup(op, warmup, wl, verbs, timeouts, token, executor=executor)
            result.warmup_enabled = True
            result.warmup_requests = int(warmup.requests)
            result.warmup_concurrency = int(warmup.concurrency)
            result.warmup_status = outcome.status
            result.warmup_sec = outcome.sec
            result.warmup_error = outcome.error
            result.warmup_results = outcome.results
            if outcome.status != "ok":
                # Same contract as the reference harness: a failed warm-up
                # means no measured request starts.
                result.invalid_reason = f"warmup_failed: {outcome.error}"[:200]
                return result
        setup_started = time.perf_counter()
        try:
            prepare(op.source, wl, verbs, pool, token)
        except Exception as exc:  # noqa: BLE001 -- invalid trial; teardown reaps the partial sources
            result.invalid_reason = f"prepare_failed: {type(exc).__name__}: {exc}"[:200]
            return result
        finally:
            result.setup_sec = time.perf_counter() - setup_started
        requests_per_wave = _build_waves(op, wl)
        total_requests = sum(len(wave) for wave in requests_per_wave)
        _prime_executor(executor, min(max(1, wl.concurrency), total_requests))
        deadline = time.monotonic() + timeouts.trial_sec
        phase_started = time.perf_counter()
        results: list[OpResult] = []
        timed_out = False
        for wave in requests_per_wave:
            wave_results, wave_timed_out = pump(
                wave,
                wl.concurrency,
                deadline,
                lambda req: _apply(op, req, wl, verbs, pool, timeouts),
                executor=executor,
            )
            results.extend(wave_results)
            timed_out = wave_timed_out
            if timed_out:
                # The trial deadline is gone; later waves must not dispatch.
                break
        result.results = results
        result.phase_wall_sec = _measured_window_end(results, timed_out, time.perf_counter()) - phase_started
        result.timed_out = timed_out
    finally:
        # The trial dispatches no more requests past this point; join any
        # in-flight worker (a timeout path may already have shut it down).
        executor.shutdown(wait=True)
        if op.hold is Hold.TEARDOWN and wl.hold_sec > 0:
            # pause's Hold.TEARDOWN dwell: the fleet sits paused after the timed window.
            time.sleep(wl.hold_sec)
        verify_trial(op, wl, result.results, verbs, verification, token)
        teardown_started = time.perf_counter()
        teardown_errors = pool.teardown(verbs, timeout_sec=timeouts.teardown_sec)
        result.teardown_sec = time.perf_counter() - teardown_started
        # Sandboxes teardown could not kill (abandoned on timeout) still get a
        # ledger record -- the every-sandbox-accounted-for guarantee.
        verbs.flush_open_lifetimes("abandoned" if pool.abandoned else "open")
    if teardown_errors:
        logger.warning("teardown left %d error(s): %s", len(teardown_errors), "; ".join(teardown_errors[:3]))
    result.attempted = len(result.results)
    result.succeeded = sum(1 for r in result.results if r.status is Status.OK)
    result.failed = result.attempted - result.succeeded
    valid = result.failed == 0 and not result.timed_out
    if result.timed_out and result.invalid_reason is None:
        result.invalid_reason = "trial_timeout"
    if (
        verification.mode != "none"
        and verification.strict
        and any(r.verify_status is VerifyStatus.FAILED for r in result.results)
    ):
        valid = False
        if result.invalid_reason is None:
            result.invalid_reason = "verification_failed"
    result.valid = valid
    return result
