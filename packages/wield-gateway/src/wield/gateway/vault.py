"""Thin read-only AES-256-GCM envelope vault reader for the headless L1 gateway.

Preserves single-writer discipline on `<paths.secrets>/vault.enc` (L0 `wield.core.vault` is the
sole writer; L1 strictly reads). Uses stat-based cache invalidation (`mtime_ns`, `size`, `ino`)
for instant hot-reload whenever the user saves or rotates a key in Settings Center, with strictly
zero GUI, CUDA, or `wield.core` imports.
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Callable, Iterator
import contextlib
import ctypes
import errno
import json
import os
from pathlib import Path
import sys
import threading

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from filelock import FileLock, Timeout

from wield.sdk.vault_types import (
    VAULT_ALG,
    VAULT_DPAPI_KEY_FILENAME,
    VAULT_FILENAME,
    VAULT_LOCAL_KEY_FILENAME,
    VAULT_LOCK_FILENAME,
    VAULT_MASTER_KEY_BYTES,
    VAULT_SCHEMA_VERSION,
    KeyProviderKind,
    VaultCorruptedError,
    VaultEnvelope,
    VaultKeyMissingError,
    VaultUnavailableError,
    build_vault_aad,
    vault_keyring_account,
    vault_keyring_service,
)

MasterKeyResolver = Callable[[str, str, KeyProviderKind], bytes | None]

_CRYPTPROTECT_UI_FORBIDDEN = 0x01
_LOCAL_KEY_FORMAT = "wield-local-key"
_DPAPI_KEY_FORMAT = "wield-dpapi-key"
_KEY_STORE_VERSION = 1


def _is_quiet_or_offscreen_env() -> bool:
    if os.environ.get("WIELD_QUIET", "").strip() == "1":
        return True
    return os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen"


def _validate_master_key(key: bytes, *, source: str) -> bytes:
    if not isinstance(key, bytes) or len(key) != VAULT_MASTER_KEY_BYTES:
        raise VaultCorruptedError(f"Master key from {source} must be exactly {VAULT_MASTER_KEY_BYTES} bytes")
    return key


def _decode_master_key_b64(raw: str, *, source: str) -> bytes:
    cleaned = raw.strip()
    if not cleaned:
        raise VaultCorruptedError(f"Master key from {source} is empty")
    try:
        decoded = base64.b64decode(cleaned.encode("ascii"), validate=True)
    except (UnicodeEncodeError, binascii.Error, ValueError) as exc:
        raise VaultCorruptedError(f"Master key from {source} is not valid ASCII base64") from exc
    return _validate_master_key(decoded, source=source)


class _WinDataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.c_uint32),
        ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
    ]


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


def _is_rejected_keyring_backend(backend: object) -> bool:
    cls = type(backend)
    mod_name = getattr(cls, "__module__", "").lower()
    cls_name = getattr(cls, "__name__", "").lower()
    return "fail" in mod_name or "null" in mod_name or "fail" in cls_name or "null" in cls_name


class VaultSecretReader:
    """Stat-cached read-only credential reader for `<paths.secrets>/vault.enc` inside L1 Gateway."""

    def __init__(
        self,
        secrets_dir: Path,
        *,
        channel: str,
        key_resolver: MasterKeyResolver | None = None,
    ) -> None:
        self._secrets_dir = Path(secrets_dir).expanduser().resolve()
        self._channel = channel.strip()
        if not self._channel:
            raise ValueError("VaultSecretReader requires a non-empty channel name")
        self._key_resolver = key_resolver
        self._lock = threading.RLock()
        self._cached_sig: tuple[int, int, int] | None = None
        self._cached_entries: dict[str, str] = {}

    @property
    def secrets_dir(self) -> Path:
        return self._secrets_dir

    @property
    def vault_path(self) -> Path:
        return self._secrets_dir / VAULT_FILENAME

    @property
    def channel(self) -> str:
        return self._channel

    def invalidate_cache(self) -> None:
        with self._lock:
            self._cached_sig = None
            self._cached_entries = {}

    def _resolve_master_key(self, envelope: VaultEnvelope) -> bytes:
        if self._key_resolver is not None:
            resolved = self._key_resolver(self._channel, envelope.vault_id, envelope.key_provider)
            if resolved is None:
                raise VaultKeyMissingError(
                    f"Master key for vault {envelope.vault_id} (channel={self._channel!r}) is missing"
                )
            return _validate_master_key(resolved, source=envelope.key_provider)

        provider = envelope.key_provider
        if provider == "keyring":
            if self._channel == "wield-dev-test" or _is_quiet_or_offscreen_env():
                raise VaultUnavailableError(
                    "OS keyring backend is forbidden in quiet/offscreen/rehearsal-test environment"
                )
            import keyring

            backend = keyring.get_keyring()
            if backend is None or _is_rejected_keyring_backend(backend):
                raise VaultUnavailableError(f"OS keyring backend is unavailable ({type(backend).__name__})")
            service = vault_keyring_service(self._channel)
            account = vault_keyring_account(envelope.vault_id)
            try:
                raw_b64 = backend.get_password(service, account)
            except Exception as exc:
                raise VaultUnavailableError(f"Failed to read master key from OS keyring: {exc}") from exc
            if raw_b64 is None:
                raise VaultKeyMissingError(f"Master key for vault {envelope.vault_id} not found in OS keyring")
            if not isinstance(raw_b64, str):
                raise VaultCorruptedError("OS keyring returned non-string master key payload")
            return _decode_master_key_b64(raw_b64, source="keyring")

        if provider == "local_file":
            key_file = self._secrets_dir / VAULT_LOCAL_KEY_FILENAME
            if not key_file.is_file():
                raise VaultKeyMissingError(f"Local master key file {key_file.name} is missing")
            try:
                raw = json.loads(key_file.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError) as exc:
                raise VaultCorruptedError(f"Failed to parse {key_file.name}: {exc}") from exc
            if (
                not isinstance(raw, dict)
                or raw.get("format") != _LOCAL_KEY_FORMAT
                or raw.get("version") != _KEY_STORE_VERSION
                or raw.get("channel") != self._channel
                or not isinstance(raw.get("keys"), dict)
            ):
                raise VaultCorruptedError("Local master key store header or channel mismatch")
            raw_b64 = raw["keys"].get(envelope.vault_id)
            if not isinstance(raw_b64, str):
                raise VaultKeyMissingError(f"Master key for vault {envelope.vault_id} missing from {key_file.name}")
            return _decode_master_key_b64(raw_b64, source="local_file")

        if provider == "dpapi_file":
            key_file = self._secrets_dir / VAULT_DPAPI_KEY_FILENAME
            if not key_file.is_file():
                raise VaultKeyMissingError(f"DPAPI master key file {key_file.name} is missing")
            try:
                raw = json.loads(key_file.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError) as exc:
                raise VaultCorruptedError(f"Failed to parse {key_file.name}: {exc}") from exc
            if (
                not isinstance(raw, dict)
                or raw.get("format") != _DPAPI_KEY_FORMAT
                or raw.get("version") != _KEY_STORE_VERSION
                or raw.get("channel") != self._channel
                or not isinstance(raw.get("keys"), dict)
            ):
                raise VaultCorruptedError("DPAPI master key store header or channel mismatch")
            raw_b64 = raw["keys"].get(envelope.vault_id)
            if not isinstance(raw_b64, str):
                raise VaultKeyMissingError(f"Master key for vault {envelope.vault_id} missing from {key_file.name}")
            try:
                protected = base64.b64decode(raw_b64.encode("ascii"), validate=True)
            except (UnicodeEncodeError, binascii.Error, ValueError) as exc:
                raise VaultCorruptedError("DPAPI master key entry is not valid base64") from exc
            entropy = f"wield-dpapi-v1:{self._channel}:{envelope.vault_id}".encode()
            unwrapped = _dpapi_unprotect_bytes(protected, entropy=entropy)
            return _validate_master_key(unwrapped, source="dpapi_file")

        raise VaultUnavailableError(f"Unsupported vault key_provider {provider!r} without injected key_resolver")

    @contextlib.contextmanager
    def _acquire_read_lock(self) -> Iterator[None]:
        """Coordinate reads with L0 `SecretVault` writers via `.vault.lock` (graceful on read-only dirs)."""
        lock_path = self._secrets_dir / VAULT_LOCK_FILENAME
        lock = FileLock(str(lock_path), timeout=5.0)
        acquired = False
        try:
            lock.acquire()
            acquired = True
        except Timeout as exc:
            raise VaultUnavailableError(f"Timed out waiting for credential vault lock ({lock_path.name})") from exc
        except OSError as exc:
            # Allow unlocked read fallback only when lock creation fails on a read-only filesystem/directory.
            if exc.errno not in {errno.EROFS, errno.EACCES, errno.EPERM}:
                raise VaultUnavailableError(f"Unable to lock credential vault directory: {exc}") from exc
        try:
            yield
        finally:
            if acquired:
                with contextlib.suppress(OSError):
                    lock.release()

    def _decrypt_file(self) -> dict[str, str]:
        with self._acquire_read_lock():
            return self._decrypt_file_unlocked()

    def _decrypt_file_unlocked(self) -> dict[str, str]:
        try:
            raw_obj = json.loads(self.vault_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise VaultCorruptedError(f"Vault file {self.vault_path.name} is unreadable or invalid JSON") from exc
        if not isinstance(raw_obj, dict):
            raise VaultCorruptedError("Vault file root must be a JSON object")

        envelope = VaultEnvelope.from_dict(raw_obj)
        if envelope.channel != self._channel:
            raise VaultCorruptedError(
                f"Vault channel mismatch (envelope={envelope.channel!r}, gateway={self._channel!r})"
            )

        master_key = self._resolve_master_key(envelope)
        aad = build_vault_aad(
            version=VAULT_SCHEMA_VERSION,
            channel=self._channel,
            vault_id=envelope.vault_id,
            key_provider=envelope.key_provider,
            alg=VAULT_ALG,
        )
        try:
            plaintext = AESGCM(master_key).decrypt(envelope.decode_nonce(), envelope.decode_ciphertext(), aad)
        except InvalidTag as exc:
            raise VaultCorruptedError("Vault AES-256-GCM authentication failed") from exc

        try:
            inner = json.loads(plaintext.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise VaultCorruptedError("Decrypted vault payload is not valid UTF-8 JSON") from exc
        if not isinstance(inner, dict) or not isinstance(inner.get("secrets"), dict):
            raise VaultCorruptedError("Decrypted vault payload missing 'secrets' mapping")

        result: dict[str, str] = {}
        for k, v in inner["secrets"].items():
            if not isinstance(k, str):
                raise VaultCorruptedError("Decrypted vault secret key must be a string")
            if isinstance(v, dict) and isinstance(v.get("value"), str):
                result[k] = v["value"]
            elif isinstance(v, str):
                result[k] = v
            else:
                raise VaultCorruptedError(f"Decrypted vault entry for {k!r} has invalid shape")
        return result

    def _load_cached(self, *, force_reload: bool = False) -> dict[str, str]:
        with self._lock:
            if not self.vault_path.is_file():
                self._cached_sig = None
                self._cached_entries = {}
                return {}
            try:
                st = self.vault_path.stat()
            except OSError:
                self._cached_sig = None
                self._cached_entries = {}
                return {}
            sig = (int(st.st_mtime_ns), int(st.st_size), int(st.st_ino))
            if not force_reload and self._cached_sig == sig:
                return dict(self._cached_entries)
            with self._acquire_read_lock():
                if not self.vault_path.is_file():
                    self._cached_sig = None
                    self._cached_entries = {}
                    return {}
                try:
                    locked_st = self.vault_path.stat()
                except OSError:
                    self._cached_sig = None
                    self._cached_entries = {}
                    return {}
                locked_sig = (int(locked_st.st_mtime_ns), int(locked_st.st_size), int(locked_st.st_ino))
                entries = self._decrypt_file_unlocked()
                self._cached_sig = locked_sig
                self._cached_entries = entries
                return dict(entries)

    def get_secret(self, secret_id: str) -> str | None:
        """Read and return the decrypted plaintext secret for `secret_id`, hot-reloading on disk updates."""
        cleaned = secret_id.strip()
        if not cleaned:
            return None
        entries = self._load_cached(force_reload=False)
        if cleaned in entries:
            return entries[cleaned]
        # Re-read once on miss in case an atomic replacement occurred within the same filesystem clock tick.
        refreshed = self._load_cached(force_reload=True)
        return refreshed.get(cleaned)


__all__ = [
    "MasterKeyResolver",
    "VaultSecretReader",
]
