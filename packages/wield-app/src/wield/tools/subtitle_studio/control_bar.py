"""Bottom Control / Command Bar plugging into `MainDockWindow`'s per-module `bottom_bar` slot."""

from __future__ import annotations

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QAction, QMouseEvent, QResizeEvent
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QSizePolicy,
    QSlider,
    QStyle,
    QStyleOptionSlider,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from wield.sdk.media_types import PlaybackSnapshot, PlaybackState
from wield.tools.subtitle_studio.controller import (
    SPEED_PRESETS,
    AsrStateSnapshot,
    DependencyReadiness,
    format_missing_asr_dependency_zh,
    format_time_hms,
)
from wield.ui_kit.theme import WieldTheme
from wield.ui_kit.widgets import WieldIconButton, repolish_widget

CONTROL_BAR_HEIGHT = 84

_COMPACT_ASR_LABEL_BY_ID: dict[str, str] = {
    "firered-asr2-ctc-int8": "FireRed2-CTC",
    "firered-asr2-aed-int8": "FireRed2-AED",
    "funasr-nano-int8": "Fun-ASR-Nano",
    "qwen3-asr-0.6b-int8": "Qwen3-ASR",
    "qwen3-asr-1.7b-hf": "Qwen3-1.7B",
    "sensevoice-small-int8": "SenseVoice",
    "paraformer-zh-int8": "Paraformer",
    "whisper-large-v3-turbo-int8": "Whisper",
}

_COMPACT_ASR_LABEL_BY_PREFIX: tuple[tuple[str, str], ...] = (
    ("fireredasr2-ctc", "FireRed2-CTC"),
    ("fireredasr2-aed", "FireRed2-AED"),
    ("fun-asr-nano", "Fun-ASR-Nano"),
    ("qwen3-asr-1.7b", "Qwen3-1.7B"),
    ("qwen3-asr 1.7b", "Qwen3-1.7B"),
    ("qwen3-asr", "Qwen3-ASR"),
    ("sensevoice", "SenseVoice"),
    ("paraformer", "Paraformer"),
    ("whisper", "Whisper"),
)


def compact_asr_model_label(display_name: str, *, model_id: str = "") -> str:
    """Return a concise bottom-bar display label for `display_name` (full name stays in tooltip)."""
    cleaned_id = model_id.strip().lower()
    if cleaned_id in _COMPACT_ASR_LABEL_BY_ID:
        return _COMPACT_ASR_LABEL_BY_ID[cleaned_id]
    cleaned = display_name.strip()
    lower = cleaned.lower()
    for prefix, compact in _COMPACT_ASR_LABEL_BY_PREFIX:
        if lower.startswith(prefix):
            return compact
    return cleaned


class _ElidedLabel(QLabel):
    """Single-line label that shrinks cleanly to 0px and right-elides text without pushing siblings."""

    def __init__(self, text: str = "", *, max_width: int = 120, parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self._full_text = text
        self.setMinimumWidth(0)
        self.setMaximumWidth(max_width)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)

    def full_text(self) -> str:
        return self._full_text

    def set_full_text(self, text: str) -> None:
        self._full_text = text
        self._update_elided_text()
        self.updateGeometry()

    def setText(self, text: str) -> None:
        self.set_full_text(text)

    def minimumSizeHint(self) -> QSize:
        return QSize(0, super().minimumSizeHint().height())

    def sizeHint(self) -> QSize:
        base = super().sizeHint()
        if not self._full_text:
            return QSize(0, base.height())
        margins = self.contentsMargins()
        text_w = self.fontMetrics().horizontalAdvance(self._full_text)
        preferred_w = min(self.maximumWidth(), text_w + margins.left() + margins.right() + 12)
        return QSize(max(0, preferred_w), base.height())

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._update_elided_text()

    def _update_elided_text(self) -> None:
        if not self._full_text:
            super().setText("")
            return
        if self.width() <= 0:
            super().setText(self._full_text)
            return
        avail = max(0, self.contentsRect().width())
        if avail <= 4:
            super().setText("")
            return
        elided = self.fontMetrics().elidedText(self._full_text, Qt.TextElideMode.ElideRight, avail)
        super().setText(elided)


