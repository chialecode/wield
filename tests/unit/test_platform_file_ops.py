"""Unit tests for cross-platform file-manager reveal and safe Trash primitives.

All OS Shell/COM and Recycle Bin calls are verified via isolated mock bindings or
injectable seams so tests run cleanly under `WIELD_QUIET=1` on both Windows and Linux CI
with ZERO real Explorer windows and ZERO real Recycle Bin mutations.
"""

from __future__ import annotations

import ast
import ctypes
import os
from pathlib import Path
import stat
import subprocess
import sys
from typing import Any

import pytest

import wield.platform as platform_pkg
from wield.platform import (
    COINIT_APARTMENTTHREADED,
    COINIT_DISABLE_OLE1DDE,
    FO_DELETE,
    FOF_ALLOWUNDO,
    FOF_NOCONFIRMATION,
    FOF_NOERRORUI,
    FOF_SILENT,
    FOF_WANTNUKEWARNING,
    RPC_E_CHANGED_MODE,
    SHFILEOPSTRUCTW,
    TRASH_SHFILEOP_FLAGS,
    FileOpsBackend,
    NullFileOpsBackend,
    PosixFileOpsBackend,
    TrashResult,
    WindowsFileOpsBackend,
    create_file_ops_backend,
    move_path_to_trash,
    open_directory_in_file_manager,
    reveal_path_in_file_manager,
)
from wield.platform.file_ops import (
    DE_ACCESSDENIEDSRC,
    DE_OPCANCELLED,
    DELETE_ACCESS,
    DRIVE_CDROM,
    DRIVE_FIXED,
    DRIVE_RAMDISK,
    DRIVE_REMOTE,
    DRIVE_REMOVABLE,
    DRIVE_UNKNOWN,
    ERROR_ACCESS_DENIED,
    ERROR_CANCELLED,
    ERROR_FILE_NOT_FOUND,
    ERROR_LOCK_VIOLATION,
    ERROR_PATH_NOT_FOUND,
    ERROR_SHARING_VIOLATION,
    INVALID_HANDLE_VALUE,
    S_FALSE,
    S_OK,
    SW_SHOWNORMAL,
)


class _FakeOle32:
    def __init__(self, *, co_init_hr: int = S_OK) -> None:
        self.co_init_hr = co_init_hr
        self.calls: list[tuple[str, tuple[object, ...]]] = []

    def CoInitializeEx(self, reserved: object, coinit: int) -> int:
        self.calls.append(("CoInitializeEx", (reserved, coinit)))
        return self.co_init_hr

    def CoUninitialize(self) -> None:
        self.calls.append(("CoUninitialize", ()))


class _FakeShell32:
    def __init__(
        self,
        *,
        pidl_value: int | None = 0x12345678,
        select_hr: int = S_OK,
        select_raises: Exception | None = None,
        shell_execute_result: int = 42,
        shfileop_return: int = 0,
        shfileop_aborted: int = 0,
    ) -> None:
        self.pidl_value = pidl_value
        self.select_hr = select_hr
        self.select_raises = select_raises
        self.shell_execute_result = shell_execute_result
        self.shfileop_return = shfileop_return
        self.shfileop_aborted = shfileop_aborted
        self.calls: list[tuple[str, tuple[object, ...]]] = []
        self.captured_shfileop: list[dict[str, object]] = []

    def ILCreateFromPathW(self, path: str) -> int | None:
        self.calls.append(("ILCreateFromPathW", (path,)))
        return self.pidl_value

    def ILFree(self, pidl: object) -> None:
        self.calls.append(("ILFree", (pidl,)))

    def SHOpenFolderAndSelectItems(self, pidl: object, cidl: int, apidl: object, flags: int) -> int:
        self.calls.append(("SHOpenFolderAndSelectItems", (pidl, cidl, apidl, flags)))
        if self.select_raises is not None:
            raise self.select_raises
        return self.select_hr

    def ShellExecuteW(
        self,
        hwnd: object,
        operation: str | None,
        file_path: str,
        params: str | None,
        directory: str | None,
        show_cmd: int,
    ) -> int:
        self.calls.append(("ShellExecuteW", (hwnd, operation, file_path, params, directory, show_cmd)))
        return self.shell_execute_result

    def SHFileOperationW(self, op_ptr: Any) -> int:
        op: SHFILEOPSTRUCTW = op_ptr._obj
        pfrom_addr = int(op.pFrom or 0)
        decoded_raw = ""
        has_double_nul = False
        if pfrom_addr:
            # Read UTF-16 code units until double-NUL terminator (bounded for safety).
            chars: list[str] = []
            max_chars = 4096
            for idx in range(max_chars):
                ch = ctypes.c_wchar.from_address(pfrom_addr + idx * ctypes.sizeof(ctypes.c_wchar)).value
                if ch == "\x00":
                    nxt = ctypes.c_wchar.from_address(pfrom_addr + (idx + 1) * ctypes.sizeof(ctypes.c_wchar)).value
                    if nxt == "\x00":
                        has_double_nul = True
                        break
                    chars.append("\x00")
                else:
                    chars.append(ch)
            decoded_raw = "".join(chars)

        op.fAnyOperationsAborted = self.shfileop_aborted
        self.captured_shfileop.append(
            {
                "wFunc": int(op.wFunc),
                "fFlags": int(op.fFlags),
                "pFrom": decoded_raw,
                "has_double_nul": has_double_nul,
                "aborted": int(op.fAnyOperationsAborted),
            }
        )
        self.calls.append(("SHFileOperationW", (decoded_raw, int(op.wFunc), int(op.fFlags))))
        return self.shfileop_return


