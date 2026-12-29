# L1 本地网关 API 与 SSE 事件参考

Wield 的本地 AI 推理与显存仲裁控制面（`wield-gateway`）是一个 **零 CUDA 加载** 的轻量化 FastAPI/Uvicorn 本地服务：它本身不导入 PyTorch、ONNX Runtime 或任何 GPU 驱动库，仅负责任务编排、SSE 事件广播、硬件遥测与通过独立子进程（Windows Per-Slot Job Object）隔离执行重推理。

本文档覆盖当前 **已实际实现** 的全部 19 个 HTTP 与 SSE 契约（含 16 个内部控制与 LLM 路由及 3 个本机回环 OpenAI `/v1/*` 兼容端点），与 `packages/wield-gateway/src/wield/gateway/{app,openai_compat,llm_service}.py` 及 `packages/wield-sdk/src/wield/sdk/{events,gateway_types,llm_types,vault_types}.py` 严格一致。

## 监听地址与运行态发现

- **回环独占绑定**：固定绑定 `127.0.0.1`，默认首选端口 `11480`；若端口被占用则自动回退到系统分配的临时空闲端口 `:0`。
- **服务发现文件**：网关启动就绪后原子写入 `<channel_root>/run/gateway.json`，客户端应始终从此文件读取实际监听端口与 `instance_id`：

```json
{
  "host": "127.0.0.1",
  "port": 11480,
  "pid": 24816,
  "channel": "wield-dev",
  "version": "0.1.0",
  "instance_id": "9f8e7d6c-...",
  "launched_by": "core",
  "started_at_utc": "2026-12-08T12:00:00Z"
}
```

> 本地调用网关时请务必绕过任何 HTTP/SOCKS 系统代理（例如 `curl --noproxy '*' http://127.0.0.1:11480/healthz` 或 Python `httpx.Client(trust_env=False)`）。

## 已实现 HTTP / SSE 端点总览

| 方法与路径 | 成功状态码 | 常见错误码 | 说明 |
| :--- | :--- | :--- | :--- |
| `GET /healthz` | `200` | — | 健康检查，返回版本、渠道、隐私锁状态、PID 与 `instance_id` |
| `GET /internal/events` | `200`（`text/event-stream`） | `422` | 全局 Server-Sent Events 实时事件流，支持 `Last-Event-ID` 断线补发与心跳 |
| `POST /internal/asr/jobs` | `202` | `409`、`422` | 提交异步离线 ASR 转写任务 |
| `GET /internal/asr/jobs` | `200` | — | 列出当前网关内存中的全部 ASR 任务进度快照 |
| `GET /internal/asr/jobs/{job_id}` | `200` | `404` | 查询单个 ASR 任务进度与已生成的 `segments` 列表 |
| `DELETE /internal/asr/jobs/{job_id}` | `200` | `404` | 取消指定 ASR 任务并返回取消后的进度状态 |
| `GET /internal/vram/status` | `200` | — | 获取 GPU 显存遥测、WDDM 可用预算与当前活跃推理槽位详情 |
| `POST /internal/vram/panic-free` | `200` | — | 一键紧急清显存：取消活跃 ASR 任务并 `< 1.5s` 终止全部 Per-Slot Job Object |
| `GET /internal/privacy-lock` | `200` | — | 查询当前纯离线隐私锁开关、原因与局域网白名单 |
| `POST /internal/privacy-lock` | `200` | `422` | 切换纯离线隐私锁状态并广播 `privacy.lock_changed` 事件 |
| `POST /internal/llm/chat` | `200` | `400`、`403`、`422`、`502`、`503`、`504` | 经网关受保护传输层调用标准 OpenAI 兼容（云端或本机回环）非流式聊天补全（返回 `content` 与解析后的 `reasoning_content`；严格按 `secret_id` 从 `vault.enc` 解析密钥，禁止请求体传入明文 API Key） |
| `POST /internal/llm/chat/stream` | `200`（`text/event-stream`） | `400`、`403`、`422`、`502`、`503`、`504` | 流式聊天补全 SSE，逐帧输出 `LlmStreamDelta`（区分 `reasoning_delta` 与 `content_delta`，含跨分片 `<think>...</think>` 自动拆分与客户端断开即刻中止上游） |
| `POST /internal/llm/models` | `200` | `400`、`403`、`422`、`502`、`503`、`504` | 拉取指定提供商的可用模型 ID 列表（`GET /models`，本机回环 404/405 自动回退 `/api/tags`） |
| `POST /internal/llm/embeddings` | `200` | `400`、`403`、`422`、`502`、`503`、`504` | 转发文本向量化请求（单次响应体 `8 MiB` 上限，服从纯离线隐私锁） |
| `POST /internal/llm/test` | `200` | `400`、`403`、`422`、`502`、`503`、`504` | 测试 LLM 提供商连通性并拉取可用模型列表（支持瞬态草稿 `api_key_override`，严禁落盘或记入日志） |
| `GET /v1/models` | `200` | `401`、`503` | 对外本机回环 OpenAI 兼容模型目录（返回 `wield/default` 与 `<provider_id>/<model>` 别名；开启纯离线锁时仅列出本机回环提供商） |
| `POST /v1/chat/completions` | `200`（JSON 或 SSE） | `400`、`401`、`403`、`404`、`422`、`502`、`503`、`504` | 对外本机回环 OpenAI 兼容聊天补全（支持 `stream=false|true`、思考链 `delta.reasoning_content`、`[DONE]` 终止符与热重载路由） |
| `POST /v1/embeddings` | `200` | `400`、`401`、`403`、`404`、`422`、`502`、`503`、`504` | 对外本机回环 OpenAI 兼容向量化端点 |
| `POST /internal/shutdown` | `200` | `409` | 请求网关优雅停机（网关配有 `instance_id` 时须传入一致值，省略或不匹配均返回 `409`） |

