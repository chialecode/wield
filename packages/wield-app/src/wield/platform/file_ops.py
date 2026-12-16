"""Cross-platform file-manager reveal/open and safe Trash/Recycle Bin primitives.

Keeps all OS Shell/COM calls isolated inside `wield.platform` (DEC-007 / DEC-018):
- Windows file reveal prefers pure-`ctypes` Win32 `SHOpenFolderAndSelectItems`
  (`ole32.dll` + `shell32.dll`, isolated `WinDLL` instances, safe `CoInitializeEx`/
  `CoUninitialize`) so Unicode, spaces, brackets `[...]`, and commas `,` highlight
  reliably and reuse an existing Explorer window, with `explorer.exe /select,<path>`
  (`shell=False`) fallback.
- Safe source-file deletion moves files to the OS Recycle Bin / Trash via lazy-imported
  `PySide6.QtCore.QFile.moveToTrash()` (backed by Win32 `IFileOperation` +
  `FOFX_RECYCLEONDELETE` on Windows, `NSFileManager` on macOS, FreeDesktop Trash on
  Linux) with a guarded pure-`ctypes` Win32 `SHFileOperationW` fallback. It never
  follows symlinks to delete targets, rejects directories by default, never silently
  bypasses Trash for permanent deletion, and refuses real OS side effects when
  `WIELD_QUIET=1` unless a test backend/runner is explicitly injected.

Zero eager `PySide6` top-level imports so `wield.platform` preserves light startup.
"""

from __future__ import annotations

from collections.abc import Callable
import contextlib
import ctypes
from ctypes import POINTER, Structure, addressof, byref, c_int, c_long, c_ssize_t, c_uint, c_ushort, c_void_p, c_wchar_p
from dataclasses import dataclass
import errno
import ntpath
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
from typing import Any, Literal, Protocol, runtime_checkable

# ---------------------------------------------------------------------------
# Win32 / Shell32 / COM Constants (platform-independent numeric values)
# ---------------------------------------------------------------------------

COINIT_APARTMENTTHREADED = 0x2
COINIT_DISABLE_OLE1DDE = 0x4
S_OK = 0
S_FALSE = 1
RPC_E_CHANGED_MODE = -2147417850  # 0x80010106 as signed 32-bit HRESULT

SW_SHOWNORMAL = 1

FO_DELETE = 0x0003
FOF_SILENT = 0x0004
FOF_NOCONFIRMATION = 0x0010
FOF_ALLOWUNDO = 0x0040
FOF_NOERRORUI = 0x0400
FOF_WANTNUKEWARNING = 0x4000
TRASH_SHFILEOP_FLAGS = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI | FOF_WANTNUKEWARNING

DRIVE_UNKNOWN = 0
DRIVE_NO_ROOT_DIR = 1
DRIVE_REMOVABLE = 2
DRIVE_FIXED = 3
DRIVE_REMOTE = 4
DRIVE_CDROM = 5
DRIVE_RAMDISK = 6

ERROR_FILE_NOT_FOUND = 2
ERROR_PATH_NOT_FOUND = 3
ERROR_ACCESS_DENIED = 5
ERROR_SHARING_VIOLATION = 32
ERROR_LOCK_VIOLATION = 33
ERROR_CANCELLED = 1223
DE_OPCANCELLED = 0x75
DE_ACCESSDENIEDSRC = 0x78

DELETE_ACCESS = 0x00010000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
FILE_SHARE_DELETE = 0x00000004
OPEN_EXISTING = 3
FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
INVALID_HANDLE_VALUE = c_void_p(-1).value

TrashErrorCode = Literal[
    "invalid_path",
    "not_found",
    "is_directory",
    "permission_denied",
    "file_locked",
    "trash_unavailable",
    "quiet_mode",
    "trash_failed",
]

CommandRunner = Callable[[list[str]], object]
QtTrashInvoker = Callable[[str], tuple[bool, str | None, str | None]]


class SHFILEOPSTRUCTW(Structure):
    """Win32 `SHFILEOPSTRUCTW` ABI layout (1-byte packed on 32-bit, natural on 64-bit)."""

    if ctypes.sizeof(c_void_p) == 4:
        _pack_ = 1

    _fields_ = [
        ("hwnd", c_void_p),
        ("wFunc", c_uint),
        ("pFrom", c_void_p),
        ("pTo", c_void_p),
        ("fFlags", c_ushort),
        ("fAnyOperationsAborted", c_int),
        ("hNameMappings", c_void_p),
        ("lpszProgressTitle", c_wchar_p),
    ]


@dataclass(frozen=True, slots=True)
class TrashResult:
    """Structured result for moving a file (or optional directory) to the OS Trash."""

    ok: bool
    trashed_path: str | None = None
    error: str | None = None
    error_code: TrashErrorCode | None = None


