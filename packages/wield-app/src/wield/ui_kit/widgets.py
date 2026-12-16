"""Reusable zero-WebView native Fluent widgets styled strictly via `WieldTheme` tokens.

Strictly free of raw hex color literals and platform `ctypes`/`winreg` imports.
"""

from __future__ import annotations

from collections.abc import Callable
import re
from typing import Literal

from PySide6.QtCore import QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPaintEvent, QPen
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from wield.ui_kit.icons import ColorResolver, make_tinted_icon
from wield.ui_kit.theme import WieldTheme

ButtonVariant = Literal["primary", "secondary", "tonal", "ghost", "danger", "danger-ghost"]
ButtonSize = Literal["sm", "md", "lg"]

_RGBA_TOKEN_RE = re.compile(
    r"^rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*(?:,\s*([0-9]*\.?[0-9]+)\s*)?\)$",
    re.IGNORECASE,
)


def parse_token_color(color_str: str) -> QColor:
    """Parse any `WieldColorTokens` string (hex or CSS `rgba(...)`) into a `QColor`."""
    cleaned = color_str.strip()
    match = _RGBA_TOKEN_RE.match(cleaned)
    if match:
        r = max(0, min(255, int(match.group(1))))
        g = max(0, min(255, int(match.group(2))))
        b = max(0, min(255, int(match.group(3))))
        raw_alpha = match.group(4)
        alpha = max(0, min(255, round(float(raw_alpha) * 255))) if raw_alpha is not None else 255
        return QColor(r, g, b, alpha)
    return QColor(cleaned)


def repolish_widget(widget: QWidget) -> None:
    """Re-apply Qt stylesheet rules after mutating a dynamic property on `widget`."""
    style = widget.style()
    if style is not None:
        style.unpolish(widget)
        style.polish(widget)
    widget.update()


def make_theme_icon_resolver(
    theme: WieldTheme,
    *,
    normal_attr: str = "text_secondary",
    active_attr: str = "text_primary",
    checked_attr: str = "text_primary",
    disabled_attr: str = "text_muted",
    checked_getter: Callable[[], bool] | None = None,
) -> ColorResolver:
    """Build a dynamic `TintedSvgIconEngine` color resolver bound to `WieldTheme`."""

    def _resolve(mode: QIcon.Mode, state: QIcon.State) -> str:
        tokens = theme.tokens
        if mode == QIcon.Mode.Disabled:
            return str(getattr(tokens, disabled_attr))
        is_checked = state == QIcon.State.On or (checked_getter is not None and checked_getter())
        if is_checked:
            return str(getattr(tokens, checked_attr))
        if mode in (QIcon.Mode.Active, QIcon.Mode.Selected):
            return str(getattr(tokens, active_attr))
        return str(getattr(tokens, normal_attr))

    return _resolve


def apply_button_variant(
    button: QPushButton | QToolButton,
    variant: ButtonVariant = "secondary",
    *,
    size: ButtonSize = "md",
) -> None:
    """Apply crafted Wield button tier (`btnVariant`) and size (`btnSize`) properties and repolish."""
    button.setProperty("btnVariant", variant)
    button.setProperty("btnSize", size)
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
    repolish_widget(button)


def _variant_icon_attrs(variant: ButtonVariant) -> tuple[str, str, str]:
    """Return `(normal_attr, active_attr, checked_attr)` token names for a button tier."""
    if variant == "primary":
        return ("accent_cta_text", "accent_cta_text", "accent_cta_text")
    if variant == "tonal":
        return ("accent_primary", "accent_primary", "accent_primary")
    if variant == "secondary":
        return ("text_primary", "text_primary", "accent_primary")
    if variant == "danger":
        return ("status_err", "close_hover_text", "close_hover_text")
    if variant == "danger-ghost":
        return ("text_secondary", "status_err", "status_err")
    return ("text_secondary", "text_primary", "accent_primary")


