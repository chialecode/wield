"""Fetch the pinned Astral `uv` standalone binary for Wield CI and local setups.

Standard library only (Python 3.12+). Downloads the official `uv` archive from
GitHub Releases, refuses it unless its SHA-256 matches the pinned digest, safely
unpacks it into `.tools/uv-<version>-<platform>/` (ignored by Git), and can append
its directory to `GITHUB_PATH` for zero-third-party-action GitHub Actions jobs.

    python -B scripts/fetch_uv.py                 # fetch when missing
    python -B scripts/fetch_uv.py --github-path   # fetch and export to GITHUB_PATH
    python -B scripts/fetch_uv.py --force         # download and verify again
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import hashlib
import io
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import platform
import shutil
import stat
import sys
import tarfile
import urllib.request
import uuid
import zipfile

sys.dont_write_bytecode = True

REPO_ROOT = Path(__file__).resolve().parents[1]
UV_VERSION = "0.13.7"
DOWNLOAD_TIMEOUT_SECONDS = 120.0
USER_AGENT = "wield-fetch-uv/1"


@dataclass(frozen=True, slots=True)
class UvReleaseTarget:
    """Pinned upstream release artifact metadata for a supported host platform."""

    platform_key: str
    archive_name: str
    url: str
    sha256: str
    archive_format: str  # "tar.gz" | "zip"
    top_dir: str
    binary_name: str


UV_TARGETS: dict[str, UvReleaseTarget] = {
    "linux-x64": UvReleaseTarget(
        platform_key="linux-x64",
        archive_name="uv-x86_64-unknown-linux-gnu.tar.gz",
        url=f"https://github.com/astral-sh/uv/releases/download/{UV_VERSION}/uv-x86_64-unknown-linux-gnu.tar.gz",
        sha256="c5221ff41b7892bfc223543883600125f6a47fe845093e0f5bdff4f359196d83",
        archive_format="tar.gz",
        top_dir="uv-x86_64-unknown-linux-gnu/",
        binary_name="uv",
    ),
    "windows-x64": UvReleaseTarget(
        platform_key="windows-x64",
        archive_name="uv-x86_64-pc-windows-msvc.zip",
        url=f"https://github.com/astral-sh/uv/releases/download/{UV_VERSION}/uv-x86_64-pc-windows-msvc.zip",
        sha256="0cdc5b38fe5a8168ed6a25814f5ba43c21d313dd3187314fccb37b7cec46e021",
        archive_format="zip",
        top_dir="",
        binary_name="uv.exe",
    ),
}


class FetchError(RuntimeError):
    """Raised when downloading, verifying, or unpacking pinned uv fails."""


def detect_platform_key(
    *,
    sys_platform: str | None = None,
    machine: str | None = None,
) -> str:
    """Map host OS and CPU architecture to a supported UV_TARGETS key."""
    plat = (sys_platform if sys_platform is not None else sys.platform).lower()
    arch = (machine if machine is not None else platform.machine()).lower()
    is_x64 = arch in {"x86_64", "amd64", "x64"}
    if plat.startswith("linux") and is_x64:
        return "linux-x64"
    if plat == "win32" and is_x64:
        return "windows-x64"
    raise FetchError(f"unsupported platform for pinned uv bootstrap: platform={plat!r}, machine={arch!r}")


def default_target_dir(platform_key: str) -> Path:
    """Return the default Git-ignored `.tools/` directory for `platform_key`."""
    return REPO_ROOT / ".tools" / f"uv-{UV_VERSION}-{platform_key}"


def download_bytes(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT_SECONDS) as response:
        return response.read()


def _validate_archive_entry(raw_name: str, top_dir: str) -> PurePosixPath | None:
    if "\x00" in raw_name:
        raise FetchError(f"unsafe NUL byte in uv archive entry: {raw_name!r}")
    win_path = PureWindowsPath(raw_name)
    if win_path.is_absolute() or win_path.drive:
        raise FetchError(f"unsafe Windows path in uv archive: {raw_name!r}")

    norm_name = raw_name.replace("\\", "/")
    if norm_name.startswith("./"):
        norm_name = norm_name[2:]
    if top_dir:
        bare_top = top_dir.rstrip("/")
        if norm_name == bare_top or norm_name == top_dir:
            return None
        if not norm_name.startswith(top_dir):
            raise FetchError(f"unexpected entry outside {top_dir!r} in uv archive: {raw_name!r}")
        norm_name = norm_name[len(top_dir) :]

    relative = PurePosixPath(norm_name)
    if not relative.parts:
        return None
    if relative.is_absolute() or any(part in ("", "..") or ":" in part for part in relative.parts):
        raise FetchError(f"unsafe path in uv archive: {raw_name!r}")
    return relative


def unpack(data: bytes, target_dir: Path, spec: UvReleaseTarget) -> Path:
    """Verify the archive SHA-256 and atomically unpack `spec` into `target_dir`."""
    digest = hashlib.sha256(data).hexdigest().lower()
    if digest != spec.sha256:
        raise FetchError(
            f"uv {UV_VERSION} ({spec.platform_key}) SHA-256 mismatch: "
            f"expected {spec.sha256}, got {digest}; refusing archive"
        )

    target_dir = target_dir.resolve()
    target_dir.parent.mkdir(parents=True, exist_ok=True)
    staging = target_dir.parent / f".{target_dir.name}.staging-{uuid.uuid4().hex}"
    staging.mkdir(parents=True, exist_ok=True)
    staging_resolved = staging.resolve()

    try:
        if spec.archive_format == "tar.gz":
            with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
                for member in archive.getmembers():
                    if member.issym() or member.islnk() or not (member.isreg() or member.isdir()):
                        raise FetchError(f"unsupported or unsafe tar entry in uv archive: {member.name!r}")
                    relative = _validate_archive_entry(member.name, spec.top_dir)
                    if relative is None:
                        continue
                    destination = staging.joinpath(*relative.parts).resolve()
                    if not destination.is_relative_to(staging_resolved):
                        raise FetchError(f"entry escapes staging directory: {member.name!r}")
                    if member.isdir():
                        destination.mkdir(parents=True, exist_ok=True)
                        continue
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    extracted = archive.extractfile(member)
                    if extracted is None:
                        raise FetchError(f"unable to extract tar file entry: {member.name!r}")
                    with extracted, destination.open("wb") as sink:
                        shutil.copyfileobj(extracted, sink)
                    os.chmod(destination, 0o755)
        elif spec.archive_format == "zip":
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                for info in archive.infolist():
                    unix_mode = info.external_attr >> 16
                    if stat.S_ISLNK(unix_mode):
                        raise FetchError(f"symlink entry is not allowed in uv archive: {info.filename!r}")
                    relative = _validate_archive_entry(info.filename, spec.top_dir)
                    if relative is None:
                        continue
                    destination = staging.joinpath(*relative.parts).resolve()
                    if not destination.is_relative_to(staging_resolved):
                        raise FetchError(f"entry escapes staging directory: {info.filename!r}")
                    if info.is_dir() or info.filename.endswith("\\"):
                        destination.mkdir(parents=True, exist_ok=True)
                        continue
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(info) as source, destination.open("wb") as sink:
                        shutil.copyfileobj(source, sink)
        else:
            raise FetchError(f"unsupported archive format: {spec.archive_format!r}")

        binary_in_staging = staging / spec.binary_name
        if not binary_in_staging.is_file():
            raise FetchError(f"uv {UV_VERSION} archive does not contain {spec.binary_name!r}")
        if target_dir.exists():
            shutil.rmtree(target_dir)
        os.replace(staging, target_dir)
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)

    return target_dir / spec.binary_name


def fetch(
    target_dir: Path | None = None,
    *,
    platform_key: str | None = None,
    force: bool = False,
    download: Callable[[str], bytes] = download_bytes,
) -> Path:
    """Return the pinned `uv` executable path, downloading and verifying when missing."""
    key = platform_key if platform_key is not None else detect_platform_key()
    if key not in UV_TARGETS:
        raise FetchError(f"unknown platform key {key!r}; expected one of {sorted(UV_TARGETS)}")
    spec = UV_TARGETS[key]
    resolved_dir = target_dir if target_dir is not None else default_target_dir(key)
    binary = resolved_dir / spec.binary_name
    if binary.is_file() and not force:
        return binary

    try:
        data = download(spec.url)
    except OSError as error:
        raise FetchError(
            f"could not download uv {UV_VERSION} ({key}) from {spec.url}: {error}; "
            "retry when online or install uv manually on PATH"
        ) from error
    return unpack(data, resolved_dir, spec)


def export_github_path(bin_dir: Path, *, env: Mapping[str, str] | None = None) -> bool:
    """Append `bin_dir` to `GITHUB_PATH` when running in GitHub Actions."""
    effective_env = env if env is not None else os.environ
    gh_path = effective_env.get("GITHUB_PATH", "").strip()
    if not gh_path:
        return False
    path_file = Path(gh_path)
    path_file.parent.mkdir(parents=True, exist_ok=True)
    with path_file.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(f"{bin_dir.resolve()}\n")
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--platform",
        choices=sorted(UV_TARGETS),
        default=None,
        help="Override target host platform key (auto-detected by default).",
    )
    parser.add_argument(
        "--target",
        type=Path,
        default=None,
        help="Destination directory (defaults to .tools/uv-<version>-<platform>).",
    )
    parser.add_argument("--force", action="store_true", help="Download and verify again even if cached.")
    parser.add_argument(
        "--github-path",
        action="store_true",
        help="Append the unpacked uv directory to GITHUB_PATH if set.",
    )
    args = parser.parse_args(argv)

    try:
        binary = fetch(args.target, platform_key=args.platform, force=args.force)
        if args.github_path:
            export_github_path(binary.parent)
    except FetchError as error:
        print(f"fetch_uv: {error}", file=sys.stderr)
        return 1

    try:
        display = binary.resolve().relative_to(REPO_ROOT).as_posix()
    except ValueError:
        display = binary.as_posix()
    print(f"fetch_uv: uv {UV_VERSION} ready at {display}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
