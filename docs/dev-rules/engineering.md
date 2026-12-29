# 工程规则：工具链、双通道隔离、NSIS 打包、门禁与发布

本页定义 Wield 纯 Python 3.12 + `uv` 三包 Monorepo + NSIS `3.13` 的工具链锁定、零 WebView 与单向 DAG 守卫、全小写双通道数据隔离、Windows 安装与开发版自动安装契约、两级质量门禁、安静回环测试铁律，以及 Git / CI / 只读发布演练规范。系统架构详见[系统架构](../design/architecture.md#packaging)，开发流程详见[开发流程](workflow.md#change-loop)。

<a id="toolchain"></a>
## 1. 工具链锁定、零 WebView 与三包单向 DAG

本节严格区分**已实现基线（M1）**与**后续阶段规划基线（MVP-1 / MVP-2）**，不将尚未初始化的目录或依赖写成已存在：

| 层级 | 组件与锁定基线 | 工程约束 | 当前状态 |
| :--- | :--- | :--- | :--- |
| **仓库治理与门禁脚本** | CPython `3.12` 标准库（根目录 `.python-version` 锁定 `3.12`；`scripts/{check_docs,check,deps,fetch_nsis,fetch_uv,generate_icons,package}.py` 与 `scripts/test_*.py`） | **严格零第三方依赖**，无需激活项目 `.venv` 即可在任何标准 Python 3.12 环境与 CI 直接运行 | **已实现（M1 / MVP-1）** |
| **Windows 安装器编译器** | **NSIS `3.13`**（`makensis.exe`，`zlib/libpng` 许可），经 `scripts/fetch_nsis.py` 按固定 SHA-256 下载解压至 Git 忽略的 `.tools/nsis-3.13/` | `makensis -WX` 警告即错误；脚本层以 `!if "${NSIS_VERSION}" != "v3.13"` 拒绝非锁定版本；仅构建期使用 | **已实现（下载校验 + `packaging/nsis/{launcher,wield}.nsi` + `scripts/package.py`）** |
| **三包 `uv` Monorepo 工作区** | 顶层 `pyproject.toml`（`[tool.uv] package = false`）+ 唯一 `uv.lock` + `packages/{wield-sdk,wield-gateway,wield-app}`；静态工具 `ruff` + `pyright` + `pytest` | 默认直连官方 PyPI 源（[DEC-019](../decisions.md#dec-019)）；所有依赖须通过 MIT 兼容与包名黑名单检查 | **已实现（MVP-1 骨架）** |
| **零 WebView 原生 GUI 与瘦核心打包** | `python-build-standalone`（CPython 3.12 `install_only_stripped`）+ 随包 `uv.exe` + `PySide6-Essentials >= 6.8.3`（推荐 `6.12.x`）+ 隔离 Component Venvs | 物理禁用 `QtWebEngine`/`WebView2`/`PyQt6`/`PySide6-Fluent-Widgets`/`PySide6-Addons`；按需独立 `ffmpeg`、`mpv` 与 `llama-server` | **已实现（MVP-1 5 区壳与 NSIS 3.13 瘦核心打包已落地，MVP-2/V1 持续扩展）** |

### 1.1 零 WebView 与三包单向依赖 DAG（CI 硬守卫）

自 MVP-1 初始化三包工作区起，由 `tests/compliance/test_import_dag.py` 与 `tests/compliance/test_licenses.py` 强制守护以下依赖方向与禁止清单，违规直接阻断合并：

```text
wield-sdk        (纯契约 / ToolManifest / 事件 DTO —— 零 Qt、零 FastAPI、零 AI 重库)
   ▲
   ├── wield-gateway  (L1 无头网关 / 显存仲裁 / Worker 池 —— 严禁 import PySide6 与任何 GUI 库，控制面严禁 import torch/onnxruntime)
   └── wield-app      (L0/L2 原生桌面与工具舱 —— 严禁 import QtWebEngine*/WebView2；tools/* 各子工具目录之间严禁直接互导)
```

<a id="commands"></a>
## 2. 标准命令入口

从仓库根目录执行：

| 命令 | 作用 | 状态 |
| :--- | :--- | :--- |
| `git config --local core.hooksPath .githooks` | 每个新克隆执行一次，启用 [`.githooks/pre-push`](../../.githooks/pre-push)（推送前运行快速门禁）与 [`.githooks/prepare-commit-msg`](../../.githooks/prepare-commit-msg)（自动补签 DCO `Signed-off-by:`） | **已实现** |
| `python -B scripts/check_docs.py` | 零依赖检查必需文档布局、文件名 `kebab-case`、`CLAUDE.md` 单行引用、无 YAML 头、内联相对链接与显式/标题锚点可达、禁止引用式链接、UTF-8 无 BOM + LF 行尾，以及工作区 + Git Index 暂存区双快照公开卫生拦截（本机绝对路径、凭据、参考项目名与同级仓库名） | **已实现** |
| `python -B -m unittest discover -s scripts -p "test_*.py" -v` | 运行全部治理脚本离线单元测试（`test_check_docs.py`、`test_check.py`、`test_workflows.py` 等），全部在隔离临时目录执行、零写工作区 | **已实现** |
| `git diff --check HEAD` | 检查受跟踪文件的尾随空白、行尾符与冲突标记 | **已实现** |
| `python -B scripts/check.py --quick [--changed]` | 日常快速门禁（预算 `<= 5–10` 分钟）：并行跑 `check_docs.py`、`git diff --check`、单进程 `unittest discover`（跳过重复活仓扫描）、`deps.py --offline`、`uv run --frozen --no-sync ruff check`/`format --check`、`pyright`（优先直调 `.venv` 内置 `node` 入口）、合并单次 `pytest -m "not slow and not integration and not hardware" tests/unit tests/compliance`（支持 `--changed` 按三包反向依赖裁剪单测） | **已实现** |
| `python -B scripts/check.py --ci [--docs-only\|--include-slow]` / `--ci-scope` | CI 作业 `repository-quality`（`--ci-scope` 独立可单测范围分类器；`--ci` 跑 `-m "not slow and not hardware"`；纯文档 PR 走 `--ci --docs-only` 跳过 Python 工作区工具链）与每周 Windows 演练（`--ci --include-slow` 跑全量 `-m "not hardware"`）的确定性门禁入口 | **已实现** |
| `python -B scripts/check.py` | 完整阶段门禁：在并行基础上执行全量 `pytest -m "not hardware"`、`scripts/deps.py --audit`（并行网络审计），以及（Windows）NSIS `3.13` 打包与 `wield-dev-test` 升级演练 | **已实现** |
| `python -B scripts/deps.py [--audit]` | 核对锁定依赖可用新版本（默认零等待立即提示）、OSV 漏洞（例外表 [scripts/deps-exceptions.json](../../scripts/deps-exceptions.json)）与 `.github/workflows/*.yml` 40 位 Action SHA 白名单一致性（无 `uv.lock` 时跳过锁文件但仍严格校验 workflow SHA） | **已实现** |
| `python -B scripts/fetch_nsis.py` | 从官方源按固定 SHA-256 下载并校验 NSIS `3.13` 便携包，安全解压至 `.tools/nsis-3.13/` | **已实现** |
| `python -B scripts/fetch_uv.py [--github-path]` | 从官方 GitHub Releases 按固定 SHA-256 下载并校验锁定版本 `uv`（`0.13.7`），安全解压至 `.tools/uv-0.13.7-<platform>/` 并支持写入 `GITHUB_PATH`（零第三方 CI Action） | **已实现** |
| `uv sync --locked` | 按仓库锁定 `uv.lock` 同步三包 Monorepo（`wield-sdk` / `wield-gateway` / `wield-app`）及开发工具链至 `.venv/` | **已实现** |
| `uv run wield --gui` | 以源码开发模式启动 5 区零 WebView 原生桌面坞站（默认数据隔离于 `.local/wield-dev/`，不触碰正式通道） | **已实现** |
| `python -B scripts/generate_icons.py [--check]` | 零第三方依赖生成并校验 `packaging/assets/` 双通道矢量/多分辨率 `.svg`/`.png`/`.ico` 图标资产 | **已实现** |
| `python -B scripts/package.py [--channel wield-dev\|wield\|wield-dev-test] [--version <ver>] [--install\|--install-only\|--rehearsal]` | Windows 瘦核心组装与 NSIS `3.13` 打包、`wield-dev` 自动安装与 `wield-dev-test` 隔离安装/升级/卸载演练（`AC-07`） | **已实现** |

<a id="channels"></a>
## 3. 全小写双通道隔离与 Local-First 数据根目录

所有机器侧标识——安装目录、应用数据目录、用户文档目录、卸载注册表键、可执行名、命名管道前缀、单实例互斥量、OS 密钥库命名空间、CLI/配置通道标识——统一使用严格全小写 **`wield`**（正式通道）、**`wield-dev`**（开发通道）与 **`wield-dev-test`**（安装演练测试身份）；安装后与界面显示名称统一采用全大写品牌名 **`WIELD`** / **`WIELD Dev`** / **`WIELD Dev Test`**（[DEC-024](../decisions.md#dec-024)）。双通道与测试身份物理隔离，**绝不共享配置、数据库、凭据、运行态发现文件、用户文档或单实例锁**。

| 运行形态 / 通道 | 安装目录（Windows） | 卸载注册表项（`HKCU`） | 数据、运行态与隔离边界 |
| :--- | :--- | :--- | :--- |
| **正式通道（`wield` / `WIELD`）** | `%LOCALAPPDATA%\Programs\wield` | `HKCU\Software\Microsoft\Windows\CurrentVersion\Uninstall\app.desktop.wield`（`DisplayName=WIELD`） | 全部应用数据统一收敛至 `%LOCALAPPDATA%\wield\{config,secrets,workspace,cache,bin,envs,run,logs}`（不拆分 `%APPDATA%`）；用户文档与默认导出落于 `<Documents>\wield\`（`exports/`，经 Win32 `SHGetKnownFolderPath(FOLDERID_Documents)` 解析）；模型默认 `<WIELD_MODELS_DIR>` 或 `%LOCALAPPDATA%\wield\models`（支持非系统盘与外部只读挂载） |
| **开发通道（`wield-dev` / `WIELD Dev`）** | `%LOCALAPPDATA%\Programs\wield-dev` | `HKCU\Software\Microsoft\Windows\CurrentVersion\Uninstall\app.desktop.wield-dev`（`DisplayName=WIELD Dev`） | 全部应用数据统一收敛至 `%LOCALAPPDATA%\wield-dev\{config,secrets,workspace,cache,bin,envs,run,logs}`；用户文档与默认导出落于 `<Documents>\wield-dev\`（`exports/`）；模型默认 `<WIELD_MODELS_DIR>` 或 `%LOCALAPPDATA%\wield-dev\models`；受通道隔离硬守卫约束，绝不触碰正式通道 `wield` |
| **源码运行（未安装）** | 不适用 | 不适用 | 默认隔离在 Git 忽略的 `<repoRoot>/.local/wield-dev/`（含 `documents/exports/`，仓库外回退 `<systemTemp>/wield-source-dev/`）；禁止源码运行直接读写已安装的正式版 `wield` 应用数据、用户文档与凭据 |
| **绿色便携（`.wield-portable`）** | 任意解压目录 | 不写入注册表 | 全部应用数据与用户文档统一收敛至 `<root>\data\{config,secrets,workspace,models,cache,bin,envs,run,logs,documents}`（默认导出位于 `documents\exports`） |
| **安装演练（`wield-dev-test` / `WIELD Dev Test`）** | 系统临时目录 | `HKCU\...\Uninstall\app.desktop.wield-dev-test`（`DisplayName=WIELD Dev Test`，演练完毕自动卸载清理） | 全部应用数据、用户文档（`<temp_dir>/wield-dev-test/documents`）与快捷方式隔离在临时目录，绝不触碰真实 `<Documents>`；演练前后须做真实 `wield`/`wield-dev` 注册表、应用数据与用户文档快照零变化比对 |

- 目录解析优先级严格遵循：**`WIELD_HOME` 环境变量（含 `<WIELD_HOME>/documents`） > 同级 `.wield-portable` 标记 > 源码运行沙盒（`.local/wield-dev/`） > 通道对应标准系统目录**（标准系统模式支持 `WIELD_DOCUMENTS_DIR` 隔离测试覆写 `<Documents>` 根）。
- **通道隔离硬守卫**：`wield-dev`、`wield-dev-test` 与源码运行模式经 `assert_channel_path_isolated` 校验（解析软链、`..` 与大小写变体），严禁指向正式通道 `%LOCALAPPDATA%\wield` 或 `<Documents>\wield` 及其任意子目录。
- 所有非 SQLite 配置与运行发现文件（`config.toml`、`run/gateway.json`、`models_manifest.json`）强制使用**同目录临时文件 → `flush` → `os.replace`**原子写入，杜绝半截损坏文件。

<a id="packaging"></a>
<a id="dev-install"></a>
## 4. NSIS `3.13` 打包铁律与开发版自动安装

### 4.1 NSIS `3.13` 固定校验和与安装器硬契约（[DEC-004](../decisions.md#dec-004)、[DEC-020](../decisions.md#dec-020)）

1. **工具链固定校验和**：`scripts/fetch_nsis.py` 锁定官方 `nsis-3.13.zip` SHA-256 `ba63dffc4410ee89193e1cb5a41989991bd77c61068da17e3156d136b7b0b3d8` 并校验后解压至 `.tools/nsis-3.13/`（也允许经 `WIELD_MAKENSIS` 指向同版本 `makensis.exe`）。`packaging/nsis/wield.nsi` 顶部用 `!if "${NSIS_VERSION}" != "v3.13"` 拒绝非锁定版本，编译命令固定启用 `makensis -WX`（任何警告即构建失败）。
2. **按用户免管理员与瘦核心组装**：声明 `RequestExecutionLevel user`、`SetCompressor /SOLID lzma`（瘦核心安装包控制在 `~90–115MB`）；随包必含 [LICENSE](../../LICENSE) 与 [THIRD-PARTY-NOTICES.txt](../../THIRD-PARTY-NOTICES.txt)；落盘阶段原子写入 `app/.venv/pyvenv.cfg` 的 `home = $INSTDIR\runtime\python`（不修改任何保留的 LGPLv3 Qt DLL 二进制）。
3. **命令行与目录防撞**：
   - `/S` 静默安装；`/D=<目录>` 必须放在命令行**最后且绝不加引号**（即便路径含空格，调用脚本须拼完整命令行字符串而非转义参数列表）；`/RELAUNCH` 静默更新后重拉；`/NODESKTOP` 跳过桌面快捷方式（演练专用）。
   - 首次交互安装可选目录与非系统盘 `<WIELD_MODELS_DIR>`；已安装更新沿用卸载项中的 `InstallLocation`；`/D=` 换目录时先完整卸载旧副本再装新位置，保证同通道单安装单卸载项；目标目录若存在不属于本通道的 `Uninstall.exe`，静默安装以退出码 **`7`** 拒绝覆盖。
4. **运行实例优雅退出与文件解锁等待**：
   - 检测到通道单实例互斥量时，通过 `<身份> --quit-for-update` 经本用户控制面管道请实例保存后退出（最多等 30 秒，绝不强杀）；忙碌、超时或无法请求分别以退出码 **`3`（忙碌）**、**`4`（超时）**、**`5`（无法请求）**中止。
   - **必须等到可执行映像真实可写解锁**：互斥量释放早于进程句柄关闭，安装器在同一 30 秒窗口内须进一步确认目标 `.exe` 能以写方式打开，否则同样以退出码 `4` 结束。
5. **安全覆写、退出码 `8` 与快捷方式纪律**：
   - 覆盖升级先以 `/S /UPDATE` 调用旧卸载器清除旧清单文件再写入新文件，避免废文件残留；完整卸载清理程序文件、快捷方式、卸载项与 `Uninstall.exe`，**默认同时保留应用数据目录（`%LOCALAPPDATA%\<channel>`）、用户文档目录（`<Documents>\<channel>`）与 `<WIELD_MODELS_DIR>` 模型目录**。
   - 静默写入如遇任一文件写失败（被占用或无权限），安装器必须在写后检测并以退出码 **`8`** 中止，不写新卸载器与新卸载项，保持旧卸载项完好以便解除占用后重试。
   - **开始菜单快捷方式铁律**：仅在首次安装、`/D=` 换目录重装或交互式安装时创建（使用全大写显示名 `WIELD.lnk` / `WIELD Dev.lnk` / `WIELD Dev Test.lnk`）；**静默覆盖重装绝不创建、覆写或触碰开始菜单快捷方式**（尊重用户删除或既有快捷方式，`DisplayName` 注册表项与开发通道桌面快捷方式则同步使用 `WIELD Dev`）。

### 4.2 开发版自动安装协议（`scripts/package.py --install`）

凡需用户审核或实机测试的 PR（尤其是 `risk:high` 或界面/行为/安装改动），先在干净 PR 分支执行 `python -B scripts/package.py --install` 并记录回执；合并进 `main` 后再同步执行一次（设 `WIELD_DEV_AUTO_INSTALL=0` 或 `CI=true` 时跳过）：

1. **只碰 `wield-dev`（`WIELD Dev`）且首次自动安装**：读取 `HKCU\Software\Microsoft\Windows\CurrentVersion\Uninstall\app.desktop.wield-dev`；无卸载项即静默完成首次安装；支持干净 PR 分支与 `main`，绝不触碰 `wield`（`WIELD`）与测试身份。
2. **窗口开着时推迟**：已安装的 `wield-dev` 存在可见顶层窗口（最小化也算，隐藏至托盘不算）时，每 2 秒轮询等待关窗或进托盘，最多等 10 分钟；超时则跳过（不算失败）并在回执记 `reason=window_open`。
3. **优雅退出 + 静默安装 + 双核对 + 后台回托盘**：仅在托盘运行时经控制管道请求 `--quit-for-update`（最多 30 秒且等进程彻底退出，绝不强杀）→ `/S` 安装（10 分钟超时终止安装器）→ 核对卸载项 `DisplayVersion` 与可执行文件版本资源均等于新包 → 成功后**总是以 `--background` 静默拉起至托盘**（不弹主窗不抢焦点；处于 Agent 作业对象内时优先借桌面外壳 `explorer.exe` 启动或 `CREATE_BREAKAWAY_FROM_JOB` 防随沙箱结束）。
4. **camelCase 回执**：写入 `artifacts/package/install-dev.json`，统一字段含 `identity`、`installed`、`skipped`、`reason`、`error`、`firstInstall`、`oldVersion`、`newVersion`、`installLocation`、`wasRunning`、`windowOpen`、`deferred`、`deferMs`、`quitMs`、`relaunched`、`background`、`inJob`、`branch`、`gitSha`、`dirty`、`elapsedMs`、`at`。

<a id="gates"></a>
## 5. 两级质量门禁与安静回环测试铁律

### 5.1 三层质量门禁与 Pytest 标记约定

`pyproject.toml` 启用 `--strict-markers` 并注册 5 个标准标记：`slow`（耗时 `>2s` 压测/打包）、`integration`（多进程/回环/SQLite WAL/子进程集成）、`gui`（`PySide6-Essentials` 离屏控件）、`windows`（Windows 专属 OS/Job Object/NSIS）与 `hardware`（真机 NVIDIA GPU/混合 HiDPI/声卡，仅人工探针执行，永不入 CI）。

1. **Tier 1 本地快速门禁（`python -B scripts/check.py --quick`，`.githooks/pre-push` 自动触发，单轮预算 `<= 5–10` 分钟）**：
   - 并行执行 `scripts/check_docs.py`（必留本地以拦截本机参考索引与同级仓库名）、`git diff --check HEAD`、单进程 `unittest discover`（跳过与主门禁重复的活仓自检，单独执行测试文件时仍完整运行）、`scripts/deps.py --offline`、`ruff check`/`ruff format --check`、`pyright`（优先直调 `.venv` 内置 `node` 入口），以及合并单次 `pytest -m "not slow and not integration and not hardware" tests/unit tests/compliance`（含 `test_import_dag.py` 零 WebView 与三包 DAG 校验、`test_licenses.py` MIT 许可与包名黑名单校验）。
2. **Tier 2 PR / Push CI 门禁（`python -B scripts/check.py --ci`，`.github/workflows/ci.yml`）**：
   - 代码与依赖变更运行全部离线与合规门禁加 `pytest -m "not slow and not hardware"`（包含快速回环 `tests/integration`）；纯文档 PR 在作业内经 `git diff --name-only` 识别后走 `--ci --docs-only` 跳过 `uv sync` 与 Python 工具链，同时稳定产出 `repository-quality` 检查。
3. **Tier 3 完整门禁与每周只读演练（`python -B scripts/check.py` / `.github/workflows/release.yml`）**：
   - 本地发布前及高风险打包/更新/依赖改动跑 `python -B scripts/check.py`（全量 `pytest -m "not hardware"` + 并行 `scripts/deps.py --audit` + Windows 下 NSIS 3.13 打包与 `wield-dev-test` 升级演练）；每周一 `release.yml` 自动执行在线 CVE/依赖审计，且在 `main` 有新提交或手动 `workflow_dispatch` 时执行完整 Linux + Windows（`--ci --include-slow`）验证与构建演练。
4. **诚实状态记录**：结果严格区分 `passed`、`failed`、`blocked`、`not-run`；缺少平台工具或真机硬件时如实记 `not-run`，严禁靠删测、跳过或弱化断言凑绿。

<a id="quiet-tests"></a>
### 5.2 安静回环测试铁律

所有自动化测试、组件渲染与进程冒烟不得干扰开发者前台桌面与 GPU 使用：

- **无头零弹窗、零抢焦点**：Qt 测试固定设置 **`WIELD_QUIET=1`** 与 **`QT_QPA_PLATFORM=offscreen`**；桌面冒烟不显示前台置顶窗、不调用激活聚焦 API、不弹系统通知或文件对话框。
- **仅本机随机回环端口 + 禁走系统代理**：L1 网关、模拟上游 LLM、模拟 SSE/MCP 端点测试一律绑定 **`127.0.0.1:0`** 随机空闲端口，且全部测试客户端硬设 **`trust_env=False`**（屏蔽本机 `HTTP_PROXY`/`ALL_PROXY`），阻断一切公网外发与系统防火墙弹窗。
- **子进程静默与 UTF-8 编码**：Windows 下所有测试与脚本拉起的子进程必须带 **`CREATE_NO_WINDOW`**（无黑框闪现）且显式指定 `encoding="utf-8", errors="replace"`；写文本文件一律 `newline="\n"` 或 `write_bytes` 保持 LF。
- **零全局系统状态与显存污染**：自动化测试**严禁注册系统全局热键**、**严禁写入或破坏系统剪贴板**、**严禁创建真实 CUDA Context 占用用户前台独显显存**（硬件探针与显存仲裁单测使用注入桩，真机 CUDA/NVENC 验证作为显式独立探针执行）；全部目录、SQLite 库与密钥桩重定向至临时目录，绝不触碰真实 `wield` 或 `wield-dev` 数据。

<a id="git-ci-release"></a>
## 6. Git、远端保护、CI、只读发布演练与版本号

- **本地 Git 配置与不可改写根提交**：
  - 默认分支 `main`，远端 `本地工程记录`；
  - 每个克隆必须设置 `core.autocrlf=false`、`pull.ff=only`、`fetch.prune=true`、`core.hooksPath=.githooks`；
  - 初始根提交 **`初始化节点`**（0 字节 `README.md` + DCO 签名）**永久不可改写**；
  - 严禁 `--all`、`--mirror` 或强推 `main`；请求频率见 [6.2](#github-requests)。
- **远端 `main-protection` 规则集与配置镜像**：
  - 远端激活无绕过豁免的 `main-protection` Ruleset（ID `28843023`）：禁止删分支与强推、强制线性历史、仅允许 Squash 合并（提交标题取 PR 标题、正文取 PR 正文、合并后自动删分支）、所有评审线程必须解决、唯一必需状态检查 **`repository-quality`**（GitHub Actions `integration_id: 15368`）；
  - 远端开启 Issues（`collaborators_only`）与 Discussions、关闭 Wiki 与 Projects、PR 仅限协作者、网页提交强制 DCO；
  - 远端策略镜像保存在 [`.github/repository-settings.json`](../../.github/repository-settings.json)、[`.github/rulesets/main.json`](../../.github/rulesets/main.json) 与 [`.github/actions-policy.json`](../../.github/actions-policy.json)，修改远端设置时须同步回读并更新镜像。
- **CI（`ci.yml`）、只读每周构建演练（`release.yml`）与零第三方 Action 白名单**：
  - [`.github/workflows/ci.yml`](../../.github/workflows/ci.yml)：唯一必需 job 名严格为 **`repository-quality`**，**绝不在 `on:` 设 `paths` 过滤**（确保纯文档 PR 也稳定产出检查）；运行于 `ubuntu-24.04`（超时 15 分钟），顶层 `permissions: { contents: read }`，`actions/checkout` 必设 `persist-credentials: false` 与 `fetch-depth: 0`；先执行 PR 提交 DCO `Signed-off-by:` 校验与单行调用 `python -B scripts/check.py --ci-scope` 范围识别（纯文档 PR 跳过 `uv` 缓存/同步并运行 `python -B scripts/check.py --ci --docs-only`，其余事件与含代码/合规/配置改动一律完整运行 `python -B scripts/check.py --ci`）。
  - [`.github/workflows/release.yml`](../../.github/workflows/release.yml)（`Release Build Check`，[DEC-005](../decisions.md#dec-005)、[DEC-021](../decisions.md#dec-021)）：仅由每周一 `00:00 UTC` 定时与无参数 `workflow_dispatch` 触发，顶层 `permissions: {}`，全部作业仅持只读权限（`plan` 为 `contents: read` + `actions: read`，`check`/`build` 为 `contents: read`）且守卫 `github.ref == 'refs/heads/main'`；定时触发由 `plan` 对比 `main` `HEAD` 与最近一次成功运行的 `head_sha`（异常时 fail-open 为 `run_heavy=true`，手动 `workflow_dispatch` 恒为 `run_heavy=true`）：空闲周跳过重型 Windows `build`，仅在 Linux 运行文档校验与在线 `scripts/deps.py --audit`（新版本即时盘点/OSV/Action SHA，上传 7 天报告，断网退码 `2` 记告警不误炸、真实漏洞退码 `1` 硬拦截）；活跃周额外在 `windows-2025`（缓存 `.tools/uv-*` 与 `.uv-cache`）执行 `python -B scripts/check.py --ci --include-slow`（本机 NSIS 3.13 正式/开发通道打包与 `wield-dev-test` 演练已由 `scripts/package.py` 落地，后续将接入 CI `build` 作业替换占位包）并经 `actions/upload-artifact` 保留 7 天产物，**绝不自动打 Tag 或发布 GitHub Release**。
  - **零第三方 GitHub Action**：远端开启 `allowed_actions=selected`、`sha_pinning_required=true`、`github_owned_allowed=false`、`verified_allowed=false`，仅放行 40 位完整提交 SHA 锁定的 4 个官方动作（`actions/checkout`、`actions/setup-python`、`actions/cache`、`actions/upload-artifact`），由 `scripts/test_workflows.py` 离线强制校验；外部 Fork PR 须维护者批准后方可执行工作流。

<a id="outputs"></a>
### 6.1 版本号与生成物目录约定

- **版本号规则**：严禁创建 `M1`、`MVP-1` 等阶段 Git Tag；首个正式发行版从 **`v0.1.1`** 起递增，正式版发布说明唯一对应 [CHANGELOG](../../CHANGELOG.md) 同名二级标题小节；开发包统一使用 `0.1.0-dev.<UTC年月日时分>`，正式通道与开发通道互不跨通道检查更新。
- **生成物目录与单份留新**：构建缓存与运行输出仅写入 `.gitignore` 忽略目录（`.venv/`、`.tools/`、`build/`、`tmp/`、`__pycache__/`）；`dist/<通道>/` 与 `artifacts/<类别>/`（`package`、`audit`、`smoke`、`review`）每次写入临时目录校验后原子替换，每类只保留最新一份；`.local/` 专供本机开发沙盒，不清理、不入库。

<a id="github-requests"></a>
### 6.2 GitHub 请求频率

`gh` 命令、GitHub API、网页操作，以及对 GitHub 远端的 `git fetch`、`pull`、`push`，都记在同一个 GitHub 账号上，所有仓库、所有 Agent 共用。为降低被 GitHub 限流、标记或暂停的风险，按下面执行：

- **串行**：同一时间只发一个 GitHub 请求；不并行调用，不用 `&`、`xargs -P` 或并行工具调用批量发。
- **写操作有间隔、有上限**：建、改、关 issue 或 PR，评论、打标签、合并、重跑 CI、发版都算写操作。相邻两次至少间隔 10 秒，一个任务累计不超过 20 次；一次要处理 10 个以上 issue 或 PR 的批量整理，先征得用户同意再分批做。不自动循环开关 PR、刷标签或发相同评论。
- **不轮询**：不运行 `gh pr checks --watch`、`gh run watch` 等长挂命令，不写循环查询，不建定时查询 GitHub 的任务。查同一个 PR 的 CI 状态，相邻至少间隔 5 分钟，等待期间先做别的事；超过 1 小时仍没有结果，停止查询并告知用户。
- **读请求合并、复用**：一次 `--json` 取齐所需字段；本地 Git 或已有输出里有的信息不再查远端；列表查询加 `--limit`，不用 `--paginate` 遍历全部 issue、PR 或 Actions 记录。
- **Git 远端**：`git fetch`、`pull` 只在开工、合并前、合并后按需各做一次；本地验证完再一次性 push 有效进展，不循环 fetch 或 push，不为每个小改动单独 push。
- **出错即停**：遇到 403、429、`rate limit`、`secondary rate limit`、`abuse`，或账号被标记、暂停的提示，立即停止全部 GitHub 请求，不自动重试，不换账号或令牌绕过，把发生时间和错误信息报告给用户。
