"""CCL CPU-affinity binding tests for AenvProvider (no live firecracker/Linux).

Covers four layers:
1. Pure helpers: cpulist parse/format round-trips, ``get_ccl_cpu_affinity``
   fallback arithmetic.
2. Sysfs topology detection against fake ``/sys`` trees (zen4-style SMT L3
   layout, Kunpeng-style small-CL layout, NUMA, socket) and the
   ``select_ccl_domains`` granularity / auto cascade / arithmetic fallback.
3. ``bind_process_all_threads`` (all-thread one-shot binding: main first,
   task sweep, per-tid verification) + ``bind_ccl_affinity`` best-effort guard
   contract, and the resolver's setdefault cache (hit short-circuits, miss
   scans).
4. ``AenvProvider`` integration: ``create_all`` binds each sandbox iff ``ccl_bind``
   is on AND the replay mode is ``exec_only`` / ``exec_ephemeral`` (driven
   through the real SandboxManager + a fake e2b Sandbox, mirroring
   test_aenv_ephemeral). ``create_one`` binds in ``exec_ephemeral`` (the
   ephemeral create path; pid stable for the round) but skips in
   ``lifecycle`` (firecracker respawns per resume). ``resume``
   never re-binds (the resumed firecracker's pid is stale).
"""
from __future__ import annotations

import logging
import os
import threading

import pytest

import bench_core.task_runner.replay  # noqa: F401 -- registers the replay workflow
from bench_core.config import KernelConfig
from bench_core.task_runner.replay_config import ReplayConfig
from env_provider.aenv import AenvProvider
from env_provider.aenv import _ccl as ccl_mod
from env_provider.aenv._ccl import (
    LocalFirecrackerPidResolver,
    RESOLVER,
    bind_ccl_affinity,
    bind_cpuset_node,
    bind_process_all_threads,
    detect_l3_domains,
    detect_numa_domains,
    detect_socket_domains,
    format_cpu_list,
    get_ccl_cpu_affinity,
    numa_domain_count,
    parse_cpu_list,
    reset_ccl_cache,
    select_ccl_domains,
)
from env_provider.e2b.config import Config


@pytest.fixture(autouse=True)
def _fresh_ccl_caches():
    """Every test starts with empty pid + topology caches."""
    reset_ccl_cache()
    yield
    reset_ccl_cache()


# ----------------------------------------------------------------------- helpers
class _FakeSandboxCls:
    """Stand-in for ``e2b.Sandbox`` (static create/connect) -- one id per call."""

    def __init__(self):
        self.created = []

    def create(self, template, timeout=86400, envs=None, metadata=None):  # noqa: ARG002
        sid = f"sbx-{len(self.created) + 1}"
        sbx = _FakeSbx(sid)
        self.created.append((template, timeout, envs, metadata, sbx))
        return sbx

    def list(self):
        class _Paginator:
            has_next = False

            def next_items(self):
                return []

        return _Paginator()

    def connect(self, sid):
        return _FakeSbx(sid)


class _FakeSbx:
    def __init__(self, sid):
        self.sandbox_id = sid
        self.killed = False

        class _Commands:
            def run(self, cmd, user="root", timeout=60, **kw):  # noqa: ARG002
                class _R:
                    exit_code = 0
                    stdout = "Linux sbx 5.4.0 #1 x86_64 GNU/Linux"
                    stderr = ""

                return _R()

        self.commands = _Commands()

    def kill(self):
        self.killed = True


def _make_provider(monkeypatch, *, ccl_bind=False, total_count=1, replay_mode="exec_only", ccl_bind_workers=8):
    """Build an AenvProvider with a fake e2b SDK + an attached ReplayConfig.

    ``replay_mode`` defaults to ``exec_only`` (one of the two replay modes
    where CCL binds); pass ``"lifecycle"`` to exercise the skip path, ``None``
    for a non-replay workflow (browser/coding/document -- also binds), or
    ``"exec_ephemeral"`` for the create_one bind path.
    """
    monkeypatch.setattr("env_provider.e2b.manager.Sandbox", _FakeSandboxCls())
    wf = ReplayConfig(replay_mode=replay_mode) if replay_mode is not None else None
    cfg = KernelConfig(workflow_type="replay", total_count=total_count, workflow_config=wf)
    return AenvProvider(cfg, Config(ccl_bind=ccl_bind, ccl_bind_workers=ccl_bind_workers), threading.Event())


def _record_binds(monkeypatch):
    calls: list[tuple[str, int]] = []

    def _rec(sandbox_id, sandbox_index, config):  # noqa: ARG001
        calls.append((sandbox_id, sandbox_index))

    monkeypatch.setattr("env_provider.aenv.bind_ccl_affinity", _rec)
    return calls


