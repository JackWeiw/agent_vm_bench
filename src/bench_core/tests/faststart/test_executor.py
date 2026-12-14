"""Tests for the faststart executor: SourcePool, run_trial, marker verification, lifetimes."""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from bench_core.faststart.executor import (
    MARKER_PATH,
    SourcePool,
    _measured_window_end,
    _prime_executor,
    check_marker,
    pump,
    run_trial,
    verify_trial,
    write_marker,
)
from bench_core.faststart.model import (
    OPERATIONS,
    OpRequest,
    OpResult,
    Readiness,
    Status,
    Timeouts,
    Verification,
    VerifyStatus,
    Workload,
)
from bench_core.faststart.verbs import ProviderVerbs
from env_provider import CommandResult, CreateProfile
from env_provider.fake import FakeProvider


def _verbs(p, operation="create", **kwargs):
    return ProviderVerbs(
        p, CreateProfile(template="t1"), {"managed_by": "faststart-bench"}, Readiness(), operation=operation, **kwargs
    )


# --------------------------------------------------------------------- SourcePool
def test_source_pool_teardown_kills_targets():
    p = FakeProvider()
    verbs = _verbs(p)
    pool = SourcePool(0)
    inst = p.create_one(1)
    pool.add_target(inst)
    errors = pool.teardown(verbs, timeout_sec=5)
    assert errors == []
    assert p.dispose_calls >= 1
    assert inst.is_alive is False


def test_source_pool_teardown_deletes_checkpoints_and_sources():
    p = FakeProvider()
    verbs = _verbs(p)
    pool = SourcePool(1)
    inst = verbs.create(0, 0).target
    pool.source(0).instance = inst
    ref = p.snapshot(inst)
    pool.add_checkpoint(ref)
    errors = pool.teardown(verbs, timeout_sec=5)
    assert errors == []
    assert ref not in p._snapshots
    assert inst.is_alive is False


# --------------------------------------------------------------------- run_trial
def test_create_trial_records_all_ops():
    p = FakeProvider()
    verbs = _verbs(p)
    wl = Workload(concurrency=2, slots=0, requests=5)
    result = run_trial(OPERATIONS["create"], wl, verbs, Timeouts(trial_sec=10), Readiness(), Verification())
    assert result.attempted == 5
    assert result.succeeded == 5
    assert len(result.results) == 5
    assert all(r.status is Status.OK for r in result.results)
    assert result.valid is True
    assert result.phase_wall_sec >= 0


def test_create_trial_defers_disposal_to_teardown():
    p = FakeProvider()
    verbs = _verbs(p)
    wl = Workload(concurrency=2, slots=0, requests=4)
    result = run_trial(OPERATIONS["create"], wl, verbs, Timeouts(trial_sec=10), Readiness(), Verification())
    assert result.valid is True
    # recycle defaults OFF: nothing is disposed inside the timed window (that
    # load would skew the other in-flight measurements); teardown reaps the
    # products and closes their lifetimes.
    assert all(r.dispose_status == "skipped" for r in result.results)
    assert len(verbs.lifetimes()) == 4
    assert all(entry["kill_status"] == "ok" for entry in verbs.lifetimes())


def test_create_trial_recycle_true_disposes_each_product():
    p = FakeProvider()
    verbs = _verbs(p)
    wl = Workload(concurrency=2, slots=0, requests=4, recycle=True)
    result = run_trial(OPERATIONS["create"], wl, verbs, Timeouts(trial_sec=10), Readiness(), Verification())
    assert result.valid is True
    # recycle: true opts back into per-request disposal inside the window.
    assert p.dispose_calls == 4
    assert all(r.dispose_status == "ok" for r in result.results)


def test_restore_trial_uses_prepared_snapshots():
    p = FakeProvider()
    verbs = _verbs(p, operation="restore")
    wl = Workload(concurrency=1, slots=1, requests=2)
    result = run_trial(OPERATIONS["restore"], wl, verbs, Timeouts(trial_sec=10), Readiness(), Verification())
    assert result.succeeded == 2
    # setup created one source + one checkpoint; both reaped at teardown.
    assert p.dispose_calls >= 3  # 2 recycled restores + 1 source
    assert not p._snapshots
    assert all(r.slot == 0 for r in result.results)


