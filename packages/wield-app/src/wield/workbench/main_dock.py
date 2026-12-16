"""5-region Zero-WebView Win11 Native Workbench Shell (`MainDockWindow`).

Layout structure (`docs/ui.md#layout`, DEC-022):
- 40px Custom Frameless Titlebar (brand, active module, fixed-manifest standalone actions,
  pane toggles, custom Minimize / Maximize (`HTMAXBUTTON`) / Close controls; zero DEV banner)
- Region 1: 52px Left Icon Activity Rail (`top` modules + `bottom` utility slot)
- Region 2: Collapsible Left Sidebar (`QStackedWidget` per module inside horizontal `QSplitter`)
- Region 3: Main Panel (`QStackedWidget` per module)
- Region 5: Optional Bottom Control / Command Bar (`QStackedWidget` below Main Panel,
  individually showable/hideable per module)
- Region 4: Collapsible Right Sidebar (`QStackedWidget` per module inside horizontal `QSplitter`)
- 28px Always-Visible Global Status Bar (`GlobalStatusBar`)
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QKeySequence, QShortcut, QShowEvent
from PySide6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from wield.platform import BackdropKind, WindowChromeBackend
from wield.sdk.events import GatewayEvent, PrivacyLockChangedEvent
from wield.sdk.manifest import TOOL_MANIFESTS, ToolManifest
from wield.ui_kit.frameless import WieldFramelessChrome
from wield.ui_kit.icons import make_tinted_icon
from wield.ui_kit.theme import WieldTheme
from wield.ui_kit.widgets import (
    WieldActivityRailButton,
    WieldEmptyState,
    WieldIconButton,
    make_theme_icon_resolver,
    repolish_widget,
)
from wield.workbench.status_bar import GlobalStatusBar

TITLEBAR_HEIGHT = 40
ACTIVITY_RAIL_WIDTH = 52
MIN_WINDOW_WIDTH = 960
MIN_WINDOW_HEIGHT = 640
DEFAULT_WINDOW_WIDTH = 1280
DEFAULT_WINDOW_HEIGHT = 800
DEFAULT_LEFT_SIDEBAR_WIDTH = 248
DEFAULT_RIGHT_SIDEBAR_WIDTH = 336

RailPosition = Literal["top", "bottom"]


@dataclass(frozen=True, slots=True)
class ModuleRegistration:
    """Registered workbench module binding widgets into the 5-region `MainDockWindow` shell."""

    module_id: str
    title: str
    icon_name: str
    main_widget: QWidget
    left_sidebar: QWidget | None = None
    right_sidebar: QWidget | None = None
    bottom_bar: QWidget | None = None
    position: RailPosition = "top"
    manifest: ToolManifest | None = None


class _AdaptiveHeightStackedWidget(QStackedWidget):
    """`QStackedWidget` sizing strictly to its active page's preferred/minimum height.

    Prevents fixed-height bottom bars from collapsing to 0px and prevents a tall bottom bar
    on one module from inflating the height of a compact bar on another module.
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.currentChanged.connect(self._on_current_changed)

    def _on_current_changed(self, _index: int) -> None:
        self.updateGeometry()

    def _active_height(self) -> int:
        current = self.currentWidget()
        if current is None:
            return 0
        hint_h = current.sizeHint().height()
        min_h = current.minimumSizeHint().height()
        fixed_min_h = current.minimumHeight()
        return max(0, hint_h, min_h, fixed_min_h)

    def sizeHint(self) -> QSize:
        current = self.currentWidget()
        if current is None:
            return QSize(0, 0)
        return QSize(max(0, current.sizeHint().width()), self._active_height())

    def minimumSizeHint(self) -> QSize:
        return QSize(0, self._active_height())


