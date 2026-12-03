# Agent VM Bench — 主机无关的沙箱性能压测

[English](README.md)

虚拟化场景的性能测试框架。**`bench_core` 内核 + `env_provider` 抽象**是主机无关的核心：通过 `EnvironmentProvider` 抽象驱动 e2b / docker / 未来的 kata / agentenv，切换 `--provider` 即切后端，**同一份 `config/common/*.yaml` 压力曲线跑在任一后端上**。

- **`src/bench_core/`** — 内核：`run_benchmark` 脊柱、stats / round-robin / task runner、`KernelConfig`。主机无关，绝不静态导入后端 SDK。
- **`src/env_provider/`** — `EnvironmentProvider` 契约（ABC + `SandboxInstance`）+ e2b / docker / fake 实现（opt-in 子模块；契约本体不依赖任何 SDK）。
- **`config/common/`** — 后端无关的工作流配置（每个文件同时带 `e2b:` 和 `docker:` 块；`--provider` 决定读哪块）。

冻结的 legacy `e2b_bench/`、`docker_bench/` 与 OpenStack（`vm_bench/`、`auto_vm_test.py`、`batch_test_scheduler.py`）仍保留给现有用户，与内核零代码共享。

## 文档导航

| 文档 | 说明 |
|------|------|
| [bench-core 使用指南](docs/guide/bench-core-usage-zh.md) | **src 内核压测（推荐）：安装→配置→CLI→清理** |
| [bench-core 使用指南 (英文)](docs/guide/bench-core-usage.md) | 英文版 src 内核压测指南 |
| [oversub-bench 使用指南](docs/guide/oversub-bench-usage-zh.md) | **超卖扫描（`oversub-bench`）与跨配置对比（`oversub-compare`）** |
| [oversub-bench 使用指南 (英文)](docs/guide/oversub-bench-usage.md) | oversubscription sweeps + cross-config comparison 英文指南 |
| [设计文档](docs/architecture/design.md) | 系统架构与流程设计 |
| [设计文档 (英文)](docs/architecture/design-en.md) | 英文版设计文档 |
| [指标参考](docs/dev/metrics-reference.md) | bench_core + vm_monitor 指标、采集来源与计算公式 |
| [使用指南](docs/guide/usage-guide.md) | 详细工具使用与配置 |
| [vm_bench 使用指南](docs/guide/vm_bench-usage-guide-zh.md) | 模块化 vm_bench（OpenStack） |
| [E2B Bench 使用指南](docs/guide/e2b-bench-usage-zh.md) | E2B 沙箱批量性能测试 |
| [Docker Bench 使用指南](docs/guide/docker-bench-usage-zh.md) | Docker 容器浏览器自动化性能测试 |

## 贡献与社区

- [贡献指南](CONTRIBUTING.md) — 开发环境搭建、测试与提交流程
- [行为准则](CODE_OF_CONDUCT.md) — 参与标准
- [获取帮助](SUPPORT.md) — 提问、反馈与建议渠道
- [RFC 流程](docs/dev/rfcs/README.md) — 用于重大设计变更
- [Issue 模板](.github/ISSUE_TEMPLATE/) — Bug、Feature 与性能异常表单

---

## 快速开始（bench-core）

### 1. 安装

> 需要 **Python 3.10+**（CI 跑 3.13；见 `pyproject.toml` 的 `requires-python`）。

```bash
python3 -m venv venv
source venv/bin/activate
python -m pip install -e .
```

editable 安装后注册 `bench-core` 和 `python -m bench_core`，**无需 `PYTHONPATH=src`**，并自动拉取 `pyproject.toml` 声明的核心依赖（`psutil`、`paramiko`、`flask`、`PyYAML`、`pandas`、`openpyxl` 等）。后端 SDK 按需安装（用到哪个装哪个；`fake` 不需要）：

```bash
pip install e2b       # --provider e2b
pip install docker     # --provider docker
```

