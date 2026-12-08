"""Pure-ctypes Windows 10/11 native frameless chrome and DWM appearance backend.

Uses isolated `ctypes.WinDLL` instances (never mutating global `ctypes.windll` prototypes),
guards every handle with `IsWindow(hwnd)` so Qt offscreen tests never touch native Win32
state, and degrades gracefully on Windows 10 or non-Windows hosts.
"""

from __future__ import annotations

import ctypes
from ctypes import POINTER, Structure, byref, c_int, c_long, c_uint, c_void_p
import sys
from typing import Any

from wield.platform.protocols import (
    ABE_BOTTOM,
    ABE_LEFT,
    ABE_RIGHT,
    ABE_TOP,
    ABM_GETSTATE,
    ABM_GETTASKBARPOS,
    ABS_AUTOHIDE,
    DWMSBT_MAINWINDOW,
    DWMSBT_NONE,
    DWMSBT_TABBEDWINDOW,
    DWMSBT_TRANSIENTWINDOW,
    DWMWA_SYSTEMBACKDROP_TYPE,
    DWMWA_USE_IMMERSIVE_DARK_MODE,
    DWMWA_USE_IMMERSIVE_DARK_MODE_PRE_20H1,
    DWMWA_WINDOW_CORNER_PREFERENCE,
    DWMWCP_DEFAULT,
    DWMWCP_ROUND,
    GWL_STYLE,
    HCF_HIGHCONTRASTON,
    MONITOR_DEFAULTTONEAREST,
    SM_CXPADDEDBORDER,
    SM_CXSIZEFRAME,
    SM_CYSIZEFRAME,
    SPI_GETCLIENTAREAANIMATION,
    SPI_GETHIGHCONTRAST,
    SWP_FRAMECHANGED,
    SWP_NOACTIVATE,
    SWP_NOMOVE,
    SWP_NOOWNERZORDER,
    SWP_NOSIZE,
    SWP_NOZORDER,
    SWP_SHOWWINDOW,
    WS_CAPTION,
    WS_MAXIMIZEBOX,
    WS_MINIMIZEBOX,
    WS_POPUP,
    WS_SYSMENU,
    WS_THICKFRAME,
    AutoHideEdge,
    BackdropKind,
    ChromeApplyResult,
    NativeWin32Message,
    NcCalcSizeResult,
    NullWindowChromeBackend,
    PhysicalRect,
    WindowChromeBackend,
    compute_nccalcsize_client_rect,
    compute_win32_frame_thickness,
    parse_dwm_accent_abgr,
)

WIN11_MIN_BUILD = 22000
WIN11_BACKDROP_MIN_BUILD = 22621


def _windows_build_number() -> int:
    if sys.platform != "win32":
        return 0
    getter = getattr(sys, "getwindowsversion", None)
    if getter is None:
        return 0
    try:
        return int(getter().build)
    except Exception:
        return 0


