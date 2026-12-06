# Wield 审查口径

人工与 AI 审查者共用。审查者必须不是作者：用干净上下文的子代理，或交给另一个 Agent / 人。审查时先按 [AGENTS](AGENTS.md) 找到本次改动适用的规则，再结合完整代码、契约、需求正本与验证证据做判断；只审不改，不能只看局部 diff 或凭个人偏好下结论。流程见[开发流程](docs/dev-rules/workflow.md#change-loop)。

## 审查顺序

1. **安全、纯离线隐私锁与密钥隔离**：
   - 全局纯离线隐私锁开启时，是否在 `OfflineGuardedTransport` 传输层硬阻断一切非回环出站流量，且本机 `httpx` 客户端强制 `trust_env=False` 防止代理击穿；
   - 密钥是否严格采用 `keyring`（32 字节主密钥）+ AES-256-GCM `vault.enc` 信封加密并按 `wield` / `wield-dev` 通道隔离，且未泄露进明文配置、日志、错误回显、崩溃快照或 Git；
   - 网关默认是否仅监听 `127.0.0.1`、开启 LAN/CORS 时是否强制 Bearer 虚拟 Key 与预算限额、`wield://` URI 与右键入口是否禁用 `shell=True` 且仅允许预填输入、剪贴板监听是否跳过密码管理器隐私格式；
   - 是否遵守指令来源安全红线与公开卫生红线（零密钥/DB/盘符绝对路径/本机用户名/参考或同级项目名）。
2. **MIT 许可与依赖黑名单**：
   - 变更涉及新增或调整依赖时，是否完成[开源选型六维查证](docs/dev-rules/sources-and-safety.md#oss-policy)并遵循默认官方源直连（无内置镜像预设）；
   - 是否严守 [MIT 许可红黄绿防线](docs/design/architecture.md#compliance)：零 GPL/AGPL 强传染库，未命中包名黑名单（`av`、`faster-whisper`、`PyMuPDF`、`fitz`、`pymupdf4llm`、`translators`、`litellm`、`PyQt6`、`PySide6-Fluent-Widgets`、`PySide6-Addons`、`PySide6-WebEngine`）；
   - `PySide6-Essentials`（LGPLv3）及隔离环境弱著佐权依赖是否保持标准 `site-packages` 动态可替换且未修改保留的 Qt DLL；独立 `ffmpeg` 是否维持按需外部下载 + 子进程隔离；随包 [THIRD-PARTY-NOTICES.txt](THIRD-PARTY-NOTICES.txt) 是否同步。
3. **绝对零 WebView 与三包单向 DAG**：
   - 全栈是否物理零 `QtWebEngine`/`QtWebView`/`WebView2`/`pywebview`；
   - 依赖方向是否严守三包单向 DAG（`wield-sdk` 零 Qt/FastAPI/重库；`wield-gateway` 严禁 `import PySide6`；`wield-app` 业务层严禁绕过 `platform` 直调原生 API；`tools/*` 彼此禁横向直导）；
   - 静态只读 `ToolManifest` 是否维持官方固定 7 大产品能力 / 8 个静态 `tool_id` 清单，未向设置页泄放自定义独立清单开关。
4. **多进程隔离、Job Object 与显存确定性释放**：
   - L1 网关控制面是否保持零 CUDA Context（严禁 `import torch`/`onnxruntime`），全部本地模型权重是否经 L1 单核仲裁并下沉至带独立 Per-Slot Windows Job Object（`CREATE_SUSPENDED → AssignProcessToJobObject(KILL_ON_JOB_CLOSE) → ResumeThread`）的子进程槽位；
   - L0 是否避免将 L1 绑入自身 Job Object；L2 重任务进程舱是否严禁跨进程 `HWND` 强嵌主 Dock 且关窗即彻底退出释放内存；
   - SQLite 是否坚持单写主分库 WAL + `BEGIN IMMEDIATE` + `busy_timeout=5000`，控制面 `QLocalServer` 是否设 `UserAccessOption` 且禁用 `pickle`。
5. **HiDPI 桌面平台边界与安装通道**：
   - 截图与无边框窗口是否遵守 `PerMonitorV2` + `PassThrough` + 每屏独立预热 Overlay 物理像素零偏移、`WM_NCCALCSIZE` 最大化缩进 `rcWork`、`HTMAXBUTTON` 支持 Snap Layouts、`RegisterHotKey` 豁免 UIPI 与三点一致 `AppUserModelID`；
   - `wield` / `wield-dev` / `wield-dev-test` 全小写双通道路径、卸载项 `io.github.chialecode.wield[-dev]` 与 NSIS 3.13 静默安装写入失败退出码 `8` 约束是否完整落实。
6. **文档同步、两级门禁与风险分级**：
   - 关联 issue、需求（`FR-*`/`NFR-*`）、验收场景（`AC-*`）、[有效决定](docs/decisions.md)与技术设计正本是否同步，规划内容没有写成既成事实；
   - 两级门禁与安静回环测试证据（命令 / 退出码 / 产物摘要）是否匹配当前代码，`not-run` 项是否如实标注；
   - 是否触及[高风险清单](docs/dev-rules/workflow.md#high-risk)而未加 `risk:high` 标签。

## 严重度

| 标记 | 判断 | 处理 |
| --- | --- | --- |
| P0 | 纯离线隐私锁被击穿、密钥或 `vault.enc` 泄露、引入 GPL/AGPL 强传染或黑名单依赖、引入 WebView、双通道串写污染正式版数据、显存僵尸进程无法释放、命令或 URI 注入漏洞 | 阻止合并，立即修复 |
| P1 | 破坏三包单向 DAG 或 L1 导入 `PySide6`/CUDA、核心功能或错误恢复失效、混合 HiDPI 截屏偏移、SQLite 锁冲突、门禁或验证证据失真 | 阻止合并，本 PR 内修复并复审 |
| P2 | 可复现的局部交互或边界缺陷、会误导后续实现的文档遗漏 | 应在本 PR 修复；确需延期时建 issue 写明触发条件，不得伤及核心安全与数据 |
| 建议 | 代码风格、可选重构、缺乏实测依据的提前优化 | 可讨论，不阻塞合并 |

## 审查结论

结论写在 PR 评论里（Agent 审查以 `Agent：` 开头）：**可合并** 或 **先修复**，再列阻塞问题（文件位置、触发条件、实际结果、影响、修复标准）与至多三条非阻塞建议。未发现问题时写明已审查范围与未覆盖部分（`not-run`）。修复后由同一审查者或新审查者复核阻塞项，不要求全量重审。

审查通过只代表技术审查结论，不等于用户的产品验收；需要用户实机判断的，按[什么时候找用户](docs/dev-rules/workflow.md#user-actions)建 `needs-user` issue。