class _FakeKernel32:
    def __init__(
        self,
        *,
        drive_type: int = DRIVE_FIXED,
        create_file_handle: int | None = 0x999,
        last_error: int = 0,
    ) -> None:
        self.drive_type = drive_type
        self.create_file_handle = create_file_handle
        self.last_error = last_error
        self.calls: list[tuple[str, tuple[object, ...]]] = []

    def GetDriveTypeW(self, root: str) -> int:
        self.calls.append(("GetDriveTypeW", (root,)))
        return self.drive_type

    def CreateFileW(
        self,
        path: str,
        access: int,
        share_mode: int,
        sec: object,
        disp: int,
        flags: int,
        template: object,
    ) -> int | None:
        self.calls.append(("CreateFileW", (path, access, share_mode, disp, flags)))
        return self.create_file_handle

    def CloseHandle(self, handle: object) -> int:
        self.calls.append(("CloseHandle", (handle,)))
        return 1


class _FakeWin32Bindings:
    def __init__(
        self,
        *,
        ole32: _FakeOle32 | None = None,
        shell32: _FakeShell32 | None = None,
        kernel32: _FakeKernel32 | None = None,
    ) -> None:
        self.ole32 = ole32 if ole32 is not None else _FakeOle32()
        self.shell32 = shell32 if shell32 is not None else _FakeShell32()
        self.kernel32 = kernel32 if kernel32 is not None else _FakeKernel32()

    def get_last_error(self) -> int:
        return self.kernel32.last_error


# ---------------------------------------------------------------------------
# Exports, Protocols, ABI, and Light-Startup Compliance
# ---------------------------------------------------------------------------


