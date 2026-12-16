"""Pure Video Player Panel for Subtitle Studio: native `--wid` viewport, GY/T subtitles & immersive bar."""

from __future__ import annotations

import os

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPoint, QRect, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QHideEvent,
    QKeyEvent,
    QMoveEvent,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPalette,
    QPen,
    QResizeEvent,
    QShowEvent,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractSpinBox,
    QApplication,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)
import shiboken6

from wield.media.mpv_backend import is_valid_native_window
from wield.media.player_protocol import VideoFrameGeometry
from wield.platform import WindowChromeBackend, create_window_chrome_backend
from wield.sdk.llm_types import VALID_SUBTITLE_DISPLAY_MODES, SubtitleDisplayMode
from wield.sdk.media_types import MediaFileEntry, PlaybackSnapshot, PlaybackState, TranscriptSegment
from wield.tools.subtitle_studio.controller import (
    DependencyReadiness,
    format_duration_compact,
    format_file_size,
    format_time_hms,
    status_display_label,
    status_symbol_glyph,
)
from wield.tools.subtitle_studio.gb_subtitle import (
    GB_BOTTOM_MARGIN_RATIO,
    GB_DEFAULT_RES_X,
    GB_DEFAULT_RES_Y,
    GB_HORIZONTAL_SAFE_MARGIN_RATIO,
    GB_PRIMARY_FILL_RGB,
    GB_PRIMARY_FONT_FAMILY,
    GB_SECONDARY_FILL_RGB,
    GbSubtitleLayout,
    VideoFrameBox,
    build_mpv_gb_ass_overlay,
    compute_gb_subtitle_layout,
    resolve_gb_secondary_font,
)
from wield.tools.subtitle_studio.immersive_bar import BilibiliImmersiveBar
from wield.ui_kit.icons import make_tinted_icon
from wield.ui_kit.theme import WieldTheme
from wield.ui_kit.widgets import WieldCard, repolish_widget

VIDEO_OVERLAY_TITLE_RGBA = "rgba(243, 243, 243, 0.96)"
VIDEO_OVERLAY_META_RGBA = "rgba(200, 200, 200, 0.88)"
VIDEO_OVERLAY_META_RGB: tuple[int, int, int] = (200, 200, 200)


def is_text_input_widget(widget: QWidget | None) -> bool:
    """Return True if `widget` accepts text typing so playback shortcuts must never steal its keys."""
    if widget is None:
        return False
    if isinstance(widget, QLineEdit | QTextEdit | QPlainTextEdit | QAbstractSpinBox):
        return True
    return isinstance(widget, QComboBox) and widget.isEditable()


def should_ignore_playback_shortcut(focus_widget: QWidget | None, event: QKeyEvent, *, ime_composing: bool) -> bool:
    """Return True if `event` belongs to text input, modifier combos, or CJK IME composition."""
    if ime_composing:
        return True
    if is_text_input_widget(focus_widget):
        return True
    mods = event.modifiers()
    if mods & (
        Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.AltModifier | Qt.KeyboardModifier.MetaModifier
    ):
        return True
    return False