# zen4/zen5-style SMT layout: Linux numbers physical cores first, siblings
# after -- CCD 0 = "0-7,192-199" (NOT the contiguous "0-15" the legacy
# arithmetic assumed, which spans two CCDs and no siblings).
ZEN4_L3 = ["0-7,192-199", "8-15,200-207"]
# Kunpeng-style: small CLs (4 CPUs, no SMT, contiguous) inside 2 NUMA nodes.
KUNPENG_L3 = [f"{i * 4}-{i * 4 + 3}" for i in range(16)]
KUNPENG_NUMA = ["0-31", "32-63"]


def _mk_sysfs(tmp_path, *, l3=(), numa=(), sockets=None):
    """Build a fake sysfs tree; returns its root. ``l3``: one cpulist string
    per domain (written to every member cpu's index3/shared_cpu_list, as the
    kernel does). ``sockets``: {cpu_id: package_id}."""
    cpu_root = tmp_path / "devices" / "system" / "cpu"
    cpu_root.mkdir(parents=True, exist_ok=True)
    for domain in l3:
        for cpu in parse_cpu_list(domain):
            idx3 = cpu_root / f"cpu{cpu}" / "cache" / "index3"
            idx3.mkdir(parents=True, exist_ok=True)
            (idx3 / "shared_cpu_list").write_text(domain + "\n", encoding="utf-8")
    for cpu, pkg in (sockets or {}).items():
        topo = cpu_root / f"cpu{cpu}" / "topology"
        topo.mkdir(parents=True, exist_ok=True)
        (topo / "physical_package_id").write_text(f"{pkg}\n", encoding="utf-8")
    for node, cpulist in enumerate(numa):
        node_dir = tmp_path / "devices" / "system" / "node" / f"node{node}"
        node_dir.mkdir(parents=True, exist_ok=True)
        (node_dir / "cpulist").write_text(cpulist + "\n", encoding="utf-8")
    return tmp_path


def _fake_sched(monkeypatch, tids_fn, default_mask=None):
    """Monkeypatch os.sched_setaffinity/getaffinity + _task_tids.

    ``tids_fn(pid)`` lists the process's threads; ``default_mask`` is what an
    *unbound* tid reports from getaffinity (defaults to 256 free CPUs -- wide
    enough for the SMT >200 ids). Returns the live mask dict {tid: set[int]} --
    only bound tids appear in it.
    """
    masks: dict[int, set[int]] = {}
    free = set(range(256)) if default_mask is None else default_mask

    def _set(tid, cpus):
        masks[tid] = set(cpus)

    def _get(tid):
        return masks.get(tid, free)

    monkeypatch.setattr(os, "sched_setaffinity", _set, raising=False)
    monkeypatch.setattr(os, "sched_getaffinity", _get, raising=False)
    monkeypatch.setattr(ccl_mod, "_task_tids", tids_fn)
    return masks


# ----------------------------------------------------------- get_ccl_cpu_affinity
def test_get_ccl_cpu_affinity_default_topology():
    # 384 vCPU / 16 per CCL = 24 CCLs.
    assert get_ccl_cpu_affinity(0, 24, 16) == list(range(0, 16))
    assert get_ccl_cpu_affinity(23, 24, 16) == list(range(368, 384))


def test_get_ccl_cpu_affinity_wraps_round_robin():
    # index 24 wraps back to CCL 0 (24 % 24 == 0).
    assert get_ccl_cpu_affinity(24, 24, 16) == list(range(0, 16))


def test_get_ccl_cpu_affinity_custom_topology():
    # 2 CCLs of 4 vCPUs each: idx 0 -> [0..3], idx 1 -> [4..7], idx 2 wraps.
    assert get_ccl_cpu_affinity(0, 2, 4) == [0, 1, 2, 3]
    assert get_ccl_cpu_affinity(1, 2, 4) == [4, 5, 6, 7]
    assert get_ccl_cpu_affinity(2, 2, 4) == [0, 1, 2, 3]


# ------------------------------------------------------- cpulist parse / format
def test_parse_cpu_list():
    assert parse_cpu_list("0-7,192-199") == set(range(8)) | set(range(192, 200))
    assert parse_cpu_list("3") == {3}
    assert parse_cpu_list("") == set()
    assert parse_cpu_list("0-1,junk,5") == {0, 1, 5}  # garbage parts skipped


def test_format_cpu_list_roundtrip():
    for text in ("0-7,192-199", "0-15", "3", "0-3,8-11,20"):
        assert format_cpu_list(parse_cpu_list(text)) == text
    assert format_cpu_list(set()) == ""


# ------------------------------------------------------------ sysfs detection
def test_detect_l3_domains_zen4_dedupes_and_sorts(tmp_path):
    root = _mk_sysfs(tmp_path, l3=ZEN4_L3)
    assert detect_l3_domains(root) == [
        set(range(8)) | set(range(192, 200)),
        set(range(8, 16)) | set(range(200, 208)),
    ]


def test_detect_l3_domains_missing_sysfs(tmp_path):
    assert detect_l3_domains(tmp_path) == []


