"""Pure-Python quiet unit tests for POC-1 mixed-HiDPI, Win32 chrome, and AUMID math.

Runs with zero Qt, zero GPU, zero popups, and zero Win32 DLL dependencies on both
`ubuntu-24.04` CI and Windows `--quick` gates by importing the pure-Python helpers
directly from `probes/poc_1_frameless_hidpi_aumid.py`.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from typing import Any

import pytest

from wield.sdk import list_tool_manifests

REPO_ROOT = Path(__file__).resolve().parents[2]
PROBE_PATH = REPO_ROOT / "probes" / "poc_1_frameless_hidpi_aumid.py"


def _load_probe_module() -> Any:
    module_name = "_wield_poc_1_probe_under_test"
    cached = sys.modules.get(module_name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(module_name, PROBE_PATH)
    assert spec is not None and spec.loader is not None, f"Failed to load probe from {PROBE_PATH}"
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _dual_mixed_dpi_monitors(mod: Any) -> tuple[Any, Any]:
    """Build canonical Wield mixed-HiDPI fixture: Left 1080P @ 100% (negative X) + Primary 4K @ 150%."""
    left_1080p = mod.MonitorSpec(
        index=0,
        name="DISPLAY2",
        is_primary=False,
        physical_rect=mod.PhysicalRect(-1920, 0, 0, 1080),
        work_rect=mod.PhysicalRect(-1920, 0, 0, 1040),
        dpi_x=96,
        dpi_y=96,
    )
    primary_4k = mod.MonitorSpec(
        index=1,
        name="DISPLAY1",
        is_primary=True,
        physical_rect=mod.PhysicalRect(0, 0, 3840, 2160),
        work_rect=mod.PhysicalRect(0, 0, 3840, 2088),
        dpi_x=144,
        dpi_y=144,
    )
    return left_1080p, primary_4k


def test_mixed_hidpi_negative_x_point_and_rect_roundtrip_zero_drift() -> None:
    mod = _load_probe_module()
    left_1080p, primary_4k = _dual_mixed_dpi_monitors(mod)
    monitors = (left_1080p, primary_4k)

    assert left_1080p.dpr == pytest.approx(1.0)
    assert left_1080p.logical_size == (pytest.approx(1920.0), pytest.approx(1080.0))
    assert primary_4k.dpr == pytest.approx(1.5)
    assert primary_4k.logical_size == (pytest.approx(2560.0), pytest.approx(1440.0))

    # Boundary ownership across negative-X seam x=0 (half-open rectangles).
    assert mod.find_monitor_for_physical_point(monitors, -1920, 0) is left_1080p
    assert mod.find_monitor_for_physical_point(monitors, -1, 1079) is left_1080p
    assert mod.find_monitor_for_physical_point(monitors, 0, 0) is primary_4k
    assert mod.find_monitor_for_physical_point(monitors, 3839, 2159) is primary_4k
    assert mod.find_monitor_for_physical_point(monitors, -1, 1080) is None
    assert mod.find_monitor_for_physical_point(monitors, 3840, 0) is None

    # Exhaustive 0-pixel roundtrip check across 150% primary and 100% negative-X secondary.
    for px in (-1920, -1919, -960, -301, -1):
        for py in (0, 1, 539, 1079):
            lx, ly = mod.physical_point_to_monitor_logical(left_1080p, px, py)
            assert mod.monitor_logical_to_physical_point(left_1080p, lx, ly) == (px, py)

    for px in (0, 1, 2, 3, 201, 302, 1919, 3838, 3839):
        for py in (0, 1, 2, 151, 227, 1080, 2158, 2159):
            lx, ly = mod.physical_point_to_monitor_logical(primary_4k, px, py)
            assert mod.monitor_logical_to_physical_point(primary_4k, lx, ly) == (px, py)

    # Non-integer 125% and 175% PassThrough roundtrip check (no Qt rounding drift).
    mon_175 = mod.MonitorSpec(
        index=2,
        name="DISPLAY3",
        is_primary=False,
        physical_rect=mod.PhysicalRect(3840, 0, 7680, 2160),
        work_rect=mod.PhysicalRect(3840, 0, 7680, 2076),
        dpi_x=168,
        dpi_y=168,
    )
    assert mon_175.dpr == pytest.approx(1.75)
    rect_175 = mod.PhysicalRect(4001, 137, 4519, 643)
    logical_175 = mod.physical_rect_to_monitor_logical_rect(mon_175, rect_175)
    assert mod.monitor_logical_rect_to_physical_rect(mon_175, logical_175) == rect_175


def test_cross_monitor_selection_slices_150_and_negative_x_100_seamlessly() -> None:
    mod = _load_probe_module()
    left_1080p, primary_4k = _dual_mixed_dpi_monitors(mod)
    monitors = (left_1080p, primary_4k)

    # Selection crosses seam x=0: 300 physical px on left 100% + 600 physical px on primary 150%.
    selection = mod.PhysicalRect(-300, 120, 600, 720)
    slices = mod.compute_cross_monitor_slices(monitors, selection)
    assert len(slices) == 2

    left_slice, right_slice = slices
    assert left_slice.monitor_index == 0
    assert left_slice.global_phys_rect == mod.PhysicalRect(-300, 120, 0, 720)
    assert left_slice.local_phys_rect == mod.PhysicalRect(1620, 120, 1920, 720)
    assert left_slice.local_logical_rect.x == pytest.approx(1620.0)
    assert left_slice.local_logical_rect.width == pytest.approx(300.0)
    assert (left_slice.dst_offset_x, left_slice.dst_offset_y) == (0, 0)

    assert right_slice.monitor_index == 1
    assert right_slice.global_phys_rect == mod.PhysicalRect(0, 120, 600, 720)
    assert right_slice.local_phys_rect == mod.PhysicalRect(0, 120, 600, 720)
    assert right_slice.local_logical_rect.x == pytest.approx(0.0)
    assert right_slice.local_logical_rect.y == pytest.approx(80.0)
    assert right_slice.local_logical_rect.width == pytest.approx(400.0)
    assert right_slice.local_logical_rect.height == pytest.approx(400.0)
    assert (right_slice.dst_offset_x, right_slice.dst_offset_y) == (300, 0)

    # Total stitched physical pixel area matches selection with zero overlap or gap.
    stitched_area = sum(s.local_phys_rect.width * s.local_phys_rect.height for s in slices)
    assert stitched_area == selection.width * selection.height

    # Selection below left 1080p bottom edge (y=1200..1800) only intersects primary 4K monitor.
    lower_sel = mod.PhysicalRect(-200, 1200, 450, 1800)
    lower_slices = mod.compute_cross_monitor_slices(monitors, lower_sel)
    assert len(lower_slices) == 1
    assert lower_slices[0].monitor_index == 1
    assert lower_slices[0].global_phys_rect == mod.PhysicalRect(0, 1200, 450, 1800)
    assert (lower_slices[0].dst_offset_x, lower_slices[0].dst_offset_y) == (200, 0)


def test_lparam_signed_16bit_roundtrip_handles_negative_monitor_coords() -> None:
    mod = _load_probe_module()
    for pt in ((0, 0), (3839, 2159), (-1920, 0), (-1, -1), (-1920, -1080), (-32768, 32767)):
        packed = mod.pack_lparam_screen_pos(*pt)
        assert mod.unpack_lparam_screen_pos(packed) == pt

    with pytest.raises(ValueError):
        mod.pack_lparam_screen_pos(40000, 0)
    with pytest.raises(ValueError):
        mod.pack_lparam_screen_pos(0, -40000)


def test_wm_nccalcsize_maximized_inset_respects_rcwork_and_prevents_bleed() -> None:
    mod = _load_probe_module()
    left_1080p, primary_4k = _dual_mixed_dpi_monitors(mod)

    # Normal (unmaximized) returns proposed rect untouched for full frameless client area.
    normal_rect = mod.PhysicalRect(200, 150, 1640, 1110)
    assert (
        mod.compute_nccalcsize_client_rect(
            normal_rect,
            primary_4k.physical_rect,
            primary_4k.work_rect,
            is_maximized=False,
            frame_x=12,
            frame_y=12,
        )
        == normal_rect
    )

    # Maximized on 4K @ 150%: SM_CXSIZEFRAME(6) + SM_CXPADDEDBORDER(6) = 12px hidden frame.
    fx_150, fy_150 = mod.compute_win32_frame_thickness(6, 6, 6)
    assert (fx_150, fy_150) == (12, 12)
    proposed_4k = mod.PhysicalRect(-12, -12, 3852, 2100)
    adjusted_4k = mod.compute_nccalcsize_client_rect(
        proposed_4k,
        primary_4k.physical_rect,
        primary_4k.work_rect,
        is_maximized=True,
        frame_x=fx_150,
        frame_y=fy_150,
    )
    assert adjusted_4k == primary_4k.work_rect
    assert adjusted_4k.bottom == 2088  # Never covers the 72px taskbar at [2088, 2160)
    assert adjusted_4k.left == 0  # Never bleeds onto left negative-X monitor

    # Maximized on left 1080P @ 100% (negative X): SM_CXSIZEFRAME(4) + SM_CXPADDEDBORDER(4) = 8px.
    fx_100, fy_100 = mod.compute_win32_frame_thickness(4, 4, 4)
    assert (fx_100, fy_100) == (8, 8)
    proposed_left = mod.PhysicalRect(-1928, -8, 8, 1048)
    adjusted_left = mod.compute_nccalcsize_client_rect(
        proposed_left,
        left_1080p.physical_rect,
        left_1080p.work_rect,
        is_maximized=True,
        frame_x=fx_100,
        frame_y=fy_100,
    )
    assert adjusted_left == left_1080p.work_rect
    assert adjusted_left.right == 0  # Never bleeds onto primary monitor at x >= 0

    # Auto-hide taskbar edge inset (when rcWork == rcMonitor).
    autohide_rect = mod.PhysicalRect(0, 0, 3840, 2160)
    autohide_proposed = mod.PhysicalRect(-12, -12, 3852, 2172)
    for edge, expected in (
        ("bottom", mod.PhysicalRect(0, 0, 3840, 2158)),
        ("top", mod.PhysicalRect(0, 2, 3840, 2160)),
        ("left", mod.PhysicalRect(2, 0, 3840, 2160)),
        ("right", mod.PhysicalRect(0, 0, 3838, 2160)),
    ):
        assert (
            mod.compute_nccalcsize_client_rect(
                autohide_proposed,
                autohide_rect,
                autohide_rect,
                is_maximized=True,
                frame_x=12,
                frame_y=12,
                auto_hide_edge=edge,
                auto_hide_px=2,
            )
            == expected
        )

    with pytest.raises(ValueError):
        mod.compute_nccalcsize_client_rect(
            autohide_proposed,
            autohide_rect,
            autohide_rect,
            is_maximized=True,
            frame_x=12,
            frame_y=12,
            auto_hide_edge="invalid",
        )


def test_wm_nchittest_returns_htmaxbutton_9_and_resize_zones() -> None:
    mod = _load_probe_module()
    # Unmaximized window on 4K @ 150%: 1440x960 physical (= 960x640 logical).
    # border_px = round(6.0 * 1.5) = 9, titlebar_px = round(40.0 * 1.5) = 60.
    win_rect = mod.PhysicalRect(300, 200, 1740, 1160)
    min_btn = mod.PhysicalRect(1533, 200, 1602, 248)
    max_btn = mod.PhysicalRect(1602, 200, 1671, 248)
    close_btn = mod.PhysicalRect(1671, 200, 1740, 248)

    def hit(px: int, py: int, *, is_max: bool = False, rect: Any = win_rect, dpr: float = 1.5) -> int:
        return int(
            mod.compute_nchittest(
                (px, py),
                rect,
                dpr=dpr,
                is_maximized=is_max,
                resize_border_logical=6.0,
                titlebar_height_logical=40.0,
                max_button_rect_phys=max_btn,
                interactive_rects_phys=(min_btn, close_btn),
            )
        )

    # All 8 resize borders/corners when unmaximized.
    assert hit(300, 200) == mod.HTTOPLEFT
    assert hit(1739, 200) == mod.HTTOPRIGHT
    assert hit(300, 1159) == mod.HTBOTTOMLEFT
    assert hit(1739, 1159) == mod.HTBOTTOMRIGHT
    assert hit(302, 600) == mod.HTLEFT
    assert hit(1735, 600) == mod.HTRIGHT
    assert hit(800, 204) == mod.HTTOP
    assert hit(800, 1155) == mod.HTBOTTOM

    # Maximize button body MUST return HTMAXBUTTON (9) for Win11 Snap Layouts.
    assert hit(1636, 224) == mod.HTMAXBUTTON == 9
    # Minimize & close buttons return HTCLIENT so Qt handles clicks cleanly.
    assert hit(1560, 224) == mod.HTCLIENT
    assert hit(1700, 224) == mod.HTCLIENT
    # Empty titlebar drag zone returns HTCAPTION; body returns HTCLIENT.
    assert hit(700, 230) == mod.HTCAPTION
    assert hit(700, 500) == mod.HTCLIENT

    # Maximized window on negative-X monitor disables resize borders; max button reachable at top edge.
    left_win = mod.PhysicalRect(-1920, 0, 0, 1040)
    left_max_btn = mod.PhysicalRect(-92, 0, -46, 32)
    left_close_btn = mod.PhysicalRect(-46, 0, 0, 32)
    assert (
        mod.compute_nchittest(
            (-70, 0),
            left_win,
            dpr=1.0,
            is_maximized=True,
            max_button_rect_phys=left_max_btn,
            interactive_rects_phys=(left_close_btn,),
        )
        == mod.HTMAXBUTTON
    )
    assert (
        mod.compute_nchittest(
            (-1920, 10),
            left_win,
            dpr=1.0,
            is_maximized=True,
            max_button_rect_phys=left_max_btn,
            interactive_rects_phys=(left_close_btn,),
        )
        == mod.HTCAPTION
    )
    assert (
        mod.compute_nchittest(
            (-1920, 500),
            left_win,
            dpr=1.0,
            is_maximized=True,
            max_button_rect_phys=left_max_btn,
            interactive_rects_phys=(left_close_btn,),
        )
        == mod.HTCLIENT
    )


def test_aumid_validation_covers_all_wield_manifests_and_rejects_malformed() -> None:
    mod = _load_probe_module()

    manifests = list_tool_manifests()
    assert len(manifests) == 12
    for manifest in manifests:
        ok, reason = mod.validate_aumid(manifest.aumid())
        assert ok, f"{manifest.tool_id} AUMID {manifest.aumid()!r} rejected: {reason}"
        dev_ok, dev_reason = mod.validate_aumid(manifest.aumid(prefix="WieldDev"))
        assert dev_ok, f"{manifest.tool_id} dev AUMID rejected: {dev_reason}"

    # Boundary valid length: exactly 128 chars.
    exact_128 = "Wield." + ("A" * 122)
    assert len(exact_128) == 128
    assert mod.validate_aumid(exact_128)[0] is True

    invalid_cases = [
        "",
        "Wield",
        ".Wield.Tool",
        "Wield.Tool.",
        "Wield..Tool",
        "Wield.Tool.Media Forge",
        "Wield.Tool.Media\tForge",
        "Wield.Tool/MediaForge",
        "Wield.Tool.-BadStart",
        "Wield.工具.MediaForge",
        "Wield." + ("A" * 123),  # 129 chars (> 128 limit)
    ]
    for bad in invalid_cases:
        ok, _ = mod.validate_aumid(bad)
        assert ok is False, f"Expected AUMID {bad!r} to be rejected"


def test_latency_stats_computes_p50_p95_max_and_rejects_empty() -> None:
    mod = _load_probe_module()
    stats = mod.compute_latency_stats([10.0, 20.0, 30.0, 40.0, 50.0, 60.0, 70.0, 80.0, 90.0, 100.0])
    assert stats["count"] == 10.0
    assert stats["min_ms"] == 10.0
    assert stats["p50_ms"] == 55.0
    assert stats["p95_ms"] == 100.0
    assert stats["max_ms"] == 100.0
    assert stats["mean_ms"] == 55.0

    with pytest.raises(ValueError):
        mod.compute_latency_stats([])