一条命令验证内核 + CLI + 配置解析全部就绪（无 SDK）：

```bash
bench-core --provider fake --config config/common/browser.yaml --create-only -n 1
```

### 2. 配置

`config/common/*.yaml` —— 一个工作流一个文件，每个文件同时带 `e2b:` 和 `docker:` 块。`--provider` 决定读哪块，所以**同一份压力曲线跑在任一后端**：

```yaml
workflow_type: browser        # browser | coding | document

e2b:                          # --provider e2b 读这一块
  template: "openclaw-browser-v1"
  numa_bind: 2
  sandbox_ids_file: "sandboxs.txt"
  env: { ... }                # 占位符凭据自动回退 ~/.e2b/config.json

docker:                       # --provider docker 读这一块
  image: "ubuntu-openclaw-chromium:24.04-arm64"
  container_prefix: "oc-bench"
  cpu_limit: 2.0
  memory_limit: "2g"

# === 共享压力段（两个后端都读 → KernelConfig）===
sandbox:      { total_count: 100 }
create_batch: { size: 20, interval: 3 }
test:         { duration: 160, benchmark_mode: "round_robin" }
```

| 配置 | 工作流 | 说明 |
|------|--------|------|
| `browser.yaml` | browser | round-robin tab-switch，100 沙箱 |
| `coding-ts.yaml` | coding | TypeScript（vuejs/core），`npx tsx` verify |
| `coding-go.yaml` | coding | Go（gohugoio/hugo），`go run` verify |
| `coding-python.yaml` | coding | Python（django/django），`python3` verify |
| `coding-java.yaml` | coding | Java（google/gson），FTP/PTP 走真实 `mvn test` + surefire 断言 |
| `coding-c.yaml` | coding | C（redis/redis），FTP/PTP 走真实 `make` + `./runtest` Tcl 测试套 |
| `coding-cpp.yaml` | coding | C++（nlohmann/json），FTP/PTP 走真实 CMake doctest 目标（`test-udt_cpp11`，`-r=xml`） |
| `docker.yaml` | browser | docker 专用小压力档（10 容器） |

coding 配置很薄：省略 `source_files` → `CodingConfig` 视图（`task_runner/coding.py`）按 `language` 自动填 canonical 替换对。就绪检查**与 provider 透明**（browser = 端口扫描，coding = `uname -a`，document = `document-bench-validate`）——任何 YAML 都不声明端口/时序。

### 3. CLI

```text
bench-core --config <yaml> --provider {fake,e2b,docker,aenv,cubesandbox} [模式/参数]
```

| 参数 | 说明 |
|------|------|
| `--provider` | `fake`（无 SDK）/ `e2b` / `docker` / `aenv` / `cubesandbox` |
| `-n, --total-count` | 覆盖沙箱总数 |
| `--create-only` | 创建 + 就绪检查 + 存 ID，然后退出（沙箱保留） |
| `--detect` | 复用已有沙箱（不新建）；结束不清理 |
| `--warmup-only` | 创建/检测 + 预热，然后退出（沙箱保留） |
| `--cleanup` | 列出 + 销毁所有现有沙箱，然后退出 |
| `-bm, --benchmark-mode` | `fixed` / `round_robin` |
| `--test-duration` / `--benchmark-percent` / `--round-count` / `--round-size` | 压测参数 |
| `-o, --output-dir` | 报告输出目录 |

> `bench-core: command not found`？脚本装在当前解释器的 `Scripts/` 下（如 conda 的），需激活该环境，或用 `python -m bench_core`。

### 4. 阶段阶梯

逐级验证；`--create-only` 和 `--detect` 都把沙箱留着不杀，最后用 `--cleanup` 收尾。

