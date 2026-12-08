"""Quiet loopback unit tests for `wield.media.hf_hub` and HF engine/file-tree helpers."""

from __future__ import annotations

from collections.abc import Iterator
import contextlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
import threading
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from wield.core.config import NetworkConfig
from wield.media.asset_catalog import detect_sherpa_engine_from_files, select_runtime_hf_files
from wield.media.downloader import OfflinePrivacyBlockedError
from wield.media.hf_hub import HuggingFaceHubClient, parse_hf_query_or_repo
from wield.sdk.model_types import HfRepoFileEntry


class _LoopbackHfApiServer:
    """In-process `127.0.0.1:0` mock Hugging Face Hub REST API server."""

    def __init__(self, json_routes: dict[str, object]) -> None:
        self.json_routes = dict(json_routes)
        self.seen_requests: list[tuple[str, dict[str, list[str]]]] = []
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
                parsed = urlsplit(self.path)
                params = parse_qs(parsed.query)
                outer.seen_requests.append((parsed.path, params))
                payload = outer.json_routes.get(parsed.path)
                if payload is None:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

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
def _serve_hf_api(json_routes: dict[str, object]) -> Iterator[_LoopbackHfApiServer]:
    srv = _LoopbackHfApiServer(json_routes)
    srv.start()
    try:
        yield srv
    finally:
        srv.stop()


def test_parse_hf_query_or_repo_slugs_urls_and_free_text() -> None:
    assert parse_hf_query_or_repo("csukuangfj/sherpa-onnx-whisper-turbo") == (
        "csukuangfj/sherpa-onnx-whisper-turbo",
        "",
    )
    assert parse_hf_query_or_repo("https://huggingface.co/csukuangfj2/sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25") == (
        "csukuangfj2/sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25",
        "",
    )
    assert parse_hf_query_or_repo("https://huggingface.co/csukuangfj/sherpa-onnx-whisper-turbo/tree/main") == (
        "csukuangfj/sherpa-onnx-whisper-turbo",
        "",
    )
    assert parse_hf_query_or_repo("https://huggingface.co/csukuangfj/vad/blob/main/silero_vad_v5.onnx") == (
        "csukuangfj/vad",
        "",
    )
    assert parse_hf_query_or_repo("sherpa-onnx zh int8") == (None, "sherpa-onnx zh int8")
    assert parse_hf_query_or_repo("https://huggingface.co/datasets/org/audio") == (
        None,
        "https://huggingface.co/datasets/org/audio",
    )
    assert parse_hf_query_or_repo("   ") == (None, "")


