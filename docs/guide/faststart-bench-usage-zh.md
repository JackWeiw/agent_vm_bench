# faststart-bench 使用指南

`faststart-bench` 测量沙箱后端的**控制面启停操作**：创建、快照、恢复、回滚、克隆、暂停、恢复运行、批量多镜像。它回答一个问题：*在给定并发、规格、镜像条件下，某后端启停 API 的时延（p50/p99）和吞吐是多少？*

与仓库里另外两类负载的关系：`bench-core` 是"固定舰队跑任务流"，`oversub-bench` 是 replay 轨迹的超分扫描，`faststart-bench` 是第三类——**每次测量一个启停 API 调用**，负载是"请求队列 + 并发梯度"。三者互不依赖，faststart 不改内核脊柱。

---

## 1. 快速开始（3 条命令）

```bash
cd /tmp/faststart-bench-wt        # 分支所在工作树（或任意检出本分支的目录）

# ① 看计划：不构造 provider、不连后端、不建任何资源
PYTHONPATH=src python3 -m bench_core.faststart.cli \
  --suite config/faststart/suite-aenv.yaml --dry-run

# ② 跑真实后端（本机 AENV 服务，4 个 trial，约 15 秒）
PYTHONPATH=src python3 -m bench_core.faststart.cli \
  --suite config/faststart/suite-aenv.yaml --output-root results/fs-aenv

# ③ 看结果：每个沙箱的创建/可用/存活时间
column -s, -t < results/fs-aenv/sandboxes.csv | less -S
```

跑完 `results/fs-aenv/` 里就是实测数据（2026-12-01 真机样例）：

```
sandboxes.csv（10 个真实沙箱，节选 3 行）
sandbox_id          operation  create_sec  usable_sec  alive_sec  kill_status
01a231c2-a691-…     create     0.229       0.241       0.1        ok
01a231c2-a78f-…     create     0.016       0.027       0.1        ok

sandbox-stats.csv（每 trial 一行，min/p50/p90/p95/p99/avg/max 全在列）
operation  profile  concurrency  create_p50  create_p95  create_p99  usable_p50  alive_p50
create     s1       1            0.017       0.229       0.229       0.028       0.1
pause      s1       1            0.068       0.068       0.068       —           5.1   ← hold_sec=5 可见
resume     s1       1            0.211       0.211       0.211       0.226       5.4

report.txt（每个 trial 附完整分位行）
create  s1  c=1  ok=4/4 tps=6.827 valid=True
    create: min=0.015 p50=0.017 p95=0.229 p99=0.229 max=0.229
    usable: min=0.026 p50=0.028 p95=0.241 p99=0.241 max=0.241
    alive:  min=0.1 p50=0.1 p95=0.1 p99=0.1 max=0.1
```

---

## 2. 测试阶梯：每层过了再往上

| 层 | 命令 | 验证什么 |
|---|---|---|
| **Tier 0：fake** | `--suite config/faststart/smoke.yaml --provider fake` | 工具链本身。无 SDK、秒级、8 个操作全跑 |
| **Tier 1：真实小流量** | `--suite config/faststart/suite-aenv.yaml` | 真后端链路通（凭证/端点/探测/回收），4 个 trial |
| **Tier 2：放大** | 改 suite 里的 `concurrency`/`requests` 后重跑 | 退化曲线。先 `--estimate` 看规模，必要时 `--max-live N` 设峰值守卫 |

放大前建议先 `--estimate`：它打印 trial 数、live 峰值、总请求数，不碰后端。`--max-live 50` 表示估算峰值超过 50 个存活沙箱就直接拒绝（保护后端）。

---

## 3. 八个操作：每个是干嘛的、怎么配

