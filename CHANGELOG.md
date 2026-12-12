# 更新日志

本文件遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 风格，记录 Wield 正式发行版的变更。

正式发行版版本号从 `v0.1.1` 起步并按 `v0.1.x` 递增；首个正式版发布前的开发通道构建统一使用 `0.1.0-dev.<UTC年月日时分>`，阶段里程碑（`M1`、`MVP-1`、`MVP-2` 等）不打 Git 标签。每个正式版以版本号作为二级标题，该节正文直接作为 GitHub Release 说明与应用内“更新内容”的唯一正本（[Git、CI 与发布](docs/dev-rules/engineering.md#git-ci-release)）。

## Unreleased

### Added

- 建立仓库根治理与 AI 协作入口（[README](README.md)、[AGENTS](AGENTS.md)、[CLAUDE](CLAUDE.md)、[REVIEW](REVIEW.md)、[LESSONS](LESSONS.md)、[CONTRIBUTING](CONTRIBUTING.md)、[SECURITY](SECURITY.md)、[THIRD-PARTY-NOTICES.txt](THIRD-PARTY-NOTICES.txt)）及统一编辑器/行尾/忽略配置（`.python-version`、`.editorconfig`、`.gitattributes`、`.gitignore`）。
- 落地精简二代分层文档架构（`docs/`）并无损归位产品需求正本（[docs/requirements.md](docs/requirements.md)）、纯 Python 技术架构总蓝图（[docs/design/architecture.md](docs/design/architecture.md)）、有效决定台账（[docs/decisions.md](docs/decisions.md)）、零 WebView 界面规范（[docs/ui.md](docs/ui.md)）、阶段交付路线（[docs/delivery/roadmap.md](docs/delivery/roadmap.md)）、开发规则三正本（`docs/dev-rules/`）与初始选型基线快照（[docs/research/2026-12-06-initial-stack-baseline.md](docs/research/2026-12-06-initial-stack-baseline.md)）。
- 落地本地 Git 钩子（`.githooks/pre-push` 快速门禁与 `.githooks/prepare-commit-msg` 自动补签 DCO）及与远端零漂移的 `.github/` 配置镜像、Issue/PR 模板、Dependabot 每日即时更新策略、CI `repository-quality` 工作流（含 DCO 校验）与每周只读 `Release Build Check` 工作流。
- 落地零第三方依赖的纯 Python 3.12 标准库治理脚本（`scripts/check_docs.py`、`scripts/check.py`、`scripts/deps.py`、`scripts/fetch_nsis.py`）及全套离线单元测试套件。
