# faststart-bench Usage Guide

`faststart-bench` measures the **control-plane lifecycle operations** of a sandbox backend: create, snapshot, restore, rollback, clone, pause, resume, and bulk multi-image boot. It answers one question: *at a given concurrency, spec, and image set, what are the latency (p50/p99) and throughput of this backend's start/stop APIs?*

How it relates to the repo's other two workloads: `bench-core` runs task streams on a fixed fleet, `oversub-bench` sweeps replay trajectories under oversubscription, and `faststart-bench` is the third shape — **one measured unit is a single lifecycle API call**, the load is a request queue with a concurrency gradient. They are independent; faststart touches none of the kernel spine.

---

## 1. Quick start (3 commands)

```bash
cd /tmp/faststart-bench-wt        # the branch's worktree (or any checkout of it)

# 1. Fake smoke: no backend or credentials needed, seconds, all 8 operations
PYTHONPATH=src python3 -m bench_core.faststart.cli \
  --suite config/faststart/smoke.yaml --provider fake --output-root results/fs-smoke

# 2. Real backend (local AENV server, all 8 operations, ~1 minute; add --dry-run to preview)
PYTHONPATH=src python3 -m bench_core.faststart.cli \
  --suite config/faststart/suite.yaml --output-root results/fs-aenv

# 3. Read the results: per-sandbox creation/usable/lifetime times
column -s, -t < results/fs-aenv/sandboxes.csv | less -S
```

What lands in `results/fs-aenv/` (real numbers from the 2026-12-01 live run):

```
sandboxes.csv (10 real sandboxes, 3 rows shown)
sandbox_id          operation  create_sec  usable_sec  alive_sec  kill_status
01a231c2-a691-…     create     0.229       0.241       0.1        ok
01a231c2-a78f-…     create     0.016       0.027       0.1        ok

summary.csv (one row per trial; min/p50/p90/p95/p99/avg/max all in the columns; headers below abridged — real names look like op_sec_p50)
operation  concurrency  op_p50      op_p95      op_p99      usable_p50  alive_p50
create     1            0.017       0.229       0.229       0.028       0.1
pause      1            0.068       0.068       0.068       —           5.1   ← hold_sec=5 shows up
resume     1            0.211       0.211       0.211       0.226       5.4

report.txt (percentile block per trial: op=the operation's own call time, usable=creation->usable, alive=total lifetime)
create  c=1  ok=4/4 tps=6.827 valid=True
    op:     min=0.015 p50=0.017 p95=0.229 p99=0.229 max=0.229
    usable: min=0.026 p50=0.028 p95=0.241 p99=0.241 max=0.241
    alive:  min=0.1 p50=0.1 p95=0.1 p99=0.1 max=0.1
    dispose: min=0.02 p50=0.02 p95=0.03 p99=0.03 max=0.03
    trial: prep=0.0s test=0.8s teardown=0.1s per_sandbox=0.2s  (test = start-to-end of the timed window; prep + cleanup excluded)
```

---

## 2. The test ladder: clear each tier before the next

| Tier | Command | Verifies |
|---|---|---|
| **Tier 0: fake** | `--suite config/faststart/smoke.yaml --provider fake` | The toolchain itself. No SDK, seconds, all 8 operations |
| **Tier 1: real, small** | `--suite config/faststart/suite.yaml` | The real-backend chain works (credentials/endpoints/probe/reaping), all 8 operations (unsupported ones auto-skip), ~1 minute |
| **Tier 2: scale up** | edit `concurrency`/`requests` in the suite, rerun | Degradation curves. `--estimate` first; `--max-live N` as a guard |

Before scaling, run `--estimate`: it prints the trial count, live peak, and total requests without touching the backend. `--max-live 50` refuses to run when the estimated live peak exceeds 50 sandboxes (protects the backend).

---

## 3. The eight operations: what each is for and how to configure it