class _NativeVideoSurface(QWidget):
    """Lazy native child HWND host for arm's-length `mpv.exe --wid` playback (zero WebView / QtMultimedia).

    Defers `WA_NativeWindow` until an actual desktop `mpv` session requests `--wid`, and strictly
    pairs `WA_DontCreateNativeAncestors` + `AA_DontCreateNativeWidgetSiblings` so sibling/ancestor
    chrome widgets (titlebar, sidebars, status bar) are NEVER promoted to native child `HWND`s.

    When real native `mpv` rendering is inactive (offscreen tests or mock preview), renders the
    active GY/T 301-2016 / GY/T 357-2021 broadcast-standard subtitle directly onto the lower video
    safe zone using stroked `QPainterPath` white Heiti text with crisp black outline & soft shadow.
    """

    def __init__(
        self,
        *,
        chrome_backend: WindowChromeBackend | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._chrome_backend: WindowChromeBackend | None = chrome_backend
        self._watched_ancestors: list[QWidget] = []
        self._last_synced_rect: tuple[int, int, int, int] | None = None
        self._syncing_geometry: bool = False
        self._sync_scheduled: bool = False
        self._sync_force_pending: bool = False
        self._gb_layout = GbSubtitleLayout(lines=(), font_px_1080p=54, bottom_margin_ratio=GB_BOTTOM_MARGIN_RATIO)
        self._gb_render_in_qt: bool = True
        self._video_frame_geometry: VideoFrameGeometry | None = None

        self.setObjectName("SubtitleVideoSurface")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_DontCreateNativeAncestors, True)
        self.setAutoFillBackground(True)
        self.setMouseTracking(True)
        self.setMinimumSize(320, 220)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.setAccessibleName("视频播放视口")

        palette = self.palette()
        palette.setColor(QPalette.ColorRole.Window, QColor(Qt.GlobalColor.black))
        self.setPalette(palette)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 96)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.setSpacing(8)

        self._overlay_title = QLabel("从左侧录播目录选择视频开始浏览", self)
        self._overlay_title.setObjectName("SubtitleViewportOverlayTitle")
        self._overlay_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._overlay_title.setWordWrap(True)
        title_pal = self._overlay_title.palette()
        title_pal.setColor(QPalette.ColorRole.WindowText, QColor(Qt.GlobalColor.white))
        self._overlay_title.setPalette(title_pal)
        layout.addWidget(self._overlay_title)

        self._overlay_meta = QLabel("支持 .mp4 / .ts / .flv 毫秒级精准跳转与国标画面实时字幕", self)
        self._overlay_meta.setObjectName("SubtitleViewportOverlayMeta")
        self._overlay_meta.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._overlay_meta.setWordWrap(True)
        meta_pal = self._overlay_meta.palette()
        meta_pal.setColor(QPalette.ColorRole.WindowText, QColor(*VIDEO_OVERLAY_META_RGB))
        self._overlay_meta.setPalette(meta_pal)
        layout.addWidget(self._overlay_meta)

    @property
    def gb_subtitle_layout(self) -> GbSubtitleLayout:
        return self._gb_layout

    @property
    def video_frame_geometry(self) -> VideoFrameGeometry | None:
        return self._video_frame_geometry

    def set_gb_subtitle_layout(self, layout: GbSubtitleLayout, *, render_in_qt: bool = True) -> None:
        changed = layout != self._gb_layout or bool(render_in_qt) != self._gb_render_in_qt
        self._gb_layout = layout
        self._gb_render_in_qt = bool(render_in_qt)
        if changed:
            self.update()

    def set_video_frame_geometry(self, geometry: VideoFrameGeometry | None) -> None:
        normalized = geometry if (geometry is not None and geometry.is_valid) else None
        if normalized != self._video_frame_geometry:
            self._video_frame_geometry = normalized
            self.update()

    def _active_frame_rect(self) -> QRect:
        w = self.width()
        h = self.height()
        g = self._video_frame_geometry
        if g is None or not g.is_valid or w <= 0 or h <= 0:
            return QRect(0, 0, max(0, w), max(0, h))
        fx = int(round(w * (g.frame_x / float(g.osd_width))))
        fy = int(round(h * (g.frame_y / float(g.osd_height))))
        fw = max(1, int(round(w * (g.frame_width / float(g.osd_width)))))
        fh = max(1, int(round(h * (g.frame_height / float(g.osd_height)))))
        fx = max(0, min(w - 1, fx))
        fy = max(0, min(h - 1, fy))
        fw = max(1, min(w - fx, fw))
        fh = max(1, min(h - fy, fh))
        return QRect(fx, fy, fw, fh)

    def _resolve_chrome_backend(self) -> WindowChromeBackend:
        if self._chrome_backend is not None:
            return self._chrome_backend
        top = self.window()
        top_backend = getattr(top, "chrome_backend", None)
        if isinstance(top_backend, WindowChromeBackend):
            return top_backend
        self._chrome_backend = create_window_chrome_backend()
        return self._chrome_backend

    def _refresh_ancestor_watchers(self) -> None:
        chain: list[QWidget] = []
        cur = self.parentWidget()
        while cur is not None:
            chain.append(cur)
            if cur.isWindow():
                break
            cur = cur.parentWidget()
        existing = [w for w in self._watched_ancestors if shiboken6.isValid(w)]
        if existing == chain:
            self._watched_ancestors = existing
            return
        for old in existing:
            old.removeEventFilter(self)
        for ancestor in chain:
            ancestor.installEventFilter(self)
        self._watched_ancestors = chain

    def _schedule_sync(self, *, force: bool = False) -> None:
        if not self.has_native_window():
            return
        if force:
            self._sync_force_pending = True
        if self._sync_scheduled:
            return
        self._sync_scheduled = True
        QTimer.singleShot(0, self._run_scheduled_sync)

    def _run_scheduled_sync(self) -> None:
        self._sync_scheduled = False
        force = self._sync_force_pending
        self._sync_force_pending = False
        if shiboken6.isValid(self):
            self.sync_native_geometry(force=force)

    def has_native_window(self) -> bool:
        """Return True iff this surface already owns a valid native desktop window handle."""
        if not self.testAttribute(Qt.WidgetAttribute.WA_NativeWindow):
            return False
        wid = int(self.internalWinId())
        return wid > 0 and is_valid_native_window(wid)

    def sync_native_geometry(self, *, force: bool = False) -> bool:
        """Align the lazily-created native child HWND to this widget's exact mapped viewport rect."""
        if self._syncing_geometry or not self.has_native_window():
            return False
        if not self.isVisible() or self.width() <= 0 or self.height() <= 0:
            self._last_synced_rect = None
            return False
        top = self.window()
        if top is None or top is self:
            return False
        child_hwnd = int(self.internalWinId())
        if child_hwnd <= 0:
            return False

        top_left = self.mapTo(top, QPoint(0, 0))
        logical_w = self.width()
        logical_h = self.height()
        if logical_w <= 0 or logical_h <= 0:
            return False
        logical_rect = QRect(top_left, self.size())

        backend = self._resolve_chrome_backend()
        parent_hwnd = int(top.internalWinId())
        if parent_hwnd <= 0 and top.testAttribute(Qt.WidgetAttribute.WA_NativeWindow):
            parent_hwnd = int(top.winId())

        if backend.is_supported and parent_hwnd > 0 and backend.is_valid_window(parent_hwnd):
            dpr = max(1.0, backend.get_window_dpi(parent_hwnd) / 96.0)
        else:
            dpr = max(1.0, float(self.devicePixelRatioF()))

        left_px = round(top_left.x() * dpr)
        top_px = round(top_left.y() * dpr)
        width_px = max(1, round((top_left.x() + logical_w) * dpr) - left_px)
        height_px = max(1, round((top_left.y() + logical_h) * dpr) - top_px)
        target_phys = (left_px, top_px, width_px, height_px)

        needs_sync = force or (self._last_synced_rect != target_phys)
        if not needs_sync and backend.is_supported and parent_hwnd > 0 and backend.is_valid_window(parent_hwnd):
            origin = backend.get_client_origin_screen(parent_hwnd)
            actual = backend.get_window_rect(child_hwnd)
            if origin is not None and actual is not None:
                exp_left = origin[0] + left_px
                exp_top = origin[1] + top_px
                if (
                    abs(actual.left - exp_left) > 1
                    or abs(actual.top - exp_top) > 1
                    or abs(actual.width - width_px) > 1
                    or abs(actual.height - height_px) > 1
                ):
                    needs_sync = True
        if not needs_sync:
            return False

        self._syncing_geometry = True
        try:
            wh = self.windowHandle()
            if wh is not None and wh.geometry() != logical_rect:
                wh.setGeometry(logical_rect)
            if backend.is_supported and parent_hwnd > 0 and backend.is_valid_window(parent_hwnd):
                if backend.set_child_window_rect(parent_hwnd, child_hwnd, left_px, top_px, width_px, height_px):
                    self._last_synced_rect = target_phys
                    return True
                return False
            self._last_synced_rect = target_phys
            return True
        finally:
            self._syncing_geometry = False

    def native_wid_if_valid(self) -> int | None:
        """Lazily allocate & return native OS window handle iff on a real desktop display."""
        if os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen":
            return None
        QCoreApplication.setAttribute(Qt.ApplicationAttribute.AA_DontCreateNativeWidgetSiblings, True)
        self.setAttribute(Qt.WidgetAttribute.WA_DontCreateNativeAncestors, True)
        if not self.testAttribute(Qt.WidgetAttribute.WA_NativeWindow):
            self.setAttribute(Qt.WidgetAttribute.WA_NativeWindow, True)
        self._refresh_ancestor_watchers()
        wid = int(self.winId())
        if not is_valid_native_window(wid):
            return None
        self.sync_native_geometry(force=True)
        self._schedule_sync(force=True)
        return wid

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._refresh_ancestor_watchers()
        if self.has_native_window():
            self.sync_native_geometry(force=True)
            self._schedule_sync(force=True)

    def hideEvent(self, event: QHideEvent) -> None:
        self._last_synced_rect = None
        super().hideEvent(event)

    def moveEvent(self, event: QMoveEvent) -> None:
        super().moveEvent(event)
        if self.has_native_window():
            self.sync_native_geometry()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        if self.has_native_window():
            self.sync_native_geometry()

    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        if not self._gb_render_in_qt or self._gb_layout.is_empty:
            return
        frame = self._active_frame_rect()
        fx, fy, fw, fh = frame.x(), frame.y(), frame.width(), frame.height()
        if fw < 120 or fh < 90:
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        layout = self._gb_layout
        scale = fh / float(GB_DEFAULT_RES_Y)
        prim_px = max(6, min(58, int(round(layout.font_px_1080p * scale))))
        sec_px = max(5, min(42, int(round(layout.secondary_font_px_1080p * scale))))
        if layout.is_bilingual:
            sec_px = min(sec_px, max(5, int(round(prim_px * 0.78))))

        prim_font = QFont(layout.primary_font_family)
        prim_font.setPixelSize(prim_px)
        prim_font.setWeight(QFont.Weight.Bold)

        sec_font = QFont(layout.secondary_font_family)
        sec_font.setPixelSize(sec_px)
        sec_font.setWeight(QFont.Weight.Medium)

        # Keep rendered lines inside the 10% horizontal title-safe zone on narrow/portrait frames.
        safe_w = max(24.0, fw * (1.0 - 2.0 * GB_HORIZONTAL_SAFE_MARGIN_RATIO))
        h_fit = 1.0
        if layout.lines:
            prim_fm_probe = QFontMetrics(prim_font)
            max_prim_w = max(prim_fm_probe.horizontalAdvance(line) for line in layout.lines)
            if max_prim_w > safe_w:
                h_fit = min(h_fit, safe_w / float(max_prim_w))
        if layout.secondary_lines:
            sec_fm_probe = QFontMetrics(sec_font)
            max_sec_w = max(sec_fm_probe.horizontalAdvance(line) for line in layout.secondary_lines)
            if max_sec_w > safe_w:
                h_fit = min(h_fit, safe_w / float(max_sec_w))

        if h_fit < 0.999:
            prim_px = max(6, int(round(prim_px * h_fit)))
            sec_px = max(5, int(round(sec_px * h_fit)))
            if layout.is_bilingual:
                sec_px = min(sec_px, max(5, int(round(prim_px * 0.78))))
            prim_font.setPixelSize(prim_px)
            sec_font.setPixelSize(sec_px)

        # Fine-adjust for integer pixel-size rounding / font hinting so lines fit cleanly inside `frame`.
        max_fit_w = max(24.0, fw - 4.0)
        for _ in range(4):
            prim_over = (
                bool(layout.lines)
                and max(QFontMetrics(prim_font).horizontalAdvance(line) for line in layout.lines) > max_fit_w
            )
            sec_over = (
                bool(layout.secondary_lines)
                and max(QFontMetrics(sec_font).horizontalAdvance(line) for line in layout.secondary_lines) > max_fit_w
            )
            if not (prim_over or sec_over):
                break
            next_prim = max(6, prim_px - 1) if (prim_over or sec_over) else prim_px
            next_sec = max(5, sec_px - 1) if (sec_over or layout.is_bilingual) else sec_px
            if layout.is_bilingual:
                next_sec = min(next_sec, max(5, int(round(next_prim * 0.78))))
            if next_prim == prim_px and next_sec == sec_px:
                break
            prim_px, sec_px = next_prim, next_sec
            prim_font.setPixelSize(prim_px)
            sec_font.setPixelSize(sec_px)

        prim_fm = QFontMetrics(prim_font)
        sec_fm = QFontMetrics(sec_font)

        prim_line_h = prim_fm.height()
        prim_line_gap = max(1, int(round(prim_px * 0.14)))
        prim_block_h = (
            (prim_line_h * len(layout.lines)) + (prim_line_gap * max(0, len(layout.lines) - 1)) if layout.lines else 0
        )

        sec_line_h = sec_fm.height()
        sec_line_gap = max(1, int(round(sec_px * 0.14)))
        sec_block_h = (
            (sec_line_h * len(layout.secondary_lines)) + (sec_line_gap * max(0, len(layout.secondary_lines) - 1))
            if layout.secondary_lines
            else 0
        )

        inter_gap = max(2, int(round(sec_px * layout.inter_lang_gap_ratio))) if layout.is_bilingual else 0
        total_h = prim_block_h + inter_gap + sec_block_h

        # Strictly frame-anchored bottom-center broadcast safe zone (never shifts with toolbar).
        bottom_y = fy + int(round(fh * (1.0 - layout.bottom_margin_ratio)))
        top_y = max(fy + 4, bottom_y - total_h)

        shadow_color = QColor(0, 0, 0, 153)

        def _paint_lines(
            lines_to_draw: tuple[str, ...],
            start_y: int,
            font_obj: QFont,
            fm_obj: QFontMetrics,
            line_h: int,
            line_gap: int,
            stroke_w: float,
            outline_alpha: int,
            fill_rgb: tuple[int, int, int],
            shadow_dx: float,
            shadow_dy: float,
        ) -> None:
            outline_pen = QPen(
                QColor(0, 0, 0, outline_alpha),
                stroke_w,
                Qt.PenStyle.SolidLine,
                Qt.PenCapStyle.RoundCap,
                Qt.PenJoinStyle.RoundJoin,
            )
            fill_color = QColor(*fill_rgb, 255)
            cur_y = start_y
            for line in lines_to_draw:
                text_w = fm_obj.horizontalAdvance(line)
                x = fx + (fw - text_w) / 2.0
                baseline_y = float(cur_y + fm_obj.ascent())

                path = QPainterPath()
                path.addText(x, baseline_y, font_obj, line)

                painter.save()
                painter.translate(shadow_dx, shadow_dy)
                painter.fillPath(path, shadow_color)
                painter.restore()

                painter.strokePath(path, outline_pen)
                painter.fillPath(path, fill_color)
                cur_y += line_h + line_gap

        painter.save()
        painter.setClipRect(frame)
        try:
            if layout.lines:
                _paint_lines(
                    layout.lines,
                    top_y,
                    prim_font,
                    prim_fm,
                    prim_line_h,
                    prim_line_gap,
                    max(1.0, min(4.8, prim_px * 0.09)),
                    238,
                    GB_PRIMARY_FILL_RGB,
                    max(0.6, min(1.4, prim_px * 0.03)),
                    max(0.6, min(1.4, prim_px * 0.03)),
                )

            if layout.secondary_lines:
                sec_top_y = top_y + (prim_block_h + inter_gap if layout.is_bilingual else 0)
                _paint_lines(
                    layout.secondary_lines,
                    sec_top_y,
                    sec_font,
                    sec_fm,
                    sec_line_h,
                    sec_line_gap,
                    max(0.8, min(3.8, sec_px * 0.085)),
                    232,
                    GB_SECONDARY_FILL_RGB,
                    max(0.5, min(1.2, sec_px * 0.03)),
                    max(0.5, min(1.2, sec_px * 0.03)),
                )
        finally:
            painter.restore()

        painter.end()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched in self._watched_ancestors and self.has_native_window():
            ev_type = event.type()
            if ev_type in (QEvent.Type.Move, QEvent.Type.Resize, QEvent.Type.Show):
                self.sync_native_geometry()
                self._schedule_sync()
            elif ev_type in (QEvent.Type.LayoutRequest, QEvent.Type.WindowStateChange):
                self._schedule_sync(force=True)
        return super().eventFilter(watched, event)

    def set_overlay_state(self, *, visible: bool, title: str = "", meta: str = "") -> None:
        self._overlay_title.setVisible(visible)
        self._overlay_meta.setVisible(visible)
        if title:
            self._overlay_title.setText(title)
        if meta:
            self._overlay_meta.setText(meta)