```bash
# Tier 0 — fake（零依赖，验证内核全流程 + report）
bench-core --provider fake --config config/common/browser.yaml    --test-duration 10 -n 3
bench-core --provider fake --config config/common/coding-ts.yaml  --test-duration 10 -n 3

# Tier 1 — docker（本地 daemon）
bench-core --provider docker --config config/common/browser.yaml --create-only -n 2
bench-core --provider docker --config config/common/browser.yaml --detect --warmup-only
bench-core --provider docker --config config/common/browser.yaml --detect --test-duration 30
bench-core --provider docker --config config/common/browser.yaml --cleanup

# Tier 2 — e2b（云端 firecracker）
bench-core --provider e2b --config config/common/coding-ts.yaml --create-only -n 2
bench-core --provider e2b --config config/common/coding-ts.yaml --detect --warmup-only
bench-core --provider e2b --config config/common/coding-ts.yaml --detect --test-duration 30
bench-core --provider e2b --config config/common/coding-ts.yaml --cleanup
```

| 命令 | 验证什么 | 沙箱去留 |
|------|---------|---------|
| `--create-only` | 创建 + 就绪 + ID 持久化 | 保留 |
| `--detect --warmup-only` | detect + attach + 预热 | 保留 |
| `--detect --test-duration N` | 全脊柱 + report | 保留（detect 不清理） |
| `--cleanup` | list + 销毁 | 清除 |

完整安装→配置→排错见 [bench-core 使用指南](docs/guide/bench-core-usage-zh.md)；架构原理见
[设计文档](docs/dev/rfcs/0001-environment-provider.md)。

---

## 回放与超卖（replay & oversubscription）

`workflow_type: replay` 在沙箱后端上重放记录的 SWE-bench agent 轨迹。超卖（oversubscription）关注
两种 mode——**`exec_ephemeral`（纯 COW：每轮沙箱 create → exec → kill，无 pause/resume，默认）**，
其次是 **`lifecycle`（长驻沙箱 pause/resume；暂停的沙箱释放内存，k×N 个可塞进 N 个 running slot）**：

```bash
# fake 冒烟——无 SDK，秒级跑通整条产物链；fake 仅 EphemeralCapable，须钉住
# --modes exec_ephemeral（lifecycle trial 会判 invalid）
oversub-bench --config config/common/replay-exec-only.yaml --provider fake --modes exec_ephemeral \
  --ratios 1,2,3 --test-duration 5 --output-root results/fake_sweep

# 现成扫描——默认扫描顺序 exec_ephemeral（纯 COW）在前，lifecycle 其次
oversub-bench --sweep-config config/oversub/exec-ephemeral-1to3.yaml   # 默认：纯 COW 超卖
oversub-bench --sweep-config config/oversub/lifecycle-1to3.yaml        # lifecycle：快照内存复用
```

多组扫描结果跨架构/配置对比用 `oversub-compare`（manifest 在 `config/oversub/compare-manifest.yaml`）。
sweep-config 键、进程分片、结果解读（`trial-summary.csv` / `ratio-summary.csv` /
`trajectory-detail.csv`）与排错见 [oversub-bench-usage-zh.md](docs/guide/oversub-bench-usage-zh.md)
（[EN](docs/guide/oversub-bench-usage.md)）。

---

## 旧版后端

`src/` 之前的工具已冻结，与内核零代码共享。仅当依赖其特有行为（batch 调度、smap_tool 集成）时才用
（vm_monitor 已由 `bench_core` 自动编排，不再是旧版专属）：

| 后端 | 入口 | 指南 |
|------|------|------|
| E2B batch（旧） | `python -m e2b_bench --config config/e2b/bench.yaml` | [E2B Bench 使用指南](docs/guide/e2b-bench-usage-zh.md) |
| Docker（旧） | `python -m docker_bench --config config/docker/docker_bench.yaml` | [Docker Bench 使用指南](docs/guide/docker-bench-usage-zh.md) |
| OpenStack VM | `python -m vm_bench --config config/openstack/vm_bench.yaml` | [vm_bench 使用指南](docs/guide/vm_bench-usage-guide-zh.md) |
| OpenStack batch | `python3 batch_test_scheduler.py --config config/openstack/batch_config.yaml` | — |

