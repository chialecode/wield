# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = [
#   "PySide6-Essentials>=6.8.3",
#   "mss>=10.0",
#   "comtypes>=1.4",
# ]
# ///
"""POC-1 standalone verification probe for Wield (Issue #4).

Verifies three Windows 11 desktop / GUI uncertainties before MVP-1 business coding:
  A. Native frameless chrome (`WieldFramelessChrome`) via PySide6-Essentials + pure ctypes
     DWM/Win32 (`WM_NCCALCSIZE` maximized `rcWork` inset + `SM_CXPADDEDBORDER`, `WM_NCHITTEST`
     returning `HTMAXBUTTON (9)` for Win11 Snap Layouts, and `DwmSetWindowAttribute` dark mode,
     hardware rounded corners, and Mica Alt / Mica / Acrylic backdrops).
  B. Per-Monitor V2 + Qt `PassThrough` mixed-HiDPI screen enumeration, pre-warmed per-monitor
     `MonitorOverlayWindow` hot capture latency (`<120ms` redline, `mss` & Win32 `BitBlt`), and
     1px physical checkerboard zero-offset verification on non-integer scaling (e.g. 4K @ 150%).
  C. Pure `comtypes` / `ctypes` (zero `pywin32`) `.lnk` (`IShellLinkW` + `IPropertyStore`) and
     per-window `SHGetPropertyStoreForWindow` (`Relaunch*` before `PKEY_AppUserModel_ID`)
     roundtrip verification.

Pure-Python coordinate/Win32 math helpers live at module top level with zero third-party
imports so unit tests can exercise the exact same algorithms cross-platform on Linux CI.

Usage:
    uv run --no-project probes/poc_1_frameless_hidpi_aumid.py --json
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from dataclasses import dataclass
import json
import math
import platform
import re
import statistics
import sys
import tempfile
import time
from typing import Any

# ---------------------------------------------------------------------------
# Win32 / DWM / Hit-Test Constants (platform-independent numeric definitions)
# ---------------------------------------------------------------------------

WM_NCCALCSIZE = 0x0083
WM_NCHITTEST = 0x0084
WM_NCLBUTTONDOWN = 0x00A1
WM_NCLBUTTONUP = 0x00A2

HTCLIENT = 1
HTCAPTION = 2
HTMINBUTTON = 8
HTMAXBUTTON = 9
HTLEFT = 10
HTRIGHT = 11
HTTOP = 12
HTTOPLEFT = 13
HTTOPRIGHT = 14
HTBOTTOM = 15
HTBOTTOMLEFT = 16
HTBOTTOMRIGHT = 17
HTCLOSE = 20

GWL_STYLE = -16
WS_CAPTION = 0x00C00000
WS_SYSMENU = 0x00080000
WS_THICKFRAME = 0x00040000
WS_MINIMIZEBOX = 0x00020000
WS_MAXIMIZEBOX = 0x00010000
WS_POPUP = 0x80000000

SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020

SM_CXSIZEFRAME = 32
SM_CYSIZEFRAME = 33
SM_CXPADDEDBORDER = 92

DWMWA_EXTENDED_FRAME_BOUNDS = 9
DWMWA_USE_IMMERSIVE_DARK_MODE = 20
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWA_SYSTEMBACKDROP_TYPE = 38

DWMWCP_DEFAULT = 0
DWMWCP_DONOTROUND = 1
DWMWCP_ROUND = 2
DWMWCP_ROUNDSMALL = 3

DWMSBT_AUTO = 0
DWMSBT_NONE = 1
DWMSBT_MAINWINDOW = 2  # Mica
DWMSBT_TRANSIENTWINDOW = 3  # Acrylic
DWMSBT_TABBEDWINDOW = 4  # Mica Alt

DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
MDT_EFFECTIVE_DPI = 0
MONITOR_DEFAULTTONEAREST = 2
MONITORINFOF_PRIMARY = 1
PW_RENDERFULLCONTENT = 2

AUMID_MAX_LEN = 128
_AUMID_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")


# ---------------------------------------------------------------------------
# Pure-Python Data Models & Algorithms (unit-tested on Linux CI & Windows)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PhysicalRect:
    """Half-open desktop rectangle `[left, right) x [top, bottom)` in physical pixels."""

    left: int
    top: int
    right: int
    bottom: int

    def __post_init__(self) -> None:
        if self.right < self.left:
            raise ValueError(f"PhysicalRect right ({self.right}) < left ({self.left})")
        if self.bottom < self.top:
            raise ValueError(f"PhysicalRect bottom ({self.bottom}) < top ({self.top})")

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top

    @property
    def is_empty(self) -> bool:
        return self.width <= 0 or self.height <= 0

    def contains_point(self, x: int, y: int) -> bool:
        return self.left <= x < self.right and self.top <= y < self.bottom

    def intersect(self, other: PhysicalRect) -> PhysicalRect | None:
        left = max(self.left, other.left)
        top = max(self.top, other.top)
        right = min(self.right, other.right)
        bottom = min(self.bottom, other.bottom)
        if right <= left or bottom <= top:
            return None
        return PhysicalRect(left, top, right, bottom)

    def to_dict(self) -> dict[str, int]:
        return {
            "left": self.left,
            "top": self.top,
            "right": self.right,
            "bottom": self.bottom,
            "width": self.width,
            "height": self.height,
        }


@dataclass(frozen=True, slots=True)
class LogicalRect:
    """Floating-point logical rectangle `(x, y, width, height)` in device-independent pixels."""

    x: float
    y: float
    width: float
    height: float


@dataclass(frozen=True, slots=True)
class MonitorSpec:
    """Enumerated physical monitor metadata for per-monitor HiDPI mapping."""

    index: int
    name: str
    is_primary: bool
    physical_rect: PhysicalRect
    work_rect: PhysicalRect
    dpi_x: int
    dpi_y: int

    @property
    def dpr_x(self) -> float:
        return self.dpi_x / 96.0

    @property
    def dpr_y(self) -> float:
        return self.dpi_y / 96.0

    @property
    def dpr(self) -> float:
        return self.dpr_x

    @property
    def logical_size(self) -> tuple[float, float]:
        return (self.physical_rect.width / self.dpr_x, self.physical_rect.height / self.dpr_y)


@dataclass(frozen=True, slots=True)
class MonitorCropSlice:
    """Single-monitor slice of a cross-monitor physical capture selection."""

    monitor_index: int
    global_phys_rect: PhysicalRect
    local_phys_rect: PhysicalRect
    local_logical_rect: LogicalRect
    dst_offset_x: int
    dst_offset_y: int


def unpack_lparam_screen_pos(lparam: int) -> tuple[int, int]:
    """Extract signed 16-bit `(x, y)` coordinates from a Win32 `WM_NCHITTEST` `lParam`.

    Critical for multi-monitor setups where secondary displays sit to the left or above
    the primary monitor and therefore carry negative physical X/Y coordinates.
    """
    raw_x = lparam & 0xFFFF
    raw_y = (lparam >> 16) & 0xFFFF
    x = raw_x - 0x10000 if raw_x >= 0x8000 else raw_x
    y = raw_y - 0x10000 if raw_y >= 0x8000 else raw_y
    return x, y


def pack_lparam_screen_pos(x: int, y: int) -> int:
    """Pack signed 16-bit `(x, y)` coordinates into a Win32 `lParam`."""
    if not (-32768 <= x <= 32767 and -32768 <= y <= 32767):
        raise ValueError(f"Coordinates ({x}, {y}) out of signed 16-bit range")
    return ((y & 0xFFFF) << 16) | (x & 0xFFFF)


def find_monitor_for_physical_point(monitors: Sequence[MonitorSpec], px: int, py: int) -> MonitorSpec | None:
    """Return the monitor whose physical rectangle contains `(px, py)`."""
    for monitor in monitors:
        if monitor.physical_rect.contains_point(px, py):
            return monitor
    return None


def physical_point_to_monitor_logical(monitor: MonitorSpec, px: int, py: int) -> tuple[float, float]:
    """Convert desktop physical coordinates to monitor-local logical coordinates (PassThrough)."""
    lx = (px - monitor.physical_rect.left) / monitor.dpr_x
    ly = (py - monitor.physical_rect.top) / monitor.dpr_y
    return lx, ly


def monitor_logical_to_physical_point(monitor: MonitorSpec, lx: float, ly: float) -> tuple[int, int]:
    """Convert monitor-local logical coordinates back to desktop physical pixels (0px drift)."""
    px = monitor.physical_rect.left + round(lx * monitor.dpr_x)
    py = monitor.physical_rect.top + round(ly * monitor.dpr_y)
    return px, py


def physical_rect_to_monitor_logical_rect(monitor: MonitorSpec, rect: PhysicalRect) -> LogicalRect:
    """Convert a desktop physical rect inside `monitor` into monitor-local logical rect."""
    x0, y0 = physical_point_to_monitor_logical(monitor, rect.left, rect.top)
    x1, y1 = physical_point_to_monitor_logical(monitor, rect.right, rect.bottom)
    return LogicalRect(x=x0, y=y0, width=x1 - x0, height=y1 - y0)


def monitor_logical_rect_to_physical_rect(monitor: MonitorSpec, rect: LogicalRect) -> PhysicalRect:
    """Convert a monitor-local logical rect back into exact desktop physical pixels."""
    left, top = monitor_logical_to_physical_point(monitor, rect.x, rect.y)
    right, bottom = monitor_logical_to_physical_point(monitor, rect.x + rect.width, rect.y + rect.height)
    return PhysicalRect(left=left, top=top, right=right, bottom=bottom)


def compute_cross_monitor_slices(
    monitors: Sequence[MonitorSpec],
    selection_phys: PhysicalRect,
) -> list[MonitorCropSlice]:
    """Split a global physical selection across per-monitor overlays for seamless stitching."""
    slices: list[MonitorCropSlice] = []
    for monitor in monitors:
        inter = selection_phys.intersect(monitor.physical_rect)
        if inter is None:
            continue
        local_phys = PhysicalRect(
            left=inter.left - monitor.physical_rect.left,
            top=inter.top - monitor.physical_rect.top,
            right=inter.right - monitor.physical_rect.left,
            bottom=inter.bottom - monitor.physical_rect.top,
        )
        local_logical = physical_rect_to_monitor_logical_rect(monitor, inter)
        slices.append(
            MonitorCropSlice(
                monitor_index=monitor.index,
                global_phys_rect=inter,
                local_phys_rect=local_phys,
                local_logical_rect=local_logical,
                dst_offset_x=inter.left - selection_phys.left,
                dst_offset_y=inter.top - selection_phys.top,
            )
        )
    return slices


def compute_win32_frame_thickness(
    cx_sizeframe: int,
    cy_sizeframe: int,
    cx_padded_border: int,
) -> tuple[int, int]:
    """Compute hidden Win32 resize border thickness (`SM_C{X,Y}SIZEFRAME + SM_CXPADDEDBORDER`)."""
    if cx_sizeframe < 0 or cy_sizeframe < 0 or cx_padded_border < 0:
        raise ValueError("Win32 frame metrics must be non-negative")
    return cx_sizeframe + cx_padded_border, cy_sizeframe + cx_padded_border


def compute_nccalcsize_client_rect(
    proposed: PhysicalRect,
    monitor_rect: PhysicalRect,
    work_rect: PhysicalRect,
    *,
    is_maximized: bool,
    frame_x: int,
    frame_y: int,
    auto_hide_edge: str | None = None,
    auto_hide_px: int = 2,
) -> PhysicalRect:
    """Compute frameless client rect for `WM_NCCALCSIZE` (`wParam == TRUE`).

    When maximized, insets the oversized `WS_THICKFRAME` proposed rect by `(frame_x, frame_y)`
    and clamps strictly to `work_rect` so the window never covers the taskbar or overflows onto
    an adjacent monitor. Supports optional auto-hide taskbar edge margin when `work_rect == monitor_rect`.
    """
    if not is_maximized:
        return proposed

    left = max(proposed.left + frame_x, work_rect.left)
    top = max(proposed.top + frame_y, work_rect.top)
    right = min(proposed.right - frame_x, work_rect.right)
    bottom = min(proposed.bottom - frame_y, work_rect.bottom)

    if auto_hide_edge is not None and work_rect == monitor_rect and auto_hide_px > 0:
        if auto_hide_edge == "bottom":
            bottom = max(top, bottom - auto_hide_px)
        elif auto_hide_edge == "top":
            top = min(bottom, top + auto_hide_px)
        elif auto_hide_edge == "left":
            left = min(right, left + auto_hide_px)
        elif auto_hide_edge == "right":
            right = max(left, right - auto_hide_px)
        else:
            raise ValueError(f"Unsupported auto_hide_edge: {auto_hide_edge!r}")

    return PhysicalRect(left=left, top=top, right=right, bottom=bottom)


def compute_nchittest(
    cursor_phys: tuple[int, int],
    window_rect_phys: PhysicalRect,
    *,
    dpr: float,
    is_maximized: bool,
    resize_border_logical: float = 6.0,
    titlebar_height_logical: float = 40.0,
    max_button_rect_phys: PhysicalRect | None = None,
    interactive_rects_phys: Sequence[PhysicalRect] = (),
) -> int:
    """Compute Win32 `WM_NCHITTEST` hit result for `WieldFramelessChrome`.

    Returns `HTMAXBUTTON (9)` when hovering the custom maximize button to trigger Win11
    native Snap Layouts, resize `HT*` codes on unmaximized edges, `HTCAPTION (2)` on empty
    titlebar area, and `HTCLIENT (1)` elsewhere.
    """
    if dpr <= 0:
        raise ValueError(f"dpr must be positive, got {dpr}")
    x, y = cursor_phys
    if not window_rect_phys.contains_point(x, y):
        return HTCLIENT

    if not is_maximized:
        border_px = max(1, round(resize_border_logical * dpr))
        on_left = x < window_rect_phys.left + border_px
        on_right = x >= window_rect_phys.right - border_px
        on_top = y < window_rect_phys.top + border_px
        on_bottom = y >= window_rect_phys.bottom - border_px

        if on_top and on_left:
            return HTTOPLEFT
        if on_top and on_right:
            return HTTOPRIGHT
        if on_bottom and on_left:
            return HTBOTTOMLEFT
        if on_bottom and on_right:
            return HTBOTTOMRIGHT
        if on_left:
            return HTLEFT
        if on_right:
            return HTRIGHT
        if on_top:
            return HTTOP
        if on_bottom:
            return HTBOTTOM

    if max_button_rect_phys is not None and max_button_rect_phys.contains_point(x, y):
        return HTMAXBUTTON

    for rect in interactive_rects_phys:
        if rect.contains_point(x, y):
            return HTCLIENT

    titlebar_px = max(1, round(titlebar_height_logical * dpr))
    if y < window_rect_phys.top + titlebar_px:
        return HTCAPTION

    return HTCLIENT


def validate_aumid(aumid: str) -> tuple[bool, str]:
    """Validate a Windows AppUserModelID against Microsoft & Wield naming constraints.

    Constraints:
    - Non-empty, `<= 128` characters, ASCII-only, no whitespace.
    - Dot-separated segments with at least 2 segments (`Company.Product[.SubProduct]`).
    - Each segment matches `^[A-Za-z0-9][A-Za-z0-9_-]*$`.
    """
    if not aumid:
        return False, "AUMID must not be empty"
    if len(aumid) > AUMID_MAX_LEN:
        return False, f"AUMID length {len(aumid)} exceeds Windows limit {AUMID_MAX_LEN}"
    if any(ch.isspace() for ch in aumid):
        return False, "AUMID must not contain whitespace"
    if not aumid.isascii():
        return False, "AUMID must contain ASCII characters only"
    segments = aumid.split(".")
    if len(segments) < 2:
        return False, "AUMID must have at least two dot-separated segments"
    for seg in segments:
        if not seg or not _AUMID_SEGMENT_RE.match(seg):
            return False, f"Invalid AUMID segment: {seg!r}"
    return True, "ok"


def compute_latency_stats(samples_ms: Sequence[float]) -> dict[str, float]:
    """Compute P50 / P95 / Min / Max / Mean summary statistics (in milliseconds)."""
    if not samples_ms:
        raise ValueError("samples_ms must not be empty")
    ordered = sorted(samples_ms)
    p95_idx = min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1)
    return {
        "count": float(len(ordered)),
        "min_ms": round(ordered[0], 3),
        "p50_ms": round(statistics.median(ordered), 3),
        "p95_ms": round(ordered[p95_idx], 3),
        "max_ms": round(ordered[-1], 3),
        "mean_ms": round(statistics.fmean(ordered), 3),
    }


# ---------------------------------------------------------------------------
# Live Windows 11 Hardware Probe Implementation (lazy third-party imports)
# ---------------------------------------------------------------------------


def _format_hr(hr: int) -> str:
    return f"0x{hr & 0xFFFFFFFF:08X}"


def _run_live_win11_probe(hot_iterations: int = 10) -> dict[str, Any]:
    if sys.platform != "win32":
        raise RuntimeError(f"POC-1 live probe requires Windows, current platform is {sys.platform}")

    import ctypes
    from ctypes import (
        HRESULT,
        POINTER,
        Structure,
        byref,
        c_int,
        c_long,
        c_uint,
        c_ushort,
        c_void_p,
        c_wchar_p,
        wintypes,
    )

    # Use isolated WinDLL handles (never mutate global ctypes.windll prototypes shared by mss/etc.).
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
    shcore = ctypes.WinDLL("shcore", use_last_error=True)
    shell32 = ctypes.WinDLL("shell32", use_last_error=True)
    ole32 = ctypes.WinDLL("ole32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    # --- Configure Win32 function prototypes safely for 64-bit pointers ---
    user32.SetProcessDpiAwarenessContext.argtypes = [c_void_p]
    user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
    user32.GetThreadDpiAwarenessContext.argtypes = []
    user32.GetThreadDpiAwarenessContext.restype = c_void_p
    user32.AreDpiAwarenessContextsEqual.argtypes = [c_void_p, c_void_p]
    user32.AreDpiAwarenessContextsEqual.restype = wintypes.BOOL
    user32.GetDpiForWindow.argtypes = [wintypes.HWND]
    user32.GetDpiForWindow.restype = c_uint
    user32.GetSystemMetricsForDpi.argtypes = [c_int, c_uint]
    user32.GetSystemMetricsForDpi.restype = c_int
    user32.IsZoomed.argtypes = [wintypes.HWND]
    user32.IsZoomed.restype = wintypes.BOOL
    user32.GetWindowRect.argtypes = [wintypes.HWND, POINTER(wintypes.RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.GetClientRect.argtypes = [wintypes.HWND, POINTER(wintypes.RECT)]
    user32.GetClientRect.restype = wintypes.BOOL
    user32.ClientToScreen.argtypes = [wintypes.HWND, POINTER(wintypes.POINT)]
    user32.ClientToScreen.restype = wintypes.BOOL
    user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    user32.MonitorFromWindow.restype = wintypes.HMONITOR
    user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.SendMessageW.restype = ctypes.c_ssize_t
    user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        c_int,
        c_int,
        c_int,
        c_int,
        wintypes.UINT,
    ]
    user32.SetWindowPos.restype = wintypes.BOOL
    user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, c_int]
    user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, c_int, ctypes.c_ssize_t]
    user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
    user32.GetDC.argtypes = [wintypes.HWND]
    user32.GetDC.restype = wintypes.HDC
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.ReleaseDC.restype = c_int
    user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
    user32.PrintWindow.restype = wintypes.BOOL
    user32.GetThreadDesktop.argtypes = [wintypes.DWORD]
    user32.GetThreadDesktop.restype = wintypes.HANDLE
    user32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    user32.OpenInputDesktop.restype = wintypes.HANDLE
    user32.CloseDesktop.argtypes = [wintypes.HANDLE]
    user32.CloseDesktop.restype = wintypes.BOOL
    user32.GetUserObjectInformationW.argtypes = [
        wintypes.HANDLE,
        c_int,
        c_void_p,
        wintypes.DWORD,
        POINTER(wintypes.DWORD),
    ]
    user32.GetUserObjectInformationW.restype = wintypes.BOOL

    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.CreateCompatibleDC.restype = wintypes.HDC
    gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, c_int, c_int]
    gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteObject.restype = wintypes.BOOL
    gdi32.DeleteDC.argtypes = [wintypes.HDC]
    gdi32.DeleteDC.restype = wintypes.BOOL
    gdi32.BitBlt.argtypes = [
        wintypes.HDC,
        c_int,
        c_int,
        c_int,
        c_int,
        wintypes.HDC,
        c_int,
        c_int,
        wintypes.DWORD,
    ]
    gdi32.BitBlt.restype = wintypes.BOOL
    gdi32.GetDIBits.argtypes = [
        wintypes.HDC,
        wintypes.HBITMAP,
        wintypes.UINT,
        wintypes.UINT,
        c_void_p,
        c_void_p,
        wintypes.UINT,
    ]
    gdi32.GetDIBits.restype = c_int

    dwmapi.DwmSetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, c_void_p, wintypes.DWORD]
    dwmapi.DwmSetWindowAttribute.restype = c_long
    dwmapi.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, c_void_p, wintypes.DWORD]
    dwmapi.DwmGetWindowAttribute.restype = c_long

    class MARGINS(Structure):
        _fields_ = [
            ("cxLeftWidth", c_int),
            ("cxRightWidth", c_int),
            ("cyTopHeight", c_int),
            ("cyBottomHeight", c_int),
        ]

    dwmapi.DwmExtendFrameIntoClientArea.argtypes = [wintypes.HWND, POINTER(MARGINS)]
    dwmapi.DwmExtendFrameIntoClientArea.restype = c_long

    class MONITORINFOEXW(Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", wintypes.RECT),
            ("rcWork", wintypes.RECT),
            ("dwFlags", wintypes.DWORD),
            ("szDevice", wintypes.WCHAR * 32),
        ]

    user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, POINTER(MONITORINFOEXW)]
    user32.GetMonitorInfoW.restype = wintypes.BOOL

    shcore.GetDpiForMonitor.argtypes = [wintypes.HMONITOR, c_int, POINTER(c_uint), POINTER(c_uint)]
    shcore.GetDpiForMonitor.restype = c_long

    def _desktop_name(hdesk: Any) -> str:
        if not hdesk:
            return ""
        buf = ctypes.create_unicode_buffer(256)
        needed = wintypes.DWORD()
        if user32.GetUserObjectInformationW(hdesk, 2, buf, ctypes.sizeof(buf), byref(needed)):
            return str(buf.value)
        return ""

    thread_desk = user32.GetThreadDesktop(kernel32.GetCurrentThreadId())
    thread_desk_name = _desktop_name(thread_desk)
    input_desk = user32.OpenInputDesktop(0, False, 0x0001)
    input_desk_name = _desktop_name(input_desk)
    if input_desk:
        user32.CloseDesktop(input_desk)
    on_active_input_desktop = bool(thread_desk_name and input_desk_name and thread_desk_name == input_desk_name)

    # 1. Lock PerMonitorV2 BEFORE constructing QApplication.
    set_dpi_ok = bool(user32.SetProcessDpiAwarenessContext(c_void_p(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)))
    current_ctx = user32.GetThreadDpiAwarenessContext()
    is_pmv2_active = bool(
        user32.AreDpiAwarenessContextsEqual(current_ctx, c_void_p(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2))
    )

    import comtypes
    from comtypes import COMMETHOD, GUID, IUnknown
    import comtypes.client
    import mss
    import PySide6
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtGui import QColor, QGuiApplication, QImage, QPainter, QPixmap
    from PySide6.QtWidgets import QApplication, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

    QGuiApplication.setHighDpiScaleFactorRoundingPolicy(Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    app = QApplication.instance()
    if app is None:
        app = QApplication([sys.argv[0]])
    assert isinstance(app, QApplication)
    app.setQuitOnLastWindowClosed(False)

    passthrough_active = (
        QGuiApplication.highDpiScaleFactorRoundingPolicy() == Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )

    def _pump(duration_ms: int = 120) -> None:
        deadline = time.perf_counter() + (duration_ms / 1000.0)
        while time.perf_counter() < deadline:
            app.processEvents()
            time.sleep(0.005)

    def _get_window_rect(hwnd: int) -> PhysicalRect:
        r = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, byref(r)):
            raise OSError(f"GetWindowRect failed for hwnd={hwnd}")
        return PhysicalRect(r.left, r.top, r.right, r.bottom)

    def _get_client_screen_rect(hwnd: int) -> PhysicalRect:
        cr = wintypes.RECT()
        pt = wintypes.POINT(0, 0)
        if not user32.GetClientRect(hwnd, byref(cr)):
            raise OSError(f"GetClientRect failed for hwnd={hwnd}")
        if not user32.ClientToScreen(hwnd, byref(pt)):
            raise OSError(f"ClientToScreen failed for hwnd={hwnd}")
        return PhysicalRect(pt.x + cr.left, pt.y + cr.top, pt.x + cr.right, pt.y + cr.bottom)

    def _get_monitor_info_for_hwnd(hwnd: int) -> tuple[PhysicalRect, PhysicalRect]:
        hmon = user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
        mi = MONITORINFOEXW()
        mi.cbSize = ctypes.sizeof(MONITORINFOEXW)
        if not user32.GetMonitorInfoW(hmon, byref(mi)):
            raise OSError("GetMonitorInfoW failed")
        return (
            PhysicalRect(mi.rcMonitor.left, mi.rcMonitor.top, mi.rcMonitor.right, mi.rcMonitor.bottom),
            PhysicalRect(mi.rcWork.left, mi.rcWork.top, mi.rcWork.right, mi.rcWork.bottom),
        )

    def _enumerate_monitors() -> list[MonitorSpec]:
        monitors: list[MonitorSpec] = []
        monitor_enum_proc = ctypes.WINFUNCTYPE(
            wintypes.BOOL,
            wintypes.HMONITOR,
            wintypes.HDC,
            POINTER(wintypes.RECT),
            wintypes.LPARAM,
        )

        def _cb(hmon: Any, _hdc: Any, _lprc: Any, _lparam: Any) -> bool:
            mi = MONITORINFOEXW()
            mi.cbSize = ctypes.sizeof(MONITORINFOEXW)
            if user32.GetMonitorInfoW(hmon, byref(mi)):
                dpi_x = c_uint(96)
                dpi_y = c_uint(96)
                shcore.GetDpiForMonitor(hmon, MDT_EFFECTIVE_DPI, byref(dpi_x), byref(dpi_y))
                monitors.append(
                    MonitorSpec(
                        index=len(monitors),
                        name=mi.szDevice,
                        is_primary=bool(mi.dwFlags & MONITORINFOF_PRIMARY),
                        physical_rect=PhysicalRect(
                            mi.rcMonitor.left, mi.rcMonitor.top, mi.rcMonitor.right, mi.rcMonitor.bottom
                        ),
                        work_rect=PhysicalRect(mi.rcWork.left, mi.rcWork.top, mi.rcWork.right, mi.rcWork.bottom),
                        dpi_x=int(dpi_x.value),
                        dpi_y=int(dpi_y.value),
                    )
                )
            return True

        cb = monitor_enum_proc(_cb)
        user32.EnumDisplayMonitors(None, None, cb, 0)
        return monitors

    # =========================================================================
    # VERIFICATION A: Win11 Native Frameless Chrome (WieldFramelessChrome)
    # =========================================================================
    class NCCALCSIZE_PARAMS(Structure):
        _fields_ = [
            ("rgrc", wintypes.RECT * 3),
            ("lppos", c_void_p),
        ]

    class MSG(Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("message", wintypes.UINT),
            ("wParam", wintypes.WPARAM),
            ("lParam", wintypes.LPARAM),
            ("time", wintypes.DWORD),
            ("pt", wintypes.POINT),
        ]

    class WieldFramelessProbeWindow(QWidget):
        """Minimal Win11 native frameless window implementing WieldFramelessChrome."""

        def __init__(self) -> None:
            super().__init__()
            self.setWindowTitle("Wield POC-1 Frameless Probe")
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
            self.resize(960, 640)

            self.nccalcsize_calls = 0
            self.maximized_nccalcsize_rect: PhysicalRect | None = None
            self.dwm_results: dict[str, dict[str, Any]] = {}

            root_layout = QVBoxLayout(self)
            root_layout.setContentsMargins(0, 0, 0, 0)
            root_layout.setSpacing(0)

            self.titlebar = QWidget(self)
            self.titlebar.setFixedHeight(40)
            tb_layout = QHBoxLayout(self.titlebar)
            tb_layout.setContentsMargins(12, 0, 0, 0)
            tb_layout.setSpacing(0)

            self.title_label = QLabel("Wield POC-1 Frameless Chrome", self.titlebar)
            self.title_label.setStyleSheet("color: #F3F3F3; font-size: 13px; font-weight: 600;")
            tb_layout.addWidget(self.title_label)
            tb_layout.addStretch(1)

            self.min_button = QPushButton("-", self.titlebar)
            self.max_button = QPushButton("[]", self.titlebar)
            self.close_button = QPushButton("X", self.titlebar)
            for btn in (self.min_button, self.max_button, self.close_button):
                btn.setFixedSize(46, 32)
                btn.setStyleSheet("background: rgba(255,255,255,0.08); color: #F3F3F3; border: none;")
                tb_layout.addWidget(btn, 0, Qt.AlignmentFlag.AlignTop)

            root_layout.addWidget(self.titlebar)
            self.body = QWidget(self)
            self.body.setStyleSheet("background: rgba(36, 36, 36, 0.72);")
            root_layout.addWidget(self.body, 1)

        def apply_win11_chrome(self) -> None:
            hwnd = int(self.winId())
            style = user32.GetWindowLongPtrW(hwnd, GWL_STYLE)
            desired = (style | WS_CAPTION | WS_THICKFRAME | WS_MAXIMIZEBOX | WS_MINIMIZEBOX | WS_SYSMENU) & ~WS_POPUP
            user32.SetWindowLongPtrW(hwnd, GWL_STYLE, desired)

            margins = MARGINS(-1, -1, -1, -1)
            hr_extend = dwmapi.DwmExtendFrameIntoClientArea(hwnd, byref(margins))
            self.dwm_results["extend_frame_into_client_area"] = {
                "hresult": _format_hr(hr_extend),
                "ok": hr_extend == 0,
            }

            dark_val = c_int(1)
            hr_dark = dwmapi.DwmSetWindowAttribute(
                hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE, byref(dark_val), ctypes.sizeof(dark_val)
            )
            self.dwm_results["immersive_dark_mode"] = {
                "attribute": DWMWA_USE_IMMERSIVE_DARK_MODE,
                "value": 1,
                "hresult": _format_hr(hr_dark),
                "ok": hr_dark == 0,
            }

            corner_val = c_int(DWMWCP_ROUND)
            hr_corner = dwmapi.DwmSetWindowAttribute(
                hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, byref(corner_val), ctypes.sizeof(corner_val)
            )
            self.dwm_results["window_corner_preference"] = {
                "attribute": DWMWA_WINDOW_CORNER_PREFERENCE,
                "value": DWMWCP_ROUND,
                "hresult": _format_hr(hr_corner),
                "ok": hr_corner == 0,
            }

            for label, backdrop_code in (
                ("backdrop_mica_2", DWMSBT_MAINWINDOW),
                ("backdrop_acrylic_3", DWMSBT_TRANSIENTWINDOW),
                ("backdrop_mica_alt_4", DWMSBT_TABBEDWINDOW),
            ):
                val = c_int(backdrop_code)
                hr_bd = dwmapi.DwmSetWindowAttribute(hwnd, DWMWA_SYSTEMBACKDROP_TYPE, byref(val), ctypes.sizeof(val))
                self.dwm_results[label] = {
                    "attribute": DWMWA_SYSTEMBACKDROP_TYPE,
                    "value": backdrop_code,
                    "hresult": _format_hr(hr_bd),
                    "ok": hr_bd == 0,
                }

            user32.SetWindowPos(
                hwnd,
                0,
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
            )

        def _child_physical_rect(self, child: QWidget, hwnd: int, dpr: float) -> PhysicalRect:
            pt = wintypes.POINT(0, 0)
            user32.ClientToScreen(hwnd, byref(pt))
            local_tl = child.mapTo(self, QPoint(0, 0))
            left = pt.x + round(local_tl.x() * dpr)
            top = pt.y + round(local_tl.y() * dpr)
            right = pt.x + round((local_tl.x() + child.width()) * dpr)
            bottom = pt.y + round((local_tl.y() + child.height()) * dpr)
            return PhysicalRect(left, top, right, bottom)

        def nativeEvent(self, eventType: Any, message: Any) -> Any:
            if eventType in (b"windows_generic_MSG", "windows_generic_MSG"):
                msg = MSG.from_address(int(message))
                hwnd = int(msg.hwnd)
                if msg.message == WM_NCCALCSIZE and msg.wParam != 0:
                    self.nccalcsize_calls += 1
                    params = NCCALCSIZE_PARAMS.from_address(int(msg.lParam))
                    proposed = PhysicalRect(
                        params.rgrc[0].left,
                        params.rgrc[0].top,
                        params.rgrc[0].right,
                        params.rgrc[0].bottom,
                    )
                    is_max = bool(user32.IsZoomed(hwnd))
                    mon_rect, work_rect = _get_monitor_info_for_hwnd(hwnd)
                    dpi = user32.GetDpiForWindow(hwnd) or 96
                    frame_x, frame_y = compute_win32_frame_thickness(
                        user32.GetSystemMetricsForDpi(SM_CXSIZEFRAME, dpi),
                        user32.GetSystemMetricsForDpi(SM_CYSIZEFRAME, dpi),
                        user32.GetSystemMetricsForDpi(SM_CXPADDEDBORDER, dpi),
                    )
                    adjusted = compute_nccalcsize_client_rect(
                        proposed,
                        mon_rect,
                        work_rect,
                        is_maximized=is_max,
                        frame_x=frame_x,
                        frame_y=frame_y,
                    )
                    params.rgrc[0].left = adjusted.left
                    params.rgrc[0].top = adjusted.top
                    params.rgrc[0].right = adjusted.right
                    params.rgrc[0].bottom = adjusted.bottom
                    if is_max:
                        self.maximized_nccalcsize_rect = adjusted
                    return True, 0

                if msg.message == WM_NCHITTEST:
                    cursor = unpack_lparam_screen_pos(int(msg.lParam))
                    win_rect = _get_window_rect(hwnd)
                    dpi = user32.GetDpiForWindow(hwnd) or 96
                    dpr = dpi / 96.0
                    is_max = bool(user32.IsZoomed(hwnd))
                    max_rect = self._child_physical_rect(self.max_button, hwnd, dpr)
                    min_rect = self._child_physical_rect(self.min_button, hwnd, dpr)
                    close_rect = self._child_physical_rect(self.close_button, hwnd, dpr)
                    ht = compute_nchittest(
                        cursor,
                        win_rect,
                        dpr=dpr,
                        is_maximized=is_max,
                        resize_border_logical=6.0,
                        titlebar_height_logical=40.0,
                        max_button_rect_phys=max_rect,
                        interactive_rects_phys=(min_rect, close_rect),
                    )
                    return True, ht

                if msg.message == WM_NCLBUTTONDOWN and int(msg.wParam) == HTMAXBUTTON:
                    return True, 0
                if msg.message == WM_NCLBUTTONUP and int(msg.wParam) == HTMAXBUTTON:
                    if user32.IsZoomed(hwnd):
                        self.showNormal()
                    else:
                        self.showMaximized()
                    return True, 0

            return super().nativeEvent(eventType, message)

    def _run_verification_a() -> dict[str, Any]:
        win = WieldFramelessProbeWindow()
        win.apply_win11_chrome()
        win.show()
        _pump(180)

        hwnd = int(win.winId())
        dpi = user32.GetDpiForWindow(hwnd) or 96
        dpr = dpi / 96.0
        cx_sizeframe = int(user32.GetSystemMetricsForDpi(SM_CXSIZEFRAME, dpi))
        cy_sizeframe = int(user32.GetSystemMetricsForDpi(SM_CYSIZEFRAME, dpi))
        cx_padded = int(user32.GetSystemMetricsForDpi(SM_CXPADDEDBORDER, dpi))
        frame_x, frame_y = compute_win32_frame_thickness(cx_sizeframe, cy_sizeframe, cx_padded)
        style = int(user32.GetWindowLongPtrW(hwnd, GWL_STYLE))
        required_style_bits = WS_CAPTION | WS_THICKFRAME | WS_MAXIMIZEBOX | WS_MINIMIZEBOX
        style_preserved = (style & required_style_bits) == required_style_bits

        normal_win_rect = _get_window_rect(hwnd)
        normal_max_btn = win._child_physical_rect(win.max_button, hwnd, dpr)
        normal_close_btn = win._child_physical_rect(win.close_button, hwnd, dpr)

        def _hit(px: int, py: int) -> int:
            return int(user32.SendMessageW(hwnd, WM_NCHITTEST, 0, pack_lparam_screen_pos(px, py)))

        max_cx = (normal_max_btn.left + normal_max_btn.right) // 2
        max_cy = (normal_max_btn.top + normal_max_btn.bottom) // 2
        close_cx = (normal_close_btn.left + normal_close_btn.right) // 2
        close_cy = (normal_close_btn.top + normal_close_btn.bottom) // 2
        caption_x = normal_win_rect.left + round(160 * dpr)
        caption_y = normal_win_rect.top + round(20 * dpr)
        client_x = (normal_win_rect.left + normal_win_rect.right) // 2
        client_y = (normal_win_rect.top + normal_win_rect.bottom) // 2

        normal_hits = {
            "max_button_center": _hit(max_cx, max_cy),
            "close_button_center": _hit(close_cx, close_cy),
            "titlebar_caption": _hit(caption_x, caption_y),
            "client_body": _hit(client_x, client_y),
            "top_left_resize": _hit(normal_win_rect.left + 1, normal_win_rect.top + 1),
            "right_edge_resize": _hit(normal_win_rect.right - 1, client_y),
        }

        win.showMaximized()
        _pump(220)
        is_zoomed = bool(user32.IsZoomed(hwnd))
        mon_rect, work_rect = _get_monitor_info_for_hwnd(hwnd)
        max_win_rect = _get_window_rect(hwnd)
        max_client_screen_rect = _get_client_screen_rect(hwnd)
        max_btn_zoomed = win._child_physical_rect(win.max_button, hwnd, dpr)
        zoomed_max_hit = _hit(
            (max_btn_zoomed.left + max_btn_zoomed.right) // 2,
            (max_btn_zoomed.top + max_btn_zoomed.bottom) // 2,
        )

        rcwork_exact_match = max_client_screen_rect == work_rect
        no_taskbar_overlap = (
            max_client_screen_rect.left >= work_rect.left
            and max_client_screen_rect.top >= work_rect.top
            and max_client_screen_rect.right <= work_rect.right
            and max_client_screen_rect.bottom <= work_rect.bottom
        )

        win.showNormal()
        _pump(80)
        win.close()
        win.deleteLater()
        _pump(60)

        passed = (
            style_preserved
            and win.nccalcsize_calls > 0
            and win.dwm_results["immersive_dark_mode"]["ok"]
            and win.dwm_results["window_corner_preference"]["ok"]
            and win.dwm_results["backdrop_mica_alt_4"]["ok"]
            and normal_hits["max_button_center"] == HTMAXBUTTON
            and normal_hits["close_button_center"] == HTCLIENT
            and normal_hits["titlebar_caption"] == HTCAPTION
            and normal_hits["client_body"] == HTCLIENT
            and normal_hits["top_left_resize"] == HTTOPLEFT
            and normal_hits["right_edge_resize"] == HTRIGHT
            and is_zoomed
            and rcwork_exact_match
            and no_taskbar_overlap
            and zoomed_max_hit == HTMAXBUTTON
        )

        return {
            "passed": passed,
            "window_dpi": dpi,
            "window_dpr": dpr,
            "win32_frame_metrics": {
                "sm_cxsizeframe": cx_sizeframe,
                "sm_cysizeframe": cy_sizeframe,
                "sm_cxpaddedborder": cx_padded,
                "frame_x": frame_x,
                "frame_y": frame_y,
            },
            "style_preserved": style_preserved,
            "nccalcsize_invocations": win.nccalcsize_calls,
            "dwm_attributes": win.dwm_results,
            "nchittest_normal": normal_hits,
            "nchittest_maximized_max_button": zoomed_max_hit,
            "expected_htmaxbutton": HTMAXBUTTON,
            "maximized_is_zoomed": is_zoomed,
            "monitor_rect": mon_rect.to_dict(),
            "monitor_rcwork": work_rect.to_dict(),
            "maximized_window_rect": max_win_rect.to_dict(),
            "maximized_client_screen_rect": max_client_screen_rect.to_dict(),
            "maximized_client_matches_rcwork": rcwork_exact_match,
            "no_taskbar_overlap": no_taskbar_overlap,
        }

    # =========================================================================
    # VERIFICATION B: Per-Monitor V2 PassThrough + Overlay + <120ms + 1px 0-Offset
    # =========================================================================
    class BITMAPINFOHEADER(Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD),
            ("biWidth", c_long),
            ("biHeight", c_long),
            ("biPlanes", c_ushort),
            ("biBitCount", c_ushort),
            ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD),
            ("biXPelsPerMeter", c_long),
            ("biYPelsPerMeter", c_long),
            ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]

    class BITMAPINFO(Structure):
        _fields_ = [("bmiHeader", BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]

    def _capture_monitor_gdi_bitblt(mon: MonitorSpec) -> bytes:
        w, h = mon.physical_rect.width, mon.physical_rect.height
        hdc_screen = user32.GetDC(None)
        hdc_mem = gdi32.CreateCompatibleDC(hdc_screen)
        hbmp = gdi32.CreateCompatibleBitmap(hdc_screen, w, h)
        old_obj = gdi32.SelectObject(hdc_mem, hbmp)
        try:
            srccopy = 0x00CC0020
            ok = gdi32.BitBlt(hdc_mem, 0, 0, w, h, hdc_screen, mon.physical_rect.left, mon.physical_rect.top, srccopy)
            if not ok:
                err = ctypes.get_last_error()
                raise OSError(f"BitBlt(GetDC(NULL)) failed with Win32 error {err}")
            bmi = BITMAPINFO()
            bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
            bmi.bmiHeader.biWidth = w
            bmi.bmiHeader.biHeight = -h
            bmi.bmiHeader.biPlanes = 1
            bmi.bmiHeader.biBitCount = 32
            bmi.bmiHeader.biCompression = 0
            buf = (ctypes.c_ubyte * (w * h * 4))()
            gdi32.GetDIBits(hdc_mem, hbmp, 0, h, buf, byref(bmi), 0)
            return bytes(buf)
        finally:
            gdi32.SelectObject(hdc_mem, old_obj)
            gdi32.DeleteObject(hbmp)
            gdi32.DeleteDC(hdc_mem)
            user32.ReleaseDC(None, hdc_screen)

    def _capture_hwnd_printwindow(hwnd: int, w: int, h: int) -> bytes:
        hdc_win = user32.GetDC(hwnd)
        hdc_mem = gdi32.CreateCompatibleDC(hdc_win)
        hbmp = gdi32.CreateCompatibleBitmap(hdc_win, w, h)
        old_obj = gdi32.SelectObject(hdc_mem, hbmp)
        try:
            ok = user32.PrintWindow(hwnd, hdc_mem, PW_RENDERFULLCONTENT)
            if not ok:
                err = ctypes.get_last_error()
                raise OSError(f"PrintWindow failed with Win32 error {err}")
            bmi = BITMAPINFO()
            bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
            bmi.bmiHeader.biWidth = w
            bmi.bmiHeader.biHeight = -h
            bmi.bmiHeader.biPlanes = 1
            bmi.bmiHeader.biBitCount = 32
            bmi.bmiHeader.biCompression = 0
            buf = (ctypes.c_ubyte * (w * h * 4))()
            lines = gdi32.GetDIBits(hdc_mem, hbmp, 0, h, buf, byref(bmi), 0)
            if lines != h:
                raise OSError(f"GetDIBits returned {lines} lines, expected {h}")
            return bytes(buf)
        finally:
            gdi32.SelectObject(hdc_mem, old_obj)
            gdi32.DeleteObject(hbmp)
            gdi32.DeleteDC(hdc_mem)
            user32.ReleaseDC(hwnd, hdc_win)

    class MonitorOverlayWindow(QWidget):
        """Per-monitor pre-warmed overlay window pinned strictly to one physical screen."""

        def __init__(self, monitor: MonitorSpec) -> None:
            super().__init__(
                None,
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.Tool
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.WindowDoesNotAcceptFocus,
            )
            self.monitor = monitor
            self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
            self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
            self._pixmap: QPixmap | None = None
            hwnd = int(self.winId())
            no_round = c_int(DWMWCP_DONOTROUND)
            dwmapi.DwmSetWindowAttribute(hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, byref(no_round), ctypes.sizeof(no_round))
            user32.SetWindowPos(
                hwnd,
                c_void_p(-1),
                monitor.physical_rect.left,
                monitor.physical_rect.top,
                monitor.physical_rect.width,
                monitor.physical_rect.height,
                SWP_NOACTIVATE,
            )

        def set_frame(self, pixmap: QPixmap) -> None:
            self._pixmap = pixmap

        def paintEvent(self, _event: Any) -> None:
            if self._pixmap is None:
                return
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
            painter.drawPixmap(0, 0, self._pixmap)
            painter.end()

    class CheckerboardTargetWindow(QWidget):
        """Synthetic 1-physical-pixel checkerboard target with 4 unique RGB corner markers."""

        def __init__(self, phys_w: int, phys_h: int, dpr: float) -> None:
            super().__init__(
                None,
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.Tool
                | Qt.WindowType.WindowStaysOnTopHint
                | Qt.WindowType.WindowDoesNotAcceptFocus,
            )
            self.phys_w = phys_w
            self.phys_h = phys_h
            self.target_dpr = dpr
            self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
            self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
            self.setFixedSize(round(phys_w / dpr), round(phys_h / dpr))

            img = QImage(phys_w, phys_h, QImage.Format.Format_RGB32)
            self.expected_rgb: dict[tuple[int, int], tuple[int, int, int]] = {}
            white = QColor(255, 255, 255).rgb()
            black = QColor(0, 0, 0).rgb()
            for y in range(phys_h):
                for x in range(phys_w):
                    is_white = ((x + y) & 1) == 0
                    img.setPixel(x, y, white if is_white else black)

            corners = {
                (0, 0): (255, 0, 0),
                (phys_w - 1, 0): (0, 255, 0),
                (0, phys_h - 1): (0, 0, 255),
                (phys_w - 1, phys_h - 1): (255, 255, 0),
            }
            for (cx, cy), (r, g, b) in corners.items():
                img.setPixel(cx, cy, QColor(r, g, b).rgb())
                self.expected_rgb[(cx, cy)] = (r, g, b)

            self._image = img
            self._pixmap = QPixmap.fromImage(img)
            self._pixmap.setDevicePixelRatio(dpr)

            hwnd = int(self.winId())
            no_round = c_int(DWMWCP_DONOTROUND)
            dwmapi.DwmSetWindowAttribute(hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, byref(no_round), ctypes.sizeof(no_round))

        def paintEvent(self, _event: Any) -> None:
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
            painter.drawPixmap(0, 0, self._pixmap)
            painter.end()

        def verify_captured_bgra(
            self,
            frame_bgra: bytes,
            frame_width: int,
            crop: PhysicalRect,
        ) -> dict[str, Any]:
            if crop.width != self.phys_w or crop.height != self.phys_h:
                return {
                    "exact_zero_offset": False,
                    "reason": f"crop size {crop.width}x{crop.height} != expected {self.phys_w}x{self.phys_h}",
                }

            total_pixels = self.phys_w * self.phys_h
            matched_pixels = 0
            corner_results: dict[str, dict[str, Any]] = {}
            corner_coords = {
                "top_left": (0, 0),
                "top_right": (self.phys_w - 1, 0),
                "bottom_left": (0, self.phys_h - 1),
                "bottom_right": (self.phys_w - 1, self.phys_h - 1),
            }

            for dy in range(self.phys_h):
                row_offset = (crop.top + dy) * frame_width * 4
                for dx in range(self.phys_w):
                    idx = row_offset + (crop.left + dx) * 4
                    b = frame_bgra[idx]
                    g = frame_bgra[idx + 1]
                    r = frame_bgra[idx + 2]
                    if (dx, dy) in self.expected_rgb:
                        exp = self.expected_rgb[(dx, dy)]
                    else:
                        v = 255 if ((dx + dy) & 1) == 0 else 0
                        exp = (v, v, v)
                    if (r, g, b) == exp:
                        matched_pixels += 1

            for label, (cx, cy) in corner_coords.items():
                idx = ((crop.top + cy) * frame_width + (crop.left + cx)) * 4
                actual = (frame_bgra[idx + 2], frame_bgra[idx + 1], frame_bgra[idx])
                expected = self.expected_rgb[(cx, cy)]
                corner_results[label] = {
                    "expected_rgb": list(expected),
                    "actual_rgb": list(actual),
                    "matched": actual == expected,
                }

            shift_1px_matches = 0
            for dy in range(1, self.phys_h - 1):
                row_offset = (crop.top + dy) * frame_width * 4
                for dx in range(1, self.phys_w - 1):
                    idx = row_offset + (crop.left + dx + 1) * 4
                    v = 255 if ((dx + dy) & 1) == 0 else 0
                    if (frame_bgra[idx + 2], frame_bgra[idx + 1], frame_bgra[idx]) == (v, v, v):
                        shift_1px_matches += 1
            interior_total = (self.phys_w - 2) * (self.phys_h - 2)

            return {
                "exact_zero_offset": matched_pixels == total_pixels,
                "matched_pixels": matched_pixels,
                "total_pixels": total_pixels,
                "match_ratio": round(matched_pixels / total_pixels, 6),
                "shift_1px_match_ratio": round(shift_1px_matches / interior_total, 6),
                "corners": corner_results,
            }

    def _run_verification_b() -> dict[str, Any]:
        monitors = _enumerate_monitors()
        qt_screens = QGuiApplication.screens()
        primary = next((m for m in monitors if m.is_primary), monitors[0])

        overlays = [MonitorOverlayWindow(m) for m in monitors]
        primary_overlay = overlays[primary.index]
        _pump(60)

        mss_region = {
            "left": primary.physical_rect.left,
            "top": primary.physical_rect.top,
            "width": primary.physical_rect.width,
            "height": primary.physical_rect.height,
        }

        # Check whether full-screen desktop BitBlt / mss is permitted on this Windows Desktop.
        desktop_capture_available = False
        desktop_capture_block_reason = ""
        try:
            with mss.MSS() as sct:
                _ = sct.grab(mss_region)
            desktop_capture_available = True
        except Exception as exc:
            desktop_capture_block_reason = (
                f"{type(exc).__name__}: {exc} (thread desktop is isolated from the active interactive desktop; "
                "Windows blocks GetDC(NULL) BitBlt on non-active desktops)"
            )

        mss_benchmark: dict[str, Any]
        bitblt_benchmark: dict[str, Any]
        overlay_4k_pipeline_benchmark: dict[str, Any] | None = None
        direct_check: dict[str, Any]
        overlay_check: dict[str, Any]
        capture_mode_used: str

        # Synthetic 1px checkerboard window at an odd logical offset (201, 151) on primary monitor.
        checker = CheckerboardTargetWindow(phys_w=240, phys_h=240, dpr=primary.dpr)
        checker_hwnd = int(checker.winId())
        checker_phys_x = primary.physical_rect.left + round(201 * primary.dpr)
        checker_phys_y = primary.physical_rect.top + round(151 * primary.dpr)

        if desktop_capture_available:
            capture_mode_used = "interactive_desktop_mss_and_bitblt"
            mss_cold_ms: dict[str, float] = {}
            mss_hot_total_ms: list[float] = []
            mss_hot_grab_ms: list[float] = []
            mss_hot_pixmap_ms: list[float] = []
            mss_hot_present_ms: list[float] = []

            with mss.MSS() as sct:
                for i in range(hot_iterations + 1):
                    primary_overlay.hide()
                    _pump(20)
                    t0 = time.perf_counter()
                    shot = sct.grab(mss_region)
                    t1 = time.perf_counter()
                    raw_bgra = shot.bgra
                    qimg = QImage(raw_bgra, shot.width, shot.height, shot.width * 4, QImage.Format.Format_ARGB32)
                    pixmap = QPixmap.fromImage(qimg)
                    pixmap.setDevicePixelRatio(primary.dpr)
                    t2 = time.perf_counter()
                    primary_overlay.set_frame(pixmap)
                    primary_overlay.show()
                    primary_overlay.repaint()
                    app.processEvents()
                    t3 = time.perf_counter()

                    grab_ms = (t1 - t0) * 1000.0
                    pixmap_ms = (t2 - t1) * 1000.0
                    present_ms = (t3 - t2) * 1000.0
                    total_ms = (t3 - t0) * 1000.0
                    if i == 0:
                        mss_cold_ms = {
                            "grab_ms": round(grab_ms, 3),
                            "pixmap_ms": round(pixmap_ms, 3),
                            "overlay_present_ms": round(present_ms, 3),
                            "total_ms": round(total_ms, 3),
                        }
                    else:
                        mss_hot_grab_ms.append(grab_ms)
                        mss_hot_pixmap_ms.append(pixmap_ms)
                        mss_hot_present_ms.append(present_ms)
                        mss_hot_total_ms.append(total_ms)

            primary_overlay.hide()
            _pump(30)

            bitblt_hot_total_ms: list[float] = []
            bitblt_hot_grab_ms: list[float] = []
            for _ in range(hot_iterations):
                primary_overlay.hide()
                _pump(20)
                t0 = time.perf_counter()
                raw_bgra = _capture_monitor_gdi_bitblt(primary)
                t1 = time.perf_counter()
                qimg = QImage(
                    raw_bgra,
                    primary.physical_rect.width,
                    primary.physical_rect.height,
                    primary.physical_rect.width * 4,
                    QImage.Format.Format_ARGB32,
                )
                pixmap = QPixmap.fromImage(qimg)
                pixmap.setDevicePixelRatio(primary.dpr)
                primary_overlay.set_frame(pixmap)
                primary_overlay.show()
                primary_overlay.repaint()
                app.processEvents()
                t2 = time.perf_counter()
                bitblt_hot_grab_ms.append((t1 - t0) * 1000.0)
                bitblt_hot_total_ms.append((t2 - t0) * 1000.0)

            primary_overlay.hide()
            _pump(40)

            mss_total_stats = compute_latency_stats(mss_hot_total_ms)
            bitblt_total_stats = compute_latency_stats(bitblt_hot_total_ms)
            mss_benchmark = {
                "status": "passed" if mss_total_stats["max_ms"] < 120.0 else "failed",
                "cold_ms": mss_cold_ms,
                "hot_total_ms": mss_total_stats,
                "hot_grab_ms": compute_latency_stats(mss_hot_grab_ms),
                "hot_pixmap_ms": compute_latency_stats(mss_hot_pixmap_ms),
                "hot_present_ms": compute_latency_stats(mss_hot_present_ms),
            }
            bitblt_benchmark = {
                "status": "passed" if bitblt_total_stats["max_ms"] < 120.0 else "failed",
                "hot_total_ms": bitblt_total_stats,
                "hot_grab_ms": compute_latency_stats(bitblt_hot_grab_ms),
            }
            latency_ok = mss_total_stats["p95_ms"] < 120.0 and mss_total_stats["max_ms"] < 120.0

            checker.show()
            user32.SetWindowPos(checker_hwnd, c_void_p(-1), checker_phys_x, checker_phys_y, 240, 240, SWP_NOACTIVATE)
            checker.repaint()
            _pump(180)

            actual_checker_rect = _get_window_rect(checker_hwnd)
            local_crop = PhysicalRect(
                left=actual_checker_rect.left - primary.physical_rect.left,
                top=actual_checker_rect.top - primary.physical_rect.top,
                right=actual_checker_rect.right - primary.physical_rect.left,
                bottom=actual_checker_rect.bottom - primary.physical_rect.top,
            )

            with mss.MSS() as sct:
                shot_direct = sct.grab(mss_region)
                direct_check = checker.verify_captured_bgra(shot_direct.bgra, shot_direct.width, local_crop)

                frozen_img = QImage(
                    shot_direct.bgra,
                    shot_direct.width,
                    shot_direct.height,
                    shot_direct.width * 4,
                    QImage.Format.Format_ARGB32,
                )
                frozen_pix = QPixmap.fromImage(frozen_img)
                frozen_pix.setDevicePixelRatio(primary.dpr)

                checker.hide()
                primary_overlay.set_frame(frozen_pix)
                primary_overlay.show()
                user32.SetWindowPos(
                    int(primary_overlay.winId()),
                    c_void_p(-1),
                    primary.physical_rect.left,
                    primary.physical_rect.top,
                    primary.physical_rect.width,
                    primary.physical_rect.height,
                    SWP_NOACTIVATE,
                )
                primary_overlay.repaint()
                _pump(180)
                overlay_rect = _get_window_rect(int(primary_overlay.winId()))

                shot_overlay = sct.grab(mss_region)
                overlay_check = checker.verify_captured_bgra(shot_overlay.bgra, shot_overlay.width, local_crop)
        else:
            # Isolated non-active desktop: honestly record full-screen BitBlt/mss as not-run,
            # while still running real Win11 4K @ 150% HWND PrintWindow + MonitorOverlayWindow
            # pipeline timing and 1px physical checkerboard zero-offset verification.
            capture_mode_used = "isolated_desktop_printwindow_fallback"
            mss_benchmark = {
                "status": "not-run",
                "reason": desktop_capture_block_reason,
            }
            bitblt_benchmark = {
                "status": "not-run",
                "reason": desktop_capture_block_reason,
            }

            # 1. Verify 1px physical checkerboard rendering on 4K @ 150% via real Win32 PrintWindow.
            checker.show()
            user32.SetWindowPos(checker_hwnd, c_void_p(-1), checker_phys_x, checker_phys_y, 240, 240, SWP_NOACTIVATE)
            checker.repaint()
            _pump(150)

            actual_checker_rect = _get_window_rect(checker_hwnd)
            local_crop = PhysicalRect(
                left=actual_checker_rect.left - primary.physical_rect.left,
                top=actual_checker_rect.top - primary.physical_rect.top,
                right=actual_checker_rect.right - primary.physical_rect.left,
                bottom=actual_checker_rect.bottom - primary.physical_rect.top,
            )

            checker_bgra = _capture_hwnd_printwindow(checker_hwnd, 240, 240)
            direct_check = checker.verify_captured_bgra(checker_bgra, 240, PhysicalRect(0, 0, 240, 240))
            direct_check["capture_method"] = "PrintWindow(PW_RENDERFULLCONTENT)"

            # 2. Composite the captured checkerboard at exact physical coordinates inside a full 4K BGRA frame,
            # present it on the pre-warmed 4K MonitorOverlayWindow with setDevicePixelRatio(1.5),
            # measure real 4K QImage -> QPixmap -> Overlay repaint latency, and read back the overlay HWND!
            full_w, full_h = primary.physical_rect.width, primary.physical_rect.height
            full_frame = bytearray(full_w * full_h * 4)
            row_bytes = 240 * 4
            for dy in range(240):
                src_start = dy * row_bytes
                dst_start = ((local_crop.top + dy) * full_w + local_crop.left) * 4
                full_frame[dst_start : dst_start + row_bytes] = checker_bgra[src_start : src_start + row_bytes]
            full_frame_bytes = bytes(full_frame)

            checker.hide()
            pipe_cold_ms: dict[str, float] = {}
            pipe_hot_total_ms: list[float] = []
            pipe_hot_pixmap_ms: list[float] = []
            pipe_hot_present_ms: list[float] = []
            overlay_hwnd = int(primary_overlay.winId())

            for i in range(hot_iterations + 1):
                primary_overlay.hide()
                _pump(20)
                t0 = time.perf_counter()
                qimg = QImage(full_frame_bytes, full_w, full_h, full_w * 4, QImage.Format.Format_ARGB32)
                pix = QPixmap.fromImage(qimg)
                pix.setDevicePixelRatio(primary.dpr)
                t1 = time.perf_counter()
                primary_overlay.set_frame(pix)
                primary_overlay.show()
                user32.SetWindowPos(
                    overlay_hwnd,
                    c_void_p(-1),
                    primary.physical_rect.left,
                    primary.physical_rect.top,
                    full_w,
                    full_h,
                    SWP_NOACTIVATE,
                )
                primary_overlay.repaint()
                app.processEvents()
                t2 = time.perf_counter()
                if i == 0:
                    pipe_cold_ms = {
                        "pixmap_ms": round((t1 - t0) * 1000.0, 3),
                        "overlay_present_ms": round((t2 - t1) * 1000.0, 3),
                        "total_ms": round((t2 - t0) * 1000.0, 3),
                    }
                else:
                    pipe_hot_pixmap_ms.append((t1 - t0) * 1000.0)
                    pipe_hot_present_ms.append((t2 - t1) * 1000.0)
                    pipe_hot_total_ms.append((t2 - t0) * 1000.0)

            overlay_rect = _get_window_rect(overlay_hwnd)
            t_pw0 = time.perf_counter()
            overlay_bgra = _capture_hwnd_printwindow(overlay_hwnd, full_w, full_h)
            pw_4k_ms = round((time.perf_counter() - t_pw0) * 1000.0, 3)

            overlay_check = checker.verify_captured_bgra(overlay_bgra, full_w, local_crop)
            overlay_check["capture_method"] = "PrintWindow(PW_RENDERFULLCONTENT, 4K overlay HWND)"

            pipe_stats = compute_latency_stats(pipe_hot_total_ms)
            overlay_4k_pipeline_benchmark = {
                "note": "4K (3840x2160) QImage->QPixmap(dpr=1.5)->MonitorOverlayWindow repaint on real Win11 HWND",
                "cold_ms": pipe_cold_ms,
                "hot_total_ms": pipe_stats,
                "hot_pixmap_ms": compute_latency_stats(pipe_hot_pixmap_ms),
                "hot_present_ms": compute_latency_stats(pipe_hot_present_ms),
                "printwindow_4k_readback_ms": pw_4k_ms,
            }
            latency_ok = pipe_stats["max_ms"] < 120.0

        checker.close()
        checker.deleteLater()
        for ov in overlays:
            ov.hide()
            ov.close()
            ov.deleteLater()
        _pump(60)

        distinct_dprs = sorted({round(m.dpr, 4) for m in monitors})
        has_dual_mixed_dpi = len(monitors) >= 2 and len(distinct_dprs) >= 2

        passed = (
            is_pmv2_active
            and passthrough_active
            and latency_ok
            and bool(direct_check.get("exact_zero_offset"))
            and bool(overlay_check.get("exact_zero_offset"))
            and overlay_rect == primary.physical_rect
        )

        return {
            "passed": passed,
            "on_active_input_desktop": on_active_input_desktop,
            "desktop_capture_available": desktop_capture_available,
            "capture_mode_used": capture_mode_used,
            "dpi_awareness_set_call_ok": set_dpi_ok,
            "per_monitor_v2_active": is_pmv2_active,
            "qt_passthrough_active": passthrough_active,
            "monitor_count": len(monitors),
            "distinct_dprs": distinct_dprs,
            "monitors": [
                {
                    "index": m.index,
                    "is_primary": m.is_primary,
                    "physical_rect": m.physical_rect.to_dict(),
                    "work_rect": m.work_rect.to_dict(),
                    "dpi_x": m.dpi_x,
                    "dpi_y": m.dpi_y,
                    "dpr": m.dpr,
                }
                for m in monitors
            ],
            "qt_screens": [
                {
                    "dpr": float(s.devicePixelRatio()),
                    "logical_geometry": {
                        "x": s.geometry().x(),
                        "y": s.geometry().y(),
                        "width": s.geometry().width(),
                        "height": s.geometry().height(),
                    },
                }
                for s in qt_screens
            ],
            "overlay_rect_matches_primary_physical": overlay_rect == primary.physical_rect,
            "mss_desktop_capture": mss_benchmark,
            "bitblt_desktop_capture": bitblt_benchmark,
            "overlay_4k_pipeline_benchmark": overlay_4k_pipeline_benchmark,
            "latency_redline_ms": 120.0,
            "checkerboard_window_physical_rect": actual_checker_rect.to_dict(),
            "checkerboard_direct_capture": direct_check,
            "checkerboard_overlay_replay": overlay_check,
            "physical_dual_mixed_dpi_visual_check": (
                {"status": "observed", "reason": "Multiple physical monitors with distinct DPRs active"}
                if has_dual_mixed_dpi
                else {
                    "status": "not-run",
                    "reason": (
                        f"Only {len(monitors)} active physical monitor(s) with DPR(s) {distinct_dprs} detected; "
                        "physical 150%+100% dual-monitor visual observation requires a second physical monitor "
                        "(cross-monitor 150%+100% negative-X coordinate math is verified in unit tests)."
                    ),
                }
            ),
        }

    # =========================================================================
    # VERIFICATION C: Pure comtypes `.lnk` & Window `PKEY_AppUserModel_ID`
    # =========================================================================
    class PROPERTYKEY(Structure):
        _fields_ = [("fmtid", GUID), ("pid", wintypes.DWORD)]

    class PROPVARIANT(Structure):
        _fields_ = [
            ("vt", c_ushort),
            ("wReserved1", c_ushort),
            ("wReserved2", c_ushort),
            ("wReserved3", c_ushort),
            ("pwszVal", c_void_p),
            ("reserved_pad", c_void_p),
        ]

    VT_EMPTY = 0
    VT_LPWSTR = 31
    STGM_READ = 0x00000000
    GPS_DEFAULT = 0x00000000

    ole32.CoTaskMemAlloc.argtypes = [ctypes.c_size_t]
    ole32.CoTaskMemAlloc.restype = c_void_p
    ole32.CoTaskMemFree.argtypes = [c_void_p]
    ole32.CoTaskMemFree.restype = None
    ole32.PropVariantClear.argtypes = [POINTER(PROPVARIANT)]
    ole32.PropVariantClear.restype = c_long

    def _make_propvariant_str(value: str) -> PROPVARIANT:
        encoded = (value + "\0").encode("utf-16-le")
        buf = ole32.CoTaskMemAlloc(len(encoded))
        if not buf:
            raise MemoryError("CoTaskMemAlloc failed")
        ctypes.memmove(buf, encoded, len(encoded))
        pv = PROPVARIANT()
        pv.vt = VT_LPWSTR
        pv.pwszVal = buf
        return pv

    def _read_propvariant_str(pv: PROPVARIANT) -> str | None:
        if pv.vt == VT_LPWSTR and pv.pwszVal:
            return ctypes.wstring_at(pv.pwszVal)
        return None

    FMTID_APP_USER_MODEL = GUID("{9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3}")
    PKEY_RELAUNCH_COMMAND = PROPERTYKEY(FMTID_APP_USER_MODEL, 2)
    PKEY_RELAUNCH_ICON = PROPERTYKEY(FMTID_APP_USER_MODEL, 3)
    PKEY_RELAUNCH_DISPLAY_NAME = PROPERTYKEY(FMTID_APP_USER_MODEL, 4)
    PKEY_APP_USER_MODEL_ID = PROPERTYKEY(FMTID_APP_USER_MODEL, 5)

    CLSID_ShellLink = GUID("{00021401-0000-0000-C000-000000000046}")

    class IPersist(IUnknown):
        _iid_ = GUID("{0000010C-0000-0000-C000-000000000046}")
        _methods_ = [COMMETHOD([], HRESULT, "GetClassID", (["out"], POINTER(GUID), "pClassID"))]

    class IPersistFile(IPersist):
        _iid_ = GUID("{0000010B-0000-0000-C000-000000000046}")
        _methods_ = [
            COMMETHOD([], HRESULT, "IsDirty"),
            COMMETHOD([], HRESULT, "Load", (["in"], c_wchar_p, "pszFileName"), (["in"], wintypes.DWORD, "dwMode")),
            COMMETHOD([], HRESULT, "Save", (["in"], c_wchar_p, "pszFileName"), (["in"], wintypes.BOOL, "fRemember")),
            COMMETHOD([], HRESULT, "SaveCompleted", (["in"], c_wchar_p, "pszFileName")),
            COMMETHOD([], HRESULT, "GetCurFile", (["out"], POINTER(c_wchar_p), "ppszFileName")),
        ]

    class IPropertyStore(IUnknown):
        _iid_ = GUID("{886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99}")
        _methods_ = [
            COMMETHOD([], HRESULT, "GetCount", (["out"], POINTER(wintypes.DWORD), "cProps")),
            COMMETHOD(
                [],
                HRESULT,
                "GetAt",
                (["in"], wintypes.DWORD, "iProp"),
                (["out"], POINTER(PROPERTYKEY), "pkey"),
            ),
            COMMETHOD(
                [],
                HRESULT,
                "GetValue",
                (["in"], POINTER(PROPERTYKEY), "key"),
                (["in"], POINTER(PROPVARIANT), "pv"),
            ),
            COMMETHOD(
                [],
                HRESULT,
                "SetValue",
                (["in"], POINTER(PROPERTYKEY), "key"),
                (["in"], POINTER(PROPVARIANT), "propvar"),
            ),
            COMMETHOD([], HRESULT, "Commit"),
        ]

    class IShellLinkW(IUnknown):
        _iid_ = GUID("{000214F9-0000-0000-C000-000000000046}")
        _methods_ = [
            COMMETHOD(
                [],
                HRESULT,
                "GetPath",
                (["in"], c_void_p, "pszFile"),
                (["in"], c_int, "cch"),
                (["in"], c_void_p, "pfd"),
                (["in"], wintypes.DWORD, "fFlags"),
            ),
            COMMETHOD([], HRESULT, "GetIDList", (["out"], POINTER(c_void_p), "ppidl")),
            COMMETHOD([], HRESULT, "SetIDList", (["in"], c_void_p, "pidl")),
            COMMETHOD([], HRESULT, "GetDescription", (["in"], c_void_p, "pszName"), (["in"], c_int, "cch")),
            COMMETHOD([], HRESULT, "SetDescription", (["in"], c_wchar_p, "pszName")),
            COMMETHOD([], HRESULT, "GetWorkingDirectory", (["in"], c_void_p, "pszDir"), (["in"], c_int, "cch")),
            COMMETHOD([], HRESULT, "SetWorkingDirectory", (["in"], c_wchar_p, "pszDir")),
            COMMETHOD([], HRESULT, "GetArguments", (["in"], c_void_p, "pszArgs"), (["in"], c_int, "cch")),
            COMMETHOD([], HRESULT, "SetArguments", (["in"], c_wchar_p, "pszArgs")),
            COMMETHOD([], HRESULT, "GetHotkey", (["out"], POINTER(wintypes.WORD), "pwHotkey")),
            COMMETHOD([], HRESULT, "SetHotkey", (["in"], wintypes.WORD, "wHotkey")),
            COMMETHOD([], HRESULT, "GetShowCmd", (["out"], POINTER(c_int), "piShowCmd")),
            COMMETHOD([], HRESULT, "SetShowCmd", (["in"], c_int, "iShowCmd")),
            COMMETHOD(
                [],
                HRESULT,
                "GetIconLocation",
                (["in"], c_void_p, "pszIconPath"),
                (["in"], c_int, "cch"),
                (["out"], POINTER(c_int), "piIcon"),
            ),
            COMMETHOD([], HRESULT, "SetIconLocation", (["in"], c_wchar_p, "pszIconPath"), (["in"], c_int, "iIcon")),
            COMMETHOD(
                [],
                HRESULT,
                "SetRelativePath",
                (["in"], c_wchar_p, "pszPathRel"),
                (["in"], wintypes.DWORD, "dwReserved"),
            ),
            COMMETHOD([], HRESULT, "Resolve", (["in"], wintypes.HWND, "hwnd"), (["in"], wintypes.DWORD, "fFlags")),
            COMMETHOD([], HRESULT, "SetPath", (["in"], c_wchar_p, "pszFile")),
        ]

    shell32.SHGetPropertyStoreForWindow.argtypes = [
        wintypes.HWND,
        POINTER(GUID),
        POINTER(POINTER(IPropertyStore)),
    ]
    shell32.SHGetPropertyStoreForWindow.restype = c_long

    shell32.SHGetPropertyStoreFromParsingName.argtypes = [
        c_wchar_p,
        c_void_p,
        wintypes.DWORD,
        POINTER(GUID),
        POINTER(POINTER(IPropertyStore)),
    ]
    shell32.SHGetPropertyStoreFromParsingName.restype = c_long

    shell32.SetCurrentProcessExplicitAppUserModelID.argtypes = [c_wchar_p]
    shell32.SetCurrentProcessExplicitAppUserModelID.restype = c_long
    shell32.GetCurrentProcessExplicitAppUserModelID.argtypes = [POINTER(c_void_p)]
    shell32.GetCurrentProcessExplicitAppUserModelID.restype = c_long

    def _set_store_str(store: Any, key: PROPERTYKEY, value: str) -> None:
        pv = _make_propvariant_str(value)
        try:
            store.SetValue(byref(key), byref(pv))
        finally:
            ole32.PropVariantClear(byref(pv))

    def _clear_store_key(store: Any, key: PROPERTYKEY) -> None:
        pv = PROPVARIANT()
        pv.vt = VT_EMPTY
        store.SetValue(byref(key), byref(pv))

    def _get_store_str(store: Any, key: PROPERTYKEY) -> str | None:
        pv = PROPVARIANT()
        store.GetValue(byref(key), byref(pv))
        try:
            return _read_propvariant_str(pv)
        finally:
            ole32.PropVariantClear(byref(pv))

    def _run_verification_c() -> dict[str, Any]:
        comtypes.CoInitialize()
        try:
            proc_aumid_expected = "Wield.App.MainDock"
            hr_proc_set = shell32.SetCurrentProcessExplicitAppUserModelID(proc_aumid_expected)
            proc_ptr = c_void_p()
            hr_proc_get = shell32.GetCurrentProcessExplicitAppUserModelID(byref(proc_ptr))
            proc_aumid_actual = ctypes.wstring_at(proc_ptr.value) if hr_proc_get == 0 and proc_ptr.value else None
            if proc_ptr.value:
                ole32.CoTaskMemFree(proc_ptr)

            lnk_aumid = "Wield.Tool.MediaForge"
            lnk_relaunch_cmd = '"wieldw.exe" --tool media_forge'
            lnk_relaunch_name = "Wield Media Forge"
            lnk_relaunch_icon = f"{sys.executable},0"

            with tempfile.TemporaryDirectory(prefix="wield_poc1_lnk_") as tmpdir:
                lnk_path = f"{tmpdir}\\wield_media_forge_probe.lnk"
                link = comtypes.client.CreateObject(CLSID_ShellLink, interface=IShellLinkW)
                link.SetPath(sys.executable)
                link.SetArguments("--tool media_forge")
                link.SetDescription("Wield POC-1 Standalone Tool Shortcut Probe")
                link.SetWorkingDirectory(tmpdir)
                link.SetIconLocation(sys.executable, 0)

                lnk_store = link.QueryInterface(IPropertyStore)
                _set_store_str(lnk_store, PKEY_RELAUNCH_COMMAND, lnk_relaunch_cmd)
                _set_store_str(lnk_store, PKEY_RELAUNCH_DISPLAY_NAME, lnk_relaunch_name)
                _set_store_str(lnk_store, PKEY_RELAUNCH_ICON, lnk_relaunch_icon)
                _set_store_str(lnk_store, PKEY_APP_USER_MODEL_ID, lnk_aumid)
                lnk_store.Commit()

                persist = link.QueryInterface(IPersistFile)
                persist.Save(lnk_path, True)

                link_reader = comtypes.client.CreateObject(CLSID_ShellLink, interface=IShellLinkW)
                persist_reader = link_reader.QueryInterface(IPersistFile)
                persist_reader.Load(lnk_path, STGM_READ)
                store_reader = link_reader.QueryInterface(IPropertyStore)
                lnk_readback_aumid = _get_store_str(store_reader, PKEY_APP_USER_MODEL_ID)
                lnk_readback_cmd = _get_store_str(store_reader, PKEY_RELAUNCH_COMMAND)
                lnk_readback_name = _get_store_str(store_reader, PKEY_RELAUNCH_DISPLAY_NAME)

                shell_store = POINTER(IPropertyStore)()
                hr_shell_parse = shell32.SHGetPropertyStoreFromParsingName(
                    lnk_path,
                    None,
                    GPS_DEFAULT,
                    byref(IPropertyStore._iid_),
                    byref(shell_store),
                )
                shell_readback_aumid = (
                    _get_store_str(shell_store, PKEY_APP_USER_MODEL_ID) if hr_shell_parse == 0 else None
                )

                del shell_store, store_reader, persist_reader, link_reader, persist, lnk_store, link

            win_tool = QWidget()
            win_tool.setWindowTitle("Wield Media Forge (Detached Probe)")
            win_tool.resize(320, 200)
            win_tool.show()

            win_dock = QWidget()
            win_dock.setWindowTitle("Wield Main Dock (Probe)")
            win_dock.resize(320, 200)
            win_dock.show()
            _pump(120)

            hwnd_tool = int(win_tool.winId())
            hwnd_dock = int(win_dock.winId())

            def _apply_window_aumid(
                hwnd: int,
                *,
                aumid: str,
                relaunch_cmd: str,
                relaunch_name: str,
                relaunch_icon: str,
            ) -> dict[str, Any]:
                store_ptr = POINTER(IPropertyStore)()
                hr_get = shell32.SHGetPropertyStoreForWindow(hwnd, byref(IPropertyStore._iid_), byref(store_ptr))
                if hr_get != 0:
                    return {"hresult": _format_hr(hr_get), "ok": False}

                write_order = [
                    "PKEY_AppUserModel_RelaunchCommand",
                    "PKEY_AppUserModel_RelaunchDisplayNameResource",
                    "PKEY_AppUserModel_RelaunchIconResource",
                    "PKEY_AppUserModel_ID",
                ]
                _set_store_str(store_ptr, PKEY_RELAUNCH_COMMAND, relaunch_cmd)
                _set_store_str(store_ptr, PKEY_RELAUNCH_DISPLAY_NAME, relaunch_name)
                _set_store_str(store_ptr, PKEY_RELAUNCH_ICON, relaunch_icon)
                _set_store_str(store_ptr, PKEY_APP_USER_MODEL_ID, aumid)
                store_ptr.Commit()

                verify_ptr = POINTER(IPropertyStore)()
                hr_verify = shell32.SHGetPropertyStoreForWindow(hwnd, byref(IPropertyStore._iid_), byref(verify_ptr))
                got_aumid = _get_store_str(verify_ptr, PKEY_APP_USER_MODEL_ID) if hr_verify == 0 else None
                got_cmd = _get_store_str(verify_ptr, PKEY_RELAUNCH_COMMAND) if hr_verify == 0 else None
                got_name = _get_store_str(verify_ptr, PKEY_RELAUNCH_DISPLAY_NAME) if hr_verify == 0 else None
                got_icon = _get_store_str(verify_ptr, PKEY_RELAUNCH_ICON) if hr_verify == 0 else None

                for key in (
                    PKEY_APP_USER_MODEL_ID,
                    PKEY_RELAUNCH_COMMAND,
                    PKEY_RELAUNCH_DISPLAY_NAME,
                    PKEY_RELAUNCH_ICON,
                ):
                    _clear_store_key(verify_ptr, key)
                verify_ptr.Commit()

                return {
                    "hresult": _format_hr(hr_get),
                    "verify_hresult": _format_hr(hr_verify),
                    "write_order": write_order,
                    "expected_aumid": aumid,
                    "readback_aumid": got_aumid,
                    "aumid_matched": got_aumid == aumid,
                    "relaunch_cmd_matched": got_cmd == relaunch_cmd,
                    "relaunch_name_matched": got_name == relaunch_name,
                    "relaunch_icon_matched": got_icon == relaunch_icon,
                    "ok": (
                        hr_get == 0
                        and hr_verify == 0
                        and got_aumid == aumid
                        and got_cmd == relaunch_cmd
                        and got_name == relaunch_name
                        and got_icon == relaunch_icon
                    ),
                }

            win_tool_res = _apply_window_aumid(
                hwnd_tool,
                aumid="Wield.Tool.MediaForge",
                relaunch_cmd='"wieldw.exe" --tool media_forge',
                relaunch_name="Wield Media Forge",
                relaunch_icon="wieldw.exe,0",
            )
            win_dock_res = _apply_window_aumid(
                hwnd_dock,
                aumid="Wield.App.MainDock",
                relaunch_cmd='"wieldw.exe"',
                relaunch_name="Wield",
                relaunch_icon="wieldw.exe,0",
            )

            win_tool.close()
            win_dock.close()
            win_tool.deleteLater()
            win_dock.deleteLater()
            _pump(60)

            lnk_ok = (
                lnk_readback_aumid == lnk_aumid
                and lnk_readback_cmd == lnk_relaunch_cmd
                and lnk_readback_name == lnk_relaunch_name
                and hr_shell_parse == 0
                and shell_readback_aumid == lnk_aumid
            )
            distinct_window_groups = (
                bool(win_tool_res.get("ok"))
                and bool(win_dock_res.get("ok"))
                and win_tool_res.get("readback_aumid") != win_dock_res.get("readback_aumid")
            )
            process_aumid_ok = hr_proc_set == 0 and hr_proc_get == 0 and proc_aumid_actual == proc_aumid_expected
            pywin32_imported = any(mod in sys.modules for mod in ("win32com", "pythoncom", "pywintypes"))

            return {
                "passed": lnk_ok and distinct_window_groups and process_aumid_ok and not pywin32_imported,
                "pywin32_used": pywin32_imported,
                "comtypes_version": getattr(comtypes, "__version__", "unknown"),
                "propvariant_size_bytes": ctypes.sizeof(PROPVARIANT),
                "process_aumid": {
                    "set_hresult": _format_hr(hr_proc_set),
                    "get_hresult": _format_hr(hr_proc_get),
                    "expected": proc_aumid_expected,
                    "actual": proc_aumid_actual,
                    "ok": process_aumid_ok,
                },
                "lnk_shortcut": {
                    "expected_aumid": lnk_aumid,
                    "persist_file_readback_aumid": lnk_readback_aumid,
                    "shell_parsing_readback_aumid": shell_readback_aumid,
                    "shell_parsing_hresult": _format_hr(hr_shell_parse),
                    "relaunch_cmd_matched": lnk_readback_cmd == lnk_relaunch_cmd,
                    "relaunch_name_matched": lnk_readback_name == lnk_relaunch_name,
                    "ok": lnk_ok,
                },
                "window_property_store": {
                    "tool_window": win_tool_res,
                    "dock_window": win_dock_res,
                    "distinct_same_process_aumids": distinct_window_groups,
                },
            }
        finally:
            comtypes.CoUninitialize()

    res_a = _run_verification_a()
    res_b = _run_verification_b()
    res_c = _run_verification_c()
    app.quit()

    not_run_items: list[dict[str, str]] = []
    if res_b["mss_desktop_capture"].get("status") == "not-run":
        not_run_items.append(
            {
                "item": "interactive_desktop_mss_bitblt_capture",
                "reason": str(res_b["mss_desktop_capture"].get("reason", "")),
            }
        )
    if res_b["physical_dual_mixed_dpi_visual_check"].get("status") == "not-run":
        not_run_items.append(
            {
                "item": "physical_dual_mixed_dpi_visual_check",
                "reason": str(res_b["physical_dual_mixed_dpi_visual_check"].get("reason", "")),
            }
        )

    return {
        "probe": "poc-1-frameless-hidpi-aumid",
        "issue": 4,
        "environment": {
            "os": platform.platform(),
            "python": platform.python_version(),
            "architecture": platform.machine(),
            "pyside6_essentials": PySide6.__version__,
            "mss": mss.__version__,
            "comtypes": getattr(comtypes, "__version__", "unknown"),
            "qpa_platform": app.platformName(),
            "on_active_input_desktop": on_active_input_desktop,
        },
        "verification_a_frameless_chrome": res_a,
        "verification_b_hidpi_capture": res_b,
        "verification_c_comtypes_aumid": res_c,
        "not_run": not_run_items,
        "overall_passed": bool(res_a["passed"] and res_b["passed"] and res_c["passed"]),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Wield POC-1 live Windows 11 verification probe.")
    parser.add_argument("--json", action="store_true", help="Emit structured JSON report to stdout.")
    parser.add_argument(
        "--iterations",
        type=int,
        default=10,
        help="Number of hot screen-capture iterations for latency P50/P95/Max (default: 10).",
    )
    args = parser.parse_args(argv)

    report = _run_live_win11_probe(hot_iterations=max(3, args.iterations))
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"POC-1 overall_passed={report['overall_passed']} (not_run={len(report['not_run'])})")
        print(f"  Verification A (Frameless Chrome): {report['verification_a_frameless_chrome']['passed']}")
        print(f"  Verification B (HiDPI Capture):    {report['verification_b_hidpi_capture']['passed']}")
        print(f"  Verification C (comtypes AUMID):   {report['verification_c_comtypes_aumid']['passed']}")
    return 0 if report["overall_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
