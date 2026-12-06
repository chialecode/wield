# POC-3 实证调研报告：零 CUDA 控制面、Per-Slot Job Object 与 NVML/PDH 确定性释显存（2026-12-06）

> **时点快照声明**：本文档记录 **2026-12-06**（UTC+8）针对 [Issue #6](https://github.com/chialecode/wield/issues/6)（`POC-3`）在真实 NVIDIA RTX 显卡与简体中文 Windows 11 环境下完成的量化验证结果与离线单测证据；长期有效的路线状态与架构契约仍以[路线与验收](../delivery/roadmap.md#poc)、[系统架构](../design/architecture.md#gateway)及[有效决定](../decisions.md#dec-014)为正本。

<a id="summary"></a>
## 1. 结论摘要

`POC-3` 全部三组真机量化红线与离线单元测试均 **100% 通过**：

1. **零 CUDA 控制面达标（验证 A）**：独立无头 `FastAPI + Uvicorn` 控制面绑定 `127.0.0.1:0`（客户端 `trust_env=False`），加载模块零 `torch` / `onnxruntime` / `PySide6` / `pynvml`，空载 RSS 实测 **`56.29 MiB`**（连续 3 次采样 `55.51–56.29 MiB`，均 `< 60 MiB` 红线；私有内存 USS `39.64 MiB`），PDH 核实自身显存占用严格为 **`0.00 MiB`**（Dedicated & Shared 均为 `0`）。
2. **简体中文 Windows 免管理员进程级显存探针达标（验证 B）**：在 `zh-CN` 区域设置与非管理员权限（`is_admin = false`）下，实证复现了 [OSS-002](../delivery/roadmap.md#oss-risks)——Windows WDDM 驱动下 `nvidia-ml-py` 的 `nvmlDeviceGetComputeRunningProcesses` 对真实 CUDA 子进程返回 `usedGpuMemory = None`（`N/A`）；而纯 `ctypes` 调用语言无关 **`PdhAddEnglishCounterW`** 成功查询 `\GPU Process Memory(*)\Dedicated Usage` 与 `Shared Usage`，精准读出分配 `512 MiB` 缓冲的受管 CUDA Worker 实际占用 **`673.20 MiB` Dedicated + `76.00 MiB` Shared**，与 `nvidia-ml-py` 全局显存增量 **`+673.01 MiB`** 吻合度达 **`99.97%`**（仅差 `0.19 MiB`）。
3. **两类确定性释显存与零孤儿达标（验证 C）**：基于 `CREATE_SUSPENDED → AssignProcessToJobObject(JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE) → ResumeThread` 原子绑定独立 Per-Slot Job Object 后：
   - **场景 1（正常槽位驱逐 / `Panic Free VRAM`：`TerminateJobObject`）**：总清理耗时 **`39.23 ms`**（NVML `10.77 ms` 归还全部 `673.01 MiB`，PDH `39.23 ms` 归零），远低于 `< 1500 ms` 红线，**`0` 孤儿进程**；
   - **场景 2（模拟任务管理器强杀 L1 网关进程：`TerminateProcess`）**：外部直接强杀模拟 L1 父进程后，Windows 内核借 `KILL_ON_JOB_CLOSE` 在 **`33.25 ms`** 内连带瞬杀受管 CUDA Worker，总清理耗时 **`33.81 ms`**（NVML `12.87 ms` 全部回收，PDH `33.81 ms` 归零），**`0` 孤儿进程**。

<a id="environment"></a>
## 2. 真机测试环境与复现命令

| 项目 | 实测环境信息 |
| :--- | :--- |
| 操作系统与区域 | Windows 11 26H2（`Windows-11-10.0.26300-SP0`），系统界面区域 `zh-CN` |
| 进程权限 | 标准非管理员用户（`IsUserAnAdmin() == False`） |
| Python 运行时 | CPython `3.12.16` |
| GPU 与驱动 | `NVIDIA GeForce RTX 4070 SUPER`（总显存 `12282.0 MiB`，WDDM 10% 余量 `1228.2 MiB`），驱动 `621.14`（CUDA Driver API `13050`） |
| 独立探针脚本 | [probes/poc_3_zero_cuda_vram.py](../../probes/poc_3_zero_cuda_vram.py)（PEP 723 内联依赖，零重型 ML 权重下载，基于 `ctypes` 直调 `nvcuda.dll` 分配并触页提交真实 `512 MiB` 独显显存） |
| 离线单元测试 | [tests/unit/test_poc_3_vram_arbitrator.py](../../tests/unit/test_poc_3_vram_arbitrator.py)（零 GPU、零 CUDA、零弹窗，兼容 `ubuntu-24.04` CI 与 Windows `--quick`） |

复现命令（仓库根目录执行）：

```powershell
# 1. 真机量化探针（自动执行验证 A/B/C1/C2 并清理退出）
uv run --no-project probes/poc_3_zero_cuda_vram.py --json

# 2. 纯 Python 离线单元测试（零 GPU / 零 CUDA）
uv run pytest tests/unit/test_poc_3_vram_arbitrator.py -v
```

<a id="results"></a>
## 3. 真机量化实测数据（代表性 JSON 完整采样）

### 3.1 验证指标与红线对照

| 验证项 | 关键指标 | 量化红线 | 真机实测值 | 判定 |
| :--- | :--- | :--- | :--- | :---: |
| **验证 A：零 CUDA L1 控制面** | HTTP `/healthz`（`127.0.0.1:0`，`trust_env=False`） | `200 OK` 且零 CUDA/GUI 模块 | `200 OK`，`loaded_forbidden_modules = []` | **PASS** |
| **验证 A：零 CUDA L1 控制面** | 空载 RSS / 私有 USS | RSS `< 60.0 MiB` | RSS **`56.29 MiB`**（3 次采样 `55.51` / `56.29` / `55.98 MiB`；USS `39.64 MiB`） | **PASS** |
| **验证 A：零 CUDA L1 控制面** | 控制面自身 PDH 显存 | `0.0 MiB` Dedicated & Shared | `0.00 MiB` Dedicated / `0.00 MiB` Shared | **PASS** |
| **验证 B：PDH + NVML 探针** | 受管 CUDA Worker 真实显存初始化 | `>= 512 MiB` 真实独显提交 | `512 MiB` `cuMemAlloc_v2 + cuMemsetD8_v2`，耗时 `135.63 ms` | **PASS** |
| **验证 B：PDH + NVML 探针** | `zh-CN` 非管理员 `PdhAddEnglishCounterW` 读数 | 精确读出目标 PID `Dedicated/Shared` | 实例 `pid_<PID>_luid_0x00000000_0x0000D2C8_phys_0`：**`673.20 MiB` Dedicated / `76.00 MiB` Shared** | **PASS** |
| **验证 B：PDH + NVML 探针** | `nvidia-ml-py` 全局显存增量 | 与受管进程增量一致 | `2649.92 → 3322.93 MiB`（**`+673.01 MiB`**，与 PDH 仅差 `0.19 MiB`） | **PASS** |
| **验证 B：WDDM 盲区观察** | `nvmlDeviceGetComputeRunningProcesses` | 记录 WDDM 真实行为（[OSS-002](../delivery/roadmap.md#oss-risks)） | 目标 PID 存在但 `used_gpu_memory_bytes = null`（确认 WDDM `N/A` 盲区） | **已实证** |
| **验证 C1：`TerminateJobObject`** | 正常驱逐 / `Panic Free VRAM` 耗时与残留 | `< 1500 ms`，100% 归零，`0` 孤儿 | 总耗时 **`39.23 ms`**（NVML `10.77 ms` 归还 `673.01 MiB` 回到 `2649.92 MiB`；Worker 退出 `38.65 ms`；PDH `39.23 ms` 归零；**`0` 孤儿**） | **PASS** |
| **验证 C2：强杀 L1 级联清理** | `TerminateProcess(L1)` 触发 `KILL_ON_JOB_CLOSE` | `< 1500 ms`，100% 归零，`0` 孤儿 | 模拟 L1 自身显存 `0.0 MiB`；父进程 `4.53 ms` 终止，内核 `33.25 ms` 连杀子 Worker；NVML `12.87 ms` 回收（`3322.93 → 2623.86 MiB`）；PDH `33.81 ms` 归零；总耗时 **`33.81 ms`**，**`0` 孤儿** | **PASS** |

### 3.2 连续四次重复运行稳定性摘要

| 轮次 | L1 空载 RSS (MiB) | Worker PDH Dedicated / Shared (MiB) | C1 `TerminateJobObject` (ms) | C2 强杀 L1 级联 (ms) | 孤儿数 | 结论 |
| :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| Run 1 | `55.51` | `673.20 / 76.00` | `35.17` | `34.40` | `0 / 0` | PASS |
| Run 2 | `56.29` | `673.20 / 76.00` | `39.23` | `33.81` | `0 / 0` | PASS |
| Run 3 | `55.98` | `673.20 / 76.00` | `60.32` | `62.39` | `0 / 0` | PASS |
| Run 4（格式化定稿） | `56.28` | `673.20 / 76.00` | `168.69` | `71.95` | `0 / 0` | PASS |

<a id="unit-tests"></a>
## 4. 离线单元测试覆盖边界（CI / `--quick` 安静回环）

为遵守[安静回环测试铁律](../dev-rules/engineering.md#quiet-tests)（CI 与日常单测绝不触碰前台 GPU 或创建真实 CUDA Context），[tests/unit/test_poc_3_vram_arbitrator.py](../../tests/unit/test_poc_3_vram_arbitrator.py) 针对探针脚本中的纯 Python 核心逻辑提供全离线确定性验证：

1. **PDH 英文计数器路径构建与静态红线守卫**：校验 `\GPU Process Memory(*)\Dedicated Usage` / `Shared Usage` 与 `\GPU Adapter Memory(...)` 路径构造及非法/本地化名称拒绝，并通过 AST 静态断言探针脚本仅调用 `PdhAddEnglishCounterW`、零调用 `PdhAddCounterW`。
2. **PDH 实例名解析与按 PID 聚合**：覆盖标准 `pid_<PID>_luid_0x..._phys_0`、带 `#<N>` 多实例后缀、多卡 LUID 过滤、`_Total` / 非法字符串忽略及负值钳位归零。
3. **WDDM 余量（`>= 1024 MiB`）与 `Shared Usage > 512 MiB` 溢出告警**：验证 8 GiB 卡触发 `1024 MiB` 下限、12 GiB / 24 GiB 卡按 `10%` 扣减；验证 `512.0 MiB` 边界不误报、`> 512 MiB` 触发 `warning`、`>= 1024 MiB` 触发 `critical` 且支持按受管 PID 过滤；验证 PDH 注册表受损时的 NVML + 槽位账本降级估算与 `lodctr /R` 修复提示。
4. **Per-Slot 槽位状态机与优先级驱逐仲裁器（注入桩）**：验证 `STARTING → ACTIVE → IDLE → EVICTING → TERMINATED` 状态迁移与非法迁移拦截、同模型 `IDLE/ACTIVE` 零重载复用与优先级提升、`(residency_rank, -priority, last_used_asc)` 严格驱逐顺序（`JIT_TTL` 先于 `MANUAL`、`P3` 先于 `P2/P0`、旧 LRU 先于新 LRU）、正常驱逐绝不误杀 `ACTIVE` 与 `PINNED` 槽位、显存不足时拒绝硬塞（抛 `InsufficientVramError` 防 Sysmem 假死），以及 `panic_free_vram()` 全量清空 `ACTIVE` 与 `PINNED` 槽位。

<a id="findings"></a>
## 5. 关键工程发现与 MVP-1 落地指导

1. **WDDM 下最小 CUDA Context 固有显存成本实证**：仅通过 `nvcuda.dll` 创建最简上下文并分配 `512 MiB` 缓冲，WDDM 实际提交了 `673.20 MiB` Dedicated 与 `76.00 MiB` Shared——即裸驱动 CUDA Context 本身即消耗约 **`~161 MiB` Dedicated + `~76 MiB` Shared**。这从硬件层面坐实了两项架构铁律：① L1 控制面严禁任何 CUDA 初始化；② 仲裁器必须扣除 `>= 1024 MiB`（或 `10%`）WDDM 安全余量并在预估公式中计入固定 CUDA 上下文开销（见[系统架构 §5.3](../design/architecture.md#gateway)）。
2. **Job Object 句柄必须显式禁止继承（防 `KILL_ON_JOB_CLOSE` 失效）**：当 L1 使用 `CreateProcessW(bInheritHandles=True)` 重定向子进程 stdout/stderr 管道以读取就绪握手时，必须以 `SECURITY_ATTRIBUTES(bInheritHandle=False)` 创建 Job Object 并调用 `SetHandleInformation(h_job, HANDLE_FLAG_INHERIT, 0)`，同时清除父进程自身标准句柄的继承位。否则子进程若意外继承自身 Job 句柄，在任务管理器强杀 L1 后内核句柄计数不为零，`KILL_ON_JOB_CLOSE` 将被静默破坏。
3. **PDH 通配符计数器应短生命周期刷新防陈旧实例**：在高频创建/销毁受管 Worker 场景下，每次采样采用轻量 `PdhOpenQueryW → PdhAddEnglishCounterW → PdhCollectQueryData → PdhGetFormattedCounterArrayW → PdhCloseQuery`（实测单次仅需数毫秒）可避免复用旧通配符查询缓存导致的新/退 PID 漏检。
4. **L1 空载 RSS `~56 MiB` 余量管理**：当前最小 `FastAPI + Pydantic v2 + Uvicorn` 控制面空载 RSS 稳定在 `55.5–56.3 MiB`（虽满足 `< 60 MiB` 红线，但距阈值余量约 `3.7–4.5 MiB`）。MVP-1 在 `wield-gateway` 中扩展路由、SQLite 与 `httpx` 时，应持续保持 `docs_url=None, redoc_url=None, openapi_url=None`、按需延迟导入冷路径模块并在集成测试中持续追踪空载 RSS。
5. **备选降级路径确认**：在极少数精简版 Windows 或性能计数器注册表受损环境导致 `PdhOpenQueryW` / `PdhAddEnglishCounterW` 返回非零错误码时，L1 仲裁器按[路线与验收 §3](../delivery/roadmap.md#poc)预案自动降级为 `nvidia-ml-py` 全局可用显存 + 受管槽位账本估算，并在诊断面板提示用户以管理员身份运行 `lodctr /R` 修复。
