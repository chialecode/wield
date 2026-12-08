"""Reusable Win11 native frameless window shell (`WieldFramelessChrome`).

Delegates all OS/DWM/Win32 operations strictly through `wield.platform.WindowChromeBackend`
so `ui_kit` stays free of direct `ctypes` or platform DLL calls and degrades gracefully on
Windows 10, Linux CI, and `QT_QPA_PLATFORM=offscreen`.
"""

from __future__ import annotations

from collections.abc import Sequence

from PySide6.QtCore import QByteArray, QCoreApplication, QEvent, QObject, QPoint, Qt, Signal
from PySide6.QtGui import QCloseEvent, QHideEvent, QMouseEvent, QShowEvent
from PySide6.QtWidgets import QWidget

from wield.platform import (
    HTCLIENT,
    HTMAXBUTTON,
    WIN11_BACKDROP_MIN_BUILD,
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

DEFAULT_RESIZE_BORDER_LOGICAL = 8


def predict_system_backdrop(chrome_backend: WindowChromeBackend, backdrop: BackdropKind) -> bool:
    """Predict whether native Win11 Mica/Acrylic backdrop will succeed before building child widgets."""
    if backdrop == "none" or not chrome_backend.is_supported or not chrome_backend.is_windows_11:
        return False
    if chrome_backend.is_high_contrast():
        return False
    build = getattr(chrome_backend, "windows_build", None)
    if isinstance(build, int) and build < WIN11_BACKDROP_MIN_BUILD:
        return False
    return True


def _repolish_widget(widget: QWidget) -> None:
    style = widget.style()
    if style is not None:
        style.unpolish(widget)
        style.polish(widget)
    widget.update()


def _cursor_shape_for_edges(edges: Qt.Edge) -> Qt.CursorShape | None:
    left = bool(edges & Qt.Edge.LeftEdge)
    right = bool(edges & Qt.Edge.RightEdge)
    top = bool(edges & Qt.Edge.TopEdge)
    bottom = bool(edges & Qt.Edge.BottomEdge)
    if (top and left) or (bottom and right):
        return Qt.CursorShape.SizeFDiagCursor
    if (top and right) or (bottom and left):
        return Qt.CursorShape.SizeBDiagCursor
    if left or right:
        return Qt.CursorShape.SizeHorCursor
    if top or bottom:
        return Qt.CursorShape.SizeVerCursor
    return None


class WieldFramelessChrome(QWidget):
    """Native Win11 frameless top-level window with Snap Layouts (`HTMAXBUTTON`) and Mica Alt/Mica."""

    window_visibility_changed = Signal(bool)
    window_maximized_changed = Signal(bool)
    window_minimized_changed = Signal(bool)

    def __init__(
        self,
        *,
        theme: WieldTheme | None = None,
        chrome_backend: WindowChromeBackend | None = None,
        backdrop: BackdropKind = "mica_alt",
        titlebar_height: int = 40,
        resize_border: int = DEFAULT_RESIZE_BORDER_LOGICAL,
        rounded_corners: bool = True,
        hide_on_close: bool = False,
        inherit_app_stylesheet: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        # Defensive guard: ensure child WA_NativeWindow widgets (e.g. mpv surface) never promote
        # sibling/ancestor chrome widgets (titlebar, sidebars, status bar) to native Win32 HWNDs.
        QCoreApplication.setAttribute(Qt.ApplicationAttribute.AA_DontCreateNativeWidgetSiblings, True)
        super().__init__(parent)
        self._chrome_backend: WindowChromeBackend = (
            chrome_backend if chrome_backend is not None else create_window_chrome_backend()
        )
        self._theme: WieldTheme = (
            theme if theme is not None else WieldTheme(chrome_backend=self._chrome_backend, parent=self)
        )
        self._backdrop: BackdropKind = backdrop
        self._titlebar_height: int = titlebar_height
        self._resize_border: int = max(4, int(resize_border))
        self._rounded_corners: bool = rounded_corners
        self._hide_on_close: bool = hide_on_close
        self._inherit_app_stylesheet: bool = bool(inherit_app_stylesheet)
        self._force_closing: bool = False

        self._chrome_applied: bool = False
        self._chrome_result: ChromeApplyResult = ChromeApplyResult(applied=False, backdrop_applied="none")
        self._titlebar_widget: QWidget | None = None
        self._watched_titlebar_widgets: list[QWidget] = []
        self._max_button: QWidget | None = None
        self._interactive_titlebar_widgets: list[QWidget] = []
        self._last_visible_emitted: bool | None = None
        self._last_minimized_emitted: bool = False
        self._nc_max_hovered: bool = False
        self._edge_cursor_active: bool = False

        initial_backdrop = bool(
            self._theme.backdrop_enabled and self._backdrop != "none" and not self._theme.high_contrast
        )
        self.setObjectName("WieldRootSurface")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        if initial_backdrop:
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setMouseTracking(True)
        self.setProperty("backdropActive", initial_backdrop)
        self.setProperty("windowActive", True)
        self.setProperty("privacyLock", False)
        if not self._inherit_app_stylesheet:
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
    def resize_border(self) -> int:
        return self._resize_border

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
        titlebar: QWidget | None = None,
        max_button: QWidget | None = None,
        interactive_widgets: Sequence[QWidget] = (),
    ) -> None:
        """Register custom maximize button (`HTMAXBUTTON`) and interactive titlebar controls (`HTCLIENT`)."""
        for prev in self._watched_titlebar_widgets:
            prev.removeEventFilter(self)
        self._watched_titlebar_widgets.clear()

        self._titlebar_widget = titlebar
        self._max_button = max_button
        self._interactive_titlebar_widgets = [w for w in interactive_widgets if w is not max_button]

        if titlebar is not None:
            interactive_set = set(self._interactive_titlebar_widgets)
            if max_button is not None:
                interactive_set.add(max_button)

            def _is_interactive(w: QWidget) -> bool:
                return any(w is target or target.isAncestorOf(w) for target in interactive_set)

            for candidate in (titlebar, *titlebar.findChildren(QWidget)):
                if not _is_interactive(candidate):
                    candidate.setMouseTracking(True)
                    candidate.installEventFilter(self)
                    self._watched_titlebar_widgets.append(candidate)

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
        already_aligned = (
            self.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground) == active
            and self.testAttribute(Qt.WidgetAttribute.WA_NoSystemBackground) == active
            and bool(self.property("backdropActive")) == active
            and self._theme.backdrop_enabled == active
        )
        if already_aligned:
            return
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, active)
        # Qt 6 implicitly sets WA_NoSystemBackground=True when WA_TranslucentBackground is enabled,
        # but clearing WA_TranslucentBackground does NOT clear it; sync explicitly to avoid transparent fallback.
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, active)
        self.setProperty("backdropActive", active)
        self._theme.set_backdrop_enabled(active)
        _repolish_widget(self)

    def _on_theme_changed(self, _resolved: str) -> None:
        if self._chrome_backend.is_supported:
            hwnd = int(self.winId())
            if self._chrome_backend.is_valid_window(hwnd):
                self._chrome_backend.set_dark_mode(hwnd, self._theme.is_dark)
        if not self._inherit_app_stylesheet:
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

        # When maximized, Windows oversizes GetWindowRect by SM_CX/YSIZEFRAME while WM_NCCALCSIZE
        # insets the visible client origin to rcWork; align the titlebar top edge to client_origin.
        effective_rect = win_rect
        if is_max:
            eff_left = min(win_rect.right, max(win_rect.left, client_origin[0]))
            eff_top = min(win_rect.bottom, max(win_rect.top, client_origin[1]))
            effective_rect = PhysicalRect(
                left=eff_left,
                top=eff_top,
                right=win_rect.right,
                bottom=win_rect.bottom,
            )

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
            effective_rect,
            dpr=dpr,
            is_maximized=is_max,
            resize_border_logical=float(self._resize_border),
            titlebar_height_logical=float(self._titlebar_height),
            max_button_rect_phys=max_rect,
            interactive_rects_phys=interactive_rects,
        )

    # ------------------------------------------------------------------
    # Belt-and-Suspenders Qt System Move / Resize & Double-Click Fallback
    # ------------------------------------------------------------------

    def _resize_edges_for_local_pos(self, local_pos: QPoint) -> Qt.Edge:
        if self.isMaximized() or self.isFullScreen():
            return Qt.Edge(0)
        b = self._resize_border
        edges = Qt.Edge(0)
        if 0 <= local_pos.x() < b:
            edges |= Qt.Edge.LeftEdge
        elif self.width() - b <= local_pos.x() < self.width():
            edges |= Qt.Edge.RightEdge
        if 0 <= local_pos.y() < b:
            edges |= Qt.Edge.TopEdge
        elif self.height() - b <= local_pos.y() < self.height():
            edges |= Qt.Edge.BottomEdge
        return edges

    def _is_point_in_widget(self, widget: QWidget | None, local_pos: QPoint) -> bool:
        if widget is None or not widget.isVisibleTo(self) or widget.width() <= 0 or widget.height() <= 0:
            return False
        top_left = widget.mapTo(self, QPoint(0, 0))
        return (
            top_left.x() <= local_pos.x() < top_left.x() + widget.width()
            and top_left.y() <= local_pos.y() < top_left.y() + widget.height()
        )

    def _is_draggable_titlebar_pos(self, local_pos: QPoint) -> bool:
        if not (0 <= local_pos.x() < self.width() and 0 <= local_pos.y() < self._titlebar_height):
            return False
        if self._resize_edges_for_local_pos(local_pos) != Qt.Edge(0):
            return False
        if self._is_point_in_widget(self._max_button, local_pos):
            return False
        return not any(self._is_point_in_widget(w, local_pos) for w in self._interactive_titlebar_widgets)

    def _update_edge_cursor(self, local_pos: QPoint) -> None:
        edges = self._resize_edges_for_local_pos(local_pos)
        shape = _cursor_shape_for_edges(edges)
        if shape is not None:
            self.setCursor(shape)
            self._edge_cursor_active = True
        elif self._edge_cursor_active:
            self.unsetCursor()
            self._edge_cursor_active = False

    def _handle_client_mouse_press(self, local_pos: QPoint, event: QMouseEvent) -> bool:
        if event.button() != Qt.MouseButton.LeftButton:
            return False
        wh = self.windowHandle()
        edges = self._resize_edges_for_local_pos(local_pos)
        if edges != Qt.Edge(0):
            if wh is not None and wh.startSystemResize(edges):
                event.accept()
                return True
            return False
        if self._is_draggable_titlebar_pos(local_pos):
            if wh is not None and wh.startSystemMove():
                event.accept()
                return True
        return False

    def _handle_client_mouse_dblclick(self, local_pos: QPoint, event: QMouseEvent) -> bool:
        if event.button() == Qt.MouseButton.LeftButton and self._is_draggable_titlebar_pos(local_pos):
            self.toggle_maximize_restore()
            event.accept()
            return True
        return False

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if isinstance(watched, QWidget) and watched in self._watched_titlebar_widgets:
            etype = event.type()
            if etype == QEvent.Type.MouseButtonPress and isinstance(event, QMouseEvent):
                local_pos = watched.mapTo(self, event.position().toPoint())
                if self._handle_client_mouse_press(local_pos, event):
                    return True
            elif etype == QEvent.Type.MouseButtonDblClick and isinstance(event, QMouseEvent):
                local_pos = watched.mapTo(self, event.position().toPoint())
                if self._handle_client_mouse_dblclick(local_pos, event):
                    return True
            elif etype == QEvent.Type.MouseMove and isinstance(event, QMouseEvent):
                if not self._chrome_backend.is_supported and event.buttons() == Qt.MouseButton.NoButton:
                    local_pos = watched.mapTo(self, event.position().toPoint())
                    self._update_edge_cursor(local_pos)
        return super().eventFilter(watched, event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if self._handle_client_mouse_press(event.position().toPoint(), event):
            return
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if self._handle_client_mouse_dblclick(event.position().toPoint(), event):
            return
        super().mouseDoubleClickEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if not self._chrome_backend.is_supported and event.buttons() == Qt.MouseButton.NoButton:
            self._update_edge_cursor(event.position().toPoint())
        super().mouseMoveEvent(event)

    def leaveEvent(self, event: QEvent) -> None:
        if self._edge_cursor_active:
            self.unsetCursor()
            self._edge_cursor_active = False
        super().leaveEvent(event)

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
            minimized = bool(self.isMinimized())
            if minimized != self._last_minimized_emitted:
                self._last_minimized_emitted = minimized
                self.window_minimized_changed.emit(minimized)
        elif etype == QEvent.Type.WindowActivate:
            self.setProperty("windowActive", True)
            _repolish_widget(self)
        elif etype == QEvent.Type.WindowDeactivate:
            self.setProperty("windowActive", False)
            self._set_nc_max_hover(False)
            _repolish_widget(self)
