# 字幕工坊使用指南

**字幕工坊**（`subtitle_studio`）是 Wield 的核心音视频离线转写、国标画面字幕浏览、全文检索与批量任务工作台。主进程通过原生子窗口句柄（`--wid`）以臂长隔离方式驱动外部 `mpv` 播放与 `ffmpeg` 抽流，AI 语音推理运行在 L1 网关调度的独立子进程槽位中。

## 媒体库与支持格式

点击左侧栏顶部的「添加录播目录」注册一个或多个本地文件夹，字幕工坊会递归扫描并记录媒体元数据至本地 `workspace.db`（SQLite WAL 模式）：

- **支持的音视频扩展名**：`.mp4`、`.ts`、`.flv`、`.mkv`、`.mov`、`.mp3`、`.wav`、`.m4a`、`.flac`。
- **目录筛选与排序**：支持按录播目录切换、文件名实时过滤，并直观显示每个文件的封装格式、时长、体积以及转写状态（`未转写` / `已转写 · N 条`）。
- **批量排队**：可使用左侧底部「批量识别筛选结果」或「加入队列」，将多场长录播加入串行后台任务队列。

## 播放控制与全局键盘快捷键

字幕工坊内置符合中文输入法（CJK IME）习惯的焦点安全快捷键——在搜索框或文本框编辑、或处于 IME 拼写组合态时会自动让渡按键，避免误触播放状态。

| 快捷键 | 作用域 | 功能说明 |
| :--- | :--- | :--- |
| `Space` | 字幕工坊 | 播放 / 暂停切换 |
| `Left` / `Right` | 字幕工坊 | 快退 5 秒 / 快进 5 秒 |
| `Up` / `Down` | 字幕工坊（文件列表未聚焦时） | 跳转到上一句 / 下一句字幕时间点 |
| `[` / `]` | 字幕工坊 | 递减 / 递增倍速（步进档位：`0.75x`、`1.0x`、`1.25x`、`1.5x`、`2.0x`、`3.0x`） |
| `Ctrl+B` | 主窗口 | 显示 / 隐藏左侧录播目录栏 |
| `Ctrl+Alt+B` | 主窗口 | 显示 / 隐藏右侧字幕时间轴与搜索栏 |
| `Ctrl+J` | 主窗口 | 显示 / 隐藏底部辅助面板 |

## ASR 离线引擎选择与热词注入

右侧顶部可按场景切换识别引擎、模型与语言，并可绑定专有名词术语库：

### 支持的 11 种引擎标识

| 类别 | `engine` 标识 | 典型代表模型 / 运行特性 |
| :--- | :--- | :--- |
| CPU ONNX（`asr-env-cpu`） | `sensevoice`（默认） | `sensevoice-small-int8`，中英日韩粤多语种，内置标点与逆文本规整（ITN），CPU 约 20x 实时 |
| CPU ONNX（`asr-env-cpu`） | `firered_asr2_ctc`、`firered_asr2_aed` | `firered-asr2-ctc-int8` 等，普通话与中英混读抗口音表现优异 |
| CPU ONNX（`asr-env-cpu`） | `paraformer`、`whisper`、`transducer`、`funasr_nano`、`qwen3_asr`、`cohere_transcribe` | 对应 sherpa-onnx CPU 推理管线，按所选自定义或目录模型自动匹配 |
| PyTorch CUDA（`asr-env-torch-cuda`） | `qwen3_asr_torch` | `qwen3-asr-1.7b-hf`，原生 Transformers 加载，支持中文/方言/30+ 语种、**热词 Prompt 注入** 与可选 `qwen3-forced-aligner-0.6b-hf` 词级时间戳对齐 |
| PyTorch CUDA（`asr-env-torch-cuda`） | `whisper_torch` | `anime-whisper-hf`（日语动画与广播剧专精，MIT 许可）等 Transformers Whisper 模型 |

### VAD 与词级对齐

