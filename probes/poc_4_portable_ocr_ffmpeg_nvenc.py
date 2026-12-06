# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = [
#   "Pillow>=10.4",
#   "httpx>=0.28",
# ]
# ///
"""POC-4 verification probe for Wield (Issue #7).

Verifies four high-risk Windows packaging, runtime, OCR, and media assumptions:
- A: Portable `pyvenv.cfg` `<1ms` atomic self-heal after cross-drive migration to a path
     containing CJK characters, spaces, and square brackets, plus isolated `pythonw.exe -I`
     and `python.exe -I` execution under dirty `PYTHONPATH` contamination.
- B: Isolated `envs/ocr-cuda` created by `uv` (CUDA 12 / cuDNN 9 wheels, zero CPU
     `onnxruntime`), worker first-line `onnxruntime.preload_dlls()` + `RapidOCR` PP-OCRv5
     GPU inference on a synthetic CJK/English PNG with 0 Error 126 and 0 orphan processes.
- C: On-demand official static `ffmpeg.exe` / `ffprobe.exe` (cached in Git-ignored `.tools/`),
     1-frame `lavfi color` NVENC probe (`h264_nvenc`, `hevc_nvenc`, `av1_nvenc`), and
     `hevc_nvenc` ASS subtitle burn-in from a CJK/space/bracket path via `cwd` short ASCII
     `sub.ass` mount + managed `fonts.conf`.
- D: Thin-core uncompressed & Solid LZMA compressed size accounting (`<=115 MB`) using
     `python-build-standalone` CPython 3.12 + `uv.exe` + LGPLv3-compliant pruned
     `PySide6-Essentials` (SHA-256 verified zero modification to retained Qt DLLs) + core
     MVP-1 deps + Wield workspace packages, measured with both stdlib `tar.xz` (Solid LZMA)
     and pinned NSIS 3.13 `makensis.exe -WX` (`SetCompressor /SOLID lzma`).

Top-level imports are strictly Python 3.12 stdlib so unit tests can import the pure-Python
helpers offline on both Linux CI and Windows without Pillow, GPU, or FFmpeg.
"""

from __future__ import annotations

import argparse
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
import ctypes
from dataclasses import dataclass
import hashlib
import json
import lzma
import os
from pathlib import Path
import re
import shutil
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time
from typing import Any, Literal
import uuid
from xml.sax.saxutils import escape as xml_escape
import zipfile

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_FFMPEG_CACHE_DIR = REPO_ROOT / ".tools" / "poc4-ffmpeg"
DEFAULT_OCR_MODEL_CACHE_DIR = REPO_ROOT / ".tools" / "poc4-ocr-models"
DEFAULT_NSIS_MAKENSIS = REPO_ROOT / ".tools" / "nsis-3.13" / "makensis.exe"

PYVENV_KV_RE = re.compile(r"^([A-Za-z0-9_.-]+)\s*=\s*(.*)$")
SAFE_FFMPEG_REL_RE = re.compile(r"^[A-Za-z0-9._-]+$")

# Official FFmpeg Windows static build URLs (direct official sources only; DEC-019).
OFFICIAL_FFMPEG_URLS: tuple[tuple[str, str], ...] = (
    ("gyan.dev", "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"),
    ("BtbN", "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-n8.1-latest-win64-gpl-8.1.zip"),
)

# Pinned CUDA 12 / cuDNN 9 isolated OCR environment spec (avoids onnxruntime-gpu>=1.27 CUDA 13 shift
# and strictly excludes CPU `onnxruntime` to prevent namespace clobbering, OSS-004).
OCR_CUDA_PACKAGES: tuple[str, ...] = (
    "rapidocr>=3.0",
    "onnxruntime-gpu[cuda,cudnn]==1.26.0",
    "nvidia-cublas-cu12~=12.0",
)

# MVP-1 thin-core runtime dependencies matching architecture.md §7.1 budget.
THIN_CORE_RUNTIME_DEPS: tuple[str, ...] = (
    "PySide6-Essentials>=6.8.3",
    "fastapi>=0.115",
    "uvicorn>=0.32",
    "httpx>=0.28",
    "pydantic>=2.10",
    "platformdirs>=4.3",
    "markdown-it-py>=3.0",
    "Pygments>=2.18",
    "tomlkit>=0.13",
    "keyring>=25.0",
    "cryptography>=44.0",
    "mss>=10.0",
    "comtypes>=1.4",
    "psutil>=6.1",
    "filelock>=3.16",
    "watchfiles>=1.0",
)

# Unused independent Qt6 modules/directories safely removable from PySide6-Essentials
# while keeping all retained Qt DLLs byte-for-byte unmodified under standard site-packages (LGPLv3).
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


@dataclass(frozen=True, slots=True)
class HealResult:
    """Result of atomic `pyvenv.cfg` self-healing."""

    pyvenv_cfg: str
    old_home: str | None
    new_home: str
    changed: bool
    elapsed_ms: float
    preserved_keys: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class StagedSubtitleMount:
    """Isolated short-ASCII working directory staging an ASS/SRT subtitle for FFmpeg."""

    work_dir: Path
    subtitle_rel: str
    fonts_rel: str | None
    mount_mode: Literal["hardlink", "copy"]
    font_count: int


@dataclass(frozen=True, slots=True)
class PruneSummary:
    """LGPLv3-compliant PySide6-Essentials pruning audit summary."""

    before_bytes: int
    after_bytes: int
    saved_bytes: int
    removed_files: int
    removed_dirs: int
    retained_binaries_checked: int
    modified_retained_binaries: int


# ---------------------------------------------------------------------------
# Pure-Python helpers (OS-independent, unit-tested without GPU/network/FFmpeg)
# ---------------------------------------------------------------------------


def parse_pyvenv_cfg(text: str) -> dict[str, str]:
    """Parse key-value pairs from a `pyvenv.cfg` document preserving order."""
    parsed: dict[str, str] = {}
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = PYVENV_KV_RE.match(stripped)
        if match:
            parsed[match.group(1)] = match.group(2).strip()
    return parsed


def _paths_equivalent(left: str, right: str) -> bool:
    """Compare two path strings cleanly (case-insensitive for Windows drive paths)."""
    left_clean = left.strip().rstrip("\\/")
    right_clean = right.strip().rstrip("\\/")
    if len(left_clean) >= 2 and left_clean[1] == ":" and len(right_clean) >= 2 and right_clean[1] == ":":
        return left_clean.replace("/", "\\").lower() == right_clean.replace("/", "\\").lower()
    return left_clean == right_clean


def build_healed_pyvenv_cfg(
    original_text: str,
    runtime_python_dir: Path | str,
    *,
    executable: Path | str | None = None,
) -> tuple[str, bool, str | None]:
    """Compute healed `pyvenv.cfg` text with updated `home` while preserving all other lines.

    Returns `(new_text, changed, old_home)`.
    """
    target_home = str(runtime_python_dir).rstrip("\\/")
    target_exec = str(executable) if executable is not None else None
    normalized = original_text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    if lines and lines[-1] == "":
        lines = lines[:-1]

    old_home: str | None = None
    found_home = False
    changed = False
    out_lines: list[str] = []

    for line in lines:
        match = PYVENV_KV_RE.match(line.strip())
        if not match:
            out_lines.append(line)
            continue
        key, val = match.group(1), match.group(2).strip()
        key_lower = key.lower()
        if key_lower == "home":
            old_home = val
            found_home = True
            if _paths_equivalent(val, target_home):
                out_lines.append(line)
            else:
                out_lines.append(f"home = {target_home}")
                changed = True
        elif key_lower in {"base-prefix", "base-exec-prefix"}:
            if _paths_equivalent(val, target_home):
                out_lines.append(line)
            else:
                out_lines.append(f"{key} = {target_home}")
                changed = True
        elif target_exec is not None and key_lower in {"executable", "base-executable"}:
            if _paths_equivalent(val, target_exec):
                out_lines.append(line)
            else:
                out_lines.append(f"{key} = {target_exec}")
                changed = True
        else:
            out_lines.append(line)

    if not found_home:
        out_lines.insert(0, f"home = {target_home}")
        changed = True

    new_text = "\n".join(out_lines) + "\n"
    if not changed and original_text != new_text and "\r\n" in original_text:
        # Preserve byte-exact idempotence when home already matches; avoid unnecessary rewrite.
        return original_text, False, old_home
    return new_text, changed, old_home


