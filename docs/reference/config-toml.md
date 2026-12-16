# config.toml 配置参考

Wield 的桌面端与 L1 网关共享同一份声明式配置文件 `config/config.toml`（默认位于 `<channel_root>/config/config.toml`），底层采用 **Pydantic v2** 强类型校验与 **tomlkit** 注释保留式原子写入（`packages/wield-app/src/wield/core/config.py`）。

## 完整示例配置

```toml
# 顶层通用配置
theme = "system"               # "system" | "light" | "dark"
follow_system_accent = false   # 是否跟随 Windows 系统强调色
privacy_lock = false           # true = 激活 0 字节外发纯离线隐私锁
models_dir = ""                # 非系统盘模型存储根目录（留空使用渠道默认 models/）
custom_hf_endpoint = ""        # 自定义 Hugging Face 根地址（留空直连官方源或回退 HF_ENDPOINT）

[network]
proxy_mode = "system"          # "system" | "direct" | "custom"
proxy_url = ""                 # custom 模式下生效，如 "socks5h://127.0.0.1:1080"（禁止内嵌账号密码）
no_proxy = ""                  # 英文逗号分隔绕过列表；127.0.0.1/localhost/::1 始终强制绕过

[asr]
default_engine = "sensevoice"
default_model_id = "sensevoice-small-int8"
language = "zh"
vad_enabled = true
use_forced_aligner = true
num_threads = 4

[subtitle_studio]
library_roots = []
last_opened_root = ""
library_view_mode = "tree"                 # "tree"（原始目录层级） | "flat"（扁平列表）
subtitle_display_mode = "bilingual_tgt_top" # "original" | "translation_only" | "bilingual_src_top" | "bilingual_tgt_top"
default_speed = 1.0
auto_follow_subtitle = true
left_sidebar_visible = true
right_sidebar_visible = true
bottom_bar_visible = true

[llm]
default_translation_provider_id = ""       # 默认字幕翻译提供商 provider_id
batch_size = 20                            # 单批送入 LLM 的字幕句数（1..200）
context_window = 3                         # 前后上下文参考句数（0..20）
translation_mode = "polish_and_translate"  # "polish_only" | "polish_and_translate" | "translate_only"
enable_reflection = false                  # 是否启用二次反思校对
prompt_style = "anime_radio"               # "anime_radio"（动画/声优电台） | "general"（通用）

# 标准 OpenAI 兼容服务配置（支持云端与本机回环，可重复多条；严禁写入明文 API Key）
# [[llm.providers]]
# provider_id = "local-openai"
# display_name = "本机兼容服务"
# kind = "openai_compat"                   # 默认 "openai_compat"（向后兼容旧配置 "ollama" | "lm_studio"）
# base_url = "http://127.0.0.1:11434/v1"
# model = "qwen2.5:14b"
# secret_id = ""                           # 对应加密 vault.enc 中的密钥 ID（本机无鉴权服务可留空）
# enabled = true
# timeout_sec = 60.0
# temperature = 0.2

[tool_paths]
# 手动指向本机已有可执行文件，留空则由模型中心管理
# ffmpeg = "<path-to-ffmpeg>"
# mpv = "<path-to-mpv>"

[custom_download_urls]
# 按 asset_id 单独覆盖某个资产的下载地址
# silero-vad-v5 = "https://mirror.example.com/silero_vad_v5.onnx"

# 通过在线 Hugging Face 搜索拉取的自定义 ASR 模型条目（可重复多条）
# [[custom_asr_models]]
# asset_id = "custom-hf-whisper-large"
# display_name = "Custom Whisper"
# hf_repo_id = "org/repo-name"
# engine = "whisper_torch"
# license_spdx = "MIT"
# relative_target = "models/asr/custom-hf-whisper-large"
# size_bytes = 0
```

## 字段逐项说明

### 顶层字段

| 键名 | 类型 | 默认值 | 校验规则与说明 |
| :--- | :--- | :--- | :--- |
| `theme` | 字符串 | `"system"` | 可选 `"system"`、`"light"`、`"dark"` |
| `follow_system_accent` | 布尔 | `false` | 严格布尔值；为 `true` 时读取系统主题强调色 |
| `privacy_lock` | 布尔 | `false` | 严格布尔值；为 `true` 时在传输层物理阻断一切非回环出站流量 |
| `models_dir` | 字符串 | `""` | 自定义模型权重目录（留空则遵循 `WIELD_MODELS_DIR` 或渠道默认 `models/`） |
| `custom_hf_endpoint` | 字符串 | `""` | 自定义 Hugging Face 根地址（须合法 URL，优先级高于 `HF_ENDPOINT` 环境变量） |

