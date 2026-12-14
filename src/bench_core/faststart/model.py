"""faststart operation model: enums, the 8-row operation table, request/workload types.

The :data:`OPERATIONS` table is the single source of truth: the CLI, config
validation, capability derivation (:func:`requires`), and the report schema all
read it. Adding an operation is one new row; a provider difference is a
capability Protocol plus semantics metadata -- never a vendor ``if``.

Naming: one control-plane call is an *operation* here (not a "scenario" -- that
word belongs to the replay workflow's datasets). A *verb* is the atomic
provider action; a *trial* is one measurable unit (source x verb x dispose
under one workload); a *source* is the pre-created state an operation consumes.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

from env_provider import (
    CheckpointCapable,
    CloneCapable,
    EphemeralCapable,
    LifecycleCapable,
    RollbackCapable,
)


class Verb(Enum):
    """Atomic control-plane verb a provider implements (one capability each)."""

    CREATE = "create"
    KILL = "kill"
    SNAPSHOT = "snapshot"
    RESTORE = "restore"
    DELETE_SNAPSHOT = "delete_snapshot"
    ROLLBACK = "rollback"
    CLONE = "clone"
    PAUSE = "pause"
    RESUME = "resume"


class Source(Enum):
    """Pre-created state an operation consumes.

    ``slots = 0`` operations (``Source.NONE``) carry no source sandboxes; every
    other source prepares ``slots`` sandboxes before the timed window (and a
    checkpoint per source for ``RUNNING_SNAPSHOT``).
    """

    NONE = "none"
    RUNNING = "running"  # one running sandbox per slot
    RUNNING_SNAPSHOT = "running+snapshot"  # running sandbox + its checkpoint ref
    PAUSED = "paused"  # one paused sandbox per slot


class Dispose(Enum):
    """What happens to the operation's product when it succeeds (recycle path)."""

    NONE = "none"
    KILL = "kill"
    DELETE_SNAPSHOT = "delete_snapshot"


class Hold(Enum):
    """Where an operation's ``hold_sec`` dwell applies (pause/resume only)."""

    NONE = "none"
    PREPARE = "prepare"  # resume: dwell paused BEFORE the timed window
    TEARDOWN = "teardown"  # pause: dwell paused AFTER the timed window


class Schedule(Enum):
    """Request schedule: a flat queue or multi-image cold/warm waves."""

    FLAT = "flat"
    IMAGE_WAVES = "image_waves"


class VerifyCheck(Enum):
    """Optional correctness check an operation supports (``verify: sample|all``)."""

    NONE = "none"
    MARKER = "marker"  # cat the marker file inside the produced sandbox
    RESTORE = "restore"  # restore the produced checkpoint, then marker-check
    RESUME = "resume"  # resume the paused source, then marker-check


class Isolation(Enum):
    """Where a trial runs: this process, or a per-trial subprocess."""

    AUTO = "auto"
    PROCESS = "process"
    INPROCESS = "inprocess"


class Status(Enum):
    """Per-operation outcome. Failures never abort the trial; they are recorded."""

    OK = "ok"
    TIMEOUT = "timeout"
    TRANSPORT = "transport"
    QUOTA = "quota"
    SERVER = "server"


class VerifyStatus(Enum):
    NONE = "none"
    OK = "ok"
    FAILED = "failed"


@dataclass(frozen=True)
class Op:
    """One row of the operation table: source x verb x dispose + semantics."""

    name: str
    source: Source
    verb: Verb
    dispose: Dispose
    # How many times a source slot may serve this operation (None = unbounded;
    # 1 = pause/resume consume their source).
    source_uses: int | None
    # Default recycle: dispose the product synchronously after the call.
    # OFF by default everywhere -- recycling inside the timed window adds
    # backend load that skews the other in-flight measurements; products are
    # kept and reaped in the batch teardown instead. A suite may opt back in
    # with recycle: true for the operations that allow it.
    default_recycle: bool
    hold: Hold
    # Whether the operation has a "usable" caliber (driver probe -> usable_sec).
    usable: bool
    schedule: Schedule
    verify_check: VerifyCheck


