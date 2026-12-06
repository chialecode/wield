"""Offline tests for scripts/fetch_nsis.py: no network, synthetic archives only.

Run from any directory:
    python -B scripts/test_fetch_nsis.py
"""

from __future__ import annotations

import hashlib
import io
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.dont_write_bytecode = True

import fetch_nsis  # noqa: E402


def _make_archive(entries: dict[str, bytes], *, symlinks: dict[str, str] | None = None) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
        for link_name, target in (symlinks or {}).items():
            info = zipfile.ZipInfo(link_name)
            info.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(info, target.encode("utf-8"))
    return buffer.getvalue()


def _pinned(data: bytes):
    return patch.object(fetch_nsis, "NSIS_ZIP_SHA256", hashlib.sha256(data).hexdigest())


class FetchNsisTests(unittest.TestCase):
    def test_pinned_archive_is_unpacked_without_top_folder(self) -> None:
        data = _make_archive({"nsis-3.13/makensis.exe": b"MZ", "nsis-3.13/Include/MUI2.nsh": b"x"})
        with tempfile.TemporaryDirectory(prefix="wield-nsis-") as tmp, _pinned(data):
            target = Path(tmp) / "nsis-3.13"
            asked: list[str] = []
            makensis = fetch_nsis.fetch(target, download=lambda url: asked.append(url) or data)
            self.assertEqual(asked, [fetch_nsis.NSIS_ZIP_URL])
            self.assertEqual(makensis.read_bytes(), b"MZ")
            self.assertTrue((target / "Include" / "MUI2.nsh").is_file())
            self.assertEqual([p.name for p in Path(tmp).iterdir()], ["nsis-3.13"])
            # Already unpacked: no second download unless forced.
            fetch_nsis.fetch(target, download=lambda _url: self.fail("downloaded again"))

    def test_mismatched_sha256_is_refused_and_leaves_no_files(self) -> None:
        data = _make_archive({"nsis-3.13/makensis.exe": b"MZ"})
        with tempfile.TemporaryDirectory(prefix="wield-nsis-") as tmp:
            target = Path(tmp) / "nsis-3.13"
            with self.assertRaisesRegex(fetch_nsis.FetchError, "SHA-256 mismatch"):
                fetch_nsis.fetch(target, download=lambda _url: data)
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_unsafe_or_foreign_entries_are_refused(self) -> None:
        bad_cases = (
            ({"nsis-3.13/../escape.txt": b"x", "nsis-3.13/makensis.exe": b"MZ"}, None),
            ({"nsis-3.13/" + "Q:" + "evil.txt": b"x", "nsis-3.13/makensis.exe": b"MZ"}, None),
            ({"other/makensis.exe": b"MZ"}, None),
            ({"nsis-3.13/readme.txt": b"no compiler"}, None),
            ({"nsis-3.13/makensis.exe": b"MZ"}, {"nsis-3.13/evil-link": "../outside"}),
        )
        for entries, symlinks in bad_cases:
            data = _make_archive(entries, symlinks=symlinks)
            with self.subTest(entries=list(entries), symlinks=symlinks), tempfile.TemporaryDirectory() as tmp:
                with _pinned(data), self.assertRaises(fetch_nsis.FetchError):
                    fetch_nsis.fetch(Path(tmp) / "nsis-3.13", download=lambda _url, payload=data: payload)
                self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_download_failure_names_override_env_var(self) -> None:
        def offline(_url: str) -> bytes:
            raise OSError("offline")

        with tempfile.TemporaryDirectory(prefix="wield-nsis-") as tmp:
            with self.assertRaisesRegex(fetch_nsis.FetchError, "WIELD_MAKENSIS"):
                fetch_nsis.fetch(Path(tmp) / "nsis-3.13", download=offline)

    def test_default_pin_and_target_directory(self) -> None:
        root = Path(__file__).resolve().parents[1]
        self.assertEqual(fetch_nsis.NSIS_VERSION, "3.13")
        self.assertEqual(
            fetch_nsis.NSIS_ZIP_SHA256,
            "ba63dffc4410ee89193e1cb5a41989991bd77c61068da17e3156d136b7b0b3d8",
        )
        self.assertEqual(fetch_nsis.NSIS_DIR, root / ".tools" / "nsis-3.13")


if __name__ == "__main__":
    unittest.main(verbosity=1)
