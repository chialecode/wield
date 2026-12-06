# 贡献指南

AI Agent 与程序员遵循同一套工程规则：开工前先读 [AGENTS](AGENTS.md)，再看[文档索引](docs/README.md)与[有效决定](docs/decisions.md)。

## 完成一次改动

1. 在 [Issues](https://github.com/chialecode/wield/issues) 找到对应需求或缺陷；涉及跨包公共契约（`wield-sdk`、`ToolManifest`、L1 网关协议、SQLite Schema 或打包安装链路）的改动，先在 issue 里写清方案。
2. 新增或更换通用依赖前，先按[开源选型规则](docs/dev-rules/sources-and-safety.md#oss-policy)完成查证：严守 [MIT 许可红黄绿防线](docs/design/architecture.md#compliance)（零 GPL/AGPL 强传染库与包名黑名单）、绝对零 WebView 与官方源直连策略，并核对[本机参考索引](docs/dev-rules/workflow.md#local-reference)。
3. 克隆仓库后先启用本地钩子 `git config --local core.hooksPath .githooks`，再按[开发流程](docs/dev-rules/workflow.md#change-loop)推进：一个 issue 一个小 PR，分支命名 `<type>/<issue号>-<简短描述>`，提交遵循 Conventional Commits，每个提交携带 DCO `Signed-off-by`（`git commit -s`）。
4. 推送前运行快速门禁 `python -B scripts/check.py --quick`，PR 正文按模板填写真实验证证据与风险等级；由非作者按 [REVIEW](REVIEW.md) 独立审查后合并。合成测试通过不等于实机产品验收。

## 许可、DCO 与外部交流

- **许可与 DCO**：项目自有源码与文档采用 [MIT](LICENSE)，不另签 CLA；每次提交须附带 DCO `Signed-off-by` 声明（`git commit -s`），确认贡献者拥有合法提交权限并同意按 MIT 许可分发。
- **Issues 与 Discussions 分工**：Issues 与 Pull Request 仅允许仓库协作者创建；外部反馈、问题交流与功能建议请通过 [Discussions](https://github.com/chialecode/wield/discussions) 提出。
- **安全通告**：安全漏洞、纯离线隐私锁绕过或凭据风险请按 [SECURITY](SECURITY.md) 通过私密通道报告，切勿公开披露细节。

## 行为规范

请保持理性、尊重、以技术事实与可复现证据为准的沟通方式；禁止人身攻击、骚扰、贴入他人隐私或敏感凭据，共同维护简洁高效的开源协作氛围。