### `[network]` 出站代理配置

| 键名 | 类型 | 默认值 | 校验规则与说明 |
| :--- | :--- | :--- | :--- |
| `proxy_mode` | 字符串 | `"system"` | 可选 `"system"`（跟随系统）、`"direct"`（直连）、`"custom"`（手动代理） |
| `proxy_url` | 字符串 | `""` | 仅在 `custom` 模式生效；协议仅限 `http://`、`https://`、`socks5://`、`socks5h://`，**严格拒绝内嵌 `user:pass@` 凭据** |
| `no_proxy` | 字符串 | `""` | 英文逗号分隔域名后缀、主机名或 CIDR；回环地址 `127.0.0.1`、`localhost`、`::1` 始终强制绕过且不可覆盖 |

### `[asr]` 离线语音识别配置

| 键名 | 类型 | 默认值 | 校验规则与说明 |
| :--- | :--- | :--- | :--- |
| `default_engine` | 字符串 | `"sensevoice"` | 允许的 11 种枚举值：`sensevoice`、`paraformer`、`firered_asr2_ctc`、`firered_asr2_aed`、`funasr_nano`、`qwen3_asr`、`qwen3_asr_torch`、`whisper`、`whisper_torch`、`transducer`、`cohere_transcribe` |
| `default_model_id` | 字符串 | `"sensevoice-small-int8"` | 默认 ASR 模型 `asset_id` |
| `language` | 字符串 | `"zh"` | 默认识别语言提示（如 `zh`、`ja`、`en`、`auto`） |
| `vad_enabled` | 布尔 | `true` | 是否默认启用 Silero VAD v5 静音切分 |
| `use_forced_aligner` | 布尔 | `true` | 使用支持对齐的引擎（如 `qwen3_asr_torch`）且对齐模型已就绪时自动启用词级时间戳对齐 |
| `num_threads` | 整数 | `4` | CPU ONNX 推理线程数，严格整数范围 `1..64` |

### `[subtitle_studio]` 字幕工坊偏好

| 键名 | 类型 | 默认值 | 校验规则与说明 |
| :--- | :--- | :--- | :--- |
| `library_roots` | 字符串数组 | `[]` | 已添加的本地视频根目录列表 |
| `last_opened_root` | 字符串 | `""` | 上次选中的视频目录筛选路径 |
| `library_view_mode` | 字符串 | `"tree"` | 左侧视频目录栏布局模式，可选 `"tree"`（原始子目录层级）或 `"flat"`（扁平文件列表） |
| `subtitle_display_mode` | 字符串 | `"bilingual_tgt_top"` | 画面叠加与字幕时间轴默认显示模式：`"original"`（原字幕）、`"translation_only"`（仅译文）、`"bilingual_src_top"`（上日下中 / 上原下译）、`"bilingual_tgt_top"`（上中下日 / 上译下原） |
| `default_speed` | 浮点数 | `1.0` | 默认播放倍速，有限浮点数范围 `0.25..4.0`（拒绝布尔值及 `NaN`/`Inf`） |
| `auto_follow_subtitle` | 布尔 | `true` | 播放时右侧时间轴是否自动滚动跟随当前字幕 |
| `left_sidebar_visible` | 布尔 | `true` | 左侧视频目录栏初始展开状态 |
| `right_sidebar_visible` | 布尔 | `true` | 右侧字幕与搜索栏初始展开状态 |
| `bottom_bar_visible` | 布尔 | `true` | 底部辅助面板初始展开状态 |

### `[llm]` 与 `[[llm.providers]]` 大模型服务与双语字幕翻译配置

> **凭据隔离原则**：`config.toml` **永不存储明文 API Key 或 Bangumi Access Token**。所有密钥均由 `SecretVault` 通过 AES-256-GCM 加密写入 `<channel_root>/secrets/vault.enc`（主密钥由 OS 凭据管理器 `keyring` 或便携 DPAPI 托管），`[[llm.providers]]` 仅保存非敏感引用键 `secret_id`。

`[llm]` 顶层字段：