def test_detect_numa_domains(tmp_path):
    root = _mk_sysfs(tmp_path, numa=KUNPENG_NUMA)
    assert detect_numa_domains(root) == [set(range(32)), set(range(32, 64))]


def test_numa_domain_count_follows_parent_cpuset_mems(tmp_path):
    # Auto worker count targets the nodes the deployment allows: a 4-node host
    # confined to two nodes must report 2, not 4.
    sysfs = _mk_sysfs(tmp_path / "sys", numa=["0-63", "64-127", "128-191", "192-255"])
    root = tmp_path / "cpuset"
    root.mkdir()
    (root / "cpuset.mems").write_text("0-1\n", encoding="utf-8")

    assert numa_domain_count(sysfs_root=sysfs) == 4
    assert numa_domain_count(str(root), sysfs_root=sysfs) == 2


def test_detect_socket_domains(tmp_path):
    root = _mk_sysfs(tmp_path, sockets={0: 0, 1: 0, 2: 1, 3: 1})
    assert detect_socket_domains(root) == [{0, 1}, {2, 3}]


# ---------------------------------------------------------- select_ccl_domains
def test_select_auto_prefers_l3_on_zen4(tmp_path):
    root = _mk_sysfs(tmp_path, l3=ZEN4_L3, numa=["0-15,192-207", "8-15,200-207"])
    domains, source = select_ccl_domains(Config(), root)
    # auto always prefers L3 when sysfs exposes it (no capacity-based downgrade).
    assert source == "sysfs-l3(auto)"
    assert domains[0] == parse_cpu_list("0-7,192-199")


def test_select_auto_binds_kunpeng_at_cl_granularity(tmp_path):
    # Kunpeng exposes its CLs via index3 -> auto binds at CL granularity even
    # though NUMA nodes exist (no capacity-based NUMA downgrade).
    root = _mk_sysfs(tmp_path, l3=KUNPENG_L3, numa=KUNPENG_NUMA)
    domains, source = select_ccl_domains(Config(), root)
    assert source == "sysfs-l3(auto)"
    assert len(domains) == 16
    assert domains[0] == {0, 1, 2, 3}


def test_select_auto_numa_only_when_no_l3(tmp_path):
    root = _mk_sysfs(tmp_path, numa=KUNPENG_NUMA)
    domains, source = select_ccl_domains(Config(), root)
    assert source == "sysfs-numa(auto: no l3 domains)"
    assert domains == [set(range(32)), set(range(32, 64))]


def test_select_granularity_config_skips_detection(tmp_path):
    root = _mk_sysfs(tmp_path, l3=ZEN4_L3)
    domains, source = select_ccl_domains(Config(ccl_granularity="config"), root)
    assert source == "config-arithmetic"
    assert len(domains) == 24
    assert domains[0] == set(range(16))


def test_select_granularity_l3_forced(tmp_path):
    root = _mk_sysfs(tmp_path, l3=KUNPENG_L3, numa=KUNPENG_NUMA)
    domains, source = select_ccl_domains(Config(ccl_granularity="l3"), root)
    assert source == "sysfs-l3"
    assert len(domains) == 16  # no NUMA fallback when explicitly forced


def test_select_explicit_granularity_without_sysfs_falls_back(tmp_path, caplog):
    with caplog.at_level(logging.WARNING):
        domains, source = select_ccl_domains(Config(ccl_granularity="l3"), tmp_path)
    assert source == "config-arithmetic"
    assert len(domains) == 24
    assert any("falling back to config arithmetic" in r.message for r in caplog.records)


def test_select_unknown_granularity_warns_and_autos(tmp_path, caplog):
    root = _mk_sysfs(tmp_path, l3=ZEN4_L3)
    with caplog.at_level(logging.WARNING):
        _, source = select_ccl_domains(Config(ccl_granularity="ccd"), root)
    assert source == "sysfs-l3(auto)"
    assert any("Unknown ccl_granularity" in r.message for r in caplog.records)


def test_select_caches_until_reset(tmp_path):
    root = _mk_sysfs(tmp_path, l3=ZEN4_L3)
    first = select_ccl_domains(Config(), root)
    # A different config/root is ignored while the cache is warm...
    assert select_ccl_domains(Config(ccl_granularity="config"), tmp_path) == first
    reset_ccl_cache()
    _, source = select_ccl_domains(Config(ccl_granularity="config"), tmp_path)
    assert source == "config-arithmetic"


# ------------------------------------------------------------- bind_ccl_affinity
def test_bind_ccl_skips_without_sched_setaffinity(monkeypatch):
    # On a non-Linux host (no os.sched_setaffinity) the bind is a warned skip.
    monkeypatch.delattr(os, "sched_setaffinity", raising=False)
    assert bind_ccl_affinity("sbx-1", 0, Config()) is False


def test_bind_ccl_skips_without_sandbox_id(monkeypatch):
    monkeypatch.setattr(os, "sched_setaffinity", lambda pid, mask: None, raising=False)
    assert bind_ccl_affinity("", 0, Config()) is False


