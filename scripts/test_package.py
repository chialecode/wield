"""Offline unit tests for scripts/package.py and NSIS 3.13 script contracts.

Zero third-party dependencies (Python 3.12 standard library only). Runs identically
on Linux and Windows CI without invoking NSIS or touching real registry/shortcuts.

Run from any directory:
    python -B scripts/test_package.py
"""

from __future__ import annotations

from datetime import UTC, datetime
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest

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


if __name__ == "__main__":
    unittest.main(verbosity=1)