def heal_pyvenv_cfg(
    pyvenv_cfg_path: Path,
    runtime_python_dir: Path | str,
    *,
    executable: Path | str | None = None,
    fsync: bool = False,
) -> HealResult:
    """Atomically self-heal `pyvenv.cfg` so `home` points to `runtime_python_dir`.

    Uses same-directory temp file + `flush()` + `os.replace()` (atomic rename on NTFS/POSIX).
    `fsync` defaults to `False` because `pyvenv.cfg` is a deterministic launcher-derived file
    revalidated on every boot, keeping migration rewrite latency `<1ms` on Windows NTFS.
    """
    t0 = time.perf_counter_ns()
    original = pyvenv_cfg_path.read_text(encoding="utf-8")
    new_text, changed, old_home = build_healed_pyvenv_cfg(
        original,
        runtime_python_dir,
        executable=executable,
    )
    if changed:
        tmp_path = pyvenv_cfg_path.with_name(f".{pyvenv_cfg_path.name}.{uuid.uuid4().hex}.tmp")
        try:
            with tmp_path.open("w", encoding="utf-8", newline="\n") as handle:
                handle.write(new_text)
                handle.flush()
                if fsync:
                    os.fsync(handle.fileno())
            os.replace(tmp_path, pyvenv_cfg_path)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
    elapsed_ms = (time.perf_counter_ns() - t0) / 1_000_000.0
    preserved_keys = tuple(k for k in parse_pyvenv_cfg(new_text) if k.lower() != "home")
    return HealResult(
        pyvenv_cfg=pyvenv_cfg_path.name,
        old_home=old_home,
        new_home=str(runtime_python_dir).rstrip("\\/"),
        changed=changed,
        elapsed_ms=round(elapsed_ms, 4),
        preserved_keys=preserved_keys,
    )


def generate_fonts_conf(
    system_fonts_dir: str,
    user_fonts_dir: str,
    cache_dir: str,
    extra_font_dirs: Sequence[str] = (),
) -> str:
    """Generate a managed Fontconfig XML covering system, user, and extra font directories."""
    raw_dirs = [system_fonts_dir, user_fonts_dir, *extra_font_dirs]
    unique_dirs: list[str] = []
    seen: set[str] = set()
    for raw in raw_dirs:
        cleaned = raw.strip()
        if not cleaned:
            continue
        norm_key = cleaned.replace("/", "\\").lower()
        if norm_key not in seen:
            seen.add(norm_key)
            unique_dirs.append(cleaned)

    cache_clean = cache_dir.strip()
    if not unique_dirs:
        raise ValueError("generate_fonts_conf requires at least one non-empty font directory.")
    if not cache_clean:
        raise ValueError("generate_fonts_conf requires a non-empty cache_dir.")

    lines = [
        '<?xml version="1.0"?>',
        '<!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">',
        "<fontconfig>",
    ]
    for directory in unique_dirs:
        lines.append(f"  <dir>{xml_escape(directory)}</dir>")
    lines.append(f"  <cachedir>{xml_escape(cache_clean)}</cachedir>")
    lines.append("  <config>")
    lines.append("    <rescan>")
    lines.append("      <int>30</int>")
    lines.append("    </rescan>")
    lines.append("  </config>")
    lines.append("</fontconfig>")
    return "\n".join(lines) + "\n"


def validate_safe_ffmpeg_rel_token(token: str, *, label: str) -> str:
    """Ensure a relative filename/dir token for FFmpeg `-vf subtitles=...` is pure safe ASCII."""
    if not token or token in {".", ".."} or ".." in token or not SAFE_FFMPEG_REL_RE.fullmatch(token):
        raise ValueError(
            f"Unsafe FFmpeg filter {label} token {token!r}; must be pure ASCII matching [A-Za-z0-9._-]+ without '..'."
        )
    return token


def build_nvenc_probe_command(
    ffmpeg_exe: str | Path,
    encoder: str,
    *,
    pix_fmt: str | None = None,
) -> list[str]:
    """Build a 1-frame `lavfi color` hardware encoder probe command (never trust `-encoders` alone)."""
    if not encoder or not SAFE_FFMPEG_REL_RE.fullmatch(encoder):
        raise ValueError(f"Invalid FFmpeg encoder name: {encoder!r}")
    cmd = [
        str(ffmpeg_exe),
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "lavfi",
        "-i",
        "color=c=black:s=256x256:d=0.1",
        "-frames:v",
        "1",
        "-c:v",
        encoder,
    ]
    if pix_fmt:
        cmd.extend(["-pix_fmt", pix_fmt])
    cmd.extend(["-f", "null", "-"])
    return cmd


def build_nvenc_ass_command(
    ffmpeg_exe: str | Path,
    input_video: str | Path,
    output_video: str | Path,
    *,
    encoder: str = "hevc_nvenc",
    cq: int = 23,
    preset: str = "p5",
    subtitle_rel: str = "sub.ass",
    fonts_rel: str | None = None,
    audio_codec: str = "aac",
    audio_bitrate: str = "128k",
) -> list[str]:
    """Build an FFmpeg NVENC ASS burn-in command adhering to Wield's golden flags and short-ASCII mount."""
    if encoder not in {"h264_nvenc", "hevc_nvenc", "av1_nvenc"}:
        raise ValueError(f"Unsupported NVENC encoder: {encoder!r}")
    max_cq = 63 if encoder == "av1_nvenc" else 51
    if not (0 <= cq <= max_cq):
        raise ValueError(f"CQ value {cq} out of valid range 0..{max_cq} for {encoder}")

    safe_sub = validate_safe_ffmpeg_rel_token(subtitle_rel, label="subtitle")
    vf = f"subtitles={safe_sub}"
    if fonts_rel is not None:
        safe_fonts = validate_safe_ffmpeg_rel_token(fonts_rel, label="fontsdir")
        vf = f"{vf}:fontsdir={safe_fonts}"

    cmd = [
        str(ffmpeg_exe),
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        str(input_video),
        "-vf",
        vf,
        "-c:v",
        encoder,
        "-rc",
        "vbr",
        "-cq",
        str(cq),
        "-b:v",
        "0",
        "-preset",
        preset,
        "-pix_fmt",
        "yuv420p",
    ]
    if encoder == "hevc_nvenc":
        cmd.extend(["-tag:v", "hvc1"])
    cmd.extend(
        [
            "-c:a",
            audio_codec,
            "-b:a",
            audio_bitrate,
            "-movflags",
            "+faststart",
            str(output_video),
        ]
    )
    return cmd


@contextmanager
def staged_ass_mount(
    subtitle_path: Path,
    *,
    font_files: Sequence[Path] = (),
    base_temp_dir: Path | None = None,
    subtitle_rel: str = "sub.ass",
    fonts_rel: str = "fonts",
) -> Iterator[StagedSubtitleMount]:
    """Mount an arbitrarily named ASS/SRT file into a clean short-ASCII temp `cwd` and always clean up."""
    safe_sub = validate_safe_ffmpeg_rel_token(subtitle_rel, label="subtitle")
    safe_fonts = validate_safe_ffmpeg_rel_token(fonts_rel, label="fontsdir")
    src = Path(subtitle_path)
    if not src.is_file():
        raise FileNotFoundError(f"Subtitle file does not exist: {src}")

    if base_temp_dir is not None:
        base_temp_dir.mkdir(parents=True, exist_ok=True)
        work_dir = Path(tempfile.mkdtemp(prefix="wield-ass-", dir=str(base_temp_dir)))
    else:
        work_dir = Path(tempfile.mkdtemp(prefix="wield-ass-"))

    try:
        staged_sub = work_dir / safe_sub
        mount_mode: Literal["hardlink", "copy"]
        try:
            os.link(src, staged_sub)
            mount_mode = "hardlink"
        except OSError:
            shutil.copy2(src, staged_sub)
            mount_mode = "copy"

        effective_fonts_rel: str | None = None
        font_count = 0
        if font_files:
            fonts_dir = work_dir / safe_fonts
            fonts_dir.mkdir(parents=True, exist_ok=True)
            for idx, font_path in enumerate(font_files):
                fp = Path(font_path)
                if not fp.is_file():
                    raise FileNotFoundError(f"Font file does not exist: {fp}")
                suffix = fp.suffix.lower() if fp.suffix else ".ttf"
                dst_font = fonts_dir / f"font_{idx:02d}{suffix}"
                shutil.copy2(fp, dst_font)
                font_count += 1
            effective_fonts_rel = safe_fonts

        yield StagedSubtitleMount(
            work_dir=work_dir,
            subtitle_rel=safe_sub,
            fonts_rel=effective_fonts_rel,
            mount_mode=mount_mode,
            font_count=font_count,
        )
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _dir_bytes(root: Path) -> int:
    if not root.exists():
        return 0
    if root.is_file():
        return root.stat().st_size
    return sum(p.stat().st_size for p in root.rglob("*") if p.is_file())


