"""Quiet offline loopback tests for `asset_catalog` and `AssetDownloader`.

Uses an ephemeral local HTTP server bound strictly to `127.0.0.1:0` with `trust_env=False`.
Never accesses external networks, never modifies real user directories, and embeds zero local paths.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
import contextlib
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
from pathlib import Path
import re
import socket
import subprocess
import tarfile
import threading
from typing import Any
import zipfile

import pytest

from wield.core.paths import WieldPaths, resolve_paths
from wield.media.asset_catalog import (
    ASSET_INSTALL_RECIPES,
    FORBIDDEN_COMPONENT_PACKAGES,
    MANAGED_ASSETS,
    get_asset_spec,
    list_assets,
    resolve_asset_target_path,
    resolve_download_url,
)
from wield.media.downloader import (
    ASSET_MARKER_FILENAME,
    AssetChecksumError,
    AssetDownloadCancelledError,
    AssetDownloader,
    AssetDownloadError,
    OfflinePrivacyBlockedError,
    ReadOnlyAssetError,
    UnsafeArchiveError,
    compute_file_sha256,
    extract_7z_safe,
    extract_tar_safe,
    extract_zip_safe,
    is_loopback_host,
    validate_7z_listing,
)
from wield.sdk.model_types import AssetDownloadProgress, AssetInstallStatus, AssetKind, ManagedAssetSpec


class _LoopbackAssetServer:
    """In-process HTTP/1.1 loopback server supporting Range resume, chunked transfer, and redirects."""

    def __init__(
        self,
        routes: dict[str, bytes],
        *,
        redirects: dict[str, str] | None = None,
    ) -> None:
        self.routes = dict(routes)
        self.redirects = dict(redirects or {})
        self.requests: list[tuple[str, str | None]] = []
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
                outer.requests.append((self.path, range_hdr))

                if self.path in outer.redirects:
                    target = outer.redirects[self.path]
                    self.send_response(302)
                    self.send_header("Location", target)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                payload = outer.routes.get(self.path)
                if payload is None:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                total = len(payload)
                if range_hdr and range_hdr.startswith("bytes="):
                    spec = range_hdr[len("bytes=") :].strip()
                    start_str, _, end_str = spec.partition("-")
                    start = int(start_str) if start_str else 0
                    end = int(end_str) if end_str else total - 1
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
                    self._write_in_pieces(body)
                    return

                self.send_response(200)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(total))
                self.end_headers()
                self._write_in_pieces(payload)

            def _write_in_pieces(self, body: bytes) -> None:
                step = 4096
                for offset in range(0, len(body), step):
                    try:
                        self.wfile.write(body[offset : offset + step])
                        self.wfile.flush()
                    except OSError:
                        return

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
def _serve_assets(
    routes: dict[str, bytes],
    *,
    redirects: dict[str, str] | None = None,
) -> Iterator[_LoopbackAssetServer]:
    srv = _LoopbackAssetServer(routes, redirects=redirects)
    srv.start()
    try:
        yield srv
    finally:
        srv.stop()


def _make_paths(tmp_path: Path, *, models_dir: Path | None = None) -> WieldPaths:
    env: dict[str, str] = {"WIELD_HOME": str(tmp_path / "home")}
    if models_dir is not None:
        env["WIELD_MODELS_DIR"] = str(models_dir)
    paths = resolve_paths(channel="wield-dev-test", env=env, source_run=False)
    paths.ensure_dirs()
    return paths


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().lower()


def _build_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _build_tar_bz2_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:bz2") as tf:
        for name, data in entries.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


# =============================================================================
# 1. Official Asset Catalog & Path / URL Resolution
# =============================================================================


def test_curated_asset_catalog_uses_official_sources_checksums_and_clean_env() -> None:
    ids = {spec.asset_id for spec in MANAGED_ASSETS}
    assert ids == {
        "ffmpeg-essentials",
        "mpv-win64",
        "silero-vad-v5",
        "sensevoice-small-int8",
        "firered-asr2-ctc-int8",
        "qwen3-asr-1.7b-hf",
        "qwen3-forced-aligner-0.6b-hf",
        "anime-whisper-hf",
        "asr-env-cpu",
        "asr-env-torch-cuda",
        "qwen3-4b-gguf-q4km",
        "qwen3-8b-gguf-q4km",
        "qwen2.5-7b-instruct-gguf-q4km",
        "deepseek-r1-distill-qwen-7b-gguf-q4km",
    }
    # Legacy redundant default ASR cards were pruned from curated MANAGED_ASSETS (still available via HF Search).
    for pruned_id in (
        "firered-asr2-aed-int8",
        "funasr-nano-int8",
        "qwen3-asr-0.6b-int8",
        "paraformer-zh-int8",
        "whisper-large-v3-turbo-int8",
    ):
        assert pruned_id not in ids

    sha_re = re.compile(r"^[0-9a-f]{64}$")
    for spec in MANAGED_ASSETS:
        assert spec.official_url.startswith("https://")
        assert "hf-mirror" not in spec.official_url.lower()
        assert "tsinghua" not in spec.official_url.lower()
        assert "aliyun" not in spec.official_url.lower()
        recipe = ASSET_INSTALL_RECIPES[spec.asset_id]
        if recipe.archive_format == "hf_repo":
            assert spec.official_url.startswith("https://huggingface.co/")
            assert spec.hf_repo_id
            assert recipe.hf_files, f"{spec.asset_id} must declare verified hf_files"
            assert sum(f.size_bytes for f in recipe.hf_files) == spec.size_bytes
            for hf_file in recipe.hf_files:
                assert sha_re.match(hf_file.sha256), (
                    f"{spec.asset_id}/{hf_file.rel_path} must carry a verified 64-hex SHA-256"
                )
        elif spec.kind != AssetKind.COMPONENT_ENV:
            assert sha_re.match(spec.sha256), f"{spec.asset_id} must carry a verified 64-hex SHA-256"

    assert get_asset_spec("sensevoice-small-int8").default_recommended is True
    assert get_asset_spec("firered-asr2-ctc-int8").default_recommended is True
    assert get_asset_spec("qwen3-asr-1.7b-hf").default_recommended is True
    assert get_asset_spec("silero-vad-v5").default_recommended is True
    assert get_asset_spec("silero-vad-v5").official_url.startswith("https://huggingface.co/csukuangfj/vad/")
    assert len(list_assets(AssetKind.BINARY_TOOL)) == 2
    assert len(list_assets(AssetKind.ASR_MODEL)) == 5
    assert len(list_assets(AssetKind.COMPONENT_ENV)) == 2
    assert len(list_assets(AssetKind.LLM_MODEL)) == 4

    # Verify curated Qwen3-ASR 1.7B HF + ForcedAligner 0.6B HF + Torch CUDA env metadata.
    qwen3_17b = get_asset_spec("qwen3-asr-1.7b-hf")
    assert qwen3_17b.engine == "qwen3_asr_torch"
    assert qwen3_17b.hf_repo_id == "Qwen/Qwen3-ASR-1.7B-hf"
    assert qwen3_17b.license_spdx == "Apache-2.0"
    assert qwen3_17b.size_bytes == 4_087_628_216
    assert qwen3_17b.default_recommended is True
    qwen3_17b_recipe = ASSET_INSTALL_RECIPES["qwen3-asr-1.7b-hf"]
    assert len(qwen3_17b_recipe.hf_files) == 7
    assert {f.rel_path: f.sha256 for f in qwen3_17b_recipe.hf_files}["model.safetensors"] == (
        "2db53c7d81bd9b8cbc6a074e89be2c968a0d373fb4ee68bb1b1e14f7042dfee1"
    )

    aligner = get_asset_spec("qwen3-forced-aligner-0.6b-hf")
    assert aligner.engine == "qwen3_forced_aligner"
    assert aligner.hf_repo_id == "Qwen/Qwen3-ForcedAligner-0.6B-hf"
    assert aligner.license_spdx == "Apache-2.0"
    assert aligner.size_bytes == 1_847_225_867
    assert aligner.default_recommended is False
    aligner_recipe = ASSET_INSTALL_RECIPES["qwen3-forced-aligner-0.6b-hf"]
    assert len(aligner_recipe.hf_files) == 6
    assert {f.rel_path: f.sha256 for f in aligner_recipe.hf_files}["model.safetensors"] == (
        "00568245ceca5af1991d28562a75fe1ddc9bfeb041c27fda66947ea05c47fb86"
    )

    # Verify curated MIT litagin/anime-whisper (10 pinned files, exact byte sum 3,027,594,672 & SHA-256 digests).
    anime_whisper = get_asset_spec("anime-whisper-hf")
    assert anime_whisper.kind == AssetKind.ASR_MODEL
    assert anime_whisper.engine == "whisper_torch"
    assert anime_whisper.version == "22e2008a8182"
    assert anime_whisper.license_spdx == "MIT"
    assert anime_whisper.size_bytes == 3_027_594_672
    assert anime_whisper.official_url == "https://huggingface.co/litagin/anime-whisper"
    assert anime_whisper.relative_target == "models/asr/anime-whisper-hf"
    assert anime_whisper.hf_repo_id == "litagin/anime-whisper"
    assert anime_whisper.default_recommended is False
    assert anime_whisper.used_by_apps == ("subtitle_studio",)
    assert anime_whisper.scene_tags == ("ja", "anime", "gpu")

    anime_recipe = ASSET_INSTALL_RECIPES["anime-whisper-hf"]
    assert anime_recipe.archive_format == "hf_repo"
    assert len(anime_recipe.hf_files) == 10
    assert sum(f.size_bytes for f in anime_recipe.hf_files) == 3_027_594_672
    expected_anime_files = {
        "model.safetensors": (
            3_025_686_376,
            "15c672f0bf687b1c67aa14325f9c382c6919f1fce976f990513618b464a3c626",
        ),
        "added_tokens.json": (
            34_648,
            "3c51f66c4c21f9e126970078f11ae77a78c74aee8df606ee9daba86e467108e0",
        ),
        "config.json": (
            1_268,
            "1b0bf54206d648763dbadbab3fc7ff0577b0f80224f002dbbe8d8c2caa147360",
        ),
        "generation_config.json": (
            3_898,
            "4e5bccc702f2322fcb497967cff54f890dcb3053c2993884e44313655fa951e0",
        ),
        "merges.txt": (
            493_869,
            "2df2990a395e35e8dfbc7511e08c12d56018d8d04691e0133e5d63b21e154dc6",
        ),
        "normalizer.json": (
            52_666,
            "bf1c507dc8724ca9cf9903640dacfb69dae2f00edee4f21ceba106a7392f26dd",
        ),
        "preprocessor_config.json": (
            340,
            "7ccc62c6f2765af1f3b46c00c9b5894426835a05021c8b9c01eecb6dfb542711",
        ),
        "special_tokens_map.json": (
            2_186,
            "baea4ea09372eb4fca86b4e4346139fd73cb807d5087e9de0948e971739c3e74",
        ),
        "tokenizer_config.json": (
            282_863,
            "c86c7398ba7f81f784569ea0ae165e252c4a006acc56906f04e5ee3300cf043e",
        ),
        "vocab.json": (
            1_036_558,
            "e2aa043ef015641d363d8288e7c241c85e36a5c761fb303598e0710233344387",
        ),
    }
    assert {f.rel_path: (f.size_bytes, f.sha256) for f in anime_recipe.hf_files} == expected_anime_files
    assert set(anime_recipe.required_rel_paths) == set(expected_anime_files)

    assert {
        "qwen-asr",
        "soynlp",
        "qwen-omni-utils",
        "librosa",
        "soundfile",
        "soxr",
    }.issubset(FORBIDDEN_COMPONENT_PACKAGES)

    for env_id in ("asr-env-cpu", "asr-env-torch-cuda"):
        env_recipe = ASSET_INSTALL_RECIPES[env_id]
        assert any(pkg.startswith("sherpa-onnx") for pkg in env_recipe.env_packages)
        assert any(pkg.startswith("numpy") for pkg in env_recipe.env_packages)
        for pkg in env_recipe.env_packages:
            pkg_name = pkg.split("==")[0].split(">=")[0].strip().lower()
            assert pkg_name not in FORBIDDEN_COMPONENT_PACKAGES

    torch_env_spec = get_asset_spec("asr-env-torch-cuda")
    assert torch_env_spec.official_url == "https://pypi.org/simple"
    torch_env_recipe = ASSET_INSTALL_RECIPES["asr-env-torch-cuda"]
    assert torch_env_recipe.torch_backend == "auto"
    assert "torch>=2.6" in torch_env_recipe.env_packages
    assert "transformers>=5.13.0" in torch_env_recipe.env_packages


def test_resolve_asset_target_path_honors_models_dir_and_custom_urls(tmp_path: Path) -> None:
    custom_models = tmp_path / "external-drive-models"
    paths = _make_paths(tmp_path, models_dir=custom_models)

    vad_target = resolve_asset_target_path(get_asset_spec("silero-vad-v5"), paths)
    assert vad_target == custom_models.resolve() / "vad" / "silero_vad_v5.onnx"

    asr_target = resolve_asset_target_path(get_asset_spec("sensevoice-small-int8"), paths)
    assert asr_target == custom_models.resolve() / "asr" / "sensevoice-small-int8"

    ffmpeg_target = resolve_asset_target_path(get_asset_spec("ffmpeg-essentials"), paths)
    assert ffmpeg_target == paths.bin.resolve() / "ffmpeg"

    env_target = resolve_asset_target_path(get_asset_spec("asr-env-cpu"), paths)
    assert env_target == paths.envs.resolve() / "asr-cpu"

    # Custom URL override & HF_ENDPOINT rewrite (only applied to huggingface.co URLs).
    hf_spec = ManagedAssetSpec(
        asset_id="hf-sample",
        kind=AssetKind.ASR_MODEL,
        display_name="HF Sample",
        official_url="https://huggingface.co/org/repo/resolve/main/model.bin",
        relative_target="models/asr/hf-sample/model.bin",
    )
    assert resolve_download_url(hf_spec) == hf_spec.official_url
    assert (
        resolve_download_url(hf_spec, hf_endpoint="http://127.0.0.1:9999/")
        == "http://127.0.0.1:9999/org/repo/resolve/main/model.bin"
    )
    assert (
        resolve_download_url(
            hf_spec,
            custom_download_urls={"hf-sample": "http://127.0.0.1:8080/override.bin"},
            hf_endpoint="http://127.0.0.1:9999",
        )
        == "http://127.0.0.1:8080/override.bin"
    )

    bad_spec = ManagedAssetSpec(
        asset_id="bad",
        kind=AssetKind.VAD_MODEL,
        display_name="Bad",
        relative_target="models/../../escape.onnx",
    )
    with pytest.raises(ValueError, match="Unsafe relative_target"):
        resolve_asset_target_path(bad_spec, paths)


# =============================================================================
# 2. Loopback Fresh Download, Range Resume, Cancel, Async & Checksum Rejection
# =============================================================================


def test_loopback_fresh_download_ignores_env_proxies_and_verifies_sha256(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = b"WIELD-SILERO-VAD-SYNTHETIC-ONNX-" * 2048
    expected_sha = _sha256_bytes(payload)
    paths = _make_paths(tmp_path)

    # Poison proxy env vars to prove loopback downloads enforce trust_env=False!
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")

    with _serve_assets({"/silero_vad_v5.onnx": payload}) as srv:
        downloader = AssetDownloader(
            paths,
            custom_download_urls={"silero-vad-v5": f"{srv.base_url}/silero_vad_v5.onnx"},
        )
        events: list[AssetDownloadProgress] = []
        result = downloader.download_asset(
            "silero-vad-v5",
            expected_sha256=expected_sha,
            progress_callback=events.append,
            chunk_size=8192,
        )

    target = downloader.target_path_for("silero-vad-v5")
    assert result.status == AssetInstallStatus.INSTALLED
    assert result.downloaded_bytes == len(payload)
    assert target.read_bytes() == payload
    assert not downloader.part_path_for("silero-vad-v5").exists()

    statuses = [ev.status for ev in events]
    assert AssetInstallStatus.DOWNLOADING in statuses
    assert AssetInstallStatus.VERIFYING in statuses
    assert statuses[-1] == AssetInstallStatus.INSTALLED
    assert downloader.resolve_vad_model_path() == target


def test_loopback_http_range_resume_and_416_already_complete(tmp_path: Path) -> None:
    payload = bytes(range(256)) * 256  # 64 KiB deterministic payload
    expected_sha = _sha256_bytes(payload)
    paths = _make_paths(tmp_path)

    spec = ManagedAssetSpec(
        asset_id="resume-test",
        kind=AssetKind.VAD_MODEL,
        display_name="Resume Test",
        size_bytes=len(payload),
        official_url="http://127.0.0.1/placeholder",
        sha256=expected_sha,
        relative_target="models/vad/resume_test.onnx",
    )

    with _serve_assets({"/resume.bin": payload}) as srv:
        downloader = AssetDownloader(
            paths,
            catalog=(spec,),
            custom_download_urls={"resume-test": f"{srv.base_url}/resume.bin"},
        )
        # Pre-seed first 20,000 bytes in .wield.part
        part_path = downloader.part_path_for(spec)
        part_path.parent.mkdir(parents=True, exist_ok=True)
        part_path.write_bytes(payload[:20_000])

        pre_status = downloader.inspect_asset(spec)
        assert pre_status.status == AssetInstallStatus.NOT_INSTALLED
        assert pre_status.downloaded_bytes == 20_000

        res = downloader.download_asset(spec, chunk_size=8192)
        assert res.status == AssetInstallStatus.INSTALLED
        assert srv.requests[-1] == ("/resume.bin", "bytes=20000-")
        assert downloader.target_path_for(spec).read_bytes() == payload
        assert not part_path.exists()

        # Also test 416 when .part already contains 100% of the bytes on disk.
        downloader.delete_asset(spec)
        part_path.write_bytes(payload)
        res2 = downloader.download_asset(spec)
        assert res2.status == AssetInstallStatus.INSTALLED
        assert downloader.target_path_for(spec).read_bytes() == payload


def test_mid_download_cancellation_preserves_part_and_resumes_cleanly(tmp_path: Path) -> None:
    payload = b"CHUNK-DATA-0123456789ABCDEF" * 4096  # ~110 KiB
    expected_sha = _sha256_bytes(payload)
    paths = _make_paths(tmp_path)

    spec = ManagedAssetSpec(
        asset_id="cancel-test",
        kind=AssetKind.VAD_MODEL,
        display_name="Cancel Test",
        size_bytes=len(payload),
        official_url="http://127.0.0.1/placeholder",
        sha256=expected_sha,
        relative_target="models/vad/cancel_test.onnx",
    )

    with _serve_assets({"/cancel.bin": payload}) as srv:
        downloader = AssetDownloader(
            paths,
            catalog=(spec,),
            custom_download_urls={"cancel-test": f"{srv.base_url}/cancel.bin"},
        )
        cancel_ev = threading.Event()
        events: list[AssetDownloadProgress] = []

        def _on_progress(prog: AssetDownloadProgress) -> None:
            events.append(prog)
            if prog.status == AssetInstallStatus.DOWNLOADING and prog.downloaded_bytes >= 8192:
                cancel_ev.set()

        with pytest.raises(AssetDownloadCancelledError):
            downloader.download_asset(
                spec,
                progress_callback=_on_progress,
                cancel_event=cancel_ev,
                chunk_size=4096,
            )

        part_path = downloader.part_path_for(spec)
        assert part_path.is_file()
        partial_bytes = part_path.stat().st_size
        assert 0 < partial_bytes < len(payload)
        assert not downloader.target_path_for(spec).exists()
        assert events[-1].status == AssetInstallStatus.CANCELLED

        # Resume asynchronously to completion!
        async_cancel = asyncio.Event()
        done = asyncio.run(downloader.download_asset_async(spec, cancel_event=async_cancel, chunk_size=8192))
        assert done.status == AssetInstallStatus.INSTALLED
        assert srv.requests[-1] == ("/cancel.bin", f"bytes={partial_bytes}-")
        assert downloader.target_path_for(spec).read_bytes() == payload


def test_sha256_mismatch_rejects_download_and_removes_part(tmp_path: Path) -> None:
    payload = b"corrupted-model-bytes" * 100
    paths = _make_paths(tmp_path)
    events: list[AssetDownloadProgress] = []

    with _serve_assets({"/bad.onnx": payload}) as srv:
        downloader = AssetDownloader(
            paths,
            custom_download_urls={"silero-vad-v5": f"{srv.base_url}/bad.onnx"},
        )
        with pytest.raises(AssetChecksumError, match="SHA-256 mismatch"):
            downloader.download_asset(
                "silero-vad-v5",
                expected_sha256="0" * 64,
                progress_callback=events.append,
            )

    assert not downloader.target_path_for("silero-vad-v5").exists()
    assert not downloader.part_path_for("silero-vad-v5").exists()
    assert events[-1].status == AssetInstallStatus.CORRUPTED


# =============================================================================
# 3. Safe Zip / Tar.bz2 / 7z Extraction & Path-Traversal / Symlink Rejection
# =============================================================================


def test_zip_flatten_and_tar_bz2_strip_top_dir_extraction(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)

    ffmpeg_zip = _build_zip_bytes(
        {
            "ffmpeg-9.1-essentials_build/bin/ffmpeg.exe": b"MZ-FAKE-FFMPEG",
            "ffmpeg-9.1-essentials_build/bin/ffprobe.exe": b"MZ-FAKE-FFPROBE",
            "ffmpeg-9.1-essentials_build/LICENSE": b"GPLv3",
            "ffmpeg-9.1-essentials_build/doc/extra.html": b"ignored",
        }
    )
    sensevoice_tar = _build_tar_bz2_bytes(
        {
            "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2025-09-09/model.int8.onnx": b"ONNX-INT8-WEIGHTS",
            "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2025-09-09/tokens.txt": "0 <blank>\n1 你\n".encode(),
        }
    )

    with _serve_assets({"/ffmpeg.zip": ffmpeg_zip, "/sensevoice.tar.bz2": sensevoice_tar}) as srv:
        downloader = AssetDownloader(
            paths,
            custom_download_urls={
                "ffmpeg-essentials": f"{srv.base_url}/ffmpeg.zip",
                "sensevoice-small-int8": f"{srv.base_url}/sensevoice.tar.bz2",
            },
        )
        res_ff = downloader.download_asset("ffmpeg-essentials", expected_sha256=_sha256_bytes(ffmpeg_zip))
        assert res_ff.status == AssetInstallStatus.INSTALLED
        assert downloader.resolve_ffmpeg_path() == paths.bin.resolve() / "ffmpeg" / "ffmpeg.exe"
        assert downloader.resolve_ffprobe_path() == paths.bin.resolve() / "ffmpeg" / "ffprobe.exe"
        assert (paths.bin / "ffmpeg" / ASSET_MARKER_FILENAME).is_file()
        assert not (paths.bin / "ffmpeg" / "extra.html").exists()

        res_asr = downloader.download_asset("sensevoice-small-int8", expected_sha256=_sha256_bytes(sensevoice_tar))
        assert res_asr.status == AssetInstallStatus.INSTALLED
        asr_dir = downloader.resolve_asr_model_dir("sensevoice-small-int8")
        assert asr_dir is not None
        assert asr_dir == paths.models.resolve() / "asr" / "sensevoice-small-int8"
        assert (asr_dir / "model.int8.onnx").read_bytes() == b"ONNX-INT8-WEIGHTS"
        assert (asr_dir / "tokens.txt").is_file()


def test_archive_extractors_reject_path_traversal_absolute_drive_and_symlinks(tmp_path: Path) -> None:
    target = tmp_path / "out"
    drive_entry = f"{'C'}:\\evil.exe"

    # 1. Zip traversal, absolute, drive path, and symlink
    for bad_name in ("../escape.txt", "nested/../../escape.txt", "/etc/passwd", drive_entry):
        bad_zip = tmp_path / "bad.zip"
        bad_zip.write_bytes(_build_zip_bytes({bad_name: b"evil"}))
        with pytest.raises(UnsafeArchiveError):
            extract_zip_safe(bad_zip, target)
        assert not target.exists()

    symlink_zip = tmp_path / "symlink.zip"
    with zipfile.ZipFile(symlink_zip, "w") as zf:
        zinfo = zipfile.ZipInfo("link.txt")
        zinfo.external_attr = 0o120777 << 16
        zf.writestr(zinfo, "target.txt")
    with pytest.raises(UnsafeArchiveError, match="Symlink"):
        extract_zip_safe(symlink_zip, target)

    # 2. Tar traversal, symlink, and hardlink
    for bad_name in ("../../escape.bin", "/abs/path.bin", drive_entry):
        bad_tar = tmp_path / "bad.tar.bz2"
        bad_tar.write_bytes(_build_tar_bz2_bytes({bad_name: b"evil"}))
        with pytest.raises(UnsafeArchiveError):
            extract_tar_safe(bad_tar, target)
        assert not target.exists()

    sym_tar = tmp_path / "sym.tar"
    with tarfile.open(sym_tar, "w") as tf:
        sym = tarfile.TarInfo("evil-link")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "../secret"
        tf.addfile(sym)
    with pytest.raises(UnsafeArchiveError, match="Link entry"):
        extract_tar_safe(sym_tar, target)

    # 3. 7z listing validator rejects traversal, drive paths, and symlink mode flags
    with pytest.raises(UnsafeArchiveError):
        validate_7z_listing(["mpv.exe", "../escape.dll"])
    with pytest.raises(UnsafeArchiveError):
        validate_7z_listing([drive_entry])
    with pytest.raises(UnsafeArchiveError, match="Symlink"):
        validate_7z_listing(["mpv.exe"], verbose_lines=["lrwxrwxrwx 0 0 0 2026-12-06 mpv.exe -> evil"])
    assert len(validate_7z_listing(["mpv.exe", "mpv/fonts.conf"])) == 2


def test_extract_7z_safe_fails_closed_when_verbose_listing_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = tmp_path / "mpv.7z"
    archive.write_bytes(b"7z-placeholder")
    target = tmp_path / "mpv-out"
    invoked_flags: list[str] = []

    def _fake_tar_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        flag = cmd[1]
        invoked_flags.append(flag)
        if flag == "-tf":
            return subprocess.CompletedProcess(cmd, 0, stdout="mpv.exe\n", stderr="")
        if flag == "-tvf":
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="verbose listing unsupported")
        raise AssertionError(f"tar should never extract after -tvf failure: {cmd}")

    monkeypatch.setattr(subprocess, "run", _fake_tar_run)
    with pytest.raises(AssetDownloadError, match="Failed verbose listing 7z"):
        extract_7z_safe(archive, target, tar_executable="tar.exe")
    assert invoked_flags == ["-tf", "-tvf"]
    assert not target.exists()


# =============================================================================
# 4. Hard Offline Privacy Lock (0-Byte Block & Redirect / DNS Guard)
# =============================================================================


def test_offline_privacy_lock_blocks_external_urls_redirects_dns_and_component_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = _make_paths(tmp_path)
    downloader = AssetDownloader(paths, privacy_lock=True)

    # Guard DNS: external host block MUST happen with ZERO external DNS lookups!
    real_getaddrinfo = socket.getaddrinfo
    external_dns_calls: list[object] = []

    def _forbid_external_dns(host: Any, *args: Any, **kwargs: Any) -> Any:
        if str(host) in {"127.0.0.1", "::1"}:
            return real_getaddrinfo(host, *args, **kwargs)
        external_dns_calls.append(host)
        raise AssertionError(f"Unexpected external DNS lookup during Offline Privacy Lock: {host!r}")

    monkeypatch.setattr(socket, "getaddrinfo", _forbid_external_dns)

    # 1. Official GitHub external asset blocked immediately with 0 bytes & no .part file.
    events: list[AssetDownloadProgress] = []
    with pytest.raises(OfflinePrivacyBlockedError):
        downloader.download_asset("silero-vad-v5", progress_callback=events.append)
    assert external_dns_calls == []
    assert not downloader.part_path_for("silero-vad-v5").exists()
    assert events[-1].status == AssetInstallStatus.ERROR

    # 2. Component env (PyPI official index) also blocked immediately.
    with pytest.raises(OfflinePrivacyBlockedError):
        downloader.download_asset("asr-env-cpu")
    assert external_dns_calls == []

    # 3. Loopback 302 redirect to external host is blocked at OfflineGuardedTransport layer!
    with _serve_assets(
        {"/ok.bin": b"LOCAL-OK"},
        redirects={"/hop": "https://example.invalid/evil.bin"},
    ) as srv:
        local_downloader = AssetDownloader(
            paths,
            privacy_lock=True,
            custom_download_urls={
                "silero-vad-v5": f"{srv.base_url}/hop",
            },
        )
        with pytest.raises(OfflinePrivacyBlockedError):
            local_downloader.download_asset("silero-vad-v5", expected_sha256=_sha256_bytes(b"LOCAL-OK"))
        assert external_dns_calls == []

        # Direct loopback download remains allowed under privacy lock.
        ok_res = local_downloader.download_asset(
            "silero-vad-v5",
            url_override=f"{srv.base_url}/ok.bin",
            expected_sha256=_sha256_bytes(b"LOCAL-OK"),
        )
        assert ok_res.status == AssetInstallStatus.INSTALLED

    # 4. Hijacked localhost resolving to non-loopback IP is rejected!
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *_a, **_kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))],
    )
    assert is_loopback_host("localhost") is False
    assert is_loopback_host("127.0.0.1") is True
    assert is_loopback_host("::1") is True


def test_dynamic_privacy_lock_toggle_and_component_env_offline_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = _make_paths(tmp_path)

    # 1. Dynamic privacy_lock_getter responds immediately if privacy lock toggles on after client creation.
    dyn_downloader = AssetDownloader(paths, privacy_lock=False)
    client = dyn_downloader._build_client(
        url="http://127.0.0.1:8000/start",
        privacy_lock_getter=lambda: dyn_downloader.privacy_lock,
    )
    try:
        dyn_downloader.set_privacy_lock(True)
        with pytest.raises(OfflinePrivacyBlockedError):
            client.get("https://example.invalid/redirected.bin")
    finally:
        client.close()

    # 2. Component env with privacy_lock=True + loopback index strips proxy env vars & disables Python downloads.
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")
    seen_calls: list[tuple[list[str], dict[str, str]]] = []

    def _fake_uv_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        raw_env = kwargs.get("env")
        assert isinstance(raw_env, dict)
        seen_calls.append((list(cmd), dict(raw_env)))
        if cmd[1] == "venv":
            env_dir = Path(cmd[-1])
            py_path = AssetDownloader._venv_python_in_dir(env_dir)
            py_path.parent.mkdir(parents=True, exist_ok=True)
            py_path.write_bytes(b"fake-python")
            (env_dir / "pyvenv.cfg").write_text("home = fake\n", encoding="utf-8", newline="\n")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    class _FakeUvPopen:
        def __init__(self, cmd: list[str], **kwargs: object) -> None:
            raw_env = kwargs.get("env")
            assert isinstance(raw_env, dict)
            seen_calls.append((list(cmd), dict(raw_env)))
            self.returncode: int | None = 0
            self.stdout = io.BytesIO(b"")
            self.stderr = io.BytesIO(b"")

        def poll(self) -> int | None:
            return self.returncode

        def wait(self, timeout: float | None = None) -> int:
            del timeout
            return 0

        def terminate(self) -> None:
            self.returncode = -15

        def kill(self) -> None:
            self.returncode = -9

    monkeypatch.setattr(subprocess, "run", _fake_uv_run)
    monkeypatch.setattr(subprocess, "Popen", _FakeUvPopen)
    offline_dl = AssetDownloader(paths, privacy_lock=True)
    res = offline_dl.download_asset(
        "asr-env-cpu",
        url_override="http://127.0.0.1:9999/simple",
        uv_executable="uv",
    )
    assert res.status == AssetInstallStatus.INSTALLED
    assert len(seen_calls) == 2
    venv_cmd, venv_env = seen_calls[0]
    pip_cmd, pip_env = seen_calls[1]
    assert "--clear" in venv_cmd
    assert "--no-python-downloads" in venv_cmd
    assert "--index-url" in pip_cmd and "http://127.0.0.1:9999/simple" in pip_cmd
    for env_map in (venv_env, pip_env):
        for proxy_var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
            assert proxy_var not in env_map


# =============================================================================
# 5. Status Inspection, Manual Binary Overrides & Read-Only Mount Protection
# =============================================================================


def test_status_inspection_manual_overrides_and_readonly_mount_protection(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    downloader = AssetDownloader(paths)

    # Fresh status -> NOT_INSTALLED
    assert downloader.inspect_asset("silero-vad-v5").status == AssetInstallStatus.NOT_INSTALLED
    assert downloader.inspect_asset("ffmpeg-essentials").status == AssetInstallStatus.NOT_INSTALLED

    # Place empty/truncated file -> CORRUPTED
    vad_path = downloader.target_path_for("silero-vad-v5")
    vad_path.parent.mkdir(parents=True, exist_ok=True)
    vad_path.write_bytes(b"short")
    assert downloader.inspect_asset("silero-vad-v5").status == AssetInstallStatus.CORRUPTED

    # Custom spec matching size + hash -> INSTALLED, then tampered -> CORRUPTED on verify_integrity
    raw = b"VALID-ONNX-MODEL-DATA" * 16
    custom_spec = ManagedAssetSpec(
        asset_id="vad-custom",
        kind=AssetKind.VAD_MODEL,
        display_name="Custom VAD",
        size_bytes=len(raw),
        official_url="http://127.0.0.1/vad.onnx",
        sha256=_sha256_bytes(raw),
        relative_target="models/vad/custom.onnx",
    )
    custom_dl = AssetDownloader(paths, catalog=(custom_spec,))
    custom_target = custom_dl.target_path_for(custom_spec)
    custom_target.write_bytes(raw)
    assert custom_dl.inspect_asset(custom_spec, verify_integrity=True).status == AssetInstallStatus.INSTALLED
    custom_target.write_bytes(b"X" * len(raw))  # same size, wrong SHA-256
    assert custom_dl.inspect_asset(custom_spec, verify_integrity=True).status == AssetInstallStatus.CORRUPTED
    assert compute_file_sha256(custom_target) != custom_spec.sha256

    # Manual binary path override for ffmpeg resolves sibling ffprobe too, and delete NEVER removes user files!
    user_tools_dir = tmp_path / "user-external-bin"
    user_tools_dir.mkdir()
    user_ffmpeg = user_tools_dir / "ffmpeg.exe"
    user_ffprobe = user_tools_dir / "ffprobe.exe"
    user_mpv = user_tools_dir / "mpv.exe"
    user_ffmpeg.write_bytes(b"USER-FFMPEG")
    user_ffprobe.write_bytes(b"USER-FFPROBE")
    user_mpv.write_bytes(b"USER-MPV")

    downloader.set_manual_tool_path("ffmpeg", user_ffmpeg)
    downloader.set_manual_tool_path("mpv", user_mpv)
    assert downloader.resolve_ffmpeg_path() == user_ffmpeg
    assert downloader.resolve_ffprobe_path() == user_ffprobe
    assert downloader.resolve_mpv_path() == user_mpv
    assert downloader.inspect_asset("ffmpeg-essentials").status == AssetInstallStatus.INSTALLED
    assert downloader.inspect_asset("mpv-win64").status == AssetInstallStatus.INSTALLED

    # Deleting managed ffmpeg asset must NEVER touch the user's manual binaries!
    downloader.delete_asset("ffmpeg-essentials")
    assert user_ffmpeg.is_file()
    assert user_ffprobe.is_file()

    # Read-only external model mount protection: delete_asset & download_asset refuse to touch it!
    downloader.add_readonly_mount(paths.models)
    with pytest.raises(ReadOnlyAssetError):
        downloader.delete_asset("silero-vad-v5")
    with pytest.raises(ReadOnlyAssetError):
        downloader.download_asset("silero-vad-v5")
    assert vad_path.is_file()