@runtime_checkable
class FileOpsBackend(Protocol):
    """OS platform abstraction for file-manager reveal/open and safe Trash deletion."""

    @property
    def is_supported(self) -> bool:
        """Return True iff native OS file-manager / Trash operations are available."""
        ...

    def reveal_path(
        self,
        path: Path,
        *,
        select_directory: bool = False,
        fallback_to_parent: bool = True,
        open_dir_fallback: Callable[[Path], bool] | None = None,
    ) -> bool:
        """Reveal and highlight `path` inside the OS file manager."""
        ...

    def open_directory(self, directory: Path) -> bool:
        """Open `directory` inside the OS file manager."""
        ...

    def move_to_trash(self, path: Path, *, allow_directory: bool = False) -> TrashResult:
        """Move `path` to the OS Recycle Bin / Trash without ever permanently deleting it."""
        ...


class NullFileOpsBackend:
    """Safe no-op `FileOpsBackend` for quiet/offscreen tests or unsupported platforms."""

    @property
    def is_supported(self) -> bool:
        return False

    def reveal_path(
        self,
        path: Path,
        *,
        select_directory: bool = False,
        fallback_to_parent: bool = True,
        open_dir_fallback: Callable[[Path], bool] | None = None,
    ) -> bool:
        return False

    def open_directory(self, directory: Path) -> bool:
        return False

    def move_to_trash(self, path: Path, *, allow_directory: bool = False) -> TrashResult:
        return TrashResult(
            ok=False,
            error="当前平台文件后端处于禁用或安静模式，未执行回收站操作。",
            error_code="quiet_mode",
        )


def _is_quiet_mode() -> bool:
    return os.environ.get("WIELD_QUIET", "").strip() == "1"


def _validate_raw_path(path: Path | str) -> Path | None:
    try:
        raw = os.fspath(path)
    except TypeError:
        return None
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
        return None
    return Path(raw).expanduser()


def _strip_win32_extended_prefix(path_str: str) -> str:
    if path_str.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path_str[8:]
    if path_str.startswith("\\\\?\\"):
        return path_str[4:]
    return path_str


def _is_win32_style_path(path_str: str) -> bool:
    if path_str.startswith("\\\\"):
        return True
    return len(path_str) >= 2 and path_str[0].isalpha() and path_str[1] == ":"


def _normalize_path_no_resolve(target: Path, *, target_platform: str) -> str:
    """Normalize `target` to an absolute path without following symlinks."""
    raw = str(target)
    if target_platform == "win32":
        stripped = _strip_win32_extended_prefix(raw)
        if sys.platform == "win32":
            return _strip_win32_extended_prefix(os.path.normpath(os.path.abspath(stripped)))
        if _is_win32_style_path(stripped):
            return ntpath.normpath(stripped)
        return os.path.normpath(os.path.abspath(stripped))
    return os.path.normpath(os.path.abspath(raw))


def _is_win32_unc_path(norm_path: str) -> bool:
    return norm_path.startswith("\\\\")


def _extract_win32_drive_root(norm_path: str) -> str | None:
    if len(norm_path) >= 2 and norm_path[0].isalpha() and norm_path[1] == ":":
        return f"{norm_path[0]}:\\"
    return None


def _spawn_detached_argv(argv: list[str] | str) -> bool:
    try:
        subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            shell=False,
        )
        return True
    except OSError:
        return False


def _validate_trash_target(
    path: Path | str,
    *,
    allow_directory: bool,
    target_platform: str,
) -> tuple[str | None, bool, TrashResult | None]:
    """Validate trash target via `os.lstat` without dereferencing symlinks.

    Returns `(norm_path, is_directory_entry, error_result)`.
    """
    target = _validate_raw_path(path)
    if target is None:
        return (None, False, TrashResult(ok=False, error="文件路径无效。", error_code="invalid_path"))

    norm_path = _normalize_path_no_resolve(target, target_platform=target_platform)
    try:
        st = os.lstat(norm_path)
    except FileNotFoundError:
        return (None, False, TrashResult(ok=False, error=f"文件不存在：{norm_path}", error_code="not_found"))
    except PermissionError as exc:
        return (
            None,
            False,
            TrashResult(ok=False, error=f"无权限访问文件：{exc}", error_code="permission_denied"),
        )
    except OSError as exc:
        winerror = getattr(exc, "winerror", None)
        if exc.errno == errno.ENOENT or winerror in (ERROR_FILE_NOT_FOUND, ERROR_PATH_NOT_FOUND):
            return (None, False, TrashResult(ok=False, error=f"文件不存在：{norm_path}", error_code="not_found"))
        if exc.errno in (errno.EACCES, errno.EPERM) or winerror == ERROR_ACCESS_DENIED:
            return (
                None,
                False,
                TrashResult(ok=False, error=f"无权限访问文件：{exc}", error_code="permission_denied"),
            )
        return (None, False, TrashResult(ok=False, error=f"无法读取文件信息：{exc}", error_code="trash_failed"))

    is_symlink = stat.S_ISLNK(st.st_mode)
    is_dir_entry = stat.S_ISDIR(st.st_mode)
    # Also guard POSIX symlinks pointing to a directory so default source-file deletion never
    # targets directories or directory links.
    points_to_dir = is_dir_entry or (is_symlink and os.path.isdir(norm_path))

    if points_to_dir and not allow_directory:
        return (
            None,
            True,
            TrashResult(
                ok=False,
                error=f"默认仅允许删除单个文件，已拒绝将目录移入回收站：{Path(norm_path).name}",
                error_code="is_directory",
            ),
        )

    if not is_symlink and not is_dir_entry and not stat.S_ISREG(st.st_mode):
        return (
            None,
            False,
            TrashResult(
                ok=False,
                error=f"仅支持将常规文件移入回收站：{Path(norm_path).name}",
                error_code="invalid_path",
            ),
        )

    return (norm_path, is_dir_entry, None)


