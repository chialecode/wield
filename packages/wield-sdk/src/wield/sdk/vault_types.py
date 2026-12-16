"""Zero-dependency envelope vault contract, AAD builder, masking, redaction, and error hierarchy.

Shared by both L0 (`wield.core.vault`, single writer) and L1 (`wield.gateway.vault`, read-only
reader) while keeping `wield-sdk` strictly Python standard library only.
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import re
from typing import Literal

VAULT_FILENAME = "vault.enc"
VAULT_FORMAT = "wield-vault"
VAULT_SCHEMA_VERSION = 1
VAULT_ALG = "AES-256-GCM"
VAULT_LOCK_FILENAME = ".vault.lock"
VAULT_DPAPI_KEY_FILENAME = "vault.dpapi.key"
VAULT_LOCAL_KEY_FILENAME = "vault.local.key"
VAULT_MASTER_KEY_BYTES = 32
VAULT_NONCE_BYTES = 12
VAULT_GCM_TAG_BYTES = 16

BANGUMI_TOKEN_SECRET_ID = "bangumi:access_token"
GATEWAY_API_KEY_SECRET_ID = "gateway:api_key"
GATEWAY_API_KEY_PREFIX = "wld-gw-"

KeyProviderKind = Literal["keyring", "dpapi_file", "local_file", "memory"]
VALID_KEY_PROVIDERS: frozenset[str] = frozenset({"keyring", "dpapi_file", "local_file", "memory"})

_CHANNEL_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_VAULT_ID_RE = re.compile(r"^[0-9a-f]{32}$")

# Redaction patterns (kept free of literal fake secret shapes to satisfy repository hygiene scans).
_BEARER_RE = re.compile(r"(?i)\b(Bearer)\s+([A-Za-z0-9._~+/=-]{6,})")
_HEADER_SECRET_RE = re.compile(
    r"(?i)\b(x-api-key|api-key|api_key|api_key_override|authorization|access_token|client_secret)"
    r"(\s*[:=]\s*[\"']?)([^\s\"',;}{)(\]]{6,})([\"']?)"
)
_SK_TOKEN_RE = re.compile(r"\b(sk-(?:proj-|ant-)?)([A-Za-z0-9_-]{8,})\b")
_WIELD_GW_TOKEN_RE = re.compile(r"\b(wld-gw-)([A-Za-z0-9_-]{8,})\b")
_URL_USERINFO_RE = re.compile(r"(?i)\b((?:https?|socks5h?)://)([^/\s:@\"'`]+):([^/\s@\"'`]+)@")


class VaultError(RuntimeError):
    """Base error for Wield encrypted credential vault operations."""


class VaultCorruptedError(VaultError):
    """Raised when `vault.enc` is malformed, tampered, or fails AES-256-GCM authentication."""


class VaultKeyMissingError(VaultError):
    """Raised when `vault.enc` exists but its corresponding master key cannot be found."""


class VaultUnavailableError(VaultError):
    """Raised when the configured master key backend is unavailable or disallowed in current mode."""


def vault_keyring_service(channel: str) -> str:
    """Return the OS keyring service name scoped strictly to a lowercase Wield channel."""
    cleaned = channel.strip()
    if not _CHANNEL_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid Wield channel for keyring namespace: {channel!r}")
    return f"app.desktop.{cleaned}.vault"


def vault_keyring_account(vault_id: str) -> str:
    """Return the OS keyring account name bound to a specific vault instance UUID."""
    cleaned = vault_id.strip().lower()
    if not cleaned or any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        raise ValueError(f"Invalid vault_id for keyring account: {vault_id!r}")
    return f"master-key-v1:{cleaned}"


def build_vault_aad(
    version: int,
    channel: str,
    vault_id: str,
    key_provider: str,
    alg: str = VAULT_ALG,
) -> bytes:
    """Build canonical UTF-8 AES-GCM Associated Authenticated Data binding envelope metadata."""
    return f"{VAULT_FORMAT}|v{int(version)}|{channel}|{vault_id}|{key_provider}|{alg}".encode()


def mask_secret_hint(secret: str) -> str:
    """Build a non-reversible masked UI hint (`••••` for short secrets, `<prefix>…<last4>` or `••••<last4>`)."""
    cleaned = secret.strip()
    if not cleaned:
        return ""
    if len(cleaned) <= 8:
        return "••••"
    if len(cleaned) >= 15 and cleaned.startswith(GATEWAY_API_KEY_PREFIX):
        return f"{GATEWAY_API_KEY_PREFIX}…{cleaned[-4:]}"
    if len(cleaned) >= 12 and cleaned.startswith(("sk-", "pk-", "ak-", "rk-")):
        return f"{cleaned[:3]}…{cleaned[-4:]}"
    return f"••••{cleaned[-4:]}"


def redact_secrets_in_text(text: str, extra_secrets: Sequence[str] = ()) -> str:
    """Redact Bearer tokens, `sk-...`/`wld-gw-...` tokens, API key headers/fields, URL creds, and explicit secrets."""
    if not text:
        return text
    redacted = text
    for secret in extra_secrets:
        if secret and len(secret) >= 4:
            redacted = redacted.replace(secret, "[REDACTED]")
    redacted = _URL_USERINFO_RE.sub(r"\1[REDACTED]@", redacted)
    redacted = _BEARER_RE.sub(r"\1 [REDACTED]", redacted)
    redacted = _HEADER_SECRET_RE.sub(r"\1\2[REDACTED]\4", redacted)
    redacted = _SK_TOKEN_RE.sub(r"\1[REDACTED]", redacted)
    redacted = _WIELD_GW_TOKEN_RE.sub(r"\1[REDACTED]", redacted)
    return redacted


@dataclass(frozen=True, slots=True)
class SecretEntryMeta:
    """Non-secret metadata exposed to UI and diagnostics (never carries plaintext secret)."""

    secret_id: str
    configured: bool = True
    masked_hint: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "secret_id": self.secret_id,
            "configured": self.configured,
            "masked_hint": self.masked_hint,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> SecretEntryMeta:
        return cls(
            secret_id=str(payload.get("secret_id", "")),
            configured=bool(payload.get("configured", True)),
            masked_hint=str(payload.get("masked_hint", "")),
            updated_at=str(payload.get("updated_at", "")),
        )


def _decode_strict_b64(raw: object, *, field_name: str) -> bytes:
    if not isinstance(raw, str) or not raw.strip():
        raise VaultCorruptedError(f"Vault envelope missing non-empty base64 field {field_name!r}")
    try:
        return base64.b64decode(raw.encode("ascii"), validate=True)
    except (UnicodeEncodeError, binascii.Error, ValueError) as exc:
        raise VaultCorruptedError(f"Vault envelope contains invalid base64 in {field_name!r}") from exc


@dataclass(frozen=True, slots=True)
class VaultEnvelope:
    """Authenticated JSON v1 envelope persisted at `<paths.secrets>/vault.enc`."""

    format: str
    version: int
    channel: str
    vault_id: str
    key_provider: KeyProviderKind
    alg: str
    nonce_b64: str
    ciphertext_b64: str

    def aad(self) -> bytes:
        return build_vault_aad(
            version=self.version,
            channel=self.channel,
            vault_id=self.vault_id,
            key_provider=self.key_provider,
            alg=self.alg,
        )

    def decode_nonce(self) -> bytes:
        nonce = _decode_strict_b64(self.nonce_b64, field_name="nonce_b64")
        if len(nonce) != VAULT_NONCE_BYTES:
            raise VaultCorruptedError(f"Vault envelope nonce must be {VAULT_NONCE_BYTES} bytes, got {len(nonce)}")
        return nonce

    def decode_ciphertext(self) -> bytes:
        ciphertext = _decode_strict_b64(self.ciphertext_b64, field_name="ciphertext_b64")
        if len(ciphertext) < VAULT_GCM_TAG_BYTES:
            raise VaultCorruptedError("Vault envelope ciphertext is shorter than AES-GCM authentication tag")
        return ciphertext

    def to_dict(self) -> dict[str, object]:
        return {
            "format": self.format,
            "version": self.version,
            "channel": self.channel,
            "vault_id": self.vault_id,
            "key_provider": self.key_provider,
            "alg": self.alg,
            "nonce_b64": self.nonce_b64,
            "ciphertext_b64": self.ciphertext_b64,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> VaultEnvelope:
        fmt = payload.get("format")
        if fmt != VAULT_FORMAT:
            raise VaultCorruptedError(f"Unsupported vault format: {fmt!r}")

        version = payload.get("version")
        if isinstance(version, bool) or version != VAULT_SCHEMA_VERSION:
            raise VaultCorruptedError(f"Unsupported vault schema version: {version!r}")

        channel = payload.get("channel")
        if not isinstance(channel, str) or not _CHANNEL_RE.fullmatch(channel.strip()):
            raise VaultCorruptedError(f"Invalid channel in vault envelope: {channel!r}")

        vault_id = payload.get("vault_id")
        if not isinstance(vault_id, str) or not _VAULT_ID_RE.fullmatch(vault_id.strip()):
            raise VaultCorruptedError(f"Invalid vault_id in vault envelope: {vault_id!r}")

        raw_provider = payload.get("key_provider")
        if not isinstance(raw_provider, str) or raw_provider not in VALID_KEY_PROVIDERS:
            raise VaultCorruptedError(f"Unsupported key_provider in vault envelope: {raw_provider!r}")
        key_provider: KeyProviderKind
        if raw_provider == "keyring":
            key_provider = "keyring"
        elif raw_provider == "dpapi_file":
            key_provider = "dpapi_file"
        elif raw_provider == "local_file":
            key_provider = "local_file"
        else:
            key_provider = "memory"

        alg = payload.get("alg")
        if alg != VAULT_ALG:
            raise VaultCorruptedError(f"Unsupported vault cipher algorithm: {alg!r}")

        nonce_b64 = payload.get("nonce_b64")
        ciphertext_b64 = payload.get("ciphertext_b64")
        if not isinstance(nonce_b64, str) or not isinstance(ciphertext_b64, str):
            raise VaultCorruptedError("Vault envelope missing nonce_b64 or ciphertext_b64")

        envelope = cls(
            format=VAULT_FORMAT,
            version=VAULT_SCHEMA_VERSION,
            channel=channel.strip(),
            vault_id=vault_id.strip(),
            key_provider=key_provider,
            alg=VAULT_ALG,
            nonce_b64=nonce_b64,
            ciphertext_b64=ciphertext_b64,
        )
        # Validate base64 and lengths eagerly.
        envelope.decode_nonce()
        envelope.decode_ciphertext()
        return envelope


__all__ = [
    "BANGUMI_TOKEN_SECRET_ID",
    "GATEWAY_API_KEY_PREFIX",
    "GATEWAY_API_KEY_SECRET_ID",
    "KeyProviderKind",
    "SecretEntryMeta",
    "VALID_KEY_PROVIDERS",
    "VAULT_ALG",
    "VAULT_DPAPI_KEY_FILENAME",
    "VAULT_FILENAME",
    "VAULT_FORMAT",
    "VAULT_GCM_TAG_BYTES",
    "VAULT_LOCAL_KEY_FILENAME",
    "VAULT_LOCK_FILENAME",
    "VAULT_MASTER_KEY_BYTES",
    "VAULT_NONCE_BYTES",
    "VAULT_SCHEMA_VERSION",
    "VaultCorruptedError",
    "VaultEnvelope",
    "VaultError",
    "VaultKeyMissingError",
    "VaultUnavailableError",
    "build_vault_aad",
    "mask_secret_hint",
    "redact_secrets_in_text",
    "vault_keyring_account",
    "vault_keyring_service",
]
