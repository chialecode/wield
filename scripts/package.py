"""Thin-core Windows NSIS 3.13 packager, local release installer, and isolated rehearsal runner.

Zero third-party dependencies (Python 3.12 standard library only). Reuses
`scripts/fetch_nsis.py` and `scripts/fetch_uv.py`.

Usage:
    python -B scripts/package.py [--channel wield|wield-dev-test] [--version <ver>]
    python -B scripts/package.py --install          # build WIELD & auto-install locally
    python -B scripts/package.py --install-only     # auto-install already-built dist/wield
    python -B scripts/package.py --rehearsal        # isolated wield-dev-test AC-07 rehearsal
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Collection, Mapping, Sequence
import ctypes
from ctypes import wintypes
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import sqlite3
import stat
import struct
import subprocess
import sys
import tempfile
import time
import tomllib
from typing import Any
from urllib.parse import quote as url_quote
import uuid

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

import fetch_nsis  # noqa: E402
import fetch_uv  # noqa: E402

if sys.platform == "win32":
    import winreg
else:
    winreg = None  # type: ignore[assignment]

REPO_ROOT = Path(__file__).resolve().parents[1]
THIN_CORE_MAX_MB = 115.0
THIN_CORE_MAX_BYTES = int(THIN_CORE_MAX_MB * 1024 * 1024)

DEFAULT_DEFER_POLL_SECONDS = 2.0
DEFAULT_DEFER_TIMEOUT_SECONDS = 600.0  # 10 minutes
DEFAULT_QUIT_POLL_SECONDS = 0.25
DEFAULT_QUIT_TIMEOUT_SECONDS = 30.0
DEFAULT_INSTALLER_TIMEOUT_SECONDS = 600.0  # 10 minutes

_SUBPROCESS_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
ERROR_ACCESS_DENIED = 5
_VERSION_CORE_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:-(.+))?$")
_DEV_STAMP_RE = re.compile(r"^dev\.(\d{12})(?:\..+)?$")

DYNAMIC_MSVC_CRT_PREFIXES: tuple[str, ...] = (
    "vcruntime",
    "msvcp",
    "msvcr",
    "concrt",
    "vccorlib",
)

DEFAULT_FORBIDDEN_PE_APIS: frozenset[str] = frozenset(
    {
        "WriteProcessMemory",
        "VirtualAllocEx",
        "VirtualAllocExNuma",
        "CreateRemoteThread",
        "CreateRemoteThreadEx",
        "NtQueueApcThread",
        "QueueUserAPC",
        "SetWindowsHookExA",
        "SetWindowsHookExW",
    }
)

BACKUP_EXCLUDED_DIRS: frozenset[str] = frozenset(
    {
        "secrets",
        "credentials",
        ".secrets",
        "vault",
        "cache",
        "logs",
        "run",
        "models",
        "envs",
        "bin",
        "backups",
    }
)

BACKUP_EXCLUDED_FILE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:^|/)vault\.enc$", re.I),
    re.compile(r"(?:^|/)\.env(?:\.[^/]+)?$", re.I),
    re.compile(r"\.(?:dpapi|key|pem|p12|pfx|wal|shm)$", re.I),
    re.compile(r"\.(?:sqlite|db)-(?:wal|shm|journal)$", re.I),
    re.compile(r"(?:^|/)id_(?:rsa|ed25519|ecdsa|dsa)(?:\.pub)?$", re.I),
)

SOURCE_FINGERPRINT_ROOTS: tuple[str, ...] = (
    "packages",
    "packaging",
    "scripts/package.py",
    "pyproject.toml",
    "uv.lock",
)

SOURCE_FINGERPRINT_SKIP_DIRS: frozenset[str] = frozenset(
    {
        "__pycache__",
        ".venv",
        ".git",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        "node_modules",
        "dist",
        "build",
    }
)

# LGPLv3-safe PySide6-Essentials pruning list (verified in POC-4: removes only
# unused independent Qt modules, dev tools, and non-zh/en translations; NEVER
# modifies any retained .dll/.pyd binary).
PYSIDE6_PRUNE_SUBDIRS: tuple[str, ...] = (
    "qml",
    "metatypes",
    "typesystems",
    "include",
    "scripts",
    "glue",
    "doc",
    "plugins/designer",
    "plugins/qmltooling",
    "plugins/sqldrivers",
    "plugins/platforminputcontexts",
    "plugins/vectorimageformats",
    "plugins/generic",
)

PYSIDE6_PRUNE_BINARY_PREFIXES: tuple[str, ...] = (
    "Qt6Quick",
    "Qt6Qml",
    "Qt6Labs",
    "Qt6Lottie",
    "Qt6Designer",
    "Qt6Help",
    "Qt6Sql",
    "Qt6Test",
    "Qt6DBus",
    "Qt6Concurrent",
    "Qt6UiTools",
    "Qt6Xml",
    "Qt6PrintSupport",
    "Qt6OpenGL",
    "pyside6qml",
    "QtQuick",
    "QtQml",
    "QtLabs",
    "QtDesigner",
    "QtHelp",
    "QtSql",
    "QtTest",
    "QtDBus",
    "QtConcurrent",
    "QtUiTools",
    "QtXml",
    "QtPrintSupport",
    "QtOpenGL",
)

PYSIDE6_KEEP_TRANSLATIONS: frozenset[str] = frozenset(
    {
        "qt_en.qm",
        "qt_zh_CN.qm",
        "qt_zh_TW.qm",
        "qtbase_en.qm",
        "qtbase_zh_CN.qm",
        "qtbase_zh_TW.qm",
    }
)


class PackageError(RuntimeError):
    """Raised when packaging, staging, or rehearsal fails."""


class PreUpdateBackupError(PackageError):
    """Raised when pre-update snapshot backup fails or detects symlink/junction escape."""


@dataclass(frozen=True, slots=True)
class ChannelSpec:
    """Immutable lowercase Windows channel specification."""

    channel: str
    display_name: str
    uninstall_id: str
    uninstall_reg_key: str
    exe_name: str
    icon_stem: str
    mutex_name: str
    register_protocol: bool
    desktop_on_update: bool

    @property
    def default_install_rel(self) -> str:
        return f"%LOCALAPPDATA%\\Programs\\{self.channel}"

    @property
    def shortcut_name(self) -> str:
        return f"{self.display_name}.lnk"


CHANNEL_SPECS: Mapping[str, ChannelSpec] = {
    "wield": ChannelSpec(
        channel="wield",
        display_name="WIELD",
        uninstall_id="app.desktop.wield",
        uninstall_reg_key=r"Software\Microsoft\Windows\CurrentVersion\Uninstall\app.desktop.wield",
        exe_name="wield.exe",
        icon_stem="icon",
        mutex_name=r"Local\WieldSingleInstance-wield",
        register_protocol=True,
        desktop_on_update=False,
    ),
    "wield-dev": ChannelSpec(
        channel="wield-dev",
        display_name="WIELD Dev",
        uninstall_id="app.desktop.wield-dev",
        uninstall_reg_key=r"Software\Microsoft\Windows\CurrentVersion\Uninstall\app.desktop.wield-dev",
        exe_name="wield-dev.exe",
        icon_stem="icon-dev",
        mutex_name=r"Local\WieldSingleInstance-wield-dev",
        register_protocol=True,
        desktop_on_update=True,
    ),
    "wield-dev-test": ChannelSpec(
        channel="wield-dev-test",
        display_name="WIELD Dev Test",
        uninstall_id="app.desktop.wield-dev-test",
        uninstall_reg_key=r"Software\Microsoft\Windows\CurrentVersion\Uninstall\app.desktop.wield-dev-test",
        exe_name="wield-dev-test.exe",
        icon_stem="icon-dev",
        mutex_name=r"Local\WieldSingleInstance-wield-dev-test",
        register_protocol=False,
        desktop_on_update=False,
    ),
}


@dataclass(frozen=True, slots=True)
class PruneAudit:
    """LGPLv3-safe PySide6-Essentials pruning audit metrics."""

    before_bytes: int
    after_bytes: int
    removed_files: int
    removed_dirs: int
    retained_binaries_checked: int
    modified_retained_binaries: int


@dataclass(frozen=True, slots=True)
class BuildArtifact:
    """Output summary of a single channel packaging build."""

    channel: str
    version: str
    vi_version: str
    dist_dir: Path
    setup_exe: Path
    setup_size_bytes: int
    setup_size_mb: float
    prune_audit: PruneAudit


@dataclass(frozen=True, slots=True)
class PeImportSummary:
    """Static PE32/PE32+ import and delay-import directory summary."""

    path: str
    is_pe64: bool
    dlls: tuple[str, ...]
    imports_by_dll: Mapping[str, tuple[str, ...]]


@dataclass(frozen=True, slots=True)
class PeAuditReport:
    """Static PE binary import audit report."""

    scanned_files: int
    summaries: tuple[PeImportSummary, ...]
    violations: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PreUpdateBackupResult:
    """Metadata produced by an atomic pre-update snapshot backup."""

    backup_dir: Path
    manifest_path: Path
    channel: str
    old_version: str | None
    new_version: str
    file_count: int
    total_bytes: int
    excluded_count: int


@dataclass(slots=True)
class InstallReceipt:
    """Sanitized camelCase receipt written to `.local/reports/install.json`."""

    identity: str = "wield"
    installed: bool = False
    skipped: bool = False
    reason: str = ""
    error: str = ""
    guidance: str = ""
    firstInstall: bool = False
    oldVersion: str | None = None
    newVersion: str = ""
    installLocation: str = "%LOCALAPPDATA%\\Programs\\wield"
    wasRunning: bool = False
    windowOpen: bool = False
    deferred: bool = False
    deferMs: int = 0
    quitMs: int = 0
    relaunched: bool = False
    background: bool = False
    inJob: bool = False
    branch: str = ""
    gitSha: str = ""
    gitHeadSha: str = ""
    sourceFingerprint: str = ""
    backupManifest: str = ""
    dirty: bool = False
    elapsedMs: int = 0
    at: str = ""
    testUntouched: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# Pure helpers (cross-platform, unit-tested offline)
# ---------------------------------------------------------------------------


def get_channel_spec(channel: str) -> ChannelSpec:
    if channel not in CHANNEL_SPECS:
        raise ValueError(f"Unknown channel {channel!r}; expected one of {sorted(CHANNEL_SPECS)}")
    return CHANNEL_SPECS[channel]


def utc_now_iso(now: datetime | None = None) -> str:
    dt = now if now is not None else datetime.now(UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def generate_dev_version(now: datetime | None = None) -> str:
    """Generate the standard Wield dev channel version `0.1.0-dev.<UTCYYYYMMDDHHMM>`."""
    dt = now if now is not None else datetime.now(UTC)
    return f"0.1.0-dev.{dt.astimezone(UTC).strftime('%Y%m%d%H%M')}"


def resolve_default_version(root: Path, channel: str, *, now: datetime | None = None) -> str:
    """Resolve the default version string for `channel`."""
    if channel in {"wield-dev", "wield-dev-test"}:
        return generate_dev_version(now=now)
    if (root / "VERSION").is_file():
        return (root / "VERSION").read_text(encoding="utf-8").strip()
    pyproject = root / "packages" / "wield-app" / "pyproject.toml"
    if pyproject.is_file():
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        raw = str(data.get("project", {}).get("version", "")).strip()
        if raw and not raw.endswith(".dev0"):
            return raw
    return "0.1.1"


def version_to_vi_quad(version: str) -> str:
    """Convert a Wield version string to a Win32 four-part uint16 `A.B.C.D` quad."""
    match = _VERSION_CORE_RE.match(version.strip())
    if not match:
        raise ValueError(f"Invalid version string {version!r}; expected semantic version like 0.1.0-dev.YYYYMMDDHHMM")
    major, minor, patch = int(match.group(1)), int(match.group(2)), int(match.group(3))
    suffix = match.group(4) or ""
    build = 0
    dev_match = _DEV_STAMP_RE.match(suffix)
    if dev_match:
        stamp = dev_match.group(1)
        month = int(stamp[4:6])
        day = int(stamp[6:8])
        hour = int(stamp[8:10])
        minute = int(stamp[10:12])
        # Deterministic uint16 build number in 1..65535
        build = ((month * 31 + day) * 144 + (hour * 60 + minute) // 10) % 65000 + 1
    elif suffix:
        build = (int(hashlib.sha256(suffix.encode("utf-8")).hexdigest()[:4], 16) % 65000) + 1
    for part in (major, minor, patch, build):
        if not (0 <= part <= 65535):
            raise ValueError(f"Version component out of Win32 uint16 range: {version!r}")
    return f"{major}.{minor}.{patch}.{build}"


def installer_filename(channel: str, version: str) -> str:
    """Return canonical installer filename avoiding NSIS warning 9000 (`setup.exe`)."""
    safe_ver = re.sub(r"[^A-Za-z0-9._-]+", "-", version.strip())
    return f"{channel}-{safe_ver}-x64-setup.exe"


def build_nsis_silent_command(
    setup_exe: Path | str,
    *,
    install_dir: Path | str | None = None,
    no_desktop: bool = False,
    relaunch: bool = False,
) -> str:
    """Build a raw Windows command string placing unquoted `/D=<dir>` strictly last."""
    parts = [f'"{setup_exe}"', "/S"]
    if no_desktop:
        parts.append("/NODESKTOP")
    if relaunch:
        parts.append("/RELAUNCH")
    if install_dir is not None:
        raw_dir = str(install_dir).strip().strip('"').rstrip("\\/")
        parts.append(f"/D={raw_dir}")
    return " ".join(parts)


def sanitize_receipt_path(
    raw_path: str | Path,
    *,
    env: Mapping[str, str] | None = None,
    repo_root: Path | None = None,
) -> str:
    """Replace machine-specific drive/user prefixes with portable env-var tokens."""
    text = str(raw_path).strip()
    if not text:
        return ""
    effective_env = env if env is not None else os.environ
    norm_text = text.replace("/", "\\")
    norm_lower = norm_text.lower()

    replacements: list[tuple[str, str]] = []
    for var_name in ("LOCALAPPDATA", "APPDATA", "USERPROFILE", "TEMP", "TMP"):
        val = effective_env.get(var_name, "").strip().replace("/", "\\").rstrip("\\")
        if val:
            replacements.append((val, f"%{var_name}%"))
    if repo_root is not None:
        replacements.append((str(repo_root).replace("/", "\\").rstrip("\\"), "<repo>"))

    # Longest prefix first so %LOCALAPPDATA% beats %USERPROFILE%
    replacements.sort(key=lambda item: len(item[0]), reverse=True)
    for prefix, token in replacements:
        pref_lower = prefix.lower()
        if norm_lower == pref_lower:
            return token
        if norm_lower.startswith(pref_lower + "\\"):
            return token + norm_text[len(prefix) :]

    # Redact any remaining drive-letter or Unix home path for public hygiene
    if re.match(r"^[A-Za-z]:[\\/]", norm_text):
        leaf = PureWindowsPath(norm_text).name
        return f"<local-dir>\\{leaf}" if leaf else "<local-dir>"
    if re.match(r"^/(?:Users|home)/", text):
        leaf = PurePosixPath(text).name
        return f"<user-dir>/{leaf}" if leaf else "<user-dir>"
    return text


def sanitize_error_text(
    text: str,
    *,
    env: Mapping[str, str] | None = None,
    repo_root: Path | None = None,
) -> str:
    """Scrub any accidental Windows drive or Unix home paths from receipt error strings."""
    cleaned = text.strip()
    if not cleaned:
        return ""
    effective_env = env if env is not None else os.environ
    for var_name in ("LOCALAPPDATA", "APPDATA", "USERPROFILE"):
        val = effective_env.get(var_name, "").strip()
        if val:
            cleaned = re.sub(re.escape(val), f"%{var_name}%", cleaned, flags=re.IGNORECASE)
            cleaned = re.sub(re.escape(val.replace("\\", "/")), f"%{var_name}%", cleaned, flags=re.IGNORECASE)
    if repo_root is not None:
        r_str = str(repo_root)
        cleaned = re.sub(re.escape(r_str), "<repo>", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(re.escape(r_str.replace("\\", "/")), "<repo>", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s\"'<>]+", "<local-path>", cleaned)
    cleaned = re.sub(r"(?<![A-Za-z0-9._/-])/(?:Users|home)/[^\s\"'<>]+", "<user-path>", cleaned)
    return cleaned[:500]


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest().lower()


def dir_size_bytes(root: Path) -> int:
    if not root.exists():
        return 0
    if root.is_file():
        return root.stat().st_size
    return sum(p.stat().st_size for p in root.rglob("*") if p.is_file())


def atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write UTF-8 LF JSON via same-directory temp file + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    text = json.dumps(dict(payload), ensure_ascii=False, indent=2) + "\n"
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def prune_pyside6_essentials_lgpl_safe(site_packages: Path) -> PruneAudit:
    """Remove unused independent Qt6 modules/translations without modifying any retained DLL/PYD."""
    pyside_dir = site_packages / "PySide6"
    shiboken_dir = site_packages / "shiboken6"
    if not pyside_dir.is_dir():
        raise PackageError(f"PySide6 directory missing under {site_packages}")

    before_bytes = dir_size_bytes(pyside_dir) + dir_size_bytes(shiboken_dir)
    before_hashes: dict[Path, str] = {}
    for base in (pyside_dir, shiboken_dir):
        if not base.is_dir():
            continue
        for item in base.rglob("*"):
            if item.is_file() and item.suffix.lower() in {".dll", ".pyd"}:
                before_hashes[item] = sha256_file(item)

    removed_files = 0
    removed_dirs = 0

    for rel in PYSIDE6_PRUNE_SUBDIRS:
        target = pyside_dir / rel
        if target.is_dir():
            removed_files += sum(1 for p in target.rglob("*") if p.is_file())
            shutil.rmtree(target)
            removed_dirs += 1

    for item in list(pyside_dir.iterdir()):
        if not item.is_file():
            continue
        suffix = item.suffix.lower()
        should_remove = (
            suffix in {".exe", ".pyi", ".lib"}
            or item.name == "opengl32sw.dll"
            or (suffix in {".dll", ".pyd"} and item.name.startswith(PYSIDE6_PRUNE_BINARY_PREFIXES))
        )
        if should_remove:
            item.unlink()
            removed_files += 1

    tr_dir = pyside_dir / "translations"
    if tr_dir.is_dir():
        for item in list(tr_dir.iterdir()):
            if item.is_file() and item.name not in PYSIDE6_KEEP_TRANSLATIONS:
                item.unlink()
                removed_files += 1

    qpdf_plugin = pyside_dir / "plugins" / "imageformats" / "qpdf.dll"
    if qpdf_plugin.is_file():
        qpdf_plugin.unlink()
        removed_files += 1

    retained_checked = 0
    modified_retained = 0
    for base in (pyside_dir, shiboken_dir):
        if not base.is_dir():
            continue
        for item in base.rglob("*"):
            if item.is_file() and item.suffix.lower() in {".dll", ".pyd"}:
                retained_checked += 1
                if before_hashes.get(item) != sha256_file(item):
                    modified_retained += 1

    after_bytes = dir_size_bytes(pyside_dir) + dir_size_bytes(shiboken_dir)
    audit = PruneAudit(
        before_bytes=before_bytes,
        after_bytes=after_bytes,
        removed_files=removed_files,
        removed_dirs=removed_dirs,
        retained_binaries_checked=retained_checked,
        modified_retained_binaries=modified_retained,
    )
    if audit.modified_retained_binaries != 0:
        raise PackageError(
            f"LGPLv3 violation: {audit.modified_retained_binaries} retained Qt binary/binaries changed during pruning"
        )
    return audit


def should_create_start_menu_shortcut(*, is_update: bool, is_relocation: bool) -> bool:
    """Return True iff Start Menu shortcut creation is allowed by Wield shortcut discipline."""
    return (not is_update) or is_relocation


# ---------------------------------------------------------------------------
# Pure-Python PE32 / PE32+ static import table audit (zero third-party deps)
# ---------------------------------------------------------------------------


def _read_pe_cstr(data: bytes, offset: int, max_len: int = 512) -> str:
    if offset < 0 or offset >= len(data):
        return ""
    end = data.find(b"\x00", offset, min(len(data), offset + max_len))
    if end < 0:
        end = min(len(data), offset + max_len)
    return data[offset:end].decode("ascii", errors="replace")


def parse_pe_imports(source: bytes | Path, *, label: str | None = None) -> PeImportSummary:
    """Parse standard Import and Delay-Import tables of a Windows PE32/PE32+ binary."""
    if isinstance(source, Path):
        data = source.read_bytes()
        display_path = label or source.name
    else:
        data = bytes(source)
        display_path = label or "<memory.pe>"

    if len(data) < 0x40 or data[:2] != b"MZ":
        raise PackageError(f"{display_path}: invalid PE binary (missing MZ DOS header)")

    e_lfanew = struct.unpack_from("<I", data, 0x3C)[0]
    if e_lfanew + 24 > len(data) or data[e_lfanew : e_lfanew + 4] != b"PE\x00\x00":
        raise PackageError(f"{display_path}: invalid PE binary (missing PE signature)")

    _machine, num_sections, _ts, _sym_ptr, _sym_cnt, opt_size, _chars = struct.unpack_from(
        "<HHIIIHH", data, e_lfanew + 4
    )
    opt_off = e_lfanew + 24
    if opt_size < 96 or opt_off + opt_size > len(data):
        raise PackageError(f"{display_path}: truncated PE optional header")

    magic = struct.unpack_from("<H", data, opt_off)[0]
    if magic == 0x20B:
        is_pe64 = True
        image_base = struct.unpack_from("<Q", data, opt_off + 24)[0]
        dd_count_off = opt_off + 108
        dd_off = opt_off + 112
    elif magic == 0x10B:
        is_pe64 = False
        image_base = struct.unpack_from("<I", data, opt_off + 28)[0]
        dd_count_off = opt_off + 92
        dd_off = opt_off + 96
    else:
        raise PackageError(f"{display_path}: unsupported PE optional header magic 0x{magic:04x}")

    if dd_off > opt_off + opt_size:
        raise PackageError(f"{display_path}: truncated PE data directory table")
    num_rva_and_sizes = struct.unpack_from("<I", data, dd_count_off)[0]

    sec_off = opt_off + opt_size
    if sec_off + num_sections * 40 > len(data):
        raise PackageError(f"{display_path}: truncated PE section table")

    sections: list[tuple[int, int, int, int]] = []
    for idx in range(num_sections):
        entry_off = sec_off + idx * 40
        virt_size, virt_addr, raw_size, raw_ptr = struct.unpack_from("<IIII", data, entry_off + 8)
        sections.append((virt_size, virt_addr, raw_size, raw_ptr))

    def _rva_to_off(rva: int) -> int | None:
        if rva <= 0:
            return None
        for virt_size, virt_addr, raw_size, raw_ptr in sections:
            if raw_size == 0:
                continue
            delta = rva - virt_addr
            if 0 <= delta < raw_size and (virt_size == 0 or delta < virt_size):
                off = raw_ptr + delta
                return off if 0 <= off < len(data) else None
        return None

    def _data_dir(index: int) -> tuple[int, int]:
        if index >= num_rva_and_sizes:
            return 0, 0
        off = dd_off + index * 8
        if off + 8 > opt_off + opt_size:
            return 0, 0
        return struct.unpack_from("<II", data, off)

    imports_map: dict[str, list[str]] = {}

    def _read_thunk_list(thunk_rva: int, *, va_base: int = 0) -> list[str]:
        funcs: list[str] = []
        off = _rva_to_off(thunk_rva)
        if off is None:
            return funcs
        stride = 8 if is_pe64 else 4
        fmt = "<Q" if is_pe64 else "<I"
        ord_mask = (1 << 63) if is_pe64 else (1 << 31)
        for _ in range(8192):
            if off + stride > len(data):
                break
            val = struct.unpack_from(fmt, data, off)[0]
            off += stride
            if val == 0:
                break
            if val & ord_mask:
                funcs.append(f"ordinal#{val & 0xFFFF}")
            else:
                addr = int(val & 0x7FFFFFFFFFFFFFFF) if is_pe64 else int(val & 0x7FFFFFFF)
                if va_base:
                    if addr < va_base:
                        continue
                    name_rva = addr - va_base
                else:
                    name_rva = addr
                name_off = _rva_to_off(name_rva)
                if name_off is not None and name_off + 2 < len(data):
                    fn = _read_pe_cstr(data, name_off + 2)
                    if fn:
                        funcs.append(fn)
        return funcs

    # 1. Standard Import Directory (IMAGE_DIRECTORY_ENTRY_IMPORT = 1)
    imp_rva, _imp_size = _data_dir(1)
    imp_off = _rva_to_off(imp_rva)
    if imp_off is not None:
        for _ in range(4096):
            if imp_off + 20 > len(data):
                break
            orig_ft, _ts, _fwd, name_rva, first_thunk = struct.unpack_from("<IIIII", data, imp_off)
            imp_off += 20
            if orig_ft == 0 and name_rva == 0 and first_thunk == 0:
                break
            dll_off = _rva_to_off(name_rva)
            if dll_off is None:
                continue
            dll_name = _read_pe_cstr(data, dll_off)
            if not dll_name:
                continue
            thunk_rva = orig_ft if orig_ft != 0 else first_thunk
            bucket = imports_map.setdefault(dll_name, [])
            for fn in _read_thunk_list(thunk_rva):
                if fn not in bucket:
                    bucket.append(fn)

    # 2. Delay-Import Directory (IMAGE_DIRECTORY_ENTRY_DELAY_IMPORT = 13)
    # Supports both v2 RVA-based (attrs & 1) and v1 VA-based (attrs == 0) descriptors.
    dimp_rva, _dimp_size = _data_dir(13)
    dimp_off = _rva_to_off(dimp_rva)
    if dimp_off is not None:
        for _ in range(4096):
            if dimp_off + 32 > len(data):
                break
            attrs, dll_name_val, _mod_h, _iat_val, int_val, _biat, _uiat, _ts = struct.unpack_from(
                "<IIIIIIII", data, dimp_off
            )
            dimp_off += 32
            if dll_name_val == 0 and int_val == 0:
                break
            is_rva_based = bool(attrs & 1)
            va_base = 0 if is_rva_based else image_base
            if not is_rva_based and (dll_name_val < image_base or (int_val and int_val < image_base)):
                continue
            dll_rva = dll_name_val - va_base
            int_rva = (int_val - va_base) if int_val else 0
            dll_off = _rva_to_off(dll_rva)
            if dll_off is None:
                continue
            dll_name = _read_pe_cstr(data, dll_off)
            if not dll_name:
                continue
            bucket = imports_map.setdefault(dll_name, [])
            for fn in _read_thunk_list(int_rva, va_base=va_base):
                if fn not in bucket:
                    bucket.append(fn)

    ordered_dlls = tuple(sorted(imports_map, key=str.lower))
    frozen_map = {dll: tuple(imports_map[dll]) for dll in ordered_dlls}
    return PeImportSummary(path=display_path, is_pe64=is_pe64, dlls=ordered_dlls, imports_by_dll=frozen_map)


def audit_pe_imports(
    target: Path,
    *,
    bundled_dlls: Collection[str] | None = None,
    forbid_dynamic_crt: bool = True,
    forbidden_apis: Collection[str] = DEFAULT_FORBIDDEN_PE_APIS,
) -> PeAuditReport:
    """Statically audit PE binary import tables for dynamic CRT leaks and forbidden Win32 APIs."""
    if target.is_file():
        files = [target]
        base_root = target.parent
    elif target.is_dir():
        files = sorted(p for p in target.rglob("*") if p.is_file() and p.suffix.lower() in {".exe", ".dll", ".pyd"})
        base_root = target
    else:
        raise PackageError(f"PE audit target does not exist: {target.name}")

    if bundled_dlls is not None:
        bundled_lower = {name.lower() for name in bundled_dlls}
    elif target.is_dir():
        bundled_lower = {p.name.lower() for p in files if p.suffix.lower() == ".dll"}
    else:
        bundled_lower = set()

    forbidden_lower = {api.lower() for api in forbidden_apis}
    summaries: list[PeImportSummary] = []
    violations: list[str] = []

    for pe_file in files:
        rel_label = pe_file.relative_to(base_root).as_posix() if target.is_dir() else pe_file.name
        summary = parse_pe_imports(pe_file, label=rel_label)
        summaries.append(summary)
        for dll in summary.dlls:
            dll_low = dll.lower()
            if forbid_dynamic_crt and dll_low.startswith(DYNAMIC_MSVC_CRT_PREFIXES) and dll_low not in bundled_lower:
                violations.append(
                    f"{rel_label}: dynamic MSVC CRT dependency '{dll}' is neither statically linked nor bundled"
                )
            for fn in summary.imports_by_dll.get(dll, ()):
                if fn.lower() in forbidden_lower:
                    violations.append(f"{rel_label}: imports forbidden API '{dll}!{fn}'")

    return PeAuditReport(
        scanned_files=len(summaries),
        summaries=tuple(summaries),
        violations=tuple(violations),
    )


# ---------------------------------------------------------------------------
# Pre-update atomic snapshot backup + source-fingerprint receipt verification
# ---------------------------------------------------------------------------


def _is_symlink_or_reparse(path: Path) -> bool:
    """Return True if `path` is a POSIX symlink or Windows symlink/NTFS junction reparse point."""
    if path.is_symlink():
        return True
    try:
        st = os.lstat(path)
    except OSError:
        return False
    attrs = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    return bool(attrs & reparse_flag)


def _ensure_no_link_in_chain(base: Path, target: Path) -> None:
    """Reject symlinks, NTFS junctions, and resolved-path escapes anywhere from `base` to `target`."""
    if _is_symlink_or_reparse(base):
        raise PreUpdateBackupError(f"UPDATE_BACKUP_FAILED: backup base is a symlink or junction: {base.name}")
    try:
        rel = target.relative_to(base)
    except ValueError as exc:
        raise PreUpdateBackupError("UPDATE_BACKUP_FAILED: path escapes backup root") from exc

    cur = base
    for part in rel.parts:
        cur = cur / part
        if _is_symlink_or_reparse(cur):
            raise PreUpdateBackupError(
                f"UPDATE_BACKUP_FAILED: symlink or junction escape detected at '{rel.as_posix()}'"
            )

    try:
        resolved_base = base.resolve()
        resolved_target = target.resolve()
    except OSError as exc:
        raise PreUpdateBackupError(f"UPDATE_BACKUP_FAILED: unable to resolve path: {exc}") from exc
    if not resolved_target.is_relative_to(resolved_base):
        raise PreUpdateBackupError(f"UPDATE_BACKUP_FAILED: resolved target escapes backup root: '{rel.as_posix()}'")


def _is_backup_excluded_file(rel_posix: str) -> bool:
    return any(pattern.search(rel_posix) for pattern in BACKUP_EXCLUDED_FILE_PATTERNS)


def _validate_backup_root_before_mkdir(data_dir: Path, backup_root: Path) -> None:
    """Reject dangling symlinks and symlink/junction ancestors on `backup_root` BEFORE `mkdir`."""
    data_abs = Path(os.path.abspath(str(data_dir)))
    backup_abs = Path(os.path.abspath(str(backup_root)))

    if _is_symlink_or_reparse(backup_abs):
        raise PreUpdateBackupError(f"UPDATE_BACKUP_FAILED: backup root is a symlink or junction: {backup_abs.name}")

    # If backup_root is nested inside data_dir, verify every segment from data_dir down to backup_root
    # so mkdir(parents=True) can never traverse a junction/symlink into an outside directory.
    if backup_abs.is_relative_to(data_abs):
        cur = data_abs
        resolved_data = data_abs.resolve()
        for part in backup_abs.relative_to(data_abs).parts:
            cur = cur / part
            if _is_symlink_or_reparse(cur):
                raise PreUpdateBackupError(
                    f"UPDATE_BACKUP_FAILED: backup root ancestor is a symlink or junction: {part}"
                )
            if cur.exists() and not cur.resolve().is_relative_to(resolved_data):
                raise PreUpdateBackupError(f"UPDATE_BACKUP_FAILED: backup root ancestor escapes data directory: {part}")
        return

    # Otherwise check every segment from the deepest common ancestor (same drive/root) down to backup_root.
    try:
        common = Path(os.path.commonpath([str(data_abs), str(backup_abs)]))
    except ValueError:
        common = backup_abs.parent

    cur = common
    for part in backup_abs.relative_to(common).parts:
        cur = cur / part
        if _is_symlink_or_reparse(cur):
            raise PreUpdateBackupError(f"UPDATE_BACKUP_FAILED: backup root ancestor is a symlink or junction: {part}")


def _copy_snapshot_file(src: Path, dst: Path) -> None:
    """Copy a file into a backup snapshot, using SQLite online backup API for SQLite databases."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.suffix.lower() in {".db", ".sqlite", ".sqlite3"}:
        try:
            with src.open("rb") as fh:
                header = fh.read(16)
        except OSError:
            header = b""
        if header == b"SQLite format 3\x00":
            encoded_uri = f"file:{url_quote(src.as_posix(), safe='/:')}?mode=ro"
            src_conn = sqlite3.connect(encoded_uri, uri=True, timeout=5.0)
            dst_conn = sqlite3.connect(str(dst), timeout=5.0)
            try:
                src_conn.backup(dst_conn)
            finally:
                dst_conn.close()
                src_conn.close()
            return
    shutil.copyfile(src, dst)


