"""Main chat feed, top provider/model bar, welcome card, and IME-safe composer (`ai_workbench`).

Enforces Wield's zero-WebView & POC-2 performance invariants:
- ZERO bulk descendant QSS on the message feed or block widgets (styled via `QPalette`,
  `QFont`, lightweight `QPainter` card frames, and `WA_StaticContents`).
- Targeted QSS applied ONLY to the static outer chrome (`top_bar`, `notice_banner`,
  `welcome_card`, `composer_card`, floating `scroll_to_bottom` chip).
- CJK IME preedit-safe multiline composer (`Enter` sends when not composing; `Shift+Enter`
  inserts newline).
- Sticky auto-scroll that disengages when user scrolls > 24px above bottom and surfaces a
  floating `回到底部` chip.
- Strictly zero `#RRGGBB` hex literals and zero `ctypes`/`winreg` imports.
"""

from __future__ import annotations

from collections.abc import Sequence

from PySide6.QtCore import QEvent, QObject, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QInputMethodEvent,
    QKeyEvent,
    QPainter,
    QPaintEvent,
    QPalette,
    QPen,
    QResizeEvent,
)
from PySide6.QtWidgets import (
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)
import shiboken6

from wield.sdk.chat_types import ChatMessage
from wield.tools.ai_workbench.controller import (
    STARTER_PROMPTS,
    ProviderOption,
    StreamingTurnUpdate,
)
from wield.ui_kit.icons import make_tinted_icon
from wield.ui_kit.markdown.blocks import (
    ClipboardCopier,
    MarkdownMessageWidget,
    default_clipboard_copy,
    format_duration_label,
    parse_theme_color,
    to_svg11_color,
)
from wield.ui_kit.theme import WieldTheme
from wield.ui_kit.tokens import MONO_FONT_FAMILY
from wield.ui_kit.widgets import (
    WieldComboBox,
    WieldIconButton,
    apply_button_variant,
    make_action_button,
    repolish_widget,
)

STICKY_SCROLL_THRESHOLD_PX = 24
MAX_READING_WIDTH_PX = 780


def _make_ui_font(pt_size: int = 10, *, bold: bool = False) -> QFont:
    font = QFont("Segoe UI Variable Text", pt_size)
    if bold:
        font.setWeight(QFont.Weight.DemiBold)
    return font


def _make_mono_font(pt_size: int = 9) -> QFont:
    font = QFont("Cascadia Code", pt_size)
    font.setStyleHint(QFont.StyleHint.Monospace)
    return font


def _make_palette(
    *,
    window_bg: QColor | None = None,
    base_bg: QColor | None = None,
    text_fg: QColor | None = None,
) -> QPalette:
    pal = QPalette()
    if window_bg is not None:
        pal.setColor(QPalette.ColorRole.Window, window_bg)
    if base_bg is not None:
        pal.setColor(QPalette.ColorRole.Base, base_bg)
    if text_fg is not None:
        pal.setColor(QPalette.ColorRole.WindowText, text_fg)
        pal.setColor(QPalette.ColorRole.Text, text_fg)
        pal.setColor(QPalette.ColorRole.ButtonText, text_fg)
    return pal


def _compile_top_bar_qss(theme: WieldTheme) -> str:
    t = theme.tokens
    bottom_rule = f"1px solid {t.border_hairline_solid}" if theme.high_contrast else "none"
    return f"""
QFrame#AiWorkbenchTopBar {{
    background-color: {t.surface_canvas};
    border: none;
    border-bottom: {bottom_rule};
}}
QComboBox#AiModelCombo QLineEdit {{
    background: transparent;
    color: {t.text_primary};
    border: none;
    padding: 0px;
    margin: 0px;
}}
QToolButton#AiRefreshModelsBtn,
QToolButton#AiParamsToggleBtn {{
    padding: 0px;
}}
QPushButton#AiStatusPill {{
    background-color: {t.accent_soft};
    color: {t.text_secondary};
    border: none;
    border-radius: 13px;
    padding: 4px 11px 4px 22px;
    font-size: 12px;
    font-weight: 600;
}}
QPushButton#AiStatusPill[pillState="local"] {{
    background-color: {t.status_ok_bg};
    color: {t.status_ok};
}}
QPushButton#AiStatusPill[pillState="blocked"] {{
    background-color: {t.status_offline_lock_bg};
    color: {t.status_offline_lock};
}}
QPushButton#AiStatusPill[pillState="empty"] {{
    background-color: {t.status_warn_bg};
    color: {t.status_warn};
}}
QPushButton#AiStatusPill:hover {{
    background-color: {t.surface_hover};
}}
QPushButton#AiStatusPill[pillState="local"]:hover {{
    background-color: {t.status_ok_bg};
}}
QPushButton#AiStatusPill:focus {{
    border: 2px solid {t.accent_primary};
    outline: none;
}}
"""


def _compile_notice_banner_qss(theme: WieldTheme) -> str:
    t = theme.tokens
    return f"""
QFrame#AiNoticeBanner {{
    background-color: {t.accent_soft};
    border: none;
}}
QFrame#AiNoticeBanner[bannerKind="error"] {{
    background-color: {t.status_err_bg};
}}
QFrame#AiNoticeBanner[bannerKind="offline"] {{
    background-color: {t.status_offline_lock_bg};
}}
QLabel#AiNoticeText {{
    font-size: 12px;
    color: {t.text_primary};
    background: transparent;
}}
"""


def _compile_welcome_card_qss(theme: WieldTheme) -> str:
    t = theme.tokens
    card_border = f"1px solid {t.border_hairline}" if theme.high_contrast else "none"
    return f"""
QFrame#AiWelcomeCard {{
    background-color: {t.surface_card if theme.is_dark else t.surface_canvas};
    border: {card_border};
    border-radius: 16px;
}}
QLabel#AiWelcomeTitle {{
    font-size: 21px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
}}
QLabel#AiWelcomeSubtitle {{
    font-size: 13px;
    color: {t.text_secondary};
    background: transparent;
}}
QPushButton#AiStarterPromptBtn {{
    background-color: {t.surface_card if theme.is_dark else t.surface_sidebar};
    color: {t.text_primary};
    border: 1px solid {t.border_control};
    border-bottom: 1px solid {t.border_control_bottom};
    border-radius: 11px;
    padding: 11px 14px;
    text-align: left;
    font-size: 13px;
    font-weight: 500;
}}
QPushButton#AiStarterPromptBtn:hover {{
    background-color: {t.accent_soft};
    color: {t.text_primary};
    border-color: {t.border_strong};
}}
QPushButton#AiStarterPromptBtn:focus {{
    border: 2px solid {t.accent_primary};
    outline: none;
}}
"""


def _compile_composer_qss(theme: WieldTheme) -> str:
    t = theme.tokens
    return f"""
QFrame#AiComposerCard {{
    background-color: {t.surface_card};
    border: 1px solid {t.border_control};
    border-bottom: 1px solid {t.border_control_bottom};
    border-radius: 14px;
}}
QFrame#AiComposerCard[focused="true"] {{
    border: 2px solid {t.accent_primary};
}}
QPlainTextEdit#AiComposerEdit {{
    background: transparent;
    color: {t.text_primary};
    border: none;
    font-size: 14px;
    padding: 2px 4px;
}}
QPlainTextEdit#AiComposerEdit:focus {{
    border: none;
    outline: none;
}}
QLabel#AiComposerFooter {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 11px;
    color: {t.text_muted};
    background: transparent;
}}
"""


