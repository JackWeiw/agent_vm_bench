"""E2B backend configuration (backend-only fields).

Host-agnostic stress params (total_count, create_batch, task_batch,
benchmark_*, browser, test, warmup, coding, document, report, workflow_type)
live on :class:`bench_core.config.KernelConfig`, read from the shared sections
of the unified YAML by :meth:`KernelConfig.from_raw`. This Config holds only the
e2b-specific knobs -- template, NUMA binding, sandbox IDs file, E2B SDK env --
read from the ``e2b:`` block of that YAML.

Credential fallback: when ``e2b_access_token`` / ``e2b_api_key`` are blank OR
hold a template placeholder (``your_e2b_access_token_here`` /
``your_e2b_api_key_here``, as shipped in the example YAMLs) on this Config,
:meth:`setup_e2b_env` reads them from the E2B CLI config
(``~/.e2b/config.json``), so a user can authenticate via the CLI config without
repeating key/token in YAML -- and a copied template still falls back rather
than sending the placeholder to the SDK as a real token. Mirrors
``e2b_bench/scripts/delete_sandbox.sh``.

Legacy ``e2b_bench`` keeps its own ``e2b_bench/config.py`` (with the old-schema
load_from_yaml / merge_with_args / from_args CLI flow and the full _FieldSpec
table); this module is the src kernel's backend config and is consumed only by
:func:`env_provider.e2b.build_provider`.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any


def _normalize_numa_bind(value: Any) -> list[int] | None:
    """Normalize numa_bind input to a canonical list of node IDs or None.

    Accepts an int (single node), a list of ints, None, or an empty string.
    Returns None (no binding) for None / empty / all-negative input. NUMA
    node 0 is valid and kept. Negative node IDs are dropped. Duplicate IDs
    are removed, preserving first-seen order.
    """
    # Treat empty string as "no binding" (defensive; YAML null is the norm)
    if value is None or value == "" or value == []:
        return None

    # Single int -> singleton list
    if isinstance(value, int) and not isinstance(value, bool):
        if value < 0:
            return None
        return [value]

    # List of ints: dedup preserving order, drop negative (node 0 is valid)
    if isinstance(value, list):
        seen = set()
        normalized: list[int] = []
        for item in value:
            # bool is a subclass of int; reject it explicitly
            if not isinstance(item, int) or isinstance(item, bool):
                raise TypeError(f"numa_bind list items must be ints, got {type(item).__name__}")
            if item < 0:
                continue
            if item in seen:
                continue
            seen.add(item)
            normalized.append(item)
        return normalized if normalized else None

    raise TypeError(f"numa_bind must be int, list[int], or null, got {type(value).__name__}")


def numa_node_for_index(index: int, nodes: int | list[int] | None) -> int | None:
    """Return the NUMA node for a sandbox at the given 0-based index.

    Round-robins across `nodes`. Accepts a list of ints, a single int (treated
    as a one-element list), or None (no binding). NUMA node 0 is valid. Returns
    None when `nodes` is None, an empty list, an empty string, or a negative
    int. Raises TypeError for other types, including bool.
    """
    if nodes is None or nodes == "" or nodes == []:
        return None

    # bool is a subclass of int; reject it explicitly (consistent with
    # _normalize_numa_bind) rather than letting len() fail later.
    if isinstance(nodes, bool):
        raise TypeError(f"numa_bind nodes must be int, list[int], or null, got {type(nodes).__name__}")

    # Tolerate a raw int (constructor passthrough) by treating it as a single node
    if isinstance(nodes, int):
        return nodes if nodes >= 0 else None

    return nodes[index % len(nodes)]


# Default E2B CLI config path. The E2B_CONFIG env var overrides it (mirrors
# e2b_bench/scripts/delete_sandbox.sh), so tests / alternate installs can point
# elsewhere without touching the real ~/.e2b/config.json.
DEFAULT_E2B_CONFIG_PATH = str(Path.home() / ".e2b" / "config.json")


# Placeholder values the example YAMLs ship for unset credentials
# (config/common/*.yaml). A user who copied the template verbatim would send
# these to the E2B SDK as real tokens; treat them as unset so the CLI-config
# (~/.e2b/config.json) fallback fills the gap instead.
PLACEHOLDER_CREDENTIALS = frozenset({"your_e2b_access_token_here", "your_e2b_api_key_here"})


def _resolved_credential(explicit: str, file_value: str) -> str:
    """Pick the credential to export: the explicit YAML/CLI value, else the file value.

    A blank or placeholder explicit value (the example YAMLs ship
    ``your_e2b_access_token_here`` / ``your_e2b_api_key_here``) is treated as
    unset, so the CLI-config value fills the gap rather than being shadowed by
    the placeholder. Returns "" when neither source supplies one, leaving the
    SDK env var unset (caller only exports on truthiness).
    """
    if explicit and explicit not in PLACEHOLDER_CREDENTIALS:
        return explicit
    return file_value


def _load_e2b_cli_config(path: str | None = None) -> dict[str, str]:
    """Read the E2B CLI config (~/.e2b/config.json) for credentials.

    Mirrors ``e2b_bench/scripts/delete_sandbox.sh``: the path defaults to
    ``~/.e2b/config.json`` and is overridable via the ``E2B_CONFIG`` env var.
    Returns ``{"api_key": ..., "access_token": ...}``; each is ``""`` when the
    file is absent, unreadable, or the key is missing, so callers fall back to
    it transparently without raising.
    """
    cfg_path = path or os.environ.get("E2B_CONFIG") or DEFAULT_E2B_CONFIG_PATH
    creds: dict[str, str] = {"api_key": "", "access_token": ""}
    try:
        with open(cfg_path, encoding="utf-8") as f:
            data = json.load(f)
        creds["api_key"] = str(data.get("teamApiKey") or "")
        creds["access_token"] = str(data.get("accessToken") or "")
    except (OSError, ValueError):
        # File absent / unreadable / bad JSON -> stay empty; setup_e2b_env then
        # just leaves the env vars unset (same behavior as before this fallback).
        pass
    return creds


@dataclass
class Config:
    """E2B backend configuration (backend-specific fields only)."""

    # E2B SDK environment variables (key/token fall back to ~/.e2b/config.json
    # in setup_e2b_env when left empty here).
    e2b_access_token: str = ""
    e2b_api_key: str = ""
    e2b_domain: str = "e2b.app"
    e2b_api_url: str = "http://localhost:3000"
    e2b_http_ssl: str = "false"  # exported as E2B_HTTP_SSL (legacy; the SDK ignores it)
    # Sandbox data-plane URL. When set, the SDK routes sandbox exec (envd) here
    # verbatim instead of building ``https://49983-{id}.{domain}`` -- the knob a
    # local AENV server needs (it proxies envd on a single host:port, no
    # per-sandbox subdomain). Empty -> SDK uses its subdomain build (cloud e2b).
    e2b_sandbox_url: str = ""

    # Sandbox creation knobs
    template: str = "openclaw-browser-v1"
    create_timeout: int = 86400  # Sandbox creation timeout (seconds)

    # NUMA binding for sandbox creation (e2b-only). Accepts an int (single
    # node), a list of ints (round-robin across nodes), or null (no binding).
    # Defaults to node 2. Normalized to a list or None by from_raw (see
    # _normalize_numa_bind); a bare Config() leaves the int default, which
    # numa_node_for_index tolerates. AENV has no NUMA-binding feature -- its
    # firecracker ignores the FC_BIND env var -- so from_raw force-clears this
    # to None for the aenv block; honored only by cloud e2b.
    numa_bind: int | list[int] | None = 2

    # Sandbox IDs file (for save/load sandbox IDs across runs)
    sandbox_ids_file: str | None = None

    # CCL CPU-affinity binding (AENV host-side: pin each sandbox's firecracker
    # -- every thread, one-shot at create -- to one sysfs-detected silicon L3
    # domain: AMD CCD / Kunpeng CL). Opt-in (off by default): needs root on the
    # AENV host. ccl_granularity: auto (L3 domains whenever sysfs exposes them
    # -- both AMD and Kunpeng bind at silicon granularity; NUMA only when the
    # host has none) | l3 | numa | socket | config (legacy arithmetic).
    # ccl_total_count / ccl_vcpus_per_ccl are the fallback arithmetic topology
    # (reference: 384 vCPU / 16 per CCL = 24 CCLs -- the new Kunpeng layout),
    # used only when sysfs detection finds nothing. See
    # :mod:`env_provider.aenv._ccl`. Only consulted by the AENV provider.
    ccl_bind: bool = False
    ccl_granularity: str = "auto"
    ccl_total_count: int = 24
    ccl_vcpus_per_ccl: int = 16
    # Optional cgroup-v1 cpuset root (e.g. /sys/fs/cgroup/cpuset/aenv) for
    # full per-sandbox NUMA binding: ccl_bind then moves each firecracker into
    # ``<root>/numa<N>`` (cpuset.cpus = the node's CPUs, cpuset.mems = the node,
    # cpuset.memory_migrate = 1) instead of only setting CPU affinity, so guest
    # RAM -- including pages faulted before the bind -- lives on the sandbox's
    # node too. ccl_granularity is ignored in this mode (a memory bind is
    # node-granular; sub-node domains would share one child and re-confine each
    # other). The deployment is expected to start the AENV server inside
    # ``<root>`` (cpuset.cpus/mems = the whole allowed set); this caps the
    # round-robin to that set even when it was not. Empty -> affinity-only.
    ccl_cpuset_root: str | None = None
    # Parallelism for the create_all bind pass. Each bind is a synchronous
    # page migration of that sandbox's guest RAM (cpuset.memory_migrate=1), so
    # a serial pass over a large fleet costs N x per-sandbox migration time.
    # 0 = auto (one worker per NUMA node -- migrations to the same node
    # serialize on kernel zone/LRU locks, so more just queue); 1 = serial;
    # > 1 = fixed.
    ccl_bind_workers: int = 0

    # AENV snapshot dir override. When set, the AenvProvider stats
    # ``<snapshot_dir>/<sandbox_id>/`` for per-pause overlaybd snapshot sizes.
    # None -> resolve from aenv_home_path / $AENV_HOME_PATH (see below), else
    # the /var/lib/aenv default. See aenv._resolve_snapshot_base.
    snapshot_dir: str | None = None
    # AENV server home path (the ``aenv_home_path`` YAML field). The persisted-
    # sandboxes tree lives under ``<home>/persisted-sandboxes/artifacts/``; this
    # is the primary source for the snapshot-scan base, so the path stays in the
    # YAML config alongside everything else (no shell env var to export).
    # $AENV_HOME_PATH / $AENV_HOME are kept as a lower-priority fallback.
    aenv_home_path: str | None = None

    # AENV-only Firecracker CPU pinning for cold-start trajectory perf
    # measurement. Comma-separated host CPU list, e.g. "2,3" for a 2-vCPU
    # sandbox. None -> no pinning. The AenvProvider post-create pass resolves
    # the FC pid via MMDS instanceID (= sandbox_id) and pins every thread
    # (fail-closed: a failed pin kills the sandbox). Honored ONLY from the
    # ``aenv:`` block: cloud e2b sandboxes run on e2b's infrastructure (no
    # host-level FC pid to pin), so from_raw force-clears it for the e2b
    # block. See AenvProvider._pin_fc.
    pin_cpus: str | None = None

    @classmethod
    def from_raw(cls, raw: dict[str, Any], block: str = "e2b") -> Config:
        """Build from the unified YAML's backend block (``e2b:`` by default).

        ``block`` selects which top-level YAML key to read (``e2b`` for the
        cloud e2b provider, ``aenv`` for the AENV provider, which reuses this
        Config shape). ``env`` nests under the block. ``numa_bind`` is
        normalized to a canonical list/None -- but force-cleared to None for
        the ``aenv`` block, whose firecracker has no NUMA-binding feature
        (FC_BIND is an e2b-only convention). Missing keys fall back to the
        dataclass defaults, so a minimal block still loads.
        """
        backend = raw.get(block) or {}
        env = backend.get("env") or {}
        return cls(
            e2b_access_token=env.get("E2B_ACCESS_TOKEN", ""),
            e2b_api_key=env.get("E2B_API_KEY", ""),
            e2b_domain=env.get("E2B_DOMAIN", "e2b.app"),
            e2b_api_url=env.get("E2B_API_URL", "http://localhost:3000"),
            e2b_http_ssl=env.get("E2B_HTTP_SSL", "false"),
            e2b_sandbox_url=env.get("E2B_SANDBOX_URL", ""),
            template=backend.get("template", "openclaw-browser-v1"),
            create_timeout=backend.get("create_timeout", 86400),
            # AENV has no NUMA-binding feature (firecracker ignores FC_BIND);
            # force-clear so even a stray aenv.numa_bind is a no-op. e2b honors it.
            numa_bind=None if block == "aenv" else _normalize_numa_bind(backend.get("numa_bind", 2)),
            sandbox_ids_file=backend.get("sandbox_ids_file"),
            snapshot_dir=backend.get("snapshot_dir"),
            aenv_home_path=backend.get("aenv_home_path"),
            # FC CPU pinning is an aenv-block-only knob. Cloud e2b sandboxes run
            # on e2b's infrastructure (no host-side firecracker pid to pin), so
            # force-clear whenever the e2b block is read; the aenv provider
            # reads its own block (block="aenv") and honors the key. Mirror of
            # the numa_bind force-clear for aenv, reversed.
            pin_cpus=backend.get("pin_cpus") if block == "aenv" else None,
            ccl_bind=bool(backend.get("ccl_bind", False)),
            ccl_granularity=str(backend.get("ccl_granularity") or "auto").lower(),
            ccl_total_count=backend.get("ccl_total_count", 24),
            ccl_vcpus_per_ccl=backend.get("ccl_vcpus_per_ccl", 16),
            ccl_cpuset_root=backend.get("ccl_cpuset_root") or None,
            ccl_bind_workers=int(backend.get("ccl_bind_workers") or 0),
        )

    def setup_e2b_env(self) -> None:
        """Set E2B SDK environment variables.

        Credentials fall back to the E2B CLI config (~/.e2b/config.json) when not
        set on this Config (YAML/CLI), so a user can authenticate via the CLI
        config without repeating key/token in YAML. A blank OR placeholder value
        (the example YAMLs ship ``your_e2b_access_token_here``) counts as "not
        set", so a copied template still falls back to the CLI config instead of
        sending the placeholder to the SDK. Mirrors
        ``e2b_bench/scripts/delete_sandbox.sh``.
        """
        file_creds = _load_e2b_cli_config()
        token = _resolved_credential(self.e2b_access_token, file_creds["access_token"])
        api_key = _resolved_credential(self.e2b_api_key, file_creds["api_key"])
        if token:
            os.environ["E2B_ACCESS_TOKEN"] = token
        if api_key:
            os.environ["E2B_API_KEY"] = api_key
        if self.e2b_domain:
            os.environ["E2B_DOMAIN"] = self.e2b_domain
        if self.e2b_api_url:
            os.environ["E2B_API_URL"] = self.e2b_api_url
        if self.e2b_http_ssl:
            os.environ["E2B_HTTP_SSL"] = self.e2b_http_ssl
        if self.e2b_sandbox_url:
            os.environ["E2B_SANDBOX_URL"] = self.e2b_sandbox_url
