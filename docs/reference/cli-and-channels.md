# CLI 参数、渠道隔离与环境变量参考

本文档完整列出 `wield` 桌面端入口、`wield.gateway` 本地网关入口、三套渠道隔离规范、全部环境变量以及 `ToolManifest` 官方工具清单，内容与 `packages/wield-app/src/wield/entrypoint.py`、`core/paths.py`、`packages/wield-gateway/src/wield/gateway/__main__.py` 及 `packages/wield-sdk/src/wield/sdk/manifest.py` 严格同步。

## 桌面端 CLI（`wield`）

入口模块：`wield.entrypoint`（源码模式下通过 `uv run wield ...` 或 `python -m wield ...` 调用；安装后通过渠道可执行文件 `wield.exe` / `wield-dev.exe` 调用）。

| 参数 | 类型 / 取值 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `--version` | 标志 | — | 打印 `wield <version>` 后退出 |
| `--channel` | `wield` \| `wield-dev` \| `wield-dev-test` | `wield-dev` | 指定运行渠道（严格全小写）；源码模式下若未设置 `WIELD_HOME`，禁止指定 `wield` |
| `--list-tools` | 标志 | — | 输出全部已注册工具清单（`tool_id`、运行形态、进程层级、可用阶段及 `standalone`/`dock-only` 分类）并退出 |
| `--tool TOOL_ID` | 字符串 | — | 按精确 `tool_id` 校验官方固定独立清单（如 `subtitle_studio`）：MVP-1 仅校验白名单并打印元数据后返回 `0`，不拉起独立窗口（独立窗口拉起规划于 V1）；不接受清单预留的 `cli_aliases` 别名，传入 `dock_only` 模块或未知 ID 返回退出码 `2` |
| `--gui` | 标志 | 否 | 启动完整 Qt 桌面主窗口（若同渠道已运行则通过本地控制管道激活已有实例） |
| `--background` | 标志 | 否 | 以无窗口后台常驻模式启动 |
| `--quit-for-update` | 标志 | 否 | 通过当前渠道本地命名管道请求正在运行的实例优雅退出，供 NSIS 升级器协调使用 |
| `--cli` | 标志 | 否 | 强制纯命令行模式（不初始化 Qt GUI，等同设置 `WIELD_CLI_MODE=1`） |
| `--json` | 标志 | 否 | 为 CLI 查询与诊断错误输出经 C0/C1 终端控制字符净化后的 JSON |

### 退出码约定

| 退出码 | 触发场景 |
| :--- | :--- |
| `0` | 正常完成（含 `--quit-for-update` 成功退出或目标渠道未在运行） |
| `2` | 命令行参数非法、未知 `--tool` ID，或源码模式下未设 `WIELD_HOME` 尝试运行 `wield` 渠道 |
| `3` | `--quit-for-update` 检测到目标渠道存在正在执行的活跃任务（如 ASR 转写或模型下载），拒绝强杀并提示调用方延后重试 |
| `5` | `--quit-for-update` 检测到单实例互斥锁仍被占用但本地控制管道不可达（进程异常或卡死） |

## 本地网关 CLI（`wield.gateway`）

入口模块：`pythonw -I -X utf8 -m wield.gateway`（通常由 L0 桌面端自动按需拉起，也可在运维或测试场景独立启动）。