class _Win32Bindings:
    """Isolated Win32/DWM/Shell32 function prototypes for 64-bit Windows."""

    def __init__(self) -> None:
        from ctypes import wintypes

        windll_ctor: Any = getattr(ctypes, "WinDLL", None)
        if windll_ctor is None:
            raise OSError("ctypes.WinDLL is only available on Windows")

        self.wintypes = wintypes
        self.user32: Any = windll_ctor("user32", use_last_error=True)
        self.dwmapi: Any = windll_ctor("dwmapi", use_last_error=True)
        self.shell32: Any = windll_ctor("shell32", use_last_error=True)

        class MARGINS(Structure):
            _fields_ = [
                ("cxLeftWidth", c_int),
                ("cxRightWidth", c_int),
                ("cyTopHeight", c_int),
                ("cyBottomHeight", c_int),
            ]

        class MONITORINFOEXW(Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD),
                ("szDevice", wintypes.WCHAR * 32),
            ]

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

        class HIGHCONTRASTW(Structure):
            _fields_ = [
                ("cbSize", wintypes.UINT),
                ("dwFlags", wintypes.DWORD),
                ("lpszDefaultScheme", wintypes.LPWSTR),
            ]

        class APPBARDATA(Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("hWnd", wintypes.HWND),
                ("uCallbackMessage", wintypes.UINT),
                ("uEdge", wintypes.UINT),
                ("rc", wintypes.RECT),
                ("lParam", wintypes.LPARAM),
            ]

        self.MARGINS = MARGINS
        self.MONITORINFOEXW = MONITORINFOEXW
        self.NCCALCSIZE_PARAMS = NCCALCSIZE_PARAMS
        self.MSG = MSG
        self.HIGHCONTRASTW = HIGHCONTRASTW
        self.APPBARDATA = APPBARDATA

        self.user32.IsWindow.argtypes = [wintypes.HWND]
        self.user32.IsWindow.restype = wintypes.BOOL
        self.user32.IsWindowVisible.argtypes = [wintypes.HWND]
        self.user32.IsWindowVisible.restype = wintypes.BOOL
        self.user32.IsChild.argtypes = [wintypes.HWND, wintypes.HWND]
        self.user32.IsChild.restype = wintypes.BOOL
        self.user32.IsZoomed.argtypes = [wintypes.HWND]
        self.user32.IsZoomed.restype = wintypes.BOOL
        winfunctype_ctor: Any = getattr(ctypes, "WINFUNCTYPE", None)
        if winfunctype_ctor is None:
            raise OSError("ctypes.WINFUNCTYPE is only available on Windows")
        self.ENUM_CHILD_PROC: Any = winfunctype_ctor(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        self.user32.EnumChildWindows.argtypes = [wintypes.HWND, self.ENUM_CHILD_PROC, wintypes.LPARAM]
        self.user32.EnumChildWindows.restype = wintypes.BOOL
        self.user32.GetWindowRect.argtypes = [wintypes.HWND, POINTER(wintypes.RECT)]
        self.user32.GetWindowRect.restype = wintypes.BOOL
        self.user32.ClientToScreen.argtypes = [wintypes.HWND, POINTER(wintypes.POINT)]
        self.user32.ClientToScreen.restype = wintypes.BOOL
        self.user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
        self.user32.MonitorFromWindow.restype = wintypes.HMONITOR
        self.user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, POINTER(MONITORINFOEXW)]
        self.user32.GetMonitorInfoW.restype = wintypes.BOOL
        self.user32.GetSystemMetrics.argtypes = [c_int]
        self.user32.GetSystemMetrics.restype = c_int
        self.user32.SetWindowPos.argtypes = [
            wintypes.HWND,
            wintypes.HWND,
            c_int,
            c_int,
            c_int,
            c_int,
            wintypes.UINT,
        ]
        self.user32.SetWindowPos.restype = wintypes.BOOL
        self.user32.UpdateWindow.argtypes = [wintypes.HWND]
        self.user32.UpdateWindow.restype = wintypes.BOOL
        self.user32.SystemParametersInfoW.argtypes = [
            wintypes.UINT,
            wintypes.UINT,
            c_void_p,
            wintypes.UINT,
        ]
        self.user32.SystemParametersInfoW.restype = wintypes.BOOL

        if hasattr(self.user32, "GetWindowLongPtrW"):
            self._get_window_long = self.user32.GetWindowLongPtrW
            self._set_window_long = self.user32.SetWindowLongPtrW
        else:
            self._get_window_long = self.user32.GetWindowLongW
            self._set_window_long = self.user32.SetWindowLongW
        self._get_window_long.argtypes = [wintypes.HWND, c_int]
        self._get_window_long.restype = ctypes.c_ssize_t
        self._set_window_long.argtypes = [wintypes.HWND, c_int, ctypes.c_ssize_t]
        self._set_window_long.restype = ctypes.c_ssize_t

        self._get_dpi_for_window: Any = getattr(self.user32, "GetDpiForWindow", None)
        if self._get_dpi_for_window is not None:
            self._get_dpi_for_window.argtypes = [wintypes.HWND]
            self._get_dpi_for_window.restype = c_uint

        self._get_metrics_for_dpi: Any = getattr(self.user32, "GetSystemMetricsForDpi", None)
        if self._get_metrics_for_dpi is not None:
            self._get_metrics_for_dpi.argtypes = [c_int, c_uint]
            self._get_metrics_for_dpi.restype = c_int

        self.dwmapi.DwmSetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, c_void_p, wintypes.DWORD]
        self.dwmapi.DwmSetWindowAttribute.restype = c_long
        self.dwmapi.DwmExtendFrameIntoClientArea.argtypes = [wintypes.HWND, POINTER(MARGINS)]
        self.dwmapi.DwmExtendFrameIntoClientArea.restype = c_long

        self.shell32.SHAppBarMessage.argtypes = [wintypes.DWORD, POINTER(APPBARDATA)]
        self.shell32.SHAppBarMessage.restype = ctypes.c_size_t


