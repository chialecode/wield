"""Main editing & Bangumi API v0 import panel for Wield's Glossary Hub (`glossary_hub`).

Provides:
- Calm translucent teal Offline Privacy Lock banner (0-byte outbound block indicator)
- Compact Bangumi import bar: URL/ID/keyword input, `[导入 / 搜索]`, `[取消]`, multi-subject
  `合并到当前术语集` toggle, 4 extraction checkboxes (`作品`/`角色`/`声优`/`制作人员`), slim
  progress bar, and collapsible selectable keyword search results
- Wrapping category filter pills (`全部`/`作品`/`角色`/`声优`/`制作人员`/`自定义`) + search
  filter + `[+ 添加词条]` + `[全选]` / `[全不选]`
- Editable entries table (`启用`/`原文`/`读音与别名`/`目标译名`/`类别`/`备注`/`操作`)
- Full non-overlapping responsive layout across `1280x800`, `1100x720`, and `960x640`, plus
  `2px` `:focus` accessibility rings in Dark, Light, and High-Contrast themes.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

from PySide6.QtCore import QPoint, QRect, QSize, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLayout,
    QLayoutItem,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from wield.sdk.glossary_types import (
    GLOSSARY_CATEGORY_LABELS_ZH,
    GLOSSARY_CATEGORY_ORDER,
    BangumiExtractOptions,
    BangumiSubjectSummary,
    GlossaryEntry,
)
from wield.tools.glossary_hub.controller import (
    PRIVACY_LOCK_BANNER_TEXT,
    GlossaryImportState,
    GlossarySearchState,
    format_reading_aliases_cell,
    parse_reading_aliases_cell,
)
from wield.ui_kit.icons import make_tinted_icon
from wield.ui_kit.theme import WieldTheme
from wield.ui_kit.tokens import MONO_FONT_FAMILY
from wield.ui_kit.widgets import repolish_widget

COL_ENABLED = 0
COL_SOURCE = 1
COL_READING_ALIASES = 2
COL_TARGET = 3
COL_CATEGORY = 4
COL_NOTES = 5
COL_ACTION = 6

_SUBJECT_TYPE_LABELS_ZH: dict[int, str] = {
    1: "书籍",
    2: "动画",
    3: "音乐/电台",
    4: "游戏",
    6: "三次元",
}


class _WrappingFlowLayout(QLayout):
    """Pure-Qt wrapping flow layout keeping pills and checkboxes overlap-free at 960px widths."""

    def __init__(self, parent: QWidget | None = None, *, h_spacing: int = 6, v_spacing: int = 6) -> None:
        super().__init__(parent)
        self._items: list[QLayoutItem] = []
        self._h_spacing = h_spacing
        self._v_spacing = v_spacing

    def addItem(self, arg__1: QLayoutItem) -> None:
        self._items.append(arg__1)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int) -> QLayoutItem | None:
        if 0 <= index < len(self._items):
            return self._items[index]
        return None

    def takeAt(self, index: int) -> QLayoutItem | None:
        if 0 <= index < len(self._items):
            return self._items.pop(index)
        return None

    def expandingDirections(self) -> Qt.Orientation:
        return Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, arg__1: int) -> int:
        return self._do_layout(QRect(0, 0, arg__1, 0), test_only=True)

    def setGeometry(self, arg__1: QRect) -> None:
        super().setGeometry(arg__1)
        self._do_layout(arg__1, test_only=False)

    def sizeHint(self) -> QSize:
        return self.minimumSize()

    def minimumSize(self) -> QSize:
        size = QSize()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        margins = self.contentsMargins()
        size += QSize(margins.left() + margins.right(), margins.top() + margins.bottom())
        return size

    def _do_layout(self, rect: QRect, *, test_only: bool) -> int:
        margins = self.contentsMargins()
        eff = rect.adjusted(margins.left(), margins.top(), -margins.right(), -margins.bottom())
        x = eff.x()
        y = eff.y()
        line_height = 0
        for item in self._items:
            hint = item.sizeHint()
            next_x = x + hint.width() + self._h_spacing
            if next_x - self._h_spacing > eff.right() and line_height > 0:
                x = eff.x()
                y = y + line_height + self._v_spacing
                next_x = x + hint.width() + self._h_spacing
                line_height = 0
            if not test_only:
                item.setGeometry(QRect(QPoint(x, y), hint))
            x = next_x
            line_height = max(line_height, hint.height())
        return y + line_height - rect.y() + margins.bottom()


def _compile_main_panel_qss(theme: WieldTheme) -> str:
    t = theme.tokens
    hc_border = f"1px solid {t.border_hairline}" if theme.high_contrast else "none"
    input_rest_border = f"1px solid {t.border_strong}" if theme.high_contrast else "1px solid transparent"
    return f"""
