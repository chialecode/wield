"""Unit & offscreen GUI tests for Issue #56 Wave 2B: Settings LLM Service Page,
Subtitle Studio Bilingual UI, Glossary Hub Bangumi Token Vault Wiring, and App Shell Integration.

Pure-Python checks have zero top-level `PySide6` imports so headless Linux CI runs them without
`libEGL.so.1`. `@pytest.mark.gui` tests execute real offscreen Qt widgets in an isolated child
process (100% executed on Windows; skipped on Linux only if `libEGL.so.1` / `libGL.so.1` is absent).
"""

from __future__ import annotations

import ast
from collections.abc import Callable, Sequence
from dataclasses import dataclass
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, cast

import httpx
import pytest

from wield.core.config import ConfigManager, LlmConfig, LlmProviderEntry, WieldConfig, config_path_for, load_config
from wield.core.glossary_store import GlossaryStore
from wield.core.paths import WieldPaths, resolve_paths
from wield.core.vault import InMemoryMasterKeyProvider, SecretVault
from wield.media.bangumi_client import BangumiApiClient
from wield.platform import NullWindowChromeBackend
from wield.sdk.llm_types import LlmTestRequest, LlmTestResponse, SubtitleDisplayMode
from wield.sdk.media_types import SubtitleSearchHit, TranscriptSegment
from wield.sdk.vault_types import BANGUMI_TOKEN_SECRET_ID, mask_secret_hint
from wield.tools.glossary_hub.controller import GlossaryHubController
from wield.tools.settings_center import (
    LLM_PROMPT_STYLE_OPTIONS,
    LLM_PROVIDER_PRESETS,
    LLM_TRANSLATION_MODE_OPTIONS,
    SETTINGS_CATEGORIES,
    apply_settings_update,
    create_provider_from_preset,
    generate_unique_provider_id,
    make_llm_secret_id,
    validate_llm_base_url_input,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
HEX_COLOR_RE = re.compile(r"#[0-9A-Fa-f]{6}\b")
_SKIP_NO_EGL_EXIT_CODE = 77


def _synthetic_api_key(tag: str = "demo") -> str:
    # Build synthetic test tokens dynamically so repository hygiene scans never see literal secrets.
    return "sk-" + tag + "-" + ("9a8b7c6d" * 3) + "xy12"


def _synthetic_bangumi_token() -> str:
    return "bgm_" + ("tok12345" * 3) + "z999"


def _make_paths(tmp_path: Path) -> WieldPaths:
    env: dict[str, str] = {"WIELD_HOME": str(tmp_path / "wield_home")}
    paths = resolve_paths(channel="wield-dev-test", env=env, source_run=False)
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
        "spec = importlib.util.spec_from_file_location('_wield_bilingual_ui_gui_child', sys.argv[1])\n"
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
# 1. Pure-Python Guardrails, LLM Presets/Validation & Glossary Token Wiring
# =============================================================================


def test_bilingual_ui_source_guardrails_zero_hex_zero_ctypes_and_file_count() -> None:
    settings_dir = REPO_ROOT / "packages" / "wield-app" / "src" / "wield" / "tools" / "settings_center"
    studio_dir = REPO_ROOT / "packages" / "wield-app" / "src" / "wield" / "tools" / "subtitle_studio"
    glossary_dir = REPO_ROOT / "packages" / "wield-app" / "src" / "wield" / "tools" / "glossary_hub"

    # Subtitle Studio MUST remain at exact 11 `.py` files.
    studio_py_files = sorted(studio_dir.glob("*.py"))
    assert len(studio_py_files) == 11, [p.name for p in studio_py_files]

    # Zero `#RRGGBB` literals, zero `ctypes`/`winreg`, zero WebView, zero cross-tool imports.
    checked_files = (
        *sorted(settings_dir.glob("*.py")),
        studio_dir / "right_sidebar.py",
        studio_dir / "player_panel.py",
        studio_dir / "module.py",
        glossary_dir / "controller.py",
        glossary_dir / "module.py",
    )
    for py_file in checked_files:
        source = py_file.read_text(encoding="utf-8")
        assert HEX_COLOR_RE.findall(source) == [], f"Hardcoded hex literal found in {py_file}"
        tree = ast.parse(source, filename=str(py_file))
        own_tool = py_file.parent.name
        for node in ast.walk(tree):
            modules: list[str] = []
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules = [node.module]
            for mod in modules:
                root = mod.split(".")[0].lower()
                assert root not in {"ctypes", "winreg", "pywebview"}, f"Forbidden import {mod} in {py_file.name}"
                assert "webengine" not in mod.lower(), f"WebEngine import in {py_file.name}"
                if mod.startswith("wield.tools."):
                    parts = mod.split(".")
                    if len(parts) >= 3:
                        assert parts[2] == own_tool, f"Cross-tool import {mod} in {py_file.name}"

    # settings_center/__init__.py MUST stay free of PySide6 and heavy crypto/keyring eager imports.
    init_tree = ast.parse((settings_dir / "__init__.py").read_text(encoding="utf-8"))
    for node in ast.walk(init_tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0].lower() not in {"pyside6", "cryptography", "keyring"}
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0].lower() not in {"pyside6", "cryptography", "keyring"}


def test_settings_llm_presets_validation_and_config_roundtrip(tmp_path: Path) -> None:
    cat_ids = [cid for cid, _label, _sub in SETTINGS_CATEGORIES]
    assert "llm" in cat_ids
    assert cat_ids[0] == "appearance"
    assert cat_ids[-1] == "about"
    assert len(cat_ids) == 8

    assert [m for m, _ in LLM_TRANSLATION_MODE_OPTIONS] == [
        "polish_and_translate",
        "polish_only",
        "translate_only",
    ]
    assert [s for s, _ in LLM_PROMPT_STYLE_OPTIONS] == ["anime_radio", "general"]
    assert [p.preset_id for p in LLM_PROVIDER_PRESETS] == [
        "openai-compat",
        "local-openai",
    ]
    for preset in LLM_PROVIDER_PRESETS:
        assert preset.kind == "openai_compat"
        assert "ollama" not in preset.label.lower()
        assert "lm studio" not in preset.label.lower()
    presets_by_id = {p.preset_id: p for p in LLM_PROVIDER_PRESETS}

    local_svc = create_provider_from_preset(presets_by_id["local-openai"])
    assert local_svc.kind == "openai_compat"
    assert local_svc.base_url == "http://127.0.0.1:11434/v1"
    assert local_svc.secret_id == ""

    cloud = create_provider_from_preset(presets_by_id["openai-compat"])
    assert cloud.kind == "openai_compat"
    assert cloud.secret_id == ""
    assert make_llm_secret_id(cloud.provider_id) == f"llm:{cloud.provider_id}"

    # Legacy `kind="ollama"` / `kind="lm_studio"` config entries remain 100% backward-compatible.
    legacy_ollama = LlmProviderEntry(
        provider_id="legacy-ollama",
        display_name="Legacy Local",
        kind="ollama",
        base_url="http://127.0.0.1:11434/v1",
        model="qwen2.5:14b",
    )
    legacy_lms = LlmProviderEntry(
        provider_id="legacy-lms",
        display_name="Legacy LMS",
        kind="lm_studio",
        base_url="http://127.0.0.1:1234/v1",
    )
    assert legacy_ollama.kind == "ollama"
    assert legacy_lms.kind == "lm_studio"

    # Unique provider_id de-duplication
    assert generate_unique_provider_id("local-openai", {"local-openai", "local-openai-2"}) == "local-openai-3"

    # Base URL validation
    norm, err = validate_llm_base_url_input("https://api.example.test/v1/")
    assert err is None and norm == "https://api.example.test/v1"
    _, empty_err = validate_llm_base_url_input("   ")
    assert empty_err is not None and "API 根地址" in empty_err
    _, ftp_err = validate_llm_base_url_input("ftp://127.0.0.1:11434/v1")
    assert ftp_err is not None and "http://" in ftp_err
    cred_url = "https://" + "u" + ":" + "p" + "@api.example.test/v1"
    _, cred_err = validate_llm_base_url_input(cred_url)
    assert cred_err is not None and "账号密码" in cred_err
    _, query_err = validate_llm_base_url_input("https://api.example.test/v1?x=1")
    assert query_err is not None and "查询参数" in query_err

    # Config persistence round-trip via apply_settings_update (including legacy kinds)
    paths = _make_paths(tmp_path)
    cfg_path = config_path_for(paths)
    mgr = ConfigManager(cfg_path)
    llm_cfg = LlmConfig(
        default_translation_provider_id=local_svc.provider_id,
        translation_mode="polish_only",
        prompt_style="general",
        batch_size=15,
        context_window=4,
        enable_reflection=True,
        providers=[local_svc, cloud, legacy_ollama, legacy_lms],
    )
    saved = apply_settings_update(mgr, llm_config=llm_cfg)
    assert saved.llm.default_translation_provider_id == local_svc.provider_id
    assert saved.llm.translation_mode == "polish_only"
    assert saved.llm.prompt_style == "general"
    assert saved.llm.batch_size == 15
    assert saved.llm.context_window == 4
    assert saved.llm.enable_reflection is True
    assert [p.provider_id for p in saved.llm.providers] == [
        local_svc.provider_id,
        cloud.provider_id,
        legacy_ollama.provider_id,
        legacy_lms.provider_id,
    ]
    assert [p.kind for p in saved.llm.providers] == ["openai_compat", "openai_compat", "ollama", "lm_studio"]


