"""Single-writer AES-256-GCM envelope credential vault for Wield L0 (`<paths.secrets>/vault.enc`).

Security invariants:
- Master key is 32 bytes generated with `os.urandom(32)`, stored via an injectable
  `MasterKeyProvider`:
  - `KeyringMasterKeyProvider` (OS Credential Manager via `keyring`, base64-encoded 44-char ASCII;
    strictly forbidden when `WIELD_QUIET=1`, `QT_QPA_PLATFORM=offscreen`, or `channel=="wield-dev-test"`).
  - `DpapiFileMasterKeyProvider` (Windows portable `.wield-portable` via `crypt32.CryptProtectData`
    with `CRYPTPROTECT_UI_FORBIDDEN=0x01` and channel/vault-bound entropy in `vault.dpapi.key`).
  - `LocalFileMasterKeyProvider` (`vault.local.key` with `0o600` POSIX permissions for headless
    Linux without D-Bus or cross-process L0<->L1 tests).
  - `InMemoryMasterKeyProvider` (isolated in-memory store for unit tests).
- Every write generates a fresh 12-byte nonce (`os.urandom(12)`), binds channel/vault/provider/alg
  into AES-256-GCM AAD, acquires `FileLock(<secrets>/.vault.lock)`, and atomically replaces
  `vault.enc` (`0o600` on POSIX, `flush` + `fsync` + `os.replace`).
- Corrupt, tampered, cross-channel transplanted, or missing-key vaults are NEVER silently
  overwritten; callers must explicitly invoke `backup_and_reset_vault()` on user confirmation.
"""

from __future__ import annotations

import base64
import binascii
import contextlib
import ctypes
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import sys
import threading
from typing import Any, Protocol, runtime_checkable
import uuid

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from filelock import FileLock

from wield.core.paths import WieldPaths
from wield.sdk.vault_types import (
    VAULT_ALG,
    VAULT_DPAPI_KEY_FILENAME,
    VAULT_FILENAME,
    VAULT_FORMAT,
    VAULT_LOCAL_KEY_FILENAME,
    VAULT_LOCK_FILENAME,
    VAULT_MASTER_KEY_BYTES,
    VAULT_NONCE_BYTES,
    VAULT_SCHEMA_VERSION,
    KeyProviderKind,
    SecretEntryMeta,
    VaultCorruptedError,
    VaultEnvelope,
    VaultKeyMissingError,
    VaultUnavailableError,
    build_vault_aad,
    mask_secret_hint,
    vault_keyring_account,
    vault_keyring_service,
)

_CRYPTPROTECT_UI_FORBIDDEN = 0x01
_LOCAL_KEY_FORMAT = "wield-local-key"
_DPAPI_KEY_FORMAT = "wield-dpapi-key"
_KEY_STORE_VERSION = 1


def _utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _utc_backup_stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")


def _is_quiet_or_offscreen_env() -> bool:
    if os.environ.get("WIELD_QUIET", "").strip() == "1":
        return True
    return os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen"