QWidget#GlossaryHubMainPanel {{
    background: transparent;
}}
QLabel#GlossaryPageTitle {{
    font-size: 17px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
}}
QLabel#GlossaryPageSubtitle {{
    font-size: 12px;
    color: {t.text_muted};
    background: transparent;
}}
QFrame#GlossaryPrivacyBanner {{
    background-color: {t.status_offline_lock_bg};
    border: {hc_border};
    border-radius: 10px;
}}
QLabel#GlossaryPrivacyBannerText {{
    font-size: 12px;
    font-weight: 500;
    color: {t.status_offline_lock};
    background: transparent;
}}
QFrame#GlossaryBangumiPanel {{
    background-color: {t.surface_subtle};
    border: {hc_border};
    border-radius: 10px;
}}
QLabel#GlossaryPanelHeading {{
    font-size: 13px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
}}
QLineEdit#GlossaryBangumiInput,
QLineEdit#GlossarySearchInput {{
    background-color: {t.surface_elevated};
    color: {t.text_primary};
    border: {input_rest_border};
    border-radius: 8px;
    padding: 6px 10px;
    font-size: 13px;
}}
QLineEdit#GlossaryBangumiInput:hover,
QLineEdit#GlossarySearchInput:hover {{
    background-color: {t.surface_hover};
}}
QLineEdit#GlossaryBangumiInput:focus,
QLineEdit#GlossarySearchInput:focus {{
    background-color: {t.surface_elevated};
    border: 2px solid {t.accent_primary};
    padding: 5px 9px;
}}
QCheckBox#GlossaryOptionCheck {{
    font-size: 12px;
    color: {t.text_secondary};
    spacing: 5px;
    background: transparent;
    padding: 2px 4px;
    border-radius: 6px;
}}
QCheckBox#GlossaryOptionCheck:hover {{
    color: {t.text_primary};
}}
QCheckBox#GlossaryOptionCheck:focus {{
    border: 2px solid {t.accent_primary};
    outline: none;
}}
QPushButton#GlossaryPrimaryBtn {{
    background-color: {t.accent_primary};
    color: {t.accent_text};
    border: none;
    border-radius: 8px;
    padding: 6px 14px;
    font-size: 12px;
    font-weight: 600;
}}
QPushButton#GlossaryPrimaryBtn:hover {{
    background-color: {t.accent_hover};
}}
QPushButton#GlossaryPrimaryBtn:pressed {{
    background-color: {t.accent_pressed};
}}
QPushButton#GlossaryPrimaryBtn:disabled {{
    background-color: {t.surface_selected};
    color: {t.text_muted};
}}
QPushButton#GlossaryTonalBtn {{
    background-color: {t.surface_subtle};
    color: {t.text_primary};
    border: {hc_border};
    border-radius: 8px;
    padding: 5px 10px;
    font-size: 12px;
    font-weight: 500;
}}
QPushButton#GlossaryTonalBtn:hover {{
    background-color: {t.surface_hover};
}}
QPushButton#GlossaryTonalBtn:disabled {{
    color: {t.text_muted};
}}
QPushButton#GlossaryGhostBtn {{
    background: transparent;
    color: {t.text_secondary};
    border: none;
    border-radius: 7px;
    padding: 5px 9px;
    font-size: 12px;
    font-weight: 500;
}}
QPushButton#GlossaryGhostBtn:hover {{
    background-color: {t.surface_hover};
    color: {t.text_primary};
}}
QPushButton#GlossaryGhostBtn:disabled {{
    color: {t.text_muted};
}}
QPushButton#GlossaryDangerGhostBtn {{
    background: transparent;
    color: {t.text_secondary};
    border: none;
    border-radius: 6px;
    padding: 4px 8px;
    font-size: 12px;
    font-weight: 500;
}}
QPushButton#GlossaryDangerGhostBtn:hover {{
    background-color: {t.status_err_hover_bg};
    color: {t.status_err};
}}
QPushButton#GlossaryCategoryPill {{
    background: transparent;
    color: {t.text_secondary};
    border: none;
    border-radius: 7px;
    padding: 5px 10px;
    font-size: 12px;
    font-weight: 500;
}}
QPushButton#GlossaryCategoryPill:hover {{
    background-color: {t.surface_hover};
    color: {t.text_primary};
}}
QPushButton#GlossaryCategoryPill:checked {{
    background-color: {t.surface_selected};
    color: {t.text_primary};
    font-weight: 600;
}}
QPushButton#GlossaryPrimaryBtn:focus,
QPushButton#GlossaryTonalBtn:focus,
QPushButton#GlossaryGhostBtn:focus,
QPushButton#GlossaryDangerGhostBtn:focus,
QPushButton#GlossaryCategoryPill:focus,
QComboBox#GlossaryCellCategoryCombo:focus,
QTableWidget#GlossaryEntriesTable:focus,
QListWidget#GlossarySearchResultsList:focus {{
    border: 2px solid {t.accent_primary};
    outline: none;
}}
QProgressBar#GlossaryImportProgress {{
    background-color: {t.surface_selected};
    border: none;
    border-radius: 2px;
}}
QProgressBar#GlossaryImportProgress::chunk {{
    background-color: {t.accent_primary};
    border-radius: 2px;
}}
QLabel#GlossaryImportStatus {{
    font-size: 12px;
    color: {t.text_secondary};
    background: transparent;
}}
QLabel#GlossaryImportStatus[tone="err"] {{
    color: {t.status_err};
}}
QLabel#GlossaryImportStatus[tone="ok"] {{
    color: {t.status_ok};
}}
QFrame#GlossarySearchResultsBox {{
    background-color: {t.surface_elevated};
    border: 1px solid {t.border_hairline};
    border-radius: 8px;
}}
QListWidget#GlossarySearchResultsList {{
    background: transparent;
    border: none;
    outline: none;
}}
QListWidget#GlossarySearchResultsList::item {{
    background: transparent;
    color: {t.text_primary};
    border-radius: 6px;
    padding: 6px 8px;
}}
QListWidget#GlossarySearchResultsList::item:hover {{
    background-color: {t.surface_hover};
}}
QListWidget#GlossarySearchResultsList::item:selected {{
    background-color: {t.surface_selected};
}}
QTableWidget#GlossaryEntriesTable {{
    background-color: {t.surface_canvas};
    alternate-background-color: {t.surface_subtle};
    color: {t.text_primary};
    border: 1px solid {t.border_hairline};
    border-radius: 8px;
    gridline-color: {t.border_hairline};
    selection-background-color: {t.surface_selected};
    selection-color: {t.text_primary};
    font-size: 13px;
}}
QTableWidget#GlossaryEntriesTable QHeaderView::section {{
    background-color: {t.surface_subtle};
    color: {t.text_secondary};
    border: none;
    border-bottom: 1px solid {t.border_hairline};
    padding: 6px 8px;
    font-size: 12px;
    font-weight: 600;
}}
QComboBox#GlossaryCellCategoryCombo {{
    background: transparent;
    color: {t.text_primary};
    border: none;
    border-radius: 6px;
    padding: 2px 6px;
    font-size: 12px;
}}
QComboBox#GlossaryCellCategoryCombo:hover {{
    background-color: {t.surface_hover};
}}
QLabel#GlossaryTableEmptyHint {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 12px;
    color: {t.text_muted};
    background: transparent;
    padding: 12px;
}}
"""


class GlossaryHubMainPanel(QWidget):
    """Center workspace hosting Privacy Lock banner, Bangumi extractor, filters, and editable table."""

    bangumi_submit_requested = Signal(str, bool, object)  # (raw_input, merge_into_current, BangumiExtractOptions)
    bangumi_extract_subject_requested = Signal(int, bool, object)  # (subject_id, merge_into_current, options)
    bangumi_cancel_requested = Signal()
    category_filter_changed = Signal(str)  # "all" | GlossaryCategory.value
    search_filter_changed = Signal(str)
    add_entry_requested = Signal()
    select_all_requested = Signal(bool)
    entry_enabled_toggled = Signal(str, bool)
    entry_edited = Signal(str, object)  # (entry_id, dict of updated fields)
    entry_delete_requested = Signal(str)

    def __init__(self, *, theme: WieldTheme, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme
        self._privacy_locked = False
        self._active_category: str = "all"
        self._has_active_glossary = False
        self._repopulating = False
        self._row_entry_ids: list[str] = []
        self._row_source_terms: list[str] = []
        self._search_results: list[BangumiSubjectSummary] = []

        self.setObjectName("GlossaryHubMainPanel")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        self._build_ui()
        self._apply_theme_qss()
        self._theme.theme_changed.connect(self._on_theme_changed)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        # ---- Page Header ----
        header_col = QVBoxLayout()
        header_col.setContentsMargins(0, 0, 0, 0)
        header_col.setSpacing(2)

        self._title_label = QLabel("术语库与专有名词", self)
        self._title_label.setObjectName("GlossaryPageTitle")
        self._title_label.setWordWrap(True)
        self._title_label.setMinimumWidth(0)
        header_col.addWidget(self._title_label)

        self._subtitle_label = QLabel(
            "从 Bangumi 官方 API v0 一键提取作品、角色、声优与爱称，本地离线编辑并复用于 LLM 字幕润色与 ASR 热词。",
            self,
        )
        self._subtitle_label.setObjectName("GlossaryPageSubtitle")
        self._subtitle_label.setWordWrap(True)
        self._subtitle_label.setMinimumWidth(0)
        header_col.addWidget(self._subtitle_label)
        root.addLayout(header_col)

        # ---- Calm Offline Privacy Lock Banner ----
        self._privacy_banner = QFrame(self)
        self._privacy_banner.setObjectName("GlossaryPrivacyBanner")
        banner_layout = QHBoxLayout(self._privacy_banner)
        banner_layout.setContentsMargins(12, 8, 12, 8)
        banner_layout.setSpacing(8)

        self._privacy_icon_lbl = QLabel(self._privacy_banner)
        self._privacy_icon_lbl.setFixedSize(16, 16)
        banner_layout.addWidget(self._privacy_icon_lbl, 0, Qt.AlignmentFlag.AlignTop)

        self._privacy_text_lbl = QLabel(PRIVACY_LOCK_BANNER_TEXT, self._privacy_banner)
        self._privacy_text_lbl.setObjectName("GlossaryPrivacyBannerText")
        self._privacy_text_lbl.setWordWrap(True)
        self._privacy_text_lbl.setMinimumWidth(0)
        self._privacy_text_lbl.setAccessibleName("纯离线隐私锁阻断提示")
        banner_layout.addWidget(self._privacy_text_lbl, 1)

        self._privacy_banner.setVisible(False)
        root.addWidget(self._privacy_banner)

        # ---- Compact Bangumi Import Bar ----
        bangumi_box = QFrame(self)
        bangumi_box.setObjectName("GlossaryBangumiPanel")
        bangumi_layout = QVBoxLayout(bangumi_box)
        bangumi_layout.setContentsMargins(12, 10, 12, 10)
        bangumi_layout.setSpacing(8)

        input_row = QHBoxLayout()
        input_row.setContentsMargins(0, 0, 0, 0)
        input_row.setSpacing(6)

        self._bangumi_input = QLineEdit(bangumi_box)
        self._bangumi_input.setObjectName("GlossaryBangumiInput")
        self._bangumi_input.setMinimumSize(0, 34)
        self._bangumi_input.setPlaceholderText(
            "粘贴 Bangumi 链接 / 条目 ID（如 bgm.tv/subject/428735）或输入关键词搜索..."
        )
        self._bangumi_input.setAccessibleName("Bangumi 条目链接、ID 或关键词输入框")
        self._bangumi_input.returnPressed.connect(self._on_bangumi_submit)
        input_row.addWidget(self._bangumi_input, 1)

        self._import_btn = QPushButton("导入 / 搜索", bangumi_box)
        self._import_btn.setObjectName("GlossaryPrimaryBtn")
        self._import_btn.setMinimumSize(84, 34)
        self._import_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._import_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._import_btn.setAccessibleName("从 Bangumi 导入或搜索条目")
        self._import_btn.setToolTip("输入链接/ID 直接提取专有名词，输入关键词搜索 Bangumi 条目")
        self._import_btn.clicked.connect(self._on_bangumi_submit)
        input_row.addWidget(self._import_btn, 0)

        self._cancel_btn = QPushButton("取消", bangumi_box)
        self._cancel_btn.setObjectName("GlossaryDangerGhostBtn")
        self._cancel_btn.setMinimumSize(52, 34)
        self._cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._cancel_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._cancel_btn.setAccessibleName("取消当前 Bangumi 提取或搜索")
        self._cancel_btn.setVisible(False)
        self._cancel_btn.clicked.connect(self.bangumi_cancel_requested.emit)
        input_row.addWidget(self._cancel_btn, 0)

        bangumi_layout.addLayout(input_row)

        # Wrapping row for extraction layer checkboxes & multi-subject merge toggle
        opts_wrap = QWidget(bangumi_box)
        opts_flow = _WrappingFlowLayout(opts_wrap, h_spacing=8, v_spacing=4)
        opts_flow.setContentsMargins(0, 0, 0, 0)

        self._chk_work = self._make_option_checkbox("作品", checked=True, parent=opts_wrap)
        self._chk_characters = self._make_option_checkbox("角色", checked=True, parent=opts_wrap)
        self._chk_seiyuu = self._make_option_checkbox("声优与爱称", checked=True, parent=opts_wrap)
        self._chk_staff = self._make_option_checkbox("制作人员", checked=False, parent=opts_wrap)
        self._chk_merge = self._make_option_checkbox("合并到当前术语集", checked=False, parent=opts_wrap)
        self._chk_merge.setToolTip("勾选后将新提取的条目智能去重合并到左侧当前选中的术语集（保留手动编辑）")

        for chk in (self._chk_work, self._chk_characters, self._chk_seiyuu, self._chk_staff, self._chk_merge):
            opts_flow.addWidget(chk)
        bangumi_layout.addWidget(opts_wrap)

        # Slim progress bar + status readout
        self._import_progress = QProgressBar(bangumi_box)
        self._import_progress.setObjectName("GlossaryImportProgress")
        self._import_progress.setFixedHeight(4)
        self._import_progress.setTextVisible(False)
        self._import_progress.setRange(0, 100)
        self._import_progress.setVisible(False)
        bangumi_layout.addWidget(self._import_progress)

        self._import_status_lbl = QLabel("", bangumi_box)
        self._import_status_lbl.setObjectName("GlossaryImportStatus")
        self._import_status_lbl.setWordWrap(True)
        self._import_status_lbl.setMinimumWidth(0)
        self._import_status_lbl.setVisible(False)
        bangumi_layout.addWidget(self._import_status_lbl)

        # Collapsible keyword search results
        self._search_results_box = QFrame(bangumi_box)
        self._search_results_box.setObjectName("GlossarySearchResultsBox")
        sr_layout = QVBoxLayout(self._search_results_box)
        sr_layout.setContentsMargins(8, 6, 8, 8)
        sr_layout.setSpacing(6)

        sr_header = QHBoxLayout()
        sr_header.setContentsMargins(2, 0, 2, 0)
        sr_header.setSpacing(6)
        self._search_results_title = QLabel("搜索结果（点击选中并提取）", self._search_results_box)
        self._search_results_title.setObjectName("GlossaryPanelHeading")
        self._search_results_title.setMinimumWidth(0)
        sr_header.addWidget(self._search_results_title, 1)

        self._extract_selected_btn = QPushButton("提取所选条目", self._search_results_box)
        self._extract_selected_btn.setObjectName("GlossaryTonalBtn")
        self._extract_selected_btn.setMinimumHeight(32)
        self._extract_selected_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._extract_selected_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._extract_selected_btn.setAccessibleName("提取当前选中的 Bangumi 搜索条目")
        self._extract_selected_btn.clicked.connect(self._on_extract_selected_result)
        sr_header.addWidget(self._extract_selected_btn)

        self._dismiss_results_btn = QPushButton("收起", self._search_results_box)
        self._dismiss_results_btn.setObjectName("GlossaryGhostBtn")
        self._dismiss_results_btn.setMinimumHeight(32)
        self._dismiss_results_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._dismiss_results_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._dismiss_results_btn.setAccessibleName("收起 Bangumi 搜索结果")
        self._dismiss_results_btn.clicked.connect(lambda: self._search_results_box.setVisible(False))
        sr_header.addWidget(self._dismiss_results_btn)
        sr_layout.addLayout(sr_header)

        self._search_results_list = QListWidget(self._search_results_box)
        self._search_results_list.setObjectName("GlossarySearchResultsList")
        self._search_results_list.setMaximumHeight(140)
        self._search_results_list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._search_results_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._search_results_list.setAccessibleName("Bangumi 关键词搜索结果列表")
        self._search_results_list.itemDoubleClicked.connect(self._on_result_double_clicked)
        sr_layout.addWidget(self._search_results_list)

        self._search_results_box.setVisible(False)
        bangumi_layout.addWidget(self._search_results_box)

        root.addWidget(bangumi_box)

        # ---- Category Filter Pills (Wrapping) ----
        pills_wrap = QWidget(self)
        pills_flow = _WrappingFlowLayout(pills_wrap, h_spacing=4, v_spacing=4)
        pills_flow.setContentsMargins(0, 0, 0, 0)

        self._category_group = QButtonGroup(self)
        self._category_group.setExclusive(True)
        self._category_pills: dict[str, QPushButton] = {}

        pill_specs: list[tuple[str, str]] = [("all", "全部")] + [
            (cat.value, GLOSSARY_CATEGORY_LABELS_ZH[cat]) for cat in GLOSSARY_CATEGORY_ORDER
        ]
        for key, label in pill_specs:
            pill = QPushButton(label, pills_wrap)
            pill.setObjectName("GlossaryCategoryPill")
            pill.setCheckable(True)
            pill.setMinimumSize(44, 32)
            pill.setCursor(Qt.CursorShape.PointingHandCursor)
            pill.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            pill.setAccessibleName(f"按类别筛选：{label}")
            if key == "all":
                pill.setChecked(True)
            pill.clicked.connect(self._make_category_handler(key))
            self._category_group.addButton(pill)
            self._category_pills[key] = pill
            pills_flow.addWidget(pill)

        root.addWidget(pills_wrap)

        # ---- Search Filter + Entry Batch Toolbar ----
        toolbar = QHBoxLayout()
        toolbar.setContentsMargins(0, 0, 0, 0)
        toolbar.setSpacing(6)

        self._search_input = QLineEdit(self)
        self._search_input.setObjectName("GlossarySearchInput")
        self._search_input.setMinimumSize(0, 32)
        self._search_input.setPlaceholderText("筛选词条：原文、读音、译名、别名或备注...")
        self._search_input.setAccessibleName("词条关键词筛选框")
        self._search_input.textChanged.connect(self.search_filter_changed.emit)
        toolbar.addWidget(self._search_input, 1)

        self._add_entry_btn = QPushButton("+ 添加词条", self)
        self._add_entry_btn.setObjectName("GlossaryTonalBtn")
        self._add_entry_btn.setMinimumSize(76, 32)
        self._add_entry_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._add_entry_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._add_entry_btn.setAccessibleName("手动添加新词条")
        self._add_entry_btn.clicked.connect(self.add_entry_requested.emit)
        toolbar.addWidget(self._add_entry_btn, 0)

        self._select_all_btn = QPushButton("全选", self)
        self._select_all_btn.setObjectName("GlossaryGhostBtn")
        self._select_all_btn.setMinimumSize(44, 32)
        self._select_all_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._select_all_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._select_all_btn.setAccessibleName("启用全部筛选词条")
        self._select_all_btn.clicked.connect(lambda: self.select_all_requested.emit(True))
        toolbar.addWidget(self._select_all_btn, 0)

        self._deselect_all_btn = QPushButton("全不选", self)
        self._deselect_all_btn.setObjectName("GlossaryGhostBtn")
        self._deselect_all_btn.setMinimumSize(52, 32)
        self._deselect_all_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._deselect_all_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._deselect_all_btn.setAccessibleName("停用全部筛选词条")
        self._deselect_all_btn.clicked.connect(lambda: self.select_all_requested.emit(False))
        toolbar.addWidget(self._deselect_all_btn, 0)

        root.addLayout(toolbar)

        # ---- Editable Entries Table ----
        self._table = QTableWidget(0, 7, self)
        self._table.setObjectName("GlossaryEntriesTable")
        self._table.setHorizontalHeaderLabels(["启用", "原文", "读音与别名", "目标译名", "类别", "备注", "操作"])
        self._table.setAlternatingRowColors(True)
        self._table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._table.verticalHeader().setVisible(False)
        self._table.verticalHeader().setDefaultSectionSize(36)
        self._table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self._table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self._table.setAccessibleName("术语词条编辑表")

        header = self._table.horizontalHeader()
        header.setStretchLastSection(False)
        header.setMinimumSectionSize(38)
        header.setSectionResizeMode(COL_ENABLED, QHeaderView.ResizeMode.Fixed)
        self._table.setColumnWidth(COL_ENABLED, 44)
        header.setSectionResizeMode(COL_SOURCE, QHeaderView.ResizeMode.Interactive)
        self._table.setColumnWidth(COL_SOURCE, 130)
        header.setSectionResizeMode(COL_READING_ALIASES, QHeaderView.ResizeMode.Interactive)
        self._table.setColumnWidth(COL_READING_ALIASES, 140)
        header.setSectionResizeMode(COL_TARGET, QHeaderView.ResizeMode.Interactive)
        self._table.setColumnWidth(COL_TARGET, 110)
        header.setSectionResizeMode(COL_CATEGORY, QHeaderView.ResizeMode.Fixed)
        self._table.setColumnWidth(COL_CATEGORY, 88)
        header.setSectionResizeMode(COL_NOTES, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(COL_ACTION, QHeaderView.ResizeMode.Fixed)
        self._table.setColumnWidth(COL_ACTION, 52)

        self._table.itemChanged.connect(self._on_table_item_changed)
        root.addWidget(self._table, 1)

        self._table_empty_lbl = QLabel("当前术语集暂无词条。可粘贴 Bangumi 链接一键提取，或点击「+ 添加词条」。", self)
        self._table_empty_lbl.setObjectName("GlossaryTableEmptyHint")
        self._table_empty_lbl.setWordWrap(True)
        self._table_empty_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._table_empty_lbl.setVisible(False)
        root.addWidget(self._table_empty_lbl)

    def _make_option_checkbox(self, label: str, *, checked: bool, parent: QWidget) -> QCheckBox:
        chk = QCheckBox(label, parent)
        chk.setObjectName("GlossaryOptionCheck")
        chk.setChecked(checked)
        chk.setMinimumHeight(28)
        chk.setCursor(Qt.CursorShape.PointingHandCursor)
        chk.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        chk.setAccessibleName(f"提取选项：{label}")
        return chk

    def _make_category_handler(self, key: str) -> Callable[[bool], None]:
        def _handler(_checked: bool = False) -> None:
            self._active_category = key
            self.category_filter_changed.emit(key)

        return _handler

    # ------------------------------------------------------------------
    # Properties & Accessors
    # ------------------------------------------------------------------

    @property
    def privacy_banner(self) -> QFrame:
        return self._privacy_banner

    @property
    def bangumi_input(self) -> QLineEdit:
        return self._bangumi_input

    @property
    def import_button(self) -> QPushButton:
        return self._import_btn

    @property
    def cancel_button(self) -> QPushButton:
        return self._cancel_btn

    @property
    def merge_checkbox(self) -> QCheckBox:
        return self._chk_merge

    @property
    def work_checkbox(self) -> QCheckBox:
        return self._chk_work

    @property
    def characters_checkbox(self) -> QCheckBox:
        return self._chk_characters

    @property
    def seiyuu_checkbox(self) -> QCheckBox:
        return self._chk_seiyuu

    @property
    def staff_checkbox(self) -> QCheckBox:
        return self._chk_staff

    @property
    def import_progress_bar(self) -> QProgressBar:
        return self._import_progress

    @property
    def import_status_label(self) -> QLabel:
        return self._import_status_lbl

    @property
    def search_results_box(self) -> QFrame:
        return self._search_results_box

    @property
    def search_results_list(self) -> QListWidget:
        return self._search_results_list

    @property
    def search_input(self) -> QLineEdit:
        return self._search_input

    @property
    def add_entry_button(self) -> QPushButton:
        return self._add_entry_btn

    @property
    def select_all_button(self) -> QPushButton:
        return self._select_all_btn

    @property
    def deselect_all_button(self) -> QPushButton:
        return self._deselect_all_btn

    @property
    def entries_table(self) -> QTableWidget:
        return self._table

    def category_pill(self, key: str) -> QPushButton:
        return self._category_pills[key]

    def current_extract_options(self) -> BangumiExtractOptions:
        return BangumiExtractOptions(
            include_work=self._chk_work.isChecked(),
            include_characters=self._chk_characters.isChecked(),
            include_seiyuu=self._chk_seiyuu.isChecked(),
            include_staff=self._chk_staff.isChecked(),
        )

    # ------------------------------------------------------------------
    # State Sync Methods
    # ------------------------------------------------------------------

    def set_privacy_lock(self, locked: bool) -> None:
        self._privacy_locked = bool(locked)
        self._privacy_banner.setVisible(self._privacy_locked)
        self._import_btn.setEnabled(not self._privacy_locked)
        self._extract_selected_btn.setEnabled(not self._privacy_locked)
        self._refresh_privacy_icon()

    def set_active_glossary_header(self, title: str, subtitle: str, *, has_glossary: bool) -> None:
        self._has_active_glossary = has_glossary
        self._title_label.setText(title or "术语库与专有名词")
        self._subtitle_label.setText(subtitle)
        self._add_entry_btn.setEnabled(has_glossary)
        self._select_all_btn.setEnabled(has_glossary)
        self._deselect_all_btn.setEnabled(has_glossary)
        self._chk_merge.setEnabled(has_glossary)
        if not has_glossary:
            self._chk_merge.setChecked(False)

    def set_search_state(self, state: GlossarySearchState) -> None:
        self._search_results = list(state.results)
        self._search_results_list.clear()

        if state.loading:
            self._cancel_btn.setVisible(True)
            self._import_progress.setRange(0, 0)
            self._import_progress.setVisible(True)
            self._show_status(f"正在搜索 Bangumi：「{state.query}」...", tone="normal")
            self._search_results_box.setVisible(False)
            return

        if state.error:
            self._cancel_btn.setVisible(False)
            self._import_progress.setVisible(False)
            self._show_status(state.error, tone="err")
            self._search_results_box.setVisible(False)
            return

        if state.results:
            self._cancel_btn.setVisible(False)
            self._import_progress.setVisible(False)
            self._show_status(f"找到 {len(state.results)} 个 Bangumi 条目，双击或点击「提取所选条目」导入。", tone="ok")
            for subj in state.results:
                type_zh = _SUBJECT_TYPE_LABELS_ZH.get(subj.subject_type, "条目")
                date_part = f" · {subj.date}" if subj.date else ""
                text = f"{subj.display_title}  [{type_zh}{date_part} · #{subj.subject_id}]"
                item = QListWidgetItem(text)
                item.setData(Qt.ItemDataRole.UserRole, subj.subject_id)
                item.setToolTip(f"{subj.url}\n{subj.summary[:160]}" if subj.summary else subj.url)
                self._search_results_list.addItem(item)
            self._search_results_list.setCurrentRow(0)
            self._search_results_box.setVisible(True)
        elif state.query:
            self._cancel_btn.setVisible(False)
            self._import_progress.setVisible(False)
            self._show_status(f"未找到与「{state.query}」匹配的 Bangumi 条目。", tone="normal")
            self._search_results_box.setVisible(False)
        else:
            self._search_results_box.setVisible(False)

    def set_import_state(self, state: GlossaryImportState) -> None:
        if state.running:
            self._cancel_btn.setVisible(True)
            self._import_btn.setEnabled(False)
            total = max(1, state.total)
            if state.total > 0:
                self._import_progress.setRange(0, total)
                self._import_progress.setValue(min(state.completed, total))
            else:
                self._import_progress.setRange(0, 0)
            self._import_progress.setVisible(True)
            self._show_status(state.message or "正在提取 Bangumi 专有名词...", tone="normal")
            return

        self._cancel_btn.setVisible(False)
        self._import_btn.setEnabled(not self._privacy_locked)
        self._import_progress.setVisible(False)
        if state.error:
            self._show_status(state.error, tone="err")
        elif state.message:
            tone = "ok" if state.stage == "done" else "normal"
            suffix = f"（{len(state.warnings)} 项细节回退）" if state.warnings else ""
            self._show_status(state.message + suffix, tone=tone)
            if state.stage == "done":
                self._search_results_box.setVisible(False)

    def _show_status(self, message: str, *, tone: str) -> None:
        self._import_status_lbl.setText(message)
        self._import_status_lbl.setProperty("tone", tone)
        self._import_status_lbl.setVisible(bool(message))
        repolish_widget(self._import_status_lbl)

    def set_entries(self, entries: Sequence[GlossaryEntry]) -> None:
        self._repopulating = True
        try:
            self._row_entry_ids = [entry.entry_id for entry in entries]
            self._row_source_terms = [entry.source_term for entry in entries]
            # Remove previous cell widgets cleanly so repopulating never leaves
            # orphaned QComboBox/QPushButton overlays painted at viewport (0, 0).
            self._table.clearContents()
            self._table.setRowCount(0)
            self._table.setRowCount(len(entries))
            for row_idx, entry in enumerate(entries):
                # Col 0: Enabled checkbox item
                chk_item = QTableWidgetItem("")
                chk_item.setFlags(
                    Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsUserCheckable
                )
                chk_item.setCheckState(Qt.CheckState.Checked if entry.enabled else Qt.CheckState.Unchecked)
                chk_item.setData(Qt.ItemDataRole.UserRole, entry.entry_id)
                self._table.setItem(row_idx, COL_ENABLED, chk_item)

                # Col 1: Source term
                src_item = QTableWidgetItem(entry.source_term)
                src_item.setData(Qt.ItemDataRole.UserRole, entry.entry_id)
                self._table.setItem(row_idx, COL_SOURCE, src_item)

                # Col 2: Reading & Aliases
                ra_text = format_reading_aliases_cell(entry.reading, entry.aliases)
                ra_item = QTableWidgetItem(ra_text)
                ra_item.setData(Qt.ItemDataRole.UserRole, entry.entry_id)
                ra_item.setToolTip("格式：读音 | 别名1、别名2")
                self._table.setItem(row_idx, COL_READING_ALIASES, ra_item)

                # Col 3: Target term
                tgt_item = QTableWidgetItem(entry.target_term)
                tgt_item.setData(Qt.ItemDataRole.UserRole, entry.entry_id)
                self._table.setItem(row_idx, COL_TARGET, tgt_item)

                # Col 4: Category dropdown
                cat_combo = QComboBox()
                cat_combo.setObjectName("GlossaryCellCategoryCombo")
                cat_combo.setFocusPolicy(Qt.FocusPolicy.TabFocus)
                cat_combo.setAccessibleName(f"{entry.source_term} 的词条类别")
                for cat in GLOSSARY_CATEGORY_ORDER:
                    cat_combo.addItem(GLOSSARY_CATEGORY_LABELS_ZH[cat], cat.value)
                cat_idx = cat_combo.findData(entry.category.value)
                if cat_idx >= 0:
                    cat_combo.setCurrentIndex(cat_idx)
                cat_combo.currentIndexChanged.connect(self._make_category_change_handler(entry.entry_id, cat_combo))
                self._table.setCellWidget(row_idx, COL_CATEGORY, cat_combo)

                # Col 5: Notes
                notes_item = QTableWidgetItem(entry.notes)
                notes_item.setData(Qt.ItemDataRole.UserRole, entry.entry_id)
                self._table.setItem(row_idx, COL_NOTES, notes_item)

                # Col 6: Delete button
                del_btn = QPushButton("删")
                del_btn.setObjectName("GlossaryDangerGhostBtn")
                del_btn.setMinimumSize(32, 32)
                del_btn.setCursor(Qt.CursorShape.PointingHandCursor)
                del_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
                del_btn.setAccessibleName(f"删除词条 {entry.source_term}")
                del_btn.setToolTip(f"删除词条「{entry.source_term}」")
                del_btn.clicked.connect(self._make_delete_handler(entry.entry_id))
                self._table.setCellWidget(row_idx, COL_ACTION, del_btn)
        finally:
            self._repopulating = False

        self._table_empty_lbl.setVisible(len(entries) == 0)

    def _make_category_change_handler(self, entry_id: str, combo: QComboBox) -> Callable[[int], None]:
        def _handler(_idx: int) -> None:
            if self._repopulating:
                return
            val = combo.currentData()
            if isinstance(val, str) and val:
                self.entry_edited.emit(entry_id, {"category": val})

        return _handler

    def _make_delete_handler(self, entry_id: str) -> Callable[[bool], None]:
        def _handler(_checked: bool = False) -> None:
            self.entry_delete_requested.emit(entry_id)

        return _handler

    def _on_table_item_changed(self, item: QTableWidgetItem) -> None:
        if self._repopulating:
            return
        row = item.row()
        col = item.column()
        if not (0 <= row < len(self._row_entry_ids)):
            return
        entry_id = self._row_entry_ids[row]
        if col == COL_ENABLED:
            self.entry_enabled_toggled.emit(entry_id, item.checkState() == Qt.CheckState.Checked)
        elif col == COL_SOURCE:
            text = item.text().strip()
            if text:
                if row < len(self._row_source_terms):
                    self._row_source_terms[row] = text
                self.entry_edited.emit(entry_id, {"source_term": text})
            elif row < len(self._row_source_terms):
                self._repopulating = True
                try:
                    item.setText(self._row_source_terms[row])
                finally:
                    self._repopulating = False
        elif col == COL_READING_ALIASES:
            reading, aliases = parse_reading_aliases_cell(item.text())
            self.entry_edited.emit(entry_id, {"reading": reading, "aliases": aliases})
        elif col == COL_TARGET:
            self.entry_edited.emit(entry_id, {"target_term": item.text().strip()})
        elif col == COL_NOTES:
            self.entry_edited.emit(entry_id, {"notes": item.text().strip()})

    def _on_bangumi_submit(self) -> None:
        raw = self._bangumi_input.text().strip()
        if not raw:
            return
        self.bangumi_submit_requested.emit(
            raw,
            self._chk_merge.isChecked() and self._has_active_glossary,
            self.current_extract_options(),
        )

    def _on_extract_selected_result(self) -> None:
        item = self._search_results_list.currentItem()
        if item is None:
            return
        sid = item.data(Qt.ItemDataRole.UserRole)
        if isinstance(sid, int) and sid > 0:
            self.bangumi_extract_subject_requested.emit(
                sid,
                self._chk_merge.isChecked() and self._has_active_glossary,
                self.current_extract_options(),
            )

    def _on_result_double_clicked(self, item: QListWidgetItem) -> None:
        sid = item.data(Qt.ItemDataRole.UserRole)
        if isinstance(sid, int) and sid > 0:
            self.bangumi_extract_subject_requested.emit(
                sid,
                self._chk_merge.isChecked() and self._has_active_glossary,
                self.current_extract_options(),
            )

    def _refresh_privacy_icon(self) -> None:
        icon = make_tinted_icon("lock", self._theme.tokens.status_offline_lock)
        self._privacy_icon_lbl.setPixmap(icon.pixmap(QSize(15, 15)))

    def _apply_theme_qss(self) -> None:
        self.setStyleSheet(_compile_main_panel_qss(self._theme))
        self._refresh_privacy_icon()

    def _on_theme_changed(self, _resolved: str) -> None:
        self._apply_theme_qss()


__all__ = [
    "COL_ACTION",
    "COL_CATEGORY",
    "COL_ENABLED",
    "COL_NOTES",
    "COL_READING_ALIASES",
    "COL_SOURCE",
    "COL_TARGET",
    "GlossaryHubMainPanel",
]
