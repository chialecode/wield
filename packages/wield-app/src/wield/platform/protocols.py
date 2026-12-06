"""Platform-independent window chrome protocols, Win32 constants, and pure geometry math.

All coordinate, `WM_NCCALCSIZE`, and `WM_NCHITTEST` calculations live here with zero OS DLL
dependencies so unit tests verify Win11 frameless and mixed-HiDPI hit-testing identically on
Windows and Linux CI.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

# ---------------------------------------------------------------------------
# Win32 / DWM / Hit-Test Constants (platform-independent numeric values)
# ---------------------------------------------------------------------------

WM_NCCALCSIZE = 0x0083
WM_NCHITTEST = 0x0084
WM_NCMOUSEMOVE = 0x00A0
WM_NCLBUTTONDOWN = 0x00A1
WM_NCLBUTTONUP = 0x00A2
WM_NCMOUSELEAVE = 0x02A2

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
SWP_SHOWWINDOW = 0x0040
SWP_NOOWNERZORDER = 0x0200

SM_CXSIZEFRAME = 32
SM_CYSIZEFRAME = 33
SM_CXPADDEDBORDER = 92

DWMWA_USE_IMMERSIVE_DARK_MODE_PRE_20H1 = 19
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

MONITOR_DEFAULTTONEAREST = 2

SPI_GETHIGHCONTRAST = 0x0042
SPI_GETCLIENTAREAANIMATION = 0x1042
HCF_HIGHCONTRASTON = 0x00000001

ABM_GETSTATE = 0x00000004
ABM_GETTASKBARPOS = 0x00000005
ABS_AUTOHIDE = 0x00000001
ABE_LEFT = 0
ABE_TOP = 1
ABE_RIGHT = 2
ABE_BOTTOM = 3

BackdropKind = Literal["mica_alt", "mica", "acrylic", "none"]
AutoHideEdge = Literal["left", "top", "right", "bottom"]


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


@dataclass(frozen=True, slots=True)
class NativeWin32Message:
    """Decoded Win32 MSG tuple extracted cleanly inside the platform layer."""

    hwnd: int
    message: int
    wparam: int
    lparam: int


@dataclass(frozen=True, slots=True)
class ChromeApplyResult:
    """Diagnostic summary returned after applying native window chrome attributes."""

    applied: bool
    backdrop_applied: BackdropKind = "none"
    rounded_corners: bool = False
    dark_mode: bool = False
    frame_extended: bool = False
    windows_build: int = 0


@dataclass(frozen=True, slots=True)
class NcCalcSizeResult:
    """Result of handling `WM_NCCALCSIZE` (`wParam != 0`)."""

    handled: bool
    rect: PhysicalRect | None = None


def unpack_lparam_screen_pos(lparam: int) -> tuple[int, int]:
    """Extract signed 16-bit `(x, y)` desktop coordinates from a Win32 `lParam`.

    Supports negative X/Y coordinates when secondary monitors sit left/above primary.
    """
    raw_x = lparam & 0xFFFF
    raw_y = (lparam >> 16) & 0xFFFF
    x = raw_x - 0x10000 if raw_x >= 0x8000 else raw_x
    y = raw_y - 0x10000 if raw_y >= 0x8000 else raw_y
    return x, y


def pack_lparam_screen_pos(x: int, y: int) -> int:
    """Pack signed 16-bit `(x, y)` screen coordinates into a Win32 `lParam`."""
    if not (-32768 <= x <= 32767 and -32768 <= y <= 32767):
        raise ValueError(f"Coordinates ({x}, {y}) out of signed 16-bit range")
    return ((y & 0xFFFF) << 16) | (x & 0xFFFF)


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
    auto_hide_edge: AutoHideEdge | None = None,
    auto_hide_px: int = 2,
) -> PhysicalRect:
    """Compute frameless client rect for `WM_NCCALCSIZE` (`wParam != 0`).

    When maximized, insets the oversized `WS_THICKFRAME` proposed rect by `(frame_x, frame_y)`
    and clamps strictly to `work_rect` so the window never covers the taskbar or bleeds onto
    an adjacent monitor. Leaves a small reveal strip when an auto-hide taskbar occupies an edge.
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

    if right < left:
        right = left
    if bottom < top:
        bottom = top
    return PhysicalRect(left=left, top=top, right=right, bottom=bottom)