def _classify_trash_error_message(message: str, *, filename: str) -> tuple[TrashErrorCode, str]:
    lower = message.lower()
    lock_tokens = (
        "sharing violation",
        "lock violation",
        "being used by another process",
        "in use",
        "resource busy",
        "text file busy",
        "另一个程序正在使用",
        "进程无法访问",
        "正在使用",
        "被占用",
    )
    if any(tok in lower for tok in lock_tokens):
        detail = f"（{message}）" if message else ""
        return (
            "file_locked",
            f"文件正被其他程序占用，无法移入回收站，请先停止播放或关闭占用程序：{filename}{detail}",
        )

    perm_tokens = (
        "access is denied",
        "permission denied",
        "operation not permitted",
        "拒绝访问",
        "权限不足",
        "没有权限",
    )
    if any(tok in lower for tok in perm_tokens):
        detail = f"（{message}）" if message else ""
        return ("permission_denied", f"权限不足，无法将文件移入回收站：{filename}{detail}")

    unavail_tokens = (
        "recycle",
        "trash",
        "回收站",
        "not supported",
        "unsupported",
        "too large",
        "cross-device",
        "network",
        "网络",
    )
    if any(tok in lower for tok in unavail_tokens):
        detail = f"（{message}）" if message else ""
        return ("trash_unavailable", f"当前位置不支持系统回收站，已取消以避免永久删除：{filename}{detail}")

    detail = f"：{message}" if message else ""
    return ("trash_failed", f"移入回收站失败（{filename}）{detail}")


def _default_qt_move_to_trash(norm_path: str) -> tuple[bool, str | None, str | None]:
    """Lazy-import `PySide6.QtCore.QFile` and call `QFile(path).moveToTrash()`.

    Uses the instance method rather than the static overload so we reliably obtain
    `qf.errorString()` on failure and avoid PySide6 overload return-type ambiguity.
    """
    from PySide6.QtCore import QFile

    qf = QFile(norm_path)
    ok = bool(qf.moveToTrash())
    if ok:
        new_name = str(qf.fileName() or "").strip()
        trashed = new_name if new_name and new_name != norm_path else None
        return (True, trashed, None)
    err_str = str(qf.errorString() or "").strip() or None
    return (False, None, err_str)


def _win32_get_last_error() -> int:
    getter: Any = getattr(ctypes, "get_last_error", None)
    if callable(getter):
        raw_err: Any = getter()
        return int(raw_err)
    return 0


class _Win32FileOpsBindings:
    """Isolated Win32 `ole32`/`shell32`/`kernel32` prototypes for file reveal and Trash."""

    def __init__(self) -> None:
        windll_ctor: Any = getattr(ctypes, "WinDLL", None)
        if windll_ctor is None:
            raise OSError("ctypes.WinDLL is only available on Windows")

        self.ole32: Any = windll_ctor("ole32", use_last_error=True)
        self.shell32: Any = windll_ctor("shell32", use_last_error=True)
        self.kernel32: Any = windll_ctor("kernel32", use_last_error=True)

        self.ole32.CoInitializeEx.argtypes = [c_void_p, c_uint]
        self.ole32.CoInitializeEx.restype = c_long
        self.ole32.CoUninitialize.argtypes = []
        self.ole32.CoUninitialize.restype = None

        self.shell32.ILCreateFromPathW.argtypes = [c_wchar_p]
        self.shell32.ILCreateFromPathW.restype = c_void_p
        self.shell32.ILFree.argtypes = [c_void_p]
        self.shell32.ILFree.restype = None
        self.shell32.SHOpenFolderAndSelectItems.argtypes = [c_void_p, c_uint, c_void_p, c_uint]
        self.shell32.SHOpenFolderAndSelectItems.restype = c_long
        self.shell32.ShellExecuteW.argtypes = [c_void_p, c_wchar_p, c_wchar_p, c_wchar_p, c_wchar_p, c_int]
        self.shell32.ShellExecuteW.restype = c_ssize_t
        self.shell32.SHFileOperationW.argtypes = [POINTER(SHFILEOPSTRUCTW)]
        self.shell32.SHFileOperationW.restype = c_int

        self.kernel32.GetDriveTypeW.argtypes = [c_wchar_p]
        self.kernel32.GetDriveTypeW.restype = c_uint
        self.kernel32.CreateFileW.argtypes = [
            c_wchar_p,
            c_uint,
            c_uint,
            c_void_p,
            c_uint,
            c_uint,
            c_void_p,
        ]
        self.kernel32.CreateFileW.restype = c_void_p
        self.kernel32.CloseHandle.argtypes = [c_void_p]
        self.kernel32.CloseHandle.restype = c_int

    def get_last_error(self) -> int:
        return _win32_get_last_error()


