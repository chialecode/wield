# POC-2 量化验证报告：零 WebView Block-Sealed 流式渲染 + ziamath SVG + 60fps 滚动压测（2026-12-06）

> **文档角色**：Wield `POC-2`（GitHub Issue #5）正式业务编码前量化风险探针实证报告，对应[交付路线与验收：POC-2](../delivery/roadmap.md#poc) 与[系统架构：零 WebView 原生 GUI](../design/architecture.md#gui)。本文为时点实测存档（`2026-12-06`，UTC+8），不改变长期架构正本；为避免与并行 POC PR 冲突，本 PR 不修改 `docs/delivery/roadmap.md`。

<a id="summary"></a>
## 1. 结论摘要与红线核对

**总体结论**：**PASS（全部 3 项核心验证在 4K @ 160Hz Windows 11 真机桌面连续 3 轮与 `offscreen` 安静无头模式下 100% 通过）**；同时在实机像素级核验中提前捕获并规避了 **3 项极具破坏力的上游与 Qt 6.12 工程陷阱**（`ziamath.config.svg2=True` 导致 `QSvgRenderer` 静默渲染 0 像素、`latex2mathml` 6 类 AMS/mathtools 宏边界与 XML 裸 `&` 报错、Qt 6.12 `windows11` 样式下对 280+ 块级对话流挂 QSS 带来 ~2× 绘制与 ~50 MB 内存税）。

| 验证项 | 量化通过红线 | 4K @ 160Hz Win11 真机实测（3 轮范围 / 中位代表轮） | 安静 `offscreen` 实测 | 判定 |
| :--- | :--- | :--- | :--- | :---: |
| **零 WebView & 合规** | 物理零 `QtWebEngine*` / `QtWebView` / GPL 强传染库 | `zero_webview_verified = true`；仅 `PySide6-Essentials 6.12.1`（LGPLv3）+ MIT/BSD 绿灯依赖 | `zero_webview_verified = true` | **PASS** |
| **验证 A：100 tok/s Block-Sealed 流式渲染** | UI 线程 CPU `< 5.0%`、已封存块零重解析、划选与焦点不丢失 | **UI 线程 CPU `2.95%–3.76%`（代表轮 `3.23%`）**；有效速率 `99.9–100.0 tok/s`（1,163 tokens，247 次 33ms 批刷新，单次 avg `0.89 ms` / P95 `2.46 ms`）；已封存块重解析 **`0`**；代码块划选与焦点保持 **`124/124 (100%)`**；用户上滚解除粘性跟随且结尾不抢滚动条 | UI 线程 CPU **`2.69%`**；单次 avg `0.50 ms`；重解析 **`0`**；划选与焦点 **`100%`** | **PASS** |
| **验证 B：`ziamath` + `latex2mathml` 暗/亮色 HiDPI SVG** | 后台 `QThreadPool` 异步编译暗/亮双色公式锐利无异常；覆盖不足时实证 ~50 行宏规整器与安全降级徽章 | 设 `ziamath.config.svg2 = False` 后，裸引擎正向通过率 **`12/18 (66.7%)`** → 前置 ~50 行宏规整器 + MathML 清洗后升至 **`18/18 (100.0%)`**（`1.5×` DPR 暗色均亮 `~243.0` / 亮色均亮 `~26.0`）；3 项异常与 CJK 边界 **`3/3 (100%)`** 安全降级零崩溃；行内 `QTextDocument` `math://` 嵌入 `true`；冷编译 avg `44.3 ms`（4 线程并发 42 项总耗时 `524 ms`），热 LRU 缓存命中 **`0.0062 ms`** | `12/18 -> 18/18 (100.0%)`；负向安全降级 `3/3`；热缓存 **`0.0049 ms`** | **PASS** |
| **验证 C：80 轮窗口化对话滚动压测** | 80 轮丰富对话滚动稳定 **`>= 60 fps`**，合理内存占用 | 80 轮（**282 个原生 Qt 块控件**：80 用户气泡 + 80 段落 + 40 代码块 + 40 `<think>` + 26 公式 + 16 表格），240 帧双向连续滚动：**avg `127.6–144.8 fps`（代表轮 `144.8 fps`）**，**P95 `97.5–108.9 fps`（代表轮 `108.9 fps`）**，**`0/240` 帧超 `16.67 ms`**（max `10.90–13.24 ms`），真实 `QEvent.Paint` `240/240`；进程总 RSS **`137.8 MB`**（80 轮增量仅 **`+19.2 MB`**） | **avg `233.0 fps`** / **P95 `143.3 fps`** / `0` 丢帧；RSS **`99.5 MB`**（增量 **`+14.4 MB`**） | **PASS** |

