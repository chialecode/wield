"""End-to-end integration tests for detached L1 Gateway bootstrap and `WieldDesktopShell` (Issue #38).

Architecture & test hygiene guarantees:
- Strictly zero top-level `PySide6` imports so pure-Python tests (and `test_poc_2` / `test_poc_5`)
  never observe `PySide6` in `sys.modules`.
- Real detached L1 Gateway subprocess tests bind `127.0.0.1:0`, enforce `trust_env=False` and
  `CREATE_NO_WINDOW`, and deterministically shut down with zero orphan processes.
- Offscreen GUI tests execute in an isolated child Python process with a Linux-only `libEGL.so.1`
  skip guard while running 100% real Qt Widgets on Windows (and Linux runners with EGL).
"""

from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
from typing import cast

import httpx
import psutil
import pytest

from wield.core.config import WieldConfig, config_path_for, load_config, save_config
from wield.core.gateway_boot import (
    GATEWAY_SHUTDOWN_PATH,
    GatewayCoordinator,
    probe_gateway_health,
    read_gateway_discovery,
    resolve_gateway_python,
    verify_discovery_process,
)
from wield.core.lifecycle import request_quit_for_update
from wield.core.paths import WieldPaths, resolve_paths
from wield.gateway import (
    ComponentEnvManager,
    GatewayConfig,
    PerSlotJobManager,
    SubprocessAsrWorkerRunner,
    VramArbitrator,
)
from wield.gateway.__main__ import bind_loopback_socket, configure_gateway_logging
from wield.sdk.events import (
    AsrJobCompletedEvent,
    AsrJobStartedEvent,
    GatewayEvent,
    GatewayEventKind,
    PrivacyLockChangedEvent,
    VramTelemetryEvent,
)
from wield.sdk.gateway_types import (
    GATEWAY_EVENTS_PATH,
    GATEWAY_HEALTH_PATH,
    GATEWAY_PRIVACY_LOCK_PATH,
    GATEWAY_VRAM_PANIC_FREE_PATH,
    GatewayDiscovery,
)
from wield.sdk.media_types import AsrEngineKind, AsrJobRequest
from wield.tools.subtitle_studio.controller import parse_sse_lines

REPO_ROOT = Path(__file__).resolve().parents[2]
_SKIP_NO_EGL_EXIT_CODE = 77


def _make_paths(tmp_path: Path) -> WieldPaths:
    paths = resolve_paths(
        channel="wield-dev-test",
        env={"WIELD_HOME": str(tmp_path / "wield_home")},
        source_run=False,
    )
    paths.ensure_dirs()
    return paths


def _exe_name(stem: str) -> str:
    return f"{stem}.exe" if sys.platform == "win32" else stem


def _venv_python_path(env_dir: Path) -> Path:
    if sys.platform == "win32":
        return env_dir / "Scripts" / "python.exe"
    return env_dir / "bin" / "python"


# =============================================================================
# 1. Pure-Python Gateway Entrypoint, Dynamic Asset Resolution & Detached Boot
# =============================================================================


def test_gateway_entrypoint_and_boot_architecture_guards() -> None:
    """Verify `gateway/__main__.py` has zero GUI/CUDA imports and `gateway_boot.py` has zero gateway/Qt imports."""
    gw_main = REPO_ROOT / "packages" / "wield-gateway" / "src" / "wield" / "gateway" / "__main__.py"
    boot_mod = REPO_ROOT / "packages" / "wield-app" / "src" / "wield" / "core" / "gateway_boot.py"

    for path, forbidden in (
        (gw_main, {"pyside6", "shiboken6", "pyqt6", "torch", "onnxruntime", "sherpa_onnx", "wield.core"}),
        (boot_mod, {"pyside6", "shiboken6", "wield.gateway"}),
    ):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    name_lower = alias.name.lower()
                    root = name_lower.split(".")[0]
                    assert root not in forbidden and not any(
                        name_lower == f or name_lower.startswith(f"{f}.") for f in forbidden
                    ), f"Forbidden import {alias.name!r} in {path.name}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                mod_lower = node.module.lower()
                root = mod_lower.split(".")[0]
                assert root not in forbidden and not any(
                    mod_lower == f or mod_lower.startswith(f"{f}.") for f in forbidden
                ), f"Forbidden from-import {node.module!r} in {path.name}"