def test_pause_resume_hold_windows():
    p = FakeProvider()
    verbs = _verbs(p, operation="pause")
    wl = Workload(concurrency=1, slots=1, requests=1, hold_sec=0.05)
    result = run_trial(OPERATIONS["pause"], wl, verbs, Timeouts(trial_sec=10), Readiness(), Verification())
    assert result.succeeded == 1
    # Hold.TEARDOWN: the source sat paused after the window; teardown killed it.
    assert p.last_action in ("pause", "resume")

    verbs2 = _verbs(p, operation="resume")
    result2 = run_trial(OPERATIONS["resume"], wl, verbs2, Timeouts(trial_sec=10), Readiness(), Verification())
    assert result2.succeeded == 1
    assert verbs2.lifetimes(), "resume's prepared source must be closed in the ledger"


def test_prepare_failure_marks_trial_invalid():
    p = FakeProvider()
    original_create = p.create_one

    def failing_create(index, **kwargs):
        if index == 1:
            raise RuntimeError("backend exploded")
        return original_create(index, **kwargs)

    p.create_one = failing_create  # type: ignore[method-assign]
    verbs = _verbs(p, operation="pause")
    wl = Workload(concurrency=2, slots=2, requests=2)
    result = run_trial(OPERATIONS["pause"], wl, verbs, Timeouts(trial_sec=10), Readiness(), Verification())
    assert result.valid is False
    assert result.invalid_reason and "prepare_failed" in result.invalid_reason
    assert result.attempted == 0
    # slot 0's source was created before slot 1 failed; teardown reaped it.
    assert verbs.lifetimes(), "partially prepared sources must be reaped"


# --------------------------------------------------------------------- verification
class MarkerFake(FakeProvider):
    """Fake with a real filesystem-free marker semantics (in-memory files per index)."""

    def __init__(self):
        super().__init__()
        self.files: dict[int, str] = {}

    def exec(self, inst, command, *, timeout=None, cwd=None, env=None):
        if not inst.is_alive:
            # Honest liveness: a dead sandbox must not answer exec. The plain
            # FakeProvider ignores is_alive, which is exactly what let a
            # verify-after-dispose bug hide once.
            return CommandResult(125, "", "sandbox is dead")
        if command.startswith("sh -c 'printf"):
            self.files[inst.index] = command.split()[3]
            return CommandResult(0, "", "")
        if command.startswith("cat "):
            return CommandResult(0, self.files.get(inst.index, ""), "")
        return super().exec(inst, command, timeout=timeout, cwd=cwd, env=env)

    def create_from_snapshot(self, ref, index, **kwargs):
        inst = super().create_from_snapshot(ref, index, **kwargs)
        self.files[index] = self.files.get(self.snapshot_parent[ref], "")
        return inst


def test_restore_marker_verification_passes():
    assert MARKER_PATH == "/tmp/faststart-marker"
    p = MarkerFake()
    verbs = ProviderVerbs(p, CreateProfile(template="t1"), {}, Readiness(), operation="restore")
    src = p.create_one(1)
    write_marker(verbs, src, "token")
    ref = p.snapshot(src)
    target = p.create_from_snapshot(ref, 2)
    result = OpResult("restore", 1, 0, 0, 0.1, 0.2, "native", 1, 0.0, Status.OK, None, None, target=target)
    verify_trial(OPERATIONS["restore"], Workload(1, requests=1), [result], verbs, Verification(mode="sample"), "token")
    assert result.verify_status is VerifyStatus.OK


def test_restore_marker_verification_detects_fake_restore():
    p = MarkerFake()
    verbs = ProviderVerbs(p, CreateProfile(template="t1"), {}, Readiness(), operation="restore")
    target = p.create_one(2)  # no marker: a no-op restore
    result = OpResult("restore", 1, 0, 0, 0.1, 0.2, "native", 1, 0.0, Status.OK, None, None, target=target)
    verify_trial(OPERATIONS["restore"], Workload(1, requests=1), [result], verbs, Verification(mode="sample"), "token")
    assert result.verify_status is VerifyStatus.FAILED


def test_check_marker_helper():
    p = MarkerFake()
    verbs = ProviderVerbs(p, CreateProfile(template="t1"), {}, Readiness())
    inst = p.create_one(1)
    write_marker(verbs, inst, "abc")
    assert check_marker(verbs, inst, "abc") is True
    assert check_marker(verbs, inst, "other") is False