| Operation | In one sentence | Requires |
|---|---|---|
| `create` | Create the same template/image repeatedly; measure creation latency and throughput | EphemeralCapable |
| `multi_image` | Boot **many different images** at once in cold/warm waves; measure image distribution and caching | `image_list_file` / `image_pattern` |
| `snapshot` | Checkpoint a running sandbox | CheckpointCapable |
| `restore` | Boot a NEW sandbox from a checkpoint | CheckpointCapable |
| `rollback` | Revert a running sandbox in place | RollbackCapable |
| `clone` | Fork a running sandbox into a new one | CloneCapable |
| `pause` | Suspend a sandbox (frees memory), optionally dwell N seconds | LifecycleCapable |
| `resume` | Resume a suspended sandbox | LifecycleCapable |

Unsupported operations are **skipped automatically** (WARNING; `--strict` fails instead) — no manual exclusion needed. What each backend can actually measure today:

| Provider | Operations | What to prepare |
|---|---|---|
| fake | all 8 | nothing (Tier 0) |
| aenv (this host :8000, live-verified) | create, snapshot, restore, clone, pause, resume, multi_image | key in `~/.e2b/config.json`; template = the template **name** registered on the server (`GET /templates` -> `names`; this deployment: `swerebench-arm64-aftership-clickhouse-sql-parser`) |
| aenv-go (gitcode mainline, **live-verified**) | same as aenv (through the Go worker) | build the Go worker: `bash go-client/build.sh` (needs go ≥1.22, installed at /usr/local/go on this host) |
| sandboxsched | create, snapshot, restore, pause, resume, multi_image | a reachable OpenSandbox server (`domain:`), `sandbox_group`, real image refs; SDK `opensandbox==1.2.0` |
| docker | create, multi_image | the image locally (fetch-image pipeline); SDK `docker` |
| e2b (cloud) | create | a real access token |
| cubesandbox | create, pause, resume | `pip install '.[cubesandbox]'` |

Note: `rollback` is **declared by no backend today** (aenv restores by booting a new sandbox from the checkpoint; `clone` is declared by aenv/aenv-go via fork) — a capability is only declared once its SDK call names are verified (an unverified claim would label latencies wrongly), so the matrix skips it for now.

### Configuration examples (copy into a suite)

```yaml
operations:
  # concurrency gradient x request count (grid: product = full cross, zip = pairwise)
  create:
    concurrency: [1, 5, 20, 50]
    requests:    [20, 100]

  # multi-image cold/warm — the arithmetic is explicit:
  #   total sandboxes = images x replicas;
  #   wave 0 boots ONE per image (cold = first pull/unpack), waves 1..R-1 fill
  #   the remaining replicas (warm = cached); waves are serial and at most
  #   `concurrency` requests are in flight at any moment; every sandbox stays
  #   alive until teardown (recycle defaults off) -> live peak = images x replicas.
  #   schedule: flat drops the waves: all images x replicas requests go through
  #   ONE concurrency-bounded queue (the "launch according to concurrency" shape).
  multi_image:
    - image_list_file: images.txt         # one image per line; or image_pattern+image_count
      replicas: [8, 16]                   # replicas may be a list too
      concurrency: [80, 160]
      grid: product                       # product (full cross) or zip (elementwise);
                                          #   grid pairs concurrency with replicas here
      schedule: flat                      # flat | waves (default waves)
  # worked example: 2 images x 2 replicas, concurrency 2 -> 4 sandboxes total;
  #   wave 0 starts 2 in flight (img-a + img-b, cold); once wave 0 completes,
  #   wave 1 starts the other 2 (warm); never more than 2 in flight.

  # checkpoints: repeats repeats the WHOLE trial 5 times (results take the median)
  snapshot:
    concurrency: [1, 50, 100]
    repeats: 5
  restore:
    concurrency: [1, 10]
    requests: [100]
    restore_source: shared

  # pause/resume: hold_sec keeps the fleet suspended N seconds (pause dwells
  # AFTER the timed window, resume BEFORE) — visible directly in alive_sec
  pause:
    concurrency: [1, 5, 10]
    hold_sec: 10
  resume:
    concurrency: [1, 5, 10]
    hold_sec: 10
```

