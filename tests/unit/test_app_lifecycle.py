"""Quiet, offscreen unit tests for `wield.core.lifecycle` and `wield.entrypoint` GUI flags."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
import uuid

import pytest

from wield.core import lifecycle
from wield.core.paths import resolve_paths
from wield.entrypoint import main


def test_channel_identifiers_pipe_and_mutex_isolation() -> None:
    assert lifecycle.channel_display_name("wield") == "WIELD"
    assert lifecycle.channel_display_name("wield-sandbox") == "WIELD Sandbox"
    assert lifecycle.channel_display_name("wield-test") == "WIELD Test"

    assert lifecycle.mutex_name_for_channel("wield") == "Local\\WieldSingleInstance-wield"
    assert lifecycle.mutex_name_for_channel("wield-sandbox") == "Local\\WieldSingleInstance-wield-sandbox"
    assert lifecycle.mutex_name_for_channel("wield-test") == "Local\\WieldSingleInstance-wield-test"

    pipe_prod = lifecycle.control_pipe_name("wield", username="Alice")
    pipe_dev = lifecycle.control_pipe_name("wield-sandbox", username="Alice")
    pipe_test = lifecycle.control_pipe_name("wield-test", username="Alice")
    pipe_bob = lifecycle.control_pipe_name("wield-sandbox", username="Bob")

    assert pipe_prod.startswith("wield-ctrl-") and len(pipe_prod) == len("wield-ctrl-") + 12
    assert len({pipe_prod, pipe_dev, pipe_test, pipe_bob}) == 4
    # Username normalization is case-insensitive
    assert pipe_dev == lifecycle.control_pipe_name("wield-sandbox", username="alice")
    assert (
        lifecycle.control_pipe_full_path("wield-sandbox", username="alice", platform="win32")
        == f"\\\\.\\pipe\\{pipe_dev}"
    )


def test_control_frame_codec_rejects_pickle_and_malformed_payloads() -> None:
    encoded = lifecycle.encode_control_frame({"type": "quit_for_update", "sender_pid": 42})
    assert encoded.endswith(b"\n")
    decoded = lifecycle.decode_control_frame(encoded)
    assert decoded["type"] == "quit_for_update"
    assert decoded["sender_pid"] == 42

    for bad in (
        b"\x80\x04\x95\x05\x00\x00\x00\x00\x00\x00\x00\x8c\x01x\x94.",
        b"[1, 2, 3]",
        b"{}",
        b'{"type": ""}',
        b'{"ok": "yes"}',
        b'{"type": "ping"}\x00',
        b"   ",
    ):
        with pytest.raises(lifecycle.ControlFrameError):
            lifecycle.decode_control_frame(bad)


def test_runtime_window_and_instance_atomic_state_files(tmp_path: Path) -> None:
    paths = resolve_paths(channel="wield-sandbox", env={"WIELD_HOME": str(tmp_path)})
    paths.ensure_dirs()

    win_path = lifecycle.write_runtime_window_state(
        paths,
        pid=1234,
        launcher_pid=1200,
        window_open=True,
        updated_at="2026-12-06T12:00:00Z",
    )
    inst_path = lifecycle.write_running_instance_state(
        paths,
        pid=1234,
        launcher_pid=1200,
        version="0.1.0-dev.202612061200",
        exec_path="wield-sandbox.exe",
    )

    win_data = json.loads(win_path.read_text(encoding="utf-8"))
    assert win_data == {
        "pid": 1234,
        "launcherPid": 1200,
        "channel": "wield-sandbox",
        "windowOpen": True,
        "updatedAt": "2026-12-06T12:00:00Z",
    }
    inst_data = json.loads(inst_path.read_text(encoding="utf-8"))
    assert inst_data == {
        "pid": 1234,
        "launcherPid": 1200,
        "channel": "wield-sandbox",
        "version": "0.1.0-dev.202612061200",
        "execPath": "wield-sandbox.exe",
    }

    # Another PID must not delete our running-instance.json
    lifecycle.clear_runtime_state_on_exit(paths, pid=9999, launcher_pid=9900)
    assert inst_path.is_file()

    # Matching PID clears running-instance.json and sets windowOpen=false
    lifecycle.clear_runtime_state_on_exit(paths, pid=1234, launcher_pid=1200)
    assert not inst_path.is_file()
    win_after = json.loads(win_path.read_text(encoding="utf-8"))
    assert win_after["windowOpen"] is False


def test_request_quit_for_update_exit_codes() -> None:
    # 1. No instance running (pipe unreachable, mutex absent) -> exit 0
    assert (
        lifecycle.request_quit_for_update(
            "wield-sandbox",
            pipe_name="wield-test-none",
            mutex_exists_fn=lambda _m: False,
            send_fn=lambda _p, _reqs: None,
        )
        == 0
    )

    # 2. Mutex held but pipe unreachable -> exit 5
    assert (
        lifecycle.request_quit_for_update(
            "wield-sandbox",
            pipe_name="wield-test-dead",
            mutex_exists_fn=lambda _m: True,
            send_fn=lambda _p, _reqs: None,
        )
        == 5
    )

    # 3. Primary reports busy -> exit 3
    assert (
        lifecycle.request_quit_for_update(
            "wield-sandbox",
            pipe_name="wield-test-busy",
            mutex_exists_fn=lambda _m: True,
            send_fn=lambda _p, _reqs: [{"ok": False, "status": "busy", "reason": "encoding"}],
        )
        == 3
    )

    # 4. Primary acknowledges graceful quit -> exit 0
    assert (
        lifecycle.request_quit_for_update(
            "wield-sandbox",
            pipe_name="wield-test-ok",
            mutex_exists_fn=lambda _m: True,
            send_fn=lambda _p, _reqs: [{"ok": True, "status": "quitting", "primary_pid": 555}],
        )
        == 0
    )


def test_forward_activate_grants_foreground_right_before_activate() -> None:
    events: list[tuple[str, Any]] = []

    def fake_send(_pipe: str, reqs: list[Any]) -> list[dict[str, Any]]:
        req_type = reqs[0]["type"]
        events.append(("send", req_type))
        if req_type == "hello":
            return [{"ok": True, "primary_pid": 7777}]
        return [{"ok": True, "status": "activated"}]

    def fake_allow_fg(pid: int) -> bool:
        events.append(("allow_fg", pid))
        return True

    ok = lifecycle.forward_activate_to_primary(
        "wield-sandbox",
        show_window=True,
        pipe_name="wield-test-act",
        allow_fg_fn=fake_allow_fg,
        send_fn=fake_send,
    )
    assert ok is True
    assert events == [("send", "hello"), ("allow_fg", 7777), ("send", "activate")]


def test_resolve_runtime_version_and_channel_icons(tmp_path: Path) -> None:
    launcher_dir = tmp_path / "inst"
    launcher_dir.mkdir()
    launcher_exe = launcher_dir / "wield-sandbox.exe"
    launcher_exe.write_bytes(b"")
    (launcher_dir / "VERSION.txt").write_text("0.1.0-dev.202612061230\n", encoding="utf-8", newline="\n")

    assert lifecycle.resolve_runtime_version(launcher_exe=launcher_exe, env={}) == "0.1.0-dev.202612061230"
    assert lifecycle.resolve_runtime_version(launcher_exe=launcher_exe, env={"WIELD_APP_VERSION": "0.1.1"}) == "0.1.1"

    icon_prod = lifecycle.resolve_channel_icon_path("wield")
    icon_dev = lifecycle.resolve_channel_icon_path("wield-sandbox")
    assert icon_prod is not None and icon_prod.name == "icon.ico"
    assert icon_dev is not None and icon_dev.name == "icon-dev.ico"


def test_entrypoint_quit_for_update_and_quiet_gui_flags(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("WIELD_QUIET", "1")
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("WIELD_HOME", str(tmp_path))

    # --quit-for-update wins even when launcher prefixes --gui
    called: list[str] = []
    monkeypatch.setattr(
        "wield.entrypoint.request_quit_for_update",
        lambda ch: called.append(ch) or 0,
    )
    assert main(["--channel", "wield-sandbox", "--gui", "--quit-for-update"]) == 0
    assert called == ["wield-sandbox"]

    # --gui / --background in quiet test mode return 0 without creating real tray/mutex
    assert main(["--channel", "wield-sandbox", "--gui"]) == 0
    assert main(["--channel", "wield-sandbox", "--gui", "--background"]) == 0


def _run_offscreen_qt_snippet(script: str, tmp_path: Path) -> Any:
    import os
    import subprocess
    import sys

    env = dict(os.environ)
    env["WIELD_QUIET"] = "1"
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["WIELD_HOME"] = str(tmp_path)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [sys.executable, "-B", "-c", script],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0,
        timeout=30.0,
        check=False,
    )


def test_control_pipe_server_roundtrip_offscreen(tmp_path: Path) -> None:
    """Verify QLocalServer UserAccessOption NDJSON control plane (zero QtWidgets/EGL dependency)."""
    pipe_name = f"wield-unit-{uuid.uuid4().hex[:12]}"
    script = f"""
