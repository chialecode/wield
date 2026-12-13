"""Offline unit tests for scripts/package.py and NSIS 3.13 script contracts.

Zero third-party dependencies (Python 3.12 standard library only). Runs identically
on Linux and Windows CI without invoking NSIS or touching real registry/shortcuts.

Run from any directory:
    python -B scripts/test_package.py
"""

from __future__ import annotations

from datetime import UTC, datetime
import json
import os
from pathlib import Path
import re
import sqlite3
import struct
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.dont_write_bytecode = True

import package  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[1]

REQUIRED_RECEIPT_KEYS = {
    "identity",
    "installed",
    "skipped",
    "reason",
    "error",
    "guidance",
    "firstInstall",
    "oldVersion",
    "newVersion",
    "installLocation",
    "wasRunning",
    "windowOpen",
    "deferred",
    "deferMs",
    "quitMs",
    "relaunched",
    "background",
    "inJob",
    "branch",
    "gitSha",
    "gitHeadSha",
    "sourceFingerprint",
    "backupManifest",
    "dirty",
    "elapsedMs",
    "at",
    "releaseUntouched",
}


class FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class PackagingPureHelpersTests(unittest.TestCase):
    def test_version_generation_quad_and_safe_filename(self) -> None:
        dt = datetime(2026, 12, 6, 14, 35, tzinfo=UTC)
        dev_ver = package.generate_dev_version(now=dt)
        self.assertEqual(dev_ver, "0.1.0-dev.202612061435")

        quad_dev = package.version_to_vi_quad(dev_ver)
        parts = [int(p) for p in quad_dev.split(".")]
        self.assertEqual(len(parts), 4)
        self.assertEqual(parts[:3], [0, 1, 0])
        self.assertTrue(1 <= parts[3] <= 65535)

        self.assertEqual(package.version_to_vi_quad("0.1.1"), "0.1.1.0")
        with self.assertRaises(ValueError):
            package.version_to_vi_quad("not-a-version")

        fname = package.installer_filename("wield-dev", dev_ver)
        self.assertEqual(fname, "wield-dev-0.1.0-dev.202612061435-x64-setup.exe")
        self.assertNotEqual(fname.lower(), "setup.exe")

    def test_channel_specs_enforce_lowercase_isolation(self) -> None:
        prod = package.get_channel_spec("wield")
        dev = package.get_channel_spec("wield-dev")
        rehearsal = package.get_channel_spec("wield-dev-test")

        self.assertEqual(prod.display_name, "WIELD")
        self.assertEqual(dev.display_name, "WIELD Dev")
        self.assertEqual(rehearsal.display_name, "WIELD Dev Test")
        self.assertEqual(prod.shortcut_name, "WIELD.lnk")
        self.assertEqual(dev.shortcut_name, "WIELD Dev.lnk")
        self.assertEqual(rehearsal.shortcut_name, "WIELD Dev Test.lnk")
        self.assertEqual(len({prod.uninstall_id, dev.uninstall_id, rehearsal.uninstall_id}), 3)
        self.assertEqual(len({prod.mutex_name, dev.mutex_name, rehearsal.mutex_name}), 3)
        self.assertEqual(prod.icon_stem, "icon")
        self.assertEqual(dev.icon_stem, "icon-dev")
        self.assertEqual(rehearsal.icon_stem, "icon-dev")
        self.assertTrue(prod.register_protocol)
        self.assertTrue(dev.register_protocol)
        self.assertFalse(rehearsal.register_protocol)
        self.assertTrue(dev.desktop_on_update)
        self.assertFalse(rehearsal.desktop_on_update)

        with self.assertRaises(ValueError):
            package.get_channel_spec("Wield-Dev")

    def test_build_nsis_silent_command_keeps_d_last_and_unquoted(self) -> None:
        cmd = package.build_nsis_silent_command(
            "wield-dev-test-setup.exe",
            install_dir="path with spaces\\wield-dev-test\\",
            no_desktop=True,
            relaunch=True,
        )
        self.assertEqual(
            cmd,
            '"wield-dev-test-setup.exe" /S /NODESKTOP /RELAUNCH /D=path with spaces\\wield-dev-test',
        )
        self.assertTrue(cmd.endswith("/D=path with spaces\\wield-dev-test"))
        self.assertNotIn('/D="', cmd)

    def test_sanitize_receipt_path_and_error_scrub_machine_paths(self) -> None:
        drive = chr(67) + ":"
        fake_local = f"{drive}\\Users\\alice\\AppData\\Local"
        fake_profile = f"{drive}\\Users\\alice"
        fake_env = {"LOCALAPPDATA": fake_local, "USERPROFILE": fake_profile}

        sanitized = package.sanitize_receipt_path(f"{fake_local}\\Programs\\wield-dev", env=fake_env)
        self.assertEqual(sanitized, "%LOCALAPPDATA%\\Programs\\wield-dev")
        self.assertNotIn("alice", sanitized)

        other_drive = f"{chr(68)}:\\Custom\\wield-dev"
        redacted = package.sanitize_receipt_path(other_drive, env=fake_env)
        self.assertEqual(redacted, "<local-dir>\\wield-dev")
        self.assertFalse(re.search(r"[A-Za-z]:\\", redacted))

        unix_path = "/" + "Users" + "/alice/wield"
        self.assertEqual(package.sanitize_receipt_path(unix_path, env={}), "<user-dir>/wield")

        err = package.sanitize_error_text(
            f"failed at {fake_local}\\Programs\\wield-dev and {other_drive}", env=fake_env
        )
        self.assertIn("%LOCALAPPDATA%\\Programs\\wield-dev", err)
        self.assertIn("<local-path>", err)
        self.assertNotIn("alice", err)

    def test_start_menu_shortcut_discipline(self) -> None:
        self.assertTrue(package.should_create_start_menu_shortcut(is_update=False, is_relocation=False))
        self.assertFalse(package.should_create_start_menu_shortcut(is_update=True, is_relocation=False))
        self.assertTrue(package.should_create_start_menu_shortcut(is_update=True, is_relocation=True))

    def test_lgplv3_safe_pyside6_pruning_preserves_retained_binaries_byte_for_byte(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wield-prune-") as tmp_str:
            sp = Path(tmp_str) / "site-packages"
            pyside = sp / "PySide6"
            shiboken = sp / "shiboken6"
            (pyside / "qml").mkdir(parents=True)
            (pyside / "plugins" / "designer").mkdir(parents=True)
            (pyside / "plugins" / "imageformats").mkdir(parents=True)
            (pyside / "translations").mkdir(parents=True)
            shiboken.mkdir(parents=True)

            # Unused items (must be removed)
            (pyside / "qml" / "dummy.qml").write_bytes(b"qml")
            (pyside / "plugins" / "designer" / "qwebengineview.dll").write_bytes(b"unused")
            (pyside / "plugins" / "imageformats" / "qpdf.dll").write_bytes(b"qpdf")
            (pyside / "Qt6Quick.dll").write_bytes(b"quick")
            (pyside / "opengl32sw.dll").write_bytes(b"sw")
            (pyside / "designer.exe").write_bytes(b"exe")
            (pyside / "QtWidgets.pyi").write_bytes(b"stub")
            (pyside / "translations" / "qt_fr.qm").write_bytes(b"fr")

            # Retained LGPLv3 binaries & zh/en translations (must remain unmodified)
            retained_widgets = pyside / "Qt6Widgets.dll"
            retained_shiboken = shiboken / "shiboken6.abi3.dll"
            retained_zh = pyside / "translations" / "qt_zh_CN.qm"
            retained_widgets.write_bytes(b"QT6-WIDGETS-BYTES")
            retained_shiboken.write_bytes(b"SHIBOKEN6-BYTES")
            retained_zh.write_bytes(b"ZH-CN")

            audit = package.prune_pyside6_essentials_lgpl_safe(sp)
            self.assertEqual(audit.modified_retained_binaries, 0)
            self.assertEqual(audit.retained_binaries_checked, 2)
            self.assertGreater(audit.removed_files, 0)
            self.assertGreater(audit.removed_dirs, 0)
            self.assertFalse((pyside / "qml").exists())
            self.assertFalse((pyside / "Qt6Quick.dll").exists())
            self.assertFalse((pyside / "translations" / "qt_fr.qm").exists())
            self.assertEqual(retained_widgets.read_bytes(), b"QT6-WIDGETS-BYTES")
            self.assertEqual(retained_shiboken.read_bytes(), b"SHIBOKEN6-BYTES")
            self.assertEqual(retained_zh.read_bytes(), b"ZH-CN")


class DevInstallStateMachineTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="wield-devinst-")
        self.root = Path(self._tmp.name) / "repo"
        self.root.mkdir()
        self.setup_exe = self.root / "wield-dev-0.1.0-dev.202612061230-x64-setup.exe"
        self.setup_exe.write_bytes(b"fake-installer")
        self.receipt_path = self.root / "artifacts" / "package" / "install-dev.json"
        self.fake_local = str(Path(self._tmp.name) / "LocalAppData")
        self.base_env = {"LOCALAPPDATA": self.fake_local}

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _make_ops(
        self,
        *,
        clock: FakeClock,
        reg_states: list[dict[str, object] | None],
        release_states: list[dict[str, object]] | None = None,
        running_states: list[bool] | None = None,
        window_states: list[bool] | None = None,
        quit_rc: int = 0,
        installer_rc: int = 0,
        exe_version: str | None = "0.1.0-dev.202612061230",
        launch_result: tuple[bool, bool] = (True, False),
    ) -> tuple[package.DevInstallOps, dict[str, int]]:
        counters = {"quit": 0, "install": 0, "launch": 0}
        reg_iter = list(reg_states)
        rel_iter = list(release_states or [{"channel": "wield", "uninstall_reg": None}])
        run_iter = list(running_states or [False])
        win_iter = list(window_states or [False])

        def _pop_or_last(items: list):
            return items.pop(0) if len(items) > 1 else items[0]

        def _read_uninstall(_spec: package.ChannelSpec):
            return _pop_or_last(reg_iter)

        def _snap_release():
            return _pop_or_last(rel_iter)

        def _is_running(_spec: package.ChannelSpec, _dir: Path) -> bool:
            return _pop_or_last(run_iter)

        def _is_window_open(_spec: package.ChannelSpec, _dir: Path) -> bool:
            return _pop_or_last(win_iter)

        def _req_quit(_exe: Path) -> int:
            counters["quit"] += 1
            return quit_rc

        def _run_inst(_setup: Path, _timeout: float) -> int:
            counters["install"] += 1
            return installer_rc

        def _launch(_exe: Path, _spec: package.ChannelSpec) -> tuple[bool, bool]:
            counters["launch"] += 1
            return launch_result

        ops = package.DevInstallOps(
            read_uninstall=_read_uninstall,
            snapshot_release=_snap_release,
            is_running=_is_running,
            is_window_open=_is_window_open,
            request_quit=_req_quit,
            run_installer=_run_inst,
            read_exe_version=lambda _p: exe_version,
            launch_background=_launch,
            git_meta=lambda _r: ("feat/28-test", "abc123def456", False),
            sleep=clock.sleep,
            monotonic=clock.monotonic,
            now_iso=lambda: "2026-12-06T12:30:00Z",
        )
        return ops, counters

    def test_skips_cleanly_on_env_disabled_or_ci(self) -> None:
        for env_override, expected_reason in (
            ({"WIELD_DEV_AUTO_INSTALL": "0"}, "env_disabled"),
            ({"CI": "true"}, "ci"),
            ({"GITHUB_ACTIONS": "true"}, "ci"),
        ):
            with self.subTest(expected_reason=expected_reason):
                clock = FakeClock()
                ops, counters = self._make_ops(clock=clock, reg_states=[None])
                rc, receipt = package.run_dev_install(
                    root=self.root,
                    setup_exe=self.setup_exe,
                    new_version="0.1.0-dev.202612061230",
                    env={**self.base_env, **env_override},
                    ops=ops,
                    receipt_path=self.receipt_path,
                )
                self.assertEqual(rc, 0)
                self.assertTrue(receipt.skipped)
                self.assertFalse(receipt.installed)
                self.assertEqual(receipt.reason, expected_reason)
                self.assertEqual(counters["install"], 0)
                loaded = json.loads(self.receipt_path.read_text(encoding="utf-8"))
                self.assertEqual(set(loaded.keys()), REQUIRED_RECEIPT_KEYS)

    def test_first_install_succeeds_and_writes_sanitized_camel_case_receipt(self) -> None:
        clock = FakeClock()
        install_dir = Path(self.fake_local) / "Programs" / "wield-dev"
        ops, counters = self._make_ops(
            clock=clock,
            reg_states=[
                None,
                {"DisplayVersion": "0.1.0-dev.202612061230", "InstallLocation": str(install_dir)},
            ],
        )
        rc, receipt = package.run_dev_install(
            root=self.root,
            setup_exe=self.setup_exe,
            new_version="0.1.0-dev.202612061230",
            env=self.base_env,
            ops=ops,
            receipt_path=self.receipt_path,
        )
        self.assertEqual(rc, 0)
        self.assertTrue(receipt.installed)
        self.assertTrue(receipt.firstInstall)
        self.assertIsNone(receipt.oldVersion)
        self.assertEqual(receipt.installLocation, "%LOCALAPPDATA%\\Programs\\wield-dev")
        self.assertTrue(receipt.relaunched)
        self.assertTrue(receipt.background)
        self.assertFalse(receipt.inJob)
        self.assertTrue(receipt.releaseUntouched)
        self.assertEqual(counters, {"quit": 0, "install": 1, "launch": 1})

        loaded = json.loads(self.receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(set(loaded.keys()), REQUIRED_RECEIPT_KEYS)

    def test_window_open_defers_then_installs_after_window_closes(self) -> None:
        clock = FakeClock()
        install_dir = Path(self.fake_local) / "Programs" / "wield-dev"
        ops, counters = self._make_ops(
            clock=clock,
            reg_states=[
                {"DisplayVersion": "0.1.0-dev.202612061200", "InstallLocation": str(install_dir)},
                {"DisplayVersion": "0.1.0-dev.202612061230", "InstallLocation": str(install_dir)},
            ],
            # Running initially, still running after window hides to tray, then exits after quit poll
            running_states=[True, True, True, False],
            # Window open for 2 polls, then hidden to tray
            window_states=[True, True, False],
        )
        rc, receipt = package.run_dev_install(
            root=self.root,
            setup_exe=self.setup_exe,
            new_version="0.1.0-dev.202612061230",
            env=self.base_env,
            ops=ops,
            defer_poll_seconds=2.0,
            defer_timeout_seconds=60.0,
            quit_poll_seconds=0.5,
            quit_timeout_seconds=10.0,
            receipt_path=self.receipt_path,
        )
        self.assertEqual(rc, 0)
        self.assertTrue(receipt.installed)
        self.assertFalse(receipt.firstInstall)
        self.assertEqual(receipt.oldVersion, "0.1.0-dev.202612061200")
        self.assertTrue(receipt.deferred)
        self.assertEqual(receipt.deferMs, 4000)
        self.assertFalse(receipt.windowOpen)
        self.assertTrue(receipt.wasRunning)
        self.assertEqual(receipt.quitMs, 500)
        self.assertEqual(counters, {"quit": 1, "install": 1, "launch": 1})

    def test_window_open_timeout_skips_with_exit_zero(self) -> None:
        clock = FakeClock()
        install_dir = Path(self.fake_local) / "Programs" / "wield-dev"
        ops, counters = self._make_ops(
            clock=clock,
            reg_states=[{"DisplayVersion": "0.1.0-dev.202612061200", "InstallLocation": str(install_dir)}],
            running_states=[True],
            window_states=[True],
        )
        rc, receipt = package.run_dev_install(
            root=self.root,
            setup_exe=self.setup_exe,
            new_version="0.1.0-dev.202612061230",
            env=self.base_env,
            ops=ops,
            defer_poll_seconds=2.0,
            defer_timeout_seconds=6.0,
            receipt_path=self.receipt_path,
        )
        self.assertEqual(rc, 0)
        self.assertFalse(receipt.installed)
        self.assertTrue(receipt.skipped)
        self.assertEqual(receipt.reason, "window_open")
        self.assertIn("WIELD Dev", receipt.guidance)
        self.assertNotIn("Wield Dev", receipt.guidance)
        self.assertTrue(receipt.deferred)
        self.assertTrue(receipt.windowOpen)
        self.assertEqual(counters, {"quit": 0, "install": 0, "launch": 0})

    def test_graceful_quit_timeout_fails_without_force_kill_or_install(self) -> None:
        clock = FakeClock()
        install_dir = Path(self.fake_local) / "Programs" / "wield-dev"
        ops, counters = self._make_ops(
            clock=clock,
            reg_states=[{"DisplayVersion": "0.1.0-dev.202612061200", "InstallLocation": str(install_dir)}],
            running_states=[True],
            window_states=[False],
            quit_rc=0,
        )
        rc, receipt = package.run_dev_install(
            root=self.root,
            setup_exe=self.setup_exe,
            new_version="0.1.0-dev.202612061230",
            env=self.base_env,
            ops=ops,
            quit_poll_seconds=1.0,
            quit_timeout_seconds=3.0,
            receipt_path=self.receipt_path,
        )
        self.assertEqual(rc, 1)
        self.assertFalse(receipt.installed)
        self.assertEqual(receipt.reason, "quit_timeout")
        self.assertIn("WIELD Dev", receipt.error)
        self.assertIn("WIELD Dev", receipt.guidance)
        self.assertNotIn("Wield Dev", receipt.error)
        self.assertEqual(counters, {"quit": 1, "install": 0, "launch": 0})

    def test_version_mismatch_and_release_changed_fail_cleanly(self) -> None:
        clock = FakeClock()
        install_dir = Path(self.fake_local) / "Programs" / "wield-dev"
        ops_mm, counters_mm = self._make_ops(
            clock=clock,
            reg_states=[
                None,
                {"DisplayVersion": "0.1.0-dev.202612061230", "InstallLocation": str(install_dir)},
            ],
            exe_version="0.1.0-dev.202612061111",
        )
        rc_mm, receipt_mm = package.run_dev_install(
            root=self.root,
            setup_exe=self.setup_exe,
            new_version="0.1.0-dev.202612061230",
            env=self.base_env,
            ops=ops_mm,
            receipt_path=self.receipt_path,
        )
        self.assertEqual(rc_mm, 1)
        self.assertFalse(receipt_mm.installed)
        self.assertEqual(receipt_mm.reason, "version_mismatch")
        self.assertEqual(counters_mm["launch"], 0)

        ops_rel, counters_rel = self._make_ops(
            clock=clock,
            reg_states=[
                None,
                {"DisplayVersion": "0.1.0-dev.202612061230", "InstallLocation": str(install_dir)},
            ],
            release_states=[
                {"channel": "wield", "uninstall_reg": {"DisplayVersion": "0.1.1"}},
                {"channel": "wield", "uninstall_reg": {"DisplayVersion": "TAMPERED"}},
            ],
            exe_version="0.1.0-dev.202612061230",
        )
        rc_rel, receipt_rel = package.run_dev_install(
            root=self.root,
            setup_exe=self.setup_exe,
            new_version="0.1.0-dev.202612061230",
            env=self.base_env,
            ops=ops_rel,
            receipt_path=self.receipt_path,
        )
        self.assertEqual(rc_rel, 1)
        self.assertFalse(receipt_rel.installed)
        self.assertFalse(receipt_rel.releaseUntouched)
        self.assertEqual(receipt_rel.reason, "release_changed")
        self.assertEqual(counters_rel["launch"], 0)


class NsisStaticContractTests(unittest.TestCase):
    def test_launcher_and_installer_nsi_static_contracts(self) -> None:
        launcher_nsi = (REPO_ROOT / "packaging" / "nsis" / "launcher.nsi").read_text(encoding="utf-8")
        wield_nsi = (REPO_ROOT / "packaging" / "nsis" / "wield.nsi").read_text(encoding="utf-8")

        win_drive_re = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/][A-Za-z0-9_.-]")
        for name, text in (("launcher.nsi", launcher_nsi), ("wield.nsi", wield_nsi)):
            self.assertIn("Unicode true", text, name)
            self.assertIn('!if "${NSIS_VERSION}" != "v3.13"', text, name)
            self.assertIn("RequestExecutionLevel user", text, name)
            self.assertIn("SetCompressor /SOLID lzma", text, name)
            self.assertIn("ManifestDPIAwareness PerMonitorV2", text, name)
            self.assertIn("VIProductVersion", text, name)
            self.assertIn('"ProductVersion"', text, name)
            self.assertIn('"FileVersion"', text, name)
            self.assertIsNone(win_drive_re.search(text), f"{name} must not contain Windows drive paths")
            self.assertNotIn("taskkill", text.lower(), f"{name} must never force-kill")
            self.assertNotIn("terminateprocess", text.lower(), f"{name} must never force-kill")
            # Every FileRead loop must clear the sticky EOF error flag before subsequent IfErrors checks.
            for match in re.finditer(r"(?is)\bFileRead\b.*?\bFileClose\b[^\n]*", text):
                after_close = text[match.end() : match.end() + 200]
                self.assertRegex(
                    after_close,
                    r"\bClearErrors\b",
                    f"{name}: missing ClearErrors after FileRead/FileClose EOF",
                )

        # Launcher-specific contracts
        self.assertIn("SilentInstall silent", launcher_nsi)
        self.assertIn("AutoCloseWindow true", launcher_nsi)
        self.assertIn("WindowIcon off", launcher_nsi)
        self.assertIn("-I -X utf8 -m wield.entrypoint", launcher_nsi)
        self.assertIn("PYTHONUTF8", launcher_nsi)
        self.assertIn("PYTHONNOUSERSITE", launcher_nsi)
        self.assertIn("WIELD_LAUNCHER_EXE", launcher_nsi)
        self.assertIn("pyvenv.cfg", launcher_nsi)

        # Installer-specific contracts (exit codes 3, 4, 5, 7, 8 + flags + shortcut & data preservation)
        for token in (
            "--quit-for-update",
            "/RELAUNCH",
            "/NODESKTOP",
            "/UPDATE",
            'StrCpy $0 "3"',
            'StrCpy $0 "4"',
            'StrCpy $0 "5"',
            "SetErrorLevel 7",
            "SetErrorLevel 8",
            "IsFileWriteUnlocked",
            "IsForeignUninstallPresent",
            "WriteAtomicPyvenvCfg",
            "Local\\WieldSingleInstance-${WIELD_CHANNEL}",
            "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\${WIELD_UNINSTALL_ID}",
            '${If} $IsUpdate == "0"\n  ${OrIf} $IsRelocation == "1"',
            'Delete "$SMPROGRAMS\\${WIELD_DISPLAY_NAME}.lnk"',
            'Delete "$DESKTOP\\${WIELD_DISPLAY_NAME}.lnk"',
            "<Documents>\\<channel>",
        ):
            self.assertIn(token, wield_nsi, f"wield.nsi missing required contract token: {token}")