<a id="environment"></a>
## 2. 实测环境、可复现入口与依赖许可审计

### 2.1 真机测试平台与复现命令

- **操作系统与硬件**：`Windows 11 (10.0.26300)`；`14C / 20T` 桌面处理器（Intel Core i5-14600K），`64 GB` 内存，`NVIDIA GeForce RTX 4070 SUPER`。
- **真实显示器配置**：4K 物理分辨率 `3840×2160` @ **`150%` DPI 缩放**（逻辑 `2560×1440`，`DPR = 1.5`，`PassThrough` 策略），刷新率 **`160.001 Hz`**。
- **可复现探针与单元测试**：
  - 独立探针脚本：[poc_2_streaming_markdown_ziamath.py](../../probes/poc_2_streaming_markdown_ziamath.py)（PEP 723 内联依赖，零触碰主工作区 `pyproject.toml`/`uv.lock`）；
  - 纯 Python 离线单元测试：[test_poc_2_block_sealed.py](../../tests/unit/test_poc_2_block_sealed.py)（11 项用例，零 Qt / 零重依赖，兼容 `ubuntu-24.04` CI）。
- **复现命令**：
  - 真机桌面模式：`uv run --no-project probes/poc_2_streaming_markdown_ziamath.py --json`
  - 安静无头模式：`uv run --no-project probes/poc_2_streaming_markdown_ziamath.py --offscreen --json`

### 2.2 探针依赖版本与 MIT 许可审计快照（2026-12-06）

| 包名 | 实测锁定版本 | 核实开源许可 | 归类与说明 |
| :--- | :---: | :--- | :--- |
| `PySide6-Essentials` | `6.12.1` | `LGPL-3.0-only`（动态加载） | 黄灯合规；内置 `QtSvg`（`QSvgRenderer`），不含 `QtWebEngine*` 与 GPL `QtCharts`/`QtGraphs` |
| `shiboken6` | `6.12.1` | `LGPL-3.0-only`（动态加载） | 黄灯合规；`PySide6-Essentials` 配套运行时 |
| `markdown-it-py` (+ `mdurl`) | `4.3.0` | `MIT` | 绿灯；CommonMark + GFM 表格解析 |
| `Pygments` | `2.21.0` | `BSD-2-Clause` | 绿灯；代码块封存后后台 `QThreadPool` 词法着色 |
| `ziamath` (+ `ziafont`) | `0.13` / `0.11` | `MIT` | 绿灯；内置 STIXTwoMath 字体，零 TeX 发行版输出纯 SVG 路径 |
| `latex2mathml` | `3.81.1` | `MIT` | 绿灯；LaTeX → MathML 转换 |
| `psutil` | `7.2.2` | `BSD-3-Clause` | 绿灯；RSS 内存与进程 CPU 采样 |

<a id="verification-a"></a>
## 3. 验证 A：Block-Sealed + 33ms 节流 100 tok/s 流式渲染压测

### 3.1 管线实现与测量方法

