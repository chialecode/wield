# POC-5 量化验证报告：SQLite WAL 分库并发与 QLocalServer IPC 批处理（2026-12-06）

> **时点验证快照**：本文档记录 **2026-12-06**（UTC+8）针对 [Issue #8](https://github.com/chialecode/wield/issues/8)（`POC-5`）的真机自动化量化实测数据、单元测试证据、工程落地细则，以及跨 UAC 完整级提权互连的 `not-run` 边界与人工复现步骤。对应规划口径以[交付路线与验收：POC-5](../delivery/roadmap.md#poc)、[系统架构：双平面 IPC](../design/architecture.md#topology)与[单写主 SQLite WAL](../design/architecture.md#storage-security)为正本。

<a id="overview"></a>
## 1. 验证环境与总览结论

本次实测使用独立 PEP 723 探针脚本 [probes/poc_5_sqlite_wal_ipc.py](../../probes/poc_5_sqlite_wal_ipc.py) 与零 Qt 纯 Python 单元测试 [tests/unit/test_poc_5_wal_and_batching.py](../../tests/unit/test_poc_5_wal_and_batching.py)，全程遵循[工程规则：安静回环测试](../dev-rules/engineering.md#quiet-tests)（`WIELD_QUIET=1`、`QT_QPA_PLATFORM=offscreen`、随机临时目录与随机管道名、子进程 `CREATE_NO_WINDOW`）。

- **测试平台与版本**：Windows (`win32`) / CPython `3.12.16` / SQLite `3.53.1` / `PySide6-Essentials 6.12.1`（Qt `6.12.1`）
- **运行会话权限**：非管理员标准用户会话（`current_session_elevated = false`）
- **复现命令**：`uv run --no-project probes/poc_5_sqlite_wal_ipc.py --json`
- **连续两轮真机实测总耗时**：第 1 轮 `3,984.4 ms` / 第 2 轮 `5,360.6 ms`（两轮自动化子项均全量通过）

| 验证项 | 对应红线 | 实测结论 | 核心量化摘要（第 1 轮 / 第 2 轮） |
| :--- | :--- | :---: | :--- |
| **验证 A：SQLite WAL 多进程分库并发** | `>=1000` 次混合事务、`0` 次 `SQLITE_BUSY`、完整性全通过 | **passed** | 4 独立进程 `1,400` 事务（800 写 / 600 读），**`0` 次 `SQLITE_BUSY`**；总耗时 `94.1 ms` / `182.1 ms`；全量 P95 `0.127 ms` / `0.139 ms`；双库 `integrity_check = ok` 且 `wal_checkpoint(TRUNCATE)` 零阻塞 |
| **验证 B-1：`QLocalServer` + `UserAccessOption` + NDJSON 控制面** | `UserAccessOption` 生效、禁用 `pickle`、多子进程并发连通并回传 `primary_pid` | **passed** | `UserAccessOption = true`；6/6 合法子进程连通且 `primary_pid` 全匹配（`0` 重试，建连 P95 `0.118 ms` / `0.115 ms`）；2/2 非法帧（pickle 二进制 + JSON 数组）被安全拒收 |
| **验证 B-2：`AllowSetForegroundWindow` Win32 ABI 绑定** | 次实例可正常调用 `user32.AllowSetForegroundWindow(primary_pid)` | **passed（仅 ABI 级）** | 6/6 次 Win32 API 绑定与传参正常；在安静无头 `CREATE_NO_WINDOW` 后台子进程中按 Win32 前台权限契约返回 `0`（`GetLastError = 5 / ERROR_ACCESS_DENIED`） |
| **验证 B-3：跨 UAC 完整级提权互连与真机焦点置顶** | 管理员 L0 + 普通权限次实例连通且丝滑置顶不闪黄灯 | **not-run** | 当前为非管理员自动化无头会话，无法自动 UAC 提权或人工观感核验任务栏置顶；已在[第 5 节](#manual-uac)提供双权限复现命令 |
| **验证 C：50 次并发右键 → 150ms 批处理聚合** | 50 独立进程并发投递 50 路径，精确聚合为 `1` 批（0 丢、0 重、0 错） | **passed** | 50/50 独立子进程成功（`0` 重试、`0` 错）；抵达跨度 `116.9 ms` / `96.9 ms`（最大相邻间隔 `16.1 ms` / `16.4 ms`）；尾包后 `160.2 ms` / `150.4 ms` 精确冲刷为 **`1` 批 50 条唯一路径** |

<a id="verification-a"></a>
## 2. 验证 A：SQLite WAL 分库多进程并发压测

### 2.1 实验设计与 PRAGMA 契约

在独立临时目录同时建立 `gateway.db`（L1 写主：槽位与用量事件外键表）与 `workspace.db`（L0 写主：会话与消息外键表），每个连接初始化按固定顺序执行：

1. `sqlite3.connect(..., timeout=5.0, isolation_level=None)`（关闭 Python 隐式 `BEGIN DEFERRED`，保证全写事务显式使用 `BEGIN IMMEDIATE`）；
2. **先设 `PRAGMA busy_timeout=5000`**，再依次设置 `PRAGMA journal_mode=WAL`、`PRAGMA synchronous=NORMAL`、`PRAGMA foreign_keys=ON`、`PRAGMA temp_store=MEMORY`；
3. 启动 4 个独立操作系统子进程通过起跑栅栏同步并发执行 **`1,400` 次混合读写事务**（其中故意安排 `L0-core` + `L2-media` + `L2-subtitle` 三个独立进程同时并发写入 `workspace.db`，以压测最坏多进程写竞争场景）：
   - `L1-gateway`：`gateway.db` 写 300 次 + `workspace.db` 读 100 次；
   - `L0-core`：`workspace.db` 写 300 次 + `gateway.db` 读 100 次；
   - `L2-media`：`workspace.db` 写 100 次 + `gateway.db` 读 100 次 + `workspace.db` 读 100 次；
   - `L2-subtitle`：`workspace.db` 写 100 次 + `gateway.db` 读 100 次 + `workspace.db` 读 100 次。

### 2.2 实测量化数据

| 指标 | 第 1 轮实测 | 第 2 轮实测 | 红线要求 |
| :--- | :---: | :---: | :---: |
| 独立进程数 / 总事务数 | 4 进程 / `1,400`（800 写 + 600 读） | 4 进程 / `1,400`（800 写 + 600 读） | `>=1,000` |
| **`SQLITE_BUSY` 次数** | **`0`** | **`0`** | **`0`** |
| 其他错误次数 | `0` | `0` | `0` |
| 墙钟总耗时 / 吞吐量 | `94.135 ms` / `14,872.2 tx/s` | `182.068 ms` / `7,689.4 tx/s` | — |
| 全事务延迟（P50 / **P95** / P99 / Max） | `0.050` / **`0.127`** / `0.206` / `55.192 ms` | `0.049` / **`0.139`** / `3.850` / `45.956 ms` | 低尾延迟 |
| 写事务延迟（P50 / **P95** / P99 / Max） | `0.057` / **`0.144`** / `0.319` / `55.192 ms` | `0.055` / **`0.186`** / `4.312` / `45.956 ms` | 无锁超时 |
| 读事务延迟（P50 / **P95** / P99 / Max） | `0.024` / **`0.051`** / `0.066` / `0.177 ms` | `0.017` / **`0.045`** / `0.101` / `5.033 ms` | 读写零阻塞 |
| 终态完整性（`integrity_check` / 行数与聚合和） | 双库 `ok`；`gateway` 300 条 `sum=10350`；`workspace` 500 条（300/100/100） | 双库 `ok`；`gateway` 300 条 `sum=10350`；`workspace` 500 条（300/100/100） | 100% 一致 |
| 退出 `PRAGMA wal_checkpoint(TRUNCATE)` | 双库 `[0, 0, 0]`（零 busy 完整截断） | 双库 `[0, 0, 0]`（零 busy 完整截断） | 无残留锁 |

**结论分析**：即使在 3 个进程对 `workspace.db` 同时发起高密度 `BEGIN IMMEDIATE` 写入的极端压测下，单次最大等待毛刺（`46–55 ms`）也完全被 `busy_timeout=5000` 吸收，未发生任何 `SQLITE_BUSY`，P95 延迟稳定在 `<0.2 ms`，且读事务几乎不受写入影响（P95 `0.045–0.051 ms`）。架构主路径“单写主分库 + `BEGIN IMMEDIATE`”完全成立，无需启动“L2 全部收口走 L0 批写”的备选预案，但仍保留其作为未来极端批量导入的工程退路。

<a id="verification-b"></a>
## 3. 验证 B：`QLocalServer` + `UserAccessOption` + NDJSON 与前台焦点 API

### 3.1 同权限自动化实测结果

- **命名管道与权限选项**：主实例在 `listen()` 前显式调用 `server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)` 与 `server.setMaxPendingConnections(128)`，Qt 在 Windows 创建命名管道 `\\.\pipe\wield-poc5-ipc-<pid>-<hex12>`，回读 `server.socketOptions()` 确认为 `UserAccessOption`。
- **并发连通与 `primary_pid` 握手**：6 个独立子进程并发连接并发送 UTF-8 NDJSON `activate` 帧，全部 `6/6` 成功收到主实例回传的 `primary_pid` 且匹配主进程 PID；建连 P95 延迟 `0.115–0.118 ms`，端到端往返 P95 `26.608–39.654 ms`，连接重试 `0` 次。
- **禁用 `pickle` 与非法帧防御**：1 个对抗子进程向管道发送 pickle protocol-4 二进制字节流（`\x80\x04\x95...`）与非对象 JSON（`[1,2,3]`），服务端 `NdjsonLineBuffer` + `decode_ndjson_frame()` 将两者全部拦截并返回 `{"ok":false,"error":"invalid_frame"}`，主事件循环零崩溃且不影响并发正常客户端。
- **`AllowSetForegroundWindow(primary_pid)` 实测观察**：
  - 6 个子进程均通过 `ctypes.WinDLL("user32", use_last_error=True)` 成功解析并调用 `AllowSetForegroundWindow(c_uint32(primary_pid))`；
  - 在安静无头 `CREATE_NO_WINDOW` + `QT_QPA_PLATFORM=offscreen` 子进程中，6/6 次调用返回 `0` 且 `GetLastError() == 5`（`ERROR_ACCESS_DENIED`）。这与 Microsoft Win32 文档一致：只有当前拥有桌面交互前台权限（如由资源管理器双击、开始菜单、热键或右键前台拉起）的次实例，才能成功向主实例移交前台焦点权限；后台无窗口自动化子进程本身无前台权，返回 `ERROR_ACCESS_DENIED` 属于 Windows 内核防抢焦点机制的正常表现。

<a id="verification-c"></a>
## 4. 验证 C：50 次并发右键触发 → 150ms 批处理聚合

### 4.1 并发模型与实测数据

主实例 `QLocalServer` 挂载 `DebouncedBatchAggregator(window_ms=150.0, max_wait_ms=2000.0)` 与单次 `QTimer`。测试并发拉起 **50 个独立操作系统子进程**，在全部子进程预热就绪后经同步栅栏同时触发，向主实例管道投递 50 个互异合成路径（含中文文件名），模拟资源管理器多选 50 个文件右键瞬间并发拉起 50 个薄启动器的洪峰场景。

| 指标 | 第 1 轮实测 | 第 2 轮实测 | 红线要求 |
| :--- | :---: | :---: | :---: |
| 并发独立子进程数 / 成功数 / 报错数 | `50` / `50` / `0` | `50` / `50` / `0` | `50 / 50 / 0` |
| `QLocalSocket` 连接重试总次数 | `0` | `0` | 稳定收敛 |
| 客户端建连延迟（Mean / P95 / Max） | `0.102` / `0.132` / `0.670 ms` | `1.186` / `13.891` / `27.705 ms` | 低延迟 |
| 服务端 50 条消息抵达总跨度 | `116.907 ms` | `96.864 ms` | 持续滑动窗口内 |
| 相邻消息最大到达间隔 | `16.124 ms` | `16.434 ms` | `< 150 ms` |
| 尾包到达后冲刷延迟（目标 `150ms`） | `160.212 ms` | `150.418 ms` | `~150 ms` |
| **最终聚合批次数** | **`1`** | **`1`** | **`1`** |
| **唯一路径数 / 丢失数 / 重复数** | **`50` / `0` / `0`** | **`50` / `0` / `0`** | **`50` / `0` / `0`** |

<a id="manual-uac"></a>
## 5. 跨 UAC 完整级提权互连与真机焦点置顶（`not-run` 与人工复现命令）

由于本轮自动化验证运行在非管理员、无头 `QT_QPA_PLATFORM=offscreen` 会话下，以下两项真机人工场景诚实标注为 **`not-run`**（不冒充已通过）：

1. **跨 UAC 完整级互连（High IL → Medium IL）**：管理员权限运行的 L0 主实例（`QLocalServer` + `UserAccessOption`）接收普通标准权限次实例的 `QLocalSocket` 连接；
2. **真实桌面焦点丝滑置顶**：由普通权限交互终端或资源管理器拉起的次实例调用 `AllowSetForegroundWindow(primary_pid)` 后，主实例窗口由最小化/后台直接置顶激活（`isActiveWindow() == True`）且任务栏不干闪黄灯。

### 可复现人工双权限验证步骤

在 Windows 桌面会话中按顺序打开两个终端：

1. **终端 1（以管理员身份运行 / Elevated PowerShell）**，启动带真实最小化窗口的 `UserAccessOption` 主实例：

```powershell
uv run --no-project probes/poc_5_sqlite_wal_ipc.py --role manual-server --pipe wield-poc5-uac-manual --gui
```

2. **终端 2（普通标准权限 PowerShell，保持前台聚焦）**，模拟普通权限次实例握手取得 `primary_pid`、移交前台权限并发送文件路径：

```powershell
uv run --no-project probes/poc_5_sqlite_wal_ipc.py --role manual-client --pipe wield-poc5-uac-manual --file synthetic/uac_probe_sample.mp4
```

3. **预期人工核验项**：
   - 终端 1 输出 `"elevated": true` 与 `"user_access_option": true`；
   - 终端 2 输出 `"ok": true`、`"client_elevated": false`、`"allow_set_foreground_window": {"ok": true, "last_error": 0, ...}`；
   - 管理员主实例窗口立即恢复并置顶激活（终端 1 与终端 2 均打印 `"window_is_active": true`），任务栏不干闪黄灯。

<a id="engineering-conclusions"></a>
## 6. 面向 MVP-1 / V1 的工程落地结论

结合本轮探针实测与纯 Python 单元测试，以下 5 条实现细节直接固化为 MVP-1/V1 控制面与存储层默认基线：

1. **SQLite 连接初始化顺序**：所有连接必须显式 `isolation_level=None`，并按 **`PRAGMA busy_timeout=5000` 优先于 `PRAGMA journal_mode=WAL`** 的顺序初始化；全部写路径封装于 `BEGIN IMMEDIATE` 上下文管理器，退出前执行 `PRAGMA wal_checkpoint(TRUNCATE)`。
2. **`QLocalServer` 并发队列扩容**：Qt 默认 `maxPendingConnections` 仅为 `30`，不足以承接 50 个文件右键瞬间洪峰；服务端 `listen()` 前必须同步设置 `setSocketOptions(UserAccessOption)` 与 **`setMaxPendingConnections(128)`**。
3. **次实例有界退避重连**：尽管本轮 50 并发实测 `0` 重试，但在低配机器或高负载瞬间 Windows 命名管道仍可能出现瞬态 `ERROR_PIPE_BUSY`，次实例连接器保留短窗口有界退避重试（例如最多 12 次、单次 4–13ms）。
4. **严格 NDJSON 控制面与长度上限**：服务端按连接维护 `NdjsonLineBuffer` 帧上限（64 KiB），拒绝非 UTF-8 字节、NUL 字节、`pickle` 协议头与非对象 JSON，任何异常帧仅返回结构化错误而不中断主循环。
5. **150ms 防抖聚合带最大等待上限**：右键多选聚合采用 `window_ms=150` 滑动防抖 + `max_wait_ms=2000` 防饿死封顶 + 按 `tool_id` 分桶 + 保序去重，状态机保持纯 Python 可注入时钟以便在 Linux/Windows CI 无头单测中确定性覆盖。
