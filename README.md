<div align="center">

<img src="packaging/assets/icon.png" width="96" alt="Wield">

# Wield

### 本地录播，离线生字幕。

**把上万条本地录播放进一个轻量原生窗口，离线转写中日语字幕，点哪句就跳到哪一毫秒。**<br>
配好 Bangumi 专有名词术语库，角色名、声优和爱称不再听错；模型按需下载，跑完一键清显存。<br>
纯本地运行，打开隐私锁后零字节联网，退出不留任何后台残留。

[![License](https://img.shields.io/badge/license-MIT-111111)](LICENSE) [![CI](https://img.shields.io/github/actions/workflow/status/wield/ci.yml?label=CI&color=111111)](本地工程记录)<br>
![Windows](https://img.shields.io/badge/Windows-0078D4?logo=windows&logoColor=white)

**[快速开始](#快速开始)** &nbsp;·&nbsp; **[使用指南](docs/guides/quick-start.md)** &nbsp;·&nbsp; **[配置与接口参考](docs/reference/config-toml.md)** &nbsp;·&nbsp; **[更新日志](CHANGELOG.md)** &nbsp;·&nbsp; **讨论区** &nbsp;·&nbsp; **简体中文** · [English](README.en.md)

<br>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/wield-subtitle-studio-dark.png">
  <img src="docs/assets/wield-subtitle-studio-light.png" width="900" alt="Wield 离线字幕工坊桌面主界面：左侧为录播目录列表，中间为内嵌视频舞台与广电级双语实时字幕，右侧为可点击毫秒跳转的时间轴与热词控制栏，底部为状态与一键清显存栏">
</picture>

</div>

<br>

## Wield 适合你吗？

本地攒了成百上千场录播、电台和回放，传到在线网站转字幕既费钱又怕隐私外泄；用浏览器套壳应用太吃内存，自己折腾本地 AI 脚本又经常把显存占死。Wield 把整套离线字幕工作流收进一个原生桌面工作台：

- **轻量原生桌面体验**：纯原生桌面界面，不嵌任何浏览器内核，面对上万条本地音视频文件照样流畅浏览。
- **11 种离线语音引擎**：无独显可以用轻量 CPU 模型开箱即用，有 NVIDIA 显卡可以切换隔离高精度模型，点时间轴毫秒跳转，还能跨全部录播全文检索台词。
- **独立算力隔离，一键释放显存**：所有语音推理都在独立进程里运行，点一下状态栏就能在不到两秒内清空显存，关闭窗口零残留。
- **零字节纯离线隐私锁**：一键开启后在传输层物理切断一切外网连接，录播、术语和模型全部留在你自己的硬盘里。

如果你经常整理中/日文录播、声优电台或直播回放，想在一套顺手的本地应用里搞定转写、术语、播放和检索，它适合你。如果你只需要一个随叫随到的全局快捷搜索启动器，或者习惯直接把素材传给在线字幕网站，其他工具会更轻便。

支持 Windows 10/11 x64（推荐 NVIDIA 独显，无独显也可平滑回退 CPU 运行；目前处于积极开发期，首个正式版尚未发布）。

## 快速开始

**1 · 获取并启动。** 克隆仓库并从源码启动桌面工作台：

```powershell
python -B scripts/fetch_uv.py       # 本机未装 uv 时，自动获取校验版 uv
uv sync --locked                    # 同步锁定依赖
uv run wield --gui                  # 启动原生桌面工作台
```

<sub>需要 Windows 10/11 x64 与 Python `3.12`（`fetch_uv.py` 自动校验并获取锁定的 uv `0.13.7`）。源码运行默认将数据隔离在 `.local/wield-dev/`，不会触碰正式数据；在程序同级放置空文件 `.wield-portable` 可启用绿色便携模式。如需在本地构建并安装开发版安装包，运行 `python -B scripts/package.py --install`，卸载默认保留你的数据与模型目录。完整安装与首次配装流程见[快速上手指南](docs/guides/quick-start.md)。</sub>

**2 · 安装推荐套件。** 打开左侧「模型与组件」，按你的硬件选一套推荐方案（轻量 CPU 或高精度显卡），自动从官方源下载语音模型、`mpv` 播放器与 `ffmpeg`。

**3 · 添加录播目录，开始转写。** 切回「字幕工坊」添加本地文件夹，选中任意录播点击开始识别，字幕会随识别实时流式落盘并支持点击任意一句毫秒跳转。

## 功能

### 离线字幕工坊

专为海量本地音视频归档打磨：支持 `.mp4`、`.ts`、`.flv`、`.mkv`、`.mov` 与常见音频目录虚拟化浏览，内置独立的 `mpv` 播放舞台，按广电级画面锚定规范实时叠加中/日双语字幕。所有识别任务在独立算力进程中逐段流式回传，边听边搜。

| | |
| :-- | :-- |
| **轻量 CPU 引擎** | 内置 9 种轻量离线语音模型（SenseVoice、Paraformer、FireRedASR2、FunASR-Nano、Qwen3-ASR、Whisper 等），搭配语音端点切分，无独显也能稳定跑长录播 |
| **高精度显卡引擎** | 可选安装独立 PyTorch CUDA 槽位，支持 Qwen3-ASR-1.7B（支持热词注入与强制对齐）及 Anime-Whisper，全程纯离线推理 |
| **画面锚定与跳转** | 独立进程内嵌 `mpv` 播放，实时渲染广电级双语字幕，支持倍速、快捷键与点击任意字幕行毫秒级精准跳转 |
| **全文检索与导出** | 跨全部录播秒搜台词关键词，支持一键导出 UTF-8 SRT 与带时间戳的 TXT 文本 |

### 术语库与模型中心

贴入一个 Bangumi 链接或关键词，一键提取作品名、角色、声优及爱称和制作人员，多条目智能去重合并，既可以直接作为语音识别热词提升准确率，也能一键复制成 Prompt 交给大模型润色翻译。在模型中心里，你可以按场景选用三套推荐套件，所有模型与工具均从官方源直连下载，支持断点续传与 SHA-256 强制校验，并可集中存放在非系统盘。

<table>
<tr>
<td width="50%">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/wield-glossary-hub-dark.png">
  <img src="docs/assets/wield-glossary-hub-light.png" alt="Wield 术语库：Bangumi 四层专有名词表格编辑与右侧实时 Prompt 预览">
</picture>
</td>
<td width="50%">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/wield-model-hub-dark.png">
  <img src="docs/assets/wield-model-hub-light.png" alt="Wield 模型与组件中心：字幕工坊推荐套件、官方下载源与 SHA-256 校验详情">
</picture>
</td>
</tr>
</table>

### 任务队列与纯离线隐私锁

批量转写和模型下载统一收进一个后台队列，随时暂停、恢复、调整顺序或清理残余缓存；识别完点一下底部状态栏就能立刻释放显存。处理敏感素材时一键打开纯离线隐私锁，顶栏与底栏同步亮起青色标识，所有非本机网络请求都会在传输层被彻底阻断。

<table>
<tr>
<td width="50%">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/wield-task-queue-dark.png">
  <img src="docs/assets/wield-task-queue-light.png" alt="Wield 统一任务队列：实时语音转写与模型下载进度、等待队列重排与完成记录">
</picture>
</td>
<td width="50%">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/wield-settings-privacy-dark.png">
  <img src="docs/assets/wield-settings-privacy-light.png" alt="Wield 设置中心网络与代理页：激活纯离线隐私锁后的青色标识、手动代理与绕过规则">
</picture>
</td>
</tr>
</table>

| | |
| :-- | :-- |
| **统一后台队列** | 集中管理批量语音转写与模型下载，支持无损暂停、恢复、置顶重排与一键清空等待队列 |
| **一键释放显存** | 推理算力与主界面完全隔离，点击状态栏在不到两秒内回收全部显存，程序退出不留后台残留进程 |
| **纯离线隐私锁** | 开启后优先级高于代理设置，从传输层彻底拦截模型下载、Bangumi 查询等全部外网流量，做到 0 字节外发 |
| **可控出站代理** | 未锁定离线时支持跟随系统代理、直连或手动 HTTP / SOCKS5 代理，内置绕过列表与一键连通性测试 |

### 还有

- **深浅双主题与原生观感**：支持浅色、深色与跟随系统主题无闪烁切换，提供清爽分组设置页与完整中文排印细节。
- **绿色便携与双通道隔离**：放置 `.wield-portable` 即可把数据和配置收在程序同目录；开发版与正式版各自独立，绝不互相干扰。
- **宽松许可与组件隔离**：自有源码与核心依赖严格保持宽松开源许可，播放器与转码工具按需以独立外部子进程运行。
- **非系统盘模型存储**：支持把体积较大的离线模型统一存放到非系统盘，也支持自定义官方兼容下载源地址。

开发中：结合术语表的两阶段日文润色与双语字幕翻译（支持云端及本机 Ollama / LM Studio）正在收尾，后续将陆续推出原生大模型工作台、高分屏截屏贴图、离线划词 OCR、音视频转码与 macOS 适配，详见[路线图](docs/delivery/roadmap.md#stages)。

## 文档

| | |
| :-- | :-- |
| **[快速上手与安装指南](docs/guides/quick-start.md)** | 源码启动、本地打包安装与三套推荐模型套件说明 |
| **[字幕工坊与术语库指南](docs/guides/subtitle-studio.md)** | 快捷键、11 种语音引擎、双语字幕、[Bangumi 术语库](docs/guides/glossary-and-bangumi.md)与[离线隐私锁和代理](docs/guides/offline-and-proxy.md) |
| **[命令、配置与本地接口参考](docs/reference/cli-and-channels.md)** | 启动参数、渠道隔离、[配置文件参考](docs/reference/config-toml.md)与[本地网关接口](docs/reference/gateway-api.md) |
| **[文档总索引](docs/README.md)** | 全部使用指南、产品需求、技术研究与决策记录导航 |
| **[架构设计与参与贡献](docs/design/architecture.md)** | 进程隔离架构、模块清单与[贡献指南](CONTRIBUTING.md) |

## 隐私与数据

Wield 默认把你的录播索引、术语库、字幕记录与离线模型全部保存在本机磁盘（支持通过 `.wield-portable` 放入便携目录，且开发版与正式版数据严格隔离），应用内零遥测。打开纯离线隐私锁后，所有非本机回环的网络请求会在传输层以 0 字节拦截，连已配置的代理也会被直接覆盖；代理配置在界面与日志中自动脱敏。如发现安全隐患，请通过 [`SECURITY.md`](SECURITY.md) 私密上报。

## 社区与许可证

有问题、建议或想一起讨论路线图，欢迎前往 **GitHub Discussions**；协作者提交前请先阅读 [`CONTRIBUTING.md`](CONTRIBUTING.md)。

本项目自有源码与文档基于 **[MIT](LICENSE)** 许可证发布；第三方依赖许可与合规声明见 [`THIRD-PARTY-NOTICES.txt`](THIRD-PARTY-NOTICES.txt)。