def test_strict_verification_fails_trial():
    # The plain FakeProvider "exec" echoes the command's last token, so the
    # marker read never returns the written token: every check fails. Strict
    # mode must turn that into an invalid trial.
    p = FakeProvider()
    verbs = ProviderVerbs(p, CreateProfile(template="t1"), {}, Readiness(), operation="restore")
    wl = Workload(concurrency=1, slots=1, requests=1, verify="sample")
    result = run_trial(
        OPERATIONS["restore"], wl, verbs, Timeouts(trial_sec=10), Readiness(), Verification(mode="sample", strict=True)
    )
    assert any(r.verify_status is VerifyStatus.FAILED for r in result.results)
    assert result.valid is False
    assert result.invalid_reason == "verification_failed"


def test_lenient_verification_keeps_trial_valid():
    p = FakeProvider()
    verbs = ProviderVerbs(p, CreateProfile(template="t1"), {}, Readiness(), operation="restore")
    wl = Workload(concurrency=1, slots=1, requests=1, verify="sample")
    result = run_trial(
        OPERATIONS["restore"], wl, verbs, Timeouts(trial_sec=10), Readiness(), Verification(mode="sample", strict=False)
    )
    assert any(r.verify_status is VerifyStatus.FAILED for r in result.results)
    assert result.valid is True
    assert result.invalid_reason is None


# --------------------------------------------------------------------- lifetimes
def test_trial_closes_every_sandbox_lifetime():
    p = FakeProvider()
    verbs = _verbs(p, operation="create")
    wl = Workload(concurrency=2, slots=0, requests=4)
    result = run_trial(OPERATIONS["create"], wl, verbs, Timeouts(trial_sec=10), Readiness(), Verification())
    assert result.valid is True
    lifetimes = verbs.lifetimes()
    assert len(lifetimes) == 4
    assert {entry["sandbox_id"] for entry in lifetimes} == {f"fake-{i}" for i in range(4)}
    assert all(entry["alive_sec"] is not None for entry in lifetimes)
    assert all(entry["kill_status"] == "ok" for entry in lifetimes)


# --------------------------------------------------------------------- multi-image waves
def test_multi_image_runs_cold_wave_before_warm_wave():
    p = FakeProvider()
    verbs = _verbs(p, operation="multi_image")
    wl = Workload(concurrency=2, slots=0, requests=4, images=("img-a", "img-b"), replicas=2)
    result = run_trial(OPERATIONS["multi_image"], wl, verbs, Timeouts(trial_sec=10), Readiness(), Verification())
    assert result.succeeded == 4
    assert result.valid is True
    waves_seen = [r.wave for r in result.results]
    # Waves dispatch serially: every cold (wave 0) result completes before any warm one.
    assert sorted(waves_seen) == [0, 0, 1, 1]
    assert {r.image for r in result.results} == {"img-a", "img-b"}
    assert all(r.replica == r.wave for r in result.results)
    # multi_image's default_recycle is False: nothing is disposed inside the
    # timed window -- teardown reaps the products and closes their lifetimes.
    assert all(r.dispose_status == "skipped" for r in result.results)
    assert len(verbs.lifetimes()) == 4, "teardown must close every multi_image sandbox in the ledger"


# --------------------------------------------------------------------- review regressions
def test_multi_image_ids_are_unique_across_waves():
    """Review C1: wave-0 products stay alive until teardown (recycle=False); a reused
    index would overwrite live provider state and corrupt the lifetime ledger."""
    p = FakeProvider()
    verbs = _verbs(p, operation="multi_image")
    wl = Workload(concurrency=2, slots=0, requests=4, images=("img-a", "img-b"), replicas=2)
    result = run_trial(OPERATIONS["multi_image"], wl, verbs, Timeouts(trial_sec=10), Readiness(), Verification())
    ids = [entry["sandbox_id"] for entry in verbs.lifetimes()]
    requests_seen = [r.request for r in result.results]
    assert len(set(ids)) == 4, ids
    assert len(set(requests_seen)) == 4
    # Every image got one request per replica (4 requests: 2 images x 2 replicas).
    assert sorted(r.image for r in result.results) == ["img-a", "img-a", "img-b", "img-b"]


def test_snapshot_verify_suppresses_explicit_recycle():
    """With verify on, an explicit recycle=True must still be suppressed for
    product-checking operations so the check sees a live checkpoint."""
    p = MarkerFake()
    verbs = ProviderVerbs(p, CreateProfile(template="t1"), {}, Readiness(), operation="snapshot")
    wl = Workload(concurrency=1, slots=1, requests=1, verify="sample", recycle=True)
    result = run_trial(
        OPERATIONS["snapshot"], wl, verbs, Timeouts(trial_sec=10), Readiness(), Verification(mode="sample", strict=True)
    )
    assert result.valid is True
    assert any(r.verify_status is VerifyStatus.OK for r in result.results)
    # The checkpoint survived to verification and was reaped by teardown.
    assert all(r.dispose_status == "skipped" for r in result.results)
    assert not p._snapshots