from PySide6.QtCore import QCoreApplication
from PySide6.QtNetwork import QLocalSocket
from wield.core import lifecycle

app = QCoreApplication([])
activated_calls = []
quit_requested = []
busy_flag = [False]

server = lifecycle.ControlPipeServer(
    {pipe_name!r},
    channel="wield-test",
    version="0.1.0-dev.202612061230",
    callbacks=lifecycle.ControlServerCallbacks(
        on_activate=activated_calls.append,
        on_quit_for_update=lambda: quit_requested.append(True),
        is_busy=lambda: (busy_flag[0], "job active" if busy_flag[0] else ""),
        is_window_open=lambda: False,
    ),
)
assert server.start() is True
try:
    def _roundtrip(req):
        sock = QLocalSocket()
        sock.connectToServer({pipe_name!r})
        assert sock.waitForConnected(1000)
        sock.write(lifecycle.encode_control_frame(req))
        sock.flush()
        for _ in range(40):
            QCoreApplication.processEvents()
            if sock.bytesAvailable() > 0 or sock.waitForReadyRead(25):
                break
        data = bytes(sock.readAll().data())
        sock.disconnectFromServer()
        sock.close()
        return lifecycle.decode_control_frame(data.splitlines()[0])

    hello = _roundtrip({{"type": "hello"}})
    assert hello["ok"] is True
    assert hello["channel"] == "wield-test"

    act = _roundtrip({{"type": "activate", "show_window": True}})
    assert act["ok"] is True
    QCoreApplication.processEvents()
    assert activated_calls == [True]

    busy_flag[0] = True
    busy_resp = _roundtrip({{"type": "quit_for_update"}})
    assert busy_resp["ok"] is False
    assert busy_resp["status"] == "busy"

    busy_flag[0] = False
    quit_resp = _roundtrip({{"type": "quit_for_update"}})
    assert quit_resp["ok"] is True
    assert quit_resp["status"] == "quitting"
