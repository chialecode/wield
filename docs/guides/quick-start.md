# 快速上手与安装指南

本指南覆盖 Windows 11/10 下从源码运行、本地构建瘦核心安装包，以及在 **模型与组件中心** 一键就绪离线转写运行时的完整路径。所有数据路径、渠道常量与资产清单均与当前代码实现保持一致。

## 系统前提与硬件建议

| 项目 | 最低可用（CPU 离线转写） | 推荐配置（GPU 高精度转写） |
| :--- | :--- | :--- |
| 操作系统 | Windows 10 21H2+ / Windows 11 (x64) | Windows 11 (x64) |
| 运行时 | 源码模式需 Python 3.12+；安装包已内嵌独立运行时 | 同左 |
| 内存 | 8 GB RAM | 16 GB+ RAM |
| 显卡 | 无需独立显卡（SenseVoiceSmall INT8 ~20x 实时 CPU 吞吐） | NVIDIA GPU（8–12 GB+ 显存，运行 Qwen3-ASR 1.7B / anime-whisper） |
| 磁盘空间 | 瘦核心程序 <= 115 MB；CPU 套件约 310 MB | GPU 套件与模型建议放在非系统盘（4–6 GB+） |

## 方式一：从源码直接启动（开发与体验）

仓库内置零第三方依赖的 `scripts/fetch_uv.py`（自动从 GitHub Releases 拉取固定版本 `uv` 并做 SHA-256 强校验），无需预装全局 `uv`：

```powershell
# 1. 拉取锁定的独立 uv（解压到 .tools/，已 gitignore）
python -B scripts/fetch_uv.py

# 2. 按 uv.lock 同步核心工作区依赖（仅 PySide6 + FastAPI 等瘦核心，不含 Torch/CUDA）
uv sync --locked

# 3. 启动本地开发渠道桌面端（自动隔离在仓库内 .local/wield-dev/）
uv run wield --gui
```

常见源码运行命令：

```powershell
# 查看内置工具清单与当前可用状态
uv run wield --list-tools

# 校验独立工具白名单并打印其 ToolManifest 元数据（MVP-1 仅校验与输出元数据，独立窗口拉起规划于 V1）
uv run wield --tool subtitle_studio

# 以无窗口后台托盘模式常驻
uv run wield --background
```

> **安全边界**：源码运行默认使用 `wield-dev` 渠道，数据写入仓库内 `.local/wield-dev/`（不会污染系统安装的正式版数据）。源码模式下禁止直接指定 `--channel wield`，除非显式设置了 `WIELD_HOME`。

## 方式二：构建本地 NSIS 瘦核心安装包

`scripts/package.py` 会基于当前源码打包瘦核心安装程序（<= 115 MB），并自动拉取锁定版本的 NSIS 3.13（`scripts/fetch_nsis.py`）：

```powershell
# 仅构建 dist/wield-dev 安装包（不自动安装）
python -B scripts/package.py

# 构建并自动静默升级/安装本地 wield-dev 渠道
python -B scripts/package.py --install

# 仅安装已构建好的 dist/wield-dev
python -B scripts/package.py --install-only

# 在临时沙箱中运行 wield-dev-test 完整安装/卸载排练（不污染日常渠道）
python -B scripts/package.py --rehearsal
```

如构建过程中 `wield-dev` 正在运行，安装脚本会通过命名管道发送 `--quit-for-update` 请求优雅退出（若当前有正在进行的 ASR 任务或下载，将返回退出码 `3` 并自动延后等待，避免误杀长任务）。

## 首次启动：通过模型与组件中心准备离线套件

Wield 采用 **瘦核心 + 按需下载** 策略，首次安装不包含 FFmpeg、mpv 或语音模型权重。打开左侧栏 **模型与组件中心**（`model_hub`），即可按需一键安装推荐套件：

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="../assets/wield-model-hub-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="../assets/wield-model-hub-light.png">
    <img src="../assets/wield-model-hub-dark.png" alt="Wield 模型与组件中心界面，展示字幕工坊推荐套件、FFmpeg 与 mpv 已就绪状态，以及 Qwen3-ASR 1.7B 的官方 Hugging Face 下载源与 SHA-256 校验详情" width="840">
  </picture>
