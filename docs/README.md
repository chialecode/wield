# Wield 文档索引

先读[根入口](../README.md)与 [AGENTS](../AGENTS.md)。本仓采用精简二代分层文档体系（[DEC-001](decisions.md#dec-001)）：产品正本（需求、路线与验收、有效决定）→ 系统架构与界面规范 → 时点调研快照 → 开发与工程规则；进行中的工作在 [GitHub Issues](https://github.com/chialecode/wield/issues)，需要用户决定、实机检查或外部授权的事项在 [`needs-user` issue](https://github.com/chialecode/wield/issues?q=is%3Aissue+label%3Aneeds-user)。

| 遇到什么问题 | 唯一正本 |
| :--- | :--- |
| 产品定位、竞品差异、三层架构、固定独立清单、5 大模块需求（`FR-*`/`NFR-*`）与纯 Python 红线 | [产品需求](requirements.md)（[定位](requirements.md#product)、[固定独立矩阵](requirements.md#architecture-model)、[功能需求](requirements.md#modules)、[体验与法务红线](requirements.md#redlines)） |
| 分几步交付、编码前 5 个 POC 红线、黑盒验收场景与上游平台风险是什么 | [路线与验收](delivery/roadmap.md)（[阶段路线](delivery/roadmap.md#stages)、[POC-1～5](delivery/roadmap.md#poc)、[验收 AC-01～08](delivery/roadmap.md#acceptance)、[上游风险 OSS-001～006](delivery/roadmap.md#oss-risks)） |
| 仓库治理、11 项产品基线与关键技术架构已经拍板了哪些决定 | [有效决定](decisions.md)（[治理](decisions.md#governance)、[产品基线](decisions.md#product-decisions)、[架构选型](decisions.md#architecture-decisions)） |
| 纯 Python 全栈选型、L0/L1/L2 多进程拓扑、双平面 IPC、显存仲裁、多媒体/OCR/ASR 引擎、瘦核心打包与 Windows Top 16 避坑怎么落地 | [系统架构](design/architecture.md)（[口径拉齐](design/architecture.md#baseline)、[选型总表](design/architecture.md#stack)、[多进程与固定清单](design/architecture.md#topology)、[L1 网关与显存](design/architecture.md#gateway)、[媒体与多模态](design/architecture.md#media-engines)、[打包与三包 DAG](design/architecture.md#packaging)、[许可与避坑](design/architecture.md#compliance)） |
| 零 WebView Win11 原生界面令牌、无边框 Mica Alt/Acrylic 与 Snap Layouts、混合 HiDPI 截屏贴图、5 区原生 Main Dock/托盘与无障碍怎么设计 | [界面规范](ui.md)（[视觉令牌](ui.md#tokens)、[无边框壳层](ui.md#chrome)、[混合 HiDPI 截屏贴图](ui.md#capture-hidpi)、[5 区效率坞与托盘](ui.md#dock-tray)、[无障碍](ui.md#accessibility)） |
| 立项全栈、内嵌播放、普通话离线 ASR、PyTorch CUDA 槽与代理六维选型、许可排雷与关键陷阱证据在哪 | [立项调研快照（2026-12-06）](research/2026-12-06-initial-stack-baseline.md)、[媒体播放与普通话 ASR 调研快照（2026-12-06）](research/2026-12-06-media-player-and-mandarin-asr.md)、[Hugging Face 普通话 SOTA ASR 与代理调研快照（2026-12-07）](research/2026-12-07-hf-sota-mandarin-asr-and-proxy.md)、[Qwen3-ASR 1.7B PyTorch CUDA 调研快照（2026-12-07）](research/2026-12-07-qwen3-asr-1-7b-torch-cuda.md)（时点快照，非长期正本） |
| 怎样提 Issue、开小 PR、判断 `needs-user`/`risk:high`、独立审查、多 Agent 并行、记教训与每周维护 | [开发流程](dev-rules/workflow.md)（[小 PR 流程](dev-rules/workflow.md#change-loop)、[高风险清单](dev-rules/workflow.md#high-risk)、[Swarm 并行](dev-rules/workflow.md#swarm)）、[审查口径](../REVIEW.md)、[教训台账](../LESSONS.md) |
| Python 3.12 / `uv` 工具链、全小写双通道隔离、NSIS 3.13 打包、两级门禁、安静回环测试、Git/CI/只读发布演练规则是什么 | [工程规则](dev-rules/engineering.md)（[双通道隔离](dev-rules/engineering.md#channels)、[打包与开发版安装](dev-rules/engineering.md#packaging)、[两级门禁与安静测试](dev-rules/engineering.md#gates)、[Git 与 CI/发布](dev-rules/engineering.md#git-ci-release)）、[更新日志](../CHANGELOG.md) |
| 开源六维查证、MIT 许可红黄绿防线与 LGPLv3/独立进程边界、指令来源安全、纯离线锁、信封加密与公开内容卫生红线是什么 | [来源与安全](dev-rules/sources-and-safety.md)（[许可防线](dev-rules/sources-and-safety.md#license-boundary)、[隐私锁与密钥](dev-rules/sources-and-safety.md#privacy-hygiene)、[公开卫生](dev-rules/sources-and-safety.md#public-scrubbing)）、[安全报告](../SECURITY.md)、[第三方许可](../THIRD-PARTY-NOTICES.txt) |
| 如何参与贡献或报告安全漏洞 | [贡献指南](../CONTRIBUTING.md)、[安全报告](../SECURITY.md)、[MIT 许可](../LICENSE) |