OPERATIONS: dict[str, Op] = {
    "create": Op(
        name="create",
        source=Source.NONE,
        verb=Verb.CREATE,
        dispose=Dispose.KILL,
        source_uses=None,
        default_recycle=False,
        hold=Hold.NONE,
        usable=True,
        schedule=Schedule.FLAT,
        verify_check=VerifyCheck.NONE,
    ),
    "multi_image": Op(
        name="multi_image",
        source=Source.NONE,
        verb=Verb.CREATE,
        dispose=Dispose.KILL,
        source_uses=None,
        default_recycle=False,
        hold=Hold.NONE,
        usable=True,
        schedule=Schedule.IMAGE_WAVES,
        verify_check=VerifyCheck.NONE,
    ),
    "snapshot": Op(
        name="snapshot",
        source=Source.RUNNING,
        verb=Verb.SNAPSHOT,
        dispose=Dispose.DELETE_SNAPSHOT,
        source_uses=None,
        default_recycle=False,
        hold=Hold.NONE,
        usable=False,
        schedule=Schedule.FLAT,
        verify_check=VerifyCheck.RESTORE,
    ),
    "restore": Op(
        name="restore",
        source=Source.RUNNING_SNAPSHOT,
        verb=Verb.RESTORE,
        dispose=Dispose.KILL,
        source_uses=None,
        default_recycle=False,
        hold=Hold.NONE,
        usable=True,
        schedule=Schedule.FLAT,
        verify_check=VerifyCheck.MARKER,
    ),
    "rollback": Op(
        name="rollback",
        source=Source.RUNNING_SNAPSHOT,
        verb=Verb.ROLLBACK,
        dispose=Dispose.NONE,
        source_uses=None,
        default_recycle=False,
        hold=Hold.NONE,
        usable=False,
        schedule=Schedule.FLAT,
        verify_check=VerifyCheck.MARKER,
    ),
    "clone": Op(
        name="clone",
        source=Source.RUNNING,
        verb=Verb.CLONE,
        dispose=Dispose.KILL,
        source_uses=None,
        default_recycle=False,
        hold=Hold.NONE,
        usable=True,
        schedule=Schedule.FLAT,
        verify_check=VerifyCheck.MARKER,
    ),
    "pause": Op(
        name="pause",
        source=Source.RUNNING,
        verb=Verb.PAUSE,
        dispose=Dispose.NONE,
        source_uses=1,
        default_recycle=False,
        hold=Hold.TEARDOWN,
        usable=False,
        schedule=Schedule.FLAT,
        verify_check=VerifyCheck.RESUME,
    ),
    "resume": Op(
        name="resume",
        source=Source.PAUSED,
        verb=Verb.RESUME,
        dispose=Dispose.NONE,
        source_uses=1,
        default_recycle=False,
        hold=Hold.PREPARE,
        usable=True,
        schedule=Schedule.FLAT,
        verify_check=VerifyCheck.MARKER,
    ),
}

# Verbs each source shape needs beyond the operation's own verb.
SOURCE_VERBS: dict[Source, set[Verb]] = {
    Source.NONE: set(),
    Source.RUNNING: {Verb.CREATE, Verb.KILL},
    Source.RUNNING_SNAPSHOT: {Verb.CREATE, Verb.SNAPSHOT, Verb.DELETE_SNAPSHOT, Verb.KILL},
    Source.PAUSED: {Verb.CREATE, Verb.PAUSE, Verb.KILL},
}


DISPOSE_VERBS: dict[Dispose, set[Verb]] = {
    Dispose.NONE: set(),
    Dispose.KILL: {Verb.KILL},
    Dispose.DELETE_SNAPSHOT: {Verb.DELETE_SNAPSHOT},
}
VERB_CAPABILITY: dict[Verb, type] = {
    Verb.CREATE: EphemeralCapable,
    Verb.KILL: EphemeralCapable,
    Verb.SNAPSHOT: CheckpointCapable,
    Verb.RESTORE: CheckpointCapable,
    Verb.DELETE_SNAPSHOT: CheckpointCapable,
    Verb.ROLLBACK: RollbackCapable,
    Verb.CLONE: CloneCapable,
    Verb.PAUSE: LifecycleCapable,
    Verb.RESUME: LifecycleCapable,
}