finally:
    server.stop()
    QCoreApplication.processEvents()
"""
    res = _run_offscreen_qt_snippet(script, tmp_path)
    assert res.returncode == 0, f"offscreen QLocalServer test failed:\nstdout={res.stdout}\nstderr={res.stderr}"


@pytest.mark.gui
def test_placeholder_window_hides_to_tray_on_close(tmp_path: Path) -> None:
    """Verify placeholder QMainWindow hides to tray on close in an isolated offscreen Qt process."""
    import sys

    script = """
import os
from PySide6.QtCore import QCoreApplication
from PySide6.QtWidgets import QApplication
from wield.core import lifecycle
from wield.core.paths import resolve_paths

app = QApplication([])
paths = resolve_paths(channel="wield-test", env={"WIELD_HOME": os.environ["WIELD_HOME"]})
paths.ensure_dirs()

window_states = []
quit_requested = []
icon = lifecycle._build_channel_qicon("wield-test")
win = lifecycle.create_placeholder_window(
    paths=paths,
    version="0.1.0-dev.202612061230",
    icon=icon,
    on_window_state_change=window_states.append,
    on_request_quit=lambda: quit_requested.append(True),
)
try:
    win.show()
    QCoreApplication.processEvents()
    assert win.windowTitle() == "WIELD Test"
    assert window_states[-1] is True, window_states
    win.close()
    QCoreApplication.processEvents()
    assert not win.isVisible()
    assert window_states[-1] is False, window_states
finally:
    win.allow_real_close()
    win.close()
    QCoreApplication.processEvents()