def _compile_jump_chip_qss(theme: WieldTheme) -> str:
    t = theme.tokens
    return f"""
QPushButton#AiScrollToBottomBtn {{
    background-color: {t.surface_card};
    color: {t.text_primary};
    border: 1px solid {t.border_control};
    border-bottom: 1px solid {t.border_control_bottom};
    border-radius: 16px;
    padding: 6px 15px;
    font-size: 12px;
    font-weight: 600;
}}
QPushButton#AiScrollToBottomBtn:hover {{
    background-color: {t.accent_soft};
    color: {t.text_primary};
    border-color: {t.border_strong};
}}
QPushButton#AiScrollToBottomBtn:focus {{
    border: 2px solid {t.accent_primary};
    outline: none;
}}
"""


class _StatusPillButton(QPushButton):
    """Borderless compact status pill painting a crisp 6px semantic indicator dot."""

    def __init__(self, text: str, *, theme: WieldTheme, parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self._theme = theme
        self._dot_attr = "status_warn"

    def set_theme(self, theme: WieldTheme) -> None:
        self._theme = theme
        self.update()

    def set_dot_token(self, token_attr: str) -> None:
        self._dot_attr = token_attr
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        dot_color = parse_theme_color(str(getattr(self._theme.tokens, self._dot_attr)))
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(dot_color)
        d = 6.0
        painter.drawEllipse(QRectF(10.0, (float(self.height()) - d) / 2.0, d, d))
        painter.end()


class ChatComposerTextEdit(QPlainTextEdit):
    """CJK IME-safe multiline chat composer (`Enter` sends, `Shift+Enter` inserts newline)."""

    send_requested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._ime_composing = False
        self.setObjectName("AiComposerEdit")
        self.setPlaceholderText("输入消息开始对话...")
        self.setToolTip("Enter 发送，Shift+Enter 换行")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setTabChangesFocus(True)
        self.setAccessibleName("对话消息输入框")
        self.setFixedHeight(46)
        self.textChanged.connect(self._adjust_height)

    @property
    def is_ime_composing(self) -> bool:
        return self._ime_composing

    def inputMethodEvent(self, event: QInputMethodEvent) -> None:
        self._ime_composing = bool(event.preeditString())
        super().inputMethodEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if self._ime_composing:
                super().keyPressEvent(event)
                return
            mods = event.modifiers()
            if mods & Qt.KeyboardModifier.ShiftModifier:
                super().keyPressEvent(event)
                return
            if mods == Qt.KeyboardModifier.NoModifier:
                event.accept()
                self.send_requested.emit()
                return
        super().keyPressEvent(event)

    def _adjust_height(self) -> None:
        doc = self.document()
        line_count = max(1, int(round(doc.size().height())))
        fm = self.fontMetrics()
        line_h = max(20, fm.lineSpacing())
        target_h = min(156, max(44, line_count * line_h + 14))
        if self.height() != target_h:
            self.setFixedHeight(target_h)


class _PaintedBubbleFrame(QFrame):
    """Zero-QSS QPainter rounded bubble card for user turns and error callouts."""

    def __init__(self, *, radius: float = 12.0, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._radius = float(radius)
        self._fill = QColor(Qt.GlobalColor.transparent)
        self._border = QColor(Qt.GlobalColor.transparent)
        self.setFrameShape(QFrame.Shape.NoFrame)

    def set_colors(self, *, fill: QColor, border: QColor) -> None:
        self._fill = QColor(fill)
        self._border = QColor(border)
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        painter.setBrush(self._fill if self._fill.alpha() > 0 else Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(self._border, 1.0) if self._border.alpha() > 0 else Qt.PenStyle.NoPen)
        painter.drawRoundedRect(rect, self._radius, self._radius)
        painter.end()


class _UserMessageWidget(QWidget):
    """Right-aligned user message bubble with copy, inline edit-resend, and delete actions."""

    edit_resend_requested = Signal(int, str)  # seq, new_text
    delete_requested = Signal(str)  # message_id

    def __init__(
        self,
        message: ChatMessage,
        theme: WieldTheme,
        *,
        clipboard_copier: ClipboardCopier,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._message = message
        self._theme = theme
        self._clipboard_copier = clipboard_copier
        self._editing = False

        self.setObjectName("AiUserMessageRow")
        self.setAttribute(Qt.WidgetAttribute.WA_StaticContents, True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 2, 0, 2)
        outer.setSpacing(4)

        bubble_row = QHBoxLayout()
        bubble_row.setContentsMargins(0, 0, 0, 0)
        bubble_row.addStretch(1)

        self._bubble = _PaintedBubbleFrame(radius=14.0, parent=self)
        self._bubble.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Maximum)
        b_layout = QVBoxLayout(self._bubble)
        b_layout.setContentsMargins(16, 11, 16, 11)
        b_layout.setSpacing(6)

        self._text_label = QLabel(message.content, self._bubble)
        self._text_label.setFont(_make_ui_font(10))
        self._text_label.setWordWrap(True)
        self._text_label.setTextFormat(Qt.TextFormat.PlainText)
        self._text_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._text_label.setMaximumWidth(620)
        b_layout.addWidget(self._text_label)

        # Inline edit box (hidden unless user clicks 编辑重发)
        self._edit_container = QWidget(self._bubble)
        self._edit_container.setVisible(False)
        edit_layout = QVBoxLayout(self._edit_container)
        edit_layout.setContentsMargins(0, 0, 0, 0)
        edit_layout.setSpacing(6)

        self._edit_box = QPlainTextEdit(self._edit_container)
        self._edit_box.setFont(_make_ui_font(10))
        self._edit_box.setFixedHeight(74)
        self._edit_box.setMinimumWidth(280)
        edit_layout.addWidget(self._edit_box)

        edit_btns = QHBoxLayout()
        edit_btns.setContentsMargins(0, 0, 0, 0)
        edit_btns.setSpacing(6)
        edit_btns.addStretch(1)

        self._cancel_edit_btn = QToolButton(self._edit_container)
        self._cancel_edit_btn.setAutoRaise(True)
        self._cancel_edit_btn.setFont(_make_ui_font(9))
        self._cancel_edit_btn.setText("取消")
        apply_button_variant(self._cancel_edit_btn, "ghost", size="sm")
        self._cancel_edit_btn.clicked.connect(self._cancel_edit)
        edit_btns.addWidget(self._cancel_edit_btn)

        self._save_edit_btn = QToolButton(self._edit_container)
        self._save_edit_btn.setAutoRaise(True)
        self._save_edit_btn.setFont(_make_ui_font(9, bold=True))
        self._save_edit_btn.setText("保存并重发")
        apply_button_variant(self._save_edit_btn, "primary", size="sm")
        self._save_edit_btn.clicked.connect(self._commit_edit)
        edit_btns.addWidget(self._save_edit_btn)
        edit_layout.addLayout(edit_btns)
        b_layout.addWidget(self._edit_container)

        bubble_row.addWidget(self._bubble, 0, Qt.AlignmentFlag.AlignRight)
        outer.addLayout(bubble_row)

        actions_row = QHBoxLayout()
        actions_row.setContentsMargins(0, 0, 2, 0)
        actions_row.setSpacing(2)
        actions_row.addStretch(1)

        self._copy_btn = self._make_action_btn("复制", "复制消息内容")
        self._copy_btn.clicked.connect(self._on_copy)
        actions_row.addWidget(self._copy_btn)

        self._edit_btn = self._make_action_btn("编辑重发", "编辑此条消息并重新生成回复")
        self._edit_btn.clicked.connect(self._start_edit)
        actions_row.addWidget(self._edit_btn)

        self._del_btn = self._make_action_btn("删除", "删除此条消息", danger=True)
        self._del_btn.clicked.connect(lambda: self.delete_requested.emit(self._message.message_id))
        actions_row.addWidget(self._del_btn)
        outer.addLayout(actions_row)

        self._copy_timer = QTimer(self)
        self._copy_timer.setSingleShot(True)
        self._copy_timer.setInterval(1400)
        self._copy_timer.timeout.connect(self._reset_copy_icon)

        self.apply_theme(theme)

    @property
    def message(self) -> ChatMessage:
        return self._message

    def _make_action_btn(self, text: str, tooltip: str, *, danger: bool = False) -> QToolButton:
        btn = QToolButton(self)
        btn.setAutoRaise(True)
        btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        btn.setFont(_make_ui_font(9))
        btn.setIconSize(QSize(12, 12))
        btn.setText(text)
        btn.setToolTip(tooltip)
        btn.setAccessibleName(tooltip)
        apply_button_variant(btn, "danger-ghost" if danger else "ghost", size="sm")
        return btn

    def apply_theme(self, theme: WieldTheme) -> None:
        self._theme = theme
        t = theme.tokens
        fill = parse_theme_color(t.surface_card if theme.is_dark else t.accent_soft)
        border = parse_theme_color(t.border_hairline) if theme.high_contrast else QColor(Qt.GlobalColor.transparent)
        self._bubble.set_colors(fill=fill, border=border)

        fg_primary = parse_theme_color(t.text_primary)
        fg_muted = parse_theme_color(t.text_muted)
        self._text_label.setPalette(_make_palette(text_fg=fg_primary))
        self._edit_box.setPalette(
            _make_palette(
                base_bg=parse_theme_color(t.surface_canvas),
                text_fg=fg_primary,
            )
        )
        for btn in (self._copy_btn, self._edit_btn, self._del_btn, self._cancel_edit_btn):
            btn.setPalette(_make_palette(text_fg=fg_muted))
        self._save_edit_btn.setPalette(_make_palette(text_fg=parse_theme_color(t.accent_primary)))
        self._refresh_icons(copied=self._copy_timer.isActive())

    def _refresh_icons(self, *, copied: bool) -> None:
        t = self._theme.tokens
        muted = to_svg11_color(t.text_muted)
        if copied:
            self._copy_btn.setIcon(make_tinted_icon("check", to_svg11_color(t.status_ok)))
            self._copy_btn.setText("已复制")
        else:
            self._copy_btn.setIcon(make_tinted_icon("copy", muted))
            self._copy_btn.setText("复制")
        self._edit_btn.setIcon(make_tinted_icon("edit", muted))
        self._del_btn.setIcon(make_tinted_icon("trash", muted))

    def _on_copy(self) -> None:
        self._clipboard_copier(self._message.content)
        self._refresh_icons(copied=True)
        self._copy_timer.start()

    def _reset_copy_icon(self) -> None:
        if shiboken6.isValid(self):
            self._refresh_icons(copied=False)

    def _start_edit(self) -> None:
        self._editing = True
        self._edit_box.setPlainText(self._message.content)
        self._text_label.setVisible(False)
        self._edit_container.setVisible(True)
        self._edit_box.setFocus()

    def _cancel_edit(self) -> None:
        self._editing = False
        self._edit_container.setVisible(False)
        self._text_label.setVisible(True)

    def _commit_edit(self) -> None:
        new_text = self._edit_box.toPlainText().strip()
        self._cancel_edit()
        if new_text:
            self.edit_resend_requested.emit(self._message.seq, new_text)


class _AssistantMessageWidget(QWidget):
    """Assistant response turn hosting `MarkdownMessageWidget`, status badge, and actions."""

    regenerate_requested = Signal()
    delete_requested = Signal(str)  # message_id
    content_height_changed = Signal()

    def __init__(
        self,
        message: ChatMessage,
        theme: WieldTheme,
        *,
        clipboard_copier: ClipboardCopier,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._message = message
        self._theme = theme
        self._clipboard_copier = clipboard_copier

        self.setObjectName("AiAssistantMessageRow")
        self.setAttribute(Qt.WidgetAttribute.WA_StaticContents, True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 4, 0, 4)
        root.setSpacing(6)

        # Compact role/model header
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(6)

        self._avatar_lbl = QLabel(self)
        self._avatar_lbl.setFixedSize(18, 18)
        header.addWidget(self._avatar_lbl)

        self._model_lbl = QLabel(message.model or "助手", self)
        self._model_lbl.setFont(_make_ui_font(9, bold=True))
        header.addWidget(self._model_lbl)

        self._status_lbl = QLabel("", self)
        self._status_lbl.setFont(_make_ui_font(9))
        header.addWidget(self._status_lbl)
        header.addStretch(1)
        root.addLayout(header)

        # Native Block-Sealed Markdown/Thinking/Code/Math renderer
        self._markdown = MarkdownMessageWidget(
            theme,
            clipboard_copier=clipboard_copier,
            parent=self,
        )
        self._markdown.content_height_changed.connect(self.content_height_changed.emit)
        root.addWidget(self._markdown)

        # Optional error callout card
        self._error_box = _PaintedBubbleFrame(radius=10.0, parent=self)
        self._error_box.setVisible(False)
        err_layout = QHBoxLayout(self._error_box)
        err_layout.setContentsMargins(12, 9, 12, 9)
        self._error_lbl = QLabel("", self._error_box)
        self._error_lbl.setFont(_make_ui_font(9))
        self._error_lbl.setWordWrap(True)
        self._error_lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        err_layout.addWidget(self._error_lbl, 1)
        root.addWidget(self._error_box)

        # Footer action bar + token/latency telemetry
        footer = QHBoxLayout()
        footer.setContentsMargins(0, 4, 0, 0)
        footer.setSpacing(2)

        self._copy_btn = self._make_action_btn("复制", "复制原始 Markdown 回复")
        self._copy_btn.clicked.connect(self._on_copy)
        footer.addWidget(self._copy_btn)

        self._regen_btn = self._make_action_btn("重生成", "重新生成回复")
        self._regen_btn.clicked.connect(self.regenerate_requested.emit)
        footer.addWidget(self._regen_btn)

        self._del_btn = self._make_action_btn("删除", "删除此条回复", danger=True)
        self._del_btn.clicked.connect(lambda: self.delete_requested.emit(self._message.message_id))
        footer.addWidget(self._del_btn)

        footer.addStretch(1)

        self._metrics_lbl = QLabel("", self)
        self._metrics_lbl.setFont(_make_mono_font(9))
        footer.addWidget(self._metrics_lbl)
        root.addLayout(footer)

        self._copy_timer = QTimer(self)
        self._copy_timer.setSingleShot(True)
        self._copy_timer.setInterval(1500)
        self._copy_timer.timeout.connect(self._reset_copy_icon)

        self.apply_theme(theme)
        self.load_message(message)

    @property
    def message(self) -> ChatMessage:
        return self._message

    @property
    def markdown_widget(self) -> MarkdownMessageWidget:
        return self._markdown

    def _make_action_btn(self, text: str, tooltip: str, *, danger: bool = False) -> QToolButton:
        btn = QToolButton(self)
        btn.setAutoRaise(True)
        btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        btn.setFont(_make_ui_font(9))
        btn.setIconSize(QSize(12, 12))
        btn.setText(text)
        btn.setToolTip(tooltip)
        btn.setAccessibleName(tooltip)
        apply_button_variant(btn, "danger-ghost" if danger else "ghost", size="sm")
        return btn

    def load_message(self, message: ChatMessage) -> None:
        self._message = message
        self._model_lbl.setText(message.model or "助手")
        self._markdown.set_markdown(
            message.content,
            reasoning=message.reasoning_content,
            reasoning_duration_ms=message.reasoning_duration_ms,
            streaming=(message.status == "streaming"),
        )
        self._sync_status_and_metrics(message)

    def append_stream_delta(self, update: StreamingTurnUpdate) -> None:
        if update.model:
            self._model_lbl.setText(update.model)
        self._status_lbl.setText("· 正在生成...")
        self._markdown.append_delta(
            update.content_delta,
            reasoning_delta=update.reasoning_delta,
            reasoning_duration_ms=update.reasoning_duration_ms,
        )

    def finish_message(self, message: ChatMessage) -> None:
        self._message = message
        self._model_lbl.setText(message.model or "助手")
        self._markdown.finish_stream(
            message.content,
            final_reasoning=message.reasoning_content,
            reasoning_duration_ms=message.reasoning_duration_ms,
        )
        self._sync_status_and_metrics(message)

    def _sync_status_and_metrics(self, message: ChatMessage) -> None:
        if message.status == "streaming":
            self._status_lbl.setText("· 正在生成...")
        elif message.status == "stopped":
            self._status_lbl.setText("· 已停止")
        elif message.status == "error":
            self._status_lbl.setText("· 请求失败")
        else:
            self._status_lbl.setText("")

        if message.error_message:
            self._error_lbl.setText(message.error_message)
            self._error_box.setVisible(True)
        else:
            self._error_box.setVisible(False)

        metric_parts: list[str] = []
        if message.total_tokens is not None and message.total_tokens > 0:
            metric_parts.append(f"{message.total_tokens} tok")
        elif message.completion_tokens is not None and message.completion_tokens > 0:
            metric_parts.append(f"{message.completion_tokens} tok")
        dur = format_duration_label(message.latency_ms)
        if dur:
            metric_parts.append(dur)
        self._metrics_lbl.setText(" · ".join(metric_parts))

    def apply_theme(self, theme: WieldTheme) -> None:
        self._theme = theme
        t = theme.tokens
        self._model_lbl.setPalette(_make_palette(text_fg=parse_theme_color(t.text_secondary)))
        self._status_lbl.setPalette(_make_palette(text_fg=parse_theme_color(t.text_muted)))
        self._metrics_lbl.setPalette(_make_palette(text_fg=parse_theme_color(t.text_muted)))
        self._error_box.set_colors(
            fill=parse_theme_color(t.status_err_bg),
            border=parse_theme_color(t.status_err) if theme.high_contrast else QColor(Qt.GlobalColor.transparent),
        )
        self._error_lbl.setPalette(_make_palette(text_fg=parse_theme_color(t.status_err)))
        for btn in (self._copy_btn, self._regen_btn, self._del_btn):
            btn.setPalette(_make_palette(text_fg=parse_theme_color(t.text_muted)))

        avatar_icon = make_tinted_icon("sparkles", to_svg11_color(t.text_secondary))
        self._avatar_lbl.setPixmap(avatar_icon.pixmap(QSize(15, 15)))
        self._refresh_action_icons(copied=self._copy_timer.isActive())
        self._markdown.apply_theme(theme)

    def _refresh_action_icons(self, *, copied: bool) -> None:
        t = self._theme.tokens
        muted = to_svg11_color(t.text_muted)
        if copied:
            self._copy_btn.setIcon(make_tinted_icon("check", to_svg11_color(t.status_ok)))
            self._copy_btn.setText("已复制")
        else:
            self._copy_btn.setIcon(make_tinted_icon("copy", muted))
            self._copy_btn.setText("复制")
        self._regen_btn.setIcon(make_tinted_icon("refresh", muted))
        self._del_btn.setIcon(make_tinted_icon("trash", muted))

    def _on_copy(self) -> None:
        text = self._markdown.raw_content or self._message.content
        self._clipboard_copier(text)
        self._refresh_action_icons(copied=True)
        self._copy_timer.start()

    def _reset_copy_icon(self) -> None:
        if shiboken6.isValid(self):
            self._refresh_action_icons(copied=False)

    def cleanup(self) -> None:
        self._markdown.cleanup()


class AiWorkbenchMainPanel(QWidget):
    """Main AI Chat panel with top bar, zero-QSS streaming message feed, and IME-safe composer."""

    provider_changed = Signal(str)
    model_changed = Signal(str)
    refresh_models_requested = Signal()
    toggle_right_sidebar_requested = Signal()
    open_llm_settings_requested = Signal()
    send_message_requested = Signal(str)
    stop_generation_requested = Signal()
    regenerate_requested = Signal()
    edit_resend_requested = Signal(int, str)
    delete_message_requested = Signal(str)

    def __init__(
        self,
        *,
        theme: WieldTheme,
        clipboard_copier: ClipboardCopier | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._theme = theme
        self._clipboard_copier = clipboard_copier if clipboard_copier is not None else default_clipboard_copy
        self._syncing_combos = False
        self._generating = False
        self._sticky_scroll = True
        self._programmatic_scroll = False
        self._message_widgets: dict[str, QWidget] = {}
        self._streaming_widget_id: str | None = None

        self.setObjectName("AiWorkbenchMainPanel")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setAutoFillBackground(True)

        self._build_ui()
        self.apply_theme(theme)
        self._theme.theme_changed.connect(self._on_theme_changed)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # --- 1. Airy Borderless Top Bar ---
        self._top_bar = QFrame(self)
        self._top_bar.setObjectName("AiWorkbenchTopBar")
        self._top_bar.setFixedHeight(50)
        top_layout = QHBoxLayout(self._top_bar)
        top_layout.setContentsMargins(14, 7, 14, 7)
        top_layout.setSpacing(6)

        self._provider_combo = WieldComboBox(theme=self._theme, parent=self._top_bar)
        self._provider_combo.setObjectName("AiProviderCombo")
        self._provider_combo.setMinimumContentsLength(4)
        self._provider_combo.setMinimumWidth(68)
        self._provider_combo.setMaximumWidth(180)
        self._provider_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._provider_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._provider_combo.setAccessibleName("选择大模型服务商")
        self._provider_combo.currentIndexChanged.connect(self._on_provider_combo_changed)
        top_layout.addWidget(self._provider_combo, 2)

        self._model_combo = WieldComboBox(theme=self._theme, parent=self._top_bar)
        self._model_combo.setObjectName("AiModelCombo")
        self._model_combo.setEditable(True)
        self._model_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self._model_combo.setMinimumContentsLength(5)
        self._model_combo.setMinimumWidth(76)
        self._model_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._model_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._model_combo.setAccessibleName("选择或输入模型名称")
        model_line = self._model_combo.lineEdit()
        if model_line is not None:
            model_line.setPlaceholderText("选择或输入模型")
            model_line.setMinimumWidth(40)
        self._model_combo.currentTextChanged.connect(self._on_model_text_changed)
        top_layout.addWidget(self._model_combo, 3)

        self._refresh_models_btn = WieldIconButton(
            "refresh",
            theme=self._theme,
            accessible_name="刷新模型列表",
            tooltip="从当前服务拉取可用模型列表",
            min_hit_size=32,
            object_name="AiRefreshModelsBtn",
            variant="ghost",
            parent=self._top_bar,
        )
        self._refresh_models_btn.setFixedSize(32, 32)
        self._refresh_models_btn.clicked.connect(self.refresh_models_requested.emit)
        top_layout.addWidget(self._refresh_models_btn)

        self._status_pill = _StatusPillButton("未配置服务", theme=self._theme, parent=self._top_bar)
        self._status_pill.setObjectName("AiStatusPill")
        self._status_pill.setProperty("pillState", "empty")
        self._status_pill.setCursor(Qt.CursorShape.PointingHandCursor)
        self._status_pill.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._status_pill.setMinimumHeight(28)
        self._status_pill.setAccessibleName("大模型服务连接状态")
        self._status_pill.setToolTip("点击前往「设置 → 大模型服务」管理配置")
        self._status_pill.clicked.connect(self.open_llm_settings_requested.emit)
        top_layout.addWidget(self._status_pill)

        self._params_toggle_btn = WieldIconButton(
            "sliders",
            theme=self._theme,
            accessible_name="切换右侧对话参数栏",
            tooltip="显示或收起右侧对话参数抽屉",
            checkable=True,
            min_hit_size=32,
            object_name="AiParamsToggleBtn",
            variant="ghost",
            parent=self._top_bar,
        )
        self._params_toggle_btn.setFixedSize(32, 32)
        self._params_toggle_btn.setChecked(True)
        self._params_toggle_btn.clicked.connect(self.toggle_right_sidebar_requested.emit)
        top_layout.addWidget(self._params_toggle_btn)

        root.addWidget(self._top_bar)

        # --- 2. Optional Inline Notice / Error Banner ---
        self._notice_banner = QFrame(self)
        self._notice_banner.setObjectName("AiNoticeBanner")
        self._notice_banner.setProperty("bannerKind", "info")
        self._notice_banner.setVisible(False)
        banner_layout = QHBoxLayout(self._notice_banner)
        banner_layout.setContentsMargins(16, 7, 12, 7)
        banner_layout.setSpacing(8)

        self._notice_label = QLabel("", self._notice_banner)
        self._notice_label.setObjectName("AiNoticeText")
        self._notice_label.setWordWrap(True)
        banner_layout.addWidget(self._notice_label, 1)

        self._notice_settings_btn = make_action_button(
            "前往设置配置 API",
            variant="secondary",
            size="sm",
            theme=self._theme,
            accessible_name="前往设置配置大模型 API",
            object_name="AiNoticeActionBtn",
            parent=self._notice_banner,
        )
        self._notice_settings_btn.setVisible(False)
        self._notice_settings_btn.clicked.connect(self.open_llm_settings_requested.emit)
        banner_layout.addWidget(self._notice_settings_btn)

        self._notice_close_btn = make_action_button(
            "×",
            variant="ghost",
            size="sm",
            theme=self._theme,
            accessible_name="关闭提示条",
            object_name="AiNoticeCloseBtn",
            parent=self._notice_banner,
        )
        self._notice_close_btn.setFixedSize(26, 26)
        self._notice_close_btn.clicked.connect(self.clear_notice)
        banner_layout.addWidget(self._notice_close_btn)
        root.addWidget(self._notice_banner)

        # --- 3. Central Zero-QSS Scrollable Message Feed ---
        self._scroll_area = QScrollArea(self)
        self._scroll_area.setObjectName("AiMessageScrollArea")
        self._scroll_area.setWidgetResizable(True)
        self._scroll_area.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll_area.viewport().setAttribute(Qt.WidgetAttribute.WA_StaticContents, True)
        self._scroll_area.viewport().setAutoFillBackground(True)
        self._scroll_area.viewport().installEventFilter(self)

        self._feed_container = QWidget(self._scroll_area)
        self._feed_container.setObjectName("AiMessageFeedContainer")
        self._feed_container.setAttribute(Qt.WidgetAttribute.WA_StaticContents, True)
        self._feed_container.setAutoFillBackground(True)

        self._feed_layout = QVBoxLayout(self._feed_container)
        self._feed_layout.setContentsMargins(24, 18, 24, 20)
        self._feed_layout.setSpacing(16)
        self._feed_layout.setAlignment(Qt.AlignmentFlag.AlignTop)

        # Welcome / Empty State Card
        self._welcome_wrapper = QWidget(self._feed_container)
        welcome_wrap_layout = QHBoxLayout(self._welcome_wrapper)
        welcome_wrap_layout.setContentsMargins(0, 28, 0, 16)
        welcome_wrap_layout.addStretch(1)

        self._welcome_card = QFrame(self._welcome_wrapper)
        self._welcome_card.setObjectName("AiWelcomeCard")
        self._welcome_card.setMaximumWidth(640)
        self._welcome_card.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        w_layout = QVBoxLayout(self._welcome_card)
        w_layout.setContentsMargins(26, 26, 26, 24)
        w_layout.setSpacing(14)

        w_top = QHBoxLayout()
        w_top.setSpacing(10)
        self._welcome_icon_lbl = QLabel(self._welcome_card)
        self._welcome_icon_lbl.setFixedSize(28, 28)
        w_top.addWidget(self._welcome_icon_lbl)
        w_title = QLabel("有什么我可以帮你的？", self._welcome_card)
        w_title.setObjectName("AiWelcomeTitle")
        w_top.addWidget(w_title, 1)
        w_layout.addLayout(w_top)

        w_sub = QLabel(
            "原生流式工作台 · 支持思考链折叠、代码高亮与公式渲染。",
            self._welcome_card,
        )
        w_sub.setObjectName("AiWelcomeSubtitle")
        w_sub.setWordWrap(True)
        w_layout.addWidget(w_sub)

        starter_grid = QGridLayout()
        starter_grid.setContentsMargins(0, 4, 0, 4)
        starter_grid.setSpacing(10)
        self._starter_buttons: list[QPushButton] = []
        for idx, (label, prompt) in enumerate(STARTER_PROMPTS):
            btn = QPushButton(label, self._welcome_card)
            btn.setObjectName("AiStarterPromptBtn")
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            btn.setToolTip(prompt)
            btn.setAccessibleName(f"快捷示例：{label}")
            btn.clicked.connect(lambda _checked=False, p=prompt: self._on_starter_clicked(p))
            starter_grid.addWidget(btn, idx // 2, idx % 2)
            self._starter_buttons.append(btn)
        w_layout.addLayout(starter_grid)

        self._open_settings_btn = make_action_button(
            "前往设置配置 API",
            variant="primary",
            size="md",
            theme=self._theme,
            accessible_name="前往设置配置大模型 API",
            object_name="AiWelcomeSettingsBtn",
            parent=self._welcome_card,
        )
        self._open_settings_btn.clicked.connect(self.open_llm_settings_requested.emit)
        w_layout.addWidget(self._open_settings_btn, 0, Qt.AlignmentFlag.AlignLeft)

        welcome_wrap_layout.addWidget(self._welcome_card, 1)
        welcome_wrap_layout.addStretch(1)
        self._feed_layout.addWidget(self._welcome_wrapper)

        self._messages_host = QWidget(self._feed_container)
        self._messages_host.setAttribute(Qt.WidgetAttribute.WA_StaticContents, True)
        self._messages_layout = QVBoxLayout(self._messages_host)
        self._messages_layout.setContentsMargins(0, 0, 0, 0)
        self._messages_layout.setSpacing(16)
        self._feed_layout.addWidget(self._messages_host)
        self._feed_layout.addStretch(1)

        self._scroll_area.setWidget(self._feed_container)
        root.addWidget(self._scroll_area, 1)

        # Floating "回到底部" chip parented to scroll viewport
        self._scroll_to_bottom_btn = QPushButton("↓ 回到底部", self._scroll_area.viewport())
        self._scroll_to_bottom_btn.setObjectName("AiScrollToBottomBtn")
        self._scroll_to_bottom_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._scroll_to_bottom_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._scroll_to_bottom_btn.setAccessibleName("滚动到对话底部")
        self._scroll_to_bottom_btn.setVisible(False)
        self._scroll_to_bottom_btn.clicked.connect(lambda: self.scroll_to_bottom(force=True))

        vbar = self._scroll_area.verticalScrollBar()
        if vbar is not None:
            vbar.valueChanged.connect(self._on_scroll_value_changed)
            vbar.rangeChanged.connect(self._on_scroll_range_changed)

        # --- 4. Floating Elevated Rounded Composer Card ---
        composer_shell = QWidget(self)
        self._composer_shell_layout = QVBoxLayout(composer_shell)
        self._composer_shell_layout.setContentsMargins(24, 8, 24, 14)
        self._composer_shell_layout.setSpacing(0)

        self._composer_card = QFrame(composer_shell)
        self._composer_card.setObjectName("AiComposerCard")
        self._composer_card.setProperty("focused", False)
        comp_layout = QVBoxLayout(self._composer_card)
        comp_layout.setContentsMargins(14, 10, 12, 10)
        comp_layout.setSpacing(6)

        self._composer_edit = ChatComposerTextEdit(self._composer_card)
        self._composer_edit.installEventFilter(self)
        self._composer_edit.send_requested.connect(self._on_send_triggered)
        self._composer_edit.textChanged.connect(self._update_send_enabled)
        comp_layout.addWidget(self._composer_edit)

        comp_footer = QHBoxLayout()
        comp_footer.setContentsMargins(2, 0, 0, 0)
        comp_footer.setSpacing(8)

        self._footer_label = QLabel("Enter 发送", self._composer_card)
        self._footer_label.setObjectName("AiComposerFooter")
        self._footer_label.setToolTip("Enter 发送 · Shift+Enter 换行")
        comp_footer.addWidget(self._footer_label, 1)

        self._send_btn = make_action_button(
            "发送",
            variant="primary",
            size="md",
            icon_name="send",
            icon_size=14,
            theme=self._theme,
            tooltip="发送消息（Enter）",
            accessible_name="发送消息",
            object_name="AiSendBtn",
            parent=self._composer_card,
        )
        self._send_btn.setMinimumHeight(32)
        self._send_btn.setEnabled(False)
        self._send_btn.clicked.connect(self._on_send_triggered)
        comp_footer.addWidget(self._send_btn)

        self._stop_btn = make_action_button(
            "停止",
            variant="danger",
            size="md",
            icon_name="stop",
            icon_size=13,
            theme=self._theme,
            tooltip="停止当前流式生成",
            accessible_name="停止生成",
            object_name="AiStopBtn",
            parent=self._composer_card,
        )
        self._stop_btn.setMinimumHeight(32)
        self._stop_btn.setVisible(False)
        self._stop_btn.clicked.connect(self.stop_generation_requested.emit)
        comp_footer.addWidget(self._stop_btn)

        comp_layout.addLayout(comp_footer)
        self._composer_shell_layout.addWidget(self._composer_card)
        root.addWidget(composer_shell)

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def provider_combo(self) -> QComboBox:
        return self._provider_combo

    @property
    def model_combo(self) -> QComboBox:
        return self._model_combo

    @property
    def refresh_models_button(self) -> WieldIconButton:
        return self._refresh_models_btn

    @property
    def status_pill(self) -> QPushButton:
        return self._status_pill

    @property
    def params_toggle_button(self) -> WieldIconButton:
        return self._params_toggle_btn

    @property
    def notice_banner(self) -> QFrame:
        return self._notice_banner

    @property
    def scroll_area(self) -> QScrollArea:
        return self._scroll_area

    @property
    def feed_container(self) -> QWidget:
        return self._feed_container

    @property
    def scroll_to_bottom_button(self) -> QPushButton:
        return self._scroll_to_bottom_btn

    @property
    def welcome_card(self) -> QFrame:
        return self._welcome_card

    @property
    def open_settings_button(self) -> QPushButton:
        return self._open_settings_btn

    @property
    def composer_edit(self) -> ChatComposerTextEdit:
        return self._composer_edit

    @property
    def send_button(self) -> QPushButton:
        return self._send_btn

    @property
    def stop_button(self) -> QPushButton:
        return self._stop_btn

    @property
    def footer_label(self) -> QLabel:
        return self._footer_label

    @property
    def is_sticky_scroll_engaged(self) -> bool:
        return self._sticky_scroll

    @property
    def message_widgets(self) -> dict[str, QWidget]:
        return dict(self._message_widgets)

    # ------------------------------------------------------------------
    # Theme Application (Zero QSS on Message Feed!)
    # ------------------------------------------------------------------

    def _on_theme_changed(self, _resolved: str) -> None:
        self.apply_theme(self._theme)

    def apply_theme(self, theme: WieldTheme) -> None:
        self._theme = theme
        t = theme.tokens
        canvas_bg = parse_theme_color(t.surface_canvas)
        fg_primary = parse_theme_color(t.text_primary)
        canvas_pal = _make_palette(window_bg=canvas_bg, base_bg=canvas_bg, text_fg=fg_primary)

        # Native QPalette on canvas & message feed (ZERO QSS proxy tax!).
        self.setPalette(canvas_pal)
        self._scroll_area.setPalette(canvas_pal)
        self._scroll_area.viewport().setPalette(canvas_pal)
        self._feed_container.setPalette(canvas_pal)

        # Targeted QSS strictly on static outer chrome widgets.
        self._top_bar.setStyleSheet(_compile_top_bar_qss(theme))
        self._notice_banner.setStyleSheet(_compile_notice_banner_qss(theme))
        self._welcome_card.setStyleSheet(_compile_welcome_card_qss(theme))
        self._composer_card.setStyleSheet(_compile_composer_qss(theme))
        self._scroll_to_bottom_btn.setStyleSheet(_compile_jump_chip_qss(theme))

        self._provider_combo.set_theme(theme)
        self._model_combo.set_theme(theme)
        self._status_pill.set_theme(theme)
        repolish_widget(self._status_pill)
        repolish_widget(self._notice_banner)

        self._welcome_icon_lbl.setPixmap(
            make_tinted_icon("sparkles", to_svg11_color(t.text_primary)).pixmap(QSize(24, 24))
        )

        for widget in self._message_widgets.values():
            if not shiboken6.isValid(widget):
                continue
            apply_fn = getattr(widget, "apply_theme", None)
            if callable(apply_fn):
                apply_fn(theme)

    # ------------------------------------------------------------------
    # Providers, Models & Status Pill
    # ------------------------------------------------------------------

    def set_providers(
        self,
        providers: Sequence[ProviderOption],
        *,
        active_provider_id: str,
        active_model: str,
        models_for_active: Sequence[str],
        privacy_lock: bool,
    ) -> None:
        self._syncing_combos = True
        try:
            self._provider_combo.clear()
            selected_idx = -1
            active_opt: ProviderOption | None = None
            for idx, opt in enumerate(providers):
                self._provider_combo.addItem(opt.display_name, opt.provider_id)
                if opt.provider_id == active_provider_id:
                    selected_idx = idx
                    active_opt = opt
            if not providers:
                self._provider_combo.addItem("未配置服务", "")
                self._provider_combo.setEnabled(False)
            else:
                self._provider_combo.setEnabled(True)
                if selected_idx >= 0:
                    self._provider_combo.setCurrentIndex(selected_idx)
                elif self._provider_combo.count() > 0:
                    self._provider_combo.setCurrentIndex(0)
                    active_opt = providers[0]

            self._model_combo.clear()
            seen: set[str] = set()
            for name in models_for_active:
                cleaned = name.strip()
                if cleaned and cleaned not in seen:
                    seen.add(cleaned)
                    self._model_combo.addItem(cleaned)
            if active_model.strip():
                if active_model.strip() not in seen:
                    self._model_combo.insertItem(0, active_model.strip())
                self._model_combo.setCurrentText(active_model.strip())
            self._model_combo.setEnabled(bool(providers))
            self._refresh_models_btn.setEnabled(bool(providers))

            self._open_settings_btn.setVisible(not providers)
            self._update_status_pill(active_opt, privacy_lock=privacy_lock)
        finally:
            self._syncing_combos = False

    def _update_status_pill(self, provider: ProviderOption | None, *, privacy_lock: bool) -> None:
        if provider is None:
            self._status_pill.setText("未配置服务")
            self._status_pill.set_dot_token("status_warn")
            self._status_pill.setProperty("pillState", "empty")
        elif privacy_lock and not provider.is_local_loopback:
            self._status_pill.setText("纯离线拦截")
            self._status_pill.set_dot_token("status_offline_lock")
            self._status_pill.setProperty("pillState", "blocked")
        elif provider.is_local_loopback:
            self._status_pill.setText("本机回环")
            self._status_pill.set_dot_token("status_ok")
            self._status_pill.setProperty("pillState", "local")
        else:
            self._status_pill.setText("云端服务")
            self._status_pill.set_dot_token("text_secondary")
            self._status_pill.setProperty("pillState", "cloud")
        repolish_widget(self._status_pill)

    # ------------------------------------------------------------------
    # Message Feed Management & Streaming Updates
    # ------------------------------------------------------------------

    def _clear_messages_ui(self) -> None:
        self._streaming_widget_id = None
        for widget in self._message_widgets.values():
            if not shiboken6.isValid(widget):
                continue
            cleanup_fn = getattr(widget, "cleanup", None)
            if callable(cleanup_fn):
                cleanup_fn()
            widget.setParent(None)
            widget.deleteLater()
        self._message_widgets.clear()
        while self._messages_layout.count() > 0:
            item = self._messages_layout.takeAt(0)
            if item is not None and item.widget() is not None:
                w = item.widget()
                assert w is not None
                w.setParent(None)
                w.deleteLater()

    def set_messages(self, messages: Sequence[ChatMessage]) -> None:
        """Rebuild the message feed for the selected session cleanly."""
        self._clear_messages_ui()
        has_msgs = len(messages) > 0
        self._welcome_wrapper.setVisible(not has_msgs)
        self._messages_host.setVisible(has_msgs)

        last_assistant: ChatMessage | None = None
        for msg in messages:
            if msg.role == "system":
                continue
            if msg.role == "user":
                card = _UserMessageWidget(
                    msg,
                    self._theme,
                    clipboard_copier=self._clipboard_copier,
                    parent=self._messages_host,
                )
                card.edit_resend_requested.connect(self.edit_resend_requested.emit)
                card.delete_requested.connect(self.delete_message_requested.emit)
                self._messages_layout.addWidget(card)
                self._message_widgets[msg.message_id] = card
            else:
                card_a = _AssistantMessageWidget(
                    msg,
                    self._theme,
                    clipboard_copier=self._clipboard_copier,
                    parent=self._messages_host,
                )
                card_a.regenerate_requested.connect(self.regenerate_requested.emit)
                card_a.delete_requested.connect(self.delete_message_requested.emit)
                card_a.content_height_changed.connect(self._on_message_height_changed)
                self._messages_layout.addWidget(card_a)
                self._message_widgets[msg.message_id] = card_a
                if msg.status == "streaming":
                    self._streaming_widget_id = msg.message_id
                last_assistant = msg

        self._update_footer_telemetry(last_assistant)
        if has_msgs:
            self._sticky_scroll = True
            QTimer.singleShot(0, lambda: self.scroll_to_bottom(force=True))
        else:
            self._scroll_to_bottom_btn.setVisible(False)

    def apply_stream_delta(self, update: StreamingTurnUpdate) -> None:
        """Apply incremental streaming delta to the active assistant widget with zero full rebuild."""
        widget = self._message_widgets.get(update.message_id)
        if isinstance(widget, _AssistantMessageWidget) and shiboken6.isValid(widget):
            self._streaming_widget_id = update.message_id
            widget.append_stream_delta(update)
            if self._sticky_scroll:
                self.scroll_to_bottom(force=False)

    def finish_stream_message(self, message: ChatMessage) -> None:
        widget = self._message_widgets.get(message.message_id)
        if isinstance(widget, _AssistantMessageWidget) and shiboken6.isValid(widget):
            widget.finish_message(message)
        if self._streaming_widget_id == message.message_id:
            self._streaming_widget_id = None
        self._update_footer_telemetry(message)
        if self._sticky_scroll:
            self.scroll_to_bottom(force=False)

    def set_generating(self, generating: bool) -> None:
        self._generating = bool(generating)
        self._send_btn.setVisible(not self._generating)
        self._stop_btn.setVisible(self._generating)
        self._update_send_enabled()

    def show_notice(self, text: str, *, is_error: bool = False, show_settings_cta: bool = False) -> None:
        cleaned = text.strip()
        if not cleaned:
            self.clear_notice()
            return
        self._notice_label.setText(cleaned)
        if "offline_privacy_lock_active" in cleaned or "纯离线隐私锁" in cleaned:
            kind = "offline"
        elif is_error:
            kind = "error"
        else:
            kind = "info"
        self._notice_banner.setProperty("bannerKind", kind)
        self._notice_settings_btn.setVisible(show_settings_cta)
        self._notice_banner.setVisible(True)
        repolish_widget(self._notice_banner)

    def clear_notice(self) -> None:
        self._notice_banner.setVisible(False)
        self._notice_label.setText("")

    def cleanup(self) -> None:
        for widget in self._message_widgets.values():
            if shiboken6.isValid(widget):
                cleanup_fn = getattr(widget, "cleanup", None)
                if callable(cleanup_fn):
                    cleanup_fn()

    # ------------------------------------------------------------------
    # Sticky Scroll & Floating Chip Positioning
    # ------------------------------------------------------------------

    def scroll_to_bottom(self, *, force: bool = False) -> None:
        if not shiboken6.isValid(self._scroll_area):
            return
        vbar = self._scroll_area.verticalScrollBar()
        if vbar is None:
            return
        if force:
            self._sticky_scroll = True
            self._scroll_to_bottom_btn.setVisible(False)
        if self._sticky_scroll:
            self._programmatic_scroll = True
            try:
                vbar.setValue(vbar.maximum())
            finally:
                self._programmatic_scroll = False

    def _reposition_jump_chip(self) -> None:
        vp = self._scroll_area.viewport()
        if vp is None:
            return
        self._scroll_to_bottom_btn.adjustSize()
        bw = self._scroll_to_bottom_btn.width()
        bh = self._scroll_to_bottom_btn.height()
        x = max(8, (vp.width() - bw) // 2)
        y = max(8, vp.height() - bh - 12)
        self._scroll_to_bottom_btn.move(x, y)

    def _on_scroll_value_changed(self, value: int) -> None:
        if self._programmatic_scroll:
            return
        vbar = self._scroll_area.verticalScrollBar()
        if vbar is None:
            return
        distance = vbar.maximum() - value
        if distance > STICKY_SCROLL_THRESHOLD_PX:
            self._sticky_scroll = False
            self._reposition_jump_chip()
            self._scroll_to_bottom_btn.setVisible(True)
            self._scroll_to_bottom_btn.raise_()
        else:
            self._sticky_scroll = True
            self._scroll_to_bottom_btn.setVisible(False)

    def _on_scroll_range_changed(self, _minimum: int, _maximum: int) -> None:
        if self._sticky_scroll:
            self.scroll_to_bottom(force=False)
        elif self._scroll_to_bottom_btn.isVisible():
            self._reposition_jump_chip()

    def _on_message_height_changed(self) -> None:
        if self._sticky_scroll:
            self.scroll_to_bottom(force=False)

    def _sync_reading_margins(self) -> None:
        avail_w = max(0, int(self._scroll_area.viewport().width() or self.width()))
        side_margin = max(20, (avail_w - MAX_READING_WIDTH_PX) // 2)
        self._feed_layout.setContentsMargins(side_margin, 18, side_margin, 20)
        comp_layout = getattr(self, "_composer_shell_layout", None)
        if comp_layout is not None:
            comp_layout.setContentsMargins(side_margin, 8, side_margin, 14)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if watched is self._scroll_area.viewport() and event.type() == QEvent.Type.Resize:
            self._sync_reading_margins()
            if hasattr(self, "_scroll_to_bottom_btn") and self._scroll_to_bottom_btn.isVisible():
                self._reposition_jump_chip()
        elif watched is getattr(self, "_composer_edit", None):
            if event.type() == QEvent.Type.FocusIn:
                self._composer_card.setProperty("focused", True)
                repolish_widget(self._composer_card)
            elif event.type() == QEvent.Type.FocusOut:
                self._composer_card.setProperty("focused", False)
                repolish_widget(self._composer_card)
        return super().eventFilter(watched, event)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._sync_reading_margins()
        if self._scroll_to_bottom_btn.isVisible():
            self._reposition_jump_chip()

    # ------------------------------------------------------------------
    # Internal Handlers
    # ------------------------------------------------------------------

    def _update_footer_telemetry(self, msg: ChatMessage | None) -> None:
        if msg is None:
            self._footer_label.setText("Enter 发送")
            return
        parts: list[str] = []
        if msg.total_tokens is not None and msg.total_tokens > 0:
            parts.append(f"上次 {msg.total_tokens} tok")
        dur = format_duration_label(msg.latency_ms)
        if dur:
            parts.append(dur)
        self._footer_label.setText(" · ".join(parts) if parts else "Enter 发送")

    def _update_send_enabled(self) -> None:
        has_text = bool(self._composer_edit.toPlainText().strip())
        self._send_btn.setEnabled(has_text and not self._generating)

    def _on_provider_combo_changed(self, idx: int) -> None:
        if self._syncing_combos or idx < 0:
            return
        pid = str(self._provider_combo.itemData(idx) or "").strip()
        if pid:
            self.provider_changed.emit(pid)

    def _on_model_text_changed(self, text: str) -> None:
        if self._syncing_combos:
            return
        cleaned = text.strip()
        if cleaned:
            self.model_changed.emit(cleaned)

    def _on_starter_clicked(self, prompt: str) -> None:
        self._composer_edit.setPlainText(prompt)
        self._composer_edit.setFocus()
        cursor = self._composer_edit.textCursor()
        cursor.movePosition(cursor.MoveOperation.End)
        self._composer_edit.setTextCursor(cursor)

    def _on_send_triggered(self) -> None:
        if self._generating:
            return
        text = self._composer_edit.toPlainText().strip()
        if not text:
            return
        self._composer_edit.clear()
        self.clear_notice()
        self.send_message_requested.emit(text)


__all__ = [
    "AiWorkbenchMainPanel",
    "ChatComposerTextEdit",
    "STICKY_SCROLL_THRESHOLD_PX",
]
