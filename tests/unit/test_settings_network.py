"""Unit & offscreen GUI tests for Settings Center Network & Proxy page and dynamic ASR selector (Issues #44, #46).

Pure-Python checks have zero top-level `PySide6` imports so headless Linux CI runs them without
`libEGL.so.1`. `@pytest.mark.gui` tests execute real offscreen Qt widgets in an isolated child
process (100% executed on Windows; skipped on Linux only if `libEGL.so.1` / `libGL.so.1` is absent).
"""

from __future__ import annotations

import ast
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import cast

import httpx
import pytest

from wield.core.config import (
    ConfigManager,
    CustomAsrModelEntry,
    NetworkConfig,
    WieldConfig,
    config_path_for,
    load_config,
)
from wield.core.paths import WieldPaths, resolve_paths
from wield.media.asset_catalog import MANAGED_ASSETS
from wield.media.network import SystemProxyInfo
from wield.platform import NullWindowChromeBackend
from wield.sdk.model_types import AssetKind
from wield.tools.settings_center import (
    PROXY_MODE_OPTIONS,
    SETTINGS_CATEGORIES,
    apply_settings_update,
    default_model_id_for_engine,
    engine_matches_model_id,
    list_asr_model_options,
    load_legal_documents,
    parse_proxy_mode,
    parse_settings_category,
    resolve_connectivity_probe_url,
    resolve_engine_for_model_id,
    validate_proxy_url_input,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
HEX_COLOR_RE = re.compile(r"#[0-9A-Fa-f]{6}\b")
_SKIP_NO_EGL_EXIT_CODE = 77


def _make_paths(tmp_path: Path) -> WieldPaths:
    env: dict[str, str] = {"WIELD_HOME": str(tmp_path / "wield_home")}
    paths = resolve_paths(channel="wield-dev-test", env=env, source_run=False)
    paths.ensure_dirs()
    return paths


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
        "spec = importlib.util.spec_from_file_location('_wield_settings_network_gui_child', sys.argv[1])\n"
        "assert spec is not None and spec.loader is not None\n"
        "mod = importlib.util.module_from_spec(spec)\n"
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
# 1. Pure-Python Compliance, Category, Proxy & Dynamic ASR Tests (Linux-Safe)
# =============================================================================


def test_settings_center_six_categories_zero_pyside6_zero_hex_and_zero_cross_tool_imports() -> None:
    assert [(cid, label) for cid, label, _sub in SETTINGS_CATEGORIES] == [
        ("appearance", "外观与界面"),
        ("storage", "存储与路径"),
        ("network", "网络与代理"),
        ("sources", "下载源与工具"),
        ("asr", "语音识别（ASR）"),
        ("about", "关于与许可"),
    ]
    for cid, _label, _sub in SETTINGS_CATEGORIES:
        assert parse_settings_category(cid) == cid
    with pytest.raises(KeyError):
        parse_settings_category("unknown_tab")

    assert [mode for mode, _label in PROXY_MODE_OPTIONS] == ["system", "direct", "custom"]
    assert parse_proxy_mode("system") == "system"
    assert parse_proxy_mode("direct") == "direct"
    assert parse_proxy_mode("custom") == "custom"
    with pytest.raises(ValueError):
        parse_proxy_mode("auto")

    settings_dir = REPO_ROOT / "packages" / "wield-app" / "src" / "wield" / "tools" / "settings_center"
    assert settings_dir.is_dir()

    for py_file in sorted(settings_dir.glob("*.py")):
        source = py_file.read_text(encoding="utf-8")
        assert HEX_COLOR_RE.findall(source) == [], f"Hardcoded hex color found in {py_file.name}"

        tree = ast.parse(source, filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".")[0].lower()
                    assert root not in {"ctypes", "winreg"}, f"Direct {root} import in {py_file.name}"
                    assert not alias.name.startswith("wield.tools.model_hub")
                    assert not alias.name.startswith("wield.tools.subtitle_studio")
            elif isinstance(node, ast.ImportFrom) and node.module:
                root = node.module.split(".")[0].lower()
                assert root not in {"ctypes", "winreg"}, f"Direct {root} import in {py_file.name}"
                assert not node.module.startswith("wield.tools.model_hub")
                assert not node.module.startswith("wield.tools.subtitle_studio")

    # settings_center/__init__.py MUST remain strictly free of PySide6 imports.
    init_tree = ast.parse((settings_dir / "__init__.py").read_text(encoding="utf-8"))
    for node in ast.walk(init_tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0].lower() != "pyside6"
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0].lower() != "pyside6"