class WindowsChromeBackend:
    """Windows 10/11 native frameless chrome backend implementing `WindowChromeBackend`."""

    def __init__(self, *, bindings: _Win32Bindings | None = None, build_number: int | None = None) -> None:
        self._build_number = _windows_build_number() if build_number is None else build_number
        self._bindings: _Win32Bindings | None = bindings
        if self._bindings is None and sys.platform == "win32":
            try:
                self._bindings = _Win32Bindings()
            except OSError:
                self._bindings = None

    @property
    def is_supported(self) -> bool:
        return self._bindings is not None

    @property
    def is_windows_11(self) -> bool:
        return self._bindings is not None and self._build_number >= WIN11_MIN_BUILD

    @property
    def windows_build(self) -> int:
        return self._build_number

    def is_valid_window(self, hwnd: int) -> bool:
        if self._bindings is None or hwnd <= 0:
            return False
        try:
            return bool(self._bindings.user32.IsWindow(hwnd))
        except (OSError, ctypes.ArgumentError):
            return False

    def parse_native_message(self, message_ptr: int) -> NativeWin32Message | None:
        if self._bindings is None or message_ptr <= 0:
            return None
        try:
            msg = self._bindings.MSG.from_address(message_ptr)
            return NativeWin32Message(
                hwnd=int(msg.hwnd or 0),
                message=int(msg.message),
                wparam=int(msg.wParam),
                lparam=int(msg.lParam),
            )
        except (OSError, ValueError):
            return None

    def apply_frameless_style(self, hwnd: int) -> bool:
        if self._bindings is None or not self.is_valid_window(hwnd):
            return False
        b = self._bindings
        style = int(b._get_window_long(hwnd, GWL_STYLE))
        desired = (style | WS_CAPTION | WS_THICKFRAME | WS_MAXIMIZEBOX | WS_MINIMIZEBOX | WS_SYSMENU) & ~WS_POPUP
        b._set_window_long(hwnd, GWL_STYLE, desired)
        b.user32.SetWindowPos(
            hwnd,
            0,
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
        )
        return True

    def set_dark_mode(self, hwnd: int, dark: bool) -> bool:
        if self._bindings is None or not self.is_valid_window(hwnd):
            return False
        val = c_int(1 if dark else 0)
        hr = int(
            self._bindings.dwmapi.DwmSetWindowAttribute(
                hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE, byref(val), ctypes.sizeof(val)
            )
        )
        if hr == 0:
            return True
        hr_legacy = int(
            self._bindings.dwmapi.DwmSetWindowAttribute(
                hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE_PRE_20H1, byref(val), ctypes.sizeof(val)
            )
        )
        return hr_legacy == 0

    def set_backdrop(self, hwnd: int, backdrop: BackdropKind) -> BackdropKind:
        if self._bindings is None or not self.is_valid_window(hwnd):
            return "none"
        if self._build_number < WIN11_BACKDROP_MIN_BUILD:
            return "none"

        candidates: tuple[tuple[BackdropKind, int], ...]
        if backdrop == "mica_alt":
            candidates = (("mica_alt", DWMSBT_TABBEDWINDOW), ("mica", DWMSBT_MAINWINDOW))
        elif backdrop == "mica":
            candidates = (("mica", DWMSBT_MAINWINDOW),)
        elif backdrop == "acrylic":
            candidates = (("acrylic", DWMSBT_TRANSIENTWINDOW),)
        else:
            val = c_int(DWMSBT_NONE)
            self._bindings.dwmapi.DwmSetWindowAttribute(hwnd, DWMWA_SYSTEMBACKDROP_TYPE, byref(val), ctypes.sizeof(val))
            return "none"

        for kind, dwm_value in candidates:
            val = c_int(dwm_value)
            hr = int(
                self._bindings.dwmapi.DwmSetWindowAttribute(
                    hwnd, DWMWA_SYSTEMBACKDROP_TYPE, byref(val), ctypes.sizeof(val)
                )
            )
            if hr == 0:
                return kind
        return "none"

    def apply_window_chrome(
        self,
        hwnd: int,
        *,
        dark: bool,
        backdrop: BackdropKind = "mica_alt",
        rounded_corners: bool = True,
    ) -> ChromeApplyResult:
        if self._bindings is None or not self.is_valid_window(hwnd):
            return ChromeApplyResult(applied=False, backdrop_applied="none", windows_build=self._build_number)

        styled = self.apply_frameless_style(hwnd)
        dark_ok = self.set_dark_mode(hwnd, dark)

        rounded_ok = False
        if self._build_number >= WIN11_MIN_BUILD:
            corner_val = c_int(DWMWCP_ROUND if rounded_corners else DWMWCP_DEFAULT)
            hr_corner = int(
                self._bindings.dwmapi.DwmSetWindowAttribute(
                    hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, byref(corner_val), ctypes.sizeof(corner_val)
                )
            )
            rounded_ok = hr_corner == 0

        effective_backdrop = self.set_backdrop(hwnd, backdrop)

        # Full sheet-of-glass margins enable Mica/Acrylic backdrops; thin 1px inset preserves
        # native DWM drop shadow on Win10 solid fallback without washing out opaque surfaces.
        if effective_backdrop != "none":
            margins = self._bindings.MARGINS(-1, -1, -1, -1)
        else:
            margins = self._bindings.MARGINS(0, 0, 0, 1)
        hr_extend = int(self._bindings.dwmapi.DwmExtendFrameIntoClientArea(hwnd, byref(margins)))
        frame_extended = hr_extend == 0

        self._bindings.user32.SetWindowPos(
            hwnd,
            0,
            0,
            0,
            0,
            0,
            SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
        )

        return ChromeApplyResult(
            applied=styled,
            backdrop_applied=effective_backdrop,
            rounded_corners=rounded_ok,
            dark_mode=dark_ok,
            frame_extended=frame_extended,
            windows_build=self._build_number,
        )

    def is_maximized(self, hwnd: int) -> bool:
        if self._bindings is None or not self.is_valid_window(hwnd):
            return False
        return bool(self._bindings.user32.IsZoomed(hwnd))

    def get_window_rect(self, hwnd: int) -> PhysicalRect | None:
        if self._bindings is None or not self.is_valid_window(hwnd):
            return None
        r = self._bindings.wintypes.RECT()
        if not self._bindings.user32.GetWindowRect(hwnd, byref(r)):
            return None
        return PhysicalRect(int(r.left), int(r.top), int(r.right), int(r.bottom))

    def get_client_origin_screen(self, hwnd: int) -> tuple[int, int] | None:
        if self._bindings is None or not self.is_valid_window(hwnd):
            return None
        pt = self._bindings.wintypes.POINT(0, 0)
        if not self._bindings.user32.ClientToScreen(hwnd, byref(pt)):
            return None
        return (int(pt.x), int(pt.y))

    def get_window_dpi(self, hwnd: int) -> int:
        if self._bindings is None or not self.is_valid_window(hwnd):
            return 96
        if self._bindings._get_dpi_for_window is not None:
            dpi = int(self._bindings._get_dpi_for_window(hwnd))
            if dpi > 0:
                return dpi
        return 96

    def get_monitor_rects(self, hwnd: int) -> tuple[PhysicalRect, PhysicalRect] | None:
        if self._bindings is None or not self.is_valid_window(hwnd):
            return None
        hmon = self._bindings.user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
        if not hmon:
            return None
        mi = self._bindings.MONITORINFOEXW()
        mi.cbSize = ctypes.sizeof(self._bindings.MONITORINFOEXW)
        if not self._bindings.user32.GetMonitorInfoW(hmon, byref(mi)):
            return None
        mon_rect = PhysicalRect(
            int(mi.rcMonitor.left), int(mi.rcMonitor.top), int(mi.rcMonitor.right), int(mi.rcMonitor.bottom)
        )
        work_rect = PhysicalRect(int(mi.rcWork.left), int(mi.rcWork.top), int(mi.rcWork.right), int(mi.rcWork.bottom))
        return (mon_rect, work_rect)

    def get_frame_thickness(self, hwnd: int) -> tuple[int, int]:
        if self._bindings is None or not self.is_valid_window(hwnd):
            return (0, 0)
        dpi = self.get_window_dpi(hwnd)
        if self._bindings._get_metrics_for_dpi is not None:
            cx = int(self._bindings._get_metrics_for_dpi(SM_CXSIZEFRAME, dpi))
            cy = int(self._bindings._get_metrics_for_dpi(SM_CYSIZEFRAME, dpi))
            padded = int(self._bindings._get_metrics_for_dpi(SM_CXPADDEDBORDER, dpi))
        else:
            cx = int(self._bindings.user32.GetSystemMetrics(SM_CXSIZEFRAME))
            cy = int(self._bindings.user32.GetSystemMetrics(SM_CYSIZEFRAME))
            padded = int(self._bindings.user32.GetSystemMetrics(SM_CXPADDEDBORDER))
        return compute_win32_frame_thickness(max(0, cx), max(0, cy), max(0, padded))

    def _detect_auto_hide_taskbar_edge(self) -> AutoHideEdge | None:
        if self._bindings is None:
            return None
        abd = self._bindings.APPBARDATA()
        abd.cbSize = ctypes.sizeof(self._bindings.APPBARDATA)
        state = int(self._bindings.shell32.SHAppBarMessage(ABM_GETSTATE, byref(abd)))
        if not (state & ABS_AUTOHIDE):
            return None
        if not self._bindings.shell32.SHAppBarMessage(ABM_GETTASKBARPOS, byref(abd)):
            return None
        edge_map: dict[int, AutoHideEdge] = {
            ABE_LEFT: "left",
            ABE_TOP: "top",
            ABE_RIGHT: "right",
            ABE_BOTTOM: "bottom",
        }
        return edge_map.get(int(abd.uEdge))

    def handle_nccalcsize(self, hwnd: int, wparam: int, lparam: int) -> NcCalcSizeResult:
        if self._bindings is None or wparam == 0 or lparam == 0 or not self.is_valid_window(hwnd):
            return NcCalcSizeResult(handled=False, rect=None)
        params = self._bindings.NCCALCSIZE_PARAMS.from_address(lparam)
        proposed = PhysicalRect(
            int(params.rgrc[0].left),
            int(params.rgrc[0].top),
            int(params.rgrc[0].right),
            int(params.rgrc[0].bottom),
        )
        is_max = self.is_maximized(hwnd)
        if not is_max:
            return NcCalcSizeResult(handled=True, rect=proposed)

        monitor_pair = self.get_monitor_rects(hwnd)
        if monitor_pair is None:
            return NcCalcSizeResult(handled=True, rect=proposed)
        mon_rect, work_rect = monitor_pair
        frame_x, frame_y = self.get_frame_thickness(hwnd)
        auto_hide_edge = self._detect_auto_hide_taskbar_edge() if mon_rect == work_rect else None
        adjusted = compute_nccalcsize_client_rect(
            proposed,
            mon_rect,
            work_rect,
            is_maximized=True,
            frame_x=frame_x,
            frame_y=frame_y,
            auto_hide_edge=auto_hide_edge,
        )
        params.rgrc[0].left = adjusted.left
        params.rgrc[0].top = adjusted.top
        params.rgrc[0].right = adjusted.right
        params.rgrc[0].bottom = adjusted.bottom
        return NcCalcSizeResult(handled=True, rect=adjusted)

    def read_system_accent_hex(self) -> str | None:
        if sys.platform != "win32":
            return None
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\DWM") as key:
                raw_val, _ = winreg.QueryValueEx(key, "AccentColor")
            if isinstance(raw_val, int):
                return parse_dwm_accent_abgr(raw_val)
        except OSError:
            return None
        return None

    def prefers_reduced_motion(self) -> bool:
        if self._bindings is None:
            return False
        enabled = self._bindings.wintypes.BOOL(1)
        ok = self._bindings.user32.SystemParametersInfoW(SPI_GETCLIENTAREAANIMATION, 0, byref(enabled), 0)
        if not ok:
            return False
        return not bool(enabled.value)

    def is_high_contrast(self) -> bool:
        if self._bindings is None:
            return False
        hc = self._bindings.HIGHCONTRASTW()
        hc.cbSize = ctypes.sizeof(self._bindings.HIGHCONTRASTW)
        ok = self._bindings.user32.SystemParametersInfoW(SPI_GETHIGHCONTRAST, hc.cbSize, byref(hc), 0)
        if not ok:
            return False
        return bool(hc.dwFlags & HCF_HIGHCONTRASTON)

    def list_child_window_rects(self, hwnd: int) -> list[tuple[int, PhysicalRect]]:
        if self._bindings is None or not self.is_valid_window(hwnd):
            return []
        b = self._bindings
        children: list[tuple[int, PhysicalRect]] = []

        def _enum_cb(child_hwnd: int, _lparam: int) -> int:
            if child_hwnd and b.user32.IsWindowVisible(child_hwnd):
                r = b.wintypes.RECT()
                if b.user32.GetWindowRect(child_hwnd, byref(r)):
                    if r.right >= r.left and r.bottom >= r.top:
                        children.append(
                            (int(child_hwnd), PhysicalRect(int(r.left), int(r.top), int(r.right), int(r.bottom)))
                        )
            return 1

        cb = b.ENUM_CHILD_PROC(_enum_cb)
        b.user32.EnumChildWindows(hwnd, cb, 0)
        return children

    def set_child_window_rect(
        self,
        parent_hwnd: int,
        child_hwnd: int,
        left: int,
        top: int,
        width: int,
        height: int,
    ) -> bool:
        if self._bindings is None or parent_hwnd <= 0 or child_hwnd <= 0 or parent_hwnd == child_hwnd:
            return False
        if width <= 0 or height <= 0:
            return False
        if not self.is_valid_window(parent_hwnd) or not self.is_valid_window(child_hwnd):
            return False
        b = self._bindings
        try:
            if not b.user32.IsChild(parent_hwnd, child_hwnd):
                return False
            flags = SWP_NOZORDER | SWP_NOACTIVATE | SWP_NOOWNERZORDER | SWP_SHOWWINDOW
            ok = bool(b.user32.SetWindowPos(child_hwnd, 0, int(left), int(top), int(width), int(height), flags))
            if ok:
                b.user32.UpdateWindow(child_hwnd)
            return ok
        except (OSError, ctypes.ArgumentError):
            return False


def create_window_chrome_backend() -> WindowChromeBackend:
    """Instantiate the active OS `WindowChromeBackend` with safe cross-platform fallback."""
    if sys.platform == "win32":
        backend = WindowsChromeBackend()
        if backend.is_supported:
            return backend
    return NullWindowChromeBackend()
