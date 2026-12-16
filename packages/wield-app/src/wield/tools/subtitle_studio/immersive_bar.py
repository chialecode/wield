"""Bilibili-style immersive floating playback overlay bar for Subtitle Studio.

Floats cleanly over the bottom of the video viewport instead of consuming a permanent Region 5
bottom dock bar:
- Full-width slim seek bar along the top edge that expands smoothly on hover with live timestamp
  preview tooltip and single-emit click/drag scrubbing.
- Translucent dark vertical gradient scrim with Play/Pause, responsive Prev/Next subtitle and
  -5s/+5s controls, monospace timestamp, 1-click GY/T on-video subtitle toggle, playback speed,
  and mute/volume (converging cleanly down to 320px viewports with zero overlap or overflow).
- Smart auto-hide while playing (~2.4s inactivity) woken by native `mpv` `mouse-pos` pointer
  tracking, Qt hover/motion, or playback shortcuts; stays visible while paused, hovered,
  scrubbing, or while the speed popup is open; emits `controls_visibility_changed(bool)` for
  optional host observers (GY/T video subtitles stay strictly frame-anchored without shifting).
- Real desktop mode uses an owned frameless translucent `Qt.Tool` window (`WA_ShowWithoutActivating`)
  so DWM composites it cleanly above `mpv --wid`'s native child `HWND` with zero airspace clipping;
  offscreen/quiet mode embeds as a positioned child widget for deterministic headless GUI tests.
"""

from __future__ import annotations

import contextlib
import os

from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QEnterEvent,
    QFont,
    QFontMetrics,
    QHideEvent,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
    QResizeEvent,
    QShowEvent,
)
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QLabel,
    QLayout,
    QPushButton,
    QSizePolicy,
    QSlider,
    QVBoxLayout,
    QWidget,
)
import shiboken6

from wield.sdk.media_types import PlaybackSnapshot, PlaybackState
from wield.tools.subtitle_studio.controller import SPEED_PRESETS, format_duration_compact, format_time_hms
from wield.tools.subtitle_studio.file_model import parse_theme_color
from wield.ui_kit.icons import make_tinted_icon
from wield.ui_kit.theme import WieldTheme
from wield.ui_kit.tokens import MONO_FONT_FAMILY

IMMERSIVE_BAR_HEIGHT = 82
AUTO_HIDE_IDLE_MS = 2_400
AUTO_HIDE_LEAVE_MS = 450


def _use_floating_tool_overlay() -> bool:
    if os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen":
        return False
    if os.environ.get("WIELD_QUIET", "").strip() == "1":
        return False
    return True


def _compile_immersive_bar_qss(theme: WieldTheme) -> str:
    accent = theme.tokens.accent_primary
    accent_qc = parse_theme_color(accent)
    if accent_qc.isValid():
        r, g, b = accent_qc.red(), accent_qc.green(), accent_qc.blue()
        accent_glass = f"rgba({r}, {g}, {b}, 0.30)"
        accent_glass_hover = f"rgba({r}, {g}, {b}, 0.42)"
    else:
        accent_glass = "rgba(96, 165, 250, 0.30)"
        accent_glass_hover = "rgba(96, 165, 250, 0.42)"
    return f"""
QWidget#SubtitleImmersiveBar {{
    background: transparent;
}}

QPushButton#ImmersiveIconButton,
QPushButton#ImmersiveActionButton,
QPushButton#ImmersiveSubtitleToggle {{
    background: transparent;
    color: rgba(255, 255, 255, 0.92);
    border: none;
    border-radius: 7px;
    padding: 4px 6px;
    font-size: 12px;
    font-weight: 500;
}}

QPushButton#ImmersiveIconButton:hover,
QPushButton#ImmersiveActionButton:hover,
QPushButton#ImmersiveSubtitleToggle:hover {{
    background-color: rgba(255, 255, 255, 0.16);
    color: rgba(255, 255, 255, 1.0);
}}

QPushButton#ImmersiveIconButton:pressed,
QPushButton#ImmersiveActionButton:pressed,
QPushButton#ImmersiveSubtitleToggle:pressed {{
    background-color: rgba(255, 255, 255, 0.24);
}}

QPushButton#ImmersiveSubtitleToggle:checked {{
    background-color: {accent_glass};
    color: rgba(255, 255, 255, 1.0);
    font-weight: 600;
}}

QPushButton#ImmersiveSubtitleToggle:checked:hover {{
    background-color: {accent_glass_hover};
}}

QPushButton#ImmersiveIconButton:focus,
QPushButton#ImmersiveActionButton:focus,
QPushButton#ImmersiveSubtitleToggle:focus {{
    border: 2px solid {accent};
    outline: none;
}}

QLabel#ImmersiveTimeLabel {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 11px;
    font-weight: 500;
    color: rgba(255, 255, 255, 0.92);
    background: transparent;
    padding: 0px 3px;
}}

QComboBox#ImmersiveSpeedCombo {{
    background-color: rgba(255, 255, 255, 0.08);
    color: rgba(255, 255, 255, 0.92);
    border: none;
    border-radius: 7px;
    padding: 4px 16px 4px 7px;
    font-size: 12px;
    font-weight: 500;
}}

QComboBox#ImmersiveSpeedCombo:hover {{
    background-color: rgba(255, 255, 255, 0.18);
    color: rgba(255, 255, 255, 1.0);
}}

QComboBox#ImmersiveSpeedCombo:focus {{
    border: 2px solid {accent};
    outline: none;
}}

QComboBox#ImmersiveSpeedCombo::drop-down {{
    border: none;
    background: transparent;
    width: 14px;
}}

QComboBox#ImmersiveSpeedCombo::down-arrow {{
    image: none;
    width: 0px;
    height: 0px;
}}

QComboBox#ImmersiveSpeedCombo QAbstractItemView {{
    background-color: rgba(21, 26, 36, 0.96);
    color: rgba(241, 245, 249, 0.96);
    border: 1px solid rgba(255, 255, 255, 0.14);
    border-radius: 10px;
    selection-background-color: {accent};
    selection-color: rgba(255, 255, 255, 1.0);
    padding: 4px;
    outline: none;
}}

QSlider#ImmersiveVolumeSlider::groove:horizontal {{
    height: 4px;
    background-color: rgba(255, 255, 255, 0.24);
    border-radius: 2px;
}}

QSlider#ImmersiveVolumeSlider::sub-page:horizontal {{
    background-color: {accent};
    border-radius: 2px;
}}

QSlider#ImmersiveVolumeSlider::handle:horizontal {{
    background-color: rgba(255, 255, 255, 0.96);
    border: none;
    width: 10px;
    height: 10px;
    margin: -3px 0;
    border-radius: 5px;
}}
"""


