# 纯离线隐私锁与代理配置指南

Wield 默认坚持本地优先与隐私可控：你可以随时开启 **纯离线隐私锁** 在传输层物理阻断一切外网连接（0 字节外发），也可以在联网下载模型或提取 Bangumi 术语时精细控制出站代理、绕过规则与下载源覆写。

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="../assets/wield-settings-privacy-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="../assets/wield-settings-privacy-light.png">
    <img src="../assets/wield-settings-privacy-dark.png" alt="Wield 设置中心的网络与代理页面，展示激活纯离线隐私锁后的青色顶栏与底栏状态标识、系统代理探测结果、手动 SOCKS5 代理与 NO_PROXY 配置" width="840">
  </picture>
</p>

## 纯离线隐私锁（0 字节外发保证）

### 开启方式与视觉标识

点击窗口底部状态栏左侧的 **「在线模式 / 纯离线锁」** 按钮，或在 `config.toml` 中设置 `privacy_lock = true`，也可通过本地网关接口 `POST /internal/privacy-lock` 切换。

开启后全应用立即呈现一致的 **青色（Teal）安全状态标识**：
- 顶部标题栏右侧亮起 **「纯离线锁」** 徽章；
- 底部状态栏切换为青色 **「纯离线锁」** 按钮；
- 设置中心「网络与代理」页展示青色离线横幅，「大模型（LLM）服务」页展示信封密钥与纯离线锁策略提示，且触发云端连通性测试时立即返回青色 `403` 拦截反馈；
- 术语库的 Bangumi 导入、模型中心的在线下载与 Hugging Face 搜索（含 GGUF 大模型搜索与量化拉取），以及大模型工作台、字幕工坊与对外 `/v1/*` 网关中指向非回环云端服务的 OpenAI 兼容请求自动禁用。

### 传输层物理阻断机制

纯离线隐私锁并非仅靠隐藏 UI 按钮实现，而是在底层 HTTP 客户端统一通过 `OfflineGuardedTransport` 强制拦截：

- **本地回环直连不受阻断**：L0 桌面端与 L1 本地网关之间的 `127.0.0.1`、`::1`、`localhost` 通信始终强制 `trust_env=False` 直连，既不受系统代理干扰，也不会被纯离线隐私锁阻断。
- **外部 LLM 0 字节拦截 vs 本机回环服务离线放行**：纯离线隐私锁激活时，任何指向公网域名或外部地址的 `/internal/llm/{chat,chat/stream,models,embeddings,test}` 与对外 `/v1/{chat/completions,embeddings}` 请求都会在读取上游密钥与建立外网 Socket 前被物理拦截并返回 HTTP `403`（`offline_privacy_lock_active`，外发 **0 字节**）；`GET /v1/models` 亦自动隐藏外部提供商，仅列出本机回环服务。指向本机回环地址的标准 OpenAI 兼容服务（如 `http://127.0.0.1:11434/v1`、`http://127.0.0.1:1234/v1` 等）会自动直连放行，无需 API Key 即可在大模型工作台对话、字幕润色翻译及本机 `/v1/*` 转发中完全离线使用。
- **可选局域网白名单**：`PrivacyLockState` 内部预留 `allowed_lan_ips` 字段（默认空集合，仅严格校验 IPv4/IPv6 字面量且必须属于 RFC1918/ULA 私有网段）。
- **一切非回环目标 0 字节拦截**：任何试图访问公网域名或非白名单 IP 的请求都会在建立 Socket 连接前直接抛出 `OfflinePrivacyBlockedError`，若经由 L1 网关触发则返回 HTTP `403`（`error: "offline_privacy_lock_active"`）。
- **优先级高于代理设置**：一旦纯离线隐私锁激活，无论 `[network]` 中配置了系统代理还是手动代理，均被物理覆盖，不会有任何数据包经由代理外发。

## 出站代理配置（`[network]`）

在 **设置 -> 网络与代理** 中（对应 `config.toml` 的 `[network]` 段）可配置 3 种代理模式，保存后立即对后续模型下载、Hugging Face 搜索与 Bangumi 提取生效：

| 代理模式（`proxy_mode`） | 行为说明 |
| :--- | :--- |
| 跟随系统代理（`system`，默认） | 自动探测 Windows 系统代理与环境变量代理，仅对非回环外网请求生效 |
| 不使用代理（`direct`） | 强制忽略系统代理与环境变量代理，所有外网请求直接连接目标源 |
| 手动配置代理（`custom`） | 仅使用下方填写的 `proxy_url` 作为出站代理 |

### `proxy_url` 安全校验规则

- **允许的协议前缀**：`http://`、`https://`、`socks5://`、`socks5h://`（推荐使用 `socks5h://` 让代理端解析 DNS）。
- **禁止内嵌凭据**：出于安全考虑，严格拒绝包含内嵌账号密码（`userinfo` 与 `@` 凭据段）的代理 URL（配置加载与界面保存均会校验拦截）；同时系统代理探测结果在 UI 显示前会自动脱敏移除任何内嵌凭据。

