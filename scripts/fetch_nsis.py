"""Fetch the pinned NSIS 3.13 portable build for Wield Windows packaging.

Standard library only (Python 3.12+). Downloads the official NSIS 3.13 portable ZIP,
refuses it unless its SHA-256 matches the pinned digest, and atomically unpacks it
into `.tools/nsis-3.13/` (ignored by Git). Setting `WIELD_MAKENSIS` lets packaging
use an existing verified `makensis.exe` instead.

    python -B scripts/fetch_nsis.py          # fetch when missing
    python -B scripts/fetch_nsis.py --force  # fetch again
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
import hashlib
import io
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import shutil
import stat
import sys
import urllib.request
import uuid
import zipfile

sys.dont_write_bytecode = True

REPO_ROOT = Path(__file__).resolve().parents[1]
NSIS_VERSION = "3.13"
NSIS_ZIP_URL = "https://downloads.sourceforge.net/project/nsis/NSIS%203/3.13/nsis-3.13.zip"
NSIS_ZIP_SHA256 = "ba63dffc4410ee89193e1cb5a41989991bd77c61068da17e3156d136b7b0b3d8"
NSIS_DIR = REPO_ROOT / ".tools" / f"nsis-{NSIS_VERSION}"
DOWNLOAD_TIMEOUT_SECONDS = 120.0
USER_AGENT = "wield-fetch-nsis/1"


class FetchError(RuntimeError):
    """Raised when downloading, verifying, or unpacking pinned NSIS fails."""


def download_bytes(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT_SECONDS) as response:
        return response.read()


def unpack(data: bytes, target: Path) -> None:
    """Verify the archive SHA-256 and unpack its `nsis-3.13/` tree into `target` atomically."""
    digest = hashlib.sha256(data).hexdigest().lower()
    if digest != NSIS_ZIP_SHA256:
        raise FetchError(
            f"NSIS {NSIS_VERSION} archive SHA-256 mismatch: expected {NSIS_ZIP_SHA256}, "
            f"got {digest}; refusing archive"
        )

    root_prefix = f"nsis-{NSIS_VERSION}/"
    target = target.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = target.parent / f".{target.name}.staging-{uuid.uuid4().hex}"
    staging.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for info in archive.infolist():
                raw_name = info.filename
                if "\x00" in raw_name:
                    raise FetchError(f"unsafe NUL byte in NSIS archive entry: {raw_name!r}")
                unix_mode = info.external_attr >> 16
                if stat.S_ISLNK(unix_mode):
                    raise FetchError(f"symlink entry is not allowed in NSIS archive: {raw_name!r}")
                win_path = PureWindowsPath(raw_name)
                if win_path.is_absolute() or win_path.drive:
                    raise FetchError(f"unsafe Windows path in NSIS archive: {raw_name!r}")

                norm_name = raw_name.replace("\\", "/")
                if not norm_name.startswith(root_prefix):
                    raise FetchError(f"unexpected entry in NSIS archive: {raw_name!r}")

                relative = PurePosixPath(norm_name[len(root_prefix) :])
                if not relative.parts:
                    continue
                if relative.is_absolute() or any(
                    part in ("", "..") or ":" in part for part in relative.parts
                ):
                    raise FetchError(f"unsafe path in NSIS archive: {raw_name!r}")

                destination = staging.joinpath(*relative.parts).resolve()
                if not destination.is_relative_to(staging.resolve()):
                    raise FetchError(f"entry escapes staging directory: {raw_name!r}")

                if info.is_dir() or raw_name.endswith("\\"):
                    destination.mkdir(parents=True, exist_ok=True)
                    continue
                destination.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(info) as source, destination.open("wb") as sink:
                    shutil.copyfileobj(source, sink)

        if not (staging / "makensis.exe").is_file():
            raise FetchError(f"the NSIS {NSIS_VERSION} archive has no makensis.exe")
        if target.exists():
            shutil.rmtree(target)
        os.replace(staging, target)
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)


def fetch(
    target: Path = NSIS_DIR,
    *,
    force: bool = False,
    download: Callable[[str], bytes] = download_bytes,
) -> Path:
    """Return `makensis.exe` under `target`, downloading the pinned build when missing."""
    makensis = target / "makensis.exe"
    if makensis.is_file() and not force:
        return makensis
    try:
        data = download(NSIS_ZIP_URL)
    except OSError as error:
        raise FetchError(
            f"could not download NSIS {NSIS_VERSION} from {NSIS_ZIP_URL}: {error}; retry when "
            "online, or unpack the verified archive manually and set WIELD_MAKENSIS"
        ) from error
    unpack(data, target)
    return makensis


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--force", action="store_true", help="download and verify again")
    parser.add_argument(
        "--target",
        type=Path,
        default=NSIS_DIR,
        help="Destination directory (defaults to .tools/nsis-3.13).",
    )
    args = parser.parse_args(argv)
    try:
        makensis = fetch(args.target, force=args.force)
    except FetchError as error:
        print(f"fetch_nsis: {error}", file=sys.stderr)
        return 1
    try:
        display = makensis.resolve().relative_to(REPO_ROOT).as_posix()
    except ValueError:
        display = makensis.as_posix()
    print(f"fetch_nsis: NSIS {NSIS_VERSION} ready at {display}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