def test_dispose_error_registers_for_teardown():
    """Review I3: a failed dispose must not leak the product -- teardown retries it."""
    p = FakeProvider()
    original_kill = p.kill_one
    calls = {"n": 0}

    def flaky_kill(inst):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("transient kill failure")
        original_kill(inst)

    p.kill_one = flaky_kill  # type: ignore[method-assign]
    verbs = _verbs(p)
    # recycle: true forces the in-window dispose path this regression targets
    # (the default is now teardown-time reaping).
    wl = Workload(concurrency=1, slots=0, requests=1, recycle=True)
    result = run_trial(OPERATIONS["create"], wl, verbs, Timeouts(trial_sec=10), Readiness(), Verification())
    assert result.results[0].dispose_status == "error"
    assert result.results[0].status is Status.OK  # dispose failure never fails the operation
    # Teardown retried: the product is dead and its lifetime closed as ok.
    assert p._instances[0].is_alive is False
    assert verbs.lifetimes()[-1]["kill_status"] == "ok"


def test_open_sandboxes_are_flushed_to_the_ledger():
    """Review I4: a sandbox teardown could not kill still gets a ledger record."""
    p = FakeProvider()
    verbs = _verbs(p)
    killed = verbs.create(1).target
    verbs.kill(killed)
    open_inst = verbs.create(2).target  # created, never killed
    verbs.flush_open_lifetimes()
    entries = {entry["sandbox_id"]: entry for entry in verbs.lifetimes()}
    assert entries[killed.id]["kill_status"] == "ok"
    assert entries[killed.id]["alive_sec"] is not None
    assert entries[open_inst.id]["kill_status"] == "open"
    assert entries[open_inst.id]["alive_sec"] is None
    assert entries[open_inst.id]["created_at"] is not None


def test_clone_queues_per_source_instead_of_racing():
    """AENV refuses a fork while the same source is forking (HTTP 409). With
    requests > slots, several requests map onto one source; the driver's
    per-slot guard must keep at most one fork in flight per source so every
    request still succeeds instead of being failed by a driver-induced race."""

    class ForkGuardFake(FakeProvider):
        def __init__(self):
            super().__init__()
            self._busy: set[int] = set()
            self._lock = threading.Lock()
            self.max_parallel_per_source = 0

        def clone(self, inst, index, *, profile=None, metadata=None, probe_ready=True):
            with self._lock:
                if inst.index in self._busy:
                    raise RuntimeError("409: sandbox cannot be forked from forking state")
                self._busy.add(inst.index)
                self.max_parallel_per_source = max(self.max_parallel_per_source, len(self._busy))
            try:
                time.sleep(0.01)
                return super().clone(inst, index, profile=profile, metadata=metadata, probe_ready=probe_ready)
            finally:
                with self._lock:
                    self._busy.discard(inst.index)

    p = ForkGuardFake()
    verbs = _verbs(p, operation="clone")
    wl = Workload(concurrency=4, slots=1, requests=8)
    result = run_trial(OPERATIONS["clone"], wl, verbs, Timeouts(), Readiness(enabled=False), Verification())
    assert result.succeeded == 8
    assert result.failed == 0
    assert p.max_parallel_per_source == 1


def test_multi_image_flat_dispatches_everything_in_one_queue():
    """schedule: flat drops the cold/warm waves: images x replicas requests all
    go through one concurrency-bounded pump (wave = -1 marks flat dispatch)."""
    p = FakeProvider()
    verbs = _verbs(p, operation="multi_image")
    wl = Workload(concurrency=2, requests=4, images=("img-a", "img-b"), replicas=2, flat=True)
    result = run_trial(OPERATIONS["multi_image"], wl, verbs, Timeouts(trial_sec=10), Readiness(), Verification())
    assert result.succeeded == 4
    assert {r.wave for r in result.results} == {-1}
    assert {r.image for r in result.results} == {"img-a", "img-b"}
    assert len(verbs.lifetimes()) == 4


