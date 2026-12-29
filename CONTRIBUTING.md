# 贡献指南

AI Agent 与程序员遵循同一套工程规则：开工前先读 [AGENTS](AGENTS.md)，再看[文档索引](docs/README.md)与[有效决定](docs/decisions.md)。

## 完成一次改动

1. 阅读[本地工作记录](docs/dev-rules/worklog.md)，对照需求确认本次目标和可复现的验收场景。
2. 新增或更换通用依赖前，先按[开源选型规则](docs/dev-rules/sources-and-safety.md#oss-policy)完成查证：严守 [MIT 许可红黄绿防线](docs/design/architecture.md#compliance)（零 GPL/AGPL 强传染库与包名黑名单）、绝对零 WebView 与官方源直连策略，并核对[本机参考索引](docs/dev-rules/workflow.md#local-reference)。
3. 按[开发流程](docs/dev-rules/workflow.md#change-loop)从最新 `local` 开工。修改范围清晰的小任务可以在本机主线完成，独立任务使用短分支。
4. 运行 `python -B scripts/check.py --quick`，按变更补足验证，按 [REVIEW](REVIEW.md) 核对证据。明确暂存路径，执行 `git diff --cached --check` 和 `git commit -s`。交付结果写在本地，跨会话事项记入工作记录。

## 许可、DCO 与外部交流

- **许可与 DCO**：项目自有源码与文档采用 [MIT](LICENSE)，不另签 CLA；每次提交须附带 DCO `Signed-off-by` 声明（`git commit -s`），确认贡献者拥有合法提交权限并同意按 MIT 许可分发。
- **安全通告**：安全漏洞、纯离线隐私锁绕过或凭据风险请按 [SECURITY](SECURITY.md) 通过私密通道报告，切勿公开披露细节。

## 行为规范

请保持理性、尊重、以技术事实与可复现证据为准的沟通方式；禁止人身攻击、骚扰、贴入他人隐私或敏感凭据，共同维护简洁高效的开源协作氛围。
