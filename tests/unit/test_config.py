"""Quiet unit tests for `NetworkConfig`, `CustomAsrModelEntry`, and comment-preserving TOML round-trips."""

from __future__ import annotations

from pathlib import Path
import tomllib

from pydantic import ValidationError
import pytest

from wield.core.config import (
    AsrConfig,
    CustomAsrModelEntry,
    NetworkConfig,
    WieldConfig,
    load_config,
    load_config_with_status,
    render_config_toml,
    save_config,
    update_config,
)
from wield.core.paths import atomic_write_text
from wield.sdk.media_types import AsrEngineKind


def test_network_config_validation_and_embedded_credential_rejection() -> None:
    defaults = NetworkConfig()
    assert defaults.proxy_mode == "system"
    assert defaults.proxy_url == ""
    assert defaults.no_proxy == ""

    for valid_url in (
        "",
        "http://127.0.0.1:8080",
        "https://proxy.example.test:8443",
        "socks5://127.0.0.1:1080",
        "socks5h://127.0.0.1:1080",
    ):
        cfg = NetworkConfig(proxy_mode="custom", proxy_url=valid_url, no_proxy="internal.test")
        assert cfg.proxy_url == valid_url

    cred_http = "http://" + "demo_user" + ":" + "demo_secret" + "@127.0.0.1:8080"
    cred_socks = "socks5h://" + "alice" + ":" + "secret" + "@127.0.0.1:1080"
    for bad_url in (
        "ftp://127.0.0.1:8080",
        "http://:8080",
        "socks5://",
        "not-a-url",
        "http://127.0.0.1:8080/has space",
        cred_http,
        cred_socks,
    ):
        with pytest.raises(ValidationError):
            NetworkConfig(proxy_mode="custom", proxy_url=bad_url)

    with pytest.raises(ValidationError):
        NetworkConfig(proxy_mode="auto")  # type: ignore[arg-type]


def test_asr_config_accepts_all_engines_and_forced_aligner_toggle() -> None:
    assert len(AsrEngineKind) == 10
    assert AsrConfig().use_forced_aligner is True
    for kind in AsrEngineKind:
        cfg = AsrConfig(default_engine=kind.value, use_forced_aligner=False)
        assert cfg.default_engine == kind.value
        assert cfg.use_forced_aligner is False

    with pytest.raises(ValidationError):
        AsrConfig(default_engine="unsupported_engine")  # type: ignore[arg-type]

    with pytest.raises(ValidationError):
        AsrConfig(use_forced_aligner="yes")  # type: ignore[arg-type]


def test_network_and_custom_asr_models_comment_preserving_toml_roundtrip(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.toml"
    initial_toml = (
        "# Global user config header\n"
        'theme = "dark" # keep theme comment\n'
        "privacy_lock = false\n"
        "\n"
        "# Outbound proxy section\n"
        "[network]\n"
        'proxy_mode = "system" # keep proxy mode comment\n'
        'proxy_url = "" # keep proxy url comment\n'
        'no_proxy = ""\n'
        "\n"
        "[asr]\n"
        'default_engine = "sensevoice" # keep engine comment\n'
        'default_model_id = "sensevoice-small-int8"\n'
        "use_forced_aligner = true # keep aligner comment\n"
    )
    atomic_write_text(cfg_path, initial_toml)

    entry_a = CustomAsrModelEntry(
        asset_id="hf-rumble-2-flash",
        display_name="Rumble 2 Flash INT8",
        hf_repo_id="csukuangfj/sherpa-onnx-rumble-2-flash-int8-2026-12-04",
        engine="qwen3_asr",
        license_spdx="Apache-2.0",
        relative_target="models/asr/hf/csukuangfj--sherpa-onnx-rumble-2-flash-int8-2026-12-04",
        size_bytes=658_221_754,
    )
    entry_b = CustomAsrModelEntry(
        asset_id="hf-x-asr-transducer",
        display_name="X-ASR Zipformer INT8",
        hf_repo_id="csukuangfj2/sherpa-onnx-x-asr-zipformer-transducer-zh-en-punct-int8-2026-06-03",
        engine="transducer",
        license_spdx="Apache-2.0",
        relative_target="models/asr/hf/csukuangfj2--sherpa-onnx-x-asr-zipformer-transducer-zh-en-punct-int8-2026-06-03",
        size_bytes=175_813_027,
    )

    def _apply(cfg: WieldConfig) -> WieldConfig:
        cfg.network.proxy_mode = "custom"
        cfg.network.proxy_url = "socks5h://127.0.0.1:1080"
        cfg.network.no_proxy = "corp.internal,10.0.0.0/8"
        cfg.asr.default_engine = "qwen3_asr_torch"
        cfg.asr.default_model_id = "qwen3-asr-1.7b-hf"
        cfg.asr.use_forced_aligner = False
        cfg.custom_asr_models = [entry_a, entry_b]
        return cfg

    updated = update_config(cfg_path, _apply)
    raw_text = cfg_path.read_text(encoding="utf-8")
    assert "\r\n" not in raw_text

    # Comments are preserved across atomic TOML update.
    for comment in (
        "# Global user config header",
        "# keep theme comment",
        "# Outbound proxy section",
        "# keep proxy mode comment",
        "# keep proxy url comment",
        "# keep engine comment",
        "# keep aligner comment",
    ):
        assert comment in raw_text

    # Valid TOML with [[custom_asr_models]] AoT & round-trips identically.
    parsed = tomllib.loads(raw_text)
    assert parsed["network"]["proxy_mode"] == "custom"
    assert parsed["network"]["proxy_url"] == "socks5h://127.0.0.1:1080"
    assert parsed["asr"]["default_engine"] == "qwen3_asr_torch"
    assert parsed["asr"]["use_forced_aligner"] is False
    assert len(parsed["custom_asr_models"]) == 2

    reloaded = load_config(cfg_path)
    assert reloaded == updated
    assert reloaded.network == NetworkConfig(
        proxy_mode="custom",
        proxy_url="socks5h://127.0.0.1:1080",
        no_proxy="corp.internal,10.0.0.0/8",
    )
    assert reloaded.custom_asr_models == [entry_a, entry_b]

    # Clearing custom_asr_models back to [] removes the AoT cleanly while preserving comments.
    cleared = update_config(cfg_path, lambda c: setattr(c, "custom_asr_models", []) or c)
    assert cleared.custom_asr_models == []
    cleared_text = cfg_path.read_text(encoding="utf-8")
    assert "[[custom_asr_models]]" not in cleared_text
    assert "# Outbound proxy section" in cleared_text
    assert load_config(cfg_path).custom_asr_models == []

    # Fresh render_config_toml from defaults produces valid parseable TOML with [network].
    fresh = render_config_toml(WieldConfig(custom_asr_models=[entry_a]))
    fresh_parsed = tomllib.loads(fresh)
    assert fresh_parsed["network"]["proxy_mode"] == "system"
    assert len(fresh_parsed["custom_asr_models"]) == 1

    # Corrupt proxy URL with embedded credentials triggers clean backup recovery.
    bad_path = tmp_path / "corrupt" / "config.toml"
    cred_line = 'proxy_url = "' + "http://" + "u" + ":" + "p" + '@127.0.0.1:8080"\n'
    atomic_write_text(bad_path, '[network]\nproxy_mode = "custom"\n' + cred_line)
    status = load_config_with_status(bad_path)
    assert status.recovered is True
    assert status.backup_path is not None and status.backup_path.is_file()
    assert status.config == WieldConfig()
    save_config(status.config, bad_path)
    assert load_config(bad_path) == WieldConfig()
