# 内嵌音视频播放与普通话离线 ASR 六维开源选型调研快照（2026-12-06）

> **时点快照声明**：本文档记录 **2026-12-06（UTC+8）** 面向 MVP-1 首要工具——**字幕工坊（Subtitle Studio：音视频 AI 字幕识别与时间戳跳转浏览器）**的六维开源选型查证，属于调研存档；长期有效的产品需求、架构契约、界面规范与有效决定分别以[产品需求](../requirements.md)、[系统架构](../design/architecture.md)、[界面规范](../ui.md)与[有效决定](../decisions.md)为唯一正本。

<a id="overview"></a>
## 1. 调研背景与核心选型定案

本次查证（日期：**2026-12-06**，UTC+8）针对 Wield 重新排序后的 MVP-1 首要真实高频痛点：**在 Windows 10/11 + NVIDIA 独显（兼容 CPU 降级）环境下，对上万个本地普通话直播录播文件（`.mp4` / `.ts` / `.flv`，存放于 `<WIELD_MEDIA_DIR>`）实现毫秒级目录浏览、流式离线普通话字幕识别、跨文件全文检索与点击时间戳精准跳转播放**。

全方案严格服从 Wield 六大硬红线：绝对零 WebView（纯 `PySide6-Essentials` Qt Widgets）、MIT 零 GPL/AGPL 强传染、L0/L1 控制面零 CUDA Context、Per-Slot Windows Job Object 确定性释显存、瘦核心按需直连官方源拉取，以及纯离线隐私锁可用。

核心选型定案：

1. **内嵌音视频播放**：选定 **独立 `mpv.exe` 臂长隔离运行模式**（`--wid=<hwnd>` + Windows Named Pipe JSON IPC `--input-ipc-server` + Windows Job Object `KILL_ON_JOB_CLOSE`），抽象于 `MediaPlayerBackend` 协议，纳入与独立 `ffmpeg.exe` 完全同等的黄灯臂长子进程合规边界（不打包入瘦核心、不进程内链接，按需直连官方源下载或手动指定本地路径）。
2. **普通话离线 ASR 与 VAD 管线**：在 L1 网关隔离 `envs/asr-*` + Per-Slot Windows Job Object 下，采用 **`ffmpeg.exe` 16kHz 单声道 float32 PCM 抽取 → 强制前置纯 ONNX `silero-vad`（CPU）→ 可插拔 `ASREngine` 协议**；默认普通话主力引擎锁定 **`sherpa-onnx` + `SenseVoiceSmall`（INT8 / FP32）**，同时保留 **`Paraformer-zh`** 与 **零 `av` 的 `ctranslate2 + tokenizers` Whisper `large-v3-turbo`** 为可切换引擎，逐段经 HTTP SSE 流式推送并持久化至 `workspace.db`（SQLite WAL + FTS5）。

<a id="player-eval"></a>
## 2. 内嵌音视频播放引擎六维对比与选型

针对 Windows 下 Qt6（`PySide6-Essentials`）原生视口内嵌播放上万份 `.mp4` / `.ts` / `.flv` 直播录播文件并执行高频毫秒级 `seek`、多档倍速播放（`0.75x`–`3.0x`）与崩溃隔离的需求，对 4 条技术路线执行六维查证：

