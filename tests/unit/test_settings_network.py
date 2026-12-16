"""Unit & offscreen GUI tests for Settings Center Network & Proxy page and dynamic ASR selector (Issues #44, #46).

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
import shutil
import subprocess
import sys
import time
from typing import cast

import httpx
import pytest

from wield.core.config import (
    AsrConfig,
    ConfigManager,
    CustomAsrModelEntry,
    NetworkConfig,
    WieldConfig,
    config_path_for,
    load_config,
)
from wield.core.logging_setup import (
    close_app_logging,
    configure_app_logging,
    read_recent_logs,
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
    list_installed_asr_model_options,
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


def test_settings_center_eight_categories_zero_pyside6_zero_hex_and_zero_cross_tool_imports() -> None:
    assert [(cid, label) for cid, label, _sub in SETTINGS_CATEGORIES] == [
        ("appearance", "外观与界面"),
        ("storage", "存储与路径"),
        ("network", "网络与代理"),
        ("sources", "下载源与工具"),
        ("asr", "语音识别（ASR）"),
        ("llm", "大模型（LLM）服务"),
        ("logs", "运行日志"),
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
    logging_setup_file = REPO_ROOT / "packages" / "wield-app" / "src" / "wield" / "core" / "logging_setup.py"
    assert logging_setup_file.is_file()

    for py_file in (*sorted(settings_dir.glob("*.py")), logging_setup_file):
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

    # settings_center/__init__.py & core/logging_setup.py MUST remain strictly free of PySide6 imports.
    for pure_file in (settings_dir / "__init__.py", logging_setup_file):
        pure_tree = ast.parse(pure_file.read_text(encoding="utf-8"))
        for node in ast.walk(pure_tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0].lower() != "pyside6", f"PySide6 import in {pure_file.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0].lower() != "pyside6", f"PySide6 import in {pure_file.name}"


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

    # Dynamic ASR options list all 4 selectable curated models (curated 5-model catalog minus companion aligner)
    curated_asr_ids = [spec.asset_id for spec in MANAGED_ASSETS if spec.kind == AssetKind.ASR_MODEL]
    assert curated_asr_ids == [
        "sensevoice-small-int8",
        "firered-asr2-ctc-int8",
        "qwen3-asr-1.7b-hf",
        "qwen3-forced-aligner-0.6b-hf",
        "anime-whisper-hf",
    ]
    base_options = list_asr_model_options(WieldConfig())
    base_ids = [opt.model_id for opt in base_options]
    assert base_ids == [
        "sensevoice-small-int8",
        "firered-asr2-ctc-int8",
        "qwen3-asr-1.7b-hf",
        "anime-whisper-hf",
    ]
    assert "qwen3-forced-aligner-0.6b-hf" not in base_ids
    anime_opt = next(opt for opt in base_options if opt.model_id == "anime-whisper-hf")
    assert anime_opt.engine == "whisper_torch"
    assert "Anime-Whisper" in anime_opt.label
    qwen3_17b_opt = next(opt for opt in base_options if opt.model_id == "qwen3-asr-1.7b-hf")
    assert qwen3_17b_opt.engine == "qwen3_asr_torch"
    assert qwen3_17b_opt.label == "Qwen3-ASR-1.7B (PyTorch CUDA 旗舰) · 推荐"

    custom_entry = CustomAsrModelEntry(
        asset_id="hf-rumble-2-flash",
        display_name="Rumble 2 Flash INT8",
        hf_repo_id="csukuangfj/sherpa-onnx-rumble-2-flash-int8-2026-12-04",
        engine="qwen3_asr",
        license_spdx="Apache-2.0",
        relative_target="models/asr/hf/rumble-2-flash",
        size_bytes=658_221_754,
    )
    custom_torch_entry = CustomAsrModelEntry(
        asset_id="hf-qwen--qwen3-asr-0.6b-hf",
        display_name="Qwen3-ASR-0.6B-hf",
        hf_repo_id="Qwen/Qwen3-ASR-0.6B-hf",
        engine="qwen3_asr_torch",
        license_spdx="Apache-2.0",
        relative_target="models/asr/hf/qwen--qwen3-asr-0.6b-hf",
        size_bytes=1_576_363_223,
    )
    custom_aligner_entry = CustomAsrModelEntry(
        asset_id="hf-qwen--custom-aligner-hf",
        display_name="Custom Aligner HF",
        hf_repo_id="Qwen/Custom-ForcedAligner-hf",
        engine="qwen3_forced_aligner",
        license_spdx="Apache-2.0",
        relative_target="models/asr/hf/qwen--custom-aligner-hf",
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

    # Installed-only ASR model listing (Issue #52): excludes missing/incomplete dirs AND companion aligner!
    paths = _make_paths(tmp_path)
    assert list_installed_asr_model_options(paths, cfg_with_custom) == ()

    # Partial/incomplete sensevoice dir (missing tokens.txt) MUST NOT be listed as installed
    sv_dir = paths.models / "asr" / "sensevoice-small-int8"
    sv_dir.mkdir(parents=True, exist_ok=True)
    (sv_dir / "model.int8.onnx").write_bytes(b"sv-weights")
    assert list_installed_asr_model_options(paths, cfg_with_custom) == ()

    # Completing sensevoice + qwen3-1.7b + companion aligner + 1 custom HF model returns ONLY the 3 runnable models
    (sv_dir / "tokens.txt").write_text("a 0\n", encoding="utf-8")
    qwen_dir = paths.models / "asr" / "qwen3-asr-1.7b-hf"
    qwen_dir.mkdir(parents=True, exist_ok=True)
    for fname, payload in (
        ("chat_template.jinja", b"{{ messages }}"),
        ("config.json", b'{"model_type":"qwen3_asr"}'),
        ("generation_config.json", b"{}"),
        ("model.safetensors", b"qwen-weights"),
        ("processor_config.json", b"{}"),
        ("tokenizer.json", b"{}"),
        ("tokenizer_config.json", b"{}"),
    ):
        (qwen_dir / fname).write_bytes(payload)

    aligner_dir = paths.models / "asr" / "qwen3-forced-aligner-0.6b-hf"
    aligner_dir.mkdir(parents=True, exist_ok=True)
    for fname, payload in (
        ("chat_template.jinja", b"{{ messages }}"),
        ("config.json", b'{"model_type":"qwen3_asr"}'),
        ("model.safetensors", b"aligner-weights"),
        ("processor_config.json", b"{}"),
        ("tokenizer.json", b"{}"),
        ("tokenizer_config.json", b"{}"),
    ):
        (aligner_dir / fname).write_bytes(payload)

    rumble_dir = paths.models / "asr" / "hf" / "rumble-2-flash"
    (rumble_dir / "tokenizer").mkdir(parents=True, exist_ok=True)
    (rumble_dir / "conv_frontend.onnx").write_bytes(b"cf")
    (rumble_dir / "encoder.int8.onnx").write_bytes(b"enc")
    (rumble_dir / "decoder.int8.onnx").write_bytes(b"dec")
    (rumble_dir / "tokenizer" / "vocab.json").write_text("{}", encoding="utf-8")

    installed_opts = list_installed_asr_model_options(paths, cfg_with_custom)
    assert [opt.model_id for opt in installed_opts] == [
        "sensevoice-small-int8",
        "qwen3-asr-1.7b-hf",
        "hf-rumble-2-flash",
    ]

    assert resolve_engine_for_model_id("firered-asr2-ctc-int8") == "firered_asr2_ctc"
    assert resolve_engine_for_model_id("qwen3-asr-1.7b-hf") == "qwen3_asr_torch"
    assert resolve_engine_for_model_id("anime-whisper-hf") == "whisper_torch"
    assert resolve_engine_for_model_id("qwen3-forced-aligner-0.6b-hf") is None
    assert resolve_engine_for_model_id("hf-rumble-2-flash", custom_models=[custom_entry]) == "qwen3_asr"
    assert engine_matches_model_id("qwen3_asr", "hf-rumble-2-flash", custom_models=[custom_entry]) is True
    assert default_model_id_for_engine("firered_asr2_ctc") == "firered-asr2-ctc-int8"
    assert default_model_id_for_engine("qwen3_asr_torch") == "qwen3-asr-1.7b-hf"
    assert default_model_id_for_engine("whisper_torch") == "anime-whisper-hf"

    # Atomic config persistence for network & custom ASR model (preserves comments, rejects creds)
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


def test_app_logging_setup_and_read_recent_logs_merge_and_filter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue #52: Persistent rotating app.log (skipped in WIELD_QUIET unless forced) + merged chronological reader."""
    logs_dir = tmp_path / "logs"

    # 1. Under WIELD_QUIET=1 without force_in_quiet, configure_app_logging stays quiet (creates no log file).
    monkeypatch.setenv("WIELD_QUIET", "1")
    close_app_logging()
    assert configure_app_logging(logs_dir) is None
    assert not (logs_dir / "app.log").exists()

    # 2. With force_in_quiet=True, attaches UTF-8 RotatingFileHandler on "wield" logger and logs Chinese errors.
    try:
        handler = configure_app_logging(logs_dir, force_in_quiet=True, max_bytes=128 * 1024, backup_count=2)
        assert handler is not None
        assert (logs_dir / "app.log").is_file()
        # Idempotent re-configuration returns the same active handler for the same path.
        assert configure_app_logging(logs_dir, force_in_quiet=True) is handler

        logging.getLogger("wield.tools.subtitle_studio").error("字幕转写失败：本地模型校验异常")
        handler.flush()
    finally:
        close_app_logging()

    app_text = (logs_dir / "app.log").read_text(encoding="utf-8")
    assert "[ERROR] wield.tools.subtitle_studio: 字幕转写失败：本地模型校验异常" in app_text

    # 3. read_recent_logs merges gateway.log + app.log chronologically, glues tracebacks, and filters accurately.
    merge_dir = tmp_path / "merged_logs"
    merge_dir.mkdir(parents=True, exist_ok=True)
    (merge_dir / "gateway.log").write_text(
        "\n".join(
            [
                "2026-12-08 10:00:01,100 [INFO] wield.gateway.asr: Starting job_id=j1 engine=qwen3_asr_torch",
                "2026-12-08 10:00:03,500 [ERROR] wield.gateway.asr: ASR worker failed job_id=j1",
                "Traceback (most recent call last):",
                "  RuntimeError: synthetic cuda failure",
                "2026-12-08 10:00:05,000 [INFO] wield.gateway.asr: ASR worker completed job_id=j2",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (merge_dir / "app.log").write_text(
        "\n".join(
            [
                "2026-12-08 10:00:02,000 [INFO] wield.workbench.app_shell: WieldDesktopShell started",
                "2026-12-08 10:00:04,200 [WARNING] wield.tools.model_hub: Download cancelled for sensevoice",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    merged_all = read_recent_logs(merge_dir, source="all", level="all")
    assert len(merged_all) == 7
    # Timestamps are strictly interleaved in chronological order: 01 -> 02 -> 03 (+2 traceback lines) -> 04 -> 05
    assert merged_all[0].startswith("2026-12-08 10:00:01,100 [INFO] wield.gateway.asr:")
    assert merged_all[1].startswith("2026-12-08 10:00:02,000 [INFO] wield.workbench.app_shell:")
    assert merged_all[2].startswith("2026-12-08 10:00:03,500 [ERROR] wield.gateway.asr:")
    assert merged_all[3] == "Traceback (most recent call last):"
    assert merged_all[4] == "  RuntimeError: synthetic cuda failure"
    assert merged_all[5].startswith("2026-12-08 10:00:04,200 [WARNING] wield.tools.model_hub:")
    assert merged_all[6].startswith("2026-12-08 10:00:05,000 [INFO] wield.gateway.asr:")

    gw_only = read_recent_logs(merge_dir, source="gateway", level="all")
    assert len(gw_only) == 5
    assert all("wield.workbench" not in line and "wield.tools" not in line for line in gw_only)

    app_only = read_recent_logs(merge_dir, source="app", level="all")
    assert len(app_only) == 2
    assert all("wield.gateway" not in line for line in app_only)

    warn_err = read_recent_logs(merge_dir, source="all", level="warn_error")
    assert any("ASR worker failed job_id=j1" in line for line in warn_err)
    assert any("synthetic cuda failure" in line for line in warn_err)
    assert any("Download cancelled" in line for line in warn_err)
    assert all("[INFO]" not in line for line in warn_err)

    queried = read_recent_logs(merge_dir, source="all", level="all", query="CUDA FAILURE")
    assert any("ASR worker failed job_id=j1" in line for line in queried)
    assert any("synthetic cuda failure" in line for line in queried)
    assert not any("WieldDesktopShell started" in line for line in queried)

    capped = read_recent_logs(merge_dir, source="all", level="all", max_lines=2)
    assert len(capped) == 2
    assert capped[-1].startswith("2026-12-08 10:00:05,000 [INFO] wield.gateway.asr:")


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

    # 1. All 8 categorized pages switch cleanly via left sidebar clicks
    seen_indices: list[int] = []
    ordered_cats = ("appearance", "storage", "network", "sources", "asr", "llm", "logs", "about")
    for cat_id in ordered_cats:
        settings.left_sidebar.category_button(cat_id).click()
        qapp.processEvents()
        assert settings.left_sidebar.active_category == cat_id
        assert settings.panel.current_category == cat_id
        seen_indices.append(settings.panel.category_stack.currentIndex())
    assert seen_indices == [0, 1, 2, 3, 4, 5, 6, 7]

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

    routed_modules: list[str] = []
    settings = SettingsCenterModule(
        paths=paths,
        theme=theme,
        system_proxy_detector=lambda: SystemProxyInfo(enabled=False, summary="Direct (no system proxy detected)"),
    )
    settings.open_module_requested.connect(routed_modules.append)
    settings.select_category("asr")
    settings.panel.show()
    qapp.processEvents()

    # 1. Zero installed ASR models -> disabled placeholder + visible "前往模型中心下载" ghost button!
    assert settings.panel.asr_model_options() == ()
    assert settings.panel.asr_engine_combo.isEnabled() is False
    assert settings.panel.asr_engine_combo.currentText() == "暂未下载任何 ASR 模型（请先在模型中心下载）"
    assert settings.panel.asr_goto_hub_button.isVisibleTo(settings.panel) is True
    settings.panel.asr_goto_hub_button.click()
    qapp.processEvents()
    assert routed_modules == ["model_hub"]
    # Saving other settings while 0 ASR models exist must NOT wipe/corrupt saved ASR config!
    assert settings.panel.save_settings() is True
    assert load_config(cfg_path).asr.default_model_id == "sensevoice-small-int8"

    # 2. Populate synthetic weights on disk for sensevoice + qwen3-1.7b + companion aligner (firered NOT installed!)
    sv_dir = paths.models / "asr" / "sensevoice-small-int8"
    sv_dir.mkdir(parents=True, exist_ok=True)
    (sv_dir / "model.int8.onnx").write_bytes(b"sv")
    (sv_dir / "tokens.txt").write_text("a 0\n", encoding="utf-8")

    qwen_dir = paths.models / "asr" / "qwen3-asr-1.7b-hf"
    qwen_dir.mkdir(parents=True, exist_ok=True)
    for fname, payload in (
        ("chat_template.jinja", b"{{ messages }}"),
        ("config.json", b'{"model_type":"qwen3_asr"}'),
        ("generation_config.json", b"{}"),
        ("model.safetensors", b"qw"),
        ("processor_config.json", b"{}"),
        ("tokenizer.json", b"{}"),
        ("tokenizer_config.json", b"{}"),
    ):
        (qwen_dir / fname).write_bytes(payload)

    aligner_dir = paths.models / "asr" / "qwen3-forced-aligner-0.6b-hf"
    aligner_dir.mkdir(parents=True, exist_ok=True)
    for fname, payload in (
        ("chat_template.jinja", b"{{ messages }}"),
        ("config.json", b'{"model_type":"qwen3_asr"}'),
        ("model.safetensors", b"al"),
        ("processor_config.json", b"{}"),
        ("tokenizer.json", b"{}"),
        ("tokenizer_config.json", b"{}"),
    ):
        (aligner_dir / fname).write_bytes(payload)

    # Configure a saved default model that is NOT downloaded -> verify quiet muted warning caption!
    mgr = ConfigManager(cfg_path)
    missing_cfg = mgr.update(
        lambda c: (
            setattr(
                c,
                "asr",
                AsrConfig(default_engine="firered_asr2_ctc", default_model_id="firered-asr2-ctc-int8"),
            )
            or c
        )
    )
    settings.reload_config(missing_cfg)
    qapp.processEvents()

    assert [opt.model_id for opt in settings.panel.asr_model_options()] == [
        "sensevoice-small-int8",
        "qwen3-asr-1.7b-hf",
    ]
    assert settings.panel.asr_engine_combo.isEnabled() is True
    assert settings.panel.asr_engine_combo.count() == 2
    assert settings.panel.asr_goto_hub_button.isVisibleTo(settings.panel) is False
    assert settings.panel.asr_uninstalled_notice_label.isVisibleTo(settings.panel) is True
    assert "当前配置模型尚未下载" in settings.panel.asr_uninstalled_notice_label.text()
    assert settings.panel.selected_asr_model_id() == "sensevoice-small-int8"
    assert settings.panel.select_asr_model("qwen3-forced-aligner-0.6b-hf") is False

    # 3. Qwen3-ASR-1.7B + ForcedAligner checkbox save, revert ("撤销未保存更改"), and reload_config sync!
    assert settings.panel.asr_forced_aligner_checkbox.isChecked() is True
    assert settings.panel.asr_forced_aligner_checkbox.text() == "启用 Qwen3-ForcedAligner 字级精准对齐"
    assert settings.panel.select_asr_model("qwen3-asr-1.7b-hf") is True
    qapp.processEvents()
    assert settings.panel.asr_engine_combo.currentText() == "Qwen3-ASR-1.7B (PyTorch CUDA 旗舰) · 推荐"
    assert "qwen3_asr_torch" in settings.panel.asr_selected_meta_label.text()
    settings.panel.asr_forced_aligner_checkbox.setChecked(False)
    assert settings.panel.save_settings() is True

    saved_qwen = load_config(cfg_path)
    assert saved_qwen.asr.default_model_id == "qwen3-asr-1.7b-hf"
    assert saved_qwen.asr.default_engine == "qwen3_asr_torch"
    assert saved_qwen.asr.use_forced_aligner is False
    assert settings.panel.asr_uninstalled_notice_label.isVisibleTo(settings.panel) is False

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

    # 3b. anime-whisper-hf is hidden until all 10 runtime files exist on disk, then selectable with "ja" language!
    assert settings.panel.select_asr_model("anime-whisper-hf") is False
    anime_dir = paths.models / "asr" / "anime-whisper-hf"
    anime_dir.mkdir(parents=True, exist_ok=True)
    for fname, payload in (
        ("added_tokens.json", b"{}"),
        ("config.json", b'{"model_type":"whisper"}'),
        ("generation_config.json", b"{}"),
        ("merges.txt", b"#version: 0.2\n"),
        ("model.safetensors", b"aw"),
        ("normalizer.json", b"{}"),
        ("preprocessor_config.json", b"{}"),
        ("special_tokens_map.json", b"{}"),
        ("tokenizer_config.json", b"{}"),
        ("vocab.json", b'{"a":0}'),
    ):
        (anime_dir / fname).write_bytes(payload)

    settings.reload_config(reloaded_true)
    qapp.processEvents()
    assert "anime-whisper-hf" in [opt.model_id for opt in settings.panel.asr_model_options()]
    assert settings.panel.select_asr_model("anime-whisper-hf") is True
    qapp.processEvents()
    assert "whisper_torch" in settings.panel.asr_selected_meta_label.text()
    assert "隔离 PyTorch CUDA 环境" in settings.panel.asr_selected_meta_label.text()
    ja_lang_idx = settings.panel.asr_language_combo.findText("ja")
    assert ja_lang_idx >= 0
    settings.panel.asr_language_combo.setCurrentIndex(ja_lang_idx)
    assert settings.panel.save_settings() is True

    saved_anime = load_config(cfg_path)
    assert saved_anime.asr.default_model_id == "anime-whisper-hf"
    assert saved_anime.asr.default_engine == "whisper_torch"
    assert saved_anime.asr.language == "ja"

    # Restore Qwen3 selection so subsequent assertions in this test remain clean
    assert settings.panel.select_asr_model("qwen3-asr-1.7b-hf") is True
    assert settings.panel.save_settings() is True

    # 4. Simulate Model Hub installing custom HF models -> ONLY downloaded ones appear; uninstalled stays hidden!
    custom_qwen = CustomAsrModelEntry(
        asset_id="hf-rumble-2-flash",
        display_name="Rumble 2 Flash INT8",
        hf_repo_id="csukuangfj/sherpa-onnx-rumble-2-flash-int8-2026-12-04",
        engine="qwen3_asr",
        license_spdx="Apache-2.0",
        relative_target="models/asr/hf/rumble-2-flash",
        size_bytes=658_221_754,
    )
    custom_uninstalled = CustomAsrModelEntry(
        asset_id="hf-x-asr-transducer",
        display_name="X-ASR Zipformer INT8",
        hf_repo_id="csukuangfj2/sherpa-onnx-x-asr-zipformer-transducer-zh-en-punct-int8-2026-06-03",
        engine="transducer",
        license_spdx="Apache-2.0",
        relative_target="models/asr/hf/x-asr-transducer",
        size_bytes=175_813_027,
    )
    rumble_dir = paths.models / "asr" / "hf" / "rumble-2-flash"
    (rumble_dir / "tokenizer").mkdir(parents=True, exist_ok=True)
    (rumble_dir / "conv_frontend.onnx").write_bytes(b"cf")
    (rumble_dir / "encoder.int8.onnx").write_bytes(b"enc")
    (rumble_dir / "decoder.int8.onnx").write_bytes(b"dec")
    (rumble_dir / "tokenizer" / "vocab.json").write_text("{}", encoding="utf-8")

    updated_with_hf = mgr.update(
        lambda c: setattr(c, "custom_asr_models", [custom_qwen, custom_uninstalled]) or c,
    )
    settings.reload_config(updated_with_hf)
    qapp.processEvents()

    assert [opt.model_id for opt in settings.panel.asr_model_options()] == [
        "sensevoice-small-int8",
        "qwen3-asr-1.7b-hf",
        "anime-whisper-hf",
        "hf-rumble-2-flash",
    ]
    assert settings.panel.select_asr_model("hf-rumble-2-flash") is True
    qapp.processEvents()
    assert "自定义 HF" in settings.panel.asr_selected_meta_label.text()
    assert settings.panel.save_settings() is True

    saved_custom = load_config(cfg_path)
    assert saved_custom.asr.default_model_id == "hf-rumble-2-flash"
    assert saved_custom.asr.default_engine == "qwen3_asr"

    # Deleting custom model files on disk + reload_config immediately removes it from Settings dropdown!
    shutil.rmtree(rumble_dir)
    settings.reload_config()
    qapp.processEvents()
    assert [opt.model_id for opt in settings.panel.asr_model_options()] == [
        "sensevoice-small-int8",
        "qwen3-asr-1.7b-hf",
        "anime-whisper-hf",
    ]
    # Deleting anime-whisper-hf removes it from downloaded-only selector as well!
    shutil.rmtree(anime_dir)
    settings.reload_config()
    qapp.processEvents()
    assert [opt.model_id for opt in settings.panel.asr_model_options()] == [
        "sensevoice-small-int8",
        "qwen3-asr-1.7b-hf",
    ]
    settings.panel.close()


def _gui_case_logs_viewer_filter_copy_clear_and_autorefresh(tmp_path: Path) -> None:
    from wield.tools.settings_center import SettingsCenterModule
    from wield.ui_kit.theme import WieldTheme

    qapp = _create_offscreen_qapp()
    paths = _make_paths(tmp_path)
    paths.logs.mkdir(parents=True, exist_ok=True)
    (paths.logs / "gateway.log").write_text(
        "\n".join(
            [
                "2026-12-08 11:00:01,000 [INFO] wield.gateway.asr: Starting ASR worker engine=qwen3_asr_torch",
                "2026-12-08 11:00:03,000 [ERROR] wield.gateway.asr: ASR worker crashed with synthetic triton error",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (paths.logs / "app.log").write_text(
        "\n".join(
            [
                "2026-12-08 11:00:02,000 [INFO] wield.workbench.app_shell: WieldDesktopShell started",
                "2026-12-08 11:00:04,000 [WARNING] wield.tools.subtitle_studio: 字幕转写失败：请查看运行日志",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    copied_texts: list[str] = []
    opened_dirs: list[Path] = []
    theme = WieldTheme(mode="light", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
    theme.apply_to_application(qapp)

    settings = SettingsCenterModule(
        paths=paths,
        theme=theme,
        directory_opener=opened_dirs.append,
        clipboard_writer=copied_texts.append,
        system_proxy_detector=lambda: SystemProxyInfo(enabled=False, summary="Direct (no system proxy detected)"),
    )
    settings.panel.show()
    settings.select_category("logs")
    qapp.processEvents()

    # 1. Logs page hides save footer, is read-only, and renders merged chronological entries.
    assert settings.panel.current_category == "logs"
    assert settings.panel._footer_bar.isVisibleTo(settings.panel) is False
    assert settings.panel.logs_viewer.isReadOnly() is True
    full_text = settings.panel.logs_viewer.toPlainText()
    assert "Starting ASR worker engine=qwen3_asr_torch" in full_text
    assert "WieldDesktopShell started" in full_text
    assert "synthetic triton error" in full_text
    assert "字幕转写失败" in full_text

    # 2. Source filter ("gateway" / "app"), level filter ("warn_error"), and keyword filter work live.
    settings.panel.log_source_button("gateway").click()
    qapp.processEvents()
    gw_text = settings.panel.logs_viewer.toPlainText()
    assert "Starting ASR worker" in gw_text
    assert "WieldDesktopShell started" not in gw_text

    settings.panel.log_source_button("all").click()
    settings.panel.log_level_button("warn_error").click()
    qapp.processEvents()
    warn_text = settings.panel.logs_viewer.toPlainText()
    assert "synthetic triton error" in warn_text
    assert "字幕转写失败" in warn_text
    assert "Starting ASR worker" not in warn_text

    settings.panel.logs_search_input.setText("triton")
    qapp.processEvents()
    search_text = settings.panel.logs_viewer.toPlainText()
    assert "synthetic triton error" in search_text
    assert "字幕转写失败" not in search_text

    # 3. Copy logs, open logs dir, clear display (non-destructive!), and refresh.
    settings.panel.logs_copy_button.click()
    qapp.processEvents()
    assert copied_texts and "synthetic triton error" in copied_texts[-1]

    settings.panel.logs_open_dir_button.click()
    qapp.processEvents()
    assert opened_dirs and opened_dirs[-1] == paths.logs.resolve()

    settings.panel.logs_clear_button.click()
    qapp.processEvents()
    assert settings.panel.logs_viewer.toPlainText() == ""
    assert (paths.logs / "gateway.log").is_file()

    settings.panel.logs_refresh_button.click()
    qapp.processEvents()
    assert "synthetic triton error" in settings.panel.logs_viewer.toPlainText()

    # 4. Auto-refresh timer runs ONLY while "logs" category is active, visible, and checked!
    settings.panel.logs_auto_refresh_checkbox.setChecked(False)
    qapp.processEvents()
    assert settings.panel.logs_refresh_timer.isActive() is False
    settings.panel.logs_auto_refresh_checkbox.setChecked(True)
    qapp.processEvents()
    assert settings.panel.logs_refresh_timer.isActive() is True

    settings.select_category("appearance")
    qapp.processEvents()
    assert settings.panel.logs_refresh_timer.isActive() is False

    settings.select_category("logs")
    qapp.processEvents()
    assert settings.panel.logs_refresh_timer.isActive() is True

    settings.panel.hide()
    qapp.processEvents()
    assert settings.panel.logs_refresh_timer.isActive() is False
    settings.panel.close()


@pytest.mark.gui
def test_settings_network_sidebar_proxy_roundtrip_validation_and_privacy_banner(tmp_path: Path) -> None:
    _exec_gui_case_in_subprocess("_gui_case_sidebar_proxy_roundtrip_validation_and_privacy_banner", tmp_path)


@pytest.mark.gui
def test_settings_network_connectivity_probe_privacy_lock_and_injected_transport(tmp_path: Path) -> None:
    _exec_gui_case_in_subprocess("_gui_case_connectivity_probe_privacy_lock_and_injected_transport", tmp_path)


@pytest.mark.gui
def test_settings_dynamic_asr_selector_curated_and_custom_hf_models(tmp_path: Path) -> None:
    _exec_gui_case_in_subprocess("_gui_case_dynamic_asr_selector_curated_and_custom_hf_models", tmp_path)


@pytest.mark.gui
def test_settings_logs_viewer_filter_copy_clear_and_autorefresh(tmp_path: Path) -> None:
    _exec_gui_case_in_subprocess("_gui_case_logs_viewer_filter_copy_clear_and_autorefresh", tmp_path)
