"""Resumable official-source asset downloader with SHA-256 verification and Offline Privacy Lock.

Enforces:
- Hard Offline Privacy Lock via `OfflineGuardedTransport` (`httpx` transport layer + `trust_env=False`
  for loopback/offline safety, blocking non-loopback requests and redirect hops with zero bytes sent
  and zero external DNS resolution).
- Explicit outbound proxy routing (`NetworkConfig` `system`/`direct`/`custom`, supporting HTTP/HTTPS/
  SOCKS5/SOCKS5h via MIT `socksio`) strictly subordinate to Offline Privacy Lock and loopback bypass.
- Chunked streaming to `.wield.part` with HTTP `Range` resume, mid-transfer cancellation preserving
  `.part`, progress emission (`AssetDownloadProgress`), and mandatory SHA-256 verification before
  atomic `os.replace`, path-traversal-proof archive extraction (`.zip`, `.tar.*`, `.7z`), or atomic
  multi-file Hugging Face repository swap (`archive_format == "hf_repo"`).
- Safe asset status inspection (`not_installed` / `installed` / `corrupted`), manual binary path
  overrides, read-only external directory protection (`readonly=True` mounts are never deleted), and
  active path resolution from `WieldPaths`.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable, Collection, Mapping, Sequence
import contextlib
from datetime import UTC, datetime
import hashlib
import hmac
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import threading
import time
from typing import IO
from urllib.parse import urlsplit
import uuid
import zipfile

import httpx
import psutil

from wield.core.config import NetworkConfig
from wield.core.paths import WieldPaths, atomic_write_text
from wield.media.asset_catalog import (
    FORBIDDEN_COMPONENT_PACKAGES,
    MANAGED_ASSETS,
    AssetFileEntry,
    AssetInstallRecipe,
    build_hf_file_url,
    get_install_recipe,
    infer_archive_format_from_url,
    resolve_asset_target_path,
    resolve_download_url,
    validate_http_url,
    validate_llm_model_dir,
)
from wield.media.network import (
    AssetDownloadError,
    OfflineGuardedTransport,
    OfflinePrivacyBlockedError,
    assert_url_allowed_by_privacy_lock,
    build_subprocess_proxy_env,
    is_loopback_host,
)
from wield.sdk.model_types import (
    AssetDownloadProgress,
    AssetInstallStatus,
    AssetKind,
    GgufQuantVariant,
    HfRepoFileEntry,
    ManagedAssetSpec,
)

ProgressCallback = Callable[[AssetDownloadProgress], None]

ASSET_MARKER_FILENAME = ".wield-asset.json"
DEFAULT_CHUNK_SIZE = 65_536
HASH_CHUNK_SIZE = 262_144
_MAX_SUBPROCESS_OUTPUT_BYTES = 64 * 1024
_MAX_SUBPROCESS_LINE_BYTES = 16 * 1024
_SUBPROCESS_CANCEL_POLL_SEC = 0.25
_SUBPROCESS_PROGRESS_POLL_SEC = 0.35
_UV_PROGRESS_EMIT_INTERVAL_SEC = 0.4
_UV_POLL_EMIT_MIN_INTERVAL_SEC = 0.32
_UV_SPEED_WINDOW_SEC = 2.0
USER_AGENT = "wield-asset-downloader/1"
_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(?:(?P<start>\d+)-(?P<end>\d+)|\*)/(?P<total>\d+|\*)$", re.IGNORECASE)
_PEP508_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
_NORMALIZE_PKG_RE = re.compile(r"[-_.]+")
_UV_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_UV_RESOLVING_RE = re.compile(r"(?:^|\s)(?:DEBUG\s+Solving\s+with\b|Using\s+Python\b)")
_UV_RESOLVED_RE = re.compile(r"(?:^|\s)Resolved\s+(\d+)\s+packages?\s+in\b")
_UV_UNCACHED_RE = re.compile(
    r"(?:^|\s)(?:DEBUG\s+)?Identified\s+uncached\s+distribution:\s*([^\s,;()]+)(?:\s+([0-9][^\s,;()]*))?"
)
_UV_PREPARED_RE = re.compile(r"(?:^|\s)Prepared\s+(\d+)\s+packages?\s+in\b")
_UV_INSTALLED_RE = re.compile(r"(?:^|\s)Installed\s+(\d+)\s+packages?\s+in\b")
_UV_STAGE_ORDER: Mapping[str, int] = {
    "resolving": 1,
    "resolved": 2,
    "downloading": 3,
    "installing": 4,
    "installed": 5,
}


class AssetDownloadCancelledError(AssetDownloadError):
    """Raised when an active download is cancelled via its cancel event."""


class AssetChecksumError(AssetDownloadError):
    """Raised when a downloaded asset fails mandatory SHA-256 verification."""


class UnsafeArchiveError(AssetDownloadError):
    """Raised when an archive or repo file path contains traversal, symlinks, absolute paths, or NUL bytes."""


class ReadOnlyAssetError(AssetDownloadError):
    """Raised when an operation attempts to modify or delete a protected read-only path."""


def _subprocess_creationflags() -> int:
    if sys.platform == "win32":
        return subprocess.CREATE_NO_WINDOW
    return 0


def _is_pytorch_wheel_host(url: str) -> bool:
    """Return True when `url` targets a PyTorch wheel host (e.g. `download.pytorch.org`)."""
    host = (urlsplit(url.strip()).hostname or "").lower().rstrip(".")
    return host == "download.pytorch.org" or host.endswith(".pytorch.org")


def _append_bounded_bytes(buf: bytearray, data: bytes, limit: int = _MAX_SUBPROCESS_OUTPUT_BYTES) -> None:
    if not data:
        return
    if len(data) >= limit:
        buf[:] = data[-limit:]
        return
    buf.extend(data)
    overflow = len(buf) - limit
    if overflow > 0:
        del buf[:overflow]


def _terminate_subprocess(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    with contextlib.suppress(OSError):
        proc.terminate()
    try:
        proc.wait(timeout=5.0)
        return
    except subprocess.TimeoutExpired:
        pass
    with contextlib.suppress(OSError):
        proc.kill()
    with contextlib.suppress(subprocess.TimeoutExpired, OSError):
        proc.wait(timeout=5.0)


def parse_uv_progress_line(line: str) -> tuple[str, str] | None:
    """Parse one `--color never -v` stdout/stderr line from `uv pip install` into `(stage, status_zh)`."""
    cleaned = _UV_ANSI_RE.sub("", line).strip()
    if not cleaned:
        return None

    match = _UV_INSTALLED_RE.search(cleaned)
    if match is not None:
        return ("installed", f"已完成 {int(match.group(1))} 个依赖包安装")

    match = _UV_PREPARED_RE.search(cleaned)
    if match is not None:
        return ("installing", f"已下载准备 {int(match.group(1))} 个包，正在写入隔离环境...")

    match = _UV_UNCACHED_RE.search(cleaned)
    if match is not None:
        pkg_head = match.group(1).strip()
        pkg_ver = (match.group(2) or "").strip()
        pkg_label = f"{pkg_head}=={pkg_ver}" if pkg_ver and "==" not in pkg_head else pkg_head
        return ("downloading", f"正在下载 {pkg_label}...")

    match = _UV_RESOLVED_RE.search(cleaned)
    if match is not None:
        return ("resolved", f"已解析 {int(match.group(1))} 个依赖包，正在准备下载...")

    if _UV_RESOLVING_RE.search(cleaned) is not None:
        return ("resolving", "正在解析依赖包...")

    return None


def _uv_package_display_priority(stage_message: str) -> int:
    """Rank uncached package names so heavy downloads (especially `torch`) stay visible."""
    prefix = "正在下载 "
    token = stage_message[len(prefix) :] if stage_message.startswith(prefix) else stage_message
    token = token.rstrip(".").strip()
    base = _normalize_pkg_name(token)
    if base == "torch" or re.match(r"^torch-\d", base):
        return 3
    if base.startswith(("nvidia-", "triton", "torch")) or base in {
        "sherpa-onnx",
        "onnxruntime",
        "onnxruntime-gpu",
        "transformers",
    }:
        return 2
    return 1


def _read_process_io_write_bytes(pid: int) -> int:
    """Return cumulative disk write bytes for `pid` via `psutil`, or `0` on unsupported platforms."""
    if pid <= 0:
        return 0
    try:
        proc = psutil.Process(pid)
        io_counters_fn = getattr(proc, "io_counters", None)
        if not callable(io_counters_fn):
            return 0
        counters = io_counters_fn()
        write_bytes = getattr(counters, "write_bytes", 0)
        return max(0, int(write_bytes))
    except (psutil.Error, AttributeError, OSError, TypeError, ValueError):
        return 0


def _run_cancellable_subprocess(
    cmd: list[str],
    *,
    env: Mapping[str, str],
    cancel_event: threading.Event | None,
    on_output_line: Callable[[str], None] | None = None,
    on_poll: Callable[[subprocess.Popen[bytes], float], None] | None = None,
) -> tuple[int, str, str, bool]:
    """Run a subprocess via `Popen` with 64 KiB bounded stdout/stderr readers, live line streaming, and polling.

    Returns `(returncode, stdout_text, stderr_text, was_cancelled)`.
    """
    proc = subprocess.Popen(
        cmd,
        env=dict(env),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        stdin=subprocess.DEVNULL,
        creationflags=_subprocess_creationflags(),
    )

    stdout_buf = bytearray()
    stderr_buf = bytearray()
    reader_threads: list[threading.Thread] = []

    def _drain(stream: IO[bytes], target_buf: bytearray) -> None:
        pending = bytearray()
        read_chunk = getattr(stream, "read1", None)
        if not callable(read_chunk):
            read_chunk = stream.read
        try:
            while True:
                chunk = read_chunk(4096)
                if not chunk:
                    break
                if not isinstance(chunk, (bytes, bytearray)):
                    continue
                raw_bytes = bytes(chunk)
                _append_bounded_bytes(target_buf, raw_bytes)
                if on_output_line is not None:
                    normalized = raw_bytes.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
                    pending.extend(normalized)
                    if b"\n" in pending:
                        parts = bytes(pending).split(b"\n")
                        pending[:] = parts[-1][-_MAX_SUBPROCESS_LINE_BYTES:]
                        for raw_line in parts[:-1]:
                            if not raw_line:
                                continue
                            text = raw_line.decode("utf-8", errors="replace").strip()
                            if text:
                                on_output_line(text)
                    elif len(pending) > _MAX_SUBPROCESS_LINE_BYTES:
                        del pending[:-_MAX_SUBPROCESS_LINE_BYTES]
        except OSError:
            pass
        finally:
            if on_output_line is not None and pending:
                text = pending.decode("utf-8", errors="replace").strip()
                if text:
                    on_output_line(text)

    for label, stream, buf in (("stdout", proc.stdout, stdout_buf), ("stderr", proc.stderr, stderr_buf)):
        if stream is not None:
            thread = threading.Thread(
                target=_drain,
                args=(stream, buf),
                name=f"wield-uv-{label}",
                daemon=True,
            )
            thread.start()
            reader_threads.append(thread)

    started_at = time.monotonic()
    wait_timeout = _SUBPROCESS_PROGRESS_POLL_SEC if on_poll is not None else _SUBPROCESS_CANCEL_POLL_SEC
    cancelled = False
    returncode = -1
    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                break
            try:
                returncode = proc.wait(timeout=wait_timeout)
                break
            except subprocess.TimeoutExpired:
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    break
                if on_poll is not None:
                    on_poll(proc, max(0.0, time.monotonic() - started_at))
                continue
        if cancelled:
            _terminate_subprocess(proc)
            polled = proc.poll()
            returncode = polled if polled is not None else -1
    finally:
        if proc.poll() is None:
            _terminate_subprocess(proc)
        for thread in reader_threads:
            thread.join(timeout=2.0)
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                with contextlib.suppress(OSError):
                    stream.close()

    stdout_text = stdout_buf.decode("utf-8", errors="replace")
    stderr_text = stderr_buf.decode("utf-8", errors="replace")
    return returncode, stdout_text, stderr_text, cancelled


def _normalize_pkg_name(spec: str) -> str:
    match = _PEP508_NAME_RE.match(spec)
    raw = match.group(1) if match else spec
    return _NORMALIZE_PKG_RE.sub("-", raw.strip()).lower()


def compute_file_sha256(path: Path, *, chunk_size: int = HASH_CHUNK_SIZE) -> str:
    """Compute lowercase SHA-256 hex digest of a file using bounded streaming reads."""
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            block = handle.read(chunk_size)
            if not block:
                break
            hasher.update(block)
    return hasher.hexdigest().lower()


def validate_archive_member_path(raw_name: str) -> PurePosixPath:
    """Validate an archive or repo entry path against NUL bytes, traversal (`..`), absolute, and drive paths."""
    if not raw_name or "\x00" in raw_name:
        raise UnsafeArchiveError(f"Unsafe empty or NUL-containing archive entry: {raw_name!r}")

    win_path = PureWindowsPath(raw_name)
    if win_path.is_absolute() or win_path.drive:
        raise UnsafeArchiveError(f"Unsafe absolute or drive-qualified archive entry: {raw_name!r}")

    normalized = raw_name.replace("\\", "/")
    if normalized.startswith("/"):
        raise UnsafeArchiveError(f"Unsafe absolute POSIX archive entry: {raw_name!r}")

    rel = PurePosixPath(normalized)
    parts = [part for part in rel.parts if part not in ("", ".")]
    if any(part == ".." or ":" in part for part in parts):
        raise UnsafeArchiveError(f"Unsafe path traversal in archive entry: {raw_name!r}")
    return PurePosixPath(*parts)


def _detect_single_top_dir(rel_paths: Sequence[PurePosixPath]) -> str | None:
    top_names: set[str] = set()
    for rel in rel_paths:
        if not rel.parts:
            continue
        top_names.add(rel.parts[0])
        if len(top_names) > 1:
            return None
    if len(top_names) != 1:
        return None
    sole = next(iter(top_names))
    if any(len(rel.parts) > 1 for rel in rel_paths):
        return sole
    return None


def _atomic_swap_directory(staging: Path, target_dir: Path) -> None:
    """Atomically swap `staging` into `target_dir`, rolling back if replacement fails."""
    target_dir.parent.mkdir(parents=True, exist_ok=True)
    backup: Path | None = None
    if target_dir.exists():
        backup = target_dir.parent / f".{target_dir.name}.backup-{uuid.uuid4().hex}"
        if target_dir.is_file() or target_dir.is_symlink():
            target_dir.unlink()
            backup = None
        else:
            os.replace(target_dir, backup)
    try:
        os.replace(staging, target_dir)
    except BaseException:
        if backup is not None and backup.exists() and not target_dir.exists():
            with contextlib.suppress(OSError):
                os.replace(backup, target_dir)
        raise
    else:
        if backup is not None and backup.exists():
            shutil.rmtree(backup, ignore_errors=True)


def _verify_required_rel_paths(root: Path, required_rel_paths: Sequence[str]) -> None:
    for rel_str in required_rel_paths:
        candidate = (root / rel_str).resolve()
        if not candidate.is_relative_to(root.resolve()) or not candidate.is_file() or candidate.stat().st_size <= 0:
            raise AssetDownloadError(f"Extracted archive is missing required file: {rel_str}")


def extract_zip_safe(
    archive_path: Path,
    target_dir: Path,
    *,
    strip_top_dir: bool = False,
    flatten_member_names: Collection[str] = (),
    required_rel_paths: Sequence[str] = (),
) -> None:
    """Safely validate and atomically extract a `.zip` archive into `target_dir`."""
    target_resolved = target_dir.resolve()
    target_resolved.parent.mkdir(parents=True, exist_ok=True)
    staging = target_resolved.parent / f".{target_resolved.name}.staging-{uuid.uuid4().hex}"
    staging.mkdir(parents=True, exist_ok=True)
    flatten_lower = {name.lower() for name in flatten_member_names}

    try:
        with zipfile.ZipFile(archive_path, "r") as zf:
            entries: list[tuple[zipfile.ZipInfo, PurePosixPath]] = []
            for info in zf.infolist():
                unix_mode = info.external_attr >> 16
                if stat.S_ISLNK(unix_mode):
                    raise UnsafeArchiveError(f"Symlink entry not allowed in zip archive: {info.filename!r}")
                rel = validate_archive_member_path(info.filename)
                entries.append((info, rel))

            common_top = _detect_single_top_dir([rel for _, rel in entries]) if strip_top_dir else None
            staging_resolved = staging.resolve()

            for info, rel in entries:
                if not rel.parts:
                    continue
                is_dir = info.is_dir() or info.filename.endswith(("/", "\\"))
                if flatten_lower:
                    if is_dir:
                        continue
                    if rel.name.lower() not in flatten_lower:
                        continue
                    effective_rel = PurePosixPath(rel.name)
                else:
                    if common_top is not None and rel.parts[0] == common_top:
                        effective_rel = PurePosixPath(*rel.parts[1:])
                        if not effective_rel.parts:
                            continue
                    else:
                        effective_rel = rel

                destination = staging.joinpath(*effective_rel.parts).resolve()
                if not destination.is_relative_to(staging_resolved):
                    raise UnsafeArchiveError(f"Zip entry escapes staging directory: {info.filename!r}")
                if is_dir:
                    destination.mkdir(parents=True, exist_ok=True)
                    continue
                destination.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src, destination.open("wb") as dst:
                    shutil.copyfileobj(src, dst)

        _verify_required_rel_paths(staging, required_rel_paths)
        _atomic_swap_directory(staging, target_resolved)
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)


def extract_tar_safe(
    archive_path: Path,
    target_dir: Path,
    *,
    strip_top_dir: bool = False,
    required_rel_paths: Sequence[str] = (),
) -> None:
    """Safely validate and atomically extract a `.tar` / `.tar.bz2` / `.tar.gz` archive."""
    target_resolved = target_dir.resolve()
    target_resolved.parent.mkdir(parents=True, exist_ok=True)
    staging = target_resolved.parent / f".{target_resolved.name}.staging-{uuid.uuid4().hex}"
    staging.mkdir(parents=True, exist_ok=True)

    try:
        with tarfile.open(archive_path, "r:*") as tf:
            members = tf.getmembers()
            validated: list[tuple[tarfile.TarInfo, PurePosixPath]] = []
            for member in members:
                if member.issym() or member.islnk():
                    raise UnsafeArchiveError(f"Link entry not allowed in tar archive: {member.name!r}")
                if member.isdev() or member.isfifo() or not (member.isfile() or member.isdir()):
                    raise UnsafeArchiveError(f"Special non-file entry not allowed in tar archive: {member.name!r}")
                rel = validate_archive_member_path(member.name)
                validated.append((member, rel))

            common_top = _detect_single_top_dir([rel for _, rel in validated]) if strip_top_dir else None
            staging_resolved = staging.resolve()

            for member, rel in validated:
                if not rel.parts:
                    continue
                if common_top is not None and rel.parts[0] == common_top:
                    effective_rel = PurePosixPath(*rel.parts[1:])
                    if not effective_rel.parts:
                        continue
                else:
                    effective_rel = rel

                destination = staging.joinpath(*effective_rel.parts).resolve()
                if not destination.is_relative_to(staging_resolved):
                    raise UnsafeArchiveError(f"Tar entry escapes staging directory: {member.name!r}")
                if member.isdir():
                    destination.mkdir(parents=True, exist_ok=True)
                    continue
                destination.parent.mkdir(parents=True, exist_ok=True)
                extracted = tf.extractfile(member)
                if extracted is None:
                    continue
                with extracted, destination.open("wb") as dst:
                    shutil.copyfileobj(extracted, dst)

        _verify_required_rel_paths(staging, required_rel_paths)
        _atomic_swap_directory(staging, target_resolved)
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)


def validate_7z_listing(raw_names: Sequence[str], *, verbose_lines: Sequence[str] = ()) -> list[PurePosixPath]:
    """Validate raw member listing from `tar -tf` / `tar -tvf` before extracting a `.7z` archive."""
    for line in verbose_lines:
        stripped = line.lstrip()
        if stripped.startswith(("l", "h", "b", "c", "p")):
            raise UnsafeArchiveError(f"Symlink or special entry not allowed in 7z archive: {line!r}")

    paths: list[PurePosixPath] = []
    for raw in raw_names:
        entry = raw.rstrip("\r\n")
        if not entry:
            continue
        paths.append(validate_archive_member_path(entry))
    if not paths:
        raise UnsafeArchiveError("7z archive listing is empty")
    return paths


def extract_7z_safe(
    archive_path: Path,
    target_dir: Path,
    *,
    tar_executable: Path | str | None = None,
    required_rel_paths: Sequence[str] = (),
) -> None:
    """Validate member paths via `tar -tf`/`-tvf` and atomically extract `.7z` via Windows `tar.exe`."""
    tar_exe = str(tar_executable) if tar_executable is not None else shutil.which("tar")
    if not tar_exe:
        raise AssetDownloadError(
            "System `tar` executable not found; unable to extract .7z archive without external 7-Zip."
        )

    list_res = subprocess.run(
        [tar_exe, "-tf", str(archive_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        creationflags=_subprocess_creationflags(),
        check=False,
    )
    if list_res.returncode != 0:
        detail = list_res.stderr.strip() or list_res.stdout.strip() or f"exit code {list_res.returncode}"
        raise AssetDownloadError(f"Failed listing 7z archive members: {detail}")

    verbose_res = subprocess.run(
        [tar_exe, "-tvf", str(archive_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        creationflags=_subprocess_creationflags(),
        check=False,
    )
    if verbose_res.returncode != 0:
        detail = verbose_res.stderr.strip() or verbose_res.stdout.strip() or f"exit code {verbose_res.returncode}"
        raise AssetDownloadError(f"Failed verbose listing 7z archive members: {detail}")
    validate_7z_listing(list_res.stdout.splitlines(), verbose_lines=verbose_res.stdout.splitlines())

    target_resolved = target_dir.resolve()
    target_resolved.parent.mkdir(parents=True, exist_ok=True)
    staging = target_resolved.parent / f".{target_resolved.name}.staging-{uuid.uuid4().hex}"
    staging.mkdir(parents=True, exist_ok=True)
    try:
        extract_res = subprocess.run(
            [tar_exe, "-xf", str(archive_path), "-C", str(staging)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            creationflags=_subprocess_creationflags(),
            check=False,
        )
        if extract_res.returncode != 0:
            detail = extract_res.stderr.strip() or extract_res.stdout.strip() or f"exit code {extract_res.returncode}"
            raise AssetDownloadError(f"Failed extracting 7z archive: {detail}")

        staging_resolved = staging.resolve()
        for entry in staging.rglob("*"):
            if entry.is_symlink():
                raise UnsafeArchiveError(f"Extracted 7z archive produced forbidden symlink: {entry.name}")
            if not entry.resolve().is_relative_to(staging_resolved):
                raise UnsafeArchiveError(f"Extracted 7z entry escaped staging directory: {entry.name}")

        _verify_required_rel_paths(staging, required_rel_paths)
        _atomic_swap_directory(staging, target_resolved)
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)


def _parse_content_range(header_value: str | None) -> tuple[int | None, int | None, int | None]:
    if not header_value:
        return None, None, None
    match = _CONTENT_RANGE_RE.match(header_value.strip())
    if not match:
        return None, None, None
    start_s = match.group("start")
    end_s = match.group("end")
    total_s = match.group("total")
    start = int(start_s) if start_s is not None else None
    end = int(end_s) if end_s is not None else None
    total = int(total_s) if total_s is not None and total_s != "*" else None
    return start, end, total


def _fast_dir_size_bytes(root: Path, *, max_entries: int = 100_000) -> int:
    """Compute directory byte size iteratively using `os.scandir` without following symlinks."""
    if not root.exists() or root.is_symlink():
        return 0
    if root.is_file():
        try:
            return max(0, int(root.stat().st_size))
        except OSError:
            return 0
    total = 0
    seen = 0
    stack: list[Path] = [root]
    while stack and seen < max_entries:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    seen += 1
                    if seen >= max_entries:
                        break
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                        elif entry.is_file(follow_symlinks=False):
                            total += max(0, int(entry.stat(follow_symlinks=False).st_size))
                    except OSError:
                        continue
        except OSError:
            continue
    return total


def _read_marker_disk_bytes(target_dir: Path) -> int | None:
    """Read cached `disk_bytes` from `.wield-asset-ready.json` or `.wield-env-ready.json` in O(1)."""
    for marker_name in (ASSET_MARKER_FILENAME, ".wield-env-ready.json"):
        marker_path = target_dir / marker_name
        if not marker_path.is_file():
            continue
        try:
            raw = json.loads(marker_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(raw, dict):
            val = raw.get("disk_bytes")
            if isinstance(val, int) and not isinstance(val, bool) and val > 0:
                return val
    return None


def _write_asset_marker(
    target_dir: Path,
    *,
    asset_id: str,
    version: str,
    engine: str,
    source_url: str,
    sha256: str = "",
    hf_repo_id: str = "",
    license_spdx: str = "",
    file_hashes: Mapping[str, str] | None = None,
    disk_bytes: int | None = None,
) -> None:
    payload: dict[str, object] = {
        "asset_id": asset_id,
        "version": version,
        "engine": engine,
        "sha256": sha256,
        "source_url": source_url,
        "installed_at": datetime.now(tz=UTC).isoformat(),
    }
    if hf_repo_id:
        payload["hf_repo_id"] = hf_repo_id
    if license_spdx:
        payload["license_spdx"] = license_spdx
    if file_hashes:
        payload["files"] = dict(file_hashes)
    if disk_bytes is not None and disk_bytes > 0:
        payload["disk_bytes"] = int(disk_bytes)
    atomic_write_text(target_dir / ASSET_MARKER_FILENAME, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


def _normalize_hf_file_entry(item: HfRepoFileEntry | AssetFileEntry) -> tuple[str, int, str]:
    if isinstance(item, AssetFileEntry):
        return item.rel_path, max(0, int(item.size_bytes)), item.sha256.strip().lower()
    return item.path, max(0, int(item.size_bytes)), item.sha256.strip().lower()


def _staging_dir_bytes(staging_dir: Path) -> int:
    if not staging_dir.is_dir():
        return 0
    total = 0
    for path in staging_dir.rglob("*"):
        if path.is_file() and not path.is_symlink():
            with contextlib.suppress(OSError):
                total += max(0, int(path.stat().st_size))
    return total


class AssetDownloader:
    """Official-source asset manager & resumable downloader with Offline Privacy Lock enforcement."""

    def __init__(
        self,
        paths: WieldPaths,
        *,
        privacy_lock: bool = False,
        custom_download_urls: Mapping[str, str] | None = None,
        custom_hf_endpoint: str = "",
        tool_paths: Mapping[str, str | Path] | None = None,
        readonly_mounts: Sequence[Path] = (),
        catalog: Sequence[ManagedAssetSpec] = MANAGED_ASSETS,
        extra_recipes: Mapping[str, AssetInstallRecipe] | None = None,
        allowed_lan_hosts: Collection[str] = (),
        network_config_getter: Callable[[], NetworkConfig] | None = None,
        trust_env: bool = False,
        timeout_sec: float = 30.0,
    ) -> None:
        del trust_env  # Hard invariant: all httpx transports force trust_env=False; proxy routing is explicit.
        self._paths = paths
        self._privacy_lock = bool(privacy_lock)
        self._custom_download_urls: dict[str, str] = {
            k: str(v).strip() for k, v in (custom_download_urls or {}).items() if str(v).strip()
        }
        self._custom_hf_endpoint = custom_hf_endpoint.strip()
        self._tool_paths: dict[str, Path] = {}
        if tool_paths:
            for key, val in tool_paths.items():
                if str(val).strip():
                    self._tool_paths[key.strip().lower()] = Path(val).expanduser()
        self._readonly_mounts: list[Path] = [Path(p).expanduser().resolve() for p in readonly_mounts]
        self._catalog: dict[str, ManagedAssetSpec] = {spec.asset_id: spec for spec in catalog}
        self._extra_recipes: dict[str, AssetInstallRecipe] = dict(extra_recipes or {})
        self._allowed_lan_hosts = frozenset(item.strip().lower() for item in allowed_lan_hosts if item.strip())
        self._network_config_getter = network_config_getter
        self._timeout_sec = float(timeout_sec)

    @property
    def paths(self) -> WieldPaths:
        return self._paths

    @property
    def privacy_lock(self) -> bool:
        return self._privacy_lock

    def set_privacy_lock(self, enabled: bool) -> None:
        self._privacy_lock = bool(enabled)

    @property
    def catalog(self) -> tuple[ManagedAssetSpec, ...]:
        return tuple(self._catalog.values())

    def get_spec(self, asset_or_id: ManagedAssetSpec | str) -> ManagedAssetSpec:
        if isinstance(asset_or_id, ManagedAssetSpec):
            return asset_or_id
        try:
            return self._catalog[asset_or_id]
        except KeyError as exc:
            raise KeyError(f"Unknown asset_id: {asset_or_id!r}") from exc

    def _recipe_for(self, spec: ManagedAssetSpec) -> AssetInstallRecipe:
        custom = self._extra_recipes.get(spec.asset_id)
        if custom is not None:
            return custom
        return get_install_recipe(spec)

    def set_manual_tool_path(self, tool_name: str, path: Path | str | None) -> None:
        """Configure or clear a manual user-provided binary path (`ffmpeg`, `ffprobe`, `mpv`, `llama_server`)."""
        key = tool_name.strip().lower()
        if key not in {"ffmpeg", "ffprobe", "mpv", "llama_server"}:
            raise ValueError(
                f"Unsupported manual tool key: {tool_name!r}; expected ffmpeg, ffprobe, mpv, or llama_server"
            )
        if path is None or not str(path).strip():
            self._tool_paths.pop(key, None)
            return
        self._tool_paths[key] = Path(path).expanduser()

    set_manual_binary_path = set_manual_tool_path

    def get_manual_tool_path(self, tool_name: str) -> Path | None:
        return self._tool_paths.get(tool_name.strip().lower())

    def add_readonly_mount(self, path: Path) -> None:
        resolved = path.expanduser().resolve()
        if resolved not in self._readonly_mounts:
            self._readonly_mounts.append(resolved)

    def remove_readonly_mount(self, path: Path) -> None:
        """Unregister a read-only mount path in memory (NEVER touches any files on disk)."""
        resolved = path.expanduser().resolve()
        self._readonly_mounts = [m for m in self._readonly_mounts if m != resolved]

    def is_readonly_path(self, path: Path) -> bool:
        expanded = path.expanduser()
        resolved = expanded.resolve()
        lexical = Path(os.path.abspath(str(expanded)))
        return any(
            resolved.is_relative_to(mount)
            or lexical.is_relative_to(mount)
            or mount.is_relative_to(resolved)
            or mount.is_relative_to(lexical)
            for mount in self._readonly_mounts
        )

    def target_path_for(self, asset_or_id: ManagedAssetSpec | str) -> Path:
        spec = self.get_spec(asset_or_id)
        return resolve_asset_target_path(spec, self._paths)

    def part_path_for(self, asset_or_id: ManagedAssetSpec | str) -> Path:
        target = self.target_path_for(asset_or_id)
        return target.with_name(f"{target.name}.wield.part")

    def staging_dir_for(self, asset_or_id: ManagedAssetSpec | str) -> Path:
        target = self.target_path_for(asset_or_id)
        return target.parent / f"{target.name}.wield-staging"

    def resolve_url_for(self, asset_or_id: ManagedAssetSpec | str, *, url_override: str | None = None) -> str:
        spec = self.get_spec(asset_or_id)
        if url_override and url_override.strip():
            return validate_http_url(url_override)
        return resolve_download_url(
            spec,
            custom_download_urls=self._custom_download_urls,
            hf_endpoint=self._custom_hf_endpoint,
        )

    def _managed_roots(self) -> tuple[Path, ...]:
        return (
            self._paths.models.resolve(),
            self._paths.bin.resolve(),
            self._paths.envs.resolve(),
            self._paths.cache.resolve(),
        )

    def _build_client(self, *, url: str, privacy_lock_getter: Callable[[], bool]) -> httpx.Client:
        del url  # Routing & loopback bypass are evaluated per-request (including redirects) in transport.
        transport = OfflineGuardedTransport(
            privacy_lock_getter=privacy_lock_getter,
            network_config_getter=self._network_config_getter,
            allowed_lan_hosts=self._allowed_lan_hosts,
        )
        return httpx.Client(
            transport=transport,
            trust_env=False,
            follow_redirects=True,
            timeout=httpx.Timeout(
                connect=self._timeout_sec, read=self._timeout_sec, write=self._timeout_sec, pool=10.0
            ),
            headers={"User-Agent": USER_AGENT},
        )

    def _emit_progress(
        self,
        callback: ProgressCallback | None,
        progress: AssetDownloadProgress,
    ) -> AssetDownloadProgress:
        if callback is not None:
            callback(progress)
        return progress

    def download_asset(
        self,
        asset_or_id: ManagedAssetSpec | str,
        *,
        url_override: str | None = None,
        expected_sha256: str | None = None,
        allow_unverified: bool = False,
        progress_callback: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
        privacy_lock: bool | None = None,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        tar_executable: Path | str | None = None,
        uv_executable: Path | str | None = None,
    ) -> AssetDownloadProgress:
        """Download, verify SHA-256, and atomically install a managed asset."""
        spec = self.get_spec(asset_or_id)
        recipe = self._recipe_for(spec)

        def _lock_getter() -> bool:
            if privacy_lock is None:
                return self._privacy_lock
            return bool(privacy_lock)

        effective_lock = _lock_getter()
        target_path = self.target_path_for(spec)

        if self.is_readonly_path(target_path):
            err = ReadOnlyAssetError(f"Refusing to overwrite read-only asset location: {target_path}")
            self._emit_progress(
                progress_callback,
                AssetDownloadProgress(
                    asset_id=spec.asset_id,
                    status=AssetInstallStatus.ERROR,
                    message=str(err),
                ),
            )
            raise err

        if recipe.archive_format == "component_env":
            return self._install_component_env(
                spec,
                recipe,
                target_path,
                url_override=url_override,
                progress_callback=progress_callback,
                cancel_event=cancel_event,
                privacy_lock=effective_lock,
                uv_executable=uv_executable,
            )

        url = self.resolve_url_for(spec, url_override=url_override)

        # For hf_repo assets, transparently support either multi-file HF repo download OR
        # user-supplied custom archive URLs (.tar.bz2 / .zip / .7z / .tar.gz / .tar).
        effective_recipe = recipe
        if recipe.archive_format == "hf_repo":
            override_archive_fmt = infer_archive_format_from_url(url)
            if override_archive_fmt is not None:
                effective_recipe = AssetInstallRecipe(
                    asset_id=recipe.asset_id,
                    archive_format=override_archive_fmt,
                    required_rel_paths=recipe.required_rel_paths,
                    strip_top_dir=True,
                    flatten_member_names=recipe.flatten_member_names,
                    env_packages=recipe.env_packages,
                    hf_files=recipe.hf_files,
                )
            else:
                if not recipe.hf_files:
                    err = AssetDownloadError(
                        f"Asset {spec.asset_id!r} uses hf_repo format without static hf_files; "
                        "use download_hf_repo_files() with fetched repository tree entries."
                    )
                    self._emit_progress(
                        progress_callback,
                        AssetDownloadProgress(
                            asset_id=spec.asset_id,
                            status=AssetInstallStatus.ERROR,
                            message=str(err),
                        ),
                    )
                    raise err
                return self.download_hf_repo_files(
                    spec.hf_repo_id,
                    recipe.hf_files,
                    target_path,
                    asset_id=spec.asset_id,
                    hf_endpoint=self._custom_hf_endpoint,
                    base_override_url=url,
                    engine=spec.engine,
                    version=spec.version,
                    license_spdx=spec.license_spdx,
                    required_rel_paths=recipe.required_rel_paths,
                    progress_cb=progress_callback,
                    cancel_event=cancel_event,
                    privacy_lock=privacy_lock,
                    chunk_size=chunk_size,
                )

        try:
            assert_url_allowed_by_privacy_lock(
                url,
                privacy_lock=effective_lock,
                allowed_lan_hosts=self._allowed_lan_hosts,
            )
        except OfflinePrivacyBlockedError as exc:
            self._emit_progress(
                progress_callback,
                AssetDownloadProgress(
                    asset_id=spec.asset_id,
                    status=AssetInstallStatus.ERROR,
                    total_bytes=spec.size_bytes,
                    message=str(exc),
                ),
            )
            raise

        digest_expected = (expected_sha256 if expected_sha256 is not None else spec.sha256).strip().lower()
        if not digest_expected and not allow_unverified:
            err = AssetChecksumError(
                f"Asset {spec.asset_id!r} has no SHA-256 digest configured; refusing unverified download."
            )
            self._emit_progress(
                progress_callback,
                AssetDownloadProgress(
                    asset_id=spec.asset_id,
                    status=AssetInstallStatus.ERROR,
                    message=str(err),
                ),
            )
            raise err

        part_path = self.part_path_for(spec)
        part_path.parent.mkdir(parents=True, exist_ok=True)

        if cancel_event is not None and cancel_event.is_set():
            existing_bytes = part_path.stat().st_size if part_path.is_file() else 0
            self._emit_progress(
                progress_callback,
                AssetDownloadProgress(
                    asset_id=spec.asset_id,
                    status=AssetInstallStatus.CANCELLED,
                    downloaded_bytes=existing_bytes,
                    total_bytes=spec.size_bytes,
                    message="Download cancelled before start",
                ),
            )
            raise AssetDownloadCancelledError(f"Download cancelled for {spec.asset_id!r}")

        downloaded_bytes, total_bytes = self._stream_to_part(
            asset_id=spec.asset_id,
            expected_size=spec.size_bytes,
            url=url,
            part_path=part_path,
            privacy_lock_getter=_lock_getter,
            chunk_size=max(1024, int(chunk_size)),
            progress_callback=progress_callback,
            cancel_event=cancel_event,
        )

        # Verify SHA-256 strictly BEFORE touching target_path.
        self._emit_progress(
            progress_callback,
            AssetDownloadProgress(
                asset_id=spec.asset_id,
                status=AssetInstallStatus.VERIFYING,
                downloaded_bytes=downloaded_bytes,
                total_bytes=total_bytes,
                message="Verifying SHA-256 checksum",
            ),
        )
        actual_sha256 = compute_file_sha256(part_path)
        if digest_expected and not hmac.compare_digest(actual_sha256, digest_expected):
            part_path.unlink(missing_ok=True)
            msg = f"SHA-256 mismatch for {spec.asset_id!r}: expected {digest_expected}, got {actual_sha256}"
            self._emit_progress(
                progress_callback,
                AssetDownloadProgress(
                    asset_id=spec.asset_id,
                    status=AssetInstallStatus.CORRUPTED,
                    downloaded_bytes=downloaded_bytes,
                    total_bytes=total_bytes,
                    message=msg,
                ),
            )
            raise AssetChecksumError(msg)

        # Atomic install / safe archive extraction.
        try:
            self._install_verified_part(
                spec=spec,
                recipe=effective_recipe,
                part_path=part_path,
                target_path=target_path,
                source_url=url,
                sha256=actual_sha256,
                tar_executable=tar_executable,
            )
        except Exception as exc:
            self._emit_progress(
                progress_callback,
                AssetDownloadProgress(
                    asset_id=spec.asset_id,
                    status=AssetInstallStatus.ERROR,
                    downloaded_bytes=downloaded_bytes,
                    total_bytes=total_bytes,
                    message=str(exc),
                ),
            )
            raise

        return self._emit_progress(
            progress_callback,
            AssetDownloadProgress(
                asset_id=spec.asset_id,
                status=AssetInstallStatus.INSTALLED,
                downloaded_bytes=downloaded_bytes,
                total_bytes=max(total_bytes, downloaded_bytes),
                speed_bps=0.0,
                message="Installed and verified",
                local_path=str(target_path),
            ),
        )

    def download_hf_repo_files(
        self,
        repo_id: str,
        files: Sequence[HfRepoFileEntry | AssetFileEntry],
        target_dir: Path,
        *,
        asset_id: str,
        hf_endpoint: str = "",
        base_override_url: str = "",
        engine: str = "",
        version: str = "hf",
        license_spdx: str = "",
        required_rel_paths: Sequence[str] = (),
        progress_cb: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
        privacy_lock: bool | None = None,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
    ) -> AssetDownloadProgress:
        """Download multiple files from a Hugging Face repo with Range resume, SHA-256 verify, and atomic swap."""
        if not files:
            err = AssetDownloadError(f"No files specified for Hugging Face repository {repo_id!r}")
            self._emit_progress(
                progress_cb,
                AssetDownloadProgress(asset_id=asset_id, status=AssetInstallStatus.ERROR, message=str(err)),
            )
            raise err

        def _lock_getter() -> bool:
            if privacy_lock is None:
                return self._privacy_lock
            return bool(privacy_lock)

        effective_lock = _lock_getter()
        target_resolved = target_dir.expanduser().resolve()
        if self.is_readonly_path(target_resolved):
            err = ReadOnlyAssetError(f"Refusing to overwrite read-only asset location: {target_resolved}")
            self._emit_progress(
                progress_cb,
                AssetDownloadProgress(asset_id=asset_id, status=AssetInstallStatus.ERROR, message=str(err)),
            )
            raise err

        effective_hf = hf_endpoint.strip() or self._custom_hf_endpoint
        staging_dir = target_resolved.parent / f"{target_resolved.name}.wield-staging"
        staging_resolved = staging_dir.resolve()

        # Validate EVERY file path and enforce Offline Privacy Lock BEFORE touching disk or network.
        plan: list[tuple[str, int, str, str, Path, Path]] = []
        total_expected = 0
        for raw_entry in files:
            raw_rel, size_bytes, expected_sha = _normalize_hf_file_entry(raw_entry)
            rel_posix = validate_archive_member_path(raw_rel)
            if not rel_posix.parts:
                raise UnsafeArchiveError(f"Empty Hugging Face file entry in {repo_id!r}: {raw_rel!r}")
            rel_str = rel_posix.as_posix()
            staged_path = staging_resolved.joinpath(*rel_posix.parts).resolve()
            if not staged_path.is_relative_to(staging_resolved):
                raise UnsafeArchiveError(f"Hugging Face file entry escapes staging directory: {raw_rel!r}")
            part_path = staged_path.with_name(f"{staged_path.name}.wield.part")
            file_url = build_hf_file_url(
                repo_id,
                rel_str,
                hf_endpoint=effective_hf,
                base_override_url=base_override_url,
            )
            try:
                assert_url_allowed_by_privacy_lock(
                    file_url,
                    privacy_lock=effective_lock,
                    allowed_lan_hosts=self._allowed_lan_hosts,
                )
            except OfflinePrivacyBlockedError as exc:
                self._emit_progress(
                    progress_cb,
                    AssetDownloadProgress(
                        asset_id=asset_id,
                        status=AssetInstallStatus.ERROR,
                        total_bytes=total_expected,
                        message=str(exc),
                    ),
                )
                raise
            total_expected += size_bytes
            plan.append((rel_str, size_bytes, expected_sha, file_url, staged_path, part_path))

        if cancel_event is not None and cancel_event.is_set():
            existing_staged = _staging_dir_bytes(staging_resolved)
            self._emit_progress(
                progress_cb,
                AssetDownloadProgress(
                    asset_id=asset_id,
                    status=AssetInstallStatus.CANCELLED,
                    downloaded_bytes=existing_staged,
                    total_bytes=total_expected,
                    message="Download cancelled before start",
                ),
            )
            raise AssetDownloadCancelledError(f"Download cancelled for {asset_id!r}")

        staging_resolved.mkdir(parents=True, exist_ok=True)

        # Resume awareness: skip files already completed & valid inside <target>.wield-staging/.
        completed_bytes = 0
        verified_hashes: dict[str, str] = {}
        pending: list[tuple[str, int, str, str, Path, Path]] = []

        for item in plan:
            rel_str, expected_size, expected_sha, _url, staged_path, _part_path = item
            if staged_path.is_file() and staged_path.stat().st_size > 0:
                actual_sha = compute_file_sha256(staged_path)
                size_on_disk = staged_path.stat().st_size
                if expected_sha and hmac.compare_digest(actual_sha, expected_sha):
                    completed_bytes += size_on_disk
                    verified_hashes[rel_str] = actual_sha
                    continue
                if not expected_sha and (expected_size <= 0 or size_on_disk == expected_size):
                    completed_bytes += size_on_disk
                    verified_hashes[rel_str] = actual_sha
                    continue
                staged_path.unlink(missing_ok=True)
            pending.append(item)

        total_files = len(plan)
        done_count = total_files - len(pending)

        for offset_idx, (rel_str, expected_size, expected_sha, file_url, staged_path, part_path) in enumerate(
            pending,
            start=1,
        ):
            file_num = done_count + offset_idx
            if cancel_event is not None and cancel_event.is_set():
                existing_part = part_path.stat().st_size if part_path.is_file() else 0
                self._emit_progress(
                    progress_cb,
                    AssetDownloadProgress(
                        asset_id=asset_id,
                        status=AssetInstallStatus.CANCELLED,
                        downloaded_bytes=completed_bytes + existing_part,
                        total_bytes=max(total_expected, completed_bytes + existing_part),
                        message="Download cancelled",
                    ),
                )
                raise AssetDownloadCancelledError(f"Download cancelled for {asset_id!r}")

            staged_path.parent.mkdir(parents=True, exist_ok=True)
            base_completed = completed_bytes

            def _per_file_progress(
                prog: AssetDownloadProgress,
                *,
                _base: int = base_completed,
                _rel: str = rel_str,
                _num: int = file_num,
            ) -> None:
                agg_downloaded = _base + prog.downloaded_bytes
                agg_total = max(total_expected, _base + prog.total_bytes, agg_downloaded)
                if prog.status == AssetInstallStatus.DOWNLOADING:
                    msg = f"Downloading {_rel} ({_num}/{total_files})"
                elif prog.status == AssetInstallStatus.CANCELLED:
                    msg = f"Cancelled while downloading {_rel}"
                else:
                    msg = prog.message
                self._emit_progress(
                    progress_cb,
                    AssetDownloadProgress(
                        asset_id=asset_id,
                        status=prog.status,
                        downloaded_bytes=agg_downloaded,
                        total_bytes=agg_total,
                        speed_bps=prog.speed_bps,
                        message=msg,
                    ),
                )

            file_downloaded, _file_total = self._stream_to_part(
                asset_id=asset_id,
                expected_size=expected_size,
                url=file_url,
                part_path=part_path,
                privacy_lock_getter=_lock_getter,
                chunk_size=max(1024, int(chunk_size)),
                progress_callback=_per_file_progress,
                cancel_event=cancel_event,
            )

            self._emit_progress(
                progress_cb,
                AssetDownloadProgress(
                    asset_id=asset_id,
                    status=AssetInstallStatus.VERIFYING,
                    downloaded_bytes=completed_bytes + file_downloaded,
                    total_bytes=max(total_expected, completed_bytes + file_downloaded),
                    message=f"Verifying {rel_str} ({file_num}/{total_files})",
                ),
            )
            actual_sha = compute_file_sha256(part_path)
            if expected_sha and not hmac.compare_digest(actual_sha, expected_sha):
                part_path.unlink(missing_ok=True)
                msg = f"SHA-256 mismatch for {asset_id!r} ({rel_str}): expected {expected_sha}, got {actual_sha}"
                self._emit_progress(
                    progress_cb,
                    AssetDownloadProgress(
                        asset_id=asset_id,
                        status=AssetInstallStatus.CORRUPTED,
                        downloaded_bytes=completed_bytes,
                        total_bytes=max(total_expected, completed_bytes),
                        message=msg,
                    ),
                )
                raise AssetChecksumError(msg)

            os.replace(part_path, staged_path)
            completed_bytes += staged_path.stat().st_size
            verified_hashes[rel_str] = actual_sha

        _verify_required_rel_paths(staging_resolved, required_rel_paths)
        source_url = (
            validate_http_url(base_override_url)
            if base_override_url.strip()
            else f"{(validate_http_url(effective_hf.rstrip('/')) if effective_hf else 'https://huggingface.co')}/{repo_id}"
        )
        _write_asset_marker(
            staging_resolved,
            asset_id=asset_id,
            version=version,
            engine=engine,
            source_url=source_url,
            hf_repo_id=repo_id,
            license_spdx=license_spdx,
            file_hashes=verified_hashes,
            disk_bytes=completed_bytes,
        )
        _atomic_swap_directory(staging_resolved, target_resolved)

        return self._emit_progress(
            progress_cb,
            AssetDownloadProgress(
                asset_id=asset_id,
                status=AssetInstallStatus.INSTALLED,
                downloaded_bytes=completed_bytes,
                total_bytes=max(total_expected, completed_bytes),
                speed_bps=0.0,
                message="Installed and verified",
                local_path=str(target_resolved),
            ),
        )

    def download_gguf_variant(
        self,
        repo_id: str,
        variant: GgufQuantVariant,
        target_dir: Path,
        *,
        asset_id: str,
        hf_endpoint: str = "",
        base_override_url: str = "",
        license_spdx: str = "",
        progress_cb: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
        privacy_lock: bool | None = None,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
    ) -> AssetDownloadProgress:
        """Download a single or split-shard `GgufQuantVariant` into `<models_dir>/llm/<slug>/`."""
        if not variant.files:
            err = AssetDownloadError(f"GGUF variant {variant.quant_label!r} in {repo_id!r} has no files to download")
            self._emit_progress(
                progress_cb,
                AssetDownloadProgress(asset_id=asset_id, status=AssetInstallStatus.ERROR, message=str(err)),
            )
            raise err
        return self.download_hf_repo_files(
            repo_id,
            variant.files,
            target_dir,
            asset_id=asset_id,
            hf_endpoint=hf_endpoint,
            base_override_url=base_override_url,
            engine="gguf",
            version=variant.quant_label or "hf",
            license_spdx=license_spdx,
            required_rel_paths=tuple(entry.path for entry in variant.files),
            progress_cb=progress_cb,
            cancel_event=cancel_event,
            privacy_lock=privacy_lock,
            chunk_size=chunk_size,
        )

    def _stream_to_part(
        self,
        *,
        asset_id: str,
        expected_size: int,
        url: str,
        part_path: Path,
        privacy_lock_getter: Callable[[], bool],
        chunk_size: int,
        progress_callback: ProgressCallback | None,
        cancel_event: threading.Event | None,
    ) -> tuple[int, int]:
        with self._build_client(url=url, privacy_lock_getter=privacy_lock_getter) as client:
            for attempt in range(2):
                existing_size = part_path.stat().st_size if part_path.is_file() else 0
                headers: dict[str, str] = {}
                if existing_size > 0 and attempt == 0:
                    headers["Range"] = f"bytes={existing_size}-"

                try:
                    with client.stream("GET", url, headers=headers) as response:
                        status = response.status_code
                        if status == 416 and existing_size > 0:
                            _, _, range_total = _parse_content_range(response.headers.get("Content-Range"))
                            if range_total is not None and range_total == existing_size:
                                return existing_size, range_total
                            if range_total is None and expected_size > 0 and existing_size == expected_size:
                                return existing_size, existing_size
                            part_path.unlink(missing_ok=True)
                            continue

                        if status not in {200, 206}:
                            raise AssetDownloadError(f"HTTP {status} downloading {asset_id!r} from {url}")

                        open_mode = "wb"
                        downloaded = 0
                        total_bytes = expected_size

                        if status == 206 and existing_size > 0:
                            range_start, _, range_total = _parse_content_range(response.headers.get("Content-Range"))
                            if range_start == existing_size:
                                open_mode = "ab"
                                downloaded = existing_size
                                if range_total is not None:
                                    total_bytes = range_total
                                elif content_len := response.headers.get("Content-Length"):
                                    with contextlib.suppress(ValueError):
                                        total_bytes = existing_size + int(content_len)
                            else:
                                # Server returned unexpected range start; restart cleanly from 0.
                                open_mode = "wb"
                                downloaded = 0
                                if range_total is not None:
                                    total_bytes = range_total
                        else:
                            if content_len := response.headers.get("Content-Length"):
                                with contextlib.suppress(ValueError):
                                    total_bytes = int(content_len)

                        started_at = time.monotonic()
                        session_bytes = 0
                        self._emit_progress(
                            progress_callback,
                            AssetDownloadProgress(
                                asset_id=asset_id,
                                status=AssetInstallStatus.DOWNLOADING,
                                downloaded_bytes=downloaded,
                                total_bytes=total_bytes,
                                speed_bps=0.0,
                                message="Resuming download" if open_mode == "ab" else "Downloading",
                            ),
                        )

                        with part_path.open(open_mode) as sink:
                            for chunk in response.iter_bytes(chunk_size=chunk_size):
                                if cancel_event is not None and cancel_event.is_set():
                                    sink.flush()
                                    os.fsync(sink.fileno())
                                    self._emit_progress(
                                        progress_callback,
                                        AssetDownloadProgress(
                                            asset_id=asset_id,
                                            status=AssetInstallStatus.CANCELLED,
                                            downloaded_bytes=downloaded,
                                            total_bytes=total_bytes,
                                            speed_bps=0.0,
                                            message="Download cancelled",
                                        ),
                                    )
                                    raise AssetDownloadCancelledError(f"Download cancelled for {asset_id!r}")
                                if not chunk:
                                    continue
                                sink.write(chunk)
                                downloaded += len(chunk)
                                session_bytes += len(chunk)
                                elapsed = max(time.monotonic() - started_at, 1e-6)
                                speed_bps = session_bytes / elapsed
                                self._emit_progress(
                                    progress_callback,
                                    AssetDownloadProgress(
                                        asset_id=asset_id,
                                        status=AssetInstallStatus.DOWNLOADING,
                                        downloaded_bytes=downloaded,
                                        total_bytes=max(total_bytes, downloaded) if total_bytes > 0 else 0,
                                        speed_bps=round(speed_bps, 2),
                                        message="Downloading",
                                    ),
                                )
                            sink.flush()
                            os.fsync(sink.fileno())

                        return downloaded, max(total_bytes, downloaded)
                except OfflinePrivacyBlockedError as exc:
                    self._emit_progress(
                        progress_callback,
                        AssetDownloadProgress(
                            asset_id=asset_id,
                            status=AssetInstallStatus.ERROR,
                            message=str(exc),
                        ),
                    )
                    raise
                except (AssetDownloadCancelledError, AssetDownloadError):
                    raise
                except httpx.HTTPError as exc:
                    msg = f"Network error downloading {asset_id!r}: {exc}"
                    self._emit_progress(
                        progress_callback,
                        AssetDownloadProgress(
                            asset_id=asset_id,
                            status=AssetInstallStatus.ERROR,
                            message=msg,
                        ),
                    )
                    raise AssetDownloadError(msg) from exc

        raise AssetDownloadError(f"Failed to download {asset_id!r} after range retry")

    def _install_verified_part(
        self,
        *,
        spec: ManagedAssetSpec,
        recipe: AssetInstallRecipe,
        part_path: Path,
        target_path: Path,
        source_url: str,
        sha256: str,
        tar_executable: Path | str | None,
    ) -> None:
        fmt = recipe.archive_format
        if fmt == "file":
            target_path.parent.mkdir(parents=True, exist_ok=True)
            os.replace(part_path, target_path)
            return

        try:
            if fmt == "zip":
                extract_zip_safe(
                    part_path,
                    target_path,
                    strip_top_dir=recipe.strip_top_dir,
                    flatten_member_names=recipe.flatten_member_names,
                    required_rel_paths=recipe.required_rel_paths,
                )
            elif fmt in {"tar.bz2", "tar.gz", "tar"}:
                extract_tar_safe(
                    part_path,
                    target_path,
                    strip_top_dir=recipe.strip_top_dir,
                    required_rel_paths=recipe.required_rel_paths,
                )
            elif fmt == "7z":
                extract_7z_safe(
                    part_path,
                    target_path,
                    tar_executable=tar_executable,
                    required_rel_paths=recipe.required_rel_paths,
                )
            else:
                raise AssetDownloadError(f"Unsupported archive format {fmt!r} for {spec.asset_id!r}")
            _write_asset_marker(
                target_path,
                asset_id=spec.asset_id,
                version=spec.version,
                engine=spec.engine,
                source_url=source_url,
                sha256=sha256,
                hf_repo_id=spec.hf_repo_id,
            )
        finally:
            part_path.unlink(missing_ok=True)

    def _cleanup_incomplete_component_env(self, target_path: Path) -> None:
        """Safely remove an incomplete managed component env directory after failure or cancellation."""
        if not target_path.exists():
            return
        if self.is_readonly_path(target_path):
            return
        resolved = target_path.resolve()
        if not any(resolved != root and resolved.is_relative_to(root) for root in self._managed_roots()):
            return
        if target_path.is_dir() and not target_path.is_symlink():
            shutil.rmtree(target_path, ignore_errors=True)

    def _install_component_env(
        self,
        spec: ManagedAssetSpec,
        recipe: AssetInstallRecipe,
        target_path: Path,
        *,
        url_override: str | None,
        progress_callback: ProgressCallback | None,
        cancel_event: threading.Event | None,
        privacy_lock: bool,
        uv_executable: Path | str | None,
    ) -> AssetDownloadProgress:
        index_url = self.resolve_url_for(spec, url_override=url_override)
        torch_backend = recipe.torch_backend.strip()
        normalized_index = index_url.strip().rstrip("/")
        normalized_official = spec.official_url.strip().rstrip("/")
        has_custom_index = bool(
            normalized_index != normalized_official
            and normalized_index.lower() != "https://pypi.org/simple"
            and not _is_pytorch_wheel_host(index_url)
        )
        urls_to_check = [index_url]
        if torch_backend:
            urls_to_check.extend(["https://download.pytorch.org/whl", "https://pypi.org/simple"])
        try:
            for candidate_url in urls_to_check:
                assert_url_allowed_by_privacy_lock(
                    candidate_url,
                    privacy_lock=privacy_lock,
                    allowed_lan_hosts=self._allowed_lan_hosts,
                )
        except OfflinePrivacyBlockedError as exc:
            self._emit_progress(
                progress_callback,
                AssetDownloadProgress(
                    asset_id=spec.asset_id,
                    status=AssetInstallStatus.ERROR,
                    message=str(exc),
                ),
            )
            raise

        for pkg_spec in recipe.env_packages:
            norm = _normalize_pkg_name(pkg_spec)
            if norm in FORBIDDEN_COMPONENT_PACKAGES:
                raise AssetDownloadError(
                    f"Component environment {spec.asset_id!r} references forbidden package: {pkg_spec!r}"
                )

        if cancel_event is not None and cancel_event.is_set():
            self._emit_progress(
                progress_callback,
                AssetDownloadProgress(
                    asset_id=spec.asset_id,
                    status=AssetInstallStatus.CANCELLED,
                    message="Component env installation cancelled",
                ),
            )
            raise AssetDownloadCancelledError(f"Installation cancelled for {spec.asset_id!r}")

        uv_exe = str(uv_executable) if uv_executable is not None else shutil.which("uv")
        if not uv_exe:
            raise AssetDownloadError("`uv` executable not found; unable to provision isolated component env.")

        self._emit_progress(
            progress_callback,
            AssetDownloadProgress(
                asset_id=spec.asset_id,
                status=AssetInstallStatus.DOWNLOADING,
                total_bytes=spec.size_bytes,
                message=f"Creating isolated Python 3.12 env for {spec.asset_id}",
            ),
        )

        target_path.parent.mkdir(parents=True, exist_ok=True)
        index_host = urlsplit(index_url).hostname or ""
        if privacy_lock or is_loopback_host(index_host):
            # Loopback or offline-locked install: strip all proxy env vars so traffic stays strictly local.
            sub_env = build_subprocess_proxy_env(
                os.environ,
                NetworkConfig(proxy_mode="direct"),
                privacy_lock=False,
            )
        else:
            net_cfg = (
                self._network_config_getter()
                if self._network_config_getter is not None
                else NetworkConfig(proxy_mode="direct")
            )
            sub_env = build_subprocess_proxy_env(os.environ, net_cfg, privacy_lock=False)

        venv_cmd = [uv_exe, "venv", "--clear", "--python", "3.12"]
        if privacy_lock:
            venv_cmd.append("--no-python-downloads")
        venv_cmd.append(str(target_path))

        venv_res = subprocess.run(
            venv_cmd,
            env=sub_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            creationflags=_subprocess_creationflags(),
            check=False,
        )
        if venv_res.returncode != 0:
            self._cleanup_incomplete_component_env(target_path)
            detail = venv_res.stderr.strip() or venv_res.stdout.strip() or f"exit code {venv_res.returncode}"
            msg = f"uv venv failed for {spec.asset_id!r}: {detail}"
            self._emit_progress(
                progress_callback,
                AssetDownloadProgress(
                    asset_id=spec.asset_id,
                    status=AssetInstallStatus.ERROR,
                    total_bytes=spec.size_bytes,
                    message=msg,
                ),
            )
            raise AssetDownloadError(msg)

        venv_python = self._venv_python_in_dir(target_path)
        if not venv_python.is_file():
            self._cleanup_incomplete_component_env(target_path)
            msg = f"Isolated env created without python executable: {venv_python}"
            self._emit_progress(
                progress_callback,
                AssetDownloadProgress(
                    asset_id=spec.asset_id,
                    status=AssetInstallStatus.ERROR,
                    total_bytes=spec.size_bytes,
                    message=msg,
                ),
            )
            raise AssetDownloadError(msg)

        if cancel_event is not None and cancel_event.is_set():
            self._cleanup_incomplete_component_env(target_path)
            self._emit_progress(
                progress_callback,
                AssetDownloadProgress(
                    asset_id=spec.asset_id,
                    status=AssetInstallStatus.CANCELLED,
                    message="Component env installation cancelled",
                ),
            )
            raise AssetDownloadCancelledError(f"Installation cancelled for {spec.asset_id!r}")

        if recipe.env_packages:
            if torch_backend:
                # CRITICAL: Use `uv --torch-backend` rather than `--extra-index-url` because
                # `uv` gives `--extra-index-url` higher priority than `--index-url` and silently
                # installs CPU-only PyTorch wheels from PyPI. Never pass `--default-index` for
                # official PyPI or PyTorch wheel hosts so non-torch packages resolve from PyPI.
                install_cmd = [
                    uv_exe,
                    "pip",
                    "install",
                    "--color",
                    "never",
                    "-v",
                    "--python",
                    str(venv_python),
                    "--torch-backend",
                    torch_backend,
                ]
                if has_custom_index:
                    install_cmd.extend(["--default-index", index_url])
                install_cmd.extend(recipe.env_packages)
                install_message = (
                    "正在安装 PyTorch CUDA 依赖包（首次约 2 GB）... / "
                    "Installing PyTorch CUDA packages (~2 GB on first run)..."
                )
            else:
                install_cmd = [
                    uv_exe,
                    "pip",
                    "install",
                    "--color",
                    "never",
                    "-v",
                    "--python",
                    str(venv_python),
                    "--index-url",
                    index_url,
                    *recipe.env_packages,
                ]
                install_message = (
                    f"正在安装隔离环境依赖包 ({spec.asset_id})... / Installing packages for {spec.asset_id}..."
                )

            effective_total = max(0, int(spec.size_bytes))
            self._emit_progress(
                progress_callback,
                AssetDownloadProgress(
                    asset_id=spec.asset_id,
                    status=AssetInstallStatus.DOWNLOADING,
                    total_bytes=effective_total,
                    message=install_message,
                ),
            )

            install_started_ts = time.monotonic()
            state_lock = threading.Lock()
            stage = "resolving"
            stage_message = "正在解析依赖包..."
            featured_pkg_priority = 0
            high_water_bytes = 0
            last_emitted_bytes = 0
            last_emitted_stage = ""
            last_emit_ts = 0.0
            transfer_started_ts: float | None = None
            io_samples: deque[tuple[float, int]] = deque()
            last_speed_bps = 0.0

            def _build_live_message(cur_stage: str, cur_stage_msg: str, elapsed_sec: float) -> str:
                elapsed_int = max(0, int(elapsed_sec))
                if cur_stage == "resolving":
                    return f"正在解析依赖包（已用 {elapsed_int}s）..."
                return f"{cur_stage_msg}（已用 {elapsed_int}s）"

            def _compute_clamped_bytes(cur_stage: str, io_bytes: int, prev_high: int) -> int:
                if cur_stage == "resolving":
                    return 0
                if effective_total > 0:
                    upper = max(1, effective_total - 1)
                    if cur_stage == "installing":
                        floor_bytes = int(effective_total * 0.94)
                        return min(max(io_bytes, prev_high, floor_bytes), upper)
                    if cur_stage == "installed":
                        floor_bytes = int(effective_total * 0.98)
                        return min(max(io_bytes, prev_high, floor_bytes), upper)
                    if io_bytes > 0:
                        return min(max(io_bytes, prev_high), upper)
                    return prev_high
                return max(io_bytes, prev_high)

            def _update_speed_locked(now: float, io_bytes: int, cur_stage: str) -> float:
                nonlocal last_speed_bps
                if cur_stage in ("resolving", "installed"):
                    last_speed_bps = 0.0
                    return 0.0
                if io_bytes > 0 or io_samples:
                    io_samples.append((now, io_bytes))
                    while len(io_samples) > 2 and (now - io_samples[1][0]) >= _UV_SPEED_WINDOW_SEC:
                        io_samples.popleft()
                    if len(io_samples) >= 2:
                        oldest_ts, oldest_bytes = io_samples[0]
                        dt = now - oldest_ts
                        delta = max(0, io_bytes - oldest_bytes)
                        if dt > 1e-6:
                            last_speed_bps = delta / dt
                    elif io_bytes > 0:
                        base_ts = transfer_started_ts if transfer_started_ts is not None else install_started_ts
                        dt = now - base_ts
                        last_speed_bps = (io_bytes / dt) if dt >= 0.05 else 0.0
                return last_speed_bps

            def _on_uv_output_line(line: str) -> None:
                nonlocal stage, stage_message, featured_pkg_priority, high_water_bytes
                nonlocal last_emitted_bytes, last_emitted_stage, last_emit_ts, transfer_started_ts
                if cancel_event is not None and cancel_event.is_set():
                    return
                parsed = parse_uv_progress_line(line)
                if parsed is None:
                    return
                new_stage, new_msg = parsed
                now = time.monotonic()
                elapsed_sec = max(0.0, now - install_started_ts)
                snapshot: AssetDownloadProgress | None = None

                with state_lock:
                    cur_order = _UV_STAGE_ORDER.get(stage, 0)
                    new_order = _UV_STAGE_ORDER.get(new_stage, 0)
                    if new_order < cur_order:
                        return

                    stage_changed = new_stage != stage
                    priority_upgraded = False
                    msg_changed = False

                    if new_stage == "downloading":
                        pkg_prio = _uv_package_display_priority(new_msg)
                        if stage_changed:
                            stage = new_stage
                            stage_message = new_msg
                            featured_pkg_priority = pkg_prio
                            msg_changed = True
                        elif pkg_prio > featured_pkg_priority:
                            stage_message = new_msg
                            featured_pkg_priority = pkg_prio
                            priority_upgraded = True
                            msg_changed = True
                        elif pkg_prio == featured_pkg_priority and new_msg != stage_message:
                            stage_message = new_msg
                            msg_changed = True
                    else:
                        if stage_changed:
                            stage = new_stage
                        if new_msg != stage_message:
                            stage_message = new_msg
                            msg_changed = True

                    if stage != "resolving" and transfer_started_ts is None:
                        transfer_started_ts = now

                    clamped = _compute_clamped_bytes(stage, high_water_bytes, high_water_bytes)
                    high_water_bytes = max(high_water_bytes, clamped)

                    should_emit = (
                        stage != last_emitted_stage
                        or priority_upgraded
                        or (msg_changed and (now - last_emit_ts) >= _UV_PROGRESS_EMIT_INTERVAL_SEC)
                    )
                    if should_emit:
                        last_emit_ts = now
                        last_emitted_stage = stage
                        last_emitted_bytes = clamped
                        snapshot = AssetDownloadProgress(
                            asset_id=spec.asset_id,
                            status=AssetInstallStatus.DOWNLOADING,
                            downloaded_bytes=clamped,
                            total_bytes=effective_total,
                            speed_bps=0.0 if stage in ("resolving", "installed") else last_speed_bps,
                            message=_build_live_message(stage, stage_message, elapsed_sec),
                        )

                if snapshot is not None:
                    self._emit_progress(progress_callback, snapshot)

            def _on_uv_poll(proc: subprocess.Popen[bytes], elapsed_sec: float) -> None:
                nonlocal high_water_bytes, last_emitted_bytes, last_emitted_stage, last_emit_ts, transfer_started_ts
                if cancel_event is not None and cancel_event.is_set():
                    return
                raw_pid = getattr(proc, "pid", 0)
                pid = raw_pid if isinstance(raw_pid, int) and raw_pid > 0 else 0
                io_bytes = _read_process_io_write_bytes(pid)
                now = time.monotonic()
                snapshot: AssetDownloadProgress | None = None

                with state_lock:
                    cur_stage = stage
                    cur_msg = stage_message
                    if cur_stage != "resolving" and transfer_started_ts is None:
                        transfer_started_ts = now
                    clamped = _compute_clamped_bytes(cur_stage, io_bytes, high_water_bytes)
                    high_water_bytes = max(high_water_bytes, clamped)
                    speed = _update_speed_locked(now, io_bytes, cur_stage)

                    bytes_changed = clamped != last_emitted_bytes
                    stage_changed = cur_stage != last_emitted_stage
                    interval_elapsed = (now - last_emit_ts) >= _UV_POLL_EMIT_MIN_INTERVAL_SEC
                    if bytes_changed or stage_changed or interval_elapsed:
                        last_emit_ts = now
                        last_emitted_stage = cur_stage
                        last_emitted_bytes = clamped
                        snapshot = AssetDownloadProgress(
                            asset_id=spec.asset_id,
                            status=AssetInstallStatus.DOWNLOADING,
                            downloaded_bytes=clamped,
                            total_bytes=effective_total,
                            speed_bps=speed,
                            message=_build_live_message(cur_stage, cur_msg, elapsed_sec),
                        )

                if snapshot is not None:
                    self._emit_progress(progress_callback, snapshot)

            try:
                install_rc, install_stdout, install_stderr, was_cancelled = _run_cancellable_subprocess(
                    install_cmd,
                    env=sub_env,
                    cancel_event=cancel_event,
                    on_output_line=_on_uv_output_line,
                    on_poll=_on_uv_poll,
                )
            except OSError as exc:
                self._cleanup_incomplete_component_env(target_path)
                msg = f"uv pip install failed to start for {spec.asset_id!r}: {exc}"
                self._emit_progress(
                    progress_callback,
                    AssetDownloadProgress(
                        asset_id=spec.asset_id,
                        status=AssetInstallStatus.ERROR,
                        total_bytes=spec.size_bytes,
                        message=msg,
                    ),
                )
                raise AssetDownloadError(msg) from exc

            if was_cancelled:
                self._cleanup_incomplete_component_env(target_path)
                self._emit_progress(
                    progress_callback,
                    AssetDownloadProgress(
                        asset_id=spec.asset_id,
                        status=AssetInstallStatus.CANCELLED,
                        message="Component env installation cancelled",
                    ),
                )
                raise AssetDownloadCancelledError(f"Installation cancelled for {spec.asset_id!r}")

            if install_rc != 0:
                self._cleanup_incomplete_component_env(target_path)
                detail = install_stderr.strip() or install_stdout.strip() or f"exit code {install_rc}"
                msg = f"uv pip install failed for {spec.asset_id!r}: {detail}"
                self._emit_progress(
                    progress_callback,
                    AssetDownloadProgress(
                        asset_id=spec.asset_id,
                        status=AssetInstallStatus.ERROR,
                        total_bytes=spec.size_bytes,
                        message=msg,
                    ),
                )
                raise AssetDownloadError(msg)

        measured_disk_bytes = _fast_dir_size_bytes(target_path)
        _write_asset_marker(
            target_path,
            asset_id=spec.asset_id,
            version=spec.version,
            engine=spec.engine,
            source_url=index_url,
            sha256="",
            disk_bytes=measured_disk_bytes if measured_disk_bytes > 0 else spec.size_bytes,
        )
        return self._emit_progress(
            progress_callback,
            AssetDownloadProgress(
                asset_id=spec.asset_id,
                status=AssetInstallStatus.INSTALLED,
                downloaded_bytes=spec.size_bytes,
                total_bytes=spec.size_bytes,
                message="Component environment installed",
                local_path=str(target_path),
            ),
        )

    async def download_asset_async(
        self,
        asset_or_id: ManagedAssetSpec | str,
        *,
        url_override: str | None = None,
        expected_sha256: str | None = None,
        allow_unverified: bool = False,
        progress_callback: ProgressCallback | None = None,
        cancel_event: asyncio.Event | None = None,
        privacy_lock: bool | None = None,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        tar_executable: Path | str | None = None,
        uv_executable: Path | str | None = None,
    ) -> AssetDownloadProgress:
        """Async wrapper around `download_asset` supporting `asyncio.Event` cancellation."""
        thread_cancel = threading.Event()
        bridge_task: asyncio.Task[None] | None = None

        if cancel_event is not None:
            if cancel_event.is_set():
                thread_cancel.set()
            else:

                async def _watch_cancel() -> None:
                    await cancel_event.wait()
                    thread_cancel.set()

                bridge_task = asyncio.create_task(_watch_cancel())

        try:
            return await asyncio.to_thread(
                self.download_asset,
                asset_or_id,
                url_override=url_override,
                expected_sha256=expected_sha256,
                allow_unverified=allow_unverified,
                progress_callback=progress_callback,
                cancel_event=thread_cancel,
                privacy_lock=privacy_lock,
                chunk_size=chunk_size,
                tar_executable=tar_executable,
                uv_executable=uv_executable,
            )
        finally:
            if bridge_task is not None and not bridge_task.done():
                bridge_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await bridge_task

    @staticmethod
    def _venv_python_in_dir(env_dir: Path) -> Path:
        if sys.platform == "win32":
            return env_dir / "Scripts" / "python.exe"
        return env_dir / "bin" / "python"

    def inspect_asset(
        self,
        asset_or_id: ManagedAssetSpec | str,
        *,
        verify_integrity: bool = False,
    ) -> AssetDownloadProgress:
        """Inspect whether an asset is `not_installed`, `installed`, or `corrupted`."""
        spec = self.get_spec(asset_or_id)
        recipe = self._recipe_for(spec)

        # Manual override for binary tools takes precedence if valid on disk.
        if spec.kind == AssetKind.BINARY_TOOL:
            manual = self._tool_paths.get(spec.engine.lower())
            if manual is not None:
                if manual.is_file() and manual.stat().st_size > 0:
                    return AssetDownloadProgress(
                        asset_id=spec.asset_id,
                        status=AssetInstallStatus.INSTALLED,
                        downloaded_bytes=manual.stat().st_size,
                        total_bytes=manual.stat().st_size,
                        message="Configured via manual local path",
                        local_path=str(manual),
                    )
                return AssetDownloadProgress(
                    asset_id=spec.asset_id,
                    status=AssetInstallStatus.CORRUPTED,
                    message=f"Configured manual path does not exist or is empty: {manual}",
                    local_path=str(manual),
                )

        target_path = self.target_path_for(spec)
        part_path = self.part_path_for(spec)
        staging_dir = self.staging_dir_for(spec)
        part_size = part_path.stat().st_size if part_path.is_file() else 0
        if part_size == 0 and staging_dir.is_dir():
            part_size = _staging_dir_bytes(staging_dir)

        if not target_path.exists():
            return AssetDownloadProgress(
                asset_id=spec.asset_id,
                status=AssetInstallStatus.NOT_INSTALLED,
                downloaded_bytes=part_size,
                total_bytes=spec.size_bytes,
                message="Partial download available to resume" if part_size > 0 else "Not installed",
                local_path=str(target_path),
            )

        if recipe.archive_format == "file":
            if not target_path.is_file():
                return AssetDownloadProgress(
                    asset_id=spec.asset_id,
                    status=AssetInstallStatus.CORRUPTED,
                    message="Expected single file target but found directory",
                    local_path=str(target_path),
                )
            file_size = target_path.stat().st_size
            if file_size <= 0:
                return AssetDownloadProgress(
                    asset_id=spec.asset_id,
                    status=AssetInstallStatus.CORRUPTED,
                    downloaded_bytes=0,
                    total_bytes=spec.size_bytes,
                    message="Installed file is empty",
                    local_path=str(target_path),
                )
            if (
                spec.size_bytes > 0
                and file_size != spec.size_bytes
                and not self._custom_download_urls.get(spec.asset_id)
            ):
                return AssetDownloadProgress(
                    asset_id=spec.asset_id,
                    status=AssetInstallStatus.CORRUPTED,
                    downloaded_bytes=file_size,
                    total_bytes=spec.size_bytes,
                    message=f"File size mismatch ({file_size} != {spec.size_bytes})",
                    local_path=str(target_path),
                )
            if verify_integrity and spec.sha256:
                actual = compute_file_sha256(target_path)
                if not hmac.compare_digest(actual, spec.sha256.lower()):
                    return AssetDownloadProgress(
                        asset_id=spec.asset_id,
                        status=AssetInstallStatus.CORRUPTED,
                        downloaded_bytes=file_size,
                        total_bytes=spec.size_bytes,
                        message="SHA-256 verification failed",
                        local_path=str(target_path),
                    )
            return AssetDownloadProgress(
                asset_id=spec.asset_id,
                status=AssetInstallStatus.INSTALLED,
                downloaded_bytes=file_size,
                total_bytes=file_size,
                message="Installed",
                local_path=str(target_path),
            )

        # Directory-based asset (binary tool archive, model directory, hf_repo, or component venv).
        if not target_path.is_dir():
            return AssetDownloadProgress(
                asset_id=spec.asset_id,
                status=AssetInstallStatus.CORRUPTED,
                message="Expected directory target but found non-directory",
                local_path=str(target_path),
            )

        if recipe.archive_format == "component_env":
            venv_py = self._venv_python_in_dir(target_path)
            if not (target_path / "pyvenv.cfg").is_file() or not venv_py.is_file():
                return AssetDownloadProgress(
                    asset_id=spec.asset_id,
                    status=AssetInstallStatus.CORRUPTED,
                    message="Component environment is missing pyvenv.cfg or python executable",
                    local_path=str(target_path),
                )
            has_completion_marker = (target_path / ASSET_MARKER_FILENAME).is_file() or (
                target_path / ".wield-env-ready.json"
            ).is_file()
            if not has_completion_marker:
                return AssetDownloadProgress(
                    asset_id=spec.asset_id,
                    status=AssetInstallStatus.CORRUPTED,
                    message="Component environment install did not finish (missing completion marker)",
                    local_path=str(target_path),
                )

        for rel_file in recipe.required_rel_paths:
            candidate = target_path / rel_file
            if not candidate.is_file() or candidate.stat().st_size <= 0:
                return AssetDownloadProgress(
                    asset_id=spec.asset_id,
                    status=AssetInstallStatus.CORRUPTED,
                    message=f"Missing or empty required file: {rel_file}",
                    local_path=str(target_path),
                )

        if verify_integrity and recipe.archive_format == "hf_repo" and recipe.hf_files:
            for hf_entry in recipe.hf_files:
                candidate = target_path / hf_entry.rel_path
                if not candidate.is_file():
                    return AssetDownloadProgress(
                        asset_id=spec.asset_id,
                        status=AssetInstallStatus.CORRUPTED,
                        message=f"Missing Hugging Face model file: {hf_entry.rel_path}",
                        local_path=str(target_path),
                    )
                if hf_entry.sha256:
                    actual = compute_file_sha256(candidate)
                    if not hmac.compare_digest(actual, hf_entry.sha256.lower()):
                        return AssetDownloadProgress(
                            asset_id=spec.asset_id,
                            status=AssetInstallStatus.CORRUPTED,
                            message=f"SHA-256 verification failed for {hf_entry.rel_path}",
                            local_path=str(target_path),
                        )

        if verify_integrity and recipe.archive_format == "hf_repo" and not recipe.hf_files:
            marker_path = target_path / ASSET_MARKER_FILENAME
            if marker_path.is_file():
                try:
                    marker_data = json.loads(marker_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    marker_data = None
                marker_files = marker_data.get("files") if isinstance(marker_data, dict) else None
                if isinstance(marker_files, dict):
                    for rel_name, expected_digest in marker_files.items():
                        if not isinstance(rel_name, str) or not isinstance(expected_digest, str) or not expected_digest:
                            continue
                        candidate = (target_path / rel_name).resolve()
                        if not candidate.is_relative_to(target_path.resolve()) or not candidate.is_file():
                            return AssetDownloadProgress(
                                asset_id=spec.asset_id,
                                status=AssetInstallStatus.CORRUPTED,
                                message=f"Missing Hugging Face model file: {rel_name}",
                                local_path=str(target_path),
                            )
                        actual = compute_file_sha256(candidate)
                        if not hmac.compare_digest(actual, expected_digest.lower()):
                            return AssetDownloadProgress(
                                asset_id=spec.asset_id,
                                status=AssetInstallStatus.CORRUPTED,
                                message=f"SHA-256 verification failed for {rel_name}",
                                local_path=str(target_path),
                            )

        if spec.kind == AssetKind.LLM_MODEL and not recipe.required_rel_paths:
            if not validate_llm_model_dir(target_path):
                return AssetDownloadProgress(
                    asset_id=spec.asset_id,
                    status=AssetInstallStatus.CORRUPTED,
                    message="LLM model directory contains no non-empty .gguf weight file",
                    local_path=str(target_path),
                )

        if not recipe.required_rel_paths and not any(target_path.iterdir()):
            return AssetDownloadProgress(
                asset_id=spec.asset_id,
                status=AssetInstallStatus.CORRUPTED,
                message="Installed directory is empty",
                local_path=str(target_path),
            )

        if recipe.archive_format == "component_env":
            # O(1) startup-safe inspection: NEVER walk 30,000+ venv files on the UI thread.
            cached_bytes = _read_marker_disk_bytes(target_path)
            env_bytes = cached_bytes if cached_bytes is not None else max(0, int(spec.size_bytes))
            return AssetDownloadProgress(
                asset_id=spec.asset_id,
                status=AssetInstallStatus.INSTALLED,
                downloaded_bytes=env_bytes,
                total_bytes=env_bytes,
                message="Installed",
                local_path=str(target_path),
            )

        total_disk_bytes: int | None = None
        if recipe.archive_format == "hf_repo" and recipe.hf_files:
            known_total = 0
            all_present = True
            for hf_entry in recipe.hf_files:
                candidate = target_path / hf_entry.rel_path
                try:
                    known_total += max(0, int(candidate.stat().st_size))
                except OSError:
                    all_present = False
                    break
            if all_present and known_total > 0:
                total_disk_bytes = known_total

        if total_disk_bytes is None:
            cached_bytes = _read_marker_disk_bytes(target_path)
            total_disk_bytes = cached_bytes if cached_bytes is not None else _fast_dir_size_bytes(target_path)

        return AssetDownloadProgress(
            asset_id=spec.asset_id,
            status=AssetInstallStatus.INSTALLED,
            downloaded_bytes=total_disk_bytes,
            total_bytes=total_disk_bytes,
            message="Installed",
            local_path=str(target_path),
        )

    def inspect_all(self, *, verify_integrity: bool = False) -> dict[str, AssetDownloadProgress]:
        return {
            spec.asset_id: self.inspect_asset(spec, verify_integrity=verify_integrity)
            for spec in self._catalog.values()
        }

    def delete_asset(self, asset_or_id: ManagedAssetSpec | str) -> bool:
        """Safely delete a Wield-managed asset; NEVER deletes `readonly=True` external directories."""
        spec = self.get_spec(asset_or_id)
        target_path = self.target_path_for(spec)
        part_path = self.part_path_for(spec)
        staging_dir = self.staging_dir_for(spec)

        if self.is_readonly_path(target_path) or self.is_readonly_path(staging_dir):
            raise ReadOnlyAssetError(f"Refusing to delete asset inside read-only external directory: {target_path}")
        if not any(target_path.resolve().is_relative_to(root) for root in self._managed_roots()):
            raise ReadOnlyAssetError(f"Refusing to delete path outside managed Wield directories: {target_path}")

        removed = False
        if part_path.is_file():
            part_path.unlink()
            removed = True

        if staging_dir.is_dir():
            shutil.rmtree(staging_dir)
            removed = True

        if target_path.is_symlink() or target_path.is_file():
            target_path.unlink()
            removed = True
        elif target_path.is_dir():
            shutil.rmtree(target_path)
            removed = True

        return removed

    # =========================================================================
    # Active Binary & Model Path Resolvers
    # =========================================================================

    @staticmethod
    def _exe_name(stem: str) -> str:
        return f"{stem}.exe" if sys.platform == "win32" else stem

    def resolve_ffmpeg_path(self, *, search_system_path: bool = False) -> Path | None:
        manual = self._tool_paths.get("ffmpeg")
        if manual is not None and manual.is_file():
            return manual
        for name in (self._exe_name("ffmpeg"), "ffmpeg.exe", "ffmpeg"):
            candidate = self._paths.bin / "ffmpeg" / name
            if candidate.is_file():
                return candidate
        if search_system_path:
            found = shutil.which("ffmpeg")
            if found:
                return Path(found)
        return None

    def resolve_ffprobe_path(self, *, search_system_path: bool = False) -> Path | None:
        manual = self._tool_paths.get("ffprobe")
        if manual is not None and manual.is_file():
            return manual
        manual_ffmpeg = self._tool_paths.get("ffmpeg")
        if manual_ffmpeg is not None:
            for sibling_name in (self._exe_name("ffprobe"), "ffprobe.exe", "ffprobe"):
                sibling = manual_ffmpeg.parent / sibling_name
                if sibling.is_file():
                    return sibling
        for name in (self._exe_name("ffprobe"), "ffprobe.exe", "ffprobe"):
            candidate = self._paths.bin / "ffmpeg" / name
            if candidate.is_file():
                return candidate
        if search_system_path:
            found = shutil.which("ffprobe")
            if found:
                return Path(found)
        return None

    def resolve_mpv_path(self, *, search_system_path: bool = False) -> Path | None:
        manual = self._tool_paths.get("mpv")
        if manual is not None and manual.is_file():
            return manual
        for name in (self._exe_name("mpv"), "mpv.exe", "mpv"):
            candidate = self._paths.bin / "mpv" / name
            if candidate.is_file():
                return candidate
        if search_system_path:
            found = shutil.which("mpv")
            if found:
                return Path(found)
        return None

    def resolve_llama_server_path(self, *, search_system_path: bool = False) -> Path | None:
        manual = self._tool_paths.get("llama_server")
        if manual is not None and manual.is_file():
            return manual
        for name in (self._exe_name("llama-server"), "llama-server.exe", "llama-server"):
            candidate = self._paths.bin / "llama-server" / name
            if candidate.is_file():
                return candidate
        if search_system_path:
            found = shutil.which("llama-server")
            if found:
                return Path(found)
        return None

    def resolve_vad_model_path(self, asset_id: str = "silero-vad-v5") -> Path | None:
        target = self.target_path_for(asset_id)
        if target.is_file() and target.stat().st_size > 0:
            return target
        return None

    def resolve_asr_model_dir(self, asset_id: str = "sensevoice-small-int8") -> Path | None:
        progress = self.inspect_asset(asset_id)
        if progress.status == AssetInstallStatus.INSTALLED and progress.local_path:
            return Path(progress.local_path)
        return None

    def resolve_llm_model_dir(self, asset_id: str = "qwen3-4b-gguf-q4km") -> Path | None:
        progress = self.inspect_asset(asset_id)
        if progress.status == AssetInstallStatus.INSTALLED and progress.local_path:
            return Path(progress.local_path)
        return None

    def resolve_component_env_python(self, asset_id: str = "asr-env-cpu") -> Path | None:
        target = self.target_path_for(asset_id)
        venv_py = self._venv_python_in_dir(target)
        if venv_py.is_file():
            return venv_py
        return None


__all__ = [
    "ASSET_MARKER_FILENAME",
    "AssetChecksumError",
    "AssetDownloadCancelledError",
    "AssetDownloadError",
    "AssetDownloader",
    "DEFAULT_CHUNK_SIZE",
    "OfflineGuardedTransport",
    "OfflinePrivacyBlockedError",
    "ProgressCallback",
    "ReadOnlyAssetError",
    "UnsafeArchiveError",
    "assert_url_allowed_by_privacy_lock",
    "compute_file_sha256",
    "extract_7z_safe",
    "extract_tar_safe",
    "extract_zip_safe",
    "is_loopback_host",
    "parse_uv_progress_line",
    "validate_7z_listing",
    "validate_archive_member_path",
]
