"""Left sidebar for Wield's Glossary Hub (`glossary_hub`, `dock_only`).

Renders a calm, borderless Win11-style glossary set list with:
- `[+ 新建术语集]` creation button
- Selectable glossary sets showing name and `已启用 / 总词条` counters
- Active glossary `[重命名]` & `[删除]` actions
- Quiet flat summary statistics block
"""

from __future__ import annotations

from collections.abc import Sequence

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from wield.sdk.glossary_types import GlossarySet
from wield.tools.glossary_hub.controller import GlossaryHubSummary
from wield.ui_kit.theme import WieldTheme
from wield.ui_kit.tokens import MONO_FONT_FAMILY


def _compile_left_sidebar_qss(theme: WieldTheme) -> str:
    t = theme.tokens
    hc_border = f"1px solid {t.border_hairline}" if theme.high_contrast else "none"
    return f"""
QWidget#GlossaryHubLeftSidebar {{
    background: transparent;
}}
QLabel#GlossarySidebarTitle {{
    font-size: 16px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
}}
QLabel#GlossarySidebarGroupLabel {{
    font-size: 11px;
    font-weight: 600;
    color: {t.text_muted};
    background: transparent;
    padding: 2px 4px;
}}
QPushButton#GlossaryNewSetBtn {{
    background-color: {t.surface_subtle};
    color: {t.text_primary};
    border: {hc_border};
    border-radius: 8px;
    padding: 6px 12px;
    font-size: 13px;
    font-weight: 600;
}}
QPushButton#GlossaryNewSetBtn:hover {{
    background-color: {t.surface_hover};
}}
QPushButton#GlossaryNewSetBtn:pressed {{
    background-color: {t.surface_selected};
}}
QPushButton#GlossarySidebarGhostBtn {{
    background: transparent;
    color: {t.text_secondary};
    border: none;
    border-radius: 7px;
    padding: 5px 10px;
    font-size: 12px;
    font-weight: 500;
}}
QPushButton#GlossarySidebarGhostBtn:hover {{
    background-color: {t.surface_hover};
    color: {t.text_primary};
}}
QPushButton#GlossarySidebarGhostBtn:disabled {{
    color: {t.text_muted};
}}
QPushButton#GlossarySidebarDangerBtn {{
    background: transparent;
    color: {t.text_secondary};
    border: none;
    border-radius: 7px;
    padding: 5px 10px;
    font-size: 12px;
    font-weight: 500;
}}
QPushButton#GlossarySidebarDangerBtn:hover {{
    background-color: {t.status_err_hover_bg};
    color: {t.status_err};
}}
QPushButton#GlossarySidebarDangerBtn:disabled {{
    color: {t.text_muted};
}}
QPushButton#GlossaryNewSetBtn:focus,
QPushButton#GlossarySidebarGhostBtn:focus,
QPushButton#GlossarySidebarDangerBtn:focus,
QListWidget#GlossarySetList:focus {{
    border: 2px solid {t.accent_primary};
    outline: none;
}}
QListWidget#GlossarySetList {{
    background: transparent;
    border: {hc_border};
    border-radius: 8px;
    outline: none;
    padding: 2px 0px;
}}
QListWidget#GlossarySetList::item {{
    background: transparent;
    color: {t.text_secondary};
    border: none;
    border-radius: 8px;
    padding: 8px 10px;
    margin: 1px 0px;
}}
QListWidget#GlossarySetList::item:hover {{
    background-color: {t.surface_hover};
    color: {t.text_primary};
}}
QListWidget#GlossarySetList::item:selected {{
    background-color: {t.surface_selected};
    color: {t.text_primary};
    font-weight: 600;
}}
QFrame#GlossarySidebarDivider {{
    background-color: {t.border_hairline};
    min-height: 1px;
    max-height: 1px;
}}
QLabel#GlossaryStatLabel {{
    font-size: 12px;
    color: {t.text_muted};
    background: transparent;
}}
QLabel#GlossaryStatValue {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 13px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
}}
QLabel#GlossarySidebarEmptyHint {{
    font-size: 12px;
    color: {t.text_muted};
    background: transparent;
    padding: 8px 6px;
}}
"""