def test_gateway_dynamic_asr_asset_resolution_without_restart(tmp_path: Path) -> None:
    """Verify `SubprocessAsrWorkerRunner` resolves newly downloaded & config-overridden assets dynamically."""
    paths = _make_paths(tmp_path)
    cfg_file = config_path_for(paths)

    gw_cfg = GatewayConfig(
        channel="wield-dev-test",
        data_dir=paths.root,
        models_dir=paths.models,
        bin_dir=paths.bin,
        envs_dir=paths.envs,
        run_dir=paths.run,
        config_file=cfg_file,
    )
    arbitrator = VramArbitrator(job_backend=PerSlotJobManager())
    env_mgr = ComponentEnvManager(envs_dir=paths.envs)
    runner = SubprocessAsrWorkerRunner(
        config=gw_cfg,
        vram_arbitrator=arbitrator,
        env_manager=env_mgr,
    )

    media_file = tmp_path / "sample.mp4"
    media_file.write_bytes(b"FAKE-MEDIA")
    req = AsrJobRequest(
        job_id="test-job-1",
        media_path=str(media_file),
        language="zh",
        engine=AsrEngineKind.SENSEVOICE,
        model_id="sensevoice-small-int8",
        vad_enabled=True,
    )

    # 1. Before Model Hub downloads anything, missing ffmpeg or asr-cpu raises FileNotFoundError.
    with pytest.raises(FileNotFoundError):
        runner.build_command(req)

    # 2. Simulate Model Hub installing Essential Bundle AFTER gateway started (zero restart!).
    managed_ffmpeg = paths.bin / "ffmpeg" / _exe_name("ffmpeg")
    managed_ffmpeg.parent.mkdir(parents=True, exist_ok=True)
    managed_ffmpeg.write_bytes(b"FFMPEG")

    vad_file = paths.models / "vad" / "silero_vad_v5.onnx"
    vad_file.parent.mkdir(parents=True, exist_ok=True)
    vad_file.write_bytes(b"VAD")

    model_dir = paths.models / "asr" / "sensevoice-small-int8"
    model_dir.mkdir(parents=True, exist_ok=True)
    (model_dir / "model.int8.onnx").write_bytes(b"ONNX")
    (model_dir / "tokens.txt").write_text("a 0\n", encoding="utf-8")

    asr_env_dir = paths.envs / "asr-cpu"
    asr_env_py = _venv_python_path(asr_env_dir)
    asr_env_py.parent.mkdir(parents=True, exist_ok=True)
    (asr_env_dir / "pyvenv.cfg").write_text("home = /tmp\n", encoding="utf-8")
    asr_env_py.write_bytes(b"PY")

    argv, env = runner.build_command(req)
    assert Path(argv[0]) == asr_env_py
    assert argv[argv.index("--ffmpeg") + 1] == str(managed_ffmpeg)
    assert argv[argv.index("--vad-model") + 1] == str(vad_file)
    assert argv[argv.index("--model-dir") + 1] == str(model_dir)
    assert argv[argv.index("--num-threads") + 1] == "4"
    assert env["PYTHONUTF8"] == "1"
    assert env["PYTHONNOUSERSITE"] == "1"

    # 3. User updates config.toml with custom models_dir, manual ffmpeg path, and num_threads=6.
    alt_models = tmp_path / "non_system_models"
    alt_vad = alt_models / "vad" / "silero_vad_v5.onnx"
    alt_vad.parent.mkdir(parents=True, exist_ok=True)
    alt_vad.write_bytes(b"ALT-VAD")
    alt_model_dir = alt_models / "asr" / "sensevoice-small-int8"
    alt_model_dir.mkdir(parents=True, exist_ok=True)
    (alt_model_dir / "model.int8.onnx").write_bytes(b"ALT-ONNX")
    (alt_model_dir / "tokens.txt").write_text("b 1\n", encoding="utf-8")

    manual_ffmpeg = tmp_path / "custom_bin" / _exe_name("ffmpeg")
    manual_ffmpeg.parent.mkdir(parents=True, exist_ok=True)
    manual_ffmpeg.write_bytes(b"CUSTOM-FFMPEG")

    updated_cfg = WieldConfig(
        models_dir=str(alt_models),
        tool_paths={"ffmpeg": str(manual_ffmpeg)},
    )
    updated_cfg.asr.num_threads = 6
    save_config(updated_cfg, cfg_file)

    argv2, _env2 = runner.build_command(req)
    assert Path(argv2[argv2.index("--ffmpeg") + 1]).resolve() == manual_ffmpeg.resolve()
    assert Path(argv2[argv2.index("--vad-model") + 1]).resolve() == alt_vad.resolve()
    assert Path(argv2[argv2.index("--model-dir") + 1]).resolve() == alt_model_dir.resolve()
    assert argv2[argv2.index("--num-threads") + 1] == "6"


