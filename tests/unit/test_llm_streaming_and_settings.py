"""Unit & offscreen GUI tests for `GatewayApiSectionWidget`, `LlmSettingsPage` `[gateway]` persistence,
`wld-gw-` secret redaction in logs/config, and static zero-hex/zero-ctypes guardrails.

Pure-Python checks have zero top-level `PySide6` imports so headless Linux CI runs them without
`libEGL.so.1`. `@pytest.mark.gui` tests execute real offscreen Qt widgets in an isolated child
process (100% executed on Windows; skipped on Linux only if `libEGL.so.1` / `libGL.so.1` is absent).
"""

from __future__ import annotations

import ast
import logging
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
from typing import cast

import pytest

from wield.core.config import (
    GatewayApiConfig,
    LlmConfig,
    LlmProviderEntry,
    WieldConfig,
    config_path_for,
    load_config,
    save_config,
)
from wield.core.logging_setup import (
    SecretRedactingFilter,
    close_app_logging,
    configure_app_logging,
)
from wield.core.paths import WieldPaths, resolve_paths
from wield.core.vault import InMemoryMasterKeyProvider, SecretVault
from wield.gateway.__main__ import GatewaySecretRedactingFilter, configure_gateway_logging
from wield.platform import NullWindowChromeBackend
from wield.sdk.vault_types import (
    GATEWAY_API_KEY_PREFIX,
    GATEWAY_API_KEY_SECRET_ID,
    mask_secret_hint,
    redact_secrets_in_text,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
HEX_COLOR_RE = re.compile(r"#[0-9A-Fa-f]{6}\b")
_SKIP_NO_EGL_EXIT_CODE = 77


def _make_paths(tmp_path: Path) -> WieldPaths:
    paths = resolve_paths(
        channel="wield-dev-test",
        env={"WIELD_HOME": str(tmp_path / "wield_home")},
        source_run=False,
    )
    paths.ensure_dirs()
    return paths


def _make_vault(paths: WieldPaths) -> tuple[SecretVault, InMemoryMasterKeyProvider]:
    provider = InMemoryMasterKeyProvider()
    vault = SecretVault(paths.secrets, channel=paths.channel, key_provider=provider)
    return vault, provider


def _create_offscreen_qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    os.environ.setdefault("WIELD_QUIET", "1")
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return cast(QApplication, app)


def _exec_gui_case_in_subprocess(func_name: str, tmp_path: Path) -> None:
    """Run a real PySide6 offscreen test function in an isolated child Python process."""
    runner = (
        "import importlib.util, os, pathlib, sys\n"
        "os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')\n"
        "os.environ.setdefault('WIELD_QUIET', '1')\n"
        "try:\n"
        "    import PySide6.QtWidgets\n"
        "except ImportError as exc:\n"
        "    msg = str(exc)\n"
        "    if sys.platform.startswith('linux') and ('libEGL.so.1' in msg or 'libGL.so.1' in msg):\n"
        "        print(f'headless Linux runner lacks OpenGL/EGL shared library required by PySide6: {msg}')\n"
        f"        raise SystemExit({_SKIP_NO_EGL_EXIT_CODE})\n"
        "    raise\n"
        "spec = importlib.util.spec_from_file_location('_wield_gateway_api_gui_child', sys.argv[1])\n"
        "assert spec is not None and spec.loader is not None\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "sys.modules[spec.name] = mod\n"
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
# 1. Pure-Python Guardrails & `wld-gw-` Secret Redaction (Linux Headless Safe)
# =============================================================================


def test_gateway_api_section_and_llm_page_static_guardrails() -> None:
    settings_dir = REPO_ROOT / "packages" / "wield-app" / "src" / "wield" / "tools" / "settings_center"
    checked = (
        settings_dir / "gateway_api_section.py",
        settings_dir / "llm_page.py",
    )
    for py_file in checked:
        source = py_file.read_text(encoding="utf-8")
        assert HEX_COLOR_RE.findall(source) == [], f"Hardcoded hex literal found in {py_file.name}"
        tree = ast.parse(source, filename=str(py_file))
        for node in ast.walk(tree):
            mods: list[str] = []
            if isinstance(node, ast.Import):
                mods = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                mods = [node.module]
            for mod in mods:
                root = mod.split(".")[0].lower()
                assert root not in {"ctypes", "winreg", "pywebview"}, f"Forbidden import {mod} in {py_file.name}"
                assert "webengine" not in mod.lower(), f"WebEngine import in {py_file.name}"
                assert not mod.startswith("wield.gateway"), f"wield-app must not import wield.gateway ({mod})"
                if mod.startswith("wield.tools."):
                    parts = mod.split(".")
                    if len(parts) >= 3:
                        assert parts[2] == "settings_center", f"Cross-tool import {mod} in {py_file.name}"


def test_gateway_api_key_masking_and_zero_secret_leaks_in_app_and_gateway_logs(tmp_path: Path) -> None:
    synthetic_gw_key = f"{GATEWAY_API_KEY_PREFIX}{secrets.token_urlsafe(32)}"
    assert synthetic_gw_key.startswith(GATEWAY_API_KEY_PREFIX)
    assert len(synthetic_gw_key) >= 48

    hint = mask_secret_hint(synthetic_gw_key)
    assert hint == f"{GATEWAY_API_KEY_PREFIX}…{synthetic_gw_key[-4:]}"
    assert synthetic_gw_key not in hint

    redacted = redact_secrets_in_text(f"Authorization: Bearer {synthetic_gw_key} raw={synthetic_gw_key}")
    assert synthetic_gw_key not in redacted
    assert "[REDACTED]" in redacted

    # Verify L0 app.log redaction filter scrubs `wld-gw-*` keys.
    app_logs = tmp_path / "app_logs"
    handler = configure_app_logging(app_logs, force_in_quiet=True)
    assert handler is not None
    try:
        logger = logging.getLogger("wield.test_gw_key_redaction")
        logger.warning("Failed gateway probe with %s", synthetic_gw_key)
        handler.flush()
    finally:
        close_app_logging()
    app_log_text = (app_logs / "app.log").read_text(encoding="utf-8")
    assert synthetic_gw_key not in app_log_text
    assert "[REDACTED]" in app_log_text

    # Verify L1 gateway.log redaction filter scrubs `wld-gw-*` keys.
    gw_logs = tmp_path / "gw_logs"
    gw_handlers = configure_gateway_logging(gw_logs)
    try:
        assert any(isinstance(f, GatewaySecretRedactingFilter) for h in gw_handlers for f in h.filters)
        gw_logger = logging.getLogger("wield.gateway.test_gw_key_redaction")
        gw_logger.error("Rejected key %s", synthetic_gw_key)
        for h in gw_handlers:
            h.flush()
    finally:
        for h in gw_handlers:
            h.close()
    gw_log_text = (gw_logs / "gateway.log").read_text(encoding="utf-8")
    assert synthetic_gw_key not in gw_log_text
    assert "[REDACTED]" in gw_log_text

    # Direct filter check.
    rec = logging.LogRecord("x", logging.INFO, __file__, 1, "gw=%s", (synthetic_gw_key,), None)
    assert SecretRedactingFilter().filter(rec) is True
    assert synthetic_gw_key not in rec.getMessage()


# =============================================================================
# 2. Isolated Offscreen Qt GUI Tests (`@pytest.mark.gui`)
# =============================================================================


def _gui_case_gateway_api_section_key_lifecycle_copy_and_config_persistence(tmp_path: Path) -> None:
    from PySide6.QtWidgets import QAbstractButton

    from wield.tools.settings_center import SettingsCenterModule
    from wield.tools.settings_center.gateway_api_section import (
        build_openai_client_snippet,
        generate_gateway_api_key,
    )
    from wield.ui_kit.theme import WieldTheme

    qapp = _create_offscreen_qapp()
    paths = _make_paths(tmp_path)
    cfg_path = config_path_for(paths)
    vault, _key_provider = _make_vault(paths)

    # Seed config.toml with Wave 0 `[llm]` chat defaults to verify Settings Save preserves them!
    initial_cfg = WieldConfig(
        gateway=GatewayApiConfig(
            expose_openai_api=True,
            require_api_key=True,
            default_provider_id="local-seed",
            default_model="qwen3:8b",
            exposed_provider_ids=["local-seed"],
        ),
        llm=LlmConfig(
            default_chat_provider_id="local-seed",
            default_chat_model="qwen3:8b",
            default_llm_model_id="qwen3-8b-gguf",
            chat_system_prompt="Be concise.",
            chat_temperature=0.55,
            chat_max_tokens=2048,
            chat_context_turns=12,
            providers=[
                LlmProviderEntry(
                    provider_id="local-seed",
                    display_name="本机测试服务",
                    base_url="http://127.0.0.1:11434/v1",
                    model="qwen3:8b",
                    enabled=True,
                )
            ],
        ),
    )
    save_config(initial_cfg, cfg_path)

    # Pure helper checks inside GUI process
    sample_gen = generate_gateway_api_key()
    assert sample_gen.startswith(GATEWAY_API_KEY_PREFIX) and len(sample_gen) >= 48
    snippet_sample = build_openai_client_snippet(
        "http://127.0.0.1:11480/v1",
        require_api_key=True,
        masked_hint=mask_secret_hint(sample_gen),
    )
    assert "http://127.0.0.1:11480/v1" in snippet_sample
    assert mask_secret_hint(sample_gen) in snippet_sample
    assert sample_gen not in snippet_sample

    copied_items: list[str] = []
    theme = WieldTheme(mode="dark", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
    theme.apply_to_application(qapp)

    settings = SettingsCenterModule(
        paths=paths,
        theme=theme,
        vault=vault,
        gateway_base_url_getter=lambda: "http://127.0.0.1:18480",
    )
    settings.select_category("llm")
    settings.panel.resize(980, 820)
    settings.panel.show()
    qapp.processEvents()

    page = settings.llm_page
    page.set_clipboard_writer(copied_items.append)
    section = page.gateway_api_section

    # 1. Initial state
    assert section.expose_api_check.isChecked() is True
    assert section.require_api_key_check.isChecked() is True
    assert section.base_url_field.text() == "http://127.0.0.1:18480/v1"
    assert section.api_key_status_label.text() == "未生成"
    assert section.generate_key_button.text() == "生成密钥"
    assert section.clear_key_button.isEnabled() is False
    assert section.new_key_banner.isVisibleTo(section) is False
    assert section.default_provider_combo.currentData() == "local-seed"

    # Copy base URL
    section.copy_url_button.click()
    qapp.processEvents()
    assert copied_items[-1] == "http://127.0.0.1:18480/v1"

    # 2. Generate gateway API key -> stored ONLY in SecretVault, revealed ONCE, masked in status & snippet!
    section.generate_key_button.click()
    qapp.processEvents()
    key_1 = vault.get_secret(GATEWAY_API_KEY_SECRET_ID)
    assert key_1 is not None and key_1.startswith(GATEWAY_API_KEY_PREFIX) and len(key_1) >= 48
    hint_1 = mask_secret_hint(key_1)
    assert hint_1 in section.api_key_status_label.text()
    assert key_1 not in section.api_key_status_label.text()
    assert section.generate_key_button.text() == "轮换密钥"
    assert section.clear_key_button.isEnabled() is True
    assert section.new_key_banner.isVisibleTo(section) is True
    assert section.new_key_field.text() == key_1
    # Snippet MUST contain base_url and masked hint, NEVER raw key_1!
    assert "http://127.0.0.1:18480/v1" in section.snippet_viewer.toPlainText()
    assert hint_1 in section.snippet_viewer.toPlainText()
    assert key_1 not in section.snippet_viewer.toPlainText()

    # Copy newly generated key & copy snippet via injected clipboard writer
    section.copy_new_key_button.click()
    section.copy_snippet_button.click()
    qapp.processEvents()
    assert copied_items[-2] == key_1
    assert key_1 not in copied_items[-1]
    assert "http://127.0.0.1:18480/v1" in copied_items[-1]

    # 3. Rotate key -> generates brand-new distinct key in SecretVault
    section.generate_key_button.click()
    qapp.processEvents()
    key_2 = vault.get_secret(GATEWAY_API_KEY_SECRET_ID)
    assert key_2 is not None and key_2 != key_1 and key_2.startswith(GATEWAY_API_KEY_PREFIX)
    assert section.new_key_field.text() == key_2
    assert mask_secret_hint(key_2) in section.api_key_status_label.text()
    assert key_2 not in section.snippet_viewer.toPlainText()

    # Dismiss one-time reveal clears plaintext from widget immediately
    section.dismiss_new_key_button.click()
    qapp.processEvents()
    assert section.new_key_banner.isVisibleTo(section) is False
    assert section.new_key_field.text() == ""

    # 4. Toggle `[gateway]` settings & save via SettingsCenterPanel.save_settings()
    section.expose_api_check.setChecked(False)
    section.require_api_key_check.setChecked(False)
    section.default_provider_combo.setCurrentIndex(0)  # auto ("")
    qapp.processEvents()
    assert "not-required" in section.snippet_viewer.toPlainText()

    assert settings.panel.save_settings() is True
    qapp.processEvents()

    saved_cfg = load_config(cfg_path)
    assert saved_cfg.gateway.expose_openai_api is False
    assert saved_cfg.gateway.require_api_key is False
    assert saved_cfg.gateway.default_provider_id == ""
    assert saved_cfg.gateway.default_model == "qwen3:8b"
    assert saved_cfg.gateway.exposed_provider_ids == ["local-seed"]
    # Wave 0 `[llm]` chat defaults MUST be preserved across save!
    assert saved_cfg.llm.default_chat_provider_id == "local-seed"
    assert saved_cfg.llm.default_chat_model == "qwen3:8b"
    assert saved_cfg.llm.default_llm_model_id == "qwen3-8b-gguf"
    assert saved_cfg.llm.chat_system_prompt == "Be concise."
    assert saved_cfg.llm.chat_temperature == pytest.approx(0.55)
    assert saved_cfg.llm.chat_max_tokens == 2048
    assert saved_cfg.llm.chat_context_turns == 12

    # ZERO raw secrets in config.toml!
    raw_toml = cfg_path.read_text(encoding="utf-8")
    assert key_1 not in raw_toml
    assert key_2 not in raw_toml
    assert GATEWAY_API_KEY_PREFIX not in raw_toml

    # 4b. Regression (atomic save): if another field fails validation (e.g. bad custom_hf_endpoint),
    #     `save_settings()` MUST return False and MUST NOT partially persist `[gateway]` to `config.toml`!
    section.expose_api_check.setChecked(True)
    section.require_api_key_check.setChecked(True)
    settings.panel._hf_endpoint_input.setText("ftp://invalid-endpoint.example")
    qapp.processEvents()
    assert settings.panel.save_settings() is False
    after_failed_save = load_config(cfg_path)
    assert after_failed_save.gateway.expose_openai_api is False
    assert after_failed_save.gateway.require_api_key is False
    # Revert draft cleanly and confirm UI matches disk
    settings.panel._hf_endpoint_input.setText("")
    settings.panel.load_from_config(after_failed_save)
    qapp.processEvents()
    assert section.expose_api_check.isChecked() is False
    assert section.require_api_key_check.isChecked() is False

    # 5. Live gateway URL update updates field & snippet cleanly
    settings.set_gateway_base_url("http://127.0.0.1:19999")
    qapp.processEvents()
    assert section.base_url_field.text() == "http://127.0.0.1:19999/v1"
    assert "http://127.0.0.1:19999/v1" in section.snippet_viewer.toPlainText()

    # 6. Clear key deletes from SecretVault and resets UI
    section.clear_key_button.click()
    qapp.processEvents()
    assert vault.get_secret(GATEWAY_API_KEY_SECRET_ID) is None
    assert section.api_key_status_label.text() == "未生成"
    assert section.generate_key_button.text() == "生成密钥"
    assert section.clear_key_button.isEnabled() is False

    # 7. Switch theme (dark -> light) and audit accessibility & >=32x32 hit targets across section!
    theme.set_mode("light")
    qapp.processEvents()
    for btn in section.findChildren(QAbstractButton):
        if not btn.isVisibleTo(section):
            continue
        assert btn.accessibleName().strip(), f"Missing accessibleName on {btn.text()!r}"
        assert btn.toolTip().strip(), f"Missing toolTip on {btn.text()!r}"
        assert max(btn.width(), btn.minimumWidth()) >= 32, f"Narrow button {btn.text()!r}"
        assert max(btn.height(), btn.minimumHeight()) >= 32, f"Short button {btn.text()!r}"

    settings.panel.close()
    settings.panel.deleteLater()


@pytest.mark.gui
def test_gui_gateway_api_section_key_lifecycle_copy_and_config_persistence(tmp_path: Path) -> None:
    _exec_gui_case_in_subprocess("_gui_case_gateway_api_section_key_lifecycle_copy_and_config_persistence", tmp_path)