def test_pure_python_network_proxy_validation_and_dynamic_asr_options(tmp_path: Path) -> None:
    # Valid proxy URLs
    for url in (
        "http://127.0.0.1:8080",
        "https://proxy.example.test:8443",
        "socks5://127.0.0.1:1080",
        "socks5h://127.0.0.1:1080",
    ):
        norm, err = validate_proxy_url_input(url, required=True)
        assert norm == url
        assert err is None

    # Empty is allowed when not required, rejected when required (custom mode)
    assert validate_proxy_url_input("", required=False) == ("", None)
    _, empty_err = validate_proxy_url_input("", required=True)
    assert empty_err is not None and "手动代理模式" in empty_err

    # Invalid schemes & embedded credentials rejected with clear Chinese messages
    _, scheme_err = validate_proxy_url_input("ftp://127.0.0.1:8080", required=True)
    assert scheme_err is not None and "协议" in scheme_err

    cred_url = "http://" + "demo_user" + ":" + "demo_pass" + "@127.0.0.1:8080"
    _, cred_err = validate_proxy_url_input(cred_url, required=True)
    assert cred_err is not None and "账号密码" in cred_err

    assert resolve_connectivity_probe_url("") == "https://huggingface.co"
    assert resolve_connectivity_probe_url("http://127.0.0.1:8080/") == "http://127.0.0.1:8080"

    # Dynamic ASR options list all 8 selectable curated models (including Qwen3-ASR-1.7B, excluding companion aligner)
    curated_asr_ids = [spec.asset_id for spec in MANAGED_ASSETS if spec.kind == AssetKind.ASR_MODEL]
    assert len(curated_asr_ids) == 9
    assert "qwen3-asr-1.7b-hf" in curated_asr_ids
    assert "qwen3-forced-aligner-0.6b-hf" in curated_asr_ids
    base_options = list_asr_model_options(WieldConfig())
    base_ids = [opt.model_id for opt in base_options]
    assert len(base_options) == 8
    assert "qwen3-asr-1.7b-hf" in base_ids
    assert "qwen3-forced-aligner-0.6b-hf" not in base_ids
    qwen3_17b_opt = next(opt for opt in base_options if opt.model_id == "qwen3-asr-1.7b-hf")
    assert qwen3_17b_opt.engine == "qwen3_asr_torch"
    assert qwen3_17b_opt.label == "Qwen3-ASR-1.7B (PyTorch CUDA 旗舰)"

    custom_entry = CustomAsrModelEntry(
        asset_id="hf-rumble-2-flash",
        display_name="Rumble 2 Flash INT8",
        hf_repo_id="csukuangfj/sherpa-onnx-rumble-2-flash-int8-2026-12-04",
        engine="qwen3_asr",
        license_spdx="Apache-2.0",
        size_bytes=658_221_754,
    )
    custom_torch_entry = CustomAsrModelEntry(
        asset_id="hf-qwen--qwen3-asr-0.6b-hf",
        display_name="Qwen3-ASR-0.6B-hf",
        hf_repo_id="Qwen/Qwen3-ASR-0.6B-hf",
        engine="qwen3_asr_torch",
        license_spdx="Apache-2.0",
        size_bytes=1_576_363_223,
    )
    custom_aligner_entry = CustomAsrModelEntry(
        asset_id="hf-qwen--custom-aligner-hf",
        display_name="Custom Aligner HF",
        hf_repo_id="Qwen/Custom-ForcedAligner-hf",
        engine="qwen3_forced_aligner",
        license_spdx="Apache-2.0",
        size_bytes=1_847_225_867,
    )
    cfg_with_custom = WieldConfig(custom_asr_models=[custom_entry, custom_torch_entry, custom_aligner_entry])
    all_options = list_asr_model_options(cfg_with_custom)
    assert len(all_options) == len(base_options) + 2
    assert "hf-qwen--custom-aligner-hf" not in [opt.model_id for opt in all_options]
    assert all_options[-2].model_id == "hf-rumble-2-flash"
    assert all_options[-2].engine == "qwen3_asr"
    assert all_options[-2].is_custom is True
    assert all_options[-1].model_id == "hf-qwen--qwen3-asr-0.6b-hf"
    assert all_options[-1].engine == "qwen3_asr_torch"
    assert all_options[-1].is_custom is True

    assert resolve_engine_for_model_id("firered-asr2-ctc-int8") == "firered_asr2_ctc"
    assert resolve_engine_for_model_id("qwen3-asr-1.7b-hf") == "qwen3_asr_torch"
    assert resolve_engine_for_model_id("qwen3-forced-aligner-0.6b-hf") is None
    assert resolve_engine_for_model_id("hf-rumble-2-flash", custom_models=[custom_entry]) == "qwen3_asr"
    assert engine_matches_model_id("qwen3_asr", "hf-rumble-2-flash", custom_models=[custom_entry]) is True
    assert default_model_id_for_engine("firered_asr2_ctc") == "firered-asr2-ctc-int8"
    assert default_model_id_for_engine("qwen3_asr_torch") == "qwen3-asr-1.7b-hf"

    # Atomic config persistence for network & custom ASR model (preserves comments, rejects creds)
    paths = _make_paths(tmp_path)
    cfg_path = config_path_for(paths)
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text('# keep my network note\ntheme = "dark"\n', encoding="utf-8")
    mgr = ConfigManager(cfg_path)
    mgr.update(lambda c: setattr(c, "custom_asr_models", [custom_entry]) or c)

    saved = apply_settings_update(
        mgr,
        network_proxy_mode="custom",
        network_proxy_url="socks5://127.0.0.1:1080",
        network_no_proxy=".corp.local, 10.0.0.0/8",
        asr_model_id="hf-rumble-2-flash",
        asr_use_forced_aligner=False,
    )
    assert saved.network == NetworkConfig(
        proxy_mode="custom",
        proxy_url="socks5://127.0.0.1:1080",
        no_proxy=".corp.local, 10.0.0.0/8",
    )
    assert saved.asr.default_model_id == "hf-rumble-2-flash"
    assert saved.asr.default_engine == "qwen3_asr"
    assert saved.asr.use_forced_aligner is False
    raw_toml = cfg_path.read_text(encoding="utf-8")
    assert "# keep my network note" in raw_toml

    with pytest.raises(ValueError, match="配套对齐模型"):
        apply_settings_update(mgr, asr_model_id="qwen3-forced-aligner-0.6b-hf")

    with pytest.raises(ValueError, match="账号密码"):
        apply_settings_update(mgr, network_proxy_mode="custom", network_proxy_url=cred_url)
    # Credentials must NEVER be written to config.toml!
    assert "demo_pass" not in cfg_path.read_text(encoding="utf-8")


