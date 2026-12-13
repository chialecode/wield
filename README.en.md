<div align="center">

<img src="packaging/assets/icon.png" width="96" alt="Wield">

# Wield

### Offline subtitles for local recordings.

**Browse 10,000+ local recordings in one lightweight native window, transcribe Mandarin and Japanese subtitles offline, and click any line to jump straight to that millisecond.**<br>
Pull character names, voice actors, and nicknames from Bangumi so proper nouns stay accurate; download models on demand and reclaim VRAM in one click.<br>
Runs locally on your machine — flip on the privacy lock for zero outbound network bytes, with zero background leftovers on exit.

[![License](https://img.shields.io/badge/license-MIT-111111)](LICENSE) [![CI](https://img.shields.io/github/actions/workflow/status/wield/ci.yml?label=CI&color=111111)](本地工程记录)<br>
![Windows](https://img.shields.io/badge/Windows-0078D4?logo=windows&logoColor=white)

**[Quick Start](#quick-start)** &nbsp;·&nbsp; **[Quick Start Guide (zh-CN)](docs/guides/quick-start.md)** &nbsp;·&nbsp; **[Config Reference (zh-CN)](docs/reference/config-toml.md)** &nbsp;·&nbsp; **[Changelog](CHANGELOG.md)** &nbsp;·&nbsp; **Discussions** &nbsp;·&nbsp; [简体中文](README.md) · **English**

<br>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/wield-subtitle-studio-dark.png">
  <img src="docs/assets/wield-subtitle-studio-light.png" width="900" alt="Wield offline Subtitle Studio main window: recording library on the left, embedded video stage with broadcast-grade bilingual live subtitles in the center, clickable millisecond-seek timeline and hotwords on the right, and status bar with one-click VRAM reclamation at the bottom">
</picture>

</div>

<br>

## Is Wield for You?

When hundreds of local recordings, radio shows, and stream archives pile up, cloud transcription gets expensive and exposes private files — while browser-based apps eat RAM and ad-hoc AI scripts leave GPU memory stuck. Wield brings the entire offline subtitle workflow into one native desktop workbench:

- **Lightweight native desktop feel**: Built with native desktop widgets and zero embedded browser engine, scrolling smoothly even through 10,000+ local media files.
- **11 offline speech engines**: Start right away on CPU with lightweight models or switch to isolated high-accuracy NVIDIA CUDA models, click any timestamp to jump to the millisecond, and search lines across your entire library.
- **Isolated compute with one-click VRAM release**: All speech inference runs in isolated worker processes — clear GPU memory in under two seconds from the status bar, with zero zombie processes left behind on exit.
- **Zero-byte pure-offline privacy lock**: Flip one switch to physically block every outbound network byte at the transport layer so recordings, glossaries, and models never leave your disk.

If you regularly organize Mandarin or Japanese recordings, voice-actor radio, or livestream archives and want transcription, glossaries, playback, and search in one calm local app, Wield is for you. If you only need an instant global command launcher or prefer uploading clips to an online subtitle website, other tools will be simpler.

Available on Windows 10/11 x64 (NVIDIA GPU recommended; smooth CPU fallback supported; under active development with no public release yet).

## Quick Start

**1 · Fetch and launch.** Clone the repository and launch the desktop workbench from source:

```powershell
python -B scripts/fetch_uv.py       # fetch verified uv if not installed
uv sync --locked                    # sync locked dependencies
uv run wield --gui                  # launch the native desktop workbench
```

<sub>Requires Windows 10/11 x64 and Python `3.12` (`fetch_uv.py` verifies and fetches pinned uv `0.13.7`). Source runs isolate all data under `.local/wield-dev/` and never touch production data; drop an empty `.wield-portable` file beside the app for portable mode. To build and install a local dev installer, run `python -B scripts/package.py --install` — uninstalling preserves your data and model directories. See the [Quick Start Guide (zh-CN)](docs/guides/quick-start.md) for full setup instructions.</sub>

**2 · Install a curated suite.** Open **Models & Components** on the left, pick a curated suite for your hardware (lightweight CPU or high-accuracy GPU), and download speech models, `mpv`, and `ffmpeg` directly from official sources.

**3 · Add a recording folder and transcribe.** Switch back to **Subtitle Studio**, add your local media folder, pick any recording, and start transcription — lines stream straight into the timeline so you can click and jump to the exact millisecond.

## Features

### Offline Subtitle Studio

Purpose-built for large local audio and video archives: browse 10,000+ `.mp4`, `.ts`, `.flv`, `.mkv`, `.mov`, and audio files without stutter, play them in an embedded `mpv` stage with broadcast-grade picture-anchored bilingual subtitles, and stream every recognized segment into instant full-text search.

| | |
| :-- | :-- |
| **Lightweight CPU engines** | 9 built-in offline CPU speech engines (SenseVoice, Paraformer, FireRedASR2, FunASR-Nano, Qwen3-ASR, Whisper, and more) paired with voice-activity segmentation for long recordings without a GPU |
| **High-accuracy GPU engines** | Optional isolated PyTorch CUDA slot supporting Qwen3-ASR-1.7B (with hotword injection and forced alignment) and Anime-Whisper — 100% offline inference |
| **Broadcast subtitles & seek** | Embedded `mpv` playback with picture-anchored bilingual overlays, playback-speed controls, shortcuts, and millisecond click-to-seek timestamps |
| **Search & export** | Full-text search across every recording in your library, plus one-click export to UTF-8 SRT and timestamped TXT |

### Glossary and Model Hub

Paste a Bangumi link or search keyword to extract work titles, characters, voice actors (including nicknames), and staff into one structured glossary — merge duplicates across entries, bind terms directly as speech-recognition hotwords, or copy a ready-to-use prompt for LLM polishing. In the Model Hub, choose from three curated suites downloaded directly from official sources with resumable transfers, mandatory SHA-256 verification, and custom storage paths on any drive.

<table>
<tr>
<td width="50%">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/wield-glossary-hub-dark.png">
  <img src="docs/assets/wield-glossary-hub-light.png" alt="Wield Glossary Hub showing four-layer Bangumi proper-noun editing alongside a live LLM prompt preview">
</picture>
</td>
<td width="50%">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/wield-model-hub-dark.png">
  <img src="docs/assets/wield-model-hub-light.png" alt="Wield Model Hub showing curated Subtitle Studio suites, official download sources, and SHA-256 verification details">
</picture>
</td>
</tr>
</table>

### Task Queue and Offline Privacy Lock

Batch transcription and model downloads run through one unified queue where you can pause, resume, reorder, or clear orphan caches — and reclaim GPU memory from the status bar as soon as a job finishes. When working on sensitive recordings, toggle the Pure-Offline Privacy Lock: the top and bottom bars switch to teal, and every non-loopback network request is blocked at the transport layer.

<table>
<tr>
<td width="50%">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/wield-task-queue-dark.png">
  <img src="docs/assets/wield-task-queue-light.png" alt="Wield Unified Task Queue showing live speech transcription and model download progress, reorderable waiting items, and completed history">
</picture>
</td>
<td width="50%">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/wield-settings-privacy-dark.png">
  <img src="docs/assets/wield-settings-privacy-light.png" alt="Wield Settings network and proxy page displaying the teal active Pure-Offline Privacy Lock banner, manual proxy settings, and bypass rules">
</picture>
</td>
</tr>
</table>

| | |
| :-- | :-- |
| **Unified background queue** | Manage batch transcription and asset downloads in one view with lossless pause, resume, priority reordering, and queue cleanup |
| **One-click VRAM release** | Heavy inference runs completely separate from the UI; click the status bar to clear GPU memory in under two seconds with zero leftovers on exit |
| **Pure-offline privacy lock** | Overrides proxy settings and blocks model downloads, Bangumi lookups, and all external traffic at the transport layer with 0 bytes outbound |
| **Flexible outbound proxy** | When online, choose system proxy, direct connection, or manual HTTP / SOCKS5 proxy with bypass rules and built-in connectivity testing |

### Also

- **Native light and dark themes**: Flicker-free light, dark, and follow-system themes with cleanly organized settings pages and crisp typography.
- **Portable mode and channel isolation**: Drop `.wield-portable` beside the app to keep data and config self-contained; dev and release channels stay strictly separate.
- **Permissive core and isolated tools**: First-party code and core dependencies stick to permissive open-source licenses, while external playback and media tools run as isolated subprocesses on demand.
- **Non-system-drive model storage**: Point large offline model weights to any secondary drive and configure custom official-compatible download endpoints.

In progress: two-stage Japanese subtitle polishing and bilingual translation using your glossaries (via cloud APIs or local Ollama / LM Studio) is wrapping up, followed by a native LLM workbench, HiDPI screenshot pinning, offline OCR, media transcoding, and macOS support — see the [Roadmap (zh-CN)](docs/delivery/roadmap.md#stages).

## Documentation

| | |
| :-- | :-- |
| **[Quick Start & Install Guide (zh-CN)](docs/guides/quick-start.md)** | Running from source, local installer packaging, and curated model suites |
| **[Subtitle Studio Guide (zh-CN)](docs/guides/subtitle-studio.md)** | Shortcuts, 11 ASR engines, bilingual captions, [Bangumi Glossary (zh-CN)](docs/guides/glossary-and-bangumi.md), and [Offline Privacy Lock & Proxy (zh-CN)](docs/guides/offline-and-proxy.md) |
| **[CLI & Channels Reference (zh-CN)](docs/reference/cli-and-channels.md)** | Launch flags, channel isolation, [Config Reference (zh-CN)](docs/reference/config-toml.md), and [Local Gateway API (zh-CN)](docs/reference/gateway-api.md) |
| **[Documentation Index (zh-CN)](docs/README.md)** | Full index of user guides, product requirements, research notes, and decision records |
| **[System Architecture (zh-CN)](docs/design/architecture.md)** | Process-isolation architecture, module manifest, and [Contributing Guide](CONTRIBUTING.md) |

## Privacy and Data

Wield keeps your recording index, glossaries, transcripts, and offline models locally on your own disk by default (with optional `.wield-portable` mode and strict separation between dev and release channels) and embeds zero telemetry. Turning on the Pure-Offline Privacy Lock blocks every non-loopback outbound request at the transport layer with 0 bytes sent, overriding any configured proxy; proxy credentials and addresses are redacted in UI and logs. To report a security issue privately, see [`SECURITY.md`](SECURITY.md).

## Community and License

For questions, feedback, or roadmap ideas, head to **GitHub Discussions**; collaborators should review [`CONTRIBUTING.md`](CONTRIBUTING.md) before opening a PR.

First-party source code and documentation are licensed under **[MIT](LICENSE)**; third-party notices and compliance attributions are listed in [`THIRD-PARTY-NOTICES.txt`](THIRD-PARTY-NOTICES.txt).