def test_platform_exports_protocols_and_zero_eager_pyside6_import() -> None:
    for symbol in (
        "FileOpsBackend",
        "NullFileOpsBackend",
        "WindowsFileOpsBackend",
        "PosixFileOpsBackend",
        "TrashResult",
        "TrashErrorCode",
        "create_file_ops_backend",
        "reveal_path_in_file_manager",
        "open_directory_in_file_manager",
        "move_path_to_trash",
    ):
        assert symbol in platform_pkg.__all__
        assert hasattr(platform_pkg, symbol)

    assert isinstance(NullFileOpsBackend(), FileOpsBackend)
    assert isinstance(WindowsFileOpsBackend(bindings=_FakeWin32Bindings()), FileOpsBackend)
    assert isinstance(PosixFileOpsBackend(platform_name="linux"), FileOpsBackend)

    # Verify zero eager top-level PySide6 import in wield.platform (preserves light startup)
    platform_dir = Path(__file__).resolve().parents[2] / "packages" / "wield-app" / "src" / "wield" / "platform"
    for filename in ("__init__.py", "file_ops.py", "protocols.py", "windows_chrome.py"):
        tree = ast.parse((platform_dir / filename).read_text(encoding="utf-8"), filename=filename)
        for stmt in tree.body:
            if isinstance(stmt, ast.Import):
                assert all(not alias.name.startswith("PySide6") for alias in stmt.names), filename
            elif isinstance(stmt, ast.ImportFrom):
                assert not (stmt.module or "").startswith("PySide6"), filename

    # Verify zero eager PySide6 import AND PySide6 QFile.moveToTrash API in an isolated child
    # subprocess so the shared pytest process stays strictly PySide6-free for pure-Python POC gates.
    probe_code = (
        "import sys; "
        "import wield.platform; "
        "assert 'PySide6' not in sys.modules; "
        "from PySide6.QtCore import QFile; "
        "assert callable(getattr(QFile, 'moveToTrash', None)); "
        "assert callable(getattr(QFile(), 'moveToTrash', None))"
    )
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    probe = subprocess.run(
        [sys.executable, "-B", "-c", probe_code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        creationflags=creationflags,
        check=False,
    )
    assert probe.returncode == 0, f"Isolated PySide6 QFile.moveToTrash probe failed: {probe.stderr or probe.stdout}"

    # Verify Win32 SHFILEOPSTRUCTW ABI size (56 bytes on 64-bit, 30 bytes packed on 32-bit)
    expected_size = 56 if ctypes.sizeof(ctypes.c_void_p) == 8 else 30
    assert ctypes.sizeof(SHFILEOPSTRUCTW) == expected_size


# ---------------------------------------------------------------------------
# Windows SHOpenFolderAndSelectItems + Explorer Fallback
# ---------------------------------------------------------------------------


def test_win32_reveal_uses_shopenfolderandselectitems_for_tricky_filenames(tmp_path: Path) -> None:
    folder = tmp_path / "中文 录播 [Archive]"
    folder.mkdir()
    sample = folder / "[2025-12-25 00-16][test], 直播 & 字幕 (1080p).mp4"
    sample.write_bytes(b"mp4-sample")

    bindings = _FakeWin32Bindings()
    backend = WindowsFileOpsBackend(bindings=bindings)

    assert reveal_path_in_file_manager(sample, backend=backend) is True

    assert bindings.ole32.calls == [
        ("CoInitializeEx", (None, COINIT_APARTMENTTHREADED | COINIT_DISABLE_OLE1DDE)),
        ("CoUninitialize", ()),
    ]
    expected_norm = os.path.normpath(os.path.abspath(str(sample)))
    assert bindings.shell32.calls == [
        ("ILCreateFromPathW", (expected_norm,)),
        ("SHOpenFolderAndSelectItems", (0x12345678, 0, None, 0)),
        ("ILFree", (0x12345678,)),
    ]


def test_win32_reveal_handles_com_s_false_and_rpc_e_changed_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sample = tmp_path / "[2025-12-25 00-16][test].mp4"
    sample.write_bytes(b"mp4")

    # 1. S_FALSE (COM already initialized in STA on Qt main thread): MUST still balance CoUninitialize()
    bindings_s_false = _FakeWin32Bindings(ole32=_FakeOle32(co_init_hr=S_FALSE))
    backend_s_false = WindowsFileOpsBackend(bindings=bindings_s_false)
    assert backend_s_false.reveal_path(sample) is True
    assert [name for name, _ in bindings_s_false.ole32.calls] == ["CoInitializeEx", "CoUninitialize"]
    assert [name for name, _ in bindings_s_false.shell32.calls] == [
        "ILCreateFromPathW",
        "SHOpenFolderAndSelectItems",
        "ILFree",
    ]

    # 2. RPC_E_CHANGED_MODE (MTA thread): MUST NOT call CoUninitialize(); if select fails, falls back to explorer.exe
    popen_calls: list[tuple[object, dict[str, object]]] = []

    def _fake_popen(argv: object, **kwargs: object) -> object:
        popen_calls.append((argv, kwargs))
        return object()

    monkeypatch.setattr(subprocess, "Popen", _fake_popen)
    bindings_mta = _FakeWin32Bindings(
        ole32=_FakeOle32(co_init_hr=RPC_E_CHANGED_MODE),
        shell32=_FakeShell32(select_hr=-2147467259),  # E_FAIL
    )
    backend_mta = WindowsFileOpsBackend(bindings=bindings_mta)
    assert backend_mta.reveal_path(sample) is True
    assert [name for name, _ in bindings_mta.ole32.calls] == ["CoInitializeEx"]
    assert [name for name, _ in bindings_mta.shell32.calls] == [
        "ILCreateFromPathW",
        "SHOpenFolderAndSelectItems",
        "ILFree",
    ]
    assert len(popen_calls) == 1
    expected_norm = os.path.normpath(os.path.abspath(str(sample)))
    assert popen_calls[0][0] == f'explorer.exe /select,"{expected_norm}"'
    assert popen_calls[0][1].get("shell") is False


def test_win32_reveal_fallbacks_when_com_or_pidl_or_select_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sample = tmp_path / "clip, [test].mp4"
    sample.write_bytes(b"mp4")

    popen_calls: list[tuple[object, dict[str, object]]] = []
    monkeypatch.setattr(subprocess, "Popen", lambda argv, **kw: popen_calls.append((argv, kw)) or object())

    # 1. Fatal CoInitializeEx error -> skip ILCreateFromPathW & CoUninitialize, fall back to quoted explorer.exe
    b_com_fail = _FakeWin32Bindings(ole32=_FakeOle32(co_init_hr=-2147467259))
    assert WindowsFileOpsBackend(bindings=b_com_fail).reveal_path(sample) is True
    assert [name for name, _ in b_com_fail.ole32.calls] == ["CoInitializeEx"]
    assert b_com_fail.shell32.calls == []
    assert len(popen_calls) == 1
    expected_sample = os.path.normpath(os.path.abspath(str(sample)))
    assert popen_calls[0][0] == f'explorer.exe /select,"{expected_sample}"'
    assert popen_calls[0][1].get("shell") is False

    # 1b. Comma-without-space filename MUST also be quoted as `/select,"<path>"` with shell=False
    comma_no_space = tmp_path / "[2025][test],clip.mp4"
    comma_no_space.write_bytes(b"mp4")
    popen_calls.clear()
    assert (
        WindowsFileOpsBackend(bindings=_FakeWin32Bindings(ole32=_FakeOle32(co_init_hr=-2147467259))).reveal_path(
            comma_no_space
        )
        is True
    )
    expected_comma = os.path.normpath(os.path.abspath(str(comma_no_space)))
    assert len(popen_calls) == 1
    assert popen_calls[0][0] == f'explorer.exe /select,"{expected_comma}"'
    assert popen_calls[0][1].get("shell") is False

    # 1c. Rejects embedded double quotes safely without spawning Popen
    popen_calls.clear()
    assert (
        WindowsFileOpsBackend(bindings=_FakeWin32Bindings())._run_explorer_select_fallback('C:\\bad"clip.mp4') is False
    )
    assert popen_calls == []

    # 2. ILCreateFromPathW returns NULL (0) -> do NOT call ILFree(0), still call CoUninitialize, fall back
    popen_calls.clear()
    b_null_pidl = _FakeWin32Bindings(shell32=_FakeShell32(pidl_value=0))
    assert WindowsFileOpsBackend(bindings=b_null_pidl).reveal_path(sample) is True
    assert [name for name, _ in b_null_pidl.shell32.calls] == ["ILCreateFromPathW"]
    assert [name for name, _ in b_null_pidl.ole32.calls] == ["CoInitializeEx", "CoUninitialize"]
    assert len(popen_calls) == 1

    # 3. SHOpenFolderAndSelectItems raises OSError -> ILFree + CoUninitialize still execute in finally
    popen_calls.clear()
    b_exc = _FakeWin32Bindings(shell32=_FakeShell32(select_raises=OSError("shell busy")))
    assert WindowsFileOpsBackend(bindings=b_exc).reveal_path(sample) is True
    assert [name for name, _ in b_exc.shell32.calls] == [
        "ILCreateFromPathW",
        "SHOpenFolderAndSelectItems",
        "ILFree",
    ]
    assert [name for name, _ in b_exc.ole32.calls] == ["CoInitializeEx", "CoUninitialize"]
    assert len(popen_calls) == 1


def test_win32_reveal_directory_and_missing_file_contracts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sub = tmp_path / "season_01"
    sub.mkdir()
    missing = sub / "deleted.mp4"

    # 1. Existing directory (default select_directory=False) opens directory via ShellExecuteW
    b_open = _FakeWin32Bindings()
    backend_open = WindowsFileOpsBackend(bindings=b_open)
    assert reveal_path_in_file_manager(sub, backend=backend_open) is True
    assert b_open.shell32.calls == [
        ("ShellExecuteW", (None, "open", os.path.normpath(os.path.abspath(str(sub))), None, None, SW_SHOWNORMAL))
    ]

    # 1b. When ShellExecuteW fails (<= 32), open_directory falls back to explorer.exe <dir> (shell=False)
    b_shellexec_fail = _FakeWin32Bindings(shell32=_FakeShell32(shell_execute_result=2))
    fallback_cmds: list[list[str]] = []
    monkeypatch.setattr(subprocess, "Popen", lambda argv, **_kw: fallback_cmds.append(argv) or object())
    assert WindowsFileOpsBackend(bindings=b_shellexec_fail).open_directory(sub) is True
    assert fallback_cmds == [["explorer.exe", os.path.normpath(os.path.abspath(str(sub)))]]

    # 2. Existing directory with select_directory=True highlights folder in its parent via SHOpenFolderAndSelectItems
    b_sel = _FakeWin32Bindings()
    backend_sel = WindowsFileOpsBackend(bindings=b_sel)
    assert reveal_path_in_file_manager(sub, backend=backend_sel, select_directory=True) is True
    assert [name for name, _ in b_sel.shell32.calls] == [
        "ILCreateFromPathW",
        "SHOpenFolderAndSelectItems",
        "ILFree",
    ]

    # 3. Missing file with fallback_to_parent=True opens parent directory
    fallback_dirs: list[Path] = []
    assert (
        reveal_path_in_file_manager(
            missing,
            backend=backend_open,
            fallback_to_parent=True,
            open_dir_fallback=lambda d: fallback_dirs.append(d) or True,
        )
        is True
    )
    assert fallback_dirs == [sub]

    # 4. Missing file with fallback_to_parent=False returns False without opening parent
    fallback_dirs.clear()
    assert (
        reveal_path_in_file_manager(
            missing,
            backend=backend_open,
            fallback_to_parent=False,
            open_dir_fallback=lambda d: fallback_dirs.append(d) or True,
        )
        is False
    )
    assert fallback_dirs == []

    # 5. Missing file AND missing parent returns False
    assert reveal_path_in_file_manager(tmp_path / "nope" / "gone.mp4", backend=backend_open) is False

    # 6. Invalid paths return False
    assert reveal_path_in_file_manager("", backend=backend_open) is False
    assert reveal_path_in_file_manager("   ", backend=backend_open) is False
    assert reveal_path_in_file_manager("bad\x00file.mp4", backend=backend_open) is False


def test_win32_extended_prefix_stripped_before_shell_calls(tmp_path: Path) -> None:
    sample = tmp_path / "clip.mp4"
    sample.write_bytes(b"mp4")
    extended = f"\\\\?\\{os.path.abspath(str(sample))}"

    bindings = _FakeWin32Bindings()
    backend = WindowsFileOpsBackend(bindings=bindings)
    if sys.platform == "win32":
        assert backend.reveal_path(Path(extended)) is True
        called_path = bindings.shell32.calls[0][1][0]
        assert isinstance(called_path, str)
        assert not called_path.startswith("\\\\?\\")
        assert called_path == os.path.normpath(os.path.abspath(str(sample)))


# ---------------------------------------------------------------------------
# macOS & Linux Reveal / Open Branches
# ---------------------------------------------------------------------------


def test_macos_and_linux_reveal_and_open_directory(tmp_path: Path) -> None:
    media_dir = tmp_path / "录播 [2025]"
    media_dir.mkdir()
    sample = media_dir / "[2025-12-25 00-16][test], demo.mp4"
    sample.write_bytes(b"mp4")
    norm_sample = os.path.normpath(os.path.abspath(str(sample)))
    norm_dir = os.path.normpath(os.path.abspath(str(media_dir)))

    # macOS file reveal -> open -R <path>
    mac_cmds: list[list[str]] = []
    assert reveal_path_in_file_manager(sample, platform="darwin", runner=mac_cmds.append) is True
    assert mac_cmds == [["open", "-R", norm_sample]]

    # macOS directory open (default) -> open <dir>
    mac_cmds.clear()
    assert reveal_path_in_file_manager(media_dir, platform="darwin", runner=mac_cmds.append) is True
    assert mac_cmds == [["open", norm_dir]]

    # macOS directory reveal (select_directory=True) -> open -R <dir>
    mac_cmds.clear()
    assert (
        reveal_path_in_file_manager(media_dir, platform="darwin", runner=mac_cmds.append, select_directory=True) is True
    )
    assert mac_cmds == [["open", "-R", norm_dir]]

    # Linux D-Bus ShowItems primary path
    dbus_calls: list[list[str]] = []
    linux_fallback_cmds: list[list[str]] = []
    linux_backend = PosixFileOpsBackend(
        platform_name="linux",
        runner=linux_fallback_cmds.append,
        dbus_runner=lambda argv: dbus_calls.append(argv) or 0,
        which=lambda cmd: f"/usr/bin/{cmd}",
    )
    assert reveal_path_in_file_manager(sample, backend=linux_backend) is True
    assert len(dbus_calls) == 1
    assert dbus_calls[0][0] == "dbus-send"
    assert "org.freedesktop.FileManager1.ShowItems" in dbus_calls[0]
    assert any(arg.startswith("array:string:file://") for arg in dbus_calls[0])
    assert linux_fallback_cmds == []

    # Linux D-Bus returns non-zero -> falls back cleanly to xdg-open parent dir
    dbus_fail_backend = PosixFileOpsBackend(
        platform_name="linux",
        runner=linux_fallback_cmds.append,
        dbus_runner=lambda _argv: 1,
        which=lambda cmd: f"/usr/bin/{cmd}",
    )
    assert reveal_path_in_file_manager(sample, backend=dbus_fail_backend) is True
    assert linux_fallback_cmds == [["xdg-open", norm_dir]]

    # Linux without dbus-send -> falls back to open_dir_fallback or xdg-open
    linux_fallback_cmds.clear()
    no_dbus_backend = PosixFileOpsBackend(
        platform_name="linux",
        runner=linux_fallback_cmds.append,
        which=lambda cmd: "/usr/bin/xdg-open" if cmd == "xdg-open" else None,
    )
    assert open_directory_in_file_manager(media_dir, backend=no_dbus_backend) is True
    assert linux_fallback_cmds == [["xdg-open", norm_dir]]


# ---------------------------------------------------------------------------
# Quiet-Mode Safety Guarantees (WIELD_QUIET=1)
# ---------------------------------------------------------------------------


def test_quiet_mode_blocks_real_os_calls_but_honors_injected_seams(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sample = tmp_path / "quiet_guard.mp4"
    sample.write_bytes(b"payload")
    monkeypatch.setenv("WIELD_QUIET", "1")

    popen_calls: list[object] = []
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: popen_calls.append((a, kw)) or object())

    # 1. Factory returns NullFileOpsBackend under WIELD_QUIET=1
    quiet_backend = create_file_ops_backend()
    assert isinstance(quiet_backend, NullFileOpsBackend)
    assert quiet_backend.is_supported is False

    # 2. reveal / open_directory return False with zero spawns
    assert reveal_path_in_file_manager(sample, platform="win32") is False
    assert open_directory_in_file_manager(tmp_path, platform="win32") is False
    assert popen_calls == []

    # 3. move_path_to_trash refuses real OS Recycle Bin writes under WIELD_QUIET=1
    res = move_path_to_trash(sample)
    assert res.ok is False
    assert res.error_code == "quiet_mode"
    assert sample.exists()

    # 4. Injected runner / open_dir_fallback STILL work under WIELD_QUIET=1
    captured: list[list[str]] = []
    assert reveal_path_in_file_manager(sample, platform="win32", runner=captured.append) is True
    assert captured == [["explorer.exe", f"/select,{os.path.normpath(os.path.abspath(str(sample)))}"]]

    opened_dirs: list[Path] = []
    assert (
        reveal_path_in_file_manager(
            tmp_path,
            platform="win32",
            open_dir_fallback=lambda d: opened_dirs.append(d) or True,
        )
        is True
    )
    assert opened_dirs == [tmp_path]


# ---------------------------------------------------------------------------
# Safe Trash / Recycle Bin Operations (Qt primary + Win32 SHFileOperationW fallback)
# ---------------------------------------------------------------------------


def test_move_path_to_trash_validation_and_qt_primary_success(tmp_path: Path) -> None:
    # 1. Invalid & missing paths
    assert move_path_to_trash("").error_code == "invalid_path"
    assert move_path_to_trash("   ").error_code == "invalid_path"
    assert move_path_to_trash("bad\x00clip.mp4").error_code == "invalid_path"
    assert move_path_to_trash(tmp_path / "does_not_exist.mp4").error_code == "not_found"

    # 2. Directories rejected by default (allow_directory=False)
    sub = tmp_path / "recordings_dir"
    sub.mkdir()
    qt_calls: list[str] = []
    win_backend = WindowsFileOpsBackend(
        bindings=_FakeWin32Bindings(),
        qt_trash_fn=lambda p: (qt_calls.append(p) is None, "trash://item", None),
    )
    dir_res = move_path_to_trash(sub, backend=win_backend)
    assert dir_res.ok is False
    assert dir_res.error_code == "is_directory"
    assert qt_calls == []

    # 3. Directory allowed explicitly when allow_directory=True
    dir_ok = move_path_to_trash(sub, allow_directory=True, backend=win_backend)
    assert dir_ok.ok is True
    assert qt_calls == [os.path.normpath(os.path.abspath(str(sub)))]

    # 4. Tricky filename moved cleanly via Qt primary
    qt_calls.clear()
    sample = sub / "[2025-12-25 00-16][test], 录播.mp4"
    sample.write_bytes(b"video-data")
    res = move_path_to_trash(sample, backend=win_backend)
    assert res == TrashResult(ok=True, trashed_path="trash://item", error=None, error_code=None)
    assert qt_calls == [os.path.normpath(os.path.abspath(str(sample)))]


def test_move_path_to_trash_locked_and_permission_classification_never_bypasses_qt(tmp_path: Path) -> None:
    sample = tmp_path / "playing_in_mpv.mp4"
    sample.write_bytes(b"mp4-locked")

    # 1. Qt returns False + CreateFileW probe detects ERROR_SHARING_VIOLATION (32) -> file_locked
    b_locked = _FakeWin32Bindings(
        kernel32=_FakeKernel32(
            drive_type=DRIVE_FIXED,
            create_file_handle=INVALID_HANDLE_VALUE,
            last_error=ERROR_SHARING_VIOLATION,
        )
    )
    backend_locked = WindowsFileOpsBackend(
        bindings=b_locked,
        qt_trash_fn=lambda _p: (False, None, "Unable to move file to trash"),
    )
    res_locked = move_path_to_trash(sample, backend=backend_locked)
    assert res_locked.ok is False
    assert res_locked.error_code == "file_locked"
    assert res_locked.error is not None and "占用" in res_locked.error
    # CRITICAL: SHFileOperationW must NOT be called when QFile.moveToTrash returned False
    assert b_locked.shell32.captured_shfileop == []
    assert any(name == "CreateFileW" and args[1] == DELETE_ACCESS for name, args in b_locked.kernel32.calls)

    # 2. ERROR_LOCK_VIOLATION (33) -> file_locked
    b_lock33 = _FakeWin32Bindings(
        kernel32=_FakeKernel32(create_file_handle=INVALID_HANDLE_VALUE, last_error=ERROR_LOCK_VIOLATION)
    )
    res_lock33 = move_path_to_trash(
        sample,
        backend=WindowsFileOpsBackend(bindings=b_lock33, qt_trash_fn=lambda _p: (False, None, "")),
    )
    assert res_lock33.error_code == "file_locked"

    # 3. ERROR_ACCESS_DENIED (5) -> permission_denied
    b_perm = _FakeWin32Bindings(
        kernel32=_FakeKernel32(create_file_handle=INVALID_HANDLE_VALUE, last_error=ERROR_ACCESS_DENIED)
    )
    res_perm = move_path_to_trash(
        sample,
        backend=WindowsFileOpsBackend(bindings=b_perm, qt_trash_fn=lambda _p: (False, None, "")),
    )
    assert res_perm.error_code == "permission_denied"

    # 4. Localized Windows sharing message classified as file_locked even if probe succeeds
    b_ok_probe = _FakeWin32Bindings(kernel32=_FakeKernel32(create_file_handle=0x123, last_error=0))
    res_msg = move_path_to_trash(
        sample,
        backend=WindowsFileOpsBackend(
            bindings=b_ok_probe,
            qt_trash_fn=lambda _p: (False, None, "另一个程序正在使用此文件，进程无法访问。"),
        ),
    )
    assert res_msg.error_code == "file_locked"
    assert any(name == "CloseHandle" for name, _ in b_ok_probe.kernel32.calls)


def test_move_path_to_trash_never_follows_symlinks_and_rejects_dir_symlinks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_file = tmp_path / "real_target.mp4"
    real_file.write_bytes(b"precious-recording")
    real_dir = tmp_path / "real_folder"
    real_dir.mkdir()

    # Deterministic lstat-based verification (works on all OSes even without Windows symlink privileges)
    fake_file_link = tmp_path / "link_to_file.mp4"
    fake_dir_link = tmp_path / "link_to_dir"
    real_lstat = os.lstat
    real_isdir = os.path.isdir

    class _FakeStat:
        def __init__(self, st_mode: int) -> None:
            self.st_mode = st_mode

    def _patched_lstat(path_arg: object, *args: object, **kwargs: object) -> object:
        p = os.path.normpath(os.path.abspath(os.fspath(path_arg)))  # type: ignore[arg-type]
        if p == os.path.normpath(os.path.abspath(str(fake_file_link))):
            return _FakeStat(stat.S_IFLNK | 0o777)
        if p == os.path.normpath(os.path.abspath(str(fake_dir_link))):
            return _FakeStat(stat.S_IFLNK | 0o777)
        return real_lstat(path_arg, *args, **kwargs)  # type: ignore[arg-type]

    def _patched_isdir(path_arg: object) -> bool:
        p = os.path.normpath(os.path.abspath(os.fspath(path_arg)))  # type: ignore[arg-type]
        if p == os.path.normpath(os.path.abspath(str(fake_dir_link))):
            return True
        if p == os.path.normpath(os.path.abspath(str(fake_file_link))):
            return False
        return real_isdir(path_arg)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "lstat", _patched_lstat)
    monkeypatch.setattr(os.path, "isdir", _patched_isdir)

    trashed_args: list[str] = []
    backend = WindowsFileOpsBackend(
        bindings=_FakeWin32Bindings(),
        qt_trash_fn=lambda p: (trashed_args.append(p) is None, None, None),
    )

    # 1. File symlink passes the symlink's OWN path (never resolved to real_file)
    link_res = move_path_to_trash(fake_file_link, backend=backend)
    assert link_res.ok is True
    assert trashed_args == [os.path.normpath(os.path.abspath(str(fake_file_link)))]
    assert real_file.exists()

    # 2. Directory symlink is REJECTED by default (allow_directory=False)
    trashed_args.clear()
    dir_link_res = move_path_to_trash(fake_dir_link, backend=backend)
    assert dir_link_res.ok is False
    assert dir_link_res.error_code == "is_directory"
    assert trashed_args == []
    assert real_dir.exists()