def test_glossary_hub_controller_wires_bangumi_access_token_getter(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    vault, _provider = _make_vault(paths)
    token_value = _synthetic_bangumi_token()
    vault.set_secret(BANGUMI_TOKEN_SECRET_ID, token_value)

    seen_auth_headers: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_auth_headers.append(request.headers.get("Authorization", ""))
        return httpx.Response(200, json={"data": [], "total": 0}, request=request)

    store = GlossaryStore(paths.workspace / "workspace.db")
    try:
        ctrl = GlossaryHubController(
            glossary_store=store,
            paths=paths,
            config=WieldConfig(privacy_lock=False),
            access_token_getter=lambda: vault.get_secret(BANGUMI_TOKEN_SECRET_ID) or "",
        )
        # Swap underlying client transport to an offline mock transport while keeping controller's getter!
        ctrl._bangumi_client = BangumiApiClient(
            privacy_lock_getter=lambda: ctrl.privacy_lock,
            network_config_getter=ctrl._get_network_config,
            access_token_getter=ctrl._access_token_getter,
            inner_transport=httpx.MockTransport(_handler),
        )
        results = ctrl._bangumi_client.search_subjects("frieren")
        assert results == []
        assert seen_auth_headers == [f"Bearer {token_value}"]

        # Deleting from vault immediately stops sending Authorization header on next request.
        vault.delete_secret(BANGUMI_TOKEN_SECRET_ID)
        ctrl._bangumi_client.search_subjects("frieren")
        assert seen_auth_headers == [f"Bearer {token_value}", ""]
    finally:
        store.close()


# =============================================================================
# 2. Isolated Offscreen Qt GUI Test Cases (`@pytest.mark.gui`)
# =============================================================================


def _wait_until(qapp: Any, predicate: Callable[[], bool], *, timeout_sec: float = 4.0) -> None:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return
        time.sleep(0.015)
    raise AssertionError("Condition was not satisfied before timeout")


def _gui_case_llm_settings_page_crud_vault_test_and_audit(tmp_path: Path) -> None:
    from PySide6.QtWidgets import QAbstractButton, QLineEdit

    from wield.tools.settings_center import SettingsCenterModule
    from wield.ui_kit.theme import WieldTheme

    qapp = _create_offscreen_qapp()
    paths = _make_paths(tmp_path)
    cfg_path = config_path_for(paths)
    vault, _key_provider = _make_vault(paths)

    theme = WieldTheme(mode="dark", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
    theme.apply_to_application(qapp)

    test_calls: list[LlmTestRequest] = []
    mode_flag = {"offline": False}

    def _fake_llm_test(req: LlmTestRequest) -> LlmTestResponse:
        test_calls.append(req)
        if mode_flag["offline"] and not req.base_url.startswith("http://127.0.0.1"):
            return LlmTestResponse(
                ok=False,
                message="纯离线隐私锁已开启，已阻断云端 LLM 请求（0 字节外发）。",
                available_models=(),
                latency_ms=0,
                status_code=403,
                is_local_loopback=False,
            )
        return LlmTestResponse(
            ok=True,
            message="连接成功，发现 2 个可用模型",
            available_models=("gpt-4o-mini", "deepseek-chat"),
            latency_ms=42,
            status_code=200,
            is_local_loopback=req.base_url.startswith("http://127.0.0.1"),
        )

    settings = SettingsCenterModule(
        paths=paths,
        theme=theme,
        vault=vault,
        llm_test_handler=_fake_llm_test,
    )
    settings.select_category("llm")
    settings.panel.resize(980, 760)
    settings.panel.show()
    qapp.processEvents()

    page = settings.llm_page
    assert page is not None

    # 1. Unified OpenAI-compatible UI: zero redundant `kind` dropdown & zero Ollama/LM Studio branding!
    assert not hasattr(page, "kind_combo")
    for btn in page.preset_buttons.values():
        assert "ollama" not in btn.text().lower()
        assert "lm studio" not in btn.text().lower()
    assert "ollama" not in page._privacy_note_label.text().lower()
    assert "lm studio" not in page._privacy_note_label.text().lower()

    page.add_provider_button.click()
    page.add_local_provider_button.click()
    qapp.processEvents()

    built_cfg, built_err = page.validate_and_build_config()
    assert built_err is None and built_cfg is not None
    providers = built_cfg.providers
    assert len(providers) == 2
    assert [p.kind for p in providers] == ["openai_compat", "openai_compat"]
    assert providers[0].base_url == "https://api.openai.com/v1"
    assert providers[1].base_url == "http://127.0.0.1:11434/v1"

    # Provider list derives `本机回环` badge and key hint strictly from URL!
    cloud_item = page.provider_list.item(0)
    local_item = page.provider_list.item(1)
    assert cloud_item is not None and local_item is not None
    assert "本机回环" not in cloud_item.text()
    assert "未配置密钥" in cloud_item.text()
    assert "本机回环" in local_item.text()
    assert "免鉴权可留空" in local_item.text()

    # Select OpenAI compat provider (index 0) and verify password echo mode + blank on load
    page.provider_list.setCurrentRow(0)
    qapp.processEvents()
    assert page.api_key_input.echoMode() == QLineEdit.EchoMode.Password
    assert page.api_key_input.text() == ""
    assert page.bangumi_token_input.echoMode() == QLineEdit.EchoMode.Password
    assert page.bangumi_token_input.text() == ""
    assert "ollama" not in page.api_key_input.placeholderText().lower()
    assert "lm studio" not in page.api_key_input.placeholderText().lower()

    # 2. Test connection with UNSAVED draft API key -> passes api_key_override & populates model combo!
    draft_key = _synthetic_api_key("cloud")
    page.base_url_input.setText("https://api.example.test/v1")
    page.api_key_input.setText(draft_key)
    qapp.processEvents()

    page.test_connection_button.click()
    _wait_until(qapp, lambda: page.test_connection_button.isEnabled())
    assert len(test_calls) == 1
    assert test_calls[0].api_key_override == draft_key
    assert page.test_result_label.property("tone") == "ok"
    assert page.model_combo.count() >= 2
    assert page.model_combo.currentText() == "gpt-4o-mini"

    # 3. Save API key to SecretVault + save Bangumi token -> blank input, masked placeholder, NEVER echoes raw key!
    page.save_api_key_button.click()
    qapp.processEvents()
    assert page.api_key_input.text() == ""
    expected_hint = mask_secret_hint(draft_key)
    assert expected_hint in page.api_key_input.placeholderText()
    assert "留空保持不变" in page.api_key_input.placeholderText()
    assert draft_key not in page.api_key_input.placeholderText()
    assert draft_key not in page.api_key_status_label.text()
    expected_secret_id = make_llm_secret_id(providers[0].provider_id)
    assert vault.get_secret(expected_secret_id) == draft_key

    # Re-test connection AFTER saving key (input is now blank) -> api_key_override MUST be empty!
    page.test_connection_button.click()
    _wait_until(qapp, lambda: page.test_connection_button.isEnabled())
    assert len(test_calls) == 2
    assert test_calls[1].api_key_override == ""
    assert test_calls[1].secret_id == expected_secret_id

    # Offline privacy lock -> cloud test blocked cleanly with tone == "lock"
    mode_flag["offline"] = True
    settings.set_privacy_lock(True)
    qapp.processEvents()
    page.test_connection_button.click()
    _wait_until(qapp, lambda: page.test_connection_button.isEnabled())
    assert page.test_result_label.property("tone") == "lock"
    assert "离线" in page.test_result_label.text()
    settings.set_privacy_lock(False)
    mode_flag["offline"] = False
    qapp.processEvents()

    # Bangumi Access Token vault save & clear
    bgm_token = _synthetic_bangumi_token()
    page.bangumi_token_input.setText(bgm_token)
    page.save_bangumi_token_button.click()
    qapp.processEvents()
    assert page.bangumi_token_input.text() == ""
    assert mask_secret_hint(bgm_token) in page.bangumi_token_input.placeholderText()
    assert bgm_token not in page.bangumi_token_input.placeholderText()
    assert vault.get_secret(BANGUMI_TOKEN_SECRET_ID) == bgm_token

    # 4. Configure default translation settings & save config.toml (ZERO raw secrets on disk!)
    page.default_provider_combo.setCurrentIndex(1)  # OpenAI provider
    page.translation_mode_combo.setCurrentIndex(1)  # polish_only
    page.prompt_style_combo.setCurrentIndex(1)  # general
    page.batch_size_spin.setValue(25)
    page.context_window_spin.setValue(5)
    page.reflection_check.setChecked(True)
    qapp.processEvents()

    assert settings.panel.save_settings() is True
    qapp.processEvents()

    loaded = load_config(cfg_path)
    assert len(loaded.llm.providers) == 2
    assert loaded.llm.default_translation_provider_id == providers[0].provider_id
    assert loaded.llm.translation_mode == "polish_only"
    assert loaded.llm.prompt_style == "general"
    assert loaded.llm.batch_size == 25
    assert loaded.llm.context_window == 5
    assert loaded.llm.enable_reflection is True
    raw_toml = cfg_path.read_text(encoding="utf-8")
    assert draft_key not in raw_toml
    assert bgm_token not in raw_toml

    # 5. Clear secrets from vault + delete a provider + live URL loopback badge switch
    page.clear_api_key_button.click()
    page.clear_bangumi_token_button.click()
    qapp.processEvents()
    assert vault.get_secret(expected_secret_id) is None
    assert vault.get_secret(BANGUMI_TOKEN_SECRET_ID) is None

    # Switching base_url from external to loopback dynamically updates badge & key hint!
    page.base_url_input.setText("http://127.0.0.1:1234/v1")
    qapp.processEvents()
    updated_item0 = page.provider_list.item(0)
    assert updated_item0 is not None
    assert "本机回环" in updated_item0.text()
    assert "免鉴权可留空" in page.api_key_status_label.text()

    page.provider_list.setCurrentRow(1)  # local-openai
    page.delete_provider_button.click()
    qapp.processEvents()
    after_del_cfg, after_del_err = page.validate_and_build_config()
    assert after_del_err is None and after_del_cfg is not None
    assert len(after_del_cfg.providers) == 1

    # 5b. Backward compatibility: legacy `kind="ollama"` / `kind="lm_studio"` configs load & round-trip cleanly!
    legacy_cfg = WieldConfig(
        llm=LlmConfig(
            providers=[
                LlmProviderEntry(
                    provider_id="legacy-local",
                    display_name="本机推理服务",
                    kind="ollama",
                    base_url="http://127.0.0.1:11434/v1",
                    model="qwen2.5:14b",
                ),
                LlmProviderEntry(
                    provider_id="legacy-studio",
                    display_name="本机推理服务 2",
                    kind="lm_studio",
                    base_url="http://127.0.0.1:1234/v1",
                    model="",
                ),
            ]
        )
    )
    page.load_from_config(legacy_cfg)
    qapp.processEvents()
    legacy_item0 = page.provider_list.item(0)
    legacy_item1 = page.provider_list.item(1)
    assert legacy_item0 is not None and legacy_item1 is not None
    assert "本机回环" in legacy_item0.text()
    assert "ollama" not in legacy_item0.text().lower()
    assert "lm studio" not in legacy_item1.text().lower()
    rt_cfg, rt_err = page.validate_and_build_config()
    assert rt_err is None and rt_cfg is not None
    assert [p.kind for p in rt_cfg.providers] == ["ollama", "lm_studio"]

    # 6. Accessibility & >=32x32 hit-target audit across LlmSettingsPage
    for btn in page.findChildren(QAbstractButton):
        if not btn.isVisibleTo(page):
            continue
        assert btn.accessibleName().strip(), f"Missing accessibleName on {btn.text()!r}"
        assert btn.toolTip().strip(), f"Missing toolTip on {btn.text()!r}"
        assert max(btn.width(), btn.minimumWidth()) >= 32, f"Narrow button {btn.text()!r}"
        assert max(btn.height(), btn.minimumHeight()) >= 32, f"Short button {btn.text()!r}"

    settings.panel.close()
    settings.panel.deleteLater()


def _gui_case_llm_settings_vault_corruption_and_missing_key_recovery(tmp_path: Path) -> None:
    from wield.tools.settings_center import SettingsCenterModule
    from wield.ui_kit.theme import WieldTheme

    qapp = _create_offscreen_qapp()
    paths = _make_paths(tmp_path)
    vault, key_provider = _make_vault(paths)

    # Seed a valid secret then corrupt vault.enc on disk
    vault.set_secret("llm:openai-compat:api_key", _synthetic_api_key("orig"))
    corrupt_bytes = b"{not-valid-vault-json!!!"
    vault.vault_path.write_bytes(corrupt_bytes)

    confirm_decision = {"allow": False}
    confirm_prompts: list[tuple[str, str]] = []

    def _confirm_reset(title: str, body: str) -> bool:
        confirm_prompts.append((title, body))
        return confirm_decision["allow"]

    theme = WieldTheme(mode="light", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
    theme.apply_to_application(qapp)

    settings = SettingsCenterModule(
        paths=paths,
        theme=theme,
        vault=vault,
        confirm_vault_reset_handler=_confirm_reset,
    )
    settings.select_category("llm")
    settings.panel.show()
    qapp.processEvents()

    page = settings.llm_page
    assert page is not None
    # Recovery banner MUST appear and broken file MUST NOT be silently overwritten!
    assert page.vault_error_banner.isVisibleTo(page) is True
    assert vault.vault_path.read_bytes() == corrupt_bytes

    # Declining confirmation keeps broken file untouched
    page.vault_reset_button.click()
    qapp.processEvents()
    assert len(confirm_prompts) == 1
    assert vault.vault_path.is_file()
    assert vault.vault_path.read_bytes() == corrupt_bytes
    assert page.vault_error_banner.isVisibleTo(page) is True

    # Explicit user confirmation backs up to vault.enc.corrupt.*.bak and clears error banner!
    confirm_decision["allow"] = True
    page.vault_reset_button.click()
    qapp.processEvents()
    assert len(confirm_prompts) == 2
    backups = sorted(paths.secrets.glob("vault.enc.corrupt.*.bak"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == corrupt_bytes
    assert not vault.vault_path.exists()
    assert page.vault_error_banner.isVisibleTo(page) is False

    # Saving a new secret now succeeds cleanly!
    fresh_key = _synthetic_api_key("recovered")
    vault.set_secret(BANGUMI_TOKEN_SECRET_ID, fresh_key)
    page.refresh_vault_state()
    qapp.processEvents()
    assert page.vault_error_banner.isVisibleTo(page) is False

    # Simulate VaultKeyMissingError (delete master keys while vault.enc exists) -> banner re-appears!
    key_provider._keys.clear()
    page.refresh_vault_state()
    qapp.processEvents()
    assert page.vault_error_banner.isVisibleTo(page) is True
    assert "主密钥" in page.vault_error_label.text() or "丢失" in page.vault_error_label.text()

    settings.panel.close()
    settings.panel.deleteLater()


def _gui_case_subtitle_studio_bilingual_widgets_and_compact_layout(tmp_path: Path) -> None:
    from PySide6.QtCore import QPoint

    from wield.tools.subtitle_studio.module import compile_subtitle_studio_qss
    from wield.tools.subtitle_studio.player_panel import SubtitlePlayerPanel
    from wield.tools.subtitle_studio.right_sidebar import (
        SubtitleRightSidebar,
        SubtitleSegmentEditDialog,
        format_search_hit_snippets,
        resolve_segment_card_lines,
    )
    from wield.ui_kit.theme import WieldTheme

    qapp = _create_offscreen_qapp()
    theme = WieldTheme(mode="dark", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
    theme.apply_to_application(qapp)

    seg_bilingual = TranscriptSegment(
        index=0,
        start_ms=1000,
        end_ms=4000,
        text="おはよう みんな",
        polished_text="おはよう、みんな！",
        translated_text="大家早上好！",
    )
    seg_no_trans = TranscriptSegment(
        index=1,
        start_ms=4500,
        end_ms=8000,
        text="ラジオの時間です",
        polished_text="ラジオの時間ですよ。",
        translated_text="",
    )

    # 1. Pure-helper card line layout across all 4 display modes
    assert resolve_segment_card_lines(seg_bilingual, "original") == ("おはよう、みんな！", "", True)
    assert resolve_segment_card_lines(seg_bilingual, "translation_only") == ("大家早上好！", "", False)
    assert resolve_segment_card_lines(seg_bilingual, "bilingual_tgt_top") == (
        "大家早上好！",
        "おはよう、みんな！",
        True,
    )
    assert resolve_segment_card_lines(seg_bilingual, "bilingual_src_top") == (
        "おはよう、みんな！",
        "大家早上好！",
        True,
    )
    # Fallback to effective_source_text when translation is empty
    assert resolve_segment_card_lines(seg_no_trans, "translation_only") == ("ラジオの時間ですよ。", "", True)
    assert resolve_segment_card_lines(seg_no_trans, "bilingual_tgt_top") == ("ラジオの時間ですよ。", "", True)

    # 2. PlayerPanel respects all 4 SubtitleDisplayMode values & refreshes overlay immediately
    overlay_events: list[str] = []
    player_panel = SubtitlePlayerPanel(theme=theme)
    player_panel.subtitle_overlay_changed.connect(overlay_events.append)
    player_panel.set_active_caption(seg_bilingual)

    player_panel.set_subtitle_display_mode("bilingual_tgt_top")
    assert player_panel.subtitle_display_mode == "bilingual_tgt_top"
    layout_tgt = player_panel.video_surface.gb_subtitle_layout
    assert layout_tgt is not None
    assert "".join(layout_tgt.lines) == "大家早上好！"
    assert "".join(layout_tgt.secondary_lines) == "おはよう、みんな！"

    player_panel.set_subtitle_display_mode("bilingual_src_top")
    layout_src = player_panel.video_surface.gb_subtitle_layout
    assert layout_src is not None
    assert "".join(layout_src.lines) == "おはよう、みんな！"
    assert "".join(layout_src.secondary_lines) == "大家早上好！"

    player_panel.set_subtitle_display_mode("original")
    layout_orig = player_panel.video_surface.gb_subtitle_layout
    assert layout_orig is not None
    assert "".join(layout_orig.lines) == "おはよう、みんな！"
    assert layout_orig.secondary_lines == ()

    player_panel.set_subtitle_display_mode("translation_only")
    layout_only = player_panel.video_surface.gb_subtitle_layout
    assert layout_only is not None
    assert "".join(layout_only.lines) == "大家早上好！"
    assert layout_only.secondary_lines == ()
    assert len(overlay_events) >= 4

    # Fallback to effective_source_text when translated_text is empty
    player_panel.set_active_caption(seg_no_trans)
    layout_fb = player_panel.video_surface.gb_subtitle_layout
    assert layout_fb is not None
    assert "".join(layout_fb.lines) == "ラジオの時間ですよ。"
    assert layout_fb.secondary_lines == ()

    # 3. RightSidebar display-mode switcher, bilingual cards, filter, edit dialog, context menu, search, export
    sidebar = SubtitleRightSidebar(theme=theme)
    sidebar.setStyleSheet(compile_subtitle_studio_qss(theme.tokens))
    sidebar.set_segments([seg_bilingual, seg_no_trans])
    sidebar.show()
    qapp.processEvents()
    assert sidebar._tabs.tabText(1) == "跨视频搜索"

    mode_events: list[str] = []
    sidebar.display_mode_changed.connect(mode_events.append)
    sidebar.display_mode_combo.setCurrentIndex(sidebar.display_mode_combo.findData("bilingual_src_top"))
    qapp.processEvents()
    assert sidebar.display_mode == "bilingual_src_top"
    assert mode_events == ["bilingual_src_top"]

    # Filter matches translated text as well as raw/polished text
    sidebar.subtitle_model.set_filter_query("大家早上好")
    assert sidebar.subtitle_model.rowCount() == 1
    assert sidebar.subtitle_model.segment_at_row(0) == seg_bilingual
    sidebar.subtitle_model.set_filter_query("")
    assert sidebar.subtitle_model.rowCount() == 2

    # In-place update preserves model & updates bilingual fields
    updated_seg1 = TranscriptSegment(
        index=1,
        start_ms=4500,
        end_ms=8000,
        text="ラジオの時間です",
        polished_text="ラジオの時間ですよ。",
        translated_text="广播时间到啦。",
    )
    sidebar.update_segments_in_place([seg_bilingual, updated_seg1])
    assert sidebar.subtitle_model.segment_at_row(1) == updated_seg1

    # Inline edit dialog exposes raw text read-only & updated polished/translated values
    dlg = SubtitleSegmentEditDialog(segment=seg_bilingual, theme=theme, parent=sidebar)
    assert dlg._raw_label.text() == "おはよう みんな"
    dlg.polished_edit.setPlainText("おはよう、みんな！")
    dlg.translated_edit.setPlainText("各位早上好！")
    assert dlg.result_values() == ("おはよう、みんな！", "各位早上好！")
    dlg.close()
    dlg.deleteLater()

    # Right-click context menu contains expected actions and emits signals cleanly
    retranslate_events: list[tuple[int, ...]] = []
    revert_events: list[int] = []
    sidebar.retranslate_segments_requested.connect(retranslate_events.append)
    sidebar.revert_segment_requested.connect(revert_events.append)

    menu = sidebar.build_subtitle_context_menu(sidebar.subtitle_model.index(0, 0))
    assert menu is not None
    action_texts = [a.text() for a in menu.actions() if not a.isSeparator()]
    assert any("编辑字幕" in t for t in action_texts)
    assert any("重译此句" in t for t in action_texts)
    assert any("恢复原始转写" in t for t in action_texts)
    for act in menu.actions():
        if "重译此句" in act.text():
            act.trigger()
        elif "恢复原始转写" in act.text():
            act.trigger()
    qapp.processEvents()
    assert retranslate_events == [(0,)]
    assert revert_events == [0]
    menu.deleteLater()

    # Bilingual FTS5 search hit formatting & model
    hit = SubtitleSearchHit(
        media_key="k1",
        display_name="ep01.mp4",
        segment_index=0,
        start_ms=1000,
        end_ms=4000,
        text="おはよう みんな",
        polished_text="おはよう、みんな！",
        translated_text="大家早上好！",
    )
    primary_snip, secondary_snip = format_search_hit_snippets(hit)
    assert primary_snip == "大家早上好！"
    assert secondary_snip == "おはよう、みんな！"
    sidebar.set_search_results("大家早上好", [hit])
    assert sidebar.search_hit_model.rowCount() == 1

    # Expanded Export menu offers all 9 variants & emits (variant, include_timestamps)
    export_events: list[tuple[str, bool]] = []
    sidebar.export_variant_requested.connect(lambda variant, ts: export_events.append((variant, ts)))
    export_menu = sidebar.export_button.menu()
    assert export_menu is not None
    export_actions = [a for a in export_menu.actions() if not a.isSeparator()]
    assert len(export_actions) == 9
    for act in export_actions:
        act.trigger()
    qapp.processEvents()
    assert export_events == [
        ("srt", False),
        ("txt", False),
        ("txt", True),
        ("polished_srt", False),
        ("translated_srt", False),
        ("bilingual_srt_tgt_top", False),
        ("bilingual_srt_src_top", False),
        ("bilingual_ass_tgt_top", False),
        ("bilingual_ass_src_top", False),
    ]

    # Translation state transitions: idle -> running -> failed (shows retry button)
    @dataclass(frozen=True)
    class _UiTransState:
        active: bool = False
        status_text: str = ""
        completed_batches: int = 0
        total_batches: int = 0
        completed_segments: int = 0
        total_segments: int = 0
        failed_batch_indices: tuple[int, ...] = ()

    sidebar.update_translation_state(
        _UiTransState(
            active=True,
            status_text="正在翻译第 1/2 批…",
            completed_batches=1,
            total_batches=2,
            completed_segments=1,
            total_segments=2,
        )
    )
    qapp.processEvents()
    assert "取消" in sidebar.translate_button.text()
    assert sidebar.translation_progress_box.isVisibleTo(sidebar) is True

    sidebar.update_translation_state(
        _UiTransState(
            active=False,
            status_text="部分失败（1 批待重试）",
            completed_batches=1,
            total_batches=2,
            completed_segments=1,
            total_segments=2,
            failed_batch_indices=(1,),
        )
    )
    qapp.processEvents()
    assert sidebar.translate_retry_button.isVisibleTo(sidebar) is True

    # Compact layout zero-overlap & zero-clipping audit across 1280x800, 960x640, and 240px narrowest width!
    for width, height in ((400, 740), (310, 580), (240, 580)):
        sidebar.resize(width, height)
        sb_layout = sidebar.layout()
        if sb_layout is not None:
            sb_layout.activate()
        qapp.processEvents()
        visible_ctrls = [w for w in sidebar.asr_control_widgets if w.isVisibleTo(sidebar)]
        assert len(visible_ctrls) >= 5
        rects = []
        for w in visible_ctrls:
            top_left = w.mapTo(sidebar, QPoint(0, 0))
            rect = w.rect().translated(top_left)
            assert rect.width() >= max(24, w.minimumSizeHint().width()), f"Clipped width on {w.objectName()}@{width}"
            assert rect.height() >= 32, f"Short control {w.objectName()}@{width}: {rect.height()}"
            assert rect.right() <= sidebar.width(), f"Overflow right on {w.objectName()}@{width}"
            for prev_name, prev_rect in rects:
                assert not rect.intersects(prev_rect), (
                    f"Overlap between {prev_name} and {w.objectName()} at {width}x{height}: {prev_rect} vs {rect}"
                )
            rects.append((w.objectName() or type(w).__name__, rect))

    sidebar.close()
    sidebar.deleteLater()
    player_panel.close()
    player_panel.deleteLater()


def _gui_case_module_wiring_and_app_shell_vault_integration(tmp_path: Path) -> None:
    from wield.core.media_store import MediaStore
    from wield.core.subtitle_translator import TranslationOptions, TranslationStateSnapshot
    from wield.sdk.gateway_types import GatewayDiscovery
    from wield.tools.subtitle_studio.controller import SubtitleStudioController
    from wield.tools.subtitle_studio.module import SubtitleStudioModule
    from wield.ui_kit.theme import WieldTheme
    from wield.workbench.app_shell import WieldDesktopShell

    qapp = _create_offscreen_qapp()
    paths = _make_paths(tmp_path)
    vault, _key_provider = _make_vault(paths)

    theme = WieldTheme(mode="dark", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
    theme.apply_to_application(qapp)

    # 1. Verify SubtitleStudioModule binds all #36 contract hooks on a controller subclass cleanly!
    class _BilingualContractController(SubtitleStudioController):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self._display_mode: SubtitleDisplayMode = "bilingual_tgt_top"
            self._translation_state = TranslationStateSnapshot()
            self._trans_listeners: list[Callable[[TranslationStateSnapshot], None]] = []
            self._seg_upd_listeners: list[Callable[[str, list[TranscriptSegment]], None]] = []
            self.calls: list[tuple[str, Any]] = []

        @property
        def subtitle_display_mode(self) -> SubtitleDisplayMode:
            return self._display_mode

        def set_subtitle_display_mode(
            self,
            mode: SubtitleDisplayMode,
            *,
            persist_config: bool = True,
        ) -> SubtitleDisplayMode:
            self._display_mode = mode
            self.calls.append(("set_display_mode", (mode, persist_config)))
            return mode

        @property
        def translation_state(self) -> TranslationStateSnapshot:
            return self._translation_state

        def add_translation_state_listener(
            self,
            cb: Callable[[TranslationStateSnapshot], None],
        ) -> Callable[[], None]:
            self._trans_listeners.append(cb)
            return lambda: self._trans_listeners.remove(cb) if cb in self._trans_listeners else None

        def add_segments_updated_listener(
            self,
            cb: Callable[[str, list[TranscriptSegment]], None],
        ) -> Callable[[], None]:
            self._seg_upd_listeners.append(cb)
            return lambda: self._seg_upd_listeners.remove(cb) if cb in self._seg_upd_listeners else None

        def start_translation(
            self,
            media_key: str | None = None,
            *,
            options: TranslationOptions | None = None,
        ) -> bool:
            self.calls.append(("start_translation", (media_key, options)))
            mk = media_key or (self.current_media.media_key if self.current_media is not None else "m1")
            self._translation_state = TranslationStateSnapshot(
                active=True,
                media_key=mk,
                total_segments=2,
                completed_segments=1,
                status_text="正在翻译 1/2…",
            )
            for cb in list(self._trans_listeners):
                cb(self._translation_state)
            return True

        def cancel_translation(self) -> bool:
            self.calls.append(("cancel_translation", None))
            return True

        def retry_failed_translation_batches(self, media_key: str | None = None) -> bool:
            self.calls.append(("retry_failed", media_key))
            return True

        def retranslate_segments(
            self,
            segment_indices: Sequence[int],
            *,
            options: TranslationOptions | None = None,
        ) -> bool:
            self.calls.append(("retranslate_segments", (tuple(segment_indices), options)))
            return True

        def edit_segment_text(
            self,
            segment_index: int,
            *,
            polished_text: str | None = None,
            translated_text: str | None = None,
        ) -> TranscriptSegment:
            self.calls.append(("edit_segment", (segment_index, polished_text, translated_text)))
            updated = TranscriptSegment(
                index=segment_index,
                start_ms=0,
                end_ms=2000,
                text="raw",
                polished_text=polished_text or "",
                translated_text=translated_text or "",
            )
            mk = self.current_media.media_key if self.current_media is not None else "m1"
            for cb in list(self._seg_upd_listeners):
                cb(mk, [updated])
            return updated

        def revert_segment_to_raw(self, segment_index: int) -> TranscriptSegment:
            self.calls.append(("revert_segment", segment_index))
            return TranscriptSegment(index=segment_index, start_ms=0, end_ms=2000, text="raw")

    from wield.sdk.media_types import MediaFileEntry

    media_store = MediaStore(paths.workspace / "contract_test.db")
    glossary_store = GlossaryStore(paths.workspace / "contract_test.db")
    cfg = WieldConfig(
        llm=LlmConfig(
            default_translation_provider_id="ollama-local",
            providers=[
                LlmProviderEntry(
                    provider_id="ollama-local",
                    display_name="本机 Ollama",
                    kind="ollama",
                    base_url="http://127.0.0.1:11434/v1",
                    model="qwen2.5:14b",
                )
            ],
        )
    )
    ctrl = _BilingualContractController(
        media_store=media_store,
        glossary_store=glossary_store,
        config=cfg,
        paths=paths,
    )
    ctrl._current_media = MediaFileEntry(
        media_key="m1",
        display_name="radio_ep01.mp4",
        rel_path="radio_ep01.mp4",
        ext=".mp4",
    )
    studio = SubtitleStudioModule(
        media_store=media_store,
        glossary_store=glossary_store,
        theme=theme,
        config=cfg,
        paths=paths,
        vault=vault,
        controller=ctrl,
    )
    qapp.processEvents()

    studio.right_sidebar.display_mode_changed.emit("bilingual_src_top")
    studio.right_sidebar.translate_clicked.emit()
    studio.right_sidebar.cancel_translate_clicked.emit()
    studio.right_sidebar.retry_translate_failed_clicked.emit()
    studio.right_sidebar.retranslate_segments_requested.emit((0,))
    studio.right_sidebar.revert_segment_requested.emit(0)
    studio.right_sidebar.edit_segment_requested.emit(0, "润色句", "译文句")
    qapp.processEvents()

    call_names = [name for name, _payload in ctrl.calls]
    assert "set_display_mode" in call_names
    assert "start_translation" in call_names
    assert "cancel_translation" in call_names
    assert "retry_failed" in call_names
    assert "retranslate_segments" in call_names
    assert "revert_segment" in call_names
    assert "edit_segment" in call_names
    assert studio.main_widget.subtitle_display_mode == "bilingual_src_top"
    studio.close()
    glossary_store.close()
    media_store.close()

    # 2. Verify WieldDesktopShell wires shared SecretVault, Bangumi token getter, and live gateway URL!
    shell_paths = _make_paths(tmp_path / "shell")
    shell_vault, _shell_kp = _make_vault(shell_paths)
    bgm_token = _synthetic_bangumi_token()
    shell_vault.set_secret(BANGUMI_TOKEN_SECRET_ID, bgm_token)

    shell = WieldDesktopShell(
        paths=shell_paths,
        chrome_backend=NullWindowChromeBackend(),
        auto_start_gateway=False,
        vault=shell_vault,
    )
    try:
        assert shell.vault is shell_vault
        assert shell.settings_center.llm_page is not None
        assert shell.settings_center.llm_page._vault is shell_vault
        assert shell.subtitle_studio._vault is shell_vault

        # Bangumi token getter wired into GlossaryHub reads live from shell.vault!
        getter = shell.glossary_hub.controller._access_token_getter
        assert getter is not None
        assert getter() == bgm_token

        # Gateway connected event propagates live gateway base URL into SettingsCenter & SubtitleStudio!
        disc = GatewayDiscovery(
            host="127.0.0.1",
            port=11488,
            pid=os.getpid(),
            create_time=0.0,
            instance_id="test-instance-1",
            channel=shell_paths.channel,
            launched_by="core",
        )
        shell._on_gateway_connected(disc)
        qapp.processEvents()
        assert shell.settings_center.llm_page._resolve_gateway_base_url() == "http://127.0.0.1:11488"
        assert shell.subtitle_studio._gateway_base_url == "http://127.0.0.1:11488"
    finally:
        shell.close_all()


def _gui_case_e2e_vault_l1_gateway_bilingual_translation_fts5_ui_and_export(tmp_path: Path) -> None:
    """True loopback E2E: L0 SecretVault -> real FastAPI L1 Gateway -> HttpLlmGatewayClient ->
    real SubtitleStudioController & SubtitleStudioModule -> workspace.db v3 FTS5 -> SRT/ASS export
    + Privacy Lock 403 cloud block / loopback Ollama allow!
    """
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import json
    import threading

    import uvicorn

    from wield.core.media_store import MediaStore, ScannedMediaRecord
    from wield.core.subtitle_translator import (
        HttpLlmGatewayClient,
        OfflinePrivacyLockError,
    )
    from wield.core.vault import LocalFileMasterKeyProvider
    from wield.gateway import GatewayConfig, create_gateway_app
    from wield.gateway.__main__ import bind_loopback_socket
    from wield.media.player_protocol import MockMediaPlayerBackend
    from wield.sdk.gateway_types import GATEWAY_HEALTH_PATH, GATEWAY_PRIVACY_LOCK_PATH
    from wield.sdk.glossary_types import GlossaryCategory
    from wield.sdk.llm_types import LlmChatMessage, LlmChatRequest, LlmTestRequest
    from wield.sdk.media_types import AsrEngineKind, TranscriptStatus
    from wield.tools.settings_center.llm_page import LlmSettingsPage
    from wield.tools.subtitle_studio.module import SubtitleStudioModule
    from wield.ui_kit.theme import WieldTheme

    qapp = _create_offscreen_qapp()
    paths = _make_paths(tmp_path / "e2e")
    secret_key = _synthetic_api_key("e2e-loopback")

    # 1. Local file master key provider + real AES-256-GCM SecretVault writing vault.enc on disk
    local_kp = LocalFileMasterKeyProvider(paths.secrets)
    vault = SecretVault(paths.secrets, channel=paths.channel, key_provider=local_kp)
    vault.set_secret("llm:stub-openai", secret_key)
    assert (paths.secrets / "vault.enc").is_file()

    # 2. Local stub OpenAI / Ollama HTTP server recording every received request & Authorization header
    recorded_requests: list[dict[str, Any]] = []

    class _StubLlmHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            auth = self.headers.get("Authorization", "")
            recorded_requests.append({"method": "GET", "path": self.path, "auth": auth})
            if self.path.endswith("/models"):
                payload = {"object": "list", "data": [{"id": "stub-jp-translator-v1"}, {"id": "qwen2.5:14b"}]}
                body = json.dumps(payload).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw_body = self.rfile.read(length).decode("utf-8")
            parsed = json.loads(raw_body)
            auth = self.headers.get("Authorization", "")
            recorded_requests.append({"method": "POST", "path": self.path, "auth": auth, "body": parsed})

            msgs = parsed.get("messages", [])
            sys_prompt = str(msgs[0].get("content", "")) if msgs else ""
            is_polish = '"polished"' in sys_prompt
            if is_polish:
                content = json.dumps(
                    {
                        "items": [
                            {"id": 0, "polished": "おはようございます、青山吉能です！"},
                            {"id": 1, "polished": "今日はぼっち・ざ・ろっく！ラジオ特別回です。"},
                        ]
                    },
                    ensure_ascii=False,
                )
            else:
                content = json.dumps(
                    {
                        "items": [
                            {"id": 0, "translated": "大家早上好，我是青山吉能！"},
                            {"id": 1, "translated": "今天是《孤独摇滚！》广播特别回。"},
                        ]
                    },
                    ensure_ascii=False,
                )

            reply = {
                "id": "chatcmpl-e2e-1",
                "object": "chat.completion",
                "model": parsed.get("model", "stub-jp-translator-v1"),
                "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 120, "completion_tokens": 48, "total_tokens": 168},
            }
            out = json.dumps(reply, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    stub_server = ThreadingHTTPServer(("127.0.0.1", 0), _StubLlmHandler)
    stub_port = int(stub_server.server_address[1])
    stub_base_url = f"http://127.0.0.1:{stub_port}/v1"
    stub_thread = threading.Thread(target=stub_server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    stub_thread.start()

    # 3. Real FastAPI L1 Gateway over real 127.0.0.1:0 loopback socket reading real vault.enc!
    gw_sock, gw_port = bind_loopback_socket("127.0.0.1", 0)
    gw_url = f"http://127.0.0.1:{gw_port}"
    gw_app = create_gateway_app(
        GatewayConfig(
            host="127.0.0.1",
            port=gw_port,
            channel=paths.channel,
            privacy_lock=False,
            secrets_dir=paths.secrets,
            config_file=config_path_for(paths),
        )
    )
    uv_cfg = uvicorn.Config(gw_app, host="127.0.0.1", port=gw_port, log_level="error", lifespan="on")
    uv_server = uvicorn.Server(uv_cfg)
    uv_server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    gw_thread = threading.Thread(target=uv_server.run, kwargs={"sockets": [gw_sock]}, daemon=True)
    gw_thread.start()

    # Wait for L1 /healthz ready
    ready = False
    deadline = time.monotonic() + 8.0
    with httpx.Client(trust_env=False, timeout=1.0) as probe_client:
        while time.monotonic() < deadline:
            try:
                r = probe_client.get(f"{gw_url}{GATEWAY_HEALTH_PATH}")
                if r.status_code == 200:
                    ready = True
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.05)
    assert ready, "Real FastAPI L1 gateway failed to bind and respond on /healthz"

    media_store = MediaStore(paths.workspace / "workspace.db")
    glossary_store = GlossaryStore(paths.workspace / "workspace.db")
    studio: SubtitleStudioModule | None = None
    llm_page: LlmSettingsPage | None = None
    try:
        # 4. Seed real media file + raw Japanese ASR segments + bound GlossaryStore (角色↔声优 note)
        media_dir = tmp_path / "recordings"
        media_dir.mkdir(parents=True, exist_ok=True)
        vid = media_dir / "btr_radio_ep01.mp4"
        vid.write_bytes(b"\x00\x00\x00\x18ftypmp42")
        media_store.register_library_root(media_dir, label="声优电台")
        media_store.sync_scanned_records(
            media_dir,
            [
                ScannedMediaRecord(
                    abs_path=str(vid),
                    rel_path="btr_radio_ep01.mp4",
                    display_name="btr_radio_ep01.mp4",
                    ext=".mp4",
                    size_bytes=vid.stat().st_size,
                    mtime_ns=vid.stat().st_mtime_ns,
                    duration_ms=10_000,
                )
            ],
        )
        entries = media_store.query_media_files()
        assert len(entries) == 1
        media_key = entries[0].media_key
        media_store.begin_transcription(media_key, AsrEngineKind.QWEN3_ASR_TORCH, "qwen3-asr-1.7b-hf")
        media_store.append_segments(
            media_key,
            [
                TranscriptSegment(
                    index=0, start_ms=0, end_ms=4000, text="おはよう ございます 青山よしの です", language="ja"
                ),
                TranscriptSegment(
                    index=1,
                    start_ms=4200,
                    end_ms=9000,
                    text="きょうは ぼっちざろっく ラジオ とくべつかい",
                    language="ja",
                ),
            ],
        )
        media_store.finish_transcription(media_key, TranscriptStatus.COMPLETED, duration_ms=10_000)

        gset = glossary_store.create_glossary("孤独摇滚！声优电台", source_language="ja", target_language="zh-CN")
        glossary_store.add_entry(
            gset.glossary_id,
            source_term="後藤ひとり",
            target_term="后藤一里",
            category=GlossaryCategory.CHARACTER,
            aliases=("ぼっちちゃん", "小孤独"),
            notes="CV：青山吉能（角色↔声优）",
        )
        glossary_store.add_entry(
            gset.glossary_id,
            source_term="青山吉能",
            target_term="青山吉能",
            category=GlossaryCategory.SEIYUU,
            aliases=("よっぴー",),
            notes="配音角色：後藤ひとり",
        )
        glossary_store.bind_glossary("media", media_key, gset.glossary_id)

        # 5. Save LLM config referencing secret_id ONLY (zero plaintext key in config.toml!)
        cfg_mgr = ConfigManager(config_path_for(paths))
        cfg = WieldConfig(
            llm=LlmConfig(
                default_translation_provider_id="stub-openai",
                batch_size=10,
                context_window=2,
                translation_mode="polish_and_translate",
                prompt_style="anime_radio",
                providers=[
                    LlmProviderEntry(
                        provider_id="stub-openai",
                        display_name="E2E OpenAI 兼容",
                        kind="openai_compat",
                        base_url=stub_base_url,
                        model="stub-jp-translator-v1",
                        secret_id="llm:stub-openai",
                        enabled=True,
                    ),
                    LlmProviderEntry(
                        provider_id="stub-ollama",
                        display_name="E2E 本机 Ollama",
                        kind="ollama",
                        base_url=stub_base_url,
                        model="qwen2.5:14b",
                        secret_id="",
                        enabled=True,
                    ),
                ],
            )
        )
        cfg_mgr.save(cfg)
        assert secret_key not in cfg_mgr.path.read_text(encoding="utf-8")

        # 6. Verify LlmSettingsPage -> live L1 POST /internal/llm/test reads vault.enc & discovers models
        theme = WieldTheme(mode="light", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
        theme.apply_to_application(qapp)
        llm_page = LlmSettingsPage(paths=paths, theme=theme, vault=vault)
        llm_page.set_gateway_base_url(gw_url)
        llm_page.load_from_config(cfg)
        assert llm_page.start_connection_test() is True
        test_deadline = time.monotonic() + 5.0
        while llm_page._test_busy and time.monotonic() < test_deadline:
            qapp.processEvents()
            time.sleep(0.02)
        qapp.processEvents()
        assert "连通正常" in llm_page.test_result_label.text()
        assert secret_key not in llm_page.test_result_label.text()
        get_reqs = [r for r in recorded_requests if r["method"] == "GET"]
        assert any(r["auth"] == f"Bearer {secret_key}" for r in get_reqs)

        # 7. Real SubtitleStudioModule + real SubtitleStudioController + real HttpLlmGatewayClient!
        studio = SubtitleStudioModule(
            media_store=media_store,
            glossary_store=glossary_store,
            theme=theme,
            config=cfg,
            config_manager=cfg_mgr,
            paths=paths,
            player=MockMediaPlayerBackend(default_duration_ms=10_000),
            gateway_base_url=gw_url,
            vault=vault,
        )
        assert isinstance(studio.controller.llm_client, HttpLlmGatewayClient)
        opened = studio.open_media(media_key, autoplay=False)
        assert opened is not None
        qapp.processEvents()
        studio.controller.seek_ms(500)
        qapp.processEvents()

        # Trigger real 2-stage translation via UI signal!
        studio.right_sidebar.translate_clicked.emit()
        assert studio.controller.wait_for_translation(timeout_sec=10.0) is True
        for _ in range(10):
            qapp.processEvents()
            time.sleep(0.01)

        # Verify L1 gateway injected Authorization from vault.enc AND glossary 角色↔声优 prompt arrived!
        post_reqs = [r for r in recorded_requests if r["method"] == "POST"]
        assert len(post_reqs) == 2
        assert all(r["auth"] == f"Bearer {secret_key}" for r in post_reqs)
        combined_prompts = "\n".join(str(r["body"]["messages"][0]["content"]) for r in post_reqs)
        assert "青山吉能" in combined_prompts and "後藤ひとり" in combined_prompts

        # Verify workspace.db v3 bilingual persistence + bilingual FTS5 search (both JP & ZH)!
        db_segs = media_store.get_segments(media_key)
        assert len(db_segs) == 2
        assert db_segs[0].polished_text == "おはようございます、青山吉能です！"
        assert db_segs[0].translated_text == "大家早上好，我是青山吉能！"
        assert db_segs[1].translated_text == "今天是《孤独摇滚！》广播特别回。"

        zh_hits = media_store.search_subtitles("孤独摇滚")
        assert len(zh_hits) == 1
        assert zh_hits[0].segment_index == 1
        assert zh_hits[0].translated_text == "今天是《孤独摇滚！》广播特别回。"
        jp_hits = media_store.search_subtitles("ぼっち・ざ・ろっく")
        assert len(jp_hits) == 1
        assert jp_hits[0].polished_text == "今日はぼっち・ざ・ろっく！ラジオ特別回です。"

        # Verify UI right-sidebar timeline cards AND player GB bilingual overlay updated automatically!
        ui_seg0 = studio.right_sidebar.subtitle_model.segment_at_row(0)
        assert ui_seg0 is not None
        assert ui_seg0.translated_text == "大家早上好，我是青山吉能！"
        gb_layout = studio.main_widget.active_gb_subtitle_layout
        assert gb_layout.is_bilingual is True
        assert "".join(gb_layout.lines) == "大家早上好，我是青山吉能！"
        assert "".join(gb_layout.secondary_lines) == "おはようございます、青山吉能です！"

        # Verify real bilingual SRT & ASS export to disk
        srt_path = studio.export_subtitles(
            fmt="bilingual_srt_tgt_top",
            output_path=tmp_path / "e2e_bilingual.srt",
        )
        srt_text = srt_path.read_text(encoding="utf-8")
        assert "大家早上好，我是青山吉能！\nおはようございます、青山吉能です！" in srt_text

        ass_path = studio.export_subtitles(
            fmt="bilingual_ass_tgt_top",
            output_path=tmp_path / "e2e_bilingual.ass",
        )
        ass_text = ass_path.read_text(encoding="utf-8")
        assert "Style: Primary," in ass_text and "Style: Secondary," in ass_text
        assert "今天是《孤独摇滚！》广播特别回。" in ass_text

        # 8. Enable live Privacy Lock on L1 Gateway: cloud blocked (403), loopback Ollama succeeds!
        with httpx.Client(trust_env=False, timeout=2.0) as lock_client:
            lock_resp = lock_client.post(
                f"{gw_url}{GATEWAY_PRIVACY_LOCK_PATH}",
                json={"enabled": True, "reason": "e2e_test"},
            )
            assert lock_resp.status_code == 200
            assert lock_resp.json()["enabled"] is True

        gw_http_client = HttpLlmGatewayClient(base_url=gw_url)
        try:
            with pytest.raises(OfflinePrivacyLockError) as exc_info:
                gw_http_client.test_connection(
                    LlmTestRequest(
                        base_url="https://api.openai.com/v1",
                        kind="openai_compat",
                        provider_id="cloud-blocked",
                        secret_id="llm:stub-openai",
                    )
                )
            assert exc_info.value.status_code == 403
            assert exc_info.value.error_code == "offline_privacy_lock_active"

            with pytest.raises(OfflinePrivacyLockError):
                gw_http_client.chat(
                    LlmChatRequest(
                        base_url="https://api.openai.com/v1",
                        model="gpt-4o-mini",
                        messages=(LlmChatMessage(role="user", content="hello"),),
                        provider_id="cloud-blocked",
                        secret_id="llm:stub-openai",
                    )
                )

            # Loopback Ollama (empty secret_id, zero Authorization header!) still succeeds under Privacy Lock!
            before_count = len(recorded_requests)
            ollama_resp = gw_http_client.chat(
                LlmChatRequest(
                    base_url=stub_base_url,
                    model="qwen2.5:14b",
                    kind="ollama",
                    provider_id="stub-ollama",
                    secret_id="",
                    messages=(
                        LlmChatMessage(role="system", content='Return {"items":[{"id":0,"translated":"..."}]}'),
                        LlmChatMessage(role="user", content="hi"),
                    ),
                )
            )
            assert "大家早上好" in ollama_resp.content
            assert recorded_requests[before_count]["auth"] == ""
        finally:
            gw_http_client.close()

        # Verify closing SubtitleStudioModule also closes its owned HttpLlmGatewayClient cleanly!
        owned_client = studio.controller.llm_client
        assert isinstance(owned_client, HttpLlmGatewayClient)
        studio.close()
        studio = None
        assert owned_client._closed is True
    finally:
        if llm_page is not None:
            llm_page.close()
            llm_page.deleteLater()
        if studio is not None:
            studio.close()
        glossary_store.close()
        media_store.close()
        uv_server.should_exit = True
        gw_thread.join(timeout=4.0)
        stub_server.shutdown()
        stub_server.server_close()
        stub_thread.join(timeout=2.0)


def _gui_case_review_regressions_vault_orphan_test_race_and_media_retry_scope(tmp_path: Path) -> None:
    """GUI regression coverage for review findings:
    - P0 #1: Never auto-bind orphaned vault secrets on preset re-add; purge deleted provider secrets on Save.
    - P1 #2: Invalidate in-flight connection test & clear stale model_combo items on provider switch.
    - P1 #5: Scope failed-batch retry banner strictly to each media_key across switches & transcript clear.
    """
    import threading

    from wield.core.media_store import MediaStore, ScannedMediaRecord
    from wield.core.subtitle_translator import LlmGatewayError
    from wield.media.player_protocol import MockMediaPlayerBackend
    from wield.sdk.llm_types import LlmChatRequest, LlmChatResponse
    from wield.sdk.media_types import AsrEngineKind, TranscriptStatus
    from wield.tools.settings_center import SettingsCenterModule
    from wield.tools.subtitle_studio.module import SubtitleStudioModule
    from wield.ui_kit.theme import WieldTheme

    qapp = _create_offscreen_qapp()
    paths = _make_paths(tmp_path / "regressions")
    vault, _kp = _make_vault(paths)
    theme = WieldTheme(mode="dark", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
    theme.apply_to_application(qapp)

    # ------------------------------------------------------------------
    # P0 #1 + P1 #2: Orphaned secret isolation, delete-on-save purge, & in-flight test race
    # ------------------------------------------------------------------
    orphan_secret = _synthetic_api_key("orphan")
    vault.set_secret("llm:openai-compat", orphan_secret)

    seen_reqs: list[LlmTestRequest] = []
    gate_started = threading.Event()
    gate_release = threading.Event()
    slow_mode = {"enabled": False}

    def _gated_llm_test(req: LlmTestRequest) -> LlmTestResponse:
        seen_reqs.append(req)
        if slow_mode["enabled"]:
            gate_started.set()
            gate_release.wait(timeout=3.0)
            return LlmTestResponse(
                ok=True,
                message="Cloud OK",
                available_models=("cloud-model-1", "cloud-model-2"),
                latency_ms=30,
                status_code=200,
                is_local_loopback=False,
            )
        return LlmTestResponse(
            ok=True,
            message="Fast OK",
            available_models=("fast-model-a", "fast-model-b"),
            latency_ms=5,
            status_code=200,
            is_local_loopback=False,
        )

    settings = SettingsCenterModule(
        paths=paths,
        theme=theme,
        vault=vault,
        llm_test_handler=_gated_llm_test,
    )
    try:
        settings.select_category("llm")
        settings.panel.resize(980, 760)
        settings.panel.show()
        qapp.processEvents()
        page = settings.llm_page
        assert page is not None

        # 1. Pre-existing orphaned `llm:openai-compat` MUST NOT be auto-bound on adding preset!
        page.preset_buttons["openai-compat"].click()
        qapp.processEvents()
        draft0 = page._current_draft()
        assert draft0 is not None
        assert draft0.provider_id == "openai-compat"
        assert draft0.secret_id == ""
        assert "未配置密钥" in page.api_key_status_label.text()

        # Starting connection test with empty key sends secret_id == "" (never exfiltrates orphan_secret!).
        page.base_url_input.setText("https://untrusted.example.test/v1")
        page.test_connection_button.click()
        _wait_until(qapp, lambda: page.test_connection_button.isEnabled())
        assert len(seen_reqs) == 1
        assert seen_reqs[0].secret_id == ""
        assert seen_reqs[0].api_key_override == ""

        # 2. Save explicit key -> Save Settings -> Delete provider -> Cancel-safe before Save -> Purged on Save!
        fresh_secret = _synthetic_api_key("fresh")
        page.api_key_input.setText(fresh_secret)
        page.save_api_key_button.click()
        qapp.processEvents()
        assert vault.get_secret("llm:openai-compat") == fresh_secret
        assert settings.panel.save_settings() is True

        page.delete_provider_button.click()
        qapp.processEvents()
        # Before clicking Save Settings, secret is not yet purged so user could still cancel/reload.
        assert vault.get_secret("llm:openai-compat") == fresh_secret
        assert settings.panel.save_settings() is True
        # After Save Settings, deleted provider's secret MUST be purged from vault.enc!
        assert vault.get_secret("llm:openai-compat") is None

        # 3. P1 #2: Add Provider A (cloud) + Provider B (local); switch during slow test on A -> zero pollution!
        page.add_provider_button.click()
        page.base_url_input.setText("https://api.example.test/v1")
        page.model_combo.setEditText("cloud-initial")
        page.add_local_provider_button.click()
        page.model_combo.setEditText("qwen2.5:14b")
        qapp.processEvents()

        # Select Provider A (row 0) and start gated slow test
        page.provider_list.setCurrentRow(0)
        qapp.processEvents()
        assert page.model_combo.currentText() == "cloud-initial"
        slow_mode["enabled"] = True
        page.test_connection_button.click()
        assert gate_started.wait(timeout=2.0) is True
        assert page.test_connection_button.isEnabled() is False

        # Switch to Provider B (row 1) while Provider A's test is still in flight
        page.provider_list.setCurrentRow(1)
        qapp.processEvents()
        assert page.test_connection_button.isEnabled() is True
        combo_items_b = [page.model_combo.itemText(i) for i in range(page.model_combo.count())]
        assert combo_items_b == ["qwen2.5:14b"]

        # Release Provider A's slow worker and drain queued Qt signals
        gate_release.set()
        for _ in range(10):
            qapp.processEvents()
            time.sleep(0.015)

        combo_items_b_after = [page.model_combo.itemText(i) for i in range(page.model_combo.count())]
        assert combo_items_b_after == ["qwen2.5:14b"]
        assert page.model_combo.currentText() == "qwen2.5:14b"
        assert page.test_result_label.text() == ""
        draft_b = page._current_draft()
        assert draft_b is not None and draft_b.provider_id == "local-openai"
        assert draft_b.model == "qwen2.5:14b"
    finally:
        gate_release.set()
        settings.panel.close()
        settings.panel.deleteLater()

    # ------------------------------------------------------------------
    # P1 #5 GUI: Failed-batch retry banner scoped strictly per media_key
    # ------------------------------------------------------------------
    media_store = MediaStore(paths.workspace / "retry_scope.db")
    glossary_store = GlossaryStore(paths.workspace / "retry_scope.db")
    studio: SubtitleStudioModule | None = None
    try:
        rec_dir = tmp_path / "rec_scope"
        rec_dir.mkdir(parents=True, exist_ok=True)
        vid_a = rec_dir / "ep_a.mp4"
        vid_b = rec_dir / "ep_b.mp4"
        vid_a.write_bytes(b"\x00\x00\x00\x18ftypmp42")
        vid_b.write_bytes(b"\x00\x00\x00\x18ftypmp42")
        media_store.register_library_root(rec_dir, label="测试目录")
        media_store.sync_scanned_records(
            rec_dir,
            [
                ScannedMediaRecord(
                    abs_path=str(vid_a),
                    rel_path="ep_a.mp4",
                    display_name="ep_a.mp4",
                    ext=".mp4",
                    size_bytes=vid_a.stat().st_size,
                    mtime_ns=vid_a.stat().st_mtime_ns,
                    duration_ms=10_000,
                ),
                ScannedMediaRecord(
                    abs_path=str(vid_b),
                    rel_path="ep_b.mp4",
                    display_name="ep_b.mp4",
                    ext=".mp4",
                    size_bytes=vid_b.stat().st_size,
                    mtime_ns=vid_b.stat().st_mtime_ns,
                    duration_ms=6_000,
                ),
            ],
        )
        by_name = {e.display_name: e.media_key for e in media_store.query_media_files()}
        media_a = by_name["ep_a.mp4"]
        media_b = by_name["ep_b.mp4"]

        for mk, n_segs in ((media_a, 4), (media_b, 2)):
            media_store.begin_transcription(mk, AsrEngineKind.QWEN3_ASR_TORCH, "qwen3-asr-1.7b-hf")
            media_store.append_segments(
                mk,
                [
                    TranscriptSegment(
                        index=i, start_ms=i * 1500, end_ms=(i + 1) * 1500, text=f"セリフ{i}", language="ja"
                    )
                    for i in range(n_segs)
                ],
            )
            media_store.finish_transcription(mk, TranscriptStatus.COMPLETED, duration_ms=n_segs * 1500)

        import json as _json

        chat_calls: list[list[int]] = []

        class _PartialFailClient:
            def chat(self, request: LlmChatRequest) -> LlmChatResponse:
                user_msg = request.messages[-1].content
                start = user_msg.index("{")
                end = user_msg.rindex("}") + 1
                payload = _json.loads(user_msg[start:end])
                ids = [int(c["id"]) for c in payload["cues"]]
                chat_calls.append(ids)
                if 2 in ids:
                    raise LlmGatewayError("batch 1 forced failure", status_code=502, error_code="upstream_error")
                items = [{"id": i, "translated": f"译文{i}"} for i in ids]
                return LlmChatResponse(content=_json.dumps({"items": items}, ensure_ascii=False))

            def test_connection(self, request: LlmTestRequest) -> LlmTestResponse:
                del request
                return LlmTestResponse(ok=True)

            def close(self) -> None:
                return None

        cfg = WieldConfig(
            llm=LlmConfig(
                default_translation_provider_id="ollama-local",
                batch_size=2,
                context_window=1,
                translation_mode="translate_only",
                providers=[
                    LlmProviderEntry(
                        provider_id="ollama-local",
                        display_name="本机 Ollama",
                        kind="ollama",
                        base_url="http://127.0.0.1:11434/v1",
                        model="qwen2.5:14b",
                    )
                ],
            )
        )
        studio = SubtitleStudioModule(
            media_store=media_store,
            glossary_store=glossary_store,
            theme=theme,
            config=cfg,
            paths=paths,
            player=MockMediaPlayerBackend(default_duration_ms=10_000),
            vault=vault,
        )
        studio.controller.set_llm_client(_PartialFailClient(), owned=False)
        studio.right_sidebar.show()
        qapp.processEvents()

        # Media A fails batch 1 -> retry button visible on Media A
        assert studio.open_media(media_a, autoplay=False) is not None
        qapp.processEvents()
        studio.right_sidebar.translate_clicked.emit()
        assert studio.controller.wait_for_translation(timeout_sec=5.0) is True
        for _ in range(6):
            qapp.processEvents()
            time.sleep(0.01)
        assert studio.right_sidebar.translate_retry_button.isVisibleTo(studio.right_sidebar) is True

        # Switch to Media B -> retry button & progress box MUST hide, and retry click MUST NOT retry Media A!
        assert studio.open_media(media_b, autoplay=False) is not None
        qapp.processEvents()
        assert studio.right_sidebar.translate_retry_button.isVisibleTo(studio.right_sidebar) is False
        assert studio.right_sidebar.translation_progress_box.isVisibleTo(studio.right_sidebar) is False
        calls_before = len(chat_calls)
        studio.right_sidebar.retry_translate_failed_clicked.emit()
        qapp.processEvents()
        assert len(chat_calls) == calls_before

        # Switch back to Media A -> retry button reappears; clear transcript -> hides cleanly!
        assert studio.open_media(media_a, autoplay=False) is not None
        qapp.processEvents()
        assert studio.right_sidebar.translate_retry_button.isVisibleTo(studio.right_sidebar) is True
        assert studio.controller.clear_media_transcript(media_a) > 0
        qapp.processEvents()
        assert studio.right_sidebar.translate_retry_button.isVisibleTo(studio.right_sidebar) is False
    finally:
        if studio is not None:
            studio.close()
        glossary_store.close()
        media_store.close()


@pytest.mark.gui
def test_gui_llm_settings_page_crud_vault_test_and_audit(tmp_path: Path) -> None:
    _exec_gui_case_in_subprocess("_gui_case_llm_settings_page_crud_vault_test_and_audit", tmp_path)


@pytest.mark.gui
def test_gui_llm_settings_vault_corruption_and_missing_key_recovery(tmp_path: Path) -> None:
    _exec_gui_case_in_subprocess("_gui_case_llm_settings_vault_corruption_and_missing_key_recovery", tmp_path)


@pytest.mark.gui
def test_gui_subtitle_studio_bilingual_widgets_and_compact_layout(tmp_path: Path) -> None:
    _exec_gui_case_in_subprocess("_gui_case_subtitle_studio_bilingual_widgets_and_compact_layout", tmp_path)


@pytest.mark.gui
def test_gui_module_wiring_and_app_shell_vault_integration(tmp_path: Path) -> None:
    _exec_gui_case_in_subprocess("_gui_case_module_wiring_and_app_shell_vault_integration", tmp_path)


@pytest.mark.gui
def test_gui_e2e_vault_l1_gateway_bilingual_translation_fts5_ui_and_export(tmp_path: Path) -> None:
    _exec_gui_case_in_subprocess("_gui_case_e2e_vault_l1_gateway_bilingual_translation_fts5_ui_and_export", tmp_path)


@pytest.mark.gui
def test_gui_review_regressions_vault_orphan_test_race_and_media_retry_scope(tmp_path: Path) -> None:
    _exec_gui_case_in_subprocess("_gui_case_review_regressions_vault_orphan_test_race_and_media_retry_scope", tmp_path)