class _ImmersiveSpeedCombo(QComboBox):
    """Dark-scrim speed selector painting a crisp translucent white downward chevron."""

    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pen = QPen(QColor(255, 255, 255, 200), 1.4)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        cx = float(self.width() - 9)
        cy = float(self.height()) / 2.0
        path = QPainterPath(QPointF(cx - 3.0, cy - 1.4))
        path.lineTo(QPointF(cx, cy + 1.8))
        path.lineTo(QPointF(cx + 3.0, cy - 1.4))
        painter.drawPath(path)
        painter.end()


class _ImmersiveSeekBar(QSlider):
    """Bilibili-style slim progress track that expands on hover with live preview and single-emit seek."""

    seek_requested = Signal(int)
    hover_state_changed = Signal(bool)

    def __init__(self, *, theme: WieldTheme, parent: QWidget | None = None) -> None:
        super().__init__(Qt.Orientation.Horizontal, parent)
        self._theme = theme
        self._hovered = False
        self._dragging = False
        self._hover_x: int | None = None
        self.setObjectName("SubtitleTimelineSlider")
        self.setMinimum(0)
        self.setMaximum(0)
        self.setSingleStep(1_000)
        self.setPageStep(5_000)
        self.setFixedHeight(26)
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def _track_rect(self) -> QRectF:
        margin_x = 12.0
        w = max(1.0, float(self.width()) - margin_x * 2.0)
        thick = 5.0 if (self._hovered or self._dragging) else 3.0
        y = float(self.height()) - 8.0 - (thick / 2.0)
        return QRectF(margin_x, y, w, thick)

    def _ms_for_x(self, x: float) -> int:
        if self.maximum() <= self.minimum():
            return 0
        track = self._track_rect()
        ratio = max(0.0, min(1.0, (x - track.left()) / max(1.0, track.width())))
        return int(round(self.minimum() + ratio * (self.maximum() - self.minimum())))

    def enterEvent(self, event: QEnterEvent) -> None:
        self._hovered = True
        self._hover_x = int(event.position().x())
        self.hover_state_changed.emit(True)
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event: QEvent) -> None:
        self._hovered = False
        self._hover_x = None
        self.hover_state_changed.emit(False)
        self.update()
        super().leaveEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        self._hover_x = int(event.position().x())
        if self._dragging and self.maximum() > self.minimum():
            val = self._ms_for_x(event.position().x())
            self.setValue(val)
            self.sliderMoved.emit(val)
            self.update()
            event.accept()
            return
        self.update()
        super().mouseMoveEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.maximum() > self.minimum():
            self._dragging = True
            self._hover_x = int(event.position().x())
            val = self._ms_for_x(event.position().x())
            self.sliderPressed.emit()
            self.setValue(val)
            self.sliderMoved.emit(val)
            self.update()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._dragging:
            self._dragging = False
            val = self._ms_for_x(event.position().x())
            self.setValue(val)
            self.sliderReleased.emit()
            self.seek_requested.emit(val)
            self.update()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, event: QPaintEvent) -> None:
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        track = self._track_rect()
        radius = track.height() / 2.0

        # Base translucent groove
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(255, 255, 255, 64))
        painter.drawRoundedRect(track, radius, radius)

        span = self.maximum() - self.minimum()
        ratio = max(0.0, min(1.0, (self.value() - self.minimum()) / float(span))) if span > 0 else 0.0
        fill_w = track.width() * ratio

        # Hover preview subtle highlight
        if self._hovered and self._hover_x is not None and span > 0:
            hover_w = max(0.0, min(track.width(), float(self._hover_x) - track.left()))
            painter.setBrush(QColor(255, 255, 255, 86))
            painter.drawRoundedRect(QRectF(track.left(), track.top(), hover_w, track.height()), radius, radius)

        accent = parse_theme_color(self._theme.tokens.accent_primary)
        if not accent.isValid():
            accent = QColor(107, 146, 220)

        if fill_w > 0.0:
            painter.setBrush(accent)
            painter.drawRoundedRect(QRectF(track.left(), track.top(), fill_w, track.height()), radius, radius)

        # Thumb dot on hover/drag (classic Bilibili expand-on-hover knob)
        if (self._hovered or self._dragging) and span > 0:
            cx = track.left() + fill_w
            cy = track.center().y()
            halo = QColor(accent.red(), accent.green(), accent.blue(), 110)
            painter.setBrush(halo)
            painter.drawEllipse(QRectF(cx - 8.5, cy - 8.5, 17.0, 17.0))
            painter.setBrush(QColor(255, 255, 255, 255))
            painter.drawEllipse(QRectF(cx - 5.5, cy - 5.5, 11.0, 11.0))

        # Hover timestamp tooltip pill directly above the hovered position
        if (self._hovered or self._dragging) and self._hover_x is not None and span > 0:
            hover_ms = self._ms_for_x(float(self._hover_x))
            ts_text = format_time_hms(hover_ms)
            font = QFont(self.font())
            font.setFamilies(["Cascadia Code", "Consolas", "monospace"])
            font.setPixelSize(11)
            font.setWeight(QFont.Weight.DemiBold)
            painter.setFont(font)
            fm = QFontMetrics(font)
            pill_w = fm.horizontalAdvance(ts_text) + 12
            pill_h = 16
            pill_x = max(
                int(track.left()),
                min(int(track.right() - pill_w), int(self._hover_x - pill_w / 2)),
            )
            pill_rect = QRect(pill_x, 0, pill_w, pill_h)
            painter.setBrush(QColor(16, 18, 24, 224))
            painter.drawRoundedRect(QRectF(pill_rect), 4.0, 4.0)
            painter.setPen(QColor(255, 255, 255, 245))
            painter.drawText(pill_rect, Qt.AlignmentFlag.AlignCenter, ts_text)

        painter.end()


