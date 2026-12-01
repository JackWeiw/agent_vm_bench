# faststart-bench 使用指南

`faststart-bench` 测量沙箱后端的**控制面启停操作**：create / snapshot / restore / rollback / clone / pause / resume，以及多镜像冷/热启动。它回答的问题是：*在给定并发、规格、镜像条件下，某后端启停 API 的时延与吞吐是多少。*

这是本仓库的第三类负载——测量单元是单次生命周期 API 调用，负载是"请求队列 + 并发梯度"，不是 `bench-core` 的"固定舰队跑任务流"，也不是 oversub 的 replay 扫描。

- 内核脊柱零改动：`bench_core.bench`、workflow registry、`oversub-bench` 不含任何 faststart 代码。
- 后端差异只通过 provider 能力 Protocol 与语义元数据表达，驱动里没有 vendor `if`。
- `--provider fake` 在无 SDK 环境跑通全部 8 个操作（Tier 0）。

## 安装 / 入口

```bash
pip install -e .                       # 注册 faststart-bench 脚本
faststart-bench --help
python -m bench_core.faststart.cli ... # 等价入口
```

开发服务器上无需 venv（`bench_core` 由 pytest 的 `pythonpath`/安装直接解析）。

## 快速开始（fake，Tier 0）

```bash
# 1. 只看计划，不构造 provider、不创建任何资源：
faststart-bench --suite config/faststart/smoke.yaml --provider fake --dry-run

# 2. 在 fake 上跑全 8 操作冒烟（无 SDK，秒级）：
faststart-bench --suite config/faststart/smoke.yaml --provider fake \
  --output-root results/faststart/smoke-001
```

冒烟跑会经过每个操作、每类产物和沙箱生命周期台账。`report.txt` 是人读摘要，`trials.csv` 是矩阵视图。

## 概念

| 术语 | 含义 |
|---|---|
| **operation** | 被测的控制面操作（共 8 个）。不是 "scenario"（那个词属于 replay 的数据集）。 |
| **verb** | 操作背后的原子 provider 动作（`create` / `snapshot` / `pause`...），各自对应一个能力 Protocol。 |
| **profile** | 启动什么：`template`（E2B/AENV 系）和/或 `image`（OCI 系），可选 `resources`。 |
| **workload** | 一个 trial 的负载形状：并发、slots（源舰队）、请求数、rounds、hold、recycle。 |
| **trial** | 一个可测量单元：operation x profile x 并发 x 请求数 x repeat。 |
| **SourcePool** | 一次 trial 的资源归属容器；部分失败也能全部回收。 |
| **isolation** | trial 进程内运行还是每 trial 子进程运行。 |

### 操作表

| operation | source | verb | dispose（默认） | usable | hold | verify check |
|---|---|---|---|---|---|---|
| `create` | none | create | kill | 是 | — | — |
| `multi_image` | none | create | kill（`recycle` 默认**关**：产物留给 teardown） | 是 | — | — |
| `snapshot` | running | snapshot | delete_snapshot | 否 | — | restore+marker |
| `restore` | running+snapshot | restore | kill | 是 | — | marker |
| `rollback` | running+snapshot | rollback | none | 否 | — | marker |
| `clone` | running | clone | kill | 是 | — | marker |
| `pause` | running | pause | none | 否 | teardown | resume+marker |
| `resume` | paused | resume | none | 是 | prepare | marker |

`pause`/`resume` 消费源（一个源只服务一次：`requests <= slots`、`rounds = 1`）。`pause` 在计时窗口**之后**保持 paused `hold_sec`；`resume` 在计时窗口**之前**保持 paused `hold_sec`。`recycle` 默认读操作表，仅 create/multi_image/snapshot/restore/clone 允许覆盖。

所需能力由操作表**推导**（source 动词 + verb + dispose 动词），能力矩阵不会与操作表漂移。

## Suite YAML