def test_bind_loopback_socket_falls_back_on_occupied_port_and_file_logging(tmp_path: Path) -> None:
    """Verify `bind_loopback_socket` falls back to ephemeral port when preferred port is occupied."""
    occupant = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    occupant.bind(("127.0.0.1", 0))
    occupant.listen(1)
    occupied_port = int(occupant.getsockname()[1])
    try:
        sock, actual_port = bind_loopback_socket("127.0.0.1", occupied_port)
        try:
            assert actual_port > 0
            assert actual_port != occupied_port
        finally:
            sock.close()
    finally:
        occupant.close()

    logs_dir = tmp_path / "logs"
    handlers = configure_gateway_logging(logs_dir)
    try:
        assert (logs_dir / "gateway.log").is_file()
    finally:
        for h in handlers:
            h.close()


def test_resolve_gateway_python_preserves_venv_symlink(tmp_path: Path) -> None:
    """Verify `resolve_gateway_python` does not dereference POSIX venv symlinks away from `.venv`."""
    base_py = tmp_path / "base" / "python3"
    base_py.parent.mkdir(parents=True)
    base_py.write_bytes(b"")
    venv_py = tmp_path / ".venv" / "bin" / "python"
    venv_py.parent.mkdir(parents=True)
    try:
        venv_py.symlink_to(base_py)
    except (OSError, NotImplementedError):
        # Windows without developer-mode symlink privilege: verify explicit path normalization still preserves path.
        venv_py.write_bytes(b"")
    resolved = resolve_gateway_python(venv_py, prefer_windowless=False)
    assert resolved == Path(os.path.abspath(str(venv_py)))
    assert resolved.parent.name == "bin"


def test_detached_loopback_gateway_bootstrap_sse_and_zero_orphan_shutdown(tmp_path: Path) -> None:
    """Spawn a real detached L1 Gateway (`127.0.0.1:0`), test `/healthz`, privacy lock SSE, and clean teardown."""
    paths = _make_paths(tmp_path)
    cfg_path = config_path_for(paths)
    save_config(WieldConfig(), cfg_path)

    # Occupy a port to exercise automatic fallback from preferred_port -> ephemeral port!
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    blocked_port = int(blocker.getsockname()[1])

    coordinator = GatewayCoordinator(
        paths,
        config_path=cfg_path,
        preferred_port=blocked_port,
        launched_by="core",
    )
    disc: GatewayDiscovery | None = None
    try:
        disc = coordinator.ensure_running(privacy_lock=False, timeout_s=10.0)
        assert disc.host == "127.0.0.1"
        assert disc.port > 0 and disc.port != blocked_port
        assert disc.pid > 0
        assert disc.create_time > 0.0
        assert disc.instance_id != ""
        assert disc.channel == "wield-dev-test"

        # Atomic discovery file on disk matches returned DTO and carries all expected fields.
        raw_disk = json.loads((paths.run / "gateway.json").read_text(encoding="utf-8"))
        assert raw_disk["host"] == "127.0.0.1"
        assert raw_disk["port"] == disc.port
        assert raw_disk["pid"] == disc.pid
        assert raw_disk["instance_id"] == disc.instance_id
        assert raw_disk["channel"] == "wield-dev-test"
        on_disk = read_gateway_discovery(paths.run)
        assert on_disk == disc

        # Anti-PID-reuse verification passes for live process and rejects tampered create_time.
        assert verify_discovery_process(disc) is True
        tampered = GatewayDiscovery(
            host=disc.host,
            port=disc.port,
            pid=disc.pid,
            create_time=disc.create_time + 999.0,
            instance_id=disc.instance_id,
            channel=disc.channel,
        )
        assert verify_discovery_process(tampered) is False

        # Single-Flight reuse: calling discover_live() and ensure_running() again reuses exact same PID.
        assert coordinator.discover_live() == disc
        reused = coordinator.ensure_running(privacy_lock=False, timeout_s=5.0)
        assert reused.pid == disc.pid
        assert reused.instance_id == disc.instance_id

        # Loopback /healthz, /internal/privacy-lock, /internal/events SSE, and /internal/vram/panic-free.
        health = probe_gateway_health(disc, expected_channel="wield-dev-test", timeout_s=1.0)
        assert health is not None
        assert health.status == "ok"
        assert health.privacy_lock is False

        with httpx.Client(base_url=disc.base_url, trust_env=False, timeout=3.0) as client:
            resp_lock = client.post(
                GATEWAY_PRIVACY_LOCK_PATH,
                json={"enabled": True, "reason": "integration_test"},
            )
            assert resp_lock.status_code == 200
            assert resp_lock.json()["enabled"] is True

            resp_health = client.get(GATEWAY_HEALTH_PATH)
            assert resp_health.status_code == 200
            assert resp_health.json()["privacy_lock"] is True

            # Read replayed SSE event (max_events=1, last_event_id=0) cleanly.
            with client.stream(
                "GET",
                GATEWAY_EVENTS_PATH,
                params={"last_event_id": 0, "max_events": 1},
            ) as sse_resp:
                assert sse_resp.status_code == 200
                events = list(parse_sse_lines(sse_resp.iter_lines()))
            assert len(events) == 1
            assert events[0].event_type == GatewayEventKind.PRIVACY_LOCK_CHANGED
            assert isinstance(events[0].payload, PrivacyLockChangedEvent)
            assert events[0].payload.enabled is True

            resp_panic = client.post(GATEWAY_VRAM_PANIC_FREE_PATH)
            assert resp_panic.status_code == 200

            # Fail-closed POST /internal/shutdown: missing, empty, or wrong instance_id -> 409 Conflict!
            assert client.post(GATEWAY_SHUTDOWN_PATH).status_code == 409
            assert client.post(GATEWAY_SHUTDOWN_PATH, json={"instance_id": ""}).status_code == 409
            assert client.post(GATEWAY_SHUTDOWN_PATH, json={"instance_id": "wrong-id"}).status_code == 409
            assert client.get(GATEWAY_HEALTH_PATH).status_code == 200

        # Gateway log file created cleanly (pythonw-safe logging).
        assert (paths.logs / "gateway.log").is_file()
    finally:
        blocker.close()
        stopped = coordinator.shutdown_owned(timeout_s=5.0)
        if disc is not None:
            assert stopped is True
            assert not psutil.pid_exists(disc.pid), f"Orphan gateway PID {disc.pid} still alive!"
            assert not (paths.run / "gateway.json").exists()


