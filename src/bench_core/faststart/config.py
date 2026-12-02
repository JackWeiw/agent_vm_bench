"""faststart suite config: YAML load/validate, plan expansion, isolation resolution.

One suite YAML sweeps operations x profiles x concurrency x requests. The
operations section maps an operation name to ONE body (a mapping) or SEVERAL
(multi_image image-sets are a list); every body is normalized to a list so the
planner treats them uniformly. The :data:`OPERATIONS` table drives validation:
a key that only makes sense for one operation (``hold_sec`` on pause/resume,
``restore_source`` on restore, image lists on multi_image) is rejected
anywhere else -- fail-fast, never a silent drop.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from bench_core.faststart.model import (
    OPERATIONS,
    Isolation,
    Op,
    Readiness,
    Timeouts,
    Trial,
    Verification,
    Workload,
)
from env_provider import CreateProfile

logger = logging.getLogger(__name__)

# Keys any operation body may carry; per-operation restrictions are applied on
# top (hold_sec -> pause/resume, image lists -> multi_image, ...).
_ALLOWED_BODY_KEYS = {
    "concurrency",
    "requests",
    "iterations",
    "repeats",
    "slots",
    "hold_sec",
    "recycle",
    "grid",
    "restore_source",
    "verify",
    "image_list_file",
    "image_pattern",
    "image_count",
    "replicas",
}
# Operations whose product may be recycled synchronously (the table's
# default_recycle may be overridden only here).
_RECYCLABLE_OPERATIONS = {"create", "multi_image", "snapshot", "restore", "clone"}
_VERIFY_VALUES = ("none", "sample", "all")
_GRIDS = ("product", "zip")


@dataclass
class SuiteConfig:
    """Parsed suite YAML. ``operations`` bodies are normalized to lists."""

    provider: str = "fake"
    base_config: str | None = None
    isolation: str = "auto"
    max_live: int | None = None
    # Calm-down after each trial's teardown, before the next trial starts: the
    # backend needs a quiet period or the reaping churn of the previous batch
    # skews the next batch's measurements.
    cooldown_sec: float = 0.0
    path: Path | None = None
    readiness: Readiness = field(default_factory=Readiness)
    timeouts: Timeouts = field(default_factory=Timeouts)
    verification: Verification = field(default_factory=Verification)
    profiles: dict[str, CreateProfile] = field(default_factory=dict)
    # operation -> list of bodies (a YAML mapping normalizes to a one-item list).
    operations: dict[str, list[dict]] = field(default_factory=dict)
    raw: dict = field(default_factory=dict)

    @property
    def operation_names(self) -> list[str]:
        return list(self.operations)


def _one_or_list(value) -> list:
    if value is None:
        return []
    return list(value) if isinstance(value, list | tuple) else [value]


def _readiness(raw: dict) -> Readiness:
    return Readiness(
        enabled=bool(raw.get("enabled", True)),
        interval_start_sec=raw.get("interval_start_ms", 50) / 1000.0,
        backoff=float(raw.get("backoff", 1.5)),
        interval_max_sec=raw.get("interval_max_ms", 1000) / 1000.0,
        timeout_sec=float(raw.get("timeout_sec", 300)),
        probe_command=raw.get("probe_command", "true"),
    )


def _profiles_from(raw: dict, path: Path) -> dict[str, CreateProfile]:
    """Resolve ``profiles_from``: a bulk profile source (file or pattern).

    - ``file``: one profile per line, ``label: template/image`` (or a bare
      value -- the value doubles as the label).
    - ``pattern`` + ``count`` (+ optional ``label_prefix``): ``count`` labels
      ``<prefix>000..`` each mapped to ``pattern.format(i=i)`` -- 100 templates
      in one line instead of 100.
    """
    src = raw.get("profiles_from") or {}
    if not isinstance(src, dict) or not src:
        raise ValueError("profiles_from must be a mapping with 'file' or 'pattern'+'count'")
    entries: list[tuple[str, str | None]] = []
    if src.get("file"):
        base = path.parent
        fpath = base / src["file"]
        if not fpath.exists():
            fpath = Path(src["file"])
        if not fpath.exists():
            raise ValueError(f"profiles_from.file not found: {src['file']}")
        for line_no, line in enumerate(fpath.read_text(encoding="utf-8").splitlines(), start=1):
            value = line.strip()
            if not value or value.startswith("#"):
                continue
            label, sep, template = value.partition(":")
            if sep:
                entries.append((label.strip(), template.strip()))
            else:
                entries.append((value, value))
    elif src.get("pattern"):
        count = int(src.get("count", 0))
        if count < 1:
            raise ValueError("profiles_from.count must be >= 1 when pattern is set")
        prefix = src.get("label_prefix", "img")
        entries = [(f"{prefix}{i:03d}", src["pattern"].format(i=i)) for i in range(count)]
    else:
        raise ValueError("profiles_from needs either 'file' or 'pattern'+'count'")
    if not entries:
        raise ValueError("profiles_from resolved to zero profiles")
    # Only set the field the provider actually uses: aenv has
    # supported_profile_fields={"template"}, sandboxsched={"image"} — setting
    # both would trip the preflight on real backends.
    field = src.get("field", "template")  # template | image
    if field not in ("template", "image"):
        raise ValueError(f"profiles_from.field must be template|image, got {field!r}")
    if field == "template":
        return {label: CreateProfile(label=label, template=template) for label, template in entries}
    return {label: CreateProfile(label=label, image=template) for label, template in entries}


def _derive_default_profile(raw: dict, provider: str) -> dict[str, CreateProfile]:
    """A missing ``profiles`` section derives one default profile from the
    selected provider's own ``template``/``image`` -- single-template suites
    carry no boilerplate.

    ``aenv-go`` inherits key-by-key from the ``aenv:`` block (its own block
    only carries overrides), so the derivation merges the same way.
    """
    block_key = provider.replace("-", "_")
    block = dict(raw.get(provider) or {}) or dict(raw.get(block_key) or {})
    if block_key == "aenv_go":
        block = {**(raw.get("aenv") or {}), **block}
    template = block.get("template")
    image = block.get("image")
    if not template and not image:
        operations = set(raw.get("operations") or {})
        if operations and operations <= {"multi_image"}:
            # multi_image is driven by its image list: every request overrides
            # the profile with its wave's image, so the plan only needs a
            # placeholder profile -- a multi_image-only suite needs no template.
            return {"default": CreateProfile(label="default")}
        raise ValueError(
            f"profiles is empty and the {provider!r} block carries no "
            "template/image to derive a default profile from -- set template "
            "in the provider block (multi_image-only suites read their images "
            "from the operation body)"
        )
    return {"default": CreateProfile(label="default", template=template, image=image)}


def load_suite(path: str | Path) -> SuiteConfig:
    """Parse a suite YAML into a :class:`SuiteConfig` (structural only; see validate_suite)."""
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    if raw.get("profiles") and raw.get("profiles_from"):
        raise ValueError("use either profiles: or profiles_from: -- not both")
    profiles = {
        label: CreateProfile(
            label=label,
            template=(body or {}).get("template"),
            image=(body or {}).get("image"),
            resources=(body or {}).get("resources"),
        )
        for label, body in (raw.get("profiles") or {}).items()
    }
    if not profiles and raw.get("profiles_from"):
        profiles = _profiles_from(raw, Path(path))
    operations: dict[str, list[dict]] = {}
    for name, body in (raw.get("operations") or {}).items():
        if isinstance(body, list):
            operations[name] = [dict(item) for item in body]
        elif isinstance(body, dict):
            operations[name] = [dict(body)]
        else:
            raise ValueError(f"operation {name!r}: body must be a mapping or a list of mappings")
    isolation = raw.get("isolation", "auto")
    if isolation not in ("auto", "process", "inprocess"):
        raise ValueError(f"isolation must be auto|process|inprocess, got {isolation!r}")
    t = raw.get("timeouts") or {}
    v = raw.get("verification") or {}
    default_mode = v.get("default_mode", "none")
    if default_mode not in _VERIFY_VALUES:
        # A typo like "sampl" would otherwise silently enable verification and,
        # with strict, invalidate every trial.
        raise ValueError(f"verification.default_mode must be one of {_VERIFY_VALUES}, got {default_mode!r}")
    return SuiteConfig(
        provider=raw.get("provider", "fake"),
        base_config=raw.get("base_config"),
        isolation=isolation,
        max_live=raw.get("max_live"),
        cooldown_sec=float(raw.get("cooldown_sec", 0.0) or 0.0),
        path=Path(path),
        readiness=_readiness(raw.get("readiness") or {}),
        timeouts=Timeouts(
            request_sec=float(t.get("request_sec", 300)),
            trial_sec=float(t.get("trial_sec", 3600)),
            teardown_sec=float(t.get("teardown_sec", 300)),
            interrupt_grace_sec=float(t.get("interrupt_grace_sec", 30)),
            child_startup_sec=float(t.get("child_startup_sec", 60)),
        ),
        verification=Verification(
            mode=default_mode,
            samples=int(v.get("samples", 3)),
            strict=bool(v.get("strict", True)),
        ),
        profiles=profiles if profiles else _derive_default_profile(raw, raw.get("provider", "fake")),
        operations=operations,
        raw=raw,
    )


def _load_images(body: dict, suite: SuiteConfig) -> list[str]:
    """Resolve a multi_image body's image list (file relative to the suite, or pattern)."""
    if body.get("image_list_file"):
        base = suite.path.parent if suite.path else Path(".")
        path = base / body["image_list_file"]
        if not path.exists():
            path = Path(body["image_list_file"])
        return [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if body.get("image_pattern") and body.get("image_count"):
        return [body["image_pattern"].format(i=i) for i in range(int(body["image_count"]))]
    return []


def validate_suite(suite: SuiteConfig) -> None:
    """Fail fast on anything the operation table forbids; warn on soft conflicts."""
    unknown_ops = set(suite.operations) - set(OPERATIONS)
    if unknown_ops:
        raise ValueError(f"unknown operations: {sorted(unknown_ops)}")
    if not suite.profiles:
        raise ValueError("suite.profiles must not be empty")
    if suite.cooldown_sec < 0:
        raise ValueError("cooldown_sec must be >= 0")
    for name, bodies in suite.operations.items():
        op = OPERATIONS[name]
        for body in bodies:
            _validate_body(name, op, body, suite)


def _validate_body(name: str, op: Op, body: dict, suite: SuiteConfig) -> None:
    unknown = set(body) - _ALLOWED_BODY_KEYS
    if unknown:
        raise ValueError(f"{name}: unknown keys {sorted(unknown)}")

    def _only(operation_names: set[str], key: str) -> None:
        if key in body and name not in operation_names:
            raise ValueError(f"{name}: {key} is only valid for {sorted(operation_names)}")

    _only({"pause", "resume"}, "hold_sec")
    _only({"restore"}, "restore_source")
    _only({"multi_image"}, "image_list_file")
    _only({"multi_image"}, "image_pattern")
    _only({"multi_image"}, "image_count")
    _only({"multi_image"}, "replicas")
    _only(_RECYCLABLE_OPERATIONS, "recycle")

    if body.get("verify") is not None:
        if op.verify_check.value == "none":
            raise ValueError(f"{name}: verify is not supported for this operation")
        if body["verify"] not in _VERIFY_VALUES:
            raise ValueError(f"{name}: verify must be one of {_VERIFY_VALUES}")
    if body.get("restore_source") not in (None, "shared", "independent"):
        raise ValueError(f"{name}: restore_source must be shared|independent")
    if body.get("grid") not in (None, *_GRIDS):
        raise ValueError(f"{name}: grid must be product|zip")

    concs = [int(c) for c in _one_or_list(body.get("concurrency", 1))]
    if any(c < 1 for c in concs):
        raise ValueError(f"{name}: concurrency must be >= 1")

    hold_sec = body.get("hold_sec")
    if hold_sec is not None and float(hold_sec) < 0:
        # A negative dwell would raise from time.sleep deep inside the executor.
        raise ValueError(f"{name}: hold_sec must be >= 0")

    if op.source.value == "none" and body.get("slots"):
        raise ValueError(f"{name}: slots must be 0 for source-less operations")

    if name in ("pause", "resume"):
        iterations = body.get("iterations")
        if iterations is not None and int(iterations) != 1:
            raise ValueError(f"{name}: a source is consumed by one call, iterations must be 1")
        slots = int(body.get("slots", concs[0]))
        if slots < 1:
            raise ValueError(f"{name}: slots must be >= 1")
        requests = body.get("requests")
        if requests is not None and max(int(r) for r in _one_or_list(requests)) > slots:
            raise ValueError(f"{name}: requests exceed slots (a paused/resumed source serves one call)")

    if name == "multi_image":
        replicas = int(body.get("replicas", 1))
        if replicas < 1:
            raise ValueError(f"{name}: replicas must be >= 1")
        if not _load_images(body, suite):
            raise ValueError(f"{name}: image_list_file or image_pattern+image_count must resolve to a non-empty list")
        if body.get("iterations") is not None:
            logger.warning("%s: iterations is ignored for multi_image (requests = images x replicas)", name)

    reqs = _one_or_list(body.get("requests"))
    iterations_set = body.get("iterations")
    if reqs and iterations_set is not None:
        logger.warning("%s: both requests and iterations are set; iterations is ignored for the request count", name)
    if name not in ("pause", "resume") and reqs:
        for conc in concs:
            if conc > max(int(r) for r in reqs):
                logger.warning("%s: concurrency %d exceeds requests (queue never saturates)", name, conc)


def _requests_for(name: str, body: dict, slots: int, iterations: int, suite: SuiteConfig) -> int:
    if name == "multi_image":
        return len(_load_images(body, suite)) * int(body.get("replicas", 1))
    if body.get("requests") is not None:
        return int(_one_or_list(body["requests"])[0])
    return slots * iterations


def expand_plan(
    suite: SuiteConfig,
    *,
    operations: list[str] | None = None,
    profiles: list[str] | None = None,
    concurrency: list[int] | None = None,
    repeats: int | None = None,
) -> list[Trial]:
    """Expand the suite into the concrete trial list (operation x body x profile x concurrency x repeat).

    ``operations`` / ``profiles`` / ``concurrency`` are orthogonal CLI filters;
    ``repeats`` overrides every body's ``repeats``. ``grid`` pairs concurrency
    with requests lists elementwise (``zip``) or fully (``product``, default).
    """
    op_filter = set(operations) if operations else None
    profile_filter = set(profiles) if profiles else None
    conc_filter = set(concurrency) if concurrency else None
    plan: list[Trial] = []
    for name, bodies in suite.operations.items():
        if op_filter and name not in op_filter:
            continue
        op = OPERATIONS[name]
        for body_index, body in enumerate(bodies):
            concs = [int(c) for c in _one_or_list(body.get("concurrency", 1))] or [1]
            reqs_raw = body.get("requests")
            reqs = [int(r) for r in _one_or_list(reqs_raw)] if reqs_raw is not None else None
            pairs: list[tuple[int, int | None]] = []
            if reqs is None:
                pairs = [(conc, None) for conc in concs]
            elif body.get("grid", "product") == "zip":
                if len(reqs) != len(concs):
                    logger.warning(
                        "%s: grid=zip with %d concurrencies and %d requests; pairing up to the shorter list",
                        name,
                        len(concs),
                        len(reqs),
                    )
                pairs = list(zip(concs, reqs))
            else:
                pairs = [(conc, req) for conc in concs for req in reqs]
            for profile in suite.profiles:
                if profile_filter and profile not in profile_filter:
                    continue
                for conc, req_value in pairs:
                    if conc_filter and conc not in conc_filter:
                        continue
                    slots = int(body.get("slots", conc)) if op.source.value != "none" else 0
                    iterations = int(body.get("iterations", 1))
                    requests = (
                        req_value if req_value is not None else _requests_for(name, body, slots, iterations, suite)
                    )
                    if name == "restore" and body.get("restore_source") == "independent":
                        # One source + snapshot per request: setup cost is O(requests).
                        if requests >= 100:
                            logger.warning(
                                "%s: restore_source=independent with %d requests "
                                "prepares %d source sandboxes + snapshots before the timed window",
                                name,
                                requests,
                                requests,
                            )
                        slots = requests
                    repeat_count = int(repeats if repeats is not None else body.get("repeats", 1))
                    for repeat in range(repeat_count):
                        plan.append(
                            Trial(
                                operation=name,
                                profile=profile,
                                concurrency=conc,
                                slots=slots,
                                requests=requests,
                                repeat=repeat,
                                isolation=resolve_isolation(suite.provider, suite.isolation),
                                timeouts=suite.timeouts,
                                readiness=suite.readiness,
                                verification=Verification(
                                    mode=body.get("verify") or suite.verification.mode,
                                    samples=suite.verification.samples,
                                    strict=suite.verification.strict,
                                ),
                                body_index=body_index,
                            )
                        )
    return plan


def resolve_isolation(provider: str, setting: str) -> Isolation:
    """``auto`` runs fake/docker in-process (trusted local backends) and everything else in a subprocess."""
    if setting == "process":
        return Isolation.PROCESS
    if setting == "inprocess":
        return Isolation.INPROCESS
    return Isolation.INPROCESS if provider in ("fake", "docker") else Isolation.PROCESS


def workload_for(suite: SuiteConfig, trial: Trial) -> Workload:
    """Build the executor's Workload for a planned trial (reads the trial's own body)."""
    body = op_body(suite, trial)
    op = OPERATIONS[trial.operation]
    images = tuple(_load_images(body, suite)) if trial.operation == "multi_image" else ()
    return Workload(
        concurrency=trial.concurrency,
        slots=trial.slots,
        requests=trial.requests,
        iterations=int(body.get("iterations", 1)),
        hold_sec=float(body.get("hold_sec", 0.0) or 0.0),
        recycle=None if body.get("recycle") is None else bool(body["recycle"]),
        schedule=op.schedule,
        restore_source=body.get("restore_source", "shared"),
        verify=trial.verification.mode,
        images=images,
        replicas=int(body.get("replicas", 1)),
    )


def op_body(suite: SuiteConfig, trial: Trial) -> dict:
    """The operation body a trial was planned from (multi_image has one per image-set)."""
    return suite.operations[trial.operation][trial.body_index]
