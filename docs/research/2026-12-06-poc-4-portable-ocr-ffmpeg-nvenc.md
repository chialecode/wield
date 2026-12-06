# POC-4 真机验证报告：瘦核心便携迁移自愈、隔离 CUDA OCR 与 FFmpeg NVENC ASS 硬压（2026-12-06）

> **时点验证快照声明**：本文档记录 **2026-12-06**（UTC+8）针对 [Issue #7](https://github.com/chialecode/wield/issues/7)（`POC-4`）在本机 Windows 11 + NVIDIA 独显环境下执行的 4 项量化真机探针实测结果与工程落地结论。阶段路线与验收基线以[交付路线与验收](../delivery/roadmap.md#poc)及[系统架构](../design/architecture.md#packaging)为正本。

<a id="summary"></a>
## 1. 结论总览与红线对照

本次探针由独立脚本 [poc_4_portable_ocr_ffmpeg_nvenc.py](../../probes/poc_4_portable_ocr_ffmpeg_nvenc.py)（PEP 723 内联依赖，全子进程静默 `CREATE_NO_WINDOW` + UTF-8）一次端到端实跑完成，4 项验证全部 **`passed`**（退出码 `0`），配套 6 项零 GPU/零网络/零外部二进制离线单测 [test_poc_4_portable_and_ffmpeg.py](../../tests/unit/test_poc_4_portable_and_ffmpeg.py) 全部通过：

| 验证项 | 量化红线 | 真机实测结果 | 判定 |
| :--- | :--- | :--- | :---: |
| **验证 A：便携跨盘迁移 `<1ms` 自愈与 `-I` 隔离启动** | 跨盘迁移至含中文/空格/方括号路径后，`<1ms` 原子自愈 `pyvenv.cfg`，`pythonw.exe -I` 免疫脏 `PYTHONPATH` 正常导入 `.venv` | 迁移前负对照确认报错失效；跨盘原子自愈耗时 **`0.8298 ms`**（25 轮基准中位数 **`0.2624 ms`** / P95 **`0.3258 ms`** / 最大 **`0.4032 ms`**），幂等复检 **`0.1455 ms`**；`pythonw.exe -I`、`-I -X utf8` 与 `python.exe -I -X utf8` 在脏 `PYTHONPATH` 与伪造 `VIRTUAL_ENV` 下 3/3 全通过 | **PASS** |
| **验证 B：隔离 `envs/ocr-cuda` + `preload_dlls()` + `RapidOCR` PP-OCRv5 GPU** | `uv` 独立构建 `envs/ocr-cuda`（无 CPU `onnxruntime`），0 Error 126，真实激活 `CUDAExecutionProvider` 准确识图，退出后 0 孤儿进程 | `uv` 建环境（命中缓存 `0.75s`），`onnxruntime-gpu 1.26.0` + CUDA 12 / cuDNN 9.29.0 轮子、`cpu_ort_absent = true`；注册 `nvidia/*/bin` + `onnxruntime.preload_dlls()` 后 0 Error 126、0 CPU 回退，`det`/`cls`/`rec` 三阶段 100% 激活 `CUDAExecutionProvider`；合成中英图识别词元准确率 **`100%`**（置信度 `0.9581–0.9972`），热推理 **`128.09 ms`**；退出后 **`0` 孤儿进程** | **PASS** |
| **验证 C：按需官方 FFmpeg + NVENC 1 帧探针 + ASS `cwd` 短挂载硬压** | 官方静态 `ffmpeg.exe` 落盘忽略目录、3 代 NVENC 探针通过、中文/空格/方括号路径 ASS 经 `cwd` 短挂载 + 托管 `fonts.conf` 以 `hevc_nvenc` 无错硬压 | 自动直连 gyan.dev 官方源下载静态 `FFmpeg 9.1` 至 Git 忽略的 `.tools/poc4-ffmpeg/`；1 帧探针 `h264_nvenc`（`291.66 ms`）、`hevc_nvenc`（`321.44 ms`）、`hevc_nvenc 10-bit p010le`（`360.78 ms`）、`av1_nvenc`（`292.57 ms`）4/4 全通过；`测试 视频 [Wield]/测试 字幕 [1].ass` 经 `cwd` 硬链接 `sub.ass` + 托管 `fonts.conf` 硬压耗时 **`456.60 ms`**（退出码 `0`，`ffprobe` 校验 `hevc`/`hvc1`/`1280×720`/`60 帧`/`2.00s`，字幕区均值像素差 `12.2884`，临时目录自动清理） | **PASS** |
| **验证 D：瘦核心体积预算 + Solid LZMA `<=115MB` + LGPLv3 合规** | 瘦核心 Solid LZMA 压缩体积 `<=115 MB`，严格保持标准 `site-packages` 动态加载且 **0 修改**保留 Qt DLL 二进制 | 完整 MVP-1 瘦核心未裁剪 `329.91 MB` → 仅删除未用独立 Qt 模块与非中英翻译包后降至 **`181.56 MB`**（节省 `148.35 MB`）；**54/54 保留 `.dll`/`.pyd` SHA-256 校验 0 修改**，裁剪后离屏冒烟 `Qt 6.12.1` + `windows11` 样式全过；stdlib Solid LZMA `tar.xz` **`47.06 MB`**，真实固定校验和 **NSIS `3.13` `makensis.exe -WX`（`SetCompressor /SOLID lzma`）安装器 `.exe` 仅 `47.14 MB`**（距 `115 MB` 红线余量 **`67.86 MB`**） | **PASS** |

<a id="environment"></a>
## 2. 真机测试环境与复现命令

- **操作系统与硬件**：Windows 11 x64（简体中文区域，多固定盘符环境），NVIDIA GeForce RTX 4070 SUPER（12,282 MiB VRAM，驱动 `621.14`，CUDA UMD `13.5`）。
- **运行时与工具链**：`python-build-standalone` CPython `3.12.16`、`uv 0.13.7`、固定 SHA-256 **NSIS `3.13`**（由 [fetch_nsis.py](../../scripts/fetch_nsis.py) 下载至 `.tools/nsis-3.13/`）。
- **真机复现命令**：

```bash
uv run --no-project probes/poc_4_portable_ocr_ffmpeg_nvenc.py --json
```

- **离线单测与两级门禁**：

```bash
python -B scripts/check.py --quick
python -B scripts/check.py --ci
```

<a id="verification-a"></a>
## 3. 验证 A：便携跨盘迁移 `<1ms` 自愈与 `pythonw.exe -I` 隔离

### 3.1 实测流程与量化指标

探针在源系统盘临时目录构造包含 `.wield-portable` 标记、`runtime/python`（独立 CPython `3.12.16`）与 `app/.venv`（含哨兵包 `wield_poc4_sentinel`）的便携树，随后将其整目录拷贝至**另一物理固定盘符**下含中文、空格与方括号的路径（`<目标盘>/wield-poc4-测试 路径 [Wield]-<id>/portable`），并**彻底删除源盘目录**以模拟真实跨盘迁移。

| 指标 | 实测值 | 说明 |
| :--- | :--- | :--- |
| 迁移前负对照（未自愈直接启动） | 退出码非 0（确认失效） | 实证 Windows `pyvenv.cfg` 绑定旧盘符 `home` 跨盘必坏（[OSS-005](../delivery/roadmap.md#oss-risks)） |
| 首次迁移原子自愈耗时（`flush + os.replace`） | **`0.8298 ms`** | 满足 `<1ms` 红线，完整保留 `implementation`/`uv`/`version_info`/`include-system-site-packages` |
| 二次启动幂等复检耗时（无写入） | **`0.1455 ms`** | 路径一致跳过磁盘写操作，稳态启动近零开销 |
| 25 轮原子重写压测（`fsync=False`） | 最小 `0.2201 ms` / 中位数 **`0.2624 ms`** / P95 **`0.3258 ms`** / 最大 `0.4032 ms` | 全部稳定 `<1ms` |
| 10 轮 `os.fsync()` 对比基准（`fsync=True`） | 中位数 `1.5955 ms` | Windows NTFS `FlushFileBuffers` 会越过 `1ms`；因 `pyvenv.cfg` 为启动期确定性派生清单，采用同目录临时文件 `flush + os.replace` 即可兼顾原子性与 `<1ms` |

### 3.2 脏 `PYTHONPATH` 注入隔离与 `-X utf8` 关键发现

在同时注入伪造 `PYTHONPATH`（含同名投毒模块 `wield_poc4_sentinel.py` 与 `host_poison_only.py`）、伪造 `VIRTUAL_ENV`、`PYTHONNOUSERSITE=1` 与 `PYTHONUTF8=1` 的污染环境下，分别测试三种启动命令：

| 启动命令 | `isolated` | `no_user_site` | `utf8_mode` | 默认编码 | 哨兵包来源 | 投毒模块阻断 | 结果 |
| :--- | :---: | :---: | :---: | :---: | :--- | :---: | :---: |
| `app/.venv/Scripts/pythonw.exe -I` | `1` | `1` | **`0`** | `cp936` | `portable_app_venv` | `true` | PASS |
| `app/.venv/Scripts/pythonw.exe -I -X utf8` | `1` | `1` | **`1`** | **`utf-8`** | `portable_app_venv` | `true` | PASS |
| `app/.venv/Scripts/python.exe -I -X utf8` | `1` | `1` | **`1`** | **`utf-8`** | `portable_app_venv` | `true` | PASS |

> [!IMPORTANT]
> **POC-4 实证工程发现 #1（CPython `-I` 屏蔽 `PYTHONUTF8=1`）**：CPython `-I` 隐含 `-E`（忽略全部 `PYTHON*` 环境变量），因此在简体中文 Windows（CP936）下仅传 `pythonw.exe -I` + `PYTHONUTF8=1` 仍会落回 `cp936`。后续 MVP-1/V1 薄启动器（`wieldw.exe`/`wield.exe`）与 Worker 拉起链路应统一显式传入 **`-I -X utf8`**（同时继续设置 `PYTHONNOUSERSITE=1` + `PYTHONUTF8=1` 惠及未带 `-I` 的子进程）。

<a id="verification-b"></a>
## 4. 验证 B：隔离 `envs/ocr-cuda` 与 `RapidOCR` PP-OCRv5 GPU 真机推理

### 4.1 依赖隔离审计与两个关键上游陷阱

探针经 `uv` 在临时目录独立构建 `envs/ocr-cuda`，安装 `rapidocr==3.10.0`、`onnxruntime-gpu[cuda,cudnn]==1.26.0` 与 `nvidia-cublas-cu12==12.9.2.10`（共 7 个 CUDA 12 / cuDNN 9 轮子：`nvidia-cuda-runtime-cu12 12.9.79`、`nvidia-cudnn-cu12 9.29.0.40`、`nvidia-cublas-cu12 12.9.2.10`、`nvidia-cuda-nvrtc-cu12 12.9.86`、`nvidia-cufft-cu12 11.4.1.4`、`nvidia-curand-cu12 10.3.10.19`、`nvidia-nvjitlink-cu12 12.9.86`），核验列表确认 **`onnxruntime-gpu` 存在且 CPU 版 `onnxruntime` 严格不存在**（[OSS-004](../delivery/roadmap.md#oss-risks)）；传递弱著佐权依赖 `Shapely` 与 `opencv-python-headless` 仅落于此隔离环境，完全不进入瘦核心。

本次真机探针提前捕获并根治了**两个极具隐蔽性的上游生态深坑**：

1. **`onnxruntime-gpu >= 1.27` 默认轮子切换至 CUDA 13**：截至 2026-12-06，PyPI 上 `onnxruntime-gpu 1.27.0–1.32.0` 的 `[cuda,cudnn]` extra 已切至 `nvidia-cuda-runtime~=13.0` + `nvidia-cudnn-cu13~=9.0`；若面向 CUDA 12 轮子（`*-cu12`）组装环境，必须锁定 `onnxruntime-gpu[cuda,cudnn]==1.26.0` 并显式补齐 `nvidia-cublas-cu12~=12.0`（或全套升级 CUDA 13 extra 保持 ABI 一致），严禁混装引发 Error 126。
2. **`nvidia-cudnn-cu12 9.29.0` 延迟加载子库导致静默回退 CPU（7× 掉速陷阱）**：首次实测发现，`onnxruntime-gpu 1.26.0` 的 `onnxruntime.preload_dlls()` 并未覆盖 `cudnn 9.29.0` 新增延迟加载的 `cudnn_engines_tensor_ir64_9.dll`；若仅调 `preload_dlls()` 而不注册 `site-packages/nvidia/*/bin`，执行首个 `Conv` 节点时会触发 `CUDNN_STATUS_SUBLIBRARY_LOADING_FAILED` 并静默回退 `CPUExecutionProvider`（同图热推理暴跌至 `873.42 ms`）。在 Worker 首行将 `site-packages/nvidia/*/bin` 同时加入 `os.add_dll_directory()` 与子进程 `PATH` 后再执行 `onnxruntime.preload_dlls()`，即可彻底根治回退，三阶段 100% 真跑 CUDA 且热推理提速至 **`128.09 ms`**（提速 **6.8×**）。

### 4.2 PP-OCRv5 GPU 真机量化结果

使用 `Pillow` + 系统内置 `msyh.ttc` 渲染合成中英混合测试图（3 行文本：`Wield 本地效率坞 2026`、`CUDA OCR GPU Test`、`中英混合离线识别 12345`），剥离进程 `PATH` 中全部全局 CUDA/cuDNN 目录后启动隔离 Worker（`python.exe -I -X utf8`）：

| 指标 | 实测值 |
| :--- | :--- |
| 隔离环境创建耗时（命中 `uv` 缓存） | `0.75 s` |
| `nvidia/*/bin` 注册 + `onnxruntime.preload_dlls()` 耗时 | `487.32 ms` |
| Windows Error 126 / cuDNN 静默 CPU 回退 | **`0` / `false`** |
| `text_det` / `text_cls` / `text_rec` 实际激活 Provider | 三阶段均为 **`['CUDAExecutionProvider', 'CPUExecutionProvider']`** |
| 首次冷推理（含懒加载 PP-OCRv5 模型与 cuDNN 图编译） | `3003.01 ms` |
| 热态单图 GPU 推理耗时（RTX 4070 SUPER） | **`128.09 ms`**（对比静默 CPU 回退 `873.42 ms`） |
| 识别文本与置信度 | `['Wield 本地效率坞 2026', 'CUDA OCR GPU Test', '中英混合离线识别12345']`（`0.9801 / 0.9581 / 0.9972`，词元准确率 **`100%`**） |
| 子进程退出后残留孤儿进程数 | **`0`** |

> [!NOTE]
> `RapidOCR 3.10.0` 默认配置已切至 `PP-OCRv6 small` 且采用首次调用懒加载；Wield 业务层调用 `RapidOCR` 时需显式指定 `OCRVersion.PPOCRV5`、`ModelType.MOBILE` 与 `EngineConfig.onnxruntime.cuda_ep_cfg.arena_extend_strategy = "kSameAsRequested"`。

<a id="verification-c"></a>
## 5. 验证 C：按需官方 FFmpeg、3 代 NVENC 探针与 ASS `cwd` 短挂载硬压

### 5.1 按需官方源获取与 1 帧真机编码探针

探针检查 Git 忽略目录 `.tools/poc4-ffmpeg/`，缺失时直连官方 `gyan.dev` Release（备用官方 `BtbN` Release）按需流式下载并仅提取静态 `ffmpeg.exe` 与 `ffprobe.exe`（不写系统 `PATH`、不入库、零 `PyAV` 同进程链接）。实测版本为 **`FFmpeg 9.1-essentials_build-www.gyan.dev`**。

使用 `ffmpeg -f lavfi -i color=c=black:s=256x256:d=0.1 -frames:v 1 -c:v <enc> -f null -` 在 RTX 4070 SUPER 上执行 4 项 1 帧真机硬编探针：

| 候选编码器 / 位深 | 支持状态 | 实测探测耗时 | 备注 |
| :--- | :---: | :---: | :--- |
| `h264_nvenc`（8-bit） | **SUPPORTED** | `291.66 ms` | H.264 硬件编码可用 |
| `hevc_nvenc`（8-bit） | **SUPPORTED** | `321.44 ms` | HEVC 硬件编码可用 |
| `hevc_nvenc`（10-bit `p010le`） | **SUPPORTED** | `360.78 ms` | 10-bit 硬件编码可用 |
| `av1_nvenc`（RTX 40 原生 AV1） | **SUPPORTED** | `292.57 ms` | Ada Lovelace 原生 AV1 硬编可用 |

### 5.2 中文/空格/方括号路径 ASS 硬压与像素差异验证

在临时目录构造含中文、空格与方括号的极端路径（`测试 视频 [Wield]/测试 源片 [Wield].mp4` 与 `测试 视频 [Wield]/测试 字幕 [1].ass`），通过 `staged_ass_mount` 以同卷硬链接（跨卷自动回退拷贝）在隔离临时 `cwd` 下挂载短 ASCII 文件 `sub.ass`，配合 `FONTCONFIG_FILE` 指向托管 `fonts.conf`（同时涵盖 `%SystemRoot%\Fonts`、`%LOCALAPPDATA%\Microsoft\Windows\Fonts` 与持久化 `<cachedir>`），执行黄金参数 `hevc_nvenc -rc vbr -cq 23 -b:v 0 -preset p5 -pix_fmt yuv420p -tag:v hvc1`：

- **退出码与耗时**：`returncode = 0`，2 秒 `1280×720@30fps` 合成视频含特效中英 ASS 硬压总耗时 **`456.60 ms`**，产物大小 `1,334,030 bytes`（`1.27 MiB`）。
- **`ffprobe` 流元数据核验**：`codec_name = "hevc"`、`codec_tag_string = "hvc1"`、`width = 1280`、`height = 720`、`nb_frames = 60`、`duration = 2.000000s`。
- **字幕真实渲染校验**：抽帧 `t=1.0s` 对比源片与压制成品的底部字幕区（`y >= 500`）平均 RGB 绝对差值为 **`12.2884`**（显著大于零，证明中英 ASS 字幕已真实烧录至视频像素）。
- **清理确认**：上下文退出后临时短挂载目录已 100% 删除（`staged_cwd_cleaned = true`）。

<a id="verification-d"></a>
## 6. 验证 D：瘦核心体积实测与 LGPLv3 合规审计（`<=115MB`）

探针在临时隔离目录组装了**完整 MVP-1 瘦核心分发树**，包含：`python-build-standalone` CPython `3.12.16`、官方单文件 `uv.exe`（`0.13.7`）、`PySide6-Essentials 6.12.1` + `shiboken6 6.12.1`、15 项 MVP-1 运行期核心依赖（`fastapi`/`uvicorn`/`httpx`/`pydantic`/`platformdirs`/`markdown-it-py`/`Pygments`/`tomlkit`/`keyring`/`cryptography`/`mss`/`comtypes`/`psutil`/`filelock`/`watchfiles`）、Wield 三包源码（`wield-sdk`/`wield-gateway`/`wield-app`）以及根目录 [LICENSE](../../LICENSE) 与 [THIRD-PARTY-NOTICES.txt](../../THIRD-PARTY-NOTICES.txt)。

### 6.1 LGPLv3 合规瘦身明细与 SHA-256 零修改自证

遵循[来源与安全：MIT 许可红黄绿防线](../dev-rules/sources-and-safety.md#license-boundary)，瘦身仅删除独立未用 Qt 模块（`Qt6Quick*`/`Qt6Qml*`/`Qt6Labs*`/`Qt6Lottie*`/`Qt6Designer*`/`Qt6Help*`/`Qt6Sql*`/`Qt6Test*`/`Qt6DBus*`/`Qt6Concurrent*`/`Qt6UiTools*`/`Qt6Xml*`/`Qt6PrintSupport*`/`Qt6OpenGL*`/`opengl32sw.dll`）、QML/设计器/虚拟键盘等未用插件目录、开发期工具（`*.exe`/`*.pyi`/`*.lib`/`metatypes`/`include`/`typesystems`）以及非中英 `.qm` 翻译文件，**绝不修改任何保留的 Qt DLL 二进制**，完整维持标准 `site-packages` 动态加载目录结构：

| 组成模块 | 裁剪前解压体积 | 裁剪后解压体积 | 备注 |
| :--- | :---: | :---: | :--- |
| `python-build-standalone`（CPython `3.12.16`） | `51.69 MB` | `51.69 MB` | 保持原样未裁剪（已去 `__pycache__`） |
| `uv.exe`（`0.13.7` win-x64） | `30.33 MB` | `30.33 MB` | Astral 官方单二进制 |
| `PySide6-Essentials 6.12.1` + `shiboken6 6.12.1` | `210.41 MB` | **`62.06 MB`** | 节省 **`148.35 MB`**（删除 `2,410` 个未用文件与 `13` 个未用目录）；**54/54 保留 `.dll`/`.pyd` SHA-256 核验 `0` 修改** |
| 15 项 MVP-1 核心依赖 + Wield 三包 + 法律声明 | `37.48 MB` | `37.48 MB` | 完整包含 `cryptography`/`Pygments`/`comtypes`/`mss`/`psutil`/`watchfiles` 等 |
| **瘦核心解压总计** | **`329.91 MB`** | **`181.56 MB`** | 裁剪后离屏 `-I -X utf8` 冒烟确认 `Qt 6.12.1`、`QtWidgets`、`QtSvg`、`QLocalServer` 与 `windows11` 样式全部正常 |

> [!TIP]
> **额外合规收益**：`PySide6-Essentials 6.12.1` 默认轮子中仍随附未使用的 `Qt6QuickTimeline.dll`、`plugins/platforminputcontexts/qtvirtualkeyboardplugin.dll` 与 `plugins/designer/qwebengineview.dll` 占位插件；经上述纯模块目录裁剪后，这些无关二进制也在打包阶段被彻底清出分发树。

### 6.2 Solid LZMA 与真实 NSIS `3.13` 安装器压缩体积实测

| 打包方式 | 压缩配置 | 实测最终体积 | 红线（`<=115 MB`）余量 | 耗时 |
| :--- | :--- | :---: | :---: | :---: |
| Python stdlib `tar.xz` | Solid LZMA（`FORMAT_XZ`, `preset=6`） | **`47.06 MB`**（`49,347,480 B`） | **`+67.94 MB`** | `87.63 s` |
| **真实 NSIS `3.13` 安装器 `.exe`** | `makensis.exe -WX` + `RequestExecutionLevel user` + `SetCompressor /SOLID lzma` | **`47.14 MB`**（`49,426,181 B`） | **`+67.86 MB`** | `92.46 s` |

两项独立 Solid LZMA 实测结果高度吻合（均约 **`47.1 MB`**），远低于 `115 MB` 量化红线，为后续 MVP-2 新增 `ziamath` + `latex2mathml` 与 V1 薄启动器预留超过 `65 MB` 的充足空间。

<a id="takeaways"></a>
## 7. 面向 MVP-1 / MVP-2 的关键工程沉淀

1. **启动器隔离参数锁定 `-I -X utf8`**：在简体中文 Windows 下，所有经 `app/.venv/Scripts/pythonw.exe` / `python.exe` 启动的 L0/L1/L2 进程统一传 **`-I -X utf8`**（辅以 `PYTHONNOUSERSITE=1` + `PYTHONUTF8=1`），并用同目录临时文件 `flush + os.replace` 完成 `<1ms` 便携 `pyvenv.cfg` 自愈。
2. **隔离 CUDA Worker DLL 初始化铁律**：`envs/ocr-cuda` Worker 启动首行必须先枚举 `site-packages/nvidia/*/bin` 同时注入 `os.add_dll_directory()` 与子进程 `PATH`，再调用 `onnxruntime.preload_dlls()`，并在会话创建后断言首激活 Provider 为 `CUDAExecutionProvider`，彻底杜绝 `cuDNN 9.29+` 子库缺失引发的静默 CPU 降级；CUDA 12 隔离环境需注意 `onnxruntime-gpu >= 1.27` 上游切换 CUDA 13 的版本边界。
3. **FFmpeg 字幕硬压防坑已定型**：`staged_ass_mount`（同卷硬链接 + 跨卷拷贝回退 + `finally` 必清）与 `generate_fonts_conf`（含 `%LOCALAPPDATA%\Microsoft\Windows\Fonts` 与 XML 实体转义）可直接复用至 MVP-2 `media_forge`。
4. **瘦核心 LGPLv3 裁剪清单已验证**：MVP-2 `scripts/package.py` 与 `packaging/nsis/wield.nsi` 可直接复用本探针验证的独立模块删除清单与保留 DLL SHA-256 零修改断言，稳定将免管理员 NSIS `3.13` 安装包控制在 **~50 MB** 级。