- **状态机与节流**：`StreamingBlockSplitter` 在增量输入流中识别 ATX 标题（换行即封存）、段落、围栏代码块（`` ``` `` / `~~~`，内部免疫 `$$` 与 `<think>` 误触发）、`<think>...</think>`（含跨 chunk 截断与无换行紧接正文）、块公式（`$$...$$` / `\[...\]`）与 GFM 表格；`FrameThrottledCoalescer` 按 `33 ms`（30fps）或 `>= 512 chars` 聚合批刷新。
- **异步下沉**：代码块封存瞬间向 `QThreadPool` 提交 `Pygments` 词法分析，回主线程通过独立 `QTextCursor(doc)` 一次性着色（不触碰交互选区）；块公式与含行内公式的封存段落均在 `QThreadPool` 中完成 `ziamath` 编译与 `QSvgRenderer → QImage` 光栅化，主线程仅执行 `<0.05 ms` 的 `QPixmap.fromImage`。
- **CPU 测量口径**：使用 Python 标准库 `time.thread_time()`（Windows 底层直调 `GetThreadTimes` 统计 UI 主线程精确 user + kernel CPU 时间）除以总墙钟时间，并同步对照 `psutil.Process.cpu_times()` 单核占比与全机（20 逻辑核）占比。

### 3.2 真机连续 3 轮与无头对比数据

| 运行批次 | QPA 平台 / DPR | 有效速率（1,163 tok） | 33ms 批刷新耗时（avg / P95 / max） | **UI 主线程 CPU**（红线 `<5%`） | 进程 CPU（单核 / 20核） | 封存块重解析 | 封存后重绘事件 | 划选 & 焦点保持（选后流 567+ tok） |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **真机第 1 轮** | `windows` / `1.5×` | `99.9 tok/s` | `0.81 / 2.27 / 10.53 ms` | **`2.95%`** | `4.1% / 0.21%` | **`0`** | `16`（13 块） | **`100%`（True / True）** |
| **真机第 2 轮（代表轮）** | `windows` / `1.5×` | `100.0 tok/s` | `0.89 / 2.46 / 15.85 ms` | **`3.23%`** | `4.3% / 0.22%` | **`0`** | `15`（13 块） | **`124/124`（True / True）** |
| **真机第 3 轮** | `windows` / `1.5×` | `100.0 tok/s` | `0.84 / 2.48 / 12.43 ms` | **`3.76%`** | `4.9% / 0.25%` | **`0`** | `15`（13 块） | **`100%`（True / True）** |
| **安静无头模式** | `offscreen` / `1.0×` | `100.0 tok/s` | `0.50 / 1.90 / 3.34 ms` | **`2.69%`** | `3.6% / 0.18%` | **`0`** | `22`（13 块） | **`100%`（True / True）** |

- **粘性滚动与划选实证**：首个 35 行 Python 代码块封存瞬间，探针在其只读 `QPlainTextEdit` 内聚焦并划选 72 个字符，同时模拟用户上滚脱离底部 `24px` 阈值。随后 567 个 Token 继续流入下方公式、JSON 代码块、GFM 表格与尾段：全部 124 次刷新周期中，选区起止锚点与文本 **100% 保持不变**、焦点 **100% 保持不丢**、且滚动条保持在用户阅读位置未被抢回底部。

<a id="verification-b"></a>
## 4. 验证 B：`ziamath` + `latex2mathml` 暗/亮色 SVG 与边界实测

### 4.1 关键上游陷阱 1：`ziamath.config.svg2 = False` 为 Qt `QSvgRenderer` 强制前置条件

在默认配置 `ziamath.config.svg2 = True` 下，`ziamath 0.13` 使用 SVG 2 的 `<symbol id="STIXTwoMathRegular_..."/>` 与 `<use href="#..."/>` 复用字形。实机像素审计发现：

- `QtSvg.QSvgRenderer(svg_bytes).isValid()` 返回 **`True`**（无任何报错或告警）；
- 但 `QSvgRenderer.render(painter)` 实际绘制出的非透明可见像素数为 **`0`**（整张公式完全空白隐形！原因是 Qt 6.12 `QtSvg` 面向 SVG 1.2 Tiny + 部分 SVG 2，未完整支持 `<symbol>` + 无命名空间 `<use href>`）；
- 开启 **`ziamath.config.svg2 = False`** 后，`ziamath` 将全部字形扁平化为标准 SVG 1.1 `<path d="..."/>`（体积反而略小，如 2×2 矩阵由 6,641 B 降至 5,894 B），`QSvgRenderer` 在 4K `1.5×` DPR 下精确输出暗色（`#F3F3F3`，实测平均亮度 `242.8–243.1`）与亮色（`#1A1A1A`，实测平均亮度 `25.8–26.1`）锐利矢量字形。

### 4.2 21 项公式兼容性矩阵与 ~50 行宏规整器实证（代表轮数据）

在 4 线程 `QThreadPool` 并发编译 21 项公式 × 暗/亮双色（42 项任务，批量墙钟 `524.36 ms`，冷编译 avg `44.34 ms` / P95 `93.98 ms`，512 条 LRU 热命中 avg **`0.0062 ms`** / P95 `0.0102 ms`）：