class WindowsFileOpsBackend:
    """Windows 10/11 file-manager reveal and safe Recycle Bin backend."""

    def __init__(
        self,
        *,
        bindings: Any | None = None,
        runner: CommandRunner | None = None,
        qt_trash_fn: QtTrashInvoker | None = None,
        prefer_qt_trash: bool = True,
    ) -> None:
        self._bindings: Any | None = bindings
        if self._bindings is None and sys.platform == "win32":
            try:
                self._bindings = _Win32FileOpsBindings()
            except OSError:
                self._bindings = None
        self._runner = runner
        self._qt_trash_fn = qt_trash_fn
        self._prefer_qt_trash = prefer_qt_trash

    @property
    def is_supported(self) -> bool:
        return self._bindings is not None or self._runner is not None or self._qt_trash_fn is not None

    def _win32_reveal_item(self, norm_path: str) -> bool:
        bindings = self._bindings
        if bindings is None:
            return False
        com_hr = int(bindings.ole32.CoInitializeEx(None, COINIT_APARTMENTTHREADED | COINIT_DISABLE_OLE1DDE))
        should_uninit = com_hr in (S_OK, S_FALSE)
        if com_hr < 0 and com_hr != RPC_E_CHANGED_MODE:
            return False

        pidl: Any = None
        try:
            pidl = bindings.shell32.ILCreateFromPathW(norm_path)
            if not pidl:
                return False
            hr = int(bindings.shell32.SHOpenFolderAndSelectItems(pidl, 0, None, 0))
            return hr >= 0
        except (OSError, ctypes.ArgumentError):
            return False
        finally:
            if pidl:
                with contextlib.suppress(OSError, ctypes.ArgumentError):
                    bindings.shell32.ILFree(pidl)
            if should_uninit:
                with contextlib.suppress(OSError, ctypes.ArgumentError):
                    bindings.ole32.CoUninitialize()

    def _run_explorer_select_fallback(self, norm_path: str) -> bool:
        if self._runner is not None:
            self._runner(["explorer.exe", f"/select,{norm_path}"])
            return True
        if '"' in norm_path:
            return False
        # Explorer parses `/select,"<path>"` directly via CreateProcessW lpCommandLine (shell=False);
        # passing an argv list via list2cmdline leaves comma-without-space unquoted and wraps spaces
        # as `"/select,<path>"`, causing Explorer to split on commas and fail selection.
        return _spawn_detached_argv(f'explorer.exe /select,"{norm_path}"')

    def open_directory(self, directory: Path) -> bool:
        target = _validate_raw_path(directory)
        if target is None:
            return False
        norm = _normalize_path_no_resolve(target, target_platform="win32")
        if not os.path.isdir(norm):
            return False
        if self._runner is not None:
            self._runner(["explorer.exe", norm])
            return True
        if self._bindings is not None:
            try:
                res = int(self._bindings.shell32.ShellExecuteW(None, "open", norm, None, None, SW_SHOWNORMAL))
                if res > 32:
                    return True
            except (OSError, ctypes.ArgumentError):
                pass
        return _spawn_detached_argv(["explorer.exe", norm])

    def reveal_path(
        self,
        path: Path,
        *,
        select_directory: bool = False,
        fallback_to_parent: bool = True,
        open_dir_fallback: Callable[[Path], bool] | None = None,
    ) -> bool:
        target = _validate_raw_path(path)
        if target is None:
            return False
        norm = _normalize_path_no_resolve(target, target_platform="win32")
        exists = os.path.lexists(norm)
        is_dir = os.path.isdir(norm) if exists else False

        if exists and is_dir and not select_directory:
            if open_dir_fallback is not None:
                return bool(open_dir_fallback(Path(norm)))
            return self.open_directory(Path(norm))

        if exists:
            # When an explicit command runner is injected (e.g. unit tests verifying argv),
            # route directly through the runner rather than invoking real Win32 Shell APIs.
            if self._runner is None and self._win32_reveal_item(norm):
                return True
            if self._run_explorer_select_fallback(norm):
                return True

        if not fallback_to_parent:
            return False
        folder = Path(norm) if is_dir else Path(norm).parent
        if not folder.is_dir():
            return False
        if open_dir_fallback is not None:
            return bool(open_dir_fallback(folder))
        return self.open_directory(folder)

    def _probe_delete_access_error(self, norm_path: str, *, is_dir: bool) -> int | None:
        """Non-destructively probe whether Windows denies `DELETE` access due to a lock or ACL."""
        bindings = self._bindings
        if bindings is None:
            return None
        flags = FILE_FLAG_OPEN_REPARSE_POINT | (FILE_FLAG_BACKUP_SEMANTICS if is_dir else 0)
        share_mode = FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE
        try:
            handle = bindings.kernel32.CreateFileW(
                norm_path,
                DELETE_ACCESS,
                share_mode,
                None,
                OPEN_EXISTING,
                flags,
                None,
            )
        except (OSError, ctypes.ArgumentError):
            return None

        if handle in (None, 0, -1, INVALID_HANDLE_VALUE):
            getter = getattr(bindings, "get_last_error", None)
            if callable(getter):
                raw_err: Any = getter()
                return int(raw_err)
            return _win32_get_last_error()

        with contextlib.suppress(OSError, ctypes.ArgumentError):
            bindings.kernel32.CloseHandle(handle)
        return None

    def _check_windows_volume_supports_trash(self, norm_path: str, *, strict_removable: bool) -> TrashResult | None:
        if _is_win32_unc_path(norm_path):
            return TrashResult(
                ok=False,
                error="网络共享路径（UNC）不支持 Windows 回收站，已取消以避免永久删除。",
                error_code="trash_unavailable",
            )
        drive_root = _extract_win32_drive_root(norm_path)
        if drive_root is None or self._bindings is None:
            return None
        try:
            drive_type = int(self._bindings.kernel32.GetDriveTypeW(drive_root))
        except (OSError, ctypes.ArgumentError):
            return None

        if strict_removable:
            is_unsupported = drive_type != DRIVE_FIXED
        else:
            is_unsupported = drive_type in {DRIVE_REMOTE, DRIVE_CDROM, DRIVE_NO_ROOT_DIR, DRIVE_RAMDISK}
        if is_unsupported:
            return TrashResult(
                ok=False,
                error=f"驱动器 {drive_root} 不支持系统回收站，已取消以避免永久删除。",
                error_code="trash_unavailable",
            )
        return None

    def _trash_via_win32_shfileop(self, norm_path: str) -> TrashResult:
        if self._bindings is None:
            return TrashResult(
                ok=False,
                error="当前环境缺少 Windows Shell 回收站接口。",
                error_code="trash_unavailable",
            )

        # SHFileOperationW can permanently delete on removable/network volumes; guard strictly.
        vol_err = self._check_windows_volume_supports_trash(norm_path, strict_removable=True)
        if vol_err is not None:
            return vol_err

        # Double-NUL terminated UTF-16 buffer (create_unicode_buffer appends the second NUL).
        path_buf = ctypes.create_unicode_buffer(norm_path + "\0")
        op = SHFILEOPSTRUCTW(
            hwnd=None,
            wFunc=FO_DELETE,
            pFrom=addressof(path_buf),
            pTo=None,
            fFlags=TRASH_SHFILEOP_FLAGS,
            fAnyOperationsAborted=0,
            hNameMappings=None,
            lpszProgressTitle=None,
        )
        try:
            ret = int(self._bindings.shell32.SHFileOperationW(byref(op)))
        except (OSError, ctypes.ArgumentError) as exc:
            return TrashResult(ok=False, error=f"调用系统回收站失败：{exc}", error_code="trash_failed")

        name = Path(norm_path).name
        if ret == 0 and not op.fAnyOperationsAborted:
            return TrashResult(ok=True, trashed_path=None, error=None, error_code=None)
        if (ret == 0 and op.fAnyOperationsAborted) or ret in (ERROR_CANCELLED, DE_OPCANCELLED):
            return TrashResult(
                ok=False,
                error=f"回收站不可用或操作被中止，已取消以避免永久删除：{name}",
                error_code="trash_unavailable",
            )
        if ret in (ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION):
            return TrashResult(
                ok=False,
                error=f"文件正被其他程序占用，无法移入回收站，请先停止播放或关闭占用程序：{name}",
                error_code="file_locked",
            )
        if ret in (ERROR_ACCESS_DENIED, DE_ACCESSDENIEDSRC):
            return TrashResult(
                ok=False,
                error=f"权限不足，无法将文件移入回收站：{name}",
                error_code="permission_denied",
            )
        if ret in (ERROR_FILE_NOT_FOUND, ERROR_PATH_NOT_FOUND):
            return TrashResult(ok=False, error=f"文件不存在：{norm_path}", error_code="not_found")
        return TrashResult(
            ok=False,
            error=f"移入回收站失败（Win32 错误码 {ret}）：{name}",
            error_code="trash_failed",
        )

    def move_to_trash(self, path: Path, *, allow_directory: bool = False) -> TrashResult:
        norm_path, is_dir, err = _validate_trash_target(path, allow_directory=allow_directory, target_platform="win32")
        if err is not None or norm_path is None:
            assert err is not None
            return err

        vol_err = self._check_windows_volume_supports_trash(norm_path, strict_removable=False)
        if vol_err is not None:
            return vol_err

        name = Path(norm_path).name

        if self._prefer_qt_trash:
            qt_fn = self._qt_trash_fn if self._qt_trash_fn is not None else _default_qt_move_to_trash
            try:
                ok, trashed_path, err_msg = qt_fn(norm_path)
            except ImportError:
                # PySide6 unavailable in non-Qt context: fall back to guarded SHFileOperationW.
                return self._trash_via_win32_shfileop(norm_path)
            except OSError as exc:
                code, msg = _classify_trash_error_message(str(exc), filename=name)
                return TrashResult(ok=False, error=msg, error_code=code)

            if ok:
                return TrashResult(ok=True, trashed_path=trashed_path, error=None, error_code=None)

            # Do NOT fall back to SHFileOperationW when QFile.moveToTrash returned False:
            # Qt already used IFileOperation + FOFX_RECYCLEONDELETE and refused either due to
            # a file lock, permissions, or unavailable Recycle Bin (preventing silent permanent delete).
            if not os.path.lexists(norm_path):
                return TrashResult(ok=False, error=f"文件不存在：{norm_path}", error_code="not_found")

            probe_err = self._probe_delete_access_error(norm_path, is_dir=is_dir)
            if probe_err in (ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION):
                return TrashResult(
                    ok=False,
                    error=f"文件正被其他程序占用，无法移入回收站，请先停止播放或关闭占用程序：{name}",
                    error_code="file_locked",
                )
            if probe_err == ERROR_ACCESS_DENIED:
                return TrashResult(
                    ok=False,
                    error=f"权限不足，无法将文件移入回收站：{name}",
                    error_code="permission_denied",
                )

            code, msg = _classify_trash_error_message(err_msg or "", filename=name)
            return TrashResult(ok=False, error=msg, error_code=code)

        return self._trash_via_win32_shfileop(norm_path)