def requires(op: Op) -> tuple[type, ...]:
    """The capability Protocols an operation needs, de-duplicated, in first-use order.

    Derived purely from the table (source verbs + the verb itself + dispose
    verbs), so the capability matrix can never drift from the operation
    semantics.
    """
    verbs = SOURCE_VERBS[op.source] | {op.verb} | DISPOSE_VERBS[op.dispose]
    return tuple(dict.fromkeys(VERB_CAPABILITY[v] for v in verbs))


def image_waves(images: list[str], replicas: int, concurrency: int) -> list[list[OpRequest]]:
    """multi_image's cold/warm schedule: wave 0 boots each image once (cold), later
    waves fill in the remaining replicas (warm). Waves run serially; within a
    wave, dispatch is bounded by ``concurrency``. ``batch_in_wave`` records the
    dispatch batch for diagnostics only -- the cold/warm definition stays
    ``wave == 0``.

    ``index`` is globally unique across the whole trial (``r * len(images) + i``),
    NOT the per-wave image position: providers key state (and docker names
    containers) by index, and multi_image keeps wave-0 products alive until
    teardown -- a reused index would overwrite live state and corrupt the
    per-sandbox lifetime ledger.
    """
    return [
        [
            OpRequest(
                index=r * len(images) + i,
                image=img,
                replica=r,
                wave=r,
                batch_in_wave=i // concurrency,
            )
            for i, img in enumerate(images)
        ]
        for r in range(replicas)
    ]


