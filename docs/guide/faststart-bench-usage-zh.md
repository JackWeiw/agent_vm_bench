# faststart-bench 使用指南

`faststart-bench` 测量沙箱后端的**控制面启停操作**：创建、快照、恢复、回滚、克隆、暂停、恢复运行、批量多镜像。它回答一个问题：*在给定并发、规格、镜像条件下，某后端启停 API 的时延（p50/p99）和吞吐是多少？*

与仓库里另外两类负载的关系：`bench-core` 是"固定舰队跑任务流"，`oversub-bench` 是 replay 轨迹的超分扫描，`faststart-bench` 是第三类——**每次测量一个启停 API 调用**，负载是"请求队列 + 并发梯度"。三者互不依赖，faststart 不改内核脊柱。

**心智模型**：一个 trial = operation × template × concurrency × requests × repeat（multi_image 为 镜像 × replicas）。一次 run 产出 `summary.csv`（精简：p50/p95/p99/avg）、`stats.csv`（完整分位 + `total_s`）、`sandboxes.csv`（每沙箱台账）、`ops.jsonl`（逐调用真相）和 `report.txt`（人读摘要）。

**目录**

1. 快速开始
2. 测试阶梯
3. 八个操作
4. suite YAML 结构
5. 命令行参数
6. 结果怎么看
7. 对接真实后端
8. 隔离与正确性校验
9. 已知限制
10. 扩展

---

## 1. 快速开始（3 条命令）

`faststart-bench` 已安装为命令；`PYTHONPATH=src python3 -m bench_core.faststart.cli` 是源码树回退写法。

```bash
# ① fake 冒烟 dry-run：无需任何后端/凭证，直接看计划 + 能力矩阵
faststart-bench --suite config/faststart/smoke.yaml --provider fake \
  --dry-run --output-root results/fs-smoke-plan

# ② 跑 fake 冒烟：8 个操作全跑，秒级（Tier 0）
faststart-bench --suite config/faststart/smoke.yaml --provider fake --output-root results/fs-smoke

# ③ 真实后端：suite 默认 provider 是 fake（开箱即跑）。把 provider 改成 aenv
#    （或 --provider aenv，boot 会从该块重新派生）；其 aenv 块带一份真实部署示例，
#    换成你的 template/host。8 个操作全跑，约 1 分钟
faststart-bench --suite config/faststart/suite.yaml --provider aenv --output-root results/fs-aenv
```

跑完 `results/fs-aenv/` 里就是实测数据（2026-12-01 真机样例；下面只是核心列节选，完整列字典见第 6 节）：

```
sandboxes.csv（10 个真实沙箱，节选 3 行）
sandbox_id          operation  create_s  usable_s  alive_s  kill_status
01a231c2-a691-…     create     0.229       0.241       0.1        ok
01a231c2-a78f-…     create     0.016       0.027       0.1        ok

summary.csv（每 trial 一行；精简版：每个口径的 p50/p95/p99/avg；完整 min/p90/max 在 stats.csv）
operation  concurrency  api_p50_s   api_p95_s   api_p99_s   usable_p50_s  alive_p50_s  total_s  s_per_sandbox
create     1            0.017     0.229     0.229     0.028       0.1        0.8        0.2
pause      1            0.068     0.068     0.068     —           5.1        5.1        5.1   ← hold_sec=5 可见
resume     1            0.211     0.211     0.211     0.226       5.4        0.3        0.3

report.txt（每个 trial 附分位行：api=操作本身的耗时、usable=创建到可用、alive=沙箱总存活）
create  c=1  ok=4/4 tps=6.827 valid=True
    api:    min=0.015 p50=0.017 p95=0.229 p99=0.229 max=0.229
    usable: min=0.026 p50=0.028 p95=0.241 p99=0.241 max=0.241
    alive:  min=0.1 p50=0.1 p95=0.1 p99=0.1 max=0.1
    dispose: min=0.02 p50=0.02 p95=0.03 p99=0.03 max=0.03
    trial: prep=0.0s test=0.8s teardown=0.1s per_sandbox=0.2s  （test = 计时窗口从开始到结束；准备与回收均不计入）
```

---

## 2. 测试阶梯：每层过了再往上