def test_bind_ccl_skips_when_pid_unresolved(monkeypatch):
    monkeypatch.setattr(ccl_mod, "CCL_PID_RESOLVE_ATTEMPTS", 1)
    monkeypatch.setattr(os, "sched_setaffinity", lambda pid, mask: None, raising=False)
    reset_ccl_cache()
    # No firecrackers on the host -> scan finds nothing -> resolve returns None.
    monkeypatch.setattr(LocalFirecrackerPidResolver, "_scan_pids", lambda self, t: (0, 0))
    assert bind_ccl_affinity("sbx-1", 0, Config()) is False


def test_bind_ccl_success_verified_all_threads(monkeypatch, tmp_path):
    monkeypatch.setattr(ccl_mod, "CCL_PID_RESOLVE_ATTEMPTS", 1)
    monkeypatch.setattr(ccl_mod, "_SYSFS_ROOT", tmp_path)  # empty -> arithmetic fallback
    RESOLVER._pid_map["sbx-1"] = 999
    # Cached pid -> cache hit, no scan, no liveness check.
    masks = _fake_sched(monkeypatch, lambda pid: [999, 1000, 1001])

    assert bind_ccl_affinity("sbx-1", 0, Config()) is True
    # Domain 0 of the fallback arithmetic = cpus 0-15, applied to EVERY thread
    # (main 999 + vCPU tids 1000/1001), not just the main one.
    assert masks == {tid: set(range(16)) for tid in (999, 1000, 1001)}


def test_bind_ccl_uses_detected_l3_domain_not_arithmetic(monkeypatch, tmp_path):
    # Regression: on an SMT host the arithmetic block for index 1 would be
    # cpus 16-31; the detected CCD 1 is "8-15,200-207".
    root = _mk_sysfs(tmp_path, l3=ZEN4_L3)
    monkeypatch.setattr(ccl_mod, "_SYSFS_ROOT", root)
    monkeypatch.setattr(ccl_mod, "CCL_PID_RESOLVE_ATTEMPTS", 1)
    RESOLVER._pid_map["sbx-2"] = 999
    masks = _fake_sched(monkeypatch, lambda pid: [999, 1000])

    assert bind_ccl_affinity("sbx-2", 1, Config()) is True
    expected = set(range(8, 16)) | set(range(200, 208))
    assert masks == {999: expected, 1000: expected}


def test_bind_ccl_remaps_domains_outside_the_task_cpuset(monkeypatch, tmp_path):
    # A cpuset-confined firecracker must land on a domain it can actually use:
    # domain 0-15 is outside 16-47, so sandbox_index 0 binds the first usable
    # domain instead of skipping (skip would leave this sandbox unpinned).
    root = _mk_sysfs(tmp_path, l3=[f"{i * 16}-{i * 16 + 15}" for i in range(3)])
    monkeypatch.setattr(ccl_mod, "_SYSFS_ROOT", root)
    monkeypatch.setattr(ccl_mod, "CCL_PID_RESOLVE_ATTEMPTS", 1)
    RESOLVER._pid_map["sbx-9"] = 999
    masks = _fake_sched(monkeypatch, lambda pid: [999], default_mask=set(range(16, 48)))

    assert bind_ccl_affinity("sbx-9", 0, Config()) is True
    assert masks[999] == set(range(16, 32))


def test_bind_cpuset_node_writes_node_cgroup(monkeypatch, tmp_path):
    # CPU + memory bind in one move: cpuset.cpus = domain, mems = the node it
    # covers, memory_migrate on (moves already-faulted guest RAM), pid in procs.
    sysfs = _mk_sysfs(tmp_path / "sys", numa=["0-63", "64-127"])
    root = tmp_path / "cpuset"
    root.mkdir()
    (root / "cgroup.procs").write_text("", encoding="utf-8")  # looks like a cgroup
    _fake_sched(monkeypatch, lambda pid: [pid], default_mask=set(range(64, 128)))  # post-move mask

    ok, detail = bind_cpuset_node(4321, set(range(64, 128)), root, sysfs)

    target = root / "numa1"
    assert (target / "cpuset.cpus").read_text() == "64-127"
    assert (target / "cpuset.mems").read_text() == "1"
    assert (target / "cpuset.memory_migrate").read_text() == "1"
    assert (target / "cgroup.procs").read_text() == "4321"
    assert ok
    assert "numa1" in detail


def test_bind_cpuset_node_unverified_when_pid_has_no_live_thread(tmp_path):
    # No mask to read back (pid gone / no sched_getaffinity) is NOT a verified
    # bind -- same contract as bind_process_all_threads.
    sysfs = _mk_sysfs(tmp_path / "sys", numa=["0-63", "64-127"])
    root = tmp_path / "cpuset"
    root.mkdir()
    (root / "cgroup.procs").write_text("", encoding="utf-8")

    ok, detail = bind_cpuset_node(4321, set(range(64, 128)), root, sysfs)

    assert not ok
    assert "no_live_thread_to_verify" in detail