def create_pre_update_backup(
    *,
    data_dir: Path,
    backup_root: Path,
    channel: str,
    old_version: str | None,
    new_version: str,
    now: datetime | None = None,
) -> PreUpdateBackupResult:
    """Create an atomic pre-update snapshot excluding secrets/credentials and rejecting links."""
    staging_dir: Path | None = None
    try:
        if _is_symlink_or_reparse(data_dir):
            raise PreUpdateBackupError(
                f"UPDATE_BACKUP_FAILED: data directory is a symlink or junction: {data_dir.name}"
            )
        if not data_dir.is_dir():
            raise PreUpdateBackupError(f"UPDATE_BACKUP_FAILED: data directory does not exist: {data_dir.name}")

        _validate_backup_root_before_mkdir(data_dir, backup_root)
        backup_root.mkdir(parents=True, exist_ok=True)
        if _is_symlink_or_reparse(backup_root):
            raise PreUpdateBackupError(
                f"UPDATE_BACKUP_FAILED: backup root is a symlink or junction: {backup_root.name}"
            )

        dt = now if now is not None else datetime.now(UTC)
        stamp = dt.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
        safe_old = re.sub(r"[^A-Za-z0-9._-]+", "-", (old_version or "unknown").strip())
        final_dir = backup_root / f"pre-update-{channel}-{safe_old}-{stamp}-{uuid.uuid4().hex[:6]}"
        staging_dir = backup_root / f".staging-{uuid.uuid4().hex[:12]}"
        staging_files_root = staging_dir / "files"
        staging_files_root.mkdir(parents=True, exist_ok=True)

        manifest_files: list[dict[str, Any]] = []
        excluded_count = 0
        total_bytes = 0

        for cur_dir_str, dirnames, filenames in os.walk(data_dir, followlinks=False):
            cur_dir = Path(cur_dir_str)
            _ensure_no_link_in_chain(data_dir, cur_dir)

            kept_dirs: list[str] = []
            for dname in sorted(dirnames):
                child_dir = cur_dir / dname
                if dname.lower() in BACKUP_EXCLUDED_DIRS:
                    excluded_count += 1
                    continue
                _ensure_no_link_in_chain(data_dir, child_dir)
                kept_dirs.append(dname)
            dirnames[:] = kept_dirs

            for fname in sorted(filenames):
                src_file = cur_dir / fname
                rel_posix = src_file.relative_to(data_dir).as_posix()
                if _is_backup_excluded_file(rel_posix):
                    excluded_count += 1
                    continue
                _ensure_no_link_in_chain(data_dir, src_file)
                dst_file = staging_files_root / Path(rel_posix)
                _copy_snapshot_file(src_file, dst_file)
                size = dst_file.stat().st_size
                digest = sha256_file(dst_file)
                total_bytes += size
                manifest_files.append({"path": rel_posix, "size": size, "sha256": digest})

        manifest_payload = {
            "schema": "wield.pre-update-backup.v1",
            "channel": channel,
            "oldVersion": old_version,
            "newVersion": new_version,
            "createdAt": utc_now_iso(dt),
            "excludedDirs": sorted(BACKUP_EXCLUDED_DIRS),
            "excludedCount": excluded_count,
            "fileCount": len(manifest_files),
            "totalBytes": total_bytes,
            "files": manifest_files,
        }
        atomic_write_json(staging_dir / "backup-manifest.json", manifest_payload)
        os.replace(staging_dir, final_dir)
        staging_dir = None
        return PreUpdateBackupResult(
            backup_dir=final_dir,
            manifest_path=final_dir / "backup-manifest.json",
            channel=channel,
            old_version=old_version,
            new_version=new_version,
            file_count=len(manifest_files),
            total_bytes=total_bytes,
            excluded_count=excluded_count,
        )
    except PreUpdateBackupError:
        if staging_dir is not None:
            shutil.rmtree(staging_dir, ignore_errors=True)
        raise
    except (OSError, sqlite3.Error) as exc:
        if staging_dir is not None:
            shutil.rmtree(staging_dir, ignore_errors=True)
        raise PreUpdateBackupError(f"UPDATE_BACKUP_FAILED: {exc}") from exc
    except BaseException:
        if staging_dir is not None:
            shutil.rmtree(staging_dir, ignore_errors=True)
        raise