> **规划边界声明**：以上共 **19** 个已激活路由。Anthropic `/v1/messages`、`/v1/audio/transcriptions`、局域网/CORS 暴露、分客户端虚拟 Key 预算与 MCP 协议接口（`/mcp`）属于后续里程碑规划（V1 / V2），**当前尚未暴露**；SDK 中的 `GATEWAY_ASSETS_PATH`（`/internal/assets`）目前仅为保留常量，无激活路由。

## 核心接口请求与响应契约

### 1. 健康检查 `GET /healthz`

```json
{
  "status": "ok",
  "version": "0.1.0",
  "channel": "wield-dev",
  "privacy_lock": false,
  "pid": 24816,
  "instance_id": "9f8e7d6c-..."
}
```

### 2. 提交 ASR 转写任务 `POST /internal/asr/jobs`

请求体（`AsrJobCreateRequest`）：

| 字段 | 类型 | 必填 / 默认 | 说明 |
| :--- | :--- | :--- | :--- |
| `media_path` | 字符串 | 必填 | 待转写本地音视频文件路径 |
| `job_id` | 字符串 \| null | `null`（自动生成） | 可选自定义任务 ID；若与已有任务重复返回 HTTP `409` |
| `language` | 字符串 | `"zh"` | 目标语种提示（如 `zh`、`ja`、`en`、`auto`） |
| `engine` | 字符串 | `"sensevoice"` | 11 种合法 `AsrEngineKind` 之一 |
| `model_id` | 字符串 | `"sensevoice-small-int8"` | 模型 `asset_id` |
| `vad_enabled` | 布尔 | `true` | 是否启用 Silero VAD v5 静音切分 |
| `use_forced_aligner` | 布尔 \| null | `null`（遵循 `config.toml`） | 是否启用词级时间戳强制对齐 |
| `aligner_model_id` | 字符串 \| null | `null` | 可选显式指定对齐器模型 ID |
| `prompt` | 字符串 | `""` | 上下文热词提示（最大 4096 字符，由 `qwen3_asr_torch` 消费） |
| `media_key` | 字符串 | `""` | 关联的 `workspace.db` 媒体键 |

成功返回 HTTP `202 Accepted` 及初始任务快照；后续字幕片段与进度通过 `GET /internal/events` 实时流式推送，亦可随时轮询 `GET /internal/asr/jobs/{job_id}` 获取含 `segments` 的完整对象。

### 3. 显存状态与一键清显存