### PDF / XLSX 文档场景

两个文档场景共用 `openclaw-document-v1` E2B Template 与 `dockerfile_build/document/` 下的镜像。
`config/e2b/pdf_bench.yaml`、`config/e2b/xlsx_bench.yaml` 中的 token、API key、`http://localhost:3000`
是占位值；连接远程 E2B 服务器时用 CLI 覆盖，凭据不回显终端：

```bash
read -rsp "E2B access token: " DOCUMENT_E2B_ACCESS_TOKEN; echo
read -rsp "E2B API key: " DOCUMENT_E2B_API_KEY; echo
read -rp "E2B API URL（例如 http://SERVER_IP:3000）: " DOCUMENT_E2B_API_URL

DOCUMENT_E2B_ARGS=(
  --e2b-access-token "${DOCUMENT_E2B_ACCESS_TOKEN}"
  --e2b-api-key "${DOCUMENT_E2B_API_KEY}"
  --e2b-api-url "${DOCUMENT_E2B_API_URL}"
  --e2b-http-ssl false --e2b-domain e2b.app
)

python -m e2b_bench -c config/e2b/pdf_bench.yaml  "${DOCUMENT_E2B_ARGS[@]}"
python -m e2b_bench -c config/e2b/xlsx_bench.yaml "${DOCUMENT_E2B_ARGS[@]}"
unset DOCUMENT_E2B_ACCESS_TOKEN DOCUMENT_E2B_API_KEY DOCUMENT_E2B_API_URL DOCUMENT_E2B_ARGS
```

---

## vm_monitor 包

统一监控框架，支持多种 VMM 类型（旧版 batch 调度器在用；`bench_core` 会按
`provider.vmm_type` 自动编排，`--vm-monitor auto|true|false` / `--no-vm-monitor` 可覆盖）。由
`pip install -e .` 安装为 **`vm-monitor`** 控制台脚本。采样读 `/proc` 与 `/sys`，所以
**真实采集需 Linux 主机**（Windows/macOS 可 import、可跑 `--help`，但采集器拿不到数据）。

| VMM 类型 | 进程名 | CLI 参数 |
|----------|--------|----------|
| QEMU | `qemu-kvm`, `qemu-system` | `--vmm qemu`（默认） |
| Firecracker | `firecracker` | `--vmm firecracker` |

### 命令行

入口是 `vm-monitor`（`pyproject.toml` 中 `vm-monitor = "vm_monitor.cli:main"`）。
**没有 `python -m vm_monitor`** 入口——请用控制台脚本。

```bash
# 定时模式——监控 60 秒，2 秒采样一次（默认 vmm=qemu）
vm-monitor -t 60 -i 2 --vmm qemu

# 压力同步——等到锁文件出现再开始监控，消失后停止
sudo "$(which vm-monitor)" --stress-file /tmp/bench_running.lock --vmm qemu

# 带并行日志采集（devkit/ksys/ub_watch/smap_bw）
sudo "$(which vm-monitor)" -t 60 -i 2 --enable-capture --vmm qemu

# Firecracker 微型机
sudo "$(which vm-monitor)" --vmm firecracker -t 60 -i 2
```

> `sudo vm-monitor ...` 可能因 `sudo` 重置 `PATH` 而找不到脚本。用
> `sudo "$(which vm-monitor)"`（或 `sudo -E`）让 venv 里的脚本可被解析。读
> `/proc`/`/sys`/`/dev/ublkb*` 需要 root。

主要参数：