def verify_backup_manifest(backup_dir: Path) -> tuple[bool, list[str]]:
    """Verify every file recorded in `backup-manifest.json` against SHA-256 and link safety."""
    errors: list[str] = []
    if not backup_dir.is_dir() or _is_symlink_or_reparse(backup_dir):
        return False, ["backup directory is missing or a symlink/junction"]
    manifest_path = backup_dir / "backup-manifest.json"
    if not manifest_path.is_file() or _is_symlink_or_reparse(manifest_path):
        return False, ["backup-manifest.json is missing or invalid"]

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return False, [f"unreadable backup-manifest.json: {exc}"]

    files_root = backup_dir / "files"
    entries = manifest.get("files")
    if not isinstance(entries, list):
        return False, ["backup-manifest.json missing files list"]

    for entry in entries:
        if not isinstance(entry, dict):
            errors.append("invalid file entry in backup manifest")
            continue
        rel = str(entry.get("path", "")).strip()
        expected_sha = str(entry.get("sha256", "")).lower()
        expected_size = entry.get("size")
        if not rel or rel.startswith("/") or ".." in PurePosixPath(rel).parts:
            errors.append(f"unsafe relative path in manifest: {rel!r}")
            continue
        candidate = files_root / Path(rel)
        try:
            _ensure_no_link_in_chain(files_root, candidate)
        except PreUpdateBackupError as exc:
            errors.append(str(exc))
            continue
        if not candidate.is_file():
            errors.append(f"missing backed-up file: {rel}")
            continue
        actual_size = candidate.stat().st_size
        if actual_size != expected_size:
            errors.append(f"size mismatch for {rel}: expected {expected_size}, got {actual_size}")
        actual_sha = sha256_file(candidate)
        if actual_sha != expected_sha:
            errors.append(f"sha256 mismatch for {rel}")

    return (len(errors) == 0), errors


def compute_source_fingerprint(
    root: Path,
    *,
    roots: Sequence[str] = SOURCE_FINGERPRINT_ROOTS,
) -> dict[str, Any]:
    """Compute a deterministic SHA-256 tree fingerprint over packaging/source inputs."""
    root = root.resolve()
    files: list[Path] = []
    for rel in roots:
        target = root / rel
        if target.is_file():
            files.append(target)
        elif target.is_dir():
            for cur_str, dirnames, filenames in os.walk(target, followlinks=False):
                dirnames[:] = sorted(d for d in dirnames if d not in SOURCE_FINGERPRINT_SKIP_DIRS)
                cur = Path(cur_str)
                for fname in sorted(filenames):
                    if fname.endswith((".pyc", ".pyo")):
                        continue
                    candidate = cur / fname
                    if candidate.is_file() and not candidate.is_symlink():
                        files.append(candidate)

    unique_sorted = sorted(set(files), key=lambda p: p.relative_to(root).as_posix())
    tree_hash = hashlib.sha256()
    for path in unique_sorted:
        rel_posix = path.relative_to(root).as_posix()
        tree_hash.update(f"{rel_posix}\0{sha256_file(path)}\n".encode())
    return {
        "algorithm": "sha256",
        "fileCount": len(unique_sorted),
        "digest": tree_hash.hexdigest().lower(),
    }


def verify_receipt_freshness(
    receipt: Mapping[str, Any],
    *,
    root: Path,
    current_head_sha: str | None = None,
    current_fingerprint: str | None = None,
) -> tuple[bool, list[str]]:
    """Verify a packaging/install receipt matches the current Git HEAD SHA and source fingerprint."""
    errors: list[str] = []
    expected_head = current_head_sha if current_head_sha is not None else collect_git_head_sha(root)
    expected_fp = (
        current_fingerprint if current_fingerprint is not None else str(compute_source_fingerprint(root)["digest"])
    )

    rec_head = str(receipt.get("gitHeadSha", "")).strip()
    rec_fp = str(receipt.get("sourceFingerprint", "")).strip()

    if not rec_head:
        errors.append("receipt missing gitHeadSha")
    elif expected_head and rec_head != expected_head:
        errors.append(f"stale receipt gitHeadSha ({rec_head[:12]} != {expected_head[:12]})")

    if not rec_fp:
        errors.append("receipt missing sourceFingerprint")
    elif expected_fp and rec_fp != expected_fp:
        errors.append(f"stale receipt sourceFingerprint ({rec_fp[:12]} != {expected_fp[:12]})")

    return (len(errors) == 0), errors


# ---------------------------------------------------------------------------
# Subprocess, Git, and Win32 runtime helpers
# ---------------------------------------------------------------------------


def _run_quiet(
    cmd: Sequence[str] | str,
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd if isinstance(cmd, str) else list(cmd),
        cwd=str(cwd) if cwd is not None else None,
        env=dict(env) if env is not None else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        creationflags=_SUBPROCESS_NO_WINDOW,
        timeout=timeout,
        check=False,
    )