def test_detect_sherpa_engine_from_files_covers_all_9_engines_and_rejects_unsupported() -> None:
    cases: list[tuple[str, list[str], str]] = [
        (
            "csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2025-09-09",
            ["model.int8.onnx", "tokens.txt", "test_wavs/zh.wav"],
            "sensevoice",
        ),
        (
            "csukuangfj/sherpa-onnx-paraformer-zh-int8-2025-10-07",
            ["model.int8.onnx", "tokens.txt"],
            "paraformer",
        ),
        (
            "csukuangfj2/sherpa-onnx-fire-red-asr2-ctc-zh_en-int8-2026-02-25",
            ["model.int8.onnx", "tokens.txt"],
            "firered_asr2_ctc",
        ),
        (
            "csukuangfj2/sherpa-onnx-fire-red-asr2-zh_en-int8-2026-02-26",
            ["encoder.int8.onnx", "decoder.int8.onnx", "tokens.txt"],
            "firered_asr2_aed",
        ),
        (
            "csukuangfj/sherpa-onnx-funasr-nano-int8-2025-12-30",
            ["encoder_adaptor.int8.onnx", "llm.int8.onnx", "embedding.int8.onnx", "Qwen3-0.6B/tokenizer.json"],
            "funasr_nano",
        ),
        (
            "csukuangfj2/sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25",
            ["conv_frontend.onnx", "encoder.int8.onnx", "decoder.int8.onnx", "tokenizer/vocab.json"],
            "qwen3_asr",
        ),
        (
            "csukuangfj/sherpa-onnx-rumble-2-flash-int8-2026-12-04",
            ["conv_frontend.onnx", "encoder.int8.onnx", "decoder.int8.onnx", "tokenizer/tokenizer.json"],
            "qwen3_asr",
        ),
        (
            "csukuangfj/sherpa-onnx-whisper-turbo",
            ["turbo-encoder.int8.onnx", "turbo-decoder.int8.onnx", "turbo-tokens.txt"],
            "whisper",
        ),
        (
            "csukuangfj2/sherpa-onnx-x-asr-zipformer-transducer-zh-en-punct-int8-2026-06-03",
            [
                "encoder-epoch-99-avg-1.int8.onnx",
                "decoder-epoch-99-avg-1.onnx",
                "joiner-epoch-99-avg-1.int8.onnx",
                "tokens.txt",
            ],
            "transducer",
        ),
        (
            "csukuangfj2/sherpa-onnx-cohere-transcribe-14-lang-int8-2026-04-01",
            ["encoder.int8.onnx", "encoder.int8.onnx.data", "decoder.int8.onnx", "tokens.txt"],
            "cohere_transcribe",
        ),
        (
            "Qwen/Qwen3-ASR-1.7B-hf",
            [
                "chat_template.jinja",
                "config.json",
                "generation_config.json",
                "model.safetensors",
                "processor_config.json",
                "tokenizer.json",
                "tokenizer_config.json",
            ],
            "qwen3_asr_torch",
        ),
        (
            "Qwen/Qwen3-ASR-0.6B-hf",
            ["config.json", "model.safetensors", "tokenizer.json"],
            "qwen3_asr_torch",
        ),
        (
            "Qwen/Qwen3-ForcedAligner-0.6B-hf",
            ["config.json", "model.safetensors", "processor_config.json", "tokenizer.json"],
            "qwen3_forced_aligner",
        ),
        (
            "litagin/anime-whisper",
            [
                "config.json",
                "generation_config.json",
                "merges.txt",
                "model.safetensors",
                "preprocessor_config.json",
                "tokenizer_config.json",
                "vocab.json",
            ],
            "whisper_torch",
        ),
        (
            "kotoba-tech/kotoba-whisper-v2.2",
            ["config.json", "model.safetensors", "preprocessor_config.json", "vocab.json"],
            "whisper_torch",
        ),
        (
            "Qwen/Qwen3-ASR-1.7B",
            ["config.json", "model-00001-of-00002.safetensors", "model.safetensors.index.json", "vocab.json"],
            "",
        ),
        (
            "org/raw-pytorch-asr",
            ["model.safetensors", "config.json", "README.md"],
            "",
        ),
    ]
    for repo_id, paths, expected in cases:
        assert detect_sherpa_engine_from_files(paths, repo_id=repo_id) == expected