- **`GET /internal/vram/status`** 返回四段结构：`telemetry`（NVML/PDH 采集的专用显存、共享系统内存、GPU 利用率与显卡名称）、`budget`（按 WDDM 安全余量 `max(1024 MiB, 10%)` 与共享内存溢出告警阈值 `512 MiB` 计算的可用预算）、`active_slots`（活跃槽位 ID 列表）与 `slots`（各槽位能力、模型 ID 与状态详情）。
- **`POST /internal/vram/panic-free`** 立即取消所有活跃 ASR 任务并终止全部托管槽位 Job Object，返回：

```json
{
  "evicted_slot_ids": ["slot-001"],
  "terminated_pids": [31204],
  "elapsed_ms": 142.6,
  "orphans_remaining": 0,
  "cancelled_job_ids": ["job-001"],
  "status": { "telemetry": {}, "budget": {}, "active_slots": [], "slots": [] }
}
```

### 4. 纯离线隐私锁与优雅停机

- **`GET /internal/privacy-lock`** 返回 `{"enabled": bool, "reason": str, "allowed_lan_ips": [...]}`。
- **`POST /internal/privacy-lock`** 接收 `{"enabled": bool, "reason": str}`，返回 `{"enabled": bool, "reason": str, "changed": bool}`，状态变化时自动向所有 SSE 订阅者广播 `privacy.lock_changed`。
- **`POST /internal/shutdown`** 接收 JSON `{"instance_id": "...", "reason": "..."}`；当网关实例配置了非空 `instance_id` 时（经由 `wield.gateway` 启动默认始终自动生成 UUID），省略 `instance_id` 或传入值不一致均会拒绝停机并返回 HTTP `409`。

### 5. 内部 LLM 聊天补全、流式 SSE、模型列表与向量化（`/internal/llm/*`）

全部 5 个内部 LLM 端点（`/internal/llm/chat`、`/internal/llm/chat/stream`、`/internal/llm/models`、`/internal/llm/embeddings`、`/internal/llm/test`）均统一经由 `OfflineGuardedTransport` 发起上游请求，强制启用 `trust_env=False`（仅对非回环外网地址按 `config.toml` `[network]` 解析代理）、单次非流式响应体 `8 MiB` 上限与流式 SSE 有界行/事件缓冲，并禁止自动跟随 3xx 重定向防止凭据跨域泄露。所有 Pydantic 请求模型启用 `extra="forbid"`。

#### `POST /internal/llm/chat` 与 `POST /internal/llm/chat/stream` 请求体（`LlmChatHttpRequest`）

| 字段 | 类型 | 必填 / 默认 | 说明 |
| :--- | :--- | :--- | :--- |
| `provider_id` | 字符串 | `""` | 可选提供商标识（用于诊断元数据） |
| `kind` | 字符串 | `"openai_compat"` | 默认 `"openai_compat"`（向后兼容旧配置 `"ollama"` \| `"lm_studio"`） |
| `base_url` | 字符串 | 必填 | 上游根地址（仅限 `http://` / `https://`，拒绝反斜杠、内嵌账号密码、查询参数与锚点） |
| `model` | 字符串 | 必填 | 目标模型名 |
| `messages` | 对象数组 | 必填（至少 1 条） | `{ "role": "system" \| "user" \| "assistant", "content": "..." }` |
| `secret_id` | 字符串 | `""` | `vault.enc` 中的密钥 ID（规范格式 `llm:<provider_id>`）；**严禁在 `/internal/llm/chat*` 传入明文 API Key** |
| `temperature` | 浮点数 | `0.2` | 采样温度，范围 `0.0..2.0` |
| `max_tokens` | 整数 \| null | `null` | 可选最大输出 Token 数（`>= 1`） |
| `timeout_sec` | 浮点数 | `60.0` | 请求超时秒数，范围 `1.0..600.0` |
| `response_format_json` | 布尔 | `false` | 为 `true` 时向上游请求体附带 `response_format: {"type": "json_object"}` |