def _ensure_private_dir(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        with contextlib.suppress(OSError):
            os.chmod(directory, 0o700)


def _atomic_write_private_bytes(path: Path, data: bytes) -> None:
    """Atomically write sensitive file bytes with `0o600` permissions on POSIX + fsync + replace."""
    target = path.expanduser()
    _ensure_private_dir(target.parent)
    tmp_path = target.with_name(f".{target.name}.{uuid.uuid4().hex}.wield-tmp")
    try:
        if os.name != "nt":
            fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            fd_owned = True
            try:
                handle = os.fdopen(fd, "wb")
                fd_owned = False
                with handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
            except BaseException:
                if fd_owned:
                    with contextlib.suppress(OSError):
                        os.close(fd)
                raise
            with contextlib.suppress(OSError):
                os.chmod(tmp_path, 0o600)
        else:
            with tmp_path.open("wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        if os.name != "nt":
            with contextlib.suppress(OSError):
                os.chmod(target, 0o600)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def _validate_master_key(key: bytes, *, source: str) -> bytes:
    if not isinstance(key, bytes) or len(key) != VAULT_MASTER_KEY_BYTES:
        raise VaultCorruptedError(
            f"Master key from {source} must be exactly {VAULT_MASTER_KEY_BYTES} bytes, "
            f"got {len(key) if isinstance(key, bytes) else type(key).__name__}"
        )
    return key


def _encode_master_key_b64(key: bytes) -> str:
    validated = _validate_master_key(key, source="key_generator")
    return base64.b64encode(validated).decode("ascii")


def _decode_master_key_b64(raw: str, *, source: str) -> bytes:
    cleaned = raw.strip()
    if not cleaned:
        raise VaultCorruptedError(f"Master key from {source} is empty")
    try:
        decoded = base64.b64decode(cleaned.encode("ascii"), validate=True)
    except (UnicodeEncodeError, binascii.Error, ValueError) as exc:
        raise VaultCorruptedError(f"Master key from {source} is not valid ASCII base64") from exc
    return _validate_master_key(decoded, source=source)


def _validate_secret_id(secret_id: str) -> str:
    cleaned = secret_id.strip()
    if not cleaned:
        raise ValueError("secret_id must be a non-empty string")
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError(f"secret_id must not contain whitespace or control characters: {secret_id!r}")
    return cleaned


@runtime_checkable
class MasterKeyProvider(Protocol):
    """Injectable master-key storage provider for `SecretVault`."""

    @property
    def kind(self) -> KeyProviderKind: ...

    def get_key(self, *, channel: str, vault_id: str) -> bytes | None: ...

    def store_key(self, *, channel: str, vault_id: str, key: bytes) -> None: ...

    def delete_key(self, *, channel: str, vault_id: str) -> None: ...


class InMemoryMasterKeyProvider:
    """Thread-safe in-memory master key provider for isolated unit tests (zero OS side effects)."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._keys: dict[tuple[str, str], bytes] = {}

    @property
    def kind(self) -> KeyProviderKind:
        return "memory"

    def get_key(self, *, channel: str, vault_id: str) -> bytes | None:
        with self._lock:
            return self._keys.get((channel, vault_id))

    def store_key(self, *, channel: str, vault_id: str, key: bytes) -> None:
        validated = _validate_master_key(key, source="memory")
        with self._lock:
            self._keys[(channel, vault_id)] = validated

    def delete_key(self, *, channel: str, vault_id: str) -> None:
        with self._lock:
            self._keys.pop((channel, vault_id), None)


class LocalFileMasterKeyProvider:
    """File-backed master key store (`vault.local.key`, `0o600` on POSIX) for quiet tests & headless Linux."""

    def __init__(self, secrets_dir: Path, *, filename: str = VAULT_LOCAL_KEY_FILENAME) -> None:
        self._secrets_dir = Path(secrets_dir).expanduser().resolve()
        self._key_path = self._secrets_dir / filename

    @property
    def kind(self) -> KeyProviderKind:
        return "local_file"

    @property
    def key_path(self) -> Path:
        return self._key_path

    def _read_store(self, *, expected_channel: str) -> dict[str, str]:
        if not self._key_path.is_file():
            return {}
        try:
            raw = json.loads(self._key_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise VaultCorruptedError(f"Failed to parse local key file {self._key_path.name}: {exc}") from exc
        if not isinstance(raw, dict):
            raise VaultCorruptedError("Local key store payload must be a JSON object")
        if raw.get("format") != _LOCAL_KEY_FORMAT or raw.get("version") != _KEY_STORE_VERSION:
            raise VaultCorruptedError("Unsupported local key store format or version")
        stored_channel = raw.get("channel")
        if stored_channel != expected_channel:
            raise VaultCorruptedError(f"Local key store channel mismatch ({stored_channel!r} != {expected_channel!r})")
        keys = raw.get("keys")
        if not isinstance(keys, dict):
            raise VaultCorruptedError("Local key store missing 'keys' map")
        return {str(k): str(v) for k, v in keys.items()}

    def _write_store(self, *, channel: str, keys: dict[str, str]) -> None:
        payload = {
            "format": _LOCAL_KEY_FORMAT,
            "version": _KEY_STORE_VERSION,
            "channel": channel,
            "keys": keys,
        }
        encoded = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
        _atomic_write_private_bytes(self._key_path, encoded)

    def get_key(self, *, channel: str, vault_id: str) -> bytes | None:
        keys = self._read_store(expected_channel=channel)
        raw_b64 = keys.get(vault_id)
        if raw_b64 is None:
            return None
        return _decode_master_key_b64(raw_b64, source="local_file")

    def store_key(self, *, channel: str, vault_id: str, key: bytes) -> None:
        keys = self._read_store(expected_channel=channel)
        keys[vault_id] = _encode_master_key_b64(key)
        self._write_store(channel=channel, keys=keys)

    def delete_key(self, *, channel: str, vault_id: str) -> None:
        if not self._key_path.is_file():
            return
        keys = self._read_store(expected_channel=channel)
        if vault_id in keys:
            del keys[vault_id]
            self._write_store(channel=channel, keys=keys)


class _WinDataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.c_uint32),
        ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
    ]


def _dpapi_entropy(channel: str, vault_id: str) -> bytes:
    return f"wield-dpapi-v1:{channel}:{vault_id}".encode()


def _dpapi_protect_bytes(plaintext: bytes, *, entropy: bytes) -> bytes:
    if sys.platform != "win32":
        raise VaultUnavailableError("Windows DPAPI master key protection is only supported on win32")
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    protect_fn = crypt32.CryptProtectData
    protect_fn.argtypes = [
        ctypes.POINTER(_WinDataBlob),
        ctypes.c_wchar_p,
        ctypes.POINTER(_WinDataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(_WinDataBlob),
    ]
    protect_fn.restype = ctypes.c_int

    local_free = kernel32.LocalFree
    local_free.argtypes = [ctypes.c_void_p]
    local_free.restype = ctypes.c_void_p

    in_buf = (ctypes.c_ubyte * len(plaintext)).from_buffer_copy(plaintext)
    in_blob = _WinDataBlob(len(plaintext), in_buf)
    ent_buf = (ctypes.c_ubyte * len(entropy)).from_buffer_copy(entropy)
    ent_blob = _WinDataBlob(len(entropy), ent_buf)
    out_blob = _WinDataBlob()

    ok = int(
        protect_fn(
            ctypes.byref(in_blob),
            "Wield Portable Vault Master Key",
            ctypes.byref(ent_blob),
            None,
            None,
            _CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out_blob),
        )
    )
    if not ok:
        err = ctypes.get_last_error()
        raise VaultUnavailableError(f"Windows DPAPI CryptProtectData failed (winerror={err})")
    try:
        return bytes(ctypes.string_at(out_blob.pbData, out_blob.cbData))
    finally:
        if out_blob.pbData:
            local_free(out_blob.pbData)


def _dpapi_unprotect_bytes(ciphertext: bytes, *, entropy: bytes) -> bytes:
    if sys.platform != "win32":
        raise VaultUnavailableError("Windows DPAPI master key unprotection is only supported on win32")
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    unprotect_fn = crypt32.CryptUnprotectData
    unprotect_fn.argtypes = [
        ctypes.POINTER(_WinDataBlob),
        ctypes.POINTER(ctypes.c_wchar_p),
        ctypes.POINTER(_WinDataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(_WinDataBlob),
    ]
    unprotect_fn.restype = ctypes.c_int

    local_free = kernel32.LocalFree
    local_free.argtypes = [ctypes.c_void_p]
    local_free.restype = ctypes.c_void_p

    in_buf = (ctypes.c_ubyte * len(ciphertext)).from_buffer_copy(ciphertext)
    in_blob = _WinDataBlob(len(ciphertext), in_buf)
    ent_buf = (ctypes.c_ubyte * len(entropy)).from_buffer_copy(entropy)
    ent_blob = _WinDataBlob(len(entropy), ent_buf)
    out_blob = _WinDataBlob()

    ok = int(
        unprotect_fn(
            ctypes.byref(in_blob),
            None,
            ctypes.byref(ent_blob),
            None,
            None,
            _CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out_blob),
        )
    )
    if not ok:
        err = ctypes.get_last_error()
        raise VaultCorruptedError(f"Windows DPAPI CryptUnprotectData failed (winerror={err})")
    try:
        return bytes(ctypes.string_at(out_blob.pbData, out_blob.cbData))
    finally:
        if out_blob.pbData:
            local_free(out_blob.pbData)


class DpapiFileMasterKeyProvider:
    """Windows portable master key store using Win32 DPAPI (`vault.dpapi.key`)."""

    def __init__(self, secrets_dir: Path, *, filename: str = VAULT_DPAPI_KEY_FILENAME) -> None:
        self._secrets_dir = Path(secrets_dir).expanduser().resolve()
        self._key_path = self._secrets_dir / filename

    @property
    def kind(self) -> KeyProviderKind:
        return "dpapi_file"

    @property
    def key_path(self) -> Path:
        return self._key_path

    def _read_store(self, *, expected_channel: str) -> dict[str, str]:
        if not self._key_path.is_file():
            return {}
        try:
            raw = json.loads(self._key_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise VaultCorruptedError(f"Failed to parse DPAPI key file {self._key_path.name}: {exc}") from exc
        if not isinstance(raw, dict):
            raise VaultCorruptedError("DPAPI key store payload must be a JSON object")
        if raw.get("format") != _DPAPI_KEY_FORMAT or raw.get("version") != _KEY_STORE_VERSION:
            raise VaultCorruptedError("Unsupported DPAPI key store format or version")
        stored_channel = raw.get("channel")
        if stored_channel != expected_channel:
            raise VaultCorruptedError(f"DPAPI key store channel mismatch ({stored_channel!r} != {expected_channel!r})")
        keys = raw.get("keys")
        if not isinstance(keys, dict):
            raise VaultCorruptedError("DPAPI key store missing 'keys' map")
        return {str(k): str(v) for k, v in keys.items()}

    def _write_store(self, *, channel: str, keys: dict[str, str]) -> None:
        payload = {
            "format": _DPAPI_KEY_FORMAT,
            "version": _KEY_STORE_VERSION,
            "channel": channel,
            "keys": keys,
        }
        encoded = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
        _atomic_write_private_bytes(self._key_path, encoded)

    def get_key(self, *, channel: str, vault_id: str) -> bytes | None:
        keys = self._read_store(expected_channel=channel)
        raw_b64 = keys.get(vault_id)
        if raw_b64 is None:
            return None
        try:
            protected = base64.b64decode(raw_b64.encode("ascii"), validate=True)
        except (UnicodeEncodeError, binascii.Error, ValueError) as exc:
            raise VaultCorruptedError("DPAPI key entry is not valid base64") from exc
        raw_key = _dpapi_unprotect_bytes(protected, entropy=_dpapi_entropy(channel, vault_id))
        return _validate_master_key(raw_key, source="dpapi_file")

    def store_key(self, *, channel: str, vault_id: str, key: bytes) -> None:
        validated = _validate_master_key(key, source="dpapi_file")
        protected = _dpapi_protect_bytes(validated, entropy=_dpapi_entropy(channel, vault_id))
        keys = self._read_store(expected_channel=channel)
        keys[vault_id] = base64.b64encode(protected).decode("ascii")
        self._write_store(channel=channel, keys=keys)

    def delete_key(self, *, channel: str, vault_id: str) -> None:
        if not self._key_path.is_file():
            return
        keys = self._read_store(expected_channel=channel)
        if vault_id in keys:
            del keys[vault_id]
            self._write_store(channel=channel, keys=keys)


def _is_rejected_keyring_backend(backend: object) -> bool:
    cls = type(backend)
    mod_name = getattr(cls, "__module__", "").lower()
    cls_name = getattr(cls, "__name__", "").lower()
    if "fail" in mod_name or "null" in mod_name:
        return True
    if cls_name in {"keyring", "failkeyring", "nullkeyring"} and ("fail" in mod_name or "null" in mod_name):
        return True
    if "fail" in cls_name or "null" in cls_name:
        return True
    return False


class KeyringMasterKeyProvider:
    """OS credential-store master key provider backed by `keyring` (strictly blocked in quiet/test modes)."""

    def __init__(self, *, backend: Any | None = None, allow_in_quiet: bool = False) -> None:
        self._backend = backend
        self._allow_in_quiet = bool(allow_in_quiet)

    @property
    def kind(self) -> KeyProviderKind:
        return "keyring"

    def _resolve_backend(self, *, channel: str) -> Any:
        if channel == "wield-dev-test":
            raise VaultUnavailableError(
                "OS keyring backend is strictly forbidden for rehearsal channel 'wield-dev-test'"
            )
        if not self._allow_in_quiet and _is_quiet_or_offscreen_env():
            raise VaultUnavailableError(
                "OS keyring backend is strictly forbidden when WIELD_QUIET=1 or QT_QPA_PLATFORM=offscreen"
            )

        if self._backend is not None:
            backend = self._backend
        else:
            import keyring

            backend = keyring.get_keyring()

        if backend is None or _is_rejected_keyring_backend(backend):
            raise VaultUnavailableError(f"OS keyring backend is unavailable or unusable ({type(backend).__name__})")
        return backend

    @staticmethod
    def is_os_keyring_available(*, channel: str = "wield-dev") -> bool:
        """Return True iff a live non-fail/non-null OS keyring is available and allowed."""
        if channel == "wield-dev-test" or _is_quiet_or_offscreen_env():
            return False
        try:
            import keyring

            backend = keyring.get_keyring()
        except Exception:
            return False
        return backend is not None and not _is_rejected_keyring_backend(backend)

    def get_key(self, *, channel: str, vault_id: str) -> bytes | None:
        backend = self._resolve_backend(channel=channel)
        service = vault_keyring_service(channel)
        account = vault_keyring_account(vault_id)
        try:
            raw_b64 = backend.get_password(service, account)
        except Exception as exc:
            raise VaultUnavailableError(f"Failed to read master key from OS keyring: {exc}") from exc
        if raw_b64 is None:
            return None
        if not isinstance(raw_b64, str):
            raise VaultCorruptedError("OS keyring returned non-string master key payload")
        return _decode_master_key_b64(raw_b64, source="keyring")

    def store_key(self, *, channel: str, vault_id: str, key: bytes) -> None:
        backend = self._resolve_backend(channel=channel)
        service = vault_keyring_service(channel)
        account = vault_keyring_account(vault_id)
        encoded = _encode_master_key_b64(key)
        try:
            backend.set_password(service, account, encoded)
        except Exception as exc:
            raise VaultUnavailableError(f"Failed to write master key to OS keyring: {exc}") from exc

    def delete_key(self, *, channel: str, vault_id: str) -> None:
        backend = self._resolve_backend(channel=channel)
        service = vault_keyring_service(channel)
        account = vault_keyring_account(vault_id)
        try:
            backend.delete_password(service, account)
        except Exception as exc:
            # Ignore missing-password delete errors across different keyring backends.
            exc_name = type(exc).__name__.lower()
            if "notfound" in exc_name or "passworddeleteerror" in exc_name:
                return
            raise VaultUnavailableError(f"Failed to delete master key from OS keyring: {exc}") from exc


class SecretVault:
    """Single-writer L0 envelope credential store (`<paths.secrets>/vault.enc`)."""

    def __init__(
        self,
        secrets_dir: Path,
        *,
        channel: str,
        key_provider: MasterKeyProvider,
        lock_timeout_sec: float = 10.0,
    ) -> None:
        self._secrets_dir = Path(secrets_dir).expanduser().resolve()
        self._channel = channel.strip()
        if not self._channel:
            raise ValueError("SecretVault requires a non-empty lowercase channel name")
        self._key_provider = key_provider
        self._lock_timeout_sec = max(1.0, float(lock_timeout_sec))

    @property
    def secrets_dir(self) -> Path:
        return self._secrets_dir

    @property
    def vault_path(self) -> Path:
        return self._secrets_dir / VAULT_FILENAME

    @property
    def lock_path(self) -> Path:
        return self._secrets_dir / VAULT_LOCK_FILENAME

    @property
    def channel(self) -> str:
        return self._channel

    @property
    def key_provider(self) -> MasterKeyProvider:
        return self._key_provider

    def exists(self) -> bool:
        return self.vault_path.is_file()

    def _file_lock(self) -> FileLock:
        _ensure_private_dir(self._secrets_dir)
        return FileLock(str(self.lock_path), timeout=self._lock_timeout_sec)

    def _load_envelope_and_entries_unlocked(self) -> tuple[VaultEnvelope, bytes, dict[str, dict[str, str]]] | None:
        if not self.vault_path.is_file():
            return None
        try:
            raw_text = self.vault_path.read_text(encoding="utf-8")
            raw_obj = json.loads(raw_text)
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise VaultCorruptedError(f"Vault file {self.vault_path.name} is unreadable or invalid JSON") from exc
        if not isinstance(raw_obj, dict):
            raise VaultCorruptedError("Vault file root must be a JSON object")

        envelope = VaultEnvelope.from_dict(raw_obj)
        if envelope.channel != self._channel:
            raise VaultCorruptedError(
                f"Vault channel mismatch (envelope={envelope.channel!r}, active={self._channel!r})"
            )
        if envelope.key_provider != self._key_provider.kind:
            raise VaultCorruptedError(
                f"Vault key_provider mismatch (envelope={envelope.key_provider!r}, "
                f"configured={self._key_provider.kind!r})"
            )

        master_key = self._key_provider.get_key(channel=self._channel, vault_id=envelope.vault_id)
        if master_key is None:
            raise VaultKeyMissingError(
                f"Master key for vault {envelope.vault_id} (channel={self._channel!r}, "
                f"provider={envelope.key_provider!r}) is missing"
            )
        validated_key = _validate_master_key(master_key, source=envelope.key_provider)

        aad = build_vault_aad(
            version=VAULT_SCHEMA_VERSION,
            channel=self._channel,
            vault_id=envelope.vault_id,
            key_provider=self._key_provider.kind,
            alg=VAULT_ALG,
        )
        nonce = envelope.decode_nonce()
        ciphertext = envelope.decode_ciphertext()
        try:
            plaintext_bytes = AESGCM(validated_key).decrypt(nonce, ciphertext, aad)
        except InvalidTag as exc:
            raise VaultCorruptedError(
                "Vault AES-256-GCM authentication failed (tampered ciphertext, header, or wrong key)"
            ) from exc

        try:
            inner = json.loads(plaintext_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise VaultCorruptedError("Decrypted vault payload is not valid UTF-8 JSON") from exc
        if not isinstance(inner, dict):
            raise VaultCorruptedError("Decrypted vault payload root must be a JSON object")
        raw_secrets = inner.get("secrets")
        if not isinstance(raw_secrets, dict):
            raise VaultCorruptedError("Decrypted vault payload missing 'secrets' object")

        entries: dict[str, dict[str, str]] = {}
        for k, v in raw_secrets.items():
            if not isinstance(k, str):
                raise VaultCorruptedError("Decrypted vault secret key must be a string")
            if isinstance(v, dict) and isinstance(v.get("value"), str):
                entries[k] = {
                    "value": v["value"],
                    "updated_at": str(v.get("updated_at", "")),
                }
            elif isinstance(v, str):
                entries[k] = {"value": v, "updated_at": ""}
            else:
                raise VaultCorruptedError(f"Decrypted vault entry for {k!r} has invalid shape")

        return envelope, validated_key, entries

    def _write_entries_unlocked(
        self,
        *,
        vault_id: str,
        master_key: bytes,
        entries: dict[str, dict[str, str]],
    ) -> VaultEnvelope:
        validated_key = _validate_master_key(master_key, source=self._key_provider.kind)
        nonce = os.urandom(VAULT_NONCE_BYTES)
        assert len(nonce) == VAULT_NONCE_BYTES
        aad = build_vault_aad(
            version=VAULT_SCHEMA_VERSION,
            channel=self._channel,
            vault_id=vault_id,
            key_provider=self._key_provider.kind,
            alg=VAULT_ALG,
        )
        plaintext = json.dumps({"secrets": entries}, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ciphertext = AESGCM(validated_key).encrypt(nonce, plaintext, aad)
        envelope = VaultEnvelope(
            format=VAULT_FORMAT,
            version=VAULT_SCHEMA_VERSION,
            channel=self._channel,
            vault_id=vault_id,
            key_provider=self._key_provider.kind,
            alg=VAULT_ALG,
            nonce_b64=base64.b64encode(nonce).decode("ascii"),
            ciphertext_b64=base64.b64encode(ciphertext).decode("ascii"),
        )
        serialized = (json.dumps(envelope.to_dict(), ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        _atomic_write_private_bytes(self.vault_path, serialized)
        return envelope

    def get_secret(self, secret_id: str) -> str | None:
        """Decrypt and return the plaintext secret for `secret_id`, or `None` if not configured."""
        cleaned_id = _validate_secret_id(secret_id)
        with self._file_lock():
            loaded = self._load_envelope_and_entries_unlocked()
            if loaded is None:
                return None
            _env, _key, entries = loaded
            item = entries.get(cleaned_id)
            return item["value"] if item is not None else None

    def set_secret(self, secret_id: str, value: str) -> SecretEntryMeta:
        """Store or update `secret_id` atomically in `vault.enc` with a fresh 12-byte AES-GCM nonce."""
        cleaned_id = _validate_secret_id(secret_id)
        if not isinstance(value, str) or not value.strip():
            raise ValueError("Secret value must be a non-empty string")
        cleaned_value = value.strip()

        with self._file_lock():
            loaded = self._load_envelope_and_entries_unlocked()
            if loaded is None:
                vault_id = uuid.uuid4().hex
                master_key = os.urandom(VAULT_MASTER_KEY_BYTES)
                assert len(master_key) == VAULT_MASTER_KEY_BYTES
                self._key_provider.store_key(channel=self._channel, vault_id=vault_id, key=master_key)
                entries: dict[str, dict[str, str]] = {}
            else:
                envelope, master_key, entries = loaded
                vault_id = envelope.vault_id

            updated_at = _utc_now_iso()
            entries[cleaned_id] = {
                "value": cleaned_value,
                "updated_at": updated_at,
            }
            self._write_entries_unlocked(vault_id=vault_id, master_key=master_key, entries=entries)
            return SecretEntryMeta(
                secret_id=cleaned_id,
                configured=True,
                masked_hint=mask_secret_hint(cleaned_value),
                updated_at=updated_at,
            )

    def delete_secret(self, secret_id: str) -> bool:
        """Remove `secret_id` from `vault.enc` if present; returns True when an entry was deleted."""
        cleaned_id = _validate_secret_id(secret_id)
        with self._file_lock():
            loaded = self._load_envelope_and_entries_unlocked()
            if loaded is None:
                return False
            envelope, master_key, entries = loaded
            if cleaned_id not in entries:
                return False
            del entries[cleaned_id]
            self._write_entries_unlocked(vault_id=envelope.vault_id, master_key=master_key, entries=entries)
            return True

    def has_secret(self, secret_id: str) -> bool:
        return self.get_secret(secret_id) is not None

    def get_secret_meta(self, secret_id: str) -> SecretEntryMeta:
        """Return masked non-secret metadata for `secret_id` (safe for UI/API display)."""
        cleaned_id = _validate_secret_id(secret_id)
        with self._file_lock():
            loaded = self._load_envelope_and_entries_unlocked()
            if loaded is None:
                return SecretEntryMeta(secret_id=cleaned_id, configured=False)
            _env, _key, entries = loaded
            item = entries.get(cleaned_id)
            if item is None:
                return SecretEntryMeta(secret_id=cleaned_id, configured=False)
            return SecretEntryMeta(
                secret_id=cleaned_id,
                configured=True,
                masked_hint=mask_secret_hint(item["value"]),
                updated_at=item.get("updated_at", ""),
            )

    def list_secret_metadata(self) -> list[SecretEntryMeta]:
        """Return sorted non-secret metadata for every secret stored in `vault.enc`."""
        with self._file_lock():
            loaded = self._load_envelope_and_entries_unlocked()
            if loaded is None:
                return []
            _env, _key, entries = loaded
            return [
                SecretEntryMeta(
                    secret_id=sid,
                    configured=True,
                    masked_hint=mask_secret_hint(item["value"]),
                    updated_at=item.get("updated_at", ""),
                )
                for sid, item in sorted(entries.items())
            ]

    def rotate_master_key(self) -> str:
        """Crash-safe master key rotation: store new key -> atomically rewrite `vault.enc` -> delete old key."""
        with self._file_lock():
            loaded = self._load_envelope_and_entries_unlocked()
            old_vault_id: str | None
            if loaded is None:
                old_vault_id = None
                entries: dict[str, dict[str, str]] = {}
            else:
                old_env, _old_key, entries = loaded
                old_vault_id = old_env.vault_id

            new_vault_id = uuid.uuid4().hex
            new_key = os.urandom(VAULT_MASTER_KEY_BYTES)
            assert len(new_key) == VAULT_MASTER_KEY_BYTES
            self._key_provider.store_key(channel=self._channel, vault_id=new_vault_id, key=new_key)
            self._write_entries_unlocked(vault_id=new_vault_id, master_key=new_key, entries=entries)
            if old_vault_id is not None and old_vault_id != new_vault_id:
                with contextlib.suppress(VaultUnavailableError, OSError):
                    self._key_provider.delete_key(channel=self._channel, vault_id=old_vault_id)
            return new_vault_id

    def backup_and_reset_vault(self) -> Path | None:
        """Explicit user-confirmed recovery: back up broken `vault.enc` to `vault.enc.corrupt.<utc>.bak` and clear."""
        with self._file_lock():
            if not self.vault_path.is_file():
                return None
            stamp = _utc_backup_stamp()
            candidate = self.vault_path.with_name(f"{VAULT_FILENAME}.corrupt.{stamp}.bak")
            counter = 1
            while candidate.exists():
                candidate = self.vault_path.with_name(f"{VAULT_FILENAME}.corrupt.{stamp}.{counter}.bak")
                counter += 1
            raw_bytes = self.vault_path.read_bytes()
            _atomic_write_private_bytes(candidate, raw_bytes)
            self.vault_path.unlink(missing_ok=True)
            return candidate

    def health_check(self) -> tuple[bool, str]:
        """Validate `vault.enc` readability & decryption without modifying any file on disk."""
        with self._file_lock():
            try:
                self._load_envelope_and_entries_unlocked()
            except Exception as exc:
                return False, str(exc)
            return True, ""


def select_default_key_provider(paths: WieldPaths) -> MasterKeyProvider:
    """Choose the policy-compliant `MasterKeyProvider` for `paths` (never touches OS keyring in quiet/test mode)."""
    if paths.channel == "wield-dev-test" or _is_quiet_or_offscreen_env():
        return LocalFileMasterKeyProvider(paths.secrets)
    if paths.mode == "portable":
        if sys.platform == "win32":
            return DpapiFileMasterKeyProvider(paths.secrets)
        return LocalFileMasterKeyProvider(paths.secrets)
    if sys.platform != "win32" and not KeyringMasterKeyProvider.is_os_keyring_available(channel=paths.channel):
        return LocalFileMasterKeyProvider(paths.secrets)
    return KeyringMasterKeyProvider()


def create_default_vault(
    paths: WieldPaths,
    *,
    key_provider: MasterKeyProvider | None = None,
) -> SecretVault:
    """Create a `SecretVault` bound to `paths.secrets` and `paths.channel`."""
    provider = key_provider if key_provider is not None else select_default_key_provider(paths)
    return SecretVault(
        paths.secrets,
        channel=paths.channel,
        key_provider=provider,
    )


__all__ = [
    "DpapiFileMasterKeyProvider",
    "InMemoryMasterKeyProvider",
    "KeyringMasterKeyProvider",
    "LocalFileMasterKeyProvider",
    "MasterKeyProvider",
    "SecretVault",
    "create_default_vault",
    "select_default_key_provider",
]