def _clean_user_app_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """Build a clean desktop-user environment stripped of test/venv overrides."""
    env = dict(os.environ)
    for key in (
        "WIELD_QUIET",
        "QT_QPA_PLATFORM",
        "PYTHONDONTWRITEBYTECODE",
        "VIRTUAL_ENV",
        "PYTHONPATH",
        "PYTHONHOME",
    ):
        env.pop(key, None)
    if extra:
        env.update(extra)
    return env


def collect_git_metadata(root: Path) -> tuple[str, str, bool]:
    """Return `(branch, short_sha, dirty)` for the repository at `root`."""
    git = shutil.which("git")
    if not git:
        return "", "", False
    br = _run_quiet([git, "rev-parse", "--abbrev-ref", "HEAD"], cwd=root, timeout=15)
    sha = _run_quiet([git, "rev-parse", "--short=12", "HEAD"], cwd=root, timeout=15)
    st = _run_quiet([git, "status", "--porcelain"], cwd=root, timeout=15)
    branch = br.stdout.strip() if br.returncode == 0 else ""
    git_sha = sha.stdout.strip() if sha.returncode == 0 else ""
    dirty = bool(st.stdout.strip()) if st.returncode == 0 else False
    return branch, git_sha, dirty


def collect_git_head_sha(root: Path) -> str:
    """Return the full 40-character `HEAD` commit SHA for `root`, or `""` if unavailable."""
    git = shutil.which("git")
    if not git:
        return ""
    res = _run_quiet([git, "rev-parse", "HEAD"], cwd=root, timeout=15)
    return res.stdout.strip() if res.returncode == 0 else ""


def read_hkcu_uninstall_entry(spec: ChannelSpec) -> dict[str, Any] | None:
    """Read HKCU uninstall registry values for `spec`, or return None when absent."""
    if sys.platform != "win32" or winreg is None:
        return None
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, spec.uninstall_reg_key, 0, winreg.KEY_READ) as key:
            values: dict[str, Any] = {}
            idx = 0
            while True:
                try:
                    name, val, _vtype = winreg.EnumValue(key, idx)
                    values[name] = val
                    idx += 1
                except OSError:
                    break
            return values
    except FileNotFoundError:
        return None
    except OSError:
        return None


def read_hkcu_protocol_command(channel: str) -> str | None:
    """Read `HKCU\\Software\\Classes\\<channel>\\shell\\open\\command` default value if present."""
    if sys.platform != "win32" or winreg is None:
        return None
    key_path = rf"Software\Classes\{channel}\shell\open\command"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_READ) as key:
            val, _ = winreg.QueryValueEx(key, "")
            return str(val)
    except OSError:
        return None


def read_exe_product_version(exe_path: Path) -> str | None:
    """Read Win32 `ProductVersion` string from `exe_path` VERSIONINFO via `version.dll`."""
    if sys.platform != "win32" or not exe_path.is_file():
        return None
    version_dll = ctypes.WinDLL("version", use_last_error=True)
    get_size = version_dll.GetFileVersionInfoSizeW
    get_size.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.DWORD)]
    get_size.restype = wintypes.DWORD

    get_info = version_dll.GetFileVersionInfoW
    get_info.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p]
    get_info.restype = wintypes.BOOL

    ver_query = version_dll.VerQueryValueW
    ver_query.argtypes = [
        ctypes.c_void_p,
        wintypes.LPCWSTR,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_uint),
    ]
    ver_query.restype = wintypes.BOOL

    dummy = wintypes.DWORD(0)
    size = int(get_size(str(exe_path), ctypes.byref(dummy)))
    if size <= 0:
        return None
    buf = ctypes.create_string_buffer(size)
    if not get_info(str(exe_path), 0, size, buf):
        return None

    # Query translation table first, falling back to 040904b0 (en-US Unicode)
    lang_codepages: list[str] = []
    trans_ptr = ctypes.c_void_p()
    trans_len = ctypes.c_uint(0)
    if ver_query(buf, r"\VarFileInfo\Translation", ctypes.byref(trans_ptr), ctypes.byref(trans_len)):
        if trans_ptr.value and trans_len.value >= 4:
            pair = ctypes.cast(trans_ptr, ctypes.POINTER(ctypes.c_uint16))
            lang_codepages.append(f"{pair[0]:04x}{pair[1]:04x}")
    if "040904b0" not in lang_codepages:
        lang_codepages.append("040904b0")

    for lcp in lang_codepages:
        for field in ("ProductVersion", "FileVersion"):
            val_ptr = ctypes.c_void_p()
            val_len = ctypes.c_uint(0)
            subblock = rf"\StringFileInfo\{lcp}\{field}"
            if ver_query(buf, subblock, ctypes.byref(val_ptr), ctypes.byref(val_len)):
                if val_ptr.value and val_len.value > 0:
                    text = ctypes.wstring_at(val_ptr.value).strip()
                    if text:
                        return text
    return None


def win32_mutex_exists(mutex_name: str) -> bool:
    """Return True if the Windows named mutex `mutex_name` is currently held."""
    if sys.platform != "win32":
        return False
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    open_mutex = kernel32.OpenMutexW
    open_mutex.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    open_mutex.restype = ctypes.c_void_p
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [ctypes.c_void_p]
    close_handle.restype = wintypes.BOOL
    handle = open_mutex(0x00100000, False, mutex_name)
    if handle:
        close_handle(handle)
        return True
    return False


def win32_pid_alive(pid: int) -> bool:
    """Return True if process `pid` is currently alive."""
    if pid <= 0:
        return False
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    open_proc = kernel32.OpenProcess
    open_proc.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    open_proc.restype = ctypes.c_void_p
    get_exit = kernel32.GetExitCodeProcess
    get_exit.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD)]
    get_exit.restype = wintypes.BOOL
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [ctypes.c_void_p]
    close_handle.restype = wintypes.BOOL
    handle = open_proc(0x1000, False, int(pid))
    if not handle:
        return False
    try:
        code = wintypes.DWORD(0)
        if not get_exit(handle, ctypes.byref(code)):
            return False
        return int(code.value) == 259  # STILL_ACTIVE
    finally:
        close_handle(handle)


def _query_process_image_path(pid: int) -> Path | None:
    if sys.platform != "win32" or pid <= 0:
        return None
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    open_proc = kernel32.OpenProcess
    open_proc.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    open_proc.restype = ctypes.c_void_p
    query_name = kernel32.QueryFullProcessImageNameW
    query_name.argtypes = [ctypes.c_void_p, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
    query_name.restype = wintypes.BOOL
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [ctypes.c_void_p]
    close_handle.restype = wintypes.BOOL

    handle = open_proc(0x1000, False, int(pid))
    if not handle:
        return None
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        if not query_name(handle, 0, buf, ctypes.byref(size)):
            return None
        return Path(buf.value)
    finally:
        close_handle(handle)


def list_pids_under_install_dir(install_dir: Path) -> list[int]:
    """Return all live PIDs whose executable image lives inside `install_dir` (Windows)."""
    if sys.platform != "win32" or not install_dir.exists():
        return []
    target_norm = os.path.normcase(str(install_dir.resolve())).rstrip("\\") + "\\"

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    snap = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
    if not snap or snap == ctypes.c_void_p(-1).value:
        return []
    pids: list[int] = []
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if kernel32.Process32FirstW(ctypes.c_void_p(snap), ctypes.byref(entry)):
            while True:
                pid = int(entry.th32ProcessID)
                if pid > 0 and pid != os.getpid():
                    img = _query_process_image_path(pid)
                    if img is not None:
                        img_norm = os.path.normcase(str(img))
                        if img_norm.startswith(target_norm):
                            pids.append(pid)
                if not kernel32.Process32NextW(ctypes.c_void_p(snap), ctypes.byref(entry)):
                    break
    finally:
        kernel32.CloseHandle(ctypes.c_void_p(snap))
    return sorted(pids)


def _has_visible_top_level_window_for_pids(target_pids: set[int]) -> bool:
    """Return True if any PID in `target_pids` owns a visible (or minimized) top-level window."""
    if sys.platform != "win32" or not target_pids:
        return False
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    enum_proc_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    found = False
    gw_owner = 4
    gwl_exstyle = -20
    ws_ex_toolwindow = 0x00000080

    def _callback(hwnd: int, _lparam: int) -> bool:
        nonlocal found
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if int(pid.value) not in target_pids:
            return True
        if not user32.IsWindowVisible(hwnd):
            return True
        if user32.GetWindow(hwnd, gw_owner):
            return True
        ex_style = int(user32.GetWindowLongW(hwnd, gwl_exstyle))
        if ex_style & ws_ex_toolwindow:
            return True
        is_iconic = bool(user32.IsIconic(hwnd))
        title_len = int(user32.GetWindowTextLengthW(hwnd))
        if is_iconic or title_len > 0:
            found = True
            return False
        return True

    user32.EnumWindows(enum_proc_type(_callback), 0)
    return found


def detect_channel_window_open(spec: ChannelSpec, install_dir: Path) -> bool:
    """Check BOTH Win32 visible/minimized top-level windows and `run/runtime-window.json`."""
    pids = set(list_pids_under_install_dir(install_dir))
    if _has_visible_top_level_window_for_pids(pids):
        return True

    local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
    if local_appdata:
        state_file = Path(local_appdata) / spec.channel / "run" / "runtime-window.json"
        if state_file.is_file():
            try:
                data = json.loads(state_file.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("windowOpen") is True:
                    state_pid = int(data.get("pid", 0))
                    if state_pid > 0 and win32_pid_alive(state_pid):
                        return True
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                pass
    return False


def _current_process_in_job() -> bool:
    if sys.platform != "win32":
        return False
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    is_in_job = kernel32.IsProcessInJob
    is_in_job.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL)]
    is_in_job.restype = wintypes.BOOL
    in_job = wintypes.BOOL(False)
    if is_in_job(kernel32.GetCurrentProcess(), None, ctypes.byref(in_job)):
        return bool(in_job.value)
    return False


def _pid_in_current_job(pid: int) -> bool:
    if sys.platform != "win32" or pid <= 0:
        return False
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    open_proc = kernel32.OpenProcess
    open_proc.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    open_proc.restype = ctypes.c_void_p
    is_in_job = kernel32.IsProcessInJob
    is_in_job.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL)]
    is_in_job.restype = wintypes.BOOL
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [ctypes.c_void_p]
    close_handle.restype = wintypes.BOOL

    handle = open_proc(0x1000, False, int(pid))
    if not handle:
        return False
    try:
        in_job = wintypes.BOOL(False)
        if is_in_job(handle, None, ctypes.byref(in_job)):
            return bool(in_job.value)
        return False
    finally:
        close_handle(handle)


def _get_parent_pid_windows(pid: int) -> int | None:
    if sys.platform != "win32" or pid <= 0:
        return None

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    snap = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
    if not snap or snap == ctypes.c_void_p(-1).value:
        return None
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if kernel32.Process32FirstW(ctypes.c_void_p(snap), ctypes.byref(entry)):
            while True:
                if int(entry.th32ProcessID) == pid:
                    return int(entry.th32ParentProcessID)
                if not kernel32.Process32NextW(ctypes.c_void_p(snap), ctypes.byref(entry)):
                    break
    finally:
        kernel32.CloseHandle(ctypes.c_void_p(snap))
    return None


def _try_launch_via_desktop_shell(exe_path: Path, args_str: str) -> bool:
    """Ask Desktop Shell (`explorer.exe` via ShellWindows.FindWindowSW) to launch `exe_path` outside our Job."""
    if sys.platform != "win32":
        return False
    pwsh = shutil.which("powershell.exe") or shutil.which("pwsh")
    if not pwsh:
        return False
    exe_esc = str(exe_path).replace("'", "''")
    args_esc = args_str.replace("'", "''")
    dir_esc = str(exe_path.parent).replace("'", "''")
    ps_script = (
        "$shell = New-Object -ComObject Shell.Application; "
        "$hwnd = 0; "
        "$desk = $shell.Windows().FindWindowSW(0, $null, 8, [ref]$hwnd, 1); "
        "if ($null -eq $desk) { exit 2 }; "
        f"$desk.Document.Application.ShellExecute('{exe_esc}', '{args_esc}', '{dir_esc}', 'open', 0)"
    )
    res = _run_quiet(
        [pwsh, "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", ps_script],
        timeout=15.0,
    )
    return res.returncode == 0


def launch_detached_background(
    exe_path: Path,
    *,
    spec: ChannelSpec,
    extra_env: Mapping[str, str] | None = None,
) -> tuple[bool, bool]:
    """Launch `exe_path --background` detached outside this command's Job Object when possible.

    Returns `(relaunched, in_job)`.
    """
    if sys.platform != "win32" or not exe_path.is_file():
        return False, False

    parent_in_job = _current_process_in_job()
    install_dir = exe_path.parent

    # 1. When inside a Job Object (and no custom env override required), prefer Desktop Shell explorer.exe
    if parent_in_job and not extra_env:
        if _try_launch_via_desktop_shell(exe_path, "--background"):
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                pids = list_pids_under_install_dir(install_dir)
                if pids:
                    # Verify launched tree is outside our job (parent is explorer.exe)
                    system_root = os.environ.get("SystemRoot", "")
                    explorer_norm = os.path.normcase(str(Path(system_root) / "explorer.exe")) if system_root else ""
                    escaped = False
                    for pid in pids:
                        if not _pid_in_current_job(pid):
                            escaped = True
                            break
                        ppid = _get_parent_pid_windows(pid)
                        if ppid:
                            pimg = _query_process_image_path(ppid)
                            if pimg and explorer_norm and os.path.normcase(str(pimg)) == explorer_norm:
                                escaped = True
                                break
                    return True, (not escaped)
                if win32_mutex_exists(spec.mutex_name):
                    return True, False
                time.sleep(0.15)

    # 2. Fallback: detached CreateProcess (trying CREATE_BREAKAWAY_FROM_JOB first, then standard detached)
    detached_flags = (
        getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
        | _SUBPROCESS_NO_WINDOW
    )
    breakaway_flag = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
    child_env = _clean_user_app_env(extra_env)

    proc: subprocess.Popen[bytes] | None = None
    for idx, flags in enumerate((detached_flags | breakaway_flag, detached_flags)):
        try:
            proc = subprocess.Popen(
                [str(exe_path), "--background"],
                cwd=str(install_dir),
                env=child_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=flags,
                close_fds=True,
            )
            break
        except OSError as exc:
            # Restricted Job Objects deny CREATE_BREAKAWAY_FROM_JOB with ERROR_ACCESS_DENIED (5);
            # fall back to plain detached launch flags on the second attempt.
            if idx == 0 and getattr(exc, "winerror", None) == ERROR_ACCESS_DENIED:
                continue
            continue

    if proc is None:
        return False, parent_in_job

    in_job = _pid_in_current_job(proc.pid)
    return True, in_job


