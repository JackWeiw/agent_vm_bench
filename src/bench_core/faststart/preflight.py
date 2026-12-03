"""Provider-side preflight helpers: construction, capability matrix, suite checks.

All of these work on the provider CLASS (no construction) or construct through
the kernel's own ``build_provider`` path -- they never talk to a backend.
"""
from __future__ import annotations

import logging
from pathlib import Path

from bench_core.faststart.model import OPERATIONS, Trial
from env_provider import ScopedCleanupCapable

logger = logging.getLogger(__name__)


def _provider_class(name: str):
    from bench_core.bench import _PROVIDERS

    import importlib

    module_path, class_name = _PROVIDERS[name]
    return getattr(importlib.import_module(module_path), class_name)


def _build_provider(name: str, suite):
    """Construct the provider exactly the way the bench kernel does (one config shape)."""
    import yaml

    from bench_core.bench import build_provider
    from bench_core.config import KernelConfig

    cfg = KernelConfig(total_count=1, workflow_type="faststart")
    # BaseSandboxManager validates the kernel config against the workflow
    # registry -- the faststart workflow is registered by importing
    # bench_core.faststart.workflow (see the module docstring). Nothing
    # dispatches on the label: faststart always calls create paths with
    # probe_ready=False, and the ReadyChecker's faststart probe is a plain
    # command check should any call site ever reach it.
    raw = {}
    if suite.base_config:
        base = Path(suite.base_config)
        if not base.exists() and suite.path is not None:
            # Relative base_config resolves against the suite's directory
            # (mirrors _load_images), not the driver's CWD.
            base = suite.path.parent / suite.base_config
        raw = yaml.safe_load(base.read_text(encoding="utf-8")) or {}
    # Provider blocks may also live directly in the suite YAML (the
    # self-contained form the shipped suites use); inline wins over base.
    from bench_core.bench import _PROVIDERS

    raw.update({key: value for key, value in suite.raw.items() if key in _PROVIDERS})
    provider = build_provider(name, cfg, raw)
    # The bench kernel calls prepare_env() before any provider use (it exports
    # the E2B_*/OPEN_SANDBOX_* credentials and validates the backend config) --
    # faststart must do the same or the SDKs run unauthenticated.
    provider.prepare_env()
    return provider


def _capability_matrix(suite, plan: list[Trial]) -> dict:
    """operation -> support + semantics, derived from class-level capabilities (no construction)."""
    from bench_core.faststart.model import requires

    provider_cls = _provider_class(suite.provider)
    matrix = {}
    for name in {t.operation for t in plan}:
        op = OPERATIONS[name]
        caps = requires(op)
        supported = all(issubclass(provider_cls, cap) for cap in caps)
        matrix[name] = {
            "supported": supported,
            "required_capabilities": [cap.__name__ for cap in caps],
            "profile_fields": sorted(getattr(provider_cls, "supported_profile_fields", [])),
            "resources_supported": getattr(provider_cls, "resources_supported", False),
            "scoped_cleanup": issubclass(provider_cls, ScopedCleanupCapable),
            "snapshot_kind": getattr(provider_cls, "snapshot_kind", "unknown"),
            "restore_kind": getattr(provider_cls, "restore_kind", "unknown"),
            "clone_kind": getattr(provider_cls, "clone_kind", "unknown"),
            "pause_kind": getattr(provider_cls, "pause_kind", "unknown"),
            "concurrent_restore_same_snapshot": getattr(provider_cls, "concurrent_restore_same_snapshot", False),
        }
    return matrix


def _preflight_boot(suite, provider_cls) -> None:
    """Fail fast on boot fields the provider cannot honor.

    The boot spec comes from the selected provider block (template/image/
    resources) plus the optional template axis. A field the provider declares
    unsupported would make the measurement describe the wrong shape (say
    2vCPU/2GiB in the config but the provider's default image at run time),
    so this is always fatal -- never a silent drift.
    """
    supported = getattr(provider_cls, "supported_profile_fields", frozenset())
    resources_supported = getattr(provider_cls, "resources_supported", False)
    boot = suite.boot
    problems: list[str] = []
    if boot.template and "template" not in supported:
        problems.append("template")
    if suite.templates and "template" not in supported:
        problems.append("templates")
    if boot.image and "image" not in supported:
        problems.append("image")
    if boot.resources and ("resources" not in supported or not resources_supported):
        problems.append("resources")
    if not problems:
        return
    raise SystemExit(
        f"the {suite.provider!r} block uses field(s) unsupported by the provider: "
        f"{problems} (supported: {sorted(supported)}) -- fix the config or pick a "
        "provider that honors it; a benchmark must not silently measure a different shape"
    )


def _preflight_semantics(suite, plan: list[Trial], provider_cls) -> None:
    """restore_source=shared needs concurrent restores of one snapshot; fail fast otherwise."""
    if "restore" not in suite.operations:
        return
    for body_index, body in enumerate(suite.operations["restore"]):
        if body.get("restore_source", "shared") != "shared":
            continue
        for trial in plan:
            if trial.operation != "restore" or trial.body_index != body_index:
                continue
            if trial.requests > trial.slots and not getattr(provider_cls, "concurrent_restore_same_snapshot", False):
                raise SystemExit(
                    "restore_source=shared requires concurrent_restore_same_snapshot=True; "
                    "use restore_source=independent or a provider that supports it"
                )
