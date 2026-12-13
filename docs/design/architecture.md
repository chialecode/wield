# Wield 纯 Python 技术架构与选型调研方案（v1.0）

> **文档角色**：Wield 正式技术架构总蓝图（`docs/design/architecture.md`，整合 GUI/Windows 平台、本地 AI 网关/显存仲裁、多媒体/OCR/ASR/翻译引擎、多进程/打包/工程规范四路调研，并完成全链路口径拉齐；视觉与交互令牌正本见[界面规范](../ui.md)，决策台账见[有效决定](../decisions.md)）  
> **上游产品基线**：严格对齐[产品需求正本](../requirements.md)全部 11 项已拍板决策（[DEC-007～DEC-017](../decisions.md#product-decisions)）  
> **核心硬约束**：**MIT License**（与第三方 Apache-2.0 / MIT / BSD / ISC / LGPLv3 动态加载 / MPL-2.0 完全兼容，零 GPL/AGPL 强传染）｜**Python-First + 绝对零 WebView**｜**Windows 10/11 + NVIDIA CUDA 独显优先**（兼容无独显降级，接口预留 macOS Apple Silicon）｜**效率坞（Dock）非启动器**｜**官方固定选择性独立运行清单**｜**瘦核心（~100MB 级）官方源直连按需拉取 + 跨工具共享模型资产**

---

<a id="baseline"></a>
## 一、已锁定基线约束、架构原则与跨模块口径拉齐

### 1.1 11 项已拍板产品基线锚定

| 编号 | 决策维度 | 已锁定基线 | 直接架构约束 |
| :---: | :--- | :--- | :--- |
| **1** | **平台与硬件基线** | Windows 10/11 + NVIDIA 独显优先（兼容 CPU/DirectML 降级）；远期适配 macOS Apple Silicon | 优先深度打磨 Win32/DWM/CUDA/NVENC/WASAPI；全站系统调用收敛至 `PlatformBackend` 与 `HardwareTelemetryProvider` 抽象层 |
| **2** | **品牌与产品心智** | 深度效率坞（`Wield Integrated Extensible Local Dock`），**明确不做 uTools/Raycast 快速启动器** | 交互重心为 Main Dock + 托盘 Quick Access + 模块专属全局热键 + 剪贴板总线；不做全局搜索启动器或鼠标超级面板 |
| **3** | **技术栈与 UI 红线** | `Python-First` + **绝对零 WebView**；允许挂载标准原生算力底座（FFmpeg/llama.cpp/CTranslate2/ONNX） | 物理剔除 `QtWebEngine`/`WebView2`；100% 纯原生 `PySide6-Essentials` (Qt Widgets) 实现现代质感与流式富文本 |
| **4** | **选择性独立运行** | **官方固定不可自定义清单** + 体验级同底座独立；管理型模块仅内嵌主 Dock | 静态只读 `ToolManifest` 固化 4 态运行模式，不提供“自定义独立开关”；单安装多入口 + 三态网关协同自举 |
| **5** | **分发形态与模型共用** | 瘦核心（~100MB 级）按需从外部网站拉取引擎与模型；跨工具共用单份模型，支持本地目录挂载 | 放弃 PyInstaller/Nuitka 冻结，采用 `python-build-standalone + uv.exe + 隔离 Component Venvs` 与 Unified Model Registry |
| **6** | **本地 LLM 托管节奏** | **6A**：MVP 聚合云端 + 外接 Ollama/LM Studio + 托管轻量 OCR/ASR；V1 内置下载与原生 GGUF 自托管 | MVP 稳定网关与外部卸载联动；V1 按需拉取并托管官方预编译 `llama-server` 子进程（禁用 `llama-cpp-python`） |
| **7** | **网关协议与暴露面** | **7A**：MVP 聚焦 OpenAI 兼容 + `127.0.0.1`；V1 补齐 Anthropic `/v1/messages`、虚拟 Key、无头 CLI、LAN/CORS 开关 | 自研轻量 `FastAPI + Uvicorn + HTTPX` 网关；同协议零拷贝透传 + V1 双向状态机转译；开启 LAN 时强绑 Bearer 虚拟 Key |
| **8** | **隐私与显存仲裁** | **8A**：弹性混合路由 + 无感 Auto-Evict + 状态栏一键纯离线隐私锁 | 零 CUDA 控制面 + `Process-per-Runtime-Slot` + Per-Slot Windows Job Object 确定性释显存 + `OfflineGuardedTransport` 传输层硬阻断 |
| **9** | **分步 MVP 发力重心** | **[DEC-022](../decisions.md#dec-022) / [DEC-023](../decisions.md#dec-023) 重排（替代 [DEC-015](../decisions.md#dec-015) 排序）**：MVP-1 5 区原生壳 + 字幕工坊（普通话离线 ASR + `mpv.exe` 跳转浏览）+ `model_hub`；MVP-2 视觉 AI + 现代小丸 + 完整大模型工作台 + 剪贴板 + NSIS 安装版；V1 补齐听写/内录与拆离直达 | 严格按 MVP-1 → MVP-2 → V1 → V2 控范围交付，完整保留全部原需求与验收场景，确保每期产出可独立验收的真实生产力 |
| **10** | **范围与扩展基调** | 服务自用与小范围日常高频痛点，务实分期、保留扩展性 | `uv` Workspace 三包精简分层 + 低样板 `@action_hook`（V1）/ `WieldTool`（V2）扩展契约 |
| **11** | **开源协议红线** | 锁定 **MIT License**（与第三方 Apache-2.0 / MIT / BSD / ISC / LGPLv3 动态加载 / MPL-2.0 完全兼容） | 全栈零 GPL/AGPL 强传染库；组合分发保留第三方版权与 Apache-2.0 NOTICE；LGPLv3 (`PySide6-Essentials`) 保持标准目录动态替换；GPL 编码器 FFmpeg 通过按需下载独立 CLI 进程边界隔离 |

### 1.2 六大架构刚性原则

1. **绝对零 WebView（Zero WebView）**：通过仅依赖 `PySide6-Essentials` 与 CI 静态 import 黑名单，从依赖树物理根除 `QtWebEngine`/`QtWebView`/`pywebview`，杜绝多进程 Chromium 内存膨胀。
2. **MIT License 零传染防线**：Wield 本项目采用 **MIT License**（与第三方 Apache-2.0 / MIT / BSD / ISC / LGPLv3 动态加载 / MPL-2.0 均完全兼容）；全栈严禁任何 GPLv3/AGPLv3 Python 绑定（`PyQt6`、`PySide6-Fluent-Widgets`、`PyMuPDF`、`PyAV` 官方 GPL 轮子、`translators`、`QtCharts`/`QtGraphs`），CI 自动化许可证审计与包名黑名单作为合并硬卡点。
3. **显存单核仲裁与零 CUDA 控制面**：所有本地模型权重（LLM/VLM/OCR/ASR/Embedding/Rerank）严禁在 L0 或 L2 私有加载；L1 网关控制面进程严禁 `import torch`/`onnxruntime`/创建 CUDA Context，全部算力下沉至带独立 Windows Job Object 的子进程槽位。
4. **崩溃不连坐与关窗即净身**：热态微工具（`<200ms` 响应）常驻 L0，重型任务（转码/批量 PDF OCR/离线转字幕）隔离于 L2 独立进程舱，关窗后由操作系统 100% 回收内存与原生缓冲；L1 网关刻意脱离 L0 生命周期，L0 重启不中断外部 IDE 连接。
5. **官方固定选择性独立运行**：由静态 `ToolManifest` 作为全系统唯一真相源驱动 UI 按钮、CLI、`.lnk` 快捷方式、`wield://` URI 与右键菜单，杜绝任意模块无序独立导致显存与配置割裂。
6. **`Python-First` 而非 `Zero-Binary` 边界**：业务逻辑、原生 UI、网关编排与扩展 100% 纯 Python；计算密集型底层（FFmpeg、`llama-server`、ONNX Runtime、CTranslate2、PDFium、`ahocorasick_rs`）以标准化原生库或独立侧车二进制挂载。

### 1.3 跨模块技术口径统一决议（架构拉齐）

针对四份专项技术调研与 PRD 基线间的关键细节差异，本总蓝图做如下一次性拉齐裁决（同步入账[DEC-018](../decisions.md#dec-018)），后续工程实现一律以本节为准：

| 口径项 | 原始分散表述 | 本架构统一裁决（唯一标准） |
| :--- | :--- | :--- |
| **Python 运行时基线** | 3.12 / 3.13 均有提及 | **统一锁定 CPython `3.12.x`**（`python-build-standalone` `install_only_stripped` win-x64）。原因：`PySide6-Essentials`、`onnxruntime-gpu`、`ctranslate2`、`sherpa-onnx`、`PyAudioWPatch`、`rjieba` 在 3.12 下 Windows x64 预编译轮子覆盖最全、零 ABI 踩坑。 |
| **PySide6 版本基线** | 提及 6.8 LTS（至 2029）或 6.12 LTS（至 2031） | **锁定 `PySide6-Essentials >= 6.8.3`，推荐直接锁定当前最新稳定版 `6.12.x`**（Qt 6.12 已于 2026-09 发布）。**特别澄清**：Qt 的 5 年 LTS 补丁维护仅适用于商业许可，LGPLv3 开源分支仅在每半年一个 minor 窗口内获得公开补丁；Wield 通过 `uv.lock` 锁定经验证小版本并按半年周期平稳升级。 |
| **固定独立清单数量口径** | PRD 决策 4 合并语音为 7 项；`tech_04` 拆分为 8 个 `tool_id` | **明确口径为“7 大产品能力 / 8 个静态 `tool_id`”**：PRD 第 4 项“离线转字幕/听写”因运行形态截然不同（实时听写为 `<200ms` L0 热态微工具，离线转字幕为 L2 独立重任务进程），在架构层映射为 `voice_dictation`（L0 `micro_resident`）与 `subtitle_studio`（L2 `detached_and_direct`）两个静态入口，详见 3.4 节对照表。 |
| **L1 默认监听端口** | `tech_02` 为 `11451`；`tech_04` 为 `11480` | **统一锁定默认回环端口 `127.0.0.1:11480`**（若冲突自动分配空闲回环端口，经 `run/gateway.json` 原子发布供各端动态发现）。 |
| **L1 内部实时事件协议** | `tech_02` 为 `WS /internal/events`；`tech_04` 为 `SSE /internal/events` | **统一锁定 `GET /internal/events`（HTTP SSE）+ REST 控制端点**（如 `POST /internal/vram/panic-free`、`POST /internal/privacy-lock`）。SSE 零协议升级开销、天然支持 `Last-Event-ID` 断线重连且由 `httpx` 原生消费，无须额外维护 WebSocket 状态机。 |
| **Windows Job Object 粒度** | `tech_02` 为一槽位一 Job；`tech_04` 简画为 L1 单全局 Job | **统一采用 Per-Slot Job Object 模型**：L1 为每个算力槽位创建独立匿名 Job（均设 `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`），实现单槽位精准驱逐（`TerminateJobObject` 不误杀邻槽）与网关崩溃全树核级清理双重目标；L2 `media_forge` 另持自有 Job Object 管控 `ffmpeg.exe`。 |
| **SQLite 文件拆分策略** | `tech_02` 称 `gateway.db`；`tech_04` 称 `wield.db` | **统一采用“单写主分库 WAL”架构**：`data/gateway.db`（L1 独占写主：资产/槽位/虚拟 Key/日志预算）、`data/workspace.db`（L0 独占写主：会话/剪贴板/术语表/生词本）、`data/rag/<collection>.db`（V1 按知识库分库，L1 托管写主），彻底根治 L0 与 L1 多进程写锁竞争。 |
| **Windows COM/Shell 封装** | `tech_01` 用 `ctypes + comtypes`；`tech_04` 用 `pywin32` | **核心优先纯 `ctypes` + `comtypes`（MIT，~1MB）**覆盖 DWM/热键/剪贴板/PDH/JobObject/UIA/`IShellLinkW`/`IPropertyStore`，省去 ~15MB 且含 LGPL `adodbapi` 隐患的 `pywin32`（若 POC-1 验证 `.lnk` 写 `PROPVARIANT` 确需 `pywin32`，则 CI 强制剔除 `adodbapi`）。 |
| **工作台公式与表格排期** | `tech_01` 建议 MVP-1 上 `ziamath`；PRD 约定 MVP-2 补齐 | **严格对齐 PRD v1.1 基线**：MVP-1 交付 Block-Sealed Markdown/代码高亮/`<think>` 折叠并预留 `MathBlock`/`TableBlock` 降级槽位；**MVP-2** 正式接入 `ziamath + latex2mathml` 与原生表格；**V1** 升级千轮 `VirtualizedBlockViewport`。 |

---

<a id="stack"></a>
## 二、全栈核心技术选型总表

| 技术分层 | 最终锁定选型 | 核实开源协议 | 核心选型理由 | 明确排除项与排除原因 |
| :--- | :--- | :--- | :--- | :--- |
| **基础运行时与打包** | `python-build-standalone` (CPython 3.12 `install_only_stripped`) + 随包 `uv.exe` + 极薄 Rust/C 双启动器 (`wieldw.exe`/`wield.exe`) + 隔离 Component Venvs + **NSIS** (`makensis.exe`，MVP-2 标准安装器) | PSF-2.0 / Apache-2.0 OR MIT / zlib/libpng | 瘦核心安装包 **~90–115MB**（Solid LZMA）；原生支持运行时动态 `uv pip install` CUDA/ONNX/ASR 轮子；PySide6 LGPLv3 天然零摩擦动态替换；大幅降低杀软误报 | `PyInstaller` / `Nuitka`（无法动态装 CUDA 轮子、Nuitka 为 AGPLv3 且 LGPL 替换难自证、Defender 高误报） |
| **原生 GUI 与现代主题** | `PySide6-Essentials` (`6.12.x` / `>=6.8.3` Qt Widgets) + Qt `windows11` 样式 + 自研 `WieldTheme` (Token→QSS) + 自研 `WieldFramelessChrome` (`ctypes` DWM) + `Lucide` SVG | LGPLv3 (动态链接) + 自研 MIT + ISC | 比全量 `PySide6` 瘦身 300–400MB；物理移除 `QtWebEngine`（零 WebView）与 GPL 模块；中文 IME、文本划选与 `QGraphicsView` 最完备 | `PyQt6` (GPLv3)；`PySide6-Fluent-Widgets` (GPLv3)；`QtWebEngine`/Electron（违背零 WebView）；QML（双语言割裂、桌面文本交互弱） |
| **流式富文本、公式与虚拟化** | `markdown-it-py` + `mdit-py-plugins` + `Pygments` + 自研 Block-Sealed 增量引擎 + `ziamath` + `latex2mathml` (MVP-2) + `VirtualizedBlockViewport` (V1) | MIT / BSD-2-Clause | 33ms 帧节流 + 已闭合块冻结零重排抖动；`ziamath` 仅 ~3–5MB 输出暗/亮色矢量 SVG；V1 Fenwick Tree + 分类型控件池支撑 1000+ 轮 `<100MB` 60fps | `matplotlib.mathtext`（~100MB 科学计算巨依赖）；`QStyledItemDelegate` 自绘气泡（跨块选区与按钮交互极脆弱） |
| **Windows 平台与截屏贴图** | Per-Monitor V2 `PassThrough` + 每屏预热 Overlay + `mss`/Win32 `BitBlt` (MVP-1 SDR) + `windows-capture` WGC (V1 HDR/录屏) + `RegisterHotKey` + `AddClipboardFormatListener` + `comtypes` UIA | MIT / Win32 `ctypes` | `<100ms` 冻结唤起，彻底根治混合 HiDPI 偏移；`RegisterHotKey` 豁免 UIPI 零误报；剪贴板强制屏蔽密码管理器隐私格式 | `WH_KEYBOARD_LL` 默认常驻（UIPI 管理员窗失效 + 杀软高误报）；`dxcam`（双显卡 Optimus 易黑屏报错）；单跨屏超大 Overlay（跨屏 DPI 错位） |
| **L1 本地 AI 网关与安全** | 自研 `FastAPI` + `Starlette` + `Uvicorn` + `HTTPX` + `httpx-sse` + `Pydantic v2` + `OfflineGuardedTransport` + `GET /internal/events` (SSE) | MIT / BSD-3-Clause | 空载 RSS **~35–60MB**、冷启动 `<0.5s`、流式透传 `<2ms` 附加延迟；传输层物理锁死纯离线红线；最小可控供应链攻击面 | `LiteLLM`（空载 ~500MB、静默外联价格表、2026 年两次重大 `.pth` 供应链投毒事件） |
| **显存仲裁、探针与本地 LLM** | 零 CUDA 控制面 + `Process-per-Runtime-Slot` + Per-Slot Windows Job Object + `nvidia-ml-py` + 纯 `ctypes` Windows PDH + 纯 Python GGUF v3 解析；V1 托管官方 `llama-server` | MIT / BSD | 100% 确定性归还 WDDM 显存；PDH 攻克 WDDM 下 NVML 进程显存 `N/A` 与 Sysmem 溢出盲区；`llama-server` Day-0 跟进新架构、免编译、含 `libmtmd` VLM 与原生 `/v1/messages` | 同进程 `torch.cuda.empty_cache()`（WDDM 残留 300MB–1.2GB）；`pynvml`（已弃用）；`llama-cpp-python`（Windows CUDA 编译/轮子地狱与上游滞后） |
| **模型下载与共享资产库** | `huggingface_hub`（默认官方源，含 `hf_xet`）+ 可选 `modelscope-hub`（轻量解耦版）+ `HTTPX` 分片下载 + Ollama Blobs / LM Studio 零拷贝只读扫描挂载 | Apache-2.0 / BSD-3-Clause | 默认直连 Hugging Face 官方源断点续传（可选 ModelScope 及用户自定义源/直链 URL）；直接 mmap 读取 Ollama 无后缀 Blob 零磁盘复制；跨工具共用单份文件与活跃热槽位 | 全量 `modelscope` 框架（巨型依赖树膨胀）；强迫复制外部目录权重 |
| **本地 RAG 与 MCP 生态** | `KnowledgeStore` 抽象：V1 `SQLite (WAL) + FTS5 (rjieba 预分词) + sqlite-vec` RRF 混合检索；V2 可选 `LanceDB`；V2 官方 `mcp` SDK (`FastMCP` Streamable HTTP) | MIT / Apache-2.0 | `sqlite-vec` 仅 ~1–2MB，单文件 ACID 强一致、50万切片内毫秒级；`rjieba`（Rust `jieba-rs`）提供 Python 3.12 预编译轮子零 `pkg_resources` 报错且提速 10x+；`/mcp` 同端口复用网关虚拟 Key 与离线隐私锁 | `ChromaDB`（重依赖 + 内存膨胀 + 双写损坏风险）；`FAISS`（无事务与增量删除）；原版 `jieba`（依赖已移除的 `pkg_resources`，Python 3.12 必崩）；旧式双端点 MCP SSE |
| **音视频内嵌播放与工具管理** | `MediaPlayerBackend` 抽象 + 按需下载独立 **`mpv.exe`** 臂长子进程（`--wid=<hwnd>` + Windows Named Pipe JSON IPC `--input-ipc-server` + Windows Job Object `KILL_ON_JOB_CLOSE`）+ `model_hub` 官方源 `.part` 断点校验下载器 | 独立进程臂长隔离免疫 GPL（同 `ffmpeg.exe` 黄灯策略） | 瘦核心增量 0 MB；原生通吃 `.mp4`/`.ts`/`.flv` 直播录播、硬件解码、毫秒级精准 `seek` 与变调倍速；崩溃与显存彻底隔离于子进程，退窗零孤儿 | 进程内 GPL `libmpv`（传染风险 + 崩连坐）；`libvlc`（重插件树 + 录播跳转弱）；`QtMultimedia`（位于黑名单 `PySide6-Addons`）；纯 WMF（缺 `.flv`/`.ts` 解码） |
| **音视频转码与字幕工坊** | 按需下载独立 `ffmpeg` / `ffprobe` (`asyncio` 子进程 + `-progress pipe:1`) + NVIDIA NVENC (`-rc vbr -cq -b:v 0`) + `pysubs2` + `fontTools` + 托管 `fonts.conf` | 进程隔离免疫 GPL；`pysubs2`/`fontTools` MIT | 合法无痛使用 `libx264`/`libx265`/NVENC/`libplacebo`；崩溃隔离；`cwd` 短 ASCII 挂载彻底消灭 Windows ASS 路径转义深坑 | `PyAV` 官方 PyPI wheel（内置 GPL `x264`/`x265` 同进程链接触发强传染） |
| **离线 OCR 与双层 PDF** | `rapidocr` (v3.x, PP-OCRv5/v4 ONNX) + `winrt-Windows.Media.Ocr` 兜底 + `pypdfium2` + `reportlab` (`3 Tr` + `ToUnicode`) + `pikepdf` 无损叠加 + `pypdf` 备选 | Apache-2.0 / MIT / BSD / MPL-2.0 (`pikepdf`) / 隔离区传递 LGPL-2.1 (`Shapely`) | 100% 零 AGPL/GPL 双层可搜索 PDF 链路（不重压原扫描图、CJK 复制零乱码）；摆脱重型 PaddlePaddle/PyTorch；`rapidocr` 传递依赖 `Shapely` 置于隔离 `envs/ocr-*` 满足动态可替换 | `PyMuPDF (fitz)` (AGPLv3)；`Ghostscript` (AGPLv3)；`Poppler`/`pdf2image` (GPL)；`PaddleOCR` 完整框架；非 Apache 实验权重 `RapidOCRLite` |
| **离线 ASR、VAD 与内录** | 统一 `ASREngine` 协议：MVP-1 普通话默认 **`sherpa-onnx`（`SenseVoiceSmall` INT8/FP32，可选 `Paraformer-zh`）** + 强制前置纯 ONNX **`silero-vad`**（CPU）+ 可选零 `av` 的 **`ctranslate2` + `tokenizers`**（Whisper `large-v3-turbo`）+ V1 `PyAudioWPatch` + `scipy` | Apache-2.0 / MIT / BSD-3-Clause（模型权重按需外置下载并标注各自许可） | 普通话直播录播场景 `SenseVoiceSmall` 自带 ITN/标点/时间戳且 CPU 即可超实时秒出；前置 CPU ONNX VAD 零 PyTorch 根治静音幻觉并支撑 SSE 逐段流式推送；彻底绕开 `faster-whisper` 传递 GPL `av` 轮子陷阱；WASAPI 双轨独立采集 + 单调时钟补静音解决停包错位 | 直接依赖安装 `faster-whisper`（强制传递拉入 GPL `av` 轮子与 CPU `onnxruntime`）；裸跑无 VAD Whisper；`soundcard`（NumPy 2 `np.fromstring` 崩溃 + Qt COM 冲突）；重型 PyTorch VAD/Diarization |
| **翻译路由与术语生词** | L1 网关 LLM 主路由 + 纯 `httpx` 原生异步传统 API（DeepL `deepl` / 微软 / 火山 / 腾讯 / 自建）+ `ahocorasick_rs` + SQLite FTS5 + `genanki` + `ECDict` | BSD-3-Clause / MIT / Apache-2.0 | 划词/文档/ASR/字幕四端共享术语表，`O(n)` 词边界命中仅注入 Top-K；内置 PDF 断行拼接与代码变量名拆分；一键导 `.apkg`/Markdown | `translators` (GPLv3 强传染 + 非官方网页抓取易失效与合规风险) |
| **配置、密钥、DB 与跨进程** | `tomllib` + `tomlkit` + `Pydantic v2`；`keyring` 32B 主密钥 + `cryptography` AES-256-GCM `vault.enc`；单写主分库 SQLite WAL + `PRAGMA user_version`；`QLocalServer` + `watchfiles` + `filelock` | PSF / MIT / Apache-2.0 / Unlicense | 信封加密彻底规避 Windows Credential Manager 2,560 字节上限；舍弃 SQLAlchemy/Alembic 省 300ms–1.5s 冷启动；`UserAccessOption` 兼容提权互连 | 明文存储 Key；`Alembic + SQLAlchemy`；`multiprocessing.connection` (`pickle` 安全隐患)；单文件全量 zip 覆盖同步 |

---

<a id="topology"></a>
## 三、L0/L1/L2 多进程拓扑、双平面 IPC 与固定独立运行架构

### 3.1 多进程全景拓扑与 Job Object 归属

Wield 将**热态交互驻留（L0）**、**无头算力单核仲裁（L1）**与**重任务内存隔离（L2）**拆分为清晰的三层多进程拓扑，所有跨层通信严格区分控制面与数据面：

```mermaid
flowchart TD
    Entry["多入口触发器：桌面 .lnk / wield:// URI / CLI / 资源管理器右键"]
    ExtClient["外部客户端：Cursor / Claude Code / 沉浸式翻译 / 局域网设备"]

    subgraph L0["L0 Core Runner（wieldw.exe --core，单实例常驻，app/.venv，零 CUDA）"]
        L0_IPC["QLocalServer 控制面（UserAccessOption + NDJSON）"]
        L0_Tray["系统托盘 Quick Access + 模块专属热键 + P0 剪贴板总线"]
        L0_Micro["固定热态微工具（200ms 内唤起：snap_pin / lingua_ocr / voice_dictation）"]
        L0_Dock["Main Dock 主工作台（MVP-V1 同进程，关窗 Hide）"]
        L0_Watch["L1/L2 健康看护与配置热广播"]
    end

    subgraph L1["L1 Local AI Gateway Daemon（独立脱离进程，零 PySide6，零 CUDA Context）"]
        L1_API["FastAPI + Uvicorn（127.0.0.1:11480，OpenAI / V1 Anthropic / SSE / V2 MCP）"]
        L1_Core["语义槽位路由 + 虚拟 Key 预算 + OfflineGuardedTransport 隐私锁"]
        L1_Arb["跨模态显存仲裁器（NVML + Windows PDH + Per-Slot Job Objects）"]
        L1_LLM["Slot Worker：bin/llama-server.exe（V1，独立 Job A）"]
        L1_OCR["Slot Worker：envs/ocr-gpu 或 cpu（RapidOCR ONNX，独立 Job B）"]
        L1_ASR["Slot Worker：envs/asr-gpu 或 cpu（Whisper/Sherpa + VAD，独立 Job C）"]
    end

    subgraph L2["L2 Isolated Heavy Tool Pods（wieldw.exe --tool，关窗彻底退出 100% 释内存）"]
        L2_Media["media_forge：现代小丸转码（自有 Job Object 管控 bin/ffmpeg.exe）"]
        L2_Sub["subtitle_studio：离线字幕工坊"]
        L2_OCR["batch_ocr：批量图片/PDF 双层 OCR（V1，按需挂载 envs/pdf-extra）"]
        L2_Chat["quick_chat：AI 快捷伴随独立窗（V1）"]
    end

    Entry -->|"Control Plane：QLocalSocket（10ms 内转发）"| L0_IPC
    Entry -.->|"无 L0 时直启独立舱（V1）"| L2_Media
    Entry -.->|"wield gateway 无头直启（V1）"| L1_API
    L0_IPC --> L0_Tray
    L0_IPC --> L0_Dock
    L0_IPC --> L0_Watch
    L0_Watch -->|"按需拉起与崩溃恢复提示"| L2_Media
    L0_Watch -->|"按需拉起与崩溃恢复提示"| L2_Sub
    L0_Watch -->|"按需拉起与崩溃恢复提示"| L2_OCR
    L0_Watch -->|"三态协议按需静默拉起"| L1_API

    L0_Micro <-->|"Data Plane：HTTP/SSE（127.0.0.1）"| L1_API
    L0_Dock <-->|"Data Plane：HTTP/SSE（127.0.0.1）"| L1_API
    L2_Sub <-->|"Data Plane：HTTP/SSE（127.0.0.1）"| L1_API
    L2_OCR <-->|"Data Plane：HTTP/SSE（127.0.0.1）"| L1_API
    L2_Chat <-->|"Data Plane：HTTP/SSE（127.0.0.1）"| L1_API
    L2_Media -.->|"Control Plane：配置热同步"| L0_IPC
    ExtClient <-->|"标准 OpenAI/Anthropic HTTP + 虚拟 Key"| L1_API

    L1_API --> L1_Core
    L1_Core --> L1_Arb
    L1_Arb -->|"Per-Slot Job A（KILL_ON_JOB_CLOSE）"| L1_LLM
    L1_Arb -->|"Per-Slot Job B（KILL_ON_JOB_CLOSE）"| L1_OCR
    L1_Arb -->|"Per-Slot Job C（KILL_ON_JOB_CLOSE）"| L1_ASR
```

#### 进程生命周期与 Job Object 归属契约

| 进程层 | 启动与隔离属性 | 运行环境 | 内存与显存红线 | Windows Job Object 归属 |
| :--- | :--- | :--- | :--- | :--- |
| **L0 Core Runner** | 严格单实例；包含 5 区 Main Dock（含 MVP-1 原生渲染的字幕工坊、`model_hub` 面板，关窗仅 `hide()` 并优雅停止 `mpv.exe`）与热态微工具，省去双份 Qt 运行时 | `app/.venv`（纯 Core + `PySide6-Essentials`） | 冷启动 `<800ms`，闲置 RSS `<120MB`，**0 MB VRAM** | **绝不**将 L1 绑入 L0 Job Object（保障关闭/重启 GUI 不中断外部 IDE 连接 L1）；内嵌播放 `mpv.exe` 与媒体探针 `ffprobe.exe` 各自受独立 `KILL_ON_JOB_CLOSE` Job Object 托管，退出零孤儿 |
| **L1 Gateway Daemon** | `DETACHED_PROCESS \| CREATE_NEW_PROCESS_GROUP \| CREATE_NO_WINDOW` 独立脱离存活 | `app/.venv`（无头启动，**架构禁止 `import PySide6`**） | 空载 RSS `~35–60MB`，冷启动 `<0.5s`，**控制面 0 MB VRAM** | 内部维护 `dict[slot_id, JobObject]`，每槽位独立 `KILL_ON_JOB_CLOSE`；`CREATE_SUSPENDED → AssignProcessToJobObject → ResumeThread` 原子绑定，零竞态 |
| **L1 算力 Worker 池** | 按槽位隔离的瞬态子进程，经 `127.0.0.1:0` 动态端口 + 256-bit `WIELD_WORKER_TOKEN` 环境变量鉴权 | `bin/llama-server/` 或 `uv` 构建的隔离 `envs/{ocr,asr,embed}-*` | 全部本地 VRAM 归此层；单槽位驱逐与 `Panic Free` **<1.5s 归零** | 强绑定所属 Slot Job；L1 异常崩溃时内核关闭句柄连根销毁全部 Worker，**零 CUDA 僵尸进程** |
| **L2 重任务隔离舱** | 按需拉起，任务清空关窗即彻底 `exit(0)`，崩溃不连坐 L0/L1 | `app/.venv`（`batch_ocr` 按需加载 `envs/pdf-extra`） | 关窗即 OS 100% 回收全部 Python/图像/解码缓冲内存 | `media_forge` 持有自有 `KILL_ON_JOB_CLOSE` Job Object 托管全部 `ffmpeg.exe`/`ffprobe.exe` |

### 3.2 双平面 IPC 架构与跨进程热同步

1. **控制面（`Qt QLocalServer / QLocalSocket` + NDJSON）**：
   - **底层机制**：Windows 原生映射 `\\.\pipe\wield-ctrl-<sha256(username + mode)[:12]>`（隔离多用户及安装版/Portable 实例），macOS 自动映射 Unix Domain Socket；零端口冲突、零额外线程融入 Qt 事件循环；
   - **提权互连与安全**：`listen()` 前必须调用 `server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)`，确保管理员提权运行的 L0 可被普通双击快捷方式连接，同时阻止其他 OS 用户越权访问；
   - **前台焦点移交（`AllowSetForegroundWindow`）**：次实例经 `QLocalSocket` 取得 `primary_pid` 后，由拥有前台权限的**次实例**调用 `user32.AllowSetForegroundWindow(primary_pid)`，再由主实例执行 `showNormal() + raise_() + activateWindow()`，根治任务栏干闪黄灯不弹窗顽疾；
   - **载荷安全**：严格采用换行分隔 UTF-8 JSON（NDJSON），**全面禁用 `pickle` / `multiprocessing.connection`**。
2. **数据面（`127.0.0.1:11480` HTTP / SSE）**：
   - 统一承载内部与外部 AI 推理、OCR/ASR 调用及状态事件推送 `GET /internal/events`（SSE）。
3. **三层全坞状态热同步（主 Dock / 托盘 / 所有拆离与独立 L2 窗）**：
   - **静态配置（`config.toml`）**：原子写替换（`tmp → flush → fsync → os.replace`）+ 控制面广播 `config.reloaded` + L0 `watchfiles`（MIT）监听兜底（手改配置文件 200ms 内全窗热刷新）；
   - **动态运行态（显存水位 / 驻留模型 / 纯离线锁 / 队列任务数）**：以 L1 为唯一权威源，全窗订阅 `GET /internal/events` SSE，切换离线锁或释放显存 `<50ms` 全窗同步变色；
   - **业务数据（会话 / 术语表 / 剪贴板）**：落盘 SQLite WAL 后发送轻量失效通知（`{"event":"db.updated","table":"glossary","ver":42}`），各窗按需增量刷新。

### 3.3 独立子应用【三态网关协同启动协议】

所有固定清单独立子应用与 CLI 命令均通过 `GatewayCoordinator` 执行“**非 AI 零拉起 → 有网关直连复用 → 无网关 Single-Flight 静默拉起**”三态协议：

```mermaid
sequenceDiagram
    autonumber
    participant App as 独立子应用（MediaForge / BatchOCR / CLI）
    participant Disc as 发现文件（run/gateway.json）
    participant Lock as 跨进程双锁（Win Mutex + filelock）
    participant L1 as L1 Gateway Daemon（无头脱离）

    Note over App: State 0：非 AI 场景零拉起（如纯 FFmpeg 压制或纯截图贴图）
    App->>App: 纯本地初始化，不探测也不唤醒 L1

    Note over App: 用户触发 AI 动作（如 VLM 识公式 / 批量 OCR / 字幕翻译）
    App->>Disc: 读取 gateway.json（pid / create_time / port / instance_id）
    alt 发现文件有效且 PID 与 create_time 匹配
        App->>L1: GET /healthz（超时 300ms，核对 instance_id）
        L1-->>App: 200 OK（State 1：命中探活，直接复用热模型与显存锁）
    else 网关未运行或僵尸发现文件
        Note over App,L1: State 2：Single-Flight 按需无头静默拉起（不弹主窗）
        App->>Lock: 获取 Local\WieldGatewayBootMutex + gateway_boot.lock
        App->>Disc: Double-Check 二次探活（防止并发双启）
        alt 二次探活仍不可用
            App->>App: 优先探测 11480，占用则分配空闲回环端口
            App->>L1: Spawn 无头脱离进程（DETACHED_PROCESS + CREATE_NO_WINDOW）
            L1->>Disc: 监听就绪后原子写入 gateway.json（os.replace）
            loop 退避轮询 /healthz（50ms-200ms，上限 8s）
                App->>L1: GET /healthz
            end
            L1-->>App: 200 OK（记录 launched_by=standalone，空载 600s 自动卸载退出）
        end
        App->>Lock: 释放启动锁
    end

    alt 本地模型不可用或显存超限
        App->>App: 优雅降级：轻量离线兜底（如 WinRT OCR）或云端备用 API（非离线锁时）
    end
```

* **防 PID 回绕与孤儿**：校验 `gateway.json` 时同时核对 `psutil.Process(pid).create_time()`、进程名与 `/healthz` 返回的 `instance_id`；由独立工具静默拉起的无头 L1 默认启用 `idle_self_exit_sec=600`（空闲 10 分钟且无外部固定服务配置时卸载模型优雅退出），由托盘或 `wield gateway` 显式启动的 L1 则常驻直至用户关闭。

<a id="contracts"></a>
### 3.4 官方固定选择性独立运行架构（7 大产品能力 ↔ 8 个静态 `tool_id`）

架构声明层通过不可变 `ToolManifest` 静态固化每个模块的 `standalone_mode` 枚举，**设置页绝不向用户开放自定义独立开关**；非官方扩展默认锁定为 `dock_only`。为防止文档抄录代码片段与源码漂移，具体类型与注册表以源码为唯一事实源：

| 契约符号 | 职责 | 源码唯一事实源 |
| :--- | :--- | :--- |
| `ToolManifest` | 不可变只读工具元数据（字段：`tool_id`、`display_name`、`category`、`capability_group`、`standalone_mode`、`process_layer`、`supports_detached_window`、`supports_direct_launch`、`supports_cli`、`uri_host`、`aumid_suffix`、方法 `aumid(prefix="Wield")`、`requires_gateway`、`stage`、`cli_aliases`、`context_exts`；属性 `is_standalone`） | [`packages/wield-sdk/src/wield/sdk/manifest.py`](../../packages/wield-sdk/src/wield/sdk/manifest.py) |
| `StandaloneMode` / `GatewayDependency` / `DeliveryStage` | 固化运行模式（`dock_only` / `micro_resident` / `detached_and_direct` / `headless_daemon`）、网关依赖（`none` / `lazy` / `required`）与交付阶段（`MVP-1` / `MVP-2` / `V1` / `V2`，按 [DEC-023](../decisions.md#dec-023) 同步） | [`packages/wield-sdk/src/wield/sdk/manifest.py`](../../packages/wield-sdk/src/wield/sdk/manifest.py) |
| `TOOL_MANIFESTS` / `STANDALONE_TOOL_IDS` / `get_tool_manifest` / `list_tool_manifests` / `list_standalone_tools` | 只读 `MappingProxyType` 注册表与查询函数（无任何运行时注册或修改 API；单测覆盖见 [`tests/unit/test_sdk_manifest.py`](../../tests/unit/test_sdk_manifest.py)） | [`packages/wield-sdk/src/wield/sdk/manifest.py`](../../packages/wield-sdk/src/wield/sdk/manifest.py) |

下表彻底拉齐 PRD 决策 4 的“7 大产品能力”与工程实现的“8 个静态 `tool_id`”：

| PRD 产品能力序号 | 静态 `tool_id` | 模块名称 | `standalone_mode`（硬固化） | 进程层 | `requires_gateway` | Windows `AppUserModelID` | CLI / URI 入口 | 落地阶段（`stage`） |
| :---: | :--- | :--- | :--- | :---: | :---: | :--- | :--- | :---: |
| **独立能力 1** | `snap_pin` | 极速截图与贴图 | `micro_resident` | L0 热态 | `lazy` | `Wield.Tool.SnapPin` | `wield snap` / `wield://snap` | MVP-2 |
| **独立能力 2** | `lingua_ocr` | 划词与截图 OCR/翻译 | `micro_resident` | L0 热态 | `lazy` | `Wield.Tool.Lingua` | `wield translate` / `wield://translate` | MVP-2 |
| **独立能力 3** | `media_forge` | 现代小丸音视频转码工坊 | `detached_and_direct` | L2 独立舱 | `none`/`lazy` | `Wield.Tool.MediaForge` | `wield transcode` / `wield://transcode` | MVP-2 L2 独立顶窗 / V1 无主窗直达 |
| **独立能力 4a** | `subtitle_studio` | 音视频 AI 字幕工坊 | `detached_and_direct` | MainDock 原生面板 + 子进程算力/播放隔离（V1 支持 L2 拆离） | `lazy` | `Wield.Tool.SubtitleStudio` | `wield asr` / `wield://asr` | MVP-1 5 区原生主面板 / V1 拆离与无主窗直达 |
| **独立能力 4b** | `voice_dictation` | 按住说话实时语音听写 | `micro_resident` | L0 热态 | `lazy` | `Wield.Tool.VoiceDictation` | `wield dictate` / `wield://dictate` | V1 |
| **独立能力 5** | `ai_gateway` | 本地 AI 模型网关 | `headless_daemon` | L1 守护 | `required` | `Wield.Service.Gateway` | `wield gateway`（纯无头 CLI） | MVP-1 守护 / V1 CLI |
| **独立能力 6** | `batch_ocr` | 批量图片/PDF 离线 OCR | `detached_and_direct` | L2 独立舱 | `lazy` | `Wield.Tool.BatchOCR` | `wield ocr` / `wield://ocr` | V1 |
| **独立能力 7** | `quick_chat` | AI 快捷伴随浮窗 | `detached_and_direct` | L2 / 拆离 | `required` | `Wield.Tool.QuickChat` | `wield chat` / `wield://chat` | V1 |
| **仅内嵌模块** | `glossary_hub` / `task_queue` / `model_hub` / `ai_workbench` / `settings_center` / `image_forge` / `pdf_kit` | 术语库与专有名词（`glossary_hub`，MVP-1，含 Bangumi API v0 提取与字幕工坊绑定）、后台任务队列（`task_queue`，MVP-1，统一管理 ASR 转写与模型下载队列）、模型与组件下载中心（`model_hub`，MVP-1）、大模型完整工作台、设置热键中心、P1/P2 延伸面板 | **`dock_only`** | L0 MainDock | 按模块 | `Wield.App.MainDock` | 仅激活主 Dock 对应页 | MVP-1（`glossary_hub`/`task_queue`/`model_hub`/`settings_center`） / MVP-2 / V1 / V2 |

### 3.5 单安装多入口：双子系统启动器、任务栏独立分组与防注入

1. **双子系统薄启动器（解决黑框闪现 vs CLI 无输出矛盾）**：
   - **`wieldw.exe`（`IMAGE_SUBSYSTEM_WINDOWS_GUI`，零黑框）**：承接主程序、单工具 `.lnk` 快捷方式、`wield://` URI、开机自启（`--silent`）与右键 GUI 直达；
   - **`wield.exe`（`IMAGE_SUBSYSTEM_WINDOWS_CUI`，加入用户 `PATH`）**：完整支持 `stdin/stdout/stderr` 管道与标准退出码，支撑 `wield gateway`、`wield asr`、`wield ocr`、`wield transcode`、`wield doctor`。
2. **任务栏分组独立化（三点一致 `AppUserModelID`）**：
   - **独立 L2 进程**：在构造 `QApplication` 前调用 `shell32.SetCurrentProcessExplicitAppUserModelID(manifest.aumid)` 并设专属 `.ico`；
   - **同进程拆离浮窗**：取 `hwnd = int(win.winId())`，经 `SHGetPropertyStoreForWindow` 写入属性——**微软硬顺序铁律：必须先写 `PKEY_AppUserModel_RelaunchCommand` / `RelaunchDisplayNameResource` / `RelaunchIconResource`，最后写入 `PKEY_AppUserModel_ID` 并 `Commit()`**（重型 L2 工具点“拆离”直接经 IPC 移交至独立 L2 进程更佳）；
   - **桌面 `.lnk` 快捷方式**：创建 `.lnk` 时同步经 `IPropertyStore` 写入一致的 `PKEY_AppUserModel_ID`（`{9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3}, 5`），确保固定任务栏后单图标激活不产生双图标。
3. **HKCU `wield://` URI 注册与四道防注入防线**：
   - 仅写 `HKCU\Software\Classes\wield`（免 UAC，Portable 模式默认不写注册表）；
   - 全程 `list[str]` 传参严禁 `shell=True`；白名单 `uri_host` + Pydantic v2 参数清洗；**外部 URI 仅允许预填输入并打开界面，严禁自动触发覆盖写盘、改网关暴露或执行脚本**。
4. **Windows 资源管理器右键菜单（V1 模式 C，150ms 多选聚合）**：
   - V1 采用纯 Python `winreg` 按扩展名挂载至 `HKCU\Software\Classes\SystemFileAssociations\<.ext>\shell\`（严禁挂 `*` 污染全系统；V2 再评估 C++ `IExplorerCommand` + MSIX 顶层菜单）；
   - `wieldw.exe` 收到右键文件后向 L0 控制面上报，做 **150ms 批处理防抖窗口聚合**，根治“选中 50 个文件右键弹出 50 个窗口”的 Windows 经典灾难。
   - **MVP-1 / MVP-2 与 V1 的 UI 宿主与 L2 呈现边界**：MVP-1 的 `subtitle_studio` 主面板直接原生渲染在 Main Dock 5 区工作台内（**严禁跨进程 `HWND`/`QWindow.fromWinId` 强嵌其他 Qt 进程窗口引发混合 HiDPI 与中文 IME 灾难**），重型 ASR 推理、`ffmpeg` 抽音轨与 `mpv.exe` 解码全部经独立子进程 + Windows Job Object 隔离；MVP-2 点击主 Dock 中的 `media_forge` 拉起**独立 L2 顶级窗口**，关窗即退出进程 100% 释放内存；V1 再补全 8 个固定 `tool_id`（含 `subtitle_studio`）不经主 Dock 的独立桌面 `.lnk`/AUMID、`wield://`、CLI 与右键直达。

---

<a id="gui"></a>
## 四、零 WebView 原生 GUI 与 Windows 平台抽象架构

### 4.1 `PySide6-Essentials` + 自研 MIT Win11 现代质感四层蓝图

坚决排除 `PyQt6`（GPLv3）、`PySide6-Fluent-Widgets`（GPLv3）与全量 `PySide6`（含 `QtWebEngine` 和 GPL `QtCharts`/`QtGraphs`），通过四层纯原生组合实现媲美 WinUI 3 / PowerToys 的桌面质感：

1. **第 1 层：Qt 6.12 原生样式底座**：Windows 11 默认启用 `app.setStyle("windows11")`（Win10 降级 `Fusion` + 自定义调色板），调用 Qt 6.8+ `QGuiApplication.styleHints().setColorScheme(...)` 支持跟随系统/深色/浅色无闪烁切换。
2. **第 2 层：纯 `ctypes` `dwmapi.dll` Win11 材质与圆角（Win10 静默降级）**：
   - `DWMWA_USE_IMMERSIVE_DARK_MODE (20)` 同步暗黑标题栏基底；
   - `DWMWA_WINDOW_CORNER_PREFERENCE (33)` 启用硬件抗锯齿圆角（`DWMWCP_ROUND = 2`）；
   - `DWMWA_SYSTEMBACKDROP_TYPE (38)`：**Main Dock 用 Mica Alt (`4`) / Mica (`2`)**（壁纸低功耗采样），**Quick Chat 与划词浮窗用 Acrylic (`3`)**（实时高斯模糊）；启用时配合 `WA_TranslucentBackground` 与 `DwmExtendFrameIntoClientArea(hwnd, MARGINS(-1,-1,-1,-1))`，内容卡片用半透明 RGBA 表面色叠加 Fluent 层级。
3. **第 3 层：自研 ~250 行 `WieldFramelessChrome`（支持 Win11 Snap Layouts）**：
   - 保留 `WS_THICKFRAME | WS_CAPTION | WS_MAXIMIZEBOX | WS_MINIMIZEBOX` 免费获得原生阴影与 Aero Snap；
   - 拦截 `WM_NCCALCSIZE (0x0083)` 裁剪标准标题栏，最大化时（`IsZoomed`）按 `GetMonitorInfoW().rcWork` 向内收缩 `SM_CXSIZEFRAME + SM_CXPADDEDBORDER` 防内容溢出相邻屏幕或任务栏；
   - 拦截 `WM_NCHITTEST (0x0084)`：边框按当前屏 `dpr` 换算物理像素返回缩放热区，标题栏空白返回 `HTCAPTION`，悬停自绘最大化按钮时返回 **`HTMAXBUTTON (9)`** 原生唤出 **Win11 Snap Layouts 分屏浮层**。
4. **第 4 层：Design Token → QSS 主题引擎 + Lucide 动态着色 SVG**：
   - 语义化 Token（`surface.*`、`text.*`、`accent.primary` 跟随注册表 `HKCU\Software\Microsoft\Windows\DWM\AccentColor`、字体 `"Segoe UI Variable Text", "Microsoft YaHei UI"` + `"Cascadia Code", "Consolas"`）编译一次性下发 QSS；
   - `Lucide Icons`（ISC）配合 `TintedSvgIconEngine(QIconEngine)` 按 `(name, px, color, dpr)` 缓存高 DPI `QPixmap`，任意缩放比边缘零锯齿。

### 4.2 零 WebView 大模型工作台流式富文本与千轮虚拟滚动

#### 1. Block-Sealed 增量流式渲染管线（彻底消除重排抖动与丢失选区）

摒弃“每收一 Token 就整条消息重渲 HTML”的 `O(N^2)` 灾难，采用 **33ms（30fps）Token 节流聚合 + 前置 `StreamingBlockSplitter` 块边界状态机**：

```text
SSE Token Stream (10~120 tok/s)
  │
  ▼ [1. Frame-Throttled Coalescer: 33ms QTimer 或 >512 chars 立即 flush]
  ▼ [2. Incremental Block Scanner: 识别空行 / ``` 代码围栏 / $$ 块公式 / <think> / GFM 表格]
  │
  ├──► Sealed Blocks（已闭合不可变块 —— 永不重解析、永不重建、支持随时划选复制）
  │      ├── ParagraphBlockWidget  (轻量 QTextDocument 富文本 + 内联公式 QImage 资源)
  │      ├── CodeBlockWidget       (语言/行数顶栏 + 复制/换行钮 + QPlainTextEdit + Pygments)
  │      ├── ThinkingBlockWidget   (可折叠胶囊顶栏 + 实时耗时 + 竖线缩进内容区，原生兼容 reasoning_content)
  │      ├── MathBlockWidget       (MVP-2: ziamath SVG 矢量居中公式 + 悬停复制 TeX)
  │      └── TableBlockWidget      (MVP-2/V1: <=6 列 QTextDocument 轻表; 宽表升级只读 QTableWidget + 复制 MD/CSV)
  │
  └──► Active Tail Block（唯一生长的末尾块）
         ├── 未闭合代码块：直接 QPlainTextEdit.appendPlainText(chunk)，封存瞬间后台 Pygments 精准着色
         ├── 未闭合 <think>：增量追加并刷新思考秒表，闭合后可按配置自动折叠
         ├── 未闭合段落：仅对末尾单段 (<2KB) 局部重跑 markdown-it-py
         └── 未闭合公式：等宽柔和源码展示，闭合后提交后台 QThreadPool 编译替换
```

* **细节打磨**：① **粘性自动滚动**：仅当滚动条位于底部 `24px` 内才跟随，用户一旦上滚立即解除 `follow_tail` 绝不抢滚动条；② **代码块滚轮穿透**：`CodeBlockWidget` 重写 `wheelEvent`，未独立垂直滚动时 `event.ignore()` 透传给外层对话流；③ **解析加速**：主力选用 `markdown-it-py` + `mdit-py-plugins`（MIT），后期可无痛切换 Rust 加速姊妹包 `markdown-it-pyrs`。

#### 2. 原生 LaTeX 公式（MVP-2）与 1000+ 轮对话虚拟化（V1）

* **零 TeX 纯原生公式（`ziamath` + `latex2mathml`，MIT + MIT，~3–5MB）**：内置 STIXTwoMath 字体，直接输出可按暗/亮色着色的矢量 SVG `<path>`。
  - **双模式嵌入**：块公式由 `MathBlockWidget` 矢量绘制；行内公式（单美元符定界语法）编译为带基线对齐的高 DPI `QImage`，经 `QTextDocument.addResource(ImageResource, "math://<sha256>", img)` 实现图文混排自动换行；
  - **异步与容错**：所有编译严禁在 UI 主线程执行，统一入 `QThreadPool` + 两级缓存（L1 内存 LRU 512 条 ~10–15MB + L2 磁盘缓存）；遇到不支持宏包或未闭合语法立即降级为带复制按钮的等宽徽章，绝不崩溃。
* **同一 `list[RenderBlock]` 模型平滑演进千轮虚拟化**：
  - **MVP-1 / MVP-2（窗口化块流）**：`QScrollArea` 仅挂载最近 **60–80 轮**真实块控件（内存恒定 `<60MB`），向上滚自动懒加载更早 40 轮并卸载极远端块；
  - **V1（`VirtualizedBlockViewport(QAbstractScrollArea)`）**：采用 **Fenwick Tree（树状数组）高度前缀和索引**（`O(log M)` 定位首可见块及处理折叠/缩放高度变化）+ **按块类型分池复用（Typed Widget Pool）**，仅挂载 `[top - 1H, bottom + 1H]` 内约 **15–25 个真实原生 Qt 控件**，窗口缩放仅即刻重测可见区并空闲分片重算视口外脏块——实现 1000+ 轮对话 `<100MB` 内存、60fps 滚动且 100% 保留原生划选与交互。

### 4.3 `<150~200ms` 极速截图贴图与混合 HiDPI 零偏移架构

#### 1. 彻底根治 Windows 混合 HiDPI 偏移的三大铁律

针对“主屏 4K @ 150% + 副屏 1080P @ 100%（含负坐标）”环境：
1. **启动期强制 `PerMonitorV2` + `PassThrough`**：应用 Manifest 声明 `PerMonitorV2` 并防御性调用 `SetProcessDpiAwarenessContext`；在 `QApplication` 构造前执行 `QGuiApplication.setHighDpiScaleFactorRoundingPolicy(PassThrough)`（禁止 Qt 对 125%/150% 缩放做取整）。
2. **每屏独立预热 Overlay 窗口池（严禁单窗口跨屏）**：L0 空闲期按 `EnumDisplayMonitors` + `GetMonitorInfoW` 为每块物理屏幕预建隐藏 `MonitorOverlayWindow`，严格锁在单屏物理边界内杜绝 `WM_DPICHANGED` 拉伸错位；抓屏按单屏物理像素原生抓取，对 `QPixmap` 显式调用 `setDevicePixelRatio(dpr)` 实现 1:1 点对点锐利渲染；多屏共享 `CaptureSessionCoordinator` 支持自由跨屏框选与物理矩形切片拼接。
3. **SDR/HDR 双引擎智能路由**：抓屏前调用 `DisplayConfigGetDeviceInfo` 查询高级色彩状态——全屏 SDR（85%+ 场景）走零开销 GDI `BitBlt` / `mss`（**15–35ms**，零 Optimus 双显卡黑屏）；检测到任一屏开启 HDR（V1）自动切至 **`windows-capture`（MIT，Rust WGC API）** 精准还原 HDR 色彩且支持无黄框单窗抓取与 60fps 轻录屏。

```text
热态截图端到端延迟预算（总计 ~70–95ms，较 <150~200ms 红线留出 >50% 余量）：
  [0~2ms]   L0 QAbstractNativeEventFilter 捕获 WM_HOTKEY
  [2~35ms]  并行抓取各屏物理像素帧缓冲（冻结悬停菜单与动图）
  [35~55ms] 原始 BGRA 缓冲零拷贝封 QImage -> QPixmap + setDevicePixelRatio
  [55~70ms] 读取 DWMWA_EXTENDED_FRAME_BOUNDS 剔除阴影的可见顶层窗口矩形 (<5ms)
  [70~90ms] 唤醒已预热各屏 MonitorOverlayWindow（show + raise + SetForegroundWindow）
```

#### 2. 矢量标注、活贴图与 V1 进阶视觉能力

* **矢量标注画布**：选区原位激活透明 `QGraphicsView` + `QUndoStack`（无限撤销与二次编辑），含框/椭圆/箭头/序号/贝塞尔画笔/正片叠底荧光笔/文字与**非破坏性局部马赛克/模糊图元**；导出时按选区严格物理像素尺寸 `scene.render()` 压平，4K 下矢量线条零模糊。
* **置顶与活贴图（`PinnedImageWindow`）**：`FramelessWindowHint | WindowStaysOnTopHint | Tool`；持有原物理分辨率图（`<=200%` 平滑缩放、`>200%` 最近邻像素检视）；`Ctrl+滚轮` 调透明度；Ghost 鼠标穿透通过 `SetWindowLongPtrW` 叠加 `WS_EX_LAYERED | WS_EX_TRANSPARENT` + `Qt.WindowTransparentForInput`，并强制绑定**全局解除热键与托盘一键恢复**防失控；V1 右键直调 L1 OCR / 翻译 / Quick Chat。
* **V1 智能控件探测与长截图/轻录屏**：UIA 控件级探测运行在**独立后台 COM STA 线程**（30Hz 去抖采样，异步 Signal 回传 `BoundingRectangle`，彻底防 Electron/Java 跨进程阻塞主界面）；长截图按需拉取 `opencv-python-headless`（包主体 Apache-2.0，Windows wheel 内置 LGPL-2.1 `opencv_videoio_ffmpeg*.dll`，仅 V1 装入隔离扩展环境动态可替换、不进瘦核心，并附 LGPL-2.1 声明与源码链接）用差分掩码自动剔除固定顶/底导航栏后 `TM_CCOEFF_NORMED` 羽化拼接；轻录屏经 `windows-capture` WGC 原始 BGRA 管道直喂外置 `ffmpeg.exe`（`h264_nvenc` / 两遍 `palettegen+paletteuse` GIF）。

### 4.4 热键、剪贴板隐私保护、无侵入划词与 `PlatformBackend` 跨平台矩阵

1. **全局热键（默认 100% `RegisterHotKey`）**：经 `QAbstractNativeEventFilter` 拦截 `WM_HOTKEY`，**豁免 Windows UIPI**（管理员窗口在前台依然秒响应）、零 CPU 轮询、零杀软误报；注册失败捕获错误码 `1409` 在冲突看板标红。仅 V1 若用户主动开启“按住单键（如 `CapsLock`）听写”，才启用独立低级钩子线程（opt-in，并明示 UIPI 边界）。
2. **剪贴板监听（`AddClipboardFormatListener` + 隐私防泄露）**：监听 `WM_CLIPBOARDUPDATE (0x031D)`，用 `GetClipboardSequenceNumber()` 去重、`OpenClipboard` 三次指数退避重试（`15→30→60ms`）并记录 `GetClipboardOwner()` 来源进程；入库前强制检测 **`ExcludeClipboardContentFromMonitorProcessing`**、**`CanIncludeInClipboardHistory == 0`**、**`Clipboard Viewer Ignore`**，命中任一即丢弃，绝不记录密码管理器敏感内容。
3. **三层无侵入划词捕获**：
   - **Tier 1（零剪贴板污染）**：`comtypes` 调 UIA `GetFocusedElement()` → `TextPattern.GetSelection()`（`<20ms`，覆盖浏览器/VS Code/Word/记事本）；
   - **Tier 2（无痕剪贴板回退）**：轮询 `GetAsyncKeyState` 最多 150ms 等待修饰键松开 → 备份多格式快照 → `SendInput(Ctrl+C)` 等待变化 → 取文本后**附带 `ExcludeClipboardContentFromMonitorProcessing` 标记还原原剪贴板**（不污染 Wield 与 `Win+V` 历史）；
   - **Tier 3（视觉兜底）**：不可选区域直接弹出“按空格一键框选 OCR 翻译”入口。
4. **`PlatformBackend` 跨平台抽象矩阵（`src/wield/platform/`，严禁业务层直调 Win32）**：

| 抽象协议 | Windows 10/11 实现（MVP-1 / V1） | 远期 macOS Apple Silicon 实现（V2，`PyObjC` MIT） |
| :--- | :--- | :--- |
| `WindowChromeBackend` | `dwmapi.dll` (Mica/Acrylic/圆角/暗黑) + `WM_NCCALCSIZE`/`WM_NCHITTEST` + `WS_EX_TRANSPARENT` | `AppKit.NSVisualEffectView` + `FullSizeContentView` + `NSWindow.setIgnoresMouseEvents_` |
| `ScreenCaptureBackend` | `EnumDisplayMonitors` + GDI `BitBlt`/`mss` (SDR) + `windows-capture` WGC (HDR/录屏) | `pyobjc-framework-ScreenCaptureKit` (`SCScreenshotManager` + `SCStream`) + TCC 权限引导 |
| `HotkeyBackend` | Win32 `RegisterHotKey` + `QAbstractNativeEventFilter` | Carbon `RegisterEventHotKey`（免 Input Monitoring 权限），单键长按回退 `CGEventTap` |
| `ClipboardBackend` | `AddClipboardFormatListener` + Windows 三大隐私格式过滤 | `NSPasteboard.changeCount()` 200ms 轻轮询 + `org.nspasteboard.ConcealedType`/`TransientType` |
| `SelectionCaptureBackend` | UIA `TextPattern` → `SendInput(Ctrl+C)` 无痕回退 | `AXUIElement` (`kAXSelectedTextAttribute`) → `CGEventPost(Cmd+C)`（需 TCC 辅助功能权限） |
| `ElementInspectorBackend` | `DWMWA_EXTENDED_FRAME_BOUNDS` + 后台 STA 线程 UIA `ElementFromPoint` | `CGWindowListCopyWindowInfo` + `AXUIElementCopyElementAtPosition` |
| `ProcessGroupBackend` | Per-Slot Windows Job Object (`KILL_ON_JOB_CLOSE`) | `PosixProcessGroup` (`start_new_session` + `killpg` + 父进程管道心跳防孤儿) |
| `AudioCaptureBackend` | `PyAudioWPatch` WASAPI Loopback + Mic 双轨独立采集（V1） | `ScreenCaptureKit` / `CoreAudio Process Taps` 轻原生侧车（V2） |

---

<a id="gateway"></a>
## 五、L1 本地 AI 网关、跨模态显存仲裁与共享模型中枢

### 5.1 自研轻量异步控制面与双重纯离线隐私锁

* **为何自研 `FastAPI + Uvicorn + HTTPX` 而坚决不内嵌 `LiteLLM`**：实证表明 `litellm[proxy]` 空载即占 ~450–550MB RAM、冷启动 2–5s 且默认静默外联 GitHub 拉取价格表、牵出 80–120+ 间接依赖，更致命的是 2026 年 3 月（`1.82.8`）与 10 月（`1.107.0`）两次爆发重大 `.pth`/`sitecustomize.py` 供应链投毒事件。自研精简控制面仅 12–18 个高审计核心包（空载 **~35–60MB**、冷启动 `<0.5s`），热路径采用 `httpx.AsyncClient.stream()` + `httpx-sse`（MIT）**零 Pydantic 反复序列化透传**，单请求附加延迟 `<2ms`，且客户端断连立即 cancel 上游释放本地 GPU 算力。
* **协议兼容面分期**：
  - **MVP-1**：监听 `127.0.0.1:11480`，提供 `/healthz`、内部离线普通话 ASR 流式作业端点（`/internal/asr/*`）、资产下载管理控制端点（供 `model_hub` 进度与离线锁联动）、`/internal/vram/*`（含 `Panic Free VRAM`）、`GET /internal/events`（SSE 实时推送 `asr.job.started` / `asr.job.progress` / `asr.segment.ready` / `asr.job.completed` / `asr.job.failed` / `asset.download.*` / `vram.updated` / `privacy.lock_changed`）以及基础 OpenAI 兼容骨架；
  - **MVP-2**：补齐 OpenAI 兼容面聚合云端与外接 Ollama/LM Studio（`/v1/models`、`/v1/chat/completions`、`/v1/embeddings`）、内部 `/internal/ocr`、内部 `/v1/audio/transcriptions`（Multipart + 词级 `verbose_json`/SRT/VTT）与 WDDM `Shared Usage` 溢出告警；
  - **V1**：对外开放 `/v1/audio/transcriptions` 与 **Anthropic `/v1/messages`**（双轨制：目标为官方 Anthropic 或自托管 `llama-server` 时原生零损耗直通；指向 OpenAI 协议云端/Ollama 时经双向 SSE 状态机完成 `system`/多模态/`tool_use`↔`tool_calls`/`thinking`↔`<think>`（8 字节跨块滑窗）及 `usage` 精确映射）；上线**分应用虚拟 Key**（`wld-vk-<8位前缀>-<32位随机>`，库内仅存 SHA-256 哈希，配模型白名单 + 内存令牌桶 RPM/TPM + SQLite `BEGIN IMMEDIATE` 日/月预算熔断）及 **LAN (`0.0.0.0`)/CORS 安全开关**（开启 `0.0.0.0` 强制要求至少一把启用态虚拟 Key）；
  - **V2**：开放 OpenAI `/v1/responses` 与 `/mcp` 知识库外放。
* **路由层 + 传输层双重纯离线隐私锁（决策 8A 硬红线）**：
  - 所有出站 `httpx.AsyncClient` 强制包裹自研 `OfflineGuardedTransport(httpx.AsyncBaseTransport)`：当状态栏全局隐私锁开启时，**仅放行字面回环地址（`127.0.0.1`/`::1`）、经安全校验的 `"localhost"`（校验 `socket.getaddrinfo("localhost", None)` 解析结果 100% 属 loopback 或直接归一化连至 `127.0.0.1`，既不误拦截用户默认填写的 `http://localhost:11434` / `:1234`，又防 hosts 劫持）以及用户显式白名单局域网 IP**；对一切其他非字面 IP 主机名一律拒绝外网 DNS 解析（防 DNS Rebinding），直接抛出 `OfflinePrivacyBlockedError` 并由路由层返回 HTTP `403`（`offline_privacy_lock_active`）；
  - 所有发往 `127.0.0.1`（Worker/Ollama/LM Studio）的内部 Client **强制硬编码 `trust_env=False`**，彻底防止系统代理环境变量（`HTTP_PROXY`/`ALL_PROXY`）把本地隐私数据绕道外发。

### 5.2 跨模态显存仲裁器（VRAM Arbitrator）

**根因剖析**：在 Windows WDDM（`dxgmms2.sys`）下，进程首次创建 CUDA Context 即永久锁死 300MB–1.2GB 显存，PyTorch/ONNX Arena 碎片与 `empty_cache()` 均无法彻底归还给驱动——**唯有终止操作系统进程，WDDM 才会 100% 立即释放全部物理 VRAM**；更危险的是 NVIDIA 默认的 **Sysmem Fallback** 策略会在超显存时静默换出到共享系统内存，导致推理速度从 60 tok/s 骤降至 2 tok/s 拖死整机。

**破局时序（零 CUDA 控制面 + `Process-per-Runtime-Slot` + Per-Slot Job Object）**：

```mermaid
sequenceDiagram
    autonumber
    participant Pod as L2 工具舱（字幕转写 / 截图 VLM）
    participant GW as L1 网关控制面（Zero-CUDA，~45MB）
    participant Arb as VRAM Arbitrator + NVML/PDH 探针
    participant W_A as Slot A（llama-server.exe / Job A）
    participant W_B as Slot B（wield-asr-worker / Job B）

    Note over W_A: 当前驻留 Qwen3-8B（占 6.2GB / 12GB，状态 IDLE）
    Pod->>GW: POST /v1/audio/transcriptions（Whisper Large-v3，预估 3.8GB，P2）
    GW->>Arb: acquire_slot（model=whisper-large-v3，est=3.8GB，priority=P2）
    Arb->>Arb: 实时采样：净空余 2.4GB（已扣外部进程与 1.2GB WDDM 余量）不足
    Arb->>Arb: 检索可驱逐 IDLE 槽位：命中 Slot A（非 Pinned，可释 6.2GB）
    Arb->>W_A: IDLE 只读 mmap 槽位：发 CTRL_BREAK_EVENT（超时 1.0s）
    alt 超时或强制驱逐（llama-server 无官方 /shutdown 接口）
        Arb->>W_A: Win32 TerminateJobObject（Job A）瞬杀整棵进程树
    end
    W_A-->>Arb: 进程退出，轮询探针确认 WDDM 显存回落至空余 >= 8.2GB
    Arb->>W_B: 创建独立 Job B（KILL_ON_JOB_CLOSE）原子拉起 envs/asr-gpu Worker
    W_B-->>Arb: stdout 单行握手 JSON（port / pid / ready=true）
    Arb-->>GW: 签发 Slot B 租约（active_leases=1）
    GW->>W_B: 携带单次 WIELD_WORKER_TOKEN 转发音频流转写
    W_B-->>GW: 返回词级时间戳 SRT/JSON
    GW-->>Pod: 返回结果，释放租约（active_leases=0，启动 Idle TTL 计时）
```

* **三级驻留与四级优先级调度算法**：
  - **三级驻留**：`PINNED`（低占用高频底座 `<300–600MB`，如轻量 OCR/实时听写/轻量 Embedding，仅 `Panic Free` 卸载）、`JIT_TTL`（默认推荐，大模型/Whisper 按需热加载，空载超时卸载，支持 `TTL=0` 用完即焚）、`MANUAL`（用户手动保活，仅极端显存告警驱逐）；
  - **四级优先级**：`P0_INTERACTIVE`（截图/划词/听写/前台对话）> `P1_EXTERNAL_API`（IDE/外部调用）> `P2_BATCH_MEDIA`（离线字幕/批量 PDF OCR）> `P3_BACKGROUND`（RAG 建索引）；
  - **弹性决策链（决策 8A）**：命中同模型活跃槽位直接 `active_leases += 1` 零加载共享 → 显存不足则按 `(residency_rank, priority_rank, last_used_asc)` 依次确定性驱逐受管 IDLE 槽位及协作卸载外部 Ollama/LM Studio 空闲模型 → 若全为活跃高优任务，依次尝试**有界队列等待 → 轻量模型降级 CPU →（离线锁关闭且策略允许时）弹性回退云端** → 否则拒绝加载，**绝不硬塞触发 Sysmem 假死或 OOM**；
  - **`Panic Free VRAM`（一键释放显存）**：并发 `TerminateJobObject` 销毁所有受管 Slot Job（注：自研 Python Worker 支持内部优雅退出信号，而 `llama-server.exe` 官方并无 `/shutdown` REST 接口，其在 `IDLE` 态仅为只读 mmap 无持久化写状态，配合 `CREATE_NEW_PROCESS_GROUP` 发送 `CTRL_BREAK_EVENT` 或直接 `TerminateJobObject` 即可毫秒级安全清空显存）+ 联动 Ollama (`keep_alive=0`) / LM Studio (`/api/v1/models/unload`)，**<1.5s 归零全部可控显存**。

### 5.3 多硬件显存探针与 `<5ms` 纯 Python GGUF v3 显存护栏

1. **双源融合硬件探针（攻克 Windows WDDM `N/A` 盲区）**：
   - **Windows + NVIDIA（主路径）**：使用 NVIDIA 官方 **`nvidia-ml-py`**（BSD，替代已弃用 `pynvml`）获取全局显存/温度/利用率；同时叠加**纯 `ctypes` Windows PDH（`pdh.dll`）**且**强制调用语言无关的 `PdhAddEnglishCounterW`**（简体中文 Windows 10/11 性能计数器名已本地化，`PdhAddCounterW` 传英文路径必然报 `PDH_CSTATUS_NO_OBJECT`！）查询 `\GPU Process Memory(*)\Dedicated Usage` 与 `\GPU Process Memory(*)\Shared Usage`（解析 `pid_<PID>_luid_0x...`），**免管理员权限**攻克 WDDM 下 NVML 进程显存返回 `N/A` 的经典坑点，且能精准捕获单 Worker `Shared Usage > 512MB` 的 Sysmem 溢出预警；
   - **Windows AMD / Intel 核显（降级路径）**：纯 `ctypes` PDH（`PdhAddEnglishCounterW` 查询 `\GPU Adapter Memory(*)`）+ `psutil`（避开仅查自身的 DXGI 与未文档化易崩的 `D3DKMTQueryStatistics`）；
   - **macOS Apple Silicon（远期预留）**：`pyobjc-framework-Metal`（MIT）读取 `device.recommendedMaxWorkingSetSize()` 与 `currentAllocatedSize()` 适配统一内存（UMA）。
2. **`<5ms` 纯 Python GGUF v3 零加载元数据解析与绿/黄/红护栏**：
   - ~120 行纯标准库 `struct` 仅顺序扫描文件头 `50KB–2MB` Metadata KV 区（跳过大数组 `tokenizer.ggml.tokens`），提取 `block_count (L)`、`head_count_kv (H_kv)`、`key_length/value_length (D_k, D_v)`、量化类型、最大上下文与同目录 `*mmproj*.gguf` 体积，**绝不碰后方数十 GB 权重**；
   - 显存预估公式（结合 GQA 压缩、KV 量化与 `-fa on` FlashAttention 线性激活）：
     ```text
     V_total = V_weights + V_mmproj + V_kv + V_compute + V_cuda_ctx
       其中:
       V_weights  ≈ sum(all_split_shards_bytes) * 1.02 * (n_gpu_layers / (L + 1))
       V_kv       = L * H_kv * (D_k * P_k + D_v * P_v) * ctx_len * n_slots
                    (字节系数 P: f16=2.0, q8_0=1.0625, q4_0=0.5625)
       V_compute  ≈ 256~768 MB (开启 FlashAttention 时线性估算)
       V_cuda_ctx ≈ 350~500 MB (Windows llama-server CUDA 固定上下文)
       V_avail    = V_total_gpu - V_external_apps - max(1024MB, 10% * V_total_gpu)
     ```
   - **绿/黄/红判定**：🟢 **绿灯**（`V_total <= 0.90 * V_avail`：默认全显存卸载 `-ngl 999` 畅跑）；🟡 **黄灯**（`0.90 * V_avail < V_total <= V_avail + 0.6 * FreeRAM`：界面主动推荐切 `Q8_0` KV 或降上下文，强制加载时计算精准 `-ngl` 受控混合卸载）；🔴 **红灯**（超出黄灯上限：默认阻止启动并推荐小量化模型或云端回退，保留极客二次确认逃生门）。

### 5.4 本地模型托管演进与跨工具共享模型资产库

* **MVP 外部引擎聚合与卸载联动（决策 6A 第一阶段）**：统一 `ExternalEngineAdapter` 自动探测并纳管本机 Ollama（`:11434`，`/api/ps` 读 `size_vram`，`keep_alive=0` 零等待卸载）、LM Studio（`:1234`，`/api/v1/models/unload`）与外部 `llama-server`（支持 Router Mode `/models/unload`）。
* **V1 自托管 `llama-server`（Single-Model-per-Slot）**：按需拉取 `ggml-org/llama.cpp` 官方预编译 Release（`win-cuda-12.x-x64` / `vulkan` / `avx2`，MIT），零 MSVC/CUDA 编译地狱、Day-0 跟进最新架构、自带 `libmtmd` 多模态视觉投影与原生 Anthropic `/v1/messages`。不将总控权交给 `llama-server` 内置 Router Mode，而由 Wield 仲裁器以 Single-Model-per-Slot 统一统筹 LLM、OCR、ASR、Embedding 与外部游戏显存。
* **跨工具共享模型资产库（决策 5 落地）**：
  - **官方源直连与 MVP-1 独立 `model_hub` 模型与组件下载中心**：左侧图标活动栏内置 `model_hub`（`dock_only`），统一管理 MVP-1 普通话离线 ASR/VAD 模型（`silero-vad` ONNX、`sherpa-onnx` `SenseVoiceSmall` INT8/FP32、`Paraformer-zh`、Whisper `large-v3-turbo`）、外置官方二进制（`ffmpeg`/`ffprobe`/`mpv`）与隔离组件环境（`envs/asr-*`）。全部下载默认直连官方源（PyPI / GitHub Releases / Hugging Face 官方源，不预置国内镜像模板；保留用户按需填写自定义下载直链、`HF_ENDPOINT` 与可选 `modelscope-hub` 的扩展能力，**严禁装全量 `modelscope`**）；采用 `HTTPX` `.part` 分片断点续传 + 强制 SHA-256 校验 + 原子落盘，支持进度/速率/取消/重试/删除/打开目录/设默认模型与首装非系统盘 `<WIELD_MODELS_DIR>`，并受 `OfflineGuardedTransport` 纯离线隐私锁硬制约（开启即物理阻断外网下载）；V1 扩展接入 `huggingface_hub`（含 `hf_xet`）与原生 GGUF 大模型市集；
  - **零拷贝外部挂载与“一模两享”**：扫描 `%USERPROFILE%\.ollama\models\manifests\**`（或 `OLLAMA_MODELS`）直接映射 `blobs/sha256-*` 供 `llama-server -m <blob>` 只读 mmap 加载（依赖 `GGUF` 文件头魔数而非后缀，**0 字节复制、免管理员 `mklink`**）；同步扫描 LM Studio 目录与任意用户目录（按 `(size, head_64k_sha256, tail_64k_sha256)` 毫秒去重，多片分卷只登记首片累加体积）；统一写入 `gateway.db` 的 `model_assets` + `capability_slots`——截图 VLM 识公式、工作台读图与字幕翻译绑定同一 `asset_id` 时，不仅磁盘只存一份，连热驻留显存槽位也 0ms 共享复用。

### 5.5 V1 本地混合 RAG 与 V2 `FastMCP` 统一外放

* **V1 默认内置 `KnowledgeStore`**：采用 **`SQLite (WAL) + FTS5 + sqlite-vec`**（MIT / Apache-2.0，Windows Wheel 仅 **~1–2MB**），按知识库分库落盘至 `data/rag/<collection>.db`。写前通过 **`rjieba`（MIT，Rust `jieba-rs` 绑定，原生提供 Python 3.12 `win_amd64` 预编译 Wheel，彻底避开停更 `jieba` 在 Python 3.12 下因 `pkg_resources` 移除导致的导入崩溃且分词快 10x+；可选纯零依赖 CJK Bigram 回退）**预分词写入 FTS5 影子列，查询执行 BM25 + `vec0` AVX2 检索并通过 **RRF（k=60）** 混合融合 + 可选 `slot:rerank` 精排；单文件 ACID 保证增量监听更新零孤儿向量，100k–500k 切片查询 5–25ms；V2 提供可选扩展 `wield[rag-lance]` 接入 **`LanceDB`（Apache-2.0）** 支撑百万级切片。
* **V2 同端口 `FastMCP` 外放**：集成官方 `mcp` Python SDK（MIT），以最新 **Streamable HTTP** 规范将 `wield_mcp.streamable_http_app()` 挂载至 L1 FastAPI `/mcp`（**关键实现约束**：必须在父 FastAPI `lifespan` 中通过 `AsyncExitStack` 显式启动 **`mcp.session_manager.run()`**，否则挂载子应用在请求期抛出未初始化异常），对外暴露 `rag_search`、`glossary_lookup`、`ocr_extract_image`；自动继承 L1 虚拟 Key（附 `mcp_scopes` 白名单与目录沙箱）、高危写操作桌面审批联动及纯离线隐私锁。

---

<a id="media-engines"></a>
## 六、多媒体工坊与多模态离线推理引擎方案

### 6.1 内嵌视频播放（`mpv.exe` 臂长子进程）与现代小丸媒体工坊（`ffmpeg.exe` 独立进程）

1. **进程隔离根除 GPL 传染（`mpv.exe` 与 `ffmpeg.exe` 对等黄灯治理）**：**严禁引入 `PyAV` 官方 PyPI 轮子、黑名单 `PySide6-Addons`（`QtMultimedia`）或同进程链接 GPL `libmpv`**。Wield 瘦核心不含 FFmpeg 或 `mpv`；通过 `model_hub` 引导用户直连官方 Release 源按需下载独立 `ffmpeg.exe`/`ffprobe.exe`（BtbN / gyan.dev）与 `mpv.exe`（[mpv.io/installation](https://mpv.io/installation) 索引的 `shinchiro`/`zhongfly` Windows 构建），或手动指定本机已有路径，全程以 `CREATE_NO_WINDOW` 独立子进程 + Windows Job Object（`KILL_ON_JOB_CLOSE`）臂长通信，**100% 免疫 GPL 传染且兼具崩溃隔离**（详见[播放与普通话 ASR 调研快照](../research/2026-12-06-media-player-and-mandarin-asr.md#player-eval)）。
   - **内嵌播放协议（`MediaPlayerBackend` → `MpvSubprocessBackend`，MVP-1）**：主面板内嵌视口 `QWidget` 设 `WA_NativeWindow` 传入 `--wid=<hwnd>`，经 `--input-ipc-server=\\.\pipe\wield-mpv-<rand>` Windows Named Pipe 收发 JSON IPC（`loadfile` 通吃 `.mp4`/`.ts`/`.flv`、`seek <sec> absolute+exact` 毫秒级精准跳转、`set_property speed/pause/volume/mute`、`observe_property time-pos/duration/pause/eof-reached`），配合 `--idle=yes --keep-open=yes --hwdec=auto --no-osd-bar` 与 Job Object 保证窗口关闭或崩溃时零孤儿 `mpv.exe`。
2. **NVIDIA NVENC 黄金参数与运行时真机探针**：
   - **参数铁律**：NVENC 必须配齐 **`-rc vbr -cq <Q> -b:v 0 -preset p7 -tune hq`** 才会真正生效恒定画质；HEVC 必须加 **`-tag:v hvc1`** 保障苹果/浏览器兼容；10bit 用 `-pix_fmt p010le -profile:v main10`；AV1 需 RTX 40+（CQ 范围 `0–63`）；
   - **场景卡片映射**：微信瘦身（`<25MB`，2-Pass 或 `h264_nvenc -cq 29` + `-maxrate/-bufsize` + `-movflags +faststart`）、B站/YouTube 投稿（`libx264 -crf 18` / `hevc_nvenc -cq 21 -multipass fullres`）、本地存档（`libx265 -crf 23` / RTX 40+ `av1_nvenc -cq 30`）；
   - **1 帧虚拟色块真机探针（`<300ms` 后台缓存）**：严禁仅凭 `-encoders` 判断硬件可用性，必须对候选编码器执行 `ffmpeg -f lavfi -i color=c=black:s=256x256:d=0.1 -frames:v 1 -c:v <enc> -f null -` 实测驱动、代际与 10bit 支持；NVENC 并发队列默认限 `1`（双编卡可调 `2`），捕获 `OpenEncodeSessionEx failed` 自动退避或无缝回退 CPU `libx264`/`libx265`。
3. **ASS/SRT 字幕硬压根治 Windows 两大深坑**：
   - **路径转义深坑**：绝不在 Windows 拼装带盘符冒号、中文、空格、方括号的 `-vf subtitles=` 绝对路径；采用 **`cwd` 短 ASCII 临时挂载法**——在任务临时目录将字幕硬链接/复制为 `sub.ass`、相关字体放入 `fonts/`，以 `cwd=temp_dir` 启动 `ffmpeg`，滤镜极简写 `-vf "subtitles=sub.ass:fontsdir=fonts"`，100% 零失败；
   - **字体漏扫与冷启动卡顿**：自动生成持久化托管 `fonts.conf`（同时涵盖 `%SystemRoot%\Fonts` 与 **`%LOCALAPPDATA%\Microsoft\Windows\Fonts`** 及持久化 `<cachedir>`）通过 `FONTCONFIG_FILE` 注入；压制前用 **`pysubs2`（MIT）+ `fontTools`（MIT）** 扫描样式与内联 `{\fn...}` 标签比对注册表/字体 `name` 表，缺失即弹出黄色告警并支持临时拖拽字体文件夹挂载，同时提供 `<300ms` 内存管道单帧 PNG 预览。
4. **进度、原子输出与 V1 进阶**：采用 `-progress pipe:1 -nostats` 结构化解析精准进度与 ETA；先写 `.wield.part` 临时文件成功再原子重命名；取消先发 `b"q\n"` 安全写尾再逐级终止。V1 补齐 QSV (`-global_quality`)/AMF (`-rc cqp`)/远期 VideoToolbox 全厂商抽象、VFR 录屏统一 **`-fps_mode cfr`**、HDR10 转 SDR 严守 **`HDR Tone-map (libplacebo Vulkan 优先 / zscale CPU 回退) → format=yuv420p → subtitles 烧录`** 顺序（加 BT.709 输出元数据），以及关键帧吸附无损快剪（`-c copy`）与可选 Smart Cut。

### 6.2 离线 OCR 与 100% 无 AGPL 双层可搜索 PDF 链路

```mermaid
flowchart LR
    In["输入扫描/混合 PDF 或批量图片"] --> Check["1. pypdfium2 逐页体检（原生文本 vs 扫描页）"]
    Check -->|"已有完整原生文本"| Keep["保留原页跳过 OCR"]
    Check -->|"扫描页或图片"| Render["2. pypdfium2 渲染 200-300 DPI 位图"]
    Render --> OCR["3. L1 RapidOCR Worker（PP-OCRv5 ONNX，WinRT 零下载兜底）"]
    OCR --> Filter["4. 固定忽略区域后过滤（不破坏原图，去页眉水印）"]
    Filter --> Layout["5a. 改进 XY-Cut 三模式排版还原（自然段 / 代码缩进 / 逐块）"]
    Filter --> TextLayer["5b. ReportLab 透明文字层（3 Tr + 水平缩放 + 子集 ToUnicode）"]
    Layout --> OutMD["输出 Clean Markdown（直通本地 RAG）"]
    TextLayer --> Merge["6. pikepdf Page.add_overlay 无损叠加原页面"]
    Keep --> Merge
    Merge --> OutPDF["输出双层可搜索 PDF（零二次压缩 / 保留书签旋转）"]
```

* **引擎与隔离策略**：主力选用 **`rapidocr` v3.x + 官方 Apache-2.0 PP-OCRv5/v4 ONNX 权重**（单模型通吃简繁中/英/日/竖排，内存仅 150–300MB；严禁混入 OpenRAIL-M 实验权重 `RapidOCRLite`；其传递依赖 `Shapely` Windows wheel 内置 LGPL-2.1 `geos_c.dll`，因置于按需隔离的 `envs/ocr-*` 标准 `site-packages` 中保持动态可替换且不进瘦核心，配合 LGPL-2.1 声明与源码链接即可完全合规）；内置 **`winrt-Windows.Media.Ocr`（MIT）** 实现零下载首开秒用兜底（远期 macOS 对等 `pyobjc-framework-Vision`）；复杂公式/表格一键升级 L1 网关 `slot:vision-ocr` VLM。
* **ORT 独占防坑**：`onnxruntime`、`onnxruntime-gpu`、`onnxruntime-directml` 共享同名导入空间，严禁混装，必须由 `uv` 在隔离 `envs/ocr-*` 中按硬件三选一安装；CUDA 12 + cuDNN 9 环境下 Worker 启动首行强制调用 **`onnxruntime.preload_dlls()`** 防 Windows Error 126，并设 `arena_extend_strategy="kSameAsRequested"` 防显存贪婪预占。
* **零 AGPL 双层 PDF 关键细节**：彻底封杀 AGPLv3 的 `PyMuPDF`、`Ghostscript` 与 GPL 的 `Poppler`；以 `pypdfium2`（Apache-2.0/BSD）渲染、`reportlab`（BSD）设 `setTextRenderMode(3)` 与 `setHorizScale` 精确对齐每个字选区宽度（配合独立 `.ttf` 或超轻 Glyphless Unicode TTF 避开 Windows `.ttc` 集合报错，300 页增量 `<300KB` 且 Edge/Acrobat 复制 CJK 零乱码）、`pikepdf`（MPL-2.0）无损叠加保留原图与目录；批量任务运行于 L2 进程并逐页 `bitmap.close()`。

### 6.3 离线普通话 ASR 流式管线、强制 VAD、WASAPI 双路内录与字幕工坊

1. **MVP-1 普通话优先的可插拔离线 ASR 架构（统一 `ASREngine` 契约，零 PyAV 合规设计）**：
   - 完整流水线运行于 L1 网关隔离 **`envs/asr-*` Worker（`python.exe -I -X utf8` + Per-Slot Windows Job Object，零 CUDA 控制面）**：`ffmpeg.exe` 抽取 `16kHz / 1ch / float32` PCM → 强制前置纯 ONNX **`silero-vad`**（CPU，0 VRAM）切分有序语音段并经 `VadTimelineMapper` 回贴原时间轴 → 送入可插拔 `ASREngine` → 每完成一个语音段即经 L1 `GET /internal/events`（SSE）实时推送 `asr.segment.ready` 到字幕工坊右侧时间轴并持久化至 `workspace.db`（SQLite WAL + FTS5 跨万级录播全文检索），点击字幕段直调 `MediaPlayerBackend.seek(start_ms, exact=True)` 毫秒精准跳转；
   - **默认普通话主力引擎：`sherpa-onnx`（Apache-2.0）+ `SenseVoiceSmall`（INT8 / FP32）**——面向中文普通话直播录播口语与中英混说高精度识别，原生自带 **ITN（数字与标点规整）** 与词/字级时间戳；INT8 模型约 ~230MB，纯 CPU 即可达 10s 音频 ~70ms 级超实时速度（无独显或显存紧张依然秒出）；同运行时无缝支持切换 **`Paraformer-zh`**（中文工业级高精度可选）；V1 复用同一运行时扩展 Streaming Zipformer/Paraformer 实时听写与 V2 零 PyTorch 说话人分离；
   - **多语种与高难口音可选引擎：零 `av` 的 `ctranslate2`（MIT）+ `tokenizers`（Apache-2.0）+ Whisper `large-v3-turbo`（MIT）轻量 Runner**——**严禁直接安装 `faster-whisper` 原包**（强制传递拉入元数据失真却内嵌 GPL `x264`/`x265` 的 PyPI `av` 轮子及 CPU `onnxruntime`）。复用独立 `ffmpeg.exe` 抽取的 PCM 即可彻底剥离 `av`；NVIDIA CUDA FP16 显存约 ~1.6–2.5GB，Worker 启动前对 `nvidia.*.lib` 调用 `os.add_dll_directory()`。**`envs/asr-*` 隔离环境依赖纪律**：仅安装 CPU 版 `onnxruntime`（供 `silero-vad`）+ `sherpa-onnx`（自带 C++ ORT）及可选 `ctranslate2` + `tokenizers`，**严禁在 `envs/asr-*` 混装 `onnxruntime-gpu`**（详见[播放与普通话 ASR 调研快照](../research/2026-12-06-media-player-and-mandarin-asr.md#asr-eval)）。
2. **强制前置 `silero-vad` ONNX（零 PyTorch）+ 四重防幻觉防线**：
   - 使用 ~2MB 纯 ONNX `silero-vad`（MIT）CPU 单线程扫描（1 小时音频 ~1–2s，0 VRAM 占用），经 `VadTimelineMapper` 将切分后的语音段精确回贴原时间轴（误差 `<10ms`）；
   - 叠加四道防线：① 强制 VAD 拦截静音底噪；② `condition_on_previous_text=False` 防连锁复读；③ `word_timestamps=True` + `hallucination_silence_threshold=2.0` 剔除静音周边幻觉；④ `no_speech_prob > 0.6` / `compression_ratio > 2.4` / 水印黑名单正则后滤。
3. **V1 Windows 双轨独立内录（`PyAudioWPatch`，Apache-2.0 / PortAudio MIT）**：
   - 严禁使用 `soundcard`（NumPy 2.x `np.fromstring` 崩溃 + Qt COM 冲突）；
   - **双轨独立不混音**：Track 0 本地麦克风（我）与 Track 1 WASAPI Loopback（远端）各自独立线程采集并用 `scipy.signal.resample_poly`（BSD）统一重采样至 `16kHz/1ch/f32`，V1 未开 Diarization 即天然自带“我 vs 远端”双角色归因；
   - **攻克 WASAPI Loopback 静音停包（Zero-Packet Stall）**：系统无声时 Windows 停止发包，基于启动单调时钟 `time.monotonic_ns()` 计算理论样本偏移并自动补齐 `0.0` 静音帧，确保双轨毫秒级绝对对齐；远期 macOS 经 `AudioCaptureBackend` 对接 `ScreenCaptureKit` / `CoreAudio Process Taps` 轻原生侧车。
4. **字幕工坊 LLM 加工管线**：绝不让 LLM 编造时间戳！按 300–500 词分块经 LLM 语义断句后用最小编辑距离对齐原词起止索引 `[w_start, w_end]` 精确回贴时间轴；翻译与纠错按 20–30 条/批（带 3 条只读前文 + 命中术语注入）封装严格编号 JSON，可选两轮反思精翻，遇缺行/JSON 损坏自动二分拆小重试（`20 → 10 → 1`）保证零错位。

### 6.4 统一翻译路由、文本预处理与全域共享术语表

* **纯合规异步 `TranslationRouter`**：严禁引入 GPLv3 的 `translators`；默认直连 L1 网关 `slot:fast-translate` 流式翻译，V1 扩展纯 `httpx` 原生异步官方适配器（DeepL `deepl` MIT / 微软 / 火山 / 腾讯 / 自建 DeepLX）实现多引擎并排对比与超时/429 自动回退；纯离线隐私锁开启时仅允许本机本地 LLM + 离线词典（ECDict MIT SQLite），支持连续划词 `asyncio.Task` 即时取消。
* **确定性 `<1ms` 文本预处理管线（MVP-1）**：① **PDF 断行智能拼接**（英文行尾连字符还原 + 保护空行/列表/强标点/缩进块 + CJK 无缝拼接防插空格）；② **代码标识符拆分**（`snake_case` / `kebab-case` / `parseXMLHttpRequest2Id` 连续大写缩写边界切分，并支持中文短语直译命名回填）；③ **保护性占位符掩码**（URL、行内代码、LaTeX、`{var}`/`%s`、路径以哨兵符 `⟦T0⟧` 保护，译后还原）。
* **全域共享术语表与生词本（V1）**：持久化采用 `workspace.db` SQLite FTS5；运行时以 **`ahocorasick_rs`（Apache-2.0）** 按激活领域构建内存自动机（万条词 `<5ms`），每次翻译/字幕处理前做 `O(n)` 扫描并强制 **ASCII 词边界守卫**（防 `AI` 误中 `WAIT`），仅将真实命中的 Top-30 术语注入 Prompt，并同步导出为 ASR 热词实现四端统一；生词本经 **`genanki`（MIT）** 导出定 `guid` 防重的 `.apkg` 牌组及带 YAML Frontmatter 的 Obsidian Markdown。

---

<a id="packaging"></a>
## 七、瘦核心（~100MB）打包分发、动态组件扩展与 Monorepo 工程规范

### 7.1 `python-build-standalone + uv.exe + 隔离 Component Venvs` 分发架构

相比传统冻结工具，方案 1（ComfyUI Desktop / Stability Matrix 2025–2026 标杆范式）在开源桌面 AI 场景实现全面代差胜出：

| 维度 | **最终方案：`python-build-standalone` + `uv.exe` + 薄启动器 + 隔离 Venv** | `Nuitka --standalone` + 外挂 AI 环境 | `PyInstaller --onedir` + 外挂 AI 环境 |
| :--- | :--- | :--- | :--- |
| **瘦核心安装包体积** | **~89–113 MB（Solid LZMA / LZMA2）**，精准命中 ~100MB 红线 | 叠加外挂运行时后 >150MB | 叠加外挂运行时后 >150MB |
| **动态按需装 CUDA / AI 轮子** | **原生满分**：随包 `uv.exe` 复用唯一基础解释器，10–30s 原子建/切 `envs/*` | 冻结壳无法装轮子，被迫维护双套 Python | 同左，且易现 hidden-import 缺文件 |
| **PySide6 LGPLv3 & MIT 合规** | **零摩擦合规**：标准 `site-packages` 用户可随时替换 Qt DLL | Nuitka 为 AGPLv3，LGPL 替换极难自证 | 禁 `--onefile`，且替换目录维护脆弱 |
| **Defender 误报与构建速度** | **误报最低**（上游官方高信誉产物），CI 构建 **<1 分钟**，开发/生产 100% 同构 | MSVC 编译 15–40 分钟，大自编 EXE 易启发拦截 | 通用 bootloader 特征极易被误报木马 |

#### 瘦核心体积精确预算（三刀瘦身：`install_only_stripped` + 精简 `PySide6-Essentials` + AI 全按需）

| 核心包组成 | 核实协议 | 解压体积 | 安装包压缩体积 (Solid LZMA / LZMA2) |
| :--- | :---: | :---: | :---: |
| `python-build-standalone` (CPython 3.12 `install_only_stripped`, win-x64) | PSF-2.0 | ~55 MB | ~21–22 MB |
| `uv.exe` (Astral 官方单二进制, win-x64) | Apache-2.0 OR MIT | ~35–42 MB | ~14–18 MB |
| `PySide6-Essentials` + `shiboken6`（仅删未用独立模块与翻译文件，严禁修改保留的 Qt DLL 二进制，确保动态替换合规） | LGPLv3 | ~115–145 MB | ~42–55 MB |
| 核心依赖（FastAPI/Uvicorn/HTTPX/Pydantic/tomlkit/keyring/cryptography/mss/comtypes/psutil/markdown-it-py/Pygments；`ziamath` 于 MVP-2 引入） | MIT / BSD / Apache-2.0 | ~25–35 MB | ~9–12 MB |
| Wield 源码 + Lucide SVG/图标 + 极薄双启动器（`wieldw.exe` / `wield.exe`） | MIT / ISC | ~5–8 MB | ~2–4 MB |
| **瘦核心总计** | **100% 合规** | **~235–285 MB** | **~88–111 MB** |

* **隔离运行时、便携 `pyvenv.cfg` 自愈与启动防污染**：
  - 安装根（只读）存放 `wieldw.exe`、`wield.exe`、`runtime/uv.exe`、`runtime/python/`、`app/.venv/`；可写数据区存放按需下载校验的 `bin/{ffmpeg,llama-server}/` 与 `uv` 隔离构建的 `envs/{ocr-cuda,asr-cuda,pdf-extra}/`（默认直连 PyPI 与官方模型源，支持用户按需填写自定义 Index/下载 URL，并支持无痛切换 CUDA/DirectML/CPU 后端）；
  - **攻克 Windows 便携 `.venv` 移动与 `-I` 隔离双死穴**：① CPython `-I` 模式会忽略 `PYTHONPATH` 且解释器本身不读取 `VIRTUAL_ENV` 挂载 `site-packages`，因此启动器**必须拉起 `app/.venv/Scripts/pythonw.exe -I -m wield.entrypoint`**（CLI 为 `app/.venv/Scripts/python.exe -I`），而非直启 `runtime/python/pythonw.exe -I`——从而同时激活 `.venv` 的 `site-packages` 并彻底屏蔽用户全局脏包；② 因 Windows 下 CPython 解析 `pyvenv.cfg` 的 `home` 键不支持跨盘符相对路径，启动器在拉起前（`<1ms`）检测同级 `.wield-portable` 或当前 `app/.venv/pyvenv.cfg` 的 `home` 是否匹配本机 `<root>\runtime\python`，一旦检测到目录/盘符移动即**原子重写 `pyvenv.cfg` 的 `home` 绝对路径**（NSIS 标准安装版在安装阶段直接原子写入 `home = $INSTDIR\runtime\python`；可写区 `envs/*` 移动时由 `env_manager.py` 拉起 Worker 前同理 `<1ms` 自愈），彻底取代不适应 Windows 跨盘迁移的 `--relocatable`；
  - 启动器注入 `PYTHONNOUSERSITE=1` + `PYTHONUTF8=1`。演进节奏对齐决策 10 自用实用导向：**MVP-1** 直接用 `uv` 生成的原生垫片启动器 + Portable `.zip` 快速闭环自用；**MVP-2** 补齐基于 **NSIS（Nullsoft Scriptable Install System，zlib/libpng 许可，`makensis.exe`）** 的标准免管理员安装版；**V1** 升级含完整 PE `VERSIONINFO` 元数据与专属图标的 ~150 行自研 Rust/C 薄双启动器，并上线 **`uv` 应用层 3 秒增量热更新**（仅拉取几 MB 新 `wield-*.whl` + `uv.lock` 原子同步 `app/.venv`，100% 保留 `envs/` 与 `models/`；全量/底层差量更新备选 MIT 协议 **`Velopack`**）；
  - **NSIS 标准安装器配置要点（`packaging/nsis/wield.nsi`）**：① 声明 `RequestExecutionLevel user` 免管理员安装至 `%LOCALAPPDATA%\Programs\wield`（正式通道，`DisplayName=WIELD`）/ `%LOCALAPPDATA%\Programs\wield-dev`（开发通道，`DisplayName=WIELD Dev`），安装向导支持直接指定非系统盘模型目录（全小写双通道、全大写显示名与 NSIS 3.13 固定校验和细则见[工程规则](../dev-rules/engineering.md#packaging)与 [DEC-024](../decisions.md#dec-024)）；② 启用 **Solid LZMA**（`SetCompressor /SOLID lzma`）高压缩比，保障瘦核心安装包控制在 ~90–115 MB；③ 安装落盘时原子写入 `app/.venv/pyvenv.cfg` 的本机 `home = $INSTDIR\runtime\python`；④ 原生写入 **`HKCU`** 注册卸载信息（正式通道 `HKCU\Software\Microsoft\Windows\CurrentVersion\Uninstall\app.desktop.wield`、开发通道 `HKCU\Software\Microsoft\Windows\CurrentVersion\Uninstall\app.desktop.wield-dev`）与 `wield://` 协议（`HKCU\Software\Classes\wield`）；⑤ 卸载流程**默认同时保留应用数据（`%LOCALAPPDATA%\<channel>`）、用户文档（`<Documents>\<channel>`）与模型目录**（仅提供可选复选框由用户显式确认清理）。

<a id="storage-security"></a>
### 7.2 Local-First 数据治理、信封加密与单写主 SQLite WAL

目录优先级严格遵循：**① `WIELD_HOME` 环境变量 > ② 同级 `.wield-portable`（绿色便携模式） > ③ 源码运行沙盒（`<repoRoot>/.local/wield-dev/`） > ④ 标准系统目录（统一本地应用数据 `%LOCALAPPDATA%\<channel>\` + 用户文档 `<Documents>\<channel>\`，[DEC-024](../decisions.md#dec-024)）**。

| 数据域 | Windows 标准模式（严格全小写，无 Roaming 拆分） | Portable 绿色模式 | 远期 macOS | 技术方案与核心避坑 |
| :--- | :--- | :--- | :--- | :--- |
| **1. `Config`** | `%LOCALAPPDATA%\wield\config\` | `<root>\data\config\` | `~/Library/Application Support/wield/config/` | `tomllib` 读 + `tomlkit`（MIT）保注释写 + Pydantic v2 校验（损坏自动备份回退）+ 原子 `os.replace` |
| **2. `Secrets`** | Windows Credential Manager + `%LOCALAPPDATA%\wield\secrets\vault.enc` | `<root>\data\secrets\vault.enc`（DPAPI 或 Argon2id 主口令） | macOS Keychain + `secrets/vault.enc` | **信封加密破除 Windows 2,560 字节（1,280 UTF-16 字符）硬上限**：`keyring` 仅存 32 字节（44 字符）AES-256 主密钥，全部 API Key / 虚拟 Key / Token 经 `cryptography` AES-256-GCM 存入单文件 `vault.enc`，杜绝明文落盘与 macOS 重复弹窗 |
| **3. `Workspace Data`** | `%LOCALAPPDATA%\wield\workspace\` | `<root>\data\workspace\` | `~/Library/Application Support/wield/workspace/` | **单写主分库 SQLite WAL + `PRAGMA user_version` 纯 SQL 迁移**（省去 SQLAlchemy/Alembic 300ms–1.5s 冷启动税）：`gateway.db`（L1 写主）、`workspace.db`（L0 写主：万级录播媒体索引、字幕时间轴、FTS5 跨文件字幕全文检索、会话/剪贴板/术语表/生词本）、`rag/<id>.db`（V1 知识库分库）；支持增量导出告别全量 zip 覆盖 |
| **4. `Models / Runtimes / Cache`** | 运行时与缓存 `%LOCALAPPDATA%\wield\{cache,bin,envs,run,logs}`；**模型默认 `<WIELD_MODELS_DIR>` 或 `%LOCALAPPDATA%\wield\models\`（推荐引导至非系统盘）** | `<root>\data\{models,cache,bin,envs,run,logs}` | `~/Library/Application Support/wield/` + 自定义外置大目录 | `models_manifest.json` 便携快照 + `gateway.db` 索引；外部 Ollama/LM Studio 挂载标记 `readonly=true`，删库绝不误删用户原有权重 |
| **5. `User Documents & Exports`** | **`<Documents>\wield\`**（默认导出 `exports/`，经 Win32 `SHGetKnownFolderPath(FOLDERID_Documents)` 解析） | `<root>\data\documents\`（`exports/`） | `~/Documents/wield/`（`exports/`） | 承载默认字幕导出（`exports/`）与用户文档文件；支持 `WIELD_DOCUMENTS_DIR` 测试覆写；源码运行隔离于 `<repoRoot>/.local/wield-dev/documents/`，演练通道隔离于 `<temp_dir>/wield-dev-test/documents/`，卸载默认保留 |

* **全小写双通道路径隔离约定（[DEC-024](../decisions.md#dec-024)）**：所有机器侧通道标识统一使用全小写 `wield`（正式通道，显示名 `WIELD`）与 `wield-dev`（开发通道，显示名 `WIELD Dev`；源码运行默认隔离于 Git 忽略的 `<repoRoot>/.local/wield-dev/`），上表标准路径中的通道段在实现层按 `<channel>`（`wield` / `wield-dev`）统一隔离并通过 `assert_channel_path_isolated` 拦截跨通道越界，详见[工程规则：全小写双通道隔离](../dev-rules/engineering.md#channels)。
* **Windows 多进程 SQLite WAL 铁律**：每个连接初始化必设 `journal_mode=WAL; synchronous=NORMAL; busy_timeout=5000; foreign_keys=ON; temp_store=MEMORY`；全部写事务强制 **`BEGIN IMMEDIATE`**（防止默认 `DEFERRED` 升级写锁绕过 `busy_timeout` 抛 `SQLITE_BUSY`）；严禁外部强删 `-wal`/`-shm`，优雅退出时执行 `PRAGMA wal_checkpoint(TRUNCATE)`。

<a id="repo-layout"></a>
### 7.3 `uv` Workspace 三包分层与单向依赖 DAG

摒弃过度碎片化，采用精炼 3 包 `uv` Virtual Workspace（顶层 `[tool.uv] package = false` + 唯一 `uv.lock`），以 CI 静态扫描强制守护单向依赖红线：

```text
单向依赖 DAG（CI AST/Import 规则强校验）：
  wield-sdk (纯契约 / ToolManifest / 事件 DTO —— 零 Qt、零 FastAPI、零 AI 重库)
      ▲
      ├── wield-gateway (L1 无头网关 / 显存仲裁 / Worker 池 / RAG / MCP —— 严禁 import PySide6!)
      └── wield-app
            ├── core (路径 / TOML配置 / 信封密钥 / SQLite WAL / IPC / 三态自举 / uv组件管理)
            ├── platform (Win32 / macOS 抽象层，业务严禁绕过直调 ctypes)
            ├── ui_kit (100% 零 WebView PySide6-Essentials 主题 / 无边框 / Block-Sealed 渲染)
            ├── workbench (L0 托盘 / Main Dock / 剪贴板总线 / L2 独立宿主)
            └── tools/* (各子工具目录彼此严禁直接 import，跨工具协作一律经 EventBus 或 L1 Gateway)
```

```text
wield/
├── LICENSE                         # [已实现] MIT License
├── THIRD-PARTY-NOTICES.txt         # [已实现] 全栈依赖许可清单（由 tests/compliance/test_licenses.py 校验覆盖率）
├── pyproject.toml / uv.lock        # [已实现] uv 三包 workspace 根配置 + ruff / pyright / pytest / license-audit
├── scripts/                        # [已实现] 零依赖标准库治理与打包脚本（check_docs / check / deps / fetch_uv / fetch_nsis / generate_icons / package / test_*）
├── packaging/
│   ├── assets/                     # [已实现] 双通道品牌图标正本与栅格产物（icon / icon-dev .{svg,png,ico}）
│   ├── nsis/                       # [已实现] NSIS 3.13 每用户安装器与薄 GUI 启动器（wield.nsi / launcher.nsi）
│   └── portable/ | velopack/       # [规划中] 扩展便携脚本与后续热更新接入（便携模式当前已由 .wield-portable 标记支持）
├── launchers/                      # [规划中，V1] 极薄原生双启动器（wieldw.exe / wield.exe，当前由 packaging/nsis/launcher.nsi 承接）
├── packages/
│   ├── wield-sdk/                  # [已实现] 【包 1】src/wield/sdk/{manifest,tool,events,gateway_types,glossary_types,media_types,model_types}.py
│   ├── wield-gateway/              # [已实现] 【包 2】src/wield/gateway/{app,asr_service,config,env_manager,events_sse,telemetry,vram_arbitrator,workers/*}.py
│   │                               # [规划中] routes_openai / routes_anthropic / router / auth / gguf_meta / model_registry / rag / mcp_server
│   └── wield-app/                  # [已实现] 【包 3】src/wield/
│       ├── entrypoint.py           # [已实现] 统一入口（CLI / --gui / --background / --quit-for-update / --list-tools / --tool）
│       ├── core/                   # [已实现] paths / config / db / glossary_store / media_store / gateway_boot / lifecycle / logging_setup
│       │                           # [规划中] secrets (vault.enc 旧记录 56) / ipc / env_manager
│       ├── media/                  # [已实现] asset_catalog / bangumi_client / downloader / hf_hub / mpv_backend / network / player_protocol
│       ├── platform/               # [已实现] protocols.py / windows_chrome.py；[规划中] macos/* (V2 预留)
│       ├── ui_kit/                 # [已实现] theme / frameless / icons / tokens / widgets；[规划中] markdown (block_sealed / ziamath, MVP-2)
│       ├── workbench/              # [已实现] app_shell / main_dock / status_bar；[规划中] clipboard_bus / l2_host (MVP-2)
│       └── tools/                  # [已实现] subtitle_studio / glossary_hub / model_hub / task_queue / settings_center
│                                   # [规划中] snap_pin / lingua_ocr / media_forge / ai_workbench (MVP-2) / voice_dictation / batch_ocr / quick_chat / extensions (V1+)
└── tests/                          # [已实现] unit/ | compliance/(test_licenses.py, test_import_dag.py)
```

* **务实双层扩展契约（低样板快速新增日常小工具）**：
  - **V1 Level 1 单文件脚本（`<30` 行，零 Qt 代码）**：丢入 `extensions/*.py` 热扫描生效，通过 `@action_hook(id, title, accepts, matcher)` 直接挂载至剪贴板智能动作与快捷面板；
  - **V2 Level 2 完整面板（`WieldTool` Protocol + `entry_points(group="wield.tools")`）**：实现 `create_widget`（严禁 import 期重初始化）、`handle_payload`、`can_close`、`shutdown`；扩展 `standalone` 默认锁定 `dock_only`，仅能经 `host_ctx.gateway` 调用算力，独立纯 Python 依赖由内置 `uv.exe` 装入 `extensions/.deps/`。

---

<a id="compliance"></a>
## 八、全栈 MIT 兼容依赖排雷清单 & Windows 关键工程避坑指南

### 8.1 全栈 MIT 开源协议兼容红黄绿一页速查表

> **兼容性说明**：Wield 本项目采用 **MIT License**，与第三方 **Apache-2.0**（组合分发时在 `THIRD-PARTY-NOTICES.txt` 保留对应版权与 NOTICE 声明）、**MIT / BSD / ISC / PSF / zlib/libpng / Unlicense**、**LGPLv3 / LGPL-2.1 动态加载**及 **MPL-2.0 文件级弱著佐权**均 100% 兼容；全栈严禁 GPL/AGPL 强传染依赖，CI 自动化排雷卡点保持不变。

| 风险等级 | 依赖 / 组件名称 | 核实协议 | 强制工程与合规执行要求 |
| :---: | :--- | :--- | :--- |
| 🟢 **绿灯** | `python-build-standalone` 产物、`uv.exe`、`FastAPI`、`Starlette`、`Uvicorn`、`HTTPX`、`httpx-sse`、`Pydantic v2`、`aiosqlite`、`sqlite-vec`、`tomlkit`、`keyring`、`cryptography`、`platformdirs`、`filelock`、`watchfiles`、`psutil`、`nvidia-ml-py`、`comtypes`、`mss`、`windows-capture`、`markdown-it-py`、`Pygments`、`ziamath`、`latex2mathml`、`Lucide`、`rapidocr` (PP-OCRv4/v5，传递依赖 `Shapely` 见黄灯)、`onnxruntime*`、`winrt-Windows.Media.Ocr`、`pypdfium2`、`pypdf`、`reportlab`、`ctranslate2`、`tokenizers`、`sherpa-onnx`、`silero-vad`、`PyAudioWPatch`、`scipy`/`numpy`/`Pillow`、`pysubs2`、`fontTools`、`ahocorasick_rs`、`genanki`、`rjieba`、`huggingface_hub`、`modelscope-hub`、`llama.cpp` (`llama-server`)、`mcp` SDK、`Velopack` | PSF-2.0 / MIT / BSD / ISC / Apache-2.0 / Unlicense | **100% 兼容 MIT**（组合分发时由 `THIRD-PARTY-NOTICES.txt` 自动汇总第三方版权与 Apache-2.0 NOTICE 声明）；模型权重（如 SenseVoice FunASR License）采用按需外部拉取并在 UI 标注来源与许可。 |
| 🟢 **绿灯** | **`NSIS`**（Nullsoft Scriptable Install System，`makensis.exe`） | **zlib/libpng** | **MIT 100% 宽松兼容**，开源及闭源商用衍生分发均零限制；仅作为构建期标准安装器打包工具，分发产物附带对应许可声明即可。 |
| 🟡 **黄灯** | **`PySide6-Essentials` & `shiboken6`** | **LGPLv3** | 严格履行 LGPLv3 §4(d)/(e)：① 严禁 `--onefile`、静态锁死或对调用层加壳/签名锁死阻碍用户替换 Qt DLL，保持标准 `site-packages` 动态加载；② 裁剪仅删未用独立模块/翻译文件，**严禁修改保留的 Qt DLL 二进制**；③ “关于”页与 `THIRD-PARTY-NOTICES.txt` 附带 `LGPL-3.0.txt`、`GPL-3.0.txt` 及对应版本 Qt/PySide6 官方源码链接；④ CI 静态黑名单禁导 `QtCharts`/`QtGraphs`/`QtDataVisualization`/`QtVirtualKeyboard`/`QtShaderTools`/`QtQuickTimeline`/`QtWebEngine*`/`QtWebView`。 |
| 🟡 **黄灯** | **`Shapely`**（`rapidocr` 传递依赖）& **`opencv-python-headless`**（V1 长截图可选扩展） | BSD-3-Clause / Apache-2.0（**Windows wheel 分别内置 LGPL-2.1 `geos_c.dll` 与 `opencv_videoio_ffmpeg*.dll`**） | **均不进入瘦核心**；位于按需隔离的 `envs/ocr-*` / `envs/vision-extra` 标准 `site-packages` 中保持 DLL 动态可替换，并在 `THIRD-PARTY-NOTICES.txt` 附带 LGPL-2.1 声明与对应源码获取链接。 |
| 🟡 **黄灯** | **`pikepdf`**（双层 PDF 无损叠加） | **MPL-2.0**（底层 QPDF Apache-2.0） | 文件级弱著佐权：不修改 `pikepdf` 源码直接 `import` 完全合规，随包附 MPL-2.0 声明即可。 |
| 🟡 **黄灯** | **独立 `ffmpeg.exe` / `ffprobe.exe`（BtbN / gyan.dev）与独立 `mpv.exe`（[mpv.io/installation](https://mpv.io/installation) 索引的官方 Windows 构建）** | **GPLv2+/v3**（含 `x264`/`x265` 等编码与滤镜组件） | **严禁打包进瘦核心、严禁同进程动态/静态链接**；仅由用户按需直连官方源下载（经 `model_hub` `.part` + SHA-256 校验，受纯离线锁守卫）或手动指定本机已有路径，通过独立子进程（`asyncio` / `--wid` + Named Pipe JSON IPC）+ Windows Job Object 臂长隔离调用。 |
| 🟡 **黄灯** | **`pywin32`**（仅若 POC 确认需用） | PSF-2.0（但含 LGPL `adodbapi`） | 优先用 `ctypes + comtypes` 避免引入；若引入必须 CI 断言不包含 `adodbapi`。 |
| 🔴 **红灯** | **`PyQt6` / `PySide6-Fluent-Widgets` / `PyQt-Frameless-Window` / `QtCharts` / `QtGraphs` / `QtDataVisualization` / `QtVirtualKeyboard`** | **GPLv3 / 商业** | **绝对禁止**：直接触发 GPLv3 强传染破坏 MIT 协议。 |
| 🔴 **红灯** | **`PyMuPDF (fitz)` / `Ghostscript` / `Poppler` (`pdf2image`)** | **AGPLv3 / GPLv2-3** | **绝对禁止**：AGPL 第 13 条连带传染本地 HTTP API；以 `pypdfium2 + reportlab + pikepdf` 100% 替代。 |
| 🔴 **红灯** | **`PyAV` (`av`) 官方 PyPI wheel / 直接依赖 `faster-whisper` 原包 / `translators` / `RapidOCRLite` 实验权重** | **内嵌 GPL / 传递 GPL `av` / GPLv3 / OpenRAIL-M** | **绝对禁止**：分别以独立 `ffmpeg` 子进程、零 `av` 的 `ctranslate2 + tokenizers` Whisper Runner、原生 `httpx` 适配器、官方 Apache-2.0 PP-OCRv5/v4 替代。 |
| 🔴 **红灯** | **`QtWebEngine*` / `WebView2` / `LiteLLM` / `llama-cpp-python` / 全量 `modelscope` / `soundcard` / 原版 `jieba`** | 架构/安全/稳定性红线 | **绝对禁止**：分别违背零 WebView、2026 供应链投毒与 500MB 膨胀、Win CUDA 编译地狱、巨依赖膨胀、NumPy 2 崩溃及 Python 3.12 `pkg_resources` 失效。 |

* **CI 自动化合规卡点（`tests/compliance/`，覆盖主 `app/.venv` + 全部 `envs/*` 组件环境锁文件）**：① 每个 PR 强制运行 `uv run pip-licenses --from=mixed --format=json`（除显式登记的黄灯条目 `PySide6-Essentials`/`shiboken6`/`pikepdf`/`Shapely`/`opencv-python-headless` 外，检出任何 `GPL`/`AGPL`/`SSPL`/`Commercial` 直接阻断合并）；② **显式包名黑名单硬拦截**（防止 `av` 等 PyPI 元数据仅标 BSD 却内嵌 GPL 二进制的依赖绕过许可证扫描）：黑名单涵盖 `av`、`faster-whisper`、`PyMuPDF`、`fitz`、`pymupdf4llm`、`translators`、`litellm`、`PyQt6`、`PySide6-Fluent-Widgets`、`PySide6-Addons`、`PySide6-WebEngine`；③ AST 静态扫描禁止 `PySide6` 出现在 `wield-gateway`，并禁止全仓库导入黑名单 Qt 模块。

### 8.2 Windows + NVIDIA CUDA 关键工程保命速查表（Top 16 高危深坑）

| 类别 | 高危深坑 | 致命症状 | Wield 架构级根治铁律 |
| :--- | :--- | :--- | :--- |
| **显存与 CUDA** | **1. 同进程释显存失败 & 僵尸 Worker** | `empty_cache()` 后仍残 300MB–1.2GB；强杀网关后子进程永久霸占 8GB 显存 | 零 CUDA 控制面 + Per-Slot 子进程 + **`CREATE_SUSPENDED → AssignProcessToJobObject(KILL_ON_JOB_CLOSE) → ResumeThread`** |
| **显存与 CUDA** | **2. WDDM 下 NVML 进程显存 `N/A` & 中文 PDH 报错 & Sysmem 掉速** | 查不到各进程显存；中文 Win 下 `PdhAddCounterW` 报 `NO_OBJECT`；超显存换出内存暴跌至 2 tok/s | `nvidia-ml-py` + **纯 `ctypes` `PdhAddEnglishCounterW` 查 `\GPU Process Memory(*)\Dedicated & Shared Usage`** + 扣 `>=1024MB` WDDM 余量 + GGUF 护栏 |
| **显存与 CUDA** | **3. ORT 命名空间冲突 & CUDA 12 Error 126** | `onnxruntime`/`-gpu`/`-directml` 同装互覆崩毁；无全局 CUDA 报 LoadLibrary 126 | `uv` 隔离 `envs/*` 按硬件三选一；OCR/VAD 首行调 **`onnxruntime.preload_dlls()`**，ASR 调 `os.add_dll_directory()` |
| **GUI 与截屏** | **4. 混合 HiDPI 截屏偏移模糊** | 4K 150% + 1080P 100% 跨屏截图错位发虚 | `PerMonitorV2` + `PassThrough` + **每屏独立预热 Overlay（严禁单窗跨屏）** + 物理像素抓取 + `setDevicePixelRatio(dpr)` |
| **GUI 与截屏** | **5. 无边框窗口最大化溢出 & 失 Snap Layouts** | `FramelessWindowHint` 遮挡任务栏且丢 Win11 分屏菜单 | 拦截 `WM_NCCALCSIZE`（最大化缩进 `rcWork` + `SM_CXPADDEDBORDER`）+ `WM_NCHITTEST` 最大化钮返回 **`HTMAXBUTTON (9)`** |
| **GUI 与截屏** | **6. UIA 控件探测拖卡主线程 & 管理员窗热键失灵** | 划鼠标截图卡顿；在管理员终端按热键无反应 | UIA 探测强制放**独立后台 COM STA 线程（30Hz 去抖）**；全局热键默认 100% 用豁免 UIPI 的 **`RegisterHotKey`** |
| **多进程与 Shell** | **7. 独立工具任务栏叠图标 & 固定出白纸** | 独立小丸与主窗堆叠，固定任务栏重启变主窗 | 独立 L2 在 `QApplication` 前设 `SetCurrentProcessExplicitAppUserModelID`；同进程拆离窗先写 **`Relaunch*` 再写 `PKEY_AppUserModel_ID`**；`.lnk` 同步写入 |
| **多进程与 Shell** | **8. 后台唤起闪黄灯 & 提权管道拒连** | 双击快捷方式主窗不置顶；管理员 L0 拒连普通进程 | 次实例先调 **`AllowSetForegroundWindow(primary_pid)`**；`QLocalServer` 必设 **`UserAccessOption`** |
| **多进程与 Shell** | **9. 多选文件右键弹 50 窗 & 代理击穿隐私锁** | 选 50 图右键弹 50 进程；`HTTP_PROXY` 把本机流量送外网 | `wieldw.exe` 控制面做 **150ms 批处理聚合**；本机 `httpx` 硬设 **`trust_env=False`** + `OfflineGuardedTransport` 仅放行回环与经 loopback 校验的 `localhost` |
| **媒体与字幕** | **10. ASS 滤镜路径转义崩溃 & 缺字体豆腐块** | 盘符/中文/方括号报错；漏扫 `%LOCALAPPDATA%\...\Fonts` | **`cwd=temp_dir` + 短 ASCII `sub.ass`**；托管含用户字体目录与缓存的 `fonts.conf` + `pysubs2`/`fontTools` 预检 |
| **媒体与字幕** | **11. NVENC 退化、HDR 字幕发灰与子进程黑框** | 只传 `-cq` 无效；HDR 叠字幕发白；弹出 cmd 黑框 | 必配 `-rc vbr -cq -b:v 0` + 1 帧真机探针；**先 Tone-map 转 `yuv420p` 再烧字幕**；子进程强制 `CREATE_NO_WINDOW` |
| **OCR 与音频** | **12. Whisper 静音幻觉 & WASAPI 静音停包** | 静音疯吐水印；远端沉默 20 分钟导致双轨时间轴抽空错位 | 强制前置 CPU ONNX `silero-vad` + `condition_on_previous_text=False`；WASAPI Loopback 按 **`time.monotonic_ns()` 自动补静音帧** |
| **OCR 与音频** | **13. ReportLab `.ttc` 报错 & 术语短词误匹配** | 直传 `msyh.ttc` 失败；术语 `AI` 误命中 `WAIT` | 用独立 `.ttf`/Glyphless TTF + `ToUnicode` + `setHorizScale`；`ahocorasick_rs` 对纯 ASCII 强制词边界校验 |
| **存储与安全** | **14. Credential Manager 2,560 字节上限崩盘** | `keyring` 存多 Key JSON 超 1,280 UTF-16 字符报错 | 信封加密：`keyring` 仅存 **32 字节（44 字符）主密钥**，真实凭据 AES-256-GCM 存 `vault.enc` |
| **存储与安全** | **15. SQLite WAL 多进程 `SQLITE_BUSY`** | 默认 `DEFERRED` 升级写锁绕过 `busy_timeout` 报错 | 单写主分库 + 全写事务强制 **`BEGIN IMMEDIATE`** + `busy_timeout=5000` + 禁删 `-wal`/`-shm` |
| **打包与环境** | **16. 便携跨盘失效 & `-I` 丢 `site-packages` & 脏 `PYTHONPATH`** | 移动盘符后 `pyvenv.cfg` 失效；直启 `runtime/python -I` 找不到包；受宿主旧包污染 | 启动器拉起 **`app/.venv/Scripts/pythonw.exe -I`** + `<1ms` 原子自愈重写 `pyvenv.cfg` `home` 绝对路径（`env_manager` 同理自愈 `envs/*`）+ `PYTHONNOUSERSITE=1` + `PYTHONUTF8=1` |

---

<a id="delivery-poc"></a>
## 九、分阶段工程实施路线与首批高风险 POC 验证清单

### 9.1 分阶段工程交付矩阵（严格对齐 9A / 6A / 7A / 8A）

| 阶段 | 基础设施与打包 | 零 WebView GUI 与视觉语言 | L1 网关与大模型工作台 | 媒体工坊与语音字幕 | 验收红线（Done Criteria） |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **MVP-1**（v0.1 5 区工作台壳 + 字幕工坊普通话离线 ASR 闭环） | 已落地 `uv` 三包 Workspace 与 DAG/包名黑名单/License CI 卡点；Local-First 四分目录、原子 TOML 配置、`workspace.db`（SQLite WAL + 万级媒体索引 + FTS5 跨文件字幕全文检索）、`gateway.db`；L0/L1 进程与 `QLocalServer`；~100MB 瘦核心 Portable 极速自用闭环 | `PySide6-Essentials` + 自研 Win11 无边框/Mica Alt/Token 主题 + **5 区原生主工作台壳**（左侧图标活动栏 / 可折叠左侧边栏 / 主面板 / 可选可折叠右侧边栏 / 可选底部控制命令栏 / `28px` 全局状态栏）；左侧图标栏独立 **`model_hub` 模型与组件下载管理页**（ASR/VAD、`ffmpeg`/`ffprobe`/`mpv`、`envs/asr-*` `.part` 断点续传与 SHA-256 校验、自定义 `<WIELD_MODELS_DIR>` 与 `HF_ENDPOINT`、离线锁阻断） | 自研 FastAPI 无头网关（`127.0.0.1:11480`、SSE 事件流、槽位路由、纯离线隐私锁 `OfflineGuardedTransport`）；Per-Slot Job Object + NVML/`PdhAddEnglishCounterW` + `Panic Free VRAM`；隔离 `envs/asr-*` 普通话离线 ASR 流式作业服务 | **字幕工坊（Subtitle Studio）**：虚拟化 10,000+ `.mp4`/`.ts`/`.flv` 本地录播浏览 + 独立 `mpv.exe` 臂长子进程内嵌播放（`MediaPlayerBackend`、`--wid` + Named Pipe JSON IPC + Job Object）+ `ffmpeg` 16kHz PCM → 强制 CPU ONNX `silero-vad` → 可插拔 `ASREngine`（默认 `sherpa-onnx` `SenseVoiceSmall` INT8/FP32，可选 `Paraformer-zh` 与零 `av` `ctranslate2 + tokenizers` Whisper `large-v3-turbo`）→ SSE 流式时间轴、点击时间戳精准跳转、跟随高亮、FTS5 跨录播检索与 SRT/TXT 导出 | ① 10,000+ 录播条目虚拟化浏览零卡顿，全站零 WebView；② 端到端跑通“边 VAD+ASR 流式出普通话字幕 → 点击时间戳精准跳转 `mpv.exe` 播放 → FTS5 跨录播检索直达”；③ 纯离线锁（含 `model_hub`）0 字节外发、`Panic Free` `<1.5s` 归零、退出零孤儿进程且 CI 0 违规依赖 |
| **MVP-2**（v0.2 视觉 AI 闭环 + 现代小丸 + 剪贴板 + NSIS 安装版） | 落地 **L2 隔离重任务进程舱**（现代小丸独立 L2 顶窗，关窗 100% 释内存 + 崩溃恢复）与 L2 Media Job Object；P0 剪贴板历史底座（含隐私过滤）；信封加密 `vault.enc`；补齐标准 **NSIS `3.13` 免管理员双通道安装版**（`packaging/nsis/wield.nsi`，`RequestExecutionLevel user` + Solid LZMA）与 `wield-dev-test` 演练 | `<150~200ms` 混合 HiDPI 零偏移热态截屏与基础标注/贴图；`RegisterHotKey` + 三层无侵入划词 + 文本预处理；`RapidOCR`（隔离 `envs/ocr-*`）+ `WinRT` 兜底；大模型工作台（Block-Sealed 流式 Markdown/代码/`<think>`、**`ziamath + latex2mathml` 原生矢量公式**、基础表格与 10–15 助手） | OpenAI 兼容面聚合云端 + 外接 Ollama/LM Studio、内部 `/internal/ocr` 与 `/v1/audio/transcriptions`；跨模态 OCR/ASR/外部 Ollama 互斥保护与 WDDM `Shared Usage` 溢出告警 | 现代小丸媒体工坊（复用独立 `ffmpeg`/`ffprobe`、CPU CRF + **NVIDIA NVENC + 1 帧探针** + 无损 Remux/Demux + ASS `cwd` 硬压与缺字体预检 + 串行批量队列） | ① Cursor 与内部工具共用单网关免重复填 Key；② 混合 HiDPI 截图零偏移 `<200ms` 并跑通“截图→OCR→翻译/问 AI”与“现代小丸 NVENC+ASS 硬压”；③ 剪贴板屏蔽隐私格式、L2 关窗 100% 释放内存、NSIS `3.13` 安装演练通过 |
| **V1**（v1.0 主力生产力完全体） | 三态网关协同完全体（Single-Flight 双锁 + 空载退出）；**8 个固定 `tool_id` 按各自 `StandaloneMode` 开放完整独立形态**（模式 B 拆离/模式 C `.lnk`+`AUMID`/`wield://`/CLI/HKCU 150ms 多选聚合右键/模式 D 听写/`wield gateway` 无头 CLI）；**剪贴板 Smart Detection 智能嗅探**；**全局热键冲突看板 / 应用黑白名单 / 游戏免打扰**；自研 Rust/C 薄双启动器 + `uv` 增量热更新；开放 `@action_hook` 脚本扩展 | 升级千轮 **`VirtualizedBlockViewport`** + 宽表 `QTableWidget` + 一问多答/分支/Quick Chat；HDR WGC 截图/轻录屏、后台 STA UIA 探测、活贴图穿透、长截图；多引擎并排对比翻译 + **`ahocorasick_rs` 全域术语表** + `genanki`；**无 AGPL 双层 PDF OCR**（`pypdfium2+reportlab+pikepdf`）；P1 图片/PDF 工具箱 | **Anthropic `/v1/messages`** 双轨转译；虚拟 Key 预算限额 + LAN/CORS 开关；完整四级优先级 + 无感 Auto-Evict + **GGUF v3 绿/黄/红护栏**；自托管 **`llama-server`** + `huggingface_hub`/可选 `modelscope-hub` + **Ollama/LM Studio 零拷贝挂载**；**`SQLite FTS5 (rjieba) + sqlite-vec` 混合 RAG** + MCP Client | QSV/AMF 全厂商硬编 + 4K 10bit/HDR `libplacebo` + VFR `-fps_mode cfr` + 无损可视化快剪 + 一图流/GIF/MediaInfo；**`sherpa-onnx` 按住说话听写** + **`PyAudioWPatch` 双轨内录纪要** + LLM 语义断句/反思翻译字幕工坊 | ① Claude Code + Cursor 同挂无头 `wield gateway` 受虚拟 Key 保护；② 纯离线锁抓包 0 字节外网流量；③ 零拷贝挂载 Ollama GGUF 同享 VLM 识图与对话；④ 8 个固定子应用按各自模式无主窗独立运行，全部 7 个 GUI 独立子应用任务栏零叠图标 |
| **V2 / 远期**（v2.0 生态与跨端） | 无人值守系统服务；开放 `WieldTool` 插件 SDK；增量多端同步；复用同一流水线适配 **macOS Apple Silicon (`aarch64-apple-darwin`)** | 落地 **macOS 8 个 `PlatformBackend` 实现** + TCC 权限体检向导；对外 OCR HTTP API | 挂载 **`FastMCP` Streamable HTTP `/mcp`**（`lifespan` `AsyncExitStack` 托管）外放 RAG/术语表/OCR；OpenAI `/v1/responses`；可选 `LanceDB` 百万级扩展；macOS Metal 探针 | `sherpa-onnx` 零 PyTorch 说话人分离 + 独立 `envs/vocal-sep`（或纯 ONNX UVR MDX-Net）人声分离 + 本地 TTS 配音闭环；macOS VideoToolbox 与音频捕获侧车 | ① 外部 IDE 经 `/mcp` 直接检索 Wield 知识库；② 架构平滑支撑持续扩展与 macOS 端迁移 |

### 9.2 正式编码前首批 5 个高风险 POC 验证清单（建议 3–5 天内收口）

在投入全面业务开发前，优先用极小独立探针脚本将架构中最具不确定性的 5 个硬核风险 100% 实证消解（进度与验收跟踪正本见[路线与验收](../delivery/roadmap.md#poc)）：

| POC 编号 | 验证目标（高风险核验点） | 建议工期 | 量化通过红线 | 失败备选预案 |
| :---: | :--- | :---: | :--- | :--- |
| **POC-1** | **Win11 原生无边框 + 混合 HiDPI 零偏移热态截图 + `comtypes` AUMID** | 1 天 | 在 150%+100% 混合屏下，`WieldFramelessChrome` 触发 Win11 Snap Layouts；每屏独立预热 Overlay 抓屏 `<120ms` 且 1px 网格测试图零偏移；纯 `comtypes` 写 `.lnk` 与 `SHGetPropertyStoreForWindow` 实现独立任务栏分组 | 若 `comtypes` 封装 `PROPVARIANT` 过于繁琐，`.lnk` 写入模块切至白名单 `pywin32`（CI 禁打 `adodbapi`） |
| **POC-2** | **零 WebView Block-Sealed 流式渲染 + `ziamath` SVG（提前验证 MVP-2 公式链路防返工）+ 滚动帧率压测** | 1 天 | 模拟 100 tok/s 含代码块/`<think>`/复杂矩阵公式的 SSE 流，UI 线程 CPU `<5%`、零重排闪烁、划选不丢焦点；`ziamath` 后台编译暗/亮色公式锐利无异常；80 轮窗口化滚动稳定 `>=60fps` | 若部分复杂 TeX 宏 `latex2mathml` 覆盖不足，前置一层 ~50 行正则宏规整器并保底原样等宽徽章 |
| **POC-3** | **零 CUDA 网关 + Per-Slot Job Object + NVML/`PdhAddEnglishCounterW` 确定性显存归零** | 1 天 | L1 控制面空载 RSS `<60MB`；在简体中文 Windows 下调用 `PdhAddEnglishCounterW` 精确读出受管 CUDA 子进程 PID 的 `Dedicated/Shared Usage`；执行 `TerminateJobObject` 及直接任务管理器强杀 L1 两种场景下，1.5s 内显存 100% 归零且零孤儿进程 | 若极少数精简版/计数器注册表受损环境 PDH 不可用，降级为 NVML 全局可用显存 + 托管槽位账本估算并提示 `lodctr /R` 修复 |
| **POC-4** | **瘦核心 `python-build-standalone + uv` 便携迁移自愈 + 隔离 CUDA Worker + FFmpeg ASS 挂载** | 1 天 | 验证 `app/.venv/Scripts/pythonw.exe -I` + `pyvenv.cfg` `<1ms` 自愈在**绿色便携包跨盘符迁移至含中文空格路径**后正常启动并唤起隔离 `envs/ocr-cuda`（`onnxruntime.preload_dlls()` + `RapidOCR` PP-OCRv5 GPU 推理无 Error 126）；验证中文/空格/方括号路径 ASS 经 `cwd` 短挂载 + 托管 `fonts.conf` + `hevc_nvenc` 无错硬压；实测瘦核心 Solid LZMA / LZMA2 压缩包体积 `<=115MB`（严守不修改任何保留 Qt DLL） | 若 `PySide6-Essentials` 初始压缩略超 115MB，细化删除未用独立 Qt 模块/非中英翻译包（不改保留 DLL，严格满足 LGPLv3 动态替换） |
| **POC-5** | **SQLite WAL 分库并发 + `QLocalServer` 提权互连与前台焦点移交** | 0.5 天 | L0/L1/L2 并发读写压测 1000 次事务 0 次 `SQLITE_BUSY`；管理员运行 L0 时普通权限次实例经 `QLocalSocket` 成功连接、通过 `AllowSetForegroundWindow` 丝滑置顶且 50 次并发右键聚合为单次任务 | 若极端高频下 `workspace.db` 出现偶发锁等待，将 L2 写操作统一收口走 L0 控制面队列批写 |

---

### 9.3 已确认立项基线与下一步工程执行起点

以下工程基线与补充调整均已由用户最终拍板并归档落盘：

1. **全栈技术选型与法务口径定案**：项目采用 **`MIT License`**（兼容第三方 Apache-2.0 / MIT / BSD / ISC / zlib/libpng / LGPLv3 动态加载 / MPL-2.0，严格执行零 GPL/AGPL 排雷与 CI 包名黑名单）；核心基线锁定 **`CPython 3.12`** + **`PySide6-Essentials (6.12.x)`**（绝对零 WebView）+ **`python-build-standalone / uv` + `NSIS`（`makensis.exe`）** 瘦核心隔离环境与免管理员标准安装器 + 自研 **`FastAPI/Uvicorn/HTTPX`** L1 网关（默认 `127.0.0.1:11480` + SSE）+ **7 大产品能力 / 8 个静态 `tool_id`** 固定独立运行清单。
2. **默认官方源直连策略**：PyPI、Hugging Face 等所有依赖与模型拉取均**默认直连官方源**，不预置国内镜像模板，同时在配置层保留用户自定义 Index URL / `HF_ENDPOINT` / 外部下载直链及可选 `modelscope-hub` 的扩展能力。
3. **工程启动顺序**：已完成 `uv` 三包 Monorepo 骨架（含 MIT `LICENSE` 与 AC-02 CI 合规卡点）及 `POC-1`～`POC-5` 全部高风险量化探针，当前进入 **MVP-1（5 区原生工作台壳 + L1 无头网关 + `model_hub` 模型与组件下载中心 + 字幕工坊普通话离线 ASR 与 `mpv.exe` 时间戳跳转浏览器）** 实施阶段，随后推进 **MVP-2（视觉 AI 闭环 + 现代小丸媒体工坊 + 完整大模型工作台 + P0 剪贴板历史 + NSIS `3.13` 双通道安装版）**。
