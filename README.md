# Wield

[![License](https://img.shields.io/badge/license-MIT-111111)](LICENSE)

**Wield（`Wield Integrated Extensible Local Dock`）** 是一款本地优先、纯 Python 技术栈构建的集成可扩展桌面效率坞，优先面向 Windows 10/11 + NVIDIA 独显环境（兼容 CPU / DirectML 降级，接口预留 macOS Apple Silicon）。Wield 明确聚焦深度工作流效率坞（Main Dock + 系统托盘轻量中枢 + 模块专属全局热键 + 剪贴板数据总线），不做全局快捷启动器；它以共享的本地 AI 网关与跨模态显存单核仲裁为底座，将 100% 原生零 WebView 大模型工作台、现代音视频转码工坊、离线转字幕工坊、混合 HiDPI 零偏移截图贴图与划词/批量 OCR 翻译无缝串联，并支持官方固定选择性独立运行（拆离浮窗、桌面快捷方式、`wield://` URI、CLI 与右键直达）。

## 核心能力

- **L0 常驻轻中枢与热态微工具**：系统托盘 Quick Access、全局热键冲突治理、P0 剪贴板历史与智能动作总线，以及 `<200ms` 唤起的极速截图贴图、划词与截图 OCR/翻译、按住说话实时语音听写。
- **L1 共享本地 AI 网关与显存单核仲裁**：自研零 CUDA 控制面守护进程（默认 `127.0.0.1:11480`，兼容 OpenAI 与后续 Anthropic/MCP 协议）、语义能力槽位弹性混合路由、一键全局纯离线隐私锁、Per-Slot Windows Job Object 确定性释显存，以及跨工具共用、默认直连官方源并支持本地目录零拷贝挂载的模型资产仓库。
- **L2 隔离重任务工坊与零 WebView 工作台**：纯原生 `PySide6-Essentials` 大模型工作台、现代音视频转码工坊（按需独立 `ffmpeg` 子进程 + NVENC）、离线转字幕工坊（前置 ONNX VAD + 零 GPL `ctranslate2`）与双层可搜索 PDF 离线 OCR，重任务关窗即彻底退出并由操作系统 100% 回收内存。

技术架构：纯 Python 3.12 + `uv` 三包 Monorepo（`wield-sdk` / `wield-gateway` / `wield-app`）+ `PySide6-Essentials`（绝对零 WebView）+ 瘦核心 `python-build-standalone` 与隔离组件环境 + NSIS 3.13 按用户免管理员安装器。详见[产品需求](docs/requirements.md#product)、[技术架构](docs/design/architecture.md#baseline)、[有效决定](docs/decisions.md)与[初始选型基线](docs/research/2026-12-06-initial-stack-baseline.md)。

## 状态

阶段交付路线、POC 探针、验收场景与上游风险见[路线与验收](docs/delivery/roadmap.md#stages)；进行中的需求、缺陷与后续迭代项见 [Issues](https://github.com/chialecode/wield/issues)。工具链与门禁命令以[工程规则](docs/dev-rules/engineering.md#toolchain)记录的实际落地状态为准。

## 入口

- 参与开发：先读 [AGENTS](AGENTS.md)，再看[文档索引](docs/README.md)。
- 需要维护者处理的事：[`needs-user` issue](https://github.com/chialecode/wield/issues?q=is%3Aissue+label%3Aneeds-user)。
- 外部反馈、问题交流与功能建议：[Discussions](https://github.com/chialecode/wield/discussions)。
- 贡献指南：[CONTRIBUTING](CONTRIBUTING.md)；审查口径：[REVIEW](REVIEW.md)；安全漏洞私密报告：[SECURITY](SECURITY.md)；变更记录：[CHANGELOG](CHANGELOG.md)。

## 许可

项目自有源码与文档采用 [MIT](LICENSE)；第三方依赖与运行时组件保留各自的许可和通知（见 [THIRD-PARTY-NOTICES.txt](THIRD-PARTY-NOTICES.txt)）。