def flat_image_requests(images: list[str], replicas: int) -> list[OpRequest]:
    """multi_image's concurrency-driven schedule: every image x replicas request
    goes through ONE bounded pump (``concurrency`` in flight at a time), with no
    serial cold/warm waves. ``index`` stays globally unique; ``wave = -1`` marks
    flat dispatch, where cold/warm does not apply.
    """
    n = len(images)
    return [
        OpRequest(index=i, image=images[i % n], replica=i // n, wave=-1, batch_in_wave=0) for i in range(n * replicas)
    ]


@dataclass(frozen=True)
class OpRequest:
    """One timed request.

    ``slot = -1`` is the no-source sentinel (``Source.NONE`` operations and
    unbound requests), avoiding ``None`` branches in the executor; ``slot`` is
    otherwise ``index % slots``. ``multi_image`` requests carry their image,
    replica, wave (0 = cold) and dispatch batch-within-wave for diagnostics.
    """

    index: int
    slot: int = -1
    image: str | None = None
    replica: int | None = None
    wave: int = 0
    batch_in_wave: int = 0


@dataclass(frozen=True)
class Workload:
    """One trial's load shape: concurrency / slots / request count / reuse.

    ``slots = 0`` means the operation has no source sandboxes; sourceful
    operations default ``slots`` to the concurrency (planner-side). ``iterations``
    reuses each source slot that many times within the trial; ``recycle=None``
    reads the operation table's ``default_recycle``. ``images``/``replicas``
    are set only for the ``multi_image`` schedule.
    """

    concurrency: int
    slots: int = 0
    requests: int | None = None
    iterations: int = 1
    hold_sec: float = 0.0
    recycle: bool | None = None
    schedule: Schedule = Schedule.FLAT
    restore_source: str = "shared"  # shared | independent (restore only)
    verify: str = "none"  # none | sample | all
    images: tuple[str, ...] = ()
    replicas: int = 1
    # multi_image only: True = dispatch every image x replicas request through
    # ONE bounded pump (concurrency-driven, no cold/warm waves).
    flat: bool = False


@dataclass(frozen=True)
class Readiness:
    """Driver-side readiness probe (the tight loop behind ``usable_sec``).

    Providers are always called with ``probe_ready=False``; the driver probes
    ``exec(inst, probe_command)`` starting at ``interval_start_sec``, backing
    off by ``backoff`` up to ``interval_max_sec``. The probe is part of the
    load -- ``probe_count`` / ``probe_sec`` are recorded, never hidden.
    """

    enabled: bool = True
    interval_start_sec: float = 0.05
    backoff: float = 1.5
    interval_max_sec: float = 1.0
    timeout_sec: float = 300.0
    probe_command: str = "true"


@dataclass(frozen=True)
class Timeouts:
    """Layered timeouts: per request, per trial, teardown, child process."""

    request_sec: float = 300.0
    trial_sec: float = 3600.0
    teardown_sec: float = 300.0
    interrupt_grace_sec: float = 30.0
    child_startup_sec: float = 60.0


@dataclass(frozen=True)
class Verification:
    """Opt-in correctness verification (``verify: none | sample | all``).

    ``strict=True`` (default) makes a verification failure invalidate the trial;
    ``strict=False`` only reports. Verification is extra load and its mode is
    recorded with every trial so ``verify: all`` runs are never compared
    against ``verify: none`` runs as if they were the same experiment.
    """

    mode: str = "none"
    samples: int = 3
    strict: bool = True


@dataclass(frozen=True)
class Warmup:
    """Per-trial warm-up of the SAME operation the trial is about to measure.

    The warm-up runs inside the trial's own process (same provider client,
    same connection pool) before the timed window and is excluded from every
    statistic. ``requests``/``concurrency`` accept ``"auto"`` in the suite and
    are resolved per trial; a Trial always carries concrete integers.
    """

    enabled: bool = False
    requests: int = 1
    concurrency: int = 1


@dataclass(frozen=True)
class Trial:
    """One point of the swept matrix: operation x concurrency x repeat."""

    operation: str
    concurrency: int
    slots: int
    requests: int
    repeat: int
    isolation: Isolation
    timeouts: Timeouts
    readiness: Readiness
    verification: Verification
    # Index into the operation's body list (multi_image carries one body per
    # image-set entry); 0 for single-body operations.
    body_index: int = 0
    # multi_image only: replicas per image for THIS trial (the body may list
    # several replicas values, paired with concurrency via grid).
    replicas: int = 1
    # Optional template axis: when the suite lists several templates, each
    # trial pins one; index is its position in that list (-1 = no axis).
    template: str | None = None
    template_index: int = -1
    # Same-operation warm-up, resolved for THIS trial (suite "auto" already
    # turned into the trial's own requests/concurrency). Disabled by default.
    warmup: Warmup = field(default_factory=Warmup)


@dataclass
class OpResult:
    """One timed operation call -- the single truth the artifacts project.

    ``target`` is the product while the trial runs: a :class:`SandboxInstance`
    for create/restore/clone/resume/pause/rollback, the snapshot ref (str) for
    snapshot. Artifacts read ``sandbox_id`` off it generically.
    """

    operation: str
    concurrency: int
    request: int
    slot: int
    api_sec: float
    usable_sec: float | None
    usable_source: str | None
    probe_count: int
    probe_sec: float
    status: Status
    error_type: str | None
    error: str | None
    verify_status: VerifyStatus = VerifyStatus.NONE
    verify_sec: float = 0.0
    dispose_sec: float = 0.0
    dispose_status: str = "skipped"
    # perf_counter stamp of the operation call's return (0.0 = never started or
    # synthesized): the trial window ends at the last one, so pool join and
    # result collection never pad the measured time.
    finished_at: float = 0.0
    template: str | None = None
    image: str | None = None
    replica: int | None = None
    wave: int = 0
    batch_in_wave: int = 0
    target: object | None = None

    @property
    def sandbox_id(self) -> str | None:
        """The sandbox this call produced, when the target is a sandbox."""
        return getattr(self.target, "id", None)


@dataclass
class TrialResult:
    """Aggregated outcome of one trial (the summary's raw facts)."""

    results: list[OpResult] = field(default_factory=list)
    attempted: int = 0
    succeeded: int = 0
    failed: int = 0
    setup_sec: float = 0.0
    teardown_sec: float = 0.0
    phase_wall_sec: float = 0.0
    valid: bool = False
    invalid_reason: str | None = None
    timed_out: bool = False
    # Same-operation warm-up: excluded from every measured statistic above;
    # kept here so artifacts can report what was warmed and why it failed.
    warmup_results: list[OpResult] = field(default_factory=list)
    warmup_enabled: bool = False
    warmup_requests: int = 0
    warmup_concurrency: int = 0
    warmup_status: str = "disabled"  # disabled | ok | failed
    warmup_sec: float = 0.0
    warmup_error: str | None = None
