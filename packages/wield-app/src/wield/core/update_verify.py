"""Zero-dependency RFC 8032 Ed25519 signed update manifest verification closure for Wield.

Implements:
- Pure Python 3.12 stdlib Ed25519 verification & deterministic signing (RFC 8032 §5.1)
  with strict canonical point decoding (`y < p`), canonical scalar range (`0 <= S < L`),
  and small-order torsion public-key rejection.
- Domain-separated update attestation binding `channel`, `version`, `artifact_name`,
  `artifact_sha256`, `artifact_size`, `key_id`, and `published_at_utc`.
- Strict cross-channel rejection (`wield` vs `wield-sandbox` vs `wield-test`),
  version downgrade rejection, and installer payload SHA-256 verification.
- Compiled-in public key constants verified byte-for-byte against
  `packaging/release-keys/release-signing-key.json`.
"""

from __future__ import annotations

import base64
from collections.abc import Mapping
from dataclasses import dataclass, replace
import hashlib
import json
from pathlib import Path
import re
from types import MappingProxyType
from typing import Any

# ---------------------------------------------------------------------------
# RFC 8032 Ed25519 parameters & extended twisted Edwards coordinates (X, Y, Z, T)
# ---------------------------------------------------------------------------

_P = (1 << 255) - 19
_L = (1 << 252) + 27742317777372353535851937790883648493
_D = (-121665 * pow(121666, -1, _P)) % _P
_SQRT_M1 = pow(2, (_P - 1) // 4, _P)

_Point = tuple[int, int, int, int]
_IDENTITY: _Point = (0, 1, 1, 0)


def _recover_x(y: int, sign: int) -> int | None:
    if y >= _P:
        return None
    y2 = (y * y) % _P
    u = (y2 - 1) % _P
    v = (_D * y2 + 1) % _P
    x2 = (u * pow(v, -1, _P)) % _P
    if x2 == 0:
        if sign == 1:
            return None
        return 0
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P != 0:
        x = (x * _SQRT_M1) % _P
    if (x * x - x2) % _P != 0:
        return None
    if (x & 1) != sign:
        x = _P - x
    return x


def _make_base_point() -> _Point:
    by = (4 * pow(5, -1, _P)) % _P
    bx = _recover_x(by, 0)
    assert bx is not None
    return (bx, by, 1, (bx * by) % _P)


_BASE_POINT: _Point = _make_base_point()


def _point_add(p1: _Point, p2: _Point) -> _Point:
    x1, y1, z1, t1 = p1
    x2, y2, z2, t2 = p2
    a = ((y1 - x1) * (y2 - x2)) % _P
    b = ((y1 + x1) * (y2 + x2)) % _P
    c = (2 * t1 * t2 * _D) % _P
    d = (2 * z1 * z2) % _P
    e = (b - a) % _P
    f = (d - c) % _P
    g = (d + c) % _P
    h = (b + a) % _P
    return ((e * f) % _P, (g * h) % _P, (f * g) % _P, (e * h) % _P)


def _point_mul(scalar: int, point: _Point) -> _Point:
    result = _IDENTITY
    addend = point
    k = scalar
    while k > 0:
        if k & 1:
            result = _point_add(result, addend)
        addend = _point_add(addend, addend)
        k >>= 1
    return result


def _point_equal(p1: _Point, p2: _Point) -> bool:
    x1, y1, z1, _ = p1
    x2, y2, z2, _ = p2
    return (x1 * z2 - x2 * z1) % _P == 0 and (y1 * z2 - y2 * z1) % _P == 0


def _point_compress(point: _Point) -> bytes:
    x, y, z, _ = point
    zinv = pow(z, -1, _P)
    ax = (x * zinv) % _P
    ay = (y * zinv) % _P
    return (ay | ((ax & 1) << 255)).to_bytes(32, "little")


def _point_decompress(encoded: bytes) -> _Point | None:
    if len(encoded) != 32:
        return None
    raw = int.from_bytes(encoded, "little")
    sign = raw >> 255
    y = raw & ((1 << 255) - 1)
    x = _recover_x(y, sign)
    if x is None:
        return None
    return (x, y, 1, (x * y) % _P)


def _clamp_scalar(digest_prefix: bytes) -> int:
    scalar = int.from_bytes(digest_prefix, "little")
    scalar &= (1 << 254) - 8
    scalar |= 1 << 254
    return scalar


def is_valid_ed25519_public_key(public_key: bytes) -> bool:
    """Return True iff `public_key` is a canonical 32-byte non-small-order Ed25519 point."""
    point = _point_decompress(public_key)
    if point is None:
        return False
    return not _point_equal(_point_mul(8, point), _IDENTITY)


def ed25519_public_key_from_seed(seed: bytes) -> bytes:
    """Derive the 32-byte RFC 8032 Ed25519 public key from a 32-byte seed."""
    if len(seed) != 32:
        raise ValueError("Ed25519 seed must be exactly 32 bytes")
    digest = hashlib.sha512(seed).digest()
    scalar = _clamp_scalar(digest[:32])
    return _point_compress(_point_mul(scalar, _BASE_POINT))


def ed25519_sign(seed: bytes, message: bytes) -> bytes:
    """Compute a deterministic 64-byte RFC 8032 Ed25519 signature over `message`."""
    if len(seed) != 32:
        raise ValueError("Ed25519 seed must be exactly 32 bytes")
    digest = hashlib.sha512(seed).digest()
    scalar = _clamp_scalar(digest[:32])
    prefix = digest[32:]
    public_key = _point_compress(_point_mul(scalar, _BASE_POINT))

    r = int.from_bytes(hashlib.sha512(prefix + message).digest(), "little") % _L
    r_bytes = _point_compress(_point_mul(r, _BASE_POINT))
    k = int.from_bytes(hashlib.sha512(r_bytes + public_key + message).digest(), "little") % _L
    s = (r + k * scalar) % _L
    return r_bytes + s.to_bytes(32, "little")


def ed25519_verify(public_key: bytes, message: bytes, signature: bytes) -> bool:
    """Strictly verify a 64-byte RFC 8032 Ed25519 signature over `message`."""
    if len(public_key) != 32 or len(signature) != 64:
        return False
    r_bytes = signature[:32]
    s = int.from_bytes(signature[32:], "little")
    if s >= _L:
        return False

    point_a = _point_decompress(public_key)
    if point_a is None or _point_equal(_point_mul(8, point_a), _IDENTITY):
        return False
    point_r = _point_decompress(r_bytes)
    if point_r is None:
        return False

    k = int.from_bytes(hashlib.sha512(r_bytes + public_key + message).digest(), "little") % _L
    lhs = _point_mul(s, _BASE_POINT)
    rhs = _point_add(point_r, _point_mul(k, point_a))
    return _point_equal(lhs, rhs)


# ---------------------------------------------------------------------------
# Compiled-in release public key pins & UpdateManifest verification closure
# ---------------------------------------------------------------------------

RELEASE_KEY_SCHEMA = "wield.release-signing-key.v1"
UPDATE_MANIFEST_SCHEMA = "wield.update.manifest.v1"
UPDATE_ATTESTATION_DOMAIN = "wield.update.attestation.v1"
DEFAULT_RELEASE_KEY_ID = "wield-release-2026-v1"
VALID_UPDATE_CHANNELS: frozenset[str] = frozenset({"wield", "wield-sandbox", "wield-test"})

# Compiled-in Ed25519 public key bytes; byte-parity with
# `packaging/release-keys/release-signing-key.json` is enforced mechanically by unit tests.
EMBEDDED_RELEASE_PUBLIC_KEYS: Mapping[str, bytes] = MappingProxyType(
    {
        DEFAULT_RELEASE_KEY_ID: bytes.fromhex("98d881ce7c19fb7a73f454feca60e2cb8c0f80f29db3fdc7b1ed289a5856eb62"),
    }
)

_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")
_VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:-dev\.(\d{12}))?$")


