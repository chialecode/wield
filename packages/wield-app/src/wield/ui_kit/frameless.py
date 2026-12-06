"""Reusable Win11 native frameless window shell (`WieldFramelessChrome`).

Delegates all OS/DWM/Win32 operations strictly through `wield.platform.WindowChromeBackend`
so `ui_kit` stays free of direct `ctypes` or platform DLL calls and degrades gracefully on
Windows 10, Linux CI, and `QT_QPA_PLATFORM=offscreen`.
"""

from __future__ import annotations

from collections.abc import Sequence

from PySide6.QtCore import QByteArray, QEvent, QPoint, Qt, Signal
from PySide6.QtGui import QCloseEvent, QHideEvent, QShowEvent
from PySide6.QtWidgets import QWidget

from wield.platform import (
    HTCLIENT,
    HTMAXBUTTON,
    WM_NCCALCSIZE,
    WM_NCHITTEST,
    WM_NCLBUTTONDOWN,
    WM_NCLBUTTONUP,
    WM_NCMOUSELEAVE,
    WM_NCMOUSEMOVE,
    BackdropKind,
    ChromeApplyResult,
    PhysicalRect,
    WindowChromeBackend,
    compute_nchittest,
    create_window_chrome_backend,
    unpack_lparam_screen_pos,
)
from wield.ui_kit.theme import WieldTheme


def _repolish_widget(widget: QWidget) -> None:
    style = widget.style()
    if style is not None:
        style.unpolish(widget)
        style.polish(widget)
    widget.update()