def prune_pyside6_essentials_lgpl_safe(site_packages: Path) -> PruneSummary:
    """Prune unused independent Qt modules & non-zh/en translations without modifying retained DLLs."""
    pyside_dir = site_packages / "PySide6"
    shiboken_dir = site_packages / "shiboken6"
    if not pyside_dir.is_dir():
        raise FileNotFoundError(f"PySide6 directory not found under {site_packages}")

    before_bytes = _dir_bytes(pyside_dir) + _dir_bytes(shiboken_dir)
    before_hashes: dict[Path, str] = {}
    for base in (pyside_dir, shiboken_dir):
        if not base.is_dir():
            continue
        for item in base.rglob("*"):
            if item.is_file() and item.suffix.lower() in {".dll", ".pyd"}:
                before_hashes[item] = _sha256_file(item)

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
                if before_hashes.get(item) != _sha256_file(item):
                    modified_retained += 1

    after_bytes = _dir_bytes(pyside_dir) + _dir_bytes(shiboken_dir)
    return PruneSummary(
        before_bytes=before_bytes,
        after_bytes=after_bytes,
        saved_bytes=before_bytes - after_bytes,
        removed_files=removed_files,
        removed_dirs=removed_dirs,
        retained_binaries_checked=retained_checked,
        modified_retained_binaries=modified_retained,
    )


# ---------------------------------------------------------------------------
# Subprocess & Windows runtime helpers
# ---------------------------------------------------------------------------