class SubtitlePlayerPanel(QWidget):
    """Pure video player center panel: media title bar, native viewport, GY/T subtitles & immersive bar."""

    open_module_requested = Signal(str)
    toggle_pause_requested = Signal()
    step_ms_requested = Signal(int)
    step_subtitle_requested = Signal(int)
    step_speed_requested = Signal(int)
    subtitle_overlay_changed = Signal(str)  # ASS payload for mpv osd-overlay (empty clears)

    def __init__(
        self,
        *,
        theme: WieldTheme,
        uses_injected_player: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("SubtitlePlayerPanel")
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self._theme = theme
        self._uses_injected_player = uses_injected_player
        self._ime_composing = False
        self._mpv_missing = False
        self._current_entry: MediaFileEntry | None = None
        self._snapshot = PlaybackSnapshot()
        self._active_segment: TranscriptSegment | None = None
        self._subtitles_enabled = True
        self._subtitle_display_mode: SubtitleDisplayMode = "bilingual_tgt_top"
        self._video_frame_geometry: VideoFrameGeometry | None = None
        self._overlay_resolution: tuple[int, int] = (GB_DEFAULT_RES_X, GB_DEFAULT_RES_Y)
        self._last_ass_overlay: str = ""
        self._last_overlay_dispatch_key: tuple[str, int, int, bool, str] | None = None

        self._build_ui()
        self._theme.theme_changed.connect(self._on_theme_changed)

    @property
    def video_surface(self) -> _NativeVideoSurface:
        return self._video_surface

    @property
    def immersive_bar(self) -> BilibiliImmersiveBar:
        return self._immersive_bar

    @property
    def missing_mpv_button(self) -> QPushButton:
        return self._missing_mpv_btn

    @property
    def media_title_label(self) -> QLabel:
        return self._media_title

    @property
    def media_meta_label(self) -> QLabel:
        return self._media_meta

    @property
    def is_missing_mpv_visible(self) -> bool:
        return self._viewport_stack.currentWidget() is self._missing_mpv_page

    @property
    def subtitles_enabled(self) -> bool:
        return self._subtitles_enabled

    @property
    def subtitle_display_mode(self) -> SubtitleDisplayMode:
        return self._subtitle_display_mode

    @property
    def active_video_subtitle_lines(self) -> tuple[str, ...]:
        return self._video_surface.gb_subtitle_layout.lines

    @property
    def active_video_subtitle_text(self) -> str:
        return self._video_surface.gb_subtitle_layout.display_text

    @property
    def active_gb_subtitle_layout(self) -> GbSubtitleLayout:
        return self._video_surface.gb_subtitle_layout

    @property
    def active_ass_overlay(self) -> str:
        return self._last_ass_overlay

    @property
    def overlay_resolution(self) -> tuple[int, int]:
        return self._overlay_resolution

    @property
    def video_frame_geometry(self) -> VideoFrameGeometry | None:
        return self._video_frame_geometry

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 10, 14, 12)
        layout.setSpacing(8)

        # ---- Top Media Info Bar (borderless quiet header) ----
        self._info_bar = QFrame(self)
        self._info_bar.setObjectName("SubtitleMediaInfoBar")
        self._info_bar.setFixedHeight(32)
        info_layout = QHBoxLayout(self._info_bar)
        info_layout.setContentsMargins(4, 0, 4, 0)
        info_layout.setSpacing(10)

        self._media_title = QLabel("未选择录播", self._info_bar)
        self._media_title.setObjectName("SubtitleMediaTitle")
        self._media_title.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        info_layout.addWidget(self._media_title, 1)

        self._media_meta = QLabel("待加载 · --:--", self._info_bar)
        self._media_meta.setObjectName("WieldMonoText")
        info_layout.addWidget(self._media_meta, 0)

        self._media_status_badge = QLabel("○ 未转写", self._info_bar)
        self._media_status_badge.setObjectName("SubtitleStatusPill")
        self._media_status_badge.setProperty("transcriptStatus", "untranscribed")
        info_layout.addWidget(self._media_status_badge, 0, Qt.AlignmentFlag.AlignVCenter)

        layout.addWidget(self._info_bar)

        # ---- Pure Full-Bleed Video Viewport (Native mpv Surface + Immersive Overlay Bar) ----
        self._viewport_frame = QFrame(self)
        self._viewport_frame.setObjectName("SubtitleViewportFrame")
        vp_layout = QVBoxLayout(self._viewport_frame)
        vp_layout.setContentsMargins(0, 0, 0, 0)
        vp_layout.setSpacing(0)

        self._viewport_stack = QStackedWidget(self._viewport_frame)
        self._video_surface = _NativeVideoSurface(parent=self._viewport_stack)
        self._viewport_stack.addWidget(self._video_surface)

        self._immersive_bar = BilibiliImmersiveBar(
            theme=self._theme,
            host_surface=self._video_surface,
        )
        # Subtitles stay strictly frame-anchored and NEVER shift when the immersive bar toggles.
        self._immersive_bar.subtitles_toggled.connect(self.set_subtitles_enabled)

        # Empty-state card when mpv.exe is not installed
        self._missing_mpv_page = QWidget(self._viewport_stack)
        missing_outer = QVBoxLayout(self._missing_mpv_page)
        missing_outer.setContentsMargins(24, 24, 24, 24)
        missing_outer.setAlignment(Qt.AlignmentFlag.AlignCenter)

        missing_card = WieldCard(parent=self._missing_mpv_page)
        missing_card.setMaximumWidth(460)
        card_layout = QVBoxLayout(missing_card)
        card_layout.setContentsMargins(24, 24, 24, 24)
        card_layout.setSpacing(10)
        card_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self._missing_icon = QLabel(missing_card)
        self._missing_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        card_layout.addWidget(self._missing_icon)

        missing_title = QLabel("未检测到 mpv 播放引擎", missing_card)
        missing_title.setObjectName("WieldSectionTitle")
        missing_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        card_layout.addWidget(missing_title)

        missing_desc = QLabel(
            "字幕工坊通过独立隔离的 mpv.exe 子进程提供 .mp4 / .ts / .flv 硬解播放与毫秒级精准跳转。\n"
            "请前往「模型与组件中心」从官方源下载 mpv，或手动指定本机已安装的 mpv.exe 路径。",
            missing_card,
        )
        missing_desc.setObjectName("WieldSecondaryText")
        missing_desc.setWordWrap(True)
        missing_desc.setAlignment(Qt.AlignmentFlag.AlignCenter)
        card_layout.addWidget(missing_desc)

        self._missing_mpv_btn = QPushButton("前往模型与组件页下载 mpv", missing_card)
        self._missing_mpv_btn.setObjectName("WieldPrimaryButton")
        self._missing_mpv_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._missing_mpv_btn.setMinimumSize(32, 34)
        self._missing_mpv_btn.setAccessibleName("前往模型与组件页下载 mpv")
        self._missing_mpv_btn.setToolTip("打开模型与组件下载管理页安装 mpv 或指定本地路径")
        self._missing_mpv_btn.clicked.connect(lambda: self.open_module_requested.emit("model_hub"))
        card_layout.addWidget(self._missing_mpv_btn, 0, Qt.AlignmentFlag.AlignCenter)

        missing_outer.addWidget(missing_card)
        self._viewport_stack.addWidget(self._missing_mpv_page)
        vp_layout.addWidget(self._viewport_stack)
        layout.addWidget(self._viewport_frame, 1)

        self._refresh_icons()

    def _refresh_icons(self) -> None:
        icon = make_tinted_icon("warning", self._theme.tokens.status_warn)
        self._missing_icon.setPixmap(icon.pixmap(32, 32))

    def _on_theme_changed(self, _resolved: str) -> None:
        self._refresh_icons()
        repolish_widget(self._media_status_badge)

    def native_wid_if_valid(self) -> int | None:
        return self._video_surface.native_wid_if_valid()

    def set_readiness(self, readiness: DependencyReadiness) -> None:
        self._mpv_missing = (not self._uses_injected_player) and (not readiness.is_playback_ready)
        if self._mpv_missing:
            self._viewport_stack.setCurrentWidget(self._missing_mpv_page)
        else:
            self._viewport_stack.setCurrentWidget(self._video_surface)
            self._immersive_bar.sync_geometry()

    def set_subtitles_enabled(self, enabled: bool) -> None:
        flag = bool(enabled)
        if flag != self._subtitles_enabled:
            self._subtitles_enabled = flag
            self._immersive_bar.set_subtitles_enabled(flag, emit_signal=False)
            self._refresh_video_subtitle()

    def set_subtitle_display_mode(self, mode: SubtitleDisplayMode | str) -> None:
        """Switch video overlay display mode (`original`, `translation_only`, or bilingual)."""
        cleaned = str(mode).strip()
        if cleaned not in VALID_SUBTITLE_DISPLAY_MODES:
            return
        typed_mode: SubtitleDisplayMode
        if cleaned == "original":
            typed_mode = "original"
        elif cleaned == "translation_only":
            typed_mode = "translation_only"
        elif cleaned == "bilingual_src_top":
            typed_mode = "bilingual_src_top"
        else:
            typed_mode = "bilingual_tgt_top"
        if typed_mode != self._subtitle_display_mode:
            self._subtitle_display_mode = typed_mode
            self._refresh_video_subtitle()

    def set_media_entry(self, entry: MediaFileEntry | None) -> None:
        self._current_entry = entry
        if entry is None:
            self._snapshot = PlaybackSnapshot()
            self._video_frame_geometry = None
            self._video_surface.set_video_frame_geometry(None)
            self._media_title.setText("未选择录播")
            self._media_meta.setText("待加载 · --:--")
            self._media_status_badge.setText("○ 未转写")
            self._media_status_badge.setProperty("transcriptStatus", "untranscribed")
            repolish_widget(self._media_status_badge)
            self._immersive_bar.update_playback(self._snapshot)
            self._video_surface.set_overlay_state(
                visible=True,
                title="从左侧录播目录选择视频开始浏览",
                meta="支持 .mp4 / .ts / .flv 毫秒级精准跳转与国标画面实时字幕",
            )
            self.set_active_caption(None)
            return

        self._media_title.setText(entry.display_name)
        self._media_title.setToolTip(entry.rel_path)
        ext_tag = entry.ext.lstrip(".").upper() if entry.ext else "MEDIA"
        dur_str = format_duration_compact(entry.duration_ms)
        size_str = format_file_size(entry.size_bytes)
        self._media_meta.setText(f"{ext_tag} · {dur_str} · {size_str}")

        glyph = status_symbol_glyph(entry.transcript_status)
        label = status_display_label(entry.transcript_status, entry.segment_count)
        self._media_status_badge.setText(f"{glyph} {label}")
        self._media_status_badge.setProperty("transcriptStatus", entry.transcript_status.value)
        repolish_widget(self._media_status_badge)
        self._refresh_viewport_overlay()

    def update_playback(self, snapshot: PlaybackSnapshot, active_segment: TranscriptSegment | None) -> None:
        self._snapshot = snapshot
        if self._current_entry is not None and snapshot.duration_ms > 0:
            ext_tag = self._current_entry.ext.lstrip(".").upper() if self._current_entry.ext else "MEDIA"
            size_str = format_file_size(self._current_entry.size_bytes)
            self._media_meta.setText(f"{ext_tag} · {format_time_hms(snapshot.duration_ms)} · {size_str}")

        self._immersive_bar.update_playback(snapshot)
        self.set_active_caption(active_segment)
        self._refresh_viewport_overlay()

    def set_active_caption(self, segment: TranscriptSegment | None) -> None:
        self._active_segment = segment
        self._refresh_video_subtitle()

    def _is_real_native_mpv_active(self) -> bool:
        return (
            (not self._uses_injected_player)
            and self._video_surface.has_native_window()
            and self._snapshot.state
            in {
                PlaybackState.LOADING,
                PlaybackState.PLAYING,
                PlaybackState.PAUSED,
                PlaybackState.ENDED,
            }
        )

    def set_video_frame_geometry(self, geometry: VideoFrameGeometry | None) -> None:
        """Anchor GB subtitles to the active video frame reported by `mpv` `osd-dimensions`."""
        normalized = geometry if (geometry is not None and geometry.is_valid) else None
        if normalized == self._video_frame_geometry:
            return
        self._video_frame_geometry = normalized
        self._video_surface.set_video_frame_geometry(normalized)
        self._refresh_video_subtitle()

    def _resolve_overlay_canvas(self) -> tuple[int, int, VideoFrameBox]:
        geom = self._video_frame_geometry
        if geom is None or not geom.is_valid:
            return (
                GB_DEFAULT_RES_X,
                GB_DEFAULT_RES_Y,
                VideoFrameBox(0, 0, GB_DEFAULT_RES_X, GB_DEFAULT_RES_Y),
            )
        osd_w = geom.osd_width
        osd_h = geom.osd_height
        if osd_w < 320 or osd_h < 180:
            scale_up = max(320.0 / float(osd_w), 180.0 / float(osd_h))
            res_x = max(320, int(round(osd_w * scale_up)))
            res_y = max(180, int(round(osd_h * scale_up)))
            box = VideoFrameBox(
                x=int(round(geom.frame_x * scale_up)),
                y=int(round(geom.frame_y * scale_up)),
                width=max(1, int(round(geom.frame_width * scale_up))),
                height=max(1, int(round(geom.frame_height * scale_up))),
            )
            return (res_x, res_y, box)
        return (osd_w, osd_h, VideoFrameBox(*geom.as_frame_box()))

    def _refresh_video_subtitle(self) -> None:
        primary_font_family = GB_PRIMARY_FONT_FAMILY
        if self._subtitles_enabled and self._active_segment is not None:
            seg = self._active_segment
            source_text = seg.effective_source_text.strip()
            translated = seg.translated_text.strip()
            src_lang = seg.language
            mode = self._subtitle_display_mode

            if mode == "original":
                primary_text = source_text
                secondary_text = ""
                secondary_lang = ""
                primary_font_family = resolve_gb_secondary_font(src_lang, source_text)
            elif mode == "translation_only":
                if translated:
                    primary_text = translated
                    secondary_text = ""
                    secondary_lang = ""
                    primary_font_family = GB_PRIMARY_FONT_FAMILY
                else:
                    primary_text = source_text
                    secondary_text = ""
                    secondary_lang = ""
                    primary_font_family = resolve_gb_secondary_font(src_lang, source_text)
            elif mode == "bilingual_src_top":
                if translated:
                    primary_text = source_text
                    secondary_text = translated
                    secondary_lang = "zh"
                    primary_font_family = resolve_gb_secondary_font(src_lang, source_text)
                else:
                    primary_text = source_text
                    secondary_text = ""
                    secondary_lang = ""
                    primary_font_family = resolve_gb_secondary_font(src_lang, source_text)
            else:
                # Default: `bilingual_tgt_top` (Chinese translation primary TOP, source secondary BOTTOM)
                if translated:
                    primary_text = translated
                    secondary_text = source_text
                    secondary_lang = src_lang
                    primary_font_family = GB_PRIMARY_FONT_FAMILY
                else:
                    primary_text = source_text
                    secondary_text = ""
                    secondary_lang = ""
                    primary_font_family = resolve_gb_secondary_font(src_lang, source_text)
        else:
            primary_text = ""
            secondary_text = ""
            secondary_lang = ""

        layout = compute_gb_subtitle_layout(
            primary_text,
            secondary_text=secondary_text,
            secondary_lang=secondary_lang,
            primary_font_family=primary_font_family,
        )
        native_mpv = self._is_real_native_mpv_active()
        self._video_surface.set_gb_subtitle_layout(layout, render_in_qt=not native_mpv)

        res_x, res_y, frame_box = self._resolve_overlay_canvas()
        ass_payload = (
            build_mpv_gb_ass_overlay(
                layout,
                frame_box=frame_box,
                res_x=res_x,
                res_y=res_y,
            )
            if not layout.is_empty
            else ""
        )
        self._last_ass_overlay = ass_payload
        self._overlay_resolution = (res_x, res_y)
        playback_active = self._snapshot.state in {
            PlaybackState.LOADING,
            PlaybackState.PLAYING,
            PlaybackState.PAUSED,
            PlaybackState.ENDED,
        }
        dispatch_key = (ass_payload, res_x, res_y, playback_active, self._snapshot.media_path)
        if dispatch_key != self._last_overlay_dispatch_key:
            self._last_overlay_dispatch_key = dispatch_key
            self.subtitle_overlay_changed.emit(ass_payload)

    def _refresh_viewport_overlay(self) -> None:
        # When real desktop mpv renders onto a native HWND, hide the placeholder overlay cleanly.
        if self._is_real_native_mpv_active():
            self._video_surface.set_overlay_state(visible=False)
            return

        if self._current_entry is None:
            self._video_surface.set_overlay_state(
                visible=True,
                title="从左侧录播目录选择视频开始浏览",
                meta="支持 .mp4 / .ts / .flv 毫秒级精准跳转与国标画面实时字幕",
            )
            return

        state_map = {
            PlaybackState.IDLE: "就绪",
            PlaybackState.LOADING: "正在加载媒体...",
            PlaybackState.PLAYING: "正在播放",
            PlaybackState.PAUSED: "已暂停",
            PlaybackState.ENDED: "播放结束",
            PlaybackState.ERROR: "播放异常",
        }
        state_text = state_map.get(self._snapshot.state, "就绪")
        pos = format_time_hms(self._snapshot.position_ms)
        dur = format_time_hms(self._snapshot.duration_ms or (self._current_entry.duration_ms or 0))
        speed = f"{self._snapshot.speed:g}x"
        self._video_surface.set_overlay_state(
            visible=True,
            title=self._current_entry.display_name,
            meta=f"{state_text}  ·  {pos} / {dur}  ·  {speed}",
        )

    def shutdown(self) -> None:
        """Cleanly tear down the floating immersive bar overlay and clear cached frame geometry."""
        self._video_frame_geometry = None
        self._video_surface.set_video_frame_geometry(None)
        self._immersive_bar.shutdown()

    # ------------------------------------------------------------------
    # CJK-IME & Input-Safe Scoped Keyboard Shortcuts
    # ------------------------------------------------------------------

    def handle_key_event(
        self,
        focus_widget: QWidget | None,
        event: QKeyEvent,
        *,
        allow_vertical: bool = True,
        allow_horizontal: bool = True,
    ) -> bool:
        """Process scoped playback shortcuts, returning True iff handled."""
        if should_ignore_playback_shortcut(focus_widget, event, ime_composing=self._ime_composing):
            return False
        key = event.key()
        if isinstance(focus_widget, QAbstractButton) and key == Qt.Key.Key_Space:
            return False
        if isinstance(focus_widget, QComboBox) and key in (Qt.Key.Key_Space, Qt.Key.Key_Up, Qt.Key.Key_Down):
            return False
        if key == Qt.Key.Key_Space:
            self._immersive_bar.wake_controls()
            self.toggle_pause_requested.emit()
            return True
        if allow_horizontal and key == Qt.Key.Key_Left:
            self._immersive_bar.wake_controls()
            self.step_ms_requested.emit(-5_000)
            return True
        if allow_horizontal and key == Qt.Key.Key_Right:
            self._immersive_bar.wake_controls()
            self.step_ms_requested.emit(5_000)
            return True
        if allow_vertical and key == Qt.Key.Key_Up:
            self._immersive_bar.wake_controls()
            self.step_subtitle_requested.emit(-1)
            return True
        if allow_vertical and key == Qt.Key.Key_Down:
            self._immersive_bar.wake_controls()
            self.step_subtitle_requested.emit(1)
            return True
        if key == Qt.Key.Key_BracketLeft:
            self._immersive_bar.wake_controls()
            self.step_speed_requested.emit(-1)
            return True
        if key == Qt.Key.Key_BracketRight:
            self._immersive_bar.wake_controls()
            self.step_speed_requested.emit(1)
            return True
        return False

    def set_ime_composing(self, composing: bool) -> None:
        self._ime_composing = bool(composing)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if self.handle_key_event(self.focusWidget(), event, allow_vertical=True, allow_horizontal=True):
            event.accept()
            return
        super().keyPressEvent(event)

    def event(self, event: QEvent) -> bool:
        if event.type() == QEvent.Type.InputMethod:
            preedit_fn = getattr(event, "preeditString", None)
            if callable(preedit_fn):
                self._ime_composing = bool(str(preedit_fn()))
        return super().event(event)


