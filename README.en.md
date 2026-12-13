<div align="center">

<img src="packaging/assets/icon.png" width="88" alt="Wield">

# Wield

### Zero-WebView, Zero-GPL Local Offline AI Subtitle Studio and Extensible Windows Desktop Dock

**Offline multi-engine speech-to-subtitle transcription, broadcast-grade bilingual caption styling, and a Bangumi proper-noun glossary built for 10,000+ local recording libraries.**<br>
Built as a pure Python 3.12 + `uv` three-package monorepo with native `PySide6-Essentials` Qt Widgets (`Wield` in prose, `WIELD` in window titles and installers).<br>
Zero-CUDA control plane (L1 gateway) + Per-Slot Windows Job Object VRAM arbitration + 0-byte pure-offline privacy lock for strict compute isolation and local data sovereignty.

[![License](https://img.shields.io/badge/license-MIT-111111)](LICENSE) [![CI](https://img.shields.io/github/actions/workflow/status/wield/ci.yml?label=CI&color=111111)](本地工程记录) [![Stack](https://img.shields.io/badge/Python_3.12-PySide6_Essentials-111111)](#architecture) [![Stage](https://img.shields.io/badge/stage-MVP--1-111111)](#available-now-mvp-1-and-planned-roadmap)<br>
![Windows](https://img.shields.io/badge/Windows_10%2F11_x64-0078D4?logo=windows&logoColor=white)

**[Quick Start (zh-CN)](docs/guides/quick-start.md)** &nbsp;·&nbsp; **[Preview](#interface-preview)** &nbsp;·&nbsp; **[Boundaries](#available-now-mvp-1-and-planned-roadmap)** &nbsp;·&nbsp; **[Architecture](#architecture)** &nbsp;·&nbsp; **[Docs Index (zh-CN)](docs/README.md)** &nbsp;·&nbsp; **[Changelog](CHANGELOG.md)** &nbsp;·&nbsp; **[Security](SECURITY.md)** &nbsp;·&nbsp; **Discussions** &nbsp;·&nbsp; [简体中文](README.md) · **English**

<br>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/wield-subtitle-studio-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/wield-subtitle-studio-light.png">
  <img src="docs/assets/wield-subtitle-studio-dark.png" alt="Wield offline Subtitle Studio main window: left virtualized 10,000+ recording directory list, center embedded video stage with GY/T 301/357 picture-anchored bilingual live subtitles, right clickable millisecond-seek timeline and hotword toolbar, and bottom status bar with local gateway, VRAM telemetry, and one-click Panic Free VRAM" width="880">
</picture>

</div>

<br>

## Is Wield for You?

If you regularly organize large collections of local audio/video recordings (Mandarin/Japanese speech, voice-actor radio, livestream archives) and want offline transcription, millisecond timestamp seeking, proper-noun hotword glossaries, and deterministic VRAM reclamation inside one lightweight native Windows desktop dock, Wield is built for you.

- **Strictly Zero WebView & Zero GPL Contagion**: Uses pure native `PySide6-Essentials` Qt Widgets throughout; CI mechanically blocks `QtWebEngine`/`WebView2` and copyleft Python packages (`PyQt6`, `PyAV`/`av`, `faster-whisper`, `PyMuPDF`).
- **11 Offline ASR Engines & Broadcast-Grade Subtitles**: Combines CPU `sherpa-onnx` engines with isolated PyTorch CUDA slots (`Qwen3-ASR-1.7B`, `Anime-Whisper`), paired with arm's-length embedded `mpv.exe` playback, GY/T 301/357 picture-anchored subtitles, and cross-file FTS5 full-text search.
- **Zero-CUDA Control Plane & One-Click VRAM Reclamation**: The L1 gateway control plane forbids importing `torch`/`onnxruntime`; all heavy inference runs in Per-Slot Windows Job Object child processes with `<1.5s` `Panic Free VRAM` and zero zombie processes on abnormal exit.
- **0-Byte Pure-Offline Privacy Lock & Dual-Channel Isolation**: Enabling the privacy lock physically blocks all non-loopback traffic at `OfflineGuardedTransport`; production (`wield`) and development (`wield-dev`) channels keep install paths, user data, and uninstall entries strictly isolated.

Wield is a deep desktop workflow dock (Main Dock + system tray) and explicitly does not aim to be a global command launcher (such as uTools or Raycast); macOS Apple Silicon support and additional heavy tool modules are scheduled for later milestones below.

## Interface Preview

<table>
  <tr>
    <td width="50%" align="center">
      <picture>
        <source media="(prefers-color-scheme: dark)" srcset="docs/assets/wield-glossary-hub-dark.png">
        <source media="(prefers-color-scheme: light)" srcset="docs/assets/wield-glossary-hub-light.png">
        <img src="docs/assets/wield-glossary-hub-dark.png" alt="Wield Glossary Hub showing four-layer Bangumi proper-noun table editing alongside a live LLM Markdown export preview" width="100%">
      </picture>
      <sub><b>Glossary Hub (<code>glossary_hub</code>)</b> · Bangumi v0 four-layer extraction, dedup merge, and LLM/hotword export (<a href="docs/guides/glossary-and-bangumi.md">Guide (zh-CN)</a>)</sub>
    </td>
    <td width="50%" align="center">
      <picture>
        <source media="(prefers-color-scheme: dark)" srcset="docs/assets/wield-model-hub-dark.png">
        <source media="(prefers-color-scheme: light)" srcset="docs/assets/wield-model-hub-light.png">
        <img src="docs/assets/wield-model-hub-dark.png" alt="Wield Model & Component Hub showing curated Subtitle Studio suites, official Hugging Face download sources, and SHA-256 verification details" width="100%">
      </picture>
      <sub><b>Model Hub (<code>model_hub</code>)</b> · Three curated suites, resumable downloads, and SHA-256 verification (<a href="docs/guides/quick-start.md">Guide (zh-CN)</a>)</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" align="center">
      <picture>
        <source media="(prefers-color-scheme: dark)" srcset="docs/assets/wield-task-queue-dark.png">
        <source media="(prefers-color-scheme: light)" srcset="docs/assets/wield-task-queue-light.png">
        <img src="docs/assets/wield-task-queue-dark.png" alt="Wield Unified Task Queue displaying live ASR transcription and model download progress bars, reorderable pending items, and completed task history" width="100%">
      </picture>
      <sub><b>Unified Task Queue (<code>task_queue</code>)</b> · Aggregated transcription/download queue, pause/reorder, and VRAM release (<a href="docs/guides/subtitle-studio.md">Guide (zh-CN)</a>)</sub>
    </td>
    <td width="50%" align="center">
      <picture>
        <source media="(prefers-color-scheme: dark)" srcset="docs/assets/wield-settings-privacy-dark.png">
        <source media="(prefers-color-scheme: light)" srcset="docs/assets/wield-settings-privacy-light.png">
        <img src="docs/assets/wield-settings-privacy-dark.png" alt="Wield Settings Center network and proxy page displaying the teal active Pure-Offline Privacy Lock top/bottom badges, manual SOCKS5 proxy settings, and NO_PROXY rules" width="100%">
      </picture>
      <sub><b>Privacy Lock & Proxy (<code>settings_center</code>)</b> · 0-byte outbound block, proxy modes, and teal status banner (<a href="docs/guides/offline-and-proxy.md">Guide (zh-CN)</a>)</sub>
    </td>
  </tr>
</table>

<sub>All dark/light screenshots above are deterministically generated from 100% synthetic data by <code>scripts/capture_docs_shots.py</code> under <code>QT_QPA_PLATFORM=offscreen</code> and adapt automatically to GitHub's color theme.</sub>

## Available Now (MVP-1) and Planned Roadmap

> This repository is under active development (currently at `MVP-1` on `main`; no public GitHub Release yet). The tables below strictly separate **capabilities runnable today** from **planned roadmap milestones**:

### Available Now (`MVP-1` Merged on `main`)

| Module / Subsystem | Runnable Capabilities Today |
| :--- | :--- |
| **Offline Subtitle Studio (`subtitle_studio`)** | Virtualized 10,000+ `.mp4`/`.ts`/`.flv`/`.mkv`/`.mov`/audio directory browsing, arm's-length embedded `mpv.exe` child playback, GY/T 301/357/359 picture-anchored ASS live subtitle overlay with CJK/JP bilingual layout, **11 offline ASR engines** (CPU `sherpa-onnx` covering `SenseVoice` / `Paraformer` / `FireRedASR2-CTC` / `FireRedASR2-AED` / `FunASR-Nano` / `Qwen3-ASR` / `Whisper` / `Transducer` / `Cohere-Transcribe`, plus isolated PyTorch CUDA `Qwen3-ASR-1.7B` and MIT `Anime-Whisper`), CPU-pinned `silero-vad`, millisecond click-to-seek timestamps, cross-file FTS5 search, and UTF-8 SRT / TXT export |
| **Glossary Hub (`glossary_hub`)** | Shared local `workspace.db` (Schema v2) glossary store, **Bangumi API v0** four-layer proper-noun extraction (work / characters / voice actors & nicknames / staff), smart multi-entry dedup merge, offline editing, 4 one-click LLM/hotword prompt clipboard formats, MD/JSON/CSV/TSV export, and Subtitle Studio hotword binding |
| **Model Hub & Task Queue (`model_hub` / `task_queue`)** | App-scoped filtering with 3 curated suites and readiness bars, official Hugging Face `.wield.part` resumable downloads with SHA-256 verification, `socksio`-backed outbound proxy, isolated `envs/asr-*` environment installation, unified task queue with lossless pause/resume/reorder, and orphan cache cleanup |
| **Zero-CUDA L1 Gateway (`wield-gateway`)** | Local loopback control plane (default `127.0.0.1:11480`), `/internal/events` SSE event stream (12 event types + 256-event replay buffer), transport-layer 0-byte Pure-Offline Privacy Lock (`OfflineGuardedTransport` + `trust_env=False`), Per-Slot Windows Job Object VRAM arbitration (NVML + `PdhAddEnglishCounterW`), and `Panic Free VRAM` |
| **Settings Center & Thin-Core Packaging (`settings_center` / `package.py`)** | Light/dark/system theme switching, 7-category settings panel (appearance/storage/network & proxy/download sources/ASR/logs/about); NSIS 3.13 per-user non-UAC dual-channel installer (`wield` / `wield-dev`), four-tier path resolution, and `.wield-portable` portable mode |

### Planned Roadmap (Not Yet on `main`)

| Stage | Planned Capabilities (see [`docs/delivery/roadmap.md` (zh-CN)](docs/delivery/roadmap.md#stages)) |
| :---: | :--- |
| **`MVP-1` Wrap-Up (In Progress)** | LLM credential envelope (`keyring` + AES-256-GCM `vault.enc`) and two-stage Japanese polishing & bilingual subtitle translation via cloud or local Ollama / LM Studio (`旧记录 56`) |
| **`MVP-2`** | Zero-WebView full LLM workbench (`ai_workbench`), `<200ms` mixed-HiDPI screenshot & pin (`snap_pin`), offline OCR / selection translation (`lingua_ocr`), modern media transcode studio (`media_forge` + NVENC), P0 clipboard history bus, and external OpenAI-compatible endpoints |
| **`V1` / `V2`** | Detachable windows and `wield://` URI routing for the fixed 8 official `tool_id`s, Anthropic `/v1/messages` + self-hosted `llama-server` + virtual key budgets, push-to-talk dictation (`voice_dictation`), batch PDF OCR (`batch_ocr`), `/mcp` exposure, plugin SDK, and macOS Apple Silicon support |

## Quick Start

**1 · Prerequisites and 3-Step Launch from Source**

```powershell
python -B scripts/fetch_uv.py                                     # if uv is missing, fetch SHA-256-verified pinned uv 0.13.7
uv sync --locked                                                  # sync locked dependencies for the three-package monorepo
uv run wield --gui                                                # launch the 5-zone native desktop dock (isolated under .local/wield-dev/)
```

<sub>Prerequisites: Windows 10/11 x64 (NVIDIA GPU recommended; CPU fallback supported) and Python `3.12` (pinned in `.python-version`). Source runs isolate all state in `.local/wield-dev/` and never touch production `%LOCALAPPDATA%\wield`; place an empty `.wield-portable` file next to the binary for portable mode. To build and install the local dev-channel package, run `python -B scripts/package.py --install`; see [Quick Start Guide (zh-CN)](docs/guides/quick-start.md) for full setup and model-suite instructions.</sub>

**2 · Common Commands**

```powershell
uv run wield --list-tools                                         # inspect all tool manifests, fixed standalone modes, and DEC-023 stages
python -B scripts/check_docs.py                                   # run zero-dependency docs layout, anchor, freshness, and hygiene gate
python -B scripts/check.py --quick                                # run local quick quality gate (compliance DAG, licenses, and unit tests)
```

## Architecture

Wield enforces a strict unidirectional three-package DAG (`wield-app` / `wield-gateway` → `wield-sdk`, with zero lateral imports across `tools/*`) and isolates all heavy compute and third-party binaries behind child-process boundaries (solid lines are implemented on `main`; dashed lines are planned extensions):

```mermaid
flowchart TB
  subgraph L0["L0 Main Desktop Dock (wield-app · PySide6-Essentials Zero WebView)"]
    Dock["5-Zone Main Dock + System Tray<br/>subtitle_studio · glossary_hub · model_hub · task_queue · settings_center"]
    PlannedL0["Planned: ai_workbench · snap_pin · lingua_ocr (MVP-2)"]
  end

  subgraph L1["L1 Zero-CUDA Local Control Plane (wield-gateway · 127.0.0.1:11480)"]
    GW["FastAPI Control Plane + SSE Event Stream<br/>OfflineGuardedTransport (0B Privacy Lock) · VramArbitrator (NVML/PDH)"]
    PlannedGW["Planned: /v1/* OpenAI & Anthropic Gateway · vault.enc · /mcp"]
  end

  subgraph Workers["Isolated Compute Subprocesses & Arm's-Length Tools (Per-Slot Windows Job Object)"]
    ASR["envs/asr-* (CPU sherpa-onnx / PyTorch CUDA 11 Engines + silero-vad)"]
    Ext["Arm's-Length Subprocesses: mpv.exe (--wid + JSON IPC) · ffmpeg / ffprobe"]
    PlannedW["Planned: envs/ocr-* · llama-server (MVP-2 / V1)"]
  end

  Store[("Local-First Data & Model Store<br/>SQLite WAL (workspace.db / gateway.db) · config.toml · <WIELD_MODELS_DIR>")]

  Dock -->|"Loopback HTTP + SSE (trust_env=False)"| GW
  Dock -->|"Named Pipe JSON IPC + Job Object"| Ext
  GW -->|"Per-Slot Job Object (KILL_ON_JOB_CLOSE)"| ASR
  Dock --> Store
  GW --> Store
  PlannedL0 -.-> GW
  PlannedGW -.-> PlannedW
```

| Architectural Guardrail | Mechanical Enforcement |
| :--- | :--- |
| **Strictly Zero WebView** | `tests/compliance/test_import_dag.py` blocks importing `QtWebEngine*` / `WebView2` / `pywebview` |
| **MIT Zero-GPL/AGPL Line** | `tests/compliance/test_licenses.py` audits `uv.lock` + explicit denylist (blocks `PyQt6`/`av`/`faster-whisper`/`PyMuPDF`/`qwen-asr`) |
| **Zero-CUDA Control Plane** | L1 gateway forbids `import torch`/`onnxruntime`/`PySide6`; compute runs in Per-Slot Job Object workers |
| **Fixed Official Standalone List** | `wield.sdk.manifest` statically pins 7 product capabilities / 8 standalone `tool_id`s with no runtime customization API |
| **0-Byte Pure-Offline Privacy Lock** | `OfflineGuardedTransport` forces `trust_env=False`, overrides proxies when locked, and blocks all non-loopback bytes |
| **Unidirectional 3-Package DAG** | `wield-sdk` carries zero heavy third-party deps; `tools/*` never cross-import and coordinate via `WieldDesktopShell` or L1 gateway |

## Core Features

### Offline Subtitle Studio and 11-Engine Speech Transcription

Purpose-built for large local recording archives and Mandarin/Japanese speech: virtualized browsing over 10,000+ media files, embedded arm's-length `mpv.exe` playback with broadcast-grade picture-anchored subtitles (GY/T 301/357/359) and playback-speed/IME-safe shortcuts; all transcription executes through the L1 gateway inside isolated `envs/asr-*` worker slots, streaming segments over SSE directly into `workspace.db` FTS5 search.

| | |
| :-- | :-- |
| **CPU `sherpa-onnx` (9 Engines)** | Built-in support for `sensevoice`, `paraformer`, `firered_asr2_ctc`, `firered_asr2_aed`, `funasr_nano`, `qwen3_asr`, `whisper`, `transducer`, and `cohere_transcribe`, paired with CPU-pinned ONNX `silero-vad` segmentation |
| **Isolated PyTorch CUDA (2 Engines)** | Optional isolated `envs/asr-torch-cuda` slot supporting `Qwen3-ASR-1.7B` (with hotword `prompt` injection and optional `Qwen3-ForcedAligner-0.6B`) and MIT-licensed `litagin/anime-whisper`, strictly enforcing `local_files_only=True` and `use_kernels=False` |
| **Arm's-Length Playback & Broadcast Subtitles** | Independent `mpv.exe` child process (`--wid` + Named Pipe JSON IPC + Windows Job Object) rendering picture-anchored GY/T 301/357/359 ASS `osd-overlay` subtitles, with click-to-seek millisecond timestamps, playback highlight tracking, and UTF-8 SRT / TXT export |

### Bangumi Glossary Hub, Model Hub, and Task Queue

- **Glossary Hub (`glossary_hub`)**: Connects directly to official `https://api.bgm.tv/v0` (guarded by the Pure-Offline Lock and `[network]` proxy) to extract four-layer entries (work, characters, voice actors & nicknames, staff), deduplicate/merge across entries, edit offline, and bind directly as hotwords for `Qwen3-ASR-1.7B`.
- **Model Hub (`model_hub`)**: Direct official source downloads (no built-in third-party mirrors), 3 curated task suites, app-scoped filtering, custom `HF_ENDPOINT` support, `.wield.part` resumable transfers, and mandatory 64-char SHA-256 verification.
- **Unified Task Queue (`task_queue`)**: Centralizes ASR transcription and asset downloads with lossless pause, resume, queue reordering, orphan cache cleanup, and one-click status-bar VRAM reclamation.

<details>
<summary><b>Expand: Three-package workspace layout, CLI flags, and environment variables</b></summary>
<br>

```text
wield/
├── packages/
│   ├── wield-sdk/        # Pure contract layer: ToolManifest (DEC-023 stages), gateway/media/glossary DTOs
│   ├── wield-gateway/    # L1 zero-CUDA gateway: FastAPI + SSE + 0B privacy lock + Per-Slot Job Object VRAM arbitrator
│   └── wield-app/        # L0 native 5-zone dock: subtitle_studio / glossary_hub / model_hub / task_queue / settings_center
├── packaging/            # Dual-channel brand icons (assets/) and NSIS 3.13 per-user installer / thin launcher (nsis/)
├── scripts/              # Zero-dependency Python 3.12 stdlib governance, bootstrap, packaging, and offscreen shot scripts
└── tests/                # unit/ tests (including UI geometry assertions) + compliance/ (DAG, zero WebView, MIT audit)
```

| Flag / Environment Variable | Behavior & Defaults |
| :-- | :-- |
| `uv run wield --gui [--background]` | Launch the 5-zone native dock (`--background` starts minimized to the system tray) |
| `uv run wield --channel wield-dev --quit-for-update` | Ask the running channel instance over its control pipe to save and exit cleanly (returns exit code `3` if jobs are active) |
| `WIELD_HOME` / `.wield-portable` | Override the root data directory or enable portable mode beside the binary (`<root>/data/`) |
| `WIELD_MODELS_DIR` / `HF_ENDPOINT` | Point shared models to a non-system drive or set a custom official-compatible Hugging Face endpoint |
| `WIELD_QUIET=1` + `QT_QPA_PLATFORM=offscreen` | Quiet headless test switches (no dialogs, no focus stealing, no real GPU VRAM allocation) |

</details>

## Documentation

| User & Operations Guides | Architecture & Developer Specs |
| :--- | :--- |
| **[Quick Start & Install Guide (zh-CN)](docs/guides/quick-start.md)** · Source launch, NSIS packaging, and 3 curated suites | **[Global Docs Index (zh-CN)](docs/README.md)** · Complete map of user guides and engineering specs |
| **[Subtitle Studio Guide (zh-CN)](docs/guides/subtitle-studio.md)** · Shortcuts, 11 ASR engines, GY/T subtitles, and task queue | **[Product Requirements (zh-CN)](docs/requirements.md)** · Positioning, fixed standalone matrix, and legal guardrails |
| **[Glossary & Bangumi Guide (zh-CN)](docs/guides/glossary-and-bangumi.md)** · Four-layer extraction, merge, prompts, and hotwords | **[System Architecture (zh-CN)](docs/design/architecture.md)** · L0/L1/L2 multi-process topology and VRAM arbitration |
| **[Offline Privacy Lock & Proxy (zh-CN)](docs/guides/offline-and-proxy.md)** · 0-byte blocking, `[network]` proxy, and mirrors | **[Delivery Roadmap & Acceptance (zh-CN)](docs/delivery/roadmap.md)** · `M1` → `V2` boundaries and `AC-01`–`AC-08` |
| **[CLI & Channels Reference (zh-CN)](docs/reference/cli-and-channels.md)** · Flags, exit codes, 3-channel isolation, and manifests | **[Engineering Rules & Commands (zh-CN)](docs/dev-rules/engineering.md)** · `uv` commands, packaging, and quiet test rules |
| **[config.toml Reference (zh-CN)](docs/reference/config-toml.md)** · Full schema, hot reload, and corrupt-config recovery | **[Developer & Agent Entrypoint](AGENTS.md)** · Six hard guardrails, small-PR workflow, and review standards |
| **[L1 Gateway API Reference (zh-CN)](docs/reference/gateway-api.md)** · 11 HTTP/SSE endpoints and 12 SSE event types | **[Changelog](CHANGELOG.md)** · Version history and milestone delivery log |

## Data, Security, and Privacy

- **Four-Tier Path Precedence & Dual-Channel Isolation**: Path resolution follows `WIELD_HOME` > adjacent `.wield-portable` marker > source sandbox `.local/wield-dev/` > OS directories (production `%LOCALAPPDATA%\wield` & `<Documents>\wield`; dev `%LOCALAPPDATA%\wield-dev` & `<Documents>\wield-dev`); non-production channels are mechanically guarded by `assert_channel_path_isolated` and never touch production data.
- **SQLite WAL Split-Writer & Transport-Layer Privacy Lock**: `workspace.db` (L0 writer, Schema v2) and `gateway.db` (L1 writer) are physically separated and persisted atomically; with the Pure-Offline Privacy Lock enabled, model downloads, Bangumi API calls, and all non-loopback outbound traffic are blocked with 0 bytes transmitted, proxy settings apply only while unlocked with redacted display, and vulnerabilities are reported privately via [`SECURITY.md`](SECURITY.md).

## Contributing and License

- For questions and feature proposals, use **GitHub Discussions**; collaborators submitting PRs should follow [`CONTRIBUTING.md`](CONTRIBUTING.md) (small PRs, DCO `Signed-off-by`, passing `python -B scripts/check.py --quick`) and [`REVIEW.md`](REVIEW.md).
- Every Monday on `main`, CI runs a read-only `Release Build Check` (Option A gate: idle weeks run Linux docs checks and online OSV/CVE auditing; active weeks or manual runs execute full Linux + Windows verification without auto-tagging or publishing a GitHub Release).
- First-party source code and documentation are licensed under **[MIT](LICENSE)**; third-party open-source dependencies and compliance notices are listed in [`THIRD-PARTY-NOTICES.txt`](THIRD-PARTY-NOTICES.txt).