def test_request_quit_for_update_stops_lingering_gateway_when_l0_absent(tmp_path: Path) -> None:
    """Verify `--quit-for-update` shuts down a live channel L1 Gateway even when L0 is not running."""
    paths = _make_paths(tmp_path)
    cfg_path = config_path_for(paths)
    save_config(WieldConfig(), cfg_path)

    coordinator = GatewayCoordinator(
        paths,
        config_path=cfg_path,
        preferred_port=0,
        launched_by="core",
    )
    disc: GatewayDiscovery | None = None
    try:
        disc = coordinator.ensure_running(privacy_lock=False, timeout_s=10.0)
        assert (paths.run / "gateway.json").is_file()
        assert psutil.pid_exists(disc.pid)

        rc = request_quit_for_update(
            "wield-dev-test",
            paths=paths,
            pipe_name="wield-unit-absent-pipe",
            mutex_exists_fn=lambda _m: False,
            send_fn=lambda _p, _reqs: None,
        )
        assert rc == 0
        assert not psutil.pid_exists(disc.pid), f"Lingering gateway PID {disc.pid} survived quit-for-update"
        assert not (paths.run / "gateway.json").exists()
    finally:
        if disc is not None and psutil.pid_exists(disc.pid):
            coordinator.shutdown_owned(timeout_s=5.0)


# =============================================================================
# 2. Isolated Offscreen GUI End-to-End `WieldDesktopShell` Verification
# =============================================================================


def _exec_gui_case_in_subprocess(func_name: str, tmp_path: Path) -> None:
    """Execute a real PySide6 offscreen GUI test in an isolated child process (keeps parent Qt-free)."""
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
        "spec = importlib.util.spec_from_file_location('_wield_app_integration_gui_child', sys.argv[1])\n"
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