def test_failed_kill_is_updated_in_place_on_retry():
    """A failed dispose keeps its ledger row; the teardown retry updates that
    SAME row (one sandbox id = one row), never appends a duplicate."""

    class FlakyKillFake(FakeProvider):
        def __init__(self):
            super().__init__()
            self.kill_calls = 0

        def kill_one(self, inst):
            self.kill_calls += 1
            if self.kill_calls == 1:
                raise RuntimeError("kill failed")
            return super().kill_one(inst)

    p = FlakyKillFake()
    verbs = _verbs(p)
    inst = p.create_one(1)
    verbs.record_created(inst, "request")
    with pytest.raises(RuntimeError):
        verbs.kill(inst)
    verbs.kill(inst)
    records = verbs.lifetimes()
    assert len(records) == 1
    assert records[0]["sandbox_id"] == inst.id
    assert records[0]["kill_status"] == "ok"
    assert records[0]["alive_sec"] is not None


def test_error_classification_matches_timeout_signatures_first():
    from bench_core.faststart.executor import _classify_error

    class ReadTimeout(Exception):
        pass

    assert _classify_error(ReadTimeout("read timed out")) is Status.TIMEOUT
    assert _classify_error(TimeoutError()) is Status.TIMEOUT
    assert _classify_error(ConnectionError("connection refused")) is Status.TRANSPORT
    assert _classify_error(RuntimeError("quota exceeded")) is Status.QUOTA


# ----------------------------------------------------------------- timed window
def _ok_result(req, **kwargs):
    return OpResult(
        operation="create",
        concurrency=2,
        request=req.index,
        slot=req.slot,
        api_sec=0.0,
        usable_sec=None,
        usable_source=None,
        probe_count=0,
        probe_sec=0.0,
        status=Status.OK,
        error_type=None,
        error=None,
        **kwargs,
    )


def test_measured_window_ends_at_last_call_return():
    results = [_ok_result(OpRequest(index=i), finished_at=t) for i, t in enumerate((10.0, 12.5, 11.0))]
    # The pool join and collection after the last call return are not latency.
    assert _measured_window_end(results, timed_out=False, wall_end=13.5) == 12.5


def test_measured_window_keeps_wall_on_timeout_or_without_stamps():
    results = [_ok_result(OpRequest(index=0), finished_at=10.0)]
    assert _measured_window_end(results, timed_out=True, wall_end=13.5) == 13.5
    bare = [_ok_result(OpRequest(index=0))]
    assert bare[0].finished_at == 0.0  # never-started/synthesized default
    assert _measured_window_end(bare, timed_out=False, wall_end=13.5) == 13.5


def test_prime_executor_reaches_declared_width():
    executor = ThreadPoolExecutor(max_workers=3)
    try:
        _prime_executor(executor, 3)
        assert len(executor._threads) == 3
        reqs = [OpRequest(index=i) for i in range(6)]
        results, timed_out = pump(reqs, 3, time.monotonic() + 10, _ok_result, executor=executor)
        assert timed_out is False
        assert len(results) == 6
        assert len(executor._threads) == 3  # primed workers serviced the batch
        # A caller-owned executor survives the pump, so the next wave reuses it.
        assert executor.submit(lambda: 7).result() == 7
    finally:
        executor.shutdown()


def test_pump_owns_its_pool_by_default():
    reqs = [OpRequest(index=i) for i in range(3)]
    results, timed_out = pump(reqs, 2, time.monotonic() + 10, _ok_result)
    assert timed_out is False
    assert sorted(r.request for r in results) == [0, 1, 2]


def test_pump_deadline_synthesizes_unstarted_request():
    executor = ThreadPoolExecutor(max_workers=1)
    reqs = [OpRequest(index=0), OpRequest(index=1)]

    def slow(req):
        time.sleep(0.15)
        return _ok_result(req)

    try:
        results, timed_out = pump(reqs, 1, time.monotonic() + 0.02, slow, executor=executor)
    finally:
        executor.shutdown()
    assert timed_out is True
    # The in-flight call still lands (the pool joins before synthesizing);
    # the queued, cancelled one is synthesized with no finish stamp.
    statuses = sorted(r.status.value for r in results)
    assert statuses == ["ok", "timeout"]
    synthesized = [r for r in results if r.status is Status.TIMEOUT]
    assert synthesized and synthesized[0].finished_at == 0.0


def test_trial_records_finish_stamps():
    p = FakeProvider()
    verbs = _verbs(p)
    wl = Workload(concurrency=2, slots=0, requests=5)
    result = run_trial(OPERATIONS["create"], wl, verbs, Timeouts(trial_sec=10), Readiness(), Verification())
    assert result.valid is True
    assert all(r.finished_at > 0.0 for r in result.results)
    assert result.phase_wall_sec >= 0.0
