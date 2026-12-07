# faststart-bench Usage Guide

`faststart-bench` measures the **control-plane lifecycle operations** of a sandbox backend: create, snapshot, restore, rollback, clone, pause, resume, and bulk multi-image boot. It answers one question: *at a given concurrency, spec, and image set, what are the latency (p50/p99) and throughput of this backend's start/stop APIs?*

How it relates to the repo's other two workloads: `bench-core` runs task streams on a fixed fleet, `oversub-bench` sweeps replay trajectories under oversubscription, and `faststart-bench` is the third shape — **one measured unit is a single lifecycle API call**, the load is a request queue with a concurrency gradient. They are independent; faststart touches none of the kernel spine.

**Mental model**: one trial = operation × template × concurrency × requests × repeat (multi_image: images × replicas). One run produces `summary.csv` (slim: p50/p95/p99/avg), `stats.csv` (full percentiles + `total_s`), `sandboxes.csv` (per-sandbox ledger), `ops.jsonl` (per-call truth) and `report.txt` (human summary).

**Contents**

1. Quick start
2. The test ladder
3. The eight operations
4. Suite YAML anatomy
5. CLI flags
6. Reading the results
7. Running against real providers
8. Isolation and verification
9. Known limitations
10. Extending

---

## 1. Quick start (3 commands)

`faststart-bench` is installed as a console script; `PYTHONPATH=src python3 -m bench_core.faststart.cli` is the source-tree fallback.

```bash
# 1. Dry-run the fake smoke: no backend, no credentials, prints plan + matrix
faststart-bench --suite config/faststart/smoke.yaml --provider fake \
  --dry-run --output-root results/fs-smoke-plan

# 2. Run it: all 8 operations, seconds (Tier 0)
faststart-bench --suite config/faststart/smoke.yaml --provider fake --output-root results/fs-smoke

# 3. Real backend: the shipped suite defaults to the fake provider. Set
#    provider: aenv in it (or pass --provider aenv; the boot spec re-derives
#    from that block). Its aenv block carries a local deployment's real
#    values -- replace template/host with yours. All 8 operations, ~1 minute.
faststart-bench --suite config/faststart/suite.yaml --provider aenv --output-root results/fs-aenv
```

What lands in `results/fs-aenv/` (real numbers from the 2026-12-01 live run; the samples below show only the core columns — the full column dictionary is in §6):

```
sandboxes.csv (10 real sandboxes, 3 rows shown)
sandbox_id          operation  create_s  usable_s  alive_s  kill_status
01a231c2-a691-…     create     0.229       0.241       0.1        ok
01a231c2-a78f-…     create     0.016       0.027       0.1        ok

summary.csv (one row per trial; slim: p50/p95/p99/avg per caliber; the full min/p90/max set is in stats.csv)
operation  concurrency  api_p50_s   api_p95_s   api_p99_s   usable_p50_s  alive_p50_s  total_s  s_per_sandbox
create     1            0.017     0.229     0.229     0.028       0.1        0.8        0.2
pause      1            0.068     0.068     0.068     —           5.1        5.1        5.1   ← hold_sec=5 shows up
resume     1            0.211     0.211     0.211     0.226       5.4        0.3        0.3

report.txt (percentile block per trial: api=the operation's own call time, usable=creation->usable, alive=total lifetime)
create  c=1  ok=4/4 tps=6.827 valid=True
    api:    min=0.015 p50=0.017 p95=0.229 p99=0.229 max=0.229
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
| `multi_image` | Boot **many different images**: cold/warm waves (`schedule: waves`) or one concurrency-bounded queue (`schedule: flat`); measure image distribution and caching | `image_list_file` / `image_pattern` |
| `snapshot` | Checkpoint a running sandbox | CheckpointCapable |
| `restore` | Boot a NEW sandbox from a checkpoint | CheckpointCapable |
| `rollback` | Revert a running sandbox in place | RollbackCapable |
| `clone` | Fork a running sandbox into a new one | CloneCapable |
| `pause` | Suspend a sandbox (frees memory), optionally dwell N seconds | LifecycleCapable |
| `resume` | Resume a suspended sandbox | LifecycleCapable |

Unsupported operations are **skipped automatically** (WARNING; `--strict` fails instead) — no manual exclusion needed. What each backend can actually measure today (credentials / endpoints / template settings for each provider live in §7 — not repeated here):

| Provider | Operations |
|---|---|
| fake | all 8 |
| aenv (this host :8000, live-verified) | create, snapshot, restore, clone, pause, resume, multi_image |
| aenv-go (gitcode mainline, **live-verified**) | same as aenv (through the Go worker) |
| sandboxsched | create, snapshot, restore, pause, resume, multi_image |
| docker | create, multi_image |
| e2b (cloud) | create |
| cubesandbox | create, pause, resume |

Note: `rollback` is still **declared by no backend today**; `clone` is declared by aenv/aenv-go via fork. A capability is only declared once its SDK call names are verified (an unverified claim would label latencies wrongly), so the matrix skips rollback for now. xlsx export and the vm-monitor bracket remain reserved follow-ups.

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

`grid` decides how the `concurrency` and `requests` lists pair when an operation gives both (default `product`): `product` runs the full cross — `concurrency: [1, 10]` × `requests: [5, 50]` = 4 trials (1,5) (1,50) (10,5) (10,50); `zip` pairs them elementwise — 2 trials (1,5) (10,50), both lists should be the same length. multi_image pairs `concurrency` with `replicas` the same way (requests then = images × replicas). multi_image also chooses its dispatch shape: `schedule: flat` (one concurrency-bounded queue, as in the example) or `schedule: waves` (wave 0 cold, later waves warm).

Shipped suites (both **self-contained** — ALL provider connection blocks live inside the suite, switching backends is a one-line `provider:` change): `config/faststart/smoke.yaml` (**fake-only** Tier 0, all names fake) and `config/faststart/suite.yaml` (**defaults to fake so it runs out of the box**; its aenv/aenv-go/sandboxsched/docker/e2b blocks carry this deployment's real values — set `provider: aenv` for a real run, all 8 operations enabled, multi_image reads `config/faststart/images.txt`). `results/` is local scratch — never commit it.

---

## 4. Suite YAML anatomy

Read top-to-bottom: a minimal runnable suite first, advanced knobs after the operations.

```yaml
# ---- 1) minimal runnable suite: provider block + provider + operations ----
aenv:
  template: "your-template-name"   # template NAME registered on your server (GET /templates -> names, see §7)
  env:
    E2B_API_URL: "http://<aenv-host>:8000"      # control plane
    E2B_SANDBOX_URL: "http://<envd-host>:8000"  # data plane (envd proxy)