def test_win32_shfileoperationw_fallback_flags_double_nul_and_error_mapping(tmp_path: Path) -> None:
    sample = tmp_path / "[2025-12-25 00-16][test], fallback.mp4"
    sample.write_bytes(b"mp4")
    expected_norm = os.path.normpath(os.path.abspath(str(sample)))

    # 1. ImportError on Qt trash falls back cleanly to guarded SHFileOperationW
    def _qt_missing(_p: str) -> tuple[bool, str | None, str | None]:
        raise ImportError("PySide6 not installed")

    b_ok = _FakeWin32Bindings(shell32=_FakeShell32(shfileop_return=0, shfileop_aborted=0))
    backend_ok = WindowsFileOpsBackend(bindings=b_ok, qt_trash_fn=_qt_missing, prefer_qt_trash=True)
    res_ok = move_path_to_trash(sample, backend=backend_ok)
    assert res_ok.ok is True
    assert len(b_ok.shell32.captured_shfileop) == 1
    captured = b_ok.shell32.captured_shfileop[0]
    assert captured["wFunc"] == FO_DELETE
    assert captured["fFlags"] == TRASH_SHFILEOP_FLAGS
    assert int(captured["fFlags"]) & FOF_ALLOWUNDO  # type: ignore[arg-type]
    assert int(captured["fFlags"]) & FOF_NOCONFIRMATION  # type: ignore[arg-type]
    assert int(captured["fFlags"]) & FOF_SILENT  # type: ignore[arg-type]
    assert int(captured["fFlags"]) & FOF_NOERRORUI  # type: ignore[arg-type]
    assert int(captured["fFlags"]) & FOF_WANTNUKEWARNING  # type: ignore[arg-type]
    assert captured["pFrom"] == expected_norm
    assert captured["has_double_nul"] is True

    # 2. Aborted operation (e.g. Recycle Bin disabled + FOF_WANTNUKEWARNING) -> trash_unavailable
    b_aborted = _FakeWin32Bindings(shell32=_FakeShell32(shfileop_return=0, shfileop_aborted=1))
    assert (
        move_path_to_trash(sample, backend=WindowsFileOpsBackend(bindings=b_aborted, prefer_qt_trash=False)).error_code
        == "trash_unavailable"
    )

    # 3. Win32 error code classifications
    cases = [
        (ERROR_CANCELLED, "trash_unavailable"),
        (DE_OPCANCELLED, "trash_unavailable"),
        (ERROR_SHARING_VIOLATION, "file_locked"),
        (ERROR_LOCK_VIOLATION, "file_locked"),
        (ERROR_ACCESS_DENIED, "permission_denied"),
        (DE_ACCESSDENIEDSRC, "permission_denied"),
        (ERROR_FILE_NOT_FOUND, "not_found"),
        (ERROR_PATH_NOT_FOUND, "not_found"),
        (9999, "trash_failed"),
    ]
    for ret_code, expected_err in cases:
        b_err = _FakeWin32Bindings(shell32=_FakeShell32(shfileop_return=ret_code))
        res = move_path_to_trash(sample, backend=WindowsFileOpsBackend(bindings=b_err, prefer_qt_trash=False))
        assert res.ok is False
        assert res.error_code == expected_err