def test_select_runtime_hf_files_prunes_samples_docs_and_redundant_fp32_weights() -> None:
    # Whisper turbo repo: keep ONLY the 3 INT8 runtime files, drop FP32 + 2.6GB weights + test_wavs + dotfiles!
    whisper_entries = (
        HfRepoFileEntry(".gitattributes", 1608),
        HfRepoFileEntry("README.md", 200),
        HfRepoFileEntry("test_wavs/0.wav", 212_044),
        HfRepoFileEntry("test_wavs/trans.txt", 449),
        HfRepoFileEntry("turbo-decoder.int8.onnx", 361_080_764, "2" * 64, True),
        HfRepoFileEntry("turbo-decoder.onnx", 636_209_532, "3" * 64, True),
        HfRepoFileEntry("turbo-encoder.int8.onnx", 674_716_297, "4" * 64, True),
        HfRepoFileEntry("turbo-encoder.onnx", 735_920, "5" * 64, True),
        HfRepoFileEntry("turbo-encoder.weights", 2_600_325_120, "6" * 64, True),
        HfRepoFileEntry("turbo-tokens.txt", 816_730),
    )
    selected_whisper = select_runtime_hf_files(whisper_entries, detected_engine="whisper")
    assert [f.path for f in selected_whisper] == [
        "turbo-decoder.int8.onnx",
        "turbo-encoder.int8.onnx",
        "turbo-tokens.txt",
    ]

    # Cohere transcribe keeps external .int8.onnx.data; transducer keeps FP32 decoder when no INT8 decoder exists.
    cohere_entries = (
        HfRepoFileEntry("encoder.int8.onnx", 3_090_822, "a" * 64, True),
        HfRepoFileEntry("encoder.int8.onnx.data", 2_731_503_072, "b" * 64, True),
        HfRepoFileEntry("decoder.int8.onnx", 153_250_705, "c" * 64, True),
        HfRepoFileEntry("tokens.txt", 207_437),
        HfRepoFileEntry("export.py", 1_234),
    )
    selected_cohere = select_runtime_hf_files(cohere_entries, detected_engine="cohere_transcribe")
    assert [f.path for f in selected_cohere] == [
        "decoder.int8.onnx",
        "encoder.int8.onnx",
        "encoder.int8.onnx.data",
        "tokens.txt",
    ]

    transducer_entries = (
        HfRepoFileEntry("encoder-epoch-99-avg-1.int8.onnx", 161_744_450, "d" * 64, True),
        HfRepoFileEntry("decoder-epoch-99-avg-1.onnx", 11_309_084, "e" * 64, True),
        HfRepoFileEntry("joiner-epoch-99-avg-1.int8.onnx", 2_581_422, "f" * 64, True),
        HfRepoFileEntry("bpe.model", 119_265, "1" * 64, True),
        HfRepoFileEntry("tokens.txt", 58_806),
    )
    selected_trans = select_runtime_hf_files(transducer_entries, detected_engine="transducer")
    assert len(selected_trans) == 5

    # Qwen3-ASR Transformers-native safetensors repos keep weights, index, configs, jinja, and tokenizer files
    # while skipping README, dotfiles, images, and test_wavs.
    qwen3_hf_entries = (
        HfRepoFileEntry(".gitattributes", 1570),
        HfRepoFileEntry("README.md", 16_538),
        HfRepoFileEntry("images/arch.png", 42_000),
        HfRepoFileEntry("test_wavs/sample.wav", 64_000),
        HfRepoFileEntry("chat_template.jinja", 1434),
        HfRepoFileEntry("chat_template.json", 1161),
        HfRepoFileEntry("config.json", 2399),
        HfRepoFileEntry("generation_config.json", 165),
        HfRepoFileEntry("preprocessor_config.json", 330),
        HfRepoFileEntry("processor_config.json", 487),
        HfRepoFileEntry("model.safetensors", 4_076_193_080, "2" * 64, True),
        HfRepoFileEntry("model.safetensors.index.json", 64_821),
        HfRepoFileEntry("tokenizer.json", 11_429_653, "f" * 64, True),
        HfRepoFileEntry("tokenizer_config.json", 998),
        HfRepoFileEntry("vocab.json", 2_776_833),
        HfRepoFileEntry("merges.txt", 1_671_853),
    )
    selected_qwen3 = select_runtime_hf_files(qwen3_hf_entries, detected_engine="qwen3_asr_torch")
    assert [f.path for f in selected_qwen3] == [
        "chat_template.jinja",
        "chat_template.json",
        "config.json",
        "generation_config.json",
        "merges.txt",
        "model.safetensors",
        "model.safetensors.index.json",
        "preprocessor_config.json",
        "processor_config.json",
        "tokenizer.json",
        "tokenizer_config.json",
        "vocab.json",
    ]