provider: aenv                             # which backend
isolation: auto                            # auto | process | inprocess
cooldown_sec: 5                            # calm-down after each trial's teardown (seconds)
warmup:                                    # same-op warm-up before each trial's timed window
  enabled: true                            # code default OFF; the shipped suite turns it ON
  requests: 1                              # warm-up requests (int, or auto = the trial's requests)
  concurrency: 1                           # warm-up concurrency (int, or auto = the trial's concurrency)
max_live: null                             # fail fast when the estimated live peak exceeds this
base_config: null                          # optional external YAML with provider blocks; inline blocks win
templates: null                            # optional template axis, e.g. ["t1", "t2"]:
                                           #   each non-multi_image trial pins one template

operations:
  create:
    concurrency: [1, 10]
    requests: [20]
  multi_image:
    - image_list_file: images.txt
      replicas: [1, 2]
      concurrency: [2]
      schedule: flat                       # flat | waves (default waves)
```

```yaml
# ---- 2) advanced knobs (defaults are fine; keep them after operations) ----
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

`warmup` is a same-operation pre-phase: before a trial's timed window, the driver runs the trial's own operation (create → create, snapshot → snapshot, pause → pause, ...) once or `requests` times in the same child process and on the same client, using throwaway sources (create/clone/restore products are recycled immediately; source-based operations get a dedicated warm-up source). It warms connections and the backend path and never enters any measured statistic: warm-up calls are flagged in `ops.jsonl`, their sandboxes carry `origin=warmup` / `warmup_source` in `sandboxes.csv`, and `stats.csv` / `report.txt` show the `warmup_*` fields marked as excluded. A failed warm-up invalidates the trial and no measured request starts (the reference lifecycle harness behaves the same). Cost: one extra same-op call per trial; `auto/auto` roughly doubles the trial. For comparisons against control-plane-only harnesses, run with warm-up on, `readiness.enabled: false`, and `requests == concurrency`; `--warmup N` / `--no-warmup` override the suite.

### Multiple specs with the template axis

A top-level `templates:` list multiplies every non-multi_image operation by the template axis (Cartesian product); each trial pins one template and `plan.json` / `summary.csv` / `stats.csv` / `sandboxes.csv` carry a `template` column:

```yaml
templates: ["1vcpu-1gib", "2vcpu-2gib", "2vcpu-4gib"]
operations:
  create:
    concurrency: [1, 10]
    requests: [20]
```

That is 3 templates × 2 concurrency points = 6 trials. The `--dry-run` plan table prints `template` and `body` columns so the expansion is checkable before running; the provider block's own `template:` stays as the default for trials without the axis.