```yaml
base_config: config/common/faststart.yaml   # provider block 在这里
provider: sandboxsched
isolation: auto                             # auto | process | inprocess
max_live: null                              # 估算 live 峰值超限时 fail-fast

readiness:                                  # DRIVER 的探测（provider 一律 probe_ready=False）
  interval_start_ms: 50
  backoff: 1.5
  interval_max_ms: 1000
  timeout_sec: 300
  probe_command: "true"

timeouts:      # request / trial / teardown / interrupt_grace / child_startup（秒）
verification:  # default_mode: none|sample|all, samples: 3, strict: true

profiles:
  s1: {template: "1vcpu-1gib"}                       # E2B/AENV 系
  s2: {template: "x", image: "registry/x:1cpu"}      # 两者都设 -> provider 决定并记录

operations:
  create:
    concurrency: [1, 10, 50]
    requests:    [20, 100]
    grid: product                            # 或 zip（按位配对）
  snapshot:   {concurrency: [1, 50], repeats: 5}     # repeats = 整 trial 重复
  restore:    {concurrency: [10], requests: [100], restore_source: shared}
  pause:      {concurrency: [5], hold_sec: 10}
  multi_image:                                        # 单 body 或 body 列表
    - image_list_file: images-200.txt                 # 相对本 suite 文件
      replicas: 8
      concurrency: 160
    - image_pattern: "registry/img-{i:03d}:latest"
      image_count: 100
      replicas: 16
      concurrency: 160
```

校验由操作表驱动、fail-fast：`hold_sec` 只允许 pause/resume；`restore_source` 只允许 restore；镜像项只允许 multi_image；`recycle` 只允许可回收行；pause/resume 强制 `rounds=1` 且 `requests<=slots`；`verify` 只允许有 verify check 的操作；未知键直接报错。

`restore_source`：
- `shared`（默认）：`slots` 个快照，请求按 `index % slots` 分配——同一快照可能被**并发**恢复。要求 provider `concurrent_restore_same_snapshot=True`（预检不过直接失败）。
- `independent`：每个请求一个独立源 + 快照（`slots = requests`）；setup 成本 O(requests)，过大会告警。

## CLI

```
faststart-bench --suite SUITE [--provider NAME] [--operations a,b] [--profiles p,q]
                [--concurrency 1,10] [--repeats N] [--isolation auto|process|inprocess]
                [--output-root DIR] [--estimate] [--dry-run] [--max-live N] [--strict]
                [--verify-stateful] [--dangerous-cleanup-all] [--no-vm-monitor]
                [--log-level {debug,info,warning}]
```

> `config/faststart/smoke.yaml` 是 **Tier-0 fake 套件**（里面的 profile 名和镜像清单都是假的）。真实测试要用对应 provider 的套件：`suite-aenv.yaml`（本机 AENV 后端）或 `suite-swe.yaml`（全量扫描形态）。

- `--estimate` / `--dry-run` **绝不构造 provider**：能力全部来自类属性（对类做 `issubclass`），所以 dry-run 不需要 SDK 也不需要凭据。
- `--verify-stateful` 把所有带 verify check 的操作的默认 `verify` 提升为 `sample`（suite 里显式写的 `verify:` 优先）。
- `--strict` 遇到不支持的操作/profile 字段直接失败；默认是**跳过**并记录。
- `--dangerous-cleanup-all` 在 suite 结束后调用 provider 的全局 `cleanup_existing()`——默认关闭，因为它可能波及本 run 之外的沙箱。
- `--no-vm-monitor` 为与 bench-core 对齐而保留；faststart 的宿主监控 bracket 是 P5 后续，尚未接线。

## 计时口径

- `api_sec` — provider 调用本身。faststart **一律**以 `probe_ready=False` 调用创建类动词，测量点跨后端一致（不被 provider 内部 5s 轮询量化）。
- `usable_sec` — **driver** 紧循环探测首次成功（50ms 起步、x1.5 退避、1s 封顶）。只对标记 `usable` 的操作测量。探测预算耗尽记 `timeout`；关闭探测记 `fallback`。
- `probe_count` / `probe_sec` — 高并发下探测是真实负载，如实记录，不假装免费。
- `dispose_sec` / `dispose_status` — recycle 路径上的同步产物销毁；独立于 `api_sec`。
- `verify_sec` / `verify_status` — 正确性校验；绝不混入 `api_sec`。
- `setup_sec` / `teardown_sec` / `phase_wall_sec` — 准备、回收、计时窗口；`throughput_ops_per_sec = succeeded / phase_wall_sec`。
- 百分位只统计成功调用；失败计入成功率，不计入时延分布。

### 每个沙箱的执行时间（生命周期台账）

trial 创建的每个沙箱在创建时打点、销毁时闭合——由 verbs 适配器负责，与 trial 是否成功无关：

- `sandbox-lifetimes.jsonl`（每 trial）：每个沙箱一行，含 `sandbox_id`、`origin`（`prepare` / `request` / `verify`）、`created_at` / `killed_at`（ISO 时间）、**`alive_sec`**（创建→销毁的执行时长）、`kill_status`（`ok` / `error`）。
- `summary.json` 聚合为 `sandbox_count` 与 `sandbox_alive_sec` 百分位。
- `ops.jsonl` 每行带 `sandbox_id`，任意单次调用时延都能与该沙箱的生命周期 join。

