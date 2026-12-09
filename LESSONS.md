# 教训

开发中踩过、值得后来者避开的坑。每条固定四要素：**规则** → 原因 → 证据（PR 号或日期）→ 出现次数。出现 3 次的教训提升进[开发规则](docs/dev-rules/workflow.md#lessons)、[工程规则](docs/dev-rules/engineering.md)或 [AGENTS](AGENTS.md)，并从本文删除。对其他仓库也适用的通用教训，去目标仓库开 `chore` issue 分享，不在本文提及外部仓库名。

## 本机环境与工具链

- **规则**：Windows 下使用 `python.exe` / `pythonw.exe -I` 隔离模式启动 L0/L1/L2 或子进程 Worker 时，必须显式附加 `-X utf8`（同时继续设置 `PYTHONUTF8=1` 与 `PYTHONNOUSERSITE=1` 惠及未带 `-I` 的子进程）。
  - **原因**：CPython `-I` 隐含 `-E` 会忽略包括 `PYTHONUTF8=1` 在内的全部 `PYTHON*` 环境变量，在简体中文 Windows 下静默回落至默认 `cp936`（GBK）编码，导致中文路径、配置文件或子进程输出触发编码错误。
  - **证据**：PR #13（[POC-4 报告](docs/research/2026-12-06-poc-4-portable-ocr-ffmpeg-nvenc.md#verification-a)）
  - **出现次数**：1

## CI 与质量门禁

- **规则**：多 worktree 并行开发时，必须将每个 linked worktree 放入独立父目录（`<slot>/wield`），禁止将多个 worktree 直接平铺在同一父目录下。
  - **原因**：[check_docs.py](scripts/check_docs.py) 的公开内容卫生检查会动态扫描仓库父目录中的同级 `.git` 目录名作为禁提同级仓列表；若多个并行 worktree 位于同一父目录，各 worktree 目录名会被误判为同级仓并引发门禁误报。
  - **证据**：2026-12-06
  - **出现次数**：1

## 打包、安装与桌面平台

- **规则**：`ziamath` 输出 SVG 供 Qt 6.12 `QSvgRenderer` 渲染前，必须在初始化时强制锁定 `ziamath.config.svg2 = False`。
  - **原因**：默认 `ziamath.config.svg2 = True` 会生成 SVG 2 `<symbol>` 与无命名空间 `<use href>` 复用字形；Qt 6.12 `QtSvg` 对此返回 `isValid() == True` 却实际渲染 `0` 个可见像素，导致公式完全隐形无任何报错；设为 `False` 后改输出 SVG 1.1 `<path>` 即可正常锐利渲染。
  - **证据**：PR #14（[POC-2 报告](docs/research/2026-12-06-poc-2-streaming-markdown-ziamath.md#verification-b)）
  - **出现次数**：1
- **规则**：NSIS `3.13` 脚本中凡循环调用 `FileRead` 直至 EOF 的辅助函数（如读写 `pyvenv.cfg` 或通道标记文件），返回前必须显式执行 `ClearErrors`，并避免将安装包命名为裸 `setup.exe`（规避 `-WX` 下的 warning 9000）。
  - **原因**：NSIS `FileRead` 到达文件尾时会主动置位全局粘滞错误标志；若辅助函数未在 EOF 后清理该标志，调用方紧随其后的 `IfErrors` 写失败保护（如退出码 `8`）会被误触发导致正常安装静默中止。
  - **证据**：2026-12-06（Issue #28 隔离安装演练实测）
  - **出现次数**：1
- **规则**：当已有未合并 PR 升级了本机 `wield-dev` 通道的 `workspace.db` schema 版本时，严禁将基于更低 schema 版本的独立分支安装包覆盖安装到同一通道；同时 `lifecycle.py` 延迟初始化 `WieldDesktopShell` 必须捕获异常写入 `app.log` 并在非安静模式下弹出原生错误提示。
  - **原因**：Windows GUI 子系统（`pythonw`）下在 Qt 槽函数中抛出的未捕获异常会被静默吞掉；当 `workspace.db` 已升至 v2 而覆盖安装 v1 分支时，`SchemaMigrationError` 会静默阻断窗口打开，导致用户只能看到“点击无反应”。
  - **证据**：PR #64 / Issue #63（2026-12-08）
  - **出现次数**：1
- **规则**：向 `QSvgRenderer` / `make_tinted_icon()` 传入 SVG 描边颜色时只使用 SVG 1.1 合法的 `rgb(r, g, b)` 或标准颜色名（严禁 CSS3 `rgba(...)`），且需要与视频视口精准对齐宽度的顶级浮动 `Qt.Tool` 浮层必须在根布局设置 `QLayout.SizeConstraint.SetNoConstraint` 并基于实时控件宽做渐进收敛。
  - **原因**：Qt 6.12 `QSvgRenderer` 解析 SVG 1.1 时会静默丢弃 `stroke="rgba(...)"` 导致按钮图标渲染 `0` 像素隐形；顶级 `Qt.Tool` 默认 `SetDefaultConstraint` 会被 `QHBoxLayout` 最小宽度钳住而在窄视口下向右溢出越界。
  - **证据**：PR #70 / Issue #69（2026-12-10）
  - **出现次数**：1

## 网关、显存与多进程

- **规则**：隔离 `envs/ocr-cuda` Worker 在 CUDA 12 下必须锁定 `onnxruntime-gpu[cuda,cudnn]==1.26.0`（配 `nvidia-cublas-cu12~=12.0`），且启动首行须先将 `site-packages/nvidia/*/bin` 同时加入 `os.add_dll_directory()` 与子进程 `PATH` 后再调用 `onnxruntime.preload_dlls()`。
  - **原因**：PyPI `onnxruntime-gpu >= 1.27` 的 `[cuda,cudnn]` extra 已切至 CUDA 13，与 CUDA 12 轮子混装易触发 `LoadLibrary Error 126`；此外 `nvidia-cudnn-cu12 9.29.0` 新增延迟加载子库 `cudnn_engines_tensor_ir64_9.dll` 未被 `preload_dlls()` 覆盖，未先注册 `nvidia/*/bin` 会在首个卷积节点静默回退 `CPUExecutionProvider`，导致推理降速 `6.8×`（`128.09 ms` → `873.42 ms`）。
  - **证据**：PR #13（[POC-4 报告](docs/research/2026-12-06-poc-4-portable-ocr-ffmpeg-nvenc.md#verification-b)）
  - **出现次数**：1
- **规则**：Windows 上在隔离 PyTorch CUDA Worker 中通过 `transformers 5.x` 本地加载权重时，必须在子进程环境与加载前强制写入 `HF_HUB_OFFLINE=1`、`TRANSFORMERS_OFFLINE=1`、`USE_KERNELS=0`，并对所有 `from_pretrained(...)` 显式传入 `local_files_only=True` 与 `use_kernels=False`。
  - **原因**：`transformers 5.x` 即使传入 `local_files_only=True`，默认仍会经由 `kernels` 尝试隐式查询 Hugging Face Hub 并导入在 Windows 上不存在官方轮子的 `triton`，导致本地已完整下载的模型抛出 `No module named 'triton'` 并触发意外出站请求。
  - **证据**：PR #51 / Issue #52（[Qwen3-ASR 调研报告](docs/research/2026-12-07-qwen3-asr-1-7b-torch-cuda.md#windows-kernels-offline-smoke)）
  - **出现次数**：1