| 层 | 命令 | 验证什么 |
|---|---|---|
| **Tier 0：fake** | `--suite config/faststart/smoke.yaml --provider fake` | 工具链本身。无 SDK、秒级、8 个操作全跑 |
| **Tier 1：真实小流量** | `--suite config/faststart/suite.yaml` | 真后端链路通（凭证/端点/探测/回收），8 个操作全跑（不支持的后端自动跳过），约 1 分钟 |
| **Tier 2：放大** | 改 suite 里的 `concurrency`/`requests` 后重跑 | 退化曲线。先 `--estimate` 看规模，必要时 `--max-live N` 设峰值守卫 |

放大前建议先 `--estimate`：它打印 trial 数、live 峰值、总请求数，不碰后端。`--max-live 50` 表示估算峰值超过 50 个存活沙箱就直接拒绝（保护后端）。

---

## 3. 八个操作：每个是干嘛的、怎么配

| 操作 | 一句话 | 需要 provider 支持 |
|---|---|---|
| `create` | 反复创建同一模板/镜像，测创建 API 的时延和吞吐 | 基础能力 |
| `multi_image` | 一次拉起**大量不同镜像**：冷/热波次（`schedule: waves`）或按并发限流的一次性队列（`schedule: flat`），测镜像分发与缓存 | `image_list_file` / `image_pattern` |
| `snapshot` | 对运行中的沙箱打检查点 | CheckpointCapable |
| `restore` | 从检查点**新建**沙箱 | CheckpointCapable |
| `rollback` | 把运行中沙箱**原地**回退到检查点 | RollbackCapable |
| `clone` | fork 运行中沙箱成新沙箱 | CloneCapable |
| `pause` | 挂起沙箱（省内存），可保持 N 秒 | LifecycleCapable |
| `resume` | 恢复已挂起的沙箱 | LifecycleCapable |

provider 不支持的操作会被**自动跳过**（打 WARNING；`--strict` 则直接报错退出），不用手工排除。当前各后端实际支持（各 provider 的凭证/端点/模板配置统一见第 7 节，这里不重复）：

| provider | 可测的操作 |
|---|---|
| fake | 全部 8 个 |
| aenv（本机 :8000，已实测） | create、snapshot、restore、clone、pause、resume、multi_image |
| aenv-go（仅 gitcode 主线，**已实测**） | 同 aenv（经 Go worker） |
| sandboxsched | create、snapshot、restore、pause、resume、multi_image |
| docker | create、multi_image |
| e2b（云） | create |
| cubesandbox | create、pause、resume |

注意：`rollback` 目前**仍没有任何后端声明**；`clone` 已由 aenv/aenv-go 通过 fork 声明。能力只在 SDK 调用名核实后才声明（未核实的声明会给出错误的时延标签），所以 rollback 现阶段会被矩阵跳过；xlsx 导出与 vm-monitor 支架为预留后续。

### 配置示例（每个操作一段，可直接抄进 suite）

```yaml
operations:
  # 并发梯度 × 请求量（grid: product 是全组合，zip 是按位配对）
  create:
    concurrency: [1, 5, 20, 50]
    requests:    [20, 100]

  # 多镜像冷/热：算术很直白——总沙箱数 = 镜像数 × replicas；
  # 第 0 波每个镜像起 1 个（cold=首次拉取解压），第 1..R-1 波每波补一批
  # （warm=走缓存）。波与波串行，**同一时刻在飞的最多 concurrency 个**，
  # 所有沙箱都活到 teardown 一起回收（recycle 默认关）→ live 峰值 = 镜像数 × replicas。
  # schedule: flat 则不分冷热波：镜像数 × replicas 个请求全部走同一个
  # concurrency 受限队列（"按并发数拉起"的形态）。
  multi_image:
    - image_list_file: images.txt         # 一行一个镜像；或用 image_pattern+image_count
      replicas: [8, 16]                   # replicas 也可以是列表
      concurrency: [80, 160]
      grid: product                       # product（全叉积）或 zip（按位配对）；
                                          #   这里 grid 把 concurrency 与 replicas 配对
      schedule: flat                      # flat | waves（默认 waves）
  # 例：2 镜像 × 2 副本、concurrency 2 → 共 4 个沙箱；
  #   波 0 同时起 2 个（img-a/img-b 各 1，cold），波 0 全部完成后
  #   波 1 再起 2 个（warm），任意时刻在飞 ≤ 2。

  # 检查点：repeats 是"整个 trial 重复 5 次"（结果取中位数）
  snapshot:
    concurrency: [1, 50, 100]
    repeats: 5
  restore:
    concurrency: [1, 10]
    requests: [100]
    restore_source: shared

  # 暂停/恢复：hold_sec 是"保持挂起 N 秒"（pause 在计时后保持，
  # resume 在计时前保持）——沙箱总存活时间里能直接看到这段
  pause:
    concurrency: [1, 5, 10]
    hold_sec: 10
  resume:
    concurrency: [1, 5, 10]
    hold_sec: 10
```

