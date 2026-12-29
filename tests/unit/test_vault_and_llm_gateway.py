"""Quiet unit & loopback integration tests for AES-256-GCM envelope vault, LLM config, and L1 LLM gateway.

All synthetic secrets and credential URLs in this file are constructed dynamically at runtime
to maintain strict public repository hygiene (`scripts/check_docs.py`). Zero tests touch the
real OS keyring, real network, global hotkeys, or system clipboard.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import FrozenInstanceError
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import logging
from pathlib import Path
import socket
import sys
import threading
import tomllib
from typing import Any

import httpx
from pydantic import ValidationError
import pytest

from wield.core.config import (
    LlmConfig,
    LlmProviderEntry,
    SubtitleStudioConfig,
    WieldConfig,
    config_path_for,
    load_config,
    render_config_toml,
    save_config,
    update_config,
)
from wield.core.gateway_boot import GatewayCoordinator
from wield.core.logging_setup import (
    SecretRedactingFilter,
    close_app_logging,
    configure_app_logging,
)
from wield.core.paths import atomic_write_text, resolve_paths
from wield.core.vault import (
    DpapiFileMasterKeyProvider,
    InMemoryMasterKeyProvider,
    KeyringMasterKeyProvider,
    LocalFileMasterKeyProvider,
    SecretVault,
    create_default_vault,
    select_default_key_provider,
)
from wield.gateway import (
    OFFLINE_PRIVACY_ERROR_CODE,
    GatewayConfig,
    GatewayNetworkSettings,
    LlmGatewayService,
    OfflinePrivacyBlockedError,
    VaultSecretReader,
    create_gateway_app,
    create_guarded_async_client,
    is_host_allowed_under_privacy_lock,
    resolve_effective_gateway_proxy,
)
from wield.gateway.__main__ import GatewaySecretRedactingFilter, build_parser, configure_gateway_logging
from wield.gateway.config import read_runtime_config_overrides
from wield.sdk import (
    BANGUMI_TOKEN_SECRET_ID,
    GATEWAY_LLM_CHAT_PATH,
    GATEWAY_LLM_TEST_PATH,
    VAULT_FILENAME,
    LlmChatMessage,
    LlmChatRequest,
    LlmChatResponse,
    LlmTestRequest,
    LlmTestResponse,
    SecretEntryMeta,
    SubtitleSearchHit,
    TranscriptSegment,
    VaultCorruptedError,
    VaultKeyMissingError,
    VaultUnavailableError,
    build_vault_aad,
    is_loopback_host,
    is_private_lan_ip,
    mask_secret_hint,
    redact_secrets_in_text,
    should_bypass_proxy,
    strip_url_sensitive_parts,
    validate_llm_base_url,
    vault_keyring_account,
    vault_keyring_service,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _synth_sk(tag: str = "demo") -> str:
    """Build a synthetic OpenAI-like token dynamically without literal secret patterns in source."""
    return "sk-" + f"{tag}0123456789abcdefghij"


def _synth_cred_url(scheme: str = "http", host: str = "example.invalid") -> str:
    return scheme + "://" + "alice" + ":" + "topsecret99" + f"@{host}/v1"


def _make_paths(tmp_path: Path, *, channel: str = "wield-test") -> Any:
    assert channel in {"wield", "wield-sandbox", "wield-test"}
    paths = resolve_paths(
        channel=channel,  # type: ignore[arg-type]
        env={"WIELD_HOME": str(tmp_path / f"home_{channel}")},
        source_run=False,
    )
    paths.ensure_dirs()
    return paths


class _StubKeyringBackend:
    """In-memory mock matching `keyring` backend API for deterministic tests."""

    def __init__(self) -> None:
        self.store: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, account: str) -> str | None:
        return self.store.get((service, account))

    def set_password(self, service: str, account: str, password: str) -> None:
        self.store[(service, account)] = password

    def delete_password(self, service: str, account: str) -> None:
        self.store.pop((service, account), None)


class _FailKeyringStub:
    """Mock simulating `keyring.backends.fail.Keyring`."""

    __module__ = "keyring.backends.fail"


@contextmanager
def _run_stub_http_server(
    handler_cls: type[BaseHTTPRequestHandler],
) -> Iterator[tuple[str, int]]:
    server = HTTPServer(("127.0.0.1", 0), handler_cls)
    port = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}", port
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2.0)


# =============================================================================
# 1. wield-sdk Pure-Stdlib Contracts (Vault, LLM, URL/Loopback, Media Updates)
# =============================================================================


def test_sdk_vault_helpers_masking_aad_and_redaction() -> None:
    assert GATEWAY_LLM_CHAT_PATH == "/internal/llm/chat"
    assert GATEWAY_LLM_TEST_PATH == "/internal/llm/test"
    assert BANGUMI_TOKEN_SECRET_ID == "bangumi:access_token"

    assert vault_keyring_service("wield-sandbox") == "app.desktop.wield-sandbox.vault"
    assert vault_keyring_account("a" * 32) == f"master-key-v1:{'a' * 32}"
    with pytest.raises(ValueError):
        vault_keyring_service("WIELD_UPPER")

    aad = build_vault_aad(1, "wield-sandbox", "b" * 32, "keyring")
    assert aad == f"wield-vault|v1|wield-sandbox|{'b' * 32}|keyring|AES-256-GCM".encode()

    assert mask_secret_hint("") == ""
    assert mask_secret_hint("short8") == "••••"
    assert mask_secret_hint("12345678") == "••••"
    token = _synth_sk("mask")
    assert mask_secret_hint(token) == f"sk-…{token[-4:]}"
    assert mask_secret_hint("custom-token-9876") == "••••9876"

    cred_url = _synth_cred_url("https", "api.example.invalid")
    raw_log = f"Authorization: Bearer {token} | x-api-key: anotherSecretVal123 | proxy={cred_url} | raw={token}"
    scrubbed = redact_secrets_in_text(raw_log, extra_secrets=("custom-extra-9999",))
    assert token not in scrubbed
    assert "anotherSecretVal123" not in scrubbed
    assert "topsecret99" not in scrubbed
    assert "[REDACTED]" in scrubbed

    meta = SecretEntryMeta(secret_id="llm:openai", configured=True, masked_hint="sk-…ghij", updated_at="2026-12-16Z")
    assert SecretEntryMeta.from_dict(meta.to_dict()) == meta


def test_sdk_llm_url_loopback_private_lan_and_dtos() -> None:
    assert validate_llm_base_url("https://api.example.test/v1/") == "https://api.example.test/v1"
    assert validate_llm_base_url("http://127.0.0.1:11434/") == "http://127.0.0.1:11434"
    for bad in (
        "",
        "ftp://127.0.0.1:11434/v1",
        "http://127.0.0.1:11434/v1?key=abc",
        "http://127.0.0.1:11434/v1#frag",
        "http://127.0.0.1:11434/has space",
        "http://127.0.0.1:99999/v1",
        _synth_cred_url("https", "api.example.test"),
    ):
        with pytest.raises(ValueError):
            validate_llm_base_url(bad)

    assert strip_url_sensitive_parts(_synth_cred_url("https", "api.example.test") + "?tok=secret#f") == (
        "https://api.example.test/v1"
    )

    dns_calls = 0

    def _forbid_dns(host: str, port: int | None) -> list[tuple[int, int, int, str, tuple[object, ...]]]:
        nonlocal dns_calls
        dns_calls += 1
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

    assert is_loopback_host("127.0.0.1", resolver=_forbid_dns) is True
    assert is_loopback_host("::1", resolver=_forbid_dns) is True
    assert is_loopback_host("[::1]", resolver=_forbid_dns) is True
    assert is_loopback_host("::ffff:127.0.0.1", resolver=_forbid_dns) is True
    for non_loopback in (
        "0.0.0.0",
        "::",
        "::ffff:8.8.8.8",
        "::ffff:192.168.1.10",
        "localhost.evil.com",
        "127.0.0.1.evil.com",
        "sub.localhost",
        "api.openai.com",
    ):
        assert is_loopback_host(non_loopback, resolver=_forbid_dns) is False
    assert dns_calls == 0, "Spoofed/non-loopback hosts must be rejected with 0 DNS calls"

    # Hijacked localhost pointing to a non-loopback IP is rejected.
    assert is_loopback_host("localhost", resolver=_forbid_dns) is False
    assert dns_calls == 1

    # Strict RFC1918 / ULA check.
    assert is_private_lan_ip("10.1.2.3") is True
    assert is_private_lan_ip("172.16.0.5") is True
    assert is_private_lan_ip("192.168.1.50") is True
    assert is_private_lan_ip("fd00::1234") is True
    for non_lan in ("127.0.0.1", "::1", "0.0.0.0", "::", "8.8.8.8", "169.254.169.254", "example.com"):
        assert is_private_lan_ip(non_lan) is False

    # Proxy bypass rules.
    assert should_bypass_proxy("127.0.0.1", "") is True
    assert should_bypass_proxy("internal.corp.test", "*.corp.test,10.0.0.0/8") is True
    assert should_bypass_proxy("10.20.30.40", "*.corp.test,10.0.0.0/8") is True
    assert should_bypass_proxy("api.openai.com", "*.corp.test,10.0.0.0/8") is False

    # DTO roundtrips, immutability, and LlmTestRequest repr redaction.
    chat_req = LlmChatRequest(
        base_url="http://127.0.0.1:11434/v1",
        model="qwen2.5:7b",
        messages=(LlmChatMessage(role="system", content="sys"), LlmChatMessage(role="user", content="hello")),
        provider_id="ollama-local",
        kind="ollama",
        secret_id="",
        temperature=0.1,
        max_tokens=512,
        response_format_json=True,
    )
    assert LlmChatRequest.from_dict(json.loads(json.dumps(chat_req.to_dict()))) == chat_req

    chat_resp = LlmChatResponse(
        content="hi",
        model="qwen2.5:7b",
        provider_id="ollama-local",
        finish_reason="stop",
        prompt_tokens=10,
        completion_tokens=4,
        total_tokens=14,
        latency_ms=42,
    )
    assert LlmChatResponse.from_dict(json.loads(json.dumps(chat_resp.to_dict()))) == chat_resp

    secret_draft = _synth_sk("draft")
    test_req = LlmTestRequest(
        base_url="https://api.example.test/v1",
        kind="openai_compat",
        provider_id="cloud-1",
        api_key_override=secret_draft,
    )
    assert secret_draft not in repr(test_req)
    assert "[REDACTED]" in repr(test_req)
    assert LlmTestRequest.from_dict(json.loads(json.dumps(test_req.to_dict()))) == test_req

    test_resp = LlmTestResponse(
        ok=True,
        message="Connected",
        available_models=("model-a", "model-b"),
        latency_ms=15,
        status_code=200,
        is_local_loopback=True,
    )
    assert LlmTestResponse.from_dict(json.loads(json.dumps(test_resp.to_dict()))) == test_resp

    frozen_field = "model"
    with pytest.raises(FrozenInstanceError):
        setattr(chat_req, frozen_field, "mutated")


def test_sdk_media_types_polished_text_and_bilingual_search_hit_compat() -> None:
    raw_seg = TranscriptSegment(index=0, start_ms=0, end_ms=1000, text="えっと今日は")
    assert raw_seg.effective_source_text == "えっと今日は"
    assert raw_seg.has_polish is False
    assert raw_seg.has_translation is False
    assert "polished_text" not in raw_seg.to_dict()

    polished_seg = TranscriptSegment(
        index=1,
        start_ms=1000,
        end_ms=2500,
        text="えっと今日はいい天気",
        polished_text="今日はいい天気ですね。",
        translated_text="今天天气真好呢。",
        language="ja",
    )
    assert polished_seg.effective_source_text == "今日はいい天気ですね。"
    assert polished_seg.has_polish is True
    assert polished_seg.has_translation is True
    encoded = json.loads(json.dumps(polished_seg.to_dict(), ensure_ascii=False))
    assert encoded["polished_text"] == "今日はいい天気ですね。"
    assert TranscriptSegment.from_dict(encoded) == polished_seg

    plain_hit = SubtitleSearchHit("k1", "ep01.mp4", 0, 0, 1000, "raw")
    assert "polished_text" not in plain_hit.to_dict()
    assert "translated_text" not in plain_hit.to_dict()
    assert SubtitleSearchHit.from_dict(plain_hit.to_dict()) == plain_hit

    bilingual_hit = SubtitleSearchHit("k1", "ep01.mp4", 1, 1000, 2000, "raw", "polished", "译文")
    hit_payload = bilingual_hit.to_dict()
    assert hit_payload["polished_text"] == "polished"
    assert hit_payload["translated_text"] == "译文"
    assert SubtitleSearchHit.from_dict(hit_payload) == bilingual_hit


# =============================================================================
# 2. L0 Envelope Vault & Key Providers (CRUD, Rotation, AAD, Tamper, Quiet Guard)
# =============================================================================


def test_secret_vault_crud_fresh_nonce_rotation_and_tamper_protection(tmp_path: Path) -> None:
    secrets_dir = tmp_path / "secrets"
    key_provider = InMemoryMasterKeyProvider()
    vault = SecretVault(secrets_dir, channel="wield-sandbox", key_provider=key_provider)

    assert vault.exists() is False
    assert vault.get_secret("llm:openai") is None
    assert vault.get_secret_meta("llm:openai").configured is False
    assert vault.list_secret_metadata() == []

    secret_a = _synth_sk("alpha")
    secret_b = _synth_sk("beta")
    meta_a = vault.set_secret("llm:openai", secret_a)
    assert meta_a.configured is True
    assert meta_a.masked_hint == mask_secret_hint(secret_a)
    assert secret_a not in meta_a.masked_hint
    assert vault.exists() is True
    assert vault.get_secret("llm:openai") == secret_a

    # Plaintext secret must NEVER appear on disk inside vault.enc.
    raw_disk_1 = (secrets_dir / VAULT_FILENAME).read_text(encoding="utf-8")
    assert secret_a not in raw_disk_1
    env_1 = json.loads(raw_disk_1)
    assert env_1["format"] == "wield-vault"
    assert env_1["version"] == 1
    assert env_1["channel"] == "wield-sandbox"
    assert env_1["alg"] == "AES-256-GCM"
    nonce_1 = env_1["nonce_b64"]
    vault_id_1 = env_1["vault_id"]

    # Updating generates a fresh 12-byte nonce on every write.
    vault.set_secret("llm:deepseek", secret_b)
    env_2 = json.loads((secrets_dir / VAULT_FILENAME).read_text(encoding="utf-8"))
    assert env_2["vault_id"] == vault_id_1
    assert env_2["nonce_b64"] != nonce_1
    assert vault.get_secret("llm:openai") == secret_a
    assert vault.get_secret("llm:deepseek") == secret_b
    assert [m.secret_id for m in vault.list_secret_metadata()] == ["llm:deepseek", "llm:openai"]

    # Crash-safe master key rotation allocates a new vault_id & removes old key while keeping entries.
    new_vault_id = vault.rotate_master_key()
    assert new_vault_id != vault_id_1
    assert key_provider.get_key(channel="wield-sandbox", vault_id=vault_id_1) is None
    assert key_provider.get_key(channel="wield-sandbox", vault_id=new_vault_id) is not None
    assert vault.get_secret("llm:openai") == secret_a
    assert vault.get_secret("llm:deepseek") == secret_b

    # Delete removes entry cleanly.
    assert vault.delete_secret("llm:deepseek") is True
    assert vault.delete_secret("llm:deepseek") is False
    assert vault.get_secret("llm:deepseek") is None
    assert vault.get_secret("llm:openai") == secret_a

    # Cross-channel transplant: same vault.enc opened under production channel 'wield' MUST fail.
    prod_vault = SecretVault(secrets_dir, channel="wield", key_provider=key_provider)
    with pytest.raises(VaultCorruptedError, match="channel mismatch"):
        prod_vault.get_secret("llm:openai")

    # Even if attacker edits JSON `channel` field AND copies master key, AAD mismatch rejects it.
    env_tampered = json.loads((secrets_dir / VAULT_FILENAME).read_text(encoding="utf-8"))
    env_tampered["channel"] = "wield"
    tampered_dir = tmp_path / "tampered_channel"
    tampered_dir.mkdir()
    (tampered_dir / VAULT_FILENAME).write_text(json.dumps(env_tampered), encoding="utf-8")
    current_key = key_provider.get_key(channel="wield-sandbox", vault_id=new_vault_id)
    assert current_key is not None
    key_provider.store_key(channel="wield", vault_id=new_vault_id, key=current_key)
    tampered_vault = SecretVault(tampered_dir, channel="wield", key_provider=key_provider)
    with pytest.raises(VaultCorruptedError, match="authentication failed"):
        tampered_vault.get_secret("llm:openai")


def test_corrupt_or_missing_key_vault_never_silently_overwritten_and_explicit_reset(tmp_path: Path) -> None:
    secrets_dir = tmp_path / "secrets"
    key_provider = InMemoryMasterKeyProvider()
    vault = SecretVault(secrets_dir, channel="wield-sandbox", key_provider=key_provider)
    vault.set_secret("llm:a", _synth_sk("orig"))
    original_bytes = vault.vault_path.read_bytes()
    vault_id = json.loads(original_bytes.decode("utf-8"))["vault_id"]

    # 1. Missing master key raises VaultKeyMissingError on both read AND write; file stays intact!
    key_provider.delete_key(channel="wield-sandbox", vault_id=vault_id)
    with pytest.raises(VaultKeyMissingError):
        vault.get_secret("llm:a")
    with pytest.raises(VaultKeyMissingError):
        vault.set_secret("llm:b", _synth_sk("new"))
    assert vault.vault_path.read_bytes() == original_bytes
    ok, err_msg = vault.health_check()
    assert ok is False and err_msg

    # 2. Explicit backup_and_reset_vault backs up to vault.enc.corrupt.<utc>.bak and clears active file.
    backup_path = vault.backup_and_reset_vault()
    assert backup_path is not None and backup_path.is_file()
    assert backup_path.name.startswith("vault.enc.corrupt.") and backup_path.name.endswith(".bak")
    assert backup_path.read_bytes() == original_bytes
    assert vault.exists() is False

    # Re-initialization succeeds cleanly after explicit reset.
    fresh_secret = _synth_sk("fresh")
    vault.set_secret("llm:fresh", fresh_secret)
    assert vault.get_secret("llm:fresh") == fresh_secret

    # 3. Corrupted JSON bytes are never silently overwritten on set_secret either.
    corrupt_bytes = b"{not valid json"
    vault.vault_path.write_bytes(corrupt_bytes)
    with pytest.raises(VaultCorruptedError):
        vault.set_secret("llm:x", _synth_sk("nope"))
    assert vault.vault_path.read_bytes() == corrupt_bytes


def test_keyring_provider_quiet_guard_fail_rejection_and_stub_roundtrip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Hard-forbid when WIELD_QUIET=1
    monkeypatch.setenv("WIELD_QUIET", "1")
    monkeypatch.delenv("QT_QPA_PLATFORM", raising=False)
    kr_live = KeyringMasterKeyProvider()
    with pytest.raises(VaultUnavailableError, match="WIELD_QUIET"):
        kr_live.get_key(channel="wield-sandbox", vault_id="c" * 32)

    # 2. Hard-forbid when QT_QPA_PLATFORM=offscreen
    monkeypatch.delenv("WIELD_QUIET", raising=False)
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    with pytest.raises(VaultUnavailableError, match="offscreen"):
        kr_live.get_key(channel="wield-sandbox", vault_id="c" * 32)

    # 3. Hard-forbid for rehearsal channel wield-test even with stub backend + allow_in_quiet=True
    stub = _StubKeyringBackend()
    kr_stub = KeyringMasterKeyProvider(backend=stub, allow_in_quiet=True)
    with pytest.raises(VaultUnavailableError, match="wield-test"):
        kr_stub.get_key(channel="wield-test", vault_id="c" * 32)

    # 4. Reject fail/null keyring backend
    kr_fail = KeyringMasterKeyProvider(backend=_FailKeyringStub(), allow_in_quiet=True)
    with pytest.raises(VaultUnavailableError, match="unavailable"):
        kr_fail.get_key(channel="wield-sandbox", vault_id="c" * 32)

    # 5. Full roundtrip with stub keyring backend verifies 44-char ASCII base64 & channel namespace.
    vault = SecretVault(tmp_path / "kr_secrets", channel="wield-sandbox", key_provider=kr_stub)
    tok = _synth_sk("kr")
    vault.set_secret(BANGUMI_TOKEN_SECRET_ID, tok)
    assert vault.get_secret(BANGUMI_TOKEN_SECRET_ID) == tok
    assert len(stub.store) == 1
    (service, account), stored_b64 = next(iter(stub.store.items()))
    assert service == "app.desktop.wield-sandbox.vault"
    assert account.startswith("master-key-v1:")
    assert len(stored_b64) == 44 and stored_b64.isascii()

    # 6. Default provider selection in quiet/test mode never picks KeyringMasterKeyProvider.
    monkeypatch.setenv("WIELD_QUIET", "1")
    paths = _make_paths(tmp_path, channel="wield-test")
    assert isinstance(select_default_key_provider(paths), LocalFileMasterKeyProvider)
    default_vault = create_default_vault(paths)
    default_vault.set_secret("llm:default", tok)
    assert default_vault.get_secret("llm:default") == tok


def test_local_file_and_dpapi_providers_cross_process_reader_hot_reload(tmp_path: Path) -> None:
    secrets_dir = tmp_path / "local_secrets"
    l0_vault = SecretVault(
        secrets_dir,
        channel="wield-test",
        key_provider=LocalFileMasterKeyProvider(secrets_dir),
    )
    l1_reader = VaultSecretReader(secrets_dir, channel="wield-test")

    assert l1_reader.get_secret("llm:p1") is None

    k1 = _synth_sk("one")
    k2 = _synth_sk("two")
    l0_vault.set_secret("llm:p1", k1)
    assert l1_reader.get_secret("llm:p1") == k1

    # L0 updates secret -> L1 hot-reloads without restarting.
    l0_vault.set_secret("llm:p1", k2)
    assert l1_reader.get_secret("llm:p1") == k2

    # L0 rotates master key -> L1 reads rotated envelope transparently.
    l0_vault.rotate_master_key()
    assert l1_reader.get_secret("llm:p1") == k2

    # DPAPI portable key provider: real Win32 DPAPI on Windows, VaultUnavailableError on non-Windows.
    dpapi_dir = tmp_path / "dpapi_secrets"
    dpapi_provider = DpapiFileMasterKeyProvider(dpapi_dir)
    dpapi_vault = SecretVault(dpapi_dir, channel="wield-sandbox", key_provider=dpapi_provider)
    if sys.platform == "win32":
        dpapi_tok = _synth_sk("dpapi")
        dpapi_vault.set_secret("llm:portable", dpapi_tok)
        assert dpapi_provider.key_path.is_file()
        assert dpapi_tok not in dpapi_provider.key_path.read_text(encoding="utf-8")
        assert dpapi_vault.get_secret("llm:portable") == dpapi_tok
        l1_dpapi_reader = VaultSecretReader(dpapi_dir, channel="wield-sandbox")
        assert l1_dpapi_reader.get_secret("llm:portable") == dpapi_tok
    else:
        with pytest.raises(VaultUnavailableError):
            dpapi_vault.set_secret("llm:portable", _synth_sk("dpapi"))


# =============================================================================
# 3. Config `[llm]`, Boot `--secrets-dir`, & Log Secret Redaction
# =============================================================================


def test_config_llm_section_roundtrip_validation_and_zero_eager_vault_import(tmp_path: Path) -> None:
    # Ensure config.py never eagerly imports vault/keyring/cryptography (light-startup invariant).
    config_src = REPO_ROOT / "packages" / "wield-app" / "src" / "wield" / "core" / "config.py"
    tree = ast.parse(config_src.read_text(encoding="utf-8"), filename=str(config_src))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in {"keyring", "cryptography"}
                assert not alias.name.startswith("wield.core.vault")
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] not in {"keyring", "cryptography"}
            assert not node.module.startswith("wield.core.vault")

    assert SubtitleStudioConfig().subtitle_display_mode == "bilingual_tgt_top"

    p_ollama = LlmProviderEntry(
        provider_id="ollama-local",
        display_name="Local Ollama",
        kind="ollama",
        base_url="http://127.0.0.1:11434/v1/",
        model="qwen2.5:7b",
    )
    assert p_ollama.base_url == "http://127.0.0.1:11434/v1"
    p_cloud = LlmProviderEntry(
        provider_id="deepseek",
        display_name="DeepSeek",
        kind="openai_compat",
        base_url="https://api.deepseek.com/v1",
        model="deepseek-chat",
        secret_id="llm:deepseek",
        timeout_sec=90.0,
        temperature=0.3,
    )

    with pytest.raises(ValidationError):
        LlmProviderEntry(
            provider_id="bad",
            display_name="Bad",
            base_url=_synth_cred_url("https", "api.example.test"),
        )
    with pytest.raises(ValidationError):
        LlmConfig(providers=[p_ollama, p_ollama])

    cfg_path = tmp_path / "config.toml"
    atomic_write_text(
        cfg_path,
        "# Top header\n"
        "[llm]\n"
        "# keep llm note\n"
        "batch_size = 20 # keep batch comment\n"
        "[subtitle_studio]\n"
        'subtitle_display_mode = "bilingual_src_top" # keep mode comment\n',
    )

    updated = update_config(
        cfg_path,
        lambda c: (
            setattr(
                c,
                "llm",
                LlmConfig(
                    default_translation_provider_id="deepseek",
                    batch_size=25,
                    context_window=4,
                    translation_mode="polish_only",
                    enable_reflection=True,
                    prompt_style="general",
                    providers=[p_ollama, p_cloud],
                ),
            )
            or c
        ),
    )
    raw = cfg_path.read_text(encoding="utf-8")
    assert "# keep llm note" in raw
    assert "# keep batch comment" in raw
    assert "# keep mode comment" in raw
    assert "[[llm.providers]]" in raw
    assert tomllib.loads(raw)["subtitle_studio"]["subtitle_display_mode"] == "bilingual_src_top"
    assert load_config(cfg_path) == updated

    # Fresh default render is valid TOML and roundtrips identically.
    fresh = render_config_toml(WieldConfig(llm=LlmConfig(providers=[p_ollama])))
    assert len(tomllib.loads(fresh)["llm"]["providers"]) == 1


def test_gateway_boot_passes_secrets_dir_and_log_filters_redact_secrets(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path, channel="wield-test")
    coordinator = GatewayCoordinator(paths, config_path=config_path_for(paths))
    argv, _env = coordinator.build_spawn_command()
    assert "--secrets-dir" in argv
    assert Path(argv[argv.index("--secrets-dir") + 1]) == paths.secrets

    parsed_cli = build_parser().parse_args(["--secrets-dir", str(paths.secrets)])
    assert parsed_cli.secrets_dir == paths.secrets

    # L0 app.log redaction (direct message, format args, and exception traceback).
    # Use neutral fixture names (avoiding `secret`/`token` in identifiers) so static analyzers
    # do not flag intentional redaction-filter test inputs as clear-text secret logging.
    synthetic_sample = _synth_sk("applog")
    proxy_sample = _synth_cred_url("http", "proxy.invalid")
    app_logs = tmp_path / "app_logs"
    handler = configure_app_logging(app_logs, force_in_quiet=True)
    assert handler is not None
    try:
        app_logger = logging.getLogger("wield.test_redaction")
        app_logger.info("Sending Authorization: Bearer %s via %s", synthetic_sample, proxy_sample)
        try:
            raise RuntimeError(f"upstream failed with x-api-key: {synthetic_sample}")
        except RuntimeError:
            app_logger.exception("request failed")
        handler.flush()
    finally:
        close_app_logging()

    app_log_text = (app_logs / "app.log").read_text(encoding="utf-8")
    assert synthetic_sample not in app_log_text
    assert "topsecret99" not in app_log_text
    assert "[REDACTED]" in app_log_text

    # L1 gateway.log redaction.
    gw_logs = tmp_path / "gw_logs"
    gw_handlers = configure_gateway_logging(gw_logs)
    try:
        assert any(isinstance(f, GatewaySecretRedactingFilter) for h in gw_handlers for f in h.filters)
        gw_logger = logging.getLogger("wield.gateway.test_redaction")
        gw_logger.warning("Leak attempt: Bearer %s and %s", synthetic_sample, proxy_sample)
        for h in gw_handlers:
            h.flush()
    finally:
        for h in gw_handlers:
            h.close()

    gw_log_text = (gw_logs / "gateway.log").read_text(encoding="utf-8")
    assert synthetic_sample not in gw_log_text
    assert "topsecret99" not in gw_log_text
    assert "[REDACTED]" in gw_log_text

    # Direct filter unit check.
    rec = logging.LogRecord("x", logging.INFO, __file__, 1, "key=%s", (synthetic_sample,), None)
    assert SecretRedactingFilter().filter(rec) is True
    assert synthetic_sample not in rec.getMessage()


# =============================================================================
# 4. L1 Gateway `/internal/llm/chat`, `/internal/llm/test`, 0B Privacy Lock & Proxy
# =============================================================================


def test_l1_privacy_lock_strict_lan_whitelist_and_host_spoofing() -> None:
    dns_calls = 0

    def _forbid_dns(host: str, port: int | None) -> list[tuple[int, int, int, str, tuple[object, ...]]]:
        nonlocal dns_calls
        dns_calls += 1
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]

    # RFC1918 & ULA allowed only when explicitly whitelisted.
    assert is_host_allowed_under_privacy_lock("192.168.1.50", allowed_lan_ips=("192.168.1.50",)) is True
    assert is_host_allowed_under_privacy_lock("fd00::5", allowed_lan_ips=("fd00::5",)) is True

    # Public IP, unspecified IP, AWS metadata IP, or domains in allowed_lan_ips MUST be rejected.
    for illegal_lan in ("8.8.8.8", "0.0.0.0", "::", "169.254.169.254", "localhost.evil.com"):
        assert (
            is_host_allowed_under_privacy_lock(
                illegal_lan,
                allowed_lan_ips=(illegal_lan,),
                resolver=_forbid_dns,
            )
            is False
        )
    assert dns_calls == 0

    err = OfflinePrivacyBlockedError(
        host="api.example.invalid",
        url=_synth_cred_url("https", "api.example.invalid") + "?q=1",
    )
    assert "topsecret99" not in err.url
    assert "?q=1" not in err.url


async def test_l1_llm_chat_test_privacy_lock_redirect_cap_and_redaction(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path, channel="wield-test")
    vault = SecretVault(
        paths.secrets,
        channel="wield-test",
        key_provider=LocalFileMasterKeyProvider(paths.secrets),
    )
    saved_secret = _synth_sk("saved")
    override_secret = _synth_sk("override")
    vault.set_secret("llm:stub", saved_secret)

    seen_auth_headers: list[str | None] = []
    redirect_target_hits = 0

    class _RedirectTargetHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            nonlocal redirect_target_hits
            redirect_target_hits += 1
            self.send_response(200)
            self.end_headers()

        def do_POST(self) -> None:
            nonlocal redirect_target_hits
            redirect_target_hits += 1
            self.send_response(200)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    with _run_stub_http_server(_RedirectTargetHandler) as (redir_target_url, _redir_port):

        class _LlmStubHandler(BaseHTTPRequestHandler):
            def _write_json(self, status: int, payload: dict[str, object]) -> None:
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                auth = self.headers.get("Authorization")
                seen_auth_headers.append(auth)
                if self.path == "/v1/models":
                    self._write_json(200, {"data": [{"id": "qwen2.5:7b"}, {"id": "gpt-4o-mini"}]})
                elif self.path == "/ollama-only/v1/models":
                    self._write_json(404, {"error": "not found"})
                elif self.path == "/ollama-405/v1/models":
                    self._write_json(405, {"error": "method not allowed"})
                elif self.path == "/api/tags":
                    self._write_json(200, {"models": [{"name": "qwen2.5:14b"}]})
                elif self.path == "/redir/models":
                    self.send_response(302)
                    self.send_header("Location", f"{redir_target_url}/stolen")
                    self.end_headers()
                elif self.path == "/echo-err/models":
                    self._write_json(401, {"error": {"message": f"Invalid token {auth}"}})
                else:
                    self._write_json(404, {"error": "unknown"})

            def do_POST(self) -> None:
                auth = self.headers.get("Authorization")
                seen_auth_headers.append(auth)
                length = int(self.headers.get("Content-Length", "0"))
                raw_req = self.rfile.read(length) if length > 0 else b"{}"
                req_json = json.loads(raw_req.decode("utf-8"))

                if self.path == "/v1/chat/completions":
                    self._write_json(
                        200,
                        {
                            "model": req_json.get("model", "stub"),
                            "choices": [
                                {
                                    "message": {"role": "assistant", "content": '{"ok": true}'},
                                    "finish_reason": "stop",
                                }
                            ],
                            "usage": {"prompt_tokens": 12, "completion_tokens": 5, "total_tokens": 17},
                        },
                    )
                elif self.path == "/redir/chat/completions":
                    self.send_response(302)
                    self.send_header("Location", f"{redir_target_url}/stolen")
                    self.end_headers()
                elif self.path == "/huge/chat/completions":
                    big = b"x" * (40 * 1024)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(big)))
                    self.end_headers()
                    self.wfile.write(big)
                elif self.path == "/echo-err/chat/completions":
                    self._write_json(401, {"error": {"message": f"Rejected credential {auth}"}})
                else:
                    self._write_json(404, {"error": "unknown"})

            def log_message(self, format: str, *args: object) -> None:
                del format, args

        with _run_stub_http_server(_LlmStubHandler) as (stub_url, _stub_port):
            cfg = GatewayConfig(
                channel="wield-test",
                privacy_lock=True,
                data_dir=paths.root,
                secrets_dir=paths.secrets,
            )
            app = create_gateway_app(cfg)
            # Lower cap for fast response-cap verification without allocating >8 MiB.
            app.state.llm_service._max_response_bytes = 8 * 1024  # noqa: SLF001

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://127.0.0.1",
                trust_env=False,
            ) as client:
                # 1. Privacy Lock ON: cloud URL is blocked with HTTP 403 even if kind="ollama"!
                blocked_chat = await client.post(
                    GATEWAY_LLM_CHAT_PATH,
                    json={
                        "kind": "ollama",
                        "base_url": "https://api.openai.com/v1",
                        "model": "gpt-4o-mini",
                        "messages": [{"role": "user", "content": "hi"}],
                    },
                )
                assert blocked_chat.status_code == 403
                assert blocked_chat.json()["error"] == OFFLINE_PRIVACY_ERROR_CODE

                blocked_test = await client.post(
                    GATEWAY_LLM_TEST_PATH,
                    json={
                        "kind": "openai_compat",
                        "base_url": "https://api.openai.com/v1",
                        "api_key_override": override_secret,
                    },
                )
                assert blocked_test.status_code == 403
                assert blocked_test.json()["error"] == OFFLINE_PRIVACY_ERROR_CODE
                assert override_secret not in blocked_test.text

                # 2. Privacy Lock ON: loopback Ollama WITHOUT secret_id succeeds and omits Authorization!
                seen_auth_headers.clear()
                local_chat = await client.post(
                    GATEWAY_LLM_CHAT_PATH,
                    json={
                        "provider_id": "ollama-local",
                        "kind": "ollama",
                        "base_url": f"{stub_url}/v1",
                        "model": "qwen2.5:7b",
                        "messages": [{"role": "user", "content": "こんにちは"}],
                    },
                )
                assert local_chat.status_code == 200
                body = local_chat.json()
                assert body["content"] == '{"ok": true}'
                assert body["total_tokens"] == 17
                assert seen_auth_headers[-1] is None

                # 3. Vault-backed chat resolves secret_id from VaultSecretReader -> sends Bearer header.
                vault_chat = await client.post(
                    GATEWAY_LLM_CHAT_PATH,
                    json={
                        "provider_id": "stub-auth",
                        "kind": "openai_compat",
                        "base_url": f"{stub_url}/v1",
                        "model": "gpt-4o-mini",
                        "secret_id": "llm:stub",
                        "messages": [{"role": "user", "content": "hello"}],
                        "response_format_json": True,
                    },
                )
                assert vault_chat.status_code == 200
                assert seen_auth_headers[-1] == f"Bearer {saved_secret}"

                # 4. /internal/llm/chat strictly forbids raw api_key fields.
                bad_field = await client.post(
                    GATEWAY_LLM_CHAT_PATH,
                    json={
                        "base_url": f"{stub_url}/v1",
                        "model": "m",
                        "messages": [{"role": "user", "content": "x"}],
                        "api_key": saved_secret,
                    },
                )
                assert bad_field.status_code == 422

                # 5. Missing secret_id in vault -> HTTP 400 secret_not_configured.
                missing_sec = await client.post(
                    GATEWAY_LLM_CHAT_PATH,
                    json={
                        "base_url": f"{stub_url}/v1",
                        "model": "m",
                        "secret_id": "llm:does-not-exist",
                        "messages": [{"role": "user", "content": "x"}],
                    },
                )
                assert missing_sec.status_code == 400
                assert missing_sec.json()["error"] == "secret_not_configured"

                # 6. Redirect blocking (follow_redirects=False) on BOTH chat and test -> 0 hits on target!
                redir_chat = await client.post(
                    GATEWAY_LLM_CHAT_PATH,
                    json={
                        "base_url": f"{stub_url}/redir",
                        "model": "m",
                        "secret_id": "llm:stub",
                        "messages": [{"role": "user", "content": "x"}],
                    },
                )
                assert redir_chat.status_code == 502
                assert redir_chat.json()["error"] == "redirect_blocked"

                redir_test = await client.post(
                    GATEWAY_LLM_TEST_PATH,
                    json={"base_url": f"{stub_url}/redir", "api_key_override": override_secret},
                )
                assert redir_test.status_code == 200
                assert redir_test.json()["ok"] is False
                assert "redirect" in redir_test.json()["message"].lower()
                assert redirect_target_hits == 0

                # 7. Response size cap blocks oversized upstream bodies.
                huge_chat = await client.post(
                    GATEWAY_LLM_CHAT_PATH,
                    json={
                        "base_url": f"{stub_url}/huge",
                        "model": "m",
                        "messages": [{"role": "user", "content": "x"}],
                    },
                )
                assert huge_chat.status_code == 502
                assert huge_chat.json()["error"] == "response_too_large"

                # 8. Upstream error echoing secret is redacted on both /chat and /test (with override).
                err_chat = await client.post(
                    GATEWAY_LLM_CHAT_PATH,
                    json={
                        "base_url": f"{stub_url}/echo-err",
                        "model": "m",
                        "secret_id": "llm:stub",
                        "messages": [{"role": "user", "content": "x"}],
                    },
                )
                assert err_chat.status_code == 502
                assert saved_secret not in err_chat.text
                assert "[REDACTED]" in err_chat.text

                err_test = await client.post(
                    GATEWAY_LLM_TEST_PATH,
                    json={"base_url": f"{stub_url}/echo-err", "api_key_override": override_secret},
                )
                assert err_test.status_code == 200
                assert err_test.json()["ok"] is False
                assert override_secret not in err_test.text
                assert "[REDACTED]" in err_test.text

                # 9. /internal/llm/test probes /v1/models and Ollama /api/tags fallback.
                ok_test = await client.post(
                    GATEWAY_LLM_TEST_PATH,
                    json={"base_url": f"{stub_url}/v1", "api_key_override": override_secret},
                )
                assert ok_test.status_code == 200
                ok_body = ok_test.json()
                assert ok_body["ok"] is True
                assert ok_body["available_models"] == ["qwen2.5:7b", "gpt-4o-mini"]
                assert ok_body["is_local_loopback"] is True
                assert seen_auth_headers[-1] == f"Bearer {override_secret}"
                assert override_secret not in ok_test.text
                # Transient override must never be persisted to vault.enc.
                assert override_secret not in vault.vault_path.read_text(encoding="utf-8")

                ollama_tags = await client.post(
                    GATEWAY_LLM_TEST_PATH,
                    json={"kind": "ollama", "base_url": f"{stub_url}/ollama-only/v1"},
                )
                assert ollama_tags.status_code == 200
                assert ollama_tags.json()["ok"] is True
                assert ollama_tags.json()["available_models"] == ["qwen2.5:14b"]

                # Unified `kind="openai_compat"` on loopback automatically falls back to `/api/tags` on 404/405!
                for fallback_prefix in ("ollama-only", "ollama-405"):
                    compat_fallback = await client.post(
                        GATEWAY_LLM_TEST_PATH,
                        json={"kind": "openai_compat", "base_url": f"{stub_url}/{fallback_prefix}/v1"},
                    )
                    assert compat_fallback.status_code == 200
                    assert compat_fallback.json()["ok"] is True
                    assert compat_fallback.json()["available_models"] == ["qwen2.5:14b"]
                    assert compat_fallback.json()["is_local_loopback"] is True

                # 10. Corrupt vault.enc surfaces HTTP 503 vault_error cleanly.
                vault.vault_path.write_text("{corrupt", encoding="utf-8")
                app.state.vault_reader.invalidate_cache()
                corrupt_resp = await client.post(
                    GATEWAY_LLM_CHAT_PATH,
                    json={
                        "base_url": f"{stub_url}/v1",
                        "model": "m",
                        "secret_id": "llm:stub",
                        "messages": [{"role": "user", "content": "x"}],
                    },
                )
                assert corrupt_resp.status_code == 503
                assert corrupt_resp.json()["error"] == "vault_error"

            await app.state.guarded_client.aclose()


async def test_l1_guarded_transport_honors_live_network_proxy_unlocked_and_zero_bytes_locked(
    tmp_path: Path,
) -> None:
    proxy_hits: list[str] = []
    proxy_bytes = 0

    class _ProxyStubHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            nonlocal proxy_bytes
            proxy_hits.append(self.path)
            proxy_bytes += len(self.path)
            body = json.dumps({"via_proxy": True, "target": self.path}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    class _DirectLoopbackHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = b'{"direct_loopback":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    with (
        _run_stub_http_server(_ProxyStubHandler) as (proxy_url, _pport),
        _run_stub_http_server(_DirectLoopbackHandler) as (direct_url, _dport),
    ):
        cfg_file = tmp_path / "config.toml"
        cfg = WieldConfig()
        cfg.network.proxy_mode = "custom"
        cfg.network.proxy_url = proxy_url
        cfg.network.no_proxy = "bypass.example.invalid"
        save_config(cfg, cfg_file)

        parsed_overrides = read_runtime_config_overrides(cfg_file)
        assert parsed_overrides.network == GatewayNetworkSettings(
            proxy_mode="custom",
            proxy_url=proxy_url,
            no_proxy="bypass.example.invalid",
        )
        assert resolve_effective_gateway_proxy(parsed_overrides.network, "http://api.example.invalid/v1") == proxy_url
        assert resolve_effective_gateway_proxy(parsed_overrides.network, "http://bypass.example.invalid/v1") is None
        assert resolve_effective_gateway_proxy(parsed_overrides.network, f"{direct_url}/v1") is None
        assert (
            resolve_effective_gateway_proxy(
                parsed_overrides.network,
                "http://api.example.invalid/v1",
                privacy_lock=True,
            )
            is None
        )

        locked = [True]
        async with create_guarded_async_client(
            privacy_lock_getter=lambda: locked[0],
            network_settings_getter=lambda: read_runtime_config_overrides(cfg_file).network,
        ) as client:
            # 1. Locked: cloud request blocked with 0 bytes to proxy!
            with pytest.raises(OfflinePrivacyBlockedError):
                await client.get("http://api.example.invalid/v1/models")
            assert proxy_bytes == 0

            # 2. Unlocked: loopback STILL bypasses proxy directly (0 proxy hits).
            locked[0] = False
            loop_resp = await client.get(f"{direct_url}/ping")
            assert loop_resp.status_code == 200
            assert loop_resp.json() == {"direct_loopback": True}
            assert proxy_bytes == 0

            # 3. Unlocked: non-loopback routes through live [network] custom proxy.
            proxied = await client.get("http://api.example.invalid/v1/models")
            assert proxied.status_code == 200
            assert proxied.json()["via_proxy"] is True
            assert len(proxy_hits) == 1

            # 4. Re-locked: immediately blocks again with 0 additional bytes to proxy.
            locked[0] = True
            bytes_before = proxy_bytes
            with pytest.raises(OfflinePrivacyBlockedError):
                await client.get("http://api.example.invalid/v1/models")
            assert proxy_bytes == bytes_before


def test_atomic_write_private_bytes_posix_single_fd_close_on_write_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify POSIX `_atomic_write_private_bytes` never double-closes an fd already owned by `os.fdopen`."""
    import wield.core.vault as vault_mod

    target = tmp_path / "secret.bin"
    closed_fds: list[int] = []

    class _FailingHandle:
        def __init__(self, fd: int) -> None:
            self._fd = fd
            self.closed = False

        def __enter__(self) -> _FailingHandle:
            return self

        def __exit__(self, *_exc: object) -> None:
            self.closed = True

        def write(self, _data: bytes) -> int:
            raise OSError("simulated disk full")

        def flush(self) -> None:
            return None

        def fileno(self) -> int:
            return self._fd

    # Case 1: os.fdopen succeeds -> handle owns fd; write error must NOT call os.close(fd) a second time.
    monkeypatch.setattr(vault_mod.os, "name", "posix")
    monkeypatch.setattr(vault_mod.os, "open", lambda *_a, **_k: 42)
    monkeypatch.setattr(vault_mod.os, "fdopen", lambda fd, _mode: _FailingHandle(fd))
    monkeypatch.setattr(vault_mod.os, "close", lambda fd: closed_fds.append(fd))
    with pytest.raises(OSError, match="simulated disk full"):
        vault_mod._atomic_write_private_bytes(target, b"payload")
    assert closed_fds == []
    assert list(tmp_path.glob("*.tmp")) == []

    # Case 2: os.fdopen itself fails -> fd is still owned by caller and MUST be closed once.
    def _fail_fdopen(_fd: int, _mode: str) -> Any:
        raise OSError("fdopen failed")

    monkeypatch.setattr(vault_mod.os, "fdopen", _fail_fdopen)
    with pytest.raises(OSError, match="fdopen failed"):
        vault_mod._atomic_write_private_bytes(target, b"payload")
    assert closed_fds == [42]


