"""Left sessions sidebar for Wield's Native LLM Chat Workbench (`ai_workbench`).

Provides a calm, border-light Win11 Fluent sessions navigator:
- Primary `+ 新建对话` CTA button
- Live search input filtering sessions by title and CJK/English FTS5 history
- Grouped `置顶对话` / `最近对话` session list + optional FTS5 match snippet hits
- Context menu and bottom actions for `重命名`, `置顶 / 取消置顶`, and `删除`

Strictly zero `#RRGGBB` hex literals and zero `ctypes`/`winreg` imports.
"""

from __future__ import annotations

from collections.abc import Sequence

from PySide6.QtCore import QPoint, QSize, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from wield.sdk.chat_types import ChatSearchHit, ChatSession
from wield.ui_kit.icons import make_tinted_icon
from wield.ui_kit.markdown.blocks import to_svg11_color
from wield.ui_kit.theme import WieldTheme

_ROLE_SESSION_ID = int(Qt.ItemDataRole.UserRole) + 1
_ROLE_IS_PINNED = int(Qt.ItemDataRole.UserRole) + 2
_ROLE_IS_HEADER = int(Qt.ItemDataRole.UserRole) + 3


def _compile_left_sidebar_qss(theme: WieldTheme) -> str:
    t = theme.tokens
    hc_border = f"1px solid {t.border_hairline}" if theme.high_contrast else "none"
    return f"""
QWidget#AiWorkbenchLeftSidebar {{
    background: transparent;
}}
QLabel#AiSidebarTitle {{
    font-size: 16px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
}}
QLineEdit#AiWorkbenchSearchInput {{
    background-color: {t.surface_subtle};
    color: {t.text_primary};
    border: 1px solid {t.border_hairline};
    border-radius: 8px;
    padding: 6px 10px;
    font-size: 13px;
}}
QLineEdit#AiWorkbenchSearchInput:focus {{
    border: 2px solid {t.accent_primary};
    outline: none;
}}
QPushButton#AiNewChatBtn {{
    background-color: {t.accent_primary};
    color: {t.accent_text};
    border: none;
    border-radius: 8px;
    padding: 7px 12px;
    font-size: 13px;
    font-weight: 600;
}}
QPushButton#AiNewChatBtn:hover {{
    background-color: {t.accent_hover};
}}
QPushButton#AiNewChatBtn:pressed {{
    background-color: {t.accent_pressed};
}}
QPushButton#AiNewChatBtn:focus {{
    border: 2px solid {t.accent_primary};
    outline: none;
}}
QListWidget#AiWorkbenchSessionList {{
    background: transparent;
    border: {hc_border};
    border-radius: 8px;
    outline: none;
    padding: 2px 0px;
}}
QListWidget#AiWorkbenchSessionList:focus {{
    border: 2px solid {t.accent_primary};
    outline: none;
}}
QListWidget#AiWorkbenchSessionList::item {{
    background: transparent;
    color: {t.text_secondary};
    border: none;
    border-radius: 8px;
    padding: 7px 10px;
    margin: 1px 0px;
}}
QListWidget#AiWorkbenchSessionList::item:hover {{
    background-color: {t.surface_hover};
    color: {t.text_primary};
}}
QListWidget#AiWorkbenchSessionList::item:selected {{
    background-color: {t.surface_selected};
    color: {t.text_primary};
    font-weight: 600;
}}
QListWidget#AiWorkbenchSessionList::item:disabled {{
    background: transparent;
    color: {t.text_muted};
    font-size: 11px;
    font-weight: 600;
    padding: 6px 6px 2px 6px;
}}
QPushButton#AiSidebarGhostBtn {{
    background: transparent;
    color: {t.text_secondary};
    border: none;
    border-radius: 7px;
    padding: 5px 8px;
    font-size: 12px;
    font-weight: 500;
}}
QPushButton#AiSidebarGhostBtn:hover {{
    background-color: {t.surface_hover};
    color: {t.text_primary};
}}
QPushButton#AiSidebarGhostBtn:disabled {{
    color: {t.text_muted};
}}
QPushButton#AiSidebarDangerBtn {{
    background: transparent;
    color: {t.text_secondary};
    border: none;
    border-radius: 7px;
    padding: 5px 8px;
    font-size: 12px;
    font-weight: 500;
}}
QPushButton#AiSidebarDangerBtn:hover {{
    background-color: {t.status_err_hover_bg};
    color: {t.status_err};
}}
QPushButton#AiSidebarDangerBtn:disabled {{
    color: {t.text_muted};
}}
QPushButton#AiSidebarGhostBtn:focus,
QPushButton#AiSidebarDangerBtn:focus {{
    border: 2px solid {t.accent_primary};
    outline: none;
}}
QLabel#AiSidebarEmptyHint {{
    font-size: 12px;
    color: {t.text_muted};
    background: transparent;
    padding: 10px 6px;
}}
"""