class PosixFileOpsBackend:
    """macOS and Linux/BSD file-manager reveal and safe Trash backend."""

    def __init__(
        self,
        *,
        platform_name: str = "linux",
        runner: CommandRunner | None = None,
        dbus_runner: Callable[[list[str]], int] | None = None,
        which: Callable[[str], str | None] = shutil.which,
        qt_trash_fn: QtTrashInvoker | None = None,
    ) -> None:
        self._platform_name = platform_name
        self._runner = runner
        self._dbus_runner = dbus_runner
        self._which = which
        self._qt_trash_fn = qt_trash_fn

    @property
    def is_supported(self) -> bool:
        return True

    def _run_argv(self, argv: list[str]) -> bool:
        if self._runner is not None:
            self._runner(argv)
            return True
        return _spawn_detached_argv(argv)

    def open_directory(self, directory: Path) -> bool:
        target = _validate_raw_path(directory)
        if target is None:
            return False
        norm = _normalize_path_no_resolve(target, target_platform=self._platform_name)
        if not os.path.isdir(norm):
            return False
        if self._platform_name == "darwin":
            return self._run_argv(["open", norm])
        if self._runner is None and self._which("xdg-open") is None:
            return False
        return self._run_argv(["xdg-open", norm])

    def _try_linux_dbus_show_items(self, norm_path: str) -> bool:
        if self._dbus_runner is None and self._which("dbus-send") is None:
            return False
        try:
            uri = Path(norm_path).as_uri()
        except ValueError:
            return False
        argv = [
            "dbus-send",
            "--session",
            "--print-reply",
            "--dest=org.freedesktop.FileManager1",
            "--type=method_call",
            "/org/freedesktop/FileManager1",
            "org.freedesktop.FileManager1.ShowItems",
            f"array:string:{uri}",
            "string:",
        ]
        if self._dbus_runner is not None:
            return int(self._dbus_runner(argv)) == 0
        if self._runner is not None:
            self._runner(argv)
            return True
        try:
            completed = subprocess.run(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                shell=False,
                check=False,
                timeout=2.0,
            )
            return completed.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    def reveal_path(
        self,
        path: Path,
        *,
        select_directory: bool = False,
        fallback_to_parent: bool = True,
        open_dir_fallback: Callable[[Path], bool] | None = None,
    ) -> bool:
        target = _validate_raw_path(path)
        if target is None:
            return False
        norm = _normalize_path_no_resolve(target, target_platform=self._platform_name)
        exists = os.path.lexists(norm)
        is_dir = os.path.isdir(norm) if exists else False

        if exists and is_dir and not select_directory:
            if open_dir_fallback is not None:
                return bool(open_dir_fallback(Path(norm)))
            return self.open_directory(Path(norm))

        if exists:
            if self._platform_name == "darwin":
                if self._run_argv(["open", "-R", norm]):
                    return True
            else:
                if self._try_linux_dbus_show_items(norm):
                    return True
                # Linux without FileManager1 D-Bus falls back to opening the containing folder.
                folder = Path(norm) if is_dir else Path(norm).parent
                if folder.is_dir():
                    if open_dir_fallback is not None:
                        return bool(open_dir_fallback(folder))
                    return self.open_directory(folder)
                return False

        if not fallback_to_parent:
            return False
        folder = Path(norm) if is_dir else Path(norm).parent
        if not folder.is_dir():
            return False
        if open_dir_fallback is not None:
            return bool(open_dir_fallback(folder))
        return self.open_directory(folder)

    def move_to_trash(self, path: Path, *, allow_directory: bool = False) -> TrashResult:
        norm_path, _is_dir, err = _validate_trash_target(
            path,
            allow_directory=allow_directory,
            target_platform=self._platform_name,
        )
        if err is not None or norm_path is None:
            assert err is not None
            return err

        name = Path(norm_path).name
        qt_fn = self._qt_trash_fn if self._qt_trash_fn is not None else _default_qt_move_to_trash
        try:
            ok, trashed_path, err_msg = qt_fn(norm_path)
        except ImportError:
            return TrashResult(
                ok=False,
                error="当前环境缺少系统回收站支持，已取消以避免永久删除。",
                error_code="trash_unavailable",
            )
        except OSError as exc:
            code, msg = _classify_trash_error_message(str(exc), filename=name)
            return TrashResult(ok=False, error=msg, error_code=code)

        if ok:
            return TrashResult(ok=True, trashed_path=trashed_path, error=None, error_code=None)
        if not os.path.lexists(norm_path):
            return TrashResult(ok=False, error=f"文件不存在：{norm_path}", error_code="not_found")
        code, msg = _classify_trash_error_message(err_msg or "", filename=name)
        return TrashResult(ok=False, error=msg, error_code=code)