`grid` 决定同时给 `concurrency` 和 `requests` 列表时怎么配对（默认 `product`）：`product` 是全叉积——`concurrency: [1, 10]` × `requests: [5, 50]` 跑 4 个 trial (1,5) (1,50) (10,5) (10,50)；`zip` 是按位配对——跑 2 个 trial (1,5) (10,50)，两个列表应等长。multi_image 的 `grid` 是拿 `concurrency` 与 `replicas`（同样支持列表）配对（requests = 镜像数 × replicas）；multi_image 还有调度形态：`schedule: flat`（一个并发受限队列，示例用的就是它）或 `schedule: waves`（wave 0 冷、后续波热）。

内置套件只有两个，都是**自包含**的（**所有 provider 的连接块都写在 suite 里**，切换后端只改 `provider:` 一行）：`config/faststart/smoke.yaml`（**fake 专用** Tier-0，名字都是假的）、`config/faststart/suite.yaml`（**默认 fake，开箱即跑**；aenv/aenv-go/sandboxsched/docker/e2b 块里是一份真实部署示例，接真实后端把 `provider:` 改成 aenv 即可；8 个操作全部启用，multi_image 读 `config/faststart/images.txt`）。`results/` 是本地产物目录，不要提交。

---

## 4. suite YAML 结构

按"先能跑，再高级"阅读：先是最小可跑 suite，`readiness`/`timeouts`/`verification` 放在 operations 之后。

```yaml
# ---- 1) 最小可跑：provider 块 + provider + operations ----
aenv:
  template: "your-template-name"   # 模板名字（GET /templates 的 names，见第 7 节）
  env:
    E2B_API_URL: "http://<aenv-host>:8000"      # 控制面
    E2B_SANDBOX_URL: "http://<envd-host>:8000"  # 数据面（envd 代理）

provider: aenv                             # 用哪个后端
isolation: auto                            # auto | process | inprocess
cooldown_sec: 5                            # 每个 trial 回收后、下一个开始前的 calm-down（秒）
warmup:                                    # 每个 trial 计时前，先预热“本 trial 要测的操作”
  enabled: true                            # 代码默认关；随货 suite 默认开
  requests: 1                              # 预热请求数（数字，或 auto = 跟随该 trial 的 requests）
  concurrency: 1                           # 预热并发（数字，或 auto = 跟随该 trial 的 concurrency）
max_live: null                             # 估算存活峰值超限就 fail-fast
base_config: null                          # 可选：外部 YAML 里放 provider 连接块；本文件同名块优先
templates: null                            # 可选：模板轴，如 ["t1", "t2"]

operations:
  create:
    concurrency: [1, 10]
    requests: [20]
  multi_image:
    - image_list_file: images.txt
      replicas: [1, 2]
      concurrency: [2]
      schedule: flat                       # flat | waves（默认 waves）
```

```yaml
# ---- 2) 高级旋钮（都有默认值，可省略；按你的习惯放在 operations 之后）----
readiness:                                 # 驱动自己的就绪探测（provider 一律不做内部等待）
  enabled: true                            # false = 不做探测（usable_sec 记 fallback）
  interval_start_ms: 50                    # 首次探测间隔
  backoff: 1.5                             # 退避系数
  interval_max_ms: 1000                    # 间隔上限
  timeout_sec: 300                         # 探测预算（超时该请求记 timeout）
  probe_command: "true"                    # 探测命令：exit 0 即视为可用

timeouts:                                  # request/trial/teardown/interrupt_grace/child_startup（秒）
verification:                              # default_mode: none|sample|all, samples: 3, strict: true
```

校验规则是操作表驱动的、写错就报错：`hold_sec` 只允许 pause/resume；镜像相关键只允许 multi_image；`recycle` 只允许可回收操作；pause/resume 强制 `iterations=1` 且 `requests<=slots`（一个源只服务一次）；`verify` 只允许有校验类型的操作。