def test_bind_cpuset_node_false_when_mask_escapes_domain(monkeypatch, tmp_path):
    # A move that did not take effect (mask still outside the node) is a failed
    # bind, so the caller logs a WARNING and falls back to affinity.
    sysfs = _mk_sysfs(tmp_path / "sys", numa=["0-63", "64-127"])
    root = tmp_path / "cpuset"
    root.mkdir()
    (root / "cgroup.procs").write_text("", encoding="utf-8")
    _fake_sched(monkeypatch, lambda pid: [pid], default_mask=set(range(256)))

    ok, detail = bind_cpuset_node(4321, set(range(64, 128)), root, sysfs)

    assert not ok
    assert "effective=0-255" in detail


def test_bind_cpuset_node_refuses_plain_directory(tmp_path):
    # A stray plain dir must not collect junk files: no cgroup.procs -> skip.
    sysfs = _mk_sysfs(tmp_path / "sys", numa=["0-63", "64-127"])
    root = tmp_path / "notacgroup"
    root.mkdir()

    ok, detail = bind_cpuset_node(4321, set(range(64, 128)), root, sysfs)

    assert not ok
    assert "not a cgroup" in detail
    assert list(root.iterdir()) == []


def test_bind_ccl_cpuset_root_round_robin_matches_parent_node_count(monkeypatch, tmp_path):
    # Nodes per socket vary by host (1P = 2 nodes on Kunpeng 920, 4 on other
    # layouts): the round-robin is sandbox_index % <nodes in the parent>, never
    # a hardcoded 2.
    sysfs = _mk_sysfs(tmp_path, numa=["0-63", "64-127", "128-191", "192-255"])
    monkeypatch.setattr(ccl_mod, "_SYSFS_ROOT", sysfs)
    monkeypatch.setattr(ccl_mod, "CCL_PID_RESOLVE_ATTEMPTS", 1)
    RESOLVER._pid_map["sbx-3"] = 999
    _fake_sched(monkeypatch, lambda pid: [999], default_mask=set(range(256)))
    moved: list[tuple[int, set[int]]] = []
    monkeypatch.setattr(
        ccl_mod, "bind_cpuset_node", lambda pid, domain, root, sysfs: moved.append((pid, domain)) or (True, "rec")
    )

    def _root(name: str, cpus: str, mems: str):
        path = tmp_path / name
        path.mkdir()
        (path / "cpuset.cpus").write_text(cpus + "\n", encoding="utf-8")
        (path / "cpuset.mems").write_text(mems + "\n", encoding="utf-8")
        return path

    # All 4 nodes allowed -> index 2 lands on node 2.
    all_nodes = _root("cg4", "0-255", "0-3")
    cfg = Config(ccl_bind=True, ccl_granularity="numa", ccl_cpuset_root=str(all_nodes))
    assert bind_ccl_affinity("sbx-3", 2, cfg) is True
    assert moved[-1] == (999, set(range(128, 192)))

    # Parent capped to socket 0 -> only nodes 0-1 alternate; index 3 -> node 1.
    socket0 = _root("cg2", "0-127", "0-1")
    cfg = Config(ccl_bind=True, ccl_granularity="numa", ccl_cpuset_root=str(socket0))
    assert bind_ccl_affinity("sbx-3", 3, cfg) is True
    assert moved[-1] == (999, set(range(64, 128)))


def test_bind_ccl_cpuset_root_forces_numa_domains(monkeypatch, tmp_path):
    # Children are keyed by node, so sub-node domains (L3/CL) would share one
    # child and rewrite each other's cpuset.cpus, silently re-confining earlier
    # sandboxes. A cpuset root must override ccl_granularity to NUMA.
    sysfs = _mk_sysfs(
        tmp_path,
        numa=["0-63", "64-127"],
        l3=[f"{i * 16}-{i * 16 + 15}" for i in range(8)],
    )
    monkeypatch.setattr(ccl_mod, "_SYSFS_ROOT", sysfs)
    monkeypatch.setattr(ccl_mod, "CCL_PID_RESOLVE_ATTEMPTS", 1)
    RESOLVER._pid_map["sbx-4"] = 999
    _fake_sched(monkeypatch, lambda pid: [999], default_mask=set(range(128)))
    moved: list[set[int]] = []
    monkeypatch.setattr(
        ccl_mod, "bind_cpuset_node", lambda pid, domain, root, sysfs: moved.append(domain) or (True, "rec")
    )
    root = tmp_path / "cg"
    root.mkdir()
    (root / "cpuset.cpus").write_text("0-127\n", encoding="utf-8")

    cfg = Config(ccl_bind=True, ccl_granularity="l3", ccl_cpuset_root=str(root))
    assert bind_ccl_affinity("sbx-4", 1, cfg) is True
    assert moved[-1] == set(range(64, 128))  # the whole node, not one CL