class UpdateVerificationError(ValueError):
    """Raised when an update manifest, signature, channel, version, or payload fails verification."""


@dataclass(frozen=True, slots=True)
class UpdateManifest:
    """Signed Wield update manifest bound to a single lowercase channel and artifact digest."""

    channel: str
    version: str
    artifact_name: str
    artifact_sha256: str
    artifact_size: int
    key_id: str = DEFAULT_RELEASE_KEY_ID
    published_at_utc: str = ""
    signature_hex: str = ""
    schema: str = UPDATE_MANIFEST_SCHEMA

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "channel": self.channel,
            "version": self.version,
            "artifact_name": self.artifact_name,
            "artifact_sha256": self.artifact_sha256,
            "artifact_size": self.artifact_size,
            "key_id": self.key_id,
            "published_at_utc": self.published_at_utc,
            "signature_hex": self.signature_hex,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> UpdateManifest:
        raw_size = payload.get("artifact_size")
        if isinstance(raw_size, bool) or not isinstance(raw_size, int) or raw_size < 0:
            raise UpdateVerificationError("manifest artifact_size must be a non-negative integer")
        return cls(
            schema=str(payload.get("schema", "")).strip(),
            channel=str(payload.get("channel", "")).strip(),
            version=str(payload.get("version", "")).strip(),
            artifact_name=str(payload.get("artifact_name", "")).strip(),
            artifact_sha256=str(payload.get("artifact_sha256", "")).strip().lower(),
            artifact_size=raw_size,
            key_id=str(payload.get("key_id", "")).strip(),
            published_at_utc=str(payload.get("published_at_utc", "")).strip(),
            signature_hex=str(payload.get("signature_hex", "")).strip().lower(),
        )