`warmup` 是“同操作预热”：每个 trial 计时前，驱动在同一个子进程、同一个 client 上，把本 trial 要测的操作（create→create、snapshot→snapshot、pause→pause…）先执行 1 次或 `requests` 次；预热使用一次性源/产物（create/clone/restore 产物立即回收，snapshot/pause/resume 用专用源），只负责把连接和后端路径暖起来，**不计入任何测量统计**：ops.jsonl 里的预热行带 `warmup` 标记，sandboxes.csv 的 origin 为 `warmup`/`warmup_source`，stats.csv / report.txt 的 `warmup_*` 字段标注 excluded。预热失败 → 该 trial 直接 invalid，不发任何测量请求（与参考 lifecycle harness 一致）。成本：每 trial 多一次同操作调用；`auto/auto` 约等于翻倍。和只测控制面的工具对比时：预热开、`readiness.enabled: false`、`requests == concurrency`；`--warmup N` / `--no-warmup` 可覆盖 suite。

### 多规格：模板轴（templates）

顶层 `templates:` 列表会让所有非 multi_image 操作按模板轴做笛卡尔积；每个 trial 固定一个模板，`plan.json` / `summary.csv` / `stats.csv` / `sandboxes.csv` 都有 `template` 列：

```yaml
templates: ["1vcpu-1gib", "2vcpu-2gib", "2vcpu-4gib"]
operations:
  create:
    concurrency: [1, 10]
    requests: [20]
```

即 3 个模板 × 2 个并发点 = 6 个 trial。`--dry-run` 的计划表会打印 `template` 和 `body` 列，运行前就能核对展开；provider 块自己的 `template:` 仍是没有模板轴时的默认值。

操作体可用键：`concurrency`、`requests`、`iterations`（每请求重复次数；不给 `requests` 时请求数 = slots × iterations）、`repeats`（整 trial 重复次数）、`slots`（源沙箱数，默认 = concurrency）、`hold_sec`、`recycle`、`grid`（`product` 默认 / `zip`）、`restore_source`、`verify`（`none|sample|all`，覆盖全局模式）、`image_list_file` / `image_pattern` / `image_count` / `replicas`（仅 multi_image）。

---

## 5. 命令行参数

```
faststart-bench --suite SUITE [--provider NAME] [--operations a,b]
                [--concurrency 1,10] [--repeats N] [--isolation auto|process|inprocess]
                [--output-root DIR] [--estimate] [--dry-run] [--max-live N] [--strict]
                [--warmup N] [--no-warmup]
                [--verify-stateful] [--dangerous-cleanup-all] [--no-vm-monitor]
                [--log-level {debug,info,warning}]
```

| 参数 | 作用 |
|---|---|
| `--provider NAME` | 覆盖 suite 里的 `provider:` |
| `--isolation auto\|process\|inprocess` | 覆盖 suite 里的 `isolation:` |
| `--output-root DIR` | run 产物目录（默认 `results/faststart/run-<时间戳>`） |
| `--log-level {debug,info,warning}` | 驱动与子进程日志级别 |
| `--operations / --concurrency` | 两个正交过滤器，只跑交集 |
| `--repeats N` | 整 trial 重复 N 次（覆盖 suite 里的 repeats） |
| `--estimate` | 打印规模/live 峰值/总请求数后退出，不碰后端 |
| `--dry-run` | 校验 + 展开计划，打印计划表并写 plan.json + report.txt 后退出，不碰后端 |
| `--max-live N` | 估算存活峰值 > N 直接拒绝（保护后端） |
| `--cooldown-sec S` | 每个 trial 回收后、下一个开始前的 calm-down 秒数（覆盖 suite 的 `cooldown_sec`） |
| `--warmup N` | 覆盖本次 run 的 `warmup.requests`（0=关闭；保留 suite 的预热并发） |
| `--no-warmup` | 本次 run 关闭 suite 的逐 trial 预热 |
| `--strict` | 不支持的操作直接失败；默认是跳过并 WARNING。provider 不支持的启动字段（template/image/resources）一律直接失败——benchmark 不能悄悄测成别的 shape |
| `--verify-stateful` | 把有校验类型的操作默认提到 sample（suite 显式写的优先） |
| `--dangerous-cleanup-all` | suite 结束后全局清理后端（可能波及别的沙箱，默认关） |
| `--no-vm-monitor` | 保留参数（宿主监控是 P5 后续，尚未接线） |