`grid` decides how the `concurrency` and `requests` lists pair when an operation gives both (default `product`): `product` runs the full cross — `concurrency: [1, 10]` × `requests: [5, 50]` = 4 trials (1,5) (1,50) (10,5) (10,50); `zip` pairs them elementwise — 2 trials (1,5) (10,50), both lists should be the same length. multi_image pairs `concurrency` with `replicas` the same way (requests then = images × replicas). Without a lists-bearing partner `grid` has no effect.

Shipped suites (both **self-contained** — ALL provider connection blocks live inside the suite, switching backends is a one-line `provider:` change): `config/faststart/smoke.yaml` (**fake-only** Tier 0, all names fake) and `config/faststart/suite.yaml` (carries aenv/aenv-go/sandboxsched/docker/e2b blocks; the local real AENV is live-verified; all 8 operations are enabled, multi_image reads `config/faststart/images.txt`). `results/` is local scratch — never commit it.

---

## 4. Suite YAML anatomy

```yaml
# the provider connection block lives directly in the suite (recommended):
aenv:
  template: "swerebench-arm64-aftership-clickhouse-sql-parser"   # template NAME (GET /templates -> names, see §7)
  env:
    E2B_API_URL: "http://localhost:8000"      # control plane
    E2B_SANDBOX_URL: "http://127.0.0.1:8000"  # data plane (envd proxy)

provider: aenv                             # which backend
isolation: auto                            # auto | process | inprocess
cooldown_sec: 5                            # calm-down after each trial's teardown (seconds)
max_live: null                             # fail fast when the estimated live peak exceeds this
base_config: null                          # optional external YAML with provider blocks; inline blocks win

readiness:                                 # the DRIVER's readiness probe (providers never poll internally)
  enabled: true                            # false = no probe (usable_sec recorded as fallback)
  interval_start_ms: 50                    # first probe delay
  backoff: 1.5                             # backoff factor
  interval_max_ms: 1000                    # interval cap
  timeout_sec: 300                         # probe budget (expiry marks the request timeout)
  probe_command: "true"                    # probe command: exit 0 = usable

timeouts:                                  # request/trial/teardown/interrupt_grace/child_startup (seconds)
verification:                              # default_mode: none|sample|all, samples: 3, strict: true
```

Validation is operation-table-driven and fails fast: `hold_sec` only on pause/resume; image keys only on multi_image; `recycle` only on the recyclable rows; pause/resume force `iterations=1` and `requests<=slots` (one source serves one call); `verify` only on operations that have a verify check.

Operation bodies accept: `concurrency`, `requests`, `iterations` (repeats per request; request count = slots × iterations when `requests` is absent), `repeats` (whole-trial repeats), `slots` (source sandboxes; default = concurrency), `hold_sec`, `recycle`, `grid` (`product` default / `zip`), `restore_source`, `verify` (`none|sample|all`, overrides the global mode), `image_list_file` / `image_pattern` / `image_count` / `replicas` (multi_image only).

---

## 5. CLI flags

```
faststart-bench --suite SUITE [--provider NAME] [--operations a,b]
                [--concurrency 1,10] [--repeats N] [--isolation auto|process|inprocess]
                [--output-root DIR] [--estimate] [--dry-run] [--max-live N] [--strict]
                [--verify-stateful] [--dangerous-cleanup-all] [--no-vm-monitor]
                [--log-level {debug,info,warning}]
```