| 参数 | 用途 |
|------|------|
| `--vmm {qemu,firecracker}` | 监控的 VMM（默认 `qemu`） |
| `-t, --time` | 持续秒数（默认 60） |
| `-i, --interval` | 采样间隔秒（默认 3） |
| `--numa 0,1` | 报告的 NUMA 节点（默认 `1`） |
| `--remote-numa` | 指定的"远端借内存" NUMA 节点，加入 focus 集（默认 `5`，即本平台的跨 socket 借内存节点；传负值禁用） |
| `--disks` | 采集 I/O 增量的块设备，逗号分隔（如 `sda,nvme0n1`）。`--disks all`（默认）自动发现本机所有物理块设备；虚拟/软件层（loop、ram、sr、zram、md、dm、ublk）自动排除 |
| `--stress-file` / `--stress-process` | 等待压力标记后再监控 |
| `--enable-capture` | 并行运行 devkit/ksys/ub_watch/smap_bw |
| `--no-svg` | 跳过深色主题 SVG 时间曲线报告 |
| `--log-dir` | 输出目录（默认 `logs_<时间戳>/`） |

### 产物

- `<前缀>.csv`、`summary.csv`——逐采样原始数据 + 汇总统计。
- `resource_report.xlsx`——仅汇总 sheet（Summary、NUMA_Overview、VM_Stats、
  DevKit_TopDown/Memory、KSys、UBWatch、SMAPBW、Getfre）附图表，导出快。
- `host_resources.xlsx`——全部逐采样时序（Host resources / NUMA / Per-VM /
  Disk IO / HostProc），由常开的 `raw_data/*.csv` 原始快照事后派生，
  可用 `vm-monitor raw-report <log_dir>` 随时重算。
- **SVG 时间曲线**——无外部依赖的深色 `<polyline>` 图，含网格/图例/阈值线，
  按关注点拆成多文件，每个文件当一张干净的 PPT 页：`disk_io.svg`
  （读/写/忙碌率 + ublk）、`disk_latency.svg`（队列深度 + await 时延）、
  `host_resources.svg`（CPU/iowait、内存、dirty+阈值、WB/cached/buffers）、
  `host_pressure.svg`（页缓存压力、匿名/文件缓存、runnable/blocked），
  另有 `swap.svg`、`numa.svg`、`vm_total.svg`。加 `--no-svg` 或源历史为空时跳过。

### 采集的宿主机指标

全部在 `VMMonitorBase.collect_sample()` 内原生采集（无额外进程）：

- **磁盘 I/O**——每设备读/写 MB/s、忙碌率、inflight、**平均队列深度**、
  **读/写 await 时延**，来自 `/sys/block/<dev>/stat` 增量（512 字节扇区；
  忙碌率封顶 100%；队列深度由 weighted-I/O-ms 推导）。
- **宿主机内存明细**——Cached+SReclaimable / Buffers / Dirty / Writeback，
  来自 `/proc/meminfo`；dirty-writeback **阈值线** 一次性读自
  `/proc/sys/vm/dirty_bytes`（或 `dirty_ratio`），在 Dirty 时间曲线上画虚线。
- **页缓存压力**——page-scan / page-reclaim / file-refault 速率（MiB/s），
  来自 `/proc/vmstat` 增量（`pgscan_*` / `pgsteal_*` /
  `workingset_refault_file`）；匿名内存与文件缓存（`Cached+Buffers-Shmem`）
  及 `SReclaimable` 来自 `/proc/meminfo`；基于增量的 `iowait%` 与
  runnable/blocked 进程数来自 `/proc/stat`。
- **ublk**——设备数，`glob /dev/ublkb*`。
- 另有既有指标：每 VM 的 CPU/内存/大页、宿主机 CPU/内存、每 NUMA 的
  CPU/内存/大页、swap、VM 总内存聚合。

### Python API

```python
from vm_monitor import QEMUMonitor, FirecrackerMonitor

QEMUMonitor().start_monitoring(duration_seconds=60, interval_seconds=3)
FirecrackerMonitor().start_monitoring(duration_seconds=60, interval_seconds=3)

# 从任意 monitor 实例渲染深色 SVG 时间曲线报告
from vm_monitor.export.svg import export_svg_reports
export_svg_reports(QEMUMonitor(), "logs")
```