### 不走代理列表（`no_proxy`）

- 使用英文逗号分隔无需走代理的域名后缀、主机名或 CIDR 网段，例如 `localhost,127.0.0.1,192.168.0.0/16,.internal.local`。
- **回环强制绕过**：`127.0.0.1`、`localhost`、`::1` 始终自动绕过代理且不可被覆盖，确保本地网关与 SSE 事件流永远不会被代理劫持导致超时或 502。

### 连通性测试

点击「测试 Hugging Face 连通性」会使用当前表单中的草稿代理设置与当前离线隐私锁状态探测 `https://huggingface.co`：
- 若纯离线隐私锁处于开启状态，测试会立即返回离线拦截提示而不发送外网数据包；
- 在线模式下返回可达状态与耗时，方便在保存前验证代理配置。

## 自定义下载源与本地工具路径

在 **设置 -> 下载源与工具** 或 **模型与组件中心** 右侧面板中，可以按需覆盖官方下载源（留空则始终直连官方源）：

| 配置方式 | 生效位置 | 说明 |
| :--- | :--- | :--- |
| `custom_hf_endpoint` 或环境变量 `HF_ENDPOINT` | 所有 Hugging Face 仓库下载与搜索 | 例如配置私有或镜像站根地址（须为合法 `https://` 或 `http://` URL）；设置页的 `custom_hf_endpoint` 优先级高于环境变量 |
| `[custom_download_urls]` | 模型中心单个资产详情面板 | 按 `asset_id` 单独覆写某个资产的下载 URL，支持一键「恢复官方源」 |
| `[tool_paths]` | 模型中心资产卡片「指定本地路径…」 | 直接指向本机已有 `ffmpeg` / `mpv` 可执行文件，适合完全离线内网环境 |

> 即使配置了自定义镜像源或覆写 URL，内置资产清单中声明了 SHA-256 摘要的文件仍会在落盘前强制校验完整性；校验不匹配的文件会被拒绝替换现有资产。

## 加密密钥库与凭据卫生（`vault.enc` + `keyring`）

所有第三方敏感凭据与本机网关鉴权密钥（云端 LLM API Key、本机 `/v1/*` 网关 Bearer 密钥 `gateway:api_key`［前缀 `wld-gw-`］、可选的 Bangumi Access Token）均与声明式配置严格分离，遵循信封加密隔离规范：

- **32 字节主密钥 + AES-256-GCM 信封加密**：全部真实密钥经随机 12 字节 Nonce 与绑定渠道/密钥库 ID 的 AAD 加密写入 `<channel_root>/secrets/vault.enc`；主密钥仅 32 字节（Base64 44 字符），在标准安装模式下存放于操作系统凭据管理器（`keyring`，服务名按通道隔离为 `app.desktop.<channel>.vault`），在 Windows 便携模式下通过受当前用户保护的 DPAPI 加密存放于 `vault.dpapi.key`，彻底规避 Windows Credential Manager 2,560 字节单条上限。
- **`config.toml` 与日志零明文**：`config.toml` 仅保存非敏感引用标识 `secret_id` 与 `[gateway]` 布尔/路由开关；设置页加载时密钥输入框始终留空，本机网关密钥仅在生成/轮换时提供一次性明文展示与一键复制（离开页面自动清零），客户端示例片段始终使用脱敏占位符；所有网关错误消息与诊断日志（含 `app.log` 与 `gateway.log`）均经正则脱敏 Scrub，覆盖 `sk-*`、`wld-gw-*` 与 Bearer 凭据，绝不回显或落盘明文。
- **损坏安全隔离与显式恢复**：若 `vault.enc` 遭外部篡改、跨通道迁移或系统主密钥缺失，系统绝不会静默覆盖原有文件；设置中心「大模型（LLM）服务」页会弹出恢复横幅，仅在用户二次确认点击「备份并重置密钥库」后将原文件备份为 `vault.enc.corrupt.<UTC时间戳>.bak` 并重建干净密钥库。

## 常见网络排查

- **开启系统代理后本地网关连接失败**：无需担心——Wield 内部对 `127.0.0.1`、`::1`、`localhost` 强制使用 `trust_env=False` 并硬编码绕过代理；如使用外部脚本调用 L1 网关，请同样确保脚本绕过代理（如 `curl --noproxy '*' http://127.0.0.1:11480/healthz`）。
- **提示「禁止内嵌账号密码」**：请从 `proxy_url` 中移除 `username:password@`，改为使用本机无认证转发端口（如 `socks5h://127.0.0.1:1080`）。
- **离线隐私锁开启后忘记关闭导致模型无法下载**：观察窗口右上角或左下角是否存在青色「纯离线锁」标识，点击左下角按钮即可切回在线模式。