| 键名 | 类型 | 默认值 | 校验规则与说明 |
| :--- | :--- | :--- | :--- |
| `default_translation_provider_id` | 字符串 | `""` | 字幕工坊默认使用的 `provider_id`（留空时自动回退至首个已启用提供商） |
| `batch_size` | 整数 | `20` | 每次送入 LLM 批处理的字幕条数，严格整数范围 `1..200` |
| `context_window` | 整数 | `3` | 批处理前后附带的只读上下文句数，严格整数范围 `0..20` |
| `translation_mode` | 字符串 | `"polish_and_translate"` | 可选 `"polish_and_translate"`（润色 + 翻译）、`"polish_only"`（仅润色原文）、`"translate_only"`（直接翻译） |
| `enable_reflection` | 布尔 | `false` | 严格布尔值；为 `true` 时在直译后执行二次自然度反思校对 |
| `prompt_style` | 字符串 | `"anime_radio"` | 提示词风格预设，可选 `"anime_radio"`（日语动画 / 声优电台口语）或 `"general"`（通用影视与播客） |

`[[llm.providers]]` 每个提供商条目包含以下字段（`provider_id` 不可重复）：

| 键名 | 类型 | 必填 / 默认 | 校验规则与说明 |
| :--- | :--- | :--- | :--- |
| `provider_id` | 字符串 | 必填（唯一非空） | 内部唯一标识（不含空白与控制字符） |
| `display_name` | 字符串 | 必填（非空） | 设置中心与下拉框展示名称 |
| `kind` | 字符串 | `"openai_compat"` | 统一默认 `"openai_compat"`（向后兼容旧配置 `"ollama"`、`"lm_studio"`） |
| `base_url` | 字符串 | 必填 | 标准 OpenAI 兼容根地址（云端或本机 `127.0.0.1` 均可；仅限 `http://` / `https://`，拒绝内嵌账号密码、查询参数与锚点） |
| `model` | 字符串 | `""` | 默认调用的模型 ID（可在设置页点击「测试连接并拉取模型」自动填充） |
| `secret_id` | 字符串 | `""` | `vault.enc` 密钥索引 ID（规范格式 `llm:<provider_id>`；本机免鉴权服务可留空） |
| `enabled` | 布尔 | `true` | 严格布尔值；是否允许作为可用翻译提供商 |
| `timeout_sec` | 浮点数 | `60.0` | 单次请求超时秒数，有限浮点数范围 `1.0..600.0` |
| `temperature` | 浮点数 | `0.2` | 采样温度，有限浮点数范围 `0.0..2.0` |

### `[tool_paths]` 与 `[custom_download_urls]`

| 段名 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `[tool_paths]` | `dict[str, str]` | `{}` | 键为工具名（如 `ffmpeg`、`mpv`），值为本机可执行文件路径 |
| `[custom_download_urls]` | `dict[str, str]` | `{}` | 键为资产 `asset_id`，值为覆盖官方源的自定义下载 URL |

### `[[custom_asr_models]]` 自定义 Hugging Face 模型表

每个数组元素包含以下字段：

| 键名 | 类型 | 必填 / 默认 | 说明 |
| :--- | :--- | :--- | :--- |
| `asset_id` | 字符串 | 必填（非空） | 本地唯一资产标识 |
| `display_name` | 字符串 | 必填（非空） | 界面展示名称 |
| `hf_repo_id` | 字符串 | 必填（非空） | Hugging Face 仓库标识（如 `org/model-name`） |
| `engine` | 字符串 | 必填（非空） | 绑定的 ASR 推理引擎标识 |
| `license_spdx` | 字符串 | `""` | 许可证 SPDX 标识 |
| `relative_target` | 字符串 | `""` | 相对于渠道根目录的目标存储路径 |
| `size_bytes` | 整数 | `0`（`>= 0`） | 估算或已落盘体积（字节） |

## 持久化、热重载与容错机制

- **注释保留式原子写入**：通过界面保存设置时，`save_config()` 使用 `tomlkit` 增量更新对应键值并先写入同目录临时文件再调用 `os.replace()` 原子替换，不会丢弃你手写的注释，也不会产生半写损坏文件。
- **未知字段前向兼容**：所有配置模型启用 `extra="ignore"`，低版本读取高版本新增字段时不会崩溃。
- **损坏自动备份恢复**：若手工编辑引入 TOML 语法错误或非法字段类型，加载器会自动将损坏文件备份为同目录下的 `config.toml.bak.<UTC时间戳>`，并安全回退至默认配置启动，防止软件无法打开。
- **桌面端热重载**：桌面端通过 `watchfiles` 监听 `config.toml`（`120 ms` 防抖），外部编辑器修改保存后界面会自动同步主题、代理与隐私锁状态。
- **L1 网关按任务实时生效项**：无需重启 L1 网关，每次新建 ASR 任务时网关都会从 `config.toml` 懒读取最新值：`models_dir`、`tool_paths.ffmpeg`、`asr.num_threads`、`asr.use_forced_aligner`、`privacy_lock` 以及 `custom_asr_models`。