- **`POST /internal/llm/chat`** 成功返回 HTTP `200`，包含 `content`、`reasoning_content`（自动解析上游 `reasoning_content`/`reasoning`/`thinking` 及 `<think>...</think>` 标签）、`model`、`provider_id`、`finish_reason`、`prompt_tokens`、`completion_tokens`、`total_tokens` 与 `latency_ms`（若本地 `vault.enc` 损坏或主密钥不可用返回 HTTP `503`）。
- **`POST /internal/llm/chat/stream`** 返回 `text/event-stream`，每个 `data:` 事件为 JSON 序列化的 `LlmStreamDelta`（含 `content_delta`、`reasoning_delta`、`finish_reason`、`done`、Token 用量与错误字段），并在纯离线隐私锁激活且目标非回环时于读取 `vault.enc` 与建连前直接返回 HTTP `403`（外发 0 字节）；客户端断开或取消时立即关闭上游流连接。
- **`POST /internal/llm/models`** 与 **`POST /internal/llm/embeddings`** 分别用于拉取提供商可用模型目录（`LlmModelsRequest` -> `LlmModelsResponse`）与批量向量化（`LlmEmbeddingRequest` -> `LlmEmbeddingResponse`）。

#### `POST /internal/llm/test` 请求体（`LlmTestHttpRequest`）

| 字段 | 类型 | 必填 / 默认 | 说明 |
| :--- | :--- | :--- | :--- |
| `provider_id` | 字符串 | `""` | 可选提供商标识 |
| `kind` | 字符串 | `"openai_compat"` | 默认 `"openai_compat"`（向后兼容旧配置 `"ollama"` \| `"lm_studio"`） |
| `base_url` | 字符串 | 必填 | 上游根地址（同上严格校验） |
| `model` | 字符串 | `""` | 可选指定测试模型名 |
| `secret_id` | 字符串 | `""` | 已保存于 `vault.enc` 的密钥 ID |
| `api_key_override` | 字符串 | `""` | 仅限设置页未保存草稿的瞬态密钥覆盖（内存中单次使用，绝不落盘、不回显、不记入日志） |
| `timeout_sec` | 浮点数 | `15.0` | 探测超时秒数，范围 `1.0..120.0` |

成功返回 HTTP `200`，包含 `ok`、`message`、`available_models`（模型 ID 列表）、`latency_ms`、`status_code` 与 `is_local_loopback`。探测优先请求 `GET /models`；当目标为本机回环地址且 `/models` 返回 `404`/`405` 时自动静默回退探测 `/api/tags`。当纯离线隐私锁开启时，访问外部地址将被传输层拦截并返回下方 HTTP `403` 信封；访问本机回环地址（如 `http://127.0.0.1:11434/v1` 等）则自动直连放行。

### 6. 对外本机 OpenAI 兼容接口（`GET /v1/models`、`POST /v1/chat/completions`、`POST /v1/embeddings`）

L1 网关仅在 **本机回环 `127.0.0.1`** 上对外暴露标准 OpenAI 兼容接口（不监听 `0.0.0.0`，不开放 CORS），每次请求热读取 `config.toml` 中的 `[gateway]` 与 `[[llm.providers]]`，修改配置无需重启网关即刻生效：

- **默认关闭失败安全门禁顺序（Fail-Closed）**：
  1. **总开关门禁**：当 `[gateway].expose_openai_api = false` 时返回 HTTP `503` 标准 OpenAI 错误 JSON；
  2. **Bearer API Key 鉴权**：当 `[gateway].require_api_key = true`（默认开启）时，校验请求头 `Authorization: Bearer <token>` 并通过常量时间 `hmac.compare_digest` 比对加密存放于 `vault.enc` 中的 `gateway:api_key`（前缀 `wld-gw-` + 32 字节随机熵，在 **设置 → 大模型（LLM）服务** 生成或轮换）。缺少请求头、尚未生成密钥或密钥错误一律返回 HTTP `401`（`vault.enc` 读取故障返回 HTTP `503`，永不泄露密钥内容）；
  3. **纯离线隐私锁 0 字节拦截**：开启纯离线隐私锁时，`GET /v1/models` 仅暴露本机回环提供商；`/v1/chat/completions` 与 `/v1/embeddings` 指向非回环提供商时，在读取上游密钥与发起 DNS/Socket 前即返回 HTTP `403`（`{"error": {"type": "permission_error", "code": "offline_privacy_lock_active", "message": "..."}}`，0 字节外发），指向本机回环服务则正常放行。
