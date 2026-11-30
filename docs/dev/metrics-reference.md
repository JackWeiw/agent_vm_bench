# Metrics Reference

This document describes every metric produced by the **two active instrumentation paths** in Agent VM Bench:

- **Part I — `bench_core` kernel** (`src/bench_core/`, `bench-core` CLI): the host-agnostic stress kernel. Sandbox **creation timing** + **workflow task metrics** (browser / coding / document).
- **Part II — `vm_monitor`** (`vm_monitor/`, `vm-monitor` CLI): host-level VMM monitoring. Real-time Excel sheets + dark-themed SVG time-curve reports covering host CPU/memory, disk I/O, NUMA, swap, page-cache pressure, and (when enabled) external hardware profilers.

The frozen legacy OpenStack **batch summary** (`batch_summary_*.xlsx`, produced by `batch_test_scheduler.py`) is intentionally **not** covered here — it aggregates cross-run and is retained only for existing OpenStack users. See `usage-guide.md` for that path.

---

## Table of contents

**Part I — `bench_core` kernel**
- [1.1 Creation timing report (`--create-only`)](#11-creation-timing-report---create-only)
- [1.2 Data model fields](#12-data-model-fields)
- [1.3 Workflow task metrics](#13-workflow-task-metrics)
- [1.4 Round-robin comparison](#14-round-robin-comparison)
- [1.5 Final benchmark report structure](#15-final-benchmark-report-structure)

**Part II — `vm_monitor` host-level metrics**
- [2.1 Always-on sheets](#21-always-on-sheets)
- [2.2 Self-collected timeline sheets](#22-self-collected-timeline-sheets--now-in-host_resourcesxlsx)
- [2.3 External hardware profiler sheets](#23-external-hardware-profiler-sheets---enable-capture)
- [2.4 Embedded Excel charts](#24-embedded-excel-charts)
- [2.5 SVG reports](#25-svg-reports)
- [2.6 Per-sample history field reference](#26-per-sample-history-field-reference)
- [2.7 Collection sources & calculation formulas](#27-collection-sources--calculation-formulas)

**Analysis**
- [3. Using metrics for bottleneck identification](#3-using-metrics-for-bottleneck-identification)

---

## Part I — `bench_core` kernel metrics

The full workflow run writes a single text report to the config's `report.output_dir` as `{filename_prefix}_{YYYYMMDD_HHMMSS}.txt` (sections 1.1–1.5). `--create-only` mode logs a shorter creation-timing report to the logger and exits without writing a file (`bench.py`).

## 1.1 Creation timing report (`--create-only`)

Emitted by `bench.py::_create_only_report()`. A status block plus up to three percentile sections; a section is omitted when its population is empty (`bench.py`).

### [Sandbox Status]

| Label | Meaning |
|-------|---------|
| `Total:` | Number of sandboxes requested |
| `Ready:` | Count reaching `SandboxStatus.READY` |
| `Create Failed:` | Count of `SandboxStatus.FAILED` |
| `Ready Check Failed:` | Count of `SandboxStatus.READY_FAILED` |
| `Create Failed IDs:` | First 10 failed sandbox indices (only when failures exist) |
| `Ready Failed IDs:` | First 10 ready-failed indices (only when ready-failed exist) |

### Percentile sections

Three sections share this format:

```
Min: {min:.1f}s  Max: {max:.1f}s  Avg: {avg:.1f}s
P50: {p50:.1f}s  P95: {p95:.1f}s  P99: {p99:.1f}s
```

| Section | Field | Population |
|---------|-------|------------|
| `[Sandbox.create Performance]` | `creation_metrics.create_elapsed` | Instances with `create_elapsed > 0` and status not `FAILED`/`PENDING`/`CREATING` (`READY_FAILED`/`OFFLINE`/`KILLED` with a positive create time are included). Same filter in the full report (`stats_collector.py`). |
| `[Ready Check Wait Performance]` | `creation_metrics.ready_check_elapsed` | `READY` instances with `ready_check_elapsed > 0`. |
| `[Total Startup Performance]` | `creation_metrics.total_elapsed` | `READY` instances with `total_elapsed > 0`. *"sandbox.create + ready check"*. |

The full benchmark report (non-create-only) renames the ready-check section per workflow — see [1.5](#15-final-benchmark-report-structure).

## 1.2 Data model fields

### `CreationMetrics` (`env_provider/__init__.py`)

| Attribute | Type | Description |
|-----------|------|-------------|
| `submit_time` | `float` | Wall-clock when creation was submitted |
| `ready_time` | `float` | Wall-clock when readiness was achieved |
| `create_elapsed` | `float` | Create API call time, excluding the readiness check |
| `ready_check_elapsed` | `float` | Time waiting for readiness (port probe / command / validate) |
| `total_elapsed` | `float` | `submit → ready` = `create_elapsed + ready_check_elapsed` |
| `status` | `SandboxStatus` | `PENDING` / `CREATING` / `CREATED` / `READY` / `ACTIVE` / `FAILED` / `READY_FAILED` / `OFFLINE` / `KILLED` |
| `error` | `str` | Creation error message |
| `ready_check_error` | `str` | Readiness-check error message |

### `BenchSandbox` (`schemas.py`) — extends `SandboxInstance`

| Attribute | Type | Notes |
|-----------|------|-------|
| `workflow_type` | `str` | `"browser"` / `"coding"` / `"document"` / `"replay"` |
| `browser_metrics` / `coding_metrics` / `document_metrics` / `replay_metrics` | `*Metrics` | The `.task_metrics` property returns the one matching `workflow_type` (raises `ValueError` otherwise) |
| `stopped_by_cleanup` | `bool` | Distinguishes clean teardown from runtime offline |
| `consecutive_failures` | `int` | |
| `last_task_time` | `float` | |
| `lifecycle_paused` | `bool` | One-time initial pause done (lifecycle mode); persists across rounds |
| `tab_ids` | `list[str]` | |

### `Snapshot` (`schemas.py`) — one sample from `stats_collector`

| Field | Type | Notes |
|-------|------|-------|
| `timestamp` / `elapsed` | `float` | Wall-clock + seconds since benchmark start |
| `total_sandboxes` / `active_sandboxes` / `offline_sandboxes` | `int` | |
| `creation_stats` | `dict` | `{"create": {...}, "ready_check": {...}, "total": {...}}`; each sub-dict has `min`/`max`/`avg`/`p50`/`p90`/`p95`/`p99`. Internal — not printed verbatim. Live snapshots use only `READY` sandboxes with positive elapsed for all three sub-dicts (`stats_collector.py`), unlike the report's create filter. |
| `task_total` / `task_success` | `int` | Cumulative task count / successes across all sandboxes (all workflows) |
| `recent_avg_latency` / `recent_p99_latency` | `float` | Mean / P99 of the last 10 latencies per sandbox |
| `round_total` / `round_success` | `int` | Round-robin mode |

Per-workflow detail (browser ports, coding verify/compile-only, replay trajectory progress) is **not** snapshotted; it is rendered live from `sandbox_states` by the workflow's `ReportFormatters.format_snapshot_line` (`stats_collector.py`).

## 1.3 Workflow task metrics

Every workflow's metrics object extends `TaskMetricsBase`, providing: `total_tasks`, `success_count`, `failed_count`, `timeout_count`, `latencies`, `last_error`, `avg_latency`, `p99_latency`. `Avg Latency` / `P99 Latency` are computed from `latencies`, which `add()` appends **only for successful, non-timeout tasks** (`schemas.py`); failed/timeout tasks are excluded, and both lines are omitted when no successful latency exists. The report prints a `[<Workflow> Task Statistics]` block + a `[Step-Level Timing (... Mode)]` table per workflow (the table is omitted when no step timings were recorded).

### Browser (`[Browser Task Statistics]`)

| Label | Meaning |
|-------|---------|
| `Total Tasks:` | Sum of `total_tasks` |
| `Success:` | Sum of `success_count` |
| `Failed:` | `{total_failed} (timeout: {total_timeout})` |
| `Success Rate:` | `{rate:.1f}%` |
| `Avg Latency:` | `{avg_ms:.1f}ms` |
| `P99 Latency:` | `{p99_ms:.1f}ms` |

**Step order** (`[Step-Level Timing (Tab-Switch Mode)]`): `open_tab` → `page_load` → `snapshot` → `click` → `screenshot`. Columns: `Step`, `Count`, `Avg(ms)`, `P50(ms)`, `P95(ms)`, `P99(ms)`, `Tail`.

> **Note (fixed mode only):** `BrowserTaskRunner._run_single_task` adds a flat `+10 s` to elapsed time to simulate LLM response latency. The round-robin `TabOperationRunner` does **not** add this offset. Browser latency in fixed mode is therefore ~10 s higher per task than in round-robin mode. Fixed-mode `BrowserTaskRunner` also records no `step_times` (`browser.py`), so `[Step-Level Timing (Tab-Switch Mode)]` only appears for round-robin (`TabOperationRunner`) runs.

### Coding (`[Coding Task Statistics]`)

Same base labels as browser, plus:

| Label | Meaning |
|-------|---------|
| `Verify Success:` | `{verify_success}/{total_tasks} ({rate:.1f}%) [assert: {verify_success}, compile-only: {compile_only}]` |

**Step order** (`[Step-Level Timing (Coding Mode)]`): `find` → `read` → `edit` → `verify` → `diff`.

> **Note:** For the Go language, a `verify_clean` step (`go clean -cache`) is timed into `step_times` (`coding.py`), but is **not** part of `CODING_STEP_ORDER`. It appears only in raw per-step data (`get_step_stats` / `get_step_times_copy`) and is excluded from both the step-level timing table (`coding.py`) and the round-robin per-round log line (`round_robin.py`), which both iterate `get_step_order`.

### Document (`[Document Task Statistics]`)

Same base labels as browser, plus a `Case Kind:` row (`config.workflow_config.document_case_kind`, `document.py`).

**Step order** is phase-driven, one row per phase that recorded at least one sample; phases without samples are silently skipped (`document.py`). The document table also omits the `Tail Ratio` legend lines that browser and coding print.

- **XLSX**: `XLSX-P01-inspect_prepare`, `XLSX-P02-build`, `XLSX-P03-process_publish`, `XLSX-P04-verify_deliver`
- **PDF**: `PDF-P01-inspect_prepare`, `PDF-P02-build`, `PDF-P03-process_publish`, `PDF-P04-verify_deliver`

The step-level table title is `[Step-Level Timing (Document {XLSX|PDF} Mode)]`.

### Tail-ratio column

The `Tail` column in every step-level table is `P99/P50`, classified as (`utils.py`):

| Ratio | Severity |
|-------|----------|
| `< 1.2x` | minimal |
| `1.2x ≤ r < 1.5x` | moderate |
| `r ≥ 1.5x` | significant |

> `calc_tail_ratio` returns `1.0x` (minimal) when fewer than 5 samples are present or P50 ≤ 0 (`utils.py`). Related: `calc_p99` returns the maximum when fewer than 100 samples (`utils.py`), and `calc_percentiles` uses nearest-rank `int(n*p/100)` (`utils.py`).

> **Note:** `last_error` holds only the *most recent* failure per sandbox, so the classification reflects the last error, not a full history. The document runner additionally clears it to `''` after every successful task (`document.py`), so a document sandbox that failed and then succeeded is omitted from the error section even though `failed_count > 0` (`stats_collector.py`). In `[Error Type Classification]`, `Count` is the sum of each listed sandbox's `failed_count`, attributed to that sandbox's single last-error category (`report_helpers.py`).

## 1.4 Round-robin comparison

`RoundRobinTaskManager` logs a per-round line at round end:

```
[Round {round_id}] Completed: {runner_count} sandboxes, avg: {step_name}={avg_ms:.0f}ms, ...
```

If no step data was recorded, the line is `[Round {id}] Completed: {n} sandboxes` with no `avg:` clause (`round_robin.py`); if step data exists but none matches the workflow's step order, it prints `avg: no timing data`.

The final report adds a `[Round Comparison]` table only when round-robin mode produced **at least two non-empty rounds**; single-round runs (the common one-pass replay case) suppress it (`stats_collector.py`).

| `Round` | `Tasks` | `Success%` | `Avg(s)` | `P50(s)` | `P95(s)` | `P99(s)` | `Tail` |

The section opens with `Summary: {total_tasks} tasks across {active_rounds} rounds` directly under the `[Round Comparison]` title, before the table (`stats_collector.py`). The `Tail` column uses the same severity bands as step-level tables.

## 1.5 Final benchmark report structure

Assembled by `stats_collector.generate_report()` in this order:

1. **`[Test Configuration]`** — `Backend:`, `Total Sandboxes:`, `Workflow:`/`Document Case:` (document only), `Mode:` (`Detect existing sandboxes` / `Create-only (Phase 0)` / `Full workflow`), `Create Batch:`/`Create Interval:` (or `Full concurrent creation`), `Task Batch:`/`Task Interval:` (or `Full concurrent start`), `Test Duration:`.
2. **`[Sandbox Status]`** — `Created (API):`, `Command Ready:` (coding/document) or `Ports Ready:` (browser), `Create Failed:`, `Ready Check Failed:`/`Port Check Failed:`, `Offline (runtime):`, plus, when non-empty, `Create Failed IDs:`, `Ready Failed IDs:` (coding/document) / `Port Failed IDs:` (browser), and `Offline IDs:` (first 10 indices each; `stats_collector.py`).
3. **`[Sandbox.create Performance]`** — one metric per line (`Min/Max/Avg/P50/P90/P95/P99`, `%.1f`s; `stats_collector.py`); omitted when empty. Population: `create_elapsed > 0` and status not `FAILED`/`PENDING`/`CREATING`.
4. **Ready-check percentile block** — same one-metric-per-line format with P90, omitted when empty. Title varies: `[Ready Check Wait Performance]` (coding, *"Waiting for 'uname -a' command response"*) / `[Document Asset Check Performance]` (document, *"Running document-bench-validate inside the sandbox"*) / `[Port Check Wait Performance]` (browser, *"Waiting for 18789 openclaw-gateway + 11436 llama-server ports"*). Population: `READY` instances with positive elapsed.
5. **`[Total Startup Performance]`** — same format; *"sandbox.create + ready check"* (coding/document) or *"sandbox.create + port wait"* (browser). Population: `READY` instances with positive elapsed.
6. **Workflow task stats** — `[<Workflow> Task Statistics]` + `[Step-Level Timing (... Mode)]` (see [1.3](#13-workflow-task-metrics)).
7. **`[Failed Sandbox Error Details]`** + **`[Error Type Classification]`** — only when a sandbox has `failed_count > 0` **and** a non-empty `last_error` (`stats_collector.py`). Top-10 sandboxes by failure count (messages truncated to 150 chars) + a classification table (`Error Type` | `Count` | `Sandboxes`). `Sandboxes` lists the first 5 indices per type (`...` when more). Per-workflow error display order:
   - Browser: `Open tab failed`, `Page load failed`, `Snapshot failed`, `Click failed`, `Screenshot failed`, `Chrome start failed`, `D-Bus connection error`, `Gateway connection error`, `Sandbox unreachable`, `Timeout`, `Other`
   - Coding: `Checkout failed`, `Edit failed`, `Verify failed`, `OOM`, `Sandbox unreachable`, `Timeout`, `Other`
   - Document: `Read failed`, `Write failed`, `Verifier failed`, `Timeout`, `Other`
   - Error types not in the workflow's display list fold into `Other` rather than being dropped.
   - Coding `Checkout failed` is effectively unreachable in the table: the classifier maps `git checkout` to `Find failed` (`report_helpers.py`), and `Find failed` is not in `CODING_ERROR_DISPLAY`, so checkout failures fold into `Other`.
8. **`[Round Comparison]`** — round-robin mode only (see [1.4](#14-round-robin-comparison)).

---

## Part II — `vm_monitor` host-level metrics

`vm-monitor` writes three artifact families into its `--log-dir` (default `logs_<timestamp>/`):

- **`resource_report.xlsx`** — the summary sheets below (sections 2.1–2.3) + embedded charts (2.4). Fast to build: no per-sample tables.
- **`host_resources.xlsx`** — every per-sample timeline (Host resources / NUMA / Per-VM / Disk IO / HostProc), derived post-hoc from `raw_data/*.csv`; rerunnable with `vm-monitor raw-report <log_dir>`.
- **`*.svg`** — dark-themed time-curve reports (2.5).

Sheets are **conditional**: a sheet is written only when its source history (or, for profiler sheets, the parsed tool log) is non-empty. Column/header strings below are exact.

## 2.1 Always-on sheets

### `Summary` (always written) — columns `Metric` | `Value` | `Unit`

| Metric | Unit | Condition |
|--------|------|-----------|
| `Test Date` | | |
| `Duration` | | |
| `Sampling Interval` | seconds | value is always `N/A` — the interval is not recorded in `monitor.data` (`resource_report.py`) |
| `NUMA Nodes` | | |
| `Host Avg CPU` | % | when host CPU data exists (raw `host_cpu_raw.csv` preferred, psutil fallback) **and** `host_mem_history` is non-empty |
| `Host Peak CPU` | % | same as above |
| `Host Avg Memory` | MB | same as above |
| `Host Peak Memory` | MB | same as above |
| `Hugepage Total` | MB | |
| `Hugepage Avg Used` | MB | |
| `Hugepage Peak Used` | MB | |
| `Hugepage Peak Usage %` | % | |
| `Swap Total` | MB | only if `swap_history` non-empty |
| `Swap Avg Used` | MB | swap conditional |
| `Swap Peak Used` | MB | swap conditional |
| `Swap Peak Usage %` | % | swap conditional |
| `Swap Cached Avg` | MB | swap conditional |
| `Swap Cached Peak` | MB | swap conditional |
| `Swap Cached Avg Ratio %` | % | swap conditional |
| `Swap Avg In Rate` | MiB/s | swap conditional |
| `Swap Avg Out Rate` | MiB/s | swap conditional |
| `Swap Peak In Rate` | MiB/s | swap conditional |
| `Swap Peak Out Rate` | MiB/s | swap conditional |
| `Swap Total In (MiB)` | MiB | swap conditional |
| `Swap Total Out (MiB)` | MiB | swap conditional |
| `Total VMs` | | |
| `Alive VMs at End` | | |
| `VM Avg CPU` | % | |
| `VM Peak Total CPU` | % | |
| `Total Avg Memory` | MB | |
| `VM Peak Total Memory` | MB | |
| `Disk Write Peak` | MB/s | |
| `Dirty Avg` | MB | |
| `Dirty Peak` | MB | |
| `Writeback Peak` | MB | |
| `ublk Devices Peak` | | |
| `Page Scan Peak` | MiB/s | |
| `Page Reclaim Peak` | MiB/s | |
| `File Refault Peak` | MiB/s | |

### `NUMA_Overview` — one row per NUMA node

Consolidates what were previously three separate sheets; there is **no** `NUMA_CPU`, `NUMA_Memory`, or `Hugepage_Per_NUMA` sheet.

| Column | Source |
|--------|--------|
| `NUMA Node` | node id |
| `Avg CPU (%)` | `numa_cpu_history` mean |
| `Peak CPU (%)` | `numa_cpu_peak` |
| `Avg Used (MB)` | `numa_memory_history` used mean |
| `Peak Used (MB)` | `numa_memory_history` used max |
| `Avg Usage (%)` | `numa_memory_history` usage mean |
| `HP Avg Total (MB)` | `hugepage_per_numa_history` total_mb mean |
| `HP Avg Used (MB)` | `hugepage_per_numa_history` used_mb mean |
| `HP Avg Usage (%)` | `hugepage_per_numa_history` usage_pct mean |

### `VM_Stats` — one row per detected VM

`VM Name` | `PID` | `Samples` | `Avg CPU (%)` | `Max CPU (%)` | `Avg Memory (MB)` | `Max Memory (MB)` | `Min Memory (MB)` | `Last Memory (MB)` | `Avg PSS (MB)` | `Max PSS (MB)` | `Avg RSS (MB)` | `Max RSS (MB)` | `Avg Hugepage (MB)` | `Max Hugepage (MB)` | `Avg Private (MB)` | `Max Private (MB)` | `Avg Heap (MB)` | `Max Heap (MB)`

> `PSS (MB)` comes from `/proc/<pid>/smaps_rollup` — it splits shared pages across sharers, so the fleet aggregate is the true marginal memory cost (template pages shared by all VMs counted ~once), unlike `Memory (MB)` (numa_maps `Total`) which double-counts shared. `Avg RSS (MB)` / `Max RSS (MB)` ride the same smaps_rollup open (`Rss:` line, one page-table walk) or fall back to `/proc/<pid>/status` VmRSS under `--no-pss`. Both gauge groups are gated by their collector (`--no-pss` / `--no-rss`).
>
> Per-sample per-VM rows are **not** a sheet: they live in `raw_data/vm_cpu_raw.csv`
> (`timestamp`, `pid`, `vm_name`, `utime`, `stime`, `pss_mb`, `rss_mb`, `memory_mb`) — a
> 2 h × 384 VM run is ~1.4 M rows, past Excel's row cap.

## 2.2 Self-collected timeline sheets — now in `host_resources.xlsx`

`resource_report.xlsx` carries **summary sheets only**. Every per-sample
timeline was moved to `host_resources.xlsx`, which is derived from the
always-on `raw_data/*.csv` snapshots (section 2.7) — so it is smaller, faster
to build, and rerunnable after the run with `vm-monitor raw-report <log_dir>`.

| Timeline | Where it lives now |
|---|---|
| Host CPU / memory / buffers / dirty / writeback / anon / file cache | `Host resources` sheet columns + charts |
| Swap used/free/cached, swap in/out, swap-cache ratio | `Host resources` sheet (+ `Swap usage` / `Swap cache` charts) |
| Page-cache pressure (scan / reclaim / refault / direct reclaim / alloc stalls) | `Host resources` sheet + `Page-cache pressure` / `Alloc stalls` charts |
| Fleet VM CPU cores, VM memory, FC PSS + RSS | `Host resources` sheet (`vm_cores`, `vm_mem_gb`, `fc_pss_gb`, `fc_rss_gb`) |
| Per-VM CPU cores + PSS + RSS | `Per-VM` sheet (top-8 by mean CPU + `other`; PSS/RSS blocks gated by their collectors) |
| Per-NUMA CPU% + memory | `NUMA` sheet (one block of columns per node) |
| Per-device disk throughput / util / await / queue / IOPS | `Disk IO` sheet |
| Named host-process CPU + PSS | `HostProc` sheet (only with `--host-proc`) |
| Sandbox running/paused gauges (list API) | `Host resources` sheet (`sandboxes_running` / `_paused`) |
| Raw per-(sample, VM) rows | `raw_data/vm_cpu_raw.csv` (CSV only — a 2 h × 384 VM run exceeds Excel's 1,048,576-row cap) |
| DevKit TopDown / Memory, getfre per-core frequency | Raw profiler logs only (timeline sheets removed; summary sheets remain) |

`host_resources.xlsx` sheets are capacity-guarded: a sheet beyond Excel's
1,048,576 rows / 16,384 columns is skipped with a WARNING (the raw CSV keeps
the full data), and charts are skipped past 500,000 data points while the full
table is still written. A chart is also dropped when its source column has no
finite data or when its series set duplicates an earlier chart's set
(`workbook.py`).

## 2.3 External hardware profiler sheets (`--enable-capture`)

These sheets are written only when the corresponding tool log exists in `--log-dir` (tools run in parallel via `LogCapture` when `--enable-capture` is passed). Tool paths come from `.env` (`DEVKIT_PATH`, `KSYS_PATH`, `UB_WATCH_PATH`, `SMAP_BW_PATH`, `GETFRE_PATH`). See [Usage Guide – Log Collection Tools](../guide/usage-guide.md#log-collection-tools).

### `DevKit_TopDown` — columns `Metric` | `Value` | `Report Count`

CPU pipeline top-down analysis (33 rows: 13 average/IPC rows, then 20 Max/Min rows for cycles, instructions, and each top-down metric):

| Metric string | Meaning |
|---------------|---------|
| `Cycles Avg` | Average CPU cycles |
| `Instructions Avg` | Average instructions retired |
| `IPC Avg` / `IPC Max` / `IPC Min` | Instructions-per-cycle |
| `Bad Speculation (%)` | Branch-prediction failures |
| `Frontend Bound (%)` | Instruction fetch/decode bottleneck |
| `Retiring (%)` | Useful work completed |
| `Backend Bound (%)` | Execution-backend stalls |
| `L3 Bound (%)` | L3 cache latency |
| `Mem Bound (%)` | Memory-access bottleneck |
| `Latency Bound (%)` | Memory-latency bound |
| `Bandwidth Bound (%)` | Memory-bandwidth bound |

Rows 14–33 repeat each metric as `… Max` / `… Min` (`Cycles`, `Instructions`, `Bad Speculation`, `Frontend Bound`, `Retiring`, `Backend Bound`, `L3 Bound`, `Mem Bound`, `Latency Bound`, `Bandwidth Bound`). No companion timeline sheet is written; the parser's timeline dict is unused (`resource_report.py`).

### `DevKit_Memory` — columns `Metric` | `Value` | `Report Count`

| Metric string | Meaning |
|---------------|---------|
| `L1D Miss (%)` / `L1I Miss (%)` | L1 data/instruction cache miss rate |
| `L2D Miss (%)` / `L2I Miss (%)` | L2 data/instruction cache miss rate |
| `DDR Write (MB/s)` / `DDR Read (MB/s)` | System DDR bandwidth |
| `NUMA{N} L3 Hit Rate (%)` | Per-node L3 read hit rate (dynamic, one per NUMA node found) |

No companion timeline sheet is written (`resource_report.py`).

### `NUMA_Bandwidth` — columns `NUMA Node` | `Read (MB/s)` | `Write (MB/s)`

One row per NUMA node, parsed from `devkit_mem` output.

### `KSys` — columns `Metric` | `Value`

| Metric string | Meaning |
|---------------|---------|
| `L2 Miss Latency Max` / `Min` / `Avg` | L2 miss latency (cycles) |
| `L3 Miss Latency Max` / `Min` / `Avg` | L3 miss latency (cycles) |
| `IPC` | IPC from ksys |
| `Retiring (%)` / `Frontend Bound (%)` / `Bad Speculation (%)` / `Backend Bound (%)` | Top-down breakdown |

### `UBWatch_Latency` — columns `Metric` | `Value`

NUMA interconnect latency (8 rows):

| Metric string | Meaning |
|---------------|---------|
| `Latency Path` | Path string, e.g. `N0->N2` |
| `Samples` | Sample count |
| `Avg Read (ns)` / `Avg Write (ns)` | Average read/write latency |
| `Min Read (ns)` / `Min Write (ns)` | Minimum read/write latency |
| `Max Read (ns)` / `Max Write (ns)` | Maximum read/write latency |

### `UBWatch_Bandwidth` — interconnect throughput

`Chip` | `Ports` | `Avg Write (MB/s)` | `Avg Read (MB/s)` | `Avg Sum (MB/s)` | `Max Write (MB/s)` | `Max Read (MB/s)` | `Max Sum (MB/s)`

One row per chip+port group.

### `SMAPBW_Summary` — columns `Metric` | `Value`

SMAP (Secure Memory Access Protection) migration bandwidth:

| Metric string | Meaning |
|---------------|---------|
| `Total Cycles` | Total migration cycles |
| `Total Pages` | Total migrated pages |
| `Avg Bandwidth (GB/s)` | Average migration bandwidth |
| `Min Bandwidth (GB/s)` | Minimum bandwidth |
| `Max Bandwidth (GB/s)` | Maximum bandwidth |

### `SMAPBW_Cycles`

`Cycle` | `Pages` | `Duration (s)` | `Bandwidth (GB/s)` plus dynamic `N{x}->N{y}_pages` direction columns (one per migration direction).

### `Getfre_Summary` — core frequency per NUMA

`NUMA` | `Avg Frequency (MHz)` | `Min Frequency (MHz)` | `Max Frequency (MHz)` | `Sample Count` | `Core Count` — one row per NUMA node.

### `Getfre_NUMA{N}` — per-core detail (one sheet per NUMA, no separator: `Getfre_NUMA0`, `Getfre_NUMA1`, …)

`Core ID` | `Avg Frequency (MHz)` | `Min Frequency (MHz)` | `Max Frequency (MHz)` | `Sample Count`

> Getfre defaults (`total_cores`, `numa_nodes`) are auto-detected from host sysfs topology; physical cores are deduped by `thread_siblings_list`. Override via `getfre_config.yaml` (`GETFRE_CONFIG_PATH`).

## 2.4 Embedded Excel charts

`resource_report.xlsx` charts, added by `_add_charts` after all sheets:

| Chart title | Type | Anchored on |
|-------------|------|-------------|
| CPU Top-down Analysis | Pie | `DevKit_TopDown` |
| Memory Bound Breakdown | Bar | `DevKit_TopDown` |
| Cache Miss Rate Comparison | Bar | `DevKit_Memory` |
| Per-VM Memory Composition (Avg) | Bar | `VM_Stats` |

Every timeline chart (host CPU/memory/swap/pressure, per-VM, NUMA, disk,
host-proc) lives in `host_resources.xlsx`, written natively with xlsxwriter.
Charts are skipped with `--no-charts`; all sheets are still written (`cli.py`).

## 2.5 SVG reports

Written by `vm_monitor.export.svg.export_svg_reports` (skip with `--no-svg`) into a `svg/` subdir of the vm_monitor log dir, so they sit alongside CSVs/xlsx without cluttering the top level. Dark theme (`#07101f` canvas, `#101827` panels); palette `#60a5fa #f59e0b #fb7185 #4ade80 #c084fc #22c55e #f97316 #38bdf8`. Each file is written only when its source history is non-empty.

| Filename | Document title | Panels (title → series) | Width |
|----------|-----------------|--------------------------|-------|
| `disk_io.svg` | Disk I/O Time Curves | Disk Read Throughput (MiB/s; per-dev `{d} Read`) · Disk Write Throughput (MiB/s; per-dev `{d} Write`) · Disk Busy Utilization (%; per-dev `{d}`, dashed 100% threshold) · ublk Devices (count) | 1440 |
| `disk_latency.svg` | Disk Latency Time Curves | Disk Queue Depth (per-dev `{d} Queue`) · Disk Avg Latency (await, ms; per-dev `{d} R-await` + `{d} W-await`) | 1440 |
| `host_resources.svg` | Host Resource Time Curves | Host CPU Usage (`CPU`, `IOWait`) · Host Memory Used (GiB; `Used`) · Host Dirty Pages (auto MiB/GiB/TiB; `Dirty`, dashed dirty-limit) · Writeback / Cached / Buffers (auto unit) | 1440 |
| `host_pressure.svg` | Host Pressure Time Curves | Page-Cache Pressure (MiB/s; `Scan`/`Reclaim`/`Refault`) · Anonymous / File Cache (auto MiB/GiB; `Anon`/`File Cache`/`SReclaimable`) · Runnable / Blocked Procs (count; `Running`/`Blocked`) · Reclaim Stalls (/s; `Alloc stalls`) | 1440 |
| `swap.svg` | Swap Activity Time Curves | Swap Used (auto MiB/GiB; `Used`) · Swap In/Out Rate (MiB/s; `In`/`Out`) · Swap Cache (auto MiB/GiB; `Cached`) · Swap Used (cumulative view) (auto; `Used`) | 1440 |
| `numa.svg` | NUMA Time Curves | NUMA Memory Used (GiB; per-node `Node {n}`) · NUMA CPU Usage (%; per-node `Node {n}`) | 1440 |
| `vm_total.svg` | VM Total Memory Time Curves | VM Total Memory (GiB; `Total`) · VM Count (count; `VMs`) | 1440 |
| `cpu.svg` | Host CPU Time Curve | Host CPU Utilization (%; `CPU`, `IOWait`) | 1200 |

- `disk_latency.svg` is written only when at least one disk snapshot carries `avg_queue_depth`.
- `host_pressure.svg` is written only when `host_pressure_history` is non-empty.
- NUMA SVG memory is auto-scaled from MB history to GiB; CPU is `%`.

## 2.6 Per-sample history field reference

What each sample dict contains (drives the sheet columns above):

| History list | Entry keys |
|--------------|------------|
| `disk_history` | `ts`, `disks` → per-dev: `r_mb_s`, `w_mb_s`, `util_pct`, `inflight`, `r_mb`, `w_mb`, `avg_queue_depth`, `read_await_ms`, `write_await_ms`, `r_iops`, `w_iops`, `avg_rq_sz` |
| `numa_memory_history` | `ts`, `nodes` → per-node: `node`, `total_mb`, `free_mb`, `available_mb`, `swap_cached_mb`, `active_mb`, `inactive_mb`, `anon_pages_mb`, `file_pages_mb`, `used_mb`, `usage_pct` (+ back-compat aliases `total`/`used`/`free`/`usage`) |
| `swap_history` | `ts`, `capacity` {`total_mb`, `free_mb`, `used_mb`, `usage_pct`}, `cache` {`cached_mb`, `cached_ratio_pct`}, `activity` {`pswpin_delta`, `pswpout_delta`, `swap_in_rate`, `swap_out_rate`, `pswpin_cumulative`, `pswpout_cumulative`} |
| `host_cpu_history` | plain list of floats (no dict, no `ts`) |
| `host_mem_history` | `ts`, `used_mb`, `total_mb`, `usage` |
| `host_mem_detail_history` | `ts`, `cached_mb`, `buffers_mb`, `dirty_mb`, `writeback_mb` |
| `ublk_history` | `ts`, `ublk_devices` |
| `host_pressure_history` | `ts`, `page_scan_mib_s`, `page_reclaim_mib_s`, `file_refault_mib_s`, `anon_pages_mb`, `file_cache_mb`, `sreclaimable_mb`, `iowait_pct`, `procs_running`, `procs_blocked`, `direct_reclaim_mib_s`, `allocstall_per_s` |
| `ublk_daemon_history` | `ts`, `cores` (per-daemon CPU cores; raw `ublk_cpu_raw.csv`) |
| `hostproc_history` | `ts`, `name`, `cores`, `pss_mb` (raw `hostproc_cpu_raw.csv`) |
| `vm_total_memory_history` | `ts`, `total_mb`, `vm_count`, `per_numa` (dict), `swapcache_mb`, `swapcache_per_numa` (dict) |
| `hugepage_per_numa_history` | `ts`, `nodes` → {node_id: {`total_mb`, `free_mb`, `used_mb`, `usage_pct`}} |
| `hugepage_used_history` | plain list of floats |
| `numa_cpu_history` | `defaultdict(list)` keyed by node id → list of floats |

## 2.7 Collection sources & calculation formulas

`vm_monitor` derives its self-collected metrics from a small set of Linux
pseudo-files. Every metric below is computed inside `VMMonitorBase.collect_sample()`
(or a helper it calls). The only external process is the `numastat -p <pid>`
fallback used when `/proc/<pid>/numa_maps` is unreadable
(`get_vm_memory_from_numastat`). All formulas are verified against
`vm_monitor/base.py`; the symbols used:

- `_SECTOR_SIZE_BYTES = 512` — kernel block-layer stat sector size (always 512 B, regardless of device block size).
- `_BYTES_PER_MIB = 2**20` (1,048,576) — note this is **MiB**, not decimal MB.
- `_PAGE_SIZE` — host page size from `os.sysconf("SC_PAGE_SIZE")` (typically 4096); used to convert page counts ↔ MiB.
- `_CLK_TCK` — clock ticks per second from `os.sysconf("SC_CLK_TCK")` (typically 100 → 1 jiffy = 10 ms); used to convert `/proc/<pid>/stat` utime+stime jiffies → CPU-seconds.

### Source files

| Source | Fields read | Collected by |
|--------|-------------|--------------|
| `/sys/block/<dev>/stat` | fields 0,2,3,4,6,7,8,9,10 (reads_completed, sectors_read, read_ms, writes_completed, sectors_written, write_ms, inflight, ms_io, weighted_ms) | `collect_disk_stats` → `_compute_disk_io_rates` |
| `/proc/meminfo` | `Cached`, `SReclaimable`, `Buffers`, `Dirty`, `Writeback`, `SwapCached`, `AnonPages`, `Shmem`, `MemTotal` (all kB → /1024 → MB) | `_read_meminfo` |
| `/proc/vmstat` | `pswpin`, `pswpout`, `pgscan_kswapd`, `pgscan_direct`, `pgscan_direct_throttle`, `pgsteal_kswapd`, `pgsteal_direct`, `workingset_refault_file`, `allocstall_<zone>` variants (raw page counters; `_read_vmstat` reads the full file, `_compute_pressure_rates` sums the `allocstall_*` keys) | `_read_vmstat` |
| `/proc/stat` | `cpu` line (jiffies, index 4 = iowait), `procs_running`, `procs_blocked` | `collect_host_pressure` |
| `/proc/pressure/cpu`, `/proc/pressure/memory` | PSI `some`/`full` lines: `avg10`, `avg60`, `avg300` (gauge, % of window stalled) + `total` (cumulative stall µs; cpu `full` needs kernel ≥ 5.13) | `_read_psi` |
| `/proc/sys/vm/dirty_bytes`, `dirty_background_bytes`, `dirty_ratio`, `dirty_background_ratio` | dirty throttle thresholds (read once) | `_read_dirty_limits_mb` |
| `/sys/devices/system/node/node{N}/meminfo` | `MemTotal`, `MemFree`, `MemAvailable`, `SwapCached`, `Active`, `Inactive`, `AnonPages`, `FilePages` (kB → /1024 → MB) | `get_numa_nodes_memory` |
| `/sys/devices/system/node/node{N}/cpulist` | logical CPU IDs on the node | `collect_numa_cpu` (via psutil per-CPU % averaged over the node's cores) |
| `/dev/ublkb*` (glob) | device count | `collect_ublk_count` |
| psutil | `cpu_percent`, `virtual_memory`, `swap_memory` | `collect_host_stats`, `collect_swap_stats` |

> `collect_sample` reads `/proc/meminfo`, `/proc/vmstat`, and `/proc/stat`
> **once per cycle** and shares the parsed dicts with `collect_swap_stats`,
> `collect_host_mem_detail`, `collect_host_pressure`, and the always-on raw
> dumper (`base.py`). Each helper reads the file itself only when
> invoked standalone with `meminfo`/`vmstat`/`stat` = `None`.

### Disk I/O (`_compute_disk_io_rates`)

Per-device rates from two `/sys/block/<dev>/stat` snapshots; `Δ = max(0, current −
previous)` (clamped, so a backwards counter yields 0). The first sample, and a
device unseen in the previous snapshot, yield zero rates with the current
`inflight` (`base.py`).

| Metric | Formula |
|--------|---------|
| `Read (MB/s)` = `r_mb_s` | `Δsectors_read × 512 / 2²⁰ / interval` |
| `Write (MB/s)` = `w_mb_s` | `Δsectors_written × 512 / 2²⁰ / interval` |
| `Util (%)` = `util_pct` | `max(0, min(100, Δms_io / 1000 / interval × 100))` — `ms_io` is cumulative busy ms (>=1 I/O in-flight); busy-seconds / wall-seconds, clamped to [0, 100%]. |
| `Inflight` | current `inflight` (field 8, instantaneous, not a rate) |
| `Queue Depth` = `avg_queue_depth` | `Δweighted_ms / 1000 / interval` — `weighted_ms` is I/O-time weighted by queue depth, so this is the mean in-flight request count over the interval. |
| `Read Await (ms)` = `read_await_ms` | `Δread_ms / Δreads_completed` (0 when no reads completed) — mean latency per completed read I/O. |
| `Write Await (ms)` = `write_await_ms` | `Δwrite_ms / Δwrites_completed` (0 when no writes completed) |
| `Read IOPS` = `r_iops` | `Δreads_completed / interval` — completed read I/Os per second. |
| `Write IOPS` = `w_iops` | `Δwrites_completed / interval` — completed write I/Os per second. |
| `Avg Rq Sz (sectors)` = `avg_rq_sz` | `(Δsectors_read + Δsectors_written) / (Δreads_completed + Δwrites_completed)` (0 when no I/O completed) — iostat-style average request size in 512-byte sectors; small ≈ random small I/O, large ≈ sequential. |

### Swap (`collect_swap_stats`)

Capacity/cache come from psutil (`swap_memory`) + `/proc/meminfo`; activity from
`/proc/vmstat` page-counter deltas.

| Metric | Formula |
|--------|---------|
| `Swap Used/Free/Total (MB)` | psutil `swap_memory()` (bytes → /2²⁰ → MB) |
| `Swap Cached (MB)` | `/proc/meminfo` `SwapCached` (kB → /1024 → MB) |
| `Swap Cache Ratio (%)` | `SwapCached / SwapUsed × 100` (0 when `SwapUsed = 0`) |
| `Swap In Rate (MiB/s)` | `Δpswpin × (_PAGE_SIZE / 2²⁰) / interval` |
| `Swap Out Rate (MiB/s)` | `Δpswpout × (_PAGE_SIZE / 2²⁰) / interval` |

`pswpin`/`pswpout` are page counts; the page-size factor converts pages → MiB
so the rate matches its "MiB/s" label.

> The raw-CSV consumer (`metrics.py`) hardcodes 4096 bytes/page instead
> of `_PAGE_SIZE`; on 64 KiB-page hosts the exported swap rates are 16× too
> high (live collector is correct).

### Host memory detail (`collect_host_mem_detail`)

All from `/proc/meminfo` (kB → /1024 → MB):

| Metric | Formula |
|--------|---------|
| `Cached (MB)` | `Cached + SReclaimable` (page cache + reclaimable slab) |
| `Buffers (MB)` | `Buffers` |
| `Dirty (MB)` | `Dirty` |
| `Writeback (MB)` | `Writeback` |

### Page-cache pressure (`_compute_pressure_rates` + `collect_host_pressure`)

From `/proc/vmstat` page-counter deltas; `mib_per_page = _PAGE_SIZE / 2²⁰`.

| Metric | Formula |
|--------|---------|
| `Page Scan (MiB/s)` | `(Δpgscan_kswapd + Δpgscan_direct + Δpgscan_direct_throttle) × mib_per_page / interval` |
| `Page Reclaim (MiB/s)` | `(Δpgsteal_kswapd + Δpgsteal_direct) × mib_per_page / interval` |
| `File Refault (MiB/s)` | `Δworkingset_refault_file × mib_per_page / interval` |
| `Direct Reclaim (MiB/s)` | `(Δpgscan_direct + Δpgscan_direct_throttle) × mib_per_page / interval` (the blocking subset; excludes background `kswapd`) |
| `Alloc Stalls (/s)` | `ΣΔallocstall_<zone> / interval` (sum across per-zone-type variants `allocstall_dma`/`_dma32`/`_normal`/`_movable`/`_high`/`_device`; modern `/proc/vmstat` exposes no plain `allocstall` sum) — allocation requests that stalled waiting on reclaim |

Each `Δ` is clamped to `max(0, …)` so a counter reset (host reboot mid-run)
cannot produce a negative rate.

From `/proc/meminfo` (same `_read_meminfo()`):

| Metric | Formula |
|--------|---------|
| `Anon Pages (MB)` | `AnonPages` |
| `File Cache (MB)` | `max(0, Cached + Buffers − Shmem)` |
| `SReclaimable (MB)` | `SReclaimable` |

From `/proc/stat`:

| Metric | Formula |
|--------|---------|
| `IOWait (%)` | `max(0, Δiowait) / Δtotal_jiffies × 100` — `iowait` and `total` are the cumulative `cpu` line values (jiffies); deltas taken vs the prior sample, so this is the share of CPU time spent in `iowait` over the interval. |
| `Procs Running` / `Procs Blocked` | literal `procs_running` / `procs_blocked` lines (instantaneous counts) |

### Host PSI (raw snapshot — `host_psi_raw.csv`)

`collect_psi` reads `/proc/pressure/cpu` + `/proc/pressure/memory` into the wide
`host_psi_raw.csv` (same shared sample timestamp as the other `host_*_raw.csv` rows; rows land
at most once per `PSI_MIN_INTERVAL` -- the 10 s avg10 window -- since the averages are
kernel-side EWMAs and `total` is cumulative). PSI
(Pressure Stall Information) reports how much of the recent window tasks spent stalled on a
resource:

| Column(s) | Meaning |
|-----------|---------|
| `cpu_some_avg10` / `_avg60` / `_avg300` | % of the 10s/60s/300s window with at least one task stalled waiting for CPU (gauge, plotted directly — no delta) |
| `cpu_full_*` | % of the window where **all** runnable tasks were stalled (cpu `full` needs kernel ≥ 5.13; columns absent on older kernels) |
| `memory_some_*` / `memory_full_*` | the same two views for memory stalls (allocation / reclaim waits) |
| `*_total` | cumulative stall time in **microseconds** (counter) — derive stall-seconds via `Δtotal / 1e6` over the real interval between rows' `timestamp` |

> Field layout follows the kernel's mainline PSI format (kernel
> `Documentation/accounting/psi.rst`): `avg10`/`avg60`/`avg300` (+ a cpu `full` line from
> 5.13). `_read_psi` parses any `key=value` field set, so the CSV header always mirrors
> exactly what the kernel prints.

Hosts without PSI (kernel built without `CONFIG_PSI`, or `psi=0` on the cmdline) log a single
WARNING and are then never read again (latched): `host_psi_raw.csv` is not created and the rest
of the monitor is unaffected. `--no-psi` (or `monitor.skip: [psi]`) disables collection on
PSI-capable hosts.

> Not to be confused with the existing page-cache `pressure` collector: `collect_host_pressure`
> (and `--no-pressure`) reports reclaim **work** from `/proc/vmstat` (`allocstall_*` / `pgscan_*` /
> refault counters, plus iowait), while PSI reports stall **time** (`some`/`full`).
> `/proc/pressure/io` is deliberately not collected: its stall signal overlaps the existing
> `disk_io_raw.csv` / ublk / iowait series.

### Per-VM & ublk-daemon & host-proc CPU (raw jiffies — `vm_cpu_raw.csv` / `ublk_cpu_raw.csv` / `hostproc_cpu_raw.csv`)

These raw CSVs store **cumulative** `/proc/<pid>/stat` `utime`+`stime` jiffies
(one row per VM/daemon/process per sample); an agent derives CPU% via delta —
the `Per-VM` sheet's `CPU (%)` column uses the same jiffy-delta over the
previous sample (numerically what psutil `cpu_percent()` returns), so the raw
jiffies are the authoritative source.

> **Per-VM memory fields may be sampled less often than CPU.** `Memory`,
> `PSS` and the NUMA breakdown come from `numa_maps` + `smaps_rollup`, whose
> cost is a page-table walk (~35 ms per GiB with 4 KiB pages, ~12 ms per GiB
> when THP-backed, measured per VM at a 192-VM fleet). The monitor keeps that
> pass inside a CPU budget (25 % of one core per sample interval) and
> round-robins the fleet: when a full pass does not fit, each VM's memory
> fields refresh every `stride` samples and the last measured values are
> carried forward. CPU% and jiffies are read for every VM on every sample
> regardless. Small and THP-backed fleets fit the budget and refresh every
> sample (stride 1, the pre-existing behavior); a stride > 1 is logged once at
> INFO. Measurements: [experiments/vm_monitor_perf](experiments/vm_monitor_perf/RESULTS.md).

| Metric | Formula |
|--------|---------|
| Per-VM CPU (%) | `Δ(utime + stime) / _CLK_TCK / interval × 100` — `Δ` vs the same `pid`'s prior sample; divide by the real elapsed between the two rows' `timestamp`. A `pid` restart (new daemon) is a fresh row → 0% on its first sample. |
| ublk-daemon CPU (%) | same formula, keyed by `pid` in `ublk_cpu_raw.csv` |
| Host-proc CPU (%) | same jiffy-delta formula, keyed by **(name, pid)** in `hostproc_cpu_raw.csv` — a `pid` reset (process restart) MUST reset the delta baseline (never delta across pids); the per-(name,pid) segments then merge onto one curve per `name`. `pss_mb` is a smaps_rollup gauge, plotted directly (no delta). |

> `hostproc_cpu_raw.csv` is written only when `--host-proc` specs are set (the
> collector is a no-op without specs). Each spec = `comm` or
> `comm:cmdline_substr` and tracks ONE pid (the agentENV server is
> `server:release/server`). Resolution is by `/proc/<pid>/comm` (+ optional
> `/proc/<pid>/cmdline` substring); cmdline match is a plain substring over the
> NUL-joined raw bytes (parity with `spotbox_monitor`), so `release/server` also
> matches `release/server-foo`. A spec matching >1 pid logs a one-time WARNING
> (tracks the first); a never-found spec logs a one-time WARNING after
> `_HOSTPROC_MISS_THRESHOLD` consecutive misses.

> A multi-vCPU row can exceed 100% (each core = 100%; a 384-core host saturates at 38400%). `_CLK_TCK = os.sysconf("SC_CLK_TCK")` (typically 100). The live per-VM `cpu_percent` is additionally clamped to `[0, 10000]` (`_cpu_percent_from_jiffies`); only raw jiffies and the raw-CSV consumer's derived cores are uncapped.

### Control-plane sandbox states (`api_state_raw.csv`)

Gauges, not counters — no delta, no guard. bench-core's `ApiStateSampler`
(`src/bench_core/observability/api_state.py`) polls
`provider.list_sandbox_states()` once per `monitor.interval` (floored at 0.5 s)
inside the stress bracket and appends one row: `timestamp`, `sandboxes_running`,
`sandboxes_paused`, `sandboxes_other`, `sandboxes_total`. States are the
provider's own (e2b/aenv: `Sandbox.list()` over running+paused; cubesandbox:
`Sandbox.list()` dicts; sandboxsched: its manager's `list_states()`),
normalized to lowercase last-dot segments.

Why it exists next to `concurrent_vms`: `concurrent_vms` counts live VMM
**processes**, so a paused sandbox (no process) or one still booting is
invisible — the process gauge undercounts the fleet the provider holds, most
visibly in oversubscription (pause-and-reuse) runs. The two are point-sampled
at different instants, so read them as two views of the same fleet, not a
reconciliation. Providers with no list API (fake/docker) write no CSV, and the
`Sandbox states (API)` chart + its two columns are simply absent.

### Dirty throttle thresholds (`_read_dirty_limits_mb`)

Read **once** (lazy, on first `collect_host_pressure`); drawn as dashed lines on
the Dirty time curve.

| Metric | Formula |
|--------|---------|
| `dirty_background_limit_mb` / `dirty_limit_mb` | If `/proc/sys/vm/dirty_bytes > 0`: `dirty_background_bytes / 2²⁰`, `dirty_bytes / 2²⁰`. Else (kernel in ratio mode): `dirty_background_ratio / 100 × MemTotal`, `dirty_ratio / 100 × MemTotal` (MemTotal in MB from `/proc/meminfo`). Returns `(0, 0)` when the sysctls are unavailable. |

### NUMA memory (`get_numa_nodes_memory`)

Per node, from `/sys/devices/system/node/node{N}/meminfo` (kB → /1024 → MB):

| Metric | Formula |
|--------|---------|
| `Total (MB)` | `MemTotal` |
| `Free (MB)` | `MemFree` |
| `Available (MB)` | `MemAvailable` |
| `Used (MB)` | `MemTotal − MemFree` |
| `Usage (%)` | `Used / Total × 100` (0 when `Total = 0`) |

`SwapCached` / `Active` / `Inactive` / `AnonPages` / `FilePages` are passed
through verbatim; `Active`/`Inactive` also land in `numa_mem_raw.csv`
(`active_mb` / `inactive_mb`), but only the NUMA sheet columns (2.7) are charted.

### NUMA CPU (`collect_numa_cpu`)

For each `--numa` target node (`target_numa_nodes`, which excludes the
auto-added remote-borrow node), the logical CPU list is read from
`/sys/devices/system/node/node{N}/cpulist`; `psutil.cpu_percent(percpu=True)`
gives the per-CPU %, and the node value is the **arithmetic mean** of the
per-CPU values for the cores on that node (`sum / valid_count`, where
`valid_count` excludes cores whose psutil value is unavailable).

### Auto-discovered host topology

These are not metrics per se, but they drive which devices/nodes/cores are
sampled — noted here so the formulas above are reproducible on any host:

| Discovery | Source | Used for |
|-----------|--------|----------|
| Block devices | `/sys/block/`, excluding `loop`/`ram`/`sr`/`zram`/`md`/`dm`/`ublk` | `--disks all` default target set |
| NUMA nodes | `/sys/devices/system/node/node{N}` | `numa_nodes` default, focus-set construction |
| Physical cores (per node / host-wide) | `node{N}/cpulist` + per-CPU `topology/thread_siblings_list` (keeps the lowest sibling ID, so each physical core appears once) | `numa_to_physical_cores`, getfre `total_cores` default |

### Raw-CSV consumer: `host_resources.xlsx`

`vm-monitor raw-report <log_dir>` (and the export-step auto-hook) reads the
`raw_data/*.csv` cumulative counters, derives rates via delta with a
counter-reset + gap guard (`MAX_INTERVAL_S=10s`; `cur<prev` -> NaN + WARNING
to avoid spurious spikes on VM pid restart / device remount), and writes
`<log_dir>/host_resources.xlsx` — one sheet per concern (Host resources /
NUMA / Per-VM / Disk IO / HostProc), each a data table + native xlsxwriter
LineCharts on a shared `t (s)` axis. Independent of `resource_report.xlsx` (separate filename
preserves bench-core's reap signal) and of in-memory history (post-hoc
rerunnable). PSS (`vm_cpu_raw.csv` `pss_mb`) is a gauge, plotted directly.

The auto-hook runs **first** in the export phase (before the slow SVG/xlsx
steps) and reads only the line-flushed raw CSVs, so it is the one artifact
guaranteed on a mid-export Ctrl+C / hard kill — the raw dumper flushes every
row (`fh.flush()` per write), so partial data is on disk even if the monitor
was interrupted.

**Ctrl+C / interrupt guarantee (bench-core orchestrated path).** bench-core
spawns `vm-monitor` in its own session (`start_new_session`), so the terminal's
Ctrl+C reaches bench-core, not `vm-monitor`. bench-core's teardown `finally`
calls `monitor.end_stress()` (removes the stress lock → `vm-monitor` exits
monitoring, flushes raw CSVs in its `finally`, writes host_resources first) and
then `monitor.wait_for_host_resources(timeout=30)` — a short wait for the fast,
CSV-only artifact (never blocking on the slow `resource_report.xlsx`). On
timeout or `vm-monitor` exit it **detaches** (no SIGTERM mid-export); `vm-monitor`
finishes the slow SVG/xlsx as an orphan that bench-core's atexit backstop won't
reap. If the wait still can't collect it (e.g. `vm-monitor` hard-killed before
export), the warning points at the post-hoc recovery command below.

**Post-hoc recovery.** `vm-monitor raw-report <log_dir>` accepts EITHER the
vm_monitor log_dir (CSVs in `<log_dir>/raw_data/`) OR the raw_data dir itself —
pointing at the raw_data dir no longer doubles the path into `raw_data/raw_data/`.
The raw CSVs are always on disk (line-flushed), so host_resources is
regeneratable after any interruption.

### host_resources.xlsx 字段含义（中文版）

> 本节是 `host_resources.xlsx` 五个 sheet 的中文逐列释义（Host resources / NUMA /
> Per-VM / Disk IO / HostProc），配合上文「Raw-CSV consumer」
> 的构建/中断/恢复机制阅读。所有原始计数器都是内核累积值，消费端按相邻行 `timestamp`
> 的真实时间差 `dt` 派生为速率/百分比；`Δ` = 本行 − 上一行；首行无基线 → 该行速率为
> `NaN`（图表自动跳过）。计数器回卷（`Δ<0`，进程重启/设备重挂载）、时间差异常
>（`dt≤0` / `NaN`）或采样缺失（`dt > MAX_INTERVAL_S=10s`）→ 该行同样置 `NaN`，不再 crash
> 整张表（这是修复 `could not convert string to float: '2026-10-10 15:20:02'` 回归的关键守卫）。

#### Sheet 1：Host resources（宿主机总览，最多 35 列）

列按其在表中出现的顺序，依所属折线图分组列出。主机内存构成、swap 水位、页缓存压力、
进程队列都在这一张表内，右侧竖排折线图，自上而下按主题分块（图名顺序 = 阅读顺序）：

1. **内存构成** —— `Host memory` → `Buffers / dirty / writeback` → `Anon vs file cache` →
   `Swap usage`（Gauge，GB）→ `Swap cache`（MB）→ `FC memory (total PSS)` →
   `FC total RSS (GB)` → `VM memory vs FC PSS`
2. **内存压力** —— `Page-cache pressure` → `Alloc stalls` → `Swap in/out`
3. **CPU / 机群** —— `Host CPU` → `CPU cores (ublk + VM)` → `Procs running/blocked` →
   `Concurrent VMs` → `Sandbox states (API)`（有 list API 时）

> 列与图都是**按实际存在的原始数据动态收窄**的：老 raw 目录没有 `memory_mb` 就没有
> `vm_mem_gb`（`VM memory vs FC PSS` 于是退化为单线，与 `FC memory (total PSS)` 重复
> → 整张图丢弃）；后端支持 `list_sandbox_states()` 时（e2b/aenv/cubesandbox）末尾追加
> `Sandboxes running (API)` / `Sandboxes paused (API)` 两列并在最下方加
> `Sandbox states (API)` 图；fake/docker 无列表 API 时这两列两图都不出现。
> 全量数据下 Host resources 表头为 **35 列**（含 `t (s)` / `Timestamp`）+ **16 张图**；只有整列全 `NaN` 的序列会被剔除，
> 不会留下空图或空线。

图表统一 16×8 cm、18 行一个锚点（8 cm ≈ 15 行，余 3 行间隙不重叠），固定在数据表右侧
（隔一空列），不会压住任何数据列。

**主机内存** —— 图 `Host memory`，单位 GB

| 列 | 含义 | 来源 / 公式 |
|----|------|-------------|
| `mem_used_gb` | 已用内存（应用 + 内核结构，不含可回收缓存） | `(MemTotal − MemAvailable) / 1024`（`host_mem_raw.csv` 存 MB：`_read_meminfo` 已把 `/proc/meminfo` 的 kB 转 MB 再落盘；MB→GiB） |
| `mem_cache_gb` | 可回收页缓存（page cache + 可回收 slab） | `(Cached + SReclaimable) / 1024`（同上，CSV 存 MB→GiB） |

**主机 buffers / dirty / writeback / 页缓存构成** —— 图 `Buffers / dirty / writeback`
（MB）+ 图 `Anon vs file cache`（MB）

| 列 | 含义 | 来源 / 公式 |
|----|------|-------------|
| `buffers_mb` | 内核 buffer cache（原始块设备 I/O 缓冲） | `Buffers`（`host_mem_raw.csv` 已是 MB，直通；勿再 `/1024`） |
| `dirty_mb` | 待回写的脏页（写回磁盘前驻留内存） | `Dirty`（同上，MB 直通） |
| `writeback_mb` | 正在回写中的页 | `Writeback`（同上，MB 直通） |
| `anon_pages_mb` | 匿名页（堆栈等，不可回收、只能 swap） | `AnonPages`（同上，MB 直通） |
| `file_cache_mb` | 文件页缓存（**不含** tmpfs） | `Cached + Buffers − Shmem`（Shmem 缺失按 0） |
| `sreclaimable_mb` | 可回收 slab | `SReclaimable`（同上，MB 直通） |

> 与 `mem_used_gb`/`mem_cache_gb` 拆图：前者是 GB 级，buffers/dirty/writeback 是 MB 级，
> 混在一张图里后者会被压成贴 0 的平线，看不出波动。`Anon vs file cache` 把「不可回收的
> 匿名页」和「可回收的文件页缓存 + slab」画在一起——两条线交叉下行 = 内存真的吃紧（只能
> swap），缓存曲线掉而 anon 平稳 = 只是缓存被回收，不是内存耗尽。

**VM 内存 / FC 内存（总 PSS）** —— 图 `FC memory (total PSS)` + 图 `VM memory vs FC PSS`，单位 GB

| 列 | 含义 | 来源 / 公式 |
|----|------|-------------|
| `fc_pss_gb` | 所有 Firecracker microVM 进程的 PSS 之和 | `Σ_vm pss_mb / 1024`（每 VM `pss_mb` 来自 `smaps_rollup`，随 `vm_cpu_raw.csv` 落盘；压测中**不**在采样循环里累加，导出时按每采样时间戳汇总） |
| `fc_rss_gb` | 所有 Firecracker microVM 进程的 RSS 之和 | `Σ_vm rss_mb / 1024`（每 VM `rss_mb` 与 `pss_mb` **同一个** `smaps_rollup` open、一次页表遍历读出——RSS 搭 PSS 的便车零额外 I/O；同样压测结束后导出时汇总） |
| `vm_mem_gb` | 机群映射的 guest 内存总量（不是申报值） | `Σ_vm memory_mb / 1024`（每 VM `memory_mb` 来自 `get_vm_memory_from_numastat`：优先 `/proc/<pid>/numa_maps` 的节点页合计，`numastat -p` / psutil 仅作回退；随 `vm_cpu_raw.csv` 落盘）；老 raw 目录无此列 → 整列与 `VM memory vs FC PSS` 图一起消失 |

> `fc_pss_gb` 是 FC 进程按比例分摊后的总占用；`vm_mem_gb` 是该进程里 guest 实际映射的
> 页数。两者之差 ≈ FC 自身结构、页表与设备模拟等非 guest 映射部分（不是「申报 vs 实际」）。
> 差值随并发 VM 数线性上涨 = 每台 VM 的固定开销在吃内存。

> 用 PSS 而非 RSS：模板/库的共享页在 PSS 里按比例分摊到每个共享者，舰队求和 = 真实边际
> 内存；RSS 会把同一页在每个 FC 进程里各计一次，严重高估 fleet 总占用。这是本仓库的刻意
> 选择。`--no-pss` 时 `fc_pss_gb` 整列消失（列不落盘、不出现在 host_resources.xlsx，而非填 0）；
> 该 flag 只关 PSS 自己的 gauge——RSS 若开启则改走便宜的 `/proc/<pid>/status` VmRSS 读取。
> （`smaps_rollup` 也出 `Rss:`，正常采集时 RSS 搭 PSS 的便车、一次页表遍历同时读出。）

**Swap 水位（gauge）** —— 图 `Swap usage`（GB）+ 图 `Swap cache`（MB）

| 列 | 含义 | 来源 / 公式 |
|----|------|-------------|
| `swap_used_gb` | 已用 swap 量 | `(SwapTotal − SwapFree) / 1024`（`host_mem_raw.csv` 存 MB→GiB）；无 swap 时恒 0 |
| `swap_free_gb` | 剩余 swap 量 | `SwapFree / 1024` |
| `swap_cached_mb` | 换出后又换回、仍占着 swap 槽的那部分（重复换出会命中它，省一次写） | `SwapCached`（MB 直通） |
| `swap_cache_ratio_pct` | swap 缓存占「已用 swap」的比例 | `100 × SwapCached / (SwapTotal − SwapFree)`；分母为 0 时置 **0**（没换出过 = 没有缓存可言），源字段缺失时留 `NaN` |

> 这四列是**瞬时 gauge**，不做 Δ（不是速率，没有回卷问题），所以首行即有值。
> 与下面的 `Swap in/out` 分工：gauge 看「水位到哪了、还有多少余量」，速率看
> 「此刻正在换」；水位高但速率 0 = 早先换出的页一直没回来（内存长期紧张），
> 水位攀升 + 速率高 = 正在被挤压。

**页缓存压力** —— 图 `Page-cache pressure`（MiB/s）+ 图 `Alloc stalls`（/s）

| 列 | 含义 | 来源 / 公式 |
|----|------|-------------|
| `page_scan_mib_s` | 扫描页速率（kswapd + direct + throttle） | `(Δpgscan_kswapd + Δpgscan_direct + Δpgscan_direct_throttle) × page_size / 2²⁰ / dt` |
| `page_reclaim_mib_s` | 回收页速率（kswapd + direct steal） | `(Δpgsteal_kswapd + Δpgsteal_direct) × page_size / 2²⁰ / dt` |
| `file_refault_mib_s` | 文件页重命中率（回收后再次访问 = 缓存不够） | `Δworkingset_refault_file × page_size / 2²⁰ / dt` |
| `direct_reclaim_mib_s` | 直接回收速率（分配器同步阻塞在回收上的子集，**不含** kswapd；仅列不出图，阻塞信号的图看 `Alloc stalls`） | `(Δpgscan_direct + Δpgscan_direct_throttle) × page_size / 2²⁰ / dt` |
| `allocstall_per_s` | 因等待回收而停顿的分配请求数 /s | `Σ Δallocstall_*`（按 zone 类型求和，旧内核回退到单值 `allocstall`） |

> scan 高 = 内核在主动找可回收页；reclaim 高 = 真的在驱逐；file_refault 高 = 刚回收的页
> 又被要回来 = 缓存尺寸不够工作集。`direct_reclaim` / `allocstall` 是**同步阻塞**信号——
> kswapd 是后台线程，直接回收意味着分配页的进程自己停下来等，`allocstall` 是「进程被内存
> 回收卡住」最接近的内核计数。全部来自 `/proc/vmstat`，由 `_compute_pressure_rates` 派生。

**Swap 进出** —— 图 `Swap in/out`，单位 MiB/s

| 列 | 含义 | 来源 / 公式 |
|----|------|-------------|
| `swap_in_mib_s` | 从 swap 读入内存的速率 | `Δpswpin × page_size / 2²⁰ / dt`（`/proc/vmstat`；raw 消费端固定 4096 字节/页，见 2.7） |
| `swap_out_mib_s` | 内存写回 swap 的速率 | `Δpswpout × page_size / 2²⁰ / dt`（同上） |

**主机 CPU** —— 图 `Host CPU`，单位 %

| 列 | 含义 | 来源 / 公式 |
|----|------|-------------|
| `cpu_busy_pct` | 非空闲 CPU 占比（**不含** iowait） | `100 × (1 − (Δidle + Δiowait) / d_total)` |
| `cpu_iowait_pct` | iowait 占比 | `100 × Δiowait / d_total` |
| `cpu_user_pct` | 用户态 CPU 占比（含 guest） | `100 × Δuser / d_total` |
| `cpu_sys_pct` | 内核态 CPU 占比（`system`，不含 irq/softirq） | `100 × Δsystem / d_total` |

> `d_total = Δ(user+nice+system+idle+iowait+irq+softirq+steal)`（`/proc/stat` `cpu` 行前 8
> 字段之和；`guest`/`guest_nice` 已含在 user/nice 内，不重复计）。于是
> `cpu_busy% + cpu_iowait% + idle% ≈ 100%`。本表的「busy」**不含** iowait，与某些工具的
> `100 − idle%`（含 iowait）不同。
>
> **iowait 陷阱**：iowait 只在 CPU **既无可运行任务、又有未完成 I/O** 时才计数。负载变重
>（可运行任务变多）会把 iowait「挤掉」，所以 `cpu_iowait_pct` 在繁忙主机上可能不升反降，
> 即使 I/O 争用其实更严重。判断 I/O 瓶颈请看 Disk IO 的 `util%` / `await` 和页缓存压力
> 三列，而不是 iowait。

**CPU 核数（ublk + VM）** —— 图 `CPU cores (ublk + VM)`，单位 核

| 列 | 含义 | 来源 / 公式 |
|----|------|-------------|
| `ublk_cores` | 所有 ublk 守护进程占用的 CPU 核数 | `Σ_daemon Δ(utime + stime) / _CLK_TCK / dt`（`_CLK_TCK = 100`） |
| `vm_cores` | **整个 VM 机群**占用的 CPU 核数（单一聚合增量，**非**逐 VM 归一化速率之和） | `Σ_vm Δ(utime + stime) / _CLK_TCK / dt`，其中 `dt` 为**主机采样间隔**（连续 `host_cpu_raw` 时间戳之差，随主机抖动变化，**不是**单 VM 侧间隔）；只累加在两个相邻主机端点都存活的 VM 的 `Δ(utime+stime)`，最后**除一次** |
| `concurrent_vms` | 每个主机采样点的存活+可读 VM 数量（gauge） | 该采样点 `vm_cpu_raw.csv` 中不同 `vm_name` 的行数；过载程度直接可观测项 |

> 三类口径互不混淆，别串到一起：
> - **`vm_cores`（机群速率）**——主机采样区间内的**单一聚合 jiffies 增量**：先把两个端点都存活的 VM 的原始 `Δ(utime+stime)` 求和，再一次性除以 `_CLK_TCK·dt`。**按构造被主机 CPU 上界约束**：VM 进程 CPU ⊆ 主机 CPU，故 `vm_cores ≤ host_busy_cores = (Δtotal − Δidle − Δiowait)/_CLK_TCK/dt`（同一段 `/proc/stat` 即可算，**无需 `nproc`**——在任意机器上事后重算都成立，不像 `os.cpu_count()` 会拿到本机核数而非被监控主机的核数）。这正是取代旧的「逐 VM 归一化速率之和」反模式（旧实现在 NaN 稀疏的 pivot 上 `sum(skipna)`，既会少计也会超计——`vm_cores` max 曾达 808 > 384 物理核）。每行若有 `vm_cores > host_busy_cores × 1.02` 则记一条 WARNING（计数 + 最坏时间戳 + 最坏倍率）；1.02 的 ε 容纳同一次 `collect_sample` 内 host `/proc/stat`（先读）与 VM `/proc/<pid>/stat`（后读）之间几个 ms 的相位偏移。
> - **`concurrent_vms`（gauge）**——每个主机采样点的存活+可读 VM 数量，即**过载程度的直接可观测项**（`vm_cores` 无法表达的那个维度，因为速率与机群规模是两回事）。
> - **Per-VM sheet（明细下钻）**——逐 VM 的 CPU 速率；多 vCPU 的 VM 单台 >1 核是**正常**的（明细，不是机群聚合，故不适用上面的「单一聚合」口径）。
>
> **`vm_cores` 口径取舍（method A）**：只在 VM 于**两个相邻主机端点都存活**时才计入其增量——在一个采样窗**中途**出生或死亡的 VM **不计入**该窗（缺一端基线）。在 exec_ephemeral 高 churn 下这会少计瞬时 VM 的 CPU；那部分残量仍作为交叉校验体现在 `cpu_busy_pct`（主机总占用）里。method B（按时间加权部分窗 jiffies）是后续选项，本次不做。
> `vm_cores` 的 `dt` 是主机采样间隔；`ublk_cores` 的 `dt` 是该 pid 相邻两个 1 s 子采样之间的间隔（按 `<= 主机采样时刻` 取最后一个子采样，与其前一个子采样求差），不是主机端点间隔。`utime`/`stime` 来自 `/proc/<pid>/stat`。

**进程队列** —— 图 `Procs running/blocked`，单位 个（gauge）

| 列 | 含义 | 来源 / 公式 |
|----|------|-------------|
| `procs_running` | 可运行（R 状态，含排队等 CPU）进程数 | `/proc/stat` 同行 `procs_running`，瞬时值 |
| `procs_blocked` | 阻塞（D 状态，多为等 I/O/回收）进程数 | 同行 `procs_blocked`，瞬时值 |

> 与 `concurrent_vms`（并发 VM 数）配着看：`procs_running` 持续 > 物理核数 = CPU 排队；
> `procs_blocked` 抬头而 `procs_running` 不高 = 卡在 I/O 或内存回收上（再对照
> `allocstall_per_s`）。

#### Sheet 2：NUMA（每个 NUMA 节点一组列）

这张表把 `resource_report.xlsx` 里原本分开的 **NUMA CPU** 与 **NUMA 内存**时序合到一张表：
每个节点（`node0`、`node1`…）固定一组列，列名带节点前缀，便于直接对照。CPU% 由
`host_percpu_raw.csv` + `numa_cpu_map.csv` 逐 CPU 求 Δ 后按节点求和得出（与 Host resources
的 `cpu_busy_pct` 同一套定义）；内存来自 `numa_mem_raw.csv`（每个节点每采样一行）。

| 列（`<N>` = 节点号） | 含义 | 来源 / 公式 |
|----|------|-------------|
| `NUMA<N> CPU (%)` | 该节点所有 CPU 的非空闲占比（**不含** iowait，与主机口径一致） | `100 × (1 − ΣΔ(idle+iowait) / ΣΔ(total))`，按 `numa_cpu_map` 分节点聚合 |
| `NUMA<N> Used (GB)` | 节点已用内存 | `(MemTotal − MemFree) / 1024`（写入端已算好 `used_mb`，MB→GB） |
| `NUMA<N> Free (GB)` | 节点空闲内存 | `MemFree` |
| `NUMA<N> Available (GB)` | 节点可分配内存（含可回收缓存） | `MemAvailable`；该内核的 node meminfo 若无此字段写 `0`（图表上是一条贴 0 的平线，不是缺失） |
| `NUMA<N> Anon (GB)` | 节点匿名页 | `AnonPages` |
| `NUMA<N> File (GB)` | 节点文件页 | `FilePages` |
| `NUMA<N> SwapCache (MB)` | 节点 swap 缓存 | `SwapCached`（MB 直通） |
| `NUMA<N> Usage (%)` | 节点内存使用率 | `used_mb / total_mb × 100`（`total_mb = 0` 时为 0），由 `get_numa_nodes_memory` 计算后随 `numa_mem_raw.csv` 直通（**不是**内核字段） |

> 图：`NUMA CPU`（每个节点一条）、`NUMA memory used/free`、`NUMA anon vs file`、
> `NUMA swap cache`，每张图按列名后缀自动收集所有节点的序列。
>
> **不重复采集**：NUMA 的内存总量与 Host resources 的 `mem_used_gb` 是不同的口径（前者按
> 节点物理归属、后者是全机 `MemTotal − MemAvailable`），因此两边都保留原样导出，**不做**
> 「把节点分块塞进 Host resources」的重复列；要看全机总量去 `Host resources`，要看跨节点
> 倾斜来这张表。同理 NUMA CPU% 是由逐 CPU 计数派生的**另一条链**，不是 `cpu_busy_pct` 的
> 拆分——两者偶有小差异来自采样相位（`/proc/stat` 聚合行 vs 逐 CPU 行读取时刻不同）。

#### Sheet 3：Per-VM（宽表：每采样一行、每 VM 一列）

行 = 主机采样点（`t (s)`）；列 = 按平均 CPU 选出的 top-K（K=`MAX_VM_SERIES`=8）个 VM 的 CPU 核数
（`Δ(utime+stime)/_CLK_TCK/dt`），其余 VM 求和为**额外一列** `other`（不是一行）。表中不写 `vm_name`/`pid`（这两列只在 `vm_cpu_raw.csv`）；PSS/RSS 各为下方独立表（同一 VM 列集，`pss_mb` / `rss_mb` 同一 `smaps_rollup` open 读出），`--no-pss` / `--no-rss` 时对应整块消失。本 sheet 是 Sheet 1 `fc_pss_gb` /
`fc_rss_gb` / `vm_cores` 的明细下钻——想看是谁在吃内存/CPU 时用它。

#### Sheet 4：Disk IO（每块磁盘）

每块物理盘（`--disks` 或自动发现，排除 loop/ram/sr/zram/md/dm/ublk）的每采样点速率。最多保留 16 块（`_MAX_DISK_DEVICES`，按末次 `sectors_read+sectors_written` 取最忙的），其余丢弃并 WARNING。

| 列 | 含义 | 公式 |
|----|------|------|
| `r_mb_s` / `w_mb_s` | 读 / 写吞吐（MB/s） | `Δsectors_read×512/2²⁰/dt` / `Δsectors_written×512/2²⁰/dt` |
| `util_pct` | 利用率（有 I/O 在途的时间占比，0–100） | `clamp(Δms_io/1000/dt×100, 0, 100)` |
| `avg_queue_depth` | 平均在途请求数 | `Δweighted_ms/1000/dt` |
| `read_await_ms` / `write_await_ms` | 单次读 / 写平均延迟（ms） | `Δread_ms/Δreads_completed` / `Δwrite_ms/Δwrites_completed` |
| `r_iops` / `w_iops` | 读 / 写 IOPS | `Δreads_completed/dt` / `Δwrites_completed/dt` |
| `avg_rq_sz` | 平均请求大小（扇区） | `(Δsectors_read+Δsectors_written)/(Δreads+Δwrites)` |
| `inflight` | 当前在途请求数（瞬时 gauge，不做 Δ） | `/sys/block/<dev>/stat` 第 9 字段直通 |

> `ms_io` 是「至少 1 个 I/O 在途」的累计毫秒，`util_pct` 接近 100% = 磁盘饱和；
> `avg_queue_depth` 高 = 排队；`await` 高 = 单次 I/O 慢。多盘同时高 = 存储成瓶颈。
> `avg_rq_sz` 小 ≈ 随机小 I/O，大 ≈ 顺序 I/O。数据来自 `/sys/block/<dev>/stat`。
> `inflight` 是唯一不做 Δ 的列：首行即有值，计数器回卷的那个区间也不置 `NaN`（gauge 无需基线）。
> 图：`Disk r/w MB/s`、`Disk util %`、`Disk await`、`Disk queue depth / inflight`、
> `Disk IOPS`（每块盘一组序列，按列后缀自动匹配）。
> 表头与图例是 `<device> Read (MB/s)` 这样的可读标签（内部列名仍是 `<device>_r_mb_s`）。

#### Sheet 5：HostProc（按名字跟踪的宿主进程）

仅当 `--host-proc` / `monitor.host_procs` 有配置时生成：每个命名进程（`name`，按
`comm[:cmdline]` 解析 pid）一条 CPU 核数曲线（`Δ(utime+stime)/_CLK_TCK/dt`，按
`(name, pid)` 分组，pid 重启不跨 pid 求差）和一条 PSS（GB）曲线。

#### 时间戳与 Δ 守卫

- 原始 CSV 的 `timestamp` 是带亚秒的 wall-clock 字符串（`2026-10-10 15:20:02.123456`）。
  1s 亚采样的 ublk/disk 写 `.%f`——否则亚秒样本会撞进同一整秒 → 重复时间戳 → `sub_dt=0`
  → Δ 守卫把整列 NaN 化。消费端 `_ts_to_epoch` 归一化为浮点 epoch 秒：强制
  `datetime64[us]` → int64 微秒 → `/1e6`，**保留亚秒分数**（整秒采样的 host CSV 分数为 `.0`，
  行为不变）；对 `datetime64` 单位无关（避免不同 pandas 构建存 `[ns]`/`[us]` 导致速率 1000×
  偏差——`cpu_busy%` 因 dt 在比式里相消而侥幸正确，但 ublk/swap/disk 速率会全错）。
- 每个速率列都过 Δ 守卫：`Δ<0`（计数器回卷/进程重启）或 `dt≤0`/`NaN`/`dt>10s`（采样
  缺失）→ 该行置 `NaN`，不污染后续均值/图表，也不 crash 构建。

### 2.8 Disabling collectors (`--no-X`, `monitor.skip`)

By default every `/proc`-based resource collector runs (backward-compat). Opt
out with `--no-<collector>` flags (default ON; disabling degrades gracefully —
the collector's history stays empty, so its timeline sheet/SVG is omitted and
`Summary` shows that row at 0). VM discovery (`get_vms_realtime` + the per-VM
record loop) is always on; only the auxiliary resource collectors toggle.

| `--no-X` flag | Collector / sub-tool | Omitted when disabled |
|---|---|---|
| `--no-hugepage` | `collect_hugepage_stats` | Hugepage rows (Summary) |
| `--no-numa-cpu` | `collect_numa_cpu` | NUMA_Overview CPU% |
| `--no-host-stats` | `collect_host_stats` | Summary `Host Avg/Peak Memory` rows are omitted; `Host Avg/Peak CPU` survive when `host_cpu_raw.csv` exists. CPU/memory series drop from `host_resources.svg` and `cpu.svg`; the files are still written while detail/pressure history exists. Host resources CPU/mem columns remain (raw-CSV-derived). |
| `--no-swap` | `collect_swap_stats` | `swap.svg`; swap rows in the `resource_report.xlsx` Summary are **omitted**, not zeroed. Host resources `swap_*` columns remain (derived from the always-dumped `host_mem_raw.csv` / `host_vmstat_raw.csv`). |
| `--no-host-mem-detail` | `collect_host_mem_detail` | Summary `Dirty Avg`/`Dirty Peak`/`Writeback Peak` become 0 and the dirty/writeback series drop from `host_resources.svg`; Host resources cached/buffers/dirty/writeback columns remain (raw-CSV-derived). |
| `--no-pressure` | `collect_host_pressure` | `host_pressure.svg`; Summary `Page Scan Peak`/`Page Reclaim Peak`/`File Refault Peak` become 0. Host resources pressure columns remain (raw-CSV-derived). |
| `--no-psi` | `collect_psi` | `host_psi_raw.csv` (hosts without `/proc/pressure` warn once and skip) |
| `--no-numa-memory` | `get_numa_nodes_memory` | `numa_mem_raw.csv` + Host resources NUMA memory columns; the memory series drop from `numa.svg` (the file is still written while NUMA CPU history exists). |
| `--no-vm-total` | `collect_vm_total_memory` | `vm_total.svg` (and summary.csv `VM Total Memory` rows). `vm_mem_gb` in Host resources remains (derived from always-dumped `vm_cpu_raw.csv` `memory_mb`). |
| `--no-disk` | `collect_disk_stats` | `disk_io_raw.csv` + Disk IO sheet + `disk_latency.svg`; `disk_io.svg` is still written (ublk Devices panel only) while `ublk_history` exists. |
| `--no-ublk` | `collect_ublk_count` | `ublk_history` (Summary `ublk Devices Peak` and the ublk panel of `disk_io.svg`). `ublk_cpu_raw.csv` / `ublk_cores` are gated by `--no-ublk-daemon`, not this flag. |
| `--no-ublk-daemon` | `collect_ublk_daemon` | `ublk_cpu_raw.csv`; Host resources `ublk_cores` renders blank (all-NaN column, ublk series dropped from `CPU cores (ublk + VM)`). |
| `--no-hostproc` | `collect_host_procs` | `HostProc` sheet (in `host_resources.xlsx`) + `hostproc_cpu_raw.csv` |
| `--no-pss` | skips the per-VM smaps_rollup walk (`_read_pss_rss_mb`) | `fc_pss_gb` column + Per-VM PSS block **omitted** (column disappears, not zeroed); the raw `vm_cpu_raw.csv` keeps an empty `pss_mb` column. RSS, when `--no-rss` is unset, falls back to a cheap `/proc/<pid>/status` VmRSS read, so `fc_rss_gb` is kept |
| `--no-rss` | per-VM `rss_mb` key gate in `_read_heavy_vm_fields` (after the shared `_read_pss_rss_mb` open) | `fc_rss_gb` column **omitted** (disappears); PSS in the same smaps_rollup open is unaffected, so `fc_pss_gb` is kept |
| `--no-devkit-mem` | `devkit_mem` sub-tool | DevKit_Memory / NUMA_Bandwidth |
| `--no-devkit-topdown` | `devkit_top_down` sub-tool | DevKit_TopDown |

The devkit split is necessary because `devkit_path` is shared by both sub-tools
— `.env` path control cannot run only one. The other external profilers
(ksys / ub_watch / smap_bw / getfre) stay `.env`-path-controlled (a missing
path already skips them).

`ublk`, `ublk_daemon`, and `disk` are independent histories. Disabling `disk`
alone leaves ublk device counts and daemon-core samples captured (in
`ublk_history` / `ublk_daemon_history` and `ublk_cpu_raw.csv`) and they still
land on the `Host resources` sheet (`ublk_cores`), since that sheet is derived
from raw CSVs rather than from `disk_history`. `ublk_daemon` degrades gracefully
on hosts with no `uvm-ublk-daemon`: `ublk_cpu_raw.csv` is not created and Host
resources `ublk_cores` is an all-NaN (blank) column with the ublk chart line
dropped — not padded to 0.

From bench-core, the same switches forward through a single `monitor.skip`
list (hyphenated stems):

```yaml
monitor:
  skip: [swap, hugepage, devkit-mem]   # -> vm-monitor --no-swap --no-hugepage --no-devkit-mem
```

A YAML list is preferred; a comma string (`skip: swap, hugepage`) is also
accepted (whitespace stripped). Unknown names log
`Unknown collector name: <name>, skip ignored` and are dropped — never a
silent no-op, never a crash on a typo.

A `Summary` row at `0` for a disabled collector means "no samples collected"
(the collector never ran), which is indistinguishable from "the metric
genuinely measured 0" in the exported value alone — consult the corresponding
timeline sheet's presence to tell them apart (absent sheet = not collected).
Exception: the swap Summary rows are omitted entirely (not zeroed) when
`--no-swap` is set.

---

## 3. Using metrics for bottleneck identification

### CPU bottleneck
- `bench_core`: the kernel doesn't emit CPU TopDown — inspect task `Avg Latency` + `P99 Latency`, the `[Round Comparison]` `Tail` column (tail ratio), and creation-timing P95/P99 to localize lifecycle regressions.
- `vm_monitor`: high `Backend Bound (%)` / `Bad Speculation (%)` on `DevKit_TopDown`; low `IPC` on `KSys`; high `VM Avg CPU` / `VM Peak Total CPU` on `Summary`.

### Memory / cache bottleneck
- `vm_monitor`: high `Mem Bound (%)` / `L3 Bound (%)` (`DevKit_TopDown`); high `L2D/L1D Miss (%)` (`DevKit_Memory`); high `L2 Miss Latency Avg` / `L3 Miss Latency Avg` (`KSys`); rising `Dirty Peak` / `Writeback Peak` (`Summary`, Host resources sheet).

### NUMA / interconnect
- `vm_monitor`: compare per-node `Read (MB/s)` / `Write (MB/s)` (`NUMA_Bandwidth`); high `Avg Read (ns)` / `Avg Write (ns)` (`UBWatch_Latency`); per-node `NUMA{N} Usage (%)` drift on the host_resources NUMA sheet (`numa.svg` plots NUMA memory used and NUMA CPU usage, not usage %).

### Disk I/O
- `vm_monitor`: high `{dev} Util (%)` + rising `{dev} Read/Write Await (ms)` + `{dev} Queue Depth` (Disk IO sheet / `disk_io.svg` / `disk_latency.svg`); `Disk Write Peak` on `Summary`.

### Swap / memory pressure
- `vm_monitor`: rising `Swap In/Out Rate` + `Swap Cached` (Host resources sheet / `swap.svg`); high `Page scan (MiB/s)` / `Page reclaim (MiB/s)` / `File refault (MiB/s)` (Host resources / `host_pressure.svg`), or `Page Scan Peak` / `Page Reclaim Peak` / `File Refault Peak` (Summary); `Swap Peak Usage %` on `Summary`.

### Sandbox lifecycle (kernel)
- `bench_core`: `--create-only` creation-timing P95/P99 of `create_elapsed` vs `ready_check_elapsed` to localize startup cost; workflow `Verify Success:` (coding) and `Success Rate:` + `Tail` column (tail ratio; browser/document) to localize task regressions.

---

## Related documentation

- [Usage Guide – Log Collection Tools](../guide/usage-guide.md#log-collection-tools): `.env` paths + flags for devkit / ksys / ub_watch / smap_bw / uprof / getfre.
- [bench-core usage (中文)](../guide/bench-core-usage-zh.md): `bench-core` install → config → CLI → cleanup → troubleshooting.
- [System design](../architecture/design.md) / [design-en.md](../architecture/design-en.md): architecture and data flow.