class SubtitleShortcutFilter(QObject):
    """Module-scoped event filter routing playback keys cleanly while respecting CJK IME & inputs."""

    def __init__(
        self,
        player_panel: SubtitlePlayerPanel,
        *,
        vertical_blocked_widgets: tuple[QWidget, ...] = (),
        horizontal_blocked_widgets: tuple[QWidget, ...] = (),
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._player_panel = player_panel
        self._vertical_blocked = vertical_blocked_widgets
        self._horizontal_blocked = horizontal_blocked_widgets

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        ev_type = event.type()
        if ev_type == QEvent.Type.InputMethod:
            preedit_fn = getattr(event, "preeditString", None)
            if callable(preedit_fn):
                self._player_panel.set_ime_composing(bool(str(preedit_fn())))
            return False

        if ev_type == QEvent.Type.KeyPress and isinstance(event, QKeyEvent):
            watched_widget = watched if isinstance(watched, QWidget) else None
            window_focus: QWidget | None = None
            if watched_widget is not None:
                top_win = watched_widget.window()
                if top_win is not None:
                    wf = top_win.focusWidget()
                    if isinstance(wf, QWidget):
                        window_focus = wf
            app_focus = QApplication.focusWidget()
            focus_candidates: list[QWidget] = []
            for cand in (watched_widget, window_focus, app_focus):
                if isinstance(cand, QWidget) and cand not in focus_candidates:
                    focus_candidates.append(cand)

            if any(is_text_input_widget(cand) for cand in focus_candidates):
                return False

            allow_vertical = not any(
                cand is blocked or blocked.isAncestorOf(cand)
                for cand in focus_candidates
                for blocked in self._vertical_blocked
            )
            allow_horizontal = not any(
                cand is blocked or blocked.isAncestorOf(cand)
                for cand in focus_candidates
                for blocked in self._horizontal_blocked
            )
            effective_focus = (
                watched_widget
                if isinstance(watched_widget, QAbstractButton | QComboBox)
                else (app_focus if isinstance(app_focus, QWidget) else (window_focus or watched_widget))
            )
            if self._player_panel.handle_key_event(
                effective_focus,
                event,
                allow_vertical=allow_vertical,
                allow_horizontal=allow_horizontal,
            ):
                event.accept()
                return True
        return False


__all__ = [
    "SubtitlePlayerPanel",
    "SubtitleShortcutFilter",
    "VIDEO_OVERLAY_META_RGB",
    "VIDEO_OVERLAY_META_RGBA",
    "VIDEO_OVERLAY_TITLE_RGBA",
    "is_text_input_widget",
    "should_ignore_playback_shortcut",
]
