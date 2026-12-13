<div align="center">

<img src="packaging/assets/icon.png" width="88" alt="Wield">

# Wield

### 零 WebView、零 GPL 的 Windows 本地离线 AI 字幕工坊与可扩展桌面坞站

**面向万级本地录播目录提供离线多引擎语音转字幕、广电级双语排版与 Bangumi 专有名词术语库。**<br>
基于纯 Python 3.12 + `uv` 三包 Monorepo + 原生 `PySide6-Essentials` Qt Widgets，正文称 `Wield`、窗口与安装器称 `WIELD`。<br>
零 CUDA 控制面（L1 网关）+ Per-Slot Windows Job Object 显存仲裁 + 0 字节纯离线隐私锁，确保算力隔离与本地数据主权。

[![License](https://img.shields.io/badge/license-MIT-111111)](LICENSE) [![CI](https://img.shields.io/github/actions/workflow/status/wield/ci.yml?label=CI&color=111111)](本地工程记录) [![Stack](https://img.shields.io/badge/Python_3.12-PySide6_Essentials-111111)](#整体架构) [![Stage](https://img.shields.io/badge/stage-MVP--1-111111)](#当前可用mvp-1与规划路线图)<br>
![Windows](https://img.shields.io/badge/Windows_10%2F11_x64-0078D4?logo=windows&logoColor=white)

**[快速开始](docs/guides/quick-start.md)** &nbsp;·&nbsp; **[界面预览](#界面预览)** &nbsp;·&nbsp; **[能力边界](#当前可用mvp-1与规划路线图)** &nbsp;·&nbsp; **[整体架构](#整体架构)** &nbsp;·&nbsp; **[文档索引](docs/README.md)** &nbsp;·&nbsp; **[变更日志](CHANGELOG.md)** &nbsp;·&nbsp; **[安全策略](SECURITY.md)** &nbsp;·&nbsp; **讨论区** &nbsp;·&nbsp; **简体中文** · [English](README.en.md)

<br>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/wield-subtitle-studio-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/wield-subtitle-studio-light.png">
  <img src="docs/assets/wield-subtitle-studio-dark.png" alt="Wield 离线字幕工坊桌面主界面：左侧为万级录播目录列表，中央为内嵌视频舞台与 GY/T 301/357 双语画面锚定实时字幕，右侧为可点击毫秒跳转的时间轴与热词控制栏，底部为本地网关、显存遥测与一键清显存状态栏" width="880">
</picture>

</div>

<br>

## 是否适合你？

如果你经常需要整理大量本地音视频录播（中/日文语音、声优电台、直播回放），希望在一套轻量原生 Windows 桌面工作台内完成离线转写、时间戳跳转回看、专有名词热词管理与可控显存释放，Wield 就是为此构建的本地效率坞。

- **绝对零 WebView 与零 GPL 传染**：全站使用纯原生 `PySide6-Essentials` Qt Widgets，CI 硬拦截 `QtWebEngine`/`WebView2` 以及 GPL/AGPL 强传染 Python 依赖（如 `PyQt6`、`PyAV`/`av`、`faster-whisper`、`PyMuPDF`）。
- **11 种离线 ASR 引擎与广电级字幕体验**：兼顾 CPU `sherpa-onnx` 与隔离 PyTorch CUDA 槽（`Qwen3-ASR-1.7B`、`Anime-Whisper`），配合独立 `mpv.exe` 臂长内嵌播放、GY/T 301/357 画面锚定字幕与跨文件 FTS5 全文检索。
- **零 CUDA 控制面与一键清显存**：L1 网关控制面严禁加载 `torch`/`onnxruntime`，全部推理下沉至 Per-Slot Windows Job Object 隔离槽，支持 `<1.5s` `Panic Free VRAM` 且父进程异常退出零僵尸残留。
- **0 字节纯离线隐私锁与双通道隔离**：一键开启隐私锁后在 `OfflineGuardedTransport` 传输层物理阻断一切非回环请求；正式版（`wield`）与开发版（`wield-dev`）安装目录、数据目录与卸载项严格隔离。

Wield 聚焦深度桌面工作流效率坞（Main Dock + 系统托盘），明确不做全局搜索启动器（如 uTools / Raycast 形态）；macOS Apple Silicon 适配与更多重型模块排在后续里程碑，详见下方能力边界。

## 界面预览

<table>
  <tr>
    <td width="50%" align="center">
      <picture>
        <source media="(prefers-color-scheme: dark)" srcset="docs/assets/wield-glossary-hub-dark.png">
        <source media="(prefers-color-scheme: light)" srcset="docs/assets/wield-glossary-hub-light.png">
        <img src="docs/assets/wield-glossary-hub-dark.png" alt="Wield 术语库界面，展示 Bangumi 四层专有名词表格编辑与右侧 LLM Markdown 实时导出预览" width="100%">
      </picture>
      <sub><b>术语库（<code>glossary_hub</code>）</b> · Bangumi v0 四层提取、去重合并与 LLM/热词导出（<a href="docs/guides/glossary-and-bangumi.md">指南</a>）</sub>
    </td>
    <td width="50%" align="center">
      <picture>
        <source media="(prefers-color-scheme: dark)" srcset="docs/assets/wield-model-hub-dark.png">
        <source media="(prefers-color-scheme: light)" srcset="docs/assets/wield-model-hub-light.png">
        <img src="docs/assets/wield-model-hub-dark.png" alt="Wield 模型与组件中心界面，展示字幕工坊推荐套件、官方 Hugging Face 下载源与 SHA-256 校验详情" width="100%">
      </picture>
      <sub><b>模型与组件中心（<code>model_hub</code>）</b> · 三套推荐套件、断点续传与 SHA-256 校验（<a href="docs/guides/quick-start.md">指南</a>）</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" align="center">
      <picture>
        <source media="(prefers-color-scheme: dark)" srcset="docs/assets/wield-task-queue-dark.png">
        <source media="(prefers-color-scheme: light)" srcset="docs/assets/wield-task-queue-light.png">
        <img src="docs/assets/wield-task-queue-dark.png" alt="Wield 统一任务队列界面，展示实时 ASR 转写与模型下载进度条、等待队列重排及历史完成记录" width="100%">
      </picture>
      <sub><b>统一任务队列（<code>task_queue</code>）</b> · 批量转写与下载聚合、暂停重排与一键清显存（<a href="docs/guides/subtitle-studio.md">指南</a>）</sub>
    </td>
    <td width="50%" align="center">
      <picture>
        <source media="(prefers-color-scheme: dark)" srcset="docs/assets/wield-settings-privacy-dark.png">
        <source media="(prefers-color-scheme: light)" srcset="docs/assets/wield-settings-privacy-light.png">
        <img src="docs/assets/wield-settings-privacy-dark.png" alt="Wield 设置中心网络与代理页面，展示激活纯离线隐私锁后的青色顶栏与底栏徽章、手动 SOCKS5 代理与 NO_PROXY 规则" width="100%">
      </picture>
      <sub><b>纯离线隐私锁与代理（<code>settings_center</code>）</b> · 0 字节外发阻断、代理模式与青色状态标识（<a href="docs/guides/offline-and-proxy.md">指南</a>）</sub>
    </td>
  </tr>
</table>

<sub>以上深浅双主题截图均由 <code>scripts/capture_docs_shots.py</code> 在 <code>QT_QPA_PLATFORM=offscreen</code> 下基于 100% 合成数据确定性生成，并自动跟随 GitHub 主题切换。</sub>

## 当前可用（MVP-1）与规划路线图

> 本仓库处于积极开发期（当前 `main` 为 `MVP-1` 阶段，尚无公开 GitHub Release）。以下严格区分 **现在即可运行的能力** 与 **规划中能力**：

### 现在即可使用（`MVP-1` 已合入 `main`）

| 模块 / 子系统 | 当前可运行能力 |
| :--- | :--- |
| **离线字幕工坊（`subtitle_studio`）** | 万级 `.mp4`/`.ts`/`.flv`/`.mkv`/`.mov`/音频虚拟化目录浏览、独立 `mpv.exe` 臂长子进程内嵌播放、GY/T 301/357/359 广电级画面锚定 ASS 实时叠加与中/日双语排版、**11 种离线 ASR 引擎**（CPU `sherpa-onnx` 覆盖 `SenseVoice` / `Paraformer` / `FireRedASR2-CTC` / `FireRedASR2-AED` / `FunASR-Nano` / `Qwen3-ASR` / `Whisper` / `Transducer` / `Cohere-Transcribe`，以及隔离 PyTorch CUDA `Qwen3-ASR-1.7B` 与 MIT `Anime-Whisper`）、强制 CPU `silero-vad`、点击时间戳毫秒级跳转、跨文件 FTS5 全文检索与 UTF-8 SRT / TXT 导出 |
| **术语库（`glossary_hub`）** | 本地 `workspace.db`（Schema v2）共享术语表、**Bangumi API v0** 四层专有名词提取（作品 / 角色 / 声优及爱称 / 制作人员）、多条目智能去重合并、离线编辑、4 种格式一键复制 LLM/热词 Prompt、MD/JSON/CSV/TSV 导出与字幕工坊热词绑定 |
| **模型中心与任务队列（`model_hub` / `task_queue`）** | 按应用维度筛选与 3 套推荐套件就绪条、官方 Hugging Face `.wield.part` 断点续传与 SHA-256 校验、`socksio` 可控出站代理、隔离 `envs/asr-*` 组件环境安装、支持无损暂停/恢复/重排的统一任务队列与孤儿缓存清理 |
| **零 CUDA L1 网关（`wield-gateway`）** | 本地回环控制面（默认 `127.0.0.1:11480`）、`/internal/events` SSE 事件流（12 类事件 + 256 条补发缓冲）、传输层 0 字节纯离线隐私锁（`OfflineGuardedTransport` + `trust_env=False`）、Per-Slot Windows Job Object 显存仲裁（NVML + `PdhAddEnglishCounterW`）与 `Panic Free VRAM` |
| **设置中心与瘦核打包（`settings_center` / `package.py`）** | 亮/暗/跟随系统主题切换、7 分类设置面板（外观/存储/网络代理/下载源/ASR/日志/关于）；NSIS 3.13 每用户无 UAC 双通道安装器（`wield` / `wield-dev`）、四级路径解析与 `.wield-portable` 便携模式 |

### 规划路线图（尚未合入 `main`）

| 阶段 | 规划能力（详见 [`docs/delivery/roadmap.md`](docs/delivery/roadmap.md#stages)） |
| :---: | :--- |
| **`MVP-1` 收尾（进行中）** | LLM 凭据信封（`keyring` + AES-256-GCM `vault.enc`）与云端 / 本机 Ollama·LM Studio 两阶段日文润色及双语字幕翻译（`旧记录 56`） |
| **`MVP-2`** | 零 WebView 大模型完整工作台（`ai_workbench`）、`<200ms` 混合 HiDPI 截屏贴图（`snap_pin`）、离线 OCR/划词翻译（`lingua_ocr`）、现代小丸音视频转码工坊（`media_forge` + NVENC）、P0 剪贴板历史底座与对外 OpenAI 兼容端点 |
| **`V1` / `V2`** | 官方固定 8 个 `tool_id` 独立拆离与 `wield://` URI 直达、Anthropic `/v1/messages` + `llama-server` 自托管 + 虚拟 Key 预算、按住说话实时听写（`voice_dictation`）、批量 PDF OCR（`batch_ocr`）、`/mcp` 外放、插件 SDK 与 macOS Apple Silicon 适配 |

## 快速开始

**1 · 环境准备与三步源码启动**

```powershell
python -B scripts/fetch_uv.py                                     # 若本机未装 uv，自动拉取 SHA-256 校验锁定版 uv 0.13.7
uv sync --locked                                                  # 同步三包 Monorepo 锁定依赖
uv run wield --gui                                                # 启动 5 区原生桌面坞站（默认隔离于 .local/wield-dev/）
```

<sub>前置条件：Windows 10/11 x64（推荐 NVIDIA 独显，无独显支持 CPU 降级）、Python `3.12`（见 `.python-version`）。源码运行默认将数据隔离写入 `.local/wield-dev/`，绝不触碰正式通道 `%LOCALAPPDATA%\wield`；在程序目录旁放置空文件 `.wield-portable` 可启用绿色便携模式。构建并安装本地开发通道包运行 `python -B scripts/package.py --install`，完整安装与首次配装流程见 [快速上手指南](docs/guides/quick-start.md)。</sub>

**2 · 常用命令速览**

```powershell
uv run wield --list-tools                                         # 查看全部工具清单、固定独立模式与 DEC-023 阶段
python -B scripts/check_docs.py                                   # 运行零依赖文档布局、锚点与公开卫生门禁
python -B scripts/check.py --quick                                # 运行日常快速质量门禁（含合规 DAG、许可与单元测试）
```

## 整体架构

Wield 严格执行三包单向依赖 DAG（`wield-app` / `wield-gateway` → `wield-sdk`，`tools/*` 禁横向直导），并将所有重算力与第三方外部二进制隔离于子进程边界之外（实线为当前 `main` 已实现路径，虚线为后续规划扩展）：

```mermaid
flowchart TB
  subgraph L0["L0 主桌面坞站 (wield-app · PySide6-Essentials 零 WebView)"]
    Dock["5 区 Main Dock + 系统托盘<br/>subtitle_studio · glossary_hub · model_hub · task_queue · settings_center"]
    PlannedL0["规划中: ai_workbench · snap_pin · lingua_ocr (MVP-2)"]
  end

  subgraph L1["L1 零 CUDA 本地控制面 (wield-gateway · 127.0.0.1:11480)"]
    GW["FastAPI 控制面 + SSE 事件流<br/>OfflineGuardedTransport (0B 隐私锁) · VramArbitrator (NVML/PDH)"]
    PlannedGW["规划中: /v1/* OpenAI & Anthropic 网关 · vault.enc · /mcp"]
  end

  subgraph Workers["隔离算力子进程 & 臂长外部工具 (Per-Slot Windows Job Object)"]
    ASR["envs/asr-* (CPU sherpa-onnx / PyTorch CUDA 11 引擎 + silero-vad)"]
    Ext["臂长外部子进程: mpv.exe (--wid + JSON IPC) · ffmpeg / ffprobe"]
    PlannedW["规划中: envs/ocr-* · llama-server (MVP-2 / V1)"]
  end

  Store[("Local-First 数据与模型仓<br/>SQLite WAL (workspace.db / gateway.db) · config.toml · <WIELD_MODELS_DIR>")]

  Dock -->|"回环 HTTP + SSE (trust_env=False)"| GW
  Dock -->|"Named Pipe JSON IPC + Job Object"| Ext
  GW -->|"Per-Slot Job Object (KILL_ON_JOB_CLOSE)"| ASR
  Dock --> Store
  GW --> Store
  PlannedL0 -.-> GW
  PlannedGW -.-> PlannedW
```

| 架构红线 | 机械守卫方式 |
| :--- | :--- |
| **绝对零 WebView** | `tests/compliance/test_import_dag.py` 禁止导入 `QtWebEngine*`/`WebView2`/`pywebview` |
| **MIT 零 GPL/AGPL 防线** | `tests/compliance/test_licenses.py` 审计 `uv.lock` + 显式黑名单（禁 `PyQt6`/`av`/`faster-whisper`/`PyMuPDF`/`qwen-asr`） |
| **零 CUDA 控制面** | L1 网关严禁 `import torch`/`onnxruntime`/`PySide6`，算力全部下沉至 Per-Slot Job Object 子进程 |
| **官方固定独立清单** | `wield.sdk.manifest` 静态固化 7 大产品能力 / 8 个独立 `tool_id`，不向用户开放自定义独立开关 |
| **0 字节纯离线隐私锁** | `OfflineGuardedTransport` 强锁 `trust_env=False`，隐私锁开启时优先级高于代理配置并零字节阻断非回环请求 |
| **单向三包 DAG** | `wield-sdk` 零三方重依赖，`tools/*` 严禁横向互导，全部跨模块协同经 `WieldDesktopShell` 信号或 L1 网关 |

## 核心功能

### 离线字幕工坊与 11 引擎语音转写

专为本地海量录播与中/日文音声归档打造：万级目录虚拟化浏览零卡顿，内置臂长隔离 `mpv.exe` 播放器支持画面锚定广电级字幕（GY/T 301/357/359）与倍速/快捷键控制；所有转写任务经 L1 网关在独立 `envs/asr-*` 槽位执行，通过 SSE 逐段回传时间轴并实时落库 `workspace.db` FTS5 索引。

| | |
| :-- | :-- |
| **CPU `sherpa-onnx`（9 引擎）** | 内置支持 `sensevoice`、`paraformer`、`firered_asr2_ctc`、`firered_asr2_aed`、`funasr_nano`、`qwen3_asr`、`whisper`、`transducer` 与 `cohere_transcribe`，搭配强制 CPU ONNX `silero-vad` 语音端点切分 |
| **隔离 PyTorch CUDA（2 引擎）** | 可选隔离槽 `envs/asr-torch-cuda` 支持 `Qwen3-ASR-1.7B`（带热词 `prompt` 注入与可选 `Qwen3-ForcedAligner-0.6B`）及 MIT 许可 `litagin/anime-whisper`，严格执行离线 `local_files_only=True` 与 `use_kernels=False` |
| **臂长播放与广电级字幕** | 独立 `mpv.exe` 子进程（`--wid` + Named Pipe JSON IPC + Windows Job Object）以 ASS `osd-overlay` 实时渲染画面锚定 GY/T 301/357/359 规范字幕，支持点击时间轴毫秒级跳转、播放跟随高亮与 UTF-8 SRT / TXT 文件导出 |

### Bangumi 术语库、模型中心与任务队列

- **术语库（`glossary_hub`）**：直连官方 `https://api.bgm.tv/v0`（受纯离线锁与 `[network]` 代理守卫），一键提取作品、角色、声优及爱称、制作人员四层词条，支持多条目去重合并、离线编辑并直接作为热词绑定至 `Qwen3-ASR-1.7B` 转写。
- **模型中心（`model_hub`）**：官方源直连（不内置国内镜像预设），提供 3 套场景化推荐套件、按应用筛选、`HF_ENDPOINT` 自定义、`.wield.part` 断点续传与 64 位 SHA-256 强制校验。
- **统一任务队列（`task_queue`）**：聚合管理 ASR 转写与资产下载任务，支持无损暂停、恢复、队列重排、孤儿缓存清理及状态栏一键清显存。

<details>
<summary><b>展开查看：三包工作区目录、常用 CLI 参数与环境变量</b></summary>
<br>

```text
wield/
├── packages/
│   ├── wield-sdk/        # 纯契约层：ToolManifest（DEC-023 阶段对齐）、网关/媒体/术语表 DTO
│   ├── wield-gateway/    # L1 零 CUDA 网关：FastAPI + SSE + 0B 隐私锁 + Per-Slot Job Object 显存仲裁
│   └── wield-app/        # L0 原生 5 区桌面坞站：subtitle_studio / glossary_hub / model_hub / task_queue / settings_center
├── packaging/            # 双通道品牌图标（assets/）与 NSIS 3.13 每用户安装器 / 薄启动器（nsis/）
├── scripts/              # 零第三方依赖 Python 3.12 标准库治理、自举、打包与无头截图流水线脚本
└── tests/                # unit/ 单元测试（含 UI 几何截图断言）+ compliance/（DAG、零 WebView、MIT 许可审计）
```

| 参数 / 环境变量 | 作用与默认行为 |
| :-- | :-- |
| `uv run wield --gui [--background]` | 启动 5 区原生界面（加 `--background` 静默驻留系统托盘） |
| `uv run wield --channel wield-dev --quit-for-update` | 经通道控制管道请求运行中实例保存并优雅退出（活跃任务返回退出码 `3`） |
| `WIELD_HOME` / `.wield-portable` | 覆盖根数据目录或启用同目录绿色便携模式（`<root>/data/`） |
| `WIELD_MODELS_DIR` / `HF_ENDPOINT` | 指定非系统盘模型共享目录或自定义官方兼容 Hugging Face 端点 |
| `WIELD_QUIET=1` + `QT_QPA_PLATFORM=offscreen` | 安静无头测试开关（禁止弹窗、抢焦点与真实显存占用） |

</details>

## 文档导航

| 使用与运维文档 | 架构与开发正本 |
| :--- | :--- |
| **[快速上手与安装指南](docs/guides/quick-start.md)** · 源码启动、NSIS 打包与三套推荐套件 | **[全局文档索引](docs/README.md)** · 用户文档与全仓架构正本完整目录 |
| **[字幕工坊使用指南](docs/guides/subtitle-studio.md)** · 快捷键、11 引擎、国标字幕与任务队列 | **[产品需求正本](docs/requirements.md)** · 产品定位、固定独立矩阵与法务红线 |
| **[术语库与 Bangumi 指南](docs/guides/glossary-and-bangumi.md)** · 四层提取、合并、Prompt 与热词绑定 | **[系统架构正本](docs/design/architecture.md)** · L0/L1/L2 多进程拓扑与显存仲裁 |
| **[纯离线隐私锁与代理](docs/guides/offline-and-proxy.md)** · 0 字节拦截、`[network]` 代理与镜像源 | **[交付路线与验收](docs/delivery/roadmap.md)** · `M1` → `V2` 阶段边界与 `AC-01`～`AC-08` |
| **[CLI 与渠道参考](docs/reference/cli-and-channels.md)** · 参数、退出码、三渠道隔离与工具清单 | **[工程规则与命令](docs/dev-rules/engineering.md)** · `uv` 命令表、打包与安静测试铁律 |
| **[config.toml 配置参考](docs/reference/config-toml.md)** · 全量键表、热重载与损坏自动备份 | **[开发者与 Agent 入口](AGENTS.md)** · 六大硬红线、小 PR 工作流与审查口径 |
| **[L1 本地网关 API 参考](docs/reference/gateway-api.md)** · 11 个 HTTP/SSE 端点与 12 类事件 | **[变更日志](CHANGELOG.md)** · 版本演进与阶段里程碑记录 |

## 数据、安全与隐私

- **四级目录优先级与双通道隔离**：目录解析遵循 `WIELD_HOME` > 同级 `.wield-portable` 标记 > 源码沙盒 `.local/wield-dev/` > 系统目录（正式通道 `%LOCALAPPDATA%\wield` 与 `<Documents>\wield`，开发通道 `%LOCALAPPDATA%\wield-dev` 与 `<Documents>\wield-dev`）；非正式通道受 `assert_channel_path_isolated` 硬守卫，绝不触碰正式通道数据。
- **SQLite WAL 黄金并发与传输层隐私锁**：`workspace.db`（L0 写主）与 `gateway.db`（L1 写主）物理分库并原子落盘；开启纯离线隐私锁后，外网模型下载、Bangumi API 与任何非回环出站请求在传输层 0 字节拦截，所有代理配置仅作用于非隐私锁态且展示自动脱敏，安全漏洞上报见 [`SECURITY.md`](SECURITY.md)。

## 参与贡献与许可证

- 提问与功能建议请前往 **GitHub Discussions**；协作者提交 PR 请遵循 [`CONTRIBUTING.md`](CONTRIBUTING.md)（小 PR、DCO `Signed-off-by`、通过 `python -B scripts/check.py --quick`）与 [`REVIEW.md`](REVIEW.md)。
- 仓库每周一在 `main` 上执行只读 `Release Build Check`（Option A 门控：空闲周跑 Linux 文档检查与在线 OSV/CVE 审计，有新提交或手动触发时跑完整 Linux + Windows 门禁演练，不自动打 Tag 或发布 GitHub Release）。
- 本仓库自有源码与文档采用 **[MIT](LICENSE)** 许可证；第三方开源依赖及合规说明见 [`THIRD-PARTY-NOTICES.txt`](THIRD-PARTY-NOTICES.txt)。