# ---------------------------------------------------------------------------
# Channel state snapshots (release & dev zero-impact guards)
# ---------------------------------------------------------------------------


def _shortcut_meta(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"exists": False}
    st = path.stat()
    return {"exists": True, "size": st.st_size, "mtime_ns": st.st_mtime_ns}


def _dir_top_meta(path: Path) -> dict[str, Any]:
    if not path.is_dir():
        return {"exists": False}
    entries: list[str] = []
    try:
        for child in sorted(path.iterdir()):
            entries.append(f"{'d' if child.is_dir() else 'f'}:{child.name}")
    except OSError:
        return {"exists": True, "unreadable": True}
    return {"exists": True, "entries": entries}


class _WinGUID(ctypes.Structure):
    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]


_FOLDERID_DOCUMENTS = _WinGUID(
    0xFDD39AD0,
    0x238F,
    0x46AF,
    (ctypes.c_ubyte * 8)(0xAD, 0xB4, 0x6C, 0x85, 0x48, 0x03, 0x69, 0xC7),
)


def _resolve_user_documents_root() -> Path | None:
    """Resolve user Documents directory via Win32 `SHGetKnownFolderPath` (or `Path.home()/Documents`)."""
    override = os.environ.get("WIELD_DOCUMENTS_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    if sys.platform == "win32":
        try:
            shell32 = ctypes.WinDLL("shell32", use_last_error=True)
            ole32 = ctypes.WinDLL("ole32", use_last_error=True)
            sh_get = shell32.SHGetKnownFolderPath
            sh_get.argtypes = [
                ctypes.POINTER(_WinGUID),
                wintypes.DWORD,
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_void_p),
            ]
            sh_get.restype = ctypes.c_long
            co_free = ole32.CoTaskMemFree
            co_free.argtypes = [ctypes.c_void_p]
            co_free.restype = None

            path_ptr = ctypes.c_void_p()
            hr = int(sh_get(ctypes.byref(_FOLDERID_DOCUMENTS), 0, None, ctypes.byref(path_ptr)))
            try:
                if hr == 0 and path_ptr.value:
                    raw_path = ctypes.wstring_at(path_ptr.value).strip()
                    if raw_path:
                        return Path(raw_path)
            finally:
                if path_ptr.value:
                    co_free(path_ptr)
        except OSError:
            pass
    userprofile = os.environ.get("USERPROFILE", "").strip()
    if userprofile:
        return Path(userprofile) / "Documents"
    return Path.home() / "Documents"


def snapshot_channel_state(channel: str) -> dict[str, Any]:
    """Capture a deterministic snapshot of HKCU registry, shortcuts, install dir, and data roots."""
    spec = get_channel_spec(channel)
    appdata = Path(os.environ["APPDATA"]) if os.environ.get("APPDATA") else None
    local_appdata = Path(os.environ["LOCALAPPDATA"]) if os.environ.get("LOCALAPPDATA") else None
    userprofile = Path(os.environ["USERPROFILE"]) if os.environ.get("USERPROFILE") else None
    docs_root = _resolve_user_documents_root()

    reg_entry = read_hkcu_uninstall_entry(spec)
    install_dir: Path | None = None
    if reg_entry and reg_entry.get("InstallLocation"):
        install_dir = Path(str(reg_entry["InstallLocation"]))
    elif local_appdata is not None:
        install_dir = local_appdata / "Programs" / spec.channel

    sm_lnk = (
        appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs" / spec.shortcut_name
        if appdata is not None
        else None
    )
    desk_lnk = userprofile / "Desktop" / spec.shortcut_name if userprofile is not None else None

    return {
        "channel": spec.channel,
        "uninstall_reg": reg_entry,
        "protocol_cmd": read_hkcu_protocol_command(spec.channel),
        "install_dir": _dir_top_meta(install_dir) if install_dir is not None else {"exists": False},
        "start_menu_shortcut": _shortcut_meta(sm_lnk) if sm_lnk is not None else {"exists": False},
        "desktop_shortcut": _shortcut_meta(desk_lnk) if desk_lnk is not None else {"exists": False},
        "roaming_data": _dir_top_meta(appdata / spec.channel) if appdata is not None else {"exists": False},
        "local_data": _dir_top_meta(local_appdata / spec.channel) if local_appdata is not None else {"exists": False},
        "documents_data": _dir_top_meta(docs_root / spec.channel) if docs_root is not None else {"exists": False},
    }


# ---------------------------------------------------------------------------
# Thin-core staging & NSIS 3.13 build
# ---------------------------------------------------------------------------


def locate_makensis(root: Path) -> Path:
    """Locate pinned NSIS 3.13 `makensis.exe` (via `WIELD_MAKENSIS` or `fetch_nsis.py`)."""
    override = os.environ.get("WIELD_MAKENSIS", "").strip()
    if override:
        candidate = Path(override).expanduser().resolve()
        if not candidate.is_file():
            raise PackageError(f"WIELD_MAKENSIS points to missing file: {candidate.name}")
    else:
        candidate = fetch_nsis.fetch(root / ".tools" / f"nsis-{fetch_nsis.NSIS_VERSION}")

    ver_res = _run_quiet([str(candidate), "/VERSION"], timeout=15.0)
    ver_str = ver_res.stdout.strip()
    if ver_res.returncode != 0 or ver_str != f"v{fetch_nsis.NSIS_VERSION}":
        raise PackageError(f"Expected NSIS v{fetch_nsis.NSIS_VERSION}, got {ver_str!r}")
    return candidate


def locate_uv(root: Path) -> Path:
    """Locate pinned `uv.exe` via `scripts/fetch_uv.py`."""
    return fetch_uv.fetch(
        root / ".tools" / f"uv-{fetch_uv.UV_VERSION}-windows-x64",
        platform_key="windows-x64",
    )


def locate_standalone_python_312(root: Path, uv_exe: Path) -> Path:
    """Locate or isolate-install python-build-standalone CPython 3.12 (`install_only_stripped`)."""
    tools_py_root = root / ".tools" / "python-3.12"

    def _find_valid_dir(search_root: Path) -> Path | None:
        if (
            (search_root / "python.exe").is_file()
            and (search_root / "pythonw.exe").is_file()
            and (search_root / "python312.dll").is_file()
            and (search_root / "Lib").is_dir()
        ):
            return search_root
        if search_root.is_dir():
            for child in sorted(search_root.iterdir()):
                if child.is_dir():
                    found = _find_valid_dir(child)
                    if found is not None:
                        return found
        return None

    cached = _find_valid_dir(tools_py_root)
    if cached is not None:
        return cached

    res = _run_quiet(
        [str(uv_exe), "python", "list", "--managed-python", "--only-installed", "--output-format", "json"],
        timeout=30.0,
    )
    if res.returncode == 0 and res.stdout.strip():
        for entry in json.loads(res.stdout):
            ver = str(entry.get("version", ""))
            raw_path = entry.get("path")
            if ver.startswith("3.12.") and isinstance(raw_path, str):
                py_dir = Path(raw_path).resolve().parent
                valid = _find_valid_dir(py_dir)
                if valid is not None:
                    return valid

    # Install standalone CPython 3.12 strictly inside Git-ignored .tools/python-3.12/
    tools_py_root.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["UV_PYTHON_INSTALL_DIR"] = str(tools_py_root)
    inst = _run_quiet(
        [str(uv_exe), "python", "install", "3.12", "--managed-python"],
        env=env,
        timeout=300.0,
    )
    if inst.returncode != 0:
        raise PackageError(f"uv python install 3.12 failed: {inst.stderr.strip()[:300]}")
    found = _find_valid_dir(tools_py_root)
    if found is None:
        raise PackageError("Standalone CPython 3.12 runtime missing after uv python install")
    return found


def compile_launcher(
    *,
    root: Path,
    makensis: Path,
    spec: ChannelSpec,
    version: str,
    vi_version: str,
    out_exe: Path,
) -> Path:
    """Compile the thin GUI channel launcher via `packaging/nsis/launcher.nsi` (`makensis -WX`)."""
    icon_file = root / "packaging" / "assets" / f"{spec.icon_stem}.ico"
    nsi_file = root / "packaging" / "nsis" / "launcher.nsi"
    if not icon_file.is_file():
        raise PackageError(f"Missing channel icon: {icon_file.name}")
    if not nsi_file.is_file():
        raise PackageError("Missing packaging/nsis/launcher.nsi")

    cmd = [
        str(makensis),
        "-WX",
        f"-DWIELD_CHANNEL={spec.channel}",
        f"-DWIELD_DISPLAY_NAME={spec.display_name}",
        f"-DWIELD_VERSION={version}",
        f"-DWIELD_VI_VERSION={vi_version}",
        f"-DWIELD_ICON_FILE={icon_file.resolve()}",
        f"-DWIELD_OUT_FILE={out_exe.resolve()}",
        str(nsi_file.resolve()),
    ]
    res = _run_quiet(cmd, cwd=root, timeout=180.0)
    if res.returncode != 0 or not out_exe.is_file():
        detail = (res.stderr or res.stdout).strip()[-600:]
        raise PackageError(f"makensis -WX failed for launcher.nsi (rc={res.returncode}): {detail}")
    return out_exe