| 分组 | 用例名 | 裸 `latex2mathml` | 规整后 + 像素核验 | 暗/亮可见像素（`1.5×` DPR） | 触发规整规则或原始边界原因 |
| :--- | :--- | :---: | :---: | :---: | :--- |
| **核心 12 项** | `inline_energy` / `inline_alpha_beta` | PASS | **PASS** | `494` / `668 px` | 无；行内 `QTextDocument` `math://` 资源嵌入成功 |
| **核心 12 项** | `quadratic_frac_sqrt` / `sum_squares` / `gaussian_integral` / `limit_sinc` | PASS | **PASS** | `1649–3384 px` | 分式、根号、求和、反常积分、极限原生支持 |
| **核心 12 项** | `bmatrix_2x2` / `pmatrix_det` / `cases_piecewise` | PASS | **PASS** | `1343–2064 px` | 矩阵方/圆括号与分段函数原生支持 |
| **核心 12 项** | `text_mathbb_mathcal` / `scaled_dot_attention` / `aligned_gradient` | PASS | **PASS** | `2283–4844 px` | `\text{}`、`\mathbb{}`、`\mathcal{}`、多行 `aligned` 原生支持 |
| **扩展宏 6 项** | `ext_dcases`（`\begin{dcases}`） | **FAIL** | **PASS** | `2292 px` | 裸引擎报 XML `ParseError`；`dcases_to_cases` 修复 |
| **扩展宏 6 项** | `ext_rcases`（`\begin{rcases}`） | **FAIL** | **PASS** | `1615 px` | 裸引擎静默丢失右花括号；`rcases_to_right_brace_matrix` 修复 |
| **扩展宏 6 项** | `ext_bmatrix_star`（`\begin{bmatrix*}[r]`） | **FAIL** | **PASS** | `1580 px` | 裸引擎静默丢失 `[ ]` 括号；`starred_matrix_to_standard` 修复 |
| **扩展宏 6 项** | `ext_flalign_star`（`\begin{flalign*}`） | **FAIL** | **PASS** | `1279 px` | 裸引擎报 XML `ParseError`；`flalign_to_align_star` 修复 |
| **扩展宏 6 项** | `ext_text_escaped_amp`（`\text{100\% accuracy \& a\_b}`） | **FAIL** | **PASS** | `2150 px` | 裸引擎在 `<mtext>` 漏转义裸 `&` 致 `ParseError`；`unescape_text_percent_underscore` + `sanitize_mathml_xml` 修复 |
| **扩展宏 6 项** | `ext_nicefrac_dd`（`\nicefrac` + `\dd`） | **FAIL** | **PASS** | `1612 px` | 裸引擎把 `\nicefrac` 透传进 `<mi>`；`nicefrac_to_frac` + `dd_to_mathrm_d`（保护 `\ddots`）修复 |
| **负向 3 项** | `neg_unclosed_frac` / `neg_unclosed_matrix` | 安全报错 | **安全降级** | `0 px`（等宽徽章） | `NoAvailableTokensError` / `MissingEndError`，零崩溃 |
| **负向 3 项** | `neg_cjk_in_text`（`\text{损失函数}`） | 缺字形风险 | **安全降级** | `0 px`（等宽徽章） | `STIXTwoMath` 不含 CJK 字形会出 `.notdef` 豆腐块；检出 `cjk_notdef_in_stix_math_font` 主动降级 |

