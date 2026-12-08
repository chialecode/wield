"""Quiet loopback unit tests for multi-file `hf_repo` downloads, proxy routing, and Privacy Lock.

Uses ephemeral `127.0.0.1:0` HTTP servers and a real loopback HTTP proxy stub with `trust_env=False`.
Never accesses external networks, never mutates real user directories, and embeds zero credentials or local paths.
"""

from __future__ import annotations

from collections.abc import Iterator
import contextlib
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import queue
import socket
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
import urllib.request

import httpx
import psutil
import pytest

from wield.core.config import CustomAsrModelEntry, NetworkConfig
from wield.core.paths import WieldPaths, resolve_paths
from wield.media import downloader as downloader_mod
from wield.media.asset_catalog import (
    ASSET_INSTALL_RECIPES,
    AssetFileEntry,
    AssetInstallRecipe,
    build_hf_file_url,
    make_custom_hf_asset_spec,
)
from wield.media.downloader import (
    ASSET_MARKER_FILENAME,
    AssetChecksumError,
    AssetDownloadCancelledError,
    AssetDownloader,
    AssetDownloadError,
    OfflineGuardedTransport,
    OfflinePrivacyBlockedError,
    UnsafeArchiveError,
    parse_uv_progress_line,
)
from wield.media.network import (
    build_subprocess_proxy_env,
    detect_system_proxy,
    redact_proxy_url,
    resolve_effective_proxy,
    should_bypass_proxy,
    test_endpoint_connectivity,
    validate_proxy_url,
)
from wield.sdk.model_types import (
    AssetDownloadProgress,
    AssetInstallStatus,
    AssetKind,
    HfRepoFileEntry,
    ManagedAssetSpec,
)


def _make_paths(tmp_path: Path) -> WieldPaths:
    paths = resolve_paths(channel="wield-dev-test", env={"WIELD_HOME": str(tmp_path / "home")}, source_run=False)
    paths.ensure_dirs()
    return paths


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().lower()


class _LoopbackHfFileServer:
    """In-process `127.0.0.1:0` HTTP/1.1 server supporting GET, HEAD, and byte-range resume."""

    def __init__(self, routes: dict[str, bytes], *, head_status: int | None = None) -> None:
        self.routes = dict(routes)
        self.head_status = head_status
        self.requests: list[tuple[str, str, str | None]] = []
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

            def do_HEAD(self) -> None:
                outer.requests.append(("HEAD", self.path, None))
                if outer.head_status is not None:
                    self.send_response(outer.head_status)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                payload = outer.routes.get(self.path)
                if payload is None:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()

            def do_GET(self) -> None:
                range_hdr = self.headers.get("Range")
                outer.requests.append(("GET", self.path, range_hdr))
                payload = outer.routes.get(self.path)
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
def _serve_hf_files(routes: dict[str, bytes], *, head_status: int | None = None) -> Iterator[_LoopbackHfFileServer]:
    srv = _LoopbackHfFileServer(routes, head_status=head_status)
    srv.start()
    try:
        yield srv
    finally:
        srv.stop()


class _LoopbackHttpProxyServer:
    """Minimal RFC 7230 HTTP forward proxy on `127.0.0.1:0` serving synthetic responses."""

    def __init__(self, responses: dict[str, bytes]) -> None:
        self.responses = dict(responses)
        self.received_targets: list[str] = []
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def proxy_url(self) -> str:
        assert self._server is not None
        host, port = self._server.server_address[:2]
        host_str = host.decode("ascii") if isinstance(host, bytes) else str(host)
        return f"http://{host_str}:{port}"

    def start(self) -> None:
        outer = self

        class _ProxyHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:
                del format, args

            def do_GET(self) -> None:
                outer.received_targets.append(self.path)
                body = outer.responses.get(self.path)
                if body is None:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_HEAD(self) -> None:
                outer.received_targets.append(f"HEAD {self.path}")
                body = outer.responses.get(self.path)
                if body is None:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _ProxyHandler)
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
def _serve_http_proxy(responses: dict[str, bytes]) -> Iterator[_LoopbackHttpProxyServer]:
    srv = _LoopbackHttpProxyServer(responses)
    srv.start()
    try:
        yield srv
    finally:
        srv.stop()


# =============================================================================
# 1. Multi-File `hf_repo` Download, Cancel & `.part` Resume, SHA-256 & HF_ENDPOINT
# =============================================================================