**退出码**：`0` 全部 trial 有效；`1` 跑完但有 trial 无效（看 report.txt 的 [flags]）；`2` 配置/预检错误。

---

## 6. 结果怎么看

所有时长单位都是秒，CSV 的时长列统一 `_s` 后缀。一次 run 产出两张汇总表（`summary.csv` 精简、`stats.csv` 完整）、每沙箱台账（`sandboxes.csv`）、逐调用真相（`ops.jsonl`）和人读报告（`report.txt`）。

### 常见问题（先看这里）

- "**p99 是多少**" → `summary.csv` 的 `api_p99_s` / `usable_p99_s` / `alive_p99_s`（完整 min/p90/max 在 `stats.csv`）。
- "**某个沙箱发生了什么**" → `sandboxes.csv`：`create_s`/`usable_s`/`alive_s`/`cold_warm`/`kill_status`。
- "**测试阶段花了多久**" → `total_s`（summary.csv 与 stats.csv 都有）。准备阶段（`setup_s`）在它之前、回收（`teardown_s`）在它之后；逐调用回收不计入 `api_*_s`。
- "**单沙箱均摊**" → `s_per_sandbox` = `total_s / sandbox_count`。
- "**单次调用明细**" → 批次的 `ops.jsonl`（按 `sandbox_id` join；每行记录启动来源 template/image）。
- "**冷/热对比**" → `schedule: waves` 下 wave 0 记 `cold`；`schedule: flat` 下 `cold_warm` 留空（无波次语义）。

### 文件

```
results/<run>/                          ← run 根
  summary.csv         ← 精简汇总：identity + p50/p95/p99/avg + tps/计数/窗口
  stats.csv           ← 同样 identity + 完整分位 + total_s
  sandboxes.csv       ← 每沙箱台账（本 run 全部沙箱）
  report.txt          ← 人读摘要：每 trial 分位行 + [flags]
  plan.json           ← 展开后的 trial 列表（dry-run 只写 plan.json + report.txt）
  <operation>/b<B>/[t<T>/]c<C>/r<R>/repeat-NN/   ← 批次目录
    summary.json       ← 本批 FULL 行（IPC 真相；父进程据此投影两张汇总表）
    sandboxes.csv      ← 本批每沙箱行
    ops.jsonl          ← 每次调用一行（唯一真相源）
    driver.log         ← 子进程 stdout/stderr（仅 process 隔离）
```

### summary.csv / stats.csv 列字典（所有时长单位：秒）

- 两张表的 identity：`operation`、`concurrency`、`requests`、`repeat`、`template`、`body_index`、`trial_id`。
- `summary.csv` 性能列（精简，每口径 `p50/p95/p99/avg`）：`api_*_s`=操作本身的 API 调用；`usable_*_s`=创建→探测首次成功；`alive_*_s`=创建→销毁；`dispose_*_s`=逐请求回收耗时。
- `stats.csv` 性能列：同样的口径 + 完整 `min/p50/p90/p95/p99/avg/max`，另带 `total_s`。
- 两张表共有：`total_s`=测试阶段从开始到结束（准备/回收不计入）；`s_per_sandbox`=`total_s / sandbox_count`；`tps`=成功数 / `total_s`；计数/有效性/元数据 `attempted`、`succeeded`、`failed`、`setup_s`、`teardown_s`、`sandbox_count`、`probe_count`、`probe_s_sum`、`dispose_error_count`、`usable_native_count`/`usable_fallback_count`/`usable_native_fraction`、`scoped_cleanup`、`leak_risk`、`valid`、`invalid_reason`、`trial_dir`。

### sandboxes.csv 列字典（每沙箱台账）

这张表回答"哪个沙箱、多快、死没死"：本 run 创建的每个沙箱一行——`operation`、`concurrency`、`repeat`、`body_index`、`trial_id`、`sandbox_id`、`origin`（prepare/request/verify）、`template`、`image`、`replica`、`wave`、`cold_warm`；性能列 `create_s`（产生该沙箱的操作的 API 时间——create，或 restore/clone/resume）、`usable_s`、`alive_s`；最后 `created_at`、`killed_at`、`probe_count`、`op_status`、`kill_status`。一个 sandbox_id 只有一行：kill 失败后 teardown 重试会更新同一行；`kill_status=open` 表示 teardown 没回收掉，`abandoned` 表示放弃时后台 kill 仍在跑。

### "数字看起来不对"排查表