| 操作 | 一句话 | 需要 provider 支持 |
|---|---|---|
| `create` | 反复创建同一模板/镜像，测创建 API 的时延和吞吐 | 基础能力 |
| `multi_image` | 一次拉起**大量不同镜像**，按冷/热波次，测镜像分发与缓存 | profile 支持 `image` |
| `snapshot` | 对运行中的沙箱打检查点 | CheckpointCapable |
| `restore` | 从检查点**新建**沙箱 | CheckpointCapable |
| `rollback` | 把运行中沙箱**原地**回退到检查点 | RollbackCapable |
| `clone` | fork 运行中沙箱成新沙箱 | CloneCapable |
| `pause` | 挂起沙箱（省内存），可保持 N 秒 | LifecycleCapable |
| `resume` | 恢复已挂起的沙箱 | LifecycleCapable |

provider 不支持的操作会被**自动跳过**（打 WARNING；`--strict` 则直接报错退出），不用手工排除。当前各后端实际支持：

| provider | 可测的操作 | 要准备什么 |
|---|---|---|
| fake | 全部 8 个 | 无（Tier 0） |
| aenv（本机 :8000，已实测） | create、pause、resume | key 在 `~/.e2b/config.json`；模板用本部署快照 ID |
| aenv-go（仅 gitcode 主线，**已实测**） | create、pause、resume（同 aenv） | 编译 Go worker：`bash go-client/build.sh`（需 go ≥1.22，本机已装 `/usr/local/go`） |
| sandboxsched | create、snapshot、restore、pause、resume、multi_image | OpenSandbox 服务器地址（`domain:`）、`sandbox_group`、真实镜像引用；SDK `opensandbox==1.2.0` |
| docker | create、multi_image | 本地有镜像（fetch-image 流水线）；SDK `docker` |
| e2b（云） | create | 真实 access token |
| cubesandbox | create、pause、resume | `pip install '.[cubesandbox]'` |

注意：`rollback` 和 `clone` 目前**没有任何后端声明**——能力只在 SDK 调用名核实后才声明（未核实的声明会给出错误的时延标签），所以这两个操作现阶段会被矩阵跳过。

### 配置示例（每个操作一段，可直接抄进 suite）

```yaml
profiles:
  s1: {template: "01a21250-…"}            # aenv：模板=部署的快照 ID
  s2: {image: "registry/x:1gib"}          # sandboxsched/docker：镜像引用

operations:
  # 并发梯度 × 请求量（grid: product 是全组合，zip 是按位配对）
  create:
    concurrency: [1, 5, 20, 50]
    requests:    [20, 100]

  # 多镜像冷/热：第 0 波每个镜像起 1 个（cold=首次拉取解压），
  # 后续波补副本（warm=走缓存）。波间串行，波内限并发。
  multi_image:
    - image_list_file: images.txt         # 一行一个镜像；或用 image_pattern+image_count
      replicas: 8                         # 每镜像共起 8 个
      concurrency: 160

  # 检查点：repeats 是"整个 trial 重复 5 次"（结果取中位数）
  snapshot: {concurrency: [1, 50, 100], repeats: 5}
  restore:  {concurrency: [1, 10], requests: [100], restore_source: shared}

  # 暂停/恢复：hold_sec 是"保持挂起 N 秒"（pause 在计时后保持，
  # resume 在计时前保持）——沙箱总存活时间里能直接看到这段
  pause:  {concurrency: [1, 5, 10], hold_sec: 10}
  resume: {concurrency: [1, 5, 10], hold_sec: 10}
```

内置套件只有两个，都是**自包含**的（provider 连接块直接写在 suite 里，不需要别的文件）：`config/faststart/smoke.yaml`（**fake 专用** Tier-0，名字都是假的）、`config/faststart/suite-aenv.yaml`（本机真实 AENV，开箱即跑）。

---

## 4. suite YAML 结构

