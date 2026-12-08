"""Main Player Panel for Subtitle Studio: native `--wid` viewport, info bar, live captions, shortcuts."""

from __future__ import annotations

import os

from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPoint, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QHideEvent, QKeyEvent, QMoveEvent, QPalette, QResizeEvent, QShowEvent
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractSpinBox,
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
from wield.platform import WindowChromeBackend, create_window_chrome_backend
from wield.sdk.media_types import MediaFileEntry, PlaybackSnapshot, PlaybackState, TranscriptSegment
from wield.tools.subtitle_studio.controller import (
    DependencyReadiness,
    format_duration_compact,
    format_file_size,
    format_time_hms,
    status_display_label,
    status_symbol_glyph,
)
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
        self.setObjectName("SubtitleVideoSurface")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_DontCreateNativeAncestors, True)
        self.setAutoFillBackground(True)
        self.setMinimumSize(320, 220)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.setAccessibleName("视频播放视口")

        palette = self.palette()
        palette.setColor(QPalette.ColorRole.Window, QColor(Qt.GlobalColor.black))
        self.setPalette(palette)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)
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

        self._overlay_meta = QLabel("支持 .mp4 / .ts / .flv 毫秒级精准跳转与实时 AI 普通话字幕", self)
        self._overlay_meta.setObjectName("SubtitleViewportOverlayMeta")
        self._overlay_meta.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._overlay_meta.setWordWrap(True)
        meta_pal = self._overlay_meta.palette()
        meta_pal.setColor(QPalette.ColorRole.WindowText, QColor(*VIDEO_OVERLAY_META_RGB))
        self._overlay_meta.setPalette(meta_pal)
        layout.addWidget(self._overlay_meta)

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
    """Main center panel: top media info bar, native video viewport / empty state, and live captions."""

    open_module_requested = Signal(str)
    toggle_pause_requested = Signal()
    step_ms_requested = Signal(int)
    step_subtitle_requested = Signal(int)
    step_speed_requested = Signal(int)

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

        self._build_ui()
        self._theme.theme_changed.connect(self._on_theme_changed)

    @property
    def video_surface(self) -> _NativeVideoSurface:
        return self._video_surface

    @property
    def missing_mpv_button(self) -> QPushButton:
        return self._missing_mpv_btn

    @property
    def notice_logs_button(self) -> QPushButton:
        return self._notice_logs_btn

    @property
    def caption_text_label(self) -> QLabel:
        return self._caption_text

    @property
    def caption_time_label(self) -> QLabel:
        return self._caption_time

    @property
    def media_title_label(self) -> QLabel:
        return self._media_title

    @property
    def media_meta_label(self) -> QLabel:
        return self._media_meta

    @property
    def is_missing_mpv_visible(self) -> bool:
        return self._viewport_stack.currentWidget() is self._missing_mpv_page

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 10, 14, 10)
        layout.setSpacing(10)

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

        # ---- Inline notice/error banner (hidden unless needed) ----
        self._notice_bar = QFrame(self)
        self._notice_bar.setObjectName("SubtitleNoticeBar")
        self._notice_bar.setVisible(False)
        notice_layout = QHBoxLayout(self._notice_bar)
        notice_layout.setContentsMargins(10, 6, 10, 6)
        notice_layout.setSpacing(8)

        self._notice_label = QLabel("", self._notice_bar)
        self._notice_label.setObjectName("WieldSecondaryText")
        self._notice_label.setWordWrap(True)
        notice_layout.addWidget(self._notice_label, 1)

        self._notice_action_btn = QPushButton("前往模型与组件中心", self._notice_bar)
        self._notice_action_btn.setObjectName("WieldSubtleButton")
        self._notice_action_btn.setMinimumSize(32, 32)
        self._notice_action_btn.setAccessibleName("前往模型与组件中心安装依赖")
        self._notice_action_btn.setToolTip("切换到模型与组件下载管理页")
        self._notice_action_btn.clicked.connect(lambda: self.open_module_requested.emit("model_hub"))
        notice_layout.addWidget(self._notice_action_btn, 0)

        self._notice_logs_btn = QPushButton("查看日志", self._notice_bar)
        self._notice_logs_btn.setObjectName("SubtitleGhostButton")
        self._notice_logs_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._notice_logs_btn.setMinimumSize(32, 32)
        self._notice_logs_btn.setAccessibleName("查看运行日志")
        self._notice_logs_btn.setToolTip("前往设置中的运行日志页面排查详细错误信息")
        self._notice_logs_btn.clicked.connect(lambda: self.open_module_requested.emit("settings_center:logs"))
        self._notice_logs_btn.setVisible(False)
        notice_layout.addWidget(self._notice_logs_btn, 0)
        layout.addWidget(self._notice_bar)

        # ---- Video Viewport Stack (Native mpv Surface vs Missing mpv Empty State) ----
        self._viewport_frame = QFrame(self)
        self._viewport_frame.setObjectName("SubtitleViewportFrame")
        vp_layout = QVBoxLayout(self._viewport_frame)
        vp_layout.setContentsMargins(0, 0, 0, 0)
        vp_layout.setSpacing(0)

        self._viewport_stack = QStackedWidget(self._viewport_frame)
        self._video_surface = _NativeVideoSurface(parent=self._viewport_stack)
        self._viewport_stack.addWidget(self._video_surface)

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

        # ---- Live Active-Subtitle Caption Strip (borderless tonal strip) ----
        self._caption_strip = QFrame(self)
        self._caption_strip.setObjectName("SubtitleCaptionStrip")
        self._caption_strip.setMinimumHeight(68)
        self._caption_strip.setMaximumHeight(116)
        cap_layout = QHBoxLayout(self._caption_strip)
        cap_layout.setContentsMargins(16, 12, 16, 12)
        cap_layout.setSpacing(12)

        self._caption_time = QLabel("[--:--:--]", self._caption_strip)
        self._caption_time.setObjectName("SubtitleCaptionTime")
        self._caption_time.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._caption_time.setMinimumWidth(84)
        cap_layout.addWidget(self._caption_time, 0, Qt.AlignmentFlag.AlignVCenter)

        self._caption_text = QLabel("当前时间点暂无字幕 · 点击右侧任意时间戳字幕即可精准跳转", self._caption_strip)
        self._caption_text.setObjectName("SubtitleCaptionText")
        self._caption_text.setProperty("empty", True)
        self._caption_text.setWordWrap(True)
        self._caption_text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._caption_text.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self._caption_text.setAccessibleName("当前活动字幕")
        cap_layout.addWidget(self._caption_text, 1)

        layout.addWidget(self._caption_strip, 0)

        self._refresh_icons()

    def _refresh_icons(self) -> None:
        icon = make_tinted_icon("warning", self._theme.tokens.status_warn)
        self._missing_icon.setPixmap(icon.pixmap(32, 32))

    def _on_theme_changed(self, _resolved: str) -> None:
        self._refresh_icons()
        repolish_widget(self._caption_strip)
        repolish_widget(self._media_status_badge)

    def native_wid_if_valid(self) -> int | None:
        return self._video_surface.native_wid_if_valid()

    def set_readiness(self, readiness: DependencyReadiness) -> None:
        self._mpv_missing = (not self._uses_injected_player) and (not readiness.is_playback_ready)
        if self._mpv_missing:
            self._viewport_stack.setCurrentWidget(self._missing_mpv_page)
        else:
            self._viewport_stack.setCurrentWidget(self._video_surface)

    def set_notice(
        self,
        message: str,
        *,
        show_model_hub_button: bool = False,
        show_logs_button: bool = False,
    ) -> None:
        cleaned = message.strip()
        self._notice_bar.setVisible(bool(cleaned))
        self._notice_label.setText(cleaned)
        self._notice_action_btn.setVisible(show_model_hub_button)
        self._notice_logs_btn.setVisible(show_logs_button)

    def clear_notice(self) -> None:
        self._notice_bar.setVisible(False)
        self._notice_label.setText("")
        self._notice_action_btn.setVisible(False)
        self._notice_logs_btn.setVisible(False)

    def set_media_entry(self, entry: MediaFileEntry | None) -> None:
        self._current_entry = entry
        if entry is None:
            self._media_title.setText("未选择录播")
            self._media_meta.setText("待加载 · --:--")
            self._media_status_badge.setText("○ 未转写")
            self._media_status_badge.setProperty("transcriptStatus", "untranscribed")
            repolish_widget(self._media_status_badge)
            self._video_surface.set_overlay_state(
                visible=True,
                title="从左侧录播目录选择视频开始浏览",
                meta="支持 .mp4 / .ts / .flv 毫秒级精准跳转与实时 AI 普通话字幕",
            )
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

        self.set_active_caption(active_segment)
        self._refresh_viewport_overlay()

    def set_active_caption(self, segment: TranscriptSegment | None) -> None:
        if segment is None:
            self._caption_time.setText("[--:--:--]")
            self._caption_text.setText("当前时间点暂无字幕 · 点击右侧任意时间戳字幕即可精准跳转")
            self._caption_text.setProperty("empty", True)
        else:
            self._caption_time.setText(f"[{format_time_hms(segment.start_ms)}]")
            self._caption_text.setText(segment.text)
            self._caption_text.setProperty("empty", False)
        repolish_widget(self._caption_text)

    def _refresh_viewport_overlay(self) -> None:
        # When real desktop mpv renders onto a native HWND, hide the placeholder overlay cleanly.
        real_native_mpv = (not self._uses_injected_player) and self._video_surface.has_native_window()
        if real_native_mpv and self._snapshot.state in {
            PlaybackState.LOADING,
            PlaybackState.PLAYING,
            PlaybackState.PAUSED,
            PlaybackState.ENDED,
        }:
            self._video_surface.set_overlay_state(visible=False)
            return

        if self._current_entry is None:
            self._video_surface.set_overlay_state(
                visible=True,
                title="从左侧录播目录选择视频开始浏览",
                meta="支持 .mp4 / .ts / .flv 毫秒级精准跳转与实时 AI 普通话字幕",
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

    # ------------------------------------------------------------------
    # CJK-IME & Input-Safe Scoped Keyboard Shortcuts
    # ------------------------------------------------------------------

    def handle_key_event(self, focus_widget: QWidget | None, event: QKeyEvent, *, allow_vertical: bool = True) -> bool:
        """Process scoped playback shortcuts, returning True iff handled."""
        if should_ignore_playback_shortcut(focus_widget, event, ime_composing=self._ime_composing):
            return False
        key = event.key()
        if isinstance(focus_widget, QAbstractButton) and key == Qt.Key.Key_Space:
            return False
        if isinstance(focus_widget, QComboBox) and key in (Qt.Key.Key_Space, Qt.Key.Key_Up, Qt.Key.Key_Down):
            return False
        if key == Qt.Key.Key_Space:
            self.toggle_pause_requested.emit()
            return True
        if key == Qt.Key.Key_Left:
            self.step_ms_requested.emit(-5_000)
            return True
        if key == Qt.Key.Key_Right:
            self.step_ms_requested.emit(5_000)
            return True
        if allow_vertical and key == Qt.Key.Key_Up:
            self.step_subtitle_requested.emit(-1)
            return True
        if allow_vertical and key == Qt.Key.Key_Down:
            self.step_subtitle_requested.emit(1)
            return True
        if key == Qt.Key.Key_BracketLeft:
            self.step_speed_requested.emit(-1)
            return True
        if key == Qt.Key.Key_BracketRight:
            self.step_speed_requested.emit(1)
            return True
        return False

    def set_ime_composing(self, composing: bool) -> None:
        self._ime_composing = bool(composing)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if self.handle_key_event(self.focusWidget(), event, allow_vertical=True):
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
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._player_panel = player_panel
        self._vertical_blocked = vertical_blocked_widgets

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        ev_type = event.type()
        if ev_type == QEvent.Type.InputMethod:
            preedit_fn = getattr(event, "preeditString", None)
            if callable(preedit_fn):
                self._player_panel.set_ime_composing(bool(str(preedit_fn())))
            return False

        if ev_type == QEvent.Type.KeyPress and isinstance(event, QKeyEvent):
            focus_widget = watched if isinstance(watched, QWidget) else None
            allow_vertical = not any(
                focus_widget is blocked or (focus_widget is not None and blocked.isAncestorOf(focus_widget))
                for blocked in self._vertical_blocked
            )
            if self._player_panel.handle_key_event(focus_widget, event, allow_vertical=allow_vertical):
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
