# faststart-bench Usage Guide

`faststart-bench` measures the **control-plane lifecycle operations** of sandbox backends: create, snapshot, restore, rollback, clone, pause, resume, and multi-image cold/warm boot. It answers: *at a given concurrency, spec, and image, what are the latency and throughput of this backend's start/stop APIs?*

It is the third workload shape in this repo — the measurement unit is one lifecycle API call, and the load is a request queue with a concurrency gradient (not a fixed fleet running task streams like `bench-core`, and not an oversub replay sweep).

- Kernel spine untouched: `bench_core.bench`, the workflow registry, and `oversub-bench` have zero faststart code.
- Backend differences are expressed only through provider capability Protocols and semantics metadata — there are no vendor `if`s in the driver.
- `--provider fake` runs all 8 operations with no SDK (Tier 0).

## Install / entry point

```bash
pip install -e .                       # registers the faststart-bench script
faststart-bench --help
python -m bench_core.faststart.cli ... # equivalent entry
```

No venv is needed on the dev server (`bench_core` resolves via pytest's `pythonpath`/install).

## Quickstart (fake, Tier 0)

```bash
# 1. Look at the plan without touching any provider:
faststart-bench --suite config/faststart/smoke.yaml --provider fake --dry-run

# 2. Run the whole 8-operation smoke on the fake provider (no SDK, seconds):
faststart-bench --suite config/faststart/smoke.yaml --provider fake \
  --output-root results/faststart/smoke-001
```

The smoke run exercises every operation, every artifact, and the per-sandbox lifetime ledger. `report.txt` is the human summary; `trials.csv` is the matrix view.

## Concepts

| Term | Meaning |
|---|---|
| **operation** | One benchmarked control-plane operation (8 total). NOT a "scenario" (that word is the replay workflow's datasets). |
| **verb** | Atomic provider action behind an operation (`create`, `snapshot`, `pause`, ...), each backed by a capability Protocol. |
| **profile** | What to boot: `template` (E2B/AENV family) and/or `image` (OCI family), optional `resources`. |
| **workload** | One trial's load shape: concurrency, slots (source fleet), requests, rounds, hold, recycle. |
| **trial** | One measurable unit: operation x profile x concurrency x requests x repeat. |
| **SourcePool** | Ownership container for one trial's resources; reaps everything even on partial failure. |
| **isolation** | Whether a trial runs in-process or in a per-trial subprocess. |

### The operation table

| operation | source | verb | dispose (default) | usable | hold | verify check |
|---|---|---|---|---|---|---|
| `create` | none | create | kill | yes | — | — |
| `multi_image` | none | create | kill (`recycle` default **false**: products wait for teardown) | yes | — | — |
| `snapshot` | running | snapshot | delete_snapshot | no | — | restore+marker |
| `restore` | running+snapshot | restore | kill | yes | — | marker |
| `rollback` | running+snapshot | rollback | none | no | — | marker |
| `clone` | running | clone | kill | yes | — | marker |
| `pause` | running | pause | none | no | teardown | resume+marker |
| `resume` | paused | resume | none | yes | prepare | marker |

`pause`/`resume` consume their source (one call per source: `requests <= slots`, `rounds = 1`). `pause` dwells **paused** for `hold_sec` after the timed window; `resume` dwells **paused** for `hold_sec` before it. `recycle` defaults from the table and may be overridden only for create/multi_image/snapshot/restore/clone.

Required capabilities are **derived** from the table (source verbs + verb + dispose verbs), so the capability matrix cannot drift from it.

## Suite YAML

```yaml
base_config: config/common/faststart.yaml   # provider blocks live here
provider: sandboxsched
isolation: auto                             # auto | process | inprocess
max_live: null                              # fail fast when estimated live peak exceeds this

readiness:                                  # the DRIVER's probe (providers run probe_ready=False)
  interval_start_ms: 50
  backoff: 1.5
  interval_max_ms: 1000
  timeout_sec: 300
  probe_command: "true"

timeouts:      # request / trial / teardown / interrupt_grace / child_startup (seconds)
verification:  # default_mode: none|sample|all, samples: 3, strict: true

profiles:
  s1: {template: "1vcpu-1gib"}                       # E2B/AENV family
  s2: {template: "x", image: "registry/x:1cpu"}      # both -> provider decides, records it

operations:
  create:
    concurrency: [1, 10, 50]
    requests:    [20, 100]
    grid: product                            # or zip (pairs elementwise)
  snapshot:   {concurrency: [1, 50], repeats: 5}     # repeats = whole-trial repetition
  restore:    {concurrency: [10], requests: [100], restore_source: shared}
  pause:      {concurrency: [5], hold_sec: 10}
  multi_image:                                        # ONE body or a LIST of image-sets
    - image_list_file: images-200.txt                 # relative to this suite file
      replicas: 8
      concurrency: 160
    - image_pattern: "registry/img-{i:03d}:latest"
      image_count: 100
      replicas: 16
      concurrency: 160
```

Validation is table-driven and fail-fast: `hold_sec` only on pause/resume; `restore_source` only on restore; image knobs only on multi_image; `recycle` only on the recyclable rows; pause/resume force `rounds=1` and `requests<=slots`; `verify` only on operations that have a verify check; unknown keys are rejected.

`restore_source`:
- `shared` (default): `slots` snapshots, requests spread `index % slots` — one snapshot may be restored **concurrently**. Requires the provider's `concurrent_restore_same_snapshot=True` (preflight fails otherwise).
- `independent`: one source + snapshot per request (`slots = requests`); setup cost is O(requests) and large values warn.

## CLI

```
faststart-bench --suite SUITE [--provider NAME] [--operations a,b] [--profiles p,q]
                [--concurrency 1,10] [--repeats N] [--isolation auto|process|inprocess]
                [--output-root DIR] [--estimate] [--dry-run] [--max-live N] [--strict]
                [--verify-stateful] [--dangerous-cleanup-all] [--no-vm-monitor]
                [--log-level {debug,info,warning}]
```

> `config/faststart/smoke.yaml` is the **Tier-0 fake suite** (its profile names and image lists are fake). Real runs need a provider-specific suite: `suite-aenv.yaml` (the AENV backend on this host) or `suite-swe.yaml` (the full sweep shape).

- `--estimate` / `--dry-run` **never construct a provider**: capabilities come from class attributes (`issubclass` on the class), so a dry run needs no SDK and no credentials.
- `--verify-stateful` bumps the default `verify` of every operation that has a verify check to `sample` (explicit `verify:` in the suite wins).
- `--strict` fails on unsupported operations/profile fields; the default **skips** them and logs which.
- `--dangerous-cleanup-all` runs the provider's global `cleanup_existing()` after the suite — off by default because it can touch sandboxes this run did not create.
- `--no-vm-monitor` is accepted for symmetry with bench-core; the host-monitor bracket for faststart is a P5 follow-up and is not wired yet.

## Timing calibers

- `api_sec` — the provider call itself. faststart **always** calls create-verbs with `probe_ready=False`, so the measurement point is identical across backends (no provider-internal 5s poll quantization).
- `usable_sec` — first success of the **driver's** tight probe (`exec(probe_command)` starting at 50ms, x1.5 backoff, 1s cap). Only for operations marked `usable`. Probe budget expiry marks the request `timeout`; a disabled probe marks the caliber `fallback`.
- `probe_count` / `probe_sec` — the probe is real load at high concurrency and is recorded, never hidden.
- `dispose_sec` / `dispose_status` — synchronous product teardown on the recycle path; independent of `api_sec`.
- `verify_sec` / `verify_status` — correctness checks; never mixed into `api_sec`.
- `setup_sec` / `teardown_sec` / `phase_wall_sec` — prepare, reap, and the timed window; `throughput_ops_per_sec = succeeded / phase_wall_sec`.
- Percentiles are computed over OK calls only; failures count toward success rate, not the latency distribution.

### Per-sandbox execution time (lifetime ledger)

Every sandbox a trial creates is stamped at creation and closed at kill — by the verbs adapter, independent of trial success:

- `sandbox-lifetimes.jsonl` (per trial): one row per sandbox with `sandbox_id`, `origin` (`prepare` / `request` / `verify`), `created_at` / `killed_at` (ISO), **`alive_sec`** (creation → kill), and `kill_status` (`ok` / `error`).
- `summary.json` aggregates them as `sandbox_count` and `sandbox_alive_sec` percentiles.
- `ops.jsonl` rows carry `sandbox_id` so any per-call latency can be joined to that sandbox's lifetime.

The ledger is written even for invalid trials, so a partially torn-down run still accounts for every sandbox it created: a sandbox teardown could not kill (abandoned on the teardown timeout) is flushed with `kill_status: "open"` and `null` `alive_sec`/`killed_at` instead of silently disappearing.

## Artifacts layout

```
<output-root>/
  plan.json                  # the expanded trial list (what actually runs, post-skip-filter)
  capability-matrix.json     # operation -> supported + semantics (from class metadata)
  trials.csv                 # one row per trial (per repeat)
  suite-summary.csv          # median across repeats per (operation, profile, concurrency)
  sandboxes.csv              # one row per sandbox across the whole run (see below)
  sandbox-stats.csv          # one row per trial: create/usable/alive percentiles as columns
  multi_image.csv            # cold (wave 0) / warm (wave >= 1) detail
  report.txt                 # human summary + risk flags
  <operation>/<profile>/c<C>/r<R>/repeat-NN/
    trial.json               # the fully-resolved trial (process-isolated trials only)
    driver.log               # child stderr+stdout (process-isolated trials only)
    ops.jsonl                # one row per timed call -- the truth source
    summary.json             # trial aggregates (incl. scoped_cleanup / leak_risk)
    sandbox-lifetimes.jsonl  # per-sandbox execution window
```

### The per-sandbox tables

`trial.json`/`sandbox-lifetimes.jsonl`/`summary.json` are per-trial; two run-level tables make "what did each sandbox do" a plain CSV read, no jsonl joins:

- **`sandboxes.csv`** — one row per sandbox across all trials: `sandbox_id`, `origin` (request/prepare/verify), `image`/`replica`/`wave`/`cold_warm`, `created_at`/`killed_at`, **`alive_sec`** (creation → kill, the sandbox's total execution time), **`create_sec`** (the sandbox's creation API call — empty for prepare-sourced sandboxes, which are created untimed before the window), **`usable_sec`** (creation → first probe success), probe counts, and `kill_status` (`ok`/`error`/`open`). Filter by `operation`, `profile`, `concurrency`, `cold_warm`, `kill_status` — whatever the question is.
- **`sandbox-stats.csv`** — one row per trial with all three calibers flattened as columns, each with `min/p50/p90/p95/p99/avg/max`: `create_sec_*` (creation latency), `usable_sec_*` (creation → usable), `alive_sec_*` (total sandbox lifetime). This is the table to open when the question is "what is the p99 of creation time at concurrency 100".

Exit codes: `0` every trial valid, `1` the run completed but at least one trial is invalid (see `trials.csv` / `report.txt`), `2` configuration/preflight error.

## Capability matrix & provider support (v1, as shipped)

| provider | create/multi_image | snapshot/restore | rollback | clone | pause/resume | scoped cleanup | profiles |
|---|---|---|---|---|---|---|---|
| fake | yes | yes (memory) | yes | yes | yes | yes | template/image/resources |
| sandboxsched | yes | yes (disk, concurrent restore) | no* | no | yes | yes | template/image/resources |
| aenv | yes | no | no | no* | yes | no | template |
| cubesandbox | yes | no* | no* | no | yes | no | template |
| e2b | yes | no | no | no | no | no | template |
| docker | yes | no | no | no | no | no | image |

`no*` = deliberately not claimed: the SDK surface was either not verifiable on the dev host (cubesandbox extra, e2b SDK not installed) or absent (opensandbox 1.2.0 exposes `delete_snapshot` but the rollback semantic is a restore-into-new, not an in-place revert). A capability is declared only when its call names are confirmed — an unverified claim would produce wrong latency labels, not just errors. `cleanup_managed` for providers without a metadata-filtered list falls back to tracked kills only; the summary records the leak risk.

Semantics metadata (`snapshot_kind`, `restore_kind`, `clone_kind`, `pause_kind`) is reported next to latencies — backends with different semantics are listed side by side, never ranked against each other.

## Isolation & cleanup

- `auto` (default): fake/docker in-process; every remote backend in a per-trial subprocess. Trials run serially.
- The child runs `python -m bench_core.faststart.cli --run-trial trial.json` with `PYTHONPATH` pinned to the running checkout (a site-installed shadow cannot hijack it), supervised with terminate → grace → kill.
- A child that dies without writing `summary.json` leaves an invalid row and the parent reaps by tags: every sandbox is created with `{"managed_by": "faststart-bench", "run_id": ..., "trial_id": ...}`; providers with `cleanup_managed` (ScopedCleanupCapable) can reap exactly those.
- In-process isolation trusts the backend not to hang the suite (fake/docker only).

## Verification (opt-in)

`verify: none | sample | all` — default `none`. `sample` checks N results (default 3), `all` checks every result. The marker is written during prepare (untimed): `sh -c 'printf <token> > /tmp/faststart-marker'`; a check `cat`s it back inside the produced sandbox — a backend that "restores" without carrying filesystem state fails the check, which is the point. With `strict: true` (default) a failed check invalidates the trial; with `strict: false` it only reports.

Verification needs the product alive: for the operations whose check targets the product (snapshot / restore / clone), enabling `verify` **suppresses the per-request recycle** for that trial — products survive until the checks run and teardown reaps them afterwards. Verify runs are therefore never dispose-comparable to `verify: none` runs (the mode is recorded in every summary). `pause`'s check resumes the paused source; `resume`/`rollback` check the source itself, which verification does not disturb.

## Running against real providers

A suite's `base_config` (resolved relative to the suite file) carries the provider block; the driver calls the provider's `prepare_env()` before any SDK use, so credentials and endpoints flow exactly as they do for `bench-core`:

- **aenv** (the AENV server on this host, `:8000`): the block's `E2B_API_URL` is the control plane and `E2B_SANDBOX_URL` the data plane (envd proxy) — both must point at the server. Credentials: put the real key in `~/.e2b/config.json` as `{"teamApiKey": "e2b_..."}` (or fill `E2B_API_KEY` in the block); the shipped `your_e2b_api_key_here` placeholders are treated as unset and fall back to that file, so no real key ever lands in the repo. The driver's readiness probe is `exec`-based, so the SDK must reach the envd proxy or every probe times out.
- **SDK versions are pinned** (`pyproject.toml`): `e2b==2.46.0` (2.47+ changed the `Sandbox.create` shape and gets 405s from AENV), `opensandbox==1.2.0`. The interpreter running `faststart-bench` needs the selected provider's SDK — if it is missing, the provider silently falls back to its import mock and faststart **fails fast** with `mock sandbox id ... install 'e2b==2.46.0'` instead of measuring garbage.
- **sandboxsched**: `domain: "<host>:<port>"` (default `localhost:8080` — set it to a reachable OpenSandbox server or every connection fails), `sandbox_group` is REQUIRED, auth via `OPEN_SANDBOX_API_KEY` in the shell or `api_key:` in the block; profiles must be real OpenSandbox image refs.
- **docker**: needs the image locally (`fetch-image` pipeline); profile field is `image`.
- Quick real-backend check: `faststart-bench --suite config/faststart/suite-aenv.yaml` — 4 trials (create ×2 scales, pause, resume) with small timeouts; read `sandboxes.csv` for the per-sandbox creation times.

## Adding a backend / an operation

- New backend: implement the contract + the capability Protocols your backend really supports, set the semantics class attrs (`supported_profile_fields`, `snapshot_kind`, ...), support `probe_ready=False` on create-verbs (return immediately after the API call), and add it to `_PROVIDERS` — the matrix and preflight pick it up automatically.
- New operation: one row in `OPERATIONS` (model.py); capability derivation, validation, the matrix and the executor follow.

## Known limitations

- Cold/warm is defined within one trial's waves; backend image caches warm across trials and are not controlled.
- The readiness probe is part of the load (`probe_command: "true"` proves the exec plane answers, not that your app is ready — configure a stronger probe for that).
- Subprocess isolation adds per-trial startup overhead (visible as the gap between the parent wall and `phase_wall_sec`); trials stay serial by design.
- One driver process: at very high concurrency the client can saturate before the backend; there is no sharding/calibration yet (a P5 candidate).
- No automatic retries: errors are classified and recorded; exclusion of transient errors belongs to analysis, not the driver.
- `--no-vm-monitor` / xlsx export / rollback+clone capability declarations are reserved follow-ups (P5 / live validation).