def compute_nchittest(
    cursor_phys: tuple[int, int],
    window_rect_phys: PhysicalRect,
    *,
    dpr: float,
    is_maximized: bool,
    resize_border_logical: float = 8.0,
    titlebar_height_logical: float = 40.0,
    max_button_rect_phys: PhysicalRect | None = None,
    interactive_rects_phys: Sequence[PhysicalRect] = (),
) -> int:
    """Compute Win32 `WM_NCHITTEST` hit code for `WieldFramelessChrome`.

    Returns `HTMAXBUTTON (9)` on the custom maximize button to invoke native Win11 Snap Layouts,
    DPR-scaled resize codes on unmaximized edges, `HTCAPTION (2)` on draggable titlebar areas,
    and `HTCLIENT (1)` on interactive widgets and client body.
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


def parse_dwm_accent_abgr(raw_abgr: int) -> str:
    """Convert Windows `HKCU\\Software\\Microsoft\\Windows\\DWM\\AccentColor` DWORD (AABBGGRR) to `#RRGGBB`."""
    r = raw_abgr & 0xFF
    g = (raw_abgr >> 8) & 0xFF
    b = (raw_abgr >> 16) & 0xFF
    return f"#{r:02X}{g:02X}{b:02X}"


@runtime_checkable
class WindowChromeBackend(Protocol):
    """OS platform abstraction for native frameless window chrome and desktop appearance queries."""

    @property
    def is_supported(self) -> bool:
        """Return True iff native OS frameless chrome integration is available."""
        ...

    @property
    def is_windows_11(self) -> bool:
        """Return True iff the host OS is Windows 11 (build >= 22000)."""
        ...

    def is_valid_window(self, hwnd: int) -> bool:
        """Return True iff `hwnd` refers to a real OS window handle (False in offscreen tests)."""
        ...

    def parse_native_message(self, message_ptr: int) -> NativeWin32Message | None:
        """Decode a Qt `nativeEvent` message pointer into a platform-neutral tuple."""
        ...

    def apply_frameless_style(self, hwnd: int) -> bool:
        """Preserve `WS_CAPTION | WS_THICKFRAME | WS_MAXIMIZEBOX | WS_MINIMIZEBOX` on `hwnd`."""
        ...

    def apply_window_chrome(
        self,
        hwnd: int,
        *,
        dark: bool,
        backdrop: BackdropKind = "mica_alt",
        rounded_corners: bool = True,
    ) -> ChromeApplyResult:
        """Apply frameless style, dark mode, rounded corners, and system backdrop with graceful fallback."""
        ...

    def set_dark_mode(self, hwnd: int, dark: bool) -> bool:
        """Synchronize `DWMWA_USE_IMMERSIVE_DARK_MODE (20)` for `hwnd`."""
        ...

    def set_backdrop(self, hwnd: int, backdrop: BackdropKind) -> BackdropKind:
        """Apply `DWMWA_SYSTEMBACKDROP_TYPE (38)` (Mica Alt -> Mica fallback) and return effective kind."""
        ...

    def is_maximized(self, hwnd: int) -> bool:
        """Return True iff `hwnd` is currently maximized."""
        ...

    def get_window_rect(self, hwnd: int) -> PhysicalRect | None:
        """Return the outer window rectangle in desktop physical pixels."""
        ...

    def get_client_origin_screen(self, hwnd: int) -> tuple[int, int] | None:
        """Return desktop physical `(x, y)` of the window's client area top-left origin."""
        ...

    def get_window_dpi(self, hwnd: int) -> int:
        """Return effective DPI for `hwnd` (96 at 100%, 144 at 150%, etc.)."""
        ...

    def get_monitor_rects(self, hwnd: int) -> tuple[PhysicalRect, PhysicalRect] | None:
        """Return `(rcMonitor, rcWork)` in physical pixels for the nearest monitor."""
        ...

    def get_frame_thickness(self, hwnd: int) -> tuple[int, int]:
        """Return `(frame_x, frame_y)` hidden border thickness for maximized `WM_NCCALCSIZE` inset."""
        ...

    def handle_nccalcsize(self, hwnd: int, wparam: int, lparam: int) -> NcCalcSizeResult:
        """Adjust `NCCALCSIZE_PARAMS.rgrc[0]` in place to remove the standard titlebar safely."""
        ...

    def read_system_accent_hex(self) -> str | None:
        """Read the user's Windows DWM accent color as `#RRGGBB`, or None when unavailable."""
        ...

    def prefers_reduced_motion(self) -> bool:
        """Return True iff OS accessibility settings disable client-area animations."""
        ...

    def is_high_contrast(self) -> bool:
        """Return True iff OS high-contrast mode is active."""
        ...

    def list_child_window_rects(self, hwnd: int) -> list[tuple[int, PhysicalRect]]:
        """Return visible native child `(child_hwnd, PhysicalRect)` pairs belonging to `hwnd`."""
        ...

    def set_child_window_rect(
        self,
        parent_hwnd: int,
        child_hwnd: int,
        left: int,
        top: int,
        width: int,
        height: int,
    ) -> bool:
        """Position and resize native child `child_hwnd` relative to `parent_hwnd` in physical pixels."""
        ...