def create_file_ops_backend(
    *,
    platform: str | None = None,
    runner: CommandRunner | None = None,
    respect_quiet: bool = True,
) -> FileOpsBackend:
    """Instantiate the active OS `FileOpsBackend` with quiet-mode guard."""
    if respect_quiet and runner is None and _is_quiet_mode():
        return NullFileOpsBackend()
    target_platform = platform if platform is not None else sys.platform
    if target_platform == "win32":
        backend = WindowsFileOpsBackend(runner=runner)
        if backend.is_supported or runner is not None:
            return backend
        return WindowsFileOpsBackend(bindings=None, runner=runner)
    return PosixFileOpsBackend(platform_name=target_platform, runner=runner)


def reveal_path_in_file_manager(
    path: Path | str,
    *,
    platform: str | None = None,
    backend: FileOpsBackend | None = None,
    runner: CommandRunner | None = None,
    open_dir_fallback: Callable[[Path], bool] | None = None,
    select_directory: bool = False,
    fallback_to_parent: bool = True,
) -> bool:
    """Reveal and select `path` in the OS file manager without ever using `shell=True`.

    Contract:
    - Empty or NUL-containing paths return `False`.
    - When `path` is an existing file (or directory with `select_directory=True`):
      - Windows prefers Win32 `SHOpenFolderAndSelectItems` (pure `ctypes`) and falls back to
        `explorer.exe /select,<normpath>` (`shell=False`).
      - macOS runs `open -R <normpath>` (`shell=False`).
      - Linux tries FreeDesktop D-Bus `org.freedesktop.FileManager1.ShowItems`, falling back
        to `open_dir_fallback` or `xdg-open <parent>`.
    - When `path` is an existing directory and `select_directory=False`: opens that directory
      via `open_dir_fallback` (if provided) or the OS directory opener.
    - When `path` is missing: if `fallback_to_parent=True` and `path.parent` exists, opens
      `path.parent`; otherwise returns `False`.
    - Quiet-test safety: when `WIELD_QUIET=1` and no `backend`/`runner` is injected, never
      invokes real Win32 Shell APIs or spawns OS processes (still honors an explicitly passed
      `open_dir_fallback` only when falling back to parent/directory on non-active backends).
    """
    target = _validate_raw_path(path)
    if target is None:
        return False

    if backend is not None:
        return bool(
            backend.reveal_path(
                target,
                select_directory=select_directory,
                fallback_to_parent=fallback_to_parent,
                open_dir_fallback=open_dir_fallback,
            )
        )

    target_platform = platform if platform is not None else sys.platform
    if runner is None and _is_quiet_mode():
        # Preserve safe fallback behavior when a caller explicitly supplies an in-memory
        # `open_dir_fallback` (e.g. non-Windows or missing-file fallback tests), while
        # guaranteeing zero real Explorer/Finder/xdg-open spawns.
        if open_dir_fallback is not None:
            norm = _normalize_path_no_resolve(target, target_platform=target_platform)
            exists = os.path.lexists(norm)
            is_dir = os.path.isdir(norm) if exists else False
            if (
                (exists and is_dir and not select_directory)
                or (not exists and fallback_to_parent)
                or (exists and target_platform != "win32" and target_platform != "darwin")
            ):
                folder = Path(norm) if is_dir else Path(norm).parent
                if folder.is_dir():
                    return bool(open_dir_fallback(folder))
        return False

    active = create_file_ops_backend(platform=target_platform, runner=runner, respect_quiet=False)
    return bool(
        active.reveal_path(
            target,
            select_directory=select_directory,
            fallback_to_parent=fallback_to_parent,
            open_dir_fallback=open_dir_fallback,
        )
    )