- **备选预案定案**：实测证明**必须正式启用** [交付路线与验收：POC-2](../delivery/roadmap.md#poc) 预设的 **~50 行正则宏规整器 + MathML XML `&` 清洗 + 等宽徽章兜底**方案，正向兼容覆盖率从 `66.7%` 提升至 **`100.0%`**。对于公式内嵌中文（`\text{中文}`），因 `STIXTwoMath` 无 CJK 字形且 `ziafont` 不宜直读 Windows `.ttc` 集合，MVP-2 默认降级为可复制等宽徽章（或在 V1 做 CJK 片段拆分回落系统字体）。

<a id="verification-c"></a>
## 5. 验证 C：80 轮窗口化滚动帧率与内存压测

### 5.1 场景构成与测量口径

- **窗口规模**：在 `1120×760` 逻辑像素（4K `1.5×` DPR 下为 `1680×1140` 物理像素）原生 `QScrollArea` 中完整挂载 **80 轮丰富对话**，共 **282 个真实原生 Qt 控件**（80 用户气泡 + 80 助手富文本段 + 40 `Pygments` 高亮代码块 + 40 可折叠 `<think>` 卡片 + 26 已编译 HiDPI `ziamath` 公式卡片 + 16 GFM 表格），总滚动行程 `16,172 px`。
- **帧率测量方式**：热身 10 帧并完成一次 GC 后，执行 **240 帧双向连续平滑滚动**（`0 → max → 0`），每帧更新滚动位置后调用同步 `container.repaint()` + `QApplication.processEvents()`，通过事件过滤器实证全部 `240/240` 帧均完成真实 `QEvent.Type.Paint`，按真实墙钟帧间隔 `1000 / dt_ms` 计算平均帧率与 P95 帧率，并统计超过 `16.67 ms`（60fps 预算）的丢帧数。

### 5.2 真机与无头实测数据

| 运行模式 / 批次 | QPA 平台 | 282 控件构建耗时 | 平均帧耗时 / P95 / Max | **平均帧率** | **P95 帧率**（红线 `>=60`） | 超 `16.67ms` 丢帧 | 真实 `Paint` 计数 | 总 RSS / 80 轮增量 |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **真机第 1 轮（4K 160Hz）** | `windows` | `~275 ms` | `7.39 / 9.63 / 10.90 ms` | **`135.4 fps`** | **`103.9 fps`** | **`0 / 240`** | `240 / 240` | `138.0 MB` / **`+18.7 MB`** |
| **真机第 2 轮（代表轮）** | `windows` | `277.2 ms` | `6.91 / 9.18 / 11.09 ms` | **`144.8 fps`** | **`108.9 fps`** | **`0 / 240`** | `240 / 240` | `137.8 MB` / **`+19.2 MB`** |
| **真机第 3 轮（4K 160Hz）** | `windows` | `~275 ms` | `7.84 / 10.25 / 13.24 ms` | **`127.6 fps`** | **`97.5 fps`** | **`0 / 240`** | `240 / 240` | `137.5 MB` / **`+19.0 MB`** |
| **安静无头模式** | `offscreen` | `~220 ms` | `4.29 / 6.98 / 11.74 ms` | **`233.0 fps`** | **`143.3 fps`** | **`0 / 240`** | `240 / 240` | `99.5 MB` / **`+14.4 MB`** |

<a id="architecture-takeaways"></a>
## 6. 对 MVP-1 / MVP-2 正式工程落地的 4 条硬约束结论

本次 POC-2 调优过程直接产出了 4 条必须写入 MVP-1 / MVP-2 `ui_kit/markdown` 实现的实证工程铁律：

1. **热路径对话流画布禁用大范围后代 QSS，改用原生 `QPalette` + `QFont` + `QFrame`**：在 Qt 6.12 `windows11` 样式下，对包含 282 个控件的对话流容器挂接全局 QSS 会为全部子控件套上 `QStyleSheetStyle` 代理，实测使 100 tok/s UI 线程 CPU 从 `2.95%–3.76%` 升至 `4.43%–4.57%`、总 RSS 增加 **~50 MB**（`138 MB → 188 MB`）且 80 轮增量由 `+19 MB` 增至 `+28–30 MB`。MVP-1 的 `WieldTheme` 应保持“外围静态壳层用一次性编译 QSS，高频对话块流用令牌驱动的原生 `QPalette`/`QFont`”分层策略。
2. **对话流容器与已封存块强制开启 `Qt.WidgetAttribute.WA_StaticContents`**：未开启时，Active Tail 在底部增长会触发 Qt 对上方已封存块的全量重绘（实测 `100–117` 次）；开启后已封存块重绘骤降至 `15–16` 次（接近 1 次/块），直接消除流式闪烁并显著降低 4K 软栅格 CPU 开销。
3. **只读块控件必设 `setUndoRedoEnabled(False)`，代码块默认 `LineWrapMode.NoWrap` 并按步长阶梯增高**：流式期间以 8 行阶梯更新高度、封存瞬间吸附精确行高，将 35 行代码块的 `QScrollArea` 布局重算缩减 ~8×；后台 `QThreadPool` 词法完成后通过独立 `QTextCursor(doc)` 着色，确保不破坏用户划选焦点。
4. **`ziamath` 生产接入三件套**：初始化强制锁定 `ziamath.config.svg2 = False`；前置 ~50 行 AMS/mathtools 宏规整器 + MathML XML 裸 `&` 清洗；检测未闭合语法、透传未知宏与公式内 CJK 字符并零崩溃降级为可复制等宽徽章，同时用 512 条 LRU 缓存复现 `~6 µs` 热命中与 `QPixmap` 缓存实现 4K 百帧滚动。