@dataclass(frozen=True, slots=True)
class UpdateVerificationResult:
    """Verified update metadata returned only after signature, channel, version, and digest pass."""

    channel: str
    version: str
    key_id: str
    artifact_name: str
    artifact_sha256: str
    artifact_size: int
    payload_verified: bool


def parse_comparable_version(version: str) -> tuple[int, int, int, int, int]:
    """Parse a Wield release or dev version into a strictly comparable tuple."""
    match = _VERSION_RE.match(version.strip())
    if not match:
        raise UpdateVerificationError(f"unsupported update version format: {version!r}")
    major, minor, patch = int(match.group(1)), int(match.group(2)), int(match.group(3))
    dev_stamp = match.group(4)
    if dev_stamp is not None:
        return (major, minor, patch, 0, int(dev_stamp))
    return (major, minor, patch, 1, 0)


def build_attestation_message(manifest: UpdateManifest) -> bytes:
    """Build the canonical domain-separated UTF-8 attestation bytes signed by Ed25519."""
    body = {
        "domain": UPDATE_ATTESTATION_DOMAIN,
        "schema": manifest.schema,
        "channel": manifest.channel,
        "version": manifest.version,
        "artifact_name": manifest.artifact_name,
        "artifact_sha256": manifest.artifact_sha256.lower(),
        "artifact_size": manifest.artifact_size,
        "key_id": manifest.key_id,
        "published_at_utc": manifest.published_at_utc,
    }
    return json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def sign_update_manifest(manifest: UpdateManifest, *, seed: bytes) -> UpdateManifest:
    """Return a copy of `manifest` carrying an RFC 8032 Ed25519 signature over its attestation."""
    sig = ed25519_sign(seed, build_attestation_message(manifest))
    return replace(manifest, signature_hex=sig.hex())