def open_directory_in_file_manager(
    directory: Path | str,
    *,
    platform: str | None = None,
    backend: FileOpsBackend | None = None,
    runner: CommandRunner | None = None,
) -> bool:
    """Open `directory` inside the OS file manager (safe no-op under `WIELD_QUIET=1`)."""
    target = _validate_raw_path(directory)
    if target is None:
        return False
    if backend is not None:
        return bool(backend.open_directory(target))
    if runner is None and _is_quiet_mode():
        return False
    target_platform = platform if platform is not None else sys.platform
    active = create_file_ops_backend(platform=target_platform, runner=runner, respect_quiet=False)
    return bool(active.open_directory(target))


def move_path_to_trash(
    path: Path | str,
    *,
    allow_directory: bool = False,
    platform: str | None = None,
    backend: FileOpsBackend | None = None,
) -> TrashResult:
    """Safely move `path` to the OS Recycle Bin / Trash (never silently permanently deleting).

    Validation (`invalid_path`, `not_found`, `is_directory`) runs first via `os.lstat`
    without following symlinks. Under `WIELD_QUIET=1` with no injected `backend`, returns
    `TrashResult(ok=False, error_code="quiet_mode")` without touching the OS Recycle Bin.
    """
    target_platform = platform if platform is not None else sys.platform
    norm_path, _is_dir, err = _validate_trash_target(
        path,
        allow_directory=allow_directory,
        target_platform=target_platform,
    )
    if err is not None or norm_path is None:
        assert err is not None
        return err

    if backend is not None:
        return backend.move_to_trash(Path(norm_path), allow_directory=allow_directory)

    if _is_quiet_mode():
        return TrashResult(
            ok=False,
            error="当前处于安静测试模式（WIELD_QUIET=1），已阻止操作回收站。",
            error_code="quiet_mode",
        )

    active = create_file_ops_backend(platform=target_platform, respect_quiet=False)
    return active.move_to_trash(Path(norm_path), allow_directory=allow_directory)


