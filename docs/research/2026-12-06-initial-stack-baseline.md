# 立项竞品与纯 Python 全栈选型调研快照（2026-12-06）

> **时点快照声明**：本文档记录 **2026-12-06** 立项阶段的公开竞品分析、纯 Python 3.12 全栈六维查证要点、许可证排雷结果与 Windows/CUDA 关键风险验证结论，属于调研存档；长期有效的产品需求、架构契约与决定分别以[产品需求](../requirements.md)、[系统架构](../design/architecture.md)与[有效决定](../decisions.md)为唯一正本。

<a id="overview"></a>
## 1. 调研范围与核心定案摘要

本次立项查证（日期：**2026-12-06**，UTC+8）围绕 Wield（`Wield Integrated Extensible Local Dock`）的核心硬约束展开：**纯 Python 3.12**、**绝对零 WebView（100% 原生桌面控件）**、**MIT License 零 GPL/AGPL 强传染**、**Windows 10/11 + NVIDIA 独显优先（预留 macOS Apple Silicon）**、**瘦核心（~100MB 级）官方源直连按需拉取**与**官方固定选择性独立运行清单**。

核心结论摘要：

1. **产品定位差异化**：不同于通用搜索启动器（uTools / Raycast）或单一重型聊天壳（Electron 类客户端），Wield 以 **L1 共享本地 AI 网关与跨模态显存单核仲裁**为结构性壁垒，串联零 WebView 大模型工作台、现代小丸媒体工坊、`<200ms` 混合 HiDPI 截屏贴图与离线 OCR/翻译/字幕工坊，通过固定只读 `ToolManifest` 实现“集成共享底座 + 精选子应用独立直达”。
2. **原生界面与打包范式**：采用 `PySide6-Essentials`（LGPLv3 动态链接，物理剔除 `QtWebEngine` 与 GPL 模块）+ 自研 MIT `WieldFramelessChrome` / `WieldTheme` + `python-build-standalone`（CPython 3.12 `install_only_stripped`）+ 随包 `uv.exe` + 隔离 Component Venvs + 固定校验和 **NSIS `3.13`**（`zlib/libpng` 替代 Inno Setup），实测预算瘦核心安装包压缩体积 `~88–111 MB`。
3. **官方源直连与供应链收缩**：放弃重型且爆发 2026 年供应链投毒事件的 `LiteLLM`，改以 12–18 个核心包自研轻量 `FastAPI + Uvicorn + HTTPX` 网关；放弃强拉内嵌 GPL `av` 轮子的 `faster-whisper`，改以独立 `ffmpeg` 子进程 + `silero-vad` ONNX + 零 `av` 的 `ctranslate2 + tokenizers` Runner；全部依赖与模型拉取默认直连官方源（PyPI / Hugging Face / GitHub Releases），不预置国内镜像模板（[DEC-019](../decisions.md#dec-019)）。

<a id="competitors"></a>
## 2. 竞品四象限查证要点（2026-12-06）

基于公开文档与社区反馈核对四大象限代表产品，确立“吸收强项、规避痛点”的设计边界（完整对照见[产品需求第二章](../requirements.md#competitors)）：

| 象限 | 公开对标产品 | 重点吸收的标杆能力 | 明确规避的社区痛点 |
| :--- | :--- | :--- | :--- |
| **本地 AI 工作台与网关** | OmniStudio（[kunpengtalk/OmniStudio](https://github.com/kunpengtalk/OmniStudio)）、Cherry Studio、LM Studio / Ollama / LiteLLM / One API | OpenAI + Anthropic 多协议单端点、Full GPU Offload 显存评估与 KV Cache 预算、JIT + Idle TTL + Auto-Evict、`127.0.0.1` + LAN/CORS 开关、虚拟 Key 预算限额、一问多答与本地 RAG 外放 | Electron 常驻 700MB–1GB 内存、全量 zip 覆盖同步冲突、重型多引擎捆绑高硬件门槛、闭源网关无云端混合路由、外部代理/重型代理库供应链隐患 |
| **系统级效率平台与模型管家** | Microsoft PowerToys、DevToys、Stability Matrix | 轻 Runner + 独立子进程防崩溃连坐、热键冲突标红看板、剪贴板 Smart Detection、伴生 CLI 与全局共享模型仓库防磁盘重复 | 通用搜索启动器/超级面板定位（明确不做 uTools/Raycast 赛道）、多 WebView 膨胀 |
| **多媒体压制工坊** | 小丸工具箱、ShanaEncoder、LosslessCut、Shutter Encoder | 场景化 CRF 黄金预设、同名 ASS/SRT 自动硬压、一图流、NVENC/QSV/AMF 硬编、无损 Remux/Demux 与 Stream Copy 快剪 | 老版工具长期停更缺 GPU 硬编与 HDR/AV1、晦涩参数门槛、无法联动 AI 字幕 |
| **视觉与语音语言工具** | Snipaste、PixPin、ShareX、Pot、Umi-OCR、Bob、CapsWriter-Offline、VideoCaptioner | `<200ms` 截屏与屏幕贴图、Umi 式纯离线批量/忽略区/双层 PDF OCR、开发者断行/变量名预处理、按住说话毫秒听写、VAD + 词级时间戳 + LLM 语义断句/反思翻译 | 混合 HiDPI 截屏偏移、贴图不可交互与云端会员锁死 VLM、多工具重复配 Key、裸 Whisper 静音幻觉与系统内录折腾虚拟声卡 |

<a id="stack-audit"></a>
## 3. 纯 Python 3.12 全栈六维选型查证摘要

| 技术层 | 锁定选型与官方来源 | 查证许可与维护判断（2026-12-06） | 关键选型依据与替代对比 |
| :--- | :--- | :--- | :--- |
| **Python 运行时与包管理** | `python-build-standalone`（CPython `3.12.x` `install_only_stripped`）+ `uv`（Astral） | `PSF-2.0` / `Apache-2.0 OR MIT`；上游持续维护 | CPython 3.12 在 Windows x64 下对 `PySide6-Essentials`、`onnxruntime-gpu`、`ctranslate2`、`sherpa-onnx`、`PyAudioWPatch`、`rjieba` 预编译轮子覆盖最全；原生支持运行期 `uv pip install` 按需构建隔离 `envs/*`，优于 PyInstaller/Nuitka 冻结 |
| **Windows 安装器** | **NSIS `3.13`**（官方便携归档 SHA-256 `ba63dffc4410ee89193e1cb5a41989991bd77c61068da17e3156d136b7b0b3d8`） | `zlib/libpng`（MIT 100% 宽松兼容）；稳定成熟 | 替代 Inno Setup；支持 `RequestExecutionLevel user`、`SetCompressor /SOLID lzma`、`makensis -WX` 严审、原子写 `pyvenv.cfg`、静默写入不全退出码 `8` 与安全覆写（[DEC-020](../decisions.md#dec-020)） |
| **零 WebView 原生 GUI** | `PySide6-Essentials >= 6.8.3`（推荐 `6.12.x`，Qt `windows11` 样式）+ 自研 `WieldTheme`/`WieldFramelessChrome` + `Lucide` SVG | `LGPLv3`（标准目录动态加载）+ 自研 MIT + `ISC`；上游活跃 | 较全量 `PySide6` 减重 300–400MB，物理剔除 `QtWebEngine` 与 GPL 模块；排除 `PyQt6`（GPLv3）、`PySide6-Fluent-Widgets`（GPLv3）与 WebView 方案 |
| **富文本、公式与虚拟化** | `markdown-it-py` + `mdit-py-plugins` + `Pygments` + `ziamath` + `latex2mathml`（MVP-2）+ `VirtualizedBlockViewport`（V1） | `MIT` / `BSD-2-Clause`；上游维护稳定 | Block-Sealed 33ms 节流避免流式重排抖动；`ziamath` 仅 ~3–5MB 输出可着色 SVG，避免引入 ~100MB `matplotlib` |
| **L1 本地 AI 网关与本地 LLM** | 自研 `FastAPI` + `Starlette` + `Uvicorn` + `HTTPX` + `httpx-sse` + `Pydantic v2`；V1 自托管 `ggml-org/llama.cpp` 官方预编译 `llama-server` | `MIT` / `BSD-3-Clause`；上游高度活跃 | 自研控制面空载 RSS `~35–60MB`、附加延迟 `<2ms`，彻底规避 `LiteLLM` 膨胀与投毒风险；预编译 `llama-server` 免 Windows CUDA 编译地狱且原生带 `libmtmd` 与 `/v1/messages` |
| **显存监控与本地 RAG / MCP** | `nvidia-ml-py` + 纯 `ctypes` Windows PDH（`PdhAddEnglishCounterW`）；V1 `SQLite (WAL) + FTS5 + rjieba + sqlite-vec`；V2 官方 `mcp` SDK（`FastMCP` Streamable HTTP） | `BSD` / `MIT` / `Apache-2.0`；上游活跃 | `nvidia-ml-py` 替代已弃用 `pynvml`；`rjieba` 提供 Python 3.12 预编译轮子规避停维 `jieba` 缺失 `pkg_resources` 崩溃；`sqlite-vec` ~1–2MB 单文件 ACID 优于 `ChromaDB`/`FAISS` |
| **媒体、OCR、ASR 与翻译** | 独立按需 `ffmpeg`/`ffprobe` + `pysubs2`/`fontTools`；`rapidocr` v3（PP-OCRv5/v4 Apache-2.0）+ `winrt-Windows.Media.Ocr` + `pypdfium2` + `reportlab` + `pikepdf`；`ctranslate2` + `tokenizers` + `silero-vad` ONNX + `sherpa-onnx` + `PyAudioWPatch`；`ahocorasick_rs` + `genanki` + `ECDict` | 宽松许可为主，黄灯弱传染/独立进程均有隔离边界（见[第 4 节](#licenses)） | 彻底避开 `PyMuPDF`/`Ghostscript`（AGPL）、`Poppler`/`translators`（GPL）、`PyAV`/`faster-whisper`（内嵌 GPL）、`soundcard`（NumPy 2 崩溃）；强制前置纯 ONNX VAD 根治静音幻觉 |

<a id="licenses"></a>
## 4. 关键许可证排雷与被拒绝组件记录

本次立项查证专门针对 Python 桌面与多模态生态的高发许可陷阱完成实证核查：

1. **PyPI `av`（`PyAV`）与 `faster-whisper` 隐蔽 GPL 陷阱**：`av` 在 PyPI 元数据标示 `BSD-3-Clause`，但其 Windows 预编译轮子内嵌 GPL `libx264`/`libx265`，同进程链接即触发强传染，而 `faster-whisper` 强制传递依赖 `av` 与 CPU `onnxruntime`。对策：**封杀 `av` 与 `faster-whisper` 进入包名黑名单**，由独立 `ffmpeg.exe` 抽 PCM + 自研零 `av` 的 `ctranslate2 + tokenizers` 轻量 Whisper Runner 替代。
2. **Qt `6.12` LGPL 补丁窗口澄清**：确认 Qt 的 5 年 LTS 补丁仅覆盖商业授权，LGPLv3 开源分支仅在每半年一个 minor 窗口获得公开修复。对策：通过 `uv.lock` 锁定经验证小版本、按半年窗口平稳跟进升级，并严格遵守 LGPLv3 动态替换与 `THIRD-PARTY-NOTICES.txt` 告知义务。
3. **传递 LGPL-2.1 隔离登记**：核实 `rapidocr` 的传递依赖 `Shapely` 与 V1 可选 `opencv-python-headless` 的 Windows wheel 分别内置 LGPL-2.1 `geos_c.dll` 与 `opencv_videoio_ffmpeg*.dll`。对策：**不进瘦核心**，仅装入隔离 `envs/*` 标准 `site-packages` 保持动态可替换并附 LGPL-2.1 声明与源码链接。
4. **`LiteLLM` 供应链安全拒绝**：核查到 `LiteLLM` 在 2026 年 3 月（`1.82.8`）与 10 月（`1.107.0`）爆发两次重大 `.pth`/`sitecustomize.py` 供应链投毒事件，且空载内存约 `450–550MB` 并默认静默外联拉取价格表。对策：**列入红灯禁用清单**，坚持最小审计面的自研 `FastAPI + HTTPX` 控制面。

<a id="risks-verified"></a>
## 5. 立项核实的关键平台陷阱与后续验证安排

查证过程确认 6 项在正式业务编码前必须通过 `POC-1`～`POC-5` 实机量化收口的 Windows/CUDA 硬核陷阱（已转入[路线与验收](../delivery/roadmap.md#poc)与[上游风险台账](../delivery/roadmap.md#oss-risks)）：

1. **Windows WDDM 进程显存监控**：中文 Windows 系统下 `PdhAddCounterW` 传英文路径会报 `PDH_CSTATUS_NO_OBJECT`，必须调用语言无关的 **`PdhAddEnglishCounterW`** 读取 `\GPU Process Memory(*)\Dedicated & Shared Usage` 并监控 Sysmem 溢出（`POC-3`）。
2. **WDDM 确定性显存释放**：同进程 `empty_cache()` 在 WDDM 下常残留 300MB–1.2GB，必须采用零 CUDA 控制面 + Per-Slot Windows Job Object（`CREATE_SUSPENDED → AssignProcessToJobObject(KILL_ON_JOB_CLOSE) → ResumeThread`）实现 `<1.5s` 归零（`POC-3`）。
3. **便携 `.venv` 跨盘与 `-I` 隔离**：CPython `-I` 忽略 `VIRTUAL_ENV` 且 Windows `pyvenv.cfg` 不支持跨盘相对 `home`，必须拉起 `app/.venv/Scripts/pythonw.exe -I` 并在启动器/NSIS 安装期原子写入本机 `home` 绝对路径（`POC-4`）。
4. **Windows Credential Manager 2,560 字节上限**：多 Key JSON 直接写入 `keyring` 易超限崩盘，必须以 `keyring` 仅存 32 字节主密钥 + `vault.enc` AES-256-GCM 信封加密根治（MVP-1）。
5. **混合 HiDPI 零偏移与 Snap Layouts**：禁止单窗跨屏 Overlay，必须 `PerMonitorV2` + `PassThrough` + 每屏独立预热 Overlay + `WM_NCHITTEST` 返回 `HTMAXBUTTON (9)`（`POC-1`）。
6. **Windows ASS 字幕路径转义与用户字体目录**：必须采用 `cwd` 短 ASCII 临时目录挂载 `sub.ass` + 托管含 `%SystemRoot%\Fonts` 与 `%LOCALAPPDATA%\Microsoft\Windows\Fonts` 的 `fonts.conf`（`POC-4`）。