- **Silero VAD v5（`vad_enabled`）**：默认开启，在 CPU ONNX 上执行静音切分，有效消除长录播静默段幻觉并实现边切分边流式回传字幕。
- **强制对齐器（`use_forced_aligner`）**：在使用 `qwen3_asr_torch` 且已安装 `qwen3-forced-aligner-0.6b-hf` 时，自动提升字幕起止时间戳的精准度。
- **热词注入（Prompt）**：点击右侧顶部的「热词」入口绑定术语库（详见 [术语库与 Bangumi 提取指南](glossary-and-bangumi.md)）。当使用 `qwen3_asr_torch` 时，术语词条会按 `作品 -> 角色 -> 声优 -> 自定义 -> 制作人员` 优先级编译为上限 4096 字符的上下文热词提示注入解码器。

## 国标画面实时字幕（GY/T 301 / 357 / 359）

实时播放时的画面叠加字幕严格遵循广电行业规范 **GY/T 301-2016**、**GY/T 357-2021** 与 **GY/T 359**，以视频真实画面框（而非窗口外黑边）为坐标基准固定锚定：

- **安全区定位**：距视频画面底边固定 `6.0%` 底部安全边距，左右各保留 `10%` 水平标题安全区，不随底部浮层控制条显隐上下跳动。
- **单语排版**：最多 `2` 行、每行约 `16` 个中文全角字宽，采用广播级柔白字色与描边阴影，兼顾暗景与亮景画面清晰度。
- **双语排版**：最多 `3` 行——译文中文置顶（`Microsoft YaHei` 粗体，`48px`/`44px` @1080p），原文日文（`Yu Gothic UI`）或拉丁语（`Arial`）置底（`36px`/`32px` @1080p），语种间距 `0.22x` 次字号。
- **渲染实现**：直播放期间由 `mpv` 通过 ASS `osd-overlay`（`build_mpv_gb_ass_overlay`）原生合帧，缩放无锯齿且零 Qt 透明叠加闪烁。

## 字幕时间轴、全文检索与文件导出

- **单文件时间轴与自动跟随**：右侧「字幕时间轴」支持实时筛选、高亮当前播放句，点击任意时间戳即可毫秒级跳转视频位置。
- **跨录播全文检索**：切换至「跨录播搜索」标签页，底层通过 SQLite FTS5 + CJK 双字/单字分词索引，在全库所有已转写录播中毫秒级定位关键词并直达对应视频与时间点。
- **文件导出**：点击右侧顶部「导出」按钮，支持将当前字幕导出为：
  - **SRT（`.srt`）**：UTF-8 编码标准 SubRip 时间轴字幕文件，可直接导入剪辑软件或播放器。
  - **TXT（`.txt`）**：支持纯文本或带 `[HH:MM:SS,mmm --> HH:MM:SS,mmm]` 时间戳的审校文稿。
  - 导出默认保存至 `<Documents>\<channel>\exports\`（若设置了 `WIELD_HOME` 则位于 `<WIELD_HOME>/documents/exports/`）。

## 任务队列与显存管理

当提交多场录播批量转写，或同时在模型中心下载权重时，可通过左侧栏 **任务队列**（`task_queue`）统一调度：

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="../assets/wield-task-queue-dark.png">
    <source media="(prefers-color-scheme: light)" srcset="../assets/wield-task-queue-light.png">
    <img src="../assets/wield-task-queue-dark.png" alt="Wield 任务队列管理界面，展示运行中的语音识别与模型下载进度条、等待队列排序操作及已完成历史记录" width="840">
  </picture>
</p>

- **队列控制**：支持对等待中的识别任务执行 **置顶、上移、下移、移出队列**，以及全局 **暂停队列 / 恢复队列**、**清空等待队列** 与 **停止当前并清空队列**；失败或已取消的任务支持一键重试。
- **孤儿文件清理与状态栏清显存**：任务取消后自动清理残留临时缓存；当 GPU 显存紧张或需要让出显存给游戏/渲染软件时，点击底部状态栏「清显存」按钮（`POST /internal/vram/panic-free`），L1 网关会在 `1.5` 秒内取消活跃任务并终止全部独立槽位 Job Object，确定性归还全部显存。