def test_bind_ccl_cpuset_failure_falls_back_to_affinity(monkeypatch, tmp_path):
    sysfs = _mk_sysfs(tmp_path, numa=["0-63", "64-127"])
    monkeypatch.setattr(ccl_mod, "_SYSFS_ROOT", sysfs)
    monkeypatch.setattr(ccl_mod, "CCL_PID_RESOLVE_ATTEMPTS", 1)
    RESOLVER._pid_map["sbx-5"] = 999
    masks = _fake_sched(monkeypatch, lambda pid: [999, 1000])
    monkeypatch.setattr(ccl_mod, "bind_cpuset_node", lambda pid, domain, root, sysfs: (False, "not a cgroup"))
    cfg = Config(ccl_bind=True, ccl_granularity="numa", ccl_cpuset_root=str(tmp_path / "missing"))

    assert bind_ccl_affinity("sbx-5", 0, cfg) is True
    assert masks == {999: set(range(64)), 1000: set(range(64))}


def test_bind_ccl_setaffinity_failure_is_false(monkeypatch, tmp_path):
    monkeypatch.setattr(ccl_mod, "CCL_PID_RESOLVE_ATTEMPTS", 1)
    monkeypatch.setattr(ccl_mod, "_SYSFS_ROOT", tmp_path)
    RESOLVER._pid_map["sbx-1"] = 999

    def _fail(pid, mask):
        raise OSError(1, "operation not permitted")

    monkeypatch.setattr(os, "sched_getaffinity", lambda pid: set(range(16)), raising=False)
    monkeypatch.setattr(os, "sched_setaffinity", _fail, raising=False)
    assert bind_ccl_affinity("sbx-1", 0, Config()) is False


# ------------------------------------------------- bind_process_all_threads
def test_bind_all_threads_covers_every_tid(monkeypatch):
    masks = _fake_sched(monkeypatch, lambda pid: [999, 1000, 1001])
    ok, detail = bind_process_all_threads(999, set(range(8)))
    assert ok
    assert "threads=3" in detail
    assert masks == {tid: set(range(8)) for tid in (999, 1000, 1001)}


def test_bind_second_pass_covers_late_thread(monkeypatch):
    # A thread that appears during the bind (vCPU spawn race) is caught by the
    # convergence re-list -- no polling needed.
    calls = {"n": 0}

    def tids(pid):
        calls["n"] += 1
        return [999] if calls["n"] == 1 else [999, 1002]

    masks = _fake_sched(monkeypatch, tids)
    ok, _ = bind_process_all_threads(999, set(range(8)))
    assert ok
    assert masks.get(1002) == set(range(8))


def test_bind_verify_fails_when_a_tid_escapes(monkeypatch):
    # Regression for the old verified=True false-positive: a vCPU thread whose
    # setaffinity silently did not stick MUST fail the per-tid verification.
    masks = _fake_sched(monkeypatch, lambda pid: [999, 1000])

    def _set(tid, cpus):
        if tid != 1000:  # 1000 escapes the bind
            masks[tid] = set(cpus)

    monkeypatch.setattr(os, "sched_setaffinity", _set, raising=False)
    ok, detail = bind_process_all_threads(999, set(range(8)))
    assert not ok
    assert "mismatched_tids=[1000]" in detail


def test_bind_intersects_task_allowed_mask(monkeypatch):
    # A cpuset-restricted firecracker can only use part of a domain: bind the
    # permitted subset (the kernel would narrow a partial request anyway) and
    # report it as narrowed, not as a failure.
    masks = _fake_sched(monkeypatch, lambda pid: [999], default_mask=set(range(8)) | set(range(200, 208)))
    ok, detail = bind_process_all_threads(999, set(range(8, 16)) | set(range(200, 208)))
    assert ok
    assert masks[999] == set(range(200, 208))
    assert "narrowed_to=200-207 (requested=8-15,200-207)" in detail


def test_bind_skips_when_no_cpu_is_permitted(monkeypatch):
    # Regression: an L3 domain entirely outside the task's cgroup cpuset made
    # the bare setaffinity return EINVAL(22) -- the kernel rejects a mask with
    # no permitted CPU. The bind must skip with the cause named instead.
    def _einval(tid, cpus):  # noqa: ARG001
        attempted.append(tid)
        raise OSError(22, "Invalid argument")

    attempted: list[int] = []
    _fake_sched(monkeypatch, lambda pid: [999], default_mask=set(range(16, 32)))
    monkeypatch.setattr(os, "sched_setaffinity", _einval, raising=False)
    ok, detail = bind_process_all_threads(999, set(range(16)))
    assert not ok
    assert "skip:" in detail and "task_allowed=16-31" in detail
    assert attempted == []  # setaffinity never attempted