__all__ = [
    "COINIT_APARTMENTTHREADED",
    "COINIT_DISABLE_OLE1DDE",
    "DE_ACCESSDENIEDSRC",
    "DE_OPCANCELLED",
    "DELETE_ACCESS",
    "DRIVE_CDROM",
    "DRIVE_FIXED",
    "DRIVE_NO_ROOT_DIR",
    "DRIVE_RAMDISK",
    "DRIVE_REMOTE",
    "DRIVE_REMOVABLE",
    "DRIVE_UNKNOWN",
    "ERROR_ACCESS_DENIED",
    "ERROR_CANCELLED",
    "ERROR_FILE_NOT_FOUND",
    "ERROR_LOCK_VIOLATION",
    "ERROR_PATH_NOT_FOUND",
    "ERROR_SHARING_VIOLATION",
    "FO_DELETE",
    "FOF_ALLOWUNDO",
    "FOF_NOCONFIRMATION",
    "FOF_NOERRORUI",
    "FOF_SILENT",
    "FOF_WANTNUKEWARNING",
    "RPC_E_CHANGED_MODE",
    "S_FALSE",
    "S_OK",
    "SHFILEOPSTRUCTW",
    "SW_SHOWNORMAL",
    "TRASH_SHFILEOP_FLAGS",
    "CommandRunner",
    "FileOpsBackend",
    "NullFileOpsBackend",
    "PosixFileOpsBackend",
    "QtTrashInvoker",
    "TrashErrorCode",
    "TrashResult",
    "WindowsFileOpsBackend",
    "create_file_ops_backend",
    "move_path_to_trash",
    "open_directory_in_file_manager",
    "reveal_path_in_file_manager",
]