def compile_installer(
    *,
    root: Path,
    makensis: Path,
    spec: ChannelSpec,
    version: str,
    vi_version: str,
    staging_dir: Path,
    out_exe: Path,
) -> Path:
    """Compile the Solid LZMA per-user installer via `packaging/nsis/wield.nsi` (`makensis -WX`)."""
    icon_file = root / "packaging" / "assets" / f"{spec.icon_stem}.ico"
    license_file = root / "LICENSE"
    nsi_file = root / "packaging" / "nsis" / "wield.nsi"
    if not icon_file.is_file():
        raise PackageError(f"Missing channel icon: {icon_file.name}")
    if not license_file.is_file():
        raise PackageError("Missing root LICENSE file")
    if not nsi_file.is_file():
        raise PackageError("Missing packaging/nsis/wield.nsi")

    estimated_kb = max(1024, dir_size_bytes(staging_dir) // 1024)
    cmd = [
        str(makensis),
        "-WX",
        f"-DWIELD_CHANNEL={spec.channel}",
        f"-DWIELD_DISPLAY_NAME={spec.display_name}",
        f"-DWIELD_VERSION={version}",
        f"-DWIELD_VI_VERSION={vi_version}",
        f"-DWIELD_ICON_FILE={icon_file.resolve()}",
        f"-DWIELD_STAGING_DIR={staging_dir.resolve()}",
        f"-DWIELD_LICENSE_FILE={license_file.resolve()}",
        f"-DWIELD_OUT_FILE={out_exe.resolve()}",
        f"-DWIELD_REGISTER_PROTOCOL={'1' if spec.register_protocol else '0'}",
        f"-DWIELD_CREATE_DESKTOP_ON_UPDATE={'1' if spec.desktop_on_update else '0'}",
        f"-DWIELD_ESTIMATED_KB={estimated_kb}",
        str(nsi_file.resolve()),
    ]
    res = _run_quiet(cmd, cwd=root, timeout=600.0)
    if res.returncode != 0 or not out_exe.is_file():
        detail = (res.stderr or res.stdout).strip()[-600:]
        raise PackageError(f"makensis -WX failed for wield.nsi (rc={res.returncode}): {detail}")
    return out_exe


def stage_thin_core_payload(
    *,
    root: Path,
    uv_exe: Path,
    standalone_py_dir: Path,
    staging_dir: Path,
) -> PruneAudit:
    """Stage `runtime/python`, `runtime/uv.exe`, locked `app/.venv`, notices, and prune Qt safely."""
    runtime_py = staging_dir / "runtime" / "python"
    shutil.copytree(
        standalone_py_dir,
        runtime_py,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
    )
    shutil.copy2(uv_exe, staging_dir / "runtime" / "uv.exe")

    for legal_name in ("LICENSE", "THIRD-PARTY-NOTICES.txt"):
        src = root / legal_name
        if not src.is_file():
            raise PackageError(f"Missing required legal file: {legal_name}")
        shutil.copy2(src, staging_dir / legal_name)

    app_venv = staging_dir / "app" / ".venv"
    venv_res = _run_quiet(
        [str(uv_exe), "venv", "--no-project", "--python", str(runtime_py / "python.exe"), str(app_venv)],
        cwd=root,
        timeout=120.0,
    )
    if venv_res.returncode != 0:
        raise PackageError(f"uv venv failed: {venv_res.stderr.strip()[:400]}")

    reqs_file = staging_dir.parent / f"reqs-{uuid.uuid4().hex[:8]}.txt"
    try:
        exp_res = _run_quiet(
            [
                str(uv_exe),
                "export",
                "--frozen",
                "--all-packages",
                "--no-dev",
                "--no-emit-workspace",
                "--no-hashes",
                "--format",
                "requirements-txt",
                "--output-file",
                str(reqs_file),
            ],
            cwd=root,
            timeout=120.0,
        )
        if exp_res.returncode != 0:
            raise PackageError(f"uv export failed: {exp_res.stderr.strip()[:400]}")

        venv_py = app_venv / "Scripts" / "python.exe"
        pip_env = dict(os.environ)
        pip_env["UV_LINK_MODE"] = "copy"

        inst_deps = _run_quiet(
            [
                str(uv_exe),
                "pip",
                "install",
                "--python",
                str(venv_py),
                "--no-deps",
                "--no-progress",
                "-r",
                str(reqs_file),
            ],
            cwd=root,
            env=pip_env,
            timeout=600.0,
        )
        if inst_deps.returncode != 0:
            raise PackageError(f"uv pip install locked deps failed: {inst_deps.stderr.strip()[:400]}")

        inst_pkgs = _run_quiet(
            [
                str(uv_exe),
                "pip",
                "install",
                "--python",
                str(venv_py),
                "--no-deps",
                "--no-progress",
                str(root / "packages" / "wield-sdk"),
                str(root / "packages" / "wield-gateway"),
                str(root / "packages" / "wield-app"),
            ],
            cwd=root,
            env=pip_env,
            timeout=300.0,
        )
        if inst_pkgs.returncode != 0:
            raise PackageError(f"uv pip install workspace packages failed: {inst_pkgs.stderr.strip()[:400]}")
    finally:
        reqs_file.unlink(missing_ok=True)

    # Remove bytecode caches before LGPLv3-safe Qt pruning & Solid LZMA compression
    for cache_dir in list(staging_dir.rglob("__pycache__")):
        if cache_dir.is_dir():
            shutil.rmtree(cache_dir, ignore_errors=True)

    site_packages = app_venv / "Lib" / "site-packages"
    return prune_pyside6_essentials_lgpl_safe(site_packages)


def _finalize_channel_overlay(
    *,
    root: Path,
    makensis: Path,
    spec: ChannelSpec,
    version: str,
    vi_version: str,
    staging_dir: Path,
) -> None:
    """Write VERSION.txt, channel icons, and compiled channel launcher into `staging_dir`."""
    (staging_dir / "VERSION.txt").write_text(f"{version}\n", encoding="utf-8", newline="\n")

    assets_dst = staging_dir / "assets"
    if assets_dst.exists():
        shutil.rmtree(assets_dst)
    assets_dst.mkdir(parents=True, exist_ok=True)
    for ext in (".ico", ".png"):
        src = root / "packaging" / "assets" / f"{spec.icon_stem}{ext}"
        if not src.is_file():
            raise PackageError(f"Missing channel icon asset: {src.name}")
        shutil.copy2(src, assets_dst / src.name)

    # Remove any prior channel launcher exe if staging_dir is reused
    for old_exe in staging_dir.glob("*.exe"):
        old_exe.unlink(missing_ok=True)

    launcher_exe = compile_launcher(
        root=root,
        makensis=makensis,
        spec=spec,
        version=version,
        vi_version=vi_version,
        out_exe=staging_dir / spec.exe_name,
    )
    pe_audit = audit_pe_imports(launcher_exe, forbid_dynamic_crt=True)
    if pe_audit.violations:
        raise PackageError("Launcher PE import audit failed: " + "; ".join(pe_audit.violations))


def _publish_dist_atomically(
    *,
    root: Path,
    channel: str,
    version: str,
    setup_exe_tmp: Path,
) -> tuple[Path, Path]:
    """Assemble `dist/<channel>/` in a staging sibling and swap atomically (single latest copy)."""
    dist_parent = root / "dist"
    dist_parent.mkdir(parents=True, exist_ok=True)
    final_dir = dist_parent / channel
    staging_out = dist_parent / f".{channel}.staging-{uuid.uuid4().hex[:8]}"
    staging_out.mkdir(parents=True, exist_ok=True)
    try:
        final_setup_name = setup_exe_tmp.name
        dst_setup = staging_out / final_setup_name
        shutil.copy2(setup_exe_tmp, dst_setup)
        shutil.copy2(root / "LICENSE", staging_out / "LICENSE")
        shutil.copy2(root / "THIRD-PARTY-NOTICES.txt", staging_out / "THIRD-PARTY-NOTICES.txt")
        (staging_out / "VERSION.txt").write_text(f"{version}\n", encoding="utf-8", newline="\n")

        checksum_lines = [
            f"{sha256_file(staging_out / name)}  {name}"
            for name in (final_setup_name, "LICENSE", "THIRD-PARTY-NOTICES.txt", "VERSION.txt")
        ]
        (staging_out / "SHA256SUMS.txt").write_text("\n".join(checksum_lines) + "\n", encoding="utf-8", newline="\n")

        backup_dir: Path | None = None
        if final_dir.exists():
            backup_dir = dist_parent / f".{channel}.old-{uuid.uuid4().hex[:8]}"
            os.replace(final_dir, backup_dir)
        try:
            os.replace(staging_out, final_dir)
        except BaseException:
            if backup_dir is not None and backup_dir.exists() and not final_dir.exists():
                os.replace(backup_dir, final_dir)
            raise
        if backup_dir is not None and backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)
        return final_dir, final_dir / final_setup_name
    finally:
        if staging_out.exists():
            shutil.rmtree(staging_out, ignore_errors=True)


def build_package(
    *,
    root: Path,
    channel: str,
    version: str | None = None,
) -> BuildArtifact:
    """Build the thin-core Windows NSIS 3.13 installer into `dist/<channel>/`."""
    if sys.platform != "win32":
        raise PackageError("Windows NSIS packaging is only supported on win32")
    spec = get_channel_spec(channel)
    effective_version = version if version is not None else resolve_default_version(root, channel)
    if channel == "wield" and not re.fullmatch(r"0[.]1[.][1-9][0-9]*", effective_version):
        raise PackageError("Expected a release version 0.1.N")
    if channel == "wield-dev":
        raise PackageError("Use the WIELD release or an isolated rehearsal")
    revision = collect_git_head_sha(root)
    vi_version = version_to_vi_quad(effective_version)

    makensis = locate_makensis(root)
    uv_exe = locate_uv(root)
    standalone_py = locate_standalone_python_312(root, uv_exe)

    with tempfile.TemporaryDirectory(prefix=f"wield-stage-{channel}-") as tmp_str:
        tmp_dir = Path(tmp_str)
        staging_dir = tmp_dir / "payload"
        staging_dir.mkdir(parents=True, exist_ok=True)
        prune_audit = stage_thin_core_payload(
            root=root,
            uv_exe=uv_exe,
            standalone_py_dir=standalone_py,
            staging_dir=staging_dir,
        )
        _finalize_channel_overlay(
            root=root,
            makensis=makensis,
            spec=spec,
            version=effective_version,
            vi_version=vi_version,
            staging_dir=staging_dir,
        )
        if channel == "wield":
            atomic_write_json(staging_dir / "build.json", {"commit": revision, "version": effective_version})
        setup_tmp = tmp_dir / installer_filename(spec.channel, effective_version)
        compile_installer(
            root=root,
            makensis=makensis,
            spec=spec,
            version=effective_version,
            vi_version=vi_version,
            staging_dir=staging_dir,
            out_exe=setup_tmp,
        )
        size_bytes = setup_tmp.stat().st_size
        size_mb = round(size_bytes / (1024 * 1024), 2)
        if size_bytes > THIN_CORE_MAX_BYTES:
            raise PackageError(
                f"Thin-core installer {setup_tmp.name} is {size_mb:.2f} MB, exceeding {THIN_CORE_MAX_MB:.0f} MB budget"
            )
        if collect_git_head_sha(root) != revision:
            raise PackageError("HEAD changed while packaging")
        dist_dir, final_setup = _publish_dist_atomically(
            root=root,
            channel=spec.channel,
            version=effective_version,
            setup_exe_tmp=setup_tmp,
        )

    if channel == "wield":
        atomic_write_json(
            dist_dir / "build.json",
            {
                "commit": revision,
                "version": effective_version,
                "sha256": sha256_file(final_setup),
            },
        )
    return BuildArtifact(
        channel=spec.channel,
        version=effective_version,
        vi_version=vi_version,
        dist_dir=dist_dir,
        setup_exe=final_setup,
        setup_size_bytes=size_bytes,
        setup_size_mb=size_mb,
        prune_audit=prune_audit,
    )


# ---------------------------------------------------------------------------
# Local release installation (`--install` / `--install-only`)
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class InstallOps:
    """Injectable OS/process operations for deterministic offline testing of `run_local_install`."""

    read_uninstall: Callable[[ChannelSpec], dict[str, Any] | None]
    snapshot_test: Callable[[], dict[str, Any]]
    is_running: Callable[[ChannelSpec, Path], bool]
    is_window_open: Callable[[ChannelSpec, Path], bool]
    request_quit: Callable[[Path], int]
    run_installer: Callable[[Path, float], int]
    read_exe_version: Callable[[Path], str | None]
    launch_background: Callable[[Path, ChannelSpec], tuple[bool, bool]]
    git_meta: Callable[[Path], tuple[str, str, bool]]
    sleep: Callable[[float], None]
    monotonic: Callable[[], float]
    now_iso: Callable[[], str]
    git_head_sha: Callable[[Path], str] | None = None
    source_fingerprint: Callable[[Path], str] | None = None
    create_backup: Callable[[ChannelSpec, str | None, str], PreUpdateBackupResult | None] | None = None


def _default_install_ops() -> InstallOps:
    def _is_running(spec: ChannelSpec, install_dir: Path) -> bool:
        return win32_mutex_exists(spec.mutex_name) or bool(list_pids_under_install_dir(install_dir))

    def _request_quit(exe_path: Path) -> int:
        if not exe_path.is_file():
            return 5
        res = _run_quiet([str(exe_path), "--quit-for-update"], env=_clean_user_app_env(), timeout=20.0)
        return res.returncode

    def _run_installer(setup_exe: Path, timeout_sec: float) -> int:
        cmd = build_nsis_silent_command(setup_exe)
        proc = subprocess.Popen(
            cmd,
            cwd=str(setup_exe.parent),
            env=_clean_user_app_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=_SUBPROCESS_NO_WINDOW,
        )
        try:
            return int(proc.wait(timeout=timeout_sec))
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=10.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5.0)
            return 124

    def _create_backup(spec: ChannelSpec, old_ver: str | None, new_ver: str) -> PreUpdateBackupResult | None:
        local_appdata = os.environ.get("LOCALAPPDATA", "").strip()
        if not local_appdata:
            return None
        data_dir = Path(local_appdata) / spec.channel
        if not data_dir.is_dir():
            return None
        return create_pre_update_backup(
            data_dir=data_dir,
            backup_root=data_dir / "backups",
            channel=spec.channel,
            old_version=old_ver,
            new_version=new_ver,
        )

    return InstallOps(
        read_uninstall=read_hkcu_uninstall_entry,
        snapshot_test=lambda: snapshot_channel_state("wield-dev-test"),
        is_running=_is_running,
        is_window_open=detect_channel_window_open,
        request_quit=_request_quit,
        run_installer=_run_installer,
        read_exe_version=read_exe_product_version,
        launch_background=lambda exe, spec: launch_detached_background(exe, spec=spec),
        git_meta=collect_git_metadata,
        sleep=time.sleep,
        monotonic=time.monotonic,
        now_iso=utc_now_iso,
        git_head_sha=collect_git_head_sha,
        source_fingerprint=lambda r: str(compute_source_fingerprint(r)["digest"]),
        create_backup=_create_backup,
    )


def find_built_dist_installer(root: Path, channel: str) -> tuple[Path, str] | None:
    """Locate the latest setup `.exe` and `VERSION.txt` inside `dist/<channel>/`."""
    dist_dir = root / "dist" / channel
    ver_file = dist_dir / "VERSION.txt"
    if not dist_dir.is_dir() or not ver_file.is_file():
        return None
    version = ver_file.read_text(encoding="utf-8").splitlines()[0].strip()
    exes = sorted(dist_dir.glob(f"{channel}-*-setup.exe"))
    if not version or not exes:
        return None
    return exes[-1], version