```yaml
# provider 连接块直接写在 suite 里（推荐，一个文件自包含）：
aenv:
  template: "01a21250-…"                   # 本部署的模板（快照 ID，见第 7 节）
  env:
    E2B_API_URL: "http://localhost:8000"      # 控制面
    E2B_SANDBOX_URL: "http://127.0.0.1:8000"  # 数据面（envd 代理）

provider: aenv                             # 用哪个后端
isolation: auto                            # auto | process | inprocess
max_live: null                             # 估算存活峰值超限就 fail-fast

readiness:                                 # 驱动自己的就绪探测（provider 一律不做内部等待）
  interval_start_ms: 50                    # 首次探测间隔
  backoff: 1.5                             # 退避系数
  interval_max_ms: 1000                    # 间隔上限
  timeout_sec: 300                         # 探测预算（超时该请求记 timeout）
  probe_command: "true"                    # 探测命令：exit 0 即视为可用

timeouts:                                  # request/trial/teardown/interrupt_grace/child_startup（秒）
verification:                              # default_mode: none|sample|all, samples: 3, strict: true
```

校验规则是操作表驱动的、写错就报错：`hold_sec` 只允许 pause/resume；镜像相关键只允许 multi_image；`recycle` 只允许可回收操作；pause/resume 强制 `rounds=1` 且 `requests<=slots`（一个源只服务一次）；`verify` 只允许有校验类型的操作。

---

## 5. 命令行参数

```
faststart-bench --suite SUITE [--provider NAME] [--operations a,b] [--profiles p,q]
                [--concurrency 1,10] [--repeats N] [--isolation auto|process|inprocess]
                [--output-root DIR] [--estimate] [--dry-run] [--max-live N] [--strict]
                [--verify-stateful] [--dangerous-cleanup-all] [--no-vm-monitor]
                [--log-level {debug,info,warning}]
```

| 参数 | 作用 |
|---|---|
| `--operations / --profiles / --concurrency` | 三个正交过滤器，只跑交集 |
| `--repeats N` | 整 trial 重复 N 次（覆盖 suite 里的 repeats） |
| `--estimate` | 打印规模/live 峰值/总请求数后退出，不碰后端 |
| `--dry-run` | 校验 + 展开计划 + 写 plan.json 后退出，不碰后端 |
| `--max-live N` | 估算存活峰值 > N 直接拒绝（保护后端） |
| `--strict` | 不支持的操作/字段直接失败；默认是跳过并 WARNING |
| `--verify-stateful` | 把有校验类型的操作默认提到 sample（suite 显式写的优先） |
| `--dangerous-cleanup-all` | suite 结束后全局清理后端（可能波及别的沙箱，默认关） |
| `--no-vm-monitor` | 保留参数（宿主监控是 P5 后续，尚未接线） |

**退出码**：`0` 全部 trial 有效；`1` 跑完但有 trial 无效（看 report.txt 的 [flags]）；`2` 配置/预检错误。

---

## 6. 结果怎么看

```
results/<run>/
  sandboxes.csv       ← ①总表：每个沙箱一行（本次 run 全部）
  sandbox-stats.csv   ← ②统计表：每 trial 一行百分位
  suite-summary.csv   ← 跨 repeats 取中位数
  trials.csv          ← 每 trial 一行（含 valid 与失败原因）
  multi_image.csv     ← 多镜像冷/热明细
  report.txt          ← 人读摘要 + [flags] 风险标记
  plan.json / capability-matrix.json
  <operation>/<profile>/c<C>/r<R>/repeat-NN/
    ops.jsonl                    ← 唯一真相源：每次调用一行（含 sandbox_id）
    sandbox-lifetimes.jsonl      ← 每沙箱完整生命周期（含未回收的）
    summary.json                 ← 本 trial 聚合（process 隔离另有 trial.json/driver.log）
```

三张表怎么选：

- 想知道"**某个沙箱**发生了什么" → `sandboxes.csv`：`create_sec`（创建 API 耗时）、`usable_sec`（创建→首次探测成功）、`alive_sec`（创建→销毁的总存活）、`created_at/killed_at`、`image/wave/cold_warm`、`kill_status`（ok/error/open——open 表示 teardown 没能杀掉，需要人工关注）。
- 想知道"**p99 是多少**" → `sandbox-stats.csv`：`create_sec_*`、`usable_sec_*`、`alive_sec_*` 各 7 个分位列。
- 想**下钻单次调用** → 按上面的 `sandbox_id` 去 `ops.jsonl` / `sandbox-lifetimes.jsonl`。

