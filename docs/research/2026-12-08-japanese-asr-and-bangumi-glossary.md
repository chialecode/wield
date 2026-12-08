# 日文声优电台 ASR（`litagin/anime-whisper`）、Bangumi API v0 专有名词提取与双语字幕翻译六维调研快照（2026-12-08）

> **时点快照声明**：本文档记录 **2026-12-08（UTC+8）** 面向 Issues #53～#56 的开源六维选型、官方接口实证与逐文件 SHA-256 核验结果，涵盖：① 复用既有 `envs/asr-torch-cuda` 的 MIT 动漫/声优日语语音识别模型 `litagin/anime-whisper` 逐文件清单与反幻觉约束；② 官方 Bangumi API v0（`https://api.bgm.tv/v0`）条目、角色、声优与 `infobox` 结构实证；③ 信封密钥 `vault.enc`（`keyring` + `cryptography`）与云端 OpenAI 兼容 / 本机 Ollama·LM Studio 混合路由边界。长期有效的决策以[有效决定](../decisions.md#dec-027)为唯一正本。

<a id="overview"></a>
## 1. 调研背景与四项定案

围绕动漫声优电台与杂谈视频的日文离线识别、专有名词提取与 LLM 双语润色翻译闭环，结合已落地的 `envs/asr-torch-cuda`（[DEC-026](../decisions.md#dec-026)）与 `OfflineGuardedTransport`（[DEC-025](../decisions.md#dec-025)），确认四项实施结论：

1. **模型中心按应用维度解耦（Issue #53）**：为 `ManagedAssetSpec` 增加声明式 `used_by_apps` / `scene_tags` 并引入 `AppBundleSpec` 注册表，彻底移除左侧硬编码的单应用安装按钮，支持共享组件多应用标注与动态上下文套件条。
2. **独立「术语库（`glossary_hub`）」与 Bangumi API v0 官方接入（Issue #54）**：以 `dock_only` 管理模块形式提前落地全域共享术语库（`workspace.db`），直连官方 `https://api.bgm.tv/v0`（遵循 [DEC-019](../decisions.md#dec-019)），按作品/角色/声优及爱称/制作人员四层提取并支持多条目合并、本地离线编辑与一键导出 LLM 润色 Prompt。
3. **日文声优电台双引擎互补（Issue #55）**：复用已安装的 `Qwen3-ASR-1.7B`（强抗电台 BGM + 支持热词 `prompt` 注入 + 零 GPL `unicodedata` 日语强制对齐），并在既有 `envs/asr-torch-cuda` 内以通用 `whisper_torch` 适配器接入 MIT 许可的 **`litagin/anime-whisper`**（零新环境、零新 pip 依赖、零 GPL 传染，强于动漫/声优表现力语音与低幻觉）。
4. **LLM 信封密钥与两阶段双语翻译（Issue #56）**：引入绿灯依赖 `keyring` + `cryptography`（AES-256-GCM `vault.enc`）同时支持云端 OpenAI 兼容 API 与本机回环 Ollama / LM Studio，按滑窗批处理结合 Bangumi 术语表完成日文 ASR 纠错与自然中文意译，并写入双语 FTS5 索引与双语 SRT/ASS 导出。

<a id="anime-whisper-audit"></a>
## 2. 日文动漫/声优 ASR 六维选型与 `litagin/anime-whisper` 逐文件核验

| 候选模型 / 引擎 | 1. 官方来源与核验日期 | 2. 场景专长 | 3. 许可证审计（红线 #2） | 4. 运行环境与离线约束 | 5. 体积与显存预算 | 6. 综合裁决 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **`Qwen/Qwen3-ASR-1.7B-hf`（已落地）** | Hugging Face 官方仓库（Apache-2.0） | 强抗电台 BGM/音乐干扰；原生支持日语与 `prompt` 专有名词热词注入 | **Apache-2.0**（绿灯） | 复用既有 `envs/asr-torch-cuda`（`transformers >= 5.13.0` + `use_kernels=False` + `local_files_only=True`） | 磁盘 `~3.81 GiB`，预留 `5120 MiB` VRAM | **✅ 主力引擎之一**：适合 BGM 较重、需热词注入的声优电台 |
| **`litagin/anime-whisper`（新增选定）** | Hugging Face 官方仓库（基于 `kotoba-whisper-v2.0` 于 5,300h 动漫/游戏语音微调，2026-12-08 核验） | 专精日语动漫/声优高表现力语调、笑声、停顿与低幻觉转写 | **MIT**（绿灯，零 GPL/LGPL） | 100% 复用既有 `envs/asr-torch-cuda`（标准 `WhisperForConditionalGeneration` + `AutoProcessor`，直接接收 `ffmpeg` 16 kHz `float32` PCM 零 `librosa`；**严禁传 `initial_prompt`**） | 磁盘 `~2.82 GiB`（10 个运行时文件），FP16/BF16 预留 `3072 MiB` VRAM | **✅ 选定互补引擎**：零新环境成本，与 `Qwen3-ASR-1.7B` 形成最佳日文双引擎 |
| **`kotoba-tech/kotoba-whisper-v2.2`（备选）** | Hugging Face 官方仓库（ReazonSpeech 蒸馏） | 常规日语电视/新闻广播速度极快 | **Apache-2.0**（绿灯） | 同属 `transformers` Whisper 生态，未来可通过通用 `whisper_torch` 或 HF 搜索按需挂载 | 磁盘 `~1.5–3.0 GiB` | **暂不列入默认精选**：用户按需 via HF 搜索可扩展 |

### 2.1 `litagin/anime-whisper` 反幻觉硬约束

- 模型作者明确实测：**传入 `initial_prompt` 会导致 `anime-whisper` 出现严重幻觉与识别退化**。
- 因此在 `asr_worker.py` 的 `_WhisperTorchAdapter` 中，对 `whisper_torch` / `anime-whisper` 强制锁定 `language="japanese"`、`task="transcribe"`、`no_repeat_ngram_size=0`、`repetition_penalty=1.0`，**禁止注入 `prompt_ids` / `initial_prompt`**；术语表热词注入仅向支持上下文提示的引擎（如 `qwen3_asr_torch`）透传，并在字幕工坊与日志中清晰提示。
- 与 `Qwen3-ASR-1.7B` 一致，加载时强制设置 `HF_HUB_OFFLINE=1`、`TRANSFORMERS_OFFLINE=1`、`USE_KERNELS=0`、`local_files_only=True` 与 `use_kernels=False`，杜绝 Windows `triton` 报错与隐式联网。

### 2.2 `litagin/anime-whisper` 逐文件精确字节与 64 位 SHA-256（2026-12-08 核验）

仓库：`https://huggingface.co/litagin/anime-whisper`（修订 `22e2008a8182`，`gated: false`，许可：`MIT`，运行时共 10 个文件，合计 `3,027,594,672` 字节 / `~2.82 GiB`）：

| 文件路径 | 精确字节数 | 64 位 SHA-256 |
| :--- | ---: | :--- |
| `model.safetensors` | `3,025,686,376` | `15c672f0bf687b1c67aa14325f9c382c6919f1fce976f990513618b464a3c626` |
| `added_tokens.json` | `34,648` | `3c51f66c4c21f9e126970078f11ae77a78c74aee8df606ee9daba86e467108e0` |
| `config.json` | `1,268` | `1b0bf54206d648763dbadbab3fc7ff0577b0f80224f002dbbe8d8c2caa147360` |
| `generation_config.json` | `3,898` | `4e5bccc702f2322fcb497967cff54f890dcb3053c2993884e44313655fa951e0` |
| `merges.txt` | `493,869` | `2df2990a395e35e8dfbc7511e08c12d56018d8d04691e0133e5d63b21e154dc6` |
| `normalizer.json` | `52,666` | `bf1c507dc8724ca9cf9903640dacfb69dae2f00edee4f21ceba106a7392f26dd` |
| `preprocessor_config.json` | `340` | `7ccc62c6f2765af1f3b46c00c9b5894426835a05021c8b9c01eecb6dfb542711` |
| `special_tokens_map.json` | `2,186` | `baea4ea09372eb4fca86b4e4346139fd73cb807d5087e9de0948e971739c3e74` |
| `tokenizer_config.json` | `282,863` | `c86c7398ba7f81f784569ea0ae165e252c4a006acc56906f04e5ee3300cf043e` |
| `vocab.json` | `1,036,558` | `e2aa043ef015641d363d8288e7c241c85e36a5c761fb303598e0710233344387` |

<a id="bangumi-api-audit"></a>
## 3. Bangumi 官方 API v0 实证结构与礼貌调用契约

2026-12-08 对官方端点 `https://api.bgm.tv/v0` 实测核验（全公开只读接口无需登录 Token；可选 Bearer Token 仅在用户自愿配置时使用）：

| 端点 | 方法 | 实测返回结构关键字段 | 术语库提取用途 |
| :--- | :---: | :--- | :--- |
| `/v0/search/subjects` | `POST` | `{data: [{id, name, name_cn, date, type, ...}], total, limit, offset}` | 按关键词搜索动画/广播/游戏条目并选择 `subject_id` |
| `/v0/subjects/{id}` | `GET` | `id`, `name`, `name_cn`, `infobox: [{key, value}]`（`别名` 项为 `[{v, k?}]` 列表） | 提取作品日文原名、中文译名及常见简称/别名 |
| `/v0/subjects/{id}/characters` | `GET` | `[{id, name, relation, actors: [{id, name, ...}]}]` | 获取出场角色列表、主配角关系（`relation`）与关联声优 ID |
| `/v0/characters/{cid}` | `GET` | `id`, `name`, `infobox`（含 `简体中文名` 与 `别名` 内的 `纯假名`/`罗马字`/`英文名`/`昵称`） | 补齐角色官方中文译名、假名读音与爱称 |
| `/v0/persons/{pid}` | `GET` | `id`, `name`, `infobox`（含 `简体中文名`、`别名` 内的 `纯假名`/`罗马字`/`昵称`） | 提取声优中文名、假名读音与**电台高频昵称/爱称**，并关联 `角色↔声优` 备注 |
| `/v0/subjects/{id}/persons` | `GET` | `[{id, name, relation, career}]` | 可选提取原作、监督、动画制作公司等制作人员专有名词 |

- **合规调用边界**：
  - 全部请求严格携带规范 `User-Agent`（如 `chialecode/wield (https://github.com/chialecode/wield)`），内置有界并发信号量与礼貌节流（默认最大并发 `<= 3`、支持取消与角色数量上限控制），避免对上游造成请求风暴；
  - 统一经 `OfflineGuardedTransport` + `[network]` 代理设置发包，开启纯离线隐私锁时严格 0 字节外发；
  - 提取结果持久化落盘于本地 `workspace.db`，拉取一次即可永久纯离线编辑、绑定与导出。

<a id="llm-vault-audit"></a>
## 4. LLM 凭据信封加密与混合路由摘要

- **信封加密（延续 [DEC-014](../decisions.md#dec-014) 与架构基线）**：在 `wield-app` / `wield-gateway` 引入绿灯许可依赖 `keyring`（MIT）+ `cryptography`（Apache-2.0 OR BSD-3-Clause），`keyring` 仅存 32 字节（44 字符 Base64）主密钥以规避 Windows Credential Manager 2,560 字节上限，全部 LLM API Key 与可选 Bangumi Access Token 经 AES-256-GCM 写入通道隔离目录 `<secrets>/vault.enc`（测试与无头环境可注入内存/临时密钥后端，绝不触碰真实系统凭据库）。
- **混合路由与离线锁硬守卫**：同时支持云端 OpenAI 兼容端点（自定义 `base_url`、`model`）与本机回环端点（Ollama `127.0.0.1:11434/v1`、LM Studio `127.0.0.1:1234/v1`）；纯离线隐私锁开启时，传输层在 0 字节发送前拦截一切非回环云端 LLM 请求，同时保持本机回环推理畅通无阻。