def _run_quiet(
    cmd: Sequence[str],
    *,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    return subprocess.run(
        list(cmd),
        cwd=str(cwd) if cwd is not None else None,
        env=dict(env) if env is not None else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        creationflags=creationflags,
        timeout=timeout,
        check=False,
    )


def _find_uv_exe() -> Path:
    found = shutil.which("uv")
    if not found:
        raise RuntimeError("uv executable not found on PATH.")
    return Path(found).resolve()


def _find_standalone_python_312_dir(uv_exe: Path) -> Path:
    res = _run_quiet([str(uv_exe), "python", "list", "--managed-python", "--only-installed", "--output-format", "json"])
    if res.returncode != 0:
        raise RuntimeError(f"uv python list failed: {res.stderr.strip()}")
    entries = json.loads(res.stdout)
    for entry in entries:
        ver = str(entry.get("version", ""))
        raw_path = entry.get("path")
        if not ver.startswith("3.12.") or not isinstance(raw_path, str):
            continue
        py_dir = Path(raw_path).resolve().parent
        if (py_dir / "Lib").is_dir() and (py_dir / "pythonw.exe").is_file() and (py_dir / "python312.dll").is_file():
            return py_dir
    raise RuntimeError("Could not locate a uv-managed python-build-standalone CPython 3.12 directory.")


def _find_alternate_fixed_drive(exclude_drive: str) -> str | None:
    """Find a writable Windows fixed drive letter distinct from `exclude_drive`."""
    if sys.platform != "win32":
        return None
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    mask = int(kernel32.GetLogicalDrives())
    exclude_upper = exclude_drive.rstrip(":").upper()
    drive_fixed = 3
    for idx in range(26):
        if not (mask & (1 << idx)):
            continue
        letter = chr(ord("A") + idx)
        if letter == exclude_upper:
            continue
        root = f"{letter}:\\"
        if int(kernel32.GetDriveTypeW(root)) != drive_fixed:
            continue
        probe = Path(root) / f".wield-poc4-write-probe-{uuid.uuid4().hex[:8]}"
        try:
            probe.mkdir(exist_ok=False)
            probe.rmdir()
            return letter
        except OSError:
            continue
    return None


def _pid_is_alive_windows(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    process_query_limited_info = 0x1000
    still_active = 259
    handle = kernel32.OpenProcess(process_query_limited_info, False, int(pid))
    if not handle:
        return False
    try:
        exit_code = ctypes.c_ulong(0)
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return False
        return exit_code.value == still_active
    finally:
        kernel32.CloseHandle(handle)


def _find_cjk_ttf_font() -> Path | None:
    system_root = os.environ.get("SystemRoot", "")
    if not system_root:
        return None
    fonts_dir = Path(system_root) / "Fonts"
    for candidate in ("msyh.ttc", "msyhbd.ttc", "simhei.ttf", "simsun.ttc", "Deng.ttf"):
        p = fonts_dir / candidate
        if p.is_file():
            return p
    return None


# ---------------------------------------------------------------------------
# Verification A: Portable cross-drive migration + <1ms pyvenv.cfg self-heal + pythonw -I
# ---------------------------------------------------------------------------


def run_verification_a(uv_exe: Path, standalone_py_dir: Path) -> dict[str, Any]:
    """Run live cross-drive portable migration, `<1ms` pyvenv.cfg self-heal, and `pythonw.exe -I` test."""
    src_root = Path(tempfile.mkdtemp(prefix="wield-poc4-a-src-"))
    source_drive = src_root.drive.rstrip(":").upper()
    target_drive = _find_alternate_fixed_drive(source_drive)
    if target_drive is None:
        shutil.rmtree(src_root, ignore_errors=True)
        return {
            "status": "not-run",
            "reason": "no second writable fixed drive available for cross-drive migration",
        }

    target_leaf = f"wield-poc4-测试 路径 [Wield]-{uuid.uuid4().hex[:6]}"
    dst_root = Path(f"{target_drive}:\\") / target_leaf

    try:
        # 1. Construct portable tree on source drive.
        src_portable = src_root / "portable"
        src_runtime = src_portable / "runtime" / "python"
        shutil.copytree(standalone_py_dir, src_runtime)
        (src_portable / ".wield-portable").write_text("", encoding="utf-8", newline="\n")

        src_venv = src_portable / "app" / ".venv"
        venv_res = _run_quiet(
            [str(uv_exe), "venv", "--no-project", "--python", str(src_runtime / "python.exe"), str(src_venv)],
            timeout=60,
        )
        if venv_res.returncode != 0:
            raise RuntimeError(f"uv venv failed: {venv_res.stderr}")

        # Install a tiny pure-Python sentinel package inside app/.venv.
        sentinel_pkg = src_venv / "Lib" / "site-packages" / "wield_poc4_sentinel"
        sentinel_pkg.mkdir(parents=True, exist_ok=True)
        (sentinel_pkg / "__init__.py").write_text(
            'ORIGIN = "portable_app_venv"\nTOKEN = 4042\n',
            encoding="utf-8",
            newline="\n",
        )

        # 2. Migrate entire portable tree to another drive with CJK, spaces, and square brackets,
        #    then delete the original source tree so old `home` literally no longer exists.
        dst_portable = dst_root / "portable"
        shutil.copytree(src_portable, dst_portable)
        shutil.rmtree(src_root)

        dst_runtime = dst_portable / "runtime" / "python"
        dst_venv = dst_portable / "app" / ".venv"
        dst_pyvenv_cfg = dst_venv / "pyvenv.cfg"
        dst_python_exe = dst_venv / "Scripts" / "python.exe"
        dst_pythonw_exe = dst_venv / "Scripts" / "pythonw.exe"

        # 3. Pre-heal negative control: launching migrated venv must fail before self-heal.
        pre_heal = _run_quiet([str(dst_python_exe), "-I", "-c", "import sys; print(sys.prefix)"], timeout=30)
        pre_heal_broken = pre_heal.returncode != 0

        # 4. Atomic `<1ms` self-heal + idempotent second pass + 25-iteration benchmark.
        heal_first = heal_pyvenv_cfg(dst_pyvenv_cfg, dst_runtime, fsync=False)
        heal_noop = heal_pyvenv_cfg(dst_pyvenv_cfg, dst_runtime, fsync=False)

        scratch_cfg = dst_root / "bench_pyvenv.cfg"
        scratch_cfg.write_text(dst_pyvenv_cfg.read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
        bench_no_fsync: list[float] = []
        bench_fsync: list[float] = []
        for idx in range(25):
            r1 = heal_pyvenv_cfg(scratch_cfg, dst_runtime / f"iter_{idx}", fsync=False)
            bench_no_fsync.append(r1.elapsed_ms)
        for idx in range(10):
            r2 = heal_pyvenv_cfg(scratch_cfg, dst_runtime / f"fsync_{idx}", fsync=True)
            bench_fsync.append(r2.elapsed_ms)
        scratch_cfg.unlink(missing_ok=True)

        # 5. Contaminated environment with dirty PYTHONPATH & fake VIRTUAL_ENV.
        dirty_dir = dst_root / "dirty_pythonpath"
        dirty_dir.mkdir(parents=True, exist_ok=True)
        (dirty_dir / "wield_poc4_sentinel.py").write_text(
            'ORIGIN = "DIRTY_HOST_PYTHONPATH"\nTOKEN = -1\n',
            encoding="utf-8",
            newline="\n",
        )
        (dirty_dir / "host_poison_only.py").write_text("POISON = True\n", encoding="utf-8", newline="\n")

        probe_script = dst_root / "isolated_probe.py"
        probe_script.write_text(
            "\n".join(
                [
                    "import json, locale, os, sys",
                    "from pathlib import Path",
                    "import wield_poc4_sentinel",
                    "poison_blocked = False",
                    "try:",
                    "    import host_poison_only  # noqa: F401",
                    "except ModuleNotFoundError:",
                    "    poison_blocked = True",
                    "dirty_norm = os.path.normcase(os.path.abspath(sys.argv[2]))",
                    "dirty_in_sys_path = any(",
                    "    os.path.normcase(os.path.abspath(p)) == dirty_norm for p in sys.path if p",
                    ")",
                    "payload = {",
                    "    'isolated_flag': int(sys.flags.isolated),",
                    "    'no_user_site_flag': int(sys.flags.no_user_site),",
                    "    'utf8_mode_flag': int(sys.flags.utf8_mode),",
                    "    'preferred_encoding': locale.getpreferredencoding(False),",
                    "    'sentinel_origin': wield_poc4_sentinel.ORIGIN,",
                    "    'sentinel_token': wield_poc4_sentinel.TOKEN,",
                    "    'poison_blocked': poison_blocked,",
                    "    'dirty_in_sys_path': dirty_in_sys_path,",
                    "    'prefix_matches_venv': (",
                    "        Path(sys.prefix).resolve() == Path(sys.argv[3]).resolve()",
                    "    ),",
                    "    'base_prefix_matches_runtime': (",
                    "        Path(sys.base_prefix).resolve() == Path(sys.argv[4]).resolve()",
                    "    ),",
                    "}",
                    "Path(sys.argv[1]).write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')",
                ]
            )
            + "\n",
            encoding="utf-8",
            newline="\n",
        )

        dirty_env = dict(os.environ)
        dirty_env["PYTHONPATH"] = str(dirty_dir)
        dirty_env["VIRTUAL_ENV"] = str(dst_root / "fake_unrelated_venv")
        dirty_env["PYTHONNOUSERSITE"] = "1"
        dirty_env["PYTHONUTF8"] = "1"
        dirty_env["WIELD_QUIET"] = "1"

        launch_checks: dict[str, Any] = {}
        cases = (
            ("pythonw_isolated", [str(dst_pythonw_exe), "-I"]),
            ("pythonw_isolated_utf8", [str(dst_pythonw_exe), "-I", "-X", "utf8"]),
            ("python_isolated_utf8", [str(dst_python_exe), "-I", "-X", "utf8"]),
        )
        for name, launcher in cases:
            out_json = dst_root / f"result_{name}.json"
            proc = _run_quiet(
                [*launcher, str(probe_script), str(out_json), str(dirty_dir), str(dst_venv), str(dst_runtime)],
                cwd=dst_portable,
                env=dirty_env,
                timeout=30,
            )
            if proc.returncode != 0 or not out_json.is_file():
                launch_checks[name] = {
                    "returncode": proc.returncode,
                    "ok": False,
                    "stderr": proc.stderr.strip()[:300],
                }
            else:
                data = json.loads(out_json.read_text(encoding="utf-8"))
                ok = (
                    data["isolated_flag"] == 1
                    and data["no_user_site_flag"] == 1
                    and data["sentinel_origin"] == "portable_app_venv"
                    and data["sentinel_token"] == 4042
                    and data["poison_blocked"] is True
                    and data["dirty_in_sys_path"] is False
                    and data["prefix_matches_venv"] is True
                    and data["base_prefix_matches_runtime"] is True
                )
                if name.endswith("_utf8"):
                    ok = ok and data["utf8_mode_flag"] == 1
                data["returncode"] = proc.returncode
                data["ok"] = ok
                launch_checks[name] = data

        sorted_no_fsync = sorted(bench_no_fsync)
        p95_idx = min(len(sorted_no_fsync) - 1, int(len(sorted_no_fsync) * 0.95))
        median_ms = round(statistics.median(bench_no_fsync), 4)
        p95_ms = round(sorted_no_fsync[p95_idx], 4)
        fsync_median_ms = round(statistics.median(bench_fsync), 4)

        passed = (
            source_drive != target_drive
            and pre_heal_broken
            and heal_first.changed
            and not heal_noop.changed
            and heal_first.elapsed_ms < 1.0
            and median_ms < 1.0
            and all(item.get("ok") is True for item in launch_checks.values())
        )
        return {
            "status": "passed" if passed else "failed",
            "source_drive": source_drive,
            "target_drive": target_drive,
            "cross_drive_verified": source_drive != target_drive,
            "target_path_has_cjk_space_brackets": True,
            "pre_heal_broken_as_expected": pre_heal_broken,
            "migration_heal_ms": heal_first.elapsed_ms,
            "idempotent_noop_ms": heal_noop.elapsed_ms,
            "preserved_keys": list(heal_first.preserved_keys),
            "benchmark_atomic_replace_ms": {
                "iterations": len(bench_no_fsync),
                "min_ms": round(sorted_no_fsync[0], 4),
                "median_ms": median_ms,
                "p95_ms": p95_ms,
                "max_ms": round(sorted_no_fsync[-1], 4),
            },
            "benchmark_fsync_reference_median_ms": fsync_median_ms,
            "redline_under_1ms_met": heal_first.elapsed_ms < 1.0 and median_ms < 1.0,
            "launches": launch_checks,
        }
    finally:
        shutil.rmtree(src_root, ignore_errors=True)
        shutil.rmtree(dst_root, ignore_errors=True)


# ---------------------------------------------------------------------------
# Verification B: Isolated envs/ocr-cuda + preload_dlls() + RapidOCR PP-OCRv5 GPU
# ---------------------------------------------------------------------------


def _generate_synthetic_ocr_png(output_path: Path) -> tuple[list[str], str]:
    """Generate a clean synthetic CJK + English PNG test image via Pillow (zero private data)."""
    from PIL import Image, ImageDraw, ImageFont

    lines = [
        "Wield 本地效率坞 2026",
        "CUDA OCR GPU Test",
        "中英混合离线识别 12345",
    ]
    img = Image.new("RGB", (1120, 360), color=(255, 255, 255))
    draw = ImageDraw.Draw(img)
    font_path = _find_cjk_ttf_font()
    if font_path is not None:
        font = ImageFont.truetype(str(font_path), 48)
        font_used = font_path.name
    else:
        font = ImageFont.load_default()
        font_used = "PIL_default"

    y = 44
    for text in lines:
        draw.text((48, y), text, fill=(18, 22, 28), font=font)
        y += 102
    img.save(output_path, format="PNG")
    return lines, font_used


def run_verification_b(
    uv_exe: Path,
    standalone_py_dir: Path,
    ocr_model_cache_dir: Path,
) -> dict[str, Any]:
    """Build isolated `envs/ocr-cuda` and verify RapidOCR PP-OCRv5 GPU inference with 0 Error 126."""
    work_root = Path(tempfile.mkdtemp(prefix="wield-poc4-b-ocr-"))
    ocr_model_cache_dir.mkdir(parents=True, exist_ok=True)
    try:
        env_dir = work_root / "envs" / "ocr-cuda"
        t_env0 = time.perf_counter()
        venv_res = _run_quiet(
            [str(uv_exe), "venv", "--no-project", "--python", str(standalone_py_dir / "python.exe"), str(env_dir)],
            timeout=60,
        )
        if venv_res.returncode != 0:
            raise RuntimeError(f"uv venv for ocr-cuda failed: {venv_res.stderr}")

        env_py = env_dir / "Scripts" / "python.exe"
        install_res = _run_quiet(
            [str(uv_exe), "pip", "install", "--python", str(env_py), "--no-progress", *OCR_CUDA_PACKAGES],
            timeout=900,
        )
        if install_res.returncode != 0:
            raise RuntimeError(f"uv pip install for ocr-cuda failed: {install_res.stderr}")
        env_setup_sec = round(time.perf_counter() - t_env0, 2)

        # Audit installed packages: onnxruntime-gpu must be present; CPU onnxruntime must be absent.
        list_res = _run_quiet([str(uv_exe), "pip", "list", "--python", str(env_py), "--format", "json"], timeout=60)
        if list_res.returncode != 0:
            raise RuntimeError(f"uv pip list failed: {list_res.stderr}")
        installed_pkgs = {pkg["name"].lower(): pkg["version"] for pkg in json.loads(list_res.stdout)}
        has_ort_gpu = "onnxruntime-gpu" in installed_pkgs
        cpu_ort_absent = "onnxruntime" not in installed_pkgs
        cuda_wheels = {k: v for k, v in sorted(installed_pkgs.items()) if k.startswith("nvidia-")}

        # Generate synthetic CJK/English PNG.
        test_png = work_root / "synthetic_ocr_test.png"
        expected_lines, font_used = _generate_synthetic_ocr_png(test_png)

        # Worker script: registers isolated pip `nvidia/*/bin` dirs (needed for cuDNN 9.29
        # lazy sublibraries like `cudnn_engines_tensor_ir64_9.dll`), calls `onnxruntime.preload_dlls()`,
        # and verifies genuine CUDAExecutionProvider activation across all RapidOCR PP-OCRv5 stages.
        worker_script = work_root / "ocr_worker.py"
        worker_out = work_root / "worker_result.json"
        worker_script.write_text(
            "\n".join(
                [
                    "import importlib.metadata, json, os, sys, time",
                    "from pathlib import Path",
                    "t_preload0 = time.perf_counter_ns()",
                    "site_nvidia = Path(sys.prefix) / 'Lib' / 'site-packages' / 'nvidia'",
                    "nvidia_bins = sorted(p for p in site_nvidia.glob('*/bin') if p.is_dir())",
                    "bin_strs = [str(p) for p in nvidia_bins]",
                    "if bin_strs:",
                    "    os.environ['PATH'] = os.pathsep.join(bin_strs + [os.environ.get('PATH', '')])",
                    "    for b in bin_strs:",
                    "        os.add_dll_directory(b)",
                    "import onnxruntime as ort",
                    "ort.preload_dlls()",
                    "preload_ms = (time.perf_counter_ns() - t_preload0) / 1e6",
                    "avail_providers = list(ort.get_available_providers())",
                    "from rapidocr import EngineType, ModelType, OCRVersion, RapidOCR",
                    "t_init0 = time.perf_counter_ns()",
                    "engine = RapidOCR(",
                    "    params={",
                    "        'Global.log_level': 'error',",
                    "        'Global.model_root_dir': sys.argv[2],",
                    "        'EngineConfig.onnxruntime.use_cuda': True,",
                    "        'EngineConfig.onnxruntime.cuda_ep_cfg.device_id': 0,",
                    "        'EngineConfig.onnxruntime.cuda_ep_cfg.arena_extend_strategy': 'kSameAsRequested',",
                    "        'Det.engine_type': EngineType.ONNXRUNTIME,",
                    "        'Det.ocr_version': OCRVersion.PPOCRV5,",
                    "        'Det.model_type': ModelType.MOBILE,",
                    "        'Rec.engine_type': EngineType.ONNXRUNTIME,",
                    "        'Rec.ocr_version': OCRVersion.PPOCRV5,",
                    "        'Rec.model_type': ModelType.MOBILE,",
                    "        'Cls.engine_type': EngineType.ONNXRUNTIME,",
                    "        'Cls.ocr_version': OCRVersion.PPOCRV4,",
                    "        'Cls.model_type': ModelType.MOBILE,",
                    "    }",
                    ")",
                    "init_ms = (time.perf_counter_ns() - t_init0) / 1e6",
                    "t_cold0 = time.perf_counter_ns()",
                    "res_cold = engine(sys.argv[1])",
                    "cold_ms = (time.perf_counter_ns() - t_cold0) / 1e6",
                    "t_warm0 = time.perf_counter_ns()",
                    "res_warm = engine(sys.argv[1])",
                    "warm_ms = (time.perf_counter_ns() - t_warm0) / 1e6",
                    "def _session_providers(stage):",
                    "    if stage is None:",
                    "        return []",
                    "    sess_wrap = getattr(stage, 'session', None)",
                    "    inner = getattr(sess_wrap, 'session', None)",
                    "    return list(inner.get_providers()) if inner is not None else []",
                    "active_providers = {",
                    "    'det': _session_providers(getattr(engine, 'text_det', None)),",
                    "    'cls': _session_providers(getattr(engine, 'text_cls', None)),",
                    "    'rec': _session_providers(getattr(engine, 'text_rec', None)),",
                    "}",
                    "txts = list(res_warm.txts) if getattr(res_warm, 'txts', None) else []",
                    "scores = [round(float(s), 4) for s in (getattr(res_warm, 'scores', None) or [])]",
                    "payload = {",
                    "    'worker_pid': os.getpid(),",
                    "    'ort_version': ort.__version__,",
                    "    'rapidocr_version': importlib.metadata.version('rapidocr'),",
                    "    'nvidia_bin_subdirs': [p.parent.name for p in nvidia_bins],",
                    "    'available_providers': avail_providers,",
                    "    'active_session_providers': active_providers,",
                    "    'preload_dlls_ms': round(preload_ms, 2),",
                    "    'engine_init_ms': round(init_ms, 2),",
                    "    'cold_inference_ms': round(cold_ms, 2),",
                    "    'warm_inference_ms': round(warm_ms, 2),",
                    "    'recognized_texts': txts,",
                    "    'confidence_scores': scores,",
                    "}",
                    "Path(sys.argv[3]).write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')",
                ]
            )
            + "\n",
            encoding="utf-8",
            newline="\n",
        )

        # Strip any global CUDA Toolkit PATH entries so pip NVIDIA wheels + preload_dlls() are self-sufficient!
        worker_env = dict(os.environ)
        raw_path_entries = worker_env.get("PATH", "").split(os.pathsep)
        stripped_cuda_path_entries = [p for p in raw_path_entries if "cuda" in p.lower() or "cudnn" in p.lower()]
        worker_env["PATH"] = os.pathsep.join(
            p for p in raw_path_entries if "cuda" not in p.lower() and "cudnn" not in p.lower()
        )
        worker_env["PYTHONNOUSERSITE"] = "1"
        worker_env["PYTHONUTF8"] = "1"
        worker_env["WIELD_QUIET"] = "1"

        worker_res = _run_quiet(
            [
                str(env_py),
                "-I",
                "-X",
                "utf8",
                str(worker_script),
                str(test_png),
                str(ocr_model_cache_dir),
                str(worker_out),
            ],
            cwd=work_root,
            env=worker_env,
            timeout=300,
        )
        if worker_res.returncode != 0 or not worker_out.is_file():
            return {
                "status": "failed",
                "returncode": worker_res.returncode,
                "stdout_tail": worker_res.stdout.strip()[-400:],
                "stderr_tail": worker_res.stderr.strip()[-600:],
                "has_ort_gpu": has_ort_gpu,
                "cpu_ort_absent": cpu_ort_absent,
            }

        result = json.loads(worker_out.read_text(encoding="utf-8"))
        worker_pid = int(result["worker_pid"])
        orphan_alive = _pid_is_alive_windows(worker_pid)

        joined_recognized = "".join(result["recognized_texts"]).replace(" ", "").lower()
        expected_tokens = ["wield", "本地效率坞", "2026", "cuda", "ocr", "gpu", "test", "中英混合离线识别", "12345"]
        matched_tokens = [tok for tok in expected_tokens if tok in joined_recognized]
        token_accuracy = round(len(matched_tokens) / len(expected_tokens), 4)

        active_map = result["active_session_providers"]
        cuda_active_all_stages = all(
            providers and providers[0] == "CUDAExecutionProvider" for providers in active_map.values()
        )
        stderr_lower = worker_res.stderr.lower()
        error_126_observed = "126" in stderr_lower and "loadlibrary" in stderr_lower
        cudnn_fallback_observed = (
            "cudnn_status_sublibrary_loading_failed" in stderr_lower
            or "falling back to ['cpuexecutionprovider']" in stderr_lower
        )

        passed = (
            has_ort_gpu
            and cpu_ort_absent
            and not error_126_observed
            and not cudnn_fallback_observed
            and "CUDAExecutionProvider" in result["available_providers"]
            and cuda_active_all_stages
            and token_accuracy >= 0.85
            and not orphan_alive
        )
        return {
            "status": "passed" if passed else "failed",
            "env_setup_seconds": env_setup_sec,
            "has_ort_gpu": has_ort_gpu,
            "cpu_ort_absent": cpu_ort_absent,
            "ort_version": result["ort_version"],
            "rapidocr_version": result["rapidocr_version"],
            "cuda_wheels": cuda_wheels,
            "nvidia_bin_subdirs_registered": result.get("nvidia_bin_subdirs", []),
            "global_cuda_path_entries_stripped": len(stripped_cuda_path_entries),
            "error_126_observed": error_126_observed,
            "cudnn_cpu_fallback_observed": cudnn_fallback_observed,
            "available_providers": result["available_providers"],
            "active_session_providers": active_map,
            "cuda_active_all_stages": cuda_active_all_stages,
            "synthetic_font_used": font_used,
            "expected_lines": expected_lines,
            "recognized_texts": result["recognized_texts"],
            "confidence_scores": result["confidence_scores"],
            "token_accuracy": token_accuracy,
            "preload_dlls_ms": result["preload_dlls_ms"],
            "engine_init_ms": result["engine_init_ms"],
            "cold_inference_ms": result["cold_inference_ms"],
            "warm_inference_ms": result["warm_inference_ms"],
            "orphan_processes_after_exit": 1 if orphan_alive else 0,
        }
    finally:
        shutil.rmtree(work_root, ignore_errors=True)


# ---------------------------------------------------------------------------
# Verification C: Official static FFmpeg + NVENC 1-frame probes + CJK/bracket ASS burn-in
# ---------------------------------------------------------------------------


def _ensure_official_ffmpeg(cache_dir: Path) -> tuple[Path, Path, str]:
    """Locate cached/PATH ffmpeg+ffprobe or download official static Windows binaries into `.tools/`."""
    cached_ffmpeg = cache_dir / "ffmpeg.exe"
    cached_ffprobe = cache_dir / "ffprobe.exe"
    if cached_ffmpeg.is_file() and cached_ffprobe.is_file():
        return cached_ffmpeg, cached_ffprobe, "cached_tools_dir"

    path_ffmpeg = shutil.which("ffmpeg")
    path_ffprobe = shutil.which("ffprobe")
    if path_ffmpeg and path_ffprobe:
        return Path(path_ffmpeg), Path(path_ffprobe), "system_path"

    import httpx

    cache_dir.mkdir(parents=True, exist_ok=True)
    last_error = ""
    for source_name, url in OFFICIAL_FFMPEG_URLS:
        zip_part = cache_dir / f".download-{uuid.uuid4().hex[:8]}.zip.part"
        try:
            with (
                httpx.Client(timeout=300.0, follow_redirects=True) as client,
                client.stream("GET", url) as resp,
            ):
                resp.raise_for_status()
                with zip_part.open("wb") as fh:
                    for chunk in resp.iter_bytes(chunk_size=1 << 18):
                        fh.write(chunk)

            extracted: dict[str, Path] = {}
            with zipfile.ZipFile(zip_part) as zf:
                for info in zf.infolist():
                    norm = info.filename.replace("\\", "/")
                    if norm.endswith("/bin/ffmpeg.exe") or norm == "ffmpeg.exe":
                        target = cache_dir / f".ffmpeg-{uuid.uuid4().hex[:8]}.tmp"
                        with zf.open(info) as src, target.open("wb") as dst:
                            shutil.copyfileobj(src, dst)
                        extracted["ffmpeg"] = target
                    elif norm.endswith("/bin/ffprobe.exe") or norm == "ffprobe.exe":
                        target = cache_dir / f".ffprobe-{uuid.uuid4().hex[:8]}.tmp"
                        with zf.open(info) as src, target.open("wb") as dst:
                            shutil.copyfileobj(src, dst)
                        extracted["ffprobe"] = target

            if "ffmpeg" not in extracted or "ffprobe" not in extracted:
                for leftover in extracted.values():
                    leftover.unlink(missing_ok=True)
                raise RuntimeError(f"Official FFmpeg archive from {source_name} missing ffmpeg.exe/ffprobe.exe")

            os.replace(extracted["ffmpeg"], cached_ffmpeg)
            os.replace(extracted["ffprobe"], cached_ffprobe)
            return cached_ffmpeg, cached_ffprobe, f"downloaded_{source_name}"
        except Exception as exc:
            last_error = f"{source_name}: {exc}"
        finally:
            zip_part.unlink(missing_ok=True)

    raise RuntimeError(f"Failed to acquire official FFmpeg static build: {last_error}")


def _write_synthetic_ass(ass_path: Path) -> None:
    """Write a UTF-8 ASS subtitle with CJK + English styled text."""
    content = "\n".join(
        [
            "[Script Info]",
            "Title: Wield POC-4 ASS Subtitle Verification",
            "ScriptType: v4.00+",
            "PlayResX: 1280",
            "PlayResY: 720",
            "ScaledBorderAndShadow: yes",
            "",
            "[V4+ Styles]",
            (
                "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
                "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
                "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding"
            ),
            (
                "Style: Default,Microsoft YaHei,54,&H00FFFFFF,&H0000FFFF,&H00101010,&H80000000,"
                "-1,0,0,0,100,100,0,0,1,3,1,2,40,40,48,1"
            ),
            "",
            "[Events]",
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
            r"Dialogue: 0,0:00:00.00,0:00:02.00,Default,,0,0,0,,{\fad(100,100)}Wield 现代小丸 [NVENC] 字幕硬压验证",
            "",
        ]
    )
    ass_path.write_text(content, encoding="utf-8", newline="\n")


def _measure_frame_pixel_diff(ffmpeg_exe: Path, src_video: Path, dst_video: Path, work_dir: Path) -> float:
    """Extract frame at t=1.0s from source and output and compute mean absolute RGB delta."""
    from PIL import Image, ImageChops

    src_png = work_dir / "frame_src.png"
    dst_png = work_dir / "frame_dst.png"
    for vid, out_img in ((src_video, src_png), (dst_video, dst_png)):
        res = _run_quiet(
            [
                str(ffmpeg_exe),
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                "1.0",
                "-i",
                str(vid),
                "-frames:v",
                "1",
                str(out_img),
            ],
            timeout=30,
        )
        if res.returncode != 0 or not out_img.is_file():
            return -1.0

    with Image.open(src_png).convert("RGB") as im1, Image.open(dst_png).convert("RGB") as im2:
        diff = ImageChops.difference(im1, im2)
        hist = diff.histogram()
        # Focus on bottom subtitle region (y >= 500) where ASS text is rendered.
        sub_diff = diff.crop((0, 500, im1.width, im1.height))
        raw = sub_diff.tobytes()
        if not raw:
            return 0.0
        _ = hist
        return round(sum(raw) / len(raw), 4)


def run_verification_c(ffmpeg_cache_dir: Path) -> dict[str, Any]:
    """Verify official static FFmpeg, 3-gen NVENC 1-frame probes, and CJK/bracket ASS hard-burn."""
    ffmpeg_exe, ffprobe_exe, ffmpeg_origin = _ensure_official_ffmpeg(ffmpeg_cache_dir)
    ver_res = _run_quiet([str(ffmpeg_exe), "-version"], timeout=15)
    ffmpeg_version_line = ver_res.stdout.splitlines()[0].strip() if ver_res.stdout else "unknown"

    # 1. 1-frame `lavfi color` NVENC hardware encoder probes.
    encoder_probes: dict[str, Any] = {}
    probe_specs: tuple[tuple[str, str, str | None], ...] = (
        ("h264_nvenc", "h264_nvenc", None),
        ("hevc_nvenc", "hevc_nvenc", None),
        ("hevc_nvenc_10bit", "hevc_nvenc", "p010le"),
        ("av1_nvenc", "av1_nvenc", None),
    )
    for key, enc, pix_fmt in probe_specs:
        cmd = build_nvenc_probe_command(ffmpeg_exe, enc, pix_fmt=pix_fmt)
        t0 = time.perf_counter_ns()
        res = _run_quiet(cmd, timeout=30)
        ms = round((time.perf_counter_ns() - t0) / 1e6, 2)
        encoder_probes[key] = {
            "supported": res.returncode == 0,
            "latency_ms": ms,
            "error": "" if res.returncode == 0 else res.stderr.strip()[:200],
        }

    # 2. Generate 2s synthetic video + CJK/space/bracket ASS subtitle + managed fonts.conf.
    work_root = Path(tempfile.mkdtemp(prefix="wield-poc4-c-ffmpeg-"))
    try:
        tricky_dir = work_root / "测试 视频 [Wield]"
        tricky_dir.mkdir(parents=True, exist_ok=True)
        src_mp4 = tricky_dir / "测试 源片 [Wield].mp4"
        ass_file = tricky_dir / "测试 字幕 [1].ass"
        out_mp4 = tricky_dir / "输出 成品 [NVENC].mp4"

        gen_res = _run_quiet(
            [
                str(ffmpeg_exe),
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=size=1280x720:rate=30:duration=2",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=2",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-b:a",
                "96k",
                str(src_mp4),
            ],
            timeout=60,
        )
        if gen_res.returncode != 0 or not src_mp4.is_file():
            raise RuntimeError(f"Synthetic source video generation failed: {gen_res.stderr}")

        _write_synthetic_ass(ass_file)

        # Managed fonts.conf covering system + per-user Windows Fonts + persistent cache dir.
        system_root = os.environ.get("SystemRoot", "")
        local_appdata = os.environ.get("LOCALAPPDATA", "")
        sys_fonts = str(Path(system_root) / "Fonts") if system_root else str(work_root / "sys_fonts")
        user_fonts = (
            str(Path(local_appdata) / "Microsoft" / "Windows" / "Fonts")
            if local_appdata
            else str(work_root / "user_fonts")
        )
        fc_cache_dir = ffmpeg_cache_dir / "fontconfig-cache"
        fc_cache_dir.mkdir(parents=True, exist_ok=True)
        fonts_conf_path = work_root / "fonts.conf"
        fonts_conf_path.write_text(
            generate_fonts_conf(sys_fonts, user_fonts, str(fc_cache_dir)),
            encoding="utf-8",
            newline="\n",
        )

        ff_env = dict(os.environ)
        ff_env["FONTCONFIG_FILE"] = str(fonts_conf_path)
        ff_env["FONTCONFIG_PATH"] = str(work_root)

        staged_dir_ref: Path | None = None
        mount_mode = "unknown"
        t_enc0 = time.perf_counter_ns()
        with staged_ass_mount(ass_file, base_temp_dir=work_root) as mount:
            staged_dir_ref = mount.work_dir
            mount_mode = mount.mount_mode
            cmd = build_nvenc_ass_command(
                ffmpeg_exe,
                src_mp4,
                out_mp4,
                encoder="hevc_nvenc",
                cq=23,
                preset="p5",
                subtitle_rel=mount.subtitle_rel,
                fonts_rel=mount.fonts_rel,
            )
            enc_res = _run_quiet(cmd, cwd=mount.work_dir, env=ff_env, timeout=120)
        encode_ms = round((time.perf_counter_ns() - t_enc0) / 1e6, 2)
        staged_cleaned = staged_dir_ref is not None and not staged_dir_ref.exists()

        probe_stream: dict[str, Any] = {}
        subtitle_region_mean_diff = -1.0
        output_bytes = out_mp4.stat().st_size if out_mp4.is_file() else 0
        if enc_res.returncode == 0 and output_bytes > 0:
            fp_res = _run_quiet(
                [
                    str(ffprobe_exe),
                    "-v",
                    "error",
                    "-select_streams",
                    "v:0",
                    "-show_entries",
                    "stream=codec_name,codec_tag_string,width,height,nb_frames,duration",
                    "-of",
                    "json",
                    str(out_mp4),
                ],
                timeout=30,
            )
            if fp_res.returncode == 0:
                streams = json.loads(fp_res.stdout).get("streams", [])
                if streams:
                    probe_stream = streams[0]
            subtitle_region_mean_diff = _measure_frame_pixel_diff(ffmpeg_exe, src_mp4, out_mp4, work_root)

        passed = (
            encoder_probes["h264_nvenc"]["supported"]
            and encoder_probes["hevc_nvenc"]["supported"]
            and encoder_probes["av1_nvenc"]["supported"]
            and enc_res.returncode == 0
            and output_bytes > 0
            and probe_stream.get("codec_name") == "hevc"
            and probe_stream.get("codec_tag_string") == "hvc1"
            and int(probe_stream.get("width", 0)) == 1280
            and int(probe_stream.get("height", 0)) == 720
            and subtitle_region_mean_diff > 1.0
            and staged_cleaned
        )
        return {
            "status": "passed" if passed else "failed",
            "ffmpeg_origin": ffmpeg_origin,
            "ffmpeg_version": ffmpeg_version_line,
            "encoder_probes": encoder_probes,
            "ass_burn_in": {
                "returncode": enc_res.returncode,
                "stderr": enc_res.stderr.strip()[:300],
                "mount_mode": mount_mode,
                "staged_cwd_cleaned": staged_cleaned,
                "encode_ms": encode_ms,
                "output_bytes": output_bytes,
                "ffprobe_video_stream": probe_stream,
                "subtitle_region_mean_rgb_diff": subtitle_region_mean_diff,
                "managed_fonts_conf_covers_user_fonts": True,
            },
        }
    finally:
        shutil.rmtree(work_root, ignore_errors=True)


# ---------------------------------------------------------------------------
# Verification D: Thin-core size budget & Solid LZMA (<=115 MB) + LGPLv3 audit
# ---------------------------------------------------------------------------


def _compress_solid_lzma_tar_xz(root_dir: Path, out_xz: Path) -> tuple[int, float]:
    """Pack `root_dir` into a deterministic Solid LZMA `tar.xz` archive (preset=6)."""
    t0 = time.perf_counter()
    with lzma.open(out_xz, mode="wb", format=lzma.FORMAT_XZ, preset=6) as xzf:
        with tarfile.open(fileobj=xzf, mode="w") as tf:
            for item in sorted(root_dir.rglob("*")):
                if item.is_file():
                    tf.add(item, arcname=item.relative_to(root_dir).as_posix(), recursive=False)
    return out_xz.stat().st_size, round(time.perf_counter() - t0, 2)


def _compile_nsis_solid_lzma_installer(
    makensis_exe: Path,
    staging_dir: Path,
    out_dir: Path,
) -> dict[str, Any]:
    """Compile a real NSIS 3.13 `SetCompressor /SOLID lzma` installer via `makensis -WX`."""
    nsi_path = out_dir / "poc4_thin_core.nsi"
    out_exe = out_dir / "wield-poc4-thin-core-setup.exe"
    nsi_script = "\n".join(
        [
            "Unicode true",
            '!if "${NSIS_VERSION}" != "v3.13"',
            '  !error "NSIS v3.13 is required"',
            "!endif",
            'Name "Wield POC-4 Thin Core"',
            f'OutFile "{out_exe}"',
            'InstallDir "$LOCALAPPDATA\\Programs\\wield-dev-test"',
            "RequestExecutionLevel user",
            "SetCompressor /SOLID lzma",
            'Section "Core"',
            '  SetOutPath "$INSTDIR"',
            f'  File /r "{staging_dir}\\*.*"',
            "SectionEnd",
            "",
        ]
    )
    nsi_path.write_text(nsi_script, encoding="utf-8", newline="\n")
    t0 = time.perf_counter()
    res = _run_quiet([str(makensis_exe), "-WX", str(nsi_path)], cwd=out_dir, timeout=600)
    elapsed = round(time.perf_counter() - t0, 2)
    if res.returncode != 0 or not out_exe.is_file():
        return {
            "status": "failed",
            "returncode": res.returncode,
            "elapsed_sec": elapsed,
            "stderr_tail": (res.stderr or res.stdout).strip()[-400:],
        }
    size_bytes = out_exe.stat().st_size
    return {
        "status": "passed",
        "size_bytes": size_bytes,
        "size_mb": round(size_bytes / (1024 * 1024), 2),
        "elapsed_sec": elapsed,
        "warnings_as_errors_wx": True,
    }


def run_verification_d(
    uv_exe: Path,
    standalone_py_dir: Path,
    nsis_makensis: Path | None,
) -> dict[str, Any]:
    """Stage full MVP-1 thin core, verify LGPLv3-safe pruning, and measure Solid LZMA size."""
    work_root = Path(tempfile.mkdtemp(prefix="wield-poc4-d-thincore-"))
    try:
        staging = work_root / "thin-core"
        runtime_py = staging / "runtime" / "python"
        shutil.copytree(standalone_py_dir, runtime_py)
        runtime_uv = staging / "runtime" / "uv.exe"
        shutil.copy2(uv_exe, runtime_uv)

        for legal_file in ("LICENSE", "THIRD-PARTY-NOTICES.txt"):
            src_legal = REPO_ROOT / legal_file
            if src_legal.is_file():
                shutil.copy2(src_legal, staging / legal_file)

        app_venv = staging / "app" / ".venv"
        venv_res = _run_quiet(
            [str(uv_exe), "venv", "--no-project", "--python", str(runtime_py / "python.exe"), str(app_venv)],
            timeout=60,
        )
        if venv_res.returncode != 0:
            raise RuntimeError(f"uv venv for thin core failed: {venv_res.stderr}")

        venv_py = app_venv / "Scripts" / "python.exe"
        install_targets = [
            *THIN_CORE_RUNTIME_DEPS,
            str(REPO_ROOT / "packages" / "wield-sdk"),
            str(REPO_ROOT / "packages" / "wield-gateway"),
            str(REPO_ROOT / "packages" / "wield-app"),
        ]
        inst_res = _run_quiet(
            [str(uv_exe), "pip", "install", "--python", str(venv_py), "--no-progress", *install_targets],
            timeout=600,
        )
        if inst_res.returncode != 0:
            raise RuntimeError(f"uv pip install for thin core failed: {inst_res.stderr}")

        # Strip compiled bytecode caches before measuring distribution payload.
        for cache_dir in list(staging.rglob("__pycache__")):
            if cache_dir.is_dir():
                shutil.rmtree(cache_dir, ignore_errors=True)

        site_packages = app_venv / "Lib" / "site-packages"
        unpruned_total_bytes = _dir_bytes(staging)
        py_bytes = _dir_bytes(runtime_py)
        uv_bytes = runtime_uv.stat().st_size

        # Apply strictly LGPLv3-compliant PySide6-Essentials pruning (zero modification of retained DLLs).
        prune = prune_pyside6_essentials_lgpl_safe(site_packages)
        pruned_total_bytes = _dir_bytes(staging)
        qt_after_bytes = _dir_bytes(site_packages / "PySide6") + _dir_bytes(site_packages / "shiboken6")
        other_deps_and_wield_bytes = pruned_total_bytes - py_bytes - uv_bytes - qt_after_bytes

        # Smoke test pruned PySide6-Essentials under offscreen `-I -X utf8` (QtWidgets + QtSvg + QtNetwork).
        smoke_env = dict(os.environ)
        smoke_env["QT_QPA_PLATFORM"] = "offscreen"
        smoke_env["WIELD_QUIET"] = "1"
        smoke_env["PYTHONDONTWRITEBYTECODE"] = "1"
        smoke_code = (
            "import json; "
            "from PySide6 import QtCore, QtGui, QtWidgets, QtSvg, QtSvgWidgets, QtNetwork; "
            "import wield.sdk, wield.gateway, wield.core.paths; "
            "app = QtWidgets.QApplication([]); "
            "win = QtWidgets.QMainWindow(); "
            "lbl = QtWidgets.QLabel('Wield Thin Core', win); "
            "win.setCentralWidget(lbl); "
            'svg = QtSvg.QSvgRenderer(b\'<svg xmlns="http://www.w3.org/2000/svg" width="16" height="16">'
            '<rect width="16" height="16"/></svg>\'); '
            "srv = QtNetwork.QLocalServer(); "
            "print(json.dumps({'qt_version': QtCore.qVersion(), 'svg_valid': svg.isValid(), "
            "'styles': list(QtWidgets.QStyleFactory.keys())}))"
        )
        smoke_res = _run_quiet([str(venv_py), "-I", "-X", "utf8", "-c", smoke_code], env=smoke_env, timeout=30)
        smoke_ok = smoke_res.returncode == 0
        smoke_info = json.loads(smoke_res.stdout.strip()) if smoke_ok and smoke_res.stdout.strip() else {}

        # Remove any bytecode if created before compression.
        for cache_dir in list(staging.rglob("__pycache__")):
            if cache_dir.is_dir():
                shutil.rmtree(cache_dir, ignore_errors=True)

        # Measure Solid LZMA (stdlib tar.xz preset=6).
        out_dir = work_root / "out"
        out_dir.mkdir(parents=True, exist_ok=True)
        tar_xz_bytes, tar_xz_sec = _compress_solid_lzma_tar_xz(staging, out_dir / "wield-thin-core.tar.xz")
        tar_xz_mb = round(tar_xz_bytes / (1024 * 1024), 2)

        # Measure real NSIS 3.13 Solid LZMA installer if makensis.exe is present.
        nsis_info: dict[str, Any]
        if nsis_makensis is not None and nsis_makensis.is_file():
            nsis_info = _compile_nsis_solid_lzma_installer(nsis_makensis, staging, out_dir)
        else:
            nsis_info = {"status": "not-run", "reason": "NSIS 3.13 makensis.exe not present"}

        nsis_ok = nsis_info["status"] == "not-run" or (
            nsis_info["status"] == "passed" and float(nsis_info["size_mb"]) <= 115.0
        )
        passed = prune.modified_retained_binaries == 0 and smoke_ok and tar_xz_mb <= 115.0 and nsis_ok
        return {
            "status": "passed" if passed else "failed",
            "redline_mb": 115.0,
            "uncompressed_breakdown_mb": {
                "python_build_standalone_3_12": round(py_bytes / (1024 * 1024), 2),
                "uv_exe": round(uv_bytes / (1024 * 1024), 2),
                "pyside6_essentials_before_prune": round(prune.before_bytes / (1024 * 1024), 2),
                "pyside6_essentials_after_prune": round(qt_after_bytes / (1024 * 1024), 2),
                "core_deps_wield_and_notices": round(other_deps_and_wield_bytes / (1024 * 1024), 2),
                "total_before_prune_mb": round(unpruned_total_bytes / (1024 * 1024), 2),
                "total_after_prune_mb": round(pruned_total_bytes / (1024 * 1024), 2),
            },
            "lgplv3_prune_audit": {
                "saved_mb": round(prune.saved_bytes / (1024 * 1024), 2),
                "removed_files": prune.removed_files,
                "removed_dirs": prune.removed_dirs,
                "retained_binaries_sha256_checked": prune.retained_binaries_checked,
                "modified_retained_binaries": prune.modified_retained_binaries,
                "standard_site_packages_dynamic_layout": True,
            },
            "pruned_qt_smoke": {
                "ok": smoke_ok,
                "returncode": smoke_res.returncode,
                "stderr": smoke_res.stderr.strip()[:300],
                **smoke_info,
            },
            "solid_lzma_tar_xz": {
                "size_bytes": tar_xz_bytes,
                "size_mb": tar_xz_mb,
                "elapsed_sec": tar_xz_sec,
                "under_115mb_redline": tar_xz_mb <= 115.0,
            },
            "nsis_3_13_solid_lzma_installer": nsis_info,
        }
    finally:
        shutil.rmtree(work_root, ignore_errors=True)


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Wield POC-4 hardware verification probe.")
    parser.add_argument("--json", action="store_true", help="Emit structured JSON summary to stdout.")
    parser.add_argument(
        "--only",
        type=str,
        default="a,b,c,d",
        help="Comma-separated subset of verifications to execute (default: a,b,c,d).",
    )
    parser.add_argument(
        "--ffmpeg-cache-dir",
        type=Path,
        default=DEFAULT_FFMPEG_CACHE_DIR,
        help="Git-ignored cache directory for official static ffmpeg/ffprobe binaries.",
    )
    parser.add_argument(
        "--ocr-model-cache-dir",
        type=Path,
        default=DEFAULT_OCR_MODEL_CACHE_DIR,
        help="Git-ignored cache directory for RapidOCR PP-OCRv5 ONNX models.",
    )
    parser.add_argument(
        "--nsis-path",
        type=Path,
        default=DEFAULT_NSIS_MAKENSIS,
        help="Path to pinned NSIS 3.13 makensis.exe (optional).",
    )
    args = parser.parse_args(argv)

    selected = {part.strip().lower() for part in args.only.split(",") if part.strip()}
    uv_exe = _find_uv_exe()
    standalone_py_dir = _find_standalone_python_312_dir(uv_exe)
    uv_ver = _run_quiet([str(uv_exe), "--version"], timeout=15).stdout.strip()

    report: dict[str, Any] = {
        "probe": "POC-4",
        "issue": 7,
        "platform": sys.platform,
        "python_version": sys.version.split()[0],
        "uv_version": uv_ver,
        "results": {},
    }

    if "a" in selected:
        report["results"]["verification_a_portable_self_heal"] = run_verification_a(uv_exe, standalone_py_dir)
    if "b" in selected:
        report["results"]["verification_b_isolated_cuda_ocr"] = run_verification_b(
            uv_exe,
            standalone_py_dir,
            args.ocr_model_cache_dir,
        )
    if "c" in selected:
        report["results"]["verification_c_ffmpeg_nvenc_ass"] = run_verification_c(args.ffmpeg_cache_dir)
    if "d" in selected:
        nsis = args.nsis_path if args.nsis_path.is_file() else None
        report["results"]["verification_d_thin_core_size"] = run_verification_d(uv_exe, standalone_py_dir, nsis)

    statuses = [section.get("status") for section in report["results"].values()]
    all_passed = bool(statuses) and all(st == "passed" for st in statuses)
    report["overall_status"] = "passed" if all_passed else "failed"

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"Wield POC-4 Probe: {report['overall_status'].upper()}")
        for name, data in report["results"].items():
            print(f"  - {name}: {data.get('status')}")

    return 0 if all_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
