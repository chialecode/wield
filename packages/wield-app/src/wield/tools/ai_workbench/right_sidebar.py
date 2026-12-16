"""Collapsible right parameters sidebar for Wield's Native LLM Chat Workbench (`ai_workbench`).

Provides per-session generation parameter controls:
- Active provider endpoint summary card (with loopback / privacy-lock state)
- System Prompt multiline editor
- Linked Temperature slider + spinbox (`0.00` – `2.00`)
- Max Tokens (`0` = unlimited) and Context Turns (`0` = all history) spinboxes
- Streaming toggle and `恢复默认` reset action

Strictly zero `#RRGGBB` hex literals and zero `ctypes`/`winreg` imports.
"""

from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPaintEvent, QPen
from PySide6.QtWidgets import (
    QCheckBox,
    QDoubleSpinBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from wield.sdk.chat_types import ChatGenerationParams
from wield.tools.ai_workbench.controller import ProviderOption
from wield.ui_kit.theme import WieldTheme
from wield.ui_kit.tokens import MONO_FONT_FAMILY
from wield.ui_kit.widgets import repolish_widget


class _RightSpinBox(QSpinBox):
    """Borderless `QSpinBox` painting crisp theme-tinted up/down chevrons."""

    def __init__(self, *, theme: WieldTheme, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme

    def set_theme(self, theme: WieldTheme) -> None:
        self._theme = theme
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pen = QPen(QColor(self._theme.tokens.text_secondary), 1.4)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        cx = float(self.width() - 13)
        cy = float(self.height()) / 2.0
        up_path = QPainterPath(QPointF(cx - 3.2, cy - 2.6))
        up_path.lineTo(QPointF(cx, cy - 5.8))
        up_path.lineTo(QPointF(cx + 3.2, cy - 2.6))
        down_path = QPainterPath(QPointF(cx - 3.2, cy + 2.6))
        down_path.lineTo(QPointF(cx, cy + 5.8))
        down_path.lineTo(QPointF(cx + 3.2, cy + 2.6))
        painter.drawPath(up_path)
        painter.drawPath(down_path)
        painter.end()


class _RightDoubleSpinBox(QDoubleSpinBox):
    """Borderless `QDoubleSpinBox` painting crisp theme-tinted up/down chevrons."""

    def __init__(self, *, theme: WieldTheme, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme

    def set_theme(self, theme: WieldTheme) -> None:
        self._theme = theme
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pen = QPen(QColor(self._theme.tokens.text_secondary), 1.4)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        cx = float(self.width() - 13)
        cy = float(self.height()) / 2.0
        up_path = QPainterPath(QPointF(cx - 3.2, cy - 2.6))
        up_path.lineTo(QPointF(cx, cy - 5.8))
        up_path.lineTo(QPointF(cx + 3.2, cy - 2.6))
        down_path = QPainterPath(QPointF(cx - 3.2, cy + 2.6))
        down_path.lineTo(QPointF(cx, cy + 5.8))
        down_path.lineTo(QPointF(cx + 3.2, cy + 2.6))
        painter.drawPath(up_path)
        painter.drawPath(down_path)
        painter.end()


class _RightCheckBox(QCheckBox):
    """`QCheckBox` painting a clean rounded indicator strictly from `WieldTheme` tokens."""

    def __init__(self, text: str, *, theme: WieldTheme, parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self._theme = theme

    def set_theme(self, theme: WieldTheme) -> None:
        self._theme = theme
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        t = self._theme.tokens
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        size = 18.0
        y = (float(self.height()) - size) / 2.0
        box = QRectF(1.0, y, size, size)
        if self.isChecked():
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(t.accent_primary))
            painter.drawRoundedRect(box, 5.0, 5.0)
            check_pen = QPen(QColor(t.accent_text), 2.0)
            check_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            check_pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(check_pen)
            check = QPainterPath(QPointF(box.left() + 4.5, box.top() + 9.2))
            check.lineTo(QPointF(box.left() + 7.8, box.top() + 12.6))
            check.lineTo(QPointF(box.left() + 13.8, box.top() + 5.8))
            painter.drawPath(check)
        else:
            border_color = QColor(t.text_muted if self.isEnabled() else t.border_hairline)
            painter.setPen(QPen(border_color, 1.5))
            painter.setBrush(QColor(t.surface_elevated if self._theme.is_dark else t.surface_canvas))
            painter.drawRoundedRect(box.adjusted(0.75, 0.75, -0.75, -0.75), 4.5, 4.5)
        painter.end()


def _compile_right_sidebar_qss(theme: WieldTheme) -> str:
    t = theme.tokens
    return f"""
QWidget#AiWorkbenchRightSidebar {{
    background: transparent;
}}
QScrollArea#AiRightScroll {{
    background: transparent;
    border: none;
}}
QWidget#AiRightScrollContent {{
    background: transparent;
}}
QLabel#AiRightTitle {{
    font-size: 15px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
}}
QLabel#AiParamSectionLabel {{
    font-size: 12px;
    font-weight: 600;
    color: {t.text_secondary};
    background: transparent;
}}
QLabel#AiParamHintLabel {{
    font-size: 11px;
    color: {t.text_muted};
    background: transparent;
}}
QFrame#AiEndpointCard {{
    background-color: {t.surface_subtle};
    border: 1px solid {t.border_hairline};
    border-radius: 8px;
}}
QLabel#AiEndpointTitle {{
    font-size: 13px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
}}
QLabel#AiEndpointUrl {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 11px;
    color: {t.text_muted};
    background: transparent;
}}
QLabel#AiEndpointBadge {{
    font-size: 11px;
    font-weight: 600;
    color: {t.text_secondary};
    background-color: {t.surface_hover};
    border-radius: 5px;
    padding: 2px 7px;
}}
QLabel#AiEndpointBadge[endpointState="local"] {{
    color: {t.status_ok};
}}
QLabel#AiEndpointBadge[endpointState="blocked"] {{
    color: {t.status_offline_lock};
    background-color: {t.status_offline_lock_bg};
}}
QLabel#AiEndpointBadge[endpointState="empty"] {{
    color: {t.status_warn};
}}
QPlainTextEdit#AiSystemPromptEdit {{
    background-color: {t.surface_subtle};
    color: {t.text_primary};
    border: 1px solid {t.border_hairline};
    border-radius: 8px;
    padding: 6px 8px;
    font-size: 13px;
}}
QPlainTextEdit#AiSystemPromptEdit:focus {{
    border: 2px solid {t.accent_primary};
    outline: none;
}}
QDoubleSpinBox#AiTempSpin,
QSpinBox#AiMaxTokensSpin,
QSpinBox#AiContextTurnsSpin {{
    background-color: {t.surface_subtle};
    color: {t.text_primary};
    border: 1px solid {t.border_hairline};
    border-radius: 6px;
    padding: 4px 26px 4px 8px;
    font-family: {MONO_FONT_FAMILY};
    font-size: 12px;
}}
QDoubleSpinBox#AiTempSpin:focus,
QSpinBox#AiMaxTokensSpin:focus,
QSpinBox#AiContextTurnsSpin:focus {{
    border: 2px solid {t.accent_primary};
    outline: none;
}}
QDoubleSpinBox#AiTempSpin::up-button,
QDoubleSpinBox#AiTempSpin::down-button,
QSpinBox#AiMaxTokensSpin::up-button,
QSpinBox#AiMaxTokensSpin::down-button,
QSpinBox#AiContextTurnsSpin::up-button,
QSpinBox#AiContextTurnsSpin::down-button {{
    border: none;
    background: transparent;
    width: 22px;
}}
QDoubleSpinBox#AiTempSpin::up-arrow,
QDoubleSpinBox#AiTempSpin::down-arrow,
QSpinBox#AiMaxTokensSpin::up-arrow,
QSpinBox#AiMaxTokensSpin::down-arrow,
QSpinBox#AiContextTurnsSpin::up-arrow,
QSpinBox#AiContextTurnsSpin::down-arrow {{
    image: none;
    width: 0px;
    height: 0px;
}}
QCheckBox#AiStreamCheck {{
    color: {t.text_primary};
    font-size: 13px;
    spacing: 8px;
    background: transparent;
}}
QCheckBox#AiStreamCheck::indicator {{
    width: 18px;
    height: 18px;
    background: transparent;
    border: none;
}}
QCheckBox#AiStreamCheck:focus {{
    border: 2px solid {t.accent_primary};
    border-radius: 5px;
    outline: none;
}}
QPushButton#AiRightGhostBtn {{
    background: transparent;
    color: {t.text_secondary};
    border: none;
    border-radius: 7px;
    padding: 4px 10px;
    font-size: 12px;
    font-weight: 500;
}}
QPushButton#AiRightGhostBtn:hover {{
    background-color: {t.surface_hover};
    color: {t.text_primary};
}}
QPushButton#AiRightGhostBtn:focus {{
    border: 2px solid {t.accent_primary};
    outline: none;
}}
"""


class AiWorkbenchRightSidebar(QWidget):
    """Collapsible right drawer controlling System Prompt, Temperature, Max Tokens, and Context."""

    params_changed = Signal(object)  # ChatGenerationParams
    reset_defaults_requested = Signal()
    open_settings_requested = Signal()

    def __init__(self, *, theme: WieldTheme, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme
        self._syncing = False
        self._params = ChatGenerationParams()

        self.setObjectName("AiWorkbenchRightSidebar")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        self._prompt_debounce = QTimer(self)
        self._prompt_debounce.setSingleShot(True)
        self._prompt_debounce.setInterval(180)
        self._prompt_debounce.timeout.connect(self._emit_params_now)

        self._build_ui()
        self.apply_theme(theme)
        self._theme.theme_changed.connect(self._on_theme_changed)

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        scroll = QScrollArea(self)
        scroll.setObjectName("AiRightScroll")
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        outer.addWidget(scroll, 1)

        content = QWidget(scroll)
        content.setObjectName("AiRightScrollContent")
        root = QVBoxLayout(content)
        root.setContentsMargins(14, 14, 14, 16)
        root.setSpacing(12)

        # Header row
        header_row = QHBoxLayout()
        header_row.setContentsMargins(0, 0, 0, 0)
        header_row.setSpacing(6)
        title = QLabel("对话参数", content)
        title.setObjectName("AiRightTitle")
        header_row.addWidget(title, 1)

        self._reset_btn = QPushButton("恢复默认", content)
        self._reset_btn.setObjectName("AiRightGhostBtn")
        self._reset_btn.setMinimumHeight(28)
        self._reset_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._reset_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._reset_btn.setAccessibleName("恢复默认生成参数")
        self._reset_btn.clicked.connect(self.reset_defaults_requested.emit)
        header_row.addWidget(self._reset_btn)
        root.addLayout(header_row)

        # Active provider endpoint summary card
        self._endpoint_card = QFrame(content)
        self._endpoint_card.setObjectName("AiEndpointCard")
        ep_layout = QVBoxLayout(self._endpoint_card)
        ep_layout.setContentsMargins(10, 9, 10, 9)
        ep_layout.setSpacing(4)

        ep_top = QHBoxLayout()
        ep_top.setContentsMargins(0, 0, 0, 0)
        ep_top.setSpacing(6)
        self._endpoint_name_label = QLabel("未选择模型服务", self._endpoint_card)
        self._endpoint_name_label.setObjectName("AiEndpointTitle")
        ep_top.addWidget(self._endpoint_name_label, 1)

        self._endpoint_badge = QLabel("未配置", self._endpoint_card)
        self._endpoint_badge.setObjectName("AiEndpointBadge")
        self._endpoint_badge.setProperty("endpointState", "empty")
        ep_top.addWidget(self._endpoint_badge)
        ep_layout.addLayout(ep_top)

        self._endpoint_url_label = QLabel("请前往「设置 → 大模型服务」配置接口地址", self._endpoint_card)
        self._endpoint_url_label.setObjectName("AiEndpointUrl")
        self._endpoint_url_label.setWordWrap(True)
        ep_layout.addWidget(self._endpoint_url_label)

        self._open_settings_btn = QPushButton("管理大模型服务 →", self._endpoint_card)
        self._open_settings_btn.setObjectName("AiRightGhostBtn")
        self._open_settings_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._open_settings_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._open_settings_btn.setAccessibleName("打开大模型服务设置")
        self._open_settings_btn.clicked.connect(self.open_settings_requested.emit)
        ep_layout.addWidget(self._open_settings_btn, 0, Qt.AlignmentFlag.AlignLeft)
        root.addWidget(self._endpoint_card)

        # System Prompt
        sys_lbl = QLabel("系统提示词（System Prompt）", content)
        sys_lbl.setObjectName("AiParamSectionLabel")
        root.addWidget(sys_lbl)

        self._system_prompt_edit = QPlainTextEdit(content)
        self._system_prompt_edit.setObjectName("AiSystemPromptEdit")
        self._system_prompt_edit.setPlaceholderText("可选：设定助手角色、输出格式或语言风格...")
        self._system_prompt_edit.setFixedHeight(112)
        self._system_prompt_edit.setAccessibleName("系统提示词输入框")
        self._system_prompt_edit.textChanged.connect(self._on_system_prompt_changed)
        root.addWidget(self._system_prompt_edit)

        # Temperature slider + spinbox
        temp_hdr = QHBoxLayout()
        temp_hdr.setContentsMargins(0, 0, 0, 0)
        temp_lbl = QLabel("温度（Temperature）", content)
        temp_lbl.setObjectName("AiParamSectionLabel")
        temp_hdr.addWidget(temp_lbl, 1)

        self._temp_spin = _RightDoubleSpinBox(theme=self._theme, parent=content)
        self._temp_spin.setObjectName("AiTempSpin")
        self._temp_spin.setRange(0.0, 2.0)
        self._temp_spin.setSingleStep(0.05)
        self._temp_spin.setDecimals(2)
        self._temp_spin.setValue(0.70)
        self._temp_spin.setFixedWidth(84)
        self._temp_spin.setAccessibleName("温度数值输入")
        self._temp_spin.valueChanged.connect(self._on_temp_spin_changed)
        temp_hdr.addWidget(self._temp_spin)
        root.addLayout(temp_hdr)

        self._temp_slider = QSlider(Qt.Orientation.Horizontal, content)
        self._temp_slider.setRange(0, 200)
        self._temp_slider.setValue(70)
        self._temp_slider.setAccessibleName("温度滑块")
        self._temp_slider.valueChanged.connect(self._on_temp_slider_changed)
        root.addWidget(self._temp_slider)

        temp_hint = QLabel("越低越严谨确定，越高越发散有创意（推荐 0.60–0.80）。", content)
        temp_hint.setObjectName("AiParamHintLabel")
        temp_hint.setWordWrap(True)
        root.addWidget(temp_hint)

        # Max Tokens
        max_row = QHBoxLayout()
        max_row.setContentsMargins(0, 0, 0, 0)
        max_lbl = QLabel("单次输出上限（Max Tokens）", content)
        max_lbl.setObjectName("AiParamSectionLabel")
        max_row.addWidget(max_lbl, 1)

        self._max_tokens_spin = _RightSpinBox(theme=self._theme, parent=content)
        self._max_tokens_spin.setObjectName("AiMaxTokensSpin")
        self._max_tokens_spin.setRange(0, 131072)
        self._max_tokens_spin.setSingleStep(256)
        self._max_tokens_spin.setSpecialValueText("不限制")
        self._max_tokens_spin.setValue(0)
        self._max_tokens_spin.setFixedWidth(96)
        self._max_tokens_spin.setAccessibleName("单次最大输出 Token 数")
        self._max_tokens_spin.valueChanged.connect(self._on_numeric_param_changed)
        max_row.addWidget(self._max_tokens_spin)
        root.addLayout(max_row)

        # Context Turns
        ctx_row = QHBoxLayout()
        ctx_row.setContentsMargins(0, 0, 0, 0)
        ctx_lbl = QLabel("上下文记忆轮数", content)
        ctx_lbl.setObjectName("AiParamSectionLabel")
        ctx_row.addWidget(ctx_lbl, 1)

        self._context_turns_spin = _RightSpinBox(theme=self._theme, parent=content)
        self._context_turns_spin.setObjectName("AiContextTurnsSpin")
        self._context_turns_spin.setRange(0, 200)
        self._context_turns_spin.setSingleStep(1)
        self._context_turns_spin.setSpecialValueText("全部")
        self._context_turns_spin.setValue(20)
        self._context_turns_spin.setFixedWidth(96)
        self._context_turns_spin.setAccessibleName("附带历史上下文轮数")
        self._context_turns_spin.valueChanged.connect(self._on_numeric_param_changed)
        ctx_row.addWidget(self._context_turns_spin)
        root.addLayout(ctx_row)

        ctx_hint = QLabel("0 表示携带当前会话全部历史消息。", content)
        ctx_hint.setObjectName("AiParamHintLabel")
        root.addWidget(ctx_hint)

        # Streaming Toggle
        self._stream_check = _RightCheckBox("启用流式输出（实时逐字渲染）", theme=self._theme, parent=content)
        self._stream_check.setObjectName("AiStreamCheck")
        self._stream_check.setMinimumHeight(26)
        self._stream_check.setCursor(Qt.CursorShape.PointingHandCursor)
        self._stream_check.setChecked(True)
        self._stream_check.setAccessibleName("切换流式输出")
        self._stream_check.toggled.connect(self._on_stream_toggled)
        root.addWidget(self._stream_check)

        root.addStretch(1)
        scroll.setWidget(content)

    @property
    def system_prompt_edit(self) -> QPlainTextEdit:
        return self._system_prompt_edit

    @property
    def temperature_slider(self) -> QSlider:
        return self._temp_slider

    @property
    def temperature_spin(self) -> QDoubleSpinBox:
        return self._temp_spin

    @property
    def max_tokens_spin(self) -> QSpinBox:
        return self._max_tokens_spin

    @property
    def context_turns_spin(self) -> QSpinBox:
        return self._context_turns_spin

    @property
    def stream_checkbox(self) -> QCheckBox:
        return self._stream_check

    @property
    def reset_button(self) -> QPushButton:
        return self._reset_btn

    def _on_theme_changed(self, _resolved: str) -> None:
        self.apply_theme(self._theme)

    def apply_theme(self, theme: WieldTheme) -> None:
        self._theme = theme
        self.setStyleSheet(_compile_right_sidebar_qss(theme))
        self._temp_spin.set_theme(theme)
        self._max_tokens_spin.set_theme(theme)
        self._context_turns_spin.set_theme(theme)
        self._stream_check.set_theme(theme)
        repolish_widget(self._endpoint_badge)

    def current_params(self) -> ChatGenerationParams:
        return ChatGenerationParams(
            system_prompt=self._system_prompt_edit.toPlainText(),
            temperature=round(float(self._temp_spin.value()), 2),
            max_tokens=int(self._max_tokens_spin.value()),
            context_turns=int(self._context_turns_spin.value()),
            top_p=self._params.top_p,
            stream=bool(self._stream_check.isChecked()),
        )

    def set_params(self, params: ChatGenerationParams) -> None:
        self._params = params
        self._syncing = True
        try:
            if self._system_prompt_edit.toPlainText() != params.system_prompt:
                self._system_prompt_edit.setPlainText(params.system_prompt)
            clamped_temp = max(0.0, min(2.0, float(params.temperature)))
            self._temp_spin.setValue(clamped_temp)
            self._temp_slider.setValue(round(clamped_temp * 100))
            self._max_tokens_spin.setValue(max(0, int(params.max_tokens)))
            self._context_turns_spin.setValue(max(0, int(params.context_turns)))
            self._stream_check.setChecked(bool(params.stream))
        finally:
            self._syncing = False

    def set_provider_summary(self, provider: ProviderOption | None, *, privacy_lock: bool = False) -> None:
        if provider is None:
            self._endpoint_name_label.setText("未配置大模型服务")
            self._endpoint_url_label.setText("请前往「设置 → 大模型服务」添加云端或本机兼容接口。")
            self._endpoint_badge.setText("未配置")
            self._endpoint_badge.setProperty("endpointState", "empty")
        else:
            self._endpoint_name_label.setText(provider.display_name)
            self._endpoint_url_label.setText(provider.sanitized_base_url or provider.base_url)
            if privacy_lock and not provider.is_local_loopback:
                self._endpoint_badge.setText("纯离线拦截")
                self._endpoint_badge.setProperty("endpointState", "blocked")
            elif provider.is_local_loopback:
                self._endpoint_badge.setText("本机回环")
                self._endpoint_badge.setProperty("endpointState", "local")
            else:
                self._endpoint_badge.setText("云端服务")
                self._endpoint_badge.setProperty("endpointState", "cloud")
        repolish_widget(self._endpoint_badge)

    def _on_system_prompt_changed(self) -> None:
        if self._syncing:
            return
        self._prompt_debounce.start()

    def _on_temp_slider_changed(self, value: int) -> None:
        if self._syncing:
            return
        self._syncing = True
        try:
            self._temp_spin.setValue(value / 100.0)
        finally:
            self._syncing = False
        self._emit_params_now()

    def _on_temp_spin_changed(self, value: float) -> None:
        if self._syncing:
            return
        self._syncing = True
        try:
            self._temp_slider.setValue(round(value * 100))
        finally:
            self._syncing = False
        self._emit_params_now()

    def _on_numeric_param_changed(self, _value: int) -> None:
        if self._syncing:
            return
        self._emit_params_now()

    def _on_stream_toggled(self, _checked: bool) -> None:
        if self._syncing:
            return
        self._emit_params_now()

    def _emit_params_now(self) -> None:
        if self._syncing:
            return
        params = self.current_params()
        self._params = params
        self.params_changed.emit(params)


__all__ = [
    "AiWorkbenchRightSidebar",
]
