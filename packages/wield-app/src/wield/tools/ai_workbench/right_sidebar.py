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

from PySide6.QtCore import Qt, QTimer, Signal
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
from wield.ui_kit.widgets import (
    WieldCheckBox,
    WieldDoubleSpinBox,
    WieldSpinBox,
    make_action_button,
    make_info_tip_button,
    repolish_widget,
)


def _compile_right_sidebar_qss(theme: WieldTheme) -> str:
    t = theme.tokens
    card_border = f"1px solid {t.border_strong}" if theme.high_contrast else f"1px solid {t.border_hairline}"
    prompt_border = f"1px solid {t.border_strong}" if theme.high_contrast else f"1px solid {t.border_hairline}"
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
QFrame#AiEndpointCard {{
    background-color: {t.surface_card};
    border: {card_border};
    border-radius: 12px;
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
    background-color: {t.accent_soft};
    border-radius: 10px;
    padding: 2px 9px;
}}
QLabel#AiEndpointBadge[endpointState="local"] {{
    color: {t.status_ok};
    background-color: {t.status_ok_bg};
}}
QLabel#AiEndpointBadge[endpointState="blocked"] {{
    color: {t.status_offline_lock};
    background-color: {t.status_offline_lock_bg};
}}
QLabel#AiEndpointBadge[endpointState="empty"] {{
    color: {t.status_warn};
    background-color: {t.status_warn_bg};
}}
QPlainTextEdit#AiSystemPromptEdit {{
    background-color: {t.surface_input};
    color: {t.text_primary};
    border: {prompt_border};
    border-radius: 10px;
    padding: 8px 10px;
    font-size: 13px;
}}
QPlainTextEdit#AiSystemPromptEdit:hover {{
    background-color: {t.surface_input_hover};
    border-color: {t.border_control};
}}
QPlainTextEdit#AiSystemPromptEdit:focus {{
    background-color: {t.surface_input_focus};
    border: 2px solid {t.accent_primary};
    padding: 7px 9px;
    outline: none;
}}
QDoubleSpinBox#AiTempSpin,
QSpinBox#AiMaxTokensSpin,
QSpinBox#AiContextTurnsSpin {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 12px;
}}
QSlider#AiTempSlider::groove:horizontal {{
    height: 4px;
    border-radius: 2px;
    background-color: {t.surface_selected};
}}
QSlider#AiTempSlider::sub-page:horizontal {{
    height: 4px;
    border-radius: 2px;
    background-color: {t.accent_primary};
}}
QSlider#AiTempSlider::handle:horizontal {{
    width: 14px;
    height: 14px;
    margin: -5px 0px;
    border-radius: 7px;
    background-color: {t.surface_card};
    border: 2px solid {t.accent_primary};
}}
QSlider#AiTempSlider::handle:horizontal:hover {{
    background-color: {t.accent_soft};
}}
QSlider#AiTempSlider:focus {{
    border: 2px solid {t.accent_primary};
    border-radius: 6px;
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
        root.setSpacing(14)

        # Header row
        header_row = QHBoxLayout()
        header_row.setContentsMargins(0, 0, 0, 0)
        header_row.setSpacing(6)
        title = QLabel("对话参数", content)
        title.setObjectName("AiRightTitle")
        header_row.addWidget(title, 1)

        self._reset_btn = make_action_button(
            "恢复默认",
            variant="ghost",
            size="sm",
            theme=self._theme,
            tooltip="将当前对话的生成参数恢复为默认值",
            accessible_name="恢复默认生成参数",
            object_name="AiRightGhostBtn",
            parent=content,
        )
        self._reset_btn.clicked.connect(self.reset_defaults_requested.emit)
        header_row.addWidget(self._reset_btn)
        root.addLayout(header_row)

        # Active provider endpoint summary card
        self._endpoint_card = QFrame(content)
        self._endpoint_card.setObjectName("AiEndpointCard")
        ep_layout = QVBoxLayout(self._endpoint_card)
        ep_layout.setContentsMargins(12, 11, 12, 10)
        ep_layout.setSpacing(6)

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

        self._endpoint_url_label = QLabel("前往设置添加接口地址", self._endpoint_card)
        self._endpoint_url_label.setObjectName("AiEndpointUrl")
        self._endpoint_url_label.setWordWrap(True)
        ep_layout.addWidget(self._endpoint_url_label)

        self._open_settings_btn = make_action_button(
            "管理服务 →",
            variant="ghost",
            size="sm",
            theme=self._theme,
            tooltip="前往「设置 → 大模型服务」管理模型接口与密钥",
            accessible_name="打开大模型服务设置",
            object_name="AiRightGhostBtn",
            parent=self._endpoint_card,
        )
        self._open_settings_btn.clicked.connect(self.open_settings_requested.emit)
        ep_layout.addWidget(self._open_settings_btn, 0, Qt.AlignmentFlag.AlignLeft)
        root.addWidget(self._endpoint_card)

        # System Prompt
        sys_hdr = QHBoxLayout()
        sys_hdr.setContentsMargins(0, 0, 0, 0)
        sys_hdr.setSpacing(4)
        sys_lbl = QLabel("系统提示词", content)
        sys_lbl.setObjectName("AiParamSectionLabel")
        sys_hdr.addWidget(sys_lbl)
        sys_tip = make_info_tip_button(
            "可选（System Prompt）：设定助手角色、输出格式或语言风格，仅对当前会话生效。",
            theme=self._theme,
            accessible_name="系统提示词说明",
            parent=content,
        )
        sys_hdr.addWidget(sys_tip)
        sys_hdr.addStretch(1)
        root.addLayout(sys_hdr)

        self._system_prompt_edit = QPlainTextEdit(content)
        self._system_prompt_edit.setObjectName("AiSystemPromptEdit")
        self._system_prompt_edit.setPlaceholderText("设定助手角色、输出格式或风格...")
        self._system_prompt_edit.setFixedHeight(108)
        self._system_prompt_edit.setAccessibleName("系统提示词输入框")
        self._system_prompt_edit.textChanged.connect(self._on_system_prompt_changed)
        root.addWidget(self._system_prompt_edit)

        # Temperature slider + spinbox
        temp_hdr = QHBoxLayout()
        temp_hdr.setContentsMargins(0, 0, 0, 0)
        temp_hdr.setSpacing(4)
        temp_lbl = QLabel("温度", content)
        temp_lbl.setObjectName("AiParamSectionLabel")
        temp_hdr.addWidget(temp_lbl)
        temp_tip = make_info_tip_button(
            "温度（Temperature）：越低越严谨确定，越高越发散有创意（推荐 0.60–0.80）。",
            theme=self._theme,
            accessible_name="温度参数说明",
            parent=content,
        )
        temp_hdr.addWidget(temp_tip)
        temp_hdr.addStretch(1)

        self._temp_spin = WieldDoubleSpinBox(theme=self._theme, parent=content)
        self._temp_spin.setObjectName("AiTempSpin")
        self._temp_spin.setRange(0.0, 2.0)
        self._temp_spin.setSingleStep(0.05)
        self._temp_spin.setDecimals(2)
        self._temp_spin.setValue(0.70)
        self._temp_spin.setFixedWidth(88)
        self._temp_spin.setAccessibleName("温度数值输入")
        self._temp_spin.valueChanged.connect(self._on_temp_spin_changed)
        temp_hdr.addWidget(self._temp_spin)
        root.addLayout(temp_hdr)

        self._temp_slider = QSlider(Qt.Orientation.Horizontal, content)
        self._temp_slider.setObjectName("AiTempSlider")
        self._temp_slider.setRange(0, 200)
        self._temp_slider.setValue(70)
        self._temp_slider.setCursor(Qt.CursorShape.PointingHandCursor)
        self._temp_slider.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._temp_slider.setAccessibleName("温度滑块")
        self._temp_slider.valueChanged.connect(self._on_temp_slider_changed)
        root.addWidget(self._temp_slider)

        # Max Tokens
        max_row = QHBoxLayout()
        max_row.setContentsMargins(0, 0, 0, 0)
        max_row.setSpacing(4)
        max_lbl = QLabel("输出上限", content)
        max_lbl.setObjectName("AiParamSectionLabel")
        max_row.addWidget(max_lbl)
        max_tip = make_info_tip_button(
            "单次输出上限（Max Tokens）：限制每次生成的最大 Token 数，0 表示不限制。",
            theme=self._theme,
            accessible_name="输出上限说明",
            parent=content,
        )
        max_row.addWidget(max_tip)
        max_row.addStretch(1)

        self._max_tokens_spin = WieldSpinBox(theme=self._theme, parent=content)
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
        ctx_row.setSpacing(4)
        ctx_lbl = QLabel("上下文轮数", content)
        ctx_lbl.setObjectName("AiParamSectionLabel")
        ctx_row.addWidget(ctx_lbl)
        ctx_tip = make_info_tip_button(
            "上下文记忆轮数：0 表示携带当前会话全部历史消息，设为正数时仅保留最近 N 轮。",
            theme=self._theme,
            accessible_name="上下文轮数说明",
            parent=content,
        )
        ctx_row.addWidget(ctx_tip)
        ctx_row.addStretch(1)

        self._context_turns_spin = WieldSpinBox(theme=self._theme, parent=content)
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

        # Streaming Toggle
        stream_row = QHBoxLayout()
        stream_row.setContentsMargins(0, 2, 0, 0)
        stream_row.setSpacing(4)
        self._stream_check = WieldCheckBox("启用流式输出", theme=self._theme, parent=content)
        self._stream_check.setObjectName("AiStreamCheck")
        self._stream_check.setMinimumHeight(28)
        self._stream_check.setChecked(True)
        self._stream_check.setAccessibleName("切换流式输出")
        self._stream_check.setToolTip("实时逐字渲染模型响应；关闭后将等待完整结果一次返回")
        self._stream_check.toggled.connect(self._on_stream_toggled)
        stream_row.addWidget(self._stream_check)
        stream_row.addStretch(1)
        root.addLayout(stream_row)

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