def test_vault_concurrent_l0_writes_and_rotations_with_l1_reader_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify `.vault.lock` serializes concurrent L0 writes/rotations against L1 `VaultSecretReader`."""
    import errno
    import time

    import wield.gateway.vault as gw_vault_mod

    secrets_dir = tmp_path / "concurrent_secrets"
    l0_vault = SecretVault(
        secrets_dir,
        channel="wield-test",
        key_provider=LocalFileMasterKeyProvider(secrets_dir),
    )
    initial_val = _synth_sk("init")
    l0_vault.set_secret("llm:concurrent", initial_val)
    valid_values: set[str] = {initial_val}
    valid_lock = threading.Lock()
    stop_event = threading.Event()
    errors: list[BaseException] = []
    read_count = 0

    def _writer() -> None:
        try:
            for idx in range(24):
                val = _synth_sk(f"w{idx:02d}")
                with valid_lock:
                    valid_values.add(val)
                l0_vault.set_secret("llm:concurrent", val)
                if idx % 4 == 3:
                    l0_vault.rotate_master_key()
                time.sleep(0.002)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            stop_event.set()

    def _reader(force_invalidate: bool) -> None:
        nonlocal read_count
        reader = VaultSecretReader(secrets_dir, channel="wield-test")
        try:
            while not stop_event.is_set():
                if force_invalidate:
                    reader.invalidate_cache()
                got = reader.get_secret("llm:concurrent")
                with valid_lock:
                    assert got in valid_values, f"Unexpected secret value during concurrent rotation: {got!r}"
                    read_count += 1
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    writer_t = threading.Thread(target=_writer, daemon=True)
    reader_a = threading.Thread(target=_reader, args=(False,), daemon=True)
    reader_b = threading.Thread(target=_reader, args=(True,), daemon=True)
    writer_t.start()
    reader_a.start()
    reader_b.start()
    writer_t.join(timeout=15.0)
    stop_event.set()
    reader_a.join(timeout=5.0)
    reader_b.join(timeout=5.0)

    assert not errors, f"Concurrent L0/L1 vault access raised errors: {errors!r}"
    assert read_count > 0
    final_reader = VaultSecretReader(secrets_dir, channel="wield-test")
    assert final_reader.get_secret("llm:concurrent") == _synth_sk("w23")

    # Verify read-only filesystem lock failure (`EROFS`) falls back gracefully to unlocked read.
    class _ReadOnlyLock:
        def __init__(self, *_a: object, **_k: object) -> None:
            return None

        def acquire(self) -> None:
            raise OSError(errno.EROFS, "read-only filesystem")

        def release(self) -> None:
            return None

    monkeypatch.setattr(gw_vault_mod, "FileLock", _ReadOnlyLock)
    final_reader.invalidate_cache()
    assert final_reader.get_secret("llm:concurrent") == _synth_sk("w23")


def test_llm_service_module_has_zero_gui_cuda_or_core_imports() -> None:
    """Verify new L1 gateway modules keep strict DAG boundaries."""
    forbidden = {"pyside6", "shiboken6", "pyqt6", "torch", "onnxruntime", "wield.core"}
    for name in ("vault.py", "llm_service.py", "config.py", "app.py", "__main__.py"):
        path = REPO_ROOT / "packages" / "wield-gateway" / "src" / "wield" / "gateway" / name
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    low = alias.name.lower()
                    assert low.split(".")[0] not in forbidden
                    assert not low.startswith("wield.core")
            elif isinstance(node, ast.ImportFrom) and node.module:
                low = node.module.lower()
                assert low.split(".")[0] not in forbidden
                assert not low.startswith("wield.core")
    assert LlmGatewayService is not None