class JobObjectBreakawayFallbackTests(unittest.TestCase):
    def test_restricted_job_object_error_access_denied_5_falls_back_cleanly(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wield-breakaway-") as tmp_str:
            exe_path = Path(tmp_str) / "wield-dev.exe"
            exe_path.write_bytes(b"MZ-stub")
            spec = package.get_channel_spec("wield-dev")
            seen_flags: list[int] = []

            class _FakeProc:
                pid = 42424

            def _fake_popen(_cmd, **kwargs):
                flags = int(kwargs.get("creationflags", 0))
                seen_flags.append(flags)
                if len(seen_flags) == 1:
                    err = PermissionError(13, "Access is denied")
                    err.winerror = package.ERROR_ACCESS_DENIED  # 5
                    raise err
                return _FakeProc()

            with (
                mock.patch.object(package.sys, "platform", "win32"),
                mock.patch.object(package, "_current_process_in_job", return_value=True),
                mock.patch.object(package, "_try_launch_via_desktop_shell", return_value=False),
                mock.patch.object(package, "_pid_in_current_job", return_value=True),
                mock.patch.object(package.subprocess, "Popen", side_effect=_fake_popen),
            ):
                relaunched, in_job = package.launch_detached_background(exe_path, spec=spec)

            self.assertTrue(relaunched)
            self.assertTrue(in_job)
            self.assertEqual(len(seen_flags), 2)
            breakaway_bit = getattr(package.subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
            self.assertTrue(seen_flags[0] & breakaway_bit, "attempt 1 must set CREATE_BREAKAWAY_FROM_JOB")
            self.assertFalse(seen_flags[1] & breakaway_bit, "attempt 2 fallback must clear CREATE_BREAKAWAY_FROM_JOB")

    def test_breakaway_succeeds_on_first_attempt_when_permitted(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wield-breakaway-ok-") as tmp_str:
            exe_path = Path(tmp_str) / "wield-dev.exe"
            exe_path.write_bytes(b"MZ-stub")
            spec = package.get_channel_spec("wield-dev")
            seen_flags: list[int] = []

            class _FakeProc:
                pid = 51515

            def _fake_popen(_cmd, **kwargs):
                seen_flags.append(int(kwargs.get("creationflags", 0)))
                return _FakeProc()

            with (
                mock.patch.object(package.sys, "platform", "win32"),
                mock.patch.object(package, "_current_process_in_job", return_value=False),
                mock.patch.object(package, "_pid_in_current_job", return_value=False),
                mock.patch.object(package.subprocess, "Popen", side_effect=_fake_popen),
            ):
                relaunched, in_job = package.launch_detached_background(exe_path, spec=spec)

            self.assertTrue(relaunched)
            self.assertFalse(in_job)
            self.assertEqual(len(seen_flags), 1)
            breakaway_bit = getattr(package.subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
            self.assertTrue(seen_flags[0] & breakaway_bit)


def _build_synthetic_pe(
    imports: dict[str, list[str]],
    *,
    delay_imports: dict[str, list[str]] | None = None,
    delay_import_v1_va: bool = False,
    pe64: bool = True,
    add_bss_section: bool = False,
) -> bytes:
    """Construct a minimal valid PE32/PE32+ image with standard and optional delay-import tables."""
    e_lfanew = 0x80
    opt_size = 240 if pe64 else 224
    sec_raw_ptr = 0x200
    sec_va = 0x1000
    image_base = 0x140000000 if pe64 else 0x00400000

    rdata = bytearray()

    def _alloc_cstr(text: str) -> int:
        rva = sec_va + len(rdata)
        rdata.extend(text.encode("ascii") + b"\x00")
        while len(rdata) % 2:
            rdata.append(0)
        return rva

    def _alloc_hint_name(fn: str) -> int:
        rva = sec_va + len(rdata)
        rdata.extend(struct.pack("<H", 0))
        rdata.extend(fn.encode("ascii") + b"\x00")
        while len(rdata) % 2:
            rdata.append(0)
        return rva

    thunk_fmt = "<Q" if pe64 else "<I"
    thunk_size = 8 if pe64 else 4

    def _align8() -> None:
        while len(rdata) % 8:
            rdata.append(0)

    # Build standard import descriptors + thunk arrays
    imp_entries: list[tuple[int, int]] = []
    for dll, funcs in imports.items():
        dll_rva = _alloc_cstr(dll)
        name_rvas = [_alloc_hint_name(fn) for fn in funcs]
        _align8()
        thunk_rva = sec_va + len(rdata)
        for nr in name_rvas:
            rdata.extend(struct.pack(thunk_fmt, nr))
        rdata.extend(b"\x00" * thunk_size)
        imp_entries.append((dll_rva, thunk_rva))

    _align8()
    imp_dir_rva = sec_va + len(rdata) if imp_entries else 0
    for dll_rva, thunk_rva in imp_entries:
        rdata.extend(struct.pack("<IIIII", thunk_rva, 0, 0, dll_rva, thunk_rva))
    if imp_entries:
        rdata.extend(b"\x00" * 20)
    imp_dir_size = (len(imp_entries) + 1) * 20 if imp_entries else 0

    # Build optional delay-import descriptors (v2 RVA-based attrs=1, or v1 VA-based attrs=0)
    dimp_va_bias = image_base if delay_import_v1_va else 0
    dimp_attrs = 0 if delay_import_v1_va else 1
    dimp_entries: list[tuple[int, int]] = []
    for dll, funcs in (delay_imports or {}).items():
        dll_rva = _alloc_cstr(dll)
        name_rvas = [_alloc_hint_name(fn) for fn in funcs]
        _align8()
        int_rva = sec_va + len(rdata)
        for nr in name_rvas:
            rdata.extend(struct.pack(thunk_fmt, nr + dimp_va_bias))
        rdata.extend(b"\x00" * thunk_size)
        dimp_entries.append((dll_rva + dimp_va_bias, int_rva + dimp_va_bias))

    _align8()
    dimp_dir_rva = sec_va + len(rdata) if dimp_entries else 0
    for dll_addr, int_addr in dimp_entries:
        rdata.extend(struct.pack("<IIIIIIII", dimp_attrs, dll_addr, 0, 0, int_addr, 0, 0, 0))
    if dimp_entries:
        rdata.extend(b"\x00" * 32)
    dimp_dir_size = (len(dimp_entries) + 1) * 32 if dimp_entries else 0

    raw_size = max(0x200, ((len(rdata) + 0x1FF) // 0x200) * 0x200)
    rdata.extend(b"\x00" * (raw_size - len(rdata)))

    num_sections = 2 if add_bss_section else 1
    image = bytearray(sec_raw_ptr + raw_size)
    image[0:2] = b"MZ"
    struct.pack_into("<I", image, 0x3C, e_lfanew)
    image[e_lfanew : e_lfanew + 4] = b"PE\x00\x00"
    machine = 0x8664 if pe64 else 0x014C
    struct.pack_into("<HHIIIHH", image, e_lfanew + 4, machine, num_sections, 0, 0, 0, opt_size, 0x0002)

    opt_off = e_lfanew + 24
    struct.pack_into("<H", image, opt_off, 0x20B if pe64 else 0x10B)
    if pe64:
        struct.pack_into("<Q", image, opt_off + 24, image_base)
    else:
        struct.pack_into("<I", image, opt_off + 28, image_base)
    dd_count_off = opt_off + (108 if pe64 else 92)
    dd_off = opt_off + (112 if pe64 else 96)
    struct.pack_into("<I", image, dd_count_off, 16)
    struct.pack_into("<II", image, dd_off + 1 * 8, imp_dir_rva, imp_dir_size)
    struct.pack_into("<II", image, dd_off + 13 * 8, dimp_dir_rva, dimp_dir_size)

    sec_off = opt_off + opt_size
    if add_bss_section:
        # Place a raw_size==0 BSS section covering a separate RVA range before .rdata to ensure BSS is skipped
        image[sec_off : sec_off + 8] = b".bss\x00\x00\x00\x00"
        struct.pack_into("<IIII", image, sec_off + 8, 0x2000, 0x4000, 0, 0)
        sec_off += 40
    image[sec_off : sec_off + 8] = b".rdata\x00\x00"
    struct.pack_into("<IIII", image, sec_off + 8, len(rdata), sec_va, raw_size, sec_raw_ptr)
    image[sec_raw_ptr : sec_raw_ptr + raw_size] = rdata
    return bytes(image)


class PeImportStaticAuditTests(unittest.TestCase):
    def test_clean_pe64_and_pe32_pass_import_audit(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wield-pe-clean-") as tmp_str:
            for is_64, name in ((True, "launcher64.exe"), (False, "launcher32.exe")):
                exe = Path(tmp_str) / name
                exe.write_bytes(
                    _build_synthetic_pe(
                        {"KERNEL32.dll": ["CreateProcessW", "CloseHandle"], "USER32.dll": ["MessageBoxW"]},
                        pe64=is_64,
                    )
                )
                report = package.audit_pe_imports(exe, forbid_dynamic_crt=True)
                self.assertEqual(report.scanned_files, 1)
                self.assertEqual(report.violations, ())
                self.assertEqual(report.summaries[0].is_pe64, is_64)
                self.assertEqual(report.summaries[0].dlls, ("KERNEL32.dll", "USER32.dll"))
                self.assertIn("CreateProcessW", report.summaries[0].imports_by_dll["KERNEL32.dll"])

    def test_audit_catches_unbundled_dynamic_crt_and_forbidden_apis(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wield-pe-bad-") as tmp_str:
            crt_exe = Path(tmp_str) / "needs_crt.exe"
            crt_exe.write_bytes(_build_synthetic_pe({"KERNEL32.dll": ["ExitProcess"], "VCRUNTIME140.dll": ["memcpy"]}))
            bad_crt = package.audit_pe_imports(crt_exe, forbid_dynamic_crt=True)
            self.assertTrue(any("VCRUNTIME140.dll" in v for v in bad_crt.violations))

            # Bundling VCRUNTIME140.dll satisfies the CRT check
            ok_bundled = package.audit_pe_imports(
                crt_exe,
                bundled_dlls={"vcruntime140.dll"},
                forbid_dynamic_crt=True,
            )
            self.assertEqual(ok_bundled.violations, ())

            # Forbidden API in standard or delay-import table (both v2 RVA and v1 PE32 VA) is always caught
            inject_exe = Path(tmp_str) / "inject.exe"
            inject_exe.write_bytes(
                _build_synthetic_pe(
                    {"KERNEL32.dll": ["WriteProcessMemory"]},
                    delay_imports={"KERNEL32.dll": ["CreateRemoteThread"]},
                    add_bss_section=True,
                )
            )
            bad_api = package.audit_pe_imports(inject_exe, forbid_dynamic_crt=True)
            self.assertTrue(any("WriteProcessMemory" in v for v in bad_api.violations))
            self.assertTrue(any("CreateRemoteThread" in v for v in bad_api.violations))

            v1_delay_exe = Path(tmp_str) / "inject_v1_va_pe32.exe"
            v1_delay_exe.write_bytes(
                _build_synthetic_pe(
                    {"KERNEL32.dll": ["ExitProcess"]},
                    delay_imports={"KERNEL32.dll": ["CreateRemoteThread"], "VCRUNTIME140.dll": ["memcpy"]},
                    delay_import_v1_va=True,
                    pe64=False,
                    add_bss_section=True,
                )
            )
            bad_v1 = package.audit_pe_imports(v1_delay_exe, forbid_dynamic_crt=True)
            self.assertTrue(any("CreateRemoteThread" in v for v in bad_v1.violations))
            self.assertTrue(any("VCRUNTIME140.dll" in v for v in bad_v1.violations))

            non_pe = Path(tmp_str) / "not_a_pe.exe"
            non_pe.write_bytes(b"NOT-A-PE-BINARY")
            with self.assertRaises(package.PackageError):
                package.parse_pe_imports(non_pe)

    def test_real_windows_python_executable_parses_cleanly(self) -> None:
        if sys.platform != "win32":
            self.skipTest("real Windows PE binary check runs on win32")
        summary = package.parse_pe_imports(Path(sys.executable))
        self.assertGreater(len(summary.dlls), 0)
        self.assertTrue(any(d.lower() == "kernel32.dll" for d in summary.dlls))


class PreUpdateBackupAndReceiptBindingTests(unittest.TestCase):
    def test_pre_update_backup_copies_config_and_sqlite_while_excluding_secrets(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wield-backup-") as tmp_str:
            root = Path(tmp_str)
            data_dir = root / "wield-dev"
            backup_root = root / "backups"
            (data_dir / "config").mkdir(parents=True)
            (data_dir / "workspace").mkdir(parents=True)
            (data_dir / "secrets").mkdir(parents=True)
            (data_dir / "credentials").mkdir(parents=True)
            (data_dir / "cache").mkdir(parents=True)

            (data_dir / "config" / "config.toml").write_text('theme = "dark"\n', encoding="utf-8", newline="\n")
            (data_dir / "secrets" / "vault.enc").write_bytes(b"ENCRYPTED-BLOB")
            (data_dir / "credentials" / "oauth.dpapi").write_bytes(b"DPAPI-BLOB")
            (data_dir / "config" / ".env").write_text("MODE=dev\n", encoding="utf-8", newline="\n")
            (data_dir / "cache" / "blob.bin").write_bytes(b"CACHE-DATA")

            # Create a real WAL-mode SQLite database with spaces & `#` in name to prove URI encoding + WAL backup
            db_path = data_dir / "workspace" / "work #1.db"
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, label TEXT)")
                conn.execute("INSERT INTO items (label) VALUES ('kept-row')")
                conn.commit()
            finally:
                conn.close()

            res = package.create_pre_update_backup(
                data_dir=data_dir,
                backup_root=backup_root,
                channel="wield-dev",
                old_version="0.1.0-dev.202612120100",
                new_version="0.1.0-dev.202612130200",
                now=datetime(2026, 12, 13, 2, 0, tzinfo=UTC),
            )
            self.assertEqual(res.file_count, 2)
            self.assertGreaterEqual(res.excluded_count, 3)
            self.assertTrue(res.manifest_path.is_file())
            self.assertTrue((res.backup_dir / "files" / "config" / "config.toml").is_file())
            self.assertFalse((res.backup_dir / "files" / "secrets").exists())
            self.assertFalse((res.backup_dir / "files" / "credentials").exists())
            self.assertFalse((res.backup_dir / "files" / "config" / ".env").exists())
            self.assertFalse((res.backup_dir / "files" / "cache").exists())

            # Verify backed-up SQLite DB is readable and intact
            backed_db = res.backup_dir / "files" / "workspace" / "work #1.db"
            bconn = sqlite3.connect(str(backed_db))
            try:
                rows = bconn.execute("SELECT label FROM items").fetchall()
            finally:
                bconn.close()
            self.assertEqual(rows, [("kept-row",)])

            ok, errs = package.verify_backup_manifest(res.backup_dir)
            self.assertTrue(ok, f"expected clean backup verification, got {errs}")

            # Tampering 1 byte in backed-up config fails manifest verification
            cfg_dst = res.backup_dir / "files" / "config" / "config.toml"
            cfg_dst.write_text('theme = "evil"\n', encoding="utf-8", newline="\n")
            ok_tampered, errs_tampered = package.verify_backup_manifest(res.backup_dir)
            self.assertFalse(ok_tampered)
            self.assertTrue(any("sha256 mismatch" in e for e in errs_tampered))

    def test_pre_update_backup_rejects_symlink_and_junction_escapes_atomically(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wield-link-escape-") as tmp_str:
            root = Path(tmp_str)
            data_dir = root / "wield-dev"
            backup_root = root / "backups"
            outside_file = root / "outside.txt"
            outside_file.write_text("outside\n", encoding="utf-8", newline="\n")
            (data_dir / "config").mkdir(parents=True)
            link_path = data_dir / "config" / "escape.toml"

            # 1. Real symlink escape test when OS permissions permit creating symlinks
            symlink_created = False
            try:
                os.symlink(outside_file, link_path)
                symlink_created = True
            except OSError:
                symlink_created = False

            if symlink_created:
                with self.assertRaises(package.PreUpdateBackupError) as ctx:
                    package.create_pre_update_backup(
                        data_dir=data_dir,
                        backup_root=backup_root,
                        channel="wield-dev",
                        old_version="0.1.0",
                        new_version="0.1.1",
                    )
                self.assertIn("UPDATE_BACKUP_FAILED", str(ctx.exception))
                self.assertEqual(list(backup_root.iterdir()), [], "failed backup must leave zero partial snapshots")
                link_path.unlink()

            # 2. Cross-platform NTFS junction / reparse-point escape simulation
            junction_dir = data_dir / "config" / "junction_dir"
            junction_dir.mkdir(parents=True)
            (junction_dir / "nested.toml").write_text("x = 1\n", encoding="utf-8", newline="\n")
            real_check = package._is_symlink_or_reparse

            def _fake_reparse(path: Path) -> bool:
                if path.resolve() == junction_dir.resolve():
                    return True
                return real_check(path)

            with mock.patch.object(package, "_is_symlink_or_reparse", side_effect=_fake_reparse):
                with self.assertRaises(package.PreUpdateBackupError) as ctx2:
                    package.create_pre_update_backup(
                        data_dir=data_dir,
                        backup_root=backup_root,
                        channel="wield-dev",
                        old_version="0.1.0",
                        new_version="0.1.1",
                    )
            self.assertIn("UPDATE_BACKUP_FAILED", str(ctx2.exception))
            self.assertEqual(list(backup_root.iterdir()), [])

            # 3. Ancestor junction at data_dir/backups with nested backup_root MUST fail BEFORE mkdir
            outside_target = root / "outside-backups-target"
            outside_target.mkdir()
            nested_ancestor = data_dir / "backups"
            nested_ancestor.mkdir()
            nested_backup_root = nested_ancestor / "sub"

            def _fake_ancestor_reparse(path: Path) -> bool:
                if os.path.abspath(str(path)) == os.path.abspath(str(nested_ancestor)):
                    return True
                return real_check(path)

            with mock.patch.object(package, "_is_symlink_or_reparse", side_effect=_fake_ancestor_reparse):
                with self.assertRaises(package.PreUpdateBackupError) as ctx3:
                    package.create_pre_update_backup(
                        data_dir=data_dir,
                        backup_root=nested_backup_root,
                        channel="wield-dev",
                        old_version="0.1.0",
                        new_version="0.1.1",
                    )
            self.assertIn("UPDATE_BACKUP_FAILED", str(ctx3.exception))
            self.assertFalse(nested_backup_root.exists(), "mkdir must not run when backup_root ancestor is a link")
            self.assertEqual(list(outside_target.iterdir()), [], "zero writes allowed in outside target")

            # 4. Dangling symlink at backup_root (Path.exists() == False!) raises PreUpdateBackupError before mkdir
            dangling_backup_root = root / "dangling-backups"
            dangling_created = False
            try:
                os.symlink(root / "nonexistent-outside-dir", dangling_backup_root)
                dangling_created = True
            except OSError:
                dangling_created = False

            if dangling_created:
                self.assertFalse(dangling_backup_root.exists())
                with self.assertRaises(package.PreUpdateBackupError) as ctx4:
                    package.create_pre_update_backup(
                        data_dir=data_dir,
                        backup_root=dangling_backup_root,
                        channel="wield-dev",
                        old_version="0.1.0",
                        new_version="0.1.1",
                    )
                self.assertIn("UPDATE_BACKUP_FAILED", str(ctx4.exception))
                self.assertFalse((root / "nonexistent-outside-dir").exists())
            else:
                # Simulate dangling symlink cross-platform when OS forbids unprivileged symlink creation
                def _fake_dangling(path: Path) -> bool:
                    if os.path.abspath(str(path)) == os.path.abspath(str(dangling_backup_root)):
                        return True
                    return real_check(path)

                with mock.patch.object(package, "_is_symlink_or_reparse", side_effect=_fake_dangling):
                    with self.assertRaises(package.PreUpdateBackupError) as ctx4:
                        package.create_pre_update_backup(
                            data_dir=data_dir,
                            backup_root=dangling_backup_root,
                            channel="wield-dev",
                            old_version="0.1.0",
                            new_version="0.1.1",
                        )
                self.assertIn("UPDATE_BACKUP_FAILED", str(ctx4.exception))
                self.assertFalse(dangling_backup_root.exists())

            # 5. Raw OSError / sqlite3.Error during copy is wrapped as PreUpdateBackupError (never leaks raw)
            (data_dir / "config" / "ok.toml").write_text("k = 1\n", encoding="utf-8", newline="\n")
            with mock.patch.object(package, "_copy_snapshot_file", side_effect=sqlite3.OperationalError("db locked")):
                with self.assertRaises(package.PreUpdateBackupError) as ctx5:
                    package.create_pre_update_backup(
                        data_dir=data_dir,
                        backup_root=backup_root,
                        channel="wield-dev",
                        old_version="0.1.0",
                        new_version="0.1.1",
                    )
            self.assertIn("UPDATE_BACKUP_FAILED", str(ctx5.exception))
            self.assertIn("db locked", str(ctx5.exception))
            self.assertEqual(list(backup_root.iterdir()), [])

    def test_dev_install_blocks_upgrade_on_backup_error_and_binds_source_fingerprint(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wield-fp-") as tmp_str:
            repo = Path(tmp_str) / "repo"
            src_file = repo / "packages" / "wield-app" / "src" / "wield" / "version.py"
            src_file.parent.mkdir(parents=True)
            src_file.write_text('__version__ = "0.1.0"\n', encoding="utf-8", newline="\n")
            (repo / "pyproject.toml").write_text('[project]\nname = "wield"\n', encoding="utf-8", newline="\n")
            setup_exe = repo / "wield-dev-0.1.0-dev.202612130200-x64-setup.exe"
            setup_exe.write_bytes(b"fake-setup")
            receipt_path = repo / "artifacts" / "package" / "install-dev.json"
            fake_local = str(Path(tmp_str) / "LocalAppData")
            install_dir = Path(fake_local) / "Programs" / "wield-dev"
            head_sha = "a" * 40

            # 1. Backup failure hard-blocks installer execution
            install_calls = 0

            def _run_inst(_setup: Path, _timeout: float) -> int:
                nonlocal install_calls
                install_calls += 1
                return 0

            def _failing_backup(_spec: package.ChannelSpec, _old: str | None, _new: str):
                raise package.PreUpdateBackupError("UPDATE_BACKUP_FAILED: symlink escape detected")

            clock = FakeClock()
            ops_fail = package.DevInstallOps(
                read_uninstall=lambda _s: {
                    "DisplayVersion": "0.1.0-dev.202612120100",
                    "InstallLocation": str(install_dir),
                },
                snapshot_release=lambda: {"channel": "wield"},
                is_running=lambda _s, _d: False,
                is_window_open=lambda _s, _d: False,
                request_quit=lambda _p: 0,
                run_installer=_run_inst,
                read_exe_version=lambda _p: "0.1.0-dev.202612130200",
                launch_background=lambda _p, _s: (True, False),
                git_meta=lambda _r: ("feat/test", head_sha[:12], False),
                sleep=clock.sleep,
                monotonic=clock.monotonic,
                now_iso=lambda: "2026-12-13T02:00:00Z",
                git_head_sha=lambda _r: head_sha,
                create_backup=_failing_backup,
            )
            rc_fail, rec_fail = package.run_dev_install(
                root=repo,
                setup_exe=setup_exe,
                new_version="0.1.0-dev.202612130200",
                env={"LOCALAPPDATA": fake_local},
                ops=ops_fail,
                receipt_path=receipt_path,
            )
            self.assertEqual(rc_fail, 1)
            self.assertEqual(rec_fail.reason, "update_backup_failed")
            self.assertEqual(install_calls, 0)

            # 2. Successful install binds gitHeadSha + sourceFingerprint; editing source invalidates receipt
            ops_ok = package.DevInstallOps(
                read_uninstall=lambda _s: {
                    "DisplayVersion": "0.1.0-dev.202612130200",
                    "InstallLocation": str(install_dir),
                },
                snapshot_release=lambda: {"channel": "wield"},
                is_running=lambda _s, _d: False,
                is_window_open=lambda _s, _d: False,
                request_quit=lambda _p: 0,
                run_installer=_run_inst,
                read_exe_version=lambda _p: "0.1.0-dev.202612130200",
                launch_background=lambda _p, _s: (True, False),
                git_meta=lambda _r: ("feat/test", head_sha[:12], False),
                sleep=clock.sleep,
                monotonic=clock.monotonic,
                now_iso=lambda: "2026-12-13T02:00:00Z",
                git_head_sha=lambda _r: head_sha,
                create_backup=lambda _s, _o, _n: None,
            )
            rc_ok, rec_ok = package.run_dev_install(
                root=repo,
                setup_exe=setup_exe,
                new_version="0.1.0-dev.202612130200",
                env={"LOCALAPPDATA": fake_local},
                ops=ops_ok,
                receipt_path=receipt_path,
            )
            self.assertEqual(rc_ok, 0)
            self.assertEqual(rec_ok.gitHeadSha, head_sha)
            self.assertEqual(len(rec_ok.sourceFingerprint), 64)

            loaded = json.loads(receipt_path.read_text(encoding="utf-8"))
            fresh, fresh_errs = package.verify_receipt_freshness(loaded, root=repo, current_head_sha=head_sha)
            self.assertTrue(fresh, f"expected fresh receipt, got {fresh_errs}")

            # Modify source file -> old receipt MUST fail freshness check
            src_file.write_text('__version__ = "0.1.1"\n', encoding="utf-8", newline="\n")
            stale, stale_errs = package.verify_receipt_freshness(loaded, root=repo, current_head_sha=head_sha)
            self.assertFalse(stale)
            self.assertTrue(any("sourceFingerprint" in e for e in stale_errs))

            # Advancing HEAD SHA also invalidates old receipt
            stale_head, head_errs = package.verify_receipt_freshness(
                loaded,
                root=repo,
                current_head_sha="b" * 40,
                current_fingerprint=rec_ok.sourceFingerprint,
            )
            self.assertFalse(stale_head)
            self.assertTrue(any("gitHeadSha" in e for e in head_errs))


if __name__ == "__main__":
    unittest.main(verbosity=1)