class WieldButton(QPushButton):
    """Crafted native `QPushButton` supporting 4-tier `btnVariant`, `btnSize`, and live SVG icon."""

    def __init__(
        self,
        text: str = "",
        *,
        variant: ButtonVariant = "secondary",
        size: ButtonSize = "md",
        icon_name: str | None = None,
        icon_size: int = 15,
        theme: WieldTheme | None = None,
        tooltip: str = "",
        accessible_name: str = "",
        object_name: str = "",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(text, parent)
        self._variant: ButtonVariant = variant
        self._size: ButtonSize = size
        self._icon_name: str | None = icon_name
        self._icon_size: int = icon_size
        self._theme: WieldTheme | None = theme

        if object_name:
            self.setObjectName(object_name)
        if tooltip:
            self.setToolTip(tooltip)
        if accessible_name:
            self.setAccessibleName(accessible_name)
        elif text:
            self.setAccessibleName(text)
        if tooltip:
            self.setAccessibleDescription(tooltip)

        self.setIconSize(QSize(icon_size, icon_size))
        apply_button_variant(self, variant, size=size)

        if self._theme is not None:
            self._theme.theme_changed.connect(self._on_theme_changed)
            if self._icon_name:
                self._bind_icon()

    @property
    def variant(self) -> ButtonVariant:
        return self._variant

    def set_variant(self, variant: ButtonVariant, *, size: ButtonSize | None = None) -> None:
        """Switch button tier (and optional size) dynamically."""
        self._variant = variant
        if size is not None:
            self._size = size
        apply_button_variant(self, self._variant, size=self._size)
        if self._icon_name and self._theme is not None:
            self._bind_icon()

    def set_icon_name(self, icon_name: str | None) -> None:
        """Update or clear the theme-tinted SVG icon."""
        self._icon_name = icon_name
        if icon_name and self._theme is not None:
            self._bind_icon()
        else:
            self.setIcon(QIcon())

    def _bind_icon(self) -> None:
        if not self._icon_name or self._theme is None:
            return
        normal_attr, active_attr, checked_attr = _variant_icon_attrs(self._variant)
        resolver = make_theme_icon_resolver(
            self._theme,
            normal_attr=normal_attr,
            active_attr=active_attr,
            checked_attr=checked_attr,
            disabled_attr="text_muted",
            checked_getter=self.isChecked if self.isCheckable() else None,
        )
        self.setIcon(make_tinted_icon(self._icon_name, resolver))
        self.update()

    def _on_theme_changed(self, _resolved: str) -> None:
        if self._icon_name:
            self._bind_icon()


def make_action_button(
    text: str,
    *,
    variant: ButtonVariant = "secondary",
    size: ButtonSize = "md",
    icon_name: str | None = None,
    icon_size: int = 15,
    theme: WieldTheme | None = None,
    tooltip: str = "",
    accessible_name: str = "",
    object_name: str = "",
    parent: QWidget | None = None,
) -> WieldButton:
    """Create a crafted Wield action button with unified `btnVariant` styling and live icon tinting."""
    return WieldButton(
        text,
        variant=variant,
        size=size,
        icon_name=icon_name,
        icon_size=icon_size,
        theme=theme,
        tooltip=tooltip,
        accessible_name=accessible_name,
        object_name=object_name,
        parent=parent,
    )


class WieldInfoTip(QToolButton):
    """Quiet `22x22` circular info icon badge surfacing helpful technical notes on hover/focus."""

    def __init__(
        self,
        tooltip: str,
        *,
        theme: WieldTheme,
        accessible_name: str = "说明",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._theme = theme
        self.setObjectName("WieldInfoTip")
        self.setAutoRaise(False)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.setFixedSize(22, 22)
        self.setIconSize(QSize(13, 13))
        self.setAccessibleName(accessible_name)
        self.set_tooltip_text(tooltip)

        self._bind_icon()
        self._theme.theme_changed.connect(self._on_theme_changed)

    def set_tooltip_text(self, tooltip: str) -> None:
        """Update hover tooltip and screen-reader description."""
        self.setToolTip(tooltip)
        self.setAccessibleDescription(tooltip)

    def _bind_icon(self) -> None:
        resolver = make_theme_icon_resolver(
            self._theme,
            normal_attr="text_muted",
            active_attr="accent_primary",
            checked_attr="accent_primary",
            disabled_attr="text_muted",
        )
        self.setIcon(make_tinted_icon("info", resolver))
        self.update()

    def _on_theme_changed(self, _resolved: str) -> None:
        self._bind_icon()


def make_info_tip_button(
    tooltip: str,
    *,
    theme: WieldTheme,
    accessible_name: str = "说明",
    parent: QWidget | None = None,
) -> WieldInfoTip:
    """Create a compact `22x22` `WieldInfoTip` hover badge to replace inline small-print walls."""
    return WieldInfoTip(tooltip, theme=theme, accessible_name=accessible_name, parent=parent)


def _paint_spin_chevrons(widget: QWidget, theme: WieldTheme) -> None:
    """Paint crisp anti-aliased up/down chevrons on `WieldSpinBox` / `WieldDoubleSpinBox`."""
    t = theme.tokens
    color = parse_token_color(t.text_secondary if widget.isEnabled() else t.text_muted)
    painter = QPainter(widget)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    pen = QPen(color, 1.45)
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    cx = float(widget.width() - 13)
    cy = float(widget.height()) / 2.0
    up_path = QPainterPath(QPointF(cx - 3.2, cy - 2.6))
    up_path.lineTo(QPointF(cx, cy - 5.8))
    up_path.lineTo(QPointF(cx + 3.2, cy - 2.6))
    down_path = QPainterPath(QPointF(cx - 3.2, cy + 2.6))
    down_path.lineTo(QPointF(cx, cy + 5.8))
    down_path.lineTo(QPointF(cx + 3.2, cy + 2.6))
    painter.drawPath(up_path)
    painter.drawPath(down_path)
    painter.end()


class WieldComboBox(QComboBox):
    """Unified token-styled `QComboBox` painting a crisp anti-aliased downward chevron."""

    def __init__(self, *, theme: WieldTheme, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme
        self.setProperty("wieldControl", True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._theme.theme_changed.connect(self._on_theme_changed)

    def set_theme(self, theme: WieldTheme) -> None:
        if theme is not self._theme:
            self._theme = theme
            self._theme.theme_changed.connect(self._on_theme_changed)
        self.update()

    def _on_theme_changed(self, _resolved: str) -> None:
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        t = self._theme.tokens
        color = parse_token_color(t.text_secondary if self.isEnabled() else t.text_muted)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pen = QPen(color, 1.55)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        cx = float(self.width() - 14)
        cy = float(self.height()) / 2.0
        path = QPainterPath(QPointF(cx - 3.8, cy - 1.8))
        path.lineTo(QPointF(cx, cy + 2.2))
        path.lineTo(QPointF(cx + 3.8, cy - 1.8))
        painter.drawPath(path)
        painter.end()


class WieldSpinBox(QSpinBox):
    """Unified token-styled `QSpinBox` painting crisp up/down chevrons."""

    def __init__(self, *, theme: WieldTheme, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme
        self.setProperty("wieldControl", True)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._theme.theme_changed.connect(self._on_theme_changed)

    def set_theme(self, theme: WieldTheme) -> None:
        if theme is not self._theme:
            self._theme = theme
            self._theme.theme_changed.connect(self._on_theme_changed)
        self.update()

    def _on_theme_changed(self, _resolved: str) -> None:
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        _paint_spin_chevrons(self, self._theme)


class WieldDoubleSpinBox(QDoubleSpinBox):
    """Unified token-styled `QDoubleSpinBox` painting crisp up/down chevrons."""

    def __init__(self, *, theme: WieldTheme, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme
        self.setProperty("wieldControl", True)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._theme.theme_changed.connect(self._on_theme_changed)

    def set_theme(self, theme: WieldTheme) -> None:
        if theme is not self._theme:
            self._theme = theme
            self._theme.theme_changed.connect(self._on_theme_changed)
        self.update()

    def _on_theme_changed(self, _resolved: str) -> None:
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        _paint_spin_chevrons(self, self._theme)


class WieldCheckBox(QCheckBox):
    """Unified token-styled `QCheckBox` painting a crisp rounded indicator with pure white check."""

    def __init__(self, text: str = "", *, theme: WieldTheme, parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self._theme = theme
        self.setProperty("wieldControl", True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._theme.theme_changed.connect(self._on_theme_changed)

    def set_theme(self, theme: WieldTheme) -> None:
        if theme is not self._theme:
            self._theme = theme
            self._theme.theme_changed.connect(self._on_theme_changed)
        self.update()

    def _on_theme_changed(self, _resolved: str) -> None:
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
            fill = parse_token_color(t.accent_cta_bg if self.isEnabled() else t.surface_selected)
            fg = parse_token_color(t.accent_cta_text if self.isEnabled() else t.text_muted)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(fill)
            painter.drawRoundedRect(box, 5.0, 5.0)
            check_pen = QPen(fg, 2.0)
            check_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            check_pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(check_pen)
            check = QPainterPath(QPointF(box.left() + 4.5, box.top() + 9.2))
            check.lineTo(QPointF(box.left() + 7.8, box.top() + 12.6))
            check.lineTo(QPointF(box.left() + 13.8, box.top() + 5.8))
            painter.drawPath(check)
        else:
            if not self.isEnabled():
                border_color = parse_token_color(t.border_hairline_solid)
            elif self.underMouse():
                border_color = parse_token_color(t.accent_primary)
            else:
                border_color = parse_token_color(t.border_strong_solid)
            painter.setPen(QPen(border_color, 1.5))
            painter.setBrush(parse_token_color(t.surface_control if self.isEnabled() else t.surface_subtle))
            painter.drawRoundedRect(box.adjusted(0.75, 0.75, -0.75, -0.75), 5.0, 5.0)
        painter.end()


class WieldIconButton(QToolButton):
    """Accessible icon button with `>= 32x32` hit target and live theme-tinted SVG icon."""

    def __init__(
        self,
        icon_name: str,
        *,
        theme: WieldTheme,
        accessible_name: str,
        tooltip: str,
        accessible_description: str = "",
        checkable: bool = False,
        icon_size: int = 16,
        min_hit_size: int = 32,
        object_name: str = "WieldIconButton",
        active_attr: str = "text_primary",
        variant: ButtonVariant | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._theme = theme
        self._icon_name = icon_name
        self._icon_size = icon_size
        self._active_attr = active_attr

        self.setObjectName(object_name)
        self.setAutoRaise(False)
        self.setCheckable(checkable)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.setMinimumSize(min_hit_size, min_hit_size)
        self.setIconSize(QSize(icon_size, icon_size))
        self.setAccessibleName(accessible_name)
        self.setAccessibleDescription(accessible_description or tooltip)
        self.setToolTip(tooltip)
        if variant is not None:
            apply_button_variant(self, variant)

        self._bind_icon()
        self._theme.theme_changed.connect(self._on_theme_changed)
        if checkable:
            self.toggled.connect(self._on_toggled)

    @property
    def icon_name(self) -> str:
        return self._icon_name

    def set_icon_name(self, icon_name: str) -> None:
        """Swap the SVG icon while preserving theme color resolution."""
        self._icon_name = icon_name
        self._bind_icon()

    def _bind_icon(self) -> None:
        resolver = make_theme_icon_resolver(
            self._theme,
            normal_attr="text_secondary",
            active_attr=self._active_attr,
            checked_attr="text_primary",
            disabled_attr="text_muted",
            checked_getter=self.isChecked if self.isCheckable() else None,
        )
        self.setIcon(make_tinted_icon(self._icon_name, resolver))
        self.update()

    def _on_theme_changed(self, _resolved: str) -> None:
        self._bind_icon()

    def _on_toggled(self, _checked: bool) -> None:
        self.update()


class WieldActivityRailButton(QPushButton):
    """52px activity rail module switch button with soft-accent pill & vertical accent indicator bar."""

    def __init__(
        self,
        module_id: str,
        icon_name: str,
        *,
        theme: WieldTheme,
        title: str,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._module_id = module_id
        self._icon_name = icon_name
        self._theme = theme

        self.setObjectName("WieldRailButton")
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.setFixedSize(40, 40)
        self.setIconSize(QSize(20, 20))
        self.setAccessibleName(title)
        self.setAccessibleDescription(f"切换到 {title}")
        self.setToolTip(title)

        self._bind_icon()
        self._theme.theme_changed.connect(self._on_theme_changed)
        self.toggled.connect(self._on_toggled)

    @property
    def module_id(self) -> str:
        return self._module_id

    @property
    def icon_name(self) -> str:
        return self._icon_name

    def _bind_icon(self) -> None:
        resolver = make_theme_icon_resolver(
            self._theme,
            normal_attr="text_secondary",
            active_attr="text_primary",
            checked_attr="accent_primary",
            disabled_attr="text_muted",
            checked_getter=self.isChecked,
        )
        self.setIcon(make_tinted_icon(self._icon_name, resolver))
        self.update()

    def _on_theme_changed(self, _resolved: str) -> None:
        self._bind_icon()

    def _on_toggled(self, _checked: bool) -> None:
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        if not self.isChecked():
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(parse_token_color(self._theme.tokens.accent_primary))
        bar_w = 3.0
        bar_h = 16.0
        bar_y = (float(self.height()) - bar_h) / 2.0
        painter.drawRoundedRect(QRectF(1.0, bar_y, bar_w, bar_h), 1.5, 1.5)
        painter.end()


class WieldPaneHeader(QFrame):
    """Borderless compact header bar for collapsible sidebars with crisp title and action controls."""

    def __init__(
        self,
        title: str,
        *,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("WieldPaneHeader")
        self.setFixedHeight(40)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 0, 8, 0)
        layout.setSpacing(6)

        self._title_label = QLabel(title, self)
        self._title_label.setObjectName("WieldPaneHeaderTitle")
        layout.addWidget(self._title_label)
        layout.addStretch(1)
        self._layout = layout

    @property
    def title_label(self) -> QLabel:
        return self._title_label

    def set_title(self, title: str) -> None:
        self._title_label.setText(title)

    def add_action_widget(self, widget: QWidget) -> None:
        self._layout.addWidget(widget)


class WieldCard(QFrame):
    """Fluent elevated card surface styled strictly by `WieldTheme` QSS."""

    def __init__(self, *, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("WieldCard")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)


class WieldEmptyState(QFrame):
    """Clean native placeholder panel for empty modules or unloaded slots."""

    def __init__(
        self,
        title: str,
        subtitle: str,
        *,
        icon_name: str | None = None,
        theme: WieldTheme | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(8)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self._theme = theme
        self._icon_name = icon_name
        self._icon_label: QLabel | None = None
        if icon_name is not None and theme is not None:
            self._icon_label = QLabel(self)
            self._icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            layout.addWidget(self._icon_label)
            self._refresh_icon()
            theme.theme_changed.connect(self._on_theme_changed)

        self._title_label = QLabel(title, self)
        self._title_label.setObjectName("WieldSectionTitle")
        self._title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self._title_label)

        self._subtitle_label = QLabel(subtitle, self)
        self._subtitle_label.setObjectName("WieldSecondaryText")
        self._subtitle_label.setWordWrap(True)
        self._subtitle_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self._subtitle_label)

    def _refresh_icon(self) -> None:
        if self._icon_label is None or self._icon_name is None or self._theme is None:
            return
        icon = make_tinted_icon(self._icon_name, self._theme.tokens.text_muted)
        self._icon_label.setPixmap(icon.pixmap(QSize(32, 32)))

    def _on_theme_changed(self, _resolved: str) -> None:
        self._refresh_icon()