class BilibiliImmersiveBar(QWidget):
    """Immersive floating video playback overlay bar anchored over the bottom of `_NativeVideoSurface`."""

    play_pause_clicked = Signal()
    prev_segment_clicked = Signal()
    next_segment_clicked = Signal()
    step_ms_clicked = Signal(int)
    seek_ms_requested = Signal(int)
    speed_changed = Signal(float)
    volume_changed = Signal(int)
    mute_toggled = Signal(bool)
    subtitles_toggled = Signal(bool)
    controls_visibility_changed = Signal(bool)

    def __init__(
        self,
        *,
        theme: WieldTheme,
        host_surface: QWidget,
        floating_overlay: bool | None = None,
        parent: QWidget | None = None,
    ) -> None:
        self._use_floating = _use_floating_tool_overlay() if floating_overlay is None else bool(floating_overlay)
        initial_parent = parent if parent is not None else (None if self._use_floating else host_surface)
        super().__init__(initial_parent)

        self._theme = theme
        self._host_surface = host_surface
        self._watched_ancestors: list[QWidget] = []
        self._bound_top_window: QWidget | None = None
        self._speed_popup_watch: QWidget | None = None
        self._is_playing = False
        self._is_muted = False
        self._is_scrubbing = False
        self._subtitles_enabled = True
        self._pointer_over_bar = False
        self._position_ms = 0
        self._duration_ms = 0
        self._time_mode = "full"  # "full" | "compact" | "pos_only"
        self._controls_visible = True
        self._suppress_emit = False
        self._sync_scheduled = False
        self._applying_responsive = False
        self._is_shutdown = False

        self.setObjectName("SubtitleImmersiveBar")
        self.setFixedHeight(IMMERSIVE_BAR_HEIGHT)
        self.setMinimumWidth(0)
        self.setMouseTracking(True)

        if self._use_floating:
            self._configure_floating_flags()
        else:
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

        self._auto_hide_timer = QTimer(self)
        self._auto_hide_timer.setSingleShot(True)
        self._auto_hide_timer.timeout.connect(self._on_auto_hide_timeout)

        self._build_ui()
        self._wire_signals()
        self._apply_qss()
        self._refresh_icons()

        self._host_surface.installEventFilter(self)
        self._refresh_ancestor_watchers()
        self.sync_geometry()

    @staticmethod
    def _floating_window_flags() -> Qt.WindowType:
        return Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint | Qt.WindowType.NoDropShadowWindowHint

    def _configure_floating_flags(self) -> None:
        self.setWindowFlags(self._floating_window_flags())
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

    def minimumSizeHint(self) -> QSize:
        return QSize(260, IMMERSIVE_BAR_HEIGHT)

    @property
    def is_floating_overlay(self) -> bool:
        return self._use_floating

    @property
    def is_controls_visible(self) -> bool:
        return self._controls_visible

    @property
    def play_pause_button(self) -> QPushButton:
        return self._play_pause_btn

    @property
    def prev_segment_button(self) -> QPushButton:
        return self._prev_seg_btn

    @property
    def next_segment_button(self) -> QPushButton:
        return self._next_seg_btn

    @property
    def back_5s_button(self) -> QPushButton:
        return self._back_5s_btn

    @property
    def forward_5s_button(self) -> QPushButton:
        return self._fwd_5s_btn

    @property
    def timeline_slider(self) -> QSlider:
        return self._timeline_slider

    @property
    def time_label(self) -> QLabel:
        return self._time_label

    @property
    def subtitle_toggle_button(self) -> QPushButton:
        return self._subtitle_toggle_btn

    @property
    def speed_combo(self) -> QComboBox:
        return self._speed_combo

    @property
    def mute_button(self) -> QPushButton:
        return self._mute_btn

    @property
    def volume_slider(self) -> QSlider:
        return self._volume_slider

    @property
    def controls_row_widgets(self) -> tuple[QWidget, ...]:
        return (
            self._play_pause_btn,
            self._prev_seg_btn,
            self._back_5s_btn,
            self._fwd_5s_btn,
            self._next_seg_btn,
            self._time_label,
            self._subtitle_toggle_btn,
            self._speed_combo,
            self._mute_btn,
            self._volume_slider,
        )

    @property
    def subtitles_enabled(self) -> bool:
        return self._subtitles_enabled

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        root.setContentsMargins(0, 14, 0, 6)
        root.setSpacing(2)

        # ---- Top Full-Width Bilibili Hover-Expanding Progress Track ----
        self._timeline_slider = _ImmersiveSeekBar(theme=self._theme, parent=self)
        self._timeline_slider.setAccessibleName("视频播放进度条")
        self._timeline_slider.setToolTip("拖动或点击精准跳转播放位置")
        root.addWidget(self._timeline_slider, 0)

        # ---- Bottom Controls Row (progressively adapts down to 320px viewport width) ----
        row = QHBoxLayout()
        row.setContentsMargins(8, 0, 8, 0)
        row.setSpacing(2)

        self._play_pause_btn = QPushButton(self)
        self._play_pause_btn.setObjectName("ImmersiveIconButton")
        self._play_pause_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._play_pause_btn.setMinimumSize(32, 32)
        self._play_pause_btn.setIconSize(QSize(16, 16))
        self._play_pause_btn.setAccessibleName("播放或暂停")
        self._play_pause_btn.setToolTip("播放 / 暂停 (Space)")
        row.addWidget(self._play_pause_btn, 0)

        self._prev_seg_btn = self._make_action_btn("上一句", "上一句字幕", "跳转到上一句字幕 (↑)")
        self._back_5s_btn = self._make_action_btn("-5s", "后退 5 秒", "后退 5 秒 (←)")
        self._fwd_5s_btn = self._make_action_btn("+5s", "前进 5 秒", "前进 5 秒 (→)")
        self._next_seg_btn = self._make_action_btn("下一句", "下一句字幕", "跳转到下一句字幕 (↓)")
        for btn in (self._prev_seg_btn, self._back_5s_btn, self._fwd_5s_btn, self._next_seg_btn):
            row.addWidget(btn, 0)

        self._time_label = QLabel("00:00:00 / 00:00:00", self)
        self._time_label.setObjectName("ImmersiveTimeLabel")
        self._time_label.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._time_label.setAccessibleName("当前播放进度与总时长")
        row.addWidget(self._time_label, 0)

        row.addStretch(1)

        self._subtitle_toggle_btn = QPushButton("字幕", self)
        self._subtitle_toggle_btn.setObjectName("ImmersiveSubtitleToggle")
        self._subtitle_toggle_btn.setCheckable(True)
        self._subtitle_toggle_btn.setChecked(True)
        self._subtitle_toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._subtitle_toggle_btn.setMinimumSize(40, 32)
        self._subtitle_toggle_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._subtitle_toggle_btn.setAccessibleName("开关画面国标字幕")
        self._subtitle_toggle_btn.setToolTip("开启或关闭视频画面上的国标实时字幕显示")
        row.addWidget(self._subtitle_toggle_btn, 0)

        self._speed_combo = _ImmersiveSpeedCombo(self)
        self._speed_combo.setObjectName("ImmersiveSpeedCombo")
        self._speed_combo.setFixedSize(58, 32)
        self._speed_combo.setCursor(Qt.CursorShape.PointingHandCursor)
        self._speed_combo.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._speed_combo.setAccessibleName("播放倍速")
        self._speed_combo.setToolTip("切换视频播放倍速 ([ / ])")
        for speed in SPEED_PRESETS:
            self._speed_combo.addItem(f"{speed:g}x", speed)
        idx_1x = self._speed_combo.findData(1.0)
        if idx_1x >= 0:
            self._speed_combo.setCurrentIndex(idx_1x)
        row.addWidget(self._speed_combo, 0)

        self._mute_btn = QPushButton("音", self)
        self._mute_btn.setObjectName("ImmersiveActionButton")
        self._mute_btn.setCheckable(True)
        self._mute_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._mute_btn.setMinimumSize(32, 32)
        self._mute_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._mute_btn.setAccessibleName("静音开关")
        self._mute_btn.setToolTip("静音 / 取消静音")
        row.addWidget(self._mute_btn, 0)

        self._volume_slider = QSlider(Qt.Orientation.Horizontal, self)
        self._volume_slider.setObjectName("ImmersiveVolumeSlider")
        self._volume_slider.setRange(0, 100)
        self._volume_slider.setValue(100)
        self._volume_slider.setFixedWidth(54)
        self._volume_slider.setMinimumHeight(32)
        self._volume_slider.setCursor(Qt.CursorShape.PointingHandCursor)
        self._volume_slider.setAccessibleName("音量调节")
        self._volume_slider.setToolTip("调节视频播放音量 (0–100%)")
        row.addWidget(self._volume_slider, 0)

        root.addLayout(row)

    def _make_action_btn(self, label: str, accessible_name: str, tooltip: str) -> QPushButton:
        btn = QPushButton(label, self)
        btn.setObjectName("ImmersiveActionButton")
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setMinimumSize(32, 32)
        btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        btn.setAccessibleName(accessible_name)
        btn.setToolTip(tooltip)
        return btn

    def _wire_signals(self) -> None:
        self._play_pause_btn.clicked.connect(self._on_play_pause_clicked)
        self._prev_seg_btn.clicked.connect(self._on_prev_clicked)
        self._next_seg_btn.clicked.connect(self._on_next_clicked)
        self._back_5s_btn.clicked.connect(lambda: self._emit_step(-5_000))
        self._fwd_5s_btn.clicked.connect(lambda: self._emit_step(5_000))

        self._timeline_slider.seek_requested.connect(self._on_direct_seek)
        self._timeline_slider.sliderPressed.connect(self._on_scrub_start)
        self._timeline_slider.sliderMoved.connect(self._on_scrub_moved)
        self._timeline_slider.sliderReleased.connect(self._on_scrub_released)
        self._timeline_slider.hover_state_changed.connect(self._on_seek_hover_changed)

        self._subtitle_toggle_btn.toggled.connect(self._on_subtitle_toggled)
        self._speed_combo.currentIndexChanged.connect(self._on_speed_combo_changed)
        self._mute_btn.toggled.connect(self._on_mute_toggled)
        self._volume_slider.valueChanged.connect(self._on_volume_changed)
        self._theme.theme_changed.connect(self._on_theme_changed)

        popup_view = self._speed_combo.view()
        if popup_view is not None:
            popup_target = popup_view.window() or popup_view
            popup_target.installEventFilter(self)
            self._speed_popup_watch = popup_target

    def _apply_qss(self) -> None:
        self.setStyleSheet(_compile_immersive_bar_qss(self._theme))

    def _refresh_icons(self) -> None:
        icon_name = "pause" if self._is_playing else "play"
        # Use SVG 1.1 valid `rgb(...)` (QSvgRenderer drops CSS3 `rgba(...)` stroke attributes!).
        icon = make_tinted_icon(icon_name, "rgb(255, 255, 255)")
        self._play_pause_btn.setIcon(icon)

    def _on_theme_changed(self, _resolved: str) -> None:
        if self._is_shutdown:
            return
        self._apply_qss()
        self._refresh_icons()
        self._timeline_slider.update()
        self.update()

    def _format_time_display(self, pos_ms: int, dur_ms: int, *, mode: str | None = None) -> str:
        active_mode = self._time_mode if mode is None else mode
        if active_mode == "pos_only":
            if max(pos_ms, dur_ms) < 3_600_000:
                return format_duration_compact(pos_ms)
            return format_time_hms(pos_ms)
        if active_mode == "compact":
            if max(pos_ms, dur_ms) < 3_600_000:
                return f"{format_duration_compact(pos_ms)}/{format_duration_compact(dur_ms)}"
            return f"{format_time_hms(pos_ms)}/{format_time_hms(dur_ms)}"
        return f"{format_time_hms(pos_ms)} / {format_time_hms(dur_ms)}"

    @staticmethod
    def _widget_req_width(widget: QWidget) -> int:
        return max(widget.minimumWidth(), widget.sizeHint().width())

    def _measure_time_width(self, mode: str) -> int:
        pos = int(self._timeline_slider.value()) if self._is_scrubbing else self._position_ms
        sample = self._format_time_display(pos, self._duration_ms, mode=mode)
        self._time_label.ensurePolished()
        fm = QFontMetrics(self._time_label.font())
        # Add 6px safety margin for label QSS padding (2px left + 2px right + rounding).
        return fm.horizontalAdvance(sample) + 6

    def _apply_responsive_layout(self, width: int) -> None:
        """Progressively hide secondary controls using pure widget width math (no transient layout spikes)."""
        w = max(0, int(width))
        if w <= 0 or self._applying_responsive:
            return
        self._applying_responsive = True
        try:
            # Horizontal margins (8+8) + spacing (2px per gap) + small 4px safety buffer.
            row_margins = 16
            gap = 2

            play_w = self._widget_req_width(self._play_pause_btn)
            prev_w = self._widget_req_width(self._prev_seg_btn)
            back_w = self._widget_req_width(self._back_5s_btn)
            fwd_w = self._widget_req_width(self._fwd_5s_btn)
            next_w = self._widget_req_width(self._next_seg_btn)
            sub_w = self._widget_req_width(self._subtitle_toggle_btn)
            speed_w = self._widget_req_width(self._speed_combo)
            mute_w = self._widget_req_width(self._mute_btn)
            vol_w = self._widget_req_width(self._volume_slider)

            show_steps = True
            show_vol = True
            show_prev_next = True
            time_mode = "full"

            def _needed() -> int:
                widths = [play_w, self._measure_time_width(time_mode), sub_w, speed_w, mute_w]
                if show_prev_next:
                    widths.extend((prev_w, next_w))
                if show_steps:
                    widths.extend((back_w, fwd_w))
                if show_vol:
                    widths.append(vol_w)
                # +1 gap accounts for the stretch item between left and right groups.
                return row_margins + sum(widths) + gap * len(widths) + 4

            if _needed() > w:
                show_steps = False
            if _needed() > w:
                show_vol = False
            if _needed() > w:
                show_prev_next = False
            if _needed() > w:
                time_mode = "compact"
            if _needed() > w:
                time_mode = "pos_only"

            self._back_5s_btn.setVisible(show_steps)
            self._fwd_5s_btn.setVisible(show_steps)
            self._volume_slider.setVisible(show_vol)
            self._prev_seg_btn.setVisible(show_prev_next)
            self._next_seg_btn.setVisible(show_prev_next)
            if time_mode != self._time_mode:
                self._time_mode = time_mode
                pos = int(self._timeline_slider.value()) if self._is_scrubbing else self._position_ms
                self._time_label.setText(self._format_time_display(pos, self._duration_ms))
        finally:
            self._applying_responsive = False

    # ------------------------------------------------------------------
    # Playback & Subtitle Controls Sync
    # ------------------------------------------------------------------

    def update_playback(self, snapshot: PlaybackSnapshot) -> None:
        if self._is_shutdown:
            return
        prev_playing = self._is_playing
        self._is_playing = snapshot.state == PlaybackState.PLAYING
        if self._is_playing != prev_playing:
            self._refresh_icons()

        self._duration_ms = max(0, int(snapshot.duration_ms))
        self._position_ms = max(0, int(snapshot.position_ms))
        if not self._is_scrubbing:
            self._timeline_slider.blockSignals(True)
            self._timeline_slider.setMaximum(self._duration_ms)
            self._timeline_slider.setValue(min(self._position_ms, self._duration_ms) if self._duration_ms > 0 else 0)
            self._timeline_slider.blockSignals(False)
            prev_text = self._time_label.text()
            next_text = self._format_time_display(self._position_ms, self._duration_ms)
            self._time_label.setText(next_text)
            if len(next_text) != len(prev_text) and self.width() > 0:
                self._apply_responsive_layout(self.width())

        # Sync speed dropdown
        best_idx = -1
        for i in range(self._speed_combo.count()):
            val = self._speed_combo.itemData(i)
            if isinstance(val, int | float) and abs(float(val) - snapshot.speed) < 0.01:
                best_idx = i
                break
        if best_idx >= 0 and best_idx != self._speed_combo.currentIndex():
            self._speed_combo.blockSignals(True)
            self._speed_combo.setCurrentIndex(best_idx)
            self._speed_combo.blockSignals(False)

        # Sync mute & volume
        self._is_muted = bool(snapshot.muted)
        self._mute_btn.blockSignals(True)
        self._mute_btn.setChecked(self._is_muted)
        self._mute_btn.setText("静" if self._is_muted else "音")
        self._mute_btn.blockSignals(False)

        vol = max(0, min(100, int(round(snapshot.volume))))
        if vol != self._volume_slider.value():
            self._volume_slider.blockSignals(True)
            self._volume_slider.setValue(vol)
            self._volume_slider.blockSignals(False)

        if self._is_playing and not prev_playing:
            self._restart_auto_hide_timer()
        elif not self._is_playing:
            self._auto_hide_timer.stop()
            self._set_controls_visible(True)

    def set_subtitles_enabled(self, enabled: bool, *, emit_signal: bool = False) -> None:
        flag = bool(enabled)
        self._subtitles_enabled = flag
        self._subtitle_toggle_btn.blockSignals(True)
        self._subtitle_toggle_btn.setChecked(flag)
        self._subtitle_toggle_btn.blockSignals(False)
        if emit_signal:
            self.subtitles_toggled.emit(flag)

    # ------------------------------------------------------------------
    # Bilibili Auto-Hide & Native Pointer Activity Wakeup
    # ------------------------------------------------------------------

    def notify_pointer_activity(self, *, hover: bool = True) -> None:
        """Wake controls on mouse movement over the video viewport (including native `mpv` HWND)."""
        if self._is_shutdown:
            return
        if not self._can_display_over_host():
            self._hide_overlay_widget()
            return
        if hover:
            self._set_controls_visible(True)
            if self._is_playing:
                self._restart_auto_hide_timer()
        elif self._is_playing and not self._should_stay_visible():
            self._auto_hide_timer.start(AUTO_HIDE_LEAVE_MS)

    def wake_controls(self) -> None:
        """Explicitly show controls (e.g. after keyboard seek/pause) and reset idle hide timer."""
        self.notify_pointer_activity(hover=True)

    def _should_stay_visible(self) -> bool:
        if not self._is_playing:
            return True
        if self._pointer_over_bar or self._is_scrubbing:
            return True
        popup_view = self._speed_combo.view()
        if popup_view is not None and popup_view.isVisible():
            return True
        return False

    def _restart_auto_hide_timer(self) -> None:
        if self._is_shutdown:
            return
        if not self._is_playing or self._should_stay_visible():
            self._auto_hide_timer.stop()
            return
        self._auto_hide_timer.start(AUTO_HIDE_IDLE_MS)

    def _on_auto_hide_timeout(self) -> None:
        if self._is_shutdown or self._should_stay_visible():
            return
        self._set_controls_visible(False)

    def _set_controls_visible(self, visible: bool) -> None:
        if self._is_shutdown:
            return
        target = bool(visible)
        changed = target != self._controls_visible
        self._controls_visible = target
        if target and self._can_display_over_host():
            self.sync_geometry()
            if not self.isVisible():
                self.show()
            if not self._use_floating:
                self.raise_()
        else:
            if self.isVisible():
                self.hide()
        if changed and not self._suppress_emit:
            self.controls_visibility_changed.emit(self._controls_visible)

    def _hide_overlay_widget(self) -> None:
        self._auto_hide_timer.stop()
        if self.isVisible():
            self.hide()

    # ------------------------------------------------------------------
    # Host Geometry Sync (Floating Tool Owner vs Offscreen Embedded Child)
    # ------------------------------------------------------------------

    def _can_display_over_host(self) -> bool:
        if self._is_shutdown or not shiboken6.isValid(self._host_surface):
            return False
        if not self._host_surface.isVisible():
            return False
        if self._host_surface.width() < 120 or self._host_surface.height() < IMMERSIVE_BAR_HEIGHT + 16:
            return False
        if self._use_floating:
            top = self._host_surface.window()
            if top is None or not top.isVisible() or top.isMinimized():
                return False
        return True

    def _ensure_floating_owner(self) -> None:
        if self._is_shutdown or not self._use_floating or not shiboken6.isValid(self._host_surface):
            return
        top = self._host_surface.window()
        if top is None or top is self._bound_top_window:
            return
        was_visible = self.isVisible()
        self._bound_top_window = top
        self.setParent(top, self._floating_window_flags())
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        if was_visible and self._controls_visible and self._can_display_over_host():
            self.show()

    def _refresh_ancestor_watchers(self) -> None:
        if self._is_shutdown or not shiboken6.isValid(self._host_surface):
            return
        chain: list[QWidget] = []
        cur = self._host_surface.parentWidget()
        while cur is not None:
            chain.append(cur)
            if cur.isWindow():
                break
            cur = cur.parentWidget()
        existing = [w for w in self._watched_ancestors if shiboken6.isValid(w)]
        if existing == chain:
            self._watched_ancestors = existing
            self._ensure_floating_owner()
            return
        for old in existing:
            old.removeEventFilter(self)
        for ancestor in chain:
            ancestor.installEventFilter(self)
        self._watched_ancestors = chain
        self._ensure_floating_owner()

    def _schedule_sync(self) -> None:
        if self._is_shutdown or self._sync_scheduled:
            return
        self._sync_scheduled = True
        QTimer.singleShot(0, self._run_scheduled_sync)

    def _run_scheduled_sync(self) -> None:
        self._sync_scheduled = False
        if not self._is_shutdown and shiboken6.isValid(self):
            self.sync_geometry()

    def sync_geometry(self) -> None:
        """Align the overlay bar flush to the bottom edge of `host_surface` with zero width overflow."""
        if self._is_shutdown or not shiboken6.isValid(self._host_surface):
            return
        self._ensure_floating_owner()
        if not self._can_display_over_host():
            self._hide_overlay_widget()
            return
        host_w = self._host_surface.width()
        host_h = self._host_surface.height()
        bar_h = min(IMMERSIVE_BAR_HEIGHT, host_h)
        # Adapt responsive visibility BEFORE sizing so top-level Qt.Tool is never clamped wider than host_w!
        self._apply_responsive_layout(host_w)
        if self._use_floating:
            origin = self._host_surface.mapToGlobal(QPoint(0, host_h - bar_h))
            target_rect = QRect(origin.x(), origin.y(), host_w, bar_h)
        else:
            target_rect = QRect(0, host_h - bar_h, host_w, bar_h)
        if self.geometry() != target_rect:
            self.setGeometry(target_rect)
        if self._controls_visible:
            if not self.isVisible():
                self.show()
            if not self._use_floating:
                self.raise_()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        if not self._is_shutdown:
            self._apply_responsive_layout(self.width())

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if self._is_shutdown:
            return False
        ev_type = event.type()
        if watched is self._speed_popup_watch:
            if ev_type == QEvent.Type.Hide and self._is_playing and not self._should_stay_visible():
                self._restart_auto_hide_timer()
            return super().eventFilter(watched, event)

        if watched is self._host_surface:
            if ev_type in (QEvent.Type.Move, QEvent.Type.Resize, QEvent.Type.Show):
                self._refresh_ancestor_watchers()
                self.sync_geometry()
                self._schedule_sync()
            elif ev_type == QEvent.Type.ParentChange:
                self._refresh_ancestor_watchers()
                self._schedule_sync()
            elif ev_type == QEvent.Type.Hide:
                self._hide_overlay_widget()
            elif ev_type in (QEvent.Type.MouseMove, QEvent.Type.Enter):
                self.notify_pointer_activity(hover=True)
            elif ev_type == QEvent.Type.Leave:
                self.notify_pointer_activity(hover=False)
        elif watched in self._watched_ancestors:
            if ev_type == QEvent.Type.ParentChange:
                self._refresh_ancestor_watchers()
                self._schedule_sync()
            elif ev_type in (QEvent.Type.Move, QEvent.Type.Resize, QEvent.Type.Show):
                self.sync_geometry()
                self._schedule_sync()
            elif ev_type in (QEvent.Type.Hide, QEvent.Type.Close):
                self._hide_overlay_widget()
            elif ev_type in (QEvent.Type.WindowStateChange, QEvent.Type.LayoutRequest):
                self._schedule_sync()
        return super().eventFilter(watched, event)

    def enterEvent(self, event: QEnterEvent) -> None:
        self._pointer_over_bar = True
        self._auto_hide_timer.stop()
        super().enterEvent(event)

    def leaveEvent(self, event: QEvent) -> None:
        self._pointer_over_bar = False
        if self._is_playing:
            self._restart_auto_hide_timer()
        super().leaveEvent(event)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self.update()

    def hideEvent(self, event: QHideEvent) -> None:
        super().hideEvent(event)

    def paintEvent(self, event: QPaintEvent) -> None:
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w = float(self.width())
        h = float(self.height())
        r = min(12.0, w / 2.0, h / 2.0)
        clip_path = QPainterPath()
        clip_path.moveTo(0.0, 0.0)
        clip_path.lineTo(w, 0.0)
        clip_path.lineTo(w, h - r)
        clip_path.quadTo(w, h, w - r, h)
        clip_path.lineTo(r, h)
        clip_path.quadTo(0.0, h, 0.0, h - r)
        clip_path.closeSubpath()
        grad = QLinearGradient(0.0, 0.0, 0.0, h)
        grad.setColorAt(0.0, QColor(0, 0, 0, 0))
        grad.setColorAt(0.32, QColor(12, 16, 24, 138))
        grad.setColorAt(1.0, QColor(12, 16, 24, 224))
        painter.fillPath(clip_path, grad)
        painter.end()

    # ------------------------------------------------------------------
    # Internal Action Handlers
    # ------------------------------------------------------------------

    def _on_play_pause_clicked(self) -> None:
        self.wake_controls()
        self.play_pause_clicked.emit()

    def _on_prev_clicked(self) -> None:
        self.wake_controls()
        self.prev_segment_clicked.emit()

    def _on_next_clicked(self) -> None:
        self.wake_controls()
        self.next_segment_clicked.emit()

    def _emit_step(self, delta_ms: int) -> None:
        self.wake_controls()
        self.step_ms_clicked.emit(delta_ms)

    def _on_direct_seek(self, ms: int) -> None:
        self.wake_controls()
        self._position_ms = int(ms)
        self._time_label.setText(self._format_time_display(self._position_ms, self._duration_ms))
        self.seek_ms_requested.emit(self._position_ms)

    def _on_scrub_start(self) -> None:
        self._is_scrubbing = True
        self._auto_hide_timer.stop()

    def _on_scrub_moved(self, value: int) -> None:
        self._time_label.setText(self._format_time_display(int(value), self._duration_ms))

    def _on_scrub_released(self) -> None:
        self._is_scrubbing = False
        self._restart_auto_hide_timer()

    def _on_seek_hover_changed(self, hovered: bool) -> None:
        if hovered:
            self._auto_hide_timer.stop()
        elif not self._pointer_over_bar and self._is_playing:
            self._restart_auto_hide_timer()

    def _on_subtitle_toggled(self, checked: bool) -> None:
        self._subtitles_enabled = bool(checked)
        self.wake_controls()
        self.subtitles_toggled.emit(self._subtitles_enabled)

    def _on_speed_combo_changed(self, index: int) -> None:
        val = self._speed_combo.itemData(index)
        if isinstance(val, int | float):
            self.wake_controls()
            self.speed_changed.emit(float(val))

    def _on_mute_toggled(self, checked: bool) -> None:
        self._is_muted = bool(checked)
        self._mute_btn.setText("静" if self._is_muted else "音")
        self.wake_controls()
        self.mute_toggled.emit(self._is_muted)

    def _on_volume_changed(self, value: int) -> None:
        self.wake_controls()
        self.volume_changed.emit(int(value))

    def shutdown(self) -> None:
        """Detach event filters, stop timers, disconnect theme signals, and close overlay permanently."""
        if self._is_shutdown:
            return
        self._is_shutdown = True
        self._auto_hide_timer.stop()
        with contextlib.suppress(RuntimeError, TypeError):
            self._theme.theme_changed.disconnect(self._on_theme_changed)
        if shiboken6.isValid(self._host_surface):
            self._host_surface.removeEventFilter(self)
        for ancestor in self._watched_ancestors:
            if shiboken6.isValid(ancestor):
                ancestor.removeEventFilter(self)
        self._watched_ancestors.clear()
        if self._speed_popup_watch is not None and shiboken6.isValid(self._speed_popup_watch):
            self._speed_popup_watch.removeEventFilter(self)
        self._speed_popup_watch = None
        self._suppress_emit = True
        self.hide()
        self.close()


__all__ = [
    "AUTO_HIDE_IDLE_MS",
    "AUTO_HIDE_LEAVE_MS",
    "IMMERSIVE_BAR_HEIGHT",
    "BilibiliImmersiveBar",
]