# =============================================================================
# 2. Isolated Offscreen Qt GUI Tests (`@pytest.mark.gui`, 100% on Windows)
# =============================================================================


def _gui_case_sidebar_proxy_roundtrip_validation_and_privacy_banner(tmp_path: Path) -> None:
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QKeyEvent
    from PySide6.QtWidgets import QAbstractButton, QApplication

    from wield.tools.settings_center import SettingsCenterModule
    from wield.ui_kit.theme import WieldTheme
    from wield.workbench import MainDockWindow

    qapp = _create_offscreen_qapp()
    paths = _make_paths(tmp_path)
    cfg_path = config_path_for(paths)
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text('# keep user header\ntheme = "dark"\n', encoding="utf-8")

    probe_responses = [
        SystemProxyInfo(enabled=False, summary="Direct (no system proxy detected)"),
        SystemProxyInfo(
            enabled=True,
            http_proxy="http://127.0.0.1:8080",
            https_proxy="http://127.0.0.1:8080",
            summary="http://127.0.0.1:8080",
        ),
    ]
    probe_idx = {"i": 0}

    def _fake_sys_proxy() -> SystemProxyInfo:
        idx = min(probe_idx["i"], len(probe_responses) - 1)
        probe_idx["i"] += 1
        return probe_responses[idx]

    theme = WieldTheme(mode="dark", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
    theme.apply_to_application(qapp)

    win = MainDockWindow(theme=theme, chrome_backend=NullWindowChromeBackend())
    settings = SettingsCenterModule(
        paths=paths,
        theme=theme,
        version="0.1.0.dev0",
        legal_documents=load_legal_documents(repo_root=REPO_ROOT),
        system_proxy_detector=_fake_sys_proxy,
    )
    settings.register_on(win)
    win.activate_module("settings_center")
    win.show()
    qapp.processEvents()

    # 1. All 6 categorized pages switch cleanly via left sidebar clicks
    seen_indices: list[int] = []
    ordered_cats = ("appearance", "storage", "network", "sources", "asr", "about")
    for cat_id in ordered_cats:
        settings.left_sidebar.category_button(cat_id).click()
        qapp.processEvents()
        assert settings.left_sidebar.active_category == cat_id
        assert settings.panel.current_category == cat_id
        seen_indices.append(settings.panel.category_stack.currentIndex())
    assert seen_indices == [0, 1, 2, 3, 4, 5]

    # Keyboard navigation traverses storage -> network cleanly
    storage_btn = settings.left_sidebar.category_button("storage")
    storage_btn.click()
    storage_btn.setFocus()
    down_evt = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Down, Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(storage_btn, down_evt)
    qapp.processEvents()
    assert settings.panel.current_category == "network"

    # 2. Privacy & Loopback Safety Banner reacts live to MainDockWindow Privacy Lock toggle
    assert settings.panel.privacy_lock is False
    assert "未开启" in settings.panel.privacy_banner_pill.text()
    assert "trust_env=False" in settings.panel.privacy_banner_body.text()
    win.status_bar.privacy_button.click()
    qapp.processEvents()
    assert settings.panel.privacy_lock is True
    assert "已开启" in settings.panel.privacy_banner_pill.text()
    assert settings.panel.privacy_banner.property("privacyLock") == "true"
    win.status_bar.privacy_button.click()
    qapp.processEvents()
    assert settings.panel.privacy_lock is False
    assert "未开启" in settings.panel.privacy_banner_pill.text()

    # 3. Read-only system proxy summary & Re-detect button
    assert settings.panel.system_proxy_field.isReadOnly() is True
    assert settings.panel.system_proxy_field.text() == "Direct (no system proxy detected)"
    settings.panel.redetect_proxy_button.click()
    qapp.processEvents()
    assert settings.panel.system_proxy_field.text() == "http://127.0.0.1:8080"

    # 4. proxy_mode enable/disable toggling for proxy_url_input
    assert settings.panel.proxy_mode == "system"
    assert settings.panel.proxy_url_input.isEnabled() is False

    settings.panel.proxy_mode_button("direct").click()
    qapp.processEvents()
    assert settings.panel.proxy_mode == "direct"
    assert settings.panel.proxy_url_input.isEnabled() is False

    settings.panel.proxy_mode_button("custom").click()
    qapp.processEvents()
    assert settings.panel.proxy_mode == "custom"
    assert settings.panel.proxy_url_input.isEnabled() is True

    # 5. Live & save validation rejects invalid scheme and embedded credentials; never writes secrets!
    settings.panel.proxy_url_input.setText("ftp://127.0.0.1:8080")
    qapp.processEvents()
    assert settings.panel.proxy_url_error_label.isVisible() is True
    assert "协议" in settings.panel.proxy_url_error_label.text()
    assert settings.panel.save_settings() is False

    cred_url = "http://" + "alice" + ":" + "top_secret_pw" + "@127.0.0.1:8080"
    settings.panel.proxy_url_input.setText(cred_url)
    qapp.processEvents()
    assert settings.panel.proxy_url_error_label.isVisible() is True
    assert "账号密码" in settings.panel.proxy_url_error_label.text()
    assert settings.panel.save_settings() is False
    assert "top_secret_pw" not in cfg_path.read_text(encoding="utf-8")

    # 6. Valid custom proxy + no_proxy round-trips atomically to config.toml
    settings.panel.proxy_url_input.setText("socks5://127.0.0.1:1080")
    settings.panel.no_proxy_input.setText(".corp.local, 10.0.0.0/8")
    qapp.processEvents()
    assert settings.panel.proxy_url_error_label.isVisible() is False

    settings.panel.save_button.click()
    qapp.processEvents()
    saved = load_config(cfg_path)
    assert saved.network.proxy_mode == "custom"
    assert saved.network.proxy_url == "socks5://127.0.0.1:1080"
    assert saved.network.no_proxy == ".corp.local, 10.0.0.0/8"
    assert "# keep user header" in cfg_path.read_text(encoding="utf-8")

    # 7. Switch to direct -> save -> draft edits -> 撤销未保存更改 restores cleanly!
    settings.panel.proxy_mode_button("direct").click()
    settings.panel.save_button.click()
    qapp.processEvents()
    assert load_config(cfg_path).network.proxy_mode == "direct"

    settings.panel.proxy_mode_button("custom").click()
    settings.panel.proxy_url_input.setText("http://127.0.0.1:8080")
    settings.panel.no_proxy_input.setText("unsaved.example")
    qapp.processEvents()
    settings.panel.reset_button.click()
    qapp.processEvents()
    assert settings.panel.proxy_mode == "direct"
    assert settings.panel.proxy_url_input.isEnabled() is False
    assert settings.panel.proxy_url_input.text() == "socks5://127.0.0.1:1080"
    assert settings.panel.no_proxy_input.text() == ".corp.local, 10.0.0.0/8"

    # 8. Accessibility & >=32x32 hit-target audit across all 6 pages
    for cat_id in ordered_cats:
        settings.left_sidebar.category_button(cat_id).click()
        qapp.processEvents()
        for pane in (settings.left_sidebar, settings.panel):
            for btn in pane.findChildren(QAbstractButton):
                if not btn.isVisibleTo(pane):
                    continue
                assert btn.accessibleName().strip(), f"Missing accessibleName on {btn.text()!r}"
                assert btn.toolTip().strip(), f"Missing toolTip on {btn.text()!r}"
                assert max(btn.width(), btn.minimumWidth()) >= 32, f"Narrow button {btn.text()!r}"
                assert max(btn.height(), btn.minimumHeight()) >= 32, f"Short button {btn.text()!r}"

    win.close()
    win.deleteLater()


def _gui_case_connectivity_probe_privacy_lock_and_injected_transport(tmp_path: Path) -> None:
    from wield.tools.settings_center import SettingsCenterModule
    from wield.ui_kit.theme import WieldTheme

    qapp = _create_offscreen_qapp()
    paths = _make_paths(tmp_path)
    theme = WieldTheme(mode="light", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
    theme.apply_to_application(qapp)

    seen_urls: list[str] = []

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        return httpx.Response(200, request=request)

    transport = httpx.MockTransport(_mock_handler)
    settings = SettingsCenterModule(
        paths=paths,
        theme=theme,
        system_proxy_detector=lambda: SystemProxyInfo(enabled=False, summary="Direct (no system proxy detected)"),
        connectivity_transport=transport,
    )
    settings.select_category("network")
    qapp.processEvents()

    def _wait_probe_idle(timeout_sec: float = 4.0) -> None:
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            qapp.processEvents()
            if settings.panel.test_connectivity_button.isEnabled():
                return
            time.sleep(0.015)
        raise AssertionError("Connectivity probe did not finish within timeout")

    # 1. Under privacy_lock=True, external HF endpoint is blocked with 0 requests sent!
    settings.set_privacy_lock(True)
    qapp.processEvents()
    settings.panel.test_connectivity_button.click()
    _wait_probe_idle()
    assert seen_urls == []
    assert settings.panel.connectivity_result_label.text() == "纯离线隐私锁已阻断外网请求"
    assert settings.panel.connectivity_result_label.property("tone") == "lock"

    # 2. Under privacy_lock=False, injected transport succeeds against loopback custom_hf_endpoint draft
    settings.set_privacy_lock(False)
    settings.panel.hf_endpoint_input.setText("http://127.0.0.1:8080")
    qapp.processEvents()
    assert "http://127.0.0.1:8080" in settings.panel.connectivity_target_label.text()
    settings.panel.test_connectivity_button.click()
    _wait_probe_idle()
    assert len(seen_urls) == 1
    assert seen_urls[0].startswith("http://127.0.0.1:8080")
    result_text = settings.panel.connectivity_result_label.text()
    assert result_text.startswith("连通正常 · ") and result_text.endswith(" ms")
    assert settings.panel.connectivity_result_label.property("tone") == "ok"

    # 3. Verify custom connectivity_tester receives live UNSAVED draft proxy fields & reports errors cleanly
    captured_drafts: list[tuple[str, NetworkConfig, bool]] = []

    def _capture_tester(url: str, net_cfg: NetworkConfig, privacy_lock: bool) -> tuple[bool, int, str]:
        captured_drafts.append((url, net_cfg, privacy_lock))
        return False, 502, "HTTP 502 (18 ms)"

    settings_draft = SettingsCenterModule(
        paths=_make_paths(tmp_path / "draft"),
        theme=theme,
        system_proxy_detector=lambda: SystemProxyInfo(enabled=False, summary="Direct (no system proxy detected)"),
        connectivity_tester=_capture_tester,
    )
    settings_draft.select_category("network")
    settings_draft.panel.proxy_mode_button("custom").click()
    settings_draft.panel.proxy_url_input.setText("socks5h://127.0.0.1:1080")
    settings_draft.panel.no_proxy_input.setText(".internal.test")
    settings_draft.panel.hf_endpoint_input.setText("https://hf.example.test")
    qapp.processEvents()

    settings_draft.panel.test_connectivity_button.click()
    deadline = time.monotonic() + 4.0
    while time.monotonic() < deadline:
        qapp.processEvents()
        if settings_draft.panel.test_connectivity_button.isEnabled():
            break
        time.sleep(0.015)

    assert len(captured_drafts) == 1
    probe_url, probe_net, probe_lock = captured_drafts[0]
    assert probe_url == "https://hf.example.test"
    assert probe_net == NetworkConfig(
        proxy_mode="custom",
        proxy_url="socks5h://127.0.0.1:1080",
        no_proxy=".internal.test",
    )
    assert probe_lock is False
    assert "连接失败：" in settings_draft.panel.connectivity_result_label.text()
    assert settings_draft.panel.connectivity_result_label.property("tone") == "err"


def _gui_case_dynamic_asr_selector_curated_and_custom_hf_models(tmp_path: Path) -> None:
    from wield.tools.settings_center import SettingsCenterModule
    from wield.ui_kit.theme import WieldTheme

    qapp = _create_offscreen_qapp()
    paths = _make_paths(tmp_path)
    cfg_path = config_path_for(paths)
    theme = WieldTheme(mode="dark", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
    theme.apply_to_application(qapp)

    settings = SettingsCenterModule(
        paths=paths,
        theme=theme,
        system_proxy_detector=lambda: SystemProxyInfo(enabled=False, summary="Direct (no system proxy detected)"),
    )
    settings.select_category("asr")
    qapp.processEvents()

    # 1. All 8 selectable curated SOTA ASR models appear (including Qwen3-ASR-1.7B, excluding companion aligner)
    expected_curated_ids = [
        "sensevoice-small-int8",
        "firered-asr2-ctc-int8",
        "firered-asr2-aed-int8",
        "funasr-nano-int8",
        "qwen3-asr-0.6b-int8",
        "paraformer-zh-int8",
        "whisper-large-v3-turbo-int8",
        "qwen3-asr-1.7b-hf",
    ]
    assert [opt.model_id for opt in settings.panel.asr_model_options()] == expected_curated_ids
    assert settings.panel.asr_engine_combo.count() == 8
    assert settings.panel.select_asr_model("qwen3-forced-aligner-0.6b-hf") is False

    # Backward-compatible engine lookup via findData still resolves cleanly
    assert settings.panel.asr_engine_combo.findData("paraformer") >= 0
    assert settings.panel.asr_engine_combo.findData("whisper") >= 0
    assert settings.panel.asr_engine_combo.findData("qwen3_asr_torch") >= 0

    # 1b. Qwen3-ASR-1.7B + ForcedAligner checkbox save, revert ("撤销未保存更改"), and reload_config sync!
    assert settings.panel.asr_forced_aligner_checkbox.isChecked() is True
    assert settings.panel.asr_forced_aligner_checkbox.text() == "启用 Qwen3-ForcedAligner 字级精准对齐"
    assert settings.panel.select_asr_model("qwen3-asr-1.7b-hf") is True
    qapp.processEvents()
    assert settings.panel.asr_engine_combo.currentText() == "Qwen3-ASR-1.7B (PyTorch CUDA 旗舰)"
    assert "qwen3_asr_torch" in settings.panel.asr_selected_meta_label.text()
    settings.panel.asr_forced_aligner_checkbox.setChecked(False)
    assert settings.panel.save_settings() is True

    saved_qwen = load_config(cfg_path)
    assert saved_qwen.asr.default_model_id == "qwen3-asr-1.7b-hf"
    assert saved_qwen.asr.default_engine == "qwen3_asr_torch"
    assert saved_qwen.asr.use_forced_aligner is False

    # Unsaved checkbox toggle reverts cleanly via "撤销未保存更改"
    settings.panel.asr_forced_aligner_checkbox.setChecked(True)
    assert settings.panel.asr_forced_aligner_checkbox.isChecked() is True
    settings.panel.reset_button.click()
    qapp.processEvents()
    assert settings.panel.asr_forced_aligner_checkbox.isChecked() is False

    # External reload_config syncs use_forced_aligner cleanly
    reloaded_true = saved_qwen.model_copy(deep=True)
    reloaded_true.asr.use_forced_aligner = True
    settings.reload_config(reloaded_true)
    qapp.processEvents()
    assert settings.panel.asr_forced_aligner_checkbox.isChecked() is True

    # 2. Selecting FireRedASR2-CTC syncs both default_model_id and default_engine
    assert settings.panel.select_asr_model("firered-asr2-ctc-int8") is True
    qapp.processEvents()
    assert "firered_asr2_ctc" in settings.panel.asr_selected_meta_label.text()
    assert settings.panel.save_settings() is True

    saved = load_config(cfg_path)
    assert saved.asr.default_model_id == "firered-asr2-ctc-int8"
    assert saved.asr.default_engine == "firered_asr2_ctc"

    # 3. Simulate Model Hub installing custom HF ASR models -> reload_config updates dropdown live!
    custom_qwen = CustomAsrModelEntry(
        asset_id="hf-rumble-2-flash",
        display_name="Rumble 2 Flash INT8",
        hf_repo_id="csukuangfj/sherpa-onnx-rumble-2-flash-int8-2026-12-04",
        engine="qwen3_asr",
        license_spdx="Apache-2.0",
        size_bytes=658_221_754,
    )
    custom_transducer = CustomAsrModelEntry(
        asset_id="hf-x-asr-transducer",
        display_name="X-ASR Zipformer INT8",
        hf_repo_id="csukuangfj2/sherpa-onnx-x-asr-zipformer-transducer-zh-en-punct-int8-2026-06-03",
        engine="transducer",
        license_spdx="Apache-2.0",
        size_bytes=175_813_027,
    )
    custom_qwen3_torch = CustomAsrModelEntry(
        asset_id="hf-qwen--qwen3-asr-0.6b-hf",
        display_name="Qwen3-ASR-0.6B-hf",
        hf_repo_id="Qwen/Qwen3-ASR-0.6B-hf",
        engine="qwen3_asr_torch",
        license_spdx="Apache-2.0",
        size_bytes=1_576_363_223,
    )
    mgr = ConfigManager(cfg_path)
    updated_with_hf = mgr.update(
        lambda c: setattr(c, "custom_asr_models", [custom_qwen, custom_transducer, custom_qwen3_torch]) or c,
    )
    settings.reload_config(updated_with_hf)
    qapp.processEvents()

    assert settings.panel.asr_engine_combo.count() == 11
    assert settings.panel.select_asr_model("hf-rumble-2-flash") is True
    qapp.processEvents()
    assert "自定义 HF" in settings.panel.asr_selected_meta_label.text()
    assert settings.panel.save_settings() is True

    saved_custom = load_config(cfg_path)
    assert saved_custom.asr.default_model_id == "hf-rumble-2-flash"
    assert saved_custom.asr.default_engine == "qwen3_asr"

    # Reloading keeps the exact custom model selected (does NOT collapse onto curated qwen3-asr-0.6b-int8!)
    settings.reload_config()
    qapp.processEvents()
    assert settings.panel.selected_asr_model_id() == "hf-rumble-2-flash"
    assert settings.panel.selected_asr_engine() == "qwen3_asr"

    # Selecting transducer custom HF model also syncs both fields cleanly
    assert settings.panel.select_asr_model("hf-x-asr-transducer") is True
    assert settings.panel.save_settings() is True
    saved_transducer = load_config(cfg_path)
    assert saved_transducer.asr.default_model_id == "hf-x-asr-transducer"
    assert saved_transducer.asr.default_engine == "transducer"


@pytest.mark.gui
def test_settings_network_sidebar_proxy_roundtrip_validation_and_privacy_banner(tmp_path: Path) -> None:
    _exec_gui_case_in_subprocess("_gui_case_sidebar_proxy_roundtrip_validation_and_privacy_banner", tmp_path)


@pytest.mark.gui
def test_settings_network_connectivity_probe_privacy_lock_and_injected_transport(tmp_path: Path) -> None:
    _exec_gui_case_in_subprocess("_gui_case_connectivity_probe_privacy_lock_and_injected_transport", tmp_path)


@pytest.mark.gui
def test_settings_dynamic_asr_selector_curated_and_custom_hf_models(tmp_path: Path) -> None:
    _exec_gui_case_in_subprocess("_gui_case_dynamic_asr_selector_curated_and_custom_hf_models", tmp_path)