"""
    res = _run_offscreen_qt_snippet(script, tmp_path)
    if res.returncode != 0 and sys.platform.startswith("linux") and "libEGL.so.1" in res.stderr:
        pytest.skip("headless Linux runner lacks libEGL.so.1 required by PySide6.QtWidgets")
    assert res.returncode == 0, f"offscreen QtWidgets window test failed:\nstdout={res.stdout}\nstderr={res.stderr}"


def test_format_and_report_startup_error_logs_traceback_and_respects_quiet_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from wield.core.db import SchemaMigrationError
    from wield.core.logging_setup import APP_LOG_FILENAME, close_app_logging, configure_app_logging

    paths = resolve_paths(channel="wield-test", env={"WIELD_HOME": str(tmp_path / "home")})
    paths.ensure_dirs()
    configure_app_logging(paths.logs, force_in_quiet=True)
    try:
        schema_exc: BaseException | None = None
        try:
            raise SchemaMigrationError(
                "Database schema version 2 is newer than supported version 1; refusing to downgrade."
            )
        except SchemaMigrationError as exc:
            schema_exc = exc
        assert schema_exc is not None

        shown: list[tuple[str, str]] = []
        title, message = lifecycle.report_startup_error(
            schema_exc,
            paths=paths,
            show_dialog=lambda t, m: shown.append((t, m)),
        )
        assert title == "WIELD Test 启动失败"
        assert "工作区数据库版本高于当前程序支持的版本" in message
        assert "SchemaMigrationError" in message
        assert str(paths.logs / APP_LOG_FILENAME) in message
        assert shown == [(title, message)]

        log_text = (paths.logs / APP_LOG_FILENAME).read_text(encoding="utf-8")
        assert "Failed to initialize or present WieldDesktopShell" in log_text
        assert "SchemaMigrationError" in log_text
        assert "refusing to downgrade" in log_text

        # In quiet test mode with no injected dialog handler, report_startup_error must never block on QMessageBox.
        monkeypatch.setenv("WIELD_QUIET", "1")
        generic_title, generic_message = lifecycle.report_startup_error(
            RuntimeError("unexpected init failure"),
            paths=paths,
        )
        assert generic_title == "WIELD Test 启动失败"
        assert "打开主工作台时发生异常" in generic_message
        assert "unexpected init failure" in generic_message

        # QT_QPA_PLATFORM=offscreen alone (without WIELD_QUIET) must also stay quiet and never block.
        monkeypatch.delenv("WIELD_QUIET", raising=False)
        monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
        offscreen_title, offscreen_message = lifecycle.report_startup_error(
            RuntimeError("offscreen init failure"),
            paths=paths,
        )
        assert offscreen_title == "WIELD Test 启动失败"
        assert "offscreen init failure" in offscreen_message
    finally:
        close_app_logging()


def test_shell_presentation_guard_blocks_reentry_and_exits_cleanly_on_quit_during_error() -> None:
    guard = lifecycle._ShellPresentationGuard()
    ensure_calls = 0
    closed_calls = 0
    reentry_results: list[bool] = []

    def _failing_ensure() -> None:
        nonlocal ensure_calls
        ensure_calls += 1
        raise RuntimeError("schema mismatch")

    def _on_error_simulating_reentry_and_quit_for_update(_exc: BaseException) -> None:
        # Clicking tray icon while modal error dialog is open must NOT re-enter `_ensure_shell()`.
        reentry_results.append(
            guard.present_safely(
                ensure_and_present=_failing_ensure,
                record_window_closed=lambda: None,
                on_error=lambda _e: None,
            )
        )
        # Running the installer triggers `--quit-for-update` -> `_graceful_quit()` while dialog is open.
        assert guard.mark_quitting() is True
        assert guard.mark_quitting() is False

    presented = guard.present_safely(
        ensure_and_present=_failing_ensure,
        record_window_closed=lambda: None,
        on_error=_on_error_simulating_reentry_and_quit_for_update,
    )
    assert presented is False
    assert ensure_calls == 1, "Re-entrant activate during startup error dialog must not re-invoke shell init"
    assert reentry_results == [False]
    # After quitting during startup error dialog, run_gui_app must NOT enter `app.exec()` even if tray existed!
    assert guard.event_loop_decision(background=False, presented=False, has_tray=True) == (False, lifecycle.EXIT_OK)
    # Subsequent activate after quitting must also be ignored cleanly.
    assert (
        guard.present_safely(
            ensure_and_present=_failing_ensure,
            record_window_closed=lambda: None,
            on_error=lambda _e: None,
        )
        is False
    )
    assert ensure_calls == 1

    # Without tray, foreground startup failure must exit with EXIT_ERROR rather than hanging headless.
    guard2 = lifecycle._ShellPresentationGuard()

    def _record_closed() -> None:
        nonlocal closed_calls
        closed_calls += 1

    assert (
        guard2.present_safely(
            ensure_and_present=_failing_ensure,
            record_window_closed=_record_closed,
            on_error=lambda _e: None,
        )
        is False
    )
    assert closed_calls == 1
    assert guard2.event_loop_decision(background=False, presented=False, has_tray=False) == (
        False,
        lifecycle.EXIT_ERROR,
    )
    assert guard2.event_loop_decision(background=False, presented=False, has_tray=True) == (True, lifecycle.EXIT_OK)
