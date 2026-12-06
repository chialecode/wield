# Hugging Face 2026 普通话 SOTA 离线 ASR 与可控出站代理六维选型调研快照（2026-12-07）

> **时点快照声明**：本文档记录 **2026-12-07（UTC+8）** 面向 旧记录 44、旧记录 45、旧记录 46 的六维开源选型与实测查证，涵盖：① MIT 宽松协议 `socksio` 与受纯离线隐私锁严格支配的可控出站代理方案；② 迁移至官方 Hugging Face 仓库的 2026 普通话 SOTA `sherpa-onnx` 离线 ASR 模型与多文件断点续传架构。长期有效的架构与治理决定以[有效决定](../decisions.md#dec-025)为唯一正本。

<a id="overview"></a>
## 1. 调研背景与核心选型定案

随着普通话离线 ASR 生态在 2026 年演进（FireRedASR2、Fun-ASR-Nano、Qwen3-ASR 0.6B 等新一代模型相继落地 `sherpa-onnx`），且桌面端用户在不同网络环境下需要可控代理访问 Hugging Face / PyPI / GitHub 官方源，本次查证聚焦两项需求：

1. **可控出站代理（严格服从纯离线隐私锁与回环隔离）**：引入纯 Python、零传递依赖、MIT 许可的 **`socksio` `1.0.0`**，让 `httpx` 原生支持 `http://`、`https://`、`socks5://` 与 `socks5h://` 代理协议，同时在 `OfflineGuardedTransport` 内强制 `trust_env=False`、先检 `privacy_lock`（开启即 0 字节硬阻断外网）、回环地址（`127.0.0.1` / `::1` / `localhost`）恒直连永不绕代理，且禁止在配置 URL 中内嵌凭据。
2. **默认模型源切换至官方 Hugging Face 仓库并扩展 2026 普通话 SOTA 引擎**：将全部精选 VAD 与 ASR 模型从 GitHub Release 单体 `.tar.bz2` 切换为官方 Hugging Face 仓库（`https://huggingface.co/...`），按文件逐个执行 `.wield.part` HTTP `Range` 断点续传与 64 位 SHA-256 强制校验，自动过滤 `test_wavs/` 与冗余 FP32 权重，并在 `sherpa-onnx 2.0.3` 隔离环境中补齐 9 大离线识别引擎（含按需搜索安装的 HF 仓库模型）。

<a id="proxy-eval"></a>
## 2. 出站代理协议库六维选型（`socksio`）

| 候选方案 | 1. 来源与核验版本（2026-12-07） | 2. 维护与稳定性 | 3. 许可证与供应链审计 | 4. Windows/Linux 与隐私锁适配 | 5. 体积与依赖增量 | 6. 综合裁决 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **`socksio`（选定）** | PyPI `socksio` **`1.0.0`**（[sethmlarson/socksio](https://github.com/sethmlarson/socksio)），`httpx[socks]` 官方指定后端 | 稳定成熟（Sans-I/O 协议机，RFC 1928 稳定无破坏性变更） | **MIT License**（`License :: OSI Approved :: MIT License`），纯 Python、**0 个传递依赖**，完全通过绿灯审计 | 与 `httpx.HTTPTransport(proxy=..., trust_env=False)` 原生协作，支持 `socks5://` 与 `socks5h://`（远端 DNS 解析），绝不绕过 `OfflineGuardedTransport` 隐私锁检查 | Wheel 仅 ~15 KB，零原生二进制、零 C 扩展 | **✅ 选定**：最小侵入补齐 SOCKS5/SOCKS5h 代理支持，跨 Windows/Linux 零平台差异 |
| **`PySocks`（拒绝）** | PyPI `PySocks` `1.7.1` | 多年停滞，依赖全局 monkey-patch `socket` | BSD-3-Clause，但面向 `requests`/`urllib3` 同步 socket 层 | 不被 `httpx`/`httpcore` 原生采用，且全局替换 `socket` 存在污染回环通道与违背零外网控制面的高风险 | 需绕行 `httpx` 主链路，增加维护复杂度 | **❌ 拒绝**：与 `httpx` 架构不兼容且存在全局 socket 污染风险 |
| **仅 HTTP 代理（拒绝）** | `httpx` 内置 `http://`/`https://` 代理 | 稳定 | BSD-3-Clause | 无法满足本机常见 SOCKS5 代理端口（如 `socks5h://127.0.0.1:1080`）场景 | 0 KB | **❌ 拒绝**：无法覆盖 SOCKS5/SOCKS5h 用户诉求 |

### 2.1 代理安全边界与优先级铁律

1. **离线隐私锁绝对优先**：`OfflineGuardedTransport.handle_request` 必须在读取代理配置或发起任何网络/DNS 调用之前先检查 `privacy_lock_getter()`；`privacy_lock=True` 时任何非回环目标立刻抛出 `OfflinePrivacyBlockedError`（0 字节外发）。
2. **回环永不走代理**：`127.0.0.1`、`::1`、`localhost` 以及用户配置的 `no_proxy` 规则强制直连 `httpx.HTTPTransport(trust_env=False)`；子进程（如 `uv` 隔离环境安装）在非隐私锁模式下通过 `build_subprocess_proxy_env` 注入 `NO_PROXY=127.0.0.1,localhost,::1,...`，在 `direct` 模式下主动清除全部大小写 `*_PROXY` 环境变量。
3. **凭据隔离与脱敏**：`[network].proxy_url` 仅放行 `http`/`https`/`socks5`/`socks5h` 且必须包含主机名、严禁内嵌 `user:pass@`；从系统/环境变量探测到的代理字符串在界面展示前统一经 `redact_proxy_url` 脱敏。

<a id="hf-asr-eval"></a>
## 3. 2026 Hugging Face `sherpa-onnx` 普通话离线 ASR 矩阵六维核验

面向普通话直播录播、方言/口音、中英混说及多语种离线字幕场景，基于 **`sherpa-onnx` `2.0.3`**（Apache-2.0，独立隔离 `envs/asr-cpu`，严禁进入主工作区 `uv.lock`）对官方 Hugging Face 仓库执行逐文件树与许可核验：

| 资产 `asset_id` | 官方 Hugging Face 仓库 | 引擎 `engine` | 核验许可 | 核验总字节（仅运行时文件） | 定位与核心特点 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **`silero-vad-v5`**（默认推荐） | `csukuangfj/vad`（`silero_vad_v5.onnx`） | `silero-vad` | **MIT** | `2,313,101 B` | 必选 CPU 静音切分与防幻觉门控 |
| **`sensevoice-small-int8`**（默认推荐） | `csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2025-09-09` | `sensevoice` | **Apache-2.0** | `237,431,441 B` | 轻量超快（CPU ~20× 实时），中/英/日/韩/粤原生 ITN 与标点 |
| **`firered-asr2-ctc-int8`**（默认推荐） | `csukuangfj2/sherpa-onnx-fire-red-asr2-ctc-zh_en-int8-2026-02-25` | `firered_asr2_ctc` | **Apache-2.0** | `775,940,592 B` | 2026 普通话 + 中英混说与 20+ 方言口音 SOTA（单模型 CTC 非自回归高吞吐） |
| **`firered-asr2-aed-int8`** | `csukuangfj2/sherpa-onnx-fire-red-asr2-zh_en-int8-2026-02-26` | `firered_asr2_aed` | **Apache-2.0** | `1,234,657,933 B` | FireRedASR2 完整 Encoder+Decoder 精度版，适合高难普通话长语料 |
| **`funasr-nano-int8`** | `csukuangfj/sherpa-onnx-funasr-nano-int8-2025-12-30` | `funasr_nano` | **Apache-2.0** | `1,009,605,061 B` | LLM-ASR 架构（含 `Qwen3-0.6B` 分词目录），强于远场噪声、方言与口语 ITN |
| **`qwen3-asr-0.6b-int8`** | `csukuangfj2/sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25` | `qwen3_asr` | **Apache-2.0** | `987,015,347 B` | Qwen3-ASR 0.6B INT8（`feature_dim=128` + `tokenizer/`），强于高速语流与多语混说 |
| **`paraformer-zh-int8`** | `csukuangfj/sherpa-onnx-paraformer-zh-int8-2025-10-07` | `paraformer` | **Apache-2.0** | `238,505,685 B` | 经典轻量普通话非自回归模型，长播稳健 |
| **`whisper-large-v3-turbo-int8`** | `csukuangfj/sherpa-onnx-whisper-turbo`（仅 3 个 INT8 文件） | `whisper` | **MIT** | `1,036,613,791 B` | MIT 多语种 ONNX 方案（剔除 2.6 GB FP32 `.weights`，零 `av`/零 `faster-whisper`） |

### 3.1 许可排雷与动态搜索扩展边界

1. **排除非商用权重进入默认精选**：查证 `csukuangfj2/sherpa-onnx-moonshine-base-zh-quantized-2026-02-27` 上游 `LICENSE` 明确规定非英语模型采用 **Moonshine Community License（Non-Commercial）**，因此严禁收入默认精选清单；所有默认精选 ASR/VAD 模型均锁定 **MIT** 或 **Apache-2.0**。
2. **动态 HF 搜索与额外引擎支持**：通过纯 Python `HuggingFaceHubClient`（直连官方 `https://huggingface.co/api/models` 与 `tree/main?recursive=1`，并支持用户配置 `HF_ENDPOINT` 与代理），用户可按需搜索并安装任意兼容 `sherpa-onnx` 的仓库；客户端根据仓库文件树自动识别 9 种引擎布局（含 `transducer` 与 `cohere_transcribe`），自动剔除 `test_wavs/`、文档脚本以及已有 `.int8.onnx` 对应的冗余 FP32 文件。
3. **无代理直连与无预设国内镜像（DEC-019）**：所有默认 URL 严格指向 `https://huggingface.co/...`，不内置任何国内第三方镜像预设；用户可在设置中自行配置 `custom_hf_endpoint` 或单资产 `custom_download_urls`（同时兼容自定义 `.tar.bz2`/`.zip`/`.7z` 归档与自定义 HF 仓库 URL）。

<a id="api-verification"></a>
## 4. `sherpa-onnx 2.0.3` 离线识别 API 核验摘要

在隔离 `sherpa-onnx==2.0.3` 环境中逐一核验 `OfflineRecognizer` 工厂方法签名并固化至 `packages/wield-gateway/src/wield/gateway/workers/asr_worker.py`：

1. `from_fire_red_asr_ctc(model, tokens, num_threads, decoding_method="greedy_search", debug=False, provider="cpu")`
2. `from_fire_red_asr(encoder, decoder, tokens, num_threads, decoding_method="greedy_search", debug=False, provider="cpu")`
3. `from_funasr_nano(encoder_adaptor, llm, embedding, tokenizer, num_threads, sample_rate=16000, feature_dim=80, decoding_method="greedy_search", debug=False, provider="cpu", language=..., itn=True)`（`tokenizer` 指向 `Qwen3-0.6B/` 或 `tokenizer/` 子目录）
4. `from_qwen3_asr(conv_frontend, encoder, decoder, tokenizer, num_threads, sample_rate=16000, feature_dim=128, decoding_method="greedy_search", debug=False, provider="cpu")`（`feature_dim=128`，`tokenizer` 指向 `tokenizer/` 子目录）
5. `from_transducer(encoder, decoder, joiner, tokens, num_threads, sample_rate=16000, feature_dim=80, decoding_method="greedy_search", debug=False, provider="cpu")`
6. `from_cohere_transcribe(encoder, decoder, tokens, num_threads, language=..., use_punct=True, use_itn=True, decoding_method="greedy_search", debug=False, provider="cpu")`
7. `from_whisper(encoder, decoder, tokens, language=..., task="transcribe", num_threads=..., debug=False, provider="cpu", enable_token_timestamps=True, enable_segment_timestamps=True)`（启用原生词/段级时间戳并做签名兼容降级）
