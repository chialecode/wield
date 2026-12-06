"""Offline tests for scripts/fetch_uv.py: no network, synthetic archives only.

Run from any directory:
    python -B scripts/test_fetch_uv.py
"""

from __future__ import annotations

from dataclasses import replace
import hashlib
import io
from pathlib import Path
import stat
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.dont_write_bytecode = True

import fetch_uv  # noqa: E402


def _make_tar_gz(entries: dict[str, bytes], *, symlinks: dict[str, str] | None = None) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tf:
        for name, data in entries.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            info.mode = 0o755
            tf.addfile(info, io.BytesIO(data))
        for link_name, target in (symlinks or {}).items():
            info = tarfile.TarInfo(name=link_name)
            info.type = tarfile.SYMTYPE
            info.linkname = target
            tf.addfile(info)
    return buffer.getvalue()


def _make_zip(entries: dict[str, bytes], *, symlinks: dict[str, str] | None = None) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
        for link_name, target in (symlinks or {}).items():
            info = zipfile.ZipInfo(link_name)
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(info, target.encode("utf-8"))
    return buffer.getvalue()


def _pinned_targets(platform_key: str, data: bytes):
    updated = dict(fetch_uv.UV_TARGETS)
    updated[platform_key] = replace(updated[platform_key], sha256=hashlib.sha256(data).hexdigest())
    return patch.dict(fetch_uv.UV_TARGETS, updated, clear=True)


class FetchUvTests(unittest.TestCase):
    def test_linux_tar_gz_is_verified_and_unpacked_without_top_folder(self) -> None:
        data = _make_tar_gz(
            {
                "uv-x86_64-unknown-linux-gnu/uv": b"ELF-UV",
                "uv-x86_64-unknown-linux-gnu/uvx": b"ELF-UVX",
            }
        )
        with tempfile.TemporaryDirectory(prefix="wield-uv-linux-") as tmp, _pinned_targets("linux-x64", data):
            target = Path(tmp) / "uv-bin"
            asked: list[str] = []
            uv_path = fetch_uv.fetch(
                target,
                platform_key="linux-x64",
                download=lambda url: asked.append(url) or data,
            )
            self.assertEqual(asked, [fetch_uv.UV_TARGETS["linux-x64"].url])
            self.assertEqual(uv_path.name, "uv")
            self.assertEqual(uv_path.read_bytes(), b"ELF-UV")
            self.assertTrue((target / "uvx").is_file())
            # Cache hit: second call must not download again unless forced.
            fetch_uv.fetch(
                target,
                platform_key="linux-x64",
                download=lambda _url: self.fail("downloaded again on cache hit"),
            )

    def test_windows_zip_is_verified_and_unpacked(self) -> None:
        data = _make_zip({"uv.exe": b"MZ-UV", "uvx.exe": b"MZ-UVX"})
        with tempfile.TemporaryDirectory(prefix="wield-uv-win-") as tmp, _pinned_targets("windows-x64", data):
            target = Path(tmp) / "uv-bin"
            uv_path = fetch_uv.fetch(
                target,
                platform_key="windows-x64",
                download=lambda _url: data,
            )
            self.assertEqual(uv_path.name, "uv.exe")
            self.assertEqual(uv_path.read_bytes(), b"MZ-UV")
            self.assertTrue((target / "uvx.exe").is_file())

    def test_mismatched_sha256_is_refused_and_leaves_no_files(self) -> None:
        data = _make_zip({"uv.exe": b"MZ-TAMPERED"})
        with tempfile.TemporaryDirectory(prefix="wield-uv-badsha-") as tmp:
            target = Path(tmp) / "uv-bin"
            with self.assertRaisesRegex(fetch_uv.FetchError, "SHA-256 mismatch"):
                fetch_uv.fetch(target, platform_key="windows-x64", download=lambda _url: data)
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_unsafe_tar_and_zip_entries_are_refused(self) -> None:
        tar_cases = (
            ({"uv-x86_64-unknown-linux-gnu/../escape": b"x", "uv-x86_64-unknown-linux-gnu/uv": b"ELF"}, None),
            ({"other-prefix/uv": b"ELF"}, None),
            ({"uv-x86_64-unknown-linux-gnu/uvx": b"no uv binary"}, None),
            ({"uv-x86_64-unknown-linux-gnu/uv": b"ELF"}, {"uv-x86_64-unknown-linux-gnu/link": "/etc/passwd"}),
        )
        for entries, symlinks in tar_cases:
            data = _make_tar_gz(entries, symlinks=symlinks)
            with (
                self.subTest(kind="tar", entries=list(entries), symlinks=symlinks),
                tempfile.TemporaryDirectory() as tmp,
            ):
                with _pinned_targets("linux-x64", data), self.assertRaises(fetch_uv.FetchError):
                    fetch_uv.fetch(
                        Path(tmp) / "uv-bin",
                        platform_key="linux-x64",
                        download=lambda _url, payload=data: payload,
                    )
                self.assertEqual(list(Path(tmp).iterdir()), [])

        zip_cases = (
            ({"../escape.exe": b"x", "uv.exe": b"MZ"}, None),
            ({"Q:" + "evil.exe": b"x", "uv.exe": b"MZ"}, None),
            ({"uvx.exe": b"missing uv.exe"}, None),
            ({"uv.exe": b"MZ"}, {"evil-link": "../outside"}),
        )
        for entries, symlinks in zip_cases:
            data = _make_zip(entries, symlinks=symlinks)
            with (
                self.subTest(kind="zip", entries=list(entries), symlinks=symlinks),
                tempfile.TemporaryDirectory() as tmp,
            ):
                with _pinned_targets("windows-x64", data), self.assertRaises(fetch_uv.FetchError):
                    fetch_uv.fetch(
                        Path(tmp) / "uv-bin",
                        platform_key="windows-x64",
                        download=lambda _url, payload=data: payload,
                    )
                self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_detect_platform_key_and_export_github_path(self) -> None:
        self.assertEqual(fetch_uv.detect_platform_key(sys_platform="linux", machine="x86_64"), "linux-x64")
        self.assertEqual(fetch_uv.detect_platform_key(sys_platform="win32", machine="AMD64"), "windows-x64")
        with self.assertRaises(fetch_uv.FetchError):
            fetch_uv.detect_platform_key(sys_platform="freebsd14", machine="riscv64")

        with tempfile.TemporaryDirectory(prefix="wield-ghpath-") as tmp:
            gh_path = Path(tmp) / "github_path.txt"
            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir()
            self.assertFalse(fetch_uv.export_github_path(bin_dir, env={}))
            self.assertTrue(fetch_uv.export_github_path(bin_dir, env={"GITHUB_PATH": str(gh_path)}))
            self.assertEqual(gh_path.read_text(encoding="utf-8"), f"{bin_dir.resolve()}\n")

    def test_pinned_release_constants(self) -> None:
        self.assertEqual(fetch_uv.UV_VERSION, "0.13.7")
        self.assertEqual(len(fetch_uv.UV_TARGETS["linux-x64"].sha256), 64)
        self.assertEqual(len(fetch_uv.UV_TARGETS["windows-x64"].sha256), 64)


if __name__ == "__main__":
    unittest.main(verbosity=1)