Operation bodies accept: `concurrency`, `requests`, `iterations` (repeats per request; request count = slots × iterations when `requests` is absent), `repeats` (whole-trial repeats), `slots` (source sandboxes; default = concurrency), `hold_sec`, `recycle`, `grid` (`product` default / `zip`), `restore_source`, `verify` (`none|sample|all`, overrides the global mode), `image_list_file` / `image_pattern` / `image_count` / `replicas` (multi_image only).

---

## 5. CLI flags

```
faststart-bench --suite SUITE [--provider NAME] [--operations a,b]
                [--concurrency 1,10] [--repeats N] [--isolation auto|process|inprocess]
                [--output-root DIR] [--estimate] [--dry-run] [--max-live N] [--strict]
                [--warmup N] [--no-warmup]
                [--verify-stateful] [--dangerous-cleanup-all] [--no-vm-monitor]
                [--log-level {debug,info,warning}]
```

| Flag | Effect |
|---|---|
| `--provider NAME` | override the suite's `provider:` |
| `--isolation auto\|process\|inprocess` | override the suite's `isolation:` |
| `--output-root DIR` | run output directory (default `results/faststart/run-<timestamp>`) |
| `--log-level {debug,info,warning}` | driver + child log verbosity |
| `--operations / --concurrency` | two orthogonal filters, run the intersection |
| `--repeats N` | repeat every whole trial N times (overrides the suite) |
| `--estimate` | print size/live-peak/request total, then exit — no backend calls |
| `--dry-run` | validate + expand the plan, PRINT the plan table, write plan.json + report.txt, then exit — no backend calls |
| `--max-live N` | refuse to run when the estimated live peak exceeds N |
| `--cooldown-sec S` | calm-down after each trial's teardown, before the next trial (overrides the suite's `cooldown_sec`) |
| `--warmup N` | override `warmup.requests` for this run (0 disables; keeps the suite's warm-up concurrency) |
| `--no-warmup` | disable the suite's per-trial warm-up for this run |
| `--strict` | unsupported OPERATIONS fail the run; the default skips them with a WARNING. Boot fields (template/image/resources) the provider cannot honor are always fatal — a benchmark must not silently measure a different shape |
| `--verify-stateful` | bump verify to `sample` for every operation with a verify check (explicit suite values win) |
| `--dangerous-cleanup-all` | run the backend's global cleanup after the suite (may touch other sandboxes; off by default) |
| `--no-vm-monitor` | accepted for symmetry (the host-monitor bracket is a P5 follow-up) |

**Exit codes**: `0` every trial valid; `1` the run completed but at least one trial is invalid (see report.txt `[flags]`); `2` configuration/preflight error.

---

## 6. Reading the results

All durations are in seconds; every duration column in the CSVs ends in `_s`. One run produces two summary tables (`summary.csv` slim, `stats.csv` full), the per-sandbox ledger (`sandboxes.csv`), the per-call truth (`ops.jsonl`) and a human report (`report.txt`).

### Common questions (start here)

- "**What is the p99**" -> `summary.csv`: `api_p99_s` / `usable_p99_s` / `alive_p99_s` (full set incl. min/p90/max in `stats.csv`).
- "**What happened to THIS sandbox**" -> `sandboxes.csv` (root or batch): `create_s`/`usable_s`/`alive_s`/`cold_warm`/`kill_status`.
- "**How long did the test phase take**" -> `total_s` (in both summary.csv and stats.csv). Preparation (`setup_s`) runs before it, cleanup (`teardown_s`) after it; per-call disposal is kept out of `api_*_s`.
- "**Cost per sandbox**" -> `s_per_sandbox` = `total_s / sandbox_count`.
- "**Drill into one call**" -> join `sandbox_id` into the batch's `ops.jsonl`; each row records its boot source (`template` or `image`).
- "**Cold vs warm**" -> `schedule: waves` marks wave 0 `cold` in `cold_warm`; `schedule: flat` leaves it blank (no wave semantics).

### Files

```
results/<run>/
  summary.csv         <- slim per-trial summary (identity + p50/p95/p99/avg + tps/counts/totals)
  stats.csv           <- same identity + FULL percentiles + total_s
  sandboxes.csv       <- every sandbox of the run (per-sandbox ledger)
  report.txt          <- human summary: per-trial percentile blocks + [flags]
  plan.json           <- the expanded plan (dry-run writes plan.json + report.txt only)
  <operation>/b<B>/[t<T>/]c<C>/r<R>/repeat-NN/   <- batch dir
    summary.json       <- FULL row (IPC truth; the parent projects summary.csv/stats.csv)
    sandboxes.csv      <- this batch's per-sandbox rows
    ops.jsonl          <- the single source of truth: one row per timed call
    driver.log         <- child stdout/stderr (process-isolated trials only)
```

### summary.csv / stats.csv columns

Identity (both tables): `operation`, `concurrency`, `requests`, `repeat`, `template`, `body_index`, `trial_id`.

- `summary.csv` performance: slim `p50/p95/p99/avg` per caliber — `api_*_s` (the operation's own API call), `usable_*_s` (creation → first probe success), `alive_*_s` (creation → kill), `dispose_*_s` (per-call recycle teardown).
- `stats.csv` performance: the FULL `min/p50/p90/p95/p99/avg/max` set for the same calibers, plus `total_s`.
- Both: `total_s` = TEST phase start-to-end (preparation and cleanup excluded), `s_per_sandbox` = `total_s / sandbox_count`, `tps` = succeeded / `total_s`; counts/validity/metadata: `attempted`, `succeeded`, `failed`, `setup_s`, `teardown_s`, `sandbox_count`, `probe_count`, `probe_s_sum`, `dispose_error_count`, `usable_native_count`/`usable_fallback_count`/`usable_native_fraction`, `scoped_cleanup`, `leak_risk`, `valid`, `invalid_reason`, `trial_dir`.

### sandboxes.csv columns (the per-sandbox ledger)

Every sandbox the run created gets one row — this table answers "which sandbox, how fast, did it die?":
`operation`, `concurrency`, `repeat`, `body_index`, `trial_id`, `sandbox_id`, `origin` (prepare/request/verify), `template`, `image`, `replica`, `wave`, `cold_warm`, then `create_s` (the API time of the operation that PRODUCED it — create, or restore/clone/resume), `usable_s`, `alive_s`, then `created_at`, `killed_at`, `probe_count`, `op_status`, `kill_status`. One sandbox id = one row: a failed kill is updated in place by the teardown retry; `kill_status=open` means teardown could not reap it, `abandoned` means kill workers were still running when teardown gave up.

### "Numbers look off" checklist

| Symptom | Likely cause | Where to look |
|---|---|---|
| trial invalid, `ok=-` | prepare failed / child died / probe budget expired | `invalid_reason`, batch `driver.log` |
| `usable_fallback_count` > 0 | readiness probe disabled or never succeeded | `readiness:` block |
| `kill_status=open` / `abandoned` | teardown could not reap (`abandoned` = kill workers still running) | `dispose_error_count`, `[flags]` |
| `api_p99_s` >> `api_p50_s` | cold wave or backend tail latency | `cold_warm`, per-sandbox rows |
| tps barely rises with concurrency | client saturation or too few requests | compare trials / `--estimate` |
| numbers differ from a plain run | verify on, recycle on, or too short cooldown | suite settings, report |

Timing calibers (never mixed): `api_sec` = the bare provider call (CSV
columns are `api_*_s`, seconds); `usable_sec` = the driver probe's first
success; `dispose_sec`/`verify_sec`/`setup_sec`/`teardown_sec` are all timed
separately (CSV columns `dispose_*_s`, `setup_s`, `teardown_s`; `verify_sec`
lives in ops.jsonl). Percentiles count OK calls only; failures count toward
the success rate, never the latency distribution.

---

## 7. Running against real providers

The driver runs the provider's `prepare_env()` before any SDK call (same as `bench-core`), so credentials and endpoints flow exactly as they do there:

- **aenv (any deployment)**: `E2B_API_URL` is the control plane, `E2B_SANDBOX_URL` the data plane (envd proxy) — **both must point at your server**. The `template` field takes the template **name** registered on the server (`GET /templates` -> `names`; the shipped `suite.yaml` carries one concrete deployment example — replace it with yours). A snapshot id is also accepted where a checkpoint reference is expected (restore), but the suite's `template:` should be the name. Real key: `~/.e2b/config.json` as `{"teamApiKey": "e2b_..."}` (or fill `E2B_API_KEY` in the block); the shipped placeholders are treated as unset and fall back to that file, so no real key ever lands in the repo.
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
- `rollback` is still declared by no backend (**clone** is declared by aenv/aenv-go via fork); `--no-vm-monitor` / xlsx export and the host-monitor bracket are reserved follow-ups.

## 10. Extending

- **New backend**: implement the contract + the capability Protocols it really supports, set the semantics class attrs (`supported_profile_fields`, `snapshot_kind`, …), support `probe_ready=False` on the create verbs, add it to `_PROVIDERS` — the matrix, preflight, and reports follow automatically.
- **New operation**: one row in `model.py`'s `OPERATIONS` table; capability derivation, validation, the matrix, and the executor all follow.

## See also

- Chinese version: [faststart-bench-usage-zh.md](faststart-bench-usage-zh.md)
- bench-core usage: [bench-core-usage.md](bench-core-usage.md); oversub sweep: [oversub-bench-usage.md](oversub-bench-usage.md)