- **模型路由与别名规则**：
  - `wield/default`：路由至 `[gateway].default_provider_id`（留空则取首个已启用且允许暴露的提供商）及其默认模型（或 `[gateway].default_model`）；
  - `<provider_id>/<model>`：显式路由到指定提供商与模型；
  - 裸 `<model>`：在允许暴露的已启用提供商中唯一匹配时自动路由；若多个提供商同时声明同名模型则返回 HTTP `400`（`ambiguous_model`）要求使用 `<provider_id>/<model>` 消歧；
  - 当 `[gateway].exposed_provider_ids` 非空时，仅允许路由白名单内的提供商。
- **流式与非流式响应**：`POST /v1/chat/completions` 同时支持 `stream=false` 与 `stream=true`（SSE `chat.completion.chunk`，保留 `choices[0].delta.reasoning_content` 与 `delta.content`，以 `data: [DONE]` 结束）。

### 7. 离线隐私锁统一错误信封（HTTP `403`）

任何经由网关发起、触碰非回环网络目标的请求在隐私锁激活时均由全局异常处理器拦截，返回 HTTP `403 Forbidden`：

```json
{
  "error": "offline_privacy_lock_active",
  "detail": "Offline privacy lock blocked outbound request to ...",
  "host": "huggingface.co"
}
```

## SSE 事件流协议（`GET /internal/events`）

### 查询参数与重连机制

| 参数 / 请求头 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `last_event_id`（查询参数）或 `Last-Event-ID`（请求头） | 无 | 从指定序号之后补发未消费事件；网关内存保留最近 **1024** 条事件的历史回放环形缓冲区（单订阅队列默认容量 **4096**） |
| `heartbeat_seconds` | `15.0` | 心跳保活周期（范围 `(0, 120]`），空闲期间输出 SSE 注释行 `: keepalive` |
| `max_events` | 无（持续流） | 可选限制单次连接最多推送条数，便于自动化测试确定性退出 |

### 线缆格式

```text
id: 42
event: asr.segment.ready
data: {"event_type":"asr.segment.ready","timestamp_utc":"2026-12-08T12:00:05Z","sequence":42,"channel":"wield-dev","payload":{"timestamp_utc":"2026-12-08T12:00:05Z","job_id":"job-1","segment":{"index":0,"start_ms":4200,"end_ms":9400,"text":"..."},"progress_ratio":0.25,"processed_ms":9400,"total_ms":37600,"event_type":"asr.segment.ready"}}

: keepalive
```

### 全部 12 种规范事件类型（`GatewayEventKind`）

| `event` 名称 | 分类 | 触发时机与典型负载 |
| :--- | :--- | :--- |
| `asr.job.started` | ASR 作业 | 语音识别任务开始执行（含 `job_id`、`engine`、`model_id`） |
| `asr.job.progress` | ASR 作业 | 音频提取、VAD 切分或识别进度百分比更新 |
| `asr.segment.ready` | ASR 作业 | 单条字幕片段推理完成，实时流式推送给字幕工坊入库与上屏 |
| `asr.job.completed` | ASR 作业 | 全部片段转写完毕并收尾 |
| `asr.job.failed` | ASR 作业 | 识别异常失败或被用户取消 |
| `asset.download.progress` | 资产下载 | 模型或组件下载字节进度与速率更新 |
| `asset.download.completed` | 资产下载 | 资产下载并通过 SHA-256 校验落盘完成 |
| `asset.download.failed` | 资产下载 | 资产下载失败、校验不匹配或被取消 |
| `vram.updated` | 显存遥测 | 专用/共享显存使用量、GPU 利用率与活跃槽位快照更新 |
| `vram.telemetry` | 显存遥测 | 扩展显存遥测事件类型常量 |
| `slot.state_changed` | 槽位调度 | 独立推理子进程槽位在 `loading` / `ready` / `busy` / `idle` / `evicting` / `unloaded` / `error` 间迁移 |
| `privacy.lock_changed` | 隐私安全 | 全局纯离线隐私锁开关状态变更 |
