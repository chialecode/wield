"""Quiet loopback tests for L1 OpenAI-compatible `/v1/*`, streaming SSE, reasoning, embeddings,
runtime config hot-reload, fail-closed auth/privacy lock, and headless `HttpLlmStreamingClient`.

All synthetic secrets are constructed dynamically at runtime for strict public hygiene.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import threading
import time
from typing import Any

import httpx
import pytest

from wield.core.config import (
    GatewayApiConfig,
    LlmConfig,
    LlmProviderEntry,
    WieldConfig,
    save_config,
)
from wield.core.llm_client import (
    HttpLlmStreamingClient,
    LlmClientError,
    LlmStreamingClient,
)
from wield.core.paths import resolve_paths
from wield.core.vault import LocalFileMasterKeyProvider, SecretVault
from wield.gateway.app import create_gateway_app
from wield.gateway.config import (
    OFFLINE_PRIVACY_ERROR_CODE,
    GatewayConfig,
    read_runtime_config_overrides,
)
from wield.gateway.llm_service import extract_think_tags
from wield.gateway.vault import VaultSecretReader
from wield.sdk import (
    GATEWAY_API_KEY_PREFIX,
    GATEWAY_API_KEY_SECRET_ID,
    GATEWAY_LLM_CHAT_PATH,
    GATEWAY_LLM_CHAT_STREAM_PATH,
    GATEWAY_LLM_EMBEDDINGS_PATH,
    GATEWAY_LLM_MODELS_PATH,
    GATEWAY_V1_CHAT_COMPLETIONS_PATH,
    GATEWAY_V1_EMBEDDINGS_PATH,
    GATEWAY_V1_MODELS_PATH,
    LlmChatMessage,
    LlmChatRequest,
    LlmEmbeddingRequest,
    LlmModelsRequest,
    LlmStreamDelta,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _synth_gw_key(tag: str = "alpha") -> str:
    return GATEWAY_API_KEY_PREFIX + f"{tag}_0123456789abcdef_ghijklmnop"


def _synth_upstream_key(tag: str = "up") -> str:
    return "sk-" + f"{tag}0123456789abcdefghijkl"


def _make_paths(tmp_path: Path) -> Any:
    paths = resolve_paths(
        channel="wield-dev-test",
        env={"WIELD_HOME": str(tmp_path / "wield_home")},
        source_run=False,
    )
    paths.ensure_dirs()
    return paths


@contextmanager
def _run_stub_http_server(
    handler_cls: type[BaseHTTPRequestHandler],
    *,
    threaded: bool = False,
) -> Iterator[tuple[str, int]]:
    server_cls = ThreadingHTTPServer if threaded else HTTPServer
    server = server_cls(("127.0.0.1", 0), handler_cls)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


def _parse_sse_data_events(raw_text: str) -> list[str]:
    events: list[str] = []
    buf: list[str] = []
    for line in raw_text.splitlines():
        if not line:
            if buf:
                events.append("\n".join(buf))
                buf.clear()
            continue
        if line.startswith("data:"):
            val = line[5:]
            if val.startswith(" "):
                val = val[1:]
            buf.append(val)
    if buf:
        events.append("\n".join(buf))
    return events


# =============================================================================
# 1. Static Guardrails & Pure Helpers
# =============================================================================


def test_openai_compat_and_llm_client_import_boundaries() -> None:
    compat_path = REPO_ROOT / "packages" / "wield-gateway" / "src" / "wield" / "gateway" / "openai_compat.py"
    compat_tree = ast.parse(compat_path.read_text(encoding="utf-8"), filename=str(compat_path))
    gw_forbidden = {"pyside6", "shiboken6", "pyqt6", "torch", "onnxruntime"}
    for node in ast.walk(compat_tree):
        mods: list[str] = []
        if isinstance(node, ast.Import):
            mods = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods = [node.module]
        for mod in mods:
            low = mod.lower()
            assert low.split(".")[0] not in gw_forbidden, f"Forbidden import {mod} in openai_compat.py"
            assert not low.startswith("wield.core"), f"Gateway must not import wield.core ({mod})"

    client_path = REPO_ROOT / "packages" / "wield-app" / "src" / "wield" / "core" / "llm_client.py"
    client_tree = ast.parse(client_path.read_text(encoding="utf-8"), filename=str(client_path))
    for node in ast.walk(client_tree):
        mods = []
        if isinstance(node, ast.Import):
            mods = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods = [node.module]
        for mod in mods:
            low = mod.lower()
            assert low.split(".")[0] not in {"pyside6", "shiboken6", "pyqt6"}, f"GUI import {mod} in llm_client.py"
            assert not low.startswith("wield.gateway"), f"wield-app must not import wield.gateway ({mod})"


def test_extract_think_tags_and_runtime_config_overrides_hot_reload(tmp_path: Path) -> None:
    content, reasoning = extract_think_tags("<think>step 1\nstep 2</think>\n\nFinal answer.")
    assert reasoning == "step 1\nstep 2"
    assert content == "Final answer."

    plain_content, plain_reasoning = extract_think_tags("No tags here.")
    assert plain_content == "No tags here."
    assert plain_reasoning == ""

    cfg_path = tmp_path / "config.toml"
    cfg = WieldConfig(
        gateway=GatewayApiConfig(
            expose_openai_api=True,
            require_api_key=True,
            default_provider_id="local-1",
            default_model="qwen3:8b",
            exposed_provider_ids=["local-1", "cloud-1"],
        ),
        llm=LlmConfig(
            default_chat_provider_id="cloud-1",
            default_chat_model="deepseek-reasoner",
            providers=[
                LlmProviderEntry(
                    provider_id="local-1",
                    display_name="Local",
                    base_url="http://127.0.0.1:11434/v1",
                    model="qwen3:8b",
                    enabled=True,
                    timeout_sec=90.0,
                    temperature=0.3,
                ),
                LlmProviderEntry(
                    provider_id="cloud-1",
                    display_name="Cloud",
                    base_url="https://api.example.invalid/v1",
                    model="deepseek-reasoner",
                    secret_id="llm:cloud-1",
                    enabled=True,
                ),
            ],
        ),
    )
    save_config(cfg, cfg_path)

    overrides = read_runtime_config_overrides(cfg_path)
    assert overrides.gateway_api.expose_openai_api is True
    assert overrides.gateway_api.require_api_key is True
    assert overrides.gateway_api.default_provider_id == "local-1"
    assert overrides.gateway_api.default_model == "qwen3:8b"
    assert overrides.gateway_api.exposed_provider_ids == ("local-1", "cloud-1")
    assert overrides.llm_default_chat_provider_id == "cloud-1"
    assert [p.provider_id for p in overrides.llm_providers] == ["local-1", "cloud-1"]

    # Hot-update config.toml on disk -> immediate reflection on next read.
    cfg.gateway.expose_openai_api = False
    cfg.gateway.require_api_key = False
    save_config(cfg, cfg_path)
    reloaded = read_runtime_config_overrides(cfg_path)
    assert reloaded.gateway_api.expose_openai_api is False
    assert reloaded.gateway_api.require_api_key is False


# =============================================================================
# 2. L1 Internal Endpoints (`/internal/llm/{chat/stream,models,embeddings}`)
# =============================================================================


async def test_l1_internal_stream_models_embeddings_reasoning_redirects_and_limits(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    vault = SecretVault(
        paths.secrets,
        channel="wield-dev-test",
        key_provider=LocalFileMasterKeyProvider(paths.secrets),
    )
    upstream_secret = _synth_upstream_key("internal")
    override_secret = _synth_upstream_key("probe")
    vault.set_secret("llm:local-auth", upstream_secret)

    redirect_hits = 0

    class _RedirectTarget(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            nonlocal redirect_hits
            redirect_hits += 1
            self.send_response(200)
            self.end_headers()

        def do_POST(self) -> None:
            nonlocal redirect_hits
            redirect_hits += 1
            self.send_response(200)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    with _run_stub_http_server(_RedirectTarget) as (redir_url, _rport):

        class _UpstreamStub(BaseHTTPRequestHandler):
            def _send_json(self, status: int, payload: dict[str, object]) -> None:
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                if self.path == "/v1/models":
                    self._send_json(200, {"data": [{"id": "qwen3:8b"}, {"id": "bge-m3"}]})
                elif self.path == "/ollama-404/v1/models":
                    self._send_json(404, {"error": "not found"})
                elif self.path == "/ollama-405/v1/models":
                    self._send_json(405, {"error": "method not allowed"})
                elif self.path == "/api/tags":
                    self._send_json(200, {"models": [{"name": "qwen3:4b"}]})
                elif self.path == "/redir/models":
                    self.send_response(302)
                    self.send_header("Location", f"{redir_url}/stolen")
                    self.end_headers()
                elif self.path == "/err-models/models":
                    auth = self.headers.get("Authorization", "")
                    self._send_json(401, {"error": {"message": f"Bad key {auth}"}})
                else:
                    self._send_json(404, {"error": "unknown"})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length > 0 else b"{}"
                req = json.loads(raw.decode("utf-8"))
                auth = self.headers.get("Authorization", "")

                if self.path == "/redir/chat/completions" or self.path == "/redir/embeddings":
                    self.send_response(302)
                    self.send_header("Location", f"{redir_url}/stolen")
                    self.end_headers()
                    return

                if self.path == "/v1/embeddings":
                    inputs = req.get("input", [])
                    if isinstance(inputs, str):
                        inputs = [inputs]
                    # Return out-of-order indices to verify index sorting!
                    data = [
                        {"object": "embedding", "index": idx, "embedding": [float(idx + 1), 0.5]}
                        for idx in reversed(range(len(inputs)))
                    ]
                    self._send_json(
                        200,
                        {
                            "object": "list",
                            "model": req.get("model", "bge-m3"),
                            "data": data,
                            "usage": {"prompt_tokens": 8, "total_tokens": 8},
                        },
                    )
                    return

                if self.path == "/oversized-sse/chat/completions":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    self.wfile.write(b"data: " + (b"x" * 2048) + b"\n\n")
                    self.wfile.flush()
                    return

                if self.path == "/err-stream/chat/completions":
                    self._send_json(401, {"error": {"message": f"Unauthorized {auth}"}})
                    return

                if self.path == "/v1/chat/completions":
                    model_name = str(req.get("model", ""))
                    if not req.get("stream"):
                        if model_name == "think-tag-model":
                            self._send_json(
                                200,
                                {
                                    "model": model_name,
                                    "choices": [
                                        {
                                            "message": {
                                                "role": "assistant",
                                                "content": "<think>chain of thought</think>\n\nHello world!",
                                            },
                                            "finish_reason": "stop",
                                        }
                                    ],
                                    "usage": {"prompt_tokens": 5, "completion_tokens": 9, "total_tokens": 14},
                                },
                            )
                        else:
                            self._send_json(
                                200,
                                {
                                    "model": model_name,
                                    "choices": [
                                        {
                                            "message": {
                                                "role": "assistant",
                                                "reasoning_content": "explicit reasoning",
                                                "content": "Final reply.",
                                            },
                                            "finish_reason": "stop",
                                        }
                                    ],
                                    "usage": {"prompt_tokens": 4, "completion_tokens": 6, "total_tokens": 10},
                                },
                            )
                        return

                    # Streaming SSE response
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    if model_name == "think-tag-stream":
                        # Split `<think>` and `</think>` across tiny chunks!
                        pieces = ["<th", "ink>", "deep ", "thought", "</th", "ink>\n\n", "Ans", "wer!"]
                        for piece in pieces:
                            chunk = {
                                "model": model_name,
                                "choices": [{"delta": {"content": piece}, "finish_reason": None}],
                            }
                            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                        final = {
                            "model": model_name,
                            "choices": [{"delta": {}, "finish_reason": "stop"}],
                            "usage": {"prompt_tokens": 7, "completion_tokens": 8, "total_tokens": 15},
                        }
                        self.wfile.write(f"data: {json.dumps(final)}\n\n".encode())
                        self.wfile.write(b"data: [DONE]\n\n")
                        self.wfile.flush()
                    else:
                        events = [
                            {"model": model_name, "choices": [{"delta": {"reasoning_content": "step 1 "}}]},
                            {"model": model_name, "choices": [{"delta": {"reasoning_content": "step 2"}}]},
                            {"model": model_name, "choices": [{"delta": {"content": "Hello "}}]},
                            {
                                "model": model_name,
                                "choices": [{"delta": {"content": "stream!"}, "finish_reason": "stop"}],
                                "usage": {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14},
                            },
                        ]
                        for ev in events:
                            self.wfile.write(f"data: {json.dumps(ev)}\n\n".encode())
                        self.wfile.write(b"data: [DONE]\n\n")
                        self.wfile.flush()
                    return

                self._send_json(404, {"error": "unknown"})

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        with _run_stub_http_server(_UpstreamStub) as (stub_url, _sport):
            cfg = GatewayConfig(
                channel="wield-dev-test",
                privacy_lock=True,
                data_dir=paths.root,
                secrets_dir=paths.secrets,
            )
            app = create_gateway_app(cfg)
            app.state.llm_service._max_stream_line_bytes = 512  # noqa: SLF001

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1",
                trust_env=False,
            ) as client:
                # 1. Non-streaming reasoning_content + <think> fallback
                r1 = await client.post(
                    GATEWAY_LLM_CHAT_PATH,
                    json={
                        "base_url": f"{stub_url}/v1",
                        "model": "deepseek-r1",
                        "messages": [{"role": "user", "content": "hi"}],
                    },
                )
                assert r1.status_code == 200
                assert r1.json()["reasoning_content"] == "explicit reasoning"
                assert r1.json()["content"] == "Final reply."

                r2 = await client.post(
                    GATEWAY_LLM_CHAT_PATH,
                    json={
                        "base_url": f"{stub_url}/v1",
                        "model": "think-tag-model",
                        "messages": [{"role": "user", "content": "hi"}],
                    },
                )
                assert r2.status_code == 200
                assert r2.json()["reasoning_content"] == "chain of thought"
                assert r2.json()["content"] == "Hello world!"

                # 2. Internal streaming SSE with explicit reasoning_content
                s1 = await client.post(
                    GATEWAY_LLM_CHAT_STREAM_PATH,
                    json={
                        "provider_id": "local",
                        "base_url": f"{stub_url}/v1",
                        "model": "deepseek-r1",
                        "messages": [{"role": "user", "content": "hi"}],
                    },
                )
                assert s1.status_code == 200
                deltas1 = [LlmStreamDelta.from_dict(json.loads(ev)) for ev in _parse_sse_data_events(s1.text)]
                assert "".join(d.reasoning_delta for d in deltas1) == "step 1 step 2"
                assert "".join(d.content_delta for d in deltas1) == "Hello stream!"
                assert deltas1[-1].done is True
                assert deltas1[-1].total_tokens == 14

                # 3. Internal streaming SSE with split `<think>...</think>` tags
                s2 = await client.post(
                    GATEWAY_LLM_CHAT_STREAM_PATH,
                    json={
                        "base_url": f"{stub_url}/v1",
                        "model": "think-tag-stream",
                        "messages": [{"role": "user", "content": "hi"}],
                    },
                )
                assert s2.status_code == 200
                deltas2 = [LlmStreamDelta.from_dict(json.loads(ev)) for ev in _parse_sse_data_events(s2.text)]
                assert "".join(d.reasoning_delta for d in deltas2) == "deep thought"
                assert "".join(d.content_delta for d in deltas2) == "Answer!"
                assert deltas2[-1].done is True and deltas2[-1].total_tokens == 15

                # 4. Stream privacy lock blocks BEFORE HTTP 200 SSE starts (returns 403 JSON, 0 bytes out)
                s_blocked = await client.post(
                    GATEWAY_LLM_CHAT_STREAM_PATH,
                    json={
                        "base_url": "https://api.openai.com/v1",
                        "model": "gpt-4o-mini",
                        "messages": [{"role": "user", "content": "hi"}],
                    },
                )
                assert s_blocked.status_code == 403
                assert s_blocked.json()["error"] == OFFLINE_PRIVACY_ERROR_CODE

                # 5. Stream upstream error redacts vault secret & returns 502 JSON before SSE
                s_err = await client.post(
                    GATEWAY_LLM_CHAT_STREAM_PATH,
                    json={
                        "base_url": f"{stub_url}/err-stream",
                        "model": "m",
                        "secret_id": "llm:local-auth",
                        "messages": [{"role": "user", "content": "hi"}],
                    },
                )
                assert s_err.status_code == 502
                assert upstream_secret not in s_err.text
                assert "[REDACTED]" in s_err.text

                # 6. Bounded SSE line buffer rejects oversized SSE lines cleanly
                s_huge = await client.post(
                    GATEWAY_LLM_CHAT_STREAM_PATH,
                    json={
                        "base_url": f"{stub_url}/oversized-sse",
                        "model": "m",
                        "messages": [{"role": "user", "content": "hi"}],
                    },
                )
                assert s_huge.status_code == 200
                huge_deltas = [LlmStreamDelta.from_dict(json.loads(ev)) for ev in _parse_sse_data_events(s_huge.text)]
                assert huge_deltas[-1].done is True
                assert huge_deltas[-1].error_code == "stream_line_too_large"

                # 7. `/internal/llm/models` + loopback `/api/tags` 404/405 fallback + override redaction
                m_ok = await client.post(GATEWAY_LLM_MODELS_PATH, json={"base_url": f"{stub_url}/v1"})
                assert m_ok.status_code == 200
                assert m_ok.json()["models"] == ["qwen3:8b", "bge-m3"]
                assert m_ok.json()["is_local_loopback"] is True

                for fallback in ("ollama-404", "ollama-405"):
                    m_fb = await client.post(
                        GATEWAY_LLM_MODELS_PATH,
                        json={"base_url": f"{stub_url}/{fallback}/v1"},
                    )
                    assert m_fb.status_code == 200
                    assert m_fb.json()["models"] == ["qwen3:4b"]

                m_err = await client.post(
                    GATEWAY_LLM_MODELS_PATH,
                    json={"base_url": f"{stub_url}/err-models", "api_key_override": override_secret},
                )
                assert m_err.status_code == 502
                assert override_secret not in m_err.text
                assert "[REDACTED]" in m_err.text

                # 8. `/internal/llm/embeddings` sorted vector output + privacy lock + redirect block
                e_ok = await client.post(
                    GATEWAY_LLM_EMBEDDINGS_PATH,
                    json={
                        "base_url": f"{stub_url}/v1",
                        "model": "bge-m3",
                        "inputs": ["first", "second"],
                    },
                )
                assert e_ok.status_code == 200
                assert e_ok.json()["embeddings"] == [[1.0, 0.5], [2.0, 0.5]]
                assert e_ok.json()["total_tokens"] == 8

                e_blocked = await client.post(
                    GATEWAY_LLM_EMBEDDINGS_PATH,
                    json={
                        "base_url": "https://api.openai.com/v1",
                        "model": "text-embedding-3-small",
                        "inputs": ["hello"],
                    },
                )
                assert e_blocked.status_code == 403
                assert e_blocked.json()["error"] == OFFLINE_PRIVACY_ERROR_CODE

                # 9. `follow_redirects=False` on stream, models, embeddings -> 0 hits on redirect target!
                r_stream = await client.post(
                    GATEWAY_LLM_CHAT_STREAM_PATH,
                    json={
                        "base_url": f"{stub_url}/redir",
                        "model": "m",
                        "messages": [{"role": "user", "content": "hi"}],
                    },
                )
                assert r_stream.status_code == 502 and r_stream.json()["error"] == "redirect_blocked"

                r_models = await client.post(GATEWAY_LLM_MODELS_PATH, json={"base_url": f"{stub_url}/redir"})
                assert r_models.status_code == 502 and r_models.json()["error"] == "redirect_blocked"

                r_emb = await client.post(
                    GATEWAY_LLM_EMBEDDINGS_PATH,
                    json={"base_url": f"{stub_url}/redir", "model": "m", "inputs": ["x"]},
                )
                assert r_emb.status_code == 502 and r_emb.json()["error"] == "redirect_blocked"
                assert redirect_hits == 0

            await app.state.guarded_client.aclose()


# =============================================================================
# 3. Exposed OpenAI-Compatible `/v1/*` Router (Auth, Privacy Lock, Streaming, Embeddings)
# =============================================================================


async def test_v1_openai_compat_auth_models_chat_stream_embeddings_and_privacy_lock(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    cfg_path = paths.config / "config.toml"
    vault = SecretVault(
        paths.secrets,
        channel="wield-dev-test",
        key_provider=LocalFileMasterKeyProvider(paths.secrets),
    )

    upstream_key = _synth_upstream_key("cloudv1")
    vault.set_secret("llm:cloud", upstream_key)
    vault_reads: list[str] = []

    class _SpyVaultReader(VaultSecretReader):
        def get_secret(self, secret_id: str) -> str | None:
            vault_reads.append(secret_id)
            return super().get_secret(secret_id)

    class _LoopbackUpstream(BaseHTTPRequestHandler):
        def _send_json(self, status: int, payload: dict[str, object]) -> None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            req = json.loads(raw.decode("utf-8"))
            if self.path == "/v1/embeddings":
                inputs = req.get("input", [])
                self._send_json(
                    200,
                    {
                        "object": "list",
                        "model": req.get("model", "bge-m3"),
                        "data": [{"index": i, "embedding": [0.25, float(i)]} for i in range(len(inputs))],
                        "usage": {"prompt_tokens": 3, "total_tokens": 3},
                    },
                )
                return

            if self.path == "/v1/chat/completions":
                if not req.get("stream"):
                    self._send_json(
                        200,
                        {
                            "model": req.get("model", ""),
                            "choices": [
                                {
                                    "message": {
                                        "role": "assistant",
                                        "reasoning_content": "local think",
                                        "content": f"reply from {req.get('model')}",
                                    },
                                    "finish_reason": "stop",
                                }
                            ],
                            "usage": {"prompt_tokens": 5, "completion_tokens": 4, "total_tokens": 9},
                        },
                    )
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                chunks = [
                    {"model": req.get("model"), "choices": [{"delta": {"reasoning_content": "plan "}}]},
                    {"model": req.get("model"), "choices": [{"delta": {"content": "hello "}}]},
                    {
                        "model": req.get("model"),
                        "choices": [{"delta": {"content": "world"}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 6, "completion_tokens": 3, "total_tokens": 9},
                    },
                ]
                for ch in chunks:
                    self.wfile.write(f"data: {json.dumps(ch)}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
                return
            self._send_json(404, {"error": "unknown"})

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    dns_calls = 0

    def _forbid_dns(host: str, port: int | None) -> list[tuple[int, int, int, str, tuple[object, ...]]]:
        nonlocal dns_calls
        dns_calls += 1
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

    with _run_stub_http_server(_LoopbackUpstream) as (local_url, _lport):
        cfg = WieldConfig(
            gateway=GatewayApiConfig(
                expose_openai_api=True,
                require_api_key=True,
                default_provider_id="local",
                exposed_provider_ids=["local", "cloud"],
            ),
            llm=LlmConfig(
                providers=[
                    LlmProviderEntry(
                        provider_id="local",
                        display_name="Local Loopback",
                        base_url=f"{local_url}/v1",
                        model="qwen3:8b",
                        enabled=True,
                    ),
                    LlmProviderEntry(
                        provider_id="cloud",
                        display_name="Cloud API",
                        base_url="https://api.openai.com/v1",
                        model="gpt-4o-mini",
                        secret_id="llm:cloud",
                        enabled=True,
                    ),
                    LlmProviderEntry(
                        provider_id="hidden",
                        display_name="Not Exposed",
                        base_url=f"{local_url}/v1",
                        model="hidden-model",
                        enabled=True,
                    ),
                ]
            ),
        )
        save_config(cfg, cfg_path)

        spy_vault = _SpyVaultReader(paths.secrets, channel="wield-dev-test")
        app = create_gateway_app(
            GatewayConfig(
                channel="wield-dev-test",
                privacy_lock=False,
                data_dir=paths.root,
                secrets_dir=paths.secrets,
                config_file=cfg_path,
            ),
            vault_reader=spy_vault,
        )

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1",
            trust_env=False,
        ) as client:
            # 1. Fail-closed 401 when gateway API key is NOT configured in vault.enc!
            r_unconf = await client.get(GATEWAY_V1_MODELS_PATH)
            assert r_unconf.status_code == 401
            assert r_unconf.json()["error"]["code"] == "api_key_not_configured"
            assert "access-control-allow-origin" not in {k.lower() for k in r_unconf.headers}

            # Configure gateway API key in vault.enc -> L1 hot-reloads it immediately!
            gw_key_1 = _synth_gw_key("first")
            vault.set_secret(GATEWAY_API_KEY_SECRET_ID, gw_key_1)

            # Missing header -> 401
            r_no_hdr = await client.get(GATEWAY_V1_MODELS_PATH)
            assert r_no_hdr.status_code == 401
            assert r_no_hdr.json()["error"]["code"] == "invalid_api_key"
            assert gw_key_1 not in r_no_hdr.text

            # Wrong key -> 401 (never leaks expected key!)
            wrong_key = _synth_gw_key("wrong")
            r_wrong = await client.get(
                GATEWAY_V1_MODELS_PATH,
                headers={"Authorization": f"Bearer {wrong_key}"},
            )
            assert r_wrong.status_code == 401
            assert gw_key_1 not in r_wrong.text
            assert wrong_key not in r_wrong.text

            auth_headers = {"Authorization": f"Bearer {gw_key_1}"}

            # 2. GET /v1/models (privacy_lock=False): lists wield/default, <provider>/<model>, unique bare <model>,
            #    and respects exposed_provider_ids whitelist (excludes 'hidden')!
            r_models = await client.get(GATEWAY_V1_MODELS_PATH, headers=auth_headers)
            assert r_models.status_code == 200
            model_ids = [item["id"] for item in r_models.json()["data"]]
            assert "wield/default" in model_ids
            assert "local/qwen3:8b" in model_ids
            assert "qwen3:8b" in model_ids
            assert "cloud/gpt-4o-mini" in model_ids
            assert "gpt-4o-mini" in model_ids
            assert "hidden/hidden-model" not in model_ids
            assert "hidden-model" not in model_ids

            # 3. POST /v1/chat/completions non-streaming (`wield/default`, `<provider>/<model>`, bare `<model>`)
            for requested in ("wield/default", "local/qwen3:8b", "qwen3:8b"):
                r_chat = await client.post(
                    GATEWAY_V1_CHAT_COMPLETIONS_PATH,
                    headers=auth_headers,
                    json={
                        "model": requested,
                        "messages": [{"role": "user", "content": "hi"}],
                        "stream": False,
                    },
                )
                assert r_chat.status_code == 200
                body = r_chat.json()
                assert body["object"] == "chat.completion"
                assert body["model"] == requested
                msg = body["choices"][0]["message"]
                assert msg["role"] == "assistant"
                assert msg["content"] == "reply from qwen3:8b"
                assert msg["reasoning_content"] == "local think"
                assert body["usage"]["total_tokens"] == 9

            # Unexposed provider rejected with 404 model_not_found
            r_hidden = await client.post(
                GATEWAY_V1_CHAT_COMPLETIONS_PATH,
                headers=auth_headers,
                json={"model": "hidden/hidden-model", "messages": [{"role": "user", "content": "hi"}]},
            )
            assert r_hidden.status_code == 404
            assert r_hidden.json()["error"]["code"] == "model_not_found"

            # 4. POST /v1/chat/completions streaming SSE (`stream=True`) preserving reasoning_content + [DONE]
            r_stream = await client.post(
                GATEWAY_V1_CHAT_COMPLETIONS_PATH,
                headers=auth_headers,
                json={
                    "model": "local/qwen3:8b",
                    "messages": [{"role": "user", "content": "stream please"}],
                    "stream": True,
                },
            )
            assert r_stream.status_code == 200
            assert "text/event-stream" in r_stream.headers.get("content-type", "")
            raw_events = _parse_sse_data_events(r_stream.text)
            assert raw_events[-1] == "[DONE]"
            json_chunks = [json.loads(ev) for ev in raw_events[:-1]]
            assert all(ch["object"] == "chat.completion.chunk" for ch in json_chunks)
            collected_reasoning = "".join(ch["choices"][0]["delta"].get("reasoning_content", "") for ch in json_chunks)
            collected_content = "".join(ch["choices"][0]["delta"].get("content", "") for ch in json_chunks)
            assert collected_reasoning == "plan "
            assert collected_content == "hello world"
            assert json_chunks[-1]["choices"][0]["finish_reason"] == "stop"
            assert json_chunks[-1]["usage"]["total_tokens"] == 9

            # 5. POST /v1/embeddings
            r_emb = await client.post(
                GATEWAY_V1_EMBEDDINGS_PATH,
                headers=auth_headers,
                json={"model": "local/bge-m3", "input": ["alpha", "beta"]},
            )
            assert r_emb.status_code == 200
            emb_body = r_emb.json()
            assert emb_body["object"] == "list"
            assert [row["embedding"] for row in emb_body["data"]] == [[0.25, 0.0], [0.25, 1.0]]
            assert emb_body["usage"]["total_tokens"] == 3

            # 6. Privacy Lock ON:
            #    - GET /v1/models advertises ONLY loopback providers (cloud hidden!)
            #    - Cloud chat (stream=False & stream=True) + embeddings return 403 `offline_privacy_lock_active`
            #      BEFORE reading upstream `llm:cloud` secret from vault (0 bytes out, 0 DNS)!
            #    - Loopback provider STILL succeeds!
            app.state.privacy_lock.set_enabled(True, reason="test-offline")
            r_models_locked = await client.get(GATEWAY_V1_MODELS_PATH, headers=auth_headers)
            assert r_models_locked.status_code == 200
            locked_ids = [item["id"] for item in r_models_locked.json()["data"]]
            assert "local/qwen3:8b" in locked_ids
            assert "wield/default" in locked_ids
            assert "cloud/gpt-4o-mini" not in locked_ids
            assert "gpt-4o-mini" not in locked_ids

            vault_reads.clear()
            for stream_flag in (False, True):
                r_cloud_blocked = await client.post(
                    GATEWAY_V1_CHAT_COMPLETIONS_PATH,
                    headers=auth_headers,
                    json={
                        "model": "cloud/gpt-4o-mini",
                        "messages": [{"role": "user", "content": "hi"}],
                        "stream": stream_flag,
                    },
                )
                assert r_cloud_blocked.status_code == 403
                err_obj = r_cloud_blocked.json()["error"]
                assert err_obj["type"] == "permission_error"
                assert err_obj["code"] == OFFLINE_PRIVACY_ERROR_CODE

            r_cloud_emb_blocked = await client.post(
                GATEWAY_V1_EMBEDDINGS_PATH,
                headers=auth_headers,
                json={"model": "cloud/text-embedding-3-small", "input": "hi"},
            )
            assert r_cloud_emb_blocked.status_code == 403
            assert r_cloud_emb_blocked.json()["error"]["code"] == OFFLINE_PRIVACY_ERROR_CODE
            # Only `gateway:api_key` was read for auth — upstream `llm:cloud` was NEVER decrypted!
            assert "llm:cloud" not in vault_reads
            assert dns_calls == 0

            # Loopback still works under privacy lock!
            r_local_locked = await client.post(
                GATEWAY_V1_CHAT_COMPLETIONS_PATH,
                headers=auth_headers,
                json={"model": "local/qwen3:8b", "messages": [{"role": "user", "content": "offline ok"}]},
            )
            assert r_local_locked.status_code == 200

            # 7. Rotating gateway API key in vault.enc hot-reloads immediately (old key 401, new key 200)
            gw_key_2 = _synth_gw_key("rotated")
            vault.set_secret(GATEWAY_API_KEY_SECRET_ID, gw_key_2)
            assert (await client.get(GATEWAY_V1_MODELS_PATH, headers=auth_headers)).status_code == 401
            assert (
                await client.get(GATEWAY_V1_MODELS_PATH, headers={"Authorization": f"Bearer {gw_key_2}"})
            ).status_code == 200

            # 8. Hot-toggling `expose_openai_api = False` in config.toml blocks `/v1/*` with zero restart!
            cfg.gateway.expose_openai_api = False
            save_config(cfg, cfg_path)
            r_disabled = await client.get(
                GATEWAY_V1_MODELS_PATH,
                headers={"Authorization": f"Bearer {gw_key_2}"},
            )
            assert r_disabled.status_code == 503
            assert r_disabled.json()["error"]["code"] == "gateway_api_disabled"

            # Re-enable with `require_api_key = False` -> requests succeed without Authorization header!
            cfg.gateway.expose_openai_api = True
            cfg.gateway.require_api_key = False
            save_config(cfg, cfg_path)
            r_no_auth_ok = await client.get(GATEWAY_V1_MODELS_PATH)
            assert r_no_auth_ok.status_code == 200

            # Duplicate bare model across two exposed providers -> omitted from bare /v1/models and 400 ambiguous_model
            cfg.gateway.default_provider_id = ""
            cfg.gateway.exposed_provider_ids = ["local", "local-dup"]
            cfg.llm.providers.append(
                LlmProviderEntry(
                    provider_id="local-dup",
                    display_name="Local Dup",
                    base_url=f"{local_url}/v1",
                    model="qwen3:8b",
                    enabled=True,
                )
            )
            save_config(cfg, cfg_path)
            r_dup_models = await client.get(GATEWAY_V1_MODELS_PATH)
            assert r_dup_models.status_code == 200
            dup_ids = [item["id"] for item in r_dup_models.json()["data"]]
            assert "local/qwen3:8b" in dup_ids
            assert "local-dup/qwen3:8b" in dup_ids
            assert "qwen3:8b" not in dup_ids

            r_ambig = await client.post(
                GATEWAY_V1_CHAT_COMPLETIONS_PATH,
                json={"model": "qwen3:8b", "messages": [{"role": "user", "content": "hi"}]},
            )
            assert r_ambig.status_code == 400
            assert r_ambig.json()["error"]["code"] == "ambiguous_model"

            # Under privacy_lock=True, bare `<model>` disambiguates among privacy-lock-allowed providers only
            # (matching GET /v1/models instead of falsely returning 400 ambiguous_model).
            cfg.llm.providers.append(
                LlmProviderEntry(
                    provider_id="cloud-dup",
                    display_name="Cloud Dup",
                    base_url="https://api.example.invalid/v1",
                    model="qwen3:8b",
                    enabled=True,
                )
            )
            cfg.gateway.exposed_provider_ids = ["local", "cloud-dup"]
            save_config(cfg, cfg_path)
            r_priv_bare_models = await client.get(GATEWAY_V1_MODELS_PATH)
            assert r_priv_bare_models.status_code == 200
            assert "qwen3:8b" in [item["id"] for item in r_priv_bare_models.json()["data"]]
            r_priv_bare_chat = await client.post(
                GATEWAY_V1_CHAT_COMPLETIONS_PATH,
                json={"model": "qwen3:8b", "messages": [{"role": "user", "content": "bare offline ok"}]},
            )
            assert r_priv_bare_chat.status_code == 200
            cfg.gateway.exposed_provider_ids = ["local", "local-dup"]
            save_config(cfg, cfg_path)

            # Corrupt vault.enc with require_api_key=True MUST fail closed (503, never 200)!
            cfg.gateway.require_api_key = True
            save_config(cfg, cfg_path)
            vault.vault_path.write_text("{corrupt-vault", encoding="utf-8")
            spy_vault.invalidate_cache()
            r_corrupt = await client.get(
                GATEWAY_V1_MODELS_PATH,
                headers={"Authorization": f"Bearer {gw_key_2}"},
            )
            assert r_corrupt.status_code == 503
            assert r_corrupt.json()["error"]["code"] == "vault_unavailable"

        await app.state.guarded_client.aclose()


# =============================================================================
# 4. Headless `HttpLlmStreamingClient` (Models, Chat, Stream, Cancel, Privacy Error)
# =============================================================================


def test_http_llm_streaming_client_protocol_methods_and_privacy_error() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == GATEWAY_LLM_MODELS_PATH:
            return httpx.Response(
                200,
                json={"models": ["qwen3:8b", "deepseek-r1"], "provider_id": "p1", "latency_ms": 12},
                request=request,
            )
        if request.url.path == GATEWAY_LLM_CHAT_PATH:
            body = json.loads(request.content.decode("utf-8"))
            if body.get("base_url", "").startswith("https://"):
                return httpx.Response(
                    403,
                    json={"error": OFFLINE_PRIVACY_ERROR_CODE, "detail": "Blocked offline"},
                    request=request,
                )
            return httpx.Response(
                200,
                json={
                    "content": "hello",
                    "reasoning_content": "thought",
                    "model": "qwen3:8b",
                    "provider_id": "p1",
                    "finish_reason": "stop",
                    "total_tokens": 11,
                },
                request=request,
            )
        if request.url.path == GATEWAY_LLM_EMBEDDINGS_PATH:
            return httpx.Response(
                200,
                json={"embeddings": [[0.1, 0.2]], "model": "bge-m3", "total_tokens": 4},
                request=request,
            )
        if request.url.path == GATEWAY_LLM_CHAT_STREAM_PATH:
            body = json.loads(request.content.decode("utf-8"))
            if body.get("model") == "mid-error":
                sse = (
                    "data: "
                    + json.dumps(LlmStreamDelta(content_delta="part ").to_dict())
                    + "\n\n"
                    + "data: "
                    + json.dumps(
                        LlmStreamDelta(done=True, error="upstream reset", error_code="upstream_stream_error").to_dict()
                    )
                    + "\n\n"
                )
                return httpx.Response(200, text=sse, headers={"Content-Type": "text/event-stream"}, request=request)
            if body.get("base_url", "").startswith("https://"):
                return httpx.Response(
                    403,
                    json={"error": OFFLINE_PRIVACY_ERROR_CODE, "detail": "Offline privacy lock active"},
                    request=request,
                )
            sse_chunks = [
                LlmStreamDelta(reasoning_delta="step ", model="qwen3:8b", provider_id="p1"),
                LlmStreamDelta(content_delta="hi!", model="qwen3:8b", provider_id="p1"),
                LlmStreamDelta(model="qwen3:8b", provider_id="p1", finish_reason="stop", done=True, total_tokens=7),
            ]
            sse_text = "".join(f"data: {json.dumps(d.to_dict())}\n\n" for d in sse_chunks)
            return httpx.Response(200, text=sse_text, headers={"Content-Type": "text/event-stream"}, request=request)
        return httpx.Response(404, json={"error": "not_found"}, request=request)

    client = HttpLlmStreamingClient("http://127.0.0.1:11480", transport=httpx.MockTransport(_handler))
    assert isinstance(client, LlmStreamingClient)
    try:
        models = client.list_models(LlmModelsRequest(base_url="http://127.0.0.1:11434/v1", provider_id="p1"))
        assert models.models == ("qwen3:8b", "deepseek-r1")

        chat_resp = client.chat(
            LlmChatRequest(
                base_url="http://127.0.0.1:11434/v1",
                model="qwen3:8b",
                messages=(LlmChatMessage(role="user", content="hi"),),
            )
        )
        assert chat_resp.content == "hello"
        assert chat_resp.reasoning_content == "thought"

        emb_resp = client.embeddings(
            LlmEmbeddingRequest(base_url="http://127.0.0.1:11434/v1", model="bge-m3", inputs=("a",))
        )
        assert emb_resp.embeddings == ((0.1, 0.2),)

        # Streaming success
        stream_req = LlmChatRequest(
            base_url="http://127.0.0.1:11434/v1",
            model="qwen3:8b",
            messages=(LlmChatMessage(role="user", content="hi"),),
        )
        deltas = list(client.stream_chat(stream_req))
        assert [d.reasoning_delta for d in deltas if d.reasoning_delta] == ["step "]
        assert [d.content_delta for d in deltas if d.content_delta] == ["hi!"]
        assert deltas[-1].done is True and deltas[-1].total_tokens == 7

        # Pre-set cancel_event yields 0 deltas immediately
        pre_cancelled = threading.Event()
        pre_cancelled.set()
        assert list(client.stream_chat(stream_req, cancel_event=pre_cancelled)) == []

        # Privacy lock 403 maps to LlmClientError with is_privacy_blocked=True
        cloud_req = LlmChatRequest(
            base_url="https://api.openai.com/v1",
            model="gpt-4o-mini",
            messages=(LlmChatMessage(role="user", content="hi"),),
        )
        with pytest.raises(LlmClientError) as exc_info:
            list(client.stream_chat(cloud_req))
        assert exc_info.value.status_code == 403
        assert exc_info.value.error_code == OFFLINE_PRIVACY_ERROR_CODE
        assert exc_info.value.is_privacy_blocked is True

        # Mid-stream SSE error delta raises LlmClientError cleanly
        err_req = LlmChatRequest(
            base_url="http://127.0.0.1:11434/v1",
            model="mid-error",
            messages=(LlmChatMessage(role="user", content="hi"),),
        )
        with pytest.raises(LlmClientError) as mid_exc:
            list(client.stream_chat(err_req))
        assert mid_exc.value.error_code == "upstream_stream_error"
    finally:
        client.close()


def test_http_llm_streaming_client_prompt_cancellation_on_live_slow_stream() -> None:
    """Verify `cancel_event.set()` promptly aborts a slow loopback SSE stream without read-timeout stall."""
    release_server = threading.Event()
    first_chunk_sent = threading.Event()

    class _SlowSseHandler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            if length > 0:
                self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            first = LlmStreamDelta(content_delta="first-token", model="slow-model")
            try:
                self.wfile.write(f"data: {json.dumps(first.to_dict())}\n\n".encode())
                self.wfile.flush()
                first_chunk_sent.set()
                # Stall until test releases or client closes socket
                release_server.wait(timeout=10.0)
            except OSError:
                pass

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    with _run_stub_http_server(_SlowSseHandler, threaded=True) as (stub_url, _port):
        client = HttpLlmStreamingClient(stub_url, timeout_sec=15.0)
        cancel_evt = threading.Event()
        received: list[str] = []

        def _trigger_cancel() -> None:
            if first_chunk_sent.wait(timeout=3.0):
                time.sleep(0.05)
                cancel_evt.set()

        canceller = threading.Thread(target=_trigger_cancel, daemon=True)
        canceller.start()

        started = time.monotonic()
        try:
            req = LlmChatRequest(
                base_url="http://127.0.0.1:11434/v1",
                model="slow-model",
                messages=(LlmChatMessage(role="user", content="slow"),),
            )
            for delta in client.stream_chat(req, cancel_event=cancel_evt):
                if delta.content_delta:
                    received.append(delta.content_delta)
        finally:
            elapsed = time.monotonic() - started
            release_server.set()
            canceller.join(timeout=2.0)
            client.close()

        assert received == ["first-token"]
        assert elapsed < 3.0, f"Expected prompt stream cancellation, took {elapsed:.2f}s"


@contextmanager
def _run_live_fastapi_gateway(app: Any) -> Iterator[str]:
    """Run a real FastAPI L1 gateway over loopback TCP `127.0.0.1:0` via uvicorn in a daemon thread."""
    import uvicorn

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(16)
    port = int(sock.getsockname()[1])
    base_url = f"http://127.0.0.1:{port}"

    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", access_log=False)
    server = uvicorn.Server(config)
    server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, name="wield-test-l1-uvicorn", daemon=True)
    thread.start()

    deadline = time.monotonic() + 8.0
    ready = False
    try:
        while time.monotonic() < deadline:
            try:
                with httpx.Client(base_url=base_url, trust_env=False, timeout=0.5) as client:
                    if client.get("/healthz").status_code == 200:
                        ready = True
                        break
            except httpx.HTTPError:
                pass
            time.sleep(0.03)
        assert ready, f"Live FastAPI L1 gateway at {base_url} did not become ready"
        yield base_url
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
        sock.close()


def test_true_e2e_loopback_external_v1_and_ai_workbench_chat_store(tmp_path: Path) -> None:
    """True TCP loopback E2E: external `/v1/*` + `AiWorkbenchController` -> `HttpLlmStreamingClient` -> real L1."""
    from wield.core.chat_store import ChatStore
    from wield.core.config import ConfigManager, config_path_for
    from wield.tools.ai_workbench.controller import (
        AiWorkbenchController,
        HttpLlmStreamingClient as WorkbenchHttpClient,
    )

    # Verify unified single canonical streaming client (no duplicate fallback class).
    assert WorkbenchHttpClient is HttpLlmStreamingClient

    stub_requests: list[tuple[str, str, dict[str, Any]]] = []

    class _OpenAiStubHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path.endswith("/models"):
                body = json.dumps({"object": "list", "data": [{"id": "qwen3-stub"}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            payload = json.loads(raw.decode("utf-8"))
            stub_requests.append((self.path, self.headers.get("Authorization", ""), payload))

            if payload.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                chunks = [
                    {
                        "id": "chatcmpl-e2e-1",
                        "object": "chat.completion.chunk",
                        "model": "qwen3-stub",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"role": "assistant", "content": "<think>逐步推导"},
                                "finish_reason": None,
                            }
                        ],
                    },
                    {
                        "id": "chatcmpl-e2e-1",
                        "object": "chat.completion.chunk",
                        "model": "qwen3-stub",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": "完成</think>**答案**如下：\n\n```python\nprint(42)\n```"},
                                "finish_reason": None,
                            }
                        ],
                    },
                    {
                        "id": "chatcmpl-e2e-1",
                        "object": "chat.completion.chunk",
                        "model": "qwen3-stub",
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 11, "completion_tokens": 19, "total_tokens": 30},
                    },
                ]
                for chunk in chunks:
                    self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode())
                    self.wfile.flush()
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
                return

            resp_body = json.dumps(
                {
                    "id": "chatcmpl-e2e-nonstream",
                    "object": "chat.completion",
                    "model": "qwen3-stub",
                    "choices": [
                        {"index": 0, "message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}
                    ],
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp_body)))
            self.end_headers()
            self.wfile.write(resp_body)

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    paths = _make_paths(tmp_path)
    cfg_file = config_path_for(paths)
    vault = SecretVault(
        paths.secrets,
        channel=paths.channel,
        key_provider=LocalFileMasterKeyProvider(paths.secrets),
    )
    gw_api_key = _synth_gw_key("e2e")
    upstream_key = _synth_upstream_key("e2e")
    vault.set_secret(GATEWAY_API_KEY_SECRET_ID, gw_api_key)
    vault.set_secret("llm:local-stub", upstream_key)
    vault.set_secret("llm:cloud-remote", upstream_key)

    with _run_stub_http_server(_OpenAiStubHandler, threaded=True) as (stub_url, _stub_port):
        cfg = WieldConfig(
            privacy_lock=False,
            gateway=GatewayApiConfig(
                expose_openai_api=True,
                require_api_key=True,
                default_provider_id="local-stub",
            ),
            llm=LlmConfig(
                default_chat_provider_id="local-stub",
                default_chat_model="qwen3-stub",
                providers=[
                    LlmProviderEntry(
                        provider_id="local-stub",
                        display_name="本机回环 Stub",
                        kind="openai_compat",
                        base_url=f"{stub_url}/v1",
                        model="qwen3-stub",
                        secret_id="llm:local-stub",
                        enabled=True,
                    ),
                    LlmProviderEntry(
                        provider_id="cloud-remote",
                        display_name="外部云端服务",
                        kind="openai_compat",
                        base_url="https://api.example.invalid/v1",
                        model="remote-chat",
                        secret_id="llm:cloud-remote",
                        enabled=True,
                    ),
                ],
            ),
        )
        save_config(cfg, cfg_file)

        gw_cfg = GatewayConfig(
            channel=paths.channel,
            privacy_lock=False,
            data_dir=paths.root,
            models_dir=paths.models,
            bin_dir=paths.bin,
            envs_dir=paths.envs,
            run_dir=paths.run,
            secrets_dir=paths.secrets,
            config_file=cfg_file,
        )
        secret_reader = VaultSecretReader(paths.secrets, channel=paths.channel)
        app = create_gateway_app(gw_cfg, vault_reader=secret_reader)

        with _run_live_fastapi_gateway(app) as gw_url:
            # --- Part A: External OpenAI `/v1/*` client over real TCP loopback ---
            with httpx.Client(base_url=gw_url, trust_env=False, timeout=5.0) as ext:
                # 1. Fail-closed 401 on missing / wrong Bearer key
                assert ext.get(GATEWAY_V1_MODELS_PATH).status_code == 401
                assert ext.get(GATEWAY_V1_MODELS_PATH, headers={"Authorization": "Bearer wrong-key"}).status_code == 401

                auth_headers = {"Authorization": f"Bearer {gw_api_key}"}
                models_resp = ext.get(GATEWAY_V1_MODELS_PATH, headers=auth_headers)
                assert models_resp.status_code == 200
                model_ids = [item["id"] for item in models_resp.json()["data"]]
                assert "wield/default" in model_ids
                assert "local-stub/qwen3-stub" in model_ids

                # 2. Streaming `/v1/chat/completions` preserves reasoning_content + content + [DONE]
                with ext.stream(
                    "POST",
                    GATEWAY_V1_CHAT_COMPLETIONS_PATH,
                    headers=auth_headers,
                    json={
                        "model": "wield/default",
                        "stream": True,
                        "messages": [{"role": "user", "content": "Hello via v1"}],
                    },
                ) as s_resp:
                    assert s_resp.status_code == 200
                    raw_sse = s_resp.read().decode("utf-8")
                events = _parse_sse_data_events(raw_sse)
                assert events[-1] == "[DONE]"
                reasoning_acc = ""
                content_acc = ""
                for ev in events[:-1]:
                    parsed = json.loads(ev)
                    delta = parsed["choices"][0]["delta"]
                    reasoning_acc += str(delta.get("reasoning_content") or "")
                    content_acc += str(delta.get("content") or "")
                assert "逐步推导完成" in reasoning_acc
                assert "**答案**如下" in content_acc
                assert "print(42)" in content_acc

                # 3. Privacy Lock -> 403 offline_privacy_lock_active (0 bytes out for non-loopback)
                assert ext.post("/internal/privacy-lock", json={"enabled": True, "reason": "e2e"}).status_code == 200
                blocked = ext.post(
                    GATEWAY_V1_CHAT_COMPLETIONS_PATH,
                    headers=auth_headers,
                    json={
                        "model": "cloud-remote/remote-chat",
                        "stream": True,
                        "messages": [{"role": "user", "content": "must block"}],
                    },
                )
                assert blocked.status_code == 403
                assert blocked.json()["error"]["code"] == OFFLINE_PRIVACY_ERROR_CODE
                assert ext.post("/internal/privacy-lock", json={"enabled": False, "reason": "e2e"}).status_code == 200

            # --- Part B: `AiWorkbenchController` -> `HttpLlmStreamingClient` -> real L1 `/internal/llm/chat/stream` ---
            client = HttpLlmStreamingClient("http://127.0.0.1:1")
            client.set_base_url(gw_url)
            assert client.base_url == gw_url
            store = ChatStore(paths.workspace / "workspace.db")
            cm = ConfigManager(cfg_file)
            ctrl = AiWorkbenchController(
                paths=paths,
                config_manager=cm,
                chat_store=store,
                llm_client=client,
                gateway_base_url=gw_url,
            )
            try:
                placeholder = ctrl.send_message("请展示思考过程和 Python 代码块")
                assert placeholder is not None
                assert ctrl.wait_for_idle(timeout=8.0) is True

                msgs = store.list_messages(placeholder.session_id)
                assert len(msgs) == 2
                assistant = msgs[1]
                assert assistant.status == "completed"
                assert "逐步推导完成" in assistant.reasoning_content
                assert "**答案**如下" in assistant.content
                assert "```python\nprint(42)\n```" in assistant.content
                assert assistant.total_tokens == 30
                hits = store.search_messages("print")
                assert any(h.message_id == assistant.message_id for h in hits)
            finally:
                client.close()
                ctrl.close()
                store.close(checkpoint=True)


@pytest.mark.anyio
async def test_stream_llm_chat_flushes_buffered_think_prefix_on_explicit_reasoning_transition() -> None:
    """When an upstream emits partial `<th` content and then explicit `reasoning_content`, flush think_parser."""
    from wield.gateway.llm_service import OpenedLlmChatStream

    sse_payload = (
        b'data: {"choices":[{"delta":{"content":"<th"}}]}\n\n'
        b'data: {"choices":[{"delta":{"reasoning_content":"explicit step"}}]}\n\n'
        b'data: {"choices":[{"delta":{"content":"final answer"},"finish_reason":"stop"}]}\n\n'
        b"data: [DONE]\n\n"
    )

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=sse_payload, headers={"Content-Type": "text/event-stream"}, request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler), trust_env=False) as client:
        async with client.stream("POST", "http://127.0.0.1:11434/v1/chat/completions") as response:
            stream = OpenedLlmChatStream(
                response=response,
                endpoint_url="http://127.0.0.1:11434/v1/chat/completions",
                request_model="qwen3:8b",
                provider_id="local",
                started_monotonic=time.monotonic(),
                extra_secrets=(),
            )
            deltas = [d async for d in stream.iter_deltas()]

    combined_content = "".join(d.content_delta for d in deltas)
    combined_reasoning = "".join(d.reasoning_delta for d in deltas)
    assert "<th" in combined_content
    assert "final answer" in combined_content
    assert "explicit step" in combined_reasoning
