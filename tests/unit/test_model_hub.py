"""Unit & offscreen GUI tests for `model_hub` and `settings_center` (Issue #25).

Pure-Python controller, compliance, and settings tests have zero top-level `PySide6`
imports so they execute 100% on headless Ubuntu CI without `libEGL.so.1`.
`@pytest.mark.gui` tests run offscreen on Windows (and any Linux runner with EGL).
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
import contextlib
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import threading
import time
from typing import cast
from urllib.parse import urlsplit

import pytest

from wield.core.config import ConfigManager, CustomAsrModelEntry, WieldConfig, config_path_for, load_config
from wield.core.paths import WieldPaths, resolve_paths
from wield.media.asset_catalog import (
    APP_BUNDLES,
    MANAGED_ASSETS,
    app_display_name_zh,
    get_app_bundles,
    make_custom_hf_asset_spec,
    sanitize_hf_repo_slug,
)
from wield.media.downloader import (
    ASSET_MARKER_FILENAME,
    AssetDownloader,
    AssetDownloadError,
    OfflinePrivacyBlockedError,
    ReadOnlyAssetError,
)
from wield.media.hf_hub import HuggingFaceHubClient
from wield.platform import NullWindowChromeBackend
from wield.sdk.events import (
    AssetDownloadCompletedEvent,
    AssetDownloadFailedEvent,
    AssetDownloadProgressEvent,
    GatewayEvent,
    GatewayEventKind,
    PrivacyLockChangedEvent,
)
from wield.sdk.media_types import AsrEngineKind
from wield.sdk.model_types import (
    AppBundleSpec,
    AssetDownloadProgress,
    AssetInstallStatus,
    AssetKind,
    ManagedAssetSpec,
)
from wield.tools.model_hub.controller import (
    CATEGORY_ENTRIES,
    COMPANION_ALIGNER_HINT_ZH,
    DEFAULT_SUBTITLE_BUNDLE_ID,
    ESSENTIAL_SUBTITLE_BUNDLE_IDS,
    HF_PRIVACY_LOCK_NOTICE,
    HF_SEARCH_PRESETS,
    KIND_FILTER_ENTRIES,
    PRIVACY_LOCK_BANNER_TEXT,
    HfRepoInspectState,
    HfSearchState,
    ModelHubController,
    ModelHubListener,
    asset_capability_zh,
    asset_display_title,
    custom_hf_asset_id,
    engine_display_name,
    format_bytes,
    format_scene_tags_zh,
    format_speed,
    format_used_by_apps_zh,
    license_pill_text,
    status_label_zh,
)
from wield.tools.settings_center import (
    SETTINGS_CATEGORIES,
    SettingsCategoryId,
    apply_settings_update,
    default_model_id_for_engine,
    engine_matches_model_id,
    get_follow_system_accent,
    load_legal_documents,
    parse_settings_category,
    resolve_documents_dir,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
HEX_COLOR_RE = re.compile(r"#[0-9A-Fa-f]{6}\b")


class _LoopbackAssetServer:
    """In-process `127.0.0.1:0` HTTP/1.1 server supporting Range resume and deterministic throttling."""

    def __init__(
        self,
        routes: dict[str, bytes],
        *,
        chunk_delay_sec: float = 0.0,
        chunk_step: int = 4096,
    ) -> None:
        self.routes = dict(routes)
        self.chunk_delay_sec = float(chunk_delay_sec)
        self.chunk_step = max(256, int(chunk_step))
        self.requests: list[tuple[str, str | None]] = []
        self.first_chunk_sent = threading.Event()
        self.release_gate: threading.Event | None = None
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def base_url(self) -> str:
        assert self._server is not None
        host, port = self._server.server_address[:2]
        host_str = host.decode("ascii") if isinstance(host, bytes) else str(host)
        return f"http://{host_str}:{port}"

    def start(self) -> None:
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:
                del format, args

            def do_GET(self) -> None:
                range_hdr = self.headers.get("Range")
                parsed_path = urlsplit(self.path).path
                outer.requests.append((parsed_path, range_hdr))
                payload = outer.routes.get(parsed_path)
                if payload is None:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                total = len(payload)
                if range_hdr and range_hdr.startswith("bytes="):
                    spec = range_hdr[len("bytes=") :].strip()
                    start_s, _, end_s = spec.partition("-")
                    start = int(start_s) if start_s else 0
                    end = int(end_s) if end_s else total - 1
                    if start >= total or start < 0 or end < start:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{total}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    end = min(end, total - 1)
                    body = payload[start : end + 1]
                    self.send_response(206)
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self._stream(body)
                    return

                self.send_response(200)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(total))
                self.end_headers()
                self._stream(payload)

            def _stream(self, body: bytes) -> None:
                for idx, offset in enumerate(range(0, len(body), outer.chunk_step)):
                    try:
                        self.wfile.write(body[offset : offset + outer.chunk_step])
                        self.wfile.flush()
                    except OSError:
                        return
                    if idx == 0:
                        outer.first_chunk_sent.set()
                        if outer.release_gate is not None:
                            outer.release_gate.wait(timeout=5.0)
                    elif outer.chunk_delay_sec > 0:
                        time.sleep(outer.chunk_delay_sec)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None


@contextlib.contextmanager
def _serve_loopback(
    routes: dict[str, bytes],
    *,
    chunk_delay_sec: float = 0.0,
    chunk_step: int = 4096,
) -> Iterator[_LoopbackAssetServer]:
    srv = _LoopbackAssetServer(routes, chunk_delay_sec=chunk_delay_sec, chunk_step=chunk_step)
    srv.start()
    try:
        yield srv
    finally:
        srv.stop()


def _make_paths(tmp_path: Path, *, models_dir: Path | None = None) -> WieldPaths:
    env: dict[str, str] = {"WIELD_HOME": str(tmp_path / "wield_home")}
    if models_dir is not None:
        env["WIELD_MODELS_DIR"] = str(models_dir)
    paths = resolve_paths(channel="wield-dev-test", env=env, source_run=False)
    paths.ensure_dirs()
    return paths


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().lower()


def _build_tar_bz2(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:bz2") as tf:
        for name, data in entries.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


_SKIP_NO_EGL_EXIT_CODE = 77


def _create_offscreen_qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    os.environ.setdefault("WIELD_QUIET", "1")
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return cast(QApplication, app)


def _exec_gui_case_in_subprocess(func_name: str, tmp_path: Path) -> None:
    """Run a real PySide6 offscreen test function in an isolated child Python process.

    Preserves 100% real Qt widget coverage on Windows (and Linux with EGL) while keeping
    the shared pytest process free of `PySide6` for pure-Python POC import checks.
    """
    runner = (
        "import importlib.util, os, pathlib, sys\n"
        "os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')\n"
        "os.environ.setdefault('WIELD_QUIET', '1')\n"
        "try:\n"
        "    import PySide6.QtWidgets\n"
        "except ImportError as exc:\n"
        "    msg = str(exc)\n"
        "    if sys.platform.startswith('linux') and ('libEGL.so.1' in msg or 'libGL.so.1' in msg):\n"
        "        print(f'headless Linux runner lacks OpenGL/EGL shared library required by PySide6: {msg}')\n"
        f"        raise SystemExit({_SKIP_NO_EGL_EXIT_CODE})\n"
        "    raise\n"
        "spec = importlib.util.spec_from_file_location('_wield_model_hub_gui_child', sys.argv[1])\n"
        "assert spec is not None and spec.loader is not None\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "getattr(mod, sys.argv[2])(pathlib.Path(sys.argv[3]))\n"
    )
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["WIELD_QUIET"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUTF8"] = "1"
    proc = subprocess.run(
        [sys.executable, "-B", "-c", runner, str(Path(__file__).resolve()), func_name, str(tmp_path)],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0,
        timeout=60.0,
        check=False,
    )
    if proc.returncode == _SKIP_NO_EGL_EXIT_CODE and sys.platform.startswith("linux"):
        pytest.skip(proc.stdout.strip() or "headless Linux runner lacks EGL for PySide6")
    if proc.returncode != 0:
        detail = "\n".join(part for part in (proc.stdout.strip(), proc.stderr.strip()) if part)
        pytest.fail(f"Isolated GUI test {func_name} exited with {proc.returncode}:\n{detail}")


# =============================================================================
# 1. Pure-Python Compliance, Controller & Settings Logic Tests (Runs on Linux CI)
# =============================================================================


def test_tools_architecture_zero_hex_zero_ctypes_pep420_and_headless_imports() -> None:
    tools_dir = REPO_ROOT / "packages" / "wield-app" / "src" / "wield" / "tools"
    # PEP 420 namespace package: tools/__init__.py MUST NOT exist.
    assert not (tools_dir / "__init__.py").exists()

    owned_dirs = (tools_dir / "model_hub", tools_dir / "settings_center")
    for directory in owned_dirs:
        assert directory.is_dir()
        for py_file in sorted(directory.glob("*.py")):
            source = py_file.read_text(encoding="utf-8")
            assert HEX_COLOR_RE.findall(source) == [], f"Hardcoded hex color found in {py_file.name}"

            tree = ast.parse(source, filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        root = alias.name.split(".")[0].lower()
                        assert root not in {"ctypes", "winreg"}, f"Direct {root} import in {py_file.name}"
                elif isinstance(node, ast.ImportFrom) and node.module:
                    root = node.module.split(".")[0].lower()
                    assert root not in {"ctypes", "winreg"}, f"Direct {root} import in {py_file.name}"

    # Pure-Python controller & settings_center/__init__ must stay strictly free of PySide6 imports.
    for pure_file in (tools_dir / "model_hub" / "controller.py", tools_dir / "settings_center" / "__init__.py"):
        tree = ast.parse(pure_file.read_text(encoding="utf-8"), filename=str(pure_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0].lower() != "pyside6"
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0].lower() != "pyside6"


def test_controller_refresh_categories_formatting_and_disk_usage(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    controller = ModelHubController(paths)

    assert format_bytes(0) == "0 B"
    assert format_bytes(2048) == "2.0 KB"
    assert format_bytes(158 * 1024 * 1024) == "158 MB"
    assert format_speed(0.0) == "--"
    assert format_speed(10.5 * 1024 * 1024) == "10.5 MB/s"
    assert status_label_zh(AssetInstallStatus.INSTALLED) == "已就绪"
    assert status_label_zh(AssetInstallStatus.NOT_INSTALLED) == "未安装"

    ffmpeg_spec = next(s for s in MANAGED_ASSETS if s.asset_id == "ffmpeg-essentials")
    assert "独立进程隔离" in license_pill_text(ffmpeg_spec)

    summary_initial = controller.summary()
    assert summary_initial.ready_count == 0
    assert summary_initial.total_count == len(MANAGED_ASSETS)
    assert summary_initial.missing_essential_ids == ESSENTIAL_SUBTITLE_BUNDLE_IDS
    assert summary_initial.disk_usage_bytes == 0

    # Category filters match exact AssetKind partitions.
    assert len(controller.list_states("all")) == len(MANAGED_ASSETS)
    assert all(st.spec.kind == AssetKind.ASR_MODEL for st in controller.list_states("asr_model"))
    assert all(st.spec.kind == AssetKind.VAD_MODEL for st in controller.list_states("vad_model"))
    assert all(st.spec.kind == AssetKind.BINARY_TOOL for st in controller.list_states("binary_tool"))
    assert all(st.spec.kind == AssetKind.COMPONENT_ENV for st in controller.list_states("component_env"))

    # Populate synthetic FFmpeg binaries on disk and refresh.
    ffmpeg_dir = paths.bin / "ffmpeg"
    ffmpeg_dir.mkdir(parents=True, exist_ok=True)
    (ffmpeg_dir / "ffmpeg.exe").write_bytes(b"F" * 4096)
    (ffmpeg_dir / "ffprobe.exe").write_bytes(b"P" * 2048)
    (paths.models / "vad").mkdir(parents=True, exist_ok=True)
    (paths.models / "vad" / "scratch.bin").write_bytes(b"M" * 1024)

    controller.refresh_all()
    assert controller.get_state("ffmpeg-essentials").progress.status == AssetInstallStatus.INSTALLED
    summary_after = controller.summary()
    assert summary_after.ready_count == 1
    assert summary_after.bin_bytes == 6144
    assert summary_after.models_bytes == 1024
    assert summary_after.disk_usage_bytes == 7168
    assert "ffmpeg-essentials" not in summary_after.missing_essential_ids


def test_controller_loopback_download_cancel_resume_verify_and_corrupt_guard(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    vad_bytes = b"SILERO-VAD-SYNTHETIC-" * 2048  # ~43 KB
    vad_sha = _sha256(vad_bytes)
    bad_bytes = b"CORRUPTED-PAYLOAD-DATA" * 1024

    asr_archive = _build_tar_bz2(
        {
            "sensevoice-pkg/model.int8.onnx": b"ONNX-WEIGHTS" * 512,
            "sensevoice-pkg/tokens.txt": b"<blank> 0\n\xe4\xb8\xad 1\n",
        }
    )
    asr_sha = _sha256(asr_archive)

    with _serve_loopback(
        {
            "/silero_vad_v5.onnx": vad_bytes,
            "/silero_bad.onnx": bad_bytes,
            "/sensevoice.tar.bz2": asr_archive,
        },
        chunk_step=4096,
    ) as srv:
        catalog = (
            ManagedAssetSpec(
                asset_id="silero-vad-v5",
                kind=AssetKind.VAD_MODEL,
                display_name="Silero VAD v5 (Test)",
                engine="silero-vad",
                version="v5",
                license_spdx="MIT",
                size_bytes=len(vad_bytes),
                official_url=f"{srv.base_url}/silero_vad_v5.onnx",
                sha256=vad_sha,
                relative_target="models/vad/silero_vad_v5.onnx",
                default_recommended=True,
            ),
            ManagedAssetSpec(
                asset_id="sensevoice-small-int8",
                kind=AssetKind.ASR_MODEL,
                display_name="SenseVoiceSmall INT8 (Test)",
                engine="sensevoice",
                version="2025-09-09",
                license_spdx="FunASR Model License",
                size_bytes=len(asr_archive),
                official_url=f"{srv.base_url}/sensevoice.tar.bz2",
                sha256=asr_sha,
                relative_target="models/asr/sensevoice-small-int8",
                default_recommended=True,
            ),
        )
        controller = ModelHubController(paths, catalog=catalog, chunk_size=2048)

        progress_log: list[AssetDownloadProgress] = []
        changed_ids: list[str] = []
        controller.add_listener(
            ModelHubListener(
                on_progress=progress_log.append,
                on_asset_changed=changed_ids.append,
            )
        )

        # 1. Start download, wait until first chunk is written to .wield.part, then cancel cleanly.
        srv.release_gate = threading.Event()
        chunk_written = threading.Event()

        def _watch_first_write(prog: AssetDownloadProgress) -> None:
            if prog.status == AssetInstallStatus.DOWNLOADING and prog.downloaded_bytes > 0:
                chunk_written.set()

        unsub_watch = controller.add_listener(ModelHubListener(on_progress=_watch_first_write))
        assert controller.start_download("silero-vad-v5") is True
        assert chunk_written.wait(timeout=3.0)
        unsub_watch()
        assert controller.cancel_download("silero-vad-v5") is True
        srv.release_gate.set()
        assert controller.wait_for_idle(timeout=5.0)

        cancelled_state = controller.get_state("silero-vad-v5")
        assert cancelled_state.progress.status == AssetInstallStatus.CANCELLED
        assert cancelled_state.has_partial is True
        assert 0 < cancelled_state.partial_bytes < len(vad_bytes)
        assert not (paths.models / "vad" / "silero_vad_v5.onnx").exists()

        # 2. Resume download -> server receives HTTP Range header -> verifies SHA-256 -> atomic install!
        srv.release_gate = None
        resume_events: list[AssetDownloadProgress] = []
        unsub = controller.add_listener(ModelHubListener(on_progress=resume_events.append))
        assert controller.start_download("silero-vad-v5") is True
        assert controller.wait_for_idle(timeout=5.0)
        unsub()

        # Confirm HTTP Range resume occurred
        vad_reqs = [rng for path, rng in srv.requests if path == "/silero_vad_v5.onnx"]
        assert any(rng is not None and rng.startswith("bytes=") for rng in vad_reqs)

        # Confirm monotonic downloading progress
        dl_bytes = [p.downloaded_bytes for p in resume_events if p.status == AssetInstallStatus.DOWNLOADING]
        assert dl_bytes and dl_bytes == sorted(dl_bytes)
        assert any(p.status == AssetInstallStatus.VERIFYING for p in resume_events)

        installed_state = controller.get_state("silero-vad-v5")
        assert installed_state.progress.status == AssetInstallStatus.INSTALLED
        assert installed_state.has_partial is False
        assert (paths.models / "vad" / "silero_vad_v5.onnx").read_bytes() == vad_bytes
        assert "silero-vad-v5" in changed_ids

        # 3. Archive download + tar.bz2 extraction + SHA-256 verification.
        assert controller.start_download("sensevoice-small-int8") is True
        assert controller.wait_for_idle(timeout=5.0)
        asr_state = controller.get_state("sensevoice-small-int8")
        assert asr_state.progress.status == AssetInstallStatus.INSTALLED
        assert (paths.models / "asr" / "sensevoice-small-int8" / "model.int8.onnx").is_file()
        assert (paths.models / "asr" / "sensevoice-small-int8" / "tokens.txt").is_file()

        # 4. Corrupted checksum blocks installation and marks CORRUPTED cleanly.
        assert controller.delete_asset("silero-vad-v5") is True
        controller.set_custom_download_url("silero-vad-v5", f"{srv.base_url}/silero_bad.onnx")
        assert controller.start_download("silero-vad-v5") is True
        assert controller.wait_for_idle(timeout=5.0)
        corrupt_state = controller.get_state("silero-vad-v5")
        assert corrupt_state.progress.status == AssetInstallStatus.CORRUPTED
        assert not (paths.models / "vad" / "silero_vad_v5.onnx").exists()


def test_controller_essential_bundle_sequential_install(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    vad_bytes = b"VAD-BUNDLE-" * 512
    asr_archive = _build_tar_bz2(
        {
            "sv/model.int8.onnx": b"MODEL" * 256,
            "sv/tokens.txt": b"a 0\n",
        }
    )

    with _serve_loopback({"/vad.onnx": vad_bytes, "/sv.tar.bz2": asr_archive}) as srv:
        catalog = (
            ManagedAssetSpec(
                asset_id="silero-vad-v5",
                kind=AssetKind.VAD_MODEL,
                display_name="Silero VAD v5",
                engine="silero-vad",
                version="v5",
                license_spdx="MIT",
                size_bytes=len(vad_bytes),
                official_url=f"{srv.base_url}/vad.onnx",
                sha256=_sha256(vad_bytes),
                relative_target="models/vad/silero_vad_v5.onnx",
                default_recommended=True,
            ),
            ManagedAssetSpec(
                asset_id="sensevoice-small-int8",
                kind=AssetKind.ASR_MODEL,
                display_name="SenseVoiceSmall INT8",
                engine="sensevoice",
                version="2025-09-09",
                license_spdx="FunASR Model License",
                size_bytes=len(asr_archive),
                official_url=f"{srv.base_url}/sv.tar.bz2",
                sha256=_sha256(asr_archive),
                relative_target="models/asr/sensevoice-small-int8",
                default_recommended=True,
            ),
        )
        controller = ModelHubController(paths, catalog=catalog)
        queued = controller.start_essential_bundle()
        assert queued == ["silero-vad-v5", "sensevoice-small-int8"]
        assert controller.wait_for_idle(timeout=5.0)

        assert controller.get_state("silero-vad-v5").progress.status == AssetInstallStatus.INSTALLED
        assert controller.get_state("sensevoice-small-int8").progress.status == AssetInstallStatus.INSTALLED
        assert controller.summary().missing_essential_ids == ()


def test_catalog_app_filter_cross_filtering_dynamic_bundles_and_synthetic_extensibility(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)

    # 1. Every curated asset declares used_by_apps & scene_tags; ffmpeg is shared across subtitle_studio & media_forge.
    for spec in MANAGED_ASSETS:
        assert spec.used_by_apps, f"{spec.asset_id} must declare used_by_apps"
        assert spec.scene_tags, f"{spec.asset_id} must declare scene_tags"
    ffmpeg_spec = next(s for s in MANAGED_ASSETS if s.asset_id == "ffmpeg-essentials")
    assert ffmpeg_spec.used_by_apps == ("subtitle_studio", "media_forge")

    custom_spec = make_custom_hf_asset_spec(
        CustomAsrModelEntry(
            asset_id="hf-demo-model",
            display_name="Demo HF ASR",
            hf_repo_id="demo-org/sherpa-demo",
            engine="sensevoice",
            license_spdx="Apache-2.0",
        )
    )
    assert custom_spec.used_by_apps == ("subtitle_studio",)

    # 2. Declarative APP_BUNDLES registry & localization helpers.
    assert len(APP_BUNDLES) == 4
    sub_bundles = get_app_bundles("subtitle_studio")
    assert [b.bundle_id for b in sub_bundles] == [
        "subtitle-studio-cpu",
        "subtitle-studio-gpu",
        "subtitle-studio-ja-anime",
    ]
    assert sub_bundles[0].default_preset is True
    assert sub_bundles[0].asset_ids == ESSENTIAL_SUBTITLE_BUNDLE_IDS
    assert sub_bundles[1].asset_ids == (
        "ffmpeg-essentials",
        "mpv-win64",
        "silero-vad-v5",
        "qwen3-asr-1.7b-hf",
        "asr-env-torch-cuda",
    )
    assert sub_bundles[2].default_preset is False
    assert sub_bundles[2].display_name == "日文动漫/声优套件（Anime-Whisper）"
    assert sub_bundles[2].asset_ids == (
        "ffmpeg-essentials",
        "mpv-win64",
        "silero-vad-v5",
        "anime-whisper-hf",
        "asr-env-torch-cuda",
    )
    assert get_app_bundles("media_forge") == ()
    assert app_display_name_zh("subtitle_studio") == "字幕工坊"
    assert app_display_name_zh("media_forge") == "媒体工坊"
    assert app_display_name_zh("batch_ocr") == "批量离线 OCR"
    assert app_display_name_zh("future_custom_app") == "future_custom_app"
    assert format_used_by_apps_zh(("subtitle_studio", "media_forge")) == "字幕工坊 · 媒体工坊 共用"
    assert format_used_by_apps_zh(("subtitle_studio",)) == "字幕工坊"
    assert format_used_by_apps_zh(()) == ""
    assert "中文" in format_scene_tags_zh(("zh", "gpu"))
    assert "GPU" in format_scene_tags_zh(("zh", "gpu"))
    assert [k for k, _ in KIND_FILTER_ENTRIES] == [
        "all",
        "llm_model",
        "asr_model",
        "vad_model",
        "binary_tool",
        "component_env",
    ]

    # 3. Controller app discovery, app × kind cross-filtering, and per-bundle readiness sharing.
    controller = ModelHubController(paths)
    assert controller.discovered_app_ids() == ("subtitle_studio", "ai_workbench", "media_forge")
    snap = controller.summary()
    assert snap.discovered_apps == ("subtitle_studio", "ai_workbench", "media_forge")
    assert snap.app_counts == {
        "all": len(MANAGED_ASSETS),
        "subtitle_studio": len(MANAGED_ASSETS),
        "ai_workbench": 4,
        "media_forge": 1,
    }
    assert snap.active_bundle_id is None
    assert set(snap.bundle_readiness.keys()) == {
        "subtitle-studio-cpu",
        "subtitle-studio-gpu",
        "subtitle-studio-ja-anime",
        "ai-workbench-local-gguf",
    }
    assert snap.bundle_readiness["subtitle-studio-cpu"].ready_count == 0
    assert snap.bundle_readiness["subtitle-studio-cpu"].total_count == 5
    assert snap.bundle_readiness["subtitle-studio-gpu"].ready_count == 0
    assert snap.bundle_readiness["subtitle-studio-gpu"].total_count == 5
    assert snap.bundle_readiness["subtitle-studio-ja-anime"].ready_count == 0
    assert snap.bundle_readiness["subtitle-studio-ja-anime"].total_count == 5

    # Cross-filtering: media_forge only owns ffmpeg-essentials (binary_tool)
    assert [st.spec.asset_id for st in controller.list_states(app_id="media_forge")] == ["ffmpeg-essentials"]
    assert [st.spec.asset_id for st in controller.list_states(app_id="media_forge", kind_filter="binary_tool")] == [
        "ffmpeg-essentials"
    ]
    assert controller.list_states(app_id="media_forge", kind_filter="asr_model") == []
    assert controller.kind_counts_for_app("media_forge") == {
        "all": 1,
        "asr_model": 0,
        "vad_model": 0,
        "binary_tool": 1,
        "component_env": 0,
        "llm_model": 0,
    }
    assert [st.spec.asset_id for st in controller.list_states(app_id="subtitle_studio", kind_filter="vad_model")] == [
        "silero-vad-v5"
    ]

    # Installing shared ffmpeg-essentials increments readiness for BOTH subtitle-studio-cpu and subtitle-studio-gpu!
    ffmpeg_dir = paths.bin / "ffmpeg"
    ffmpeg_dir.mkdir(parents=True, exist_ok=True)
    (ffmpeg_dir / "ffmpeg.exe").write_bytes(b"F" * 1024)
    (ffmpeg_dir / "ffprobe.exe").write_bytes(b"P" * 1024)
    controller.refresh_all()
    snap_after = controller.summary()
    assert snap_after.bundle_readiness["subtitle-studio-cpu"].ready_count == 1
    assert "ffmpeg-essentials" in snap_after.bundle_readiness["subtitle-studio-cpu"].ready_asset_ids
    assert snap_after.bundle_readiness["subtitle-studio-gpu"].ready_count == 1
    assert "ffmpeg-essentials" in snap_after.bundle_readiness["subtitle-studio-gpu"].ready_asset_ids
    assert snap_after.bundle_readiness["subtitle-studio-ja-anime"].ready_count == 1
    assert "ffmpeg-essentials" in snap_after.bundle_readiness["subtitle-studio-ja-anime"].ready_asset_ids

    # Privacy Lock marks bundle readiness blocked and refuses install_bundle on external URLs.
    controller.set_privacy_lock(True)
    snap_locked = controller.summary()
    assert snap_locked.bundle_readiness["subtitle-studio-gpu"].is_blocked_by_privacy_lock is True
    assert controller.install_bundle("subtitle-studio-gpu") == []
    with pytest.raises(KeyError):
        controller.install_bundle("nonexistent-bundle")

    # 4. Generalized install_bundle() + declarative extensibility with a synthetic future app & bundle!
    ocr_det_bytes = b"OCR-DET-SYNTHETIC-" * 128
    ocr_rec_bytes = b"OCR-REC-SYNTHETIC-" * 128
    shared_bin_bytes = b"SHARED-TOOL-SYNTHETIC-" * 128
    with _serve_loopback(
        {
            "/ocr-det.onnx": ocr_det_bytes,
            "/ocr-rec.onnx": ocr_rec_bytes,
            "/shared-tool.bin": shared_bin_bytes,
        }
    ) as srv:
        future_catalog = (
            ManagedAssetSpec(
                asset_id="ocr-det-v5",
                kind=AssetKind.VAD_MODEL,
                display_name="PP-OCRv5 Det",
                engine="paddle-ocr",
                version="5.0",
                license_spdx="Apache-2.0",
                size_bytes=len(ocr_det_bytes),
                official_url=f"{srv.base_url}/ocr-det.onnx",
                sha256=_sha256(ocr_det_bytes),
                relative_target="models/ocr/det.onnx",
                used_by_apps=("batch_ocr", "lingua_ocr"),
                scene_tags=("zh", "cpu"),
            ),
            ManagedAssetSpec(
                asset_id="ocr-rec-v5",
                kind=AssetKind.ASR_MODEL,
                display_name="PP-OCRv5 Rec",
                engine="paddle-ocr",
                version="5.0",
                license_spdx="Apache-2.0",
                size_bytes=len(ocr_rec_bytes),
                official_url=f"{srv.base_url}/ocr-rec.onnx",
                sha256=_sha256(ocr_rec_bytes),
                relative_target="models/ocr/rec.onnx",
                used_by_apps=("batch_ocr",),
                scene_tags=("zh", "cpu"),
            ),
            ManagedAssetSpec(
                asset_id="shared-tool-v1",
                kind=AssetKind.BINARY_TOOL,
                display_name="Shared Media Helper",
                engine="helper",
                version="1.0",
                license_spdx="MIT",
                size_bytes=len(shared_bin_bytes),
                official_url=f"{srv.base_url}/shared-tool.bin",
                sha256=_sha256(shared_bin_bytes),
                relative_target="bin/helper/tool.bin",
                used_by_apps=("subtitle_studio", "batch_ocr"),
                scene_tags=("media",),
            ),
        )
        future_bundles = (
            AppBundleSpec(
                bundle_id="batch-ocr-core",
                app_id="batch_ocr",
                display_name="批量 OCR 基础套件",
                description="安装文本检测与识别模型。",
                asset_ids=("ocr-det-v5", "ocr-rec-v5"),
                default_preset=True,
            ),
            AppBundleSpec(
                bundle_id="batch-ocr-full",
                app_id="batch_ocr",
                display_name="批量 OCR 全量套件",
                description="包含共享辅助工具。",
                asset_ids=("ocr-det-v5", "ocr-rec-v5", "shared-tool-v1"),
                default_preset=False,
            ),
        )
        ext_ctrl = ModelHubController(
            _make_paths(tmp_path / "ext"),
            catalog=future_catalog,
            app_bundles=future_bundles,
        )
        assert ext_ctrl.discovered_app_ids() == ("batch_ocr", "lingua_ocr", "subtitle_studio")
        ext_snap = ext_ctrl.summary()
        assert ext_snap.app_counts == {"all": 3, "batch_ocr": 3, "lingua_ocr": 1, "subtitle_studio": 1}
        assert [b.bundle.bundle_id for b in ext_ctrl.get_bundle_readiness_for_app("batch_ocr")] == [
            "batch-ocr-core",
            "batch-ocr-full",
        ]
        assert ext_ctrl.get_bundle_readiness_for_app("lingua_ocr") == ()

        queued = ext_ctrl.install_bundle("batch-ocr-core")
        assert queued == ["ocr-det-v5", "ocr-rec-v5"]
        assert ext_ctrl.wait_for_idle(timeout=5.0)
        ext_done = ext_ctrl.summary()
        assert ext_done.bundle_readiness["batch-ocr-core"].all_ready is True
        assert ext_done.bundle_readiness["batch-ocr-core"].ready_count == 2
        assert ext_done.bundle_readiness["batch-ocr-full"].ready_count == 2
        assert ext_done.bundle_readiness["batch-ocr-full"].missing_asset_ids == ("shared-tool-v1",)
        assert ext_done.active_bundle_id is None

        # install_essential_bundle delegates cleanly to DEFAULT_SUBTITLE_BUNDLE_ID on default catalog
        default_ctrl = ModelHubController(_make_paths(tmp_path / "default_delegate"))
        default_ctrl.set_privacy_lock(True)
        assert DEFAULT_SUBTITLE_BUNDLE_ID in default_ctrl.summary().bundle_readiness
        assert default_ctrl.install_essential_bundle() == []


def test_controller_privacy_lock_blocks_external_downloads_and_ingests_sse_events(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    controller = ModelHubController(paths)
    errors: list[tuple[str, str]] = []
    lock_events: list[bool] = []
    controller.add_listener(
        ModelHubListener(
            on_error=lambda aid, msg: errors.append((aid, msg)),
            on_privacy_lock_changed=lock_events.append,
        )
    )

    controller.set_privacy_lock(True)
    assert controller.privacy_lock is True
    assert lock_events == [True]
    assert controller.get_state("sensevoice-small-int8").is_blocked_by_privacy_lock is True

    # Non-blocking start_download refuses external URL with zero network requests.
    assert controller.start_download("sensevoice-small-int8") is False
    assert controller.get_state("sensevoice-small-int8").progress.status == AssetInstallStatus.ERROR
    assert PRIVACY_LOCK_BANNER_TEXT in controller.get_state("sensevoice-small-int8").progress.message
    assert errors and errors[-1][0] == "sensevoice-small-int8"

    # Synchronous download raises OfflinePrivacyBlockedError immediately.
    with pytest.raises(OfflinePrivacyBlockedError):
        controller.download_asset_sync("silero-vad-v5")

    # Essential bundle refuses to queue external downloads while Privacy Lock is active.
    assert controller.start_essential_bundle() == []

    # Toggling Privacy Lock ON mid-flight immediately cancels active non-loopback transfers &
    # aborts any running bundle queue with non-loopback items, while allowing loopback transfers.
    controller.set_privacy_lock(False)
    vad_bytes = b"LOOPBACK-SAFE-" * 1024
    with _serve_loopback({"/vad.onnx": vad_bytes}, chunk_step=4096) as srv:
        mixed_catalog = (
            ManagedAssetSpec(
                asset_id="silero-vad-v5",
                kind=AssetKind.VAD_MODEL,
                display_name="Silero VAD Loopback",
                engine="silero-vad",
                version="v5",
                license_spdx="MIT",
                size_bytes=len(vad_bytes),
                official_url=f"{srv.base_url}/vad.onnx",
                sha256=_sha256(vad_bytes),
                relative_target="models/vad/silero_vad_v5.onnx",
                default_recommended=True,
            ),
            ManagedAssetSpec(
                asset_id="sensevoice-small-int8",
                kind=AssetKind.ASR_MODEL,
                display_name="SenseVoice External",
                engine="sensevoice",
                version="2025-09-09",
                license_spdx="FunASR Model License",
                size_bytes=1024,
                official_url="https://example.invalid/sensevoice.tar.bz2",
                sha256="0" * 64,
                relative_target="models/asr/sensevoice-small-int8",
                default_recommended=True,
            ),
        )
        mixed_ctrl = ModelHubController(_make_paths(tmp_path / "mixed"), catalog=mixed_catalog, chunk_size=2048)

        # Simulate active external cancel token alongside a live loopback download + queued external item.
        ext_cancel = threading.Event()
        srv.release_gate = threading.Event()
        chunk_seen = threading.Event()
        mixed_ctrl.add_listener(
            ModelHubListener(
                on_progress=lambda p: (
                    chunk_seen.set() if p.asset_id == "silero-vad-v5" and p.downloaded_bytes > 0 else None
                )
            )
        )
        assert mixed_ctrl.start_download("silero-vad-v5") is True
        assert chunk_seen.wait(timeout=3.0)

        # Bundle queue skips already-active silero-vad-v5 (no concurrent .wield.part write!).
        with mixed_ctrl._lock:
            mixed_ctrl._cancel_events["sensevoice-small-int8"] = ext_cancel
            bundle_cancel = threading.Event()
            mixed_ctrl._bundle_cancel = bundle_cancel
            mixed_ctrl._queued_ids = ["sensevoice-small-int8"]

        mixed_ctrl.set_privacy_lock(True)
        assert ext_cancel.is_set() is True
        assert bundle_cancel.is_set() is True
        assert mixed_ctrl._queued_ids == []
        # Loopback download cancel token remains unset and finishes INSTALLED.
        srv.release_gate.set()
        assert mixed_ctrl.wait_for_idle(timeout=5.0)
        assert mixed_ctrl.get_state("silero-vad-v5").progress.status == AssetInstallStatus.INSTALLED

    # Bundle guard: start_essential_bundle skips an asset already downloading in _worker_threads.
    with _serve_loopback({"/vad.onnx": vad_bytes}, chunk_step=4096) as srv2:
        pair_catalog = (
            ManagedAssetSpec(
                asset_id="silero-vad-v5",
                kind=AssetKind.VAD_MODEL,
                display_name="Silero VAD",
                engine="silero-vad",
                version="v5",
                license_spdx="MIT",
                size_bytes=len(vad_bytes),
                official_url=f"{srv2.base_url}/vad.onnx",
                sha256=_sha256(vad_bytes),
                relative_target="models/vad/silero_vad_v5.onnx",
                default_recommended=True,
            ),
        )
        guard_ctrl = ModelHubController(_make_paths(tmp_path / "guard"), catalog=pair_catalog, chunk_size=2048)
        srv2.release_gate = threading.Event()
        assert guard_ctrl.start_download("silero-vad-v5") is True
        assert srv2.first_chunk_sent.wait(timeout=3.0)
        assert guard_ctrl.start_essential_bundle() == []
        srv2.release_gate.set()
        assert guard_ctrl.wait_for_idle(timeout=5.0)
        assert guard_ctrl.get_state("silero-vad-v5").progress.status == AssetInstallStatus.INSTALLED

    # L1 Gateway SSE event sync
    controller.apply_gateway_event(
        GatewayEvent(
            event_type=GatewayEventKind.PRIVACY_LOCK_CHANGED,
            timestamp_utc="2026-12-06T12:00:00Z",
            sequence=1,
            payload=PrivacyLockChangedEvent(timestamp_utc="2026-12-06T12:00:00Z", enabled=False),
        )
    )
    assert controller.privacy_lock is False

    controller.apply_gateway_event(
        GatewayEvent(
            event_type=GatewayEventKind.ASSET_DOWNLOAD_PROGRESS,
            timestamp_utc="2026-12-06T12:00:01Z",
            sequence=2,
            payload=AssetDownloadProgressEvent(
                timestamp_utc="2026-12-06T12:00:01Z",
                progress=AssetDownloadProgress(
                    asset_id="silero-vad-v5",
                    status=AssetInstallStatus.DOWNLOADING,
                    downloaded_bytes=1024,
                    total_bytes=4096,
                    speed_bps=512.0,
                ),
            ),
        )
    )
    assert controller.get_state("silero-vad-v5").progress.status == AssetInstallStatus.DOWNLOADING
    assert controller.get_state("silero-vad-v5").progress.downloaded_bytes == 1024

    controller.apply_gateway_event(
        GatewayEvent(
            event_type=GatewayEventKind.ASSET_DOWNLOAD_COMPLETED,
            timestamp_utc="2026-12-06T12:00:02Z",
            sequence=3,
            payload=AssetDownloadCompletedEvent(
                timestamp_utc="2026-12-06T12:00:02Z",
                asset_id="silero-vad-v5",
                local_path=str(paths.models / "vad" / "silero_vad_v5.onnx"),
                size_bytes=4096,
            ),
        )
    )
    assert controller.get_state("silero-vad-v5").progress.status == AssetInstallStatus.INSTALLED

    controller.apply_gateway_event(
        GatewayEvent(
            event_type=GatewayEventKind.ASSET_DOWNLOAD_FAILED,
            timestamp_utc="2026-12-06T12:00:03Z",
            sequence=4,
            payload=AssetDownloadFailedEvent(
                timestamp_utc="2026-12-06T12:00:03Z",
                asset_id="firered-asr2-ctc-int8",
                error_message="network timeout",
                cancelled=False,
            ),
        )
    )
    assert controller.get_state("firered-asr2-ctc-int8").progress.status == AssetInstallStatus.ERROR


def test_controller_config_persistence_manual_tool_custom_url_models_dir_and_readonly(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    cfg_path = config_path_for(paths)
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text('# user custom comment\ntheme = "dark"\n', encoding="utf-8")

    controller = ModelHubController(paths)

    # 1. Set default ASR model -> updates both default_model_id & default_engine, preserves TOML comment!
    updated = controller.set_default_asr_model("firered-asr2-ctc-int8")
    assert updated.asr.default_model_id == "firered-asr2-ctc-int8"
    assert updated.asr.default_engine == "firered_asr2_ctc"
    assert controller.get_state("firered-asr2-ctc-int8").is_default_asr is True
    assert controller.get_state("sensevoice-small-int8").is_default_asr is False
    assert "# user custom comment" in cfg_path.read_text(encoding="utf-8")

    with pytest.raises(ValueError):
        controller.set_default_asr_model("silero-vad-v5")

    # 2. Manual binary tool path override (never deletes external binary)
    external_ffmpeg = tmp_path / "external_tools" / "ffmpeg.exe"
    external_ffmpeg.parent.mkdir(parents=True, exist_ok=True)
    external_ffmpeg.write_bytes(b"MZ-FAKE-FFMPEG")
    controller.set_manual_tool_path("ffmpeg-essentials", external_ffmpeg)
    ff_state = controller.get_state("ffmpeg-essentials")
    assert ff_state.progress.status == AssetInstallStatus.INSTALLED
    assert ff_state.is_manual_override is True
    assert ff_state.is_deletable is False
    assert load_config(cfg_path).tool_paths["ffmpeg"] == str(external_ffmpeg)

    # Clear manual path override -> external file untouched
    controller.set_manual_tool_path("ffmpeg-essentials", None)
    assert external_ffmpeg.is_file()
    assert "ffmpeg" not in load_config(cfg_path).tool_paths

    # 3. Custom download URL override (blank = official per DEC-019)
    controller.set_custom_download_url("silero-vad-v5", "http://127.0.0.1:9000/silero.onnx")
    assert load_config(cfg_path).custom_download_urls["silero-vad-v5"] == "http://127.0.0.1:9000/silero.onnx"
    assert controller.get_state("silero-vad-v5").effective_url == "http://127.0.0.1:9000/silero.onnx"

    with pytest.raises(ValueError):
        controller.set_custom_download_url("silero-vad-v5", "ftp://example.invalid/bad")
    cred_url = "https://" + "demo_user" + ":" + "demo_secret" + "@example.invalid/bad"
    with pytest.raises(ValueError):
        controller.set_custom_download_url("silero-vad-v5", cred_url)

    controller.set_custom_download_url("silero-vad-v5", "")
    assert "silero-vad-v5" not in load_config(cfg_path).custom_download_urls

    # 4. Custom models_dir + readonly external mount deletion protection
    ext_models = tmp_path / "readonly_models"
    (ext_models / "vad").mkdir(parents=True, exist_ok=True)
    vad_spec = next(s for s in MANAGED_ASSETS if s.asset_id == "silero-vad-v5")
    vad_file = ext_models / "vad" / "silero_vad_v5.onnx"
    vad_file.write_bytes(b"V" * vad_spec.size_bytes)

    controller.set_models_dir(ext_models)
    controller.add_readonly_mount(ext_models)
    assert load_config(cfg_path).models_dir == str(ext_models.resolve())
    assert controller.effective_paths.models == ext_models.resolve()

    ro_state = controller.get_state("silero-vad-v5")
    assert ro_state.progress.status == AssetInstallStatus.INSTALLED
    assert ro_state.is_readonly is True
    assert ro_state.is_deletable is False
    with pytest.raises(ReadOnlyAssetError):
        controller.delete_asset("silero-vad-v5")
    assert vad_file.is_file()


def test_settings_pure_python_legal_documents_and_config_update(tmp_path: Path) -> None:
    cat_ids = [cid for cid, _label, _sub in SETTINGS_CATEGORIES]
    assert len(cat_ids) >= 5
    for required_cat in ("appearance", "storage", "sources", "asr", "about"):
        assert required_cat in cat_ids
    assert cat_ids[0] == "appearance"
    assert cat_ids[-1] == "about"
    assert parse_settings_category("appearance") == "appearance"
    assert parse_settings_category("about") == "about"
    with pytest.raises(KeyError):
        parse_settings_category("nonexistent")

    docs = load_legal_documents(repo_root=REPO_ROOT)
    assert docs.license_path is not None and docs.license_path.name == "LICENSE"
    assert docs.notices_path is not None and docs.notices_path.name == "THIRD-PARTY-NOTICES.txt"
    assert "MIT License" in docs.license_text
    assert "WIELD" in docs.license_text
    assert "PySide6-Essentials" in docs.notices_text
    assert "LGPL-3.0" in docs.notices_text
    assert "download.qt.io/official_releases/qt" in docs.notices_text

    paths = _make_paths(tmp_path)
    assert resolve_documents_dir(paths) == getattr(paths, "documents", paths.workspace)

    mgr = ConfigManager(config_path_for(paths))
    assert get_follow_system_accent(mgr.load()) is False
    alt_models = tmp_path / "alt_models"
    updated = apply_settings_update(
        mgr,
        theme="light",
        follow_system_accent=False,
        models_dir=str(alt_models),
        custom_hf_endpoint="https://hf.example.test/",
        ffmpeg_path="/usr/local/bin/ffmpeg",
        mpv_path="/usr/local/bin/mpv",
        asr_engine="firered_asr2_ctc",
        asr_language="zh",
        asr_vad_enabled=False,
        asr_num_threads=8,
    )
    assert updated.theme == "light"
    assert updated.models_dir == str(alt_models.resolve())
    assert updated.custom_hf_endpoint == "https://hf.example.test"
    assert updated.tool_paths["ffmpeg"] == "/usr/local/bin/ffmpeg"
    assert updated.tool_paths["mpv"] == "/usr/local/bin/mpv"
    assert updated.asr.default_engine == "firered_asr2_ctc"
    assert updated.asr.default_model_id == "firered-asr2-ctc-int8"
    assert updated.asr.language == "zh"
    assert updated.asr.vad_enabled is False
    assert updated.asr.num_threads == 8
    assert default_model_id_for_engine("sensevoice") == "sensevoice-small-int8"
    assert default_model_id_for_engine("firered_asr2_ctc") == "firered-asr2-ctc-int8"
    assert default_model_id_for_engine("qwen3_asr_torch") == "qwen3-asr-1.7b-hf"
    assert default_model_id_for_engine("paraformer") == ""
    assert engine_matches_model_id("firered_asr2_ctc", "firered-asr2-ctc-int8") is True
    assert engine_matches_model_id("firered_asr2_ctc", "sensevoice-small-int8") is False

    # Switching to qwen3_asr_torch selects the curated Qwen3-ASR-1.7B model; switching back restores sensevoice.
    qwen_cfg = apply_settings_update(mgr, asr_engine="qwen3_asr_torch")
    assert qwen_cfg.asr.default_engine == "qwen3_asr_torch"
    assert qwen_cfg.asr.default_model_id == "qwen3-asr-1.7b-hf"
    sv_cfg = apply_settings_update(mgr, asr_engine="sensevoice")
    assert sv_cfg.asr.default_engine == "sensevoice"
    assert sv_cfg.asr.default_model_id == "sensevoice-small-int8"

    with pytest.raises(ValueError):
        apply_settings_update(mgr, custom_hf_endpoint="not-a-valid-url")


def test_controller_all_9_asr_engines_and_custom_hf_models_lifecycle(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    cfg_path = config_path_for(paths)
    mgr = ConfigManager(cfg_path)

    transducer_repo = "csukuangfj2/sherpa-onnx-zipformer-zh-int8"
    cohere_repo = "csukuangfj2/sherpa-onnx-cohere-transcribe-int8"
    paraformer_repo = "csukuangfj/sherpa-onnx-paraformer-zh-2025-10-07"
    aed_repo = "csukuangfj/sherpa-onnx-fire-red-asr2-aed-int8"
    funasr_repo = "csukuangfj/sherpa-onnx-funasr-nano-int8"
    qwen3_onnx_repo = "csukuangfj/sherpa-onnx-qwen3-asr-0.6B-int8"
    whisper_repo = "csukuangfj/sherpa-onnx-whisper-turbo"
    transducer_id = custom_hf_asset_id(transducer_repo)
    cohere_id = custom_hf_asset_id(cohere_repo)
    paraformer_id = custom_hf_asset_id(paraformer_repo)
    aed_id = custom_hf_asset_id(aed_repo)
    funasr_id = custom_hf_asset_id(funasr_repo)
    qwen3_onnx_id = custom_hf_asset_id(qwen3_onnx_repo)
    whisper_id = custom_hf_asset_id(whisper_repo)

    def _custom_entry(aid: str, name: str, repo: str, engine: str, size: int = 2048) -> CustomAsrModelEntry:
        return CustomAsrModelEntry(
            asset_id=aid,
            display_name=name,
            hf_repo_id=repo,
            engine=engine,
            license_spdx="Apache-2.0",
            relative_target=f"models/asr/hf/{sanitize_hf_repo_slug(repo)}",
            size_bytes=size,
        )

    mgr.save(
        WieldConfig(
            custom_asr_models=[
                _custom_entry(transducer_id, "Zipformer Transducer INT8", transducer_repo, "transducer", 4096),
                _custom_entry(cohere_id, "Cohere Transcribe INT8", cohere_repo, "cohere_transcribe"),
                _custom_entry(paraformer_id, "Paraformer-zh INT8", paraformer_repo, "paraformer"),
                _custom_entry(aed_id, "FireRedASR2-AED INT8", aed_repo, "firered_asr2_aed"),
                _custom_entry(funasr_id, "Fun-ASR-Nano INT8", funasr_repo, "funasr_nano"),
                _custom_entry(qwen3_onnx_id, "Qwen3-ASR-0.6B INT8", qwen3_onnx_repo, "qwen3_asr"),
                _custom_entry(whisper_id, "Whisper Turbo INT8", whisper_repo, "whisper"),
            ]
        )
    )

    # Populate synthetic files on disk for custom transducer model.
    trans_dir = paths.models / "asr" / "hf" / sanitize_hf_repo_slug(transducer_repo)
    trans_dir.mkdir(parents=True, exist_ok=True)
    (trans_dir / "encoder.int8.onnx").write_bytes(b"E" * 2048)
    (trans_dir / "decoder.int8.onnx").write_bytes(b"D" * 1024)
    (trans_dir / "joiner.int8.onnx").write_bytes(b"J" * 512)
    (trans_dir / "tokens.txt").write_text("a 0\n", encoding="utf-8")

    controller = ModelHubController(paths, config_manager=mgr)
    config_events: list[WieldConfig] = []
    controller.add_listener(ModelHubListener(on_config_changed=config_events.append))

    # Category list includes hf_search and merged catalog contains curated + custom HF models.
    assert any(cat_key == "hf_search" for cat_key, _label in CATEGORY_ENTRIES)
    assert controller.list_states("hf_search") == []
    all_ids = [st.spec.asset_id for st in controller.list_states("all")]
    asr_ids = [st.spec.asset_id for st in controller.list_states("asr_model")]
    assert transducer_id in all_ids and transducer_id in asr_ids
    assert cohere_id in all_ids and cohere_id in asr_ids

    trans_state = controller.get_state(transducer_id)
    assert trans_state.is_custom_hf is True
    assert trans_state.progress.status == AssetInstallStatus.INSTALLED
    assert controller.resolved_open_directory(transducer_id) == trans_dir.resolve()

    # set_default_asr_model works atomically across ALL 11 AsrEngineKind engines!
    engine_asset_pairs: list[tuple[str, str]] = [
        ("sensevoice-small-int8", AsrEngineKind.SENSEVOICE.value),
        (paraformer_id, AsrEngineKind.PARAFORMER.value),
        ("firered-asr2-ctc-int8", AsrEngineKind.FIRERED_ASR2_CTC.value),
        (aed_id, AsrEngineKind.FIRERED_ASR2_AED.value),
        (funasr_id, AsrEngineKind.FUNASR_NANO.value),
        (qwen3_onnx_id, AsrEngineKind.QWEN3_ASR.value),
        ("qwen3-asr-1.7b-hf", AsrEngineKind.QWEN3_ASR_TORCH.value),
        (whisper_id, AsrEngineKind.WHISPER.value),
        ("anime-whisper-hf", AsrEngineKind.WHISPER_TORCH.value),
        (transducer_id, AsrEngineKind.TRANSDUCER.value),
        (cohere_id, AsrEngineKind.COHERE_TRANSCRIBE.value),
    ]
    assert len({eng for _aid, eng in engine_asset_pairs}) == len(AsrEngineKind)
    for asset_id, expected_engine in engine_asset_pairs:
        updated = controller.set_default_asr_model(asset_id)
        assert updated.asr.default_model_id == asset_id
        assert updated.asr.default_engine == expected_engine
        assert controller.get_state(asset_id).is_default_asr is True

    assert len(config_events) == len(engine_asset_pairs)

    # Companion aligner (qwen3-forced-aligner-0.6b-hf) MUST NOT be set as default standalone ASR model!
    aligner_state = controller.get_state("qwen3-forced-aligner-0.6b-hf")
    assert aligner_state.is_companion_aligner is True
    assert aligner_state.is_default_asr is False
    with pytest.raises(ValueError, match="配套对齐模型"):
        controller.set_default_asr_model("qwen3-forced-aligner-0.6b-hf")

    # Curated Qwen3 PyTorch CUDA flagship, companion aligner, and isolated CUDA env titles
    assert asset_display_title(controller.get_state("qwen3-asr-1.7b-hf").spec) == "Qwen3-ASR-1.7B · PyTorch CUDA 旗舰"
    assert (
        asset_display_title(controller.get_state("qwen3-forced-aligner-0.6b-hf").spec)
        == "Qwen3-ForcedAligner-0.6B · 可选精准字对齐"
    )
    assert (
        asset_display_title(controller.get_state("asr-env-torch-cuda").spec)
        == "隔离 ASR PyTorch CUDA 环境 · envs/asr-torch-cuda"
    )
    anime_spec = controller.get_state("anime-whisper-hf").spec
    assert asset_display_title(anime_spec) == "Anime-Whisper · 日文动漫/声优 GPU"
    assert asset_capability_zh(anime_spec) == "专精日文动漫/声优高表现力语音，MIT 许可，复用 CUDA 环境"
    assert engine_display_name("whisper_torch") == "Whisper (PyTorch CUDA)"
    assert ("动漫日语 Whisper", "anime-whisper") in HF_SEARCH_PRESETS
    assert "asr-env-torch-cuda" in [st.spec.asset_id for st in controller.list_states("component_env")]

    # Deleting active default custom HF model removes disk dir, removes config entry, and resets default!
    controller.set_default_asr_model(transducer_id)
    assert controller.delete_asset(transducer_id) is True
    assert not trans_dir.exists()
    reloaded = load_config(cfg_path)
    assert all(item.asset_id != transducer_id for item in reloaded.custom_asr_models)
    assert reloaded.asr.default_model_id == "sensevoice-small-int8"
    assert reloaded.asr.default_engine == "sensevoice"
    assert transducer_id not in [st.spec.asset_id for st in controller.list_states("asr_model")]


def test_controller_hf_search_inspect_download_cancel_and_privacy_lock(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    asr_repo = "csukuangfj/sherpa-onnx-demo-qwen3-int8"
    qwen3_torch_repo = "Qwen/Qwen3-ASR-0.6B-hf"
    generic_repo = "demo-org/custom-weights-pack"

    cf_bytes = b"CONV-FRONTEND-" * 512
    enc_bytes = b"QWEN3-ENCODER-" * 1024
    dec_bytes = b"QWEN3-DECODER-" * 1024
    vocab_bytes = b'{"a": 1}\n'
    torch_cfg_bytes = b'{"model_type": "qwen3_asr"}\n'
    torch_weight_bytes = b"SAFETENSORS-QWEN3-0.6B-" * 256
    torch_tok_bytes = b'{"version": "1.0"}\n'
    generic_bytes = b"GENERIC-WEIGHTS-" * 256

    asr_tree = [
        {"type": "directory", "path": "test_wavs"},
        {"type": "file", "path": "test_wavs/sample.wav", "size": 9999},
        {
            "type": "file",
            "path": "conv_frontend.onnx",
            "size": len(cf_bytes),
            "lfs": {"oid": _sha256(cf_bytes), "size": len(cf_bytes)},
        },
        {
            "type": "file",
            "path": "encoder.int8.onnx",
            "size": len(enc_bytes),
            "lfs": {"oid": _sha256(enc_bytes), "size": len(enc_bytes)},
        },
        {
            "type": "file",
            "path": "encoder.onnx",
            "size": len(enc_bytes) * 4,
            "lfs": {"oid": "f" * 64, "size": len(enc_bytes) * 4},
        },
        {
            "type": "file",
            "path": "decoder.int8.onnx",
            "size": len(dec_bytes),
            "lfs": {"oid": _sha256(dec_bytes), "size": len(dec_bytes)},
        },
        {"type": "file", "path": "tokenizer/vocab.json", "size": len(vocab_bytes)},
    ]
    generic_tree = [
        {
            "type": "file",
            "path": "weights.onnx",
            "size": len(generic_bytes),
            "lfs": {"oid": _sha256(generic_bytes), "size": len(generic_bytes)},
        },
    ]
    qwen3_torch_tree = [
        {"type": "file", "path": "config.json", "size": len(torch_cfg_bytes)},
        {
            "type": "file",
            "path": "model.safetensors",
            "size": len(torch_weight_bytes),
            "lfs": {"oid": _sha256(torch_weight_bytes), "size": len(torch_weight_bytes)},
        },
        {"type": "file", "path": "tokenizer.json", "size": len(torch_tok_bytes)},
    ]
    qwen3_torch_item = {
        "id": qwen3_torch_repo,
        "author": "Qwen",
        "downloads": 42000,
        "likes": 190,
        "lastModified": "2026-07-22T09:00:00Z",
        "tags": ["transformers", "license:apache-2.0"],
        "cardData": {"license": "apache-2.0"},
        "siblings": [
            {"rfilename": "config.json"},
            {"rfilename": "model.safetensors"},
            {"rfilename": "tokenizer.json"},
        ],
    }
    search_items = [
        {
            "id": asr_repo,
            "author": "csukuangfj",
            "downloads": 18500,
            "likes": 62,
            "lastModified": "2026-03-25T10:00:00Z",
            "tags": ["onnx", "license:apache-2.0"],
            "cardData": {"license": "apache-2.0"},
            "siblings": [
                {"rfilename": "conv_frontend.onnx"},
                {"rfilename": "encoder.int8.onnx"},
                {"rfilename": "decoder.int8.onnx"},
                {"rfilename": "tokenizer/vocab.json"},
            ],
        },
        {
            "id": generic_repo,
            "author": "demo-org",
            "downloads": 320,
            "likes": 4,
            "tags": ["onnx", "license:mit"],
            "siblings": [{"rfilename": "weights.onnx"}],
        },
    ]

    routes: dict[str, bytes] = {
        "/api/models": json.dumps(search_items).encode("utf-8"),
        f"/api/models/{asr_repo}": json.dumps(search_items[0]).encode("utf-8"),
        f"/api/models/{asr_repo}/tree/main": json.dumps(asr_tree).encode("utf-8"),
        f"/api/models/{generic_repo}": json.dumps(search_items[1]).encode("utf-8"),
        f"/api/models/{generic_repo}/tree/main": json.dumps(generic_tree).encode("utf-8"),
        f"/api/models/{qwen3_torch_repo}": json.dumps(qwen3_torch_item).encode("utf-8"),
        f"/api/models/{qwen3_torch_repo}/tree/main": json.dumps(qwen3_torch_tree).encode("utf-8"),
        f"/{asr_repo}/resolve/main/conv_frontend.onnx": cf_bytes,
        f"/{asr_repo}/resolve/main/encoder.int8.onnx": enc_bytes,
        f"/{asr_repo}/resolve/main/decoder.int8.onnx": dec_bytes,
        f"/{asr_repo}/resolve/main/tokenizer/vocab.json": vocab_bytes,
        f"/{generic_repo}/resolve/main/weights.onnx": generic_bytes,
        f"/{qwen3_torch_repo}/resolve/main/config.json": torch_cfg_bytes,
        f"/{qwen3_torch_repo}/resolve/main/model.safetensors": torch_weight_bytes,
        f"/{qwen3_torch_repo}/resolve/main/tokenizer.json": torch_tok_bytes,
    }

    with _serve_loopback(routes, chunk_step=2048) as srv:
        mgr = ConfigManager(config_path_for(paths))
        mgr.save(WieldConfig(custom_hf_endpoint=srv.base_url))
        controller = ModelHubController(paths, config_manager=mgr, chunk_size=2048)

        search_states: list[HfSearchState] = []
        inspect_states: list[HfRepoInspectState] = []
        hf_prog_events: list[tuple[str, AssetDownloadProgress]] = []
        changed_assets: list[str] = []
        controller.add_listener(
            ModelHubListener(
                on_hf_search_updated=search_states.append,
                on_hf_inspect_updated=inspect_states.append,
                on_hf_download_progress=lambda r, p: hf_prog_events.append((r, p)),
                on_asset_changed=changed_assets.append,
            )
        )

        # 1. Free-text search
        results = controller.search_huggingface("sherpa-onnx qwen3", sort="downloads", limit=10)
        assert len(results) == 2
        assert results[0].repo_id == asr_repo
        assert results[0].detected_engine == "qwen3_asr"
        assert search_states and search_states[-1].results[0].repo_id == asr_repo

        # 2. Direct HF URL search parses via parse_hf_query_or_repo & fetches full summary + runtime files
        direct = controller.search_huggingface(f"https://huggingface.co/{asr_repo}/tree/main")
        assert len(direct) == 1
        assert direct[0].repo_id == asr_repo
        assert len(direct[0].files) == 4  # redundant FP32 encoder.onnx & test_wavs pruned

        # 3. Inspect repo tree populates runtime files, detected engine, total size, and license
        inspected = controller.inspect_hf_repo(asr_repo)
        assert inspected.detected_engine == "qwen3_asr"
        assert inspected.license_spdx == "apache-2.0"
        assert [f.path for f in inspected.files] == [
            "conv_frontend.onnx",
            "decoder.int8.onnx",
            "encoder.int8.onnx",
            "tokenizer/vocab.json",
        ]
        assert inspected.total_size_bytes == len(cf_bytes) + len(enc_bytes) + len(dec_bytes) + len(vocab_bytes)
        assert inspect_states and inspect_states[-1].repo_id == asr_repo

        # 4. Async download of ASR HF repo -> installs to models/asr/hf/<slug> & registers CustomAsrModelEntry
        assert controller.start_hf_repo_download(asr_repo) is True
        assert controller.wait_for_idle(timeout=5.0)

        slug = sanitize_hf_repo_slug(asr_repo)
        expected_dir = paths.models / "asr" / "hf" / slug
        assert (expected_dir / "conv_frontend.onnx").read_bytes() == cf_bytes
        assert (expected_dir / "encoder.int8.onnx").read_bytes() == enc_bytes
        assert (expected_dir / "decoder.int8.onnx").read_bytes() == dec_bytes
        assert (expected_dir / "tokenizer" / "vocab.json").read_bytes() == vocab_bytes
        assert not (expected_dir / "encoder.onnx").exists()

        expected_asset_id = custom_hf_asset_id(asr_repo)
        assert expected_asset_id in changed_assets
        persisted = load_config(config_path_for(paths))
        assert any(
            entry.asset_id == expected_asset_id and entry.engine == "qwen3_asr" and entry.hf_repo_id == asr_repo
            for entry in persisted.custom_asr_models
        )
        assert controller.get_state(expected_asset_id).progress.status == AssetInstallStatus.INSTALLED
        assert asr_repo.lower() in controller.installed_hf_repos()

        # 5. Non-ASR repo downloads into models/hf/<slug> without registering custom_asr_models
        assert controller.start_hf_repo_download(generic_repo) is True
        assert controller.wait_for_idle(timeout=5.0)
        generic_dir = paths.models / "hf" / sanitize_hf_repo_slug(generic_repo)
        assert (generic_dir / "weights.onnx").read_bytes() == generic_bytes
        assert all(entry.hf_repo_id != generic_repo for entry in load_config(config_path_for(paths)).custom_asr_models)

        # 5b. Custom qwen3_asr_torch HF repo downloads, registers CustomAsrModelEntry, and sets default seamlessly!
        torch_inspected = controller.inspect_hf_repo(qwen3_torch_repo)
        assert torch_inspected.detected_engine == "qwen3_asr_torch"
        assert controller.start_hf_repo_download(qwen3_torch_repo) is True
        assert controller.wait_for_idle(timeout=5.0)
        torch_custom_id = custom_hf_asset_id(qwen3_torch_repo)
        torch_dir = paths.models / "asr" / "hf" / sanitize_hf_repo_slug(qwen3_torch_repo)
        assert (torch_dir / "model.safetensors").read_bytes() == torch_weight_bytes
        persisted_torch = load_config(config_path_for(paths))
        assert any(
            entry.asset_id == torch_custom_id
            and entry.engine == "qwen3_asr_torch"
            and entry.hf_repo_id == qwen3_torch_repo
            for entry in persisted_torch.custom_asr_models
        )
        updated_torch_default = controller.set_default_asr_model(torch_custom_id)
        assert updated_torch_default.asr.default_model_id == torch_custom_id
        assert updated_torch_default.asr.default_engine == "qwen3_asr_torch"

        # 6. Cancel mid-flight HF download preserves staging partial cleanly
        srv.release_gate = threading.Event()
        dl_started = threading.Event()

        def _watch_hf_prog(rid: str, prog: AssetDownloadProgress) -> None:
            if rid == asr_repo and prog.status == AssetInstallStatus.DOWNLOADING and prog.downloaded_bytes > 0:
                dl_started.set()

        unsub_cancel_watch = controller.add_listener(ModelHubListener(on_hf_download_progress=_watch_hf_prog))
        controller.delete_asset(expected_asset_id)
        assert controller.start_hf_repo_download(asr_repo, files=inspected.files) is True
        assert dl_started.wait(timeout=3.0)
        unsub_cancel_watch()
        assert controller.cancel_hf_repo_download(asr_repo) is True
        srv.release_gate.set()
        assert controller.wait_for_idle(timeout=5.0)
        prog_after_cancel = controller.get_hf_download_progress(asr_repo)
        assert prog_after_cancel is not None
        assert prog_after_cancel.status == AssetInstallStatus.CANCELLED
        srv.release_gate = None

        # 7. Privacy Lock fails closed with 0 outbound bytes & clear Chinese notice!
        controller.set_privacy_lock(True)
        reqs_before_lock = len(srv.requests)
        with pytest.raises(OfflinePrivacyBlockedError):
            controller.search_huggingface("sherpa-onnx")
        assert controller.start_hf_search("sherpa-onnx") is False
        assert controller.hf_search_state.blocked_by_privacy_lock is True
        assert HF_PRIVACY_LOCK_NOTICE in controller.hf_search_state.error
        with pytest.raises(OfflinePrivacyBlockedError):
            controller.inspect_hf_repo(asr_repo)
        assert controller.start_hf_inspect(asr_repo, force_refresh=True) is False
        assert controller.start_hf_repo_download(asr_repo) is False
        assert len(srv.requests) == reqs_before_lock  # strictly 0 outbound requests!


def test_controller_torch_cuda_env_download_no_pytorch_default_index_retry_cleanup_and_custom_mirror(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = _make_paths(tmp_path)
    cfg_mgr = ConfigManager(config_path_for(paths))
    controller = ModelHubController(
        paths=paths,
        config_manager=cfg_mgr,
        uv_executable="uv",
    )

    venv_cmds: list[list[str]] = []
    pip_cmds: list[list[str]] = []
    fail_first_pip = True

    def _fake_uv_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        venv_cmds.append(list(cmd))
        env_dir = Path(cmd[-1])
        py_path = AssetDownloader._venv_python_in_dir(env_dir)
        py_path.parent.mkdir(parents=True, exist_ok=True)
        py_path.write_bytes(b"fake-python")
        (env_dir / "pyvenv.cfg").write_text("home = fake\n", encoding="utf-8", newline="\n")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    class _FakeUvPopen:
        def __init__(self, cmd: list[str], **kwargs: object) -> None:
            nonlocal fail_first_pip
            del kwargs
            pip_cmds.append(list(cmd))
            if fail_first_pip:
                fail_first_pip = False
                self.returncode: int | None = 1
                self.stderr = io.BytesIO(b"transient network failure\n")
            else:
                self.returncode = 0
                self.stderr = io.BytesIO(b"")
            self.stdout = io.BytesIO(b"")

        def poll(self) -> int | None:
            return self.returncode

        def wait(self, timeout: float | None = None) -> int:
            del timeout
            assert self.returncode is not None
            return self.returncode

        def terminate(self) -> None:
            self.returncode = -15

        def kill(self) -> None:
            self.returncode = -9

    monkeypatch.setattr(subprocess, "run", _fake_uv_run)
    monkeypatch.setattr(subprocess, "Popen", _FakeUvPopen)

    target_dir = controller.downloader.target_path_for("asr-env-torch-cuda")

    # 1. Attempt 1 via REAL `ModelHubController.download_asset_sync`: fails -> incomplete venv is cleaned up!
    with pytest.raises(AssetDownloadError, match="transient network failure"):
        controller.download_asset_sync("asr-env-torch-cuda")

    assert not target_dir.exists()
    assert controller.downloader.inspect_asset("asr-env-torch-cuda").status == AssetInstallStatus.NOT_INSTALLED
    assert "--clear" in venv_cmds[0]
    first_pip_cmd = pip_cmds[0]
    assert first_pip_cmd[:3] == ["uv", "pip", "install"]
    assert "--torch-backend" in first_pip_cmd
    assert first_pip_cmd[first_pip_cmd.index("--torch-backend") + 1] == "auto"
    assert "--default-index" not in first_pip_cmd
    assert "--extra-index-url" not in first_pip_cmd
    assert all("download.pytorch.org" not in arg for arg in first_pip_cmd)

    # 2. Attempt 2 retry via controller succeeds cleanly with `--clear` and zero `--default-index`!
    res = controller.download_asset_sync("asr-env-torch-cuda")
    assert res.status == AssetInstallStatus.INSTALLED
    assert controller.get_state("asr-env-torch-cuda").progress.status == AssetInstallStatus.INSTALLED
    assert "--clear" in venv_cmds[1]
    second_pip_cmd = pip_cmds[1]
    assert "--torch-backend" in second_pip_cmd
    assert "--default-index" not in second_pip_cmd
    assert "--extra-index-url" not in second_pip_cmd

    # 3. Real custom PyPI mirror override still passes `--default-index <mirror>` alongside `--torch-backend auto`.
    mirror_url = "https://mirror.example.test/simple"
    controller.set_custom_download_url("asr-env-torch-cuda", mirror_url)
    res_mirror = controller.download_asset_sync("asr-env-torch-cuda")
    assert res_mirror.status == AssetInstallStatus.INSTALLED
    third_pip_cmd = pip_cmds[2]
    assert "--torch-backend" in third_pip_cmd
    assert third_pip_cmd[third_pip_cmd.index("--default-index") + 1] == mirror_url
    assert "--extra-index-url" not in third_pip_cmd


# =============================================================================
# 2. Offscreen Qt Widget Tests (`@pytest.mark.gui`, 100% on Windows)
# =============================================================================


def _gui_case_cards_categories_accessibility_and_privacy_lock_banner(tmp_path: Path) -> None:
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QKeyEvent
    from PySide6.QtWidgets import QAbstractButton, QApplication, QPushButton

    from wield.tools.model_hub import ModelHubModule
    from wield.tools.settings_center import SettingsCenterModule
    from wield.ui_kit.theme import WieldTheme
    from wield.workbench import MainDockWindow

    qapp = _create_offscreen_qapp()

    paths = _make_paths(tmp_path)
    theme = WieldTheme(mode="dark", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
    theme.apply_to_application(qapp)

    win = MainDockWindow(theme=theme, chrome_backend=NullWindowChromeBackend())
    hub = ModelHubModule(
        paths=paths,
        theme=theme,
        directory_opener=lambda _p: None,
        delete_confirmer=lambda _t, _b: True,
    )
    settings = SettingsCenterModule(paths=paths, theme=theme)
    hub.register_on(win)
    settings.register_on(win)
    win.activate_module("model_hub")
    win.show()
    qapp.processEvents()

    # Fixed Selective Standalone enforcement (Hard Redline #4): both are dock_only
    assert win.standalone_actions_visible is False
    assert win.is_left_sidebar_visible() is True
    assert win.is_right_sidebar_visible() is True
    assert win.is_bottom_bar_visible() is False

    # DEC-027 / Issue #53: NO hardcoded "一键安装字幕工坊必备套件" button in the left sidebar!
    assert not hasattr(hub.left_sidebar, "bundle_button")
    left_button_texts = [btn.text() for btn in hub.left_sidebar.findChildren(QPushButton)]
    assert all("一键安装" not in text for text in left_button_texts)
    assert hub.left_sidebar.app_nav_keys() == ("all", "subtitle_studio", "ai_workbench", "media_forge")
    assert f"全部资产 ({len(MANAGED_ASSETS)})" in hub.left_sidebar.app_button("all").text()
    assert f"字幕工坊 ({len(MANAGED_ASSETS)})" in hub.left_sidebar.app_button("subtitle_studio").text()
    assert "媒体工坊 (1)" in hub.left_sidebar.app_button("media_forge").text()
    # On "all" view, contextual bundle strip is hidden
    assert hub.main_panel.is_bundle_strip_visible() is False

    # All managed assets rendered with clean single status label, inline metadata line & shared app usage line
    assert len(hub.main_panel.visible_asset_ids()) == len(MANAGED_ASSETS)
    sv_card = hub.main_panel.card_for("sensevoice-small-int8")
    vad_card = hub.main_panel.card_for("silero-vad-v5")
    ff_card = hub.main_panel.card_for("ffmpeg-essentials")
    qwen3_card = hub.main_panel.card_for("qwen3-asr-1.7b-hf")
    aligner_card = hub.main_panel.card_for("qwen3-forced-aligner-0.6b-hf")
    cuda_env_card = hub.main_panel.card_for("asr-env-torch-cuda")
    assert sv_card is not None and vad_card is not None and ff_card is not None
    assert qwen3_card is not None and aligner_card is not None and cuda_env_card is not None
    assert "推荐" in sv_card.meta_label.text()
    assert "推荐" in vad_card.meta_label.text()
    assert "未安装" in sv_card.status_pill.text()
    assert "独立进程隔离" in ff_card.meta_label.text()
    assert "字幕工坊 · 媒体工坊 共用" in ff_card.usage_label.text()
    assert "适用：字幕工坊" in sv_card.usage_label.text()
    assert sv_card.progress_bar.maximumHeight() == 4

    # Right sidebar inspector displays read-only 适用应用
    hub.main_panel.asset_selected.emit("ffmpeg-essentials")
    qapp.processEvents()
    assert hub.right_sidebar.used_by_apps_field.isReadOnly() is True
    assert hub.right_sidebar.used_by_apps_field.text() == "字幕工坊 · 媒体工坊 共用"

    # Qwen3-ASR-1.7B, companion ForcedAligner-0.6B, and isolated PyTorch CUDA env cards
    assert qwen3_card.title_label.text() == "Qwen3-ASR-1.7B · PyTorch CUDA 旗舰"
    assert "2026 PyTorch CUDA 旗舰 · 需安装隔离 CUDA 环境 · BF16 约 4.5–5.0 GB 显存" in qwen3_card.desc_label.text()
    assert aligner_card.title_label.text() == "Qwen3-ForcedAligner-0.6B · 可选精准字对齐"
    assert aligner_card.companion_hint_label.isVisibleTo(aligner_card) is True
    assert aligner_card.companion_hint_label.text() == COMPANION_ALIGNER_HINT_ZH
    assert aligner_card.set_default_button.isVisibleTo(aligner_card) is False
    assert cuda_env_card.title_label.text() == "隔离 ASR PyTorch CUDA 环境 · envs/asr-torch-cuda"

    # Even when qwen3-forced-aligner-0.6b-hf is INSTALLED on disk, "设为默认" stays strictly hidden!
    aligner_dir = paths.models / "asr" / "qwen3-forced-aligner-0.6b-hf"
    aligner_dir.mkdir(parents=True, exist_ok=True)
    for rel_name in (
        "chat_template.jinja",
        "config.json",
        "model.safetensors",
        "processor_config.json",
        "tokenizer.json",
        "tokenizer_config.json",
    ):
        (aligner_dir / rel_name).write_bytes(b"synthetic-aligner")
    hub.controller.refresh_all()
    qapp.processEvents()
    aligner_installed_card = hub.main_panel.card_for("qwen3-forced-aligner-0.6b-hf")
    assert aligner_installed_card is not None
    assert "已就绪" in aligner_installed_card.status_pill.text()
    assert aligner_installed_card.set_default_button.isVisibleTo(aligner_installed_card) is False
    assert aligner_installed_card.companion_hint_label.isVisibleTo(aligner_installed_card) is True

    # Kind filter pills filter cards cleanly in "all" view
    hub.main_panel.kind_filter_button("asr_model").click()
    qapp.processEvents()
    assert hub.main_panel.visible_asset_ids() == [
        spec.asset_id for spec in MANAGED_ASSETS if spec.kind == AssetKind.ASR_MODEL
    ]

    hub.main_panel.kind_filter_button("binary_tool").click()
    qapp.processEvents()
    assert hub.main_panel.visible_asset_ids() == ["ffmpeg-essentials", "mpv-win64"]

    hub.main_panel.kind_filter_button("all").click()
    qapp.processEvents()
    assert len(hub.main_panel.visible_asset_ids()) == len(MANAGED_ASSETS)

    # App filter + cross-filtering: media_forge shows only shared ffmpeg-essentials and hides bundle strip
    hub.left_sidebar.app_button("media_forge").click()
    qapp.processEvents()
    assert hub.main_panel.is_bundle_strip_visible() is False
    assert hub.main_panel.visible_asset_ids() == ["ffmpeg-essentials"]
    assert "全部类型 (1)" in hub.main_panel.kind_filter_button("all").text()
    assert "独立工具 (1)" in hub.main_panel.kind_filter_button("binary_tool").text()
    assert "ASR 语音模型 (0)" in hub.main_panel.kind_filter_button("asr_model").text()

    # Cross-filter with 0 matches shows empty guidance and allows resetting to all kinds
    hub.main_panel.kind_filter_button("asr_model").click()
    qapp.processEvents()
    assert hub.main_panel.visible_asset_ids() == []
    hub.main_panel.kind_filter_button("all").click()
    qapp.processEvents()
    assert hub.main_panel.visible_asset_ids() == ["ffmpeg-essentials"]

    # Left sidebar Up/Down/Home/End keyboard navigation across dynamic app entries + HF Search
    mf_btn = hub.left_sidebar.app_button("media_forge")
    mf_btn.setFocus()
    QApplication.sendEvent(
        mf_btn,
        QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Home, Qt.KeyboardModifier.NoModifier),
    )
    qapp.processEvents()
    assert hub.left_sidebar.active_nav == "all"
    QApplication.sendEvent(
        hub.left_sidebar.app_button("all"),
        QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Down, Qt.KeyboardModifier.NoModifier),
    )
    qapp.processEvents()
    assert hub.left_sidebar.active_nav == "subtitle_studio"
    QApplication.sendEvent(
        hub.left_sidebar.app_button("subtitle_studio"),
        QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_End, Qt.KeyboardModifier.NoModifier),
    )
    qapp.processEvents()
    assert hub.left_sidebar.active_nav == "hf_search"
    QApplication.sendEvent(
        hub.left_sidebar.hf_search_button,
        QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Up, Qt.KeyboardModifier.NoModifier),
    )
    qapp.processEvents()
    assert hub.left_sidebar.active_nav == "media_forge"

    # Selecting subtitle_studio reveals dynamic contextual App Bundle Readiness Strip with 3 presets!
    hub.left_sidebar.app_button("subtitle_studio").click()
    qapp.processEvents()
    assert hub.main_panel.is_bundle_strip_visible() is True
    assert hub.main_panel.bundle_preset_combo.isVisibleTo(hub.main_panel) is True
    assert hub.main_panel.bundle_preset_combo.count() == 3
    assert hub.main_panel.selected_bundle_id == "subtitle-studio-cpu"
    assert "0 / 5" in hub.main_panel.bundle_readiness_label.text()
    assert "一键安装缺失项 (5)" in hub.main_panel.bundle_action_button.text()
    assert hub.main_panel.bundle_action_button.isEnabled() is True

    # Switching preset dropdown to GPU & Anime-Whisper presets updates strip cleanly
    ja_idx = hub.main_panel.bundle_preset_combo.findData("subtitle-studio-ja-anime")
    assert ja_idx >= 0
    hub.main_panel.bundle_preset_combo.setCurrentIndex(ja_idx)
    qapp.processEvents()
    assert hub.main_panel.selected_bundle_id == "subtitle-studio-ja-anime"
    assert "Anime-Whisper" in hub.main_panel.bundle_description_label.text()

    gpu_idx = hub.main_panel.bundle_preset_combo.findData("subtitle-studio-gpu")
    assert gpu_idx >= 0
    hub.main_panel.bundle_preset_combo.setCurrentIndex(gpu_idx)
    qapp.processEvents()
    assert hub.main_panel.selected_bundle_id == "subtitle-studio-gpu"
    assert "Qwen3-ASR-1.7B" in hub.main_panel.bundle_description_label.text()

    # Responsive layout audit (P2 regression): zero clipping & zero widget overlap at 1280x800, 1100x720, and 960x640!
    strip = hub.main_panel.bundle_strip
    strip_widgets = (
        hub.main_panel.bundle_title_label,
        hub.main_panel.bundle_readiness_label,
        hub.main_panel.bundle_preset_combo,
        hub.main_panel.bundle_action_button,
        hub.main_panel.bundle_description_label,
    )
    for win_w, win_h in ((1280, 800), (1100, 720), (960, 640)):
        win.resize(win_w, win_h)
        for _ in range(3):
            qapp.processEvents()
        strip_rect = strip.rect()
        btn = hub.main_panel.bundle_action_button
        rd = hub.main_panel.bundle_readiness_label
        assert btn.width() >= btn.sizeHint().width(), (
            f"CTA clipped at {win_w}x{win_h}: width={btn.width()} < sizeHint={btn.sizeHint().width()}"
        )
        assert rd.width() >= rd.sizeHint().width(), (
            f"Readiness clipped at {win_w}x{win_h}: width={rd.width()} < sizeHint={rd.sizeHint().width()}"
        )
        visible_rects = [(w.objectName(), w.geometry()) for w in strip_widgets if w.isVisibleTo(strip)]
        for name, rect in visible_rects:
            assert strip_rect.contains(rect), (
                f"{name} overflows bundle_strip at {win_w}x{win_h}: {rect} not in {strip_rect}"
            )
        for idx_a, (name_a, rect_a) in enumerate(visible_rects):
            for name_b, rect_b in visible_rects[idx_a + 1 :]:
                assert not rect_a.intersects(rect_b), (
                    f"{name_a} ({rect_a}) overlaps {name_b} ({rect_b}) at {win_w}x{win_h}"
                )

    # Privacy Lock on status bar shows teal banner & blocks external card/bundle downloads while keeping local picker.
    assert hub.main_panel.is_privacy_banner_visible() is False
    win.status_bar.privacy_button.click()
    qapp.processEvents()

    assert hub.controller.privacy_lock is True
    assert hub.main_panel.is_privacy_banner_visible() is True
    assert PRIVACY_LOCK_BANNER_TEXT in hub.main_panel.privacy_banner_text_label.text()
    sv_card_locked = hub.main_panel.card_for("sensevoice-small-int8")
    ff_card_locked = hub.main_panel.card_for("ffmpeg-essentials")
    assert sv_card_locked is not None and ff_card_locked is not None
    assert sv_card_locked.download_button.isEnabled() is False
    assert hub.main_panel.bundle_action_button.isEnabled() is False
    # Manual local binary picker stays available even in Offline Privacy Lock!
    assert ff_card_locked.locate_button.isEnabled() is True

    # Accessibility & >=32x32 hit-target audit across model_hub panes (with contextual bundle strip visible!)
    for pane in (hub.left_sidebar, hub.main_panel, hub.right_sidebar):
        for btn in pane.findChildren(QAbstractButton):
            if not btn.isVisibleTo(pane):
                continue
            assert btn.accessibleName().strip(), f"Missing accessibleName on {btn.text()!r}"
            assert btn.toolTip().strip(), f"Missing toolTip on {btn.text()!r}"
            assert max(btn.width(), btn.minimumWidth()) >= 32, f"Narrow button {btn.text()!r}"
            assert max(btn.height(), btn.minimumHeight()) >= 32, f"Short button {btn.text()!r}"

    hub.shutdown()
    win.close()
    win.deleteLater()

    # Fail-closed Privacy Lock initial sync (Hard Redline #5):
    # persisted privacy_lock=True MUST lock a fresh MainDockWindow (default False), never downgrade.
    locked_paths = _make_paths(tmp_path / "fail_closed")
    locked_mgr = ConfigManager(config_path_for(locked_paths))
    locked_mgr.save(WieldConfig(privacy_lock=True))
    win_locked = MainDockWindow(theme=theme, chrome_backend=NullWindowChromeBackend())
    assert win_locked.is_privacy_lock_enabled() is False
    hub_locked = ModelHubModule(paths=locked_paths, theme=theme, config_manager=locked_mgr)
    hub_locked.register_on(win_locked)
    win_locked.activate_module("model_hub")
    win_locked.show()
    qapp.processEvents()
    assert hub_locked.controller.privacy_lock is True
    assert win_locked.is_privacy_lock_enabled() is True
    assert hub_locked.main_panel.is_privacy_banner_visible() is True
    hub_locked.shutdown()
    win_locked.close()
    win_locked.deleteLater()


def _gui_case_loopback_download_default_asr_manual_path_custom_url_and_readonly(tmp_path: Path) -> None:
    from wield.tools.model_hub import ModelHubController, ModelHubModule
    from wield.ui_kit.theme import WieldTheme

    qapp = _create_offscreen_qapp()

    paths = _make_paths(tmp_path)
    vad_bytes = b"VAD-GUI-STREAM-" * 1024
    para_archive = _build_tar_bz2(
        {
            "paraformer/model.int8.onnx": b"PARA-ONNX" * 256,
            "paraformer/tokens.txt": b"zh 0\n",
        }
    )

    with _serve_loopback({"/vad.onnx": vad_bytes, "/para.tar.bz2": para_archive}, chunk_step=2048) as srv:
        catalog = (
            ManagedAssetSpec(
                asset_id="silero-vad-v5",
                kind=AssetKind.VAD_MODEL,
                display_name="Silero VAD v5",
                engine="silero-vad",
                version="v5",
                license_spdx="MIT",
                size_bytes=len(vad_bytes),
                official_url=f"{srv.base_url}/vad.onnx",
                sha256=_sha256(vad_bytes),
                relative_target="models/vad/silero_vad_v5.onnx",
                default_recommended=True,
            ),
            ManagedAssetSpec(
                asset_id="paraformer-zh-int8",
                kind=AssetKind.ASR_MODEL,
                display_name="Paraformer-zh INT8",
                engine="paraformer",
                version="2025-10-07",
                license_spdx="Apache-2.0",
                size_bytes=len(para_archive),
                official_url=f"{srv.base_url}/para.tar.bz2",
                sha256=_sha256(para_archive),
                relative_target="models/asr/paraformer-zh-int8",
                default_recommended=False,
            ),
            ManagedAssetSpec(
                asset_id="mpv-win64",
                kind=AssetKind.BINARY_TOOL,
                display_name="mpv Media Player",
                engine="mpv",
                version="v0.42.0",
                license_spdx="GPL-2.0-or-later",
                size_bytes=1024,
                official_url="https://example.invalid/mpv.7z",
                sha256="0" * 64,
                relative_target="bin/mpv",
                default_recommended=True,
            ),
        )
        controller = ModelHubController(paths, catalog=catalog, chunk_size=2048)
        theme = WieldTheme(mode="dark", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
        opened_dirs: list[Path] = []
        fake_mpv = tmp_path / "user_mpv" / "mpv.exe"
        fake_mpv.parent.mkdir(parents=True, exist_ok=True)
        fake_mpv.write_bytes(b"MZ-MPV")
        picked_models_dir = tmp_path / "non_system_models"

        hub = ModelHubModule(
            paths=paths,
            theme=theme,
            controller=controller,
            directory_opener=opened_dirs.append,
            file_picker=lambda _t, _d: str(fake_mpv),
            dir_picker=lambda _t, _d: str(picked_models_dir),
            delete_confirmer=lambda _t, _b: True,
        )
        asset_changed_events: list[str] = []
        hub.asset_changed.connect(asset_changed_events.append)

        # 1. Click Download on Paraformer -> finishes via background thread + Qt Signal bridge!
        para_card = hub.main_panel.card_for("paraformer-zh-int8")
        assert para_card is not None
        para_card.download_button.click()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            qapp.processEvents()
            if controller.get_state("paraformer-zh-int8").progress.status == AssetInstallStatus.INSTALLED:
                break
            time.sleep(0.02)
        qapp.processEvents()

        assert controller.get_state("paraformer-zh-int8").progress.status == AssetInstallStatus.INSTALLED
        assert "已就绪" in para_card.status_pill.text()
        assert "paraformer-zh-int8" in asset_changed_events

        # 2. Click "设为默认" -> persists to WieldConfig.asr
        assert para_card.set_default_button.isEnabled() is True
        para_card.set_default_button.click()
        qapp.processEvents()
        cfg = load_config(config_path_for(paths))
        assert cfg.asr.default_model_id == "paraformer-zh-int8"
        assert cfg.asr.default_engine == "paraformer"
        assert para_card.set_default_button.isEnabled() is False
        assert "当前默认" in para_card.meta_label.text()

        # 3. Click "打开目录" -> invokes injected directory_opener cleanly (no OS popup)
        para_card.open_dir_button.click()
        qapp.processEvents()
        assert opened_dirs and opened_dirs[-1] == (paths.models / "asr" / "paraformer-zh-int8").resolve()

        # 4. Click "指定本地路径..." on mpv -> persists tool_paths["mpv"]
        mpv_card = hub.main_panel.card_for("mpv-win64")
        assert mpv_card is not None
        mpv_card.locate_button.click()
        qapp.processEvents()
        assert load_config(config_path_for(paths)).tool_paths["mpv"] == str(fake_mpv)
        assert "已就绪" in mpv_card.status_pill.text()
        assert mpv_card.delete_button.isEnabled() is False

        # 5. Inspector custom URL override + reset
        hub.main_panel.asset_selected.emit("silero-vad-v5")
        qapp.processEvents()
        hub.right_sidebar.custom_url_input.setText(f"{srv.base_url}/vad.onnx")
        hub.right_sidebar.save_url_button.click()
        qapp.processEvents()
        assert load_config(config_path_for(paths)).custom_download_urls["silero-vad-v5"] == f"{srv.base_url}/vad.onnx"

        hub.right_sidebar.reset_url_button.click()
        qapp.processEvents()
        assert "silero-vad-v5" not in load_config(config_path_for(paths)).custom_download_urls

        # 6. Storage root picker saves to WieldConfig.models_dir
        hub.right_sidebar.change_models_dir_button.click()
        qapp.processEvents()
        assert load_config(config_path_for(paths)).models_dir == str(picked_models_dir.resolve())
        assert hub.right_sidebar.models_dir_field.text() == str(picked_models_dir.resolve())

        # 7. Read-only mount disables Delete button on card; deletable managed asset deletes cleanly
        controller.add_readonly_mount(picked_models_dir)
        (picked_models_dir / "vad").mkdir(parents=True, exist_ok=True)
        (picked_models_dir / "vad" / "silero_vad_v5.onnx").write_bytes(vad_bytes)
        controller.refresh_all()
        qapp.processEvents()
        vad_card = hub.main_panel.card_for("silero-vad-v5")
        assert vad_card is not None
        assert "已就绪" in vad_card.status_pill.text()
        assert vad_card.delete_button.isEnabled() is False

        # Restore default models dir so managed paraformer asset can be deleted via UI button
        hub.right_sidebar.reset_models_dir_button.click()
        qapp.processEvents()
        para_card_managed = hub.main_panel.card_for("paraformer-zh-int8")
        assert para_card_managed is not None
        assert para_card_managed.delete_button.isEnabled() is True
        para_card_managed.delete_button.click()
        qapp.processEvents()
        assert controller.get_state("paraformer-zh-int8").progress.status == AssetInstallStatus.NOT_INSTALLED

        hub.shutdown()


def _gui_case_settings_center_live_theme_switch_paths_asr_and_license_viewer(tmp_path: Path) -> None:
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QKeyEvent
    from PySide6.QtWidgets import QAbstractButton, QApplication

    from wield.tools.settings_center import SettingsCenterModule, load_legal_documents
    from wield.ui_kit.theme import WieldTheme
    from wield.workbench import MainDockWindow

    qapp = _create_offscreen_qapp()

    paths = _make_paths(tmp_path)
    custom_models = tmp_path / "settings_models"

    # Populate valid installed ASR weights in both default & custom models_dir for the installed-only dropdown.
    qwen3_files = {
        "chat_template.jinja": b"{{ messages }}",
        "config.json": b'{"model_type":"qwen3_asr"}',
        "generation_config.json": b"{}",
        "model.safetensors": b"qw",
        "processor_config.json": b"{}",
        "tokenizer.json": b"{}",
        "tokenizer_config.json": b"{}",
    }
    for models_root in (paths.models, custom_models):
        for rel, files in (
            ("asr/sensevoice-small-int8", {"model.int8.onnx": b"sv", "tokens.txt": b"a 0\n"}),
            ("asr/firered-asr2-ctc-int8", {"model.int8.onnx": b"fr", "tokens.txt": b"a 0\n"}),
            ("asr/qwen3-asr-1.7b-hf", qwen3_files),
        ):
            target = models_root / rel
            target.mkdir(parents=True, exist_ok=True)
            for fname, payload in files.items():
                (target / fname).write_bytes(payload)

    theme = WieldTheme(mode="dark", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
    theme.apply_to_application(qapp)

    theme_callbacks: list[str] = []
    config_events: list[WieldConfig] = []
    opened_dirs: list[Path] = []

    win = MainDockWindow(theme=theme, chrome_backend=NullWindowChromeBackend())
    settings = SettingsCenterModule(
        paths=paths,
        theme=theme,
        version="0.1.0.dev0",
        legal_documents=load_legal_documents(repo_root=REPO_ROOT),
        on_theme_changed=theme_callbacks.append,
        directory_opener=opened_dirs.append,
    )
    settings.config_changed.connect(config_events.append)
    reg = settings.register_on(win)
    win.activate_module("settings_center")
    win.show()
    qapp.processEvents()

    assert win.active_module_id == "settings_center"
    assert win.standalone_actions_visible is False
    # Categorized left_sidebar must be registered and visible; no right_sidebar or bottom_bar
    assert reg.left_sidebar is settings.left_sidebar
    assert win.is_left_sidebar_visible() is True
    assert win.is_right_sidebar_visible() is False
    assert win.is_bottom_bar_visible() is False

    # Verify all categorized pages switch cleanly via left sidebar clicks
    all_settings_cats: list[SettingsCategoryId] = [cid for cid, _label, _sub in SETTINGS_CATEGORIES]
    seen_stack_indices: list[int] = []
    for cat_id in all_settings_cats:
        settings.left_sidebar.category_button(cat_id).click()
        qapp.processEvents()
        assert settings.left_sidebar.active_category == cat_id
        assert settings.panel.current_category == cat_id
        seen_stack_indices.append(settings.panel.category_stack.currentIndex())
    assert seen_stack_indices == list(range(len(all_settings_cats)))

    # Keyboard Up/Down/Home/End navigation across category rows
    about_btn = settings.left_sidebar.category_button("about")
    about_btn.setFocus()
    home_evt = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Home, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(about_btn, home_evt)
    qapp.processEvents()
    assert settings.panel.current_category == "appearance"
    app_btn = settings.left_sidebar.category_button("appearance")
    down_evt = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Down, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(app_btn, down_evt)
    qapp.processEvents()
    assert settings.panel.current_category == SETTINGS_CATEGORIES[1][0]

    # 1. Appearance: live theme switching & optional follow_system_accent toggle (default OFF)
    settings.left_sidebar.category_button("appearance").click()
    qapp.processEvents()
    assert settings.panel.follow_system_accent_checkbox.isChecked() is False
    settings.panel.follow_system_accent_checkbox.setChecked(True)
    qapp.processEvents()
    assert theme.use_system_accent is True
    settings.panel.follow_system_accent_checkbox.setChecked(False)
    qapp.processEvents()
    assert theme.use_system_accent is False

    light_idx = settings.panel.theme_combo.findData("light")
    assert light_idx >= 0
    settings.panel.theme_combo.setCurrentIndex(light_idx)
    qapp.processEvents()
    assert theme.resolved_theme == "light"
    assert theme_callbacks[-1] == "light"
    assert load_config(config_path_for(paths)).theme == "light"

    dark_idx = settings.panel.theme_combo.findData("dark")
    settings.panel.theme_combo.setCurrentIndex(dark_idx)
    qapp.processEvents()
    assert theme.resolved_theme == "dark"
    assert load_config(config_path_for(paths)).theme == "dark"

    # 2. Storage, Sources & ASR categorized fields save cleanly
    settings.left_sidebar.category_button("storage").click()
    qapp.processEvents()
    assert settings.panel.documents_field.text() == str(getattr(paths, "documents", paths.workspace))
    settings.panel._open_documents_btn.click()
    qapp.processEvents()
    assert opened_dirs and opened_dirs[-1] == getattr(paths, "documents", paths.workspace)

    settings.panel.models_dir_input.setText(str(custom_models))

    settings.left_sidebar.category_button("sources").click()
    qapp.processEvents()
    settings.panel.hf_endpoint_input.setText("https://hf-custom.example.test")
    settings.panel.ffmpeg_input.setText(str(tmp_path / "bin_ffmpeg"))
    settings.panel.mpv_input.setText(str(tmp_path / "bin_mpv"))

    settings.left_sidebar.category_button("asr").click()
    qapp.processEvents()
    firered_idx = settings.panel.asr_engine_combo.findData("firered_asr2_ctc")
    assert firered_idx >= 0
    settings.panel.asr_engine_combo.setCurrentIndex(firered_idx)
    settings.panel.asr_language_combo.setCurrentText("zh")
    settings.panel.asr_vad_checkbox.setChecked(True)
    settings.panel.asr_threads_spinbox.setValue(6)

    settings.panel.save_button.click()
    qapp.processEvents()

    saved = load_config(config_path_for(paths))
    assert saved.models_dir == str(custom_models.resolve())
    assert saved.custom_hf_endpoint == "https://hf-custom.example.test"
    assert saved.tool_paths["ffmpeg"] == str(tmp_path / "bin_ffmpeg")
    assert saved.tool_paths["mpv"] == str(tmp_path / "bin_mpv")
    assert saved.asr.default_engine == "firered_asr2_ctc"
    assert saved.asr.default_model_id == "firered-asr2-ctc-int8"
    assert saved.asr.language == "zh"
    assert saved.asr.vad_enabled is True
    assert saved.asr.num_threads == 6
    assert "已保存" in settings.panel.feedback_label.text()
    assert config_events

    # Switching to qwen3_asr_torch in UI selects the installed Qwen3-ASR-1.7B model
    qwen_idx = settings.panel.asr_engine_combo.findData("qwen3_asr_torch")
    assert qwen_idx >= 0
    settings.panel.asr_engine_combo.setCurrentIndex(qwen_idx)
    settings.panel.save_button.click()
    qapp.processEvents()
    saved_qwen = load_config(config_path_for(paths))
    assert saved_qwen.asr.default_engine == "qwen3_asr_torch"
    assert saved_qwen.asr.default_model_id == "qwen3-asr-1.7b-hf"

    # 3. About & Open Source Licenses viewer (DEC-003)
    settings.left_sidebar.category_button("about").click()
    qapp.processEvents()
    assert "0.1.0.dev0" in settings.panel.about_meta_label.text()
    assert paths.channel in settings.panel.about_meta_label.text()
    assert settings.panel.license_viewer.isReadOnly() is True
    assert settings.panel.notices_viewer.isReadOnly() is True
    assert "MIT License" in settings.panel.license_viewer.toPlainText()
    assert "PySide6-Essentials" in settings.panel.notices_viewer.toPlainText()
    assert "LGPL-3.0" in settings.panel.notices_viewer.toPlainText()
    assert "download.qt.io/official_releases/qt" in settings.panel.notices_viewer.toPlainText()

    # Switching viewer tabs via pill buttons works cleanly
    settings.panel._view_notices_btn.click()
    assert settings.panel.legal_tabs.currentIndex() == 1
    settings.panel._view_license_btn.click()
    assert settings.panel.legal_tabs.currentIndex() == 0

    # Accessibility & >=32x32 hit-target audit across settings sidebar & every category page
    for cat_id in all_settings_cats:
        settings.left_sidebar.category_button(cat_id).click()
        qapp.processEvents()
        for pane in (settings.left_sidebar, settings.panel):
            for btn in pane.findChildren(QAbstractButton):
                if not btn.isVisibleTo(pane):
                    continue
                assert btn.accessibleName().strip(), f"Missing accessibleName on {btn.text()!r}"
                assert btn.toolTip().strip(), f"Missing toolTip on {btn.text()!r}"
                assert max(btn.width(), btn.minimumWidth()) >= 32, f"Narrow button {btn.text()!r}"
                assert max(btn.height(), btn.minimumHeight()) >= 32, f"Short button {btn.text()!r}"

    win.close()
    win.deleteLater()


def _gui_case_hf_search_tree_inspector_download_and_privacy_lock(tmp_path: Path) -> None:
    from PySide6.QtWidgets import QAbstractButton

    from wield.tools.model_hub import ModelHubController, ModelHubModule
    from wield.ui_kit.theme import WieldTheme
    from wield.workbench import MainDockWindow

    qapp = _create_offscreen_qapp()
    paths = _make_paths(tmp_path)
    repo_id = "csukuangfj2/sherpa-onnx-gui-qwen3-int8"
    torch_repo_id = "Qwen/Qwen3-ASR-1.7B-hf"
    aligner_repo_id = "Qwen/Qwen3-ForcedAligner-0.6B-hf"
    cf_bytes = b"GUI-CF-" * 256
    enc_bytes = b"GUI-ENC-" * 512
    dec_bytes = b"GUI-DEC-" * 512
    vocab_bytes = b'{"zh": 1}\n'
    torch_cfg = b'{"model_type": "qwen3_asr"}\n'
    torch_weights = b"GUI-TORCH-" * 256
    torch_tok = b'{"version": "1.0"}\n'

    search_payload = [
        {
            "id": repo_id,
            "author": "csukuangfj2",
            "downloads": 12_400,
            "likes": 88,
            "lastModified": "2026-03-25T08:00:00Z",
            "tags": ["onnx", "license:apache-2.0"],
            "cardData": {"license": "apache-2.0"},
            "siblings": [
                {"rfilename": "conv_frontend.onnx"},
                {"rfilename": "encoder.int8.onnx"},
                {"rfilename": "decoder.int8.onnx"},
                {"rfilename": "tokenizer/vocab.json"},
            ],
        },
        {
            "id": torch_repo_id,
            "author": "Qwen",
            "downloads": 89_500,
            "likes": 410,
            "lastModified": "2026-07-22T08:00:00Z",
            "tags": ["transformers", "license:apache-2.0"],
            "cardData": {"license": "apache-2.0"},
            "siblings": [
                {"rfilename": "config.json"},
                {"rfilename": "model.safetensors"},
                {"rfilename": "tokenizer.json"},
            ],
        },
        {
            "id": aligner_repo_id,
            "author": "Qwen",
            "downloads": 31_200,
            "likes": 175,
            "lastModified": "2026-06-26T08:00:00Z",
            "tags": ["transformers", "license:apache-2.0"],
            "cardData": {"license": "apache-2.0"},
            "siblings": [
                {"rfilename": "config.json"},
                {"rfilename": "model.safetensors"},
                {"rfilename": "tokenizer.json"},
            ],
        },
    ]
    tree_payload = [
        {"type": "file", "path": "test_wavs/0.wav", "size": 4096},
        {
            "type": "file",
            "path": "conv_frontend.onnx",
            "size": len(cf_bytes),
            "lfs": {"oid": _sha256(cf_bytes), "size": len(cf_bytes)},
        },
        {
            "type": "file",
            "path": "encoder.int8.onnx",
            "size": len(enc_bytes),
            "lfs": {"oid": _sha256(enc_bytes), "size": len(enc_bytes)},
        },
        {
            "type": "file",
            "path": "decoder.int8.onnx",
            "size": len(dec_bytes),
            "lfs": {"oid": _sha256(dec_bytes), "size": len(dec_bytes)},
        },
        {"type": "file", "path": "tokenizer/vocab.json", "size": len(vocab_bytes)},
    ]
    torch_tree_payload = [
        {"type": "file", "path": "config.json", "size": len(torch_cfg)},
        {
            "type": "file",
            "path": "model.safetensors",
            "size": len(torch_weights),
            "lfs": {"oid": _sha256(torch_weights), "size": len(torch_weights)},
        },
        {"type": "file", "path": "tokenizer.json", "size": len(torch_tok)},
    ]

    routes: dict[str, bytes] = {
        "/api/models": json.dumps(search_payload).encode("utf-8"),
        f"/api/models/{repo_id}": json.dumps(search_payload[0]).encode("utf-8"),
        f"/api/models/{repo_id}/tree/main": json.dumps(tree_payload).encode("utf-8"),
        f"/api/models/{torch_repo_id}": json.dumps(search_payload[1]).encode("utf-8"),
        f"/api/models/{torch_repo_id}/tree/main": json.dumps(torch_tree_payload).encode("utf-8"),
        f"/api/models/{aligner_repo_id}": json.dumps(search_payload[2]).encode("utf-8"),
        f"/api/models/{aligner_repo_id}/tree/main": json.dumps(torch_tree_payload).encode("utf-8"),
        f"/{repo_id}/resolve/main/conv_frontend.onnx": cf_bytes,
        f"/{repo_id}/resolve/main/encoder.int8.onnx": enc_bytes,
        f"/{repo_id}/resolve/main/decoder.int8.onnx": dec_bytes,
        f"/{repo_id}/resolve/main/tokenizer/vocab.json": vocab_bytes,
        f"/{torch_repo_id}/resolve/main/config.json": torch_cfg,
        f"/{torch_repo_id}/resolve/main/model.safetensors": torch_weights,
        f"/{torch_repo_id}/resolve/main/tokenizer.json": torch_tok,
    }

    with _serve_loopback(routes, chunk_step=2048) as srv:
        mgr = ConfigManager(config_path_for(paths))
        mgr.save(WieldConfig(custom_hf_endpoint=srv.base_url))
        hf_client = HuggingFaceHubClient(
            privacy_lock_getter=lambda: False,
            hf_endpoint_getter=lambda: srv.base_url,
        )
        controller = ModelHubController(paths, config_manager=mgr, hf_client=hf_client, chunk_size=2048)
        theme = WieldTheme(mode="light", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
        theme.apply_to_application(qapp)

        win = MainDockWindow(theme=theme, chrome_backend=NullWindowChromeBackend())
        hub = ModelHubModule(
            paths=paths,
            theme=theme,
            controller=controller,
            directory_opener=lambda _p: None,
            delete_confirmer=lambda _t, _b: True,
        )
        hub.register_on(win)
        win.activate_module("model_hub")
        win.show()
        qapp.processEvents()

        # 1. Curated 4-tier ASR lineup & managed right inspector (HF repo + active URL + multi-file SHA-256)
        hub.main_panel.kind_filter_button("asr_model").click()
        qapp.processEvents()
        asr_ids = hub.main_panel.visible_asset_ids()
        assert asr_ids == [
            "sensevoice-small-int8",
            "firered-asr2-ctc-int8",
            "qwen3-asr-1.7b-hf",
            "qwen3-forced-aligner-0.6b-hf",
            "anime-whisper-hf",
        ]

        hub.main_panel.asset_selected.emit("qwen3-asr-1.7b-hf")
        qapp.processEvents()
        assert "Qwen/Qwen3-ASR-1.7B-hf" in hub.right_sidebar.hf_repo_field.text()
        assert srv.base_url in hub.right_sidebar.effective_url_field.text()
        assert "SHA-256" in hub.right_sidebar.sha256_field.text()
        assert hub.right_sidebar.used_by_apps_field.text() == "字幕工坊"

        # 2. Switch to "Hugging Face 搜索" view -> search via preset chip -> right file tree inspector populates!
        hub.left_sidebar.hf_search_button.click()
        qapp.processEvents()
        assert hub.main_panel.view_mode == "hf_search"
        assert hub.right_sidebar.inspector_mode == "hf_search"

        # Click preset chip ("Qwen3-ASR")
        hub.main_panel.hf_preset_buttons[1].click()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            qapp.processEvents()
            if (
                hub.main_panel.hf_result_card_for(repo_id) is not None
                and hub.right_sidebar.hf_file_list_widget.count() == 4
            ):
                break
            time.sleep(0.02)
        qapp.processEvents()

        card = hub.main_panel.hf_result_card_for(repo_id)
        torch_card = hub.main_panel.hf_result_card_for(torch_repo_id)
        aligner_hf_card = hub.main_panel.hf_result_card_for(aligner_repo_id)
        assert card is not None and torch_card is not None and aligner_hf_card is not None
        assert "兼容 · Qwen3-ASR" in card.compat_badge.text()
        assert "兼容 · Qwen3-ASR (PyTorch CUDA)" in torch_card.compat_badge.text()
        assert "兼容 · Qwen3-ForcedAligner" in aligner_hf_card.compat_badge.text()
        assert hub.right_sidebar.hf_repo_title_label.text() == repo_id
        assert hub.right_sidebar.hf_file_list_widget.count() == 4
        assert hub.right_sidebar.hf_download_button.isEnabled() is True

        # Inspect Qwen3-ASR-1.7B-hf and Qwen3-ForcedAligner-0.6B-hf in right sidebar
        hub.main_panel.hf_repo_selected.emit(torch_repo_id)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            qapp.processEvents()
            if (
                hub.right_sidebar.hf_repo_title_label.text() == torch_repo_id
                and hub.right_sidebar.hf_file_list_widget.count() == 3
            ):
                break
            time.sleep(0.02)
        qapp.processEvents()
        assert "兼容 · Qwen3-ASR (PyTorch CUDA)" in hub.right_sidebar.hf_engine_label.text()

        hub.main_panel.hf_repo_selected.emit(aligner_repo_id)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            qapp.processEvents()
            if (
                hub.right_sidebar.hf_repo_title_label.text() == aligner_repo_id
                and hub.right_sidebar.hf_file_list_widget.count() == 3
            ):
                break
            time.sleep(0.02)
        qapp.processEvents()
        assert "兼容 · Qwen3-ForcedAligner" in hub.right_sidebar.hf_engine_label.text()

        # Re-select sherpa-onnx repo_id before downloading it in step 3
        hub.main_panel.hf_repo_selected.emit(repo_id)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            qapp.processEvents()
            if (
                hub.right_sidebar.hf_repo_title_label.text() == repo_id
                and hub.right_sidebar.hf_file_list_widget.count() == 4
            ):
                break
            time.sleep(0.02)
        qapp.processEvents()

        # Accessibility & >=32x32 hit-target audit across HF Search view & File Tree Inspector
        for pane in (hub.left_sidebar, hub.main_panel, hub.right_sidebar):
            for btn in pane.findChildren(QAbstractButton):
                if not btn.isVisibleTo(pane):
                    continue
                assert btn.accessibleName().strip(), f"Missing accessibleName on {btn.text()!r}"
                assert btn.toolTip().strip(), f"Missing toolTip on {btn.text()!r}"
                assert max(btn.width(), btn.minimumWidth()) >= 32, f"Narrow button {btn.text()!r}"
                assert max(btn.height(), btn.minimumHeight()) >= 32, f"Short button {btn.text()!r}"

        # 3. Click "下载到模型目录" -> installs & registers custom HF model into ASR list!
        hub.right_sidebar.hf_download_button.click()
        custom_id = custom_hf_asset_id(repo_id)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            qapp.processEvents()
            if any(st.spec.asset_id == custom_id for st in controller.list_states("asr_model")):
                break
            time.sleep(0.02)
        qapp.processEvents()

        hub.left_sidebar.app_button("subtitle_studio").click()
        qapp.processEvents()
        hub.main_panel.kind_filter_button("asr_model").click()
        qapp.processEvents()
        custom_card = hub.main_panel.card_for(custom_id)
        assert custom_card is not None
        assert "已就绪" in custom_card.status_pill.text()
        assert "适用：字幕工坊" in custom_card.usage_label.text()
        custom_card.set_default_button.click()
        qapp.processEvents()
        assert load_config(config_path_for(paths)).asr.default_model_id == custom_id
        assert load_config(config_path_for(paths)).asr.default_engine == "qwen3_asr"

        # 4. Toggle Privacy Lock ON in HF Search view -> search & download disabled
        hub.left_sidebar.hf_search_button.click()
        qapp.processEvents()
        win.status_bar.privacy_button.click()
        qapp.processEvents()
        assert hub.main_panel.is_privacy_banner_visible() is True
        assert hub.main_panel.hf_search_button.isEnabled() is False
        assert hub.right_sidebar.hf_download_button.isEnabled() is False

        hub.shutdown()
        win.close()
        win.deleteLater()


def _gui_case_component_env_live_progress_bar_and_readout(tmp_path: Path) -> None:
    from wield.tools.model_hub.controller import AssetItemState
    from wield.tools.model_hub.main_panel import AssetCardWidget

    qapp = _create_offscreen_qapp()
    paths = _make_paths(tmp_path)
    specs_by_id = {spec.asset_id: spec for spec in MANAGED_ASSETS}
    torch_spec = specs_by_id["asr-env-torch-cuda"]
    cpu_spec = specs_by_id["asr-env-cpu"]

    def _make_state(
        spec: ManagedAssetSpec,
        progress: AssetDownloadProgress,
        *,
        is_active: bool = True,
    ) -> AssetItemState:
        return AssetItemState(
            spec=spec,
            progress=progress,
            effective_url=spec.official_url,
            custom_url="",
            local_path=str(paths.envs / spec.relative_target.split("/", 1)[-1]),
            has_partial=False,
            partial_bytes=0,
            is_readonly=False,
            is_manual_override=False,
            is_deletable=False,
            is_default_asr=False,
            is_active_download=is_active,
            is_queued=False,
            is_blocked_by_privacy_lock=False,
        )

    # 1. `asr-env-torch-cuda`: resolving phase -> indeterminate bar (max == 0) + elapsed stage text.
    resolving_state = _make_state(
        torch_spec,
        AssetDownloadProgress(
            asset_id=torch_spec.asset_id,
            status=AssetInstallStatus.DOWNLOADING,
            downloaded_bytes=0,
            total_bytes=torch_spec.size_bytes,
            speed_bps=0.0,
            message="正在解析依赖包（已用 3s）...",
        ),
    )
    card = AssetCardWidget(resolving_state)
    card.show()
    qapp.processEvents()

    assert card.progress_bar.minimum() == 0
    assert card.progress_bar.maximum() == 0
    assert card.progress_readout.text() == "正在解析依赖包（已用 3s）..."

    # 2. Active wheel download phase -> deterministic bar (0..1000, value > 0) + MB / GB (%) + MB/s + package stage!
    dl_bytes = int(128.4 * 1024 * 1024)
    dl_speed = 3.4 * 1024 * 1024
    downloading_state = _make_state(
        torch_spec,
        AssetDownloadProgress(
            asset_id=torch_spec.asset_id,
            status=AssetInstallStatus.DOWNLOADING,
            downloaded_bytes=dl_bytes,
            total_bytes=torch_spec.size_bytes,
            speed_bps=dl_speed,
            message="正在下载 torch==2.15.0+cu132...（已用 40s）",
        ),
    )
    card.update_state(downloading_state)
    qapp.processEvents()

    assert card.progress_bar.minimum() == 0
    assert card.progress_bar.maximum() == 1000
    assert card.progress_bar.value() > 0
    readout = card.progress_readout.text()
    assert format_bytes(dl_bytes) in readout
    assert format_bytes(torch_spec.size_bytes) in readout
    assert "(6%)" in readout
    assert "3.4 MB/s" in readout
    assert "正在下载 torch==2.15.0+cu132...（已用 40s）" in readout

    # 3. Installing (`Prepared`) phase -> deterministic >= 94% bar + installing stage message.
    install_bytes = int(torch_spec.size_bytes * 0.94)
    installing_state = _make_state(
        torch_spec,
        AssetDownloadProgress(
            asset_id=torch_spec.asset_id,
            status=AssetInstallStatus.DOWNLOADING,
            downloaded_bytes=install_bytes,
            total_bytes=torch_spec.size_bytes,
            speed_bps=12.0 * 1024 * 1024,
            message="已下载准备 38 个包，正在写入隔离环境...（已用 120s）",
        ),
    )
    card.update_state(installing_state)
    qapp.processEvents()

    assert card.progress_bar.maximum() == 1000
    assert card.progress_bar.value() == 940
    install_readout = card.progress_readout.text()
    assert "(94%)" in install_readout
    assert "12.0 MB/s" in install_readout
    assert "已下载准备 38 个包，正在写入隔离环境..." in install_readout

    # 4. `asr-env-cpu` also transitions cleanly from indeterminate resolving to deterministic downloading!
    cpu_card = AssetCardWidget(
        _make_state(
            cpu_spec,
            AssetDownloadProgress(
                asset_id=cpu_spec.asset_id,
                status=AssetInstallStatus.DOWNLOADING,
                downloaded_bytes=0,
                total_bytes=cpu_spec.size_bytes,
                speed_bps=0.0,
                message="正在解析依赖包（已用 1s）...",
            ),
        )
    )
    cpu_card.show()
    qapp.processEvents()
    assert cpu_card.progress_bar.maximum() == 0

    cpu_card.update_state(
        _make_state(
            cpu_spec,
            AssetDownloadProgress(
                asset_id=cpu_spec.asset_id,
                status=AssetInstallStatus.DOWNLOADING,
                downloaded_bytes=42 * 1024 * 1024,
                total_bytes=cpu_spec.size_bytes,
                speed_bps=5.2 * 1024 * 1024,
                message="正在下载 sherpa-onnx==2.0.3...（已用 8s）",
            ),
        )
    )
    qapp.processEvents()
    assert cpu_card.progress_bar.maximum() == 1000
    assert cpu_card.progress_bar.value() > 0
    cpu_readout = cpu_card.progress_readout.text()
    assert "42.0 MB" in cpu_readout
    assert "5.2 MB/s" in cpu_readout
    assert "正在下载 sherpa-onnx==2.0.3...（已用 8s）" in cpu_readout

    card.close()
    card.deleteLater()
    cpu_card.close()
    cpu_card.deleteLater()


def _gui_case_dynamic_app_bundles_preset_switch_loopback_install_and_extensibility(tmp_path: Path) -> None:
    from PySide6.QtWidgets import QAbstractButton

    from wield.tools.model_hub import ModelHubController, ModelHubModule
    from wield.ui_kit.theme import WieldTheme
    from wield.workbench import MainDockWindow

    qapp = _create_offscreen_qapp()
    paths = _make_paths(tmp_path)

    vad_bytes = b"BUNDLE-VAD-GUI-" * 256
    cpu_asr_bytes = b"BUNDLE-CPU-ASR-" * 256
    gpu_asr_bytes = b"BUNDLE-GPU-ASR-" * 256
    ocr_det_bytes = b"FUTURE-OCR-DET-" * 256

    with _serve_loopback(
        {
            "/vad.onnx": vad_bytes,
            "/cpu-asr.onnx": cpu_asr_bytes,
            "/gpu-asr.onnx": gpu_asr_bytes,
            "/ocr-det.onnx": ocr_det_bytes,
        },
        chunk_step=2048,
    ) as srv:
        catalog = (
            ManagedAssetSpec(
                asset_id="shared-vad",
                kind=AssetKind.VAD_MODEL,
                display_name="Shared VAD",
                engine="silero-vad",
                version="v5",
                license_spdx="MIT",
                size_bytes=len(vad_bytes),
                official_url=f"{srv.base_url}/vad.onnx",
                sha256=_sha256(vad_bytes),
                relative_target="models/vad/shared_vad.onnx",
                used_by_apps=("subtitle_studio", "voice_dictation"),
                scene_tags=("cpu", "vad"),
            ),
            ManagedAssetSpec(
                asset_id="asr-cpu-lite",
                kind=AssetKind.ASR_MODEL,
                display_name="ASR CPU Lite",
                engine="sensevoice",
                version="1.0",
                license_spdx="Apache-2.0",
                size_bytes=len(cpu_asr_bytes),
                official_url=f"{srv.base_url}/cpu-asr.onnx",
                sha256=_sha256(cpu_asr_bytes),
                relative_target="models/asr/cpu_lite.onnx",
                used_by_apps=("subtitle_studio",),
                scene_tags=("zh", "cpu"),
            ),
            ManagedAssetSpec(
                asset_id="asr-gpu-pro",
                kind=AssetKind.ASR_MODEL,
                display_name="ASR GPU Pro",
                engine="qwen3_asr_torch",
                version="1.0",
                license_spdx="Apache-2.0",
                size_bytes=len(gpu_asr_bytes),
                official_url=f"{srv.base_url}/gpu-asr.onnx",
                sha256=_sha256(gpu_asr_bytes),
                relative_target="models/asr/gpu_pro.onnx",
                used_by_apps=("subtitle_studio",),
                scene_tags=("zh", "ja", "gpu"),
            ),
            ManagedAssetSpec(
                asset_id="ocr-det-future",
                kind=AssetKind.VAD_MODEL,
                display_name="Future OCR Detector",
                engine="paddle-ocr",
                version="5.0",
                license_spdx="Apache-2.0",
                size_bytes=len(ocr_det_bytes),
                official_url=f"{srv.base_url}/ocr-det.onnx",
                sha256=_sha256(ocr_det_bytes),
                relative_target="models/ocr/det.onnx",
                used_by_apps=("batch_ocr",),
                scene_tags=("zh", "cpu"),
            ),
        )
        bundles = (
            AppBundleSpec(
                bundle_id="sub-cpu",
                app_id="subtitle_studio",
                display_name="轻量 CPU 套件",
                description="安装共享 VAD 与 CPU 轻量模型。",
                asset_ids=("shared-vad", "asr-cpu-lite"),
                default_preset=True,
            ),
            AppBundleSpec(
                bundle_id="sub-gpu",
                app_id="subtitle_studio",
                display_name="GPU 高精度套件",
                description="安装共享 VAD 与 GPU 高精度模型。",
                asset_ids=("shared-vad", "asr-gpu-pro"),
                default_preset=False,
            ),
            AppBundleSpec(
                bundle_id="ocr-single",
                app_id="batch_ocr",
                display_name="离线 OCR 套件",
                description="单预设未来应用套件示例。",
                asset_ids=("ocr-det-future",),
                default_preset=True,
            ),
            AppBundleSpec(
                bundle_id="empty-unmatched",
                app_id="snap_pin",
                display_name="空占位套件",
                description="未匹配任何目录组件的边界预设。",
                asset_ids=("does-not-exist",),
                default_preset=True,
            ),
        )
        controller = ModelHubController(paths, catalog=catalog, app_bundles=bundles, chunk_size=2048)
        theme = WieldTheme(mode="dark", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
        theme.apply_to_application(qapp)

        win = MainDockWindow(theme=theme, chrome_backend=NullWindowChromeBackend())
        hub = ModelHubModule(
            paths=paths,
            theme=theme,
            controller=controller,
            directory_opener=lambda _p: None,
            delete_confirmer=lambda _t, _b: True,
        )
        hub.register_on(win)
        win.activate_module("model_hub")
        win.show()
        qapp.processEvents()

        # Left sidebar dynamically discovers subtitle_studio, batch_ocr, snap_pin, and voice_dictation!
        assert hub.left_sidebar.app_nav_keys() == ("all", "subtitle_studio", "batch_ocr", "snap_pin", "voice_dictation")
        assert "批量离线 OCR (1)" in hub.left_sidebar.app_button("batch_ocr").text()
        assert "实时语音听写 (1)" in hub.left_sidebar.app_button("voice_dictation").text()

        # Empty / unmatched custom bundle renders disabled instead of enabled "一键安装缺失项 (0)"
        hub.left_sidebar.app_button("snap_pin").click()
        qapp.processEvents()
        assert hub.main_panel.is_bundle_strip_visible() is True
        assert "0 / 0" in hub.main_panel.bundle_readiness_label.text()
        assert hub.main_panel.bundle_action_button.isEnabled() is False
        assert hub.main_panel.bundle_action_button.text() == "暂无可安装组件"

        # voice_dictation has no registered bundles -> strip hidden, shared asset shown
        hub.left_sidebar.app_button("voice_dictation").click()
        qapp.processEvents()
        assert hub.main_panel.is_bundle_strip_visible() is False
        assert hub.main_panel.visible_asset_ids() == ["shared-vad"]
        shared_card = hub.main_panel.card_for("shared-vad")
        assert shared_card is not None
        assert "字幕工坊 · 实时语音听写 共用" in shared_card.usage_label.text()

        # subtitle_studio has 2 presets -> test gated mid-asset-#1 running state, preset-switch disable, and cancel!
        hub.left_sidebar.app_button("subtitle_studio").click()
        qapp.processEvents()
        assert hub.main_panel.is_bundle_strip_visible() is True
        assert hub.main_panel.bundle_preset_combo.isVisibleTo(hub.main_panel) is True
        gpu_idx = hub.main_panel.bundle_preset_combo.findData("sub-gpu")
        cpu_idx = hub.main_panel.bundle_preset_combo.findData("sub-cpu")
        assert gpu_idx >= 0 and cpu_idx >= 0
        hub.main_panel.bundle_preset_combo.setCurrentIndex(gpu_idx)
        qapp.processEvents()
        assert "一键安装缺失项 (2)" in hub.main_panel.bundle_action_button.text()

        # P1 regression: gate asset #1 mid-stream and verify immediate "取消安装", preset disable, and click-to-cancel!
        srv.first_chunk_sent.clear()
        srv.release_gate = threading.Event()
        hub.main_panel.bundle_action_button.click()
        qapp.processEvents()
        assert srv.first_chunk_sent.wait(timeout=3.0)
        qapp.processEvents()

        mid_snap = controller.summary()
        assert mid_snap.bundle_running is True
        assert mid_snap.active_bundle_id == "sub-gpu"
        assert hub.main_panel.bundle_action_button.text() == "取消安装"
        assert hub.main_panel.bundle_action_button.isEnabled() is True

        # Switching to another preset while sub-gpu is running disables its CTA cleanly
        hub.main_panel.bundle_preset_combo.setCurrentIndex(cpu_idx)
        qapp.processEvents()
        assert hub.main_panel.bundle_action_button.text() == "其他套件安装中..."
        assert hub.main_panel.bundle_action_button.isEnabled() is False

        # Switching back to active sub-gpu restores enabled "取消安装", and clicking cancels cleanly!
        hub.main_panel.bundle_preset_combo.setCurrentIndex(gpu_idx)
        qapp.processEvents()
        assert hub.main_panel.bundle_action_button.text() == "取消安装"
        assert hub.main_panel.bundle_action_button.isEnabled() is True

        hub.main_panel.bundle_action_button.click()
        srv.release_gate.set()
        assert controller.wait_for_idle(timeout=5.0)
        for _ in range(3):
            qapp.processEvents()
        srv.release_gate = None

        after_cancel = controller.summary()
        assert after_cancel.bundle_running is False
        assert after_cancel.active_bundle_id is None
        assert controller.get_state("shared-vad").progress.status == AssetInstallStatus.CANCELLED
        assert controller.get_state("asr-gpu-pro").progress.status == AssetInstallStatus.NOT_INSTALLED
        assert "一键安装缺失项 (2)" in hub.main_panel.bundle_action_button.text()
        assert hub.main_panel.bundle_action_button.isEnabled() is True

        # Clicking install again resumes and completes sub-gpu cleanly!
        hub.main_panel.bundle_action_button.click()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            qapp.processEvents()
            snap = controller.summary()
            if snap.bundle_readiness["sub-gpu"].all_ready and not snap.bundle_running:
                break
            time.sleep(0.02)
        qapp.processEvents()

        assert controller.summary().bundle_readiness["sub-gpu"].all_ready is True
        assert "已全部就绪" in hub.main_panel.bundle_action_button.text()
        assert hub.main_panel.bundle_action_button.isEnabled() is False
        assert "2 / 2" in hub.main_panel.bundle_readiness_label.text()

        # Switching back to CPU preset reflects shared-vad is already ready (1 / 2) and only 1 item missing!
        hub.main_panel.bundle_preset_combo.setCurrentIndex(cpu_idx)
        qapp.processEvents()
        assert "1 / 2" in hub.main_panel.bundle_readiness_label.text()
        assert "一键安装缺失项 (1)" in hub.main_panel.bundle_action_button.text()
        assert hub.main_panel.bundle_action_button.isEnabled() is True

        # Synthetic future app with 1 single preset hides redundant QComboBox and installs cleanly!
        hub.left_sidebar.app_button("batch_ocr").click()
        qapp.processEvents()
        assert hub.main_panel.is_bundle_strip_visible() is True
        assert hub.main_panel.bundle_preset_combo.isVisibleTo(hub.main_panel) is False
        assert "一键安装缺失项 (1)" in hub.main_panel.bundle_action_button.text()

        for pane in (hub.left_sidebar, hub.main_panel, hub.right_sidebar):
            for btn in pane.findChildren(QAbstractButton):
                if not btn.isVisibleTo(pane):
                    continue
                assert btn.accessibleName().strip(), f"Missing accessibleName on {btn.text()!r}"
                assert btn.toolTip().strip(), f"Missing toolTip on {btn.text()!r}"
                assert max(btn.width(), btn.minimumWidth()) >= 32, f"Narrow button {btn.text()!r}"
                assert max(btn.height(), btn.minimumHeight()) >= 32, f"Short button {btn.text()!r}"

        hub.main_panel.bundle_action_button.click()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            qapp.processEvents()
            snap = controller.summary()
            if snap.bundle_readiness["ocr-single"].all_ready and not snap.bundle_running:
                break
            time.sleep(0.02)
        qapp.processEvents()
        assert controller.summary().bundle_readiness["ocr-single"].all_ready is True
        assert "已全部就绪" in hub.main_panel.bundle_action_button.text()

        hub.shutdown()
        win.close()
        win.deleteLater()


@pytest.mark.gui
def test_model_hub_ui_dynamic_app_bundles_preset_switch_and_extensibility(tmp_path: Path) -> None:
    _exec_gui_case_in_subprocess(
        "_gui_case_dynamic_app_bundles_preset_switch_loopback_install_and_extensibility",
        tmp_path,
    )


@pytest.mark.gui
def test_model_hub_ui_cards_categories_accessibility_and_privacy_lock_banner(tmp_path: Path) -> None:
    _exec_gui_case_in_subprocess("_gui_case_cards_categories_accessibility_and_privacy_lock_banner", tmp_path)


@pytest.mark.gui
def test_model_hub_ui_loopback_download_default_asr_manual_path_custom_url_and_readonly(tmp_path: Path) -> None:
    _exec_gui_case_in_subprocess(
        "_gui_case_loopback_download_default_asr_manual_path_custom_url_and_readonly",
        tmp_path,
    )


@pytest.mark.gui
def test_model_hub_ui_hf_search_tree_inspector_download_and_privacy_lock(tmp_path: Path) -> None:
    _exec_gui_case_in_subprocess("_gui_case_hf_search_tree_inspector_download_and_privacy_lock", tmp_path)


@pytest.mark.gui
def test_model_hub_ui_component_env_live_progress_bar_and_readout(tmp_path: Path) -> None:
    _exec_gui_case_in_subprocess("_gui_case_component_env_live_progress_bar_and_readout", tmp_path)


@pytest.mark.gui
def test_settings_center_ui_live_theme_switch_paths_asr_and_license_viewer(tmp_path: Path) -> None:
    _exec_gui_case_in_subprocess(
        "_gui_case_settings_center_live_theme_switch_paths_asr_and_license_viewer",
        tmp_path,
    )


def test_model_hub_summary_never_blocks_on_sync_envs_directory_walk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`ModelHubController.summary()` must skip synchronous `envs/` walks and compute them asynchronously."""
    import wield.tools.model_hub.controller as hub_ctrl_mod

    paths = _make_paths(tmp_path)
    env_dir = paths.envs / "asr-torch-cuda"
    env_dir.mkdir(parents=True, exist_ok=True)
    (env_dir / "pyvenv.cfg").write_text("home = /fake\n", encoding="utf-8")
    py_exe = env_dir / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    py_exe.parent.mkdir(parents=True, exist_ok=True)
    py_exe.write_bytes(b"PY" * 100)
    (env_dir / ASSET_MARKER_FILENAME).write_text(
        json.dumps({"asset_id": "asr-env-torch-cuda", "disk_bytes": 123_456}),
        encoding="utf-8",
    )
    (env_dir / "extra_wheel.bin").write_bytes(b"X" * 4096)

    real_dir_bytes = hub_ctrl_mod._directory_disk_bytes
    walked_paths: list[Path] = []

    def _spy_dir_bytes(
        root: Path,
        *,
        max_entries: int = 50_000,
        cancel_event: threading.Event | None = None,
    ) -> int:
        walked_paths.append(root.resolve())
        return real_dir_bytes(root, max_entries=max_entries, cancel_event=cancel_event)

    monkeypatch.setattr(hub_ctrl_mod, "_directory_disk_bytes", _spy_dir_bytes)

    controller = ModelHubController(paths)
    snap = controller.summary()
    envs_resolved = paths.envs.resolve()
    assert envs_resolved not in walked_paths, "Startup & summary() must never synchronously walk envs/"
    assert snap.envs_bytes == 123_456

    # Trigger async background refresh -> updates exact on-disk envs_bytes cleanly.
    controller.schedule_disk_usage_refresh()
    assert controller.wait_for_idle(timeout=5.0) is True
    assert envs_resolved in walked_paths
    snap_after = controller.summary()
    assert snap_after.envs_bytes > 4096

    # cancel_all() sets scan cancellation cleanly and wait_for_idle() returns immediately.
    cancel_ev = threading.Event()
    cancel_ev.set()
    assert real_dir_bytes(env_dir, cancel_event=cancel_ev) == 0
    controller.cancel_all()
    assert controller.wait_for_idle(timeout=2.0) is True