class AiWorkbenchLeftSidebar(QWidget):
    """Collapsible sessions sidebar with search, pinned/recent grouping, and context menu."""

    new_session_requested = Signal()
    session_selected = Signal(str)
    search_changed = Signal(str)
    rename_session_requested = Signal(str)
    toggle_pin_requested = Signal(str, bool)
    delete_session_requested = Signal(str)

    def __init__(self, *, theme: WieldTheme, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme
        self._sessions: list[ChatSession] = []
        self._selected_id: str | None = None
        self._syncing = False

        self.setObjectName("AiWorkbenchLeftSidebar")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        self._build_ui()
        self.apply_theme(theme)
        self._theme.theme_changed.connect(self._on_theme_changed)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 14, 12, 12)
        root.setSpacing(10)

        header = QLabel("大模型工作台", self)
        header.setObjectName("AiSidebarTitle")
        root.addWidget(header)

        self._new_btn = QPushButton("新建对话", self)
        self._new_btn.setObjectName("AiNewChatBtn")
        self._new_btn.setMinimumHeight(34)
        self._new_btn.setIconSize(QSize(15, 15))
        self._new_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._new_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._new_btn.setAccessibleName("新建对话")
        self._new_btn.setToolTip("新建一段空白对话")
        self._new_btn.clicked.connect(self.new_session_requested.emit)
        root.addWidget(self._new_btn)

        self._search_input = QLineEdit(self)
        self._search_input.setObjectName("AiWorkbenchSearchInput")
        self._search_input.setPlaceholderText("搜索会话或历史消息...")
        self._search_input.setClearButtonEnabled(True)
        self._search_input.setMinimumHeight(32)
        self._search_input.setAccessibleName("搜索会话和消息历史")
        self._search_input.textChanged.connect(self.search_changed.emit)
        root.addWidget(self._search_input)

        self._list_widget = QListWidget(self)
        self._list_widget.setObjectName("AiWorkbenchSessionList")
        self._list_widget.setFrameShape(QFrame.Shape.NoFrame)
        self._list_widget.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._list_widget.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._list_widget.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self._list_widget.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._list_widget.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._list_widget.setAccessibleName("对话会话列表")
        self._list_widget.currentItemChanged.connect(self._on_current_item_changed)
        self._list_widget.itemClicked.connect(self._on_item_clicked)
        self._list_widget.customContextMenuRequested.connect(self._on_context_menu)
        root.addWidget(self._list_widget, 1)

        self._empty_hint = QLabel("暂无历史对话。\n点击上方「新建对话」或在右侧直接输入消息开始。", self)
        self._empty_hint.setObjectName("AiSidebarEmptyHint")
        self._empty_hint.setWordWrap(True)
        self._empty_hint.setVisible(False)
        root.addWidget(self._empty_hint)

        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(4)

        self._rename_btn = QPushButton("重命名", self)
        self._rename_btn.setObjectName("AiSidebarGhostBtn")
        self._rename_btn.setMinimumHeight(30)
        self._rename_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._rename_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._rename_btn.setAccessibleName("重命名当前对话")
        self._rename_btn.setEnabled(False)
        self._rename_btn.clicked.connect(self._on_rename_clicked)
        actions.addWidget(self._rename_btn, 1)

        self._pin_btn = QPushButton("置顶", self)
        self._pin_btn.setObjectName("AiSidebarGhostBtn")
        self._pin_btn.setMinimumHeight(30)
        self._pin_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._pin_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._pin_btn.setAccessibleName("置顶或取消置顶当前对话")
        self._pin_btn.setEnabled(False)
        self._pin_btn.clicked.connect(self._on_pin_clicked)
        actions.addWidget(self._pin_btn, 1)

        self._delete_btn = QPushButton("删除", self)
        self._delete_btn.setObjectName("AiSidebarDangerBtn")
        self._delete_btn.setMinimumHeight(30)
        self._delete_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._delete_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._delete_btn.setAccessibleName("删除当前对话")
        self._delete_btn.setEnabled(False)
        self._delete_btn.clicked.connect(self._on_delete_clicked)
        actions.addWidget(self._delete_btn, 1)

        root.addLayout(actions)

    @property
    def new_chat_button(self) -> QPushButton:
        return self._new_btn

    @property
    def search_input(self) -> QLineEdit:
        return self._search_input

    @property
    def session_list(self) -> QListWidget:
        return self._list_widget

    @property
    def rename_button(self) -> QPushButton:
        return self._rename_btn

    @property
    def pin_button(self) -> QPushButton:
        return self._pin_btn

    @property
    def delete_button(self) -> QPushButton:
        return self._delete_btn

    def _on_theme_changed(self, _resolved: str) -> None:
        self.apply_theme(self._theme)

    def apply_theme(self, theme: WieldTheme) -> None:
        self._theme = theme
        self.setStyleSheet(_compile_left_sidebar_qss(theme))
        t = theme.tokens
        self._new_btn.setIcon(make_tinted_icon("plus", to_svg11_color(t.accent_text)))
        self._refresh_list_icons()

    def _refresh_list_icons(self) -> None:
        t = self._theme.tokens
        pin_icon = make_tinted_icon("pin", to_svg11_color(t.accent_primary))
        chat_icon = make_tinted_icon("chat", to_svg11_color(t.text_muted))
        for idx in range(self._list_widget.count()):
            item = self._list_widget.item(idx)
            if item is None or item.data(_ROLE_IS_HEADER):
                continue
            is_pinned = bool(item.data(_ROLE_IS_PINNED))
            item.setIcon(pin_icon if is_pinned else chat_icon)

    def _add_section_header(self, label: str) -> None:
        hdr = QListWidgetItem(label)
        hdr.setFlags(Qt.ItemFlag.NoItemFlags)
        hdr.setData(_ROLE_IS_HEADER, True)
        self._list_widget.addItem(hdr)

    def _make_session_item(
        self,
        session: ChatSession,
        *,
        snippet: str = "",
    ) -> QListWidgetItem:
        title = session.title.strip() or "新对话"
        meta_parts: list[str] = []
        if session.model:
            meta_parts.append(session.model)
        meta_parts.append(f"{session.message_count} 条")
        subtitle = snippet if snippet else " · ".join(meta_parts)
        text = f"{title}\n{subtitle}"

        item = QListWidgetItem(text)
        item.setData(_ROLE_SESSION_ID, session.session_id)
        item.setData(_ROLE_IS_PINNED, session.pinned)
        item.setData(_ROLE_IS_HEADER, False)
        item.setToolTip(f"{title}\n模型：{session.model or '未指定'}\n消息数：{session.message_count}")
        return item

    def set_sessions(
        self,
        sessions: Sequence[ChatSession],
        *,
        selected_id: str | None = None,
        search_hits: Sequence[ChatSearchHit] = (),
    ) -> None:
        """Render grouped pinned/recent sessions and optional FTS5 snippet annotations."""
        self._sessions = list(sessions)
        self._selected_id = selected_id
        snippet_by_session: dict[str, str] = {}
        for hit in search_hits:
            if hit.session_id not in snippet_by_session and hit.snippet:
                snippet_by_session[hit.session_id] = hit.snippet

        self._syncing = True
        try:
            self._list_widget.clear()
            pinned = [s for s in self._sessions if s.pinned]
            recent = [s for s in self._sessions if not s.pinned]

            selected_item: QListWidgetItem | None = None
            if pinned:
                self._add_section_header("置顶对话")
                for sess in pinned:
                    it = self._make_session_item(sess, snippet=snippet_by_session.get(sess.session_id, ""))
                    self._list_widget.addItem(it)
                    if sess.session_id == selected_id:
                        selected_item = it

            if recent:
                if pinned:
                    self._add_section_header("最近对话")
                for sess in recent:
                    it = self._make_session_item(sess, snippet=snippet_by_session.get(sess.session_id, ""))
                    self._list_widget.addItem(it)
                    if sess.session_id == selected_id:
                        selected_item = it

            self._refresh_list_icons()
            if selected_item is not None:
                self._list_widget.setCurrentItem(selected_item)

            has_items = bool(self._sessions)
            self._list_widget.setVisible(has_items)
            self._empty_hint.setVisible(not has_items)
            if not has_items and self._search_input.text().strip():
                self._empty_hint.setText("未找到匹配的会话或消息内容。")
            elif not has_items:
                self._empty_hint.setText("暂无历史对话。\n点击上方「新建对话」或在右侧直接输入消息开始。")
        finally:
            self._syncing = False

        self._update_action_buttons()

    def _active_session(self) -> ChatSession | None:
        if not self._selected_id:
            return None
        for sess in self._sessions:
            if sess.session_id == self._selected_id:
                return sess
        return None

    def _update_action_buttons(self) -> None:
        active = self._active_session()
        has_active = active is not None
        self._rename_btn.setEnabled(has_active)
        self._pin_btn.setEnabled(has_active)
        self._delete_btn.setEnabled(has_active)
        if active is not None:
            self._pin_btn.setText("取消置顶" if active.pinned else "置顶")
        else:
            self._pin_btn.setText("置顶")

    def _on_current_item_changed(
        self,
        current: QListWidgetItem | None,
        _previous: QListWidgetItem | None,
    ) -> None:
        if self._syncing or current is None or current.data(_ROLE_IS_HEADER):
            return
        sid = str(current.data(_ROLE_SESSION_ID) or "").strip()
        if sid and sid != self._selected_id:
            self._selected_id = sid
            self._update_action_buttons()
            self.session_selected.emit(sid)

    def _on_item_clicked(self, item: QListWidgetItem) -> None:
        if self._syncing or item.data(_ROLE_IS_HEADER):
            return
        sid = str(item.data(_ROLE_SESSION_ID) or "").strip()
        if sid:
            self._selected_id = sid
            self._update_action_buttons()
            self.session_selected.emit(sid)

    def _on_rename_clicked(self) -> None:
        if self._selected_id:
            self.rename_session_requested.emit(self._selected_id)

    def _on_pin_clicked(self) -> None:
        active = self._active_session()
        if active is not None:
            self.toggle_pin_requested.emit(active.session_id, not active.pinned)

    def _on_delete_clicked(self) -> None:
        if self._selected_id:
            self.delete_session_requested.emit(self._selected_id)

    def _on_context_menu(self, pos: QPoint) -> None:
        item = self._list_widget.itemAt(pos)
        if item is None or item.data(_ROLE_IS_HEADER):
            return
        sid = str(item.data(_ROLE_SESSION_ID) or "").strip()
        if not sid:
            return
        is_pinned = bool(item.data(_ROLE_IS_PINNED))
        t = self._theme.tokens
        menu = QMenu(self)
        rename_act = menu.addAction(make_tinted_icon("edit", to_svg11_color(t.text_secondary)), "重命名")
        pin_act = menu.addAction(
            make_tinted_icon("pin", to_svg11_color(t.text_secondary)),
            "取消置顶" if is_pinned else "置顶对话",
        )
        menu.addSeparator()
        del_act = menu.addAction(make_tinted_icon("trash", to_svg11_color(t.status_err)), "删除对话")
        chosen = menu.exec(self._list_widget.viewport().mapToGlobal(pos))
        if chosen == rename_act:
            self.rename_session_requested.emit(sid)
        elif chosen == pin_act:
            self.toggle_pin_requested.emit(sid, not is_pinned)
        elif chosen == del_act:
            self.delete_session_requested.emit(sid)


__all__ = [
    "AiWorkbenchLeftSidebar",
]