</p>

### 三个预置推荐套件

| 套件 ID | 定位 | 包含资产 ID | 适用场景 |
| :--- | :--- | :--- | :--- |
| `subtitle-studio-cpu`（默认） | 轻量 CPU 套件 | `ffmpeg-essentials`、`mpv-win64`、`silero-vad-v5`、`sensevoice-small-int8`、`asr-env-cpu` | 零独显或核显设备，开箱即可离线中英日多语种快速转写 |
| `subtitle-studio-gpu` | PyTorch CUDA 旗舰套件 | `ffmpeg-essentials`、`mpv-win64`、`silero-vad-v5`、`qwen3-asr-1.7b-hf`、`asr-env-torch-cuda`（可选 `qwen3-forced-aligner-0.6b-hf`） | 8–12 GB+ NVIDIA 显卡，高精度中文/方言/多语种与词级时间戳 |
| `subtitle-studio-ja-anime` | 日语二次元专精套件 | `ffmpeg-essentials`、`mpv-win64`、`silero-vad-v5`、`anime-whisper-hf`、`asr-env-torch-cuda` | 日语动画、广播剧与生肉录播（MIT 开源 `litagin/anime-whisper`） |

### 关键安装提示

- **非系统盘模型存储**：在模型中心右侧「模型存储目录（非系统盘）」或 **设置 -> 存储与路径** 中修改 `models_dir`（或设置环境变量 `WIELD_MODELS_DIR`），可将数 GB 的模型权重与隔离环境放在数据盘。
- **已有本机工具免重复下载**：若本机已有 `ffmpeg.exe` 或 `mpv.exe`，点击对应资产卡片的「指定本地路径…」即可写入 `config.toml` 的 `[tool_paths]`，无需重复下载。
- **官方直连与安全校验**：默认直连官方 Hugging Face 与发布源，下载支持多文件断点续传与 SHA-256 强校验；代理或镜像配置参见 [纯离线隐私锁与代理配置](offline-and-proxy.md)。

## 目录解析优先级与便携模式

Wield 遵循严格的 4 层目录解析优先级（详见 [CLI 与渠道隔离参考](../reference/cli-and-channels.md)）：

1. **环境变量 `WIELD_HOME`**（最高优先级）：所有配置、数据库、模型、缓存与导出均落在 `<WIELD_HOME>/` 下。
2. **便携标记 `.wield-portable`**：在程序根目录创建空的 `.wield-portable` 文件，自动切换便携模式，数据落在 `<app_root>/data/`。
3. **源码开发沙箱**：源码直接运行时落在 `<repo_root>/.local/wield-dev/`（或回退到系统临时目录 `wield-source-dev/`）。
4. **标准安装目录**：程序与内部状态位于 `%LOCALAPPDATA%\<channel>\`，用户导出文件位于 `<Documents>\<channel>\exports\`（可通过 `WIELD_DOCUMENTS_DIR` 覆盖）。

## 常见问题排查

- **启动后提示模型或播放器未就绪**：前往 **模型与组件中心** 检查 `ffmpeg-essentials`、`mpv-win64`、`silero-vad-v5` 与对应 ASR 隔离环境是否均显示「已就绪」。
- **单实例拉起无响应**：每个渠道通过独立互斥锁（`Local\WieldSingleInstance-<channel>`）保护，重复启动会自动通过本地命名管道激活已有窗口。若需同时运行正式版与开发版，请使用不同渠道（`wield` 与 `wield-dev`）。
- **下载缓慢或需要走代理**：在 **设置 -> 网络与代理** 切换系统代理或手动代理，或在 **设置 -> 下载源与工具** 配置 `custom_hf_endpoint`；详见 [纯离线隐私锁与代理配置](offline-and-proxy.md)。
- **需要查看详细配置或接口**：参阅 [config.toml 配置参考](../reference/config-toml.md) 与 [L1 本地网关 API 与 SSE 事件参考](../reference/gateway-api.md)。
