"""Reusable zero-WebView native Fluent widgets styled strictly via `WieldTheme` tokens."""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QToolButton, QVBoxLayout, QWidget

from wield.ui_kit.icons import ColorResolver, make_tinted_icon
from wield.ui_kit.theme import WieldTheme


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
    """52px activity rail module switch button styled as a calm borderless neutral pill."""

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
            checked_attr="text_primary",
            disabled_attr="text_muted",
            checked_getter=self.isChecked,
        )
        self.setIcon(make_tinted_icon(self._icon_name, resolver))
        self.update()

    def _on_theme_changed(self, _resolved: str) -> None:
        self._bind_icon()

    def _on_toggled(self, _checked: bool) -> None:
        self.update()


class WieldPaneHeader(QFrame):
    """Compact header bar for collapsible sidebars with title and optional action controls."""

    def __init__(
        self,
        title: str,
        *,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("WieldPaneHeader")
        self.setFixedHeight(36)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 0, 6, 0)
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
