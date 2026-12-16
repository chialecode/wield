"""Unit & offscreen GUI tests for LLM GGUF catalog, GGUF v3 parser, HF quant picker, and Model Hub UI.

Pure-Python tests have zero top-level `PySide6` imports and make ZERO external network requests
(using `httpx.MockTransport` and `127.0.0.1:0` loopback stubs with `WIELD_QUIET=1`).
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
import contextlib
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import struct
import subprocess
import sys
import threading
import time
from typing import cast
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from wield.core.config import ConfigManager, CustomLlmModelEntry, WieldConfig, config_path_for, load_config
from wield.core.paths import WieldPaths, resolve_paths
from wield.media.asset_catalog import (
    APP_BUNDLES,
    ASSET_INSTALL_RECIPES,
    MANAGED_ASSETS,
    get_app_bundles,
    get_asset_spec,
    list_assets,
    make_custom_llm_asset_spec,
)
from wield.media.downloader import (
    AssetChecksumError,
    AssetDownloader,
    OfflinePrivacyBlockedError,
)
from wield.media.hf_hub import (
    HuggingFaceHubClient,
    group_gguf_quant_variants,
    is_permissive_llm_license,
    llm_license_notice_zh,
)
from wield.media.llm_catalog import (
    CURATED_LLM_ASSETS,
    CURATED_LLM_BUNDLES,
    CURATED_LLM_FILES,
    LLM_READY_STATUS_HINT_ZH,
    custom_llm_asset_id,
)
from wield.media.local_llm_scanner import (
    GgufParseError,
    infer_parameter_label,
    infer_quant_label_from_filename,
    parse_gguf_header,
    parse_gguf_shard_name,
    try_parse_gguf_header,
)
from wield.platform import NullWindowChromeBackend
from wield.sdk.model_types import (
    AssetDownloadProgress,
    AssetInstallStatus,
    AssetKind,
    HfRepoFileEntry,
)
from wield.tools.model_hub.controller import (
    HF_PRIVACY_LOCK_NOTICE,
    KIND_FILTER_ENTRIES,
    ModelHubController,
    ModelHubListener,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
HEX_COLOR_RE = re.compile(r"#[0-9A-Fa-f]{6}\b")
_SKIP_NO_EGL_EXIT_CODE = 77


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().lower()


def _make_paths(tmp_path: Path, *, models_dir: Path | None = None) -> WieldPaths:
    env: dict[str, str] = {"WIELD_HOME": str(tmp_path / "wield_home")}
    if models_dir is not None:
        env["WIELD_MODELS_DIR"] = str(models_dir)
    paths = resolve_paths(channel="wield-dev-test", env=env, source_run=False)
    paths.ensure_dirs()
    return paths


def build_synthetic_gguf_v3(
    *,
    version: int = 3,
    tensor_count: int = 4,
    architecture: str = "qwen3",
    name: str = "Qwen3-4B",
    size_label: str = "4B",
    context_length: int = 32768,
    file_type: int = 15,
    extra_tokens: list[str] | None = None,
    trailing_tensor_bytes: bytes = b"\x00" * 64,
) -> bytes:
    """Construct a valid minimal GGUF v2/v3 binary header + synthetic trailing payload."""

    def _pack_str(text: str) -> bytes:
        raw = text.encode("utf-8")
        return struct.pack("<Q", len(raw)) + raw

    kvs: list[bytes] = []

    def _add_str(key: str, val: str) -> None:
        kvs.append(_pack_str(key) + struct.pack("<I", 8) + _pack_str(val))

    def _add_u32(key: str, val: int) -> None:
        kvs.append(_pack_str(key) + struct.pack("<I", 4) + struct.pack("<I", val))

    def _add_str_array(key: str, items: list[str]) -> None:
        body = b"".join(_pack_str(item) for item in items)
        kvs.append(_pack_str(key) + struct.pack("<I", 9) + struct.pack("<IQ", 8, len(items)) + body)

    def _add_f32_array(key: str, values: list[float]) -> None:
        body = b"".join(struct.pack("<f", v) for v in values)
        kvs.append(_pack_str(key) + struct.pack("<I", 9) + struct.pack("<IQ", 6, len(values)) + body)

    if architecture:
        _add_str("general.architecture", architecture)
    if name:
        _add_str("general.name", name)
    if size_label:
        _add_str("general.size_label", size_label)
    if file_type >= 0:
        _add_u32("general.file_type", file_type)
    if context_length > 0 and architecture:
        _add_u32(f"{architecture}.context_length", context_length)
    if extra_tokens is not None:
        _add_str_array("tokenizer.ggml.tokens", extra_tokens)
        _add_f32_array("tokenizer.ggml.scores", [0.1 * i for i in range(len(extra_tokens))])

    header = b"GGUF" + struct.pack("<IQQ", version, tensor_count, len(kvs))
    return header + b"".join(kvs) + trailing_tensor_bytes


class _LoopbackRangeServer:
    """Minimal `127.0.0.1:0` HTTP server supporting Range resume, HF JSON routes, and gated cancel."""

    def __init__(self, routes: dict[str, bytes], *, chunk_step: int = 2048) -> None:
        self.routes = dict(routes)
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
def _serve_loopback(routes: dict[str, bytes], *, chunk_step: int = 2048) -> Iterator[_LoopbackRangeServer]:
    srv = _LoopbackRangeServer(routes, chunk_step=chunk_step)
    srv.start()
    try:
        yield srv
    finally:
        srv.stop()


def _create_offscreen_qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    os.environ.setdefault("WIELD_QUIET", "1")
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return cast(QApplication, app)


def _exec_gui_case_in_subprocess(func_name: str, tmp_path: Path) -> None:
    runner = (
        "import importlib.util, os, pathlib, sys\n"
        "os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')\n"
        "os.environ.setdefault('WIELD_QUIET', '1')\n"
        "try:\n"
        "    import PySide6.QtWidgets\n"
        "except ImportError as exc:\n"
        "    msg = str(exc)\n"
        "    if sys.platform.startswith('linux') and ('libEGL.so.1' in msg or 'libGL.so.1' in msg):\n"
        "        print(f'headless Linux runner lacks EGL for PySide6: {msg}')\n"
        f"        raise SystemExit({_SKIP_NO_EGL_EXIT_CODE})\n"
        "    raise\n"
        "spec = importlib.util.spec_from_file_location('_wield_llm_hub_gui_child', sys.argv[1])\n"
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
# 1. Curated LLM Catalog, Licenses & Pure-Python Guardrails
# =============================================================================


def test_curated_llm_catalog_integrity_official_hf_licenses_and_bundles() -> None:
    assert len(CURATED_LLM_ASSETS) == 4
    llm_ids = {spec.asset_id for spec in CURATED_LLM_ASSETS}
    assert llm_ids == {
        "qwen3-4b-gguf-q4km",
        "qwen3-8b-gguf-q4km",
        "qwen2.5-7b-instruct-gguf-q4km",
        "deepseek-r1-distill-qwen-7b-gguf-q4km",
    }

    sha_re = re.compile(r"^[0-9a-f]{64}$")
    for spec in CURATED_LLM_ASSETS:
        assert spec.kind == AssetKind.LLM_MODEL
        assert spec.engine == "gguf"
        assert spec.official_url.startswith("https://huggingface.co/")
        assert "hf-mirror" not in spec.official_url.lower()
        assert "modelscope" not in spec.official_url.lower()
        assert is_permissive_llm_license(spec.license_spdx) is True
        assert spec.used_by_apps == ("ai_workbench", "subtitle_studio")
        assert spec.relative_target.startswith("models/llm/")
        assert get_asset_spec(spec.asset_id) == spec

        file_specs = CURATED_LLM_FILES[spec.asset_id]
        recipe = ASSET_INSTALL_RECIPES[spec.asset_id]
        assert recipe.archive_format == "hf_repo"
        assert len(recipe.hf_files) == len(file_specs) >= 1
        assert sum(f.size_bytes for f in recipe.hf_files) == spec.size_bytes
        for entry in recipe.hf_files:
            assert entry.rel_path.lower().endswith(".gguf")
            assert entry.size_bytes > 0
            assert sha_re.match(entry.sha256)

    # Qwen2.5-7B-Instruct Q4_K_M is a verified 2-shard split GGUF entry!
    qwen25_recipe = ASSET_INSTALL_RECIPES["qwen2.5-7b-instruct-gguf-q4km"]
    assert len(qwen25_recipe.hf_files) == 2
    assert [f.rel_path for f in qwen25_recipe.hf_files] == [
        "qwen2.5-7b-instruct-q4_k_m-00001-of-00002.gguf",
        "qwen2.5-7b-instruct-q4_k_m-00002-of-00002.gguf",
    ]

    assert len(list_assets(AssetKind.LLM_MODEL)) == 4
    assert all(spec in MANAGED_ASSETS for spec in CURATED_LLM_ASSETS)

    # Declarative AppBundleSpec registers ai_workbench dynamically in model_hub!
    assert len(CURATED_LLM_BUNDLES) == 1
    ai_bundles = get_app_bundles("ai_workbench")
    assert [b.bundle_id for b in ai_bundles] == ["ai-workbench-local-gguf"]
    assert ai_bundles[0] in APP_BUNDLES
    assert ai_bundles[0].asset_ids == ("qwen3-4b-gguf-q4km",)

    # License warning helper distinguishes MIT/Apache-2.0 vs non-permissive/unknown licenses
    ok_label, ok_warn = llm_license_notice_zh("Apache-2.0")
    assert ok_warn is False and "Apache-2.0" in ok_label
    mit_label, mit_warn = llm_license_notice_zh("MIT")
    assert mit_warn is False and "MIT" in mit_label
    custom_label, custom_warn = llm_license_notice_zh("llama3.1")
    assert custom_warn is True and "llama3.1" in custom_label
    empty_label, empty_warn = llm_license_notice_zh("")
    assert empty_warn is True and "未标注" in empty_label

    # Custom LLM spec builder
    custom_entry = CustomLlmModelEntry(
        asset_id=custom_llm_asset_id("Qwen/Qwen3-4B-GGUF", "Q8_0"),
        display_name="Qwen3-4B-GGUF (Q8_0)",
        hf_repo_id="Qwen/Qwen3-4B-GGUF",
        quant_label="Q8_0",
        filenames=["Qwen3-4B-Q8_0.gguf"],
        license_spdx="Apache-2.0",
        relative_target="models/llm/Qwen--Qwen3-4B-GGUF-q8_0",
        size_bytes=4_280_404_704,
    )
    custom_spec = make_custom_llm_asset_spec(custom_entry)
    assert custom_spec.kind == AssetKind.LLM_MODEL
    assert custom_spec.used_by_apps == ("ai_workbench", "subtitle_studio")
    assert custom_spec.official_url == "https://huggingface.co/Qwen/Qwen3-4B-GGUF"


def test_pure_python_and_zero_hex_guardrails_on_llm_media_and_model_hub() -> None:
    media_dir = REPO_ROOT / "packages" / "wield-app" / "src" / "wield" / "media"
    for pure_file in (
        media_dir / "llm_catalog.py",
        media_dir / "local_llm_scanner.py",
        media_dir / "asset_catalog.py",
        media_dir / "hf_hub.py",
        media_dir / "downloader.py",
    ):
        tree = ast.parse(pure_file.read_text(encoding="utf-8"), filename=str(pure_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0].lower()
                    assert root not in {"pyside6", "torch", "llama_cpp", "onnxruntime"}
            elif isinstance(node, ast.ImportFrom) and node.module:
                root = node.module.split(".")[0].lower()
                assert root not in {"pyside6", "torch", "llama_cpp", "onnxruntime"}

    hub_dir = REPO_ROOT / "packages" / "wield-app" / "src" / "wield" / "tools" / "model_hub"
    for py_file in sorted(hub_dir.glob("*.py")):
        source = py_file.read_text(encoding="utf-8")
        assert HEX_COLOR_RE.findall(source) == [], f"Hardcoded hex color in {py_file.name}"


# =============================================================================
# 2. Pure-Python GGUF v2/v3 Binary Header Parser
# =============================================================================


def test_gguf_v3_header_parser_valid_corrupt_truncated_and_shard_helpers(tmp_path: Path) -> None:
    gguf_file = tmp_path / "Qwen3-4B-Q4_K_M.gguf"
    gguf_file.write_bytes(
        build_synthetic_gguf_v3(
            version=3,
            tensor_count=289,
            architecture="qwen3",
            name="Qwen3-4B",
            size_label="4B",
            context_length=40960,
            file_type=15,
            extra_tokens=["<|im_start|>", "hello", "世界"] * 100,
            trailing_tensor_bytes=b"TENSOR_DATA" * 32,
        )
    )
    info = parse_gguf_header(gguf_file)
    assert info.version == 3
    assert info.tensor_count == 289
    assert info.architecture == "qwen3"
    assert info.name == "Qwen3-4B"
    assert info.size_label == "4B"
    assert info.context_length == 40960
    assert info.file_type == 15
    assert info.quant_hint == "Q4_K_M"
    assert infer_parameter_label("Qwen3-4B-Q4_K_M.gguf", header=info) == "4B"

    # GGUF v2 + fallback quant from file_type when filename lacks quant suffix
    v2_file = tmp_path / "custom-weights.gguf"
    v2_file.write_bytes(
        build_synthetic_gguf_v3(
            version=2,
            architecture="llama",
            name="Llama-8B",
            size_label="",
            context_length=8192,
            file_type=7,
        )
    )
    v2_info = parse_gguf_header(v2_file)
    assert v2_info.version == 2
    assert v2_info.architecture == "llama"
    assert v2_info.context_length == 8192
    assert v2_info.quant_hint == "Q8_0"
    assert infer_parameter_label("Llama-3-8B-Instruct.gguf") == "8B"

    # Shard and quant name helpers
    assert parse_gguf_shard_name("qwen2.5-7b-instruct-q4_k_m-00001-of-00003.gguf") == (
        "qwen2.5-7b-instruct-q4_k_m",
        1,
        3,
    )
    assert parse_gguf_shard_name("qwen3-4b-q4_k_m.gguf") is None
    assert parse_gguf_shard_name("bad-00005-of-00003.gguf") is None
    assert infer_quant_label_from_filename("qwen2.5-7b-instruct-q5_k_m-00002-of-00002.gguf") == "Q5_K_M"
    assert infer_quant_label_from_filename("model-fp16.gguf") == "F16"

    # Corrupt magic
    bad_magic = tmp_path / "bad_magic.gguf"
    bad_magic.write_bytes(b"NOPE" + b"\x00" * 64)
    with pytest.raises(GgufParseError, match="magic"):
        parse_gguf_header(bad_magic)
    assert try_parse_gguf_header(bad_magic) is None

    # Unsupported version (v1)
    bad_ver = tmp_path / "bad_v1.gguf"
    bad_ver.write_bytes(b"GGUF" + struct.pack("<IQQ", 1, 0, 0))
    with pytest.raises(GgufParseError, match="Unsupported GGUF version"):
        parse_gguf_header(bad_ver)

    # Truncated file claiming 10 KV pairs
    truncated = tmp_path / "truncated.gguf"
    truncated.write_bytes(b"GGUF" + struct.pack("<IQQ", 3, 2, 10) + b"\x05\x00")
    with pytest.raises(GgufParseError, match="Truncated"):
        parse_gguf_header(truncated)
    assert try_parse_gguf_header(truncated) is None

    # Excessive KV count DoS guard
    huge_kv = tmp_path / "huge_kv.gguf"
    huge_kv.write_bytes(b"GGUF" + struct.pack("<IQQ", 3, 1, 999_999_999))
    with pytest.raises(GgufParseError, match="exceeds safe limit"):
        parse_gguf_header(huge_kv)

    # Too small file
    tiny = tmp_path / "tiny.gguf"
    tiny.write_bytes(b"GGUF")
    with pytest.raises(GgufParseError, match="too small"):
        parse_gguf_header(tiny)


# =============================================================================
# 3. HF GGUF Search, Quant Grouping & Privacy Lock 0-Byte Guard (MockTransport)
# =============================================================================


def test_hf_gguf_search_quant_grouping_and_privacy_lock_zero_bytes() -> None:
    calls: list[httpx.Request] = []
    search_json = [
        {
            "id": "Qwen/Qwen2.5-7B-Instruct-GGUF",
            "author": "Qwen",
            "downloads": 512_000,
            "likes": 1_820,
            "lastModified": "2025-05-20T12:00:00Z",
            "tags": ["gguf", "license:apache-2.0"],
            "cardData": {"license": "apache-2.0"},
            "siblings": [
                {"rfilename": "qwen2.5-7b-instruct-q4_k_m-00001-of-00002.gguf"},
                {"rfilename": "qwen2.5-7b-instruct-q4_k_m-00002-of-00002.gguf"},
                {"rfilename": "qwen2.5-7b-instruct-q8_0-00001-of-00003.gguf"},
            ],
        },
        {
            "id": "community/Custom-7B-GGUF",
            "author": "community",
            "downloads": 9_400,
            "likes": 45,
            "lastModified": "2025-05-18T12:00:00Z",
            "tags": ["gguf", "license:other"],
            "cardData": {"license": "other"},
            "siblings": [{"rfilename": "custom-7b-Q5_K_M.gguf"}],
        },
    ]
    tree_json = [
        {"type": "file", "path": "README.md", "size": 4096},
        {"type": "file", "path": "mmproj-model-f16.gguf", "size": 500_000_000},
        {
            "type": "file",
            "path": "qwen2.5-7b-instruct-q2_k.gguf",
            "size": 3_000_000_000,
            "lfs": {"oid": "1" * 64, "size": 3_000_000_000},
        },
        {
            "type": "file",
            "path": "qwen2.5-7b-instruct-q4_k_m-00002-of-00002.gguf",
            "size": 689_872_288,
            "lfs": {"oid": "2" * 64, "size": 689_872_288},
        },
        {
            "type": "file",
            "path": "qwen2.5-7b-instruct-q4_k_m-00001-of-00002.gguf",
            "size": 3_993_201_344,
            "lfs": {"oid": "3" * 64, "size": 3_993_201_344},
        },
        {
            "type": "file",
            "path": "qwen2.5-7b-instruct-q5_k_m.gguf",
            "size": 5_444_830_944,
            "lfs": {"oid": "4" * 64, "size": 5_444_830_944},
        },
        {
            "type": "file",
            "path": "qwen2.5-7b-instruct-q8_0-00001-of-00003.gguf",
            "size": 3_980_069_248,
            "lfs": {"oid": "5" * 64, "size": 3_980_069_248},
        },
        {
            "type": "file",
            "path": "qwen2.5-7b-instruct-q8_0-00002-of-00003.gguf",
            "size": 3_942_935_680,
            "lfs": {"oid": "6" * 64, "size": 3_942_935_680},
        },
        {
            "type": "file",
            "path": "qwen2.5-7b-instruct-q8_0-00003-of-00003.gguf",
            "size": 175_520_480,
            "lfs": {"oid": "7" * 64, "size": 175_520_480},
        },
    ]

    def _handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        path = request.url.path
        if path == "/api/models":
            qs = parse_qs(urlsplit(str(request.url)).query)
            assert qs.get("filter") == ["gguf"]
            return httpx.Response(200, json=search_json)
        if path == "/api/models/Qwen/Qwen2.5-7B-Instruct-GGUF":
            return httpx.Response(200, json=search_json[0])
        if path == "/api/models/Qwen/Qwen2.5-7B-Instruct-GGUF/tree/main":
            return httpx.Response(200, json=tree_json)
        return httpx.Response(404)

    locked = False
    client = HuggingFaceHubClient(
        privacy_lock_getter=lambda: locked,
        inner_transport=httpx.MockTransport(_handler),
    )

    repos = client.search_gguf_repos("Qwen2.5", limit=10)
    assert len(repos) == 2
    assert repos[0].repo_id == "Qwen/Qwen2.5-7B-Instruct-GGUF"
    assert repos[0].detected_engine == "gguf"
    assert is_permissive_llm_license(repos[0].license_spdx) is True
    assert is_permissive_llm_license(repos[1].license_spdx) is False

    summary, variants = client.list_gguf_repo_variants("Qwen/Qwen2.5-7B-Instruct-GGUF")
    assert summary.license_spdx == "apache-2.0"
    # mmproj excluded; Q4_K_M, Q5_K_M, Q8_0 ordered first and marked recommended, followed by Q2_K!
    assert [v.quant_label for v in variants] == ["Q4_K_M", "Q5_K_M", "Q8_0", "Q2_K"]
    assert variants[0].recommended is True
    assert variants[0].is_split is True
    assert variants[0].shard_count == 2
    assert [f.path for f in variants[0].files] == [
        "qwen2.5-7b-instruct-q4_k_m-00001-of-00002.gguf",
        "qwen2.5-7b-instruct-q4_k_m-00002-of-00002.gguf",
    ]
    assert variants[0].total_size_bytes == 3_993_201_344 + 689_872_288
    assert variants[0].files[0].sha256 == "3" * 64
    assert variants[0].files[1].sha256 == "2" * 64
    assert variants[1].recommended is True and variants[1].is_split is False
    assert variants[2].recommended is True and variants[2].shard_count == 3
    assert variants[3].recommended is False

    # Pure offline privacy lock blocks with STRICTLY 0 outbound requests!
    locked = True
    calls_before = len(calls)
    with pytest.raises(OfflinePrivacyBlockedError):
        client.search_gguf_repos("Qwen3")
    with pytest.raises(OfflinePrivacyBlockedError):
        client.fetch_gguf_variants("Qwen/Qwen2.5-7B-Instruct-GGUF")
    assert len(calls) == calls_before

    # Direct unit test of group_gguf_quant_variants deduplication & ordering
    extra_variants = group_gguf_quant_variants(
        [
            HfRepoFileEntry(path="subA/model-Q4_K_M.gguf", size_bytes=100, sha256="a" * 64, lfs=True),
            HfRepoFileEntry(path="subB/model-Q4_K_M.gguf", size_bytes=200, sha256="b" * 64, lfs=True),
        ]
    )
    assert len(extra_variants) == 2
    assert extra_variants[0].quant_label != extra_variants[1].quant_label


# =============================================================================
# 4. Multi-Shard GGUF Download, .wield.part Range Resume, SHA-256 & Persistence
# =============================================================================


def test_gguf_multi_shard_resume_sha256_corrupt_rejection_and_config_persistence(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    repo_id = "demo-org/Qwen3-Demo-GGUF"
    shard1 = build_synthetic_gguf_v3(name="Qwen3-Demo", architecture="qwen3", context_length=32768) + (b"S1" * 4096)
    shard2 = b"GGUF-SHARD-2-PAYLOAD-" * 1024
    bad_q8 = b"CORRUPTED-Q8-BYTES-" * 512

    tree = [
        {
            "type": "file",
            "path": "qwen3-demo-q4_k_m-00001-of-00002.gguf",
            "size": len(shard1),
            "lfs": {"oid": _sha256(shard1), "size": len(shard1)},
        },
        {
            "type": "file",
            "path": "qwen3-demo-q4_k_m-00002-of-00002.gguf",
            "size": len(shard2),
            "lfs": {"oid": _sha256(shard2), "size": len(shard2)},
        },
        {
            "type": "file",
            "path": "qwen3-demo-q8_0.gguf",
            "size": len(bad_q8),
            "lfs": {"oid": "f" * 64, "size": len(bad_q8)},  # deliberately mismatched SHA-256
        },
    ]
    repo_meta = {
        "id": repo_id,
        "author": "demo-org",
        "downloads": 1200,
        "likes": 55,
        "lastModified": "2025-05-20T00:00:00Z",
        "tags": ["gguf", "license:apache-2.0"],
        "cardData": {"license": "apache-2.0"},
        "siblings": [{"rfilename": item["path"]} for item in tree],
    }
    routes: dict[str, bytes] = {
        "/api/models": json.dumps([repo_meta]).encode("utf-8"),
        f"/api/models/{repo_id}": json.dumps(repo_meta).encode("utf-8"),
        f"/api/models/{repo_id}/tree/main": json.dumps(tree).encode("utf-8"),
        f"/{repo_id}/resolve/main/qwen3-demo-q4_k_m-00001-of-00002.gguf": shard1,
        f"/{repo_id}/resolve/main/qwen3-demo-q4_k_m-00002-of-00002.gguf": shard2,
        f"/{repo_id}/resolve/main/qwen3-demo-q8_0.gguf": bad_q8,
    }

    with _serve_loopback(routes, chunk_step=2048) as srv:
        mgr = ConfigManager(config_path_for(paths))
        mgr.save(WieldConfig(custom_hf_endpoint=srv.base_url))
        ctrl = ModelHubController(paths, config_manager=mgr, chunk_size=1024)

        # 1. Inspect discovers 2 GGUF variants with Q4_K_M (2 shards) recommended first
        inspected = ctrl.inspect_hf_repo(repo_id)
        assert inspected.detected_engine == "gguf"
        assert [v.quant_label for v in inspected.gguf_variants] == ["Q4_K_M", "Q8_0"]
        assert inspected.gguf_variants[0].shard_count == 2
        assert inspected.license_warning is False

        # 2. Start Q4_K_M download, pause after first chunk, cancel -> .wield.part preserved in staging
        srv.release_gate = threading.Event()
        got_bytes = threading.Event()

        def _watch(rid: str, prog: AssetDownloadProgress) -> None:
            if rid == repo_id and prog.status == AssetInstallStatus.DOWNLOADING and prog.downloaded_bytes > 0:
                got_bytes.set()

        unsub = ctrl.add_listener(ModelHubListener(on_hf_download_progress=_watch))
        assert ctrl.start_hf_repo_download(repo_id, quant_label="Q4_K_M") is True
        assert got_bytes.wait(timeout=3.0)
        unsub()
        assert ctrl.cancel_hf_repo_download(repo_id) is True
        srv.release_gate.set()
        assert ctrl.wait_for_idle(timeout=5.0)
        srv.release_gate = None

        cancel_prog = ctrl.get_hf_download_progress(repo_id)
        assert cancel_prog is not None and cancel_prog.status == AssetInstallStatus.CANCELLED
        assert cancel_prog.downloaded_bytes > 0

        # 3. Resume download -> server receives HTTP Range header -> verifies both shard SHA-256s -> atomic commit!
        res = ctrl.download_hf_repo_sync(repo_id, quant_label="Q4_K_M")
        assert res.status == AssetInstallStatus.INSTALLED
        assert LLM_READY_STATUS_HINT_ZH in res.message

        shard1_ranges = [
            rng
            for path, rng in srv.requests
            if path == f"/{repo_id}/resolve/main/qwen3-demo-q4_k_m-00001-of-00002.gguf"
        ]
        assert any(rng is not None and rng.startswith("bytes=") for rng in shard1_ranges)

        expected_asset_id = custom_llm_asset_id(repo_id, "Q4_K_M")
        cfg = load_config(config_path_for(paths))
        assert len(cfg.custom_llm_models) == 1
        entry = cfg.custom_llm_models[0]
        assert entry.asset_id == expected_asset_id
        assert entry.quant_label == "Q4_K_M"
        assert entry.filenames == [
            "qwen3-demo-q4_k_m-00001-of-00002.gguf",
            "qwen3-demo-q4_k_m-00002-of-00002.gguf",
        ]
        assert entry.relative_target.startswith("models/llm/")

        target_dir = Path(res.local_path)
        assert (target_dir / "qwen3-demo-q4_k_m-00001-of-00002.gguf").read_bytes() == shard1
        assert (target_dir / "qwen3-demo-q4_k_m-00002-of-00002.gguf").read_bytes() == shard2
        assert ctrl.get_state(expected_asset_id).progress.status == AssetInstallStatus.INSTALLED

        # Scanner discovers the downloaded 2-shard managed LLM model cleanly
        managed_llms = [r for r in ctrl.list_local_llm_models() if not r.readonly]
        assert len(managed_llms) == 1
        assert managed_llms[0].architecture == "qwen3"
        assert managed_llms[0].context_length == 32768
        assert len(managed_llms[0].shard_paths) == 2
        assert managed_llms[0].size_bytes == len(shard1) + len(shard2)

        # Setting default LLM model persists cleanly and reload preserves custom_llm_models
        ctrl.set_default_llm_model(expected_asset_id)
        assert load_config(config_path_for(paths)).llm.default_llm_model_id == expected_asset_id
        ctrl2 = ModelHubController(paths, config_manager=mgr)
        assert ctrl2.get_state(expected_asset_id).progress.status == AssetInstallStatus.INSTALLED
        assert ctrl2.get_state(expected_asset_id).is_default_llm is True

        # 4. Corrupt SHA-256 on Q8_0 rejects install cleanly via AssetChecksumError
        with pytest.raises(AssetChecksumError, match="SHA-256 mismatch"):
            ctrl.download_hf_repo_sync(repo_id, quant_label="Q8_0")
        assert all(m.quant_label != "Q8_0" for m in load_config(config_path_for(paths)).custom_llm_models)

        # 5. Deleting managed custom LLM removes disk dir + config entry + clears default_llm_model_id
        assert ctrl.delete_asset(expected_asset_id) is True
        assert not target_dir.exists()
        after_del = load_config(config_path_for(paths))
        assert after_del.custom_llm_models == []
        assert after_del.llm.default_llm_model_id == ""


def test_manual_llama_server_path_resolution_in_downloader(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    dl = AssetDownloader(paths)
    assert dl.resolve_llama_server_path(search_system_path=False) is None

    # Managed bin/llama-server fallback
    managed_bin = paths.bin / "llama-server" / ("llama-server.exe" if sys.platform == "win32" else "llama-server")
    managed_bin.parent.mkdir(parents=True, exist_ok=True)
    managed_bin.write_bytes(b"LLAMA-SERVER-BIN")
    assert dl.resolve_llama_server_path(search_system_path=False) == managed_bin

    # Manual tool_paths["llama_server"] takes precedence
    manual_bin = tmp_path / "external" / "llama-server.exe"
    manual_bin.parent.mkdir(parents=True, exist_ok=True)
    manual_bin.write_bytes(b"MANUAL-LLAMA-SERVER")
    dl.set_manual_tool_path("llama_server", manual_bin)
    assert dl.resolve_llama_server_path(search_system_path=False) == manual_bin


# =============================================================================
# 5. Offscreen Qt GUI Test: LLM Filters, HF GGUF Quant Picker & Honest Status
# =============================================================================


def _gui_case_llm_filters_hf_quant_picker_and_custom_persistence(tmp_path: Path) -> None:
    from PySide6.QtWidgets import QAbstractButton

    from wield.tools.model_hub import ModelHubModule
    from wield.ui_kit.theme import WieldTheme
    from wield.workbench import MainDockWindow

    qapp = _create_offscreen_qapp()
    paths = _make_paths(tmp_path)

    repo_id = "demo-org/Qwen3-Mini-GGUF"
    q4_bytes = build_synthetic_gguf_v3(name="Qwen3-Mini", architecture="qwen3", context_length=32768) + (b"Q4" * 1024)
    q8_bytes = build_synthetic_gguf_v3(name="Qwen3-Mini", architecture="qwen3", context_length=32768) + (b"Q8" * 1024)

    repo_meta = {
        "id": repo_id,
        "author": "demo-org",
        "downloads": 88_000,
        "likes": 310,
        "lastModified": "2025-05-21T00:00:00Z",
        "tags": ["gguf", "license:other"],
        "cardData": {"license": "other"},
        "siblings": [
            {"rfilename": "Qwen3-Mini-Q4_K_M.gguf"},
            {"rfilename": "Qwen3-Mini-Q8_0.gguf"},
        ],
    }
    tree_payload = [
        {
            "type": "file",
            "path": "Qwen3-Mini-Q4_K_M.gguf",
            "size": len(q4_bytes),
            "lfs": {"oid": _sha256(q4_bytes), "size": len(q4_bytes)},
        },
        {
            "type": "file",
            "path": "Qwen3-Mini-Q8_0.gguf",
            "size": len(q8_bytes),
            "lfs": {"oid": _sha256(q8_bytes), "size": len(q8_bytes)},
        },
    ]
    routes = {
        "/api/models": json.dumps([repo_meta]).encode("utf-8"),
        f"/api/models/{repo_id}": json.dumps(repo_meta).encode("utf-8"),
        f"/api/models/{repo_id}/tree/main": json.dumps(tree_payload).encode("utf-8"),
        f"/{repo_id}/resolve/main/Qwen3-Mini-Q4_K_M.gguf": q4_bytes,
        f"/{repo_id}/resolve/main/Qwen3-Mini-Q8_0.gguf": q8_bytes,
    }

    with _serve_loopback(routes, chunk_step=1024) as srv:
        mgr = ConfigManager(config_path_for(paths))
        mgr.save(WieldConfig(custom_hf_endpoint=srv.base_url))
        ctrl = ModelHubController(paths, config_manager=mgr, chunk_size=1024)

        theme = WieldTheme(mode="dark", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
        theme.apply_to_application(qapp)

        win = MainDockWindow(theme=theme, chrome_backend=NullWindowChromeBackend())
        hub = ModelHubModule(
            paths=paths,
            theme=theme,
            controller=ctrl,
            directory_opener=lambda _p: None,
            delete_confirmer=lambda _t, _b: True,
        )
        hub.register_on(win)
        win.activate_module("model_hub")
        win.show()
        qapp.processEvents()

        # 1. Kind filter includes "大语言模型（GGUF）" and left sidebar dynamically shows "大模型工作台"
        assert any(k == "llm_model" and "GGUF" in label for k, label in KIND_FILTER_ENTRIES)
        assert "ai_workbench" in hub.left_sidebar.app_nav_keys()
        assert "大模型工作台 (4)" in hub.left_sidebar.app_button("ai_workbench").text()

        hub.left_sidebar.app_button("ai_workbench").click()
        qapp.processEvents()
        assert hub.main_panel.is_bundle_strip_visible() is True
        assert hub.main_panel.selected_bundle_id == "ai-workbench-local-gguf"
        assert set(hub.main_panel.visible_asset_ids()) == {s.asset_id for s in CURATED_LLM_ASSETS}
        assert hub.main_panel.hf_gguf_search_cta_button.isVisibleTo(hub.main_panel) is True

        # 2. Click "从 Hugging Face 搜索 GGUF 模型" -> enters HF Search in GGUF mode!
        hub.main_panel.hf_gguf_search_cta_button.click()
        qapp.processEvents()
        assert hub.main_panel.view_mode == "hf_search"
        assert hub.main_panel.hf_search_mode == "gguf"

        hub.main_panel.hf_search_input.setText("Qwen3-Mini")
        hub.main_panel.hf_search_button.click()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            qapp.processEvents()
            if hub.main_panel.hf_result_card_for(repo_id) is not None and hub.right_sidebar.hf_quant_combo.count() == 2:
                break
            time.sleep(0.02)
        qapp.processEvents()

        assert hub.right_sidebar.hf_quant_combo.count() == 2
        assert hub.right_sidebar.selected_hf_quant_label == "Q4_K_M"
        # Non-permissive license warning badge is clearly shown
        assert "⚠" in hub.right_sidebar.hf_license_notice_label.text()

        # Switch quant picker to Q8_0 -> updates file list & download button label
        q8_idx = hub.right_sidebar.hf_quant_combo.findData("Q8_0")
        assert q8_idx >= 0
        hub.right_sidebar.hf_quant_combo.setCurrentIndex(q8_idx)
        qapp.processEvents()
        assert hub.right_sidebar.selected_hf_quant_label == "Q8_0"
        assert "Q8_0" in hub.right_sidebar.hf_download_button.text()

        # Accessibility & >=32x32 audit across all visible buttons
        for pane in (hub.left_sidebar, hub.main_panel, hub.right_sidebar):
            for btn in pane.findChildren(QAbstractButton):
                if not btn.isVisibleTo(pane):
                    continue
                assert btn.accessibleName().strip(), f"Missing accessibleName on {btn.text()!r}"
                assert btn.toolTip().strip(), f"Missing toolTip on {btn.text()!r}"
                assert max(btn.width(), btn.minimumWidth()) >= 32
                assert max(btn.height(), btn.minimumHeight()) >= 32

        # 3. Click Download -> installs Q8_0 into models/llm/ and registers custom_llm_models!
        hub.right_sidebar.hf_download_button.click()
        expected_id = custom_llm_asset_id(repo_id, "Q8_0")
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            qapp.processEvents()
            if any(st.spec.asset_id == expected_id for st in ctrl.list_states(kind_filter="llm_model")):
                break
            time.sleep(0.02)
        qapp.processEvents()

        hub.left_sidebar.app_button("ai_workbench").click()
        qapp.processEvents()
        hub.main_panel.kind_filter_button("llm_model").click()
        qapp.processEvents()
        custom_card = hub.main_panel.card_for(expected_id)
        assert custom_card is not None
        assert "已就绪" in custom_card.status_pill.text()
        assert LLM_READY_STATUS_HINT_ZH in custom_card.desc_label.text()

        # 4. Privacy lock blocks HF GGUF search & download cleanly
        hub.left_sidebar.hf_search_button.click()
        qapp.processEvents()
        win.status_bar.privacy_button.click()
        qapp.processEvents()
        assert hub.main_panel.hf_search_button.isEnabled() is False
        assert hub.right_sidebar.hf_download_button.isEnabled() is False
        assert ctrl.start_hf_search("Qwen3", gguf_only=True) is False
        assert HF_PRIVACY_LOCK_NOTICE in ctrl.hf_search_state.error

        hub.shutdown()
        win.close()
        win.deleteLater()


@pytest.mark.gui
def test_llm_model_hub_ui_filters_hf_quant_picker_and_custom_persistence(tmp_path: Path) -> None:
    _exec_gui_case_in_subprocess("_gui_case_llm_filters_hf_quant_picker_and_custom_persistence", tmp_path)