def test_hf_hub_client_search_tree_and_summary_over_loopback() -> None:
    repo_id = "csukuangfj/sherpa-onnx-whisper-turbo"
    enc_sha = "b02dcdf54f348741e93fe732b67d933c8dcb6735655f710640143081db38878b"
    dec_sha = "20accd02388482eb3a46bd615631adfdc85e1eb2c7db9ea3f02a40ffe6b81547"

    search_payload = [
        {
            "id": repo_id,
            "author": "csukuangfj",
            "downloads": 4200,
            "likes": 19,
            "lastModified": "2026-04-02T07:39:17.000Z",
            "tags": ["onnx", "license:mit"],
            "cardData": {"license": "mit"},
            "siblings": [
                {"rfilename": "turbo-encoder.int8.onnx"},
                {"rfilename": "turbo-decoder.int8.onnx"},
                {"rfilename": "turbo-tokens.txt"},
                {"rfilename": "test_wavs/0.wav"},
            ],
        },
        {
            "id": "csukuangfj2/sherpa-onnx-fire-red-asr2-ctc-zh_en-int8-2026-02-25",
            "downloads": 9800,
            "likes": 45,
            "createdAt": "2026-02-26T05:25:23.000Z",
            "tags": ["onnx", "license:apache-2.0"],
            "siblings": [
                {"rfilename": "model.int8.onnx"},
                {"rfilename": "tokens.txt"},
            ],
        },
    ]
    tree_payload = [
        {"type": "directory", "path": "test_wavs"},
        {"type": "file", "path": "test_wavs/0.wav", "size": 212_044, "oid": "1" * 40},
        {"type": "file", "path": ".gitattributes", "size": 1608, "oid": "2" * 40},
        {
            "type": "file",
            "path": "turbo-encoder.int8.onnx",
            "size": 674_716_297,
            "oid": "a" * 40,
            "lfs": {"oid": enc_sha, "size": 674_716_297},
        },
        {
            "type": "file",
            "path": "turbo-encoder.onnx",
            "size": 735_920,
            "oid": "b" * 40,
            "lfs": {"oid": "3" * 64, "size": 735_920},
        },
        {
            "type": "file",
            "path": "turbo-encoder.weights",
            "size": 2_600_325_120,
            "oid": "c" * 40,
            "lfs": {"oid": "4" * 64, "size": 2_600_325_120},
        },
        {
            "type": "file",
            "path": "turbo-decoder.int8.onnx",
            "size": 361_080_764,
            "oid": "d" * 40,
            "lfs": {"oid": dec_sha, "size": 361_080_764},
        },
        {"type": "file", "path": "turbo-tokens.txt", "size": 816_730, "oid": "e" * 40},
    ]

    routes: dict[str, object] = {
        "/api/models": search_payload,
        f"/api/models/{repo_id}": search_payload[0],
        f"/api/models/{repo_id}/tree/main": tree_payload,
    }

    with _serve_hf_api(routes) as srv:
        client = HuggingFaceHubClient(
            privacy_lock_getter=lambda: False,
            hf_endpoint_getter=lambda: srv.base_url,
        )

        # 1. Free-text search verifies expand[] fields & engine auto-detection.
        models = client.search_models("sherpa-onnx zh", limit=10, sort="downloads")
        assert len(models) == 2
        assert models[0].repo_id == repo_id
        assert models[0].detected_engine == "whisper"
        assert models[0].license_spdx == "mit"
        assert models[1].detected_engine == "firered_asr2_ctc"
        assert models[1].license_spdx == "apache-2.0"

        path0, params0 = srv.seen_requests[0]
        assert path0 == "/api/models"
        assert params0["search"] == ["sherpa-onnx zh"]
        assert set(params0["expand[]"]) >= {"downloads", "likes", "tags", "lastModified", "cardData", "siblings"}

        # 2. Tree fetch extracts LFS SHA-256 & ignores 40-char git SHA-1; include_all=False filters FP32/samples.
        runtime_tree = client.fetch_repo_tree(repo_id, include_all=False)
        assert [f.path for f in runtime_tree] == [
            "turbo-decoder.int8.onnx",
            "turbo-encoder.int8.onnx",
            "turbo-tokens.txt",
        ]
        by_path = {f.path: f for f in runtime_tree}
        assert by_path["turbo-encoder.int8.onnx"].sha256 == enc_sha
        assert by_path["turbo-encoder.int8.onnx"].lfs is True
        assert by_path["turbo-tokens.txt"].sha256 == ""
        assert by_path["turbo-tokens.txt"].lfs is False

        full_tree = client.fetch_repo_tree(repo_id, include_all=True)
        assert len(full_tree) == 7  # excludes the directory entry

        # 3. Direct repo URL search resolves exact repo summary with estimated runtime size!
        direct = client.search_models(f"https://huggingface.co/{repo_id}/tree/main")
        assert len(direct) == 1
        assert direct[0].repo_id == repo_id
        assert direct[0].detected_engine == "whisper"
        assert direct[0].estimated_size_bytes == 674_716_297 + 361_080_764 + 816_730


def test_hf_hub_client_privacy_lock_blocks_with_zero_dns_and_zero_network(monkeypatch: pytest.MonkeyPatch) -> None:
    real_getaddrinfo = socket.getaddrinfo
    external_dns: list[object] = []

    def _forbid_dns(host: Any, *args: Any, **kwargs: Any) -> Any:
        if str(host) in {"127.0.0.1", "::1"}:
            return real_getaddrinfo(host, *args, **kwargs)
        external_dns.append(host)
        raise AssertionError(f"Unexpected external DNS lookup under privacy lock: {host!r}")

    monkeypatch.setattr(socket, "getaddrinfo", _forbid_dns)

    client = HuggingFaceHubClient(
        privacy_lock_getter=lambda: True,
        network_config_getter=lambda: NetworkConfig(proxy_mode="custom", proxy_url="http://127.0.0.1:8080"),
    )
    with pytest.raises(OfflinePrivacyBlockedError):
        client.search_models("sherpa-onnx")
    with pytest.raises(OfflinePrivacyBlockedError):
        client.fetch_repo_tree("csukuangfj/sherpa-onnx-whisper-turbo")
    with pytest.raises(OfflinePrivacyBlockedError):
        client.fetch_repo_summary("csukuangfj/sherpa-onnx-whisper-turbo")
    assert external_dns == []