def test_win32_trash_never_silently_permanently_deletes_on_unc_or_unsupported_drives(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sample = tmp_path / "clip.mp4"
    sample.write_bytes(b"mp4")

    # 1. UNC network share blocked before calling Qt or SHFileOperationW
    class _FakeRegStat:
        st_mode = stat.S_IFREG | 0o644

    real_lstat = os.lstat

    def _unc_lstat(path_arg: object, *args: object, **kwargs: object) -> object:
        if str(path_arg).startswith("\\\\nas-host\\"):
            return _FakeRegStat()
        return real_lstat(path_arg, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "lstat", _unc_lstat)
    qt_calls: list[str] = []
    b_unc = _FakeWin32Bindings()
    backend_unc = WindowsFileOpsBackend(
        bindings=b_unc,
        qt_trash_fn=lambda p: (qt_calls.append(p) is None, None, None),
    )
    res_unc = backend_unc.move_to_trash(Path(r"\\nas-host\media\clip.mp4"))
    assert res_unc.ok is False
    assert res_unc.error_code == "trash_unavailable"
    assert qt_calls == []
    assert b_unc.shell32.captured_shfileop == []

    # 2. Mapped network drive (DRIVE_REMOTE), CD-ROM (DRIVE_CDROM), and RAM disk blocked on Windows drive paths
    if sys.platform == "win32":
        for bad_drive_type in (DRIVE_REMOTE, DRIVE_CDROM, DRIVE_RAMDISK):
            b_net = _FakeWin32Bindings(kernel32=_FakeKernel32(drive_type=bad_drive_type))
            res_net = move_path_to_trash(
                sample,
                backend=WindowsFileOpsBackend(bindings=b_net, qt_trash_fn=lambda _p: (True, None, None)),
            )
            assert res_net.ok is False
            assert res_net.error_code == "trash_unavailable"

        # 3. Non-fixed drives (DRIVE_REMOVABLE / DRIVE_UNKNOWN / DRIVE_RAMDISK) blocked in SHFileOperationW fallback
        for non_fixed in (DRIVE_REMOVABLE, DRIVE_UNKNOWN, DRIVE_RAMDISK):
            b_usb = _FakeWin32Bindings(kernel32=_FakeKernel32(drive_type=non_fixed))
            res_usb = move_path_to_trash(
                sample,
                backend=WindowsFileOpsBackend(bindings=b_usb, prefer_qt_trash=False),
            )
            assert res_usb.ok is False
            assert res_usb.error_code == "trash_unavailable"
            assert b_usb.shell32.captured_shfileop == []


def test_posix_trash_handles_success_missing_qt_and_errors(tmp_path: Path) -> None:
    sample = tmp_path / "demo.mp4"
    sample.write_bytes(b"mp4")

    # 1. Success
    ok_backend = PosixFileOpsBackend(
        platform_name="darwin",
        qt_trash_fn=lambda _p: (True, "/tmp/Trash/demo.mp4", None),
    )
    res_ok = move_path_to_trash(sample, backend=ok_backend)
    assert res_ok == TrashResult(ok=True, trashed_path="/tmp/Trash/demo.mp4", error=None, error_code=None)

    # 2. Missing PySide6 -> trash_unavailable (never falls back to os.unlink)
    def _raise_import(_p: str) -> tuple[bool, str | None, str | None]:
        raise ImportError("PySide6 missing")

    no_qt = PosixFileOpsBackend(platform_name="linux", qt_trash_fn=_raise_import)
    res_no_qt = move_path_to_trash(sample, backend=no_qt)
    assert res_no_qt.ok is False
    assert res_no_qt.error_code == "trash_unavailable"
    assert sample.exists()

    # 3. Permission denied error classification
    denied = PosixFileOpsBackend(
        platform_name="linux",
        qt_trash_fn=lambda _p: (False, None, "Permission denied"),
    )
    res_denied = move_path_to_trash(sample, backend=denied)
    assert res_denied.ok is False
    assert res_denied.error_code == "permission_denied"


@pytest.mark.windows
@pytest.mark.skipif(sys.platform != "win32", reason="Real Win32 CreateFileW lock probe runs on Windows only")
def test_win32_real_createfile_lock_probe_detects_open_handle_without_touching_trash(tmp_path: Path) -> None:
    sample = tmp_path / "open_handle_probe.mp4"
    sample.write_bytes(b"real-bytes")

    # Uses real _Win32FileOpsBindings (CreateFileW + CloseHandle) while mocking qt_trash_fn so
    # the real OS Recycle Bin is NEVER touched and the file stays intact on disk.
    backend = WindowsFileOpsBackend(qt_trash_fn=lambda _p: (False, None, "failed"))

    with sample.open("rb"):
        res_locked = move_path_to_trash(sample, backend=backend)
        assert res_locked.ok is False
        assert res_locked.error_code == "file_locked"

    res_unlocked = move_path_to_trash(sample, backend=backend)
    assert res_unlocked.ok is False
    assert res_unlocked.error_code == "trash_failed"
    assert sample.read_bytes() == b"real-bytes"