def test_bind_main_setaffinity_failure(monkeypatch):
    def _raise(tid, cpus):
        raise OSError(1, "operation not permitted")

    monkeypatch.setattr(os, "sched_setaffinity", _raise, raising=False)
    monkeypatch.setattr(os, "sched_getaffinity", lambda pid: set(range(8)), raising=False)
    ok, detail = bind_process_all_threads(999, set(range(8)))
    assert not ok
    assert "failed" in detail


def test_bind_verify_false_when_process_dies_mid_bind(monkeypatch):
    # A firecracker that exits between the bind and the verify must not report
    # verified=True: every getaffinity raises, so zero threads were checked.
    _fake_sched(monkeypatch, lambda pid: [999])

    def _raise_get(tid):
        raise OSError(3, "no such process")

    monkeypatch.setattr(os, "sched_getaffinity", _raise_get, raising=False)
    ok, detail = bind_process_all_threads(999, set(range(8)))
    assert not ok
    assert "no_live_thread_to_verify" in detail


# ------------------------------------------------------------- resolver cache
def test_resolver_cache_hit_short_circuits(monkeypatch):
    monkeypatch.setattr(ccl_mod, "CCL_PID_RESOLVE_ATTEMPTS", 1)
    reset_ccl_cache()
    RESOLVER._pid_map["sbx-1"] = 999
    scanned = {"count": 0}
    monkeypatch.setattr(
        LocalFirecrackerPidResolver, "_scan_pids", lambda self, t: scanned.__setitem__("count", 1) or (0, 0)
    )
    assert RESOLVER.resolve_firecracker_pid("sbx-1", attempts=1, timeout_sec=0.1) == 999
    assert scanned["count"] == 0  # no scan on a cache hit


def test_resolver_cache_miss_scans(monkeypatch):
    monkeypatch.setattr(ccl_mod, "CCL_PID_RESOLVE_ATTEMPTS", 1)
    reset_ccl_cache()

    def _scan(self, t):
        self._pid_map["sbx-1"] = 1000  # scan populates the cache
        return (1, 1)

    monkeypatch.setattr(LocalFirecrackerPidResolver, "_scan_pids", _scan)
    assert RESOLVER.resolve_firecracker_pid("sbx-1", attempts=1, timeout_sec=0.1) == 1000


# ----------------------------------------------------- AenvProvider integration
def test_create_all_binds_each_sandbox_in_exec_only(monkeypatch):
    provider = _make_provider(monkeypatch, ccl_bind=True, total_count=3)
    calls = _record_binds(monkeypatch)
    provider.create_all()
    # One bind per created sandbox; indices 0..2, ids sbx-1..sbx-3.
    assert {idx for _, idx in calls} == {0, 1, 2}
    assert {sid for sid, _ in calls} == {"sbx-1", "sbx-2", "sbx-3"}


def test_create_all_binds_run_in_parallel(monkeypatch):
    # A serial pass over a large fleet multiplies the per-sandbox migration
    # time; ccl_bind_workers > 1 must overlap the binds. The barrier only
    # releases when two binds are in flight at once.
    provider = _make_provider(monkeypatch, ccl_bind=True, total_count=8, ccl_bind_workers=4)
    barrier = threading.Barrier(2, timeout=10)
    calls: list[tuple[str, int]] = []

    def _overlap(sandbox_id, sandbox_index, config):  # noqa: ARG001
        barrier.wait()
        calls.append((sandbox_id, sandbox_index))

    monkeypatch.setattr("env_provider.aenv.bind_ccl_affinity", _overlap)
    provider.create_all()
    assert {idx for _, idx in calls} == set(range(8))


def test_create_all_auto_workers_follow_numa_nodes(monkeypatch):
    # ccl_bind_workers=0 -> one worker per NUMA node: migrations to the same
    # node serialize on kernel zone/LRU locks, so more workers just queue.
    monkeypatch.setattr("env_provider.aenv.numa_domain_count", lambda cpuset_root=None: 2)
    provider = _make_provider(monkeypatch, ccl_bind=True, total_count=4, ccl_bind_workers=0)
    barrier = threading.Barrier(2, timeout=10)
    calls: list[tuple[str, int]] = []

    def _overlap(sandbox_id, sandbox_index, config):  # noqa: ARG001
        barrier.wait()
        calls.append((sandbox_id, sandbox_index))

    monkeypatch.setattr("env_provider.aenv.bind_ccl_affinity", _overlap)
    provider.create_all()
    assert {idx for _, idx in calls} == set(range(4))


def test_create_all_binds_serially_with_one_worker(monkeypatch):
    provider = _make_provider(monkeypatch, ccl_bind=True, total_count=3, ccl_bind_workers=1)
    calls = _record_binds(monkeypatch)
    provider.create_all()
    assert [idx for _, idx in calls] == [0, 1, 2]


def test_create_all_skips_ccl_in_lifecycle(monkeypatch, caplog):
    provider = _make_provider(monkeypatch, ccl_bind=True, total_count=3, replay_mode="lifecycle")
    calls = _record_binds(monkeypatch)
    with caplog.at_level(logging.WARNING):
        provider.create_all()
    assert calls == []  # lifecycle respawns the firecracker -> no bind
    assert any("lifecycle" in r.message for r in caplog.records)