台账对无效 trial 也会落盘：部分回收的 run 也能对它创建过的每个沙箱对账——teardown 超时放弃的沙箱以 `kill_status: "open"`、`alive_sec`/`killed_at` 为 null 的形式补记，不会从产物里凭空消失。

## 产物目录

```
<output-root>/
  plan.json                  # 展开后的 trial 列表（跳过不支持操作之后的实际执行集）
  capability-matrix.json     # operation -> supported + 语义（来自类元数据）
  trials.csv                 # 每 trial（每 repeat）一行
  suite-summary.csv          # (operation, profile, concurrency) 维度对 repeats 取中位数
  sandboxes.csv              # 全 run 每个沙箱一行（见下）
  sandbox-stats.csv          # 每 trial 一行：create/usable/alive 百分位平铺成列
  multi_image.csv            # cold（wave 0）/ warm（wave >= 1）明细
  report.txt                 # 人读摘要 + 风险标记
  <operation>/<profile>/c<C>/r<R>/repeat-NN/
    trial.json               # 完全解析后的 trial（仅 process 隔离的 trial 有）
    driver.log               # 子进程 stdout+stderr（仅 process 隔离的 trial 有）
    ops.jsonl                # 每次计时调用一行——唯一真相源
    summary.json             # trial 聚合（含 scoped_cleanup / leak_risk）
    sandbox-lifetimes.jsonl  # 每沙箱执行窗口
```

### 每沙箱两张表

trial 级文件之外，run 级还有两张表，"每个沙箱干了什么"直接读 CSV，不用手工 join jsonl：

- **`sandboxes.csv`**——全 run 每个沙箱一行：`sandbox_id`、`origin`（request/prepare/verify）、`image`/`replica`/`wave`/`cold_warm`、`created_at`/`killed_at`、**`alive_sec`**（创建→销毁，沙箱总存活时间）、**`create_sec`**（该沙箱的创建 API 耗时——prepare 来源的沙箱在计时窗口前创建、不计时，此列为空）、**`usable_sec`**（创建→首次探测成功）、探测次数与 `kill_status`（`ok`/`error`/`open`）。按 `operation`、`profile`、`concurrency`、`cold_warm`、`kill_status` 随便筛。
- **`sandbox-stats.csv`**——每 trial 一行，三套口径全部平铺成列，各带 `min/p50/p90/p95/p99/avg/max`：`create_sec_*`（创建时延）、`usable_sec_*`（创建→可用）、`alive_sec_*`（沙箱总存活）。想问"并发 100 时创建时间的 p99 是多少"，打开这张表就有。

退出码：`0` 全部 trial 有效；`1` run 完成但有 trial 无效（见 `trials.csv` / `report.txt`）；`2` 配置/预检错误。

## 能力矩阵与各 provider 支持（v1 交付态）

| provider | create/multi_image | snapshot/restore | rollback | clone | pause/resume | scoped cleanup | profiles |
|---|---|---|---|---|---|---|---|
| fake | 是 | 是（memory） | 是 | 是 | 是 | 是 | template/image/resources |
| sandboxsched | 是 | 是（disk，可并发恢复） | 否* | 否 | 是 | 是 | template/image/resources |
| aenv | 是 | 否 | 否 | 否* | 是 | 否 | template |
| cubesandbox | 是 | 否* | 否* | 否 | 是 | 否 | template |
| e2b | 是 | 否 | 否 | 否 | 否 | 否 | template |
| docker | 是 | 否 | 否 | 否 | 否 | 否 | image |

`否*` = 有意不声明：SDK 表面在开发机上无法核实（cubesandbox extra、e2b SDK 未安装），或语义确不存在（opensandbox 1.2.0 的 delete 是"恢复成新沙箱"，不是原地回滚）。能力只在调用名核实后才声明——未核实的声明会给出错误的时延标签，而不只是报错。没有元数据过滤列表的 provider 不实现 `cleanup_managed`，只依赖 tracked kill；summary 记录泄漏风险。

语义元数据（`snapshot_kind` / `restore_kind` / `clone_kind` / `pause_kind`）与时延并列展示——语义不同的后端只并列，不直接排名。

## 隔离与清理