class GlossaryHubLeftSidebar(QWidget):
    """Calm borderless glossary set list, management buttons, and summary counters."""

    glossary_selected = Signal(str)
    create_glossary_requested = Signal()
    rename_glossary_requested = Signal(str)
    delete_glossary_requested = Signal(str)

    def __init__(self, *, theme: WieldTheme, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme
        self._glossaries: list[GlossarySet] = []
        self._selected_id: str | None = None
        self._syncing_list = False

        self.setObjectName("GlossaryHubLeftSidebar")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        self._build_ui()
        self._apply_theme_qss()
        self._theme.theme_changed.connect(self._on_theme_changed)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 14, 12, 12)
        root.setSpacing(10)

        header_row = QHBoxLayout()
        header_row.setContentsMargins(4, 0, 4, 0)
        header_row.setSpacing(6)
        title = QLabel("术语库", self)
        title.setObjectName("GlossarySidebarTitle")
        header_row.addWidget(title, 1)
        root.addLayout(header_row)

        self._new_btn = QPushButton("+ 新建术语集", self)
        self._new_btn.setObjectName("GlossaryNewSetBtn")
        self._new_btn.setMinimumHeight(34)
        self._new_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._new_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._new_btn.setAccessibleName("新建术语集")
        self._new_btn.setToolTip("新建一个空白术语集，可手动录入词条或合并多个 Bangumi 条目")
        self._new_btn.clicked.connect(self.create_glossary_requested.emit)
        root.addWidget(self._new_btn)

        group_lbl = QLabel("我的术语集", self)
        group_lbl.setObjectName("GlossarySidebarGroupLabel")
        root.addWidget(group_lbl)

        self._list_widget = QListWidget(self)
        self._list_widget.setObjectName("GlossarySetList")
        self._list_widget.setFrameShape(QFrame.Shape.NoFrame)
        self._list_widget.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._list_widget.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._list_widget.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self._list_widget.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._list_widget.setAccessibleName("术语集列表")
        self._list_widget.currentItemChanged.connect(self._on_current_item_changed)
        root.addWidget(self._list_widget, 1)

        self._empty_hint = QLabel("暂无术语集。\n可点击上方「+ 新建术语集」或在右侧粘贴 Bangumi 链接一键提取。", self)
        self._empty_hint.setObjectName("GlossarySidebarEmptyHint")
        self._empty_hint.setWordWrap(True)
        self._empty_hint.setVisible(False)
        root.addWidget(self._empty_hint)

        action_row = QHBoxLayout()
        action_row.setContentsMargins(0, 0, 0, 0)
        action_row.setSpacing(6)

        self._rename_btn = QPushButton("重命名", self)
        self._rename_btn.setObjectName("GlossarySidebarGhostBtn")
        self._rename_btn.setMinimumSize(56, 32)
        self._rename_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._rename_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._rename_btn.setAccessibleName("重命名当前术语集")
        self._rename_btn.setToolTip("修改当前选中术语集的名称")
        self._rename_btn.setEnabled(False)
        self._rename_btn.clicked.connect(self._on_rename_clicked)
        action_row.addWidget(self._rename_btn, 1)

        self._delete_btn = QPushButton("删除", self)
        self._delete_btn.setObjectName("GlossarySidebarDangerBtn")
        self._delete_btn.setMinimumSize(56, 32)
        self._delete_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._delete_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._delete_btn.setAccessibleName("删除当前术语集")
        self._delete_btn.setToolTip("永久删除当前术语集及其包含的所有词条与绑定关系")
        self._delete_btn.setEnabled(False)
        self._delete_btn.clicked.connect(self._on_delete_clicked)
        action_row.addWidget(self._delete_btn, 1)

        root.addLayout(action_row)

        divider = QFrame(self)
        divider.setObjectName("GlossarySidebarDivider")
        root.addWidget(divider)

        stats_box = QWidget(self)
        stats_layout = QVBoxLayout(stats_box)
        stats_layout.setContentsMargins(4, 2, 4, 2)
        stats_layout.setSpacing(4)

        sets_row = QHBoxLayout()
        sets_row.setContentsMargins(0, 0, 0, 0)
        sets_lbl = QLabel("术语集", stats_box)
        sets_lbl.setObjectName("GlossaryStatLabel")
        self._sets_count_lbl = QLabel("0", stats_box)
        self._sets_count_lbl.setObjectName("GlossaryStatValue")
        sets_row.addWidget(sets_lbl)
        sets_row.addStretch(1)
        sets_row.addWidget(self._sets_count_lbl)
        stats_layout.addLayout(sets_row)

        entries_row = QHBoxLayout()
        entries_row.setContentsMargins(0, 0, 0, 0)
        entries_lbl = QLabel("已启用 / 总词条", stats_box)
        entries_lbl.setObjectName("GlossaryStatLabel")
        self._entries_count_lbl = QLabel("0 / 0", stats_box)
        self._entries_count_lbl.setObjectName("GlossaryStatValue")
        entries_row.addWidget(entries_lbl)
        entries_row.addStretch(1)
        entries_row.addWidget(self._entries_count_lbl)
        stats_layout.addLayout(entries_row)

        root.addWidget(stats_box)

    @property
    def new_button(self) -> QPushButton:
        return self._new_btn

    @property
    def rename_button(self) -> QPushButton:
        return self._rename_btn

    @property
    def delete_button(self) -> QPushButton:
        return self._delete_btn

    @property
    def list_widget(self) -> QListWidget:
        return self._list_widget

    @property
    def sets_count_label(self) -> QLabel:
        return self._sets_count_lbl

    @property
    def entries_count_label(self) -> QLabel:
        return self._entries_count_lbl

    def set_glossaries(self, glossaries: Sequence[GlossarySet], *, selected_id: str | None) -> None:
        self._glossaries = list(glossaries)
        self._selected_id = selected_id
        self._syncing_list = True
        try:
            self._list_widget.clear()
            selected_row = -1
            for idx, gset in enumerate(self._glossaries):
                provider_tag = (
                    "Bangumi"
                    if gset.source_provider == "bangumi"
                    else ("混合" if gset.source_provider == "mixed" else "手动")
                )
                label = f"{gset.name}\n{gset.enabled_entry_count}/{gset.entry_count} 启用 · {provider_tag}"
                item = QListWidgetItem(label)
                item.setData(Qt.ItemDataRole.UserRole, gset.glossary_id)
                item.setSizeHint(QSize(0, 48))
                tip_lines = [gset.name, f"启用词条：{gset.enabled_entry_count} / {gset.entry_count}"]
                if gset.source_refs:
                    tip_lines.append("来源：" + ", ".join(gset.source_refs))
                item.setToolTip("\n".join(tip_lines))
                self._list_widget.addItem(item)
                if gset.glossary_id == selected_id:
                    selected_row = idx
            if selected_row >= 0:
                self._list_widget.setCurrentRow(selected_row)
            elif self._glossaries:
                self._list_widget.setCurrentRow(0)
                self._selected_id = self._glossaries[0].glossary_id
            else:
                self._selected_id = None
        finally:
            self._syncing_list = False

        has_selection = self._selected_id is not None
        self._empty_hint.setVisible(len(self._glossaries) == 0)
        self._rename_btn.setEnabled(has_selection)
        self._delete_btn.setEnabled(has_selection)

    def update_summary(self, summary: GlossaryHubSummary) -> None:
        self._sets_count_lbl.setText(str(summary.glossary_count))
        self._entries_count_lbl.setText(f"{summary.enabled_entry_count} / {summary.total_entry_count}")

    def _on_current_item_changed(self, current: QListWidgetItem | None, _previous: QListWidgetItem | None) -> None:
        if self._syncing_list:
            return
        gid = str(current.data(Qt.ItemDataRole.UserRole)) if current is not None else ""
        self._selected_id = gid or None
        has_sel = self._selected_id is not None
        self._rename_btn.setEnabled(has_sel)
        self._delete_btn.setEnabled(has_sel)
        if gid:
            self.glossary_selected.emit(gid)

    def _on_rename_clicked(self) -> None:
        if self._selected_id:
            self.rename_glossary_requested.emit(self._selected_id)

    def _on_delete_clicked(self) -> None:
        if self._selected_id:
            self.delete_glossary_requested.emit(self._selected_id)

    def _apply_theme_qss(self) -> None:
        self.setStyleSheet(_compile_left_sidebar_qss(self._theme))

    def _on_theme_changed(self, _resolved: str) -> None:
        self._apply_theme_qss()


__all__ = ["GlossaryHubLeftSidebar"]