def _sha256_path(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
            total += len(chunk)
    return digest.hexdigest().lower(), total


def verify_update_manifest(
    manifest: UpdateManifest,
    *,
    expected_channel: str,
    current_version: str | None = None,
    allow_downgrade: bool = False,
    artifact_bytes: bytes | None = None,
    artifact_path: Path | None = None,
    trusted_keys: Mapping[str, bytes] = EMBEDDED_RELEASE_PUBLIC_KEYS,
) -> UpdateVerificationResult:
    """Verify update manifest schema, channel isolation, version monotonicity, Ed25519 sig, and digest."""
    if manifest.schema != UPDATE_MANIFEST_SCHEMA:
        raise UpdateVerificationError(f"unsupported manifest schema: {manifest.schema!r}")
    if expected_channel not in VALID_UPDATE_CHANNELS:
        raise UpdateVerificationError(f"unknown expected channel: {expected_channel!r}")
    if manifest.channel != expected_channel:
        raise UpdateVerificationError(
            f"cross-channel update rejected: manifest channel {manifest.channel!r} != {expected_channel!r}"
        )
    if not manifest.artifact_name or "/" in manifest.artifact_name or "\\" in manifest.artifact_name:
        raise UpdateVerificationError(f"invalid artifact_name: {manifest.artifact_name!r}")
    if not _SHA256_HEX_RE.match(manifest.artifact_sha256):
        raise UpdateVerificationError("manifest artifact_sha256 must be 64 lowercase hex characters")
    if manifest.artifact_size <= 0:
        raise UpdateVerificationError("manifest artifact_size must be positive")

    target_ver = parse_comparable_version(manifest.version)
    if current_version is not None and not allow_downgrade:
        cur_ver = parse_comparable_version(current_version)
        if target_ver <= cur_ver:
            raise UpdateVerificationError(
                f"update downgrade or replay rejected: {manifest.version!r} <= {current_version!r}"
            )

    public_key = trusted_keys.get(manifest.key_id)
    if public_key is None:
        raise UpdateVerificationError(f"untrusted signing key_id: {manifest.key_id!r}")

    try:
        signature = bytes.fromhex(manifest.signature_hex)
    except ValueError as exc:
        raise UpdateVerificationError("manifest signature_hex is not valid hex") from exc
    if len(signature) != 64:
        raise UpdateVerificationError("manifest Ed25519 signature must be exactly 64 bytes")

    attestation = build_attestation_message(manifest)
    if not ed25519_verify(public_key, attestation, signature):
        raise UpdateVerificationError("Ed25519 update manifest signature verification failed")

    payload_verified = False
    if artifact_bytes is not None:
        actual_size = len(artifact_bytes)
        actual_sha = hashlib.sha256(artifact_bytes).hexdigest().lower()
        if actual_size != manifest.artifact_size or actual_sha != manifest.artifact_sha256:
            raise UpdateVerificationError("update artifact bytes do not match signed SHA-256/size")
        payload_verified = True
    elif artifact_path is not None:
        if not artifact_path.is_file():
            raise UpdateVerificationError(f"update artifact file not found: {artifact_path.name}")
        actual_sha, actual_size = _sha256_path(artifact_path)
        if actual_size != manifest.artifact_size or actual_sha != manifest.artifact_sha256:
            raise UpdateVerificationError("update artifact file does not match signed SHA-256/size")
        payload_verified = True

    return UpdateVerificationResult(
        channel=manifest.channel,
        version=manifest.version,
        key_id=manifest.key_id,
        artifact_name=manifest.artifact_name,
        artifact_sha256=manifest.artifact_sha256,
        artifact_size=manifest.artifact_size,
        payload_verified=payload_verified,
    )


def load_repo_release_public_key(key_file: Path) -> tuple[str, bytes]:
    """Load and validate the Ed25519 release public key file from `packaging/release-keys/`."""
    data = json.loads(key_file.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise UpdateVerificationError("release public key JSON must be an object")
    if data.get("schema") != RELEASE_KEY_SCHEMA:
        raise UpdateVerificationError(f"unexpected release key schema: {data.get('schema')!r}")
    if data.get("algorithm") != "Ed25519":
        raise UpdateVerificationError(f"unexpected release key algorithm: {data.get('algorithm')!r}")

    key_id = str(data.get("key_id", "")).strip()
    if not key_id:
        raise UpdateVerificationError("release public key JSON missing key_id")

    hex_raw = str(data.get("public_key_hex", "")).strip().lower()
    b64_raw = str(data.get("public_key_base64", "")).strip()
    try:
        from_hex = bytes.fromhex(hex_raw)
        from_b64 = base64.b64decode(b64_raw, validate=True)
    except (ValueError, TypeError) as exc:
        raise UpdateVerificationError(f"invalid release public key encoding: {exc}") from exc

    if len(from_hex) != 32 or from_hex != from_b64:
        raise UpdateVerificationError("release public_key_hex and public_key_base64 mismatch or wrong length")
    if not is_valid_ed25519_public_key(from_hex):
        raise UpdateVerificationError("release public key is not a valid canonical non-small-order Ed25519 point")
    return key_id, from_hex


def verify_embedded_public_key_parity(
    key_file: Path,
    *,
    embedded_keys: Mapping[str, bytes] = EMBEDDED_RELEASE_PUBLIC_KEYS,
) -> tuple[bool, list[str]]:
    """Verify byte-for-byte parity between the repo public key file and compiled-in constants."""
    errors: list[str] = []
    if not key_file.is_file():
        return False, [f"missing repository public key file: {key_file.name}"]
    try:
        key_id, repo_bytes = load_repo_release_public_key(key_file)
    except (OSError, json.JSONDecodeError, UpdateVerificationError) as exc:
        return False, [str(exc)]

    embedded_bytes = embedded_keys.get(key_id)
    if embedded_bytes is None:
        errors.append(f"compiled-in EMBEDDED_RELEASE_PUBLIC_KEYS missing key_id {key_id!r}")
    elif embedded_bytes != repo_bytes:
        errors.append(f"public key byte mismatch for {key_id!r}: embedded != {key_file.name}")
    elif not is_valid_ed25519_public_key(embedded_bytes):
        errors.append(f"compiled-in public key for {key_id!r} failed Ed25519 point validation")

    return (len(errors) == 0), errors