- `auto`（默认）：fake/docker 进程内；其余远程后端每 trial 一个子进程。trial 之间串行。
- 子进程跑 `python -m bench_core.faststart.cli --run-trial trial.json`，`PYTHONPATH` 钉在当前检出（站点安装的同名包无法劫持），父进程按 terminate → grace → kill 监管。
- 子进程没写出 `summary.json` 就死掉时，parent 落一行 invalid 并按标签回收：每个沙箱创建时都带 `{"managed_by": "faststart-bench", "run_id": ..., "trial_id": ...}`；实现 `cleanup_managed`（ScopedCleanupCapable）的 provider 能精确回收这些。
- 进程内隔离信任后端不会卡死 suite（仅 fake/docker）。

## 正确性校验（opt-in）

`verify: none | sample | all`——默认 `none`。`sample` 抽查 N 条（默认 3），`all` 全查。marker 在 prepare 阶段写入（不计时）：`sh -c 'printf <token> > /tmp/faststart-marker'`；校验在产物沙箱里 `cat` 回读——"恢复"却不带文件系统状态的后端会挂校验，这正是目的。`strict: true`（默认）时校验失败判 trial 无效；`strict: false` 只报告。

校验需要产物活着：对校验目标即产物的操作（snapshot / restore / clone），开启 `verify` 会在该 trial 内**抑制逐请求 recycle**——产物存活到校验结束，由 teardown 统一回收。因此 verify 的 run 与 `verify: none` 的 run 永远不可作 dispose 对比（mode 记在每份 summary 里）。`pause` 的校验会 resume 被暂停的源；`resume`/`rollback` 校验的是源本身，不受影响。

## 对接真实后端

套件的 `base_config`（相对 suite 文件解析）携带 provider 块；驱动在任何 SDK 调用前会执行 provider 的 `prepare_env()`，凭证与端点的流转和 `bench-core` 完全一致：

- **aenv**（本机 AENV 服务，`:8000`）：块里的 `E2B_API_URL` 是控制面、`E2B_SANDBOX_URL` 是数据面（envd 代理），两者都要指向服务。凭证：真实 key 放 `~/.e2b/config.json`（`{"teamApiKey": "e2b_..."}`）或直接填 `E2B_API_KEY`；出厂占位符会被视为未设置并回退到该文件，真实凭证不会进仓库。驱动探测走 `exec`，SDK 必须能连到 envd 代理，否则探测全部超时。
- **SDK 版本是钉死的**（`pyproject.toml`）：`e2b==2.46.0`（2.47+ 改了 `Sandbox.create` 形状、对 AENV 会 405）、`opensandbox==1.2.0`。运行 `faststart-bench` 的解释器必须装有所选 provider 的 SDK——缺了的话 provider 会静默回退到内置 mock，faststart 会**快速失败**并提示 `mock sandbox id ... install 'e2b==2.46.0'`，而不是测出垃圾数据。
- **sandboxsched**：`domain: "<host>:<port>"`（默认 `localhost:8080`——必须指向可达的 OpenSandbox 服务，否则连接全挂）、`sandbox_group` 必填、鉴权用 shell 的 `OPEN_SANDBOX_API_KEY` 或块内 `api_key:`；profiles 必须是真实的 OpenSandbox 镜像引用。
- **docker**：需要本地有所配镜像（fetch-image 流水线）；profile 字段是 `image`。
- 快速真机验证：`faststart-bench --suite config/faststart/suite-aenv.yaml` —— 4 个 trial（create 两档并发 + pause + resume），超时收得很小；每个沙箱的真实创建时间看 `sandboxes.csv`。

## 接入新后端 / 新操作

- 新后端：实现契约 + 后端真正支持的能力 Protocol，设置语义类属性（`supported_profile_fields`、`snapshot_kind`...），创建类动词支持 `probe_ready=False`（API 返回立即返回），加入 `_PROVIDERS`——矩阵与预检自动生效。
- 新操作：`OPERATIONS` 表加一行（model.py）；能力推导、校验、矩阵、执行器全部跟随。

## 已知限制

- 冷/热只在单 trial 的波次内有定义；后端镜像缓存跨 trial 预热，不可控。
- readiness 探测是负载的一部分（`probe_command: "true"` 只证明 exec 面可用，不代表业务就绪——有业务就绪要求请配置更强的探测命令）。
- 子进程隔离有每 trial 启动开销（体现为父进程墙钟与 `phase_wall_sec` 之差）；trial 串行是设计选择。
- 单驱动进程：极高并发下可能先打满客户端；尚无分片/校准（P5 候选）。
- 不自动重试：错误只分类记录；瞬时错误的剔除属于分析层，不属于驱动。
- `--no-vm-monitor` / xlsx 导出 / rollback+clone 能力声明是预留后续（P5 / 实机验证）。