class WieldFramelessChrome(QWidget):
    """Native Win11 frameless top-level window with Snap Layouts (`HTMAXBUTTON`) and Mica Alt/Mica."""

    window_visibility_changed = Signal(bool)
    window_maximized_changed = Signal(bool)

    def __init__(
        self,
        *,
        theme: WieldTheme | None = None,
        chrome_backend: WindowChromeBackend | None = None,
        backdrop: BackdropKind = "mica_alt",
        titlebar_height: int = 40,
        resize_border: int = 6,
        rounded_corners: bool = True,
        hide_on_close: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._chrome_backend: WindowChromeBackend = (
            chrome_backend if chrome_backend is not None else create_window_chrome_backend()
        )
        self._theme: WieldTheme = (
            theme if theme is not None else WieldTheme(chrome_backend=self._chrome_backend, parent=self)
        )
        self._backdrop: BackdropKind = backdrop
        self._titlebar_height: int = titlebar_height
        self._resize_border: int = resize_border
        self._rounded_corners: bool = rounded_corners
        self._hide_on_close: bool = hide_on_close
        self._force_closing: bool = False

        self._chrome_applied: bool = False
        self._chrome_result: ChromeApplyResult = ChromeApplyResult(applied=False, backdrop_applied="none")
        self._max_button: QWidget | None = None
        self._interactive_titlebar_widgets: list[QWidget] = []
        self._last_visible_emitted: bool | None = None
        self._nc_max_hovered: bool = False

        self.setObjectName("WieldRootSurface")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setProperty("backdropActive", False)
        self.setProperty("windowActive", True)
        self.setProperty("privacyLock", False)
        self.setStyleSheet(self._theme.compile_qss())

        self._theme.theme_changed.connect(self._on_theme_changed)

    @property
    def theme(self) -> WieldTheme:
        return self._theme

    @property
    def chrome_backend(self) -> WindowChromeBackend:
        return self._chrome_backend

    @property
    def chrome_result(self) -> ChromeApplyResult:
        return self._chrome_result

    @property
    def backdrop_kind(self) -> BackdropKind:
        return self._backdrop

    @property
    def hide_on_close(self) -> bool:
        return self._hide_on_close

    def set_hide_on_close(self, enabled: bool) -> None:
        """Configure whether closing hides to tray instead of terminating the window."""
        self._hide_on_close = bool(enabled)

    def force_close(self) -> None:
        """Close the window unconditionally even when `hide_on_close` is enabled."""
        self._force_closing = True
        try:
            self.close()
        finally:
            self._force_closing = False

    def set_titlebar_hit_targets(
        self,
        *,
        max_button: QWidget | None = None,
        interactive_widgets: Sequence[QWidget] = (),
    ) -> None:
        """Register custom maximize button (`HTMAXBUTTON`) and interactive titlebar controls (`HTCLIENT`)."""
        self._max_button = max_button
        self._interactive_titlebar_widgets = [w for w in interactive_widgets if w is not max_button]

    def toggle_maximize_restore(self) -> None:
        """Toggle between maximized and normal window states."""
        if self.isMaximized():
            self.showNormal()
        else:
            self.showMaximized()

    def apply_native_chrome(self) -> ChromeApplyResult:
        """Apply platform frameless style, rounded corners, dark mode, and Mica Alt/Mica backdrop."""
        if not self._chrome_backend.is_supported:
            self._chrome_result = ChromeApplyResult(applied=False, backdrop_applied="none")
            self._update_backdrop_surface(False)
            return self._chrome_result

        hwnd = int(self.winId())
        if not self._chrome_backend.is_valid_window(hwnd):
            self._chrome_result = ChromeApplyResult(applied=False, backdrop_applied="none")
            self._update_backdrop_surface(False)
            return self._chrome_result

        result = self._chrome_backend.apply_window_chrome(
            hwnd,
            dark=self._theme.is_dark,
            backdrop=self._backdrop,
            rounded_corners=self._rounded_corners,
        )
        self._chrome_applied = result.applied
        self._chrome_result = result
        has_backdrop = result.backdrop_applied != "none" and not self._theme.high_contrast
        self._update_backdrop_surface(has_backdrop)
        return result

    def _update_backdrop_surface(self, active: bool) -> None:
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, active)
        self.setProperty("backdropActive", active)
        self._theme.set_backdrop_enabled(active)
        _repolish_widget(self)

    def _on_theme_changed(self, _resolved: str) -> None:
        if self._chrome_backend.is_supported:
            hwnd = int(self.winId())
            if self._chrome_backend.is_valid_window(hwnd):
                self._chrome_backend.set_dark_mode(hwnd, self._theme.is_dark)
        self.setStyleSheet(self._theme.compile_qss())
        _repolish_widget(self)

    def _child_physical_rect(
        self,
        child: QWidget,
        client_origin: tuple[int, int],
        dpr: float,
    ) -> PhysicalRect | None:
        if not child.isVisibleTo(self) or child.width() <= 0 or child.height() <= 0:
            return None
        origin_x, origin_y = client_origin
        top_left = child.mapTo(self, QPoint(0, 0))
        left = origin_x + round(top_left.x() * dpr)
        top = origin_y + round(top_left.y() * dpr)
        right = origin_x + round((top_left.x() + child.width()) * dpr)
        bottom = origin_y + round((top_left.y() + child.height()) * dpr)
        if right <= left or bottom <= top:
            return None
        return PhysicalRect(left=left, top=top, right=right, bottom=bottom)

    def compute_hit_test_for_hwnd(self, hwnd: int, cursor_phys: tuple[int, int]) -> int:
        """Compute `WM_NCHITTEST` hit code for `cursor_phys` using current titlebar widget geometry."""
        win_rect = self._chrome_backend.get_window_rect(hwnd)
        if win_rect is None:
            return HTCLIENT
        client_origin = self._chrome_backend.get_client_origin_screen(hwnd)
        if client_origin is None:
            client_origin = (win_rect.left, win_rect.top)
        dpi = self._chrome_backend.get_window_dpi(hwnd)
        dpr = max(1.0, dpi / 96.0)
        is_max = self._chrome_backend.is_maximized(hwnd)

        max_rect: PhysicalRect | None = None
        if self._max_button is not None:
            max_rect = self._child_physical_rect(self._max_button, client_origin, dpr)

        interactive_rects: list[PhysicalRect] = []
        for widget in self._interactive_titlebar_widgets:
            rect = self._child_physical_rect(widget, client_origin, dpr)
            if rect is not None:
                interactive_rects.append(rect)

        return compute_nchittest(
            cursor_phys,
            win_rect,
            dpr=dpr,
            is_maximized=is_max,
            resize_border_logical=float(self._resize_border),
            titlebar_height_logical=float(self._titlebar_height),
            max_button_rect_phys=max_rect,
            interactive_rects_phys=interactive_rects,
        )

    def _set_nc_max_hover(self, hovered: bool) -> None:
        if self._nc_max_hovered == hovered or self._max_button is None:
            return
        self._nc_max_hovered = hovered
        self._max_button.setProperty("ncHovered", hovered)
        _repolish_widget(self._max_button)

    def nativeEvent(
        self,
        eventType: QByteArray | bytes | bytearray | memoryview,
        message: int,
    ) -> tuple[bool, int]:
        raw_type = bytes(eventType.data()) if isinstance(eventType, QByteArray) else bytes(eventType)
        if self._chrome_backend.is_supported and raw_type == b"windows_generic_MSG":
            msg = self._chrome_backend.parse_native_message(int(message))
            if msg is not None and msg.hwnd > 0:
                if msg.message == WM_NCCALCSIZE and msg.wparam != 0:
                    res = self._chrome_backend.handle_nccalcsize(msg.hwnd, msg.wparam, msg.lparam)
                    if res.handled:
                        return True, 0
                elif msg.message == WM_NCHITTEST:
                    cursor_phys = unpack_lparam_screen_pos(msg.lparam)
                    hit = self.compute_hit_test_for_hwnd(msg.hwnd, cursor_phys)
                    return True, hit
                elif msg.message == WM_NCMOUSEMOVE:
                    self._set_nc_max_hover(msg.wparam == HTMAXBUTTON)
                elif msg.message == WM_NCMOUSELEAVE:
                    self._set_nc_max_hover(False)
                elif msg.message == WM_NCLBUTTONDOWN and msg.wparam == HTMAXBUTTON:
                    return True, 0
                elif msg.message == WM_NCLBUTTONUP and msg.wparam == HTMAXBUTTON:
                    self._set_nc_max_hover(False)
                    self.toggle_maximize_restore()
                    return True, 0
        return super().nativeEvent(eventType, message)  # type: ignore[return-value]

    def _emit_visibility(self, visible: bool) -> None:
        if self._last_visible_emitted is visible:
            return
        self._last_visible_emitted = visible
        self.window_visibility_changed.emit(visible)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if not self._chrome_applied:
            self.apply_native_chrome()
        self._emit_visibility(True)

    def hideEvent(self, event: QHideEvent) -> None:
        super().hideEvent(event)
        self._emit_visibility(False)

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._hide_on_close and not self._force_closing:
            event.ignore()
            self.hide()
            return
        self._emit_visibility(False)
        super().closeEvent(event)

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        etype = event.type()
        if etype == QEvent.Type.WindowStateChange:
            self.window_maximized_changed.emit(self.isMaximized())
        elif etype == QEvent.Type.WindowActivate:
            self.setProperty("windowActive", True)
            _repolish_widget(self)
        elif etype == QEvent.Type.WindowDeactivate:
            self.setProperty("windowActive", False)
            self._set_nc_max_hover(False)
            _repolish_widget(self)