def _gui_case_full_desktop_shell_e2e(tmp_path: Path) -> None:
    from PySide6.QtCore import QCoreApplication
    from PySide6.QtWidgets import QApplication

    from wield.media.mpv_backend import MpvSubprocessPlayer
    from wield.platform import NullWindowChromeBackend
    from wield.workbench.app_shell import WieldDesktopShell

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    app = cast(QApplication, app)

    # 1. Full desktop shell with real detached L1 Gateway (`127.0.0.1:0`) & installed `$INSTDIR` legal docs.
    fake_instdir = tmp_path / "fake_instdir"
    fake_instdir.mkdir(parents=True)
    fake_launcher = fake_instdir / "wield-dev-test.exe"
    fake_launcher.write_bytes(b"")
    (fake_instdir / "LICENSE").write_text("MIT License\nCopyright (c) 2026 WIELD\n", encoding="utf-8")
    (fake_instdir / "THIRD-PARTY-NOTICES.txt").write_text(
        "PySide6-Essentials LGPL-3.0-only notice\nhttps://download.qt.io/official_releases/qt/\n",
        encoding="utf-8",
    )

    paths = _make_paths(tmp_path / "run1")
    win_states: list[bool] = []
    shell = WieldDesktopShell(
        paths=paths,
        version="0.1.0-dev.202612061400",
        launcher_exe=fake_launcher,
        hide_on_close=True,
        chrome_backend=NullWindowChromeBackend(),
        backdrop="none",
        on_window_state_change=win_states.append,
        auto_start_gateway=True,
        gateway_preferred_port=0,
    )
    gw_pid: int | None = None
    try:
        dock = shell.main_dock
        assert dock.registered_module_ids() == (
            "subtitle_studio",
            "ai_workbench",
            "glossary_hub",
            "model_hub",
            "task_queue",
            "settings_center",
        )
        assert dock.active_module_id == "subtitle_studio"
        assert dock.windowTitle().startswith("WIELD Dev Test")
        from wield.core.llm_client import HttpLlmStreamingClient

        assert isinstance(shell.llm_streaming_client, HttpLlmStreamingClient)
        assert shell.ai_workbench.controller._llm_client is shell.llm_streaming_client

        shell.present()
        QCoreApplication.processEvents()
        assert shell.is_window_open() is True
        assert win_states and win_states[-1] is True

        # Wait for background detached L1 Gateway to connect and update status bar.
        deadline = time.monotonic() + 12.0
        while time.monotonic() < deadline:
            QCoreApplication.processEvents()
            if shell.gateway_discovery is not None and "● 网关 :" in dock.status_bar.gateway_label.text():
                break
            time.sleep(0.05)

        disc = shell.gateway_discovery
        assert disc is not None, "Background L1 Gateway bootstrap did not connect in time"
        gw_pid = disc.pid
        assert f"● 网关 :{disc.port}" == dock.status_bar.gateway_label.text()
        assert shell.llm_streaming_client.base_url == disc.base_url
        assert shell.ai_workbench.controller.gateway_base_url == disc.base_url
        assert shell.settings_center.llm_page.gateway_api_section.base_url_field.text() == f"{disc.base_url}/v1"

        # Module switching: subtitle_studio -> ai_workbench -> glossary_hub -> model_hub -> settings_center.
        dock.activate_module("ai_workbench")
        assert dock.active_module_id == "ai_workbench"
        shell.ai_workbench.open_llm_settings_requested.emit()
        QCoreApplication.processEvents()
        assert dock.active_module_id == "settings_center"
        assert shell.settings_center.panel.current_category == "llm"

        # Saving LLM providers in Settings updates BOTH AiWorkbench providers AND Subtitle Studio options menu!
        shell.settings_center.llm_page.add_preset_provider("local-openai")
        shell.settings_center.llm_page.name_input.setText("本机测试网关")
        shell.settings_center.llm_page.model_combo.setEditText("qwen3-8b")
        assert shell.settings_center.panel.save_settings() is True
        QCoreApplication.processEvents()
        assert any(p.display_name == "本机测试网关" for p in shell.ai_workbench.controller.list_providers())
        sub_provider_actions = shell.subtitle_studio.right_sidebar.translate_provider_menu.actions()
        chosen_act = next(
            (a for a in sub_provider_actions if "本机测试网关" in a.text() and "跟随默认" not in a.text()), None
        )
        assert chosen_act is not None, [a.text() for a in sub_provider_actions]
        chosen_act.trigger()
        QCoreApplication.processEvents()
        assert shell.subtitle_studio.controller.selected_translation_provider_id != ""
        assert shell.subtitle_studio._build_translation_options().model == "qwen3-8b"

        dock.activate_module("glossary_hub")
        assert dock.active_module_id == "glossary_hub"
        dock.activate_module("model_hub")
        assert dock.active_module_id == "model_hub"
        dock.activate_module("settings_center")
        assert dock.active_module_id == "settings_center"

        # Issue #54: Glossary Hub & Subtitle Studio share GlossaryStore + cross-module signal sync (zero cross-imports).
        gset = shell.glossary_hub.controller.create_glossary("声优电台联动词表")
        shell.glossary_hub.controller.add_entry(
            gset.glossary_id,
            source_term="羊宮妃那",
            target_term="羊宫妃那",
        )
        QCoreApplication.processEvents()
        assert [g.glossary_id for g in shell.subtitle_studio.controller.list_available_glossaries()] == [
            gset.glossary_id
        ]
        shell.subtitle_studio.open_module_requested.emit("glossary_hub")
        QCoreApplication.processEvents()
        assert dock.active_module_id == "glossary_hub"

        # Settings legal documents loaded from `$INSTDIR` and non-empty.
        assert "MIT License" in shell.settings_center.panel.license_viewer.toPlainText()
        assert "PySide6-Essentials" in shell.settings_center.panel.notices_viewer.toPlainText()

        # Theme hot-switching in Settings updates WieldTheme and config.toml.
        light_idx = shell.settings_center.panel.theme_combo.findData("light")
        assert light_idx >= 0
        shell.settings_center.panel.theme_combo.setCurrentIndex(light_idx)
        QCoreApplication.processEvents()
        assert shell.theme.mode == "light"
        assert load_config(config_path_for(paths)).theme == "light"

        # Cross-module host routing: subtitle_studio.open_module_requested("model_hub") -> activates model_hub!
        dock.activate_module("subtitle_studio")
        assert dock.active_module_id == "subtitle_studio"
        shell.subtitle_studio.open_module_requested.emit("model_hub")
        QCoreApplication.processEvents()
        assert dock.active_module_id == "model_hub"

        # Issue #52 routing: "settings_center:logs" activates Settings Center straight on the "logs" tab,
        # and Settings Center "model_hub" CTA routes back to Model Hub (zero cross-tool imports).
        shell.subtitle_studio.open_module_requested.emit("settings_center:logs")
        QCoreApplication.processEvents()
        assert dock.active_module_id == "settings_center"
        assert shell.settings_center.panel.current_category == "logs"
        shell.settings_center.open_module_requested.emit("model_hub")
        QCoreApplication.processEvents()
        assert dock.active_module_id == "model_hub"

        # Clicking status bar `后台: N` opens the unified `task_queue` management page.
        dock.status_bar.jobs_button.click()
        QCoreApplication.processEvents()
        assert dock.active_module_id == "task_queue"
        dock.activate_module("model_hub")
        QCoreApplication.processEvents()

        # Asset download readiness sync: placing mpv.exe & emitting asset_changed updates SubtitleStudio player path,
        # and placing an ASR model & emitting asset_changed refreshes Settings Center's installed-only ASR dropdown!
        assert shell.settings_center.panel.asr_model_options() == ()
        sv_dir = paths.models / "asr" / "sensevoice-small-int8"
        sv_dir.mkdir(parents=True, exist_ok=True)
        (sv_dir / "model.int8.onnx").write_bytes(b"sv")
        (sv_dir / "tokens.txt").write_text("a 0\n", encoding="utf-8")
        shell.model_hub.asset_changed.emit("sensevoice-small-int8")
        QCoreApplication.processEvents()
        assert [opt.model_id for opt in shell.settings_center.panel.asr_model_options()] == [
            "sensevoice-small-int8",
        ]

        mpv_bin = paths.bin / "mpv" / _exe_name("mpv")
        mpv_bin.parent.mkdir(parents=True, exist_ok=True)
        mpv_bin.write_bytes(b"MPV-BIN")
        shell.model_hub.asset_changed.emit("mpv-win64")
        QCoreApplication.processEvents()
        player = shell.subtitle_studio.controller.player
        assert isinstance(player, MpvSubprocessPlayer)
        assert player._mpv_path is not None and player._mpv_path.resolve() == mpv_bin.resolve()

        # Fail-closed Privacy Lock toggle propagates to config.toml, ModelHub, GlossaryHub, AiWorkbench, AND L1!
        dock.set_privacy_lock(True, emit_signal=True)
        QCoreApplication.processEvents()
        assert load_config(config_path_for(paths)).privacy_lock is True
        assert shell.model_hub.controller.privacy_lock is True
        assert shell.glossary_hub.controller.privacy_lock is True
        assert shell.ai_workbench.controller.privacy_lock is True

        gw_deadline = time.monotonic() + 4.0
        gw_locked = False
        while time.monotonic() < gw_deadline:
            with httpx.Client(base_url=disc.base_url, trust_env=False, timeout=1.0) as client:
                r = client.get(GATEWAY_PRIVACY_LOCK_PATH)
                if r.status_code == 200 and r.json().get("enabled") is True:
                    gw_locked = True
                    break
            time.sleep(0.05)
        assert gw_locked is True, "Privacy Lock toggle did not propagate to L1 Gateway"

        # Pause live background telemetry polling and join any in-flight poll before asserting synthetic VRAM snapshots.
        shell._stop_resource_telemetry()
        vram_t = shell._vram_poll_thread
        if vram_t is not None and vram_t.is_alive():
            vram_t.join(timeout=2.0)
        QCoreApplication.processEvents()

        # Live SSE / GatewayEvent fan-out updates GlobalStatusBar (VRAM + active jobs) cleanly.
        shell.apply_gateway_event(
            GatewayEvent(
                event_type=GatewayEventKind.VRAM_UPDATED,
                timestamp_utc="2026-12-06T14:00:00Z",
                sequence=100,
                payload=VramTelemetryEvent(
                    timestamp_utc="2026-12-06T14:00:00Z",
                    dedicated_used_mb=2048,
                    dedicated_total_mb=8192,
                    shared_used_mb=0,
                    active_slots=("slot:asr-batch",),
                ),
            )
        )
        shell.apply_gateway_event(
            GatewayEvent(
                event_type=GatewayEventKind.ASR_JOB_STARTED,
                timestamp_utc="2026-12-06T14:00:01Z",
                sequence=101,
                payload=AsrJobStartedEvent(
                    timestamp_utc="2026-12-06T14:00:01Z",
                    job_id="job-shell-1",
                    media_path="sample.mp4",
                    language="zh",
                    engine=AsrEngineKind.SENSEVOICE,
                    model_id="sensevoice-small-int8",
                ),
            )
        )
        QCoreApplication.processEvents()
        vram_text = dock.status_bar.vram_label.text()
        assert vram_text.startswith("GPU ") and "2.0/8.0G" in vram_text, vram_text
        assert "CPU 模式" not in vram_text
        assert dock.status_bar.active_job_count == 1

        # Canonical `/internal/vram/status` JSON snapshot updates GPU utilization, VRAM, and compact model label.
        shell._apply_vram_status_snapshot(
            {
                "telemetry": {
                    "available": True,
                    "backend": "nvml+pdh",
                    "gpu_name": "Synthetic Discrete GPU",
                    "gpu_util_percent": 38,
                    "dedicated_total_mb": 12288,
                    "dedicated_used_mb": 6144,
                    "shared_used_mb": 0,
                },
                "active_slots": ["slot-001"],
                "slots": [
                    {
                        "slot_id": "slot-001",
                        "capability": "slot:asr-batch",
                        "model_id": "qwen3_asr_torch:qwen3-asr-1.7b-hf",
                    }
                ],
            }
        )
        assert "GPU 38% · 6.0/12.0G" in dock.status_bar.vram_label.text()
        assert "qwen3-asr-1.7b-hf" in dock.status_bar.model_label.text()
        assert "内存 " in dock.status_bar.mem_label.text()

        # Visibility-guarded resource telemetry timer runs while visible and pauses when hidden to tray.
        shell.present()
        QCoreApplication.processEvents()
        assert shell._telemetry_timer.isActive() is True

        shell.apply_gateway_event(
            GatewayEvent(
                event_type=GatewayEventKind.ASR_JOB_COMPLETED,
                timestamp_utc="2026-12-06T14:00:02Z",
                sequence=102,
                payload=AsrJobCompletedEvent(
                    timestamp_utc="2026-12-06T14:00:02Z",
                    job_id="job-shell-1",
                    media_key="mk-1",
                    segment_count=2,
                    duration_ms=4000,
                    engine=AsrEngineKind.SENSEVOICE,
                    model_id="sensevoice-small-int8",
                ),
            )
        )
        QCoreApplication.processEvents()
        assert dock.status_bar.active_job_count == 0

        # Pane visibility persistence (Subtitle Studio uses immersive player bar -> bottom_bar is None).
        dock.activate_module("subtitle_studio")
        assert dock.is_bottom_bar_visible("subtitle_studio") is False
        assert dock._bottom_toggle_btn.isVisibleTo(dock) is False
        dock.set_left_sidebar_visible(False)
        dock.set_right_sidebar_visible(False)
        QCoreApplication.processEvents()

        # Hide-to-tray on close reports windowOpen=False, pauses telemetry polling, and keeps L1 Gateway warm.
        dock.close()
        QCoreApplication.processEvents()
        assert shell.is_window_open() is False
        assert shell._telemetry_timer.isActive() is False
        assert win_states[-1] is False
        assert psutil.pid_exists(gw_pid), "Hide-to-tray must keep detached L1 Gateway alive"
    finally:
        # Simulate explicit Tray Quit: shuts down L0-owned gateway cleanly with 0 orphans & unlinks gateway.json.
        shell.close_all(shutdown_gateway=False, shutdown_owned_gateway=True)
        QCoreApplication.processEvents()

    assert shell.is_closed is True
    if gw_pid is not None:
        assert not psutil.pid_exists(gw_pid), f"Orphan gateway PID {gw_pid} survived close_all"
    assert not (paths.run / "gateway.json").exists()

    # Verify persisted pane visibility & privacy_lock survived reload in a second fail-closed boot!
    persisted = load_config(config_path_for(paths))
    assert persisted.privacy_lock is True
    assert persisted.subtitle_studio.left_sidebar_visible is False
    assert persisted.subtitle_studio.right_sidebar_visible is False

    # 2. Fail-closed initial boot when config.toml has privacy_lock=True.
    shell2 = WieldDesktopShell(
        paths=paths,
        version="0.1.0-dev.202612061400",
        launcher_exe=fake_launcher,
        hide_on_close=True,
        chrome_backend=NullWindowChromeBackend(),
        backdrop="none",
        auto_start_gateway=False,
    )
    try:
        assert shell2.main_dock.is_privacy_lock_enabled() is True
        assert shell2.model_hub.controller.privacy_lock is True
        assert shell2.glossary_hub.controller.privacy_lock is True
        assert shell2.ai_workbench.controller.privacy_lock is True
        assert shell2.main_dock.is_left_sidebar_visible() is False
        assert shell2.main_dock.is_right_sidebar_visible() is False
        assert shell2.main_dock.is_bottom_bar_visible("subtitle_studio") is False
    finally:
        shell2.close_all(shutdown_gateway=False)
        QCoreApplication.processEvents()

    # Verify SQLite WAL checkpoint left a valid readable workspace database.
    assert (paths.workspace / "workspace.db").is_file()

    # 3. Verify AA_DontCreateNativeWidgetSiblings + restrained default accent (not hijacked by #E81123).
    from PySide6.QtCore import Qt

    from wield.ui_kit.tokens import DEFAULT_ACCENT_DARK, DEFAULT_ACCENT_LIGHT

    assert QCoreApplication.testAttribute(Qt.ApplicationAttribute.AA_DontCreateNativeWidgetSiblings) is True

    class _RedAccentBackend(NullWindowChromeBackend):
        def read_system_accent_hex(self) -> str | None:
            return "#E81123"

    paths_red = _make_paths(tmp_path / "run_red")
    save_config(WieldConfig(theme="light", follow_system_accent=False), config_path_for(paths_red))
    shell_red = WieldDesktopShell(
        paths=paths_red,
        version="0.1.0-dev.202612061400",
        launcher_exe=fake_launcher,
        hide_on_close=True,
        chrome_backend=_RedAccentBackend(),
        backdrop="none",
        auto_start_gateway=False,
    )
    try:
        assert shell_red.config.follow_system_accent is False
        assert shell_red.theme.use_system_accent is False
        assert shell_red.theme.tokens.accent_primary == DEFAULT_ACCENT_LIGHT
        assert shell_red.main_dock.standalone_actions_visible is False
        assert (
            shell_red.subtitle_studio.main_widget.video_surface.testAttribute(Qt.WidgetAttribute.WA_NativeWindow)
            is False
        )
        shell_red.theme.set_mode("dark", app=app)
        assert shell_red.theme.tokens.accent_primary == DEFAULT_ACCENT_DARK
    finally:
        shell_red.close_all(shutdown_gateway=False)
        QCoreApplication.processEvents()


@pytest.mark.gui
def test_wield_desktop_shell_end_to_end_offscreen(tmp_path: Path) -> None:
    """Verify full 3-module `WieldDesktopShell` wiring, gateway sync, privacy lock, and teardown offscreen."""
    _exec_gui_case_in_subprocess("_gui_case_full_desktop_shell_e2e", tmp_path)
    assert "PySide6" not in sys.modules