def run_local_install(
    *,
    root: Path,
    setup_exe: Path | None,
    new_version: str,
    env: Mapping[str, str] | None = None,
    ops: InstallOps | None = None,
    defer_poll_seconds: float = DEFAULT_DEFER_POLL_SECONDS,
    defer_timeout_seconds: float = DEFAULT_DEFER_TIMEOUT_SECONDS,
    quit_poll_seconds: float = DEFAULT_QUIT_POLL_SECONDS,
    quit_timeout_seconds: float = DEFAULT_QUIT_TIMEOUT_SECONDS,
    installer_timeout_seconds: float = DEFAULT_INSTALLER_TIMEOUT_SECONDS,
    receipt_path: Path | None = None,
) -> tuple[int, InstallReceipt]:
    """Execute the `wield` automatic installation protocol and write `install.json`."""
    effective_env = env if env is not None else os.environ
    io_ops = ops if ops is not None else _default_install_ops()
    spec = get_channel_spec("wield")
    t_start = io_ops.monotonic()
    branch, git_sha, dirty = io_ops.git_meta(root)
    git_head_sha = io_ops.git_head_sha(root) if io_ops.git_head_sha is not None else git_sha
    source_fp = (
        io_ops.source_fingerprint(root)
        if io_ops.source_fingerprint is not None
        else str(compute_source_fingerprint(root)["digest"])
    )
    target_receipt = receipt_path if receipt_path is not None else (root / ".local" / "reports" / "install.json")

    receipt = InstallReceipt(
        identity=spec.channel,
        newVersion=new_version,
        branch=branch,
        gitSha=git_sha,
        gitHeadSha=git_head_sha,
        sourceFingerprint=source_fp,
        dirty=dirty,
        installLocation=spec.default_install_rel,
    )

    def _finish(exit_code: int) -> tuple[int, InstallReceipt]:
        receipt.elapsedMs = max(0, int(round((io_ops.monotonic() - t_start) * 1000.0)))
        receipt.at = io_ops.now_iso()
        receipt.error = sanitize_error_text(receipt.error, env=effective_env, repo_root=root)
        atomic_write_json(target_receipt, receipt.to_dict())
        return exit_code, receipt

    # 1. Skip when explicitly disabled or running inside CI
    if effective_env.get("WIELD_AUTO_INSTALL", "").strip() == "0":
        receipt.skipped = True
        receipt.reason = "env_disabled"
        receipt.guidance = "Unset WIELD_AUTO_INSTALL=0 to enable automatic local wield installation."
        return _finish(0)
    if (
        effective_env.get("CI", "").strip().lower() == "true"
        or effective_env.get("GITHUB_ACTIONS", "").strip().lower() == "true"
    ):
        receipt.skipped = True
        receipt.reason = "ci"
        receipt.guidance = "Automatic local wield install is disabled in CI environments."
        return _finish(0)

    if setup_exe is None or not setup_exe.is_file():
        receipt.reason = "missing_installer"
        receipt.error = "No built wield installer found in dist/wield/"
        receipt.guidance = "Run `python -B scripts/package.py --install` to build and install wield."
        return _finish(1)

    # 2. The isolated rehearsal must stay separate from the installed application.
    test_before = io_ops.snapshot_test()

    def _verify_test_untouched() -> bool:
        test_after = io_ops.snapshot_test()
        untouched = test_after == test_before
        receipt.testUntouched = untouched
        if not untouched:
            receipt.installed = False
            receipt.reason = "test_changed"
            receipt.error = "The isolated test installation changed during the update."
            receipt.guidance = "Check the isolated test installation."
        return untouched

    # 3. Inspect existing HKCU uninstall entry for `wield`
    existing = io_ops.read_uninstall(spec)
    local_appdata = effective_env.get("LOCALAPPDATA", "").strip()
    default_dir = Path(local_appdata) / "Programs" / spec.channel if local_appdata else Path("Programs") / spec.channel

    if existing is None:
        receipt.firstInstall = True
        receipt.oldVersion = None
        install_dir = default_dir
    else:
        receipt.firstInstall = False
        old_ver = str(existing.get("DisplayVersion", "")).strip()
        receipt.oldVersion = old_ver or None
        raw_loc = str(existing.get("InstallLocation", "")).strip()
        install_dir = Path(raw_loc) if raw_loc else default_dir

    receipt.installLocation = sanitize_receipt_path(install_dir, env=effective_env, repo_root=root)

    # 4. Window-open defer loop (poll every 2s up to 10 min; timeout skips with exit 0)
    if not receipt.firstInstall:
        receipt.wasRunning = io_ops.is_running(spec, install_dir)
        win_open = io_ops.is_window_open(spec, install_dir)
        if win_open:
            receipt.wasRunning = True
            receipt.windowOpen = True
            receipt.deferred = True
            defer_start = io_ops.monotonic()
            deadline = defer_start + defer_timeout_seconds
            while win_open and io_ops.monotonic() < deadline:
                io_ops.sleep(defer_poll_seconds)
                win_open = io_ops.is_window_open(spec, install_dir)
            receipt.deferMs = max(0, int(round((io_ops.monotonic() - defer_start) * 1000.0)))
            receipt.windowOpen = win_open
            if win_open:
                receipt.skipped = True
                receipt.reason = "window_open"
                receipt.guidance = (
                    f"Close the {spec.display_name} window or hide it to the tray, then re-run "
                    "`python -B scripts/package.py --install-only`."
                )
                _verify_test_untouched()
                return _finish(0 if receipt.testUntouched else 1)

        # 5. Graceful quit when running in tray (poll up to 30s; NEVER force-kill!)
        if io_ops.is_running(spec, install_dir):
            receipt.wasRunning = True
            quit_start = io_ops.monotonic()
            installed_exe = install_dir / spec.exe_name
            quit_rc = io_ops.request_quit(installed_exe)
            if quit_rc == 3:
                receipt.quitMs = max(0, int(round((io_ops.monotonic() - quit_start) * 1000.0)))
                receipt.reason = "quit_busy"
                receipt.error = f"{spec.display_name} reported busy during --quit-for-update (exit 3)."
                receipt.guidance = f"Wait for active tasks in {spec.display_name} to finish and retry installation."
                _verify_test_untouched()
                return _finish(1)
            if quit_rc not in (0,):
                receipt.quitMs = max(0, int(round((io_ops.monotonic() - quit_start) * 1000.0)))
                receipt.reason = "quit_unreachable"
                receipt.error = f"Unable to signal {spec.display_name} control pipe for graceful quit (exit {quit_rc})."
                receipt.guidance = f"Quit {spec.display_name} manually from the system tray and retry."
                _verify_test_untouched()
                return _finish(1)

            quit_deadline = quit_start + quit_timeout_seconds
            while io_ops.is_running(spec, install_dir) and io_ops.monotonic() < quit_deadline:
                io_ops.sleep(quit_poll_seconds)
            receipt.quitMs = max(0, int(round((io_ops.monotonic() - quit_start) * 1000.0)))
            if io_ops.is_running(spec, install_dir):
                receipt.reason = "quit_timeout"
                receipt.error = f"{spec.display_name} did not finish exiting within 30 seconds (never force-killed)."
                receipt.guidance = (
                    f"Close {spec.display_name} manually and re-run `python -B scripts/package.py --install-only`."
                )
                _verify_test_untouched()
                return _finish(1)

        # 5.5. Pre-update atomic snapshot backup (blocks upgrade if symlink escape or I/O error occurs)
        if io_ops.create_backup is not None:
            try:
                backup_res = io_ops.create_backup(spec, receipt.oldVersion, new_version)
            except PreUpdateBackupError as exc:
                receipt.reason = "update_backup_failed"
                receipt.error = str(exc)
                receipt.guidance = (
                    "Inspect the channel data directory for symlinks/junctions or permissions errors and retry."
                )
                _verify_test_untouched()
                return _finish(1)
            if backup_res is not None:
                receipt.backupManifest = sanitize_receipt_path(
                    backup_res.manifest_path, env=effective_env, repo_root=root
                )

    # 6. Run NSIS silent installer `/S` (10 min timeout)
    inst_rc = io_ops.run_installer(setup_exe, installer_timeout_seconds)
    if inst_rc != 0:
        reason_map = {
            3: "installer_busy",
            4: "installer_locked_timeout",
            5: "installer_quit_unreachable",
            7: "foreign_uninstaller",
            8: "installer_write_failed",
            124: "installer_timeout",
        }
        receipt.reason = reason_map.get(inst_rc, f"installer_exit_{inst_rc}")
        receipt.error = f"NSIS silent installer exited with code {inst_rc}."
        receipt.guidance = "Resolve the locking process or directory conflict and re-run installation."
        _verify_test_untouched()
        return _finish(1)

    # 7. Double-check BOTH HKCU DisplayVersion AND installed executable PE VERSIONINFO
    post_reg = io_ops.read_uninstall(spec)
    post_dir_raw = str(post_reg.get("InstallLocation", "")).strip() if post_reg else ""
    post_dir = Path(post_dir_raw) if post_dir_raw else install_dir
    receipt.installLocation = sanitize_receipt_path(post_dir, env=effective_env, repo_root=root)

    reg_ver = str(post_reg.get("DisplayVersion", "")).strip() if post_reg else ""
    exe_ver = io_ops.read_exe_version(post_dir / spec.exe_name) or ""
    if reg_ver != new_version or exe_ver != new_version:
        receipt.reason = "version_mismatch"
        receipt.error = (
            f"Installed version double-check failed: expected {new_version!r}, "
            f"HKCU DisplayVersion={reg_ver!r}, EXE VERSIONINFO={exe_ver!r}."
        )
        receipt.guidance = "Re-run `python -B scripts/package.py --install` and verify no antivirus lock interfered."
        _verify_test_untouched()
        return _finish(1)

    if not _verify_test_untouched():
        return _finish(1)

    # 8. Always relaunch quietly into tray (`--background`) outside Job Object when possible
    receipt.installed = True
    relaunched, in_job = io_ops.launch_background(post_dir / spec.exe_name, spec)
    receipt.relaunched = relaunched
    receipt.background = relaunched
    receipt.inJob = in_job
    return _finish(0)


# ---------------------------------------------------------------------------
# Isolated Windows Rehearsal (`--rehearsal`, AC-07)
# ---------------------------------------------------------------------------


def _wait_until(predicate: Callable[[], bool], *, timeout_sec: float, poll_sec: float = 0.2) -> bool:
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(poll_sec)
    return predicate()


