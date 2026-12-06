# POC-1 实机量化验证报告：Win11 无边框、混合 HiDPI 与纯 `comtypes` AUMID（2026-12-06）

> **时点快照声明**：本文档记录 **2026-12-06**（UTC+8）针对 Issue #4（`POC-1`）在真实 Windows 11 硬件环境执行独立探针 [poc_1_frameless_hidpi_aumid.py](../../probes/poc_1_frameless_hidpi_aumid.py) 与纯 Python 离线单测 [test_poc_1_hidpi_math.py](../../tests/unit/test_poc_1_hidpi_math.py) 的实测数据、定案结论与 `not-run` 硬件边界。关联规划正本见[交付路线：POC-1](../delivery/roadmap.md#poc)、[系统架构第四章](../design/architecture.md#gui)与[界面规范](../ui.md#chrome)。

<a id="summary"></a>
## 1. 结论摘要与架构定案

| 验证域 | 探针结果 | 关键量化证据 | 选型与备选预案结论 |
| :--- | :---: | :--- | :--- |
| **验证 A：Win11 原生无边框 `WieldFramelessChrome`** | **通过（实机）** | `PySide6-Essentials 6.12.1` + 纯 `ctypes` 保留 `WS_CAPTION \| WS_THICKFRAME \| WS_MAXIMIZEBOX \| WS_MINIMIZEBOX`；暗黑标题栏 / 圆角 / Mica / Acrylic / Mica Alt 全部返回 `0x00000000`；最大化时外框 `[-11,-11,3851,2099]` 经 `WM_NCCALCSIZE`（`SM_CXSIZEFRAME=5 + SM_CXPADDEDBORDER=6 = 11px`）精准收口至 `rcWork [0,0,3840,2088]`（0px 溢出任务栏）；常规与最大化态最大化按钮 `SendMessageW(WM_NCHITTEST)` 均返回 **`HTMAXBUTTON (9)`** | **主方案通过**：MVP-1 直接采用自研 MIT `WieldFramelessChrome`，严禁引入 GPL 无边框第三方库 |
| **验证 B：Per-Monitor V2 `PassThrough` + 预热 Overlay + 1px 零偏移** | **实机可运行项通过（2 项 `not-run` 见[第 6 节](#not-run)）** | `PerMonitorV2` 与 Qt `PassThrough` 均生效，Qt 精确识别 `DPR = 1.5`（逻辑 `2560×1440`、物理 `3840×2160`）；4K 预热 `MonitorOverlayWindow` 渲染链路 `QImage → QPixmap(dpr=1.5) → repaint` 热态 **P50 `18.666ms` / P95 `23.014ms` / Max `23.014ms`**（距 `<120ms` 红线留出 `~97ms` 抓屏余量）；4K @ 150% 下 1px 物理棋盘格（含 4 角单像素 RGB 标记）直抓与 4K Overlay 回放均为 **`57,600 / 57,600`（`100.000%`）0 偏移**，`+1px` 移位相干匹配率 `0.000%` | **主方案通过**：锁定 `PerMonitorV2` + `PassThrough` + 每屏独立预热 `MonitorOverlayWindow`；交互桌面全屏 `mss`/`BitBlt` 实测与双物理屏观感列为 `not-run` 待交互桌面/双屏补充验证 |
| **验证 C：纯 `comtypes` `.lnk` 与窗口 `PKEY_AppUserModel_ID`** | **通过（实机）** | 零 `pywin32`（`pywin32_used = false`），`comtypes 1.5.0` + 24 字节 x64 `PROPVARIANT`（`CoTaskMemAlloc` + `PropVariantClear`）：进程 AUMID、临时 `.lnk`（`IShellLinkW` + `IPropertyStore` + `IPersistFile` 与 `SHGetPropertyStoreFromParsingName` 双通道回读）及同进程双顶层 Qt 窗 `SHGetPropertyStoreForWindow`（严格先写 `Relaunch*` 再写 `PKEY_AppUserModel_ID` 并 `Commit()`）全部 `HRESULT = 0x00000000` 且 100% 一致回读 | **主方案通过，无需触发 `pywin32` 备选预案**：彻底避开 `pywin32` 及其内置 LGPL `adodbapi` 合规风险 |

<a id="environment"></a>
## 2. 测试环境与复现命令

- **硬件与系统**：`Windows-11-10.0.26300-SP0`（`AMD64`），1 台活动物理显示器 `3840×2160`（工作区 `rcWork = 3840×2088`，任务栏高 `72px`），缩放 `144 DPI`（`150%`，非整数 `DPR = 1.5`）。
- **工具链与内联探针版本**：CPython `3.12.16`、`PySide6-Essentials 6.12.1`（QPA `windows`）、`mss 10.2.0`、`comtypes 1.5.0`。
- **复现命令**：
  - 实机探针（PEP 723 独立环境，自动运行并退出）：`uv run --no-project probes/poc_1_frameless_hidpi_aumid.py --json`
  - 纯 Python 离线单测（Linux CI 与 Windows `--quick` 通用）：`uv run pytest tests/unit/test_poc_1_hidpi_math.py -v`

<a id="verification-a"></a>
## 3. 验证 A：Win11 原生无边框 `WieldFramelessChrome`

在真实 Win11 桌面创建 `960×640`（逻辑尺寸）原生 `QWidget`，保留 `WS_CAPTION | WS_THICKFRAME | WS_MAXIMIZEBOX | WS_MINIMIZEBOX | WS_SYSMENU` 并清除 `WS_POPUP`，叠加 `WA_TranslucentBackground` 与纯 `ctypes` `dwmapi.dll` 调用。

### 3.1 DWM 属性实测 `HRESULT`

| Win32 / DWM 调用 | 属性常量与值 | 实测 `HRESULT` | 结果 |
| :--- | :--- | :---: | :---: |
| `DwmExtendFrameIntoClientArea` | `MARGINS(-1, -1, -1, -1)` | `0x00000000` | 通过 |
| `DwmSetWindowAttribute` 暗黑标题栏 | `DWMWA_USE_IMMERSIVE_DARK_MODE (20) = 1` | `0x00000000` | 通过 |
| `DwmSetWindowAttribute` 硬件圆角 | `DWMWA_WINDOW_CORNER_PREFERENCE (33) = DWMWCP_ROUND (2)` | `0x00000000` | 通过 |
| `DwmSetWindowAttribute` Mica 材质 | `DWMWA_SYSTEMBACKDROP_TYPE (38) = DWMSBT_MAINWINDOW (2)` | `0x00000000` | 通过 |
| `DwmSetWindowAttribute` Acrylic 材质 | `DWMWA_SYSTEMBACKDROP_TYPE (38) = DWMSBT_TRANSIENTWINDOW (3)` | `0x00000000` | 通过 |
| `DwmSetWindowAttribute` Mica Alt 材质 | `DWMWA_SYSTEMBACKDROP_TYPE (38) = DWMSBT_TABBEDWINDOW (4)` | `0x00000000` | 通过 |

### 3.2 `WM_NCCALCSIZE` 最大化缩进与 `WM_NCHITTEST` 实测

- **144 DPI（150%）系统边框度量**：`GetSystemMetricsForDpi(SM_CXSIZEFRAME, 144) = 5`、`SM_CYSIZEFRAME = 5`、`SM_CXPADDEDBORDER = 6`，合计隐形外扩边框 `frame_x = frame_y = 11px`。
- **最大化几何校验（`IsZoomed == true`，`WM_NCCALCSIZE` 触发 4 次）**：
  - 物理显示器全屏：`[0, 0, 3840, 2160]`；显示器工作区 `rcWork`：`[0, 0, 3840, 2088]`；
  - Windows 给出的最大化外框 `GetWindowRect`：`[-11, -11, 3851, 2099]`（四边各外溢 `11px`）；
  - 经 `WM_NCCALCSIZE` 缩进并钳制 `rcWork` 后的实际屏幕客户区 `ClientToScreen + GetClientRect`：**`[0, 0, 3840, 2088]`**（与 `rcWork` 逐像素完全一致，0px 遮挡任务栏、0px 溢出屏幕）。
- **程序化 `SendMessageW(hwnd, WM_NCHITTEST, ...)` 实测结果**：
  - 常规态最大化按钮中心：**`9`（`HTMAXBUTTON`）**；关闭按钮中心：`1`（`HTCLIENT`）；标题栏空白区：`2`（`HTCAPTION`）；客户区正文：`1`（`HTCLIENT`）；左上角：`13`（`HTTOPLEFT`）；右边缘：`11`（`HTRIGHT`）。
  - 最大化态最大化按钮中心：**`9`（`HTMAXBUTTON`）**（保持原生唤出 Win11 Snap Layouts 的前提条件）。
  - **工程细节备忘**：返回 `HTMAXBUTTON (9)` 后，Windows 对按钮点击发送 `WM_NCLBUTTONDOWN`/`WM_NCLBUTTONUP` 而非 Qt 普通鼠标事件，须在 `nativeEvent` 中吞掉 `WM_NCLBUTTONDOWN(HTMAXBUTTON)` 防止系统绘制传统按钮，并在 `WM_NCLBUTTONUP(HTMAXBUTTON)` 切换最大化/还原。

<a id="verification-b"></a>
## 4. 验证 B：Per-Monitor V2 `PassThrough`、预热 Overlay 与 1px 零偏移

### 4.1 DPI 策略与屏幕枚举

- `SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)` 返回 `true` 且 `AreDpiAwarenessContextsEqual` 确认为活跃状态。
- `QGuiApplication.setHighDpiScaleFactorRoundingPolicy(PassThrough)` 生效；Qt `QScreen` 报告 `dpr = 1.5`、`logical_geometry = (0, 0, 2560, 1440)`，未对 150% 做整数取整。
- 预热 `MonitorOverlayWindow` 物理边界 `GetWindowRect` 与主屏 `[0, 0, 3840, 2160]` 0px 误差一致。

### 4.2 4K @ 150% 渲染管线耗时（预热 `MonitorOverlayWindow`）

本会话执行终端位于 Windows 隔离的非活动桌面（详见[第 6 节](#not-run)），交互桌面全屏 `mss`/`BitBlt` 实测记为 `not-run`；但 4K（`3840×2160` BGRA，约 33.2 MB/帧）`QImage → QPixmap(dpr=1.5) → 预热 MonitorOverlayWindow 重绘` 全程在真实 Win11 HWND 上完成 1 次冷启动 + 10 次热态压测：

| 阶段指标（4K `3840×2160` @ 150%） | 冷态（ms） | 热态 Min（ms） | 热态 P50（ms） | 热态 P95（ms） | 热态 Max（ms） | 热态 Mean（ms） |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `QImage → QPixmap + setDevicePixelRatio(1.5)` | `3.271` | `3.084` | `3.486` | `3.786` | `3.786` | `3.433` |
| 预热 `MonitorOverlayWindow` `show + repaint` | `18.226` | `11.404` | `15.038` | `19.451` | `19.451` | `15.120` |
| **合计（不含桌面 `BitBlt` 抓屏）** | **`21.497`** | **`14.744`** | **`18.666`** | **`23.014`** | **`23.014`** | **`18.553`** |

> 距 `<120ms` 红线剩余约 `97–101ms`（正常交互桌面 GDI `BitBlt`/`mss` 4K 抓取预算为 `15–35ms`）。另实测到 `mss 10.2.0` 已弃用 `mss.mss()`，MVP-1 须统一调用 `mss.MSS()`，且自研 Win32 调用须使用独立 `ctypes.WinDLL(...)` 实例避免与第三方库共享 `ctypes.windll` 原型冲突。

### 4.3 4K @ 150% 1px 棋盘格物理像素 0 偏移校验

在主屏奇数逻辑偏移 `(201, 151)`（物理边界 `[302, 226, 542, 466]`，`240×240` 物理像素 = `160×160` 逻辑像素）放置合成测试窗，绘制严格 1 物理像素黑白棋盘格并在四角放置 1px 纯色标记（红/绿/蓝/黄）：

| 校验环节 | 采样方式 | 逐像素精确匹配 | 4 角 1px RGB 标记 | `+1px` 移位匹配率 | 结论 |
| :--- | :--- | :---: | :---: | :---: | :---: |
| **阶段 1：目标测试窗直采** | `PrintWindow(PW_RENDERFULLCONTENT)` | `57,600 / 57,600` (`100.000%`) | 4/4 全匹配 | `0.000%` | **0 偏移、无缩放模糊** |
| **阶段 2：4K 预热 Overlay 回放** | 合成至 `3840×2160` 帧并经 `MonitorOverlayWindow(dpr=1.5)` 绘制后再 `PrintWindow` 读回 `[302,226,542,466]` | `57,600 / 57,600` (`100.000%`) | 4/4 全匹配 | `0.000%` | **1:1 点对点零偏移** |

### 4.4 多屏混合 HiDPI（150% + 负坐标 100%）纯 Python 单测覆盖

[test_poc_1_hidpi_math.py](../../tests/unit/test_poc_1_hidpi_math.py) 直接复用探针内的坐标与窗口算法，在零 Qt/零 GPU 环境下覆盖 7 组断言（全部通过）：

- 左置负 X 副屏 `1080P @ 100%`（`[-1920, 0) × [0, 1080)`）+ 主屏 `4K @ 150%`（`[0, 3840) × [0, 2160)`）及 `175%` 非整数屏的物理↔单屏逻辑双向变换 0 像素漂移；
- 跨屏接缝选区 `[-300, 120, 600, 720)` 切片拼接（左屏 300px + 主屏 600px，零重叠、零缝隙）；
- `WM_NCHITTEST` `lParam` 有符号 16 位解包（规避左置负坐标被无符号截断为 `63616` 的经典缺陷）；
- `WM_NCCALCSIZE` 常规态/最大化态/负坐标左屏最大化及自动隐藏任务栏 2px 留边；
- 全部 11 个 `wield.sdk` `ToolManifest`（8 个固定独立工具 + 3 个 `dock_only` 模块）的 AUMID 规范校验与非法输入拦截。

<a id="verification-c"></a>
## 5. 验证 C：纯 `comtypes` `.lnk` 与窗口 `PKEY_AppUserModel_ID`

完全不引入 `pywin32`（运行时校验 `win32com`/`pythoncom`/`pywintypes` 均未加载），使用 `comtypes 1.5.0` 定义 `IShellLinkW`、`IPersistFile`、`IPropertyStore` 及 24 字节 x64 `PROPVARIANT`（统一以 `ole32.CoTaskMemAlloc` 分配 UTF-16LE 字符串并在 `finally` 中调用 `ole32.PropVariantClear` 释放）：

| 校验项 | 接口与写入顺序 | 实测 `HRESULT` | 回读一致性 |
| :--- | :--- | :---: | :---: |
| **进程级 AUMID**（L2 独立进程） | `SetCurrentProcessExplicitAppUserModelID("Wield.App.MainDock")` → `GetCurrentProcessExplicitAppUserModelID` | 写 `0x00000000` / 读 `0x00000000` | `Wield.App.MainDock` 精确匹配 |
| **临时 `.lnk` 快捷方式写入与双通道回读** | `IShellLinkW` + `IPropertyStore`（先 `RelaunchCommand` / `RelaunchDisplayNameResource` / `RelaunchIconResource`，后 `PKEY_AppUserModel_ID` + `Commit()`）+ `IPersistFile::Save` | `SHGetPropertyStoreFromParsingName`: `0x00000000` | `IPersistFile::Load` 与 `SHGetPropertyStoreFromParsingName` 均精确回读 `Wield.Tool.MediaForge` 及 `Relaunch*` |
| **同进程双顶层 Qt 窗独立 AUMID** | 对 `win_tool` 与 `win_dock` 分别调 `SHGetPropertyStoreForWindow`，严格按 `Relaunch*` → `PKEY_AppUserModel_ID` → `Commit()` 写入，独立句柄回读后以 `VT_EMPTY` 清理 | 两窗写入与回读均 `0x00000000` | `win_tool` 回读 `Wield.Tool.MediaForge`，`win_dock` 回读 `Wield.App.MainDock`（同进程双分组互不干扰） |

**结论**：纯 `comtypes` 实现仅约 150 行类型清晰的代码即稳定达成全部需求，**不启用 `pywin32` 备选预案**，维持全栈零 LGPL `adodbapi` 依赖。

<a id="not-run"></a>
## 6. 诚实 `not-run` 项与硬件/桌面边界说明

以下两项因当前执行环境边界未在本次运行中实测，已明确标记为 `not-run`，绝不冒充已验证通过：

1. **`interactive_desktop_mss_bitblt_capture`（`not-run`）**：自动化执行终端运行于隔离的非活动 Windows 桌面（`on_active_input_desktop = false`），Windows 操作系统在非活动桌面上禁止 `BitBlt` 读取全屏 `GetDC(NULL)`（`mss 10.2.0` 返回 `ScreenShotError: BitBlt`）。在开发者真实交互桌面（`Default`）运行同一命令 `uv run --no-project probes/poc_1_frameless_hidpi_aumid.py --json` 时，探针会自动切换至全屏 `mss.MSS()` + GDI `BitBlt` 实测分支并输出冷/热 P50/P95/Max 完整耗时。
2. **`physical_dual_mixed_dpi_visual_check`（`not-run`）**：本机仅接入 1 台活动物理显示器（`3840×2160 @ 150%`），缺少第二台物理 `100%` 显示器，因此“物理双屏 `150% + 100%` 真机跨屏拖窗/截图视觉观感”及“真人悬停最大化按钮触发 Win11 Snap Layouts 浮层观感”未做人工目视验证；对应的跨屏负坐标数学变换与拼接逻辑已由 `tests/unit/test_poc_1_hidpi_math.py` 完整覆盖，真机双屏体验待 MVP-1 界面落地后由用户实机确认。
