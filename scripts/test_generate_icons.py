"""Offline unit tests for scripts/generate_icons.py and committed packaging/assets/ icons.

Zero third-party dependencies (Python 3.12 standard library only).

Run from any directory:
    python -B scripts/test_generate_icons.py
"""

from __future__ import annotations

import io
from pathlib import Path
import struct
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.dont_write_bytecode = True

import generate_icons  # noqa: E402

PNG_SIG = b"\x89PNG\r\n\x1a\n"


def _parse_png_ihdr(data: bytes) -> tuple[int, int, int, int]:
    """Validate PNG signature and return (width, height, bit_depth, color_type)."""
    if not data.startswith(PNG_SIG):
        raise AssertionError("missing PNG signature")
    chunk_len, chunk_type = struct.unpack(">I4s", data[8:16])
    if chunk_type != b"IHDR" or chunk_len != 13:
        raise AssertionError(f"unexpected first PNG chunk: {chunk_type!r} len={chunk_len}")
    width, height, bit_depth, color_type, _comp, _filt, _interlace = struct.unpack(">IIBBBBB", data[16:29])
    return width, height, bit_depth, color_type


def _parse_ico_frames(data: bytes) -> list[tuple[int, int, int, bytes]]:
    """Parse ICO directory and return [(width, height, bpp, payload), ...]."""
    reserved, img_type, count = struct.unpack("<HHH", data[:6])
    if reserved != 0 or img_type != 1:
        raise AssertionError(f"invalid ICO header: reserved={reserved}, type={img_type}")
    frames: list[tuple[int, int, int, bytes]] = []
    for idx in range(count):
        base = 6 + idx * 16
        w_b, h_b, _colors, _res, _planes, bpp, size, offset = struct.unpack("<BBBBHHII", data[base : base + 16])
        width = 256 if w_b == 0 else w_b
        height = 256 if h_b == 0 else h_b
        payload = data[offset : offset + size]
        if len(payload) != size:
            raise AssertionError(f"truncated ICO frame {idx}: expected {size} bytes, got {len(payload)}")
        frames.append((width, height, bpp, payload))
    return frames


class GenerateIconsTests(unittest.TestCase):
    def test_svg_masters_match_brand_and_dev_spec(self) -> None:
        rel_svg = generate_icons.build_svg(dev=False)
        dev_svg = generate_icons.build_svg(dev=True)

        for svg in (rel_svg, dev_svg):
            self.assertIn('viewBox="0 0 1024 1024"', svg)
            self.assertIn('<rect x="48" y="48" width="928" height="928" rx="200" fill="#3C4043"/>', svg)
            self.assertIn('fill="#FFFFFF"', svg)

        self.assertNotIn("#F3A115", rel_svg)
        self.assertNotIn(generate_icons.DEV_GLYPH_PATH, rel_svg)

        self.assertIn('<rect x="560" y="800" width="400" height="160" rx="52" fill="#F3A115"/>', dev_svg)
        self.assertIn(f'<path d="{generate_icons.DEV_GLYPH_PATH}" fill="#202124" fill-rule="evenodd"/>', dev_svg)

    def test_committed_assets_match_generator_and_valid_binary_headers(self) -> None:
        assets_dir = generate_icons.DEFAULT_ASSETS_DIR
        ok, mismatches = generate_icons.write_or_check_assets(assets_dir, check_only=True)
        self.assertTrue(ok, f"Committed icon assets are out of sync: {mismatches}")

        for stem in ("icon", "icon-dev"):
            png_bytes = (assets_dir / f"{stem}.png").read_bytes()
            w, h, bit_depth, color_type = _parse_png_ihdr(png_bytes)
            self.assertEqual((w, h, bit_depth, color_type), (256, 256, 8, 6))

            ico_bytes = (assets_dir / f"{stem}.ico").read_bytes()
            frames = _parse_ico_frames(ico_bytes)
            self.assertEqual([f[0] for f in frames], list(generate_icons.ICO_SIZES))
            self.assertEqual([f[1] for f in frames], list(generate_icons.ICO_SIZES))
            for size, _h, bpp, payload in frames:
                self.assertEqual(bpp, 32)
                fw, fh, fbd, fct = _parse_png_ihdr(payload)
                self.assertEqual((fw, fh, fbd, fct), (size, size, 8, 6))

    def test_w_letter_geometry_is_symmetric_and_clear_of_dev_badge(self) -> None:
        rel_spans = generate_icons.render_supersampled_spans(dev=False)
        dev_spans = generate_icons.render_supersampled_spans(dev=True)

        # Verify horizontal symmetry of release icon across x = 1024 on the 2048x2048 subpixel grid.
        for row_idx in range(0, generate_icons.GRID_SIZE, 16):
            row = rel_spans[row_idx]
            mirrored = [
                (generate_icons.GRID_SIZE - x1, generate_icons.GRID_SIZE - x0, c) for x0, x1, c in reversed(row)
            ]
            self.assertEqual(row, mirrored, f"Release icon asymmetry at grid row {row_idx}")

        # Verify white "W" (color_idx=2) spans y = 250..780 (grid rows 500..1560) and never touches DEV pill (y >= 800).
        white_rows = [idx for idx, row in enumerate(rel_spans) if any(c == 2 for _, _, c in row)]
        self.assertTrue(white_rows)
        self.assertEqual(min(white_rows), int(generate_icons.W_TOP_Y * generate_icons.SUPERSAMPLE))
        self.assertEqual(max(white_rows), int(generate_icons.W_BOTTOM_Y * generate_icons.SUPERSAMPLE) - 1)

        # Verify DEV amber pill (color_idx=3) and dark glyph (color_idx=4) exist only in dev icon for y >= 800.
        amber_rows = [idx for idx, row in enumerate(dev_spans) if any(c == 3 for _, _, c in row)]
        dev_text_rows = [idx for idx, row in enumerate(dev_spans) if any(c == 4 for _, _, c in row)]
        self.assertTrue(amber_rows)
        self.assertTrue(dev_text_rows)
        self.assertGreaterEqual(min(amber_rows), 800 * generate_icons.SUPERSAMPLE)
        self.assertGreater(min(amber_rows), max(white_rows))

    def test_check_cli_detects_missing_or_drifted_files(self) -> None:
        with tempfile.TemporaryDirectory(prefix="wield-icons-") as tmp_str:
            tmp_dir = Path(tmp_str)
            out = io.StringIO()
            err = io.StringIO()
            with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
                rc_gen = generate_icons.main(["--out-dir", str(tmp_dir)])
            self.assertEqual(rc_gen, 0)

            with mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
                rc_ok = generate_icons.main(["--out-dir", str(tmp_dir), "--check"])
            self.assertEqual(rc_ok, 0)

            # Mutate one byte and assert --check catches it.
            (tmp_dir / "icon-dev.ico").write_bytes(b"corrupted")
            err_bad = io.StringIO()
            with mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", err_bad):
                rc_bad = generate_icons.main(["--out-dir", str(tmp_dir), "--check"])
            self.assertEqual(rc_bad, 1)
            self.assertIn("outdated icon-dev.ico", err_bad.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=1)