| Flag | Effect |
|---|---|
| `--operations / --concurrency` | two orthogonal filters, run the intersection |
| `--repeats N` | repeat every whole trial N times (overrides the suite) |
| `--estimate` | print size/live-peak/request total, then exit — no backend calls |
| `--dry-run` | validate + expand the plan + write plan.json, then exit — no backend calls |
| `--max-live N` | refuse to run when the estimated live peak exceeds N |
| `--cooldown-sec S` | calm-down after each trial's teardown, before the next trial (overrides the suite's `cooldown_sec`) |
| `--strict` | unsupported operations/fields fail the run; the default skips them with a WARNING |
| `--verify-stateful` | bump verify to `sample` for every operation with a verify check (explicit suite values win) |
| `--dangerous-cleanup-all` | run the backend's global cleanup after the suite (may touch other sandboxes; off by default) |
| `--no-vm-monitor` | accepted for symmetry (the host-monitor bracket is a P5 follow-up) |

**Exit codes**: `0` every trial valid; `1` the run completed but at least one trial is invalid (see report.txt `[flags]`); `2` configuration/preflight error.

---

## 6. Reading the results

```
results/<run>/
  summary.csv         <- THE overall summary: one flat row per trial (all calibers)
  sandboxes.csv       <- every sandbox of the run (concatenated from batches)
  report.txt          <- human summary + [flags] risk markers
  plan.json           <- the expanded plan (dry-run writes only plan.json + report.txt)
  <operation>/c<C>/r<R>/repeat-NN/   <- batch dir (this batch detail)
    summary.json       <- this batch summary (flat: op_sec_min/p50/.../max)
    sandboxes.csv      <- this batch per-sandbox startup times
    ops.jsonl          <- the single source of truth: one row per timed call
    driver.log         <- child stdout/stderr (process-isolated trials only)

Which table for which question:

- "**What is the p99**" -> `summary.csv`: `op_sec_p99` / `usable_sec_p99` / `alive_sec_p99` columns.
- "**What happened to THIS sandbox**" -> `sandboxes.csv` (root or batch): `create_sec`/`usable_sec`/`alive_sec`/`cold_warm`/`kill_status`.
- "**Drill into one call**" -> take the `sandbox_id` into the batch's `ops.jsonl`. Each row records its boot source: `template` for the template-based operations, `image` for multi_image (the other stays null).
- "**Start to end of the TEST PHASE**" -> `summary.csv` `total_sec` = the timed window (`phase_wall_sec`). Preparation (`setup_sec`, e.g. source sandboxes/snapshots) runs before the start and `teardown_sec` (cleanup/reaping) after the end -- both are recorded separately and never inside `total_sec`, same as per-call disposal is kept out of `op_sec`.
- "**Cost per sandbox**" -> `summary.csv` `sec_per_sandbox` = `total_sec / sandbox_count` (the test window amortized over every sandbox the trial handled). The first columns are ordered for scanning: operation, concurrency, requests, the op percentiles (min/p50/p90/p95/p99/avg/max), `total_sec`, `sec_per_sandbox`; the remaining columns follow.

### The sandbox ledger (per-sandbox execution times)

`sandboxes.csv` is a first-class artifact, not a footnote: every sandbox
the run created gets one row with its full execution window --
`sandbox_id`, `origin` (prepare/request/verify), `created_at`/`killed_at`,
`alive_sec` (creation -> kill), plus the creating call's `create_sec` /
`usable_sec` and `kill_status` (`ok` / `error` / `open`). Sandboxes teardown
could not kill still appear with `kill_status=open`, so a leaked sandbox is
visible instead of vanishing. The run-root table is filterable by
`operation` / `concurrency` / `repeat`; each batch also keeps its
own copy.

Timing calibers (never mixed): `api_sec` = the bare provider call (the summary column is `op_sec_*`); `usable_sec` = the driver probe's first success; `dispose_sec`/`verify_sec`/`setup_sec`/`teardown_sec` are all timed separately. Percentiles count OK calls only; failures count toward the success rate, never the latency distribution.

---

## 7. Running against real providers

The driver runs the provider's `prepare_env()` before any SDK call (same as `bench-core`), so credentials and endpoints flow exactly as they do there:

- **aenv (this host :8000)**: `E2B_API_URL` is the control plane, `E2B_SANDBOX_URL` the data plane (envd proxy) — **both must point at the server**. The `template` field takes the template **name** registered on the server (`GET /templates` -> `names`; this deployment: `swerebench-arm64-aftership-clickhouse-sql-parser`, live-verified). A snapshot id is also accepted where a checkpoint reference is expected (restore), but the suite's `template:` should be the name. Real key: `~/.e2b/config.json` as `{"teamApiKey": "e2b_..."}` (or fill `E2B_API_KEY` in the block); the shipped placeholders are treated as unset and fall back to that file, so no real key ever lands in the repo.
- **SDK versions are pinned** (`pyproject.toml`): `e2b==2.46.0` (2.47+ changed the create shape and gets 405s from AENV), `opensandbox==1.2.0`. The interpreter running `faststart-bench` needs the selected provider's SDK — if it is missing, the provider silently falls back to its import mock and faststart **fails fast** with `mock sandbox id ... install 'e2b==2.46.0'` instead of measuring garbage.
- **sandboxsched**: `domain: "<host>:<port>"` must point at a reachable OpenSandbox server (default `localhost:8080` — none runs locally); `sandbox_group` is REQUIRED; auth via `OPEN_SANDBOX_API_KEY` in the shell or `api_key:` in the block. Optional: `ready_timeout` (endpoint publication wait, default 300), `use_server_proxy` (route exec through the server when sandbox endpoints are not directly routable), `envd_port` (default 49983).
- **cubesandbox**: `cubesandbox:` block — `template` (template ID), `timeout` (sandbox idle TTL, seconds), `request_timeout` (bound on control-plane HTTP calls, seconds), `env` (`CUBE_API_URL` / `CUBE_API_KEY` / `CUBE_SANDBOX_DOMAIN`); requires `pip install '.[cubesandbox]'`.
- Every sandbox is created with metadata `{"managed_by": "faststart-bench", "run_id": …, "trial_id": …}`; backends implementing `cleanup_managed` (sandboxsched) can reap exactly this run's resources with it.

## 8. Isolation and verification

- **Isolation**: under `auto`, fake/docker run in-process; every other backend runs **one trial per subprocess** (`--run-trial`), supervised by the parent with terminate→grace→kill — a hung child cannot poison the next trial, and the parent reaps by tags.
- **Verification (opt-in)**: `verify: sample` checks N results, `all` checks every result. Prepare writes a marker file into the source sandbox; the check `cat`s it back inside the produced sandbox — a backend that "restores" without carrying filesystem state fails the check, which is the point. `strict: true` invalidates the trial on a failed check. Verification is extra load: verify-on runs are **never comparable** to verify-none runs (the mode is recorded in every summary).

## 9. Known limitations

- Cold/warm is defined within one trial's waves; backend image caches warm across trials and are not controlled.
- The probe is real load (`probe_sec` is recorded); the default `true` only proves the exec plane answers — use a stronger `probe_command` for business readiness.
- Subprocess isolation adds per-trial startup overhead; trials run serially.
- One driver process: at very high concurrency the client may saturate first; no sharding yet (P5).
- No automatic retries: errors are classified and recorded; excluding transient errors belongs to analysis, not the driver.
- `--no-vm-monitor` / xlsx export / rollback+clone capability declarations are reserved follow-ups.

## 10. Extending

- **New backend**: implement the contract + the capability Protocols it really supports, set the semantics class attrs (`supported_profile_fields`, `snapshot_kind`, …), support `probe_ready=False` on the create verbs, add it to `_PROVIDERS` — the matrix, preflight, and reports follow automatically.
- **New operation**: one row in `model.py`'s `OPERATIONS` table; capability derivation, validation, the matrix, and the executor all follow.

## See also

- Chinese version: [faststart-bench-usage-zh.md](faststart-bench-usage-zh.md)
- bench-core usage: [bench-core-usage.md](bench-core-usage.md); oversub sweep: [oversub-bench-usage.md](oversub-bench-usage.md)
