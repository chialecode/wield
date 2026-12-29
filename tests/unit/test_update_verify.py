"""Unit tests for pure-Python RFC 8032 Ed25519 update verification & public-key byte parity."""

from __future__ import annotations

import base64
from dataclasses import replace
import hashlib
import json
from pathlib import Path

import pytest

from wield.core.update_verify import (
    EMBEDDED_RELEASE_PUBLIC_KEYS,
    UpdateManifest,
    UpdateVerificationError,
    ed25519_public_key_from_seed,
    ed25519_sign,
    ed25519_verify,
    is_valid_ed25519_public_key,
    sign_update_manifest,
    verify_embedded_public_key_parity,
    verify_update_manifest,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
REPO_PUBLIC_KEY_FILE = REPO_ROOT / "packaging" / "release-keys" / "release-signing-key.json"


# Official RFC 8032 Section 7.1 Ed25519 test vectors (Test 1, Test 2, Test 3).
RFC8032_VECTORS: tuple[tuple[str, str, str, str], ...] = (
    (
        "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60",
        "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a",
        "",
        "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
        "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b",
    ),
    (
        "4ccd089b28ff96da9db6c346ec114e0f5b8a319f35aba624da8cf6ed4fb8a6fb",
        "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c",
        "72",
        "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da"
        "085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00",
    ),
    (
        "c5aa8df43f9f837bedb7442f31dcb7b166d38535076f094b85ce3a2e0b4458f7",
        "fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025",
        "af82",
        "6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac"
        "18ff9b538d16f290ae67f760984dc6594a7c15e9716ed28dc027beceea1ec40a",
    ),
)


@pytest.mark.parametrize(("seed_hex", "expected_pub_hex", "msg_hex", "expected_sig_hex"), RFC8032_VECTORS)
def test_ed25519_matches_rfc8032_section_7_1_vectors(
    seed_hex: str,
    expected_pub_hex: str,
    msg_hex: str,
    expected_sig_hex: str,
) -> None:
    seed_bytes = bytes.fromhex(seed_hex)
    pub_bytes = bytes.fromhex(expected_pub_hex)
    msg_bytes = bytes.fromhex(msg_hex)
    sig_bytes = bytes.fromhex(expected_sig_hex)

    assert ed25519_public_key_from_seed(seed_bytes) == pub_bytes
    assert is_valid_ed25519_public_key(pub_bytes) is True
    assert ed25519_sign(seed_bytes, msg_bytes) == sig_bytes
    assert ed25519_verify(pub_bytes, msg_bytes, sig_bytes) is True

    # Flipping 1 bit in signature or message must fail verification
    flipped_sig = bytearray(sig_bytes)
    flipped_sig[0] ^= 0x01
    assert ed25519_verify(pub_bytes, msg_bytes, bytes(flipped_sig)) is False
    assert ed25519_verify(pub_bytes, msg_bytes + b"\x00", sig_bytes) is False

    # Reject non-canonical S >= L malleability
    l_order = (1 << 252) + 27742317777372353535851937790883648493
    s_val = int.from_bytes(sig_bytes[32:], "little")
    malleated_sig = sig_bytes[:32] + (s_val + l_order).to_bytes(32, "little")
    assert ed25519_verify(pub_bytes, msg_bytes, malleated_sig) is False


def test_ed25519_rejects_low_order_public_key() -> None:
    # Identity point encoding (y = 1, x = 0) is order-1 small-order point and must be rejected.
    identity_encoded = (1).to_bytes(32, "little")
    assert is_valid_ed25519_public_key(identity_encoded) is False
    assert ed25519_verify(identity_encoded, b"msg", b"\x00" * 64) is False


def test_update_manifest_verification_rejects_tamper_cross_channel_and_downgrade(tmp_path: Path) -> None:
    test_seed = hashlib.sha256(b"wield-unit-test-ed25519-fixture-seed").digest()
    test_pub = ed25519_public_key_from_seed(test_seed)
    trusted = {"test-key-v1": test_pub}

    payload_bytes = b"MZ-SYNTHETIC-WIELD-INSTALLER-PAYLOAD-V1"
    artifact_file = tmp_path / "wield-0.1.2-x64-setup.exe"
    artifact_file.write_bytes(payload_bytes)

    unsigned = UpdateManifest(
        channel="wield",
        version="0.1.2",
        artifact_name=artifact_file.name,
        artifact_sha256=hashlib.sha256(payload_bytes).hexdigest(),
        artifact_size=len(payload_bytes),
        key_id="test-key-v1",
        published_at_utc="2026-12-13T08:00:00Z",
    )
    signed = sign_update_manifest(unsigned, seed=test_seed)

    # Round-trip JSON serialization + valid verification passes
    restored = UpdateManifest.from_dict(json.loads(json.dumps(signed.to_dict())))
    res = verify_update_manifest(
        restored,
        expected_channel="wield",
        current_version="0.1.1",
        artifact_path=artifact_file,
        trusted_keys=trusted,
    )
    assert res.payload_verified is True
    assert res.version == "0.1.2"
    assert res.channel == "wield"

    # 1. Cross-channel installation rejected (wield manifest cannot install into wield-sandbox)
    with pytest.raises(UpdateVerificationError, match="cross-channel"):
        verify_update_manifest(restored, expected_channel="wield-sandbox", trusted_keys=trusted)

    # 2. Downgrade or replay rejected
    with pytest.raises(UpdateVerificationError, match="downgrade or replay"):
        verify_update_manifest(restored, expected_channel="wield", current_version="0.1.2", trusted_keys=trusted)
    with pytest.raises(UpdateVerificationError, match="downgrade or replay"):
        verify_update_manifest(restored, expected_channel="wield", current_version="0.1.3", trusted_keys=trusted)

    # 3. 1-byte tamper in manifest version or artifact digest fails signature verification
    tampered_ver = replace(restored, version="0.1.3")
    with pytest.raises(UpdateVerificationError, match="signature verification failed"):
        verify_update_manifest(tampered_ver, expected_channel="wield", trusted_keys=trusted)

    tampered_sha = replace(restored, artifact_sha256="0" * 64)
    with pytest.raises(UpdateVerificationError, match="signature verification failed"):
        verify_update_manifest(tampered_sha, expected_channel="wield", trusted_keys=trusted)

    # 4. 1-byte tamper in installer payload fails SHA-256 verification
    tampered_payload = bytearray(payload_bytes)
    tampered_payload[-1] ^= 0xFF
    with pytest.raises(UpdateVerificationError, match="do not match signed SHA-256"):
        verify_update_manifest(
            restored,
            expected_channel="wield",
            artifact_bytes=bytes(tampered_payload),
            trusted_keys=trusted,
        )

    # 5. Unknown key_id rejected
    unknown_key = replace(restored, key_id="untrusted-key")
    with pytest.raises(UpdateVerificationError, match="untrusted signing key_id"):
        verify_update_manifest(unknown_key, expected_channel="wield", trusted_keys=trusted)


def test_compiled_in_public_key_matches_repo_public_key_file_byte_for_byte(tmp_path: Path) -> None:
    ok, errors = verify_embedded_public_key_parity(REPO_PUBLIC_KEY_FILE)
    assert ok is True, f"Embedded vs repo public key parity failed: {errors}"
    assert errors == []

    # Simulate rotating the repository public key file without updating EMBEDDED_RELEASE_PUBLIC_KEYS -> MUST fail
    other_seed = hashlib.sha256(b"wield-rotated-unpinned-test-key").digest()
    other_pub = ed25519_public_key_from_seed(other_seed)
    drifted_file = tmp_path / "release-signing-key.json"
    drifted_file.write_text(
        json.dumps(
            {
                "schema": "wield.release-signing-key.v1",
                "key_id": next(iter(EMBEDDED_RELEASE_PUBLIC_KEYS)),
                "algorithm": "Ed25519",
                "public_key_hex": other_pub.hex(),
                "public_key_base64": base64.b64encode(other_pub).decode("ascii"),
            }
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    ok_drifted, drifted_errors = verify_embedded_public_key_parity(drifted_file)
    assert ok_drifted is False
    assert any("byte mismatch" in err for err in drifted_errors)