def test_hf_repo_multi_file_download_with_nested_tokenizer_and_hf_endpoint_rewrite(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    repo_id = "csukuangfj2/sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25"
    conv_bytes = b"CONV-FRONTEND-ONNX-" * 2048
    enc_bytes = b"ENCODER-INT8-ONNX-" * 2048
    dec_bytes = b"DECODER-INT8-ONNX-" * 2048
    vocab_bytes = b'{"hello": 1}\n'
    merges_bytes = b"#version: 0.2\na b\n"

    files = (
        HfRepoFileEntry(
            path="conv_frontend.onnx", size_bytes=len(conv_bytes), sha256=_sha256_bytes(conv_bytes), lfs=True
        ),
        HfRepoFileEntry(path="encoder.int8.onnx", size_bytes=len(enc_bytes), sha256=_sha256_bytes(enc_bytes), lfs=True),
        HfRepoFileEntry(path="decoder.int8.onnx", size_bytes=len(dec_bytes), sha256=_sha256_bytes(dec_bytes), lfs=True),
        HfRepoFileEntry(path="tokenizer/vocab.json", size_bytes=len(vocab_bytes), sha256=_sha256_bytes(vocab_bytes)),
        HfRepoFileEntry(path="tokenizer/merges.txt", size_bytes=len(merges_bytes), sha256=_sha256_bytes(merges_bytes)),
    )
    routes = {
        f"/{repo_id}/resolve/main/conv_frontend.onnx": conv_bytes,
        f"/{repo_id}/resolve/main/encoder.int8.onnx": enc_bytes,
        f"/{repo_id}/resolve/main/decoder.int8.onnx": dec_bytes,
        f"/{repo_id}/resolve/main/tokenizer/vocab.json": vocab_bytes,
        f"/{repo_id}/resolve/main/tokenizer/merges.txt": merges_bytes,
    }

    with _serve_hf_files(routes) as srv:
        # Verify HF_ENDPOINT rewrite helper directly.
        assert (
            build_hf_file_url(repo_id, "tokenizer/vocab.json", hf_endpoint=srv.base_url)
            == f"{srv.base_url}/{repo_id}/resolve/main/tokenizer/vocab.json"
        )
        assert (
            build_hf_file_url(repo_id, "encoder.int8.onnx", base_override_url=f"{srv.base_url}/custom-mirror")
            == f"{srv.base_url}/custom-mirror/resolve/main/encoder.int8.onnx"
        )

        downloader = AssetDownloader(paths, custom_hf_endpoint=srv.base_url)
        target_dir = paths.models / "asr" / "qwen3-custom"
        events: list[AssetDownloadProgress] = []
        result = downloader.download_hf_repo_files(
            repo_id,
            files,
            target_dir,
            asset_id="qwen3-custom",
            engine="qwen3_asr",
            progress_cb=events.append,
            chunk_size=4096,
        )

    assert result.status == AssetInstallStatus.INSTALLED
    total_expected = sum(f.size_bytes for f in files)
    assert result.downloaded_bytes == total_expected
    assert (target_dir / "conv_frontend.onnx").read_bytes() == conv_bytes
    assert (target_dir / "encoder.int8.onnx").read_bytes() == enc_bytes
    assert (target_dir / "decoder.int8.onnx").read_bytes() == dec_bytes
    assert (target_dir / "tokenizer" / "vocab.json").read_bytes() == vocab_bytes
    assert (target_dir / "tokenizer" / "merges.txt").read_bytes() == merges_bytes
    assert not (target_dir.parent / f"{target_dir.name}.wield-staging").exists()

    marker = json.loads((target_dir / ASSET_MARKER_FILENAME).read_text(encoding="utf-8"))
    assert marker["asset_id"] == "qwen3-custom"
    assert marker["hf_repo_id"] == repo_id
    assert marker["files"]["tokenizer/vocab.json"] == _sha256_bytes(vocab_bytes)

    # CustomAsrModelEntry helper builds a clean ManagedAssetSpec.
    custom_spec = make_custom_hf_asset_spec(
        CustomAsrModelEntry(
            asset_id="qwen3-custom",
            display_name="Qwen3 Custom",
            hf_repo_id=repo_id,
            engine="qwen3_asr",
            license_spdx="Apache-2.0",
            size_bytes=total_expected,
        )
    )
    assert custom_spec.hf_repo_id == repo_id
    assert custom_spec.relative_target.startswith("models/asr/hf/")


def test_hf_repo_cancel_preserves_staging_and_resumes_via_range(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    repo_id = "csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2025-09-09"
    model_bytes = b"SENSEVOICE-INT8-WEIGHTS-01234567" * 4096  # 128 KiB
    tokens_bytes = b"<blank> 0\n\xe4\xb8\xad 1\n" * 64

    files = (
        AssetFileEntry(rel_path="tokens.txt", size_bytes=len(tokens_bytes), sha256=_sha256_bytes(tokens_bytes)),
        AssetFileEntry(rel_path="model.int8.onnx", size_bytes=len(model_bytes), sha256=_sha256_bytes(model_bytes)),
    )
    routes = {
        f"/{repo_id}/resolve/main/tokens.txt": tokens_bytes,
        f"/{repo_id}/resolve/main/model.int8.onnx": model_bytes,
    }

    with _serve_hf_files(routes) as srv:
        downloader = AssetDownloader(paths, custom_hf_endpoint=srv.base_url)
        target_dir = paths.models / "asr" / "sensevoice-resume"
        staging_dir = target_dir.parent / f"{target_dir.name}.wield-staging"
        cancel_ev = threading.Event()
        seen_events: list[AssetDownloadProgress] = []

        def _on_progress(prog: AssetDownloadProgress) -> None:
            seen_events.append(prog)
            if prog.status == AssetInstallStatus.DOWNLOADING and prog.downloaded_bytes >= len(tokens_bytes) + 16_384:
                cancel_ev.set()

        with pytest.raises(AssetDownloadCancelledError):
            downloader.download_hf_repo_files(
                repo_id,
                files,
                target_dir,
                asset_id="sensevoice-resume",
                progress_cb=_on_progress,
                cancel_event=cancel_ev,
                chunk_size=4096,
            )

        assert seen_events[-1].status == AssetInstallStatus.CANCELLED
        assert not target_dir.exists()
        assert (staging_dir / "tokens.txt").is_file()
        part_model = staging_dir / "model.int8.onnx.wield.part"
        assert part_model.is_file()
        partial_bytes = part_model.stat().st_size
        assert 0 < partial_bytes < len(model_bytes)

        # Resume: tokens.txt is skipped (already verified in staging), model.int8.onnx resumes via Range!
        req_count_before = len(srv.requests)
        done = downloader.download_hf_repo_files(
            repo_id,
            files,
            target_dir,
            asset_id="sensevoice-resume",
            chunk_size=8192,
        )
        resumed_reqs = srv.requests[req_count_before:]
        assert done.status == AssetInstallStatus.INSTALLED
        assert len(resumed_reqs) == 1
        assert resumed_reqs[0] == ("GET", f"/{repo_id}/resolve/main/model.int8.onnx", f"bytes={partial_bytes}-")
        assert (target_dir / "tokens.txt").read_bytes() == tokens_bytes
        assert (target_dir / "model.int8.onnx").read_bytes() == model_bytes
        assert not staging_dir.exists()


def test_hf_repo_per_file_sha256_failure_and_traversal_rejection(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    repo_id = "owner/bad-hash-model"
    good_tokens = b"a 0\n"
    bad_weights = b"CORRUPTED-WEIGHTS" * 512

    routes = {
        f"/{repo_id}/resolve/main/tokens.txt": good_tokens,
        f"/{repo_id}/resolve/main/model.int8.onnx": bad_weights,
    }
    files = (
        HfRepoFileEntry(path="tokens.txt", size_bytes=len(good_tokens), sha256=_sha256_bytes(good_tokens)),
        HfRepoFileEntry(path="model.int8.onnx", size_bytes=len(bad_weights), sha256="0" * 64),
    )

    with _serve_hf_files(routes) as srv:
        downloader = AssetDownloader(paths, custom_hf_endpoint=srv.base_url)
        target_dir = paths.models / "asr" / "bad-model"
        events: list[AssetDownloadProgress] = []
        with pytest.raises(AssetChecksumError, match="model.int8.onnx"):
            downloader.download_hf_repo_files(
                repo_id,
                files,
                target_dir,
                asset_id="bad-model",
                progress_cb=events.append,
            )

        assert events[-1].status == AssetInstallStatus.CORRUPTED
        assert not target_dir.exists()
        staging_dir = target_dir.parent / f"{target_dir.name}.wield-staging"
        assert not (staging_dir / "model.int8.onnx.wield.part").exists()

        # Path traversal in HF file entry is rejected before any network request.
        with pytest.raises(UnsafeArchiveError):
            downloader.download_hf_repo_files(
                repo_id,
                (HfRepoFileEntry(path="../escape.onnx", size_bytes=16, sha256="a" * 64),),
                target_dir,
                asset_id="evil-model",
            )


# =============================================================================
# 2. Proxy Routing, Loopback Bypass, Offline Privacy Lock 0-Byte Defense & Subprocess Env
# =============================================================================


def test_privacy_lock_beats_configured_proxy_with_zero_bytes_sent(tmp_path: Path) -> None:
    """Hard invariant: privacy_lock=True blocks external traffic BEFORE touching any configured proxy."""
    proxy_bytes_received = 0
    proxy_stop = threading.Event()
    proxy_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    proxy_sock.bind(("127.0.0.1", 0))
    proxy_port = int(proxy_sock.getsockname()[1])
    proxy_sock.listen(4)
    proxy_sock.settimeout(0.05)

    def _listen_proxy() -> None:
        nonlocal proxy_bytes_received
        while not proxy_stop.is_set():
            try:
                conn, _ = proxy_sock.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with conn:
                conn.settimeout(0.2)
                with contextlib.suppress(OSError):
                    proxy_bytes_received += len(conn.recv(4096))

    thread = threading.Thread(target=_listen_proxy, daemon=True)
    thread.start()

    try:
        net_cfg = NetworkConfig(proxy_mode="custom", proxy_url=f"http://127.0.0.1:{proxy_port}")
        transport = OfflineGuardedTransport(
            privacy_lock_getter=lambda: True,
            network_config_getter=lambda: net_cfg,
        )
        with httpx.Client(transport=transport, trust_env=False) as client:
            with pytest.raises(OfflinePrivacyBlockedError):
                client.get("http://example.invalid/model.onnx")

        # Also test via test_endpoint_connectivity and AssetDownloader.
        with pytest.raises(OfflinePrivacyBlockedError):
            test_endpoint_connectivity(
                "https://huggingface.co",
                network_cfg=net_cfg,
                privacy_lock=True,
            )

        paths = _make_paths(tmp_path)
        dl = AssetDownloader(paths, privacy_lock=True, network_config_getter=lambda: net_cfg)
        with pytest.raises(OfflinePrivacyBlockedError):
            dl.download_asset("sensevoice-small-int8")

        assert proxy_bytes_received == 0
    finally:
        proxy_stop.set()
        proxy_sock.close()
        thread.join(timeout=2.0)


def test_loopback_bypasses_dead_proxy_and_real_loopback_http_proxy_forwards_external(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = b"LOOPBACK-DIRECT-OK"
    proxied_body = b"PROXIED-EXTERNAL-PAYLOAD"

    # Poison ambient env proxies to prove trust_env=False is always enforced.
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")

    with _serve_hf_files({"/health": payload}, head_status=405) as local_srv:
        # 1. Dead custom proxy configured -> loopback request STILL succeeds directly!
        dead_proxy_cfg = NetworkConfig(proxy_mode="custom", proxy_url="http://127.0.0.1:1")
        transport = OfflineGuardedTransport(
            privacy_lock_getter=lambda: False,
            network_config_getter=lambda: dead_proxy_cfg,
        )
        with httpx.Client(transport=transport, trust_env=False) as client:
            resp = client.get(f"{local_srv.base_url}/health")
            assert resp.status_code == 200
            assert resp.content == payload

        # Also test test_endpoint_connectivity HEAD->GET 405 fallback on loopback.
        ok, status, detail = test_endpoint_connectivity(
            f"{local_srv.base_url}/health",
            network_cfg=dead_proxy_cfg,
            privacy_lock=False,
        )
        assert ok is True
        assert status == 200
        assert "HTTP 200" in detail

    # 2. Real loopback HTTP forward proxy receives external HTTP request when privacy_lock=False!
    target_url = "http://example.invalid/repo/resolve/main/tokens.txt"
    with _serve_http_proxy({target_url: proxied_body}) as proxy_srv:
        custom_cfg = NetworkConfig(proxy_mode="custom", proxy_url=proxy_srv.proxy_url)
        proxied_transport = OfflineGuardedTransport(
            privacy_lock_getter=lambda: False,
            network_config_getter=lambda: custom_cfg,
        )
        with httpx.Client(transport=proxied_transport, trust_env=False) as client:
            resp = client.get(target_url)
            assert resp.status_code == 200
            assert resp.content == proxied_body
        assert target_url in proxy_srv.received_targets

        # Connectivity probe through real proxy also succeeds.
        ok_p, status_p, _ = test_endpoint_connectivity(
            target_url,
            network_cfg=custom_cfg,
            privacy_lock=False,
        )
        assert ok_p is True
        assert status_p == 200

        # AssetDownloader downloading an external URL routes through the configured proxy.
        paths = _make_paths(tmp_path)
        dl = AssetDownloader(
            paths,
            privacy_lock=False,
            custom_download_urls={"silero-vad-v5": target_url},
            network_config_getter=lambda: custom_cfg,
        )
        res = dl.download_asset("silero-vad-v5", expected_sha256=_sha256_bytes(proxied_body))
        assert res.status == AssetInstallStatus.INSTALLED
        assert dl.target_path_for("silero-vad-v5").read_bytes() == proxied_body


def test_proxy_validation_redaction_bypass_detection_and_subprocess_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Valid proxy URLs including SOCKS5 / SOCKS5h (powered by MIT socksio).
    for valid in (
        "http://127.0.0.1:8080",
        "https://proxy.example.test:8443",
        "socks5://127.0.0.1:1080",
        "socks5h://127.0.0.1:1080",
    ):
        assert validate_proxy_url(valid) == valid

    # Reject empty, unsupported scheme, missing host, invalid port, and embedded credentials.
    cred_proxy = "http://" + "demo_user" + ":" + "demo_secret" + "@127.0.0.1:8080"
    for invalid in ("", "ftp://127.0.0.1:8080", "http://:8080", "socks5://", cred_proxy):
        with pytest.raises(ValueError):
            validate_proxy_url(invalid)

    # Redaction removes embedded credentials safely without losing host/port.
    assert redact_proxy_url(cred_proxy) == "http://127.0.0.1:8080"
    assert redact_proxy_url("socks5h://" + "alice" + ":" + "pw" + "@[::1]:1080") == "socks5h://[::1]:1080"
    assert redact_proxy_url("") == ""

    # 2. Loopback & no_proxy bypass rules.
    assert should_bypass_proxy("127.0.0.1") is True
    assert should_bypass_proxy("::1") is True
    assert should_bypass_proxy("localhost") is True
    assert should_bypass_proxy("api.internal.test", "internal.test") is True
    assert should_bypass_proxy("notinternal.test", "internal.test") is False
    assert should_bypass_proxy("sub.example.org", ".example.org") is True
    assert should_bypass_proxy("a.b.corp.test", "*.corp.test") is True
    assert should_bypass_proxy("10.0.5.9", "10.0.0.0/8") is True
    assert should_bypass_proxy("intranet", "<local>") is True
    assert should_bypass_proxy("huggingface.co", "*") is True

    # 3. System proxy detection with credential redaction in summary.
    monkeypatch.setattr(
        urllib.request,
        "getproxies",
        lambda: {"http": cred_proxy, "https": cred_proxy, "no": "corp.internal"},
    )
    monkeypatch.setenv("NO_PROXY", "extra.local")
    sys_info = detect_system_proxy()
    assert sys_info.enabled is True
    assert sys_info.summary == "http://127.0.0.1:8080"
    assert "demo_secret" not in sys_info.summary
    assert "corp.internal" in sys_info.no_proxy
    assert "extra.local" in sys_info.no_proxy

    # resolve_effective_proxy respects privacy_lock, direct, system, custom, and no_proxy.
    sys_cfg = NetworkConfig(proxy_mode="system", no_proxy="skip.example.test")
    assert resolve_effective_proxy(sys_cfg, "https://huggingface.co/api", privacy_lock=True) is None
    assert resolve_effective_proxy(sys_cfg, "http://127.0.0.1:11480/healthz", privacy_lock=False) is None
    assert resolve_effective_proxy(sys_cfg, "https://skip.example.test/x", privacy_lock=False) is None
    assert resolve_effective_proxy(sys_cfg, "https://huggingface.co/api", privacy_lock=False) == cred_proxy
    assert resolve_effective_proxy(NetworkConfig(proxy_mode="direct"), "https://huggingface.co/api") is None

    # 4. build_subprocess_proxy_env
    base = {
        "PATH": "usr/bin",
        "HTTP_PROXY": "http://ambient.invalid:8080",
        "https_proxy": "http://ambient.invalid:8080",
        "ALL_PROXY": "socks5://ambient.invalid:1080",
    }
    with pytest.raises(OfflinePrivacyBlockedError):
        build_subprocess_proxy_env(
            base, NetworkConfig(proxy_mode="custom", proxy_url="http://127.0.0.1:8080"), privacy_lock=True
        )

    direct_env = build_subprocess_proxy_env(base, NetworkConfig(proxy_mode="direct"), privacy_lock=False)
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        assert var not in direct_env

    custom_env = build_subprocess_proxy_env(
        base,
        NetworkConfig(proxy_mode="custom", proxy_url="socks5h://127.0.0.1:1080", no_proxy="local.test"),
        privacy_lock=False,
    )
    assert custom_env["HTTPS_PROXY"] == "socks5h://127.0.0.1:1080"
    assert custom_env["https_proxy"] == "socks5h://127.0.0.1:1080"
    assert custom_env["ALL_PROXY"] == "socks5h://127.0.0.1:1080"
    for loopback_tok in ("127.0.0.1", "localhost", "::1", "local.test"):
        assert loopback_tok in custom_env["NO_PROXY"]
        assert loopback_tok in custom_env["no_proxy"]

    # 5. Component env install passes custom proxy env to uv when privacy_lock=False & external index.
    seen_envs: list[dict[str, str]] = []

    def _fake_uv(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        raw_env = kwargs.get("env")
        assert isinstance(raw_env, dict)
        seen_envs.append(dict(raw_env))
        if cmd[1] == "venv":
            env_dir = Path(cmd[-1])
            py_path = AssetDownloader._venv_python_in_dir(env_dir)
            py_path.parent.mkdir(parents=True, exist_ok=True)
            py_path.write_bytes(b"fake-python")
            (env_dir / "pyvenv.cfg").write_text("home = fake\n", encoding="utf-8", newline="\n")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    class _FakeUvPopen:
        def __init__(self, cmd: list[str], **kwargs: object) -> None:
            del cmd
            raw_env = kwargs.get("env")
            assert isinstance(raw_env, dict)
            seen_envs.append(dict(raw_env))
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

    monkeypatch.setattr(subprocess, "run", _fake_uv)
    monkeypatch.setattr(subprocess, "Popen", _FakeUvPopen)
    paths = _make_paths(tmp_path)
    dl = AssetDownloader(
        paths,
        privacy_lock=False,
        network_config_getter=lambda: NetworkConfig(proxy_mode="custom", proxy_url="http://127.0.0.1:8080"),
    )
    res = dl.download_asset("asr-env-cpu", uv_executable="uv")
    assert res.status == AssetInstallStatus.INSTALLED
    assert len(seen_envs) == 2
    assert seen_envs[1]["HTTPS_PROXY"] == "http://127.0.0.1:8080"
    assert "127.0.0.1" in seen_envs[1]["NO_PROXY"]


class _FakeSubprocessPopen:
    """Deterministic `subprocess.Popen` fake supporting sync, error, bounded stderr, and cancel waits."""

    def __init__(
        self,
        cmd: list[str],
        *,
        returncode: int = 0,
        stdout: bytes = b"",
        stderr: bytes = b"",
        block_until: threading.Event | None = None,
    ) -> None:
        self.args = list(cmd)
        self._final_rc = returncode
        self._block_until = block_until
        self.terminated = False
        self.killed = False
        self.returncode: int | None = None if block_until is not None else returncode
        self.stdout = io.BytesIO(stdout)
        self.stderr = io.BytesIO(stderr)

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        if self._block_until is not None and self.returncode is None:
            if not self._block_until.wait(timeout=timeout):
                raise subprocess.TimeoutExpired(self.args, timeout or 0.0)
            if self.returncode is None:
                self.returncode = self._final_rc
        if self.returncode is None:
            self.returncode = self._final_rc
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        self.returncode = -15
        if self._block_until is not None:
            self._block_until.set()

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9
        if self._block_until is not None:
            self._block_until.set()


def test_component_env_torch_cuda_uses_torch_backend_never_extra_index_and_blocks_banned_pkgs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_cmds: list[list[str]] = []
    seen_envs: list[dict[str, str]] = []

    def _fake_uv_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen_cmds.append(list(cmd))
        raw_env = kwargs.get("env")
        assert isinstance(raw_env, dict)
        seen_envs.append(dict(raw_env))
        if cmd[1] == "venv":
            env_dir = Path(cmd[-1])
            py_path = AssetDownloader._venv_python_in_dir(env_dir)
            py_path.parent.mkdir(parents=True, exist_ok=True)
            py_path.write_bytes(b"fake-python")
            (env_dir / "pyvenv.cfg").write_text("home = fake\n", encoding="utf-8", newline="\n")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    def _fake_uv_popen(cmd: list[str], **kwargs: object) -> _FakeSubprocessPopen:
        seen_cmds.append(list(cmd))
        raw_env = kwargs.get("env")
        assert isinstance(raw_env, dict)
        seen_envs.append(dict(raw_env))
        return _FakeSubprocessPopen(cmd, returncode=0)

    monkeypatch.setattr(subprocess, "run", _fake_uv_run)
    monkeypatch.setattr(subprocess, "Popen", _fake_uv_popen)
    paths = _make_paths(tmp_path)
    dl = AssetDownloader(
        paths,
        privacy_lock=False,
        network_config_getter=lambda: NetworkConfig(proxy_mode="custom", proxy_url="socks5h://127.0.0.1:1080"),
    )

    # 1. Privacy lock blocks `asr-env-torch-cuda` with zero subprocesses spawned (even with loopback override).
    with pytest.raises(OfflinePrivacyBlockedError):
        dl.download_asset("asr-env-torch-cuda", privacy_lock=True, uv_executable="uv")
    with pytest.raises(OfflinePrivacyBlockedError):
        dl.download_asset(
            "asr-env-torch-cuda",
            privacy_lock=True,
            url_override="http://127.0.0.1:9999/simple",
            uv_executable="uv",
        )
    assert seen_cmds == []

    # 2. Normal install emits `uv venv --clear` + `--torch-backend auto`, NEVER `--default-index`/`--extra-index-url`!
    progress_events: list[AssetDownloadProgress] = []
    res = dl.download_asset("asr-env-torch-cuda", uv_executable="uv", progress_callback=progress_events.append)
    assert res.status == AssetInstallStatus.INSTALLED
    assert len(seen_cmds) == 2
    venv_cmd = seen_cmds[0]
    pip_cmd = seen_cmds[1]
    assert venv_cmd[:4] == ["uv", "venv", "--clear", "--python"]
    assert pip_cmd[:3] == ["uv", "pip", "install"]
    assert "--torch-backend" in pip_cmd
    assert pip_cmd[pip_cmd.index("--torch-backend") + 1] == "auto"
    assert "--default-index" not in pip_cmd
    assert "--extra-index-url" not in pip_cmd
    assert "--index-url" not in pip_cmd
    assert "torch>=2.6" in pip_cmd
    assert "transformers>=5.13.0" in pip_cmd
    assert seen_envs[1]["HTTPS_PROXY"] == "socks5h://127.0.0.1:1080"
    assert "127.0.0.1" in seen_envs[1]["NO_PROXY"]
    assert any("Installing PyTorch CUDA packages (~2 GB on first run)..." in ev.message for ev in progress_events)

    # 2b. Echoing `https://pypi.org/simple` or `https://download.pytorch.org/whl` MUST NEVER inject `--default-index`!
    for ignored_override in (
        "https://pypi.org/simple",
        "https://pypi.org/simple/",
        "https://download.pytorch.org/whl",
        "https://download.pytorch.org/whl/cu128",
    ):
        seen_cmds.clear()
        res_ignored = dl.download_asset(
            "asr-env-torch-cuda",
            url_override=ignored_override,
            uv_executable="uv",
        )
        assert res_ignored.status == AssetInstallStatus.INSTALLED
        pip_cmd = seen_cmds[1]
        assert "--torch-backend" in pip_cmd
        assert "--default-index" not in pip_cmd
        assert "--extra-index-url" not in pip_cmd

    # 2c. A genuine custom PyPI mirror URL (distinct from official PyPI & PyTorch hosts) DOES pass `--default-index`.
    seen_cmds.clear()
    mirror_url = "https://mirror.example.test/simple"
    res_mirror = dl.download_asset(
        "asr-env-torch-cuda",
        url_override=mirror_url,
        uv_executable="uv",
    )
    assert res_mirror.status == AssetInstallStatus.INSTALLED
    mirror_pip_cmd = seen_cmds[1]
    assert "--torch-backend" in mirror_pip_cmd
    assert mirror_pip_cmd[mirror_pip_cmd.index("--default-index") + 1] == mirror_url
    assert "--extra-index-url" not in mirror_pip_cmd

    # 3. Every Red Line #2 banned package caught by the probe is hard-blocked before spawning `uv`.
    seen_cmds.clear()
    for banned_pkg in ("qwen-asr>=0.0.6", "soynlp", "qwen-omni-utils", "librosa>=1.0", "soundfile", "soxr", "av"):
        bad_id = f"bad-env-{banned_pkg.split('>')[0]}"
        bad_spec = ManagedAssetSpec(
            asset_id=bad_id,
            kind=AssetKind.COMPONENT_ENV,
            display_name="Bad Env",
            engine="torch-cuda",
            official_url="https://pypi.org/simple",
            relative_target=f"envs/{bad_id}",
        )
        bad_recipe = AssetInstallRecipe(
            asset_id=bad_id,
            archive_format="component_env",
            required_rel_paths=("pyvenv.cfg",),
            torch_backend="auto",
            env_packages=("torch>=2.6", banned_pkg),
        )
        monkeypatch.setitem(ASSET_INSTALL_RECIPES, bad_id, bad_recipe)
        with pytest.raises(AssetDownloadError, match="forbidden package"):
            dl.download_asset(bad_spec, uv_executable="uv")
    assert seen_cmds == []


def test_component_env_failed_install_cleans_up_venv_retry_clears_and_cancel_terminates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = _make_paths(tmp_path)
    dl = AssetDownloader(paths, privacy_lock=False)
    target_path = dl.target_path_for("asr-env-torch-cuda")

    venv_cmds: list[list[str]] = []
    pip_attempt = 0

    def _fake_uv_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        venv_cmds.append(list(cmd))
        assert cmd[:3] == ["uv", "venv", "--clear"]
        env_dir = Path(cmd[-1])
        py_path = AssetDownloader._venv_python_in_dir(env_dir)
        py_path.parent.mkdir(parents=True, exist_ok=True)
        py_path.write_bytes(b"fake-python")
        (env_dir / "pyvenv.cfg").write_text("home = fake\n", encoding="utf-8", newline="\n")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    # 1. Attempt 1: `uv pip install` fails with >64 KiB stderr -> bounded capture, incomplete venv deleted!
    noisy_tail = b"TAIL-MARKER: transformers resolution failed\n"
    oversized_stderr = (b"X" * (96 * 1024)) + noisy_tail

    def _fake_uv_popen_fail_then_succeed(cmd: list[str], **kwargs: object) -> _FakeSubprocessPopen:
        nonlocal pip_attempt
        del kwargs
        pip_attempt += 1
        if pip_attempt == 1:
            return _FakeSubprocessPopen(cmd, returncode=1, stderr=oversized_stderr)
        return _FakeSubprocessPopen(cmd, returncode=0)

    monkeypatch.setattr(subprocess, "run", _fake_uv_run)
    monkeypatch.setattr(subprocess, "Popen", _fake_uv_popen_fail_then_succeed)

    with pytest.raises(AssetDownloadError, match="TAIL-MARKER") as exc_info:
        dl.download_asset("asr-env-torch-cuda", uv_executable="uv")
    # Bounded 64 KiB cap ensures massive uv logs never explode memory or error strings.
    assert len(str(exc_info.value)) < (65 * 1024)
    assert not target_path.exists()
    assert dl.inspect_asset("asr-env-torch-cuda").status == AssetInstallStatus.NOT_INSTALLED

    # 2. Attempt 2: Retry passes `--clear` to `uv venv` and succeeds cleanly!
    res_retry = dl.download_asset("asr-env-torch-cuda", uv_executable="uv")
    assert res_retry.status == AssetInstallStatus.INSTALLED
    assert len(venv_cmds) == 2
    assert "--clear" in venv_cmds[1]
    assert dl.inspect_asset("asr-env-torch-cuda").status == AssetInstallStatus.INSTALLED

    # 3. Pre-existing zombie venv missing completion marker (e.g. from older build) reports CORRUPTED, not INSTALLED!
    (target_path / ASSET_MARKER_FILENAME).unlink()
    assert dl.inspect_asset("asr-env-torch-cuda").status == AssetInstallStatus.CORRUPTED
    res_repaired = dl.download_asset("asr-env-torch-cuda", uv_executable="uv")
    assert res_repaired.status == AssetInstallStatus.INSTALLED
    assert dl.inspect_asset("asr-env-torch-cuda").status == AssetInstallStatus.INSTALLED

    # 4. Mid-install cancellation terminates `uv pip install` subprocess and cleans up incomplete venv!
    dl.delete_asset("asr-env-torch-cuda")
    block_gate = threading.Event()
    started_gate = threading.Event()
    spawned_procs: list[_FakeSubprocessPopen] = []

    def _fake_blocking_popen(cmd: list[str], **kwargs: object) -> _FakeSubprocessPopen:
        del kwargs
        proc = _FakeSubprocessPopen(cmd, returncode=0, block_until=block_gate)
        spawned_procs.append(proc)
        started_gate.set()
        return proc

    monkeypatch.setattr(subprocess, "Popen", _fake_blocking_popen)
    cancel_ev = threading.Event()

    def _trigger_cancel() -> None:
        if started_gate.wait(timeout=3.0):
            cancel_ev.set()

    canceller = threading.Thread(target=_trigger_cancel, daemon=True)
    canceller.start()
    try:
        with pytest.raises(AssetDownloadCancelledError):
            dl.download_asset("asr-env-torch-cuda", cancel_event=cancel_ev, uv_executable="uv")
    finally:
        block_gate.set()
        canceller.join(timeout=2.0)

    assert len(spawned_procs) == 1
    assert spawned_procs[0].terminated is True
    assert not target_path.exists()
    assert dl.inspect_asset("asr-env-torch-cuda").status == AssetInstallStatus.NOT_INSTALLED


def test_parse_uv_progress_line_all_stages_and_io_write_bytes_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    assert parse_uv_progress_line("DEBUG Solving with installed Python version: 3.12.11") == (
        "resolving",
        "正在解析依赖包...",
    )
    assert parse_uv_progress_line("Using Python 3.12.11 environment at: envs/asr-torch-cuda") == (
        "resolving",
        "正在解析依赖包...",
    )
    assert parse_uv_progress_line("Resolved 42 packages in 1.15s") == (
        "resolved",
        "已解析 42 个依赖包，正在准备下载...",
    )
    assert parse_uv_progress_line("\x1b[32mResolved 1 package in 12ms\x1b[0m") == (
        "resolved",
        "已解析 1 个依赖包，正在准备下载...",
    )
    assert parse_uv_progress_line("DEBUG Identified uncached distribution: torch==2.15.0+cu132") == (
        "downloading",
        "正在下载 torch==2.15.0+cu132...",
    )
    assert parse_uv_progress_line("DEBUG Identified uncached distribution: transformers 5.13.0") == (
        "downloading",
        "正在下载 transformers==5.13.0...",
    )
    assert parse_uv_progress_line("Prepared 42 packages in 48.20s") == (
        "installing",
        "已下载准备 42 个包，正在写入隔离环境...",
    )
    assert parse_uv_progress_line("Installed 42 packages in 2.30s") == (
        "installed",
        "已完成 42 个依赖包安装",
    )
    assert parse_uv_progress_line("") is None
    assert parse_uv_progress_line("   ") is None
    assert parse_uv_progress_line("DEBUG Checking cache freshness") is None

    # `_read_process_io_write_bytes` returns 0 safely for non-positive PIDs or missing/erroring processes.
    assert downloader_mod._read_process_io_write_bytes(0) == 0
    assert downloader_mod._read_process_io_write_bytes(-1) == 0

    class _FakeProc:
        def __init__(self, pid: int) -> None:
            self.pid = pid

        def io_counters(self) -> object:
            return SimpleNamespace(write_bytes=987_654_321)

    monkeypatch.setattr(psutil, "Process", _FakeProc)
    assert downloader_mod._read_process_io_write_bytes(1234) == 987_654_321

    def _raise_no_such_proc(_pid: int) -> object:
        raise psutil.NoSuchProcess(1234)

    monkeypatch.setattr(psutil, "Process", _raise_no_such_proc)
    assert downloader_mod._read_process_io_write_bytes(1234) == 0


def test_component_env_streams_live_uv_progress_bytes_speed_and_prefers_torch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = _make_paths(tmp_path)
    dl = AssetDownloader(paths, privacy_lock=False)
    torch_spec = dl.get_spec("asr-env-torch-cuda")

    seen_pip_cmds: list[list[str]] = []
    progress_events: list[AssetDownloadProgress] = []
    stage_seen: dict[str, threading.Event] = {
        "resolving": threading.Event(),
        "downloading_torch": threading.Event(),
        "installing": threading.Event(),
        "installed": threading.Event(),
    }

    def _on_progress(ev: AssetDownloadProgress) -> None:
        progress_events.append(ev)
        if "正在解析依赖包" in ev.message:
            stage_seen["resolving"].set()
        if "正在下载 torch==2.15.0+cu132..." in ev.message:
            stage_seen["downloading_torch"].set()
        if "已下载准备 6 个包，正在写入隔离环境..." in ev.message:
            stage_seen["installing"].set()
        if "已完成 6 个依赖包安装" in ev.message:
            stage_seen["installed"].set()

    def _fake_uv_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        if cmd[1] == "venv":
            env_dir = Path(cmd[-1])
            py_path = AssetDownloader._venv_python_in_dir(env_dir)
            py_path.parent.mkdir(parents=True, exist_ok=True)
            py_path.write_bytes(b"fake-python")
            (env_dir / "pyvenv.cfg").write_text("home = fake\n", encoding="utf-8", newline="\n")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    class _QueueStream:
        def __init__(self, chunks: queue.Queue[bytes]) -> None:
            self._chunks = chunks

        def read1(self, _size: int = 4096) -> bytes:
            return self._chunks.get()

        def read(self, _size: int = 4096) -> bytes:
            return self._chunks.get()

        def close(self) -> None:
            pass

    current_io_write = [0]

    def _fake_io_write(pid: int) -> int:
        assert pid == 424242
        return current_io_write[0]

    class _StreamingUvPopen:
        def __init__(self, cmd: list[str], **kwargs: object) -> None:
            del kwargs
            seen_pip_cmds.append(list(cmd))
            self.args = list(cmd)
            self.pid = 424242
            self.returncode: int | None = None
            self._step = 0
            self._stderr_queue: queue.Queue[bytes] = queue.Queue()
            self.stdout = io.BytesIO(b"")
            self.stderr = _QueueStream(self._stderr_queue)

        def poll(self) -> int | None:
            return self.returncode

        def wait(self, timeout: float | None = None) -> int:
            del timeout
            step = self._step
            self._step += 1
            if step == 0:
                self._stderr_queue.put(
                    b"Using Python 3.12.11 environment at: envs/asr-torch-cuda\n"
                    b"DEBUG Solving with installed Python version: 3.12.11\n"
                )
                assert stage_seen["resolving"].wait(timeout=2.0)
                # Even non-zero metadata IO during resolving must keep downloaded_bytes == 0.
                current_io_write[0] = 4 * 1024 * 1024
                raise subprocess.TimeoutExpired(self.args, 0.35)
            if step == 1:
                # Log torch BEFORE a small package to verify heavy torch stays featured!
                self._stderr_queue.put(
                    b"Resolved 6 packages in 0.80s\n"
                    b"DEBUG Identified uncached distribution: numpy==2.2.0\n"
                    b"DEBUG Identified uncached distribution: torch==2.15.0+cu132\n"
                    b"DEBUG Identified uncached distribution: filelock==3.16.1\n"
                )
                assert stage_seen["downloading_torch"].wait(timeout=2.0)
                time.sleep(0.06)
                current_io_write[0] = 128 * 1024 * 1024
                raise subprocess.TimeoutExpired(self.args, 0.35)
            if step == 2:
                time.sleep(0.06)
                current_io_write[0] = 320 * 1024 * 1024
                raise subprocess.TimeoutExpired(self.args, 0.35)
            if step == 3:
                self._stderr_queue.put(b"Prepared 6 packages in 12.00s\n")
                assert stage_seen["installing"].wait(timeout=2.0)
                current_io_write[0] = 350 * 1024 * 1024
                raise subprocess.TimeoutExpired(self.args, 0.35)
            self._stderr_queue.put(b"Installed 6 packages in 1.10s\n")
            self._stderr_queue.put(b"")
            assert stage_seen["installed"].wait(timeout=2.0)
            self.returncode = 0
            return 0

        def terminate(self) -> None:
            self.returncode = -15
            self._stderr_queue.put(b"")

        def kill(self) -> None:
            self.returncode = -9
            self._stderr_queue.put(b"")

    monkeypatch.setattr(subprocess, "run", _fake_uv_run)
    monkeypatch.setattr(subprocess, "Popen", _StreamingUvPopen)
    monkeypatch.setattr(downloader_mod, "_read_process_io_write_bytes", _fake_io_write)

    res = dl.download_asset("asr-env-torch-cuda", uv_executable="uv", progress_callback=_on_progress)
    assert res.status == AssetInstallStatus.INSTALLED
    assert res.downloaded_bytes == torch_spec.size_bytes
    assert len(seen_pip_cmds) == 1
    pip_cmd = seen_pip_cmds[0]
    assert pip_cmd[:6] == ["uv", "pip", "install", "--color", "never", "-v"]
    assert "--torch-backend" in pip_cmd
    assert "--default-index" not in pip_cmd
    assert "--extra-index-url" not in pip_cmd

    # 1. Resolving events strictly keep downloaded_bytes == 0 with elapsed readout.
    resolving_events = [ev for ev in progress_events if "正在解析依赖包（已用" in ev.message]
    assert resolving_events
    assert all(ev.downloaded_bytes == 0 for ev in resolving_events)

    # 2. Active downloading polls emit deterministic clamped bytes, positive speed, and keep `torch==...` visible!
    dl_byte_events = [
        ev
        for ev in progress_events
        if ev.status == AssetInstallStatus.DOWNLOADING
        and ev.downloaded_bytes > 0
        and "正在下载 torch==2.15.0+cu132..." in ev.message
    ]
    assert len(dl_byte_events) >= 2
    assert any(ev.downloaded_bytes == 128 * 1024 * 1024 for ev in dl_byte_events)
    assert any(ev.downloaded_bytes == 320 * 1024 * 1024 for ev in dl_byte_events)
    assert all(ev.total_bytes == torch_spec.size_bytes for ev in dl_byte_events)
    assert all(ev.speed_bps >= 0.0 for ev in dl_byte_events)
    assert any(ev.speed_bps > 0.0 for ev in dl_byte_events)
    assert not any("filelock==3.16.1" in ev.message for ev in dl_byte_events)

    # 3. Installing phase (`Prepared`) clamps to at least 94% floor while staying strictly below total_bytes.
    installing_events = [
        ev
        for ev in progress_events
        if ev.status == AssetInstallStatus.DOWNLOADING and "已下载准备 6 个包，正在写入隔离环境..." in ev.message
    ]
    assert installing_events
    expected_floor = int(torch_spec.size_bytes * 0.94)
    assert any(expected_floor <= ev.downloaded_bytes < torch_spec.size_bytes for ev in installing_events)

    # 4. `asr-env-cpu` also passes `--color never -v` alongside `--index-url`.
    cpu_cmds: list[list[str]] = []

    def _fake_cpu_popen(cmd: list[str], **kwargs: object) -> _FakeSubprocessPopen:
        del kwargs
        cpu_cmds.append(list(cmd))
        return _FakeSubprocessPopen(
            cmd,
            returncode=0,
            stderr=b"Resolved 2 packages in 0.2s\nDEBUG Identified uncached distribution: sherpa-onnx==2.0.3\n",
        )

    monkeypatch.setattr(subprocess, "Popen", _fake_cpu_popen)
    cpu_events: list[AssetDownloadProgress] = []
    cpu_res = dl.download_asset("asr-env-cpu", uv_executable="uv", progress_callback=cpu_events.append)
    assert cpu_res.status == AssetInstallStatus.INSTALLED
    assert cpu_cmds and cpu_cmds[0][:6] == ["uv", "pip", "install", "--color", "never", "-v"]
    assert "--index-url" in cpu_cmds[0]
    assert any("正在下载 sherpa-onnx==2.0.3..." in ev.message for ev in cpu_events)


def test_component_env_inspect_is_o1_without_recursive_venv_walk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`inspect_asset()` on an installed component env must NEVER walk thousands of venv files."""
    paths = _make_paths(tmp_path)
    dl = AssetDownloader(paths, privacy_lock=False)
    torch_spec = dl.get_spec("asr-env-torch-cuda")
    env_dir = dl.target_path_for(torch_spec)
    env_dir.mkdir(parents=True, exist_ok=True)
    (env_dir / "pyvenv.cfg").write_text("home = /fake\n", encoding="utf-8")
    py_exe = env_dir / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    py_exe.parent.mkdir(parents=True, exist_ok=True)
    py_exe.write_bytes(b"PY")
    (env_dir / ASSET_MARKER_FILENAME).write_text(
        json.dumps({"asset_id": "asr-env-torch-cuda", "disk_bytes": 3_456_789_012}),
        encoding="utf-8",
    )

    def _forbid_rglob(self: Path, pattern: str) -> object:
        raise AssertionError(f"rglob({pattern!r}) must never be called during component_env inspect on {self}")

    monkeypatch.setattr(Path, "rglob", _forbid_rglob)

    inspected = dl.inspect_asset("asr-env-torch-cuda")
    assert inspected.status == AssetInstallStatus.INSTALLED
    assert inspected.downloaded_bytes == 3_456_789_012
    assert inspected.total_bytes == 3_456_789_012

    # Fallback cleanly to `spec.size_bytes` when legacy marker has no `disk_bytes`.
    (env_dir / ASSET_MARKER_FILENAME).write_text(json.dumps({"asset_id": "asr-env-torch-cuda"}), encoding="utf-8")
    inspected_legacy = dl.inspect_asset("asr-env-torch-cuda")
    assert inspected_legacy.status == AssetInstallStatus.INSTALLED
    assert inspected_legacy.downloaded_bytes == torch_spec.size_bytes