def run_rehearsal(*, root: Path) -> dict[str, Any]:
    """Run full isolated `wield-dev-test` install/tray/upgrade/exit-7/uninstall rehearsal (AC-07)."""
    if sys.platform != "win32":
        raise PackageError("--rehearsal is Windows-only")

    spec = get_channel_spec("wield-dev-test")
    makensis = locate_makensis(root)
    uv_exe = locate_uv(root)
    standalone_py = locate_standalone_python_312(root, uv_exe)

    # Snapshot real `wield` and `wield-dev` before touching anything
    real_wield_before = snapshot_channel_state("wield")
    real_dev_before = snapshot_channel_state("wield-dev")

    appdata = Path(os.environ["APPDATA"])
    userprofile = Path(os.environ["USERPROFILE"])
    sm_shortcut = appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs" / spec.shortcut_name
    desk_shortcut = userprofile / "Desktop" / spec.shortcut_name

    # Clean up any leftover rehearsal registration from an interrupted prior run
    stale_reg = read_hkcu_uninstall_entry(spec)
    if stale_reg and stale_reg.get("InstallLocation"):
        stale_dir = Path(str(stale_reg["InstallLocation"]))
        stale_uninst = stale_dir / "Uninstall.exe"
        if stale_uninst.is_file():
            _run_quiet(f'"{stale_uninst}" /S _?={stale_dir}', timeout=60.0)

    now = datetime.now(UTC)
    v1 = f"0.1.0-dev.{now.strftime('%Y%m%d%H%M')}"
    # Guarantee v2 differs strictly from v1
    next_min = (now.minute + 1) % 60
    v2 = f"0.1.0-dev.{now.strftime('%Y%m%d%H')}{next_min:02d}"
    if v2 == v1:
        v2 = f"0.1.0-dev.{now.strftime('%Y%m%d')}2359"

    _branch, _short_sha, rehearsal_dirty = collect_git_metadata(root)
    summary: dict[str, Any] = {
        "channel": spec.channel,
        "v1": v1,
        "v2": v2,
        "gitHeadSha": collect_git_head_sha(root),
        "dirty": rehearsal_dirty,
        "sourceFingerprint": str(compute_source_fingerprint(root)["digest"]),
        "status": "failed",
        "checks": {},
    }

    with tempfile.TemporaryDirectory(prefix="wield-rehearsal-") as tmp_str:
        tmp_root = Path(tmp_str)
        staging_dir = tmp_root / "staging"
        staging_dir.mkdir(parents=True, exist_ok=True)
        # Include space in install dir path to verify unquoted `/D=<dir>` handling!
        install_dir = tmp_root / "install target" / "wield-dev-test"
        user_home = tmp_root / "user-home"
        models_dir = tmp_root / "models"
        foreign_dir = tmp_root / "foreign-target"
        foreign_dir.mkdir(parents=True, exist_ok=True)

        tray_proc: subprocess.Popen[bytes] | None = None
        try:
            # Stage shared thin-core payload once and verify LGPLv3 zero-modification audit
            prune_audit = stage_thin_core_payload(
                root=root,
                uv_exe=uv_exe,
                standalone_py_dir=standalone_py,
                staging_dir=staging_dir,
            )
            summary["lgplv3_prune"] = {
                "before_mb": round(prune_audit.before_bytes / (1024 * 1024), 2),
                "after_mb": round(prune_audit.after_bytes / (1024 * 1024), 2),
                "removed_files": prune_audit.removed_files,
                "removed_dirs": prune_audit.removed_dirs,
                "retained_binaries_checked": prune_audit.retained_binaries_checked,
                "modified_retained_binaries": prune_audit.modified_retained_binaries,
            }

            # Compile v1 installer
            _finalize_channel_overlay(
                root=root,
                makensis=makensis,
                spec=spec,
                version=v1,
                vi_version=version_to_vi_quad(v1),
                staging_dir=staging_dir,
            )
            v1_setup = tmp_root / installer_filename(spec.channel, v1)
            compile_installer(
                root=root,
                makensis=makensis,
                spec=spec,
                version=v1,
                vi_version=version_to_vi_quad(v1),
                staging_dir=staging_dir,
                out_exe=v1_setup,
            )
            v1_size = v1_setup.stat().st_size
            v1_mb = round(v1_size / (1024 * 1024), 2)
            summary["v1_setup_mb"] = v1_mb
            if v1_size > THIN_CORE_MAX_BYTES:
                raise PackageError(f"Rehearsal v1 installer {v1_mb} MB exceeds {THIN_CORE_MAX_MB} MB limit")

            # Compile v2 installer (reusing staged runtime + app/.venv)
            _finalize_channel_overlay(
                root=root,
                makensis=makensis,
                spec=spec,
                version=v2,
                vi_version=version_to_vi_quad(v2),
                staging_dir=staging_dir,
            )
            v2_setup = tmp_root / installer_filename(spec.channel, v2)
            compile_installer(
                root=root,
                makensis=makensis,
                spec=spec,
                version=v2,
                vi_version=version_to_vi_quad(v2),
                staging_dir=staging_dir,
                out_exe=v2_setup,
            )
            summary["v2_setup_mb"] = round(v2_setup.stat().st_size / (1024 * 1024), 2)

            # Step 1: First silent install into temp dir with spaces (`/S /NODESKTOP /D=<dir>` last & unquoted)
            cmd_v1 = build_nsis_silent_command(v1_setup, install_dir=install_dir, no_desktop=True)
            res_v1 = _run_quiet(cmd_v1, env=_clean_user_app_env(), timeout=DEFAULT_INSTALLER_TIMEOUT_SECONDS)
            if res_v1.returncode != 0:
                raise PackageError(f"v1 silent install failed with rc={res_v1.returncode}")

            pyvenv_cfg = install_dir / "app" / ".venv" / "pyvenv.cfg"
            if not pyvenv_cfg.is_file():
                raise PackageError("Missing installed app/.venv/pyvenv.cfg after v1 install")
            expected_home = f"home = {install_dir}\\runtime\\python"
            cfg_lines = [line.strip() for line in pyvenv_cfg.read_text(encoding="utf-8").splitlines()]
            if expected_home not in cfg_lines:
                raise PackageError(f"pyvenv.cfg home mismatch after v1 install: lines={cfg_lines[:5]}")

            if not sm_shortcut.is_file():
                raise PackageError("Start Menu shortcut was not created on first install")
            if desk_shortcut.exists():
                raise PackageError("Desktop shortcut was unexpectedly created despite /NODESKTOP")

            reg_v1 = read_hkcu_uninstall_entry(spec)
            exe_v1 = read_exe_product_version(install_dir / spec.exe_name)
            if (
                not reg_v1
                or reg_v1.get("DisplayName") != spec.display_name
                or reg_v1.get("DisplayVersion") != v1
                or exe_v1 != v1
            ):
                raise PackageError(f"v1 registry/version double-check failed: reg={reg_v1}, exe={exe_v1}")

            # Verify installed thin-core Python resolves unified %LOCALAPPDATA% + <Documents> paths
            isolated_docs = tmp_root / "isolated-docs"
            isolated_docs.mkdir(parents=True, exist_ok=True)
            path_probe = (
                "import os; from pathlib import Path; "
                "from wield.core.paths import resolve_paths; "
                "dev = resolve_paths(channel='wield-dev', "
                "env={'WIELD_DOCUMENTS_DIR': os.environ['WIELD_DOCUMENTS_DIR']}, source_run=False); "
                "assert dev.root.name == 'wield-dev'; "
                "assert dev.config.parent == dev.root == dev.secrets.parent == dev.workspace.parent == dev.run.parent; "
                "assert dev.documents == (Path(os.environ['WIELD_DOCUMENTS_DIR']).resolve() / 'wield-dev'); "
                "assert dev.exports == (dev.documents / 'exports')"
            )
            probe_env = _clean_user_app_env({"WIELD_DOCUMENTS_DIR": str(isolated_docs)})
            probe_res = _run_quiet(
                [str(install_dir / "app" / ".venv" / "Scripts" / "python.exe"), "-I", "-X", "utf8", "-c", path_probe],
                cwd=install_dir,
                env=probe_env,
                timeout=30.0,
            )
            if probe_res.returncode != 0:
                raise PackageError(
                    f"Installed unified path probe failed (rc={probe_res.returncode}): {probe_res.stderr.strip()[:300]}"
                )
            summary["checks"]["first_install_v1"] = "passed"
            summary["checks"]["installed_unified_paths_probe"] = "passed"

            # Step 2: Launch installed wield-dev-test.exe --background in tray (isolated WIELD_HOME & WIELD_MODELS_DIR)
            run_env = _clean_user_app_env(
                {
                    "WIELD_HOME": str(user_home),
                    "WIELD_MODELS_DIR": str(models_dir),
                }
            )
            tray_proc = subprocess.Popen(
                [str(install_dir / spec.exe_name), "--background"],
                cwd=str(install_dir),
                env=run_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=_SUBPROCESS_NO_WINDOW,
            )

            win_state_file = user_home / "run" / "runtime-window.json"
            inst_state_file = user_home / "run" / "running-instance.json"
            ready = _wait_until(
                lambda: win32_mutex_exists(spec.mutex_name) and win_state_file.is_file() and inst_state_file.is_file(),
                timeout_sec=25.0,
                poll_sec=0.2,
            )
            if not ready:
                raise PackageError(
                    f"wield-dev-test --background did not initialize tray/mutex within 25s (poll={tray_proc.poll()})"
                )
            win_state = json.loads(win_state_file.read_text(encoding="utf-8"))
            inst_state = json.loads(inst_state_file.read_text(encoding="utf-8"))
            if win_state.get("windowOpen") is not False:
                raise PackageError(f"Expected windowOpen=false in --background mode, got {win_state}")
            if inst_state.get("version") != v1 or inst_state.get("channel") != spec.channel:
                raise PackageError(f"Unexpected running-instance.json: {inst_state}")
            if not (user_home / "documents" / "exports").is_dir():
                raise PackageError("Expected documents/exports directory to be initialized by tray app")
            summary["checks"]["background_tray_v1"] = "passed"

            # Step 3: Delete Start Menu shortcut, then run v2 silent upgrade over LIVE running v1 instance!
            sm_shortcut.unlink()
            if sm_shortcut.exists():
                raise PackageError("Failed to delete Start Menu shortcut before v2 upgrade")

            cmd_v2 = build_nsis_silent_command(v2_setup, no_desktop=True)
            res_v2 = _run_quiet(cmd_v2, env=_clean_user_app_env(), timeout=DEFAULT_INSTALLER_TIMEOUT_SECONDS)
            if res_v2.returncode != 0:
                raise PackageError(f"v2 silent over-install failed with rc={res_v2.returncode}")

            # Verify v1 exited gracefully via --quit-for-update (never force-killed)
            exited_ok = _wait_until(lambda: tray_proc.poll() is not None, timeout_sec=10.0)
            if not exited_ok:
                raise PackageError("v1 tray process still running after v2 upgrade completed")
            if sm_shortcut.exists():
                raise PackageError("Silent over-install violated Start Menu discipline by recreating deleted shortcut!")

            reg_v2 = read_hkcu_uninstall_entry(spec)
            exe_v2 = read_exe_product_version(install_dir / spec.exe_name)
            if (
                not reg_v2
                or reg_v2.get("DisplayName") != spec.display_name
                or reg_v2.get("DisplayVersion") != v2
                or exe_v2 != v2
            ):
                raise PackageError(f"v2 registry/version double-check failed: reg={reg_v2}, exe={exe_v2}")
            cfg_lines_v2 = [line.strip() for line in pyvenv_cfg.read_text(encoding="utf-8").splitlines()]
            if expected_home not in cfg_lines_v2:
                raise PackageError("pyvenv.cfg home mismatch after v2 upgrade")
            summary["checks"]["silent_upgrade_v2_and_shortcut_preserved"] = "passed"

            # Step 4: Test foreign Uninstall.exe rejection -> exact exit code 7
            foreign_uninst = foreign_dir / "Uninstall.exe"
            foreign_uninst.write_bytes(b"FOREIGN-UNINSTALLER-SENTINEL")
            cmd_foreign = build_nsis_silent_command(v2_setup, install_dir=foreign_dir, no_desktop=True)
            res_foreign = _run_quiet(cmd_foreign, env=_clean_user_app_env(), timeout=120.0)
            if res_foreign.returncode != 7:
                raise PackageError(f"Expected exit code 7 for foreign Uninstall.exe, got {res_foreign.returncode}")
            if foreign_uninst.read_bytes() != b"FOREIGN-UNINSTALLER-SENTINEL":
                raise PackageError("Foreign Uninstall.exe was modified despite exit code 7")
            summary["checks"]["foreign_uninstaller_exit_7"] = "passed"

            # Step 5: Write app-data, user-documents & models sentinels, then run full Uninstall.exe /S
            user_sentinel = user_home / "config" / "sentinel.txt"
            user_sentinel.parent.mkdir(parents=True, exist_ok=True)
            user_sentinel.write_text("preserve-me-user-data\n", encoding="utf-8", newline="\n")
            docs_sentinel = user_home / "documents" / "exports" / "sentinel.srt"
            docs_sentinel.parent.mkdir(parents=True, exist_ok=True)
            docs_sentinel.write_text(
                "1\n00:00:00,000 --> 00:00:01,000\npreserve-documents\n", encoding="utf-8", newline="\n"
            )
            model_sentinel = models_dir / "sentinel.bin"
            model_sentinel.parent.mkdir(parents=True, exist_ok=True)
            model_sentinel.write_bytes(b"PRESERVE-MODELS-SENTINEL")

            uninst_exe = install_dir / "Uninstall.exe"
            if not uninst_exe.is_file():
                raise PackageError("Missing Uninstall.exe before uninstall rehearsal step")
            res_uninst = _run_quiet(f'"{uninst_exe}" /S', env=_clean_user_app_env(), timeout=120.0)
            if res_uninst.returncode != 0:
                raise PackageError(f"Uninstall.exe /S failed with rc={res_uninst.returncode}")

            cleaned = _wait_until(
                lambda: (
                    read_hkcu_uninstall_entry(spec) is None
                    and not (install_dir / spec.exe_name).exists()
                    and not (install_dir / "Uninstall.exe").exists()
                ),
                timeout_sec=30.0,
                poll_sec=0.2,
            )
            if not cleaned:
                raise PackageError("Uninstall.exe /S did not remove registry key and executable within 30s")
            if sm_shortcut.exists() or desk_shortcut.exists():
                raise PackageError("Shortcuts remained after full uninstall")
            if not user_sentinel.is_file() or user_sentinel.read_text(encoding="utf-8") != "preserve-me-user-data\n":
                raise PackageError("App data sentinel was damaged or removed during uninstall!")
            if not docs_sentinel.is_file() or "preserve-documents" not in docs_sentinel.read_text(encoding="utf-8"):
                raise PackageError("User documents sentinel was damaged or removed during uninstall!")
            if not model_sentinel.is_file() or model_sentinel.read_bytes() != b"PRESERVE-MODELS-SENTINEL":
                raise PackageError("Models directory sentinel was damaged or removed during uninstall!")
            summary["checks"]["full_uninstall_preserves_data_docs_and_models"] = "passed"

            # Step 6: Verify ZERO changes to real `wield` and `wield-dev` snapshots
            real_wield_after = snapshot_channel_state("wield")
            real_dev_after = snapshot_channel_state("wield-dev")
            if real_wield_after != real_wield_before:
                raise PackageError("Rehearsal modified real 'wield' release channel state!")
            if real_dev_after != real_dev_before:
                raise PackageError("Rehearsal modified real 'wield-dev' channel state!")
            summary["checks"]["real_channels_zero_impact"] = "passed"
            summary["status"] = "passed"
            summary["at"] = utc_now_iso()

            atomic_write_json(root / "artifacts" / "package" / "rehearsal.json", summary)
            return summary
        finally:
            if tray_proc is not None and tray_proc.poll() is None:
                # Request graceful exit first on error cleanup
                exe_candidate = install_dir / spec.exe_name
                if exe_candidate.is_file():
                    _run_quiet([str(exe_candidate), "--quit-for-update"], env=_clean_user_app_env(), timeout=15.0)
                _wait_until(lambda: tray_proc.poll() is not None, timeout_sec=10.0)
            # Ensure rehearsal uninstall entry & shortcuts never leak if an assertion failed mid-run
            leftover = read_hkcu_uninstall_entry(spec)
            if leftover and leftover.get("InstallLocation"):
                ldir = Path(str(leftover["InstallLocation"]))
                lun = ldir / "Uninstall.exe"
                if lun.is_file():
                    _run_quiet(f'"{lun}" /S _?={ldir}', env=_clean_user_app_env(), timeout=60.0)
            for lnk in (sm_shortcut, desk_shortcut):
                try:
                    lnk.unlink(missing_ok=True)
                except OSError:
                    pass


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--channel",
        choices=("wield", "wield-dev-test"),
        default="wield",
        help="Target lowercase channel identity (default: wield).",
    )
    parser.add_argument(
        "--version",
        type=str,
        default=None,
        help="Override package version string (default: VERSION for local releases).",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--install",
        action="store_true",
        help="Build `wield` installer and run automatic local installation.",
    )
    mode_group.add_argument(
        "--install-only",
        action="store_true",
        help="Install already-built `dist/wield/` without rebuilding.",
    )
    mode_group.add_argument(
        "--rehearsal",
        action="store_true",
        help="Run isolated `wield-dev-test` install/tray/upgrade/exit-7/uninstall rehearsal (AC-07).",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=REPO_ROOT,
        help="Repository root directory.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    root = args.root.resolve()

    try:
        if args.rehearsal:
            summary = run_rehearsal(root=root)
            print(
                f"package: rehearsal PASSED (v1={summary['v1']} {summary['v1_setup_mb']} MB -> "
                f"v2={summary['v2']} {summary['v2_setup_mb']} MB, "
                f"retained Qt binaries={summary['lgplv3_prune']['retained_binaries_checked']} "
                f"modified={summary['lgplv3_prune']['modified_retained_binaries']})"
            )
            return 0

        if args.install or args.install_only:
            if args.channel != "wield":
                print("package: --install / --install-only only supports channel 'wield'", file=sys.stderr)
                return 2
            # Respect env/CI skip BEFORE spending time building
            if (
                os.environ.get("WIELD_AUTO_INSTALL", "").strip() == "0"
                or os.environ.get("CI", "").strip().lower() == "true"
                or os.environ.get("GITHUB_ACTIONS", "").strip().lower() == "true"
            ):
                rc, receipt = run_local_install(
                    root=root,
                    setup_exe=None,
                    new_version=args.version or resolve_default_version(root, "wield"),
                )
                print(f"package: wield auto-install skipped ({receipt.reason})")
                return rc

            if args.install_only:
                found = find_built_dist_installer(root, "wield")
                setup_exe = found[0] if found else None
                ver = found[1] if found else (args.version or "")
            else:
                built = build_package(root=root, channel="wield", version=args.version)
                setup_exe = built.setup_exe
                ver = built.version

            if setup_exe is not None:
                metadata = json.loads((setup_exe.parent / "build.json").read_text(encoding="utf-8"))
                branch, _, dirty = collect_git_metadata(root)
                if (
                    branch != "main"
                    or dirty
                    or not metadata.get("commit")
                    or metadata["commit"] != collect_git_head_sha(root)
                    or metadata.get("version") != ver
                    or ver != resolve_default_version(root, "wield")
                    or metadata.get("sha256") != sha256_file(setup_exe)
                ):
                    raise PackageError("Rebuild WIELD from this clean main commit and VERSION")
            rc, receipt = run_local_install(root=root, setup_exe=setup_exe, new_version=ver)
            status = "installed" if receipt.installed else ("skipped" if receipt.skipped else "failed")
            print(
                f"package: wield {status} (version={receipt.newVersion}, "
                f"firstInstall={receipt.firstInstall}, relaunched={receipt.relaunched}, "
                f"inJob={receipt.inJob}, reason={receipt.reason or 'none'})"
            )
            if rc != 0 and receipt.error:
                print(f"package: {receipt.error}", file=sys.stderr)
            return rc

        built = build_package(root=root, channel=args.channel, version=args.version)
        print(
            f"package: built {built.channel} {built.version} -> "
            f"dist/{built.channel}/{built.setup_exe.name} ({built.setup_size_mb:.2f} MB)"
        )
        return 0
    except (PackageError, ValueError, fetch_nsis.FetchError, fetch_uv.FetchError) as exc:
        print(f"package: error: {sanitize_error_text(str(exc), repo_root=root)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