| 现象 | 可能原因 | 看哪里 |
|---|---|---|
| trial 无效、`ok=-` | 准备失败 / 子进程退出 / 探测超时 | `invalid_reason`、批次 `driver.log` |
| `usable_fallback_count` > 0 | 就绪探测关闭或从未成功 | `readiness:` 配置 |
| `kill_status=open` / `abandoned` | teardown 没回收掉（`abandoned`=后台 kill 仍在跑） | `dispose_error_count`、`[flags]` |
| `api_p99_s` 远大于 `api_p50_s` | 冷波或后端长尾 | `cold_warm`、逐沙箱行 |
| 并发涨了 tps 不涨 | 客户端打满或请求太少 | 对比 trial / `--estimate` |
| 与普通 run 数字差异大 | 开了 verify、recycle、cooldown 太短 | suite 配置、report |

计时口径（互不掺水）：`api_sec`=provider 调用本身（CSV 列名 `api_*_s`，秒）；
`usable_sec`=驱动探测首次成功；`dispose_sec`/`verify_sec`/`setup_sec`/
`teardown_sec` 全部独立计时（CSV 列 `dispose_*_s`、`setup_s`、`teardown_s`；
`verify_sec` 只在 ops.jsonl）。百分位只统计成功调用；失败计入
成功率但不进时延分布。

---

## 7. 对接真实后端：各 provider 的配置块（复制即用）

驱动在任何 SDK 调用前会执行 provider 的 `prepare_env()`（与 `bench-core` 相同），所以凭证与端点的配置方式和 bench-core 一致。**provider 连接块直接写进你的 suite YAML**（和 `operations:` 平级）。每个沙箱创建时都带元数据 `{"managed_by": "faststart-bench", "run_id": …, "trial_id": …}`，实现 `cleanup_managed` 的后端可用它精确回收本 run 的资源。

### aenv（任意 AENV 部署）

```yaml
aenv:
  template: "your-template-name"
                                            # 必填：服务端注册的模板名字（GET /templates 的 names；
                                            #   内置 suite.yaml 里是一份真实部署示例，换成你自己的）
  create_timeout: 86400                     # 可选：服务端沙箱 TTL（秒）
  sandbox_ids_file: "sandboxs_fs_aenv.txt"  # 可选：detect 模式落盘文件
  env:
    E2B_API_URL: "http://<aenv-host>:8000"      # 必填：控制面（创建/暂停/恢复）
    E2B_SANDBOX_URL: "http://<envd-host>:8000"  # 必填：数据面（exec 探测走这里，必须可达）
    E2B_API_KEY: "your_e2b_api_key_here"      # 占位符=未设置 → 回退 ~/.e2b/config.json（teamApiKey）
    E2B_ACCESS_TOKEN: "your_e2b_access_token_here"
    E2B_DOMAIN: "e2b.app"
```

要填的只有三处：两个 URL 指向你的 AENV 服务 + 把真实 key 放 `~/.e2b/config.json`（yaml 占位符不用动）。

### aenv-go（仅 gitcode 主线，已实测——同一服务走 Go worker 客户端）

```yaml
provider: aenv-go
aenv_go:
  # 空块即可：连接设置按 key 从 aenv 块继承（上面那段照抄）
```

前提：先编译 Go worker（`bash go-client/build.sh`，需 go ≥1.22；本机已装 `/usr/local/go`）。缺二进制会直接报 FileNotFoundError（不回退 e2b SDK）。

### sandboxsched（OpenSandbox 服务，gitcode 树）

```yaml
sandboxsched:
  template: "python:3.11"            # 必填：E2B runtime 用模板名；containerd runtime 用镜像引用
  sandbox_ttl: 86400                 # 可选：服务端沙箱 TTL（秒）——GitHub 侧此键名为 create_timeout
  sandbox_group: "sg-faststart"      # 必填：extensions.sandboxGroup，缺了服务端 400
  domain: "192.168.x.x:8080"         # 必填：OpenSandbox 服务器地址（默认 localhost:8080）
  protocol: "http"                   # 可选：http|https
  api_key: "your_key_here"           # 可选：服务端开鉴权才需要（或 shell 设 OPEN_SANDBOX_API_KEY）
  resource:                          # 可选：沙箱资源规格
    cpu: "1"
    memory: "2Gi"
  ready_timeout: 300                 # 可选：端点发布等待（大舰队调大）
  use_server_proxy: false            # 可选：端点不可直连时走服务端代理
  envd_port: 49983                   # 可选：沙箱内 envd 端口
```