| 候选路线 | 1. 组件来源与核验版本（2026-12-06） | 2. 维护状态 | 3. 实际许可证与二进制审计 | 4. Windows + NVIDIA / 格式 / 离线适配 | 5. 体积、依赖与供应链 | 6. 自研边界与综合裁决 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **独立 `mpv.exe` 臂长子进程（选定）** | 核心仓 [mpv-player/mpv](https://github.com/mpv-player/mpv) 稳定版 **`v0.42.0`**（2026-11-05）；官方安装页 [mpv.io/installation](https://mpv.io/installation) 索引的 Windows 构建（如 [shinchiro/mpv-winbuild-cmake](https://github.com/shinchiro/mpv-winbuild-cmake/releases)） | 持续活跃维护（稳定版与 Windows 自动化构建长期更新） | 完整构建含 GPL FFmpeg/滤镜属 **GPLv2+/GPLv3**；但按需外置下载、不打入瘦核心、不进程内链接，经独立进程 + Named Pipe JSON IPC 臂长通信，与独立 `ffmpeg.exe` 同属 **🟡 黄灯进程隔离**，100% 免疫 GPL 传染 | 原生通吃 `.mp4` / `.ts` / `.flv` / `.mkv` 及非标录播残缺时间基；`--hwdec=auto` 原生走 NVIDIA D3D11VA / NVDEC；`seek <sec> absolute+exact` 帧级精准跳转；平滑变调倍速；100% 纯离线 | 瘦核心增量 **0 MB**（外置 `.7z` 约 30–50 MB）；解码崩溃、内存泄漏与显存句柄完全隔离在子进程，Windows Job Object 保证退窗零孤儿 | **✅ 选定**：抽象 `MediaPlayerBackend`，自研轻量 `MpvSubprocessBackend`（`WA_NativeWindow` `--wid` + Named Pipe JSON IPC + Job Object），与现有 FFmpeg 治理完全对称 |
| **`libmpv` LGPL 构建（进程内 `ctypes`）** | 同 `mpv v0.42.0`（需专门筛选 `-Dgpl=false` LGPL FFmpeg 编译变体） | 上游活跃，但 Windows 预编译 LGPL 变体维护面窄于标准构建 | 源码含 LGPLv2.1+ 路径，但默认构建为 GPL；若打包或用户替换误入 GPL `libmpv-2.dll` 将直接造成进程内 GPL 强传染，合规容错极低 | 格式覆盖接近标准 `mpv`，但缺少部分 GPL 滤镜/解复用能力；且需在 L0 主进程处理 OpenGL / D3D 渲染线程与 Qt6 事件循环协同 | 需额外维护动态替换目录与 LGPL 源码告知；解码崩溃与显存上下文直接污染 L0 GUI 进程 | **❌ 拒绝作为主方案**：合规操作容错低、违背“重解码崩溃与显存隔离”原则 |
| **`libvlc` / `python-vlc`（进程内 `ctypes`）** | [VideoLAN VLC](https://www.videolan.org) `3.0.x` 稳定支线（如 `3.0.24`）+ PyPI `python-vlc` | 维护稳定（3.0.x 长期维护，4.0 仍在演进） | `libvlc` 与 `python-vlc` 为 **LGPLv2.1+**（需保持动态可替换并附 LGPL 声明与完整插件树） | 支持常规格式，但对直播录播 `.ts` / `.flv` 的高频精确帧级 `seek` 延迟与倍速音画同步体感显著弱于 `mpv` | 需随附或外挂 `libvlc.dll` + `libvlccore.dll` + 上百个 `plugins/`（体积 >100 MB）；崩溃同样影响宿主进程 | **❌ 拒绝**：体积偏重、录播精准跳转与倍速体验弱于 `mpv`、同进程隔离差 |
| **Windows Media Foundation / Qt6 `QtMultimedia`** | Qt 6 `QtMultimedia`（位于 `PySide6-Addons`）与 Windows 系统 WMF | 上游活跃，但 Qt 6.5+ 在 Windows 默认后端已改为内置 LGPL FFmpeg | **`QtMultimedia` 不在 `PySide6-Essentials` 中，位于已列红灯黑名单的 `PySide6-Addons`**（引入会牵带大量多余组件与合规审计面）；纯 WMF 为系统闭源组件 | 纯 WMF 原生缺失 `.flv`、大量直播 `.ts` 流与免扩展 HEVC/AV1 解码；Qt FFmpeg 后端虽用 LGPL FFmpeg，仍属进程内耦合且触发 `PySide6-Addons` 黑名单 | 引入 `PySide6-Addons` 显著膨胀瘦核心并破坏既定 `PySide6-Essentials` 零 Addons 防线 | **❌ 拒绝**：直接触碰 `PySide6-Addons` 黑名单且纯 WMF 无法通吃 `.ts`/`.flv` 录播 |

### 2.1 `mpv.exe` 臂长子进程关键工程约定

1. **合规与下载边界**：与独立 `ffmpeg.exe` / `ffprobe.exe` 统一归入[来源与安全 §2.2 黄灯第 4 条](../dev-rules/sources-and-safety.md#license-boundary)——严禁打入瘦核心安装包，默认引导直连官方 Release 源（`HTTPX` `.part` 分片 + SHA-256 校验，受 `OfflineGuardedTransport` 纯离线锁制约）或由用户手动指定本机已有 `mpv.exe` 路径。
2. **进程嵌入与 IPC 协议**：主面板内嵌视口容器设置 `Qt.WidgetAttribute.WA_NativeWindow` 获取原生 `HWND`，以 `CREATE_NO_WINDOW` + Windows Job Object（`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`）拉起：
   - `--wid=<hwnd>`、`--input-ipc-server=\\.\pipe\wield-mpv-<rand>`、`--idle=yes`、`--keep-open=yes`、`--hwdec=auto`、`--no-osd-bar`、`--input-default-bindings=no`、`--input-vo-keyboard=no`；
   - 通过 Windows Named Pipe 收发换行分隔 JSON IPC（`loadfile`、`seek <sec> absolute+exact`、`set_property speed/pause/volume/mute`、`observe_property time-pos/duration/pause/eof-reached`），严禁将用户录播路径拼进 `shell=True`。
3. **跨平台抽象**：所有 UI 与业务层仅依赖 `MediaPlayerBackend` 协议，预留远期 macOS 端实现平滑替换。

<a id="asr-eval"></a>
## 3. 普通话离线 ASR 引擎与 VAD 管线六维对比

针对以**中文普通话为主（含少量中英混说、直播口语、背景噪声与数小时长录播）**的本地离线字幕生成场景，核心诉求为：**纯离线零外网、高普通话准确率、原生标点与数字规整（ITN）、带时间戳、CPU/GPU 均高速、分段流式可见、零 GPL `av` 依赖、显存与控制面彻底隔离**。

| 组件与角色 | 1. 官方来源与核验版本（2026-12-06） | 2. 维护状态 | 3. 实际许可证与二进制审计 | 4. Windows + NVIDIA / 普通话 / 离线适配 | 5. 体积、依赖与供应链 | 6. 定位与选型裁决 |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **`sherpa-onnx` + `SenseVoiceSmall`（默认普通话主力）** | 框架 [k2-fsa/sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx)（PyPI `sherpa-onnx` **`2.0.3`**，2026-11-22）；模型 `sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17.tar.bz2`（[asr-models Release](https://github.com/k2-fsa/sherpa-onnx/releases/tag/asr-models)，上游 `FunAudioLLM/SenseVoiceSmall`） | 高频活跃维护（月/周级发版，提供 Python 3.12 `win_amd64` 预编译轮子） | 框架为 **Apache-2.0**（自含轻量 C++ ONNX Runtime）；模型权重遵循 **FunASR Model Open Source License Agreement**（允许商业/非商业使用，须保留版权与来源声明；按需外部下载不入瘦核心） | 非自回归架构，**中文普通话直播口语与中英混说准确率极佳**，原生自带 **ITN（数字/标点规整）** 与词/字级时间戳；INT8 权重约 ~230 MB，**CPU 即可达 10s 音频 ~70ms 级超实时推理**（无独显或显存紧张亦可秒出），全纯离线 | 严禁写入主工作区 `uv.lock`，仅按需装入隔离 `envs/asr-*`；零 PyTorch、零 `av` 依赖 | **✅ 选定为 MVP-1 默认主力引擎**：普通话综合速度、准确率、ITN 标点、低显存/CPU 兼容与零 `av` 合规性全面领先 |
| **`sherpa-onnx` + `Paraformer-zh`（中文高精度可选）** | 同 `sherpa-onnx 2.0.3`；官方 `asr-models` 提供 `sherpa-onnx-paraformer-zh-int8-2025-10-07.tar.bz2` 等版本（上游 `funasr/paraformer-zh`） | 高频活跃维护 | 框架 **Apache-2.0**；权重遵循 **Apache-2.0 / FunASR Model License**（具体以仓库模型卡为准，按需外部下载） | 工业级中文非自回归模型，纯普通话长语料稳定性与抗噪表现突出，支持时间戳输出，纯离线 | 与 `SenseVoiceSmall` 共用 `sherpa-onnx` 隔离环境，**零额外依赖增量** | **✅ 选定为可插拔第二中文引擎**：通过统一 `ASREngine` 供用户一键切换 |
| **零 `av` 的 `ctranslate2 + tokenizers` + Whisper `large-v3-turbo`（多语种可选）** | [OpenNMT/CTranslate2](https://github.com/OpenNMT/CTranslate2)（PyPI **`4.9.0`**，2026-11-19）+ [huggingface/tokenizers](https://github.com/huggingface/tokenizers)（PyPI **`0.23.0`**）+ [openai/whisper-large-v3-turbo](https://huggingface.co/openai/whisper-large-v3-turbo) | 持续活跃维护，Python 3.12 `win_amd64` 预编译轮子完备 | `ctranslate2` **MIT**、`tokenizers` **Apache-2.0**、`whisper-large-v3-turbo` **MIT**；**严禁直接安装 `faster-whisper`**（其强拉元数据失真却内嵌 GPL `x264`/`x265` 的 PyPI `av` 轮子） | NVIDIA CUDA FP16（~1.6–2.5 GB VRAM）下多语种、外语播客与重口音识别能力强；但纯普通话场景下冷启动与显存占用远高于 `SenseVoiceSmall` 且更依赖防幻觉策略 | 仅装入隔离 `envs/asr-*`；复用独立 `ffmpeg.exe` 抽取的 16kHz float32 PCM 彻底绕开 `av` | **✅ 保留为可插拔多语种/GPU 引擎**：满足外语/多语种录播与后续双语字幕场景 |
| **强制前置 `silero-vad` ONNX（CPU）** | [snakers4/silero-vad](https://github.com/snakers4/silero-vad)（主线 **`v6.3`**，2026-11-23；`sherpa-onnx` `asr-models` 亦提供兼容 `silero_vad.onnx`） | 活跃维护（v6 系列显著优化长音频静音切分与轻量 ONNX 图） | **MIT License**（代码与 `silero_vad.onnx` 模型权重均属 MIT） | 纯 ONNX 模型约 ~2 MB，CPU 单线程即可毫秒级切分语音活动段（0 VRAM 占用），经 `VadTimelineMapper` 将段内时间戳精准回贴原录播时间轴（误差 `<10ms`），彻底消除静音幻觉 | 仅在隔离 `envs/asr-*` 搭配 CPU 版 `onnxruntime`（严禁混装 `onnxruntime-gpu` 防命名空间互覆） | **✅ 强制前置必选组件**：既防静音幻觉，又将数小时录播自然切为可逐段 SSE 实时推送的字幕流 |

### 3.1 流式字幕管线与跨文件 FTS5 索引闭环

1. **零阻塞边转写边看**：L1 网关收到 `AsrJobRequest` 后，在 Per-Slot Windows Job Object 下启动隔离 `envs/asr-*` Worker（`python.exe -I -X utf8`）；Worker 先经 `ffmpeg.exe` 抽取 `16kHz / 1ch / float32` PCM，再由 CPU `silero-vad` 切出有序语音段，逐段送入当前选定的 `ASREngine`（默认 `SenseVoiceSmall`）。
2. **SSE 实时推段 + `workspace.db` 持久化**：每识别完一个 VAD 语段，Worker 即回报 `TranscriptSegment`，L1 经 `GET /internal/events` 推送 `asr.segment.ready`，主工作台右侧字幕时间轴实时追加渲染并写入 `workspace.db`（SQLite WAL + `BEGIN IMMEDIATE` + FTS5 虚表），用户无需等待整部数小时录播跑完即可立即点击已出字幕段精准跳转播放，或跨万级录播文件秒搜关键词直达时间戳。
3. **显存与控制面铁律**：L1 控制面严禁 `import torch`/`onnxruntime`/`sherpa_onnx`/`ctranslate2`；GPU 推理与资源回收完全经 Per-Slot Job Object 闭环管控，点击状态栏 `Panic Free VRAM` 可 `<1.5s` 瞬时回收全部受管槽位并保证零孤儿进程。

<a id="compliance-isolation"></a>
## 4. 合规边界、隔离运行与实机探针验证摘要

1. **红黄绿合规对齐**：
   - 🟡 **黄灯臂长隔离**：独立 `mpv.exe` 与独立 `ffmpeg.exe`/`ffprobe.exe` 遵守同一套边界——不进瘦核心、不进程内链接、直连官方源按需拉取（或手动指定本机路径）、独立进程 + Windows Job Object 调用；
   - 🔴 **红灯硬阻断**：继续由 `tests/compliance/test_licenses.py` 与 `test_import_dag.py` 硬封杀 `PySide6-Addons`（含 `QtMultimedia`）、`PySide6-WebEngine`、`av`、`faster-whisper`、`PyQt6`、`PySide6-Fluent-Widgets` 等黑名单包；主工作区 `uv.lock` 严禁引入 `torch`、`onnxruntime*`、`sherpa-onnx`、`ctranslate2`；
   - 🟢 **模型权重声明**：`SenseVoiceSmall` / `Paraformer-zh` / `whisper-large-v3-turbo` / `silero_vad.onnx` 均按需经 `model_hub` 从官方 Release / Hugging Face 直连拉取至 `<WIELD_MODELS_DIR>`，界面明确展示来源链接与各自模型许可。

<a id="probe-findings"></a>
### 4.1 Windows 11 实机技术探针核验记录（2026-12-06）

在 Windows 11 x64 + NVIDIA 独显环境下，已于 Git 忽略目录 `.local/wield-dev/probe/` 使用纯合成音视频样本实测验证以下官方产物与工程关键细节（供 `model_hub` 与 MVP-1 各模块直接复用）：

| 资产 / 组件 | 实测官方下载直链（2026-12-06） | 体积与校验和（SHA-256） | 实机核验要点 |
| :--- | :--- | :--- | :--- |
| **FFmpeg `9.1`**（gyan.dev 官方 essentials） | `https://www.gyan.dev/ffmpeg/builds/packages/ffmpeg-9.1-essentials_build.zip`（官方 `.sha256` 侧车核验通过） | `119,467,219 B`；`b9bbbb3acece000cbeec994f856649354e52c773807841e78908374b24d658fd` | 含 `ffmpeg.exe` / `ffprobe.exe`；生产管线建议直出原始流 `ffmpeg -i <media> -vn -ac 1 -ar 16000 -f f32le pipe:1`（标准库 `wave.open` 不支持 IEEE float32 WAV `fmt=3`） |
| **mpv `v0.42.0`**（`shinchiro/mpv-winbuild-cmake`） | `https://github.com/shinchiro/mpv-winbuild-cmake/releases/download/20261204/mpv-x86_64-20261204-git-97f1d50712.7z` | `34,453,524 B`；`6c80424a11a5efd1f08b2a444af4111eec2d480ee5eef0992c2103d5058a9325` | Windows 11 内置 `tar.exe` `1.43s` 直接解压 `.7z`（无需外置 7-Zip）；含 `mpv.exe`、`d3dcompiler_43.dll`、`mpv/fonts.conf`；`CREATE_NO_WINDOW` 下硬件加速激活 `gpu-next` + `d3d11va` |
| **Silero VAD ONNX**（`k2-fsa` `asr-models`，MIT） | `https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/silero_vad.onnx` / `silero_vad_v5.onnx` | v4 `643,854 B`（`9e2449e1...`）；v5 `2,313,101 B`（`6b99cbfd...`） | 均原生兼容 `sherpa_onnx.VoiceActivityDetector`（CPU 0 VRAM） |
| **SenseVoiceSmall ONNX**（`k2-fsa` `asr-models`） | 混合包 `sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17.tar.bz2`；**`model_hub` 默认推荐纯 INT8 瘦身包**：`sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2025-09-09.tar.bz2`（约 `165.8 MB`）或 `...-int8-2024-07-17.tar.bz2`（约 `163.0 MB`） | 混合包 `1,047,870,769 B`（`f6b2a72e...`）；纯 INT8 包体积缩小 `6.4×` | `model.int8.onnx`（CPU `num_threads=4`，32.1s 含静音合成普通话样本）加载 `2.08s`、推理 `1.33s`、**`RTF = 0.0496`（`20.2×` 实时）**、峰值 RSS `394.8 MiB`（优于 FP32 的 `1063.6 MiB`），输出带准确标点与 ITN 数字规整 |

实机探针确认的关键工程防坑约定：

1. **`.ts` 无索引直播流精准跳转参数**：未加额外参数时，无索引 MPEG-TS 执行 `seek <sec> absolute+exact` 会前跳至下一个关键帧（误差达 `+0.52s`）；附加 **`--hr-seek=yes --hr-seek-demuxer-offset=1.5`** 后，`.mp4`/`.ts`/`.flv` 均收敛至 `<=1` 帧精度（实测耗时 `5.8–8.6 ms`）。
2. **Qt6 `--wid` 与 Named Pipe IPC 边界**：
   - 真机桌面（含 `150%` HiDPI 缩放）下，视口控件设 `WA_NativeWindow` + `WA_DontCreateNativeAncestors` 可获得真实 `HWND`，`mpv` 自动 1:1 跟踪物理像素尺寸；GUI 进程推荐直接使用 **`PySide6.QtNetwork.QLocalSocket`** 连接 `\\.\pipe\<name>`（无须自建重叠 I/O 线程，避免同步命名管道 `ReadFile`/`WriteFile` 死锁）；无头场景则须使用 `FILE_FLAG_OVERLAPPED` + `CancelIoEx`。
   - **离屏测试铁律**：在 `QT_QPA_PLATFORM=offscreen` 下 `QWidget.winId()` 返回伪句柄 `1`（`user32.IsWindow(1) == False`），将其传给 `mpv.exe --wid=1` 会触发 `0xC0000005` 崩溃；播放后端必须在启动前用 `user32.IsWindow(wid)` 校验并在安静测试中改用 `--vo=null --ao=null`（不传 `--wid`）或注入桩。
3. **`sherpa-onnx 2.0.3` 准确 API 与打包行为**：
   - `sherpa-onnx 2.0.3` 已拆分为 `sherpa-onnx` + `sherpa-onnx-core`（Apache-2.0）并在 `sherpa_onnx/lib/` 内自含 `onnxruntime.dll`（与独立 `onnxruntime` 亦无冲突），CPU INT8 已达 `20×` 实时，是零 CUDA 依赖冲突的最佳默认后端；
   - `OfflineRecognizer.from_sense_voice(...)` 的 ITN 参数名实测为 **`use_itn=True`**（而非 `use_itn_inverse_text_normalization`）；每个 VAD 段结果 `stream.result` 同步给出等长 `tokens` 与 `timestamps`，通过 `seg.start / 16000.0 + tok_ts` 精准映射回原录播时间轴。
4. **Job Object 回收实测**：`CREATE_SUSPENDED | CREATE_NO_WINDOW` → `AssignProcessToJobObject(KILL_ON_JOB_CLOSE)` → `ResumeThread` 绑定 `mpv.exe`，执行 `TerminateJobObject` 耗时 `153.4 ms`，零孤儿残留。
