# Qwen3-ASR 1.7B PyTorch CUDA 隔离算力槽六维选型调研快照（2026-12-07）

> **时点快照声明**：本文档记录 **2026-12-07（UTC+8）** 面向 Issue #49 的六维开源选型、许可证供应链排雷与接口实测查证，涵盖：① 拒绝官方封装包 `qwen-asr` 的四项红线证据；② 基于原生 `transformers >= 5.13.0` + 官方 `Qwen/*-hf` 权重 + 隔离 `envs/asr-torch-cuda` 的 45 包全绿灯方案；③ `uv --torch-backend=auto` 索引优先级陷阱与 Windows CUDA 轮子对比；④ 零 `av`/零 `soundfile` 推理与强制对齐接口及显存仲裁预算。长期有效的架构与治理决定以[有效决定](../decisions.md#dec-026)为唯一正本。

<a id="overview"></a>
## 1. 调研背景与核心选型定案

在既有的轻量 CPU ONNX 离线普通话 ASR 矩阵（`envs/asr-cpu` + `sherpa-onnx` 9 引擎，见[DEC-025](../decisions.md#dec-025)）之外，面向配备 NVIDIA 独显、追求更高普通话/方言/中英混说/多语种转写准确率与词级毫秒时间戳的用户，需要一套**按需下载、严格隔离于独立子进程槽位**的 GPU PyTorch 推理方案。

经实测查证与 45 包传递依赖许可证审计，本次拍板四项核心结论：

1. **严禁引入 `qwen-asr` 封装包（命中四项红线 #2 违规）**：改用 Hugging Face **`transformers >= 5.13.0`**（实测 `5.26.0`，Apache-2.0）一等公民原生 `qwen3_asr` 实现，直接加载官方 Transformers 原生仓库 **`Qwen/Qwen3-ASR-1.7B-hf`** 与可选 **`Qwen/Qwen3-ForcedAligner-0.6B-hf`**（均为 Apache-2.0、`gated: false`）。
2. **45 包全绿灯隔离运行环境 `envs/asr-torch-cuda`**：锁定 `torch>=2.6` + `transformers>=5.13.0` + `accelerate>=1.1.0` + `safetensors>=0.8.0` + `sherpa-onnx>=2.0.3`（仅用于复用 CPU `silero_vad_v5.onnx`）+ `numpy>=2.0`，全部 45 个解析包均为宽松许可（**0 GPL、0 AGPL、0 LGPL、0 黑名单包**）；L0/L1 控制面继续保持绝对零 `torch` 与零 CUDA Context。
3. **规避 `uv --extra-index-url` 静默装 CPU `torch` 陷阱**：`uv` 中 `--extra-index-url` 优先级高于 `--index-url`（与 `pip` 相反），隔离环境安装必须统一使用 **`uv pip install --torch-backend auto`**（或显式 `cu126`/`cu128`/`cu130`/`cu132`），严禁为 PyTorch 使用 `--extra-index-url`。
4. **单核显存仲裁与 8 GB 显卡平滑降级**：L1 网关在 `VramArbitrator` 中为 `qwen3_asr_torch` 预留 `5120 MiB`（仅 ASR）或 `7168 MiB`（ASR + ForcedAligner）；当可用净显存位于 `[5200, 7200) MiB`（典型 8 GB 显卡）时自动跳过对齐器并以 `5120 MiB` 稳健运行，全槽受 Per-Slot Windows Job Object 管控，支持 `<1.5s` `Panic Free VRAM` 零孤儿释放。

<a id="stack-eval"></a>
## 2. 六维开源选型与 `qwen-asr` 四项红线拒收审计

| 候选方案 | 1. 来源与核验版本（2026-12-07） | 2. 维护与稳定性 | 3. 许可证与供应链审计（红线 #2） | 4. Windows/CUDA 与离线适配 | 5. 体积与依赖增量 | 6. 综合裁决 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **`transformers >= 5.13.0` + `Qwen/*-hf`（选定）** | PyPI `transformers==5.26.0`（`v5.13.0` 起内置 `qwen3_asr`）、`accelerate==1.16.0`、`safetensors==0.8.0`、`sherpa-onnx==2.0.3`、`numpy==2.5.5` + PyTorch 官方 CUDA 轮子 | Hugging Face 官方一等公民模块（`Qwen3ASRForConditionalGeneration`、`Qwen3ASRForTokenClassification`、`Qwen3ASRProcessor`、`Qwen3ASRFeatureExtractor`），持续维护 | **45 个解析包 100% 绿灯宽松许可**（0 GPL、0 AGPL、0 LGPL、0 禁包）；`torch` 为 `Apache-2.0 / BSD-2/3-Clause / BSL-1.0 / MIT`，`transformers`/`accelerate`/`safetensors`/`tokenizers`/`huggingface-hub`/`sherpa-onnx` 均为 `Apache-2.0`，`regex` 为 `Apache-2.0 AND CNRI-Python`，其余均为 `MIT`/`BSD`/`PSF-2.0`/`MPL-2.0 AND MIT`/`0BSD`/`Zlib`/`CC0-1.0` | `local_files_only=True` 100% 离线加载；直接接收 `ffmpeg -f f32le` 输出的 16 kHz `np.float32` 数组，零音频编解码库依赖；CUDA 轮子自带 CUDA/cuDNN 9 DLL（免手动装 CUDA Toolkit） | `torch` CUDA 轮子 `1.90–2.63 GiB` + 其余 44 个轮子 `70.4 MiB`；展开 venv `~4.5–5.5 GiB`（严格隔离于 `envs/asr-torch-cuda`，不进瘦核心安装包） | **✅ 选定**：完全符合六大硬红线与 MIT/宽松防线 |
| **`qwen-asr` 官方封装包（拒绝）** | PyPI `qwen-asr==0.0.6`（2026-01-30） | 社区早期封装，锁死旧版 `transformers==4.57.6` | **❌ 四项红线违规**：① **GPLv3**：强依赖 `soynlp==0.0.493`；② **黑名单 `av`**：强依赖 `qwen-omni-utils==0.0.9` 并传递拉入含 GPL 编码器的 `av`；③ **未核准 LGPL-2.1**：强依赖 `librosa==1.0.1`（拉入 LGPL-2.1-or-later `soxr==1.2.0` 与捆绑 LGPL-2.1 `libsndfile` 的 `soundfile==0.14.0`）且在顶层直接 `import librosa, soundfile, nagisa`；④ 臃肿 Web 依赖（强拉 `gradio==6.33.0` + `flask==3.1.3`） | 旧版 `transformers==4.57.6` 与现代 5.x 生态冲突，且引入多余 Web 服务端依赖 | 额外引入 30+ 冗余传递包与未授权 LGPL/GPL 二进制 | **❌ 拒绝并拉黑**：已将 `qwen-asr`、`soynlp`、`qwen-omni-utils`、`librosa`、`soundfile`、`soxr` 全部加入 `FORBIDDEN_COMPONENT_PACKAGES` 与 `FORBIDDEN_ASR_ENV_PACKAGES` |

### 2.1 隔离环境 VAD 引擎选型（`sherpa-onnx` vs 裸 `onnxruntime` CPU）

- **选定 `sherpa-onnx>=2.0.3`（Apache-2.0）**：`sherpa-onnx` + `sherpa-onnx-core` 合计约 `18.8 MiB`，自带独立 `sherpa_onnx/lib/onnxruntime.dll`，与 `torch/lib/` 完全无 DLL 冲突（且禁装 `onnxruntime-gpu` / `onnxruntime-directml`）。
- **核心收益**：`asr_worker.py` 可 100% 复用既有的 `SherpaSileroVadDriver`、`silero_vad_v5.onnx` 与 `ffmpeg -f f32le` 零临时文件 PCM 流式管线，无需重复编写原生 ONNX Runtime 状态机。

### 2.2 45 包传递依赖许可证审计摘要

在干净 Python 3.12 环境下对 `torch` + `transformers>=5.13.0` + `accelerate>=1.1.0` + `safetensors>=0.8.0` + `sherpa-onnx>=2.0.3` + `numpy>=2.0` 解析出的全部 45 个发行包逐一核验元数据与原生 DLL 清单：

- **Apache-2.0（9 包）**：`transformers`（`5.26.0`）、`accelerate`（`1.16.0`）、`huggingface-hub`（`2.6.0`）、`safetensors`（`0.8.0`）、`tokenizers`（`0.23.3`）、`sherpa-onnx`（`2.0.3`）、`sherpa-onnx-core`（`2.0.3`）、`kernels`（`0.19.1`）、`hf-xet`（`1.8.0`）。
- **混合宽松许可（3 包）**：`torch`（`Apache-2.0 AND Apache-2.0 WITH LLVM-exception AND BSD-2-Clause AND BSD-3-Clause AND BSL-1.0 AND MIT`，核验 `torch/lib/` 内 37–39 个 CUDA/cuDNN 9/cuBLAS/cuFFT/cuSOLVER/cuSPARSE/NVRTC/libiomp5md/zlibwapi DLL 均无 GPL/LGPL 二进制）、`numpy`（`BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0`）、`regex`（`Apache-2.0 AND CNRI-Python`）。
- **MIT / BSD / ISC / PSF-2.0 / MPL-2.0-or-MIT（33 包）**：`anyio`、`click`、`colorama`、`filelock`、`fsspec`、`h11`、`httpcore2`、`httpx2`、`idna`、`Jinja2`、`markdown-it-py`、`MarkupSafe`、`mdurl`、`mpmath`、`networkx`、`packaging`、`psutil`、`pydantic`、`pydantic_core`、`Pygments`、`PyYAML`、`rich`、`setuptools`、`shellingham`、`sympy`、`tomlkit`、`tqdm`（`MPL-2.0 AND MIT`）、`truststore`、`typer`、`typing-extensions`（`PSF-2.0`）、`typing-inspection`、`annotated-doc`、`annotated-types`。
- **结果**：**0 GPL、0 AGPL、0 LGPL、0 黑名单包**，完整通过[许可证红线](../dev-rules/sources-and-safety.md#license-boundary)审查。

<a id="hf-manifests"></a>
## 3. 官方 Hugging Face 模型仓库逐文件核验清单

全部精选模型均来自官方 `https://huggingface.co/Qwen/...`（延续 [DEC-019](../decisions.md#dec-019) 官方源直连，零预设国内镜像），逐文件核验字节数与 64 位 SHA-256 并固化于 `asset_catalog.py`：

| 资产 `asset_id` | 官方 Hugging Face 仓库 | 核验修订 / 更新日期 | 运行时文件数（总文件数） | 运行时精确字节 | 许可与门控 | `config.json` 架构与原生 `transformers 5.x` 兼容 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **`qwen3-asr-1.7b-hf`**（精选 GPU SOTA） | `Qwen/Qwen3-ASR-1.7B-hf` | `bcd2b5b7f32b`（`2026-07-22`） | **7**（9，跳过 `.gitattributes`、`README.md`） | **`4,087,628,216 B`**（`3.807 GiB`，共享 `lm_head` 较旧版省 615 MiB） | `Apache-2.0`，`gated=false` | `model_type="qwen3_asr"`，`["Qwen3ASRForConditionalGeneration"]`，顶层 `audio_config` + `text_config`，`bfloat16`，`Qwen3ASRFeatureExtractor`（**100% 原生**） |
| **`qwen3-forced-aligner-0.6b-hf`**（可选词级对齐器） | `Qwen/Qwen3-ForcedAligner-0.6B-hf` | `c07281df297b`（`2026-06-26`） | **6**（8，跳过 `.gitattributes`、`README.md`） | **`1,847,225,867 B`**（`1.720 GiB`） | `Apache-2.0`，`gated=false` | `model_type="qwen3_asr"`，`["Qwen3ASRForTokenClassification"]`，`timestamp_token_id=151705`，`timestamp_segment_time=80`，`num_labels=5000`（**100% 原生**） |
| `Qwen/Qwen3-ASR-0.6B-hf`（可由 HF 搜索按需安装） | `Qwen/Qwen3-ASR-0.6B-hf` | `7f1569a48a89`（`2026-07-22`） | **7**（9） | `1,576,363,223 B`（`1.468 GiB`） | `Apache-2.0`，`gated=false` | 同原生架构，适配 6 GB 低显存显卡搭配对齐器 |
| `Qwen/Qwen3-ASR-1.7B` / `ForcedAligner-0.6B`（旧版非 `-hf`，**不采纳**） | `Qwen/Qwen3-ASR-1.7B` 等 | `2026-01-30` | 10 / 8 | `4,703,055,333 B` / `1,840,013,484 B` | `Apache-2.0` | 嵌套 `thinker_config` + `WhisperFeatureExtractor`，依赖已禁用的 `qwen-asr` 自定义加载器，因此引擎自动识别严格限定 `-hf` 原生仓库 |

<a id="uv-torch-backend"></a>
## 4. `uv --torch-backend=auto` 索引陷阱与官方 CUDA 轮子对比

### 4.1 已实证的 `uv` 索引优先级陷阱

在 `uv` 中，`--extra-index-url` 的解析优先级**高于** `--index-url`（与传统 `pip` 行为相反）。若写成 `--index-url https://download.pytorch.org/whl/cu128 --extra-index-url https://pypi.org/simple`（无论是否附加 `--index-strategy unsafe-best-match`），`uv` 会从 PyPI 静默拉取 **CPU-only `torch`** 轮子，导致用户下载后无法使用 CUDA 加速。

**强制规范**：
- `AssetInstallRecipe.torch_backend` 与 `ComponentEnvSpec.torch_backend` 统一声明 `torch_backend = "auto"`（支持按需覆写为 `cu126` / `cu128` / `cu130` / `cu132`）。
- 安装命令严格生成 `uv pip install --python <venv_python> --torch-backend <backend> <packages...>`，**架构禁止**在 PyTorch 环境上使用 `--extra-index-url`。

### 4.2 Windows x64 `cp312` 官方 PyTorch CUDA 轮子对比

全部官方 Windows `cp312 win_amd64` 轮子均自包含 CUDA Runtime、cuDNN 9、cuBLAS、cuFFT、cuSOLVER、cuSPARSE 与 NVRTC DLL，**用户无需预装系统级 CUDA Toolkit**：

| CUDA 通道 | 核验最新 `torch` 轮子版本 | 轮子下载体积 | 最低 NVIDIA 驱动建议 | 适用范围 |
| :--- | :--- | :--- | :--- | :--- |
| `cu132` | `torch-2.15.0+cu132` | `2,010.6 MiB`（37 DLL） | Driver `>= 621` | 最新驱动自动匹配（`--torch-backend=auto`） |
| `cu130` | `torch-2.14.1+cu130` | `1,898.4 MiB`（39 DLL） | Driver `>= 580` | 体积最小、完整支持 Blackwell 架构 |
| `cu128` | `torch-2.11.0+cu128` | `2,625.6 MiB`（37 DLL） | Driver `>= 572` | Blackwell 就绪的 CUDA 12 主线 |
| `cu126` | `torch-2.14.1+cu126` | `2,482.2 MiB`（37 DLL） | Driver `>= 560.76` | 兼容范围最广的旧版驱动 CUDA 12 线 |

<a id="inference-api"></a>
## 5. 零 `av` / 零 `soundfile` 推理与词级强制对齐接口

经源码核验 `transformers/audio_utils.py`、`feature_extraction_qwen3_asr.py` 与 `processing_qwen3_asr.py`：当传入 1D `np.float32` 波形数组（由 `ffmpeg -f f32le` 管道直接解码并经 `SherpaSileroVadDriver` 切出 `<= 20s` 语音段）时，`load_audio()` 立即原样返回，`Qwen3ASRFeatureExtractor` 纯粹使用 `torch.stft` + `numpy` 计算 128 维 log-mel，**全程不导入 `soundfile`、`soxr`、`librosa`、`torchaudio` 或 `av`**。

1. **离线语音转写（`Qwen3ASRForConditionalGeneration`）**：
   - 加载时硬设 `local_files_only=True`，CUDA 且支持 BF16 时优先 `torch.bfloat16`（其余 CUDA 回落 `torch.float16`，CPU 回落 `torch.float32`）。
   - 调用 `processor.apply_transcription_request(audio=arr, language=norm_lang, prompt=prompt_or_none).to(model.device, model.dtype)` → `with torch.inference_mode(): model.generate(**inputs, max_new_tokens=512)` → 切片生成 token 并经 `processor.decode(generated_ids, return_format="parsed")[0]` 解析 `transcription` 与 `language`。
2. **可选毫秒级强制对齐（`Qwen3ASRForTokenClassification`）**：
   - **日/韩语防污染硬规则**：对日语（`ja`/`japanese`）与韩语（`ko`/`korean`）在调用 `prepare_forced_aligner_inputs(..., language=align_lang)` 时强制传入 `language=None`，确保底层 `split_words_for_alignment()` 走纯标准库 `unicodedata` 切分路径，**彻底避免触发 `nagisa` 或 GPLv3 `soynlp`**。
   - 前向推理得到 `logits` 后经 `decode_forced_alignment(..., timestamp_token_id=aligner_model.config.timestamp_token_id)[0]` 获取逐词 `{"text", "start_time", "end_time"}`，转换为 `tokens`/`timestamps`/`durations` 并复用既有 `map_segment_to_timeline()` 映射回原片毫秒时间轴。

<a id="footprint-vram"></a>
## 6. 磁盘体积与显存仲裁预算

- **磁盘占用**：`envs/asr-torch-cuda` 约 `4.5–5.5 GiB`（展开后）；`qwen3-asr-1.7b-hf` 权重 **`3.81 GiB`**；可选 `qwen3-forced-aligner-0.6b-hf` 权重 **`1.72 GiB`**（双模型合计 `5.53 GiB`）。
- **显存占用与仲裁策略（BF16，`<= 20s` VAD 语音段）**：
  - 仅 `Qwen3-ASR-1.7B-hf`：实测约 `4.3–5.0 GiB` → `VramArbitrator` 预留 **`5120 MiB`**。
  - `Qwen3-ASR-1.7B-hf` + `Qwen3-ForcedAligner-0.6B-hf` 共驻：实测约 `6.5–7.2 GiB` → `VramArbitrator` 预留 **`7168 MiB`**。
  - **8 GB 显卡自适应保底**：若 `VramArbitrator` 探测到的可用净显存（含可驱逐 IDLE 槽位）介于 **`5200`～`7200 MiB`** 之间，网关自动记录日志并平滑跳过 ForcedAligner（回落为 VAD 段落时间戳，预留 `5120 MiB`），避免在 8 GB 显卡上触发 OOM 或 WDDM 共享系统内存严重抖动；作业完成、取消或触发 `Panic Free VRAM` 时由 Per-Slot Windows Job Object 在 `<1.5s` 内连同子进程全树清理。

<a id="windows-kernels-offline-smoke"></a>
## 7. Windows 实机避坑：`transformers 5.x` 隐式 `kernels`/`triton` 陷阱与离线 BF16 实测（2026-12-08）

### 7.1 根因分析（Issue #52）

在 Windows 10/11 实机上使用 `transformers 5.x`（带可选依赖 `kernels`）调用 `Qwen3ASRForConditionalGeneration.from_pretrained(..., local_files_only=True)` 时，即便仅加载本地权重且未显式开启任何内核优化，`transformers` 仍会默认尝试通过 `kernels` 路径解析/拉取优化算子并动态导入 `triton`：

1. **Windows 无官方 `triton` 轮子**：导入链在加载阶段直接抛出 `ModuleNotFoundError: No module named 'triton'`，导致本地已有完整权重仍转写失败。
2. **绕过 `local_files_only=True` 的隐式 Hub 请求**：在未开启全局离线锁时，`kernels` 加载器可能暗中向 Hugging Face Hub 发起元数据查询，破坏纯本地离线推理契约。

### 7.2 强制加固方案

1. **子进程与加载前双层硬离线环境变量**：`SubprocessAsrWorkerRunner` 启动 `asr_worker.py` 子进程时即强制注入 `HF_HUB_OFFLINE=1`、`TRANSFORMERS_OFFLINE=1`、`USE_KERNELS=0`；`create_qwen3_asr_torch_engine()` 在导入 `torch`/`transformers` 前再次兜底写入上述三个环境变量。
2. **显式禁用 `use_kernels=False`**：对 `Qwen3ASRForConditionalGeneration.from_pretrained(...)` 与 `Qwen3ASRForTokenClassification.from_pretrained(...)` 统一强制传递 `local_files_only=True` 与 `use_kernels=False`，彻底走原生 PyTorch CUDA / SDPA 路径，零 `triton` 依赖、零隐式网络请求。
3. **启动保活心跳与超时分层**：Worker 在加载大模型权重前先输出 `{"type": "progress", "status": "loading_model", ...}` 心跳，网关对 `qwen3_asr_torch` 放宽首段启动空闲超时至 `120.0s`（其余引擎维持 `30.0s`），并将作业参数与失败 `stderr` 尾行完整写入 `logs/gateway.log`。

### 7.3 Windows 实机离线 CUDA BF16 实测记录

在 Windows + NVIDIA 独显环境下，直接使用隔离运行环境 `envs/asr-torch-cuda` 与本地已校验权重 `models/asr/qwen3-asr-1.7b-hf`（同时 monkey-patch 封堵所有出站 `socket.create_connection`）执行 `create_qwen3_asr_torch_engine()` 端到端离线烟雾验证：

- **预热后复现基准**：权重加载约 **`7.36s`**，峰值显存 **`3887 MiB`**（`torch.bfloat16`，`cuda:0`），0 `triton` 导入，0 网络请求。
- **冷启动全链路验证（1s 16 kHz 合成 PCM `np.float32`）**：冷加载 **`10.47s`**，单段推理 **`0.79s`**，峰值显存 **`3900.2 MiB`**（`torch.bfloat16`，`cuda:0`），`triton_loaded=False`，`HF_HUB_OFFLINE=1` / `TRANSFORMERS_OFFLINE=1` / `USE_KERNELS=0`，全程零出站连接与零报错。