class MainDockWindow(WieldFramelessChrome):
    """Wield 5-region Win11 native workbench shell with extensible zero-boilerplate module slots."""

    active_module_changed = Signal(str)
    left_sidebar_toggled = Signal(bool)
    right_sidebar_toggled = Signal(bool)
    bottom_bar_toggled = Signal(str, bool)
    privacy_lock_toggled = Signal(bool)
    panic_free_vram_requested = Signal()
    detach_requested = Signal(str)
    shortcut_requested = Signal(str)
    cli_uri_info_requested = Signal(str)

    def __init__(
        self,
        *,
        theme: WieldTheme | None = None,
        chrome_backend: WindowChromeBackend | None = None,
        backdrop: BackdropKind = "mica_alt",
        hide_on_close: bool = False,
        show_standalone_actions: bool = False,
        inherit_app_stylesheet: bool = False,
        window_title_prefix: str = "WIELD",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(
            theme=theme,
            chrome_backend=chrome_backend,
            backdrop=backdrop,
            titlebar_height=TITLEBAR_HEIGHT,
            hide_on_close=hide_on_close,
            inherit_app_stylesheet=inherit_app_stylesheet,
            parent=parent,
        )
        self._show_standalone_actions = bool(show_standalone_actions)
        self._window_title_prefix = window_title_prefix.strip() or "WIELD"
        self.setWindowTitle(self._window_title_prefix)
        self.setMinimumSize(MIN_WINDOW_WIDTH, MIN_WINDOW_HEIGHT)
        self.resize(DEFAULT_WINDOW_WIDTH, DEFAULT_WINDOW_HEIGHT)

        self._modules: dict[str, ModuleRegistration] = {}
        self._module_order: list[str] = []
        self._rail_buttons: dict[str, WieldActivityRailButton] = {}
        self._active_module_id: str | None = None

        self._left_sidebar_user_visible: bool = True
        self._right_sidebar_user_visible: bool = True
        self._module_bottom_visible: dict[str, bool] = {}
        self._saved_left_width: int = DEFAULT_LEFT_SIDEBAR_WIDTH
        self._saved_right_width: int = DEFAULT_RIGHT_SIDEBAR_WIDTH

        self._build_ui()
        self._install_shortcuts()
        self._wire_signals()
        self._refresh_chrome_icons()
        self._sync_pane_visibility()
        self._main_panel_frame.setFocus()

    def _build_ui(self) -> None:
        root_layout = QVBoxLayout(self)
        root_layout.setContentsMargins(0, 0, 0, 0)
        root_layout.setSpacing(0)

        # ---- 40px Custom Frameless Titlebar ----
        self._titlebar = QFrame(self)
        self._titlebar.setObjectName("WieldTitleBar")
        self._titlebar.setFixedHeight(TITLEBAR_HEIGHT)
        self._titlebar.setProperty("privacyLock", False)
        tb_layout = QHBoxLayout(self._titlebar)
        tb_layout.setContentsMargins(14, 0, 0, 0)
        tb_layout.setSpacing(6)

        self._brand_icon_label = QLabel(self._titlebar)
        self._brand_icon_label.setFixedSize(18, 18)
        tb_layout.addWidget(self._brand_icon_label, 0, Qt.AlignmentFlag.AlignVCenter)

        self._brand_title_label = QLabel("WIELD", self._titlebar)
        self._brand_title_label.setObjectName("WieldBrandTitle")
        tb_layout.addWidget(self._brand_title_label, 0, Qt.AlignmentFlag.AlignVCenter)

        self._title_divider_label = QLabel("/", self._titlebar)
        self._title_divider_label.setObjectName("WieldTitleDivider")
        tb_layout.addWidget(self._title_divider_label, 0, Qt.AlignmentFlag.AlignVCenter)

        self._module_title_label = QLabel("工作台", self._titlebar)
        self._module_title_label.setObjectName("WieldModuleTitle")
        tb_layout.addWidget(self._module_title_label, 0, Qt.AlignmentFlag.AlignVCenter)

        tb_layout.addStretch(1)

        # Fixed-manifest standalone action strip (ONLY visible when manifest.is_standalone & supports_detached_window)
        self._standalone_actions = QWidget(self._titlebar)
        sa_layout = QHBoxLayout(self._standalone_actions)
        sa_layout.setContentsMargins(0, 0, 4, 0)
        sa_layout.setSpacing(4)

        self._detach_button = self._make_title_action_button("拆离", "拆离当前模块为独立窗口")
        self._shortcut_button = self._make_title_action_button("快捷方式", "为当前独立工具生成桌面快捷方式")
        self._cli_uri_button = self._make_title_action_button("CLI/URI", "查看当前独立工具的 CLI 与 wield:// 入口")
        sa_layout.addWidget(self._detach_button)
        sa_layout.addWidget(self._shortcut_button)
        sa_layout.addWidget(self._cli_uri_button)
        self._standalone_actions.setVisible(False)
        tb_layout.addWidget(self._standalone_actions, 0, Qt.AlignmentFlag.AlignVCenter)

        # Privacy Lock titlebar pill (shown globally when Privacy Lock is ON)
        self._privacy_badge = QLabel("纯离线锁", self._titlebar)
        self._privacy_badge.setObjectName("WieldPrivacyBadge")
        self._privacy_badge.setAccessibleName("全局纯离线隐私锁已激活")
        self._privacy_badge.setVisible(False)
        tb_layout.addWidget(self._privacy_badge, 0, Qt.AlignmentFlag.AlignVCenter)

        # Pane toggle buttons (>= 32x32 hit targets)
        self._left_toggle_btn = WieldIconButton(
            "sidebar_left",
            theme=self._theme,
            accessible_name="切换左侧边栏",
            tooltip="切换左侧边栏 (Ctrl+B)",
            checkable=True,
            icon_size=16,
            min_hit_size=32,
            parent=self._titlebar,
        )
        self._bottom_toggle_btn = WieldIconButton(
            "bottom_panel",
            theme=self._theme,
            accessible_name="切换底部控制栏",
            tooltip="切换底部控制栏 (Ctrl+J)",
            checkable=True,
            icon_size=16,
            min_hit_size=32,
            parent=self._titlebar,
        )
        # Temporarily hidden from titlebar while Subtitle Studio uses an immersive player overlay bar.
        self._bottom_toggle_btn.setVisible(False)
        self._right_toggle_btn = WieldIconButton(
            "sidebar_right",
            theme=self._theme,
            accessible_name="切换右侧边栏",
            tooltip="切换右侧边栏 (Ctrl+Alt+B)",
            checkable=True,
            icon_size=16,
            min_hit_size=32,
            parent=self._titlebar,
        )
        tb_layout.addWidget(self._left_toggle_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        tb_layout.addWidget(self._bottom_toggle_btn, 0, Qt.AlignmentFlag.AlignVCenter)
        tb_layout.addWidget(self._right_toggle_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        tb_layout.addSpacing(4)

        # Custom Window Controls (46x32 each, Maximize mapped to HTMAXBUTTON (9) for Win11 Snap Layouts)
        self._min_button = self._make_chrome_button("WieldChromeButton", "最小化窗口", "最小化")
        self._max_button_widget = self._make_chrome_button(
            "WieldChromeButton",
            "最大化窗口",
            "最大化 / Win11 分屏布局",
        )
        self._close_button = self._make_chrome_button("WieldCloseButton", "关闭窗口", "关闭")
        tb_layout.addWidget(self._min_button, 0, Qt.AlignmentFlag.AlignTop)
        tb_layout.addWidget(self._max_button_widget, 0, Qt.AlignmentFlag.AlignTop)
        tb_layout.addWidget(self._close_button, 0, Qt.AlignmentFlag.AlignTop)

        root_layout.addWidget(self._titlebar)

        # Register hit-test targets on WieldFramelessChrome
        self.set_titlebar_hit_targets(
            titlebar=self._titlebar,
            max_button=self._max_button_widget,
            interactive_widgets=(
                self._detach_button,
                self._shortcut_button,
                self._cli_uri_button,
                self._left_toggle_btn,
                self._right_toggle_btn,
                self._min_button,
                self._close_button,
            ),
        )

        # ---- Body: Activity Rail + 4-pane Splitter ----
        self._body_row = QWidget(self)
        self._body_row.setObjectName("WieldBodyRow")
        self._body_row.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        body_row = self._body_row
        body_layout = QHBoxLayout(body_row)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(0)

        # Region 1: 52px Left Icon Activity Rail
        self._activity_rail = QFrame(body_row)
        self._activity_rail.setObjectName("WieldActivityRail")
        self._activity_rail.setFixedWidth(ACTIVITY_RAIL_WIDTH)
        rail_layout = QVBoxLayout(self._activity_rail)
        rail_layout.setContentsMargins(6, 6, 6, 8)
        rail_layout.setSpacing(6)

        self._rail_top_layout = QVBoxLayout()
        self._rail_top_layout.setContentsMargins(0, 0, 0, 0)
        self._rail_top_layout.setSpacing(6)
        self._rail_top_layout.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter)
        rail_layout.addLayout(self._rail_top_layout)

        rail_layout.addStretch(1)

        self._rail_divider = QFrame(self._activity_rail)
        self._rail_divider.setObjectName("WieldRailDivider")
        self._rail_divider.setFixedSize(24, 1)
        self._rail_divider.setVisible(False)
        rail_layout.addWidget(self._rail_divider, 0, Qt.AlignmentFlag.AlignHCenter)

        self._rail_bottom_layout = QVBoxLayout()
        self._rail_bottom_layout.setContentsMargins(0, 4, 0, 0)
        self._rail_bottom_layout.setSpacing(6)
        self._rail_bottom_layout.setAlignment(Qt.AlignmentFlag.AlignBottom | Qt.AlignmentFlag.AlignHCenter)
        rail_layout.addLayout(self._rail_bottom_layout)

        self._rail_button_group = QButtonGroup(self)
        self._rail_button_group.setExclusive(True)

        body_layout.addWidget(self._activity_rail)

        # Horizontal QSplitter holding Left Sidebar | (Main Panel + Bottom Bar) | Right Sidebar
        self._splitter = QSplitter(Qt.Orientation.Horizontal, body_row)
        self._splitter.setObjectName("WieldMainSplitter")
        self._splitter.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._splitter.setOpaqueResize(True)
        self._splitter.setHandleWidth(2)
        self._splitter.setChildrenCollapsible(False)
        self._splitter.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        # Region 2: Collapsible Left Sidebar
        self._left_sidebar_frame = QFrame(self._splitter)
        self._left_sidebar_frame.setObjectName("WieldLeftSidebar")
        self._left_sidebar_frame.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._left_sidebar_frame.setMinimumWidth(180)
        self._left_sidebar_frame.setMaximumWidth(420)
        left_layout = QVBoxLayout(self._left_sidebar_frame)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(0)
        self._left_sidebar_stack = QStackedWidget(self._left_sidebar_frame)
        left_layout.addWidget(self._left_sidebar_stack)

        # Center Column: Region 3 (Main Panel) + Region 5 (Optional Bottom Bar)
        self._center_container = QWidget(self._splitter)
        self._center_container.setObjectName("WieldCenterContainer")
        self._center_container.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._center_container.setMinimumWidth(360)
        center_layout = QVBoxLayout(self._center_container)
        center_layout.setContentsMargins(0, 0, 0, 0)
        center_layout.setSpacing(0)

        self._main_panel_frame = QFrame(self._center_container)
        self._main_panel_frame.setObjectName("WieldMainPanel")
        self._main_panel_frame.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._main_panel_frame.setProperty("leftEdgeRounded", False)
        self._main_panel_frame.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self._main_panel_frame.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        main_layout = QVBoxLayout(self._main_panel_frame)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)
        self._main_stack = QStackedWidget(self._main_panel_frame)
        self._default_empty_main = WieldEmptyState(
            "WIELD 原生工作台已就绪",
            "通过 register_module() 挂载字幕工坊、模型与组件中心或设置模块。",
            icon_name="wield_brand",
            theme=self._theme,
            parent=self._main_stack,
        )
        self._main_stack.addWidget(self._default_empty_main)
        main_layout.addWidget(self._main_stack)
        center_layout.addWidget(self._main_panel_frame, 1)

        # Region 5: Optional Bottom Control / Command Bar (per-module QStackedWidget)
        self._bottom_bar_frame = QFrame(self._center_container)
        self._bottom_bar_frame.setObjectName("WieldBottomBar")
        self._bottom_bar_frame.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        bottom_layout = QVBoxLayout(self._bottom_bar_frame)
        bottom_layout.setContentsMargins(0, 0, 0, 0)
        bottom_layout.setSpacing(0)
        self._bottom_bar_stack = _AdaptiveHeightStackedWidget(self._bottom_bar_frame)
        bottom_layout.addWidget(self._bottom_bar_stack)
        center_layout.addWidget(self._bottom_bar_frame, 0)

        # Region 4: Collapsible Right Sidebar
        self._right_sidebar_frame = QFrame(self._splitter)
        self._right_sidebar_frame.setObjectName("WieldRightSidebar")
        self._right_sidebar_frame.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._right_sidebar_frame.setMinimumWidth(240)
        self._right_sidebar_frame.setMaximumWidth(520)
        right_layout = QVBoxLayout(self._right_sidebar_frame)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(0)
        self._right_sidebar_stack = QStackedWidget(self._right_sidebar_frame)
        right_layout.addWidget(self._right_sidebar_stack)

        self._splitter.addWidget(self._left_sidebar_frame)
        self._splitter.addWidget(self._center_container)
        self._splitter.addWidget(self._right_sidebar_frame)
        self._splitter.setStretchFactor(0, 0)
        self._splitter.setStretchFactor(1, 1)
        self._splitter.setStretchFactor(2, 0)
        self._splitter.setSizes(
            [
                DEFAULT_LEFT_SIDEBAR_WIDTH,
                DEFAULT_WINDOW_WIDTH - ACTIVITY_RAIL_WIDTH - DEFAULT_LEFT_SIDEBAR_WIDTH - DEFAULT_RIGHT_SIDEBAR_WIDTH,
                DEFAULT_RIGHT_SIDEBAR_WIDTH,
            ]
        )

        body_layout.addWidget(self._splitter, 1)
        root_layout.addWidget(body_row, 1)

        # ---- 28px Always-Visible Global Status Bar ----
        self._status_bar = GlobalStatusBar(theme=self._theme, parent=self)
        root_layout.addWidget(self._status_bar)

    def _make_title_action_button(self, label: str, tooltip: str) -> QPushButton:
        btn = QPushButton(label, self._titlebar)
        btn.setObjectName("WieldTitleActionButton")
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        btn.setMinimumSize(32, 32)
        btn.setIconSize(QSize(14, 14))
        btn.setAccessibleName(label)
        btn.setAccessibleDescription(tooltip)
        btn.setToolTip(tooltip)
        return btn

    def _make_chrome_button(self, object_name: str, accessible_name: str, tooltip: str) -> QPushButton:
        btn = QPushButton(self._titlebar)
        btn.setObjectName(object_name)
        btn.setCursor(Qt.CursorShape.ArrowCursor)
        btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        btn.setFixedSize(46, TITLEBAR_HEIGHT)
        btn.setIconSize(QSize(13, 13))
        btn.setAccessibleName(accessible_name)
        btn.setAccessibleDescription(tooltip)
        btn.setToolTip(tooltip)
        return btn

    def _install_shortcuts(self) -> None:
        self._shortcut_left = QShortcut(QKeySequence("Ctrl+B"), self)
        self._shortcut_left.setContext(Qt.ShortcutContext.WindowShortcut)
        self._shortcut_left.activated.connect(self.toggle_left_sidebar)

        self._shortcut_right = QShortcut(QKeySequence("Ctrl+Alt+B"), self)
        self._shortcut_right.setContext(Qt.ShortcutContext.WindowShortcut)
        self._shortcut_right.activated.connect(self.toggle_right_sidebar)

        self._shortcut_bottom = QShortcut(QKeySequence("Ctrl+J"), self)
        self._shortcut_bottom.setContext(Qt.ShortcutContext.WindowShortcut)
        self._shortcut_bottom.activated.connect(self.toggle_bottom_bar)

    def _wire_signals(self) -> None:
        self._left_toggle_btn.clicked.connect(self.toggle_left_sidebar)
        self._right_toggle_btn.clicked.connect(self.toggle_right_sidebar)
        self._bottom_toggle_btn.clicked.connect(self.toggle_bottom_bar)

        self._min_button.clicked.connect(self.showMinimized)
        self._max_button_widget.clicked.connect(self.toggle_maximize_restore)
        self._close_button.clicked.connect(self.close)

        self._detach_button.clicked.connect(self._on_detach_clicked)
        self._shortcut_button.clicked.connect(self._on_shortcut_clicked)
        self._cli_uri_button.clicked.connect(self._on_cli_uri_clicked)

        self._status_bar.privacy_lock_toggled.connect(self._on_status_bar_privacy_toggled)
        self._status_bar.panic_free_vram_requested.connect(self.panic_free_vram_requested.emit)

        self._splitter.splitterMoved.connect(self._on_splitter_moved)
        self.window_maximized_changed.connect(self._on_window_maximized_changed)
        self._theme.theme_changed.connect(self._on_shell_theme_changed)

    def _refresh_chrome_icons(self) -> None:
        tokens = self._theme.tokens
        brand_icon = make_tinted_icon("wield_brand", tokens.accent_primary)
        self._brand_icon_label.setPixmap(brand_icon.pixmap(QSize(18, 18)))

        text_resolver = make_theme_icon_resolver(self._theme, normal_attr="text_primary", active_attr="text_primary")
        sub_resolver = make_theme_icon_resolver(self._theme, normal_attr="text_secondary", active_attr="text_primary")

        self._min_button.setIcon(make_tinted_icon("minimize", text_resolver))
        max_icon_name = "restore" if self.isMaximized() else "maximize"
        self._max_button_widget.setIcon(make_tinted_icon(max_icon_name, text_resolver))
        self._close_button.setIcon(make_tinted_icon("close", text_resolver))

        self._detach_button.setIcon(make_tinted_icon("detach", sub_resolver))
        self._shortcut_button.setIcon(make_tinted_icon("shortcut", sub_resolver))
        self._cli_uri_button.setIcon(make_tinted_icon("terminal", sub_resolver))

    def _on_shell_theme_changed(self, _resolved: str) -> None:
        self._refresh_chrome_icons()
        repolish_widget(self._titlebar)
        repolish_widget(self._activity_rail)
        repolish_widget(self._body_row)
        repolish_widget(self._splitter)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._body_row.update()
        self._splitter.update()
        for idx in range(self._splitter.count()):
            handle = self._splitter.handle(idx)
            if handle is not None:
                handle.update()

    def _on_window_maximized_changed(self, maximized: bool) -> None:
        if maximized:
            self._max_button_widget.setAccessibleName("还原窗口")
            self._max_button_widget.setToolTip("还原 / Win11 分屏布局")
        else:
            self._max_button_widget.setAccessibleName("最大化窗口")
            self._max_button_widget.setToolTip("最大化 / Win11 分屏布局")
        self._refresh_chrome_icons()

    def _on_splitter_moved(self, _pos: int, _index: int) -> None:
        sizes = self._splitter.sizes()
        if len(sizes) == 3:
            if self._left_sidebar_frame.isVisible() and sizes[0] > 0:
                self._saved_left_width = sizes[0]
            if self._right_sidebar_frame.isVisible() and sizes[2] > 0:
                self._saved_right_width = sizes[2]

    def _on_detach_clicked(self) -> None:
        if self._active_module_id is not None:
            self.detach_requested.emit(self._active_module_id)

    def _on_shortcut_clicked(self) -> None:
        if self._active_module_id is not None:
            self.shortcut_requested.emit(self._active_module_id)

    def _on_cli_uri_clicked(self) -> None:
        if self._active_module_id is not None:
            self.cli_uri_info_requested.emit(self._active_module_id)

    def _on_status_bar_privacy_toggled(self, enabled: bool) -> None:
        self._apply_privacy_lock_chrome(enabled)
        self.privacy_lock_toggled.emit(enabled)

    def _apply_privacy_lock_chrome(self, enabled: bool) -> None:
        self.setProperty("privacyLock", enabled)
        self._titlebar.setProperty("privacyLock", enabled)
        self._privacy_badge.setVisible(enabled)
        repolish_widget(self._titlebar)
        repolish_widget(self)

    # ------------------------------------------------------------------
    # Public Properties & Widget Accessors
    # ------------------------------------------------------------------

    @property
    def titlebar(self) -> QFrame:
        return self._titlebar

    @property
    def activity_rail(self) -> QFrame:
        return self._activity_rail

    @property
    def splitter(self) -> QSplitter:
        return self._splitter

    @property
    def left_sidebar_frame(self) -> QFrame:
        return self._left_sidebar_frame

    @property
    def right_sidebar_frame(self) -> QFrame:
        return self._right_sidebar_frame

    @property
    def main_panel_frame(self) -> QFrame:
        return self._main_panel_frame

    @property
    def bottom_bar_frame(self) -> QFrame:
        return self._bottom_bar_frame

    @property
    def status_bar(self) -> GlobalStatusBar:
        return self._status_bar

    @property
    def active_module_id(self) -> str | None:
        return self._active_module_id

    @property
    def standalone_actions_visible(self) -> bool:
        return self._standalone_actions.isVisibleTo(self)

    @property
    def show_standalone_actions(self) -> bool:
        return self._show_standalone_actions

    def set_show_standalone_actions(self, enabled: bool) -> None:
        """Toggle V1 titlebar standalone actions strip (still gated strictly by fixed ToolManifest)."""
        self._show_standalone_actions = bool(enabled)
        reg = self._active_reg()
        allow_standalone_strip = bool(
            self._show_standalone_actions
            and reg is not None
            and reg.manifest is not None
            and reg.manifest.is_standalone
            and reg.manifest.supports_detached_window
        )
        self._standalone_actions.setVisible(allow_standalone_strip)

    # ------------------------------------------------------------------
    # Module Registration & Switching API
    # ------------------------------------------------------------------

    def register_module(
        self,
        module_id: str,
        title: str,
        icon_name: str,
        *,
        main_widget: QWidget,
        left_sidebar: QWidget | None = None,
        right_sidebar: QWidget | None = None,
        bottom_bar: QWidget | None = None,
        position: RailPosition = "top",
    ) -> ModuleRegistration:
        """Register a workbench module into the 5-region shell with zero boilerplate."""
        cleaned_id = module_id.strip()
        if not cleaned_id:
            raise ValueError("module_id must not be empty")
        if cleaned_id in self._modules:
            raise ValueError(f"Module {cleaned_id!r} is already registered")
        if position not in ("top", "bottom"):
            raise ValueError(f"Invalid rail position: {position!r}")

        manifest = TOOL_MANIFESTS.get(cleaned_id)
        reg = ModuleRegistration(
            module_id=cleaned_id,
            title=title,
            icon_name=icon_name,
            main_widget=main_widget,
            left_sidebar=left_sidebar,
            right_sidebar=right_sidebar,
            bottom_bar=bottom_bar,
            position=position,
            manifest=manifest,
        )
        self._modules[cleaned_id] = reg
        self._module_order.append(cleaned_id)
        self._module_bottom_visible[cleaned_id] = bottom_bar is not None

        self._main_stack.addWidget(main_widget)
        if left_sidebar is not None:
            self._left_sidebar_stack.addWidget(left_sidebar)
        if right_sidebar is not None:
            self._right_sidebar_stack.addWidget(right_sidebar)
        if bottom_bar is not None:
            self._bottom_bar_stack.addWidget(bottom_bar)

        rail_btn = WieldActivityRailButton(
            cleaned_id,
            icon_name,
            theme=self._theme,
            title=title,
            parent=self._activity_rail,
        )
        self._rail_button_group.addButton(rail_btn)
        self._rail_buttons[cleaned_id] = rail_btn
        rail_btn.clicked.connect(lambda _checked=False, mid=cleaned_id: self.activate_module(mid))

        if position == "top":
            self._rail_top_layout.addWidget(rail_btn)
        else:
            self._rail_divider.setVisible(True)
            self._rail_bottom_layout.addWidget(rail_btn)

        if self._active_module_id is None:
            self.activate_module(cleaned_id)

        return reg

    def registered_module_ids(self) -> tuple[str, ...]:
        """Return registered module IDs in registration order."""
        return tuple(self._module_order)

    def get_module(self, module_id: str) -> ModuleRegistration:
        """Return the `ModuleRegistration` for `module_id`, raising KeyError if unknown."""
        return self._modules[module_id]

    def rail_button(self, module_id: str) -> WieldActivityRailButton:
        """Return the activity rail button for `module_id`."""
        return self._rail_buttons[module_id]

    def activate_module(self, module_id: str) -> None:
        """Switch the 5-region stacks, titlebar, and standalone actions to `module_id`."""
        if module_id not in self._modules:
            raise KeyError(f"Module {module_id!r} is not registered")

        reg = self._modules[module_id]
        changed = self._active_module_id != module_id
        self._active_module_id = module_id

        self._main_stack.setCurrentWidget(reg.main_widget)
        if reg.left_sidebar is not None:
            self._left_sidebar_stack.setCurrentWidget(reg.left_sidebar)
        if reg.right_sidebar is not None:
            self._right_sidebar_stack.setCurrentWidget(reg.right_sidebar)
        if reg.bottom_bar is not None:
            self._bottom_bar_stack.setCurrentWidget(reg.bottom_bar)
            self._bottom_bar_stack.updateGeometry()
            self._bottom_bar_frame.updateGeometry()

        btn = self._rail_buttons[module_id]
        btn.blockSignals(True)
        btn.setChecked(True)
        btn.blockSignals(False)

        self._module_title_label.setText(reg.title)
        self.setWindowTitle(f"{self._window_title_prefix} — {reg.title}")

        # Fixed Selective Standalone enforcement (Hard Redline #4, docs/ui.md#layout):
        # Hide MVP-1-inactive standalone ghost buttons by default (`show_standalone_actions=False`);
        # when enabled in V1, ONLY show standalone titlebar controls for fixed standalone manifests
        # that support detached windows. Management / dock_only modules NEVER display them.
        allow_standalone_strip = bool(
            self._show_standalone_actions
            and reg.manifest is not None
            and reg.manifest.is_standalone
            and reg.manifest.supports_detached_window
        )
        self._standalone_actions.setVisible(allow_standalone_strip)

        self._sync_pane_visibility()
        if changed:
            self.active_module_changed.emit(module_id)

    # ------------------------------------------------------------------
    # Collapsible Sidebars & Per-Module Bottom Bar Control
    # ------------------------------------------------------------------

    def _active_reg(self) -> ModuleRegistration | None:
        if self._active_module_id is None:
            return None
        return self._modules.get(self._active_module_id)

    def _sync_pane_visibility(self) -> None:
        reg = self._active_reg()
        has_left = reg is not None and reg.left_sidebar is not None
        has_right = reg is not None and reg.right_sidebar is not None
        has_bottom = reg is not None and reg.bottom_bar is not None

        show_left = has_left and self._left_sidebar_user_visible
        show_right = has_right and self._right_sidebar_user_visible
        show_bottom = (
            has_bottom
            and self._active_module_id is not None
            and self._module_bottom_visible.get(self._active_module_id, True)
        )

        self._left_sidebar_frame.setVisible(show_left)
        self._right_sidebar_frame.setVisible(show_right)
        self._bottom_bar_frame.setVisible(show_bottom)
        if bool(self._main_panel_frame.property("leftEdgeRounded")) != (not show_left):
            self._main_panel_frame.setProperty("leftEdgeRounded", not show_left)
            repolish_widget(self._main_panel_frame)

        if show_left or show_right:
            total_w = max(self._splitter.width(), self.width() - ACTIVITY_RAIL_WIDTH)
            left_w = self._saved_left_width if show_left else 0
            right_w = self._saved_right_width if show_right else 0
            center_w = max(360, total_w - left_w - right_w)
            self._splitter.setSizes([left_w, center_w, right_w])

        for btn, visible, enabled in (
            (self._left_toggle_btn, show_left, has_left),
            (self._bottom_toggle_btn, show_bottom, has_bottom),
            (self._right_toggle_btn, show_right, has_right),
        ):
            btn.blockSignals(True)
            btn.setEnabled(enabled)
            btn.setChecked(visible)
            btn.blockSignals(False)

    def is_left_sidebar_visible(self) -> bool:
        return self._left_sidebar_frame.isVisibleTo(self)

    def set_left_sidebar_visible(self, visible: bool) -> None:
        target = bool(visible)
        if self._left_sidebar_frame.isVisibleTo(self) and not target and self._left_sidebar_frame.width() > 0:
            self._saved_left_width = self._left_sidebar_frame.width()
        changed = self._left_sidebar_user_visible != target
        self._left_sidebar_user_visible = target
        self._sync_pane_visibility()
        if changed:
            self.left_sidebar_toggled.emit(self.is_left_sidebar_visible())

    def toggle_left_sidebar(self) -> bool:
        reg = self._active_reg()
        if reg is None or reg.left_sidebar is None:
            return False
        self.set_left_sidebar_visible(not self._left_sidebar_user_visible)
        return self.is_left_sidebar_visible()

    def is_right_sidebar_visible(self) -> bool:
        return self._right_sidebar_frame.isVisibleTo(self)

    def set_right_sidebar_visible(self, visible: bool) -> None:
        target = bool(visible)
        if self._right_sidebar_frame.isVisibleTo(self) and not target and self._right_sidebar_frame.width() > 0:
            self._saved_right_width = self._right_sidebar_frame.width()
        changed = self._right_sidebar_user_visible != target
        self._right_sidebar_user_visible = target
        self._sync_pane_visibility()
        if changed:
            self.right_sidebar_toggled.emit(self.is_right_sidebar_visible())

    def toggle_right_sidebar(self) -> bool:
        reg = self._active_reg()
        if reg is None or reg.right_sidebar is None:
            return False
        self.set_right_sidebar_visible(not self._right_sidebar_user_visible)
        return self.is_right_sidebar_visible()

    def is_bottom_bar_visible(self, module_id: str | None = None) -> bool:
        target_id = module_id if module_id is not None else self._active_module_id
        if target_id is None or target_id not in self._modules:
            return False
        reg = self._modules[target_id]
        if reg.bottom_bar is None:
            return False
        return bool(self._module_bottom_visible.get(target_id, True))

    def set_bottom_bar_visible(self, visible: bool, *, module_id: str | None = None) -> None:
        target_id = module_id if module_id is not None else self._active_module_id
        if target_id is None:
            return
        if target_id not in self._modules:
            raise KeyError(f"Module {target_id!r} is not registered")
        reg = self._modules[target_id]
        if reg.bottom_bar is None:
            return
        target = bool(visible)
        prev = self._module_bottom_visible.get(target_id, True)
        self._module_bottom_visible[target_id] = target
        if target_id == self._active_module_id:
            self._sync_pane_visibility()
        if prev != target:
            self.bottom_bar_toggled.emit(target_id, target)

    def toggle_bottom_bar(self) -> bool:
        if self._active_module_id is None:
            return False
        reg = self._modules.get(self._active_module_id)
        if reg is None or reg.bottom_bar is None:
            return False
        current = self.is_bottom_bar_visible(self._active_module_id)
        self.set_bottom_bar_visible(not current, module_id=self._active_module_id)
        return self.is_bottom_bar_visible(self._active_module_id)

    # ------------------------------------------------------------------
    # Global Privacy Lock & L1 SSE Gateway Event Sync
    # ------------------------------------------------------------------

    def is_privacy_lock_enabled(self) -> bool:
        return self._status_bar.privacy_lock_enabled

    def set_privacy_lock(self, enabled: bool, *, emit_signal: bool = True) -> None:
        """Set global Offline Privacy Lock across status bar and titlebar chrome."""
        self._apply_privacy_lock_chrome(bool(enabled))
        self._status_bar.set_privacy_lock(bool(enabled), emit_signal=emit_signal)

    def apply_gateway_event(self, event: GatewayEvent) -> None:
        """Apply an L1 gateway SSE event across status bar and shell chrome."""
        self._status_bar.apply_gateway_event(event)
        if isinstance(event.payload, PrivacyLockChangedEvent):
            self._apply_privacy_lock_chrome(event.payload.enabled)