| 参数 | 类型 / 取值 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `--channel` | `wield` \| `wield-dev` \| `wield-dev-test` | `wield-dev` | 渠道标识，写入 `run/gateway.json` 与 `/healthz` |
| `--host` | 字符串 | `127.0.0.1` | 绑定地址（安全边界强制要求回环地址） |
| `--port` | 整数 | `11480` | 首选监听端口；若端口已被占用则自动回退到系统分配的临时端口 `:0` |
| `--run-dir` | 路径 | 渠道 `run/` | 运行态文件目录，存放原子写入的 `gateway.json` |
| `--models-dir` | 路径 | 渠道 `models/` | 模型权重根目录 |
| `--bin-dir` | 路径 | 渠道 `bin/` | 独立工具根目录（如 `ffmpeg`） |
| `--envs-dir` | 路径 | 渠道 `envs/` | 独立推理 Python 虚拟环境目录（`asr-cpu`、`asr-torch-cuda`） |
| `--data-dir` | 路径 | 渠道 `workspace/` | 工作区数据目录 |
| `--logs-dir` | 路径 | 渠道 `logs/` | 网关结构化日志目录 |
| `--config-file` | 路径 | 渠道 `config/config.toml` | 实时配置文件路径（每个 ASR 任务启动时按需读取最新覆盖项） |
| `--runtime-python-dir` | 路径 | 当前解释器目录 | 瘦核心独立 Python 运行时目录 |
| `--uv-path` | 路径 | 自动探测 | 随包附带的 `uv` 可执行文件路径 |
| `--launched-by` | `core` \| `standalone` \| `cli` | `core` | 启动方标记，用于区分桌面端托管与独立运行生命周期 |
| `--instance-id` | 字符串 | 自动生成 UUID | 网关实例唯一标识，`/internal/shutdown` 会强制校验请求体与该值一致 |
| `--version` | 字符串 | 内置版本号 | 上报在 `/healthz` 中的版本字符串 |
| `--privacy-lock` | 标志 | 否 | 启动时立即激活 0 字节外发纯离线隐私锁 |

## 三套渠道隔离矩阵

所有渠道标识均为严格全小写，三套渠道在安装目录、数据目录、AppUserModelID、单实例互斥锁与本地控制管道上完全物理隔离，可同时并行运行互不干扰。

| 维度 | `wield`（正式版） | `wield-dev`（开发版） | `wield-dev-test`（自动化测试） |
| :--- | :--- | :--- | :--- |
| 展示名称 | `WIELD` | `WIELD Dev` | `WIELD Dev Test` |
| Windows AUMID | `app.desktop.wield` | `app.desktop.wield-dev` | `app.desktop.wield-dev-test` |
| 单实例互斥锁 | `Local\WieldSingleInstance-wield` | `Local\WieldSingleInstance-wield-dev` | `Local\WieldSingleInstance-wield-dev-test` |
| 本地控制管道 | `\\.\pipe\wield-ctrl-<sha256(user:wield)[:12]>` | `\\.\pipe\wield-ctrl-<sha256(user:wield-dev)[:12]>` | `\\.\pipe\wield-ctrl-<sha256(user:wield-dev-test)[:12]>` |
| 默认数据目录（已安装） | `%LOCALAPPDATA%\wield\` | `%LOCALAPPDATA%\wield-dev\` | `<TEMP>\wield-dev-test\` |
| 默认导出目录（已安装） | `<Documents>\wield\exports\` | `<Documents>\wield-dev\exports\` | `<TEMP>\wield-dev-test\documents\exports\` |
| 源码运行默认行为 | 禁止（除非显式设置 `WIELD_HOME`） | 自动隔离于 `<repo>\.local\wield-dev\` | 始终位于 `<TEMP>\wield-dev-test\` |

> 本地控制管道基于 `QLocalServer` + `UserAccessOption`（仅限当前用户访问），使用 UTF-8 NDJSON 协议（单帧上限 64 KB，命令为 `hello`、`activate`、`quit_for_update`，严禁使用 `pickle`）。

### 11 个托管子目录与运行态文件

解析后的渠道根目录统一维护以下子目录：
`config/`、`secrets/`、`workspace/`、`models/`、`cache/`、`bin/`、`envs/`、`run/`、`logs/`、`documents/`、`exports/`。

其中 `run/` 下维护 3 个运行态 JSON 文件：
- `run/gateway.json`：当前 L1 网关绑定端口、PID、`instance_id` 与协议版本；
- `run/running-instance.json`：当前桌面端单实例元数据；
- `run/runtime-window.json`：最近一次主窗口几何状态缓存。

## 环境变量一览

| 环境变量 | 适用范围 | 说明 |
| :--- | :--- | :--- |
| `WIELD_HOME` | 全局路径解析（优先级 旧记录 1） | 将全部配置、数据库、模型、运行态与文档导出重定向至指定目录 |
| `WIELD_DOCUMENTS_DIR` | 文档导出路径 | 覆盖标准安装模式下的系统文档基目录（`SHGetKnownFolderPath(FOLDERID_Documents)`） |
| `WIELD_MODELS_DIR` | 模型与权重存储 | 单独覆盖 `models/` 目录路径，优先级高于默认渠道 `models/` |
| `WIELD_LAUNCHER_EXE` | 启动器与自重启 | 显式告知内核当前外部启动器可执行文件路径 |
| `WIELD_APP_VERSION` | 版本号注入 | 覆盖默认应用版本字符串（如打包与排练脚本注入） |
| `WIELD_CLI_MODE` | CLI 模式开关 | 设为 `1` 时等同传入 `--cli` |
| `WIELD_QUIET` | 日志静默开关 | 设为 `1` 时抑制控制台启动横幅与噪声输出，适合 CI 与无头测试 |
| `QT_QPA_PLATFORM` | Qt 渲染后端 | 设为 `offscreen` 可在无显示器/CI 环境下运行 UI 单元测试与截图流水线 |
| `HF_ENDPOINT` | Hugging Face 镜像源 | 覆盖默认 `https://huggingface.co`（若 `config.toml` 设置了 `custom_hf_endpoint`，以配置文件为准） |

