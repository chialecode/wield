"""Tests for the headless PySide6 UI screenshot & geometry assertion pipeline.

Pure-Python unit tests validate the geometry assertion engine, pure-Python PNG
pixel-variance verifier, and curated `docs/assets/wield-*.png` files without
importing `PySide6`. The `@pytest.mark.gui` tests execute
`scripts/capture_docs_shots.py` in isolated offscreen subprocesses so parent
pure-Python invariants (`"PySide6" not in sys.modules`) remain intact.
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
from typing import Any
import zlib

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT_PATH = REPO_ROOT / "scripts" / "capture_docs_shots.py"
DOCS_ASSETS_DIR = REPO_ROOT / "docs" / "assets"


def _load_capture_module() -> Any:
    spec = importlib.util.spec_from_file_location("wield_capture_docs_shots", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _write_solid_rgb_png(path: Path, width: int, height: int, rgb: tuple[int, int, int]) -> None:
    """Write a minimal valid 8-bit RGB PNG filled with one flat color (pure Python)."""
    r, g, b = rgb
    row = b"\x00" + bytes((r, g, b)) * width
    raw = row * height

    def _chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I4s", len(payload), tag) + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    png = (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw, level=1))
        + _chunk(b"IEND", b"")
    )
    path.write_bytes(png)


def _run_capture_subprocess(args: list[str]) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["WIELD_QUIET"] = "1"
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPT_PATH), *args],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )


def test_capture_module_imports_zero_pyside6_and_exposes_expected_scenes() -> None:
    # Verify in a fresh interpreter that importing the capture & assertion module loads zero PySide6.
    probe = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            (
                "import importlib.util, sys; "
                f"spec = importlib.util.spec_from_file_location('cap', {str(SCRIPT_PATH)!r}); "
                "mod = importlib.util.module_from_spec(spec); "
                "sys.modules['cap'] = mod; spec.loader.exec_module(mod); "
                "assert 'PySide6' not in sys.modules, 'PySide6 imported eagerly'"
            ),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert probe.returncode == 0, f"Eager PySide6 import detected:\n{probe.stderr}"

    mod = _load_capture_module()
    expected = mod.expected_asset_filenames()
    assert expected == (
        "wield-subtitle-studio-dark.png",
        "wield-subtitle-studio-light.png",
        "wield-ai-workbench-dark.png",
        "wield-ai-workbench-light.png",
        "wield-glossary-hub-dark.png",
        "wield-glossary-hub-light.png",
        "wield-model-hub-dark.png",
        "wield-model-hub-light.png",
        "wield-task-queue-dark.png",
        "wield-task-queue-light.png",
        "wield-settings-privacy-dark.png",
        "wield-settings-privacy-light.png",
    )


def test_geometry_assertion_engine_passes_valid_and_catches_regressions() -> None:
    mod = _load_capture_module()
    RectBox = mod.RectBox

    window = RectBox("window", 0, 0, 1280, 800)
    titlebar = RectBox("titlebar", 0, 0, 1280, 40)
    rail = RectBox("activity_rail", 0, 40, 48, 732)
    left = RectBox("left_sidebar", 48, 40, 260, 732)
    main = RectBox("main_panel", 308, 40, 640, 732)
    right = RectBox("right_sidebar", 948, 40, 332, 732)
    status = RectBox("status_bar", 0, 772, 1280, 28)

    checks, failures = mod.evaluate_scene_geometry(
        window_box=window,
        top_regions=(titlebar, rail, left, main, right, status),
        key_children=(
            (RectBox("search_box", 60, 56, 220, 32), left, 100, 24),
            (RectBox("video_stage", 320, 60, 616, 520), main, 320, 220),
        ),
        scanned_controls=(RectBox("primary_btn", 960, 60, 180, 34),),
    )
    assert checks >= 18
    assert failures == []

    # Regression 1: zero-height collapsed widget
    collapsed_errs = mod.check_non_zero_bounds(RectBox("collapsed_bar", 10, 10, 200, 0), min_width=40, min_height=18)
    assert any("collapsed" in err for err in collapsed_errs)

    # Regression 2: child clipping past parent right & bottom edges
    clip_errs = mod.check_child_within_parent(RectBox("overflow_btn", 290, 760, 120, 32), left, tolerance_px=2)
    assert len(clip_errs) == 2

    # Regression 3: overlapping top-level layout regions
    overlap_errs = mod.check_non_overlapping_regions(
        (RectBox("left_sidebar", 48, 40, 280, 732), RectBox("main_panel", 300, 40, 640, 732)),
        tolerance_px=1,
    )
    assert len(overlap_errs) == 1
    assert "overlap" in overlap_errs[0]


def test_pixel_variance_engine_rejects_blank_and_wrong_theme_png(tmp_path: Path) -> None:
    mod = _load_capture_module()
    blank_png = tmp_path / "blank-dark.png"
    _write_solid_rgb_png(blank_png, 160, 100, (18, 18, 22))

    stats, errs = mod.check_png_pixel_variance(
        blank_png,
        expected_width=160,
        expected_height=100,
        theme="light",
        min_file_bytes=2_000,
        min_stddev=6.0,
        min_buckets=16,
        require_teal=True,
    )
    assert stats.width == 160
    assert stats.height == 100
    assert stats.stddev_luminance < 0.1
    assert stats.distinct_color_buckets == 1
    assert any("likely blank" in e for e in errs)
    assert any("blank/flat" in e for e in errs)
    assert any("color buckets" in e for e in errs)
    assert any("too dark" in e for e in errs)
    assert any("teal Privacy Lock" in e for e in errs)


def test_curated_docs_assets_exist_and_pass_pixel_assertions() -> None:
    mod = _load_capture_module()
    for scene in mod.DEFAULT_SCENES:
        stem = mod.SCENE_FILE_STEMS[scene]
        for theme in mod.DEFAULT_THEMES:
            asset_path = DOCS_ASSETS_DIR / f"{stem}-{theme}.png"
            assert asset_path.is_file(), f"Missing curated UI asset: {asset_path}"
            stats, errs = mod.check_png_pixel_variance(
                asset_path,
                expected_width=mod.DEFAULT_WIDTH,
                expected_height=mod.DEFAULT_HEIGHT,
                theme=theme,
                min_file_bytes=40_000,
                max_file_bytes=500_000,
                min_light_luminance=130.0 if scene == "subtitle_studio" else 160.0,
                require_teal=(scene == "settings_privacy"),
            )
            assert errs == [], f"{asset_path.name} failed pixel assertions: {errs}"
            assert stats.distinct_color_buckets >= 30


@pytest.mark.gui
def test_offscreen_capture_pipeline_1280x800_all_scenes_and_themes(tmp_path: Path) -> None:
    had_pyside6 = "PySide6" in sys.modules
    mod = _load_capture_module()
    report_path = tmp_path / "uishots-1280.json"
    proc = _run_capture_subprocess(["--check-only", "--report", str(report_path)])
    if proc.returncode == mod.SKIP_NO_EGL_EXIT_CODE:
        pytest.skip("Linux headless runner lacks libEGL.so.1 / libGL.so.1 for PySide6")
    assert proc.returncode == 0, f"capture_docs_shots failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert ("PySide6" in sys.modules) == had_pyside6

    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload["passed"] is True
    assert payload["total_shots"] == 12
    assert payload["total_checks"] >= 750
    for item in payload["results"]:
        assert item["passed"] is True, f"{item['scene']}[{item['theme']}] failed: {item['failures']}"
        assert item["pixel_stats"]["width"] == 1280
        assert item["pixel_stats"]["height"] == 800
        assert item["pixel_stats"]["stddev_luminance"] >= 15.0


@pytest.mark.gui
def test_offscreen_capture_pipeline_960x640_narrow_responsive_layout(tmp_path: Path) -> None:
    mod = _load_capture_module()
    report_path = tmp_path / "uishots-960.json"
    proc = _run_capture_subprocess(
        ["--check-only", "--themes", "dark", "--width", "960", "--height", "640", "--report", str(report_path)]
    )
    if proc.returncode == mod.SKIP_NO_EGL_EXIT_CODE:
        pytest.skip("Linux headless runner lacks libEGL.so.1 / libGL.so.1 for PySide6")
    assert proc.returncode == 0, f"960x640 sweep failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"

    payload = json.loads(report_path.read_text(encoding="utf-8"))
    assert payload["passed"] is True
    assert payload["total_shots"] == 6
    assert payload["total_checks"] >= 350
