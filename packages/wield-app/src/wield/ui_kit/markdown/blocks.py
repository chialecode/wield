"""Zero-WebView native Qt Widgets for Block-Sealed streaming Markdown, Code, Math & Thinking.

Strictly enforces all 4 POC-2 engineering laws (`docs/research/2026-12-06-poc-2-streaming-markdown-ziamath.md`):
1. NO bulk descendant QSS on the message feed or block widgets — styled exclusively via
   token-driven `QPalette`, `QFont`, `QFrame`, and lightweight `QPainter` card/rail chrome.
2. `Qt.WidgetAttribute.WA_StaticContents` enabled on the message feed and all sealed blocks.
3. Read-only code blocks enforce `setUndoRedoEnabled(False)`, default `LineWrapMode.NoWrap`
   (with wrap toggle), 8-line quantized streaming height growth, wheel pass-through, and
   background `QThreadPool` Pygments highlighting via independent `QTextCursor(doc)`.
4. `ziamath` formula rendering locks `ziamath.config.svg2 = False` via `ThreadSafeMathCompiler`
   (512-entry LRU) in `QThreadPool` with SVG 1.1 theme tinting and monospace fallback badges.

Zero `#RRGGBB` hex literals; every color flows from `WieldTheme.tokens` via `parse_theme_color`.
"""

from __future__ import annotations

from collections.abc import Callable
import hashlib
import html
import math
import os
import re
import secrets
import threading
import time
from typing import Any

import markdown_it
from pygments import lex as pygments_lex
from pygments.lexers import get_lexer_by_name, guess_lexer
from pygments.lexers.special import TextLexer
from pygments.styles import get_style_by_name
from PySide6.QtCore import (
    QByteArray,
    QLineF,
    QObject,
    QRectF,
    QRunnable,
    QSize,
    Qt,
    QThreadPool,
    QTimer,
    QUrl,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QGuiApplication,
    QImage,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPalette,
    QPen,
    QPixmap,
    QResizeEvent,
    QTextCharFormat,
    QTextCursor,
    QTextDocument,
    QWheelEvent,
)
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QSizePolicy,
    QTextBrowser,
    QToolButton,
    QVBoxLayout,
    QWidget,
)
import shiboken6

from wield.ui_kit.icons import make_tinted_icon
from wield.ui_kit.markdown.math_renderer import (
    CompiledMathResult,
    ThreadSafeMathCompiler,
    get_shared_math_compiler,
    normalize_svg11_color,
)
from wield.ui_kit.markdown.splitter import (
    BlockKind,
    RenderBlock,
    StreamingBlockSplitter,
    split_inline_math,
)
from wield.ui_kit.theme import WieldTheme
from wield.ui_kit.tokens import MONO_FONT_FAMILY, WieldColorTokens
from wield.ui_kit.widgets import apply_button_variant, parse_token_color

ClipboardCopier = Callable[[str], None]

STREAM_FLUSH_INTERVAL_MS = 33
STREAM_FLUSH_MAX_CHARS = 512

_MD_RENDERER = markdown_it.MarkdownIt("commonmark", {"html": False}).enable("table").enable("strikethrough")
_PYGMENTS_FORMAT_CACHE: dict[bool, dict[Any, QTextCharFormat]] = {}
_PYGMENTS_TOKEN_LOCK = threading.Lock()
_PYGMENTS_TOKEN_KEYS_CACHE: dict[bool, frozenset[Any]] = {}


def parse_theme_color(color_str: str) -> QColor:
    """Parse `#RRGGBB`, `#AARRGGBB`, or CSS `rgba(r, g, b, a)` token strings into a `QColor`."""
    return parse_token_color(color_str)


def to_svg11_color(color_str: str) -> str:
    """Convert any semantic token color string into an SVG 1.1-safe `rgb(r,g,b)` color."""
    col = parse_theme_color(color_str)
    if col.isValid():
        return f"rgb({col.red()},{col.green()},{col.blue()})"
    return normalize_svg11_color(color_str)


def default_clipboard_copy(text: str) -> None:
    """Copy `text` to OS clipboard unless running in quiet test mode (`WIELD_QUIET=1`)."""
    if os.environ.get("WIELD_QUIET", "").strip() == "1":
        return
    clipboard = QGuiApplication.clipboard()
    if clipboard is not None:
        clipboard.setText(text)


def format_duration_label(duration_ms: int) -> str:
    """Format milliseconds into compact human-readable seconds (e.g. `2.4s`)."""
    ms = max(0, int(duration_ms))
    if ms <= 0:
        return ""
    secs = ms / 1000.0
    if secs < 10.0:
        return f"{secs:.1f}s"
    return f"{round(secs)}s"


def _make_ui_font(pt_size: int = 10, *, bold: bool = False) -> QFont:
    font = QFont("Segoe UI Variable Text", pt_size)
    if bold:
        font.setWeight(QFont.Weight.DemiBold)
    return font


def _make_mono_font(pt_size: int = 10) -> QFont:
    font = QFont("Cascadia Code", pt_size)
    font.setStyleHint(QFont.StyleHint.Monospace)
    return font


def _get_pygments_token_keys(is_dark: bool) -> frozenset[Any]:
    """Thread-safe pure-Python lookup of Pygments style token keys (zero Qt GUI objects off-thread)."""
    with _PYGMENTS_TOKEN_LOCK:
        cached = _PYGMENTS_TOKEN_KEYS_CACHE.get(is_dark)
        if cached is not None:
            return cached
    style_name = "monokai" if is_dark else "friendly"
    pyg_style = get_style_by_name(style_name)
    keys = frozenset(tok_type for tok_type, _style_dict in pyg_style)
    with _PYGMENTS_TOKEN_LOCK:
        _PYGMENTS_TOKEN_KEYS_CACHE[is_dark] = keys
    return keys


def _get_pygments_formats(is_dark: bool) -> dict[Any, QTextCharFormat]:
    """Build and cache `QTextCharFormat` map for Pygments tokens (GUI thread only)."""
    cached = _PYGMENTS_FORMAT_CACHE.get(is_dark)
    if cached is not None:
        return cached
    style_name = "monokai" if is_dark else "friendly"
    pyg_style = get_style_by_name(style_name)
    formats: dict[Any, QTextCharFormat] = {}
    for tok_type, style_dict in pyg_style:
        fmt = QTextCharFormat()
        color_hex = style_dict.get("color")
        if color_hex:
            col = QColor(f"#{color_hex}")
            if col.isValid():
                fmt.setForeground(col)
        if style_dict.get("bold"):
            fmt.setFontWeight(QFont.Weight.Bold)
        if style_dict.get("italic"):
            fmt.setFontItalic(True)
        formats[tok_type] = fmt
    _PYGMENTS_FORMAT_CACHE[is_dark] = formats
    return formats