class _ClickableTimelineSlider(QSlider):
    """Horizontal timeline slider supporting direct click-to-seek anywhere along the groove."""

    seek_requested = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(Qt.Orientation.Horizontal, parent)
        self.setObjectName("SubtitleTimelineSlider")
        self.setMinimum(0)
        self.setMaximum(0)
        self.setSingleStep(1_000)
        self.setPageStep(5_000)
        self.setMinimumHeight(24)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self.maximum() > self.minimum():
            opt = QStyleOptionSlider()
            self.initStyleOption(opt)
            groove = self.style().subControlRect(
                QStyle.ComplexControl.CC_Slider,
                opt,
                QStyle.SubControl.SC_SliderGroove,
                self,
            )
            if groove.width() > 0:
                click_x = int(event.position().x())
                ratio = max(0.0, min(1.0, (click_x - groove.x()) / float(groove.width())))
                val = int(round(self.minimum() + ratio * (self.maximum() - self.minimum())))
                self.setValue(val)
                self.seek_requested.emit(val)
                event.accept()
                return
        super().mousePressEvent(event)


class SubtitleControlBar(QFrame):
    """Per-module bottom playback & AI transcription command bar (`>=32x32` accessible hit targets)."""

    play_pause_clicked = Signal()
    prev_segment_clicked = Signal()
    next_segment_clicked = Signal()
    step_ms_clicked = Signal(int)
    seek_ms_requested = Signal(int)
    speed_changed = Signal(float)
    volume_changed = Signal(int)
    mute_toggled = Signal(bool)
    transcribe_clicked = Signal()
    cancel_transcribe_clicked = Signal()
    export_srt_requested = Signal()
    export_txt_requested = Signal(bool)  # include_timestamps
    open_module_requested = Signal(str)

    def __init__(
        self,
        *,
        theme: WieldTheme,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("SubtitleControlBar")
        self.setFixedHeight(CONTROL_BAR_HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        self._theme = theme
        self._is_playing = False
        self._is_muted = False
        self._is_transcribing = False
        self._is_scrubbing = False
        self._duration_ms = 0

        self._build_ui()
        self._wire_signals()

    @property
    def play_pause_button(self) -> WieldIconButton:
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
    def speed_combo(self) -> QComboBox:
        return self._speed_combo

    @property
    def mute_button(self) -> QPushButton:
        return self._mute_btn

    @property
    def volume_slider(self) -> QSlider:
        return self._volume_slider

    @property
    def transcribe_button(self) -> QPushButton:
        return self._transcribe_btn

    @property
    def missing_deps_button(self) -> QPushButton:
        return self._missing_deps_btn

    @property
    def asr_model_label(self) -> _ElidedLabel:
        return self._asr_model_label

    @property
    def export_button(self) -> QToolButton:
        return self._export_btn

    @property
    def row2_widgets(self) -> tuple[QWidget, ...]:
        """Return ordered widgets placed on bottom control bar row 2 (useful for geometry checks)."""
        return self._row2_widgets

    def _make_transport_btn(self, text: str, accessible_name: str, tooltip: str) -> QPushButton:
        btn = QPushButton(text, self)
        btn.setObjectName("SubtitleTransportButton")
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        btn.setMinimumSize(32, 32)
        btn.setAccessibleName(accessible_name)
        btn.setAccessibleDescription(tooltip)
        btn.setToolTip(tooltip)
        return btn

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 6, 12, 10)
        outer.setSpacing(6)

        # ---- Row 1: Seekable Timeline Slider + Monospace `00:00:00 / 00:00:00` ----
        row1 = QHBoxLayout()
        row1.setContentsMargins(0, 0, 0, 0)
        row1.setSpacing(10)

        self._timeline_slider = _ClickableTimelineSlider(self)
        self._timeline_slider.setAccessibleName("播放进度条")
        self._timeline_slider.setToolTip("拖拽或点击跳转到指定时间位置")
        row1.addWidget(self._timeline_slider, 1)

        self._time_label = QLabel("00:00:00 / 00:00:00", self)
        self._time_label.setObjectName("WieldMonoText")
        self._time_label.setAccessibleName("当前播放时间与总时长")
        self._time_label.setMinimumWidth(140)
        self._time_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        row1.addWidget(self._time_label, 0)

        outer.addLayout(row1)

        # ---- Row 2: Transport, Speed, Volume, Primary AI CTA & Export ----
        row2 = QHBoxLayout()
        row2.setContentsMargins(0, 0, 0, 0)
        row2.setSpacing(3)

        self._prev_seg_btn = self._make_transport_btn("上一句", "上一句字幕", "跳转到上一句字幕 (↑)")
        self._prev_seg_btn.setFixedWidth(48)
        self._back_5s_btn = self._make_transport_btn("-5s", "快退 5 秒", "快退 5 秒 (←)")
        self._back_5s_btn.setFixedWidth(36)
        self._play_pause_btn = WieldIconButton(
            "play",
            theme=self._theme,
            accessible_name="播放 / 暂停",
            tooltip="播放 / 暂停 (Space)",
            icon_size=16,
            min_hit_size=32,
            parent=self,
        )
        self._play_pause_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._fwd_5s_btn = self._make_transport_btn("+5s", "快进 5 秒", "快进 5 秒 (→)")
        self._fwd_5s_btn.setFixedWidth(36)
        self._next_seg_btn = self._make_transport_btn("下一句", "下一句字幕", "跳转到下一句字幕 (↓)")
        self._next_seg_btn.setFixedWidth(48)

        row2.addWidget(self._prev_seg_btn)
        row2.addWidget(self._back_5s_btn)
        row2.addWidget(self._play_pause_btn)
        row2.addWidget(self._fwd_5s_btn)
        row2.addWidget(self._next_seg_btn)

        # Playback speed selector (flat borderless trigger)
        self._speed_combo = QComboBox(self)
        self._speed_combo.setObjectName("SubtitleFlatComboBox")
        self._speed_combo.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._speed_combo.setMinimumSize(54, 32)
        self._speed_combo.setMaximumWidth(62)
        self._speed_combo.setAccessibleName("播放倍速")
        self._speed_combo.setToolTip("选择播放倍速 ([ 减速 / ] 加速)")
        for preset in SPEED_PRESETS:
            self._speed_combo.addItem(f"{preset:g}x", preset)
        default_idx = SPEED_PRESETS.index(1.0) if 1.0 in SPEED_PRESETS else 0
        self._speed_combo.setCurrentIndex(default_idx)
        row2.addWidget(self._speed_combo)

        # Mute toggle + Volume slider (0-100)
        self._mute_btn = self._make_transport_btn("音", "静音切换", "静音 / 取消静音")
        self._mute_btn.setCheckable(True)
        self._mute_btn.setFixedWidth(32)
        row2.addWidget(self._mute_btn)

        self._volume_slider = QSlider(Qt.Orientation.Horizontal, self)
        self._volume_slider.setObjectName("SubtitleVolumeSlider")
        self._volume_slider.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._volume_slider.setRange(0, 100)
        self._volume_slider.setValue(100)
        self._volume_slider.setFixedWidth(40)
        self._volume_slider.setMinimumHeight(32)
        self._volume_slider.setAccessibleName("播放音量")
        self._volume_slider.setToolTip("调节播放音量 (0-100)")
        row2.addWidget(self._volume_slider)

        row2.addStretch(1)

        # Quiet borderless active ASR model readout (elides gracefully down to 0px, never overlaps buttons)
        self._asr_model_label = _ElidedLabel("", max_width=120, parent=self)
        self._asr_model_label.setObjectName("SubtitleAsrModelLabel")
        self._asr_model_label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self._asr_model_label.setAccessibleName("当前离线 ASR 模型")
        self._asr_model_label.setVisible(False)
        row2.addWidget(self._asr_model_label, 0, Qt.AlignmentFlag.AlignVCenter)

        # Missing dependency guidance button (shown only if ffmpeg / ASR model / env missing)
        self._missing_deps_btn = QPushButton("装组件", self)
        self._missing_deps_btn.setObjectName("SubtitleWarnButton")
        self._missing_deps_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._missing_deps_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._missing_deps_btn.setMinimumSize(52, 32)
        self._missing_deps_btn.setAccessibleName("前往模型与组件中心安装识别依赖")
        self._missing_deps_btn.setToolTip("缺少 FFmpeg、VAD/ASR 模型或隔离环境，点击前往模型与组件中心下载")
        self._missing_deps_btn.setVisible(False)
        row2.addWidget(self._missing_deps_btn)

        # Primary CTA: Start / Cancel AI Subtitle Recognition
        self._transcribe_btn = QPushButton("开始 AI 字幕识别", self)
        self._transcribe_btn.setObjectName("SubtitlePrimaryCta")
        self._transcribe_btn.setProperty("transcribing", False)
        self._transcribe_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._transcribe_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._transcribe_btn.setMinimumSize(112, 32)
        self._transcribe_btn.setAccessibleName("开始 AI 字幕识别")
        self._transcribe_btn.setToolTip("调用本地 L1 网关离线识别当前录播普通话字幕并实时推送时间轴")
        row2.addWidget(self._transcribe_btn)

        # Export button menu (SRT / TXT)
        self._export_btn = QToolButton(self)
        self._export_btn.setObjectName("SubtitleExportButton")
        self._export_btn.setText("导出")
        self._export_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self._export_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._export_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._export_btn.setFixedSize(48, 32)
        self._export_btn.setAccessibleName("导出字幕")
        self._export_btn.setToolTip("将当前录播字幕导出为 SRT 或 TXT 文件")

        self._export_menu = QMenu(self._export_btn)
        self._action_export_srt = QAction("导出 SRT", self._export_menu)
        self._action_export_txt = QAction("导出 TXT", self._export_menu)
        self._action_export_txt_ts = QAction("导出 TXT（含时间戳）", self._export_menu)
        self._export_menu.addAction(self._action_export_srt)
        self._export_menu.addAction(self._action_export_txt)
        self._export_menu.addAction(self._action_export_txt_ts)
        self._export_btn.setMenu(self._export_menu)
        row2.addWidget(self._export_btn)

        self._row2_widgets: tuple[QWidget, ...] = (
            self._prev_seg_btn,
            self._back_5s_btn,
            self._play_pause_btn,
            self._fwd_5s_btn,
            self._next_seg_btn,
            self._speed_combo,
            self._mute_btn,
            self._volume_slider,
            self._asr_model_label,
            self._missing_deps_btn,
            self._transcribe_btn,
            self._export_btn,
        )

        outer.addLayout(row2)

    def _wire_signals(self) -> None:
        self._play_pause_btn.clicked.connect(self.play_pause_clicked.emit)
        self._prev_seg_btn.clicked.connect(self.prev_segment_clicked.emit)
        self._next_seg_btn.clicked.connect(self.next_segment_clicked.emit)
        self._back_5s_btn.clicked.connect(lambda: self.step_ms_clicked.emit(-5_000))
        self._fwd_5s_btn.clicked.connect(lambda: self.step_ms_clicked.emit(5_000))

        self._timeline_slider.sliderPressed.connect(self._on_slider_pressed)
        self._timeline_slider.sliderMoved.connect(self._on_slider_moved)
        self._timeline_slider.sliderReleased.connect(self._on_slider_released)
        self._timeline_slider.seek_requested.connect(self.seek_ms_requested.emit)

        self._speed_combo.currentIndexChanged.connect(self._on_speed_combo_changed)
        self._mute_btn.toggled.connect(self._on_mute_toggled)
        self._volume_slider.valueChanged.connect(self.volume_changed.emit)
        self._transcribe_btn.clicked.connect(self._on_transcribe_clicked)
        self._missing_deps_btn.clicked.connect(lambda: self.open_module_requested.emit("model_hub"))

        self._action_export_srt.triggered.connect(self.export_srt_requested.emit)
        self._action_export_txt.triggered.connect(lambda: self.export_txt_requested.emit(False))
        self._action_export_txt_ts.triggered.connect(lambda: self.export_txt_requested.emit(True))

    def _on_slider_pressed(self) -> None:
        self._is_scrubbing = True

    def _on_slider_moved(self, value: int) -> None:
        self._time_label.setText(f"{format_time_hms(value)} / {format_time_hms(self._duration_ms)}")

    def _on_slider_released(self) -> None:
        self._is_scrubbing = False
        self.seek_ms_requested.emit(self._timeline_slider.value())

    def _on_speed_combo_changed(self, index: int) -> None:
        val = self._speed_combo.itemData(index)
        if isinstance(val, int | float):
            self.speed_changed.emit(float(val))

    def _on_mute_toggled(self, checked: bool) -> None:
        self._is_muted = bool(checked)
        self._mute_btn.setText("静" if self._is_muted else "音")
        self._mute_btn.setAccessibleName("取消静音" if self._is_muted else "静音")
        self.mute_toggled.emit(self._is_muted)

    def _on_transcribe_clicked(self) -> None:
        if self._is_transcribing:
            self.cancel_transcribe_clicked.emit()
        else:
            self.transcribe_clicked.emit()

    def update_playback(self, snapshot: PlaybackSnapshot) -> None:
        """Synchronize transport icons, timeline slider, monospace readout, speed, and volume."""
        playing = snapshot.state == PlaybackState.PLAYING
        if playing != self._is_playing:
            self._is_playing = playing
            self._play_pause_btn.set_icon_name("pause" if playing else "play")
            self._play_pause_btn.setAccessibleName("暂停播放" if playing else "开始播放")

        self._duration_ms = max(0, int(snapshot.duration_ms))
        pos_ms = max(0, int(snapshot.position_ms))
        if not self._is_scrubbing:
            self._timeline_slider.blockSignals(True)
            self._timeline_slider.setMaximum(max(0, self._duration_ms))
            self._timeline_slider.setValue(min(pos_ms, self._duration_ms) if self._duration_ms > 0 else 0)
            self._timeline_slider.blockSignals(False)
            self._time_label.setText(f"{format_time_hms(pos_ms)} / {format_time_hms(self._duration_ms)}")

        # Speed sync
        for idx in range(self._speed_combo.count()):
            preset = self._speed_combo.itemData(idx)
            if isinstance(preset, int | float) and abs(float(preset) - snapshot.speed) < 1e-3:
                if self._speed_combo.currentIndex() != idx:
                    self._speed_combo.blockSignals(True)
                    self._speed_combo.setCurrentIndex(idx)
                    self._speed_combo.blockSignals(False)
                break

        # Mute & volume sync
        if snapshot.muted != self._is_muted:
            self._is_muted = snapshot.muted
            self._mute_btn.blockSignals(True)
            self._mute_btn.setChecked(snapshot.muted)
            self._mute_btn.setText("静" if snapshot.muted else "音")
            self._mute_btn.blockSignals(False)

        vol_clamped = max(0, min(100, int(round(snapshot.volume))))
        if self._volume_slider.value() != vol_clamped:
            self._volume_slider.blockSignals(True)
            self._volume_slider.setValue(vol_clamped)
            self._volume_slider.blockSignals(False)

    def update_asr_state(self, state: AsrStateSnapshot) -> None:
        """Toggle primary CTA between `开始 AI 字幕识别` and `取消识别`."""
        self._is_transcribing = bool(state.active)
        self._transcribe_btn.setText("取消识别" if self._is_transcribing else "开始 AI 字幕识别")
        self._transcribe_btn.setAccessibleName("取消当前 AI 字幕识别" if self._is_transcribing else "开始 AI 字幕识别")
        self._transcribe_btn.setProperty("transcribing", self._is_transcribing)
        repolish_widget(self._transcribe_btn)

    def set_readiness(
        self,
        readiness: DependencyReadiness,
        *,
        allow_injected_gateway: bool = False,
        active_model_label: str = "",
        active_engine_label: str = "",
        active_model_id: str = "",
    ) -> None:
        show_missing = (not allow_injected_gateway) and (not readiness.is_asr_ready)
        self._missing_deps_btn.setVisible(show_missing)
        if show_missing:
            if readiness.asr_readiness_hint:
                self._missing_deps_btn.setToolTip(readiness.asr_readiness_hint)
            else:
                missing_str = "、".join(format_missing_asr_dependency_zh(item) for item in readiness.missing_for_asr)
                self._missing_deps_btn.setToolTip(f"缺少识别依赖：{missing_str}；点击前往模型与组件中心安装")

        model_name = (readiness.active_asr_display_name or active_model_label).strip()
        engine_name = (readiness.active_asr_engine or active_engine_label).strip()
        model_id = (readiness.active_asr_model_id or active_model_id).strip()
        if model_name:
            compact = compact_asr_model_label(model_name, model_id=model_id)
            self._asr_model_label.set_full_text(compact)
            self._asr_model_label.setVisible(True)
            status_note = "已就绪" if readiness.is_asr_ready else "未就绪（可在模型中心下载）"
            tip_lines = [f"当前默认离线 ASR 模型：{model_name}"]
            if engine_name:
                tip_lines.append(f"引擎：{engine_name}")
            if model_id:
                tip_lines.append(f"标识：{model_id}")
            tip_lines.append(f"状态：{status_note}")
            self._asr_model_label.setToolTip("\n".join(tip_lines))
            self._asr_model_label.setAccessibleName(f"当前离线 ASR 模型：{model_name}")
            self._transcribe_btn.setToolTip(
                f"使用 {model_name}" + (f" ({engine_name})" if engine_name else "") + " 调用本地 L1 网关离线识别字幕"
            )
        else:
            self._asr_model_label.set_full_text("")
            self._asr_model_label.setVisible(False)


__all__ = [
    "CONTROL_BAR_HEIGHT",
    "SubtitleControlBar",
    "compact_asr_model_label",
]
