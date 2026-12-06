# Wield 交付路线与验收正本

本页是 Wield 阶段划分（`M1` → `MVP-1` → `MVP-2` → `V1` → `V2`）、MVP 范围边界、编码前量化探针（`POC-1`～`POC-5`）、黑盒验收场景（`AC-01`～`AC-08`）与上游平台风险台账（`OSS-001`～`OSS-006`）的唯一正本。产品需求详见[产品需求正本](../requirements.md#modules)，技术蓝图详见[系统架构](../design/architecture.md#baseline)，当前进行中的任务在 [GitHub Issues](https://github.com/chialecode/wield/issues)。不得把本页的规划项当成已验收结论。

<a id="principles"></a>
## 1. 交付原则

- **先治后建、探针先行、两步 MVP 闭环**：先完成 `M1` 治理、文档与门禁骨架，再在正式业务编码前集中跑通 `POC-1`～`POC-5` 消解 Windows/CUDA/HiDPI/便携环境五大不确定性，随后按 `MVP-1`（视觉 AI 闭环）与 `MVP-2`（媒体与离线字幕闭环 + NSIS 安装版）两步产出真实日常生产力（[DEC-015](../decisions.md#dec-015)）。
- **核心红线在任何阶段绝不放宽**：绝对零 WebView（[DEC-009](../decisions.md#dec-009)）、MIT 零 GPL/AGPL 传染与包名黑名单（[DEC-017](../decisions.md#dec-017)）、L1 零 CUDA 控制面与 Per-Slot Job Object 确定性释显存、纯离线隐私锁 0 字节外发（[DEC-014](../decisions.md#dec-014)）、全小写双通道隔离（[DEC-004](../decisions.md#dec-004)）与安静回环测试铁律在每一阶段均强制生效。
- **以单 issue 小 PR 交付**：阶段只是能力分组；实际研发按单 issue 小 PR 推进，严格区分**实现完成**、**独立审查通过**与**用户实机验收**三件事（[开发流程](../dev-rules/workflow.md#change-loop)）。

<a id="stages"></a>
## 2. 阶段交付路线（M1 → MVP-1 → MVP-2 → V1 → V2）

| 阶段 | 阶段主题与核心交付边界 | 覆盖需求索引 | 对应验收 | 状态 |
| :--- | :--- | :--- | :--- | :--- |
| **M1** | **仓库治理、Gen-2 文档架构与质量门禁骨架**（Issue #1）：不可改写空 README 根提交、`main-protection` 规则集与零第三方 Action 白名单镜像；根治理入口（`AGENTS.md`/`CLAUDE.md`/`REVIEW.md`/`LESSONS.md`/`CONTRIBUTING.md`/`SECURITY.md`/`CHANGELOG.md`/`THIRD-PARTY-NOTICES.txt`）；Gen-2 10 份核心文档（无损归位 `requirements.md` 与 `design/architecture.md`）；`.githooks/`（`pre-push` + DCO `prepare-commit-msg`）；`.github/workflows/{ci,release}.yml`；零依赖 Python 3.12 门禁与工具脚本（`check_docs.py`、`check.py`、`deps.py`、`fetch_nsis.py` 及离线单测） | `NFR-DEV-001`（基线） | `AC-01` | **已实现** |
| **MVP-1** | **底座、共享 AI 网关与视觉 AI 闭环（v0.1）**：初始化 `uv` 三包 Monorepo（`wield-sdk` / `wield-gateway` / `wield-app`）与 CI 许可/包名黑名单/DAG 静态卡点；集中跑通 `POC-1`～`POC-5`；Local-First 四分目录（支持非系统盘 `<WIELD_MODELS_DIR>` 与外部目录只读挂载）、信封加密 `vault.enc`、单写主分库 SQLite WAL；L0 单实例与 `QLocalServer` + L1 无头脱离网关（`127.0.0.1:11480`、OpenAI 兼容面、SSE 事件流、语义槽位、聚合云端 + 外接 Ollama/LM Studio、纯离线隐私锁、Per-Slot Job Object + NVML/`PdhAddEnglishCounterW` + `Panic Free VRAM`）；零 WebView Win11 原生外壳与精简工作台（Block-Sealed 流式 Markdown/代码/`<think>`/5–10 助手）；`<200ms` 混合 HiDPI 零偏移热态截屏贴图与基础标注、无侵入划词与单主引擎翻译（含文本预处理）、轻量离线 `RapidOCR`（隔离 `envs/ocr-*`）+ `WinRT` 兜底；~100MB 瘦核心 Portable `.zip` 极速自用闭环 | `FR-GW-001..004`（基础）、`FR-WB-001`、`FR-VIS-001..003`（基础）、`FR-EXT-002`（模式 A/D）、`NFR-UI-001`、`NFR-LIC-001`、`NFR-PERF-001`、`NFR-VRAM-001`、`NFR-PRIV-001`、`NFR-PLAT-001` | `AC-02`、`AC-03`、`AC-04`、`AC-05` | 待实现 |
| **MVP-2** | **媒体工坊、离线转字幕、剪贴板底座与 NSIS 安装版（v0.2）**：落地 L2 隔离重任务进程舱（独立 L2 顶窗、关窗 100% 释内存、自有 Media Job Object）；P0 剪贴板历史底座（含 Windows 三大隐私格式过滤）；工作台补齐原生矢量 LaTeX 公式（`ziamath + latex2mathml`）、基础表格与 10–15 助手；网关内部启用 `/v1/audio/transcriptions` 与 WDDM `Shared Usage` 溢出告警；按需下载独立 `ffmpeg`/`ffprobe` + 现代小丸（CPU CRF + NVIDIA NVENC 与 1 帧真机探针 + 无损 Remux/Demux + ASS `cwd` 挂载硬压与缺字体预检 + 串行队列）；强制前置 `silero-vad` ONNX + 零 `av` 的 `ctranslate2 + tokenizers` 轻量 Whisper Runner 离线转 SRT/TXT；补齐固定校验和 NSIS `3.13` 免管理员安装版（`packaging/nsis/wield.nsi`、`wield`/`wield-dev` 全小写双通道与 `wield-dev-test` 演练，接入 `Release Build Check`） | `FR-WB-002`、`FR-MF-001..003`、`FR-VIS-004`（MVP-2）、`FR-EXT-001`（历史底座）、`NFR-PKG-001` | `AC-06`、`AC-07` | 待实现 |
| **V1** | **跨模态显存完全体、固定独立清单与主力替代版（v1.0）**：三态网关协同完全体（Single-Flight 双锁 + 空载自退）；官方固定 8 个 `tool_id` 全量开放各自 `StandaloneMode`（拆离浮窗 / `.lnk`+`AUMID` / `wield://` / CLI / 150ms 多选聚合右键 / `wield gateway` 无头 CLI）；自研 Rust/C 薄双启动器（`wieldw.exe`/`wield.exe`）与 `uv` 增量热更新；剪贴板 Smart Detection 智能嗅探、热键冲突看板与游戏免打扰；网关补齐 Anthropic `/v1/messages`、分客户端虚拟 Key 预算、LAN/CORS 开关、自托管 `llama-server`、官方源直连模型下载（`huggingface_hub`/可选 `modelscope-hub`）、Ollama/LM Studio 零拷贝挂载、GGUF v3 绿/黄/红护栏与完整四级优先级 Auto-Evict；工作台升级千轮 `VirtualizedBlockViewport`、一问多答/分支/Quick Chat、`SQLite FTS5 (rjieba) + sqlite-vec` 混合 RAG 与 MCP Client；媒体工坊补齐 QSV/AMF、4K 10bit/HDR `libplacebo`、VFR、无损快剪、一图流/GIF/MediaInfo；视觉语言补齐 HDR WGC/UIA 探测/活贴图/长截图/轻录屏、多引擎对比翻译 + `ahocorasick_rs` 全域术语表 + `genanki`、无 AGPL 双层 PDF OCR、`sherpa-onnx` 按住说话实时听写、`PyAudioWPatch` 双轨内录会议纪要与 LLM 字幕工坊；P1 图片/PDF 工具箱与 `@action_hook` 脚本扩展 | `FR-GW-003..005`（V1）、`FR-WB-003..004`（V1）、`FR-MF-004`、`FR-VIS-002..005`（V1）、`FR-EXT-001..004`（V1） | `AC-08` | 待实现 |
| **V2** | **生态反哺、无人值守服务与 macOS 适配（v2.0 / 远期）**：网关升级系统级无人值守部署、挂载 `FastMCP` Streamable HTTP `/mcp` 外放 RAG/术语表/OCR、开放 OpenAI `/v1/responses` 与可选 `LanceDB`；开放 `WieldTool` 插件 SDK 与增量多端同步；补齐 `sherpa-onnx` 零 PyTorch 说话人分离、独立 `envs/vocal-sep` 人声分离与本地 TTS 配音闭环、对外 OCR HTTP API；落地 macOS Apple Silicon 8 个 `PlatformBackend` 实现、Metal 统一内存探针与 VideoToolbox 适配 | `FR-GW-005`（V2）、`FR-WB-004`（V2）、`FR-VIS-005`（V2）、`FR-EXT-004`（V2） | 随 V2 拆单补齐 | 待实现 |

<a id="mvp-scope"></a>
### 2.1 MVP（MVP-1 + MVP-2）与后续迭代范围边界

| 能力域 | MVP 必须贯通的闭环（MVP-1 + MVP-2） | 延后至 V1 / V2 深化（或暂缓池） |
| :--- | :--- | :--- |
| **网关与模型底座** | `127.0.0.1:11480` OpenAI 兼容端点、SSE 事件流、语义槽位、聚合云端 + 外接 Ollama/LM Studio + 托管轻量 OCR/ASR、纯离线隐私锁、`Panic Free VRAM`、Per-Slot Job Object 与 NVML/PDH 监控 | Anthropic `/v1/messages`、分客户端虚拟 Key 预算、LAN/CORS、自托管 `llama-server`、GGUF 绿/黄/红护栏、完整四级 Auto-Evict（V1）；`/mcp` 外放与 `/v1/responses`（V2） |
| **原生大模型工作台** | 零 WebView Win11 原生界面、Block-Sealed 流式 Markdown/代码/`<think>`、原生矢量 LaTeX 公式与表格（MVP-2）、10–15 精选助手 | 千轮虚拟滚动、一问多答对比、对话分支、Quick Chat 拆离窗、本地混合 RAG 与 MCP Client（V1） |
| **媒体与离线字幕** | 按需独立 `ffmpeg` 子进程、CPU CRF + NVIDIA NVENC（1 帧探针）、Remux/Demux、ASS `cwd` 硬压与缺字体预检、串行队列；强制 `silero-vad` ONNX + 零 `av` 轻量 Whisper Runner 输出词级 SRT/TXT | QSV/AMF、4K 10bit/HDR、VFR、无损快剪、一图流/GIF/MediaInfo、LLM 语义断句与反思翻译字幕工坊、实时听写与 WASAPI 双路内录（V1）；说话人分离/人声分离/TTS（V2） |
| **视觉语言与底座** | `<200ms` 混合 HiDPI 零偏移截屏、基础贴图与标注、一键 OCR/翻译/问 AI、无侵入划词单主引擎翻译（含文本预处理）、P0 剪贴板历史（含隐私格式过滤）、L2 独立重任务顶窗与 NSIS `3.13` 双通道安装包 | UIA 控件探测、活贴图穿透、HDR WGC/长截图/轻录屏、多引擎对比翻译 + 术语表 + Anki、双层可搜索 PDF OCR、固定清单 `.lnk`/`wield://`/CLI/右键直达、Smart Detection、热键冲突看板与 `@action_hook`（V1） |
| **暂缓池（不排入 MVP–V1）** | — | 重型生图/视频节点流（SD/ComfyUI）、多轨 NLE 剪辑、重写浏览器双语插件、通用搜索启动器（uTools/Raycast 赛道）、企业多租户 RBAC |

<a id="poc"></a>
## 3. 正式业务编码前量化风险探针（POC-1～POC-5）

在投入 MVP-1 全面业务编码前，集中用极小独立探针脚本（建议 3–5 天内收口）将架构中 5 个最高不确定性风险 100% 实证消解（详述见[系统架构 §9.2](../design/architecture.md#delivery-poc)）：

| POC 编号 | 验证目标 | 建议工期 | 量化通过红线 | 失败备选预案 | 当前状态 |
| :---: | :--- | :---: | :--- | :--- | :--- |
| **POC-1** | Win11 原生无边框 + 混合 HiDPI 零偏移热态截图 + `comtypes` AUMID | 1 天 | 150%+100% 混合屏下 `WieldFramelessChrome` 原生触发 Win11 Snap Layouts；每屏预热 Overlay 抓屏 `<120ms` 且 1px 网格图 0 偏移；纯 `comtypes` 写 `.lnk` 与 `SHGetPropertyStoreForWindow` 实现独立任务栏分组 | 若 `comtypes` 封装 `PROPVARIANT` 过于繁琐，`.lnk` 写入模块切至白名单 `pywin32`（CI 禁打 `adodbapi`） | 已验证（含局部 `not-run`：非交互桌面抓屏与双物理屏目视；[POC-1 报告](../research/2026-12-06-poc-1-frameless-hidpi-aumid.md)） |
| **POC-2** | 零 WebView Block-Sealed 流式渲染 + `ziamath` SVG + 滚动帧率压测 | 1 天 | 100 tok/s 含代码块/`<think>`/矩阵公式的 SSE 流下，UI 线程 CPU `<5%`、零重排闪烁、划选不丢焦点；`ziamath` 后台编译暗/亮色公式锐利无异常；80 轮窗口化滚动稳定 `>=60fps` | 若复杂 TeX 宏 `latex2mathml` 覆盖不足，前置 ~50 行正则宏规整器并保底原样等宽徽章 | 已验证（真机 4K 160Hz + 无头全通过，正式启用宏规整器与等宽徽章兜底；[POC-2 报告](../research/2026-12-06-poc-2-streaming-markdown-ziamath.md)） |
| **POC-3** | 零 CUDA 网关 + Per-Slot Job Object + NVML/`PdhAddEnglishCounterW` 确定性释显存 | 1 天 | L1 控制面空载 RSS `<60MB`；简体中文 Windows 下调用 `PdhAddEnglishCounterW` 精确读出受管 CUDA 子进程 `Dedicated/Shared Usage`；`TerminateJobObject` 及任务管理器强杀 L1 两种场景下 1.5s 内显存 100% 归零、零孤儿进程 | 若精简版系统 PDH 注册表受损不可用，降级为 NVML 全局可用显存 + 托管槽位账本估算并提示 `lodctr /R` | 已验证（真机 RTX + 离线单测全通过，零孤儿且 `<170ms` 归零；[POC-3 报告](../research/2026-12-06-poc-3-zero-cuda-vram.md)） |
| **POC-4** | 瘦核心 `python-build-standalone + uv` 便携迁移自愈 + 隔离 CUDA Worker + FFmpeg ASS 挂载 | 1 天 | 验证 `app/.venv/Scripts/pythonw.exe -I` + `<1ms` `pyvenv.cfg` 自愈在便携包跨盘符迁移至含中文空格路径后正常启动并唤起隔离 `envs/ocr-cuda`（`onnxruntime.preload_dlls()` 无 Error 126）；验证中文/空格/方括号路径 ASS 经 `cwd` 短挂载 + `fonts.conf` + `hevc_nvenc` 无错硬压；实测瘦核心 Solid LZMA 安装包体积 `<=115MB`（不修改保留 Qt DLL） | 若 `PySide6-Essentials` 初始压缩略超 115MB，细化删除未用独立 Qt 模块与非中英翻译包（不改保留 DLL） | 已验证（真机 4 项 + 离线单测全通过，NSIS `3.13` Solid LZMA `47.14MB`；[POC-4 报告](../research/2026-12-06-poc-4-portable-ocr-ffmpeg-nvenc.md)） |
| **POC-5** | SQLite WAL 分库并发 + `QLocalServer` 提权互连与前台焦点移交 | 0.5 天 | L0/L1/L2 并发读写压测 1000 次事务 0 次 `SQLITE_BUSY`；管理员运行 L0 时普通权限次实例经 `QLocalSocket` 成功连接、借 `AllowSetForegroundWindow` 丝滑置顶且 50 次并发右键聚合为单次任务 | 若极端高频下 `workspace.db` 偶发锁等待，将 L2 写操作统一收口走 L0 控制面队列批写 | 已验证（含局部 `not-run`：跨 UAC 完整级提权互连与桌面置顶观感；[POC-5 报告](../research/2026-12-06-poc-5-sqlite-wal-ipc.md)） |

<a id="acceptance"></a>
## 4. 黑盒验收场景（AC-01～AC-08）

每条场景均为可独立复现的黑盒端到端检验标准；自动化回环验证与用户真实环境人工验收分开声明：

| 编号 | 关联需求 | 可复现黑盒验收场景 | 当前状态 |
| :--- | :--- | :--- | :--- |
| **AC-01** | `NFR-DEV-001` | **M1 仓库治理、主干保护、文档门禁与 CI 契约**：核验 `origin/main` 根提交 `cca2a60f` 为带 DCO 签名的 0 字节 `README.md`；回读远端确认 `main-protection` 规则集（`28843023`）生效且唯一必需检查为 `repository-quality`、Actions 仅放行 40 位 SHA 白名单；运行 `python -B scripts/check.py --quick` 与 `scripts/test_*.py` 全通过，对注入断链、缺锚点、YAML 头、Windows 盘符绝对路径与敏感凭据的隔离夹具均准确非零拦截 | 已实现 |
| **AC-02** | `NFR-UI-001`、`NFR-LIC-001`、`NFR-DEV-001` | **零 WebView、MIT 许可排雷与三包单向 DAG 合规卡点**：运行 `tests/compliance/test_licenses.py` 与 `test_import_dag.py`，验证全工作区与组件环境零未登记 GPL/AGPL 依赖、包名黑名单（`av`、`faster-whisper`、`PyMuPDF`、`PyQt6`、`PySide6-WebEngine`、`litellm` 等）注入即阻断、`wield-gateway` 零 `PySide6` 引用、`tools/*` 零横向互导且 `LICENSE` 与 `THIRD-PARTY-NOTICES.txt` 完整合规 | 已实现 |
| **AC-03** | `FR-GW-001`、`FR-GW-002`、`NFR-PRIV-001` | **共享本地 AI 网关与纯离线隐私锁 0 字节外发**：外部客户端（如 Cursor / 沉浸式翻译）与内部工作台/OCR/翻译共用 `127.0.0.1:11480` 单网关免重复填 Key；在配置外部 `HTTP_PROXY` 环境变量的环境下开启状态栏纯离线隐私锁，发起云端模型与域名请求均在传输层被 `OfflineGuardedTransport` 拦截返回 HTTP `403`（`offline_privacy_lock_active`），外部探针与代理服务器收到 **0 字节**，本机 `127.0.0.1` 与经 loopback 校验的 `localhost` 本地推理仍正常工作 | 待实现（MVP-1） |
| **AC-04** | `FR-GW-003`、`NFR-VRAM-001` | **零 CUDA 控制面、Per-Slot Job Object 与 `<1.5s` 显存归零**：验证 L1 控制面空载 RSS `<60MB` 且 0 MB VRAM；拉起独立算力槽位后通过 `PdhAddEnglishCounterW` 读出真实进程 `Dedicated/Shared Usage`；执行 `Panic Free VRAM` 以及模拟任务管理器强杀 L1 进程两种场景，均在 `<1.5s` 内将全部受管显存归零且系统无残留孤儿 Worker 进程 | 待实现（MVP-1） |
| **AC-05** | `FR-WB-001`、`FR-VIS-001..003`、`NFR-PERF-001`、`NFR-PLAT-001` | **MVP-1 混合 HiDPI 零偏移视觉 AI 闭环**：在主屏 4K @ 150% + 副屏 1080P @ 100% 环境下按热键 `<200ms` 冻结截屏，校验 1px 网格图零偏移且贴图锐利；经工具条一键流转离线 `RapidOCR`、单主引擎划词翻译（含 PDF 断行与变量名拆分预处理）及零 WebView 流式工作台（Block-Sealed 代码高亮与 `<think>` 折叠），全程无 WebView 进程 | 待实现（MVP-1） |
| **AC-06** | `FR-MF-001..003`、`FR-VIS-004`、`FR-EXT-001`、`NFR-PERF-001` | **MVP-2 现代小丸 + 离线字幕工坊 + L2 关窗释内存闭环**：对含中文/空格/方括号路径的视频执行“无损抽音轨 → 强制 `silero-vad` ONNX 过滤静音 + 零 `av` 轻量 Whisper Runner 输出词级 SRT（静音段零幻觉）→ 现代小丸 NVIDIA NVENC（1 帧探针通过）+ ASS `cwd` 挂载与缺字体预检硬压成品”；验证剪贴板历史屏蔽密码管理器隐私格式；关闭 L2 媒体/字幕顶窗后确认 L2 进程彻底退出、内存 100% 归还操作系统且 L0/L1 零受影响 | 待实现（MVP-2） |
| **AC-07** | `NFR-PKG-001`、`NFR-DEV-001` | **NSIS `3.13` 瘦核心安装、双通道隔离与 `wield-dev-test` 升级演练**：`scripts/fetch_nsis.py` 校验固定 SHA-256 准备 NSIS `3.13` 并以 `makensis -WX` 产出 `~90–115MB` 免 UAC 安装包（附 `LICENSE` 与 `THIRD-PARTY-NOTICES.txt`）；以测试身份 `wield-dev-test` 在临时目录完成首装 → `--background` 托盘运行 → 静默覆盖升级（经控制管道优雅退出、不触碰开始菜单快捷方式、原子更新 `pyvenv.cfg`、版本双核对）→ 卸载（默认保留用户数据与模型目录）；演练前后真实 `wield` 与 `wield-dev` 注册表、快捷方式与数据目录快照零变化 | 待实现（MVP-2） |
| **AC-08** | `FR-GW-004..005`、`FR-WB-003..004`、`FR-EXT-002` | **V1 固定清单独立直达、虚拟 Key 预算与共享模型复用**：8 个固定 `tool_id` 均按声明模式脱离主 Dock 独立运行（7 个 GUI 独立入口任务栏独立分组零叠图标、50 个文件右键 150ms 聚合成单批、非 AI 纯转码 0ms 不唤醒 L1、触发 AI 时 Single-Flight 按需静默拉起 L1）；Claude Code（Anthropic `/v1/messages`）与 Cursor（OpenAI）凭不同虚拟 Key 同连无头 `wield gateway` 且准确触发模型白名单与预算熔断；零拷贝挂载外部 Ollama GGUF 模型后由工作台与视觉槽位共用单份热显存 | 待实现（V1） |

<a id="oss-risks"></a>
<a id="oss"></a>
## 5. 上游组件与平台风险台账（OSS-001～OSS-006）

跟踪底层框架、依赖生态与 Windows/NVIDIA 平台限制对各阶段实现的真实约束：

| 编号 | 上游组件或平台事项 | 架构应对策略与验证安排 |
| :--- | :--- | :--- |
| **OSS-001** | **Qt `6.12` LGPLv3 公开补丁窗口与动态替换义务**：Qt 的 5 年 LTS 仅属商业许可，LGPLv3 开源分支仅在半年 minor 周期内提供公开补丁；若误装 `PySide6-Addons` / `PySide6-WebEngine` 或静态冻结/修改保留 Qt DLL，将直接破坏零 WebView 与 LGPLv3 合规 | 仅依赖 `PySide6-Essentials` + `shiboken6`，由 `uv.lock` 锁定经验证小版本并按半年窗口平稳升级；CI 静态黑名单禁导 GPL 与 WebEngine 模块；打包保持标准 `site-packages` 未修改 Qt DLL，随包附 `LGPL-3.0.txt` / `GPL-3.0.txt` 与对应源码链接（[来源与安全](../dev-rules/sources-and-safety.md#license-boundary)） |
| **OSS-002** | **Windows WDDM 下 NVML 进程显存 `N/A`、简体中文 PDH 报错与 Sysmem Fallback 假死**：WDDM 驱动常使 NVML 进程显存查询失效；中文 Windows 性能计数器本地化令 `PdhAddCounterW` 报错；超显存时 NVIDIA 驱动默认换出至系统内存导致速度暴跌 | 采用 `nvidia-ml-py` + 纯 `ctypes` 语言无关 **`PdhAddEnglishCounterW`** 读取 `\GPU Process Memory(*)\Dedicated & Shared Usage`（免管理员权限），监控 `Shared Usage > 512MB` 预警并扣减 `>=1024MB` WDDM 安全余量；在 `POC-3` 实机验证并通过 GGUF v3 绿/黄/红护栏提前拦截 |
| **OSS-003** | **隐蔽传递依赖许可与供应链风险**：`faster-whisper` 强拉元数据标 BSD 却内嵌 GPL `x264`/`x265` 的 PyPI `av` 轮子；`rapidocr` 传递依赖含 LGPL-2.1 `geos_c.dll` 的 `Shapely`；`opencv-python-headless` 含 LGPL-2.1 FFmpeg DLL；`pywin32` 含 LGPL `adodbapi`；`LiteLLM` 2026 年爆发两次 `.pth` 供应链投毒 | 彻底自研零 `av` 的 `ctranslate2 + tokenizers` 轻量 Whisper Runner 与自研轻量 `FastAPI` 网关；`tests/compliance/` 叠加许可证扫描与**显式包名黑名单**双重门禁；`Shapely` 与 V1 `opencv-python-headless` 严格隔离于按需 `envs/*` 标准目录并附 LGPL-2.1 声明；Windows COM 优先纯 `ctypes + comtypes` 避开 `pywin32` |
| **OSS-004** | **ONNX Runtime 命名空间互覆与 CUDA 12 / cuDNN 9 Error 126**：`onnxruntime`、`onnxruntime-gpu`、`onnxruntime-directml` 共享同一 `onnxruntime` 包名，混装必毁环境；未装全局 CUDA Toolkit 的机器易报 `LoadLibrary 126` | 按硬件与用途在独立隔离 `envs/{ocr-*,asr-*}` 中三选一安装（`envs/asr-*` 仅装 CPU `onnxruntime` 供 `silero-vad`，禁混 `onnxruntime-gpu`）；OCR/VAD Worker 首行强制 `onnxruntime.preload_dlls()`，ASR Worker 对 `nvidia.*.lib` 调用 `os.add_dll_directory()`，在 `POC-4` 实证 |
| **OSS-005** | **Windows 便携 `.venv` 跨盘失效、`-I` 隔离忽略 `VIRTUAL_ENV` 与 Credential Manager 2,560 字节上限**：CPython `-I` 忽略 `PYTHONPATH` 且不读 `VIRTUAL_ENV`，Windows `pyvenv.cfg` 的 `home` 不支持跨盘相对路径；Windows 凭据管理器单条上限 2,560 字节导致多 Key JSON 写入崩盘 | 启动器始终拉起 `app/.venv/Scripts/pythonw.exe -I` 并执行 `<1ms` `pyvenv.cfg` `home` 路径原子自愈（NSIS 安装期同步原子写入 `home = $INSTDIR\runtime\python`），叠加 `PYTHONNOUSERSITE=1` + `PYTHONUTF8=1`；凭据采用信封加密——`keyring` 仅存 32 字节（44 字符）AES-256 主密钥，全部真实密钥加密存 `vault.enc`，在 `POC-4` 与单测验证 |
| **OSS-006** | **Windows 多屏混合 HiDPI 偏移、HDR/双显卡黑屏与 WASAPI Loopback 静音停包**：单窗跨屏触发 `WM_DPICHANGED` 拉伸错位；`dxcam` 在 Optimus 双显卡笔记本易黑屏；WASAPI Loopback 在远端静音期停止发包导致双轨时间轴漂移 | 启动强制 `PerMonitorV2` + `PassThrough` + 每屏独立预热 `MonitorOverlayWindow`；SDR 默认 `BitBlt`/`mss`，V1 HDR 切 `windows-capture` WGC；V1 `PyAudioWPatch` 双轨独立采集按 `time.monotonic_ns()` 自动补齐 `0.0` 静音帧；`POC-1` 实证混合屏零偏移 |