def test_create_all_binds_without_replay_mode(monkeypatch):
    # Non-replay workflows (browser / coding / document) create the fleet once
    # and never pause it -> the firecracker pid is stable, so ccl_bind applies.
    provider = _make_provider(monkeypatch, ccl_bind=True, total_count=1, replay_mode=None)
    calls = _record_binds(monkeypatch)
    provider.create_all()
    assert calls == [("sbx-1", 0)]


def test_create_all_skips_ccl_when_disabled(monkeypatch):
    provider = _make_provider(monkeypatch, ccl_bind=False, total_count=3)
    calls = _record_binds(monkeypatch)
    provider.create_all()
    assert calls == []


def test_create_one_binds_in_exec_ephemeral(monkeypatch):
    # exec_ephemeral: create_one IS the create path and the firecracker pid is
    # stable for the round (no pause/resume) -> bind right after a successful
    # create, reusing create_all's _bind_ccl (best-effort).
    provider = _make_provider(monkeypatch, ccl_bind=True, replay_mode="exec_ephemeral")
    calls = _record_binds(monkeypatch)
    provider.create_one(1, template="swb-a")
    assert len(calls) == 1
    # e2b sandbox_id string + 0-based CCL index (sandbox_id 1 -> index 0).
    assert calls[0] == ("sbx-1", 0)


def test_create_one_bind_failure_is_best_effort(monkeypatch):
    # A bind that raises must not unwind a successful create (best-effort):
    # _bind_ccl wraps it in try/except -> WARNING, the sandbox stays usable.
    provider = _make_provider(monkeypatch, ccl_bind=True, replay_mode="exec_ephemeral")

    def _raise(sandbox_id, sandbox_index, config):  # noqa: ARG001
        raise RuntimeError("bind blew up")

    monkeypatch.setattr("env_provider.aenv.bind_ccl_affinity", _raise)
    inst = provider.create_one(1, template="swb-a")  # must NOT raise
    assert inst.is_alive is True


def test_resume_never_binds(monkeypatch):
    # lifecycle: create_one skips the bind (firecracker respawns per resume),
    # so the create path here leaves calls empty before we even call resume.
    provider = _make_provider(monkeypatch, ccl_bind=True, replay_mode="lifecycle")
    calls = _record_binds(monkeypatch)
    inst = provider.create_one(1)
    assert calls == []

    # resume swaps the handle (Sandbox.connect) and does NOT re-bind -- a
    # resumed firecracker respawned under a new pid; re-resolving would block
    # the stress path. CCL binds at create time only (exec_only's create_all /
    # exec_ephemeral's create_one), never on resume.
    import env_provider.aenv as aenv_mod

    monkeypatch.setattr(aenv_mod.Sandbox, "connect", staticmethod(lambda sid: _FakeSbx(sid)))
    provider.resume(inst)
    assert calls == []


# ----------------------------------------------------------------- config wiring
def test_config_from_raw_reads_ccl_fields():
    cfg = Config.from_raw(
        {
            "aenv": {
                "ccl_bind": True,
                "ccl_granularity": "NUMA",
                "ccl_total_count": 8,
                "ccl_vcpus_per_ccl": 32,
            }
        },
        block="aenv",
    )
    assert cfg.ccl_bind is True
    assert cfg.ccl_granularity == "numa"  # normalized to lower-case
    assert cfg.ccl_total_count == 8
    assert cfg.ccl_vcpus_per_ccl == 32


def test_config_ccl_defaults_off():
    cfg = Config.from_raw({"aenv": {}}, block="aenv")
    assert cfg.ccl_bind is False
    assert cfg.ccl_granularity == "auto"
    assert cfg.ccl_total_count == 24
    assert cfg.ccl_vcpus_per_ccl == 16


def test_config_ccl_granularity_null_becomes_auto():
    # An explicit YAML null (uncommented `ccl_granularity:` with no value) must
    # default to auto, not stringify to the bogus "none".
    cfg = Config.from_raw({"aenv": {"ccl_granularity": None}}, block="aenv")
    assert cfg.ccl_granularity == "auto"


def test_config_aenv_ignores_numa_bind():
    # AENV has no NUMA-binding feature (its firecracker ignores the e2b FC_BIND
    # env var), so from_raw force-clears numa_bind for the aenv block even when
    # the YAML sets it. Cloud e2b still honors the field (default node 2).
    assert Config.from_raw({"aenv": {"numa_bind": 2}}, block="aenv").numa_bind is None
    assert Config.from_raw({"aenv": {"numa_bind": [2, 3]}}, block="aenv").numa_bind is None
    assert Config.from_raw({"e2b": {}}).numa_bind == [2]
    assert Config.from_raw({"e2b": {"numa_bind": [2, 3]}}).numa_bind == [2, 3]