### docker（本地 daemon，已实测 create 路径）

```yaml
docker:
  image: "ubuntu-openclaw-coding-python:24.04-arm64"  # 必填：镜像需已在本地（fetch-image 流水线）
  container_prefix: "oc-faststart"   # 可选：容器名前缀（也是清理范围）
  cpu_limit: 2.0                     # 可选：CPU 配额
  memory_limit: "2g"                 # 可选：内存上限
  create_timeout: 300                # 可选：创建超时
```

### e2b（云服务）

```yaml
e2b:
  template: "openclaw-coding-python-v1"  # 必填：云端模板名
  create_timeout: 86400
  env:
    E2B_ACCESS_TOKEN: "your_e2b_access_token_here"  # 必填：真实 token（或 ~/.e2b/config.json）
    E2B_API_KEY: "your_e2b_api_key_here"
    E2B_DOMAIN: "e2b.app"
```

### cubesandbox（CubeSandbox 服务，SDK 0.7.0）

```yaml
cubesandbox:
  template: "your-template-id"      # 必填：模板 ID（或 env.CUBE_TEMPLATE_ID）
  timeout: 86400                    # 可选：沙箱空闲 TTL（秒）
  request_timeout: 30               # 可选：控制面 HTTP 超时（秒）
  env:
    CUBE_API_URL: "http://127.0.0.1:3000"
    CUBE_API_KEY: "your_key_here"
    CUBE_SANDBOX_DOMAIN: "cube.app"
```

安装：`pip install '.[cubesandbox]'`。

### 版本与凭证铁律

- **SDK 版本钉死**：`e2b==2.46.0`（2.47+ 改了 create 形状、对 AENV 会 405）、`opensandbox==1.2.0`。运行解释器必须装有所选 provider 的 SDK——缺了会快速报错 `mock sandbox id ... install 'e2b==2.46.0'`，不会测出垃圾数据。
- **真实凭证不进仓库**：yaml 里保持占位符（会被视为未设置），真实值放 `~/.e2b/config.json`（aenv/e2b）或 shell 环境变量（sandboxsched）。

## 8. 隔离与正确性校验

- **隔离**：`auto` 时 fake/docker 在进程内跑；其余后端**每个 trial 一个子进程**（`--run-trial`），父进程按 terminate→grace→kill 监管，卡死的子进程由父进程按标签回收，不污染下一个 trial。
- **校验（默认关）**：`verify: sample` 抽查 N 条、`all` 全查。prepare 阶段往源沙箱写 marker 文件，校验时在产物沙箱里 `cat` 回读——"恢复"却不带文件系统状态的后端会挂校验，这正是目的。`strict: true` 时校验失败判 trial 无效。校验是额外负载：开 verify 的 run 与 verify: none 的 run **不可对比**（summary 里记录了 mode）。

## 9. 已知限制

- 冷/热只在单 trial 的波次内定义；后端镜像缓存跨 trial 预热不可控。
- 探测是真实负载（`probe_sec` 已记录）；默认 `true` 只证明 exec 面可用，业务就绪请换更强的 `probe_command`。
- 子进程隔离有每 trial 启动开销；trial 之间串行。
- 单驱动进程：极高并发可能先打满客户端，暂无分片（P5）。
- 不自动重试：错误只分类记录，剔除瞬时错误是分析层的事。
- `rollback` 仍无后端声明（**clone** 已由 aenv/aenv-go 通过 fork 声明）；`--no-vm-monitor` / xlsx 导出 / 宿主监控支架为预留后续。

## 10. 扩展

- **新后端**：实现契约 + 真实支持的能力 Protocol，设置语义类属性（`supported_profile_fields`、`snapshot_kind`…），创建动词支持 `probe_ready=False`，加进 `_PROVIDERS`——矩阵、预检、报告全部自动生效。
- **新操作**：`model.py` 的 `OPERATIONS` 表加一行即可，能力推导/校验/矩阵/执行器全部跟随。

## 相关文档

- 英文版：[faststart-bench-usage.md](faststart-bench-usage.md)
- bench-core 用法：[bench-core-usage-zh.md](bench-core-usage-zh.md)；超分扫描：[oversub-bench-usage-zh.md](oversub-bench-usage-zh.md)