## 官方工具与工作台模块清单（`ToolManifest`）

来自 `packages/wield-sdk/src/wield/sdk/manifest.py`：

### 8 个独立工具（`--tool <tool_id>`）

| `tool_id` | 层级 | 运行形态 | 阶段 | 说明 / 别名 |
| :--- | :--- | :--- | :--- | :--- |
| `subtitle_studio` | L2 | `detached_and_direct` | MVP-1（已上线） | 离线字幕工坊（清单预留 `cli_aliases`: `asr`，当前 `--tool` 仅接受精确 `tool_id`） |
| `ai_gateway` | L1 | `headless_daemon` | MVP-1（已上线） | 本地无头 AI 推理与显存仲裁网关（清单预留 `cli_aliases`: `gateway`，当前 `--tool` 仅接受精确 `tool_id`） |
| `snap_pin` | L0 | `micro_resident` | MVP-2（规划中） | 轻量截图与置顶贴图 |
| `lingua_ocr` | L0 | `micro_resident` | MVP-2（规划中） | 屏幕取词与轻量 OCR |
| `media_forge` | L2 | `detached_and_direct` | MVP-2（规划中） | 媒体转码与音视频工具箱 |
| `voice_dictation` | L0 | `micro_resident` | V1（规划中） | 全局语音听写输入 |
| `batch_ocr` | L2 | `detached_and_direct` | V1（规划中） | 批量文档与图片 OCR |
| `quick_chat` | L2 | `detached_and_direct` | V1（规划中） | 本地快捷对话浮窗 |

### 5 个主工作台管理模块（`dock_only`）

| `tool_id` | 阶段 | 说明 |
| :--- | :--- | :--- |
| `glossary_hub` | MVP-1（已上线） | 专有名词术语库与 Bangumi 提取 |
| `task_queue` | MVP-1（已上线） | 统一后台任务与下载队列管理 |
| `model_hub` | MVP-1（已上线） | 模型、独立工具与隔离运行环境管理中心 |
| `settings_center` | MVP-1（已上线） | 外观、存储、网络代理、下载源、ASR、日志与关于（7 个分类） |
| `ai_workbench` | MVP-2（规划中） | 多模型交互与工作流实验台 |