class NullWindowChromeBackend:
    """Safe no-op `WindowChromeBackend` for non-Windows OSes, Linux CI, and offscreen tests."""

    @property
    def is_supported(self) -> bool:
        return False

    @property
    def is_windows_11(self) -> bool:
        return False

    def is_valid_window(self, hwnd: int) -> bool:
        return False

    def parse_native_message(self, message_ptr: int) -> NativeWin32Message | None:
        return None

    def apply_frameless_style(self, hwnd: int) -> bool:
        return False

    def apply_window_chrome(
        self,
        hwnd: int,
        *,
        dark: bool,
        backdrop: BackdropKind = "mica_alt",
        rounded_corners: bool = True,
    ) -> ChromeApplyResult:
        return ChromeApplyResult(applied=False, backdrop_applied="none")

    def set_dark_mode(self, hwnd: int, dark: bool) -> bool:
        return False

    def set_backdrop(self, hwnd: int, backdrop: BackdropKind) -> BackdropKind:
        return "none"

    def is_maximized(self, hwnd: int) -> bool:
        return False

    def get_window_rect(self, hwnd: int) -> PhysicalRect | None:
        return None

    def get_client_origin_screen(self, hwnd: int) -> tuple[int, int] | None:
        return None

    def get_window_dpi(self, hwnd: int) -> int:
        return 96

    def get_monitor_rects(self, hwnd: int) -> tuple[PhysicalRect, PhysicalRect] | None:
        return None

    def get_frame_thickness(self, hwnd: int) -> tuple[int, int]:
        return (0, 0)

    def handle_nccalcsize(self, hwnd: int, wparam: int, lparam: int) -> NcCalcSizeResult:
        return NcCalcSizeResult(handled=False, rect=None)

    def read_system_accent_hex(self) -> str | None:
        return None

    def prefers_reduced_motion(self) -> bool:
        return False

    def is_high_contrast(self) -> bool:
        return False

    def list_child_window_rects(self, hwnd: int) -> list[tuple[int, PhysicalRect]]:
        return []

    def set_child_window_rect(
        self,
        parent_hwnd: int,
        child_hwnd: int,
        left: int,
        top: int,
        width: int,
        height: int,
    ) -> bool:
        return False
