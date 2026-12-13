# 更新日志

本文件遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 风格，记录 Wield 正式发行版的变更。

正式发行版版本号从 `v0.1.1` 起步并按 `v0.1.x` 递增；首个正式版发布前的开发通道构建统一使用 `0.1.0-dev.<UTC年月日时分>`，阶段里程碑（`M1`、`MVP-1`、`MVP-2` 等）不打 Git 标签。每个正式版以版本号作为二级标题，该节正文直接作为 GitHub Release 说明与应用内“更新内容”的唯一正本（[Git、CI 与发布](docs/dev-rules/engineering.md#git-ci-release)）。

## Unreleased

### Added

- 建立仓库根治理与 AI 协作入口（[README](README.md)、[AGENTS](AGENTS.md)、[CLAUDE](CLAUDE.md)、[REVIEW](REVIEW.md)、[LESSONS](LESSONS.md)、[CONTRIBUTING](CONTRIBUTING.md)、[SECURITY](SECURITY.md)、[THIRD-PARTY-NOTICES.txt](THIRD-PARTY-NOTICES.txt)）及统一编辑器/行尾/忽略配置（`.python-version`、`.editorconfig`、`.gitattributes`、`.gitignore`）。
- 落地精简二代分层文档架构（`docs/`）、本地 Git 钩子（`.githooks/`）、Dependabot 每日即时更新策略、CI `repository-quality`（含 DCO 校验与 docs-only 路径分类）、每周只读 Option A `Release Build Check` 与零依赖治理脚本（`scripts/`）。
- 完成 `uv` 三包 Monorepo（`wield-sdk` / `wield-gateway` / `wield-app`）、单向 DAG 与 MIT/零 WebView 合规测试（`tests/compliance/`），并跑通 5 项编码前量化风险探针（`POC-1`～`POC-5`）。
- 落地零 WebView Win11 **5 区原生工作台壳**（`WieldFramelessChrome` + 亮/暗/跟随系统主题热切换 + 系统托盘常驻与快速启动优化，消除 Win11 首开 2.2s 重建卡顿）。
- 落地 **L1 零 CUDA 本地网关**（`127.0.0.1:11480`、`/internal/events` SSE 事件流、传输层 0 字节纯离线隐私锁 `OfflineGuardedTransport` + `trust_env=False`、Per-Slot Windows Job Object 显存仲裁 + NVML/`PdhAddEnglishCounterW` 遥测与 `Panic Free VRAM`）。
- 落地 **离线字幕工坊（`subtitle_studio`）**：万级本地录播虚拟化目录浏览、臂长隔离 `mpv.exe` 纯视频内嵌播放与沉浸式控制条、GY/T 301/357 广电级画面锚定及中/日双语排版规范引擎、**11 种离线 ASR 引擎**（CPU `sherpa-onnx` 9 引擎 + 隔离 PyTorch CUDA `Qwen3-ASR-1.7B` 与 MIT `Anime-Whisper`）、强制 CPU `silero-vad`、跨文件 FTS5 检索与 SRT/ASS/TXT 导出（`旧记录 24`～`旧记录 74`）。
- 落地独立 **术语库（`glossary_hub`）**（SQLite 共享词表 + Bangumi API v0 四层专有名词提取 + 热词绑定与多格式导出，PR `旧记录 60`）、按应用维度筛选的 **模型中心（`model_hub`）**（官方 Hugging Face 断点续传 + SHA-256 + `socksio` 代理）、以及支持无损暂停/恢复/停止重排与孤儿缓存清理的 **后台任务队列（`task_queue`）**（PR `旧记录 64`、`旧记录 74`）。
- 提前落地 **NSIS 3.13 每用户无 UAC 瘦核心打包器与薄 GUI 启动器**（`scripts/package.py`、`packaging/nsis/{wield,launcher}.nsi`、双通道全小写隔离与 `wield-dev-test` 隔离升级演练，PR `旧记录 29`）。

### Fixed

- 按 [DEC-023](docs/decisions.md#dec-023) 修正 `wield.sdk.manifest` 中 `snap_pin`、`lingua_ocr`、`subtitle_studio` 与 `ai_workbench` 的 `stage` 阶段倒挂，并补充全量 `ToolManifest.stage` 契约单测。
- 修复 `packaging/nsis/launcher.nsi` 中 `EnsurePyvenvHome` 首轮 `FileRead` 触及 EOF 后未调用 `ClearErrors` 导致二轮 `pyvenv.cfg` 自愈被粘滞错误位中断的缺陷，并补齐 `wield.nsi` `write_fresh` 路径的 `ClearErrors` 防护与静态测试断言。
- 升级 `scripts/check_docs.py` 支持在 linked `git worktree` 中通过 `git rev-parse --git-common-dir` 解析主工作区同级 `.git` 仓并开放 `docs/{guides,reference,assets}` 目录；同步更新 `.github/workflows/ci.yml` 将 `docs/assets/*.{png,svg}` 与 `README.en.md` 纳入 docs-only 路径。