def _make_block_palette(
    *,
    window_bg: QColor | None = None,
    base_bg: QColor | None = None,
    text_fg: QColor | None = None,
    button_bg: QColor | None = None,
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
    if button_bg is not None:
        pal.setColor(QPalette.ColorRole.Button, button_bg)
    return pal


def render_math_svg_to_image(
    svg_text: str,
    width_pt: float,
    height_pt: float,
    dpr: float = 1.5,
) -> QImage:
    """Thread-safe SVG 1.1 -> HiDPI `QImage` rasterizer (`QSvgRenderer`, zero QPixmap off-thread)."""
    if not svg_text:
        return QImage()
    eff_dpr = max(1.0, float(dpr))
    renderer = QSvgRenderer(QByteArray(svg_text.encode("utf-8")))
    if not renderer.isValid():
        return QImage()
    default_sz = renderer.defaultSize()
    logical_w = max(12, math.ceil(max(float(width_pt), float(default_sz.width())) + 4.0))
    logical_h = max(12, math.ceil(max(float(height_pt), float(default_sz.height())) + 4.0))
    phys_w = max(1, math.ceil(logical_w * eff_dpr))
    phys_h = max(1, math.ceil(logical_h * eff_dpr))
    img = QImage(phys_w, phys_h, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(Qt.GlobalColor.transparent)
    painter = QPainter(img)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    renderer.render(painter, QRectF(0.0, 0.0, float(phys_w), float(phys_h)))
    painter.end()
    img.setDevicePixelRatio(eff_dpr)
    return img


def _compute_pygments_spans(code: str, language: str, is_dark: bool) -> list[tuple[int, int, Any]]:
    """Lex `code` via Pygments (thread-safe; pure-Python token keys only, zero Qt GUI objects)."""
    if not code:
        return []
    token_keys = _get_pygments_token_keys(is_dark)
    lang_clean = language.strip().lower()
    lexer: Any = None
    if lang_clean and lang_clean not in {"text", "plaintext", "txt"}:
        try:
            lexer = get_lexer_by_name(lang_clean)
        except Exception:  # noqa: BLE001
            lexer = None
    if lexer is None:
        if lang_clean in {"text", "plaintext", "txt"}:
            lexer = TextLexer()
        else:
            try:
                lexer = guess_lexer(code)
            except Exception:  # noqa: BLE001
                lexer = TextLexer()

    spans: list[tuple[int, int, Any]] = []
    pos = 0
    code_len = len(code)
    for tok_type, tok_val in pygments_lex(code, lexer):
        length = len(tok_val)
        if length <= 0:
            continue
        cur_type = tok_type
        matched: Any = cur_type if cur_type in token_keys else None
        while matched is None and cur_type.parent is not None:
            cur_type = cur_type.parent
            if cur_type in token_keys:
                matched = cur_type
        if matched is not None:
            spans.append((pos, min(pos + length, code_len), matched))
        pos += length
    return spans


class _PygmentsSignals(QObject):
    finished = Signal(int, bool, object)  # generation, is_dark, spans


class _PygmentsRunnable(QRunnable):
    """Background `QThreadPool` Pygments worker keeping syntax lexing off the GUI thread."""

    def __init__(
        self,
        generation: int,
        code: str,
        language: str,
        is_dark: bool,
        signals: _PygmentsSignals,
    ) -> None:
        super().__init__()
        self._generation = generation
        self._code = code
        self._language = language
        self._is_dark = is_dark
        self._signals = signals

    def run(self) -> None:
        try:
            spans = _compute_pygments_spans(self._code, self._language, self._is_dark)
            self._signals.finished.emit(self._generation, self._is_dark, spans)
        finally:
            self._signals.deleteLater()


class _MathSignals(QObject):
    finished = Signal(int, object, object)  # generation, CompiledMathResult, QImage | None


class _MathRunnable(QRunnable):
    """Background `QThreadPool` `ziamath` + SVG 1.1 rasterizer worker."""

    def __init__(
        self,
        generation: int,
        tex: str,
        color: str,
        size: float,
        inline: bool,
        dpr: float,
        compiler: ThreadSafeMathCompiler,
        signals: _MathSignals,
    ) -> None:
        super().__init__()
        self._generation = generation
        self._tex = tex
        self._color = color
        self._size = size
        self._inline = inline
        self._dpr = dpr
        self._compiler = compiler
        self._signals = signals

    def run(self) -> None:
        try:
            res = self._compiler.compile_svg(self._tex, color=self._color, size=self._size, inline=self._inline)
            img: QImage | None = None
            if res.ok and res.svg:
                rendered = render_math_svg_to_image(res.svg, res.width_pt, res.height_pt, self._dpr)
                if not rendered.isNull():
                    img = rendered
            self._signals.finished.emit(self._generation, res, img)
        finally:
            self._signals.deleteLater()


class _InlineMathBatchSignals(QObject):
    finished = Signal(int, object)  # generation, dict[str, QImage]


class _InlineMathBatchRunnable(QRunnable):
    """Background batch compiler for inline math formulas inside a sealed paragraph."""

    def __init__(
        self,
        generation: int,
        formulas: tuple[str, ...],
        color: str,
        dpr: float,
        compiler: ThreadSafeMathCompiler,
        signals: _InlineMathBatchSignals,
    ) -> None:
        super().__init__()
        self._generation = generation
        self._formulas = formulas
        self._color = color
        self._dpr = dpr
        self._compiler = compiler
        self._signals = signals

    def run(self) -> None:
        try:
            rendered_map: dict[str, QImage] = {}
            for tex in self._formulas:
                res = self._compiler.compile_svg(tex, color=self._color, size=15.0, inline=True)
                if res.ok and res.svg:
                    img = render_math_svg_to_image(res.svg, res.width_pt, res.height_pt, self._dpr)
                    if not img.isNull():
                        rendered_map[tex] = img
            self._signals.finished.emit(self._generation, rendered_map)
        finally:
            self._signals.deleteLater()


class _RoundedCardFrame(QFrame):
    """Lightweight QPainter rounded surface card (zero QSS proxy tax on message feed)."""

    def __init__(
        self,
        *,
        radius: float = 10.0,
        left_rail_width: float = 0.0,
        header_height: float = 0.0,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._radius = float(radius)
        self._left_rail_width = float(left_rail_width)
        self._header_height = float(header_height)
        self._fill_color = QColor(Qt.GlobalColor.transparent)
        self._border_color = QColor(Qt.GlobalColor.transparent)
        self._rail_color = QColor(Qt.GlobalColor.transparent)
        self._header_fill_color = QColor(Qt.GlobalColor.transparent)
        self._header_divider_color = QColor(Qt.GlobalColor.transparent)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, False)

    def set_card_colors(
        self,
        *,
        fill: QColor,
        border: QColor,
        rail: QColor | None = None,
        header_fill: QColor | None = None,
        header_divider: QColor | None = None,
    ) -> None:
        self._fill_color = QColor(fill)
        self._border_color = QColor(border)
        if rail is not None:
            self._rail_color = QColor(rail)
        if header_fill is not None:
            self._header_fill_color = QColor(header_fill)
        if header_divider is not None:
            self._header_divider_color = QColor(header_divider)
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        clip_path = QPainterPath()
        clip_path.addRoundedRect(rect, self._radius, self._radius)

        if self._fill_color.alpha() > 0:
            painter.fillPath(clip_path, self._fill_color)

        if self._header_height > 0.0 and self._header_fill_color.alpha() > 0:
            painter.save()
            painter.setClipPath(clip_path)
            hdr_rect = QRectF(rect.left(), rect.top(), rect.width(), self._header_height)
            painter.fillRect(hdr_rect, self._header_fill_color)
            if self._header_divider_color.alpha() > 0:
                painter.setPen(QPen(self._header_divider_color, 1.0))
                y_line = rect.top() + self._header_height
                painter.drawLine(QLineF(rect.left(), y_line, rect.right(), y_line))
            painter.restore()

        if self._border_color.alpha() > 0:
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(self._border_color, 1.0))
            painter.drawPath(clip_path)

        if self._left_rail_width > 0.0 and self._rail_color.alpha() > 0:
            rail_rect = QRectF(
                rect.left() + 12.0,
                rect.top() + 38.0,
                self._left_rail_width,
                max(0.0, rect.height() - 48.0),
            )
            if rail_rect.height() > 4.0:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(self._rail_color)
                painter.drawRoundedRect(rail_rect, 1.25, 1.25)
        painter.end()


class ThinkingBlockWidget(_RoundedCardFrame):
    """DeepSeek / Claude inspired borderless collapsible reasoning card with live stopwatch & left rail."""

    toggled_collapsed = Signal(bool)

    def __init__(
        self,
        theme: WieldTheme,
        *,
        block_id: int = 0,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(radius=10.0, left_rail_width=2.0, parent=parent)
        self._theme = theme
        self.block_id = block_id
        self._sealed = False
        self._collapsed = False
        self._started_s = time.perf_counter()
        self._duration_ms = 0
        self._current_text = ""

        self.setObjectName("WieldThinkingBlock")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 6, 10, 8)
        layout.setSpacing(6)

        header_row = QHBoxLayout()
        header_row.setContentsMargins(0, 0, 0, 0)
        header_row.setSpacing(6)

        self._toggle_btn = QToolButton(self)
        self._toggle_btn.setObjectName("WieldThinkingToggleBtn")
        self._toggle_btn.setAutoRaise(True)
        self._toggle_btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self._toggle_btn.setIconSize(QSize(14, 14))
        self._toggle_btn.setFont(_make_ui_font(9, bold=True))
        self._toggle_btn.setText("正在思考...")
        self._toggle_btn.setAccessibleName("展开或折叠思考过程")
        self._toggle_btn.setToolTip("点击展开或收起模型推理过程")
        apply_button_variant(self._toggle_btn, "ghost", size="sm")
        self._toggle_btn.clicked.connect(self.toggle_collapse)
        header_row.addWidget(self._toggle_btn, 0, Qt.AlignmentFlag.AlignLeft)
        header_row.addStretch(1)

        self._chevron_btn = QToolButton(self)
        self._chevron_btn.setObjectName("WieldIconButton")
        self._chevron_btn.setAutoRaise(False)
        self._chevron_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._chevron_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._chevron_btn.setIconSize(QSize(14, 14))
        self._chevron_btn.setFixedSize(28, 28)
        self._chevron_btn.setAccessibleName("折叠思考过程指示图标")
        self._chevron_btn.clicked.connect(self.toggle_collapse)
        header_row.addWidget(self._chevron_btn)
        layout.addLayout(header_row)

        self._body_container = QWidget(self)
        body_layout = QVBoxLayout(self._body_container)
        body_layout.setContentsMargins(16, 2, 6, 4)
        body_layout.setSpacing(0)

        self._body_label = QLabel("", self._body_container)
        self._body_label.setFont(_make_ui_font(9))
        self._body_label.setWordWrap(True)
        self._body_label.setTextFormat(Qt.TextFormat.PlainText)
        self._body_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._body_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        body_layout.addWidget(self._body_label)
        layout.addWidget(self._body_container)

        self.apply_theme(theme)

    @property
    def is_sealed(self) -> bool:
        return self._sealed

    @property
    def is_collapsed(self) -> bool:
        return self._collapsed

    @property
    def reasoning_text(self) -> str:
        return self._current_text

    @property
    def header_text(self) -> str:
        return self._toggle_btn.text()

    def apply_theme(self, theme: WieldTheme) -> None:
        self._theme = theme
        t = theme.tokens
        bg = parse_theme_color(t.surface_card if theme.is_dark else t.surface_sidebar)
        border = (
            parse_theme_color(t.border_hairline_solid) if theme.high_contrast else QColor(Qt.GlobalColor.transparent)
        )
        rail = parse_theme_color(t.border_strong_solid if self._sealed else t.accent_primary)
        self.set_card_colors(fill=bg, border=border, rail=rail)

        fg_secondary = parse_theme_color(t.text_secondary)
        fg_muted = parse_theme_color(t.text_muted)
        self._toggle_btn.setPalette(_make_block_palette(text_fg=fg_secondary))
        self._body_label.setPalette(_make_block_palette(text_fg=fg_muted))
        self._refresh_icons()

    def _refresh_icons(self) -> None:
        t = self._theme.tokens
        icon_color = to_svg11_color(t.accent_primary if not self._sealed else t.text_secondary)
        self._toggle_btn.setIcon(make_tinted_icon("brain", icon_color))
        chev_name = "chevron_right" if self._collapsed else "chevron_down"
        self._chevron_btn.setIcon(make_tinted_icon(chev_name, to_svg11_color(t.text_muted)))

    def update_thinking(self, content: str, *, duration_ms: int = 0) -> None:
        """Update active thinking text and live stopwatch while streaming."""
        if self._sealed:
            return
        if duration_ms > 0:
            self._duration_ms = int(duration_ms)
        else:
            self._duration_ms = max(0, int((time.perf_counter() - self._started_s) * 1000.0))
        dur_str = format_duration_label(self._duration_ms)
        header = f"正在思考 · {dur_str}" if dur_str else "正在思考..."
        if self._toggle_btn.text() != header:
            self._toggle_btn.setText(header)
        if content != self._current_text:
            self._current_text = content
            self._body_label.setText(content)

    def seal_thinking(
        self,
        content: str,
        *,
        duration_ms: int | None = None,
        collapse: bool = True,
    ) -> None:
        """Freeze thinking content, record duration, and collapse by default."""
        if self._sealed:
            return
        if content != self._current_text:
            self._current_text = content
            self._body_label.setText(content)
        if duration_ms is not None:
            self._duration_ms = max(0, int(duration_ms))
        elif self._duration_ms <= 0:
            self._duration_ms = max(0, int((time.perf_counter() - self._started_s) * 1000.0))
        dur_str = format_duration_label(self._duration_ms)
        self._toggle_btn.setText(f"思考过程 · {dur_str}" if dur_str else "思考过程")
        self._sealed = True
        self.setAttribute(Qt.WidgetAttribute.WA_StaticContents, True)
        self.set_collapsed(collapse)
        self.apply_theme(self._theme)

    def set_collapsed(self, collapsed: bool) -> None:
        self._collapsed = bool(collapsed)
        self._body_container.setVisible(not self._collapsed)
        self._refresh_icons()
        self.updateGeometry()
        self.toggled_collapsed.emit(self._collapsed)

    def toggle_collapse(self) -> None:
        self.set_collapsed(not self._collapsed)


class _CodePlainTextEdit(QPlainTextEdit):
    """Read-only code editor with wheel pass-through so outer conversation scrolls effortlessly."""

    def wheelEvent(self, event: QWheelEvent) -> None:
        vbar = self.verticalScrollBar()
        if vbar is None or vbar.maximum() == 0:
            event.ignore()
            return
        delta_y = event.angleDelta().y()
        if (delta_y > 0 and vbar.value() <= vbar.minimum()) or (delta_y < 0 and vbar.value() >= vbar.maximum()):
            event.ignore()
            return
        super().wheelEvent(event)


class CodeBlockWidget(_RoundedCardFrame):
    """Native code block card with rounded header band, crafted ghost buttons, and async Pygments."""

    copied = Signal(str)

    def __init__(
        self,
        theme: WieldTheme,
        *,
        block_id: int = 0,
        language: str = "",
        clipboard_copier: ClipboardCopier | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(radius=10.0, header_height=36.0, parent=parent)
        self._theme = theme
        self.block_id = block_id
        self._language = (language or "text").strip() or "text"
        self._clipboard_copier = clipboard_copier if clipboard_copier is not None else default_clipboard_copy
        self._sealed = False
        self._current_text = ""
        self._last_line_count = -1
        self._wrap_enabled = False
        self._highlight_gen = 0
        self._highlighted = False

        self.setObjectName("WieldCodeBlock")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(1, 1, 1, 1)
        layout.setSpacing(0)

        self._header = QFrame(self)
        self._header.setObjectName("WieldCodeBlockHeader")
        self._header.setAutoFillBackground(False)
        self._header.setFixedHeight(36)
        h_layout = QHBoxLayout(self._header)
        h_layout.setContentsMargins(14, 0, 8, 0)
        h_layout.setSpacing(6)

        self._lang_label = QLabel(f"{self._language} · 0 行", self._header)
        self._lang_label.setFont(_make_mono_font(9))
        h_layout.addWidget(self._lang_label)
        h_layout.addStretch(1)

        self._wrap_btn = QToolButton(self._header)
        self._wrap_btn.setObjectName("WieldCodeWrapBtn")
        self._wrap_btn.setAutoRaise(True)
        self._wrap_btn.setCheckable(True)
        self._wrap_btn.setFont(_make_ui_font(9))
        self._wrap_btn.setText("换行")
        self._wrap_btn.setAccessibleName("切换代码自动换行")
        self._wrap_btn.setToolTip("切换长代码行自动换行")
        apply_button_variant(self._wrap_btn, "ghost", size="sm")
        self._wrap_btn.toggled.connect(self.set_word_wrap)
        h_layout.addWidget(self._wrap_btn)

        self._copy_btn = QToolButton(self._header)
        self._copy_btn.setObjectName("WieldCodeCopyBtn")
        self._copy_btn.setAutoRaise(True)
        self._copy_btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self._copy_btn.setFont(_make_ui_font(9))
        self._copy_btn.setIconSize(QSize(13, 13))
        self._copy_btn.setText("复制")
        self._copy_btn.setAccessibleName("复制代码块")
        self._copy_btn.setToolTip("复制完整代码到剪贴板")
        apply_button_variant(self._copy_btn, "ghost", size="sm")
        self._copy_btn.clicked.connect(self.copy_code)
        h_layout.addWidget(self._copy_btn)
        layout.addWidget(self._header)

        self.editor = _CodePlainTextEdit(self)
        self.editor.setObjectName("WieldCodeEditor")
        self.editor.setReadOnly(True)
        self.editor.setUndoRedoEnabled(False)
        self.editor.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.editor.setFrameShape(QFrame.Shape.NoFrame)
        self.editor.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.editor.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.editor.setFont(_make_mono_font(10))
        self.editor.document().setDocumentMargin(12.0)
        layout.addWidget(self.editor)

        self._copy_reset_timer = QTimer(self)
        self._copy_reset_timer.setSingleShot(True)
        self._copy_reset_timer.setInterval(1500)
        self._copy_reset_timer.timeout.connect(self._reset_copy_feedback)

        self.apply_theme(theme)
        self._fit_height(1)

    @property
    def language(self) -> str:
        return self._language

    @property
    def code_text(self) -> str:
        return self._current_text

    @property
    def is_sealed(self) -> bool:
        return self._sealed

    @property
    def copy_button(self) -> QToolButton:
        return self._copy_btn

    @property
    def wrap_button(self) -> QToolButton:
        return self._wrap_btn

    def apply_theme(self, theme: WieldTheme) -> None:
        self._theme = theme
        t = theme.tokens
        card_bg = parse_theme_color(t.surface_card if theme.is_dark else t.surface_sidebar)
        header_bg = parse_theme_color(t.surface_sidebar if theme.is_dark else t.surface_rail)
        border = parse_theme_color(t.border_hairline_solid)
        fg_primary = parse_theme_color(t.text_primary)
        fg_secondary = parse_theme_color(t.text_secondary)

        self.set_card_colors(
            fill=card_bg,
            border=border,
            header_fill=header_bg,
            header_divider=border,
        )
        self._lang_label.setPalette(_make_block_palette(text_fg=fg_secondary))
        self._wrap_btn.setPalette(_make_block_palette(text_fg=fg_secondary))
        self._copy_btn.setPalette(_make_block_palette(text_fg=fg_secondary))

        editor_pal = _make_block_palette(
            window_bg=QColor(Qt.GlobalColor.transparent),
            base_bg=QColor(Qt.GlobalColor.transparent),
            text_fg=fg_primary,
        )
        self.editor.setPalette(editor_pal)
        self.editor.viewport().setPalette(editor_pal)
        self.editor.viewport().setAutoFillBackground(False)

        self._refresh_copy_icon(copied=self._copy_reset_timer.isActive())
        if self._sealed and self._current_text:
            self._schedule_highlight()

    def _refresh_copy_icon(self, *, copied: bool) -> None:
        t = self._theme.tokens
        if copied:
            self._copy_btn.setIcon(make_tinted_icon("check", to_svg11_color(t.status_ok)))
            self._copy_btn.setText("已复制")
        else:
            self._copy_btn.setIcon(make_tinted_icon("copy", to_svg11_color(t.text_secondary)))
            self._copy_btn.setText("复制")

    def copy_code(self) -> None:
        self._clipboard_copier(self._current_text)
        self._refresh_copy_icon(copied=True)
        self._copy_reset_timer.start()
        self.copied.emit(self._current_text)

    def _reset_copy_feedback(self) -> None:
        if not shiboken6.isValid(self):
            return
        self._refresh_copy_icon(copied=False)

    def set_word_wrap(self, enabled: bool) -> None:
        self._wrap_enabled = bool(enabled)
        mode = QPlainTextEdit.LineWrapMode.WidgetWidth if self._wrap_enabled else QPlainTextEdit.LineWrapMode.NoWrap
        self.editor.setLineWrapMode(mode)
        if self._wrap_btn.isChecked() != self._wrap_enabled:
            self._wrap_btn.setChecked(self._wrap_enabled)
        lines = self._current_text.count("\n") + (1 if self._current_text else 1)
        self._fit_height(lines)

    def update_code(self, full_code: str) -> None:
        """Incrementally append code during active streaming with 8-line stepped height growth."""
        if self._sealed or full_code == self._current_text:
            return
        if full_code.startswith(self._current_text):
            delta = full_code[len(self._current_text) :]
            if delta:
                cursor = QTextCursor(self.editor.document())
                cursor.movePosition(QTextCursor.MoveOperation.End)
                cursor.insertText(delta)
        else:
            self.editor.setPlainText(full_code)
        self._current_text = full_code
        line_count = full_code.count("\n") + (1 if full_code else 0)
        if line_count != self._last_line_count:
            self._last_line_count = line_count
            self._lang_label.setText(f"{self._language} · {line_count} 行")
            # POC-2 Law 3: quantize height in 8-line steps during streaming to avoid per-token thrash.
            quantized = max(8, ((line_count + 7) // 8) * 8)
            self._fit_height(quantized)

    def seal_code(self, final_code: str, *, highlight_sync: bool = False) -> None:
        """Freeze code block, snap to exact line height, and dispatch Pygments highlighting."""
        if self._sealed:
            return
        if final_code != self._current_text:
            self.update_code(final_code)
        exact_lines = final_code.count("\n") + (1 if final_code else 0)
        self._last_line_count = exact_lines
        self._lang_label.setText(f"{self._language} · {exact_lines} 行")
        self._fit_height(max(1, exact_lines))
        self._sealed = True
        self.setAttribute(Qt.WidgetAttribute.WA_StaticContents, True)
        self.editor.viewport().setAttribute(Qt.WidgetAttribute.WA_StaticContents, True)
        if final_code:
            if highlight_sync:
                spans = _compute_pygments_spans(final_code, self._language, self._theme.is_dark)
                self._apply_highlight_spans(spans, self._theme.is_dark)
            else:
                self._schedule_highlight()

    def _schedule_highlight(self) -> None:
        self._highlight_gen += 1
        gen = self._highlight_gen
        signals = _PygmentsSignals()
        signals.finished.connect(self._on_pygments_ready, Qt.ConnectionType.QueuedConnection)
        runnable = _PygmentsRunnable(
            gen,
            self._current_text,
            self._language,
            self._theme.is_dark,
            signals,
        )
        QThreadPool.globalInstance().start(runnable)

    def _on_pygments_ready(self, generation: int, is_dark: bool, spans_obj: object) -> None:
        if not shiboken6.isValid(self) or generation != self._highlight_gen:
            return
        if isinstance(spans_obj, list):
            self._apply_highlight_spans(spans_obj, is_dark)

    def _apply_highlight_spans(self, spans: list[tuple[int, int, Any]], is_dark: bool) -> None:
        """Apply Pygments spans via independent `QTextCursor(doc)` — never touches user selection."""
        if not spans:
            return
        formats = _get_pygments_formats(is_dark)
        doc = self.editor.document()
        max_len = len(self._current_text)
        cursor = QTextCursor(doc)
        cursor.beginEditBlock()
        for start, end, tok_type in spans:
            fmt = formats.get(tok_type)
            if fmt is not None and 0 <= start < end <= max_len:
                cursor.setPosition(start)
                cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
                cursor.setCharFormat(fmt)
        cursor.endEditBlock()
        self._highlighted = True

    def _fit_height(self, line_count: int) -> None:
        fm = self.editor.fontMetrics()
        line_h = max(19, fm.lineSpacing() + 1)
        doc = self.editor.document()
        effective_lines = max(1, line_count, doc.blockCount())
        if self._wrap_enabled and doc.blockCount() > 0:
            effective_lines = max(effective_lines, int(round(doc.size().height())))
        body_h = min(480, max(48, effective_lines * line_h + 28))
        if self.editor.height() != body_h:
            self.editor.setFixedHeight(body_h)
        total_h = body_h + 38
        if self.height() != total_h:
            self.setFixedHeight(total_h)


class MathBlockWidget(_RoundedCardFrame):
    """Display LaTeX block compiled asynchronously via `ziamath` (`svg2=False`) with safe fallback."""

    def __init__(
        self,
        theme: WieldTheme,
        *,
        block_id: int = 0,
        compiler: ThreadSafeMathCompiler | None = None,
        clipboard_copier: ClipboardCopier | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(radius=10.0, parent=parent)
        self._theme = theme
        self.block_id = block_id
        self._compiler = compiler if compiler is not None else get_shared_math_compiler()
        self._clipboard_copier = clipboard_copier if clipboard_copier is not None else default_clipboard_copy
        self._raw_tex = ""
        self._sealed = False
        self._compile_gen = 0
        self.compiled_ok = False
        self.fallback_used = False

        self.setObjectName("WieldMathBlock")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 12, 10, 12)
        layout.setSpacing(8)

        self._label = QLabel("", self)
        self._label.setFont(_make_mono_font(10))
        self._label.setTextFormat(Qt.TextFormat.PlainText)
        self._label.setWordWrap(True)
        self._label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self._label, 1)

        self._copy_btn = QToolButton(self)
        self._copy_btn.setObjectName("WieldIconButton")
        self._copy_btn.setAutoRaise(False)
        self._copy_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._copy_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._copy_btn.setIconSize(QSize(14, 14))
        self._copy_btn.setFixedSize(28, 28)
        self._copy_btn.setAccessibleName("复制公式 LaTeX 源码")
        self._copy_btn.setToolTip("复制 LaTeX 源码")
        self._copy_btn.clicked.connect(self._copy_tex)
        layout.addWidget(self._copy_btn, 0, Qt.AlignmentFlag.AlignTop)

        self._copy_reset_timer = QTimer(self)
        self._copy_reset_timer.setSingleShot(True)
        self._copy_reset_timer.setInterval(1400)
        self._copy_reset_timer.timeout.connect(self._reset_copy_icon)

        self.setMinimumHeight(52)
        self.apply_theme(theme)

    @property
    def is_sealed(self) -> bool:
        return self._sealed

    @property
    def raw_tex(self) -> str:
        return self._raw_tex

    def _effective_dpr(self) -> float:
        dpr = float(self.devicePixelRatioF()) if hasattr(self, "devicePixelRatioF") else 1.0
        return max(1.5, dpr)

    def apply_theme(self, theme: WieldTheme) -> None:
        self._theme = theme
        t = theme.tokens
        bg = parse_theme_color(t.surface_card if theme.is_dark else t.surface_sidebar)
        border = (
            parse_theme_color(t.border_hairline_solid) if theme.high_contrast else QColor(Qt.GlobalColor.transparent)
        )
        fg = parse_theme_color(t.text_primary)
        self.set_card_colors(fill=bg, border=border)
        self._label.setPalette(_make_block_palette(text_fg=fg))
        self._refresh_copy_icon(copied=self._copy_reset_timer.isActive())
        if self._sealed and self._raw_tex:
            self._schedule_compile()

    def _refresh_copy_icon(self, *, copied: bool) -> None:
        t = self._theme.tokens
        if copied:
            self._copy_btn.setIcon(make_tinted_icon("check", to_svg11_color(t.status_ok)))
        else:
            self._copy_btn.setIcon(make_tinted_icon("copy", to_svg11_color(t.text_muted)))

    def _copy_tex(self) -> None:
        self._clipboard_copier(self._raw_tex)
        self._refresh_copy_icon(copied=True)
        self._copy_reset_timer.start()

    def _reset_copy_icon(self) -> None:
        if shiboken6.isValid(self):
            self._refresh_copy_icon(copied=False)

    def update_preview(self, tex: str) -> None:
        if self._sealed:
            return
        self._raw_tex = tex
        self._label.setPixmap(QPixmap())
        self._label.setText(tex)
        self.setFixedHeight(max(46, self._label.sizeHint().height() + 24))

    def seal_math(self, tex: str, *, sync: bool = False) -> None:
        if self._sealed:
            return
        self._raw_tex = tex
        self._sealed = True
        self.setAttribute(Qt.WidgetAttribute.WA_StaticContents, True)
        if sync:
            color = to_svg11_color(self._theme.tokens.text_primary)
            res = self._compiler.compile_svg(tex, color=color, size=18.0, inline=False)
            img = (
                render_math_svg_to_image(res.svg, res.width_pt, res.height_pt, self._effective_dpr())
                if res.ok and res.svg
                else None
            )
            self._apply_result(res, img)
        else:
            self._label.setText(tex)
            self._schedule_compile()

    def _schedule_compile(self) -> None:
        self._compile_gen += 1
        gen = self._compile_gen
        color = to_svg11_color(self._theme.tokens.text_primary)
        signals = _MathSignals()
        signals.finished.connect(self._on_compiled, Qt.ConnectionType.QueuedConnection)
        runnable = _MathRunnable(
            gen,
            self._raw_tex,
            color,
            18.0,
            False,
            self._effective_dpr(),
            self._compiler,
            signals,
        )
        QThreadPool.globalInstance().start(runnable)

    def _on_compiled(self, generation: int, result_obj: object, img_obj: object) -> None:
        if not shiboken6.isValid(self) or generation != self._compile_gen:
            return
        if isinstance(result_obj, CompiledMathResult):
            img = img_obj if isinstance(img_obj, QImage) else None
            self._apply_result(result_obj, img)

    def _apply_result(self, result: CompiledMathResult, pre_rendered: QImage | None) -> None:
        dpr = self._effective_dpr()
        if result.ok and pre_rendered is not None and not pre_rendered.isNull():
            pix = QPixmap.fromImage(pre_rendered)
            pix.setDevicePixelRatio(dpr)
            self._label.setText("")
            self._label.setPixmap(pix)
            logical_h = max(52, math.ceil(pre_rendered.height() / dpr) + 28)
            self.setFixedHeight(logical_h)
            self.compiled_ok = True
            self.fallback_used = False
            return

        self.compiled_ok = False
        self.fallback_used = True
        self._label.setPixmap(QPixmap())
        self._label.setText(f"[公式源码] {result.raw_tex}")
        self.setFixedHeight(max(52, self._label.sizeHint().height() + 28))


def _build_prose_css(tokens: WieldColorTokens) -> str:
    return (
        "<style>"
        f"body {{ color: {tokens.text_primary}; margin: 0; padding: 0; }}"
        "p, li { line-height: 1.68; margin: 4px 0; }"
        "ul, ol { margin: 5px 0 5px 18px; }"
        "h1 { font-size: 18px; font-weight: 600; margin: 10px 0 5px 0; }"
        "h2 { font-size: 16px; font-weight: 600; margin: 9px 0 4px 0; }"
        "h3, h4 { font-size: 14px; font-weight: 600; margin: 7px 0 3px 0; }"
        f"a {{ color: {tokens.accent_primary}; text-decoration: none; }}"
        f"code {{ font-family: {MONO_FONT_FAMILY}; background-color: {tokens.surface_input}; "
        f"color: {tokens.text_primary}; padding: 2px 5px; }}"
        f"blockquote {{ border-left: 3px solid {tokens.border_strong_solid}; "
        f"color: {tokens.text_secondary}; margin: 6px 0; padding: 3px 12px; }}"
        f"hr {{ border: none; border-top: 1px solid {tokens.border_hairline_solid}; }}"
        "</style>"
    )


def _build_table_css(tokens: WieldColorTokens) -> str:
    return (
        "<style>"
        f"body {{ color: {tokens.text_primary}; margin: 0; }}"
        "table { border-collapse: collapse; width: 100%; }"
        f"th, td {{ border-bottom: 1px solid {tokens.border_hairline_solid}; padding: 8px 12px; text-align: left; }}"
        f"th {{ background-color: {tokens.surface_sidebar}; color: {tokens.text_secondary}; font-weight: 600; }}"
        "</style>"
    )


class _SafeMarkdownBrowser(QTextBrowser):
    """Read-only `QTextBrowser` blocking link navigation and all non-`math://` resource loads."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setReadOnly(True)
        self.setUndoRedoEnabled(False)
        self.setOpenExternalLinks(False)
        self.setOpenLinks(False)

    def loadResource(self, type: int, name: QUrl | str) -> Any:  # noqa: A002
        url = name if isinstance(name, QUrl) else QUrl(str(name))
        if url.scheme().lower() == "math":
            return super().loadResource(type, url)
        return None


class ParagraphBlockWidget(_SafeMarkdownBrowser):
    """Prose / heading / list / blockquote widget rendered via `markdown-it-py` + inline math."""

    def __init__(
        self,
        theme: WieldTheme,
        *,
        block_id: int = 0,
        compiler: ThreadSafeMathCompiler | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._theme = theme
        self.block_id = block_id
        self._compiler = compiler if compiler is not None else get_shared_math_compiler()
        self._sealed = False
        self._raw_markdown = ""
        self._inline_math_images: dict[str, QImage] = {}
        self._inline_gen = 0
        self._last_text_width = 0.0

        self.setObjectName("WieldParagraphBlock")
        self.setFont(_make_ui_font(10))
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setAttribute(Qt.WidgetAttribute.WA_StaticContents, True)
        self.viewport().setAttribute(Qt.WidgetAttribute.WA_StaticContents, True)
        self.viewport().setAutoFillBackground(False)
        self.document().setDocumentMargin(2.0)

        self.apply_theme(theme)
        self.setFixedHeight(28)

    @property
    def is_sealed(self) -> bool:
        return self._sealed

    @property
    def raw_markdown(self) -> str:
        return self._raw_markdown

    def _effective_dpr(self) -> float:
        dpr = float(self.devicePixelRatioF()) if hasattr(self, "devicePixelRatioF") else 1.0
        return max(1.5, dpr)

    def apply_theme(self, theme: WieldTheme) -> None:
        self._theme = theme
        t = theme.tokens
        pal = _make_block_palette(
            window_bg=QColor(Qt.GlobalColor.transparent),
            base_bg=QColor(Qt.GlobalColor.transparent),
            text_fg=parse_theme_color(t.text_primary),
        )
        self.setPalette(pal)
        self.viewport().setPalette(pal)
        if self._raw_markdown:
            self._inline_math_images.clear()
            self._render_html()
            if self._sealed and ("$" in self._raw_markdown or r"\(" in self._raw_markdown):
                self._schedule_inline_math()

    def set_markdown_content(self, text: str) -> None:
        if self._sealed or text == self._raw_markdown:
            return
        self._raw_markdown = text
        self._render_html()

    def seal_markdown(self, text: str) -> None:
        if self._sealed:
            return
        self._raw_markdown = text
        self._sealed = True
        self.setAttribute(Qt.WidgetAttribute.WA_StaticContents, True)
        self._render_html()
        if "$" in text or r"\(" in text:
            self._schedule_inline_math()

    def _schedule_inline_math(self) -> None:
        segments = split_inline_math(self._raw_markdown)
        formulas = tuple(dict.fromkeys(val for kind, val in segments if kind == "math" and val.strip()))
        if not formulas:
            return
        self._inline_gen += 1
        gen = self._inline_gen
        color = to_svg11_color(self._theme.tokens.text_primary)
        signals = _InlineMathBatchSignals()
        signals.finished.connect(self._on_inline_math_ready, Qt.ConnectionType.QueuedConnection)
        runnable = _InlineMathBatchRunnable(
            gen,
            formulas,
            color,
            self._effective_dpr(),
            self._compiler,
            signals,
        )
        QThreadPool.globalInstance().start(runnable)

    def _on_inline_math_ready(self, generation: int, images_obj: object) -> None:
        if not shiboken6.isValid(self) or generation != self._inline_gen:
            return
        if isinstance(images_obj, dict) and images_obj:
            self._inline_math_images = {str(k): v for k, v in images_obj.items() if isinstance(v, QImage)}
            self._render_html()

    def _render_html(self) -> None:
        text = self._raw_markdown
        processed = text
        placeholders: list[tuple[str, str, str]] = []
        dpr = self._effective_dpr()
        if ("$" in text or r"\(" in text) and self._inline_math_images:
            segments = split_inline_math(text)
            parts: list[str] = []
            color_tag = to_svg11_color(self._theme.tokens.text_primary)
            # Per-render cryptographically random ASCII sentinel prevents untrusted LLM output
            # (including HTML entities) from forging placeholders, while tag-aware substitution
            # ensures `<img src="math://..."/>` is never injected inside HTML tag attributes.
            sentinel = f"WLDMATH{secrets.token_hex(8).upper()}"
            while sentinel in text:
                sentinel = f"WLDMATH{secrets.token_hex(8).upper()}"
            for idx, (seg_kind, seg_val) in enumerate(segments):
                if seg_kind == "text":
                    parts.append(seg_val)
                else:
                    token = f"{sentinel}{idx}END"
                    img = self._inline_math_images.get(seg_val)
                    if img is not None and not img.isNull():
                        digest = hashlib.sha256(f"{seg_val}:{color_tag}".encode()).hexdigest()[:16]
                        url = QUrl(f"math://{digest}")
                        self.document().addResource(QTextDocument.ResourceType.ImageResource, url, img)
                        logical_w = max(10, int(round(img.width() / dpr)))
                        logical_h = max(10, int(round(img.height() / dpr)))
                        tag = f'<img src="math://{digest}" width="{logical_w}" height="{logical_h}" />'
                    else:
                        tag = f"<code>{html.escape(seg_val)}</code>"
                    placeholders.append((token, tag, html.escape(seg_val, quote=True)))
                    parts.append(token)
            processed = "".join(parts)

        rendered_body = _MD_RENDERER.render(processed)
        if placeholders:
            chunks = re.split(r"(<[^>]+>)", rendered_body)
            for idx_c, chunk in enumerate(chunks):
                if not chunk:
                    continue
                if chunk.startswith("<") and chunk.endswith(">"):
                    for token, _safe_tag, escaped_raw in placeholders:
                        if token in chunk:
                            chunk = chunk.replace(token, escaped_raw)
                else:
                    for token, safe_tag, _escaped_raw in placeholders:
                        if token in chunk:
                            chunk = chunk.replace(token, safe_tag)
                chunks[idx_c] = chunk
            rendered_body = "".join(chunks)
        full_html = _build_prose_css(self._theme.tokens) + rendered_body
        self.setHtml(full_html)
        self._fit_height()

    def _fit_height(self) -> None:
        avail_w = float(max(220, self.viewport().width() or self.width() or 600))
        if abs(avail_w - self._last_text_width) > 2.0:
            self.document().setTextWidth(avail_w)
            self._last_text_width = avail_w
        doc_h = max(24, math.ceil(self.document().size().height()) + 6)
        if self.height() != doc_h:
            self.setFixedHeight(doc_h)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._fit_height()

    def wheelEvent(self, event: QWheelEvent) -> None:
        event.ignore()


class TableBlockWidget(_RoundedCardFrame):
    """GFM Markdown table card rendered cleanly inside a borderless `QTextBrowser`."""

    def __init__(
        self,
        theme: WieldTheme,
        *,
        block_id: int = 0,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(radius=10.0, parent=parent)
        self._theme = theme
        self.block_id = block_id
        self._sealed = False
        self._raw_markdown = ""

        self.setObjectName("WieldTableBlock")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(0)

        self._browser = _SafeMarkdownBrowser(self)
        self._browser.setFont(_make_ui_font(9))
        self._browser.setFrameShape(QFrame.Shape.NoFrame)
        self._browser.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._browser.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._browser.viewport().setAutoFillBackground(False)
        layout.addWidget(self._browser)

        self.apply_theme(theme)
        self.setFixedHeight(56)

    @property
    def is_sealed(self) -> bool:
        return self._sealed

    def apply_theme(self, theme: WieldTheme) -> None:
        self._theme = theme
        t = theme.tokens
        bg = parse_theme_color(t.surface_card if theme.is_dark else t.surface_canvas)
        border = parse_theme_color(t.border_hairline_solid)
        self.set_card_colors(fill=bg, border=border)
        pal = _make_block_palette(
            window_bg=QColor(Qt.GlobalColor.transparent),
            base_bg=QColor(Qt.GlobalColor.transparent),
            text_fg=parse_theme_color(t.text_primary),
        )
        self._browser.setPalette(pal)
        self._browser.viewport().setPalette(pal)
        if self._raw_markdown:
            self._render()

    def set_table_markdown(self, text: str) -> None:
        if self._sealed or text == self._raw_markdown:
            return
        self._raw_markdown = text
        self._render()

    def seal_table(self, text: str) -> None:
        if self._sealed:
            return
        self._raw_markdown = text
        self._sealed = True
        self.setAttribute(Qt.WidgetAttribute.WA_StaticContents, True)
        self._render()

    def _render(self) -> None:
        table_html = _MD_RENDERER.render(self._raw_markdown)
        self._browser.setHtml(_build_table_css(self._theme.tokens) + table_html)
        avail_w = float(max(260, self._browser.viewport().width() or self.width() - 12 or 580))
        self._browser.document().setTextWidth(avail_w)
        doc_h = max(48, math.ceil(self._browser.document().size().height()) + 14)
        self._browser.setFixedHeight(doc_h)
        self.setFixedHeight(doc_h + 12)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        if self._raw_markdown:
            self._render()

    def wheelEvent(self, event: QWheelEvent) -> None:
        event.ignore()


class MarkdownMessageWidget(QWidget):
    """Block-Sealed streaming Markdown renderer coalescing deltas on a 33ms (~30Hz) `QTimer`."""

    content_height_changed = Signal()

    def __init__(
        self,
        theme: WieldTheme,
        *,
        compiler: ThreadSafeMathCompiler | None = None,
        clipboard_copier: ClipboardCopier | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._theme = theme
        self._compiler = compiler if compiler is not None else get_shared_math_compiler()
        self._clipboard_copier = clipboard_copier if clipboard_copier is not None else default_clipboard_copy

        self.setObjectName("WieldMarkdownMessage")
        self.setAttribute(Qt.WidgetAttribute.WA_StaticContents, True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)

        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(8)

        self._splitter = StreamingBlockSplitter()
        self._thinking_widget: ThinkingBlockWidget | None = None
        self._blocks_by_id: dict[int, QWidget] = {}
        self._active_widget: QWidget | None = None
        self._active_block_id: int | None = None
        self._active_block_kind: BlockKind | None = None

        self._raw_content: str = ""
        self._raw_reasoning: str = ""
        self._reasoning_duration_ms: int = 0
        self._pending_content_chunks: list[str] = []
        self._pending_content_len: int = 0
        self._pending_reasoning_chunks: list[str] = []
        self._streaming: bool = False
        self._cleaned_up: bool = False

        self._flush_timer = QTimer(self)
        self._flush_timer.setSingleShot(True)
        self._flush_timer.setInterval(STREAM_FLUSH_INTERVAL_MS)
        self._flush_timer.timeout.connect(self.flush_pending)

    @property
    def thinking_widget(self) -> ThinkingBlockWidget | None:
        return self._thinking_widget

    @property
    def block_widgets(self) -> list[QWidget]:
        return list(self._blocks_by_id.values())

    @property
    def sealed_block_count(self) -> int:
        return self._splitter.sealed_count

    @property
    def raw_content(self) -> str:
        return self._raw_content

    @property
    def raw_reasoning(self) -> str:
        return self._raw_reasoning

    def cleanup(self) -> None:
        self._cleaned_up = True
        if shiboken6.isValid(self._flush_timer):
            self._flush_timer.stop()

    def _clear_all_blocks(self) -> None:
        if self._flush_timer.isActive():
            self._flush_timer.stop()
        self._pending_content_chunks.clear()
        self._pending_content_len = 0
        self._pending_reasoning_chunks.clear()
        self._splitter = StreamingBlockSplitter()
        self._blocks_by_id.clear()
        self._active_widget = None
        self._active_block_id = None
        self._active_block_kind = None
        self._thinking_widget = None
        while self._layout.count() > 0:
            item = self._layout.takeAt(0)
            if item is None:
                continue
            w = item.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()

    def set_markdown(
        self,
        content: str,
        *,
        reasoning: str = "",
        reasoning_duration_ms: int = 0,
        streaming: bool = False,
    ) -> None:
        """Render a complete or in-progress message cleanly from scratch."""
        self._clear_all_blocks()
        self._raw_content = content
        self._raw_reasoning = reasoning
        self._reasoning_duration_ms = max(0, int(reasoning_duration_ms))
        self._streaming = bool(streaming)

        if reasoning:
            tw = self._ensure_thinking_widget()
            if streaming:
                tw.update_thinking(reasoning, duration_ms=self._reasoning_duration_ms)
            else:
                tw.seal_thinking(reasoning, duration_ms=self._reasoning_duration_ms, collapse=True)

        if content:
            delta = self._splitter.feed(content)
            self._apply_splitter_delta(delta)
        if not streaming:
            end_delta = self._splitter.finish()
            self._apply_splitter_delta(end_delta)
        self.content_height_changed.emit()

    def append_delta(
        self,
        content_delta: str = "",
        *,
        reasoning_delta: str = "",
        reasoning_duration_ms: int = 0,
    ) -> None:
        """Queue incremental streaming tokens for 33ms (~30Hz) coalesced UI updates."""
        if self._cleaned_up:
            return
        self._streaming = True
        if reasoning_duration_ms > 0:
            self._reasoning_duration_ms = max(self._reasoning_duration_ms, int(reasoning_duration_ms))
        if reasoning_delta:
            self._pending_reasoning_chunks.append(reasoning_delta)
        if content_delta:
            self._pending_content_chunks.append(content_delta)
            self._pending_content_len += len(content_delta)

        if self._pending_content_len >= STREAM_FLUSH_MAX_CHARS:
            self.flush_pending()
        elif not self._flush_timer.isActive():
            self._flush_timer.start()

    def flush_pending(self) -> None:
        """Flush buffered streaming deltas into the block tree immediately."""
        if self._cleaned_up or not shiboken6.isValid(self):
            return
        if self._flush_timer.isActive():
            self._flush_timer.stop()

        changed = False
        if self._pending_reasoning_chunks:
            r_chunk = "".join(self._pending_reasoning_chunks)
            self._pending_reasoning_chunks.clear()
            self._raw_reasoning += r_chunk
            tw = self._ensure_thinking_widget()
            tw.update_thinking(self._raw_reasoning, duration_ms=self._reasoning_duration_ms)
            changed = True

        if self._pending_content_chunks:
            c_chunk = "".join(self._pending_content_chunks)
            self._pending_content_chunks.clear()
            self._pending_content_len = 0
            self._raw_content += c_chunk
            # Once final answer prose starts arriving, seal the top thinking card cleanly.
            if self._thinking_widget is not None and not self._thinking_widget.is_sealed and c_chunk.strip():
                self._thinking_widget.seal_thinking(
                    self._raw_reasoning,
                    duration_ms=self._reasoning_duration_ms,
                    collapse=True,
                )
            if not self._splitter.is_finished:
                delta = self._splitter.feed(c_chunk)
                self._apply_splitter_delta(delta)
            changed = True

        if changed:
            self.content_height_changed.emit()

    def finish_stream(
        self,
        final_content: str | None = None,
        *,
        final_reasoning: str | None = None,
        reasoning_duration_ms: int | None = None,
    ) -> None:
        """Flush remaining stream chunks, seal all blocks, and collapse thinking cards."""
        if self._cleaned_up or not shiboken6.isValid(self):
            return
        self.flush_pending()
        self._streaming = False

        if reasoning_duration_ms is not None:
            self._reasoning_duration_ms = max(0, int(reasoning_duration_ms))

        if final_reasoning is not None and final_reasoning != self._raw_reasoning:
            self._raw_reasoning = final_reasoning
            if final_reasoning:
                tw = self._ensure_thinking_widget()
                if not tw.is_sealed:
                    tw.seal_thinking(final_reasoning, duration_ms=self._reasoning_duration_ms, collapse=True)
        elif self._thinking_widget is not None and not self._thinking_widget.is_sealed:
            self._thinking_widget.seal_thinking(
                self._raw_reasoning,
                duration_ms=self._reasoning_duration_ms,
                collapse=True,
            )

        if final_content is not None and final_content != self._raw_content:
            # Reconcile if backend returned non-streaming or normalized final text.
            self.set_markdown(
                final_content,
                reasoning=self._raw_reasoning,
                reasoning_duration_ms=self._reasoning_duration_ms,
                streaming=False,
            )
            return

        if not self._splitter.is_finished:
            end_delta = self._splitter.finish()
            self._apply_splitter_delta(end_delta)
        self.content_height_changed.emit()

    def apply_theme(self, theme: WieldTheme) -> None:
        self._theme = theme
        if self._thinking_widget is not None and shiboken6.isValid(self._thinking_widget):
            self._thinking_widget.apply_theme(theme)
        for widget in self._blocks_by_id.values():
            if not shiboken6.isValid(widget):
                continue
            apply_fn = getattr(widget, "apply_theme", None)
            if callable(apply_fn):
                apply_fn(theme)

    def _ensure_thinking_widget(self) -> ThinkingBlockWidget:
        if self._thinking_widget is None or not shiboken6.isValid(self._thinking_widget):
            tw = ThinkingBlockWidget(self._theme, block_id=0, parent=self)
            self._thinking_widget = tw
            self._layout.insertWidget(0, tw)
        return self._thinking_widget

    def _create_block_widget(self, block: RenderBlock) -> QWidget:
        if block.kind is BlockKind.CODE:
            return CodeBlockWidget(
                self._theme,
                block_id=block.block_id,
                language=block.language,
                clipboard_copier=self._clipboard_copier,
                parent=self,
            )
        if block.kind is BlockKind.THINK:
            return ThinkingBlockWidget(self._theme, block_id=block.block_id, parent=self)
        if block.kind is BlockKind.MATH:
            return MathBlockWidget(
                self._theme,
                block_id=block.block_id,
                compiler=self._compiler,
                clipboard_copier=self._clipboard_copier,
                parent=self,
            )
        if block.kind is BlockKind.TABLE:
            return TableBlockWidget(self._theme, block_id=block.block_id, parent=self)
        return ParagraphBlockWidget(
            self._theme,
            block_id=block.block_id,
            compiler=self._compiler,
            parent=self,
        )

    def _ensure_widget_for_block(self, block: RenderBlock) -> QWidget:
        existing = self._blocks_by_id.get(block.block_id)
        expected_cls: type[QWidget]
        if block.kind is BlockKind.CODE:
            expected_cls = CodeBlockWidget
        elif block.kind is BlockKind.THINK:
            expected_cls = ThinkingBlockWidget
        elif block.kind is BlockKind.MATH:
            expected_cls = MathBlockWidget
        elif block.kind is BlockKind.TABLE:
            expected_cls = TableBlockWidget
        else:
            expected_cls = ParagraphBlockWidget

        if existing is not None and isinstance(existing, expected_cls):
            return existing

        # Replace active widget if block kind upgraded (e.g., paragraph -> GFM table on separator row).
        widget = self._create_block_widget(block)
        if existing is not None:
            idx = self._layout.indexOf(existing)
            self._layout.removeWidget(existing)
            existing.setParent(None)
            existing.deleteLater()
            if idx >= 0:
                self._layout.insertWidget(idx, widget)
            else:
                self._layout.addWidget(widget)
        else:
            self._layout.addWidget(widget)
        self._blocks_by_id[block.block_id] = widget
        return widget

    def _apply_splitter_delta(self, delta: Any) -> None:
        for sealed_block in delta.sealed_blocks:
            widget = self._ensure_widget_for_block(sealed_block)
            if isinstance(widget, CodeBlockWidget):
                widget.seal_code(sealed_block.content)
            elif isinstance(widget, ThinkingBlockWidget):
                widget.seal_thinking(sealed_block.content, collapse=True)
            elif isinstance(widget, MathBlockWidget):
                widget.seal_math(sealed_block.content)
            elif isinstance(widget, TableBlockWidget):
                widget.seal_table(sealed_block.content)
            elif isinstance(widget, ParagraphBlockWidget):
                widget.seal_markdown(sealed_block.content)
            if self._active_block_id == sealed_block.block_id:
                self._active_widget = None
                self._active_block_id = None
                self._active_block_kind = None

        active = delta.active_block
        if active is not None and delta.active_changed:
            widget = self._ensure_widget_for_block(active)
            self._active_widget = widget
            self._active_block_id = active.block_id
            self._active_block_kind = active.kind
            if isinstance(widget, CodeBlockWidget):
                widget.update_code(active.content)
            elif isinstance(widget, ThinkingBlockWidget):
                widget.update_thinking(active.content)
            elif isinstance(widget, MathBlockWidget):
                widget.update_preview(active.content)
            elif isinstance(widget, TableBlockWidget):
                widget.set_table_markdown(active.content)
            elif isinstance(widget, ParagraphBlockWidget):
                widget.set_markdown_content(active.content)


__all__ = [
    "ClipboardCopier",
    "CodeBlockWidget",
    "MarkdownMessageWidget",
    "MathBlockWidget",
    "ParagraphBlockWidget",
    "STREAM_FLUSH_INTERVAL_MS",
    "STREAM_FLUSH_MAX_CHARS",
    "TableBlockWidget",
    "ThinkingBlockWidget",
    "default_clipboard_copy",
    "format_duration_label",
    "parse_theme_color",
    "render_math_svg_to_image",
    "to_svg11_color",
]