计时口径（互不掺水）：`api_sec`=provider 调用本身；`usable_sec`=驱动探测首次成功；`dispose_sec`/`verify_sec`/`setup_sec`/`teardown_sec` 全部独立计时，绝不混入操作时延。百分位只统计成功调用；失败计入成功率但不进时延分布。

---

## 7. 对接真实后端

驱动在任何 SDK 调用前会执行 provider 的 `prepare_env()`（与 `bench-core` 相同），所以凭证与端点的配置方式和 bench-core 一致：

- **aenv（本机 :8000）**：`E2B_API_URL` 是控制面、`E2B_SANDBOX_URL` 是数据面（envd 代理），**两个都要指**。模板名：本实例未注册任何模板名，create 直接认快照 ID（`openclaw-coding-python-v1` 属于另一套部署）——想用名字需先在服务端构建模板。真实 key 放 `~/.e2b/config.json`（`{"teamApiKey": "e2b_..."}`）——yaml 里的占位符会被视为未设置并回退到该文件，真实凭证不进仓库。
- **SDK 版本钉死**：`e2b==2.46.0`（2.47+ 改了 create 形状、对 AENV 会 405）、`opensandbox==1.2.0`。运行解释器必须装有所选 provider 的 SDK——缺了会快速报错 `mock sandbox id ... install 'e2b==2.46.0'`，不会测出垃圾数据。
- **sandboxsched**：`domain: "<host>:<port>"` 必须指向可达的 OpenSandbox 服务器（默认 `localhost:8080`，本机没有）；`sandbox_group` 必填；鉴权用 shell 的 `OPEN_SANDBOX_API_KEY` 或块内 `api_key:`。
- 每个沙箱创建时都带元数据 `{"managed_by": "faststart-bench", "run_id": …, "trial_id": …}`；实现 `cleanup_managed` 的后端（sandboxsched）可用它精确回收本 run 的资源。

## 8. 隔离与正确性校验

- **隔离**：`auto` 时 fake/docker 在进程内跑；其余后端**每个 trial 一个子进程**（`--run-trial`），父进程按 terminate→grace→kill 监管，卡死的子进程由父进程按标签回收，不污染下一个 trial。
- **校验（默认关）**：`verify: sample` 抽查 N 条、`all` 全查。prepare 阶段往源沙箱写 marker 文件，校验时在产物沙箱里 `cat` 回读——"恢复"却不带文件系统状态的后端会挂校验，这正是目的。`strict: true` 时校验失败判 trial 无效。校验是额外负载：开 verify 的 run 与 verify: none 的 run **不可对比**（summary 里记录了 mode）。

## 9. 已知限制

- 冷/热只在单 trial 的波次内定义；后端镜像缓存跨 trial 预热不可控。
- 探测是真实负载（`probe_sec` 已记录）；默认 `true` 只证明 exec 面可用，业务就绪请换更强的 `probe_command`。
- 子进程隔离有每 trial 启动开销；trial 之间串行。
- 单驱动进程：极高并发可能先打满客户端，暂无分片（P5）。
- 不自动重试：错误只分类记录，剔除瞬时错误是分析层的事。
- `--no-vm-monitor` / xlsx 导出 / rollback+clone 能力声明为预留后续。

## 10. 扩展

- **新后端**：实现契约 + 真实支持的能力 Protocol，设置语义类属性（`supported_profile_fields`、`snapshot_kind`…），创建动词支持 `probe_ready=False`，加进 `_PROVIDERS`——矩阵、预检、报告全部自动生效。
- **新操作**：`model.py` 的 `OPERATIONS` 表加一行即可，能力推导/校验/矩阵/执行器全部跟随。

## 相关文档

- 英文版：[faststart-bench-usage.md](faststart-bench-usage.md)
- 设计文档：`docs/superpowers/` 下的 faststart 设计（本地工作文档，不入库）
- bench-core 用法：[bench-core-usage-zh.md](bench-core-usage-zh.md)；超分扫描：[oversub-bench-usage-zh.md](oversub-bench-usage-zh.md)
