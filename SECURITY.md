# Wield 安全策略与漏洞报告

如发现可能涉及以下高危边界的漏洞，请通过 [GitHub 私密安全通告](https://github.com/chialecode/wield/security/advisories/new)私下提交，切勿在公开的 [Discussions](https://github.com/chialecode/wield/discussions)、Issue 或 Pull Request 中披露可利用细节、真实密钥、`vault.enc` 文件或敏感个人数据：

- **全局纯离线隐私锁绕过**：开启纯离线隐私锁后仍发生非回环外网请求、DNS 泄漏或代理环境变量击穿；
- **凭据与信封密钥泄露**：`keyring` 主密钥、`vault.enc` 解密明文、上游 API Key、虚拟 API Key、Worker 令牌或控制面会话泄露至日志、错误回显、崩溃转储或非隔离目录；
- **本地网关与进程间越权**：L1 网关未授权 LAN/CORS 暴露、虚拟 Key 预算或模型白名单绕过、`QLocalServer` 跨用户越权连接；
- **注入与本地提权风险**：`wield://` URI 协议处理、资源管理器右键菜单、FFmpeg/外部引擎子进程参数注入、路径遍历或剪贴板密码管理器内容误落盘。

提交报告请尽量包含：受影响的分支或提交 SHA（或安装包版本与 `SHA256SUMS.txt` 摘要）、操作系统与通道（`wield` / `wield-dev`）、复现前提与最小步骤、影响范围，以及不含真实凭据和隐私的合成复现样本。

## 核心安全与隐私隔离边界

- **纯离线隐私锁（`OfflineGuardedTransport`）**：一键开启全局纯离线锁后，L1 网关在 HTTP 传输层物理阻断一切非回环目标地址（仅放行 `127.0.0.1`、`::1` 及经本地解析校验的回环 `localhost`），且全部本机 `httpx` 客户端强制 `trust_env=False`，彻底杜绝 `HTTP_PROXY` / `HTTPS_PROXY` 环境变量将本机或离线流量转发至外部网络（[架构与网关设计](docs/design/architecture.md#gateway)）。
- **信封加密密钥库（`vault.enc`）**：为规避 Windows Credential Manager 的 2,560 字节（1,280 UTF-16 字符）单条目硬上限，系统原生密钥库（`keyring`）仅存储 32 字节（44 字符）AES-256 主密钥，所有上游 API Key、虚拟 Key 凭据与敏感令牌经 `cryptography` AES-256-GCM 加密后存入 `vault.enc`，并按 `wield` / `wield-dev` 双通道严格隔离；严禁将明文密钥、`vault.enc`、`.env` 或数据库文件写入日志、配置模板、截图或 Git 仓库（[隐私与公开卫生](docs/dev-rules/sources-and-safety.md#privacy-hygiene)）。
- **虚拟 Key 与多进程边界**：L1 网关默认仅绑定 `127.0.0.1:11480` 零外网暴露；开启 LAN（`0.0.0.0`）或 CORS 时强制启用 Bearer 虚拟 Key，支持按客户端划分模型白名单与日/月云端费用预算上限；内部算力 Worker 绑定 `127.0.0.1:0` 动态端口并校验 256-bit `WIELD_WORKER_TOKEN`；L0 控制面 `QLocalServer` 启用 `UserAccessOption` 仅限当前用户访问，载荷严格采用 UTF-8 NDJSON 并全面禁用 `pickle`；`wield://` URI 与右键入口全程采用参数列表调用、禁用 `shell=True`，且外部 URI 仅允许预填输入打开界面。
- **剪贴板隐私过滤**：剪贴板总线监听时强制检测并跳过密码管理器隐私格式（`ExcludeClipboardContentFromMonitorProcessing`、`CanIncludeInClipboardHistory == 0`、`Clipboard Viewer Ignore`），不落盘敏感口令。

## 密钥与凭据泄露应急轮换

如果有效的上游模型 API Key、Wield 虚拟 API Key、`vault.enc` 主密钥或内部 Worker 令牌发生泄露，请立即按以下顺序处置：

1. **先在源头吊销并轮换**：前往对应模型或翻译服务商后台立即吊销泄露的 API Key；在 Wield 网关设置中作废并重新签发受影响的虚拟 API Key；通过密钥轮换流程生成新的 32 字节 `keyring` 主密钥并重加密 `vault.enc`；重启 L1 网关守护进程以刷新全部运行期 `WIELD_WORKER_TOKEN`。仅删除 Git 记录、日志文件或聊天文本**不能**使已泄露凭据失效。
2. **核查受影响窗口**：核对对应服务商后台用量账单与本机网关元数据审计日志，排查泄露时间窗内的异常调用或预算越界。
3. **根因修复与回归**：按 [REVIEW](REVIEW.md) `P0` 级别封堵泄露路径，并补充脱敏与离线阻断回归断言。

## 维护范围

项目当前处于早期基线建设阶段，尚无正式发行版。安全修复仅面向 `main` 分支最新代码持续维护，暂不承诺历史版本回溯支持或固定响应时限。
