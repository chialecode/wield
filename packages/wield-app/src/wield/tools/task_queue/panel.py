"""Native PySide6-Essentials UI widgets for Wield's unified Background Task Queue (`task_queue`).

Supports 1,000+ queued transcription/download items cleanly via a virtualized `QListView`
(`uniformItemSizes=True`), keyboard-accessible actions, search, reorder, remove, cancel,
clear-queue, retry, and double-click target navigation. Zero WebView, zero hardcoded colors.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
import contextlib
from enum import IntEnum
import os

from PySide6.QtCore import (
    QAbstractListModel,
    QModelIndex,
    QPersistentModelIndex,
    QPoint,
    QRect,
    QRectF,
    QSize,
    Qt,
    Signal,
)
from PySide6.QtGui import QAction, QColor, QFont, QFontMetrics, QPainter
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListView,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QVBoxLayout,
    QWidget,
)

from wield.tools.task_queue.controller import (
    TASK_FILTER_ENTRIES,
    TaskQueueController,
    TaskQueueFilter,
    TaskQueueItem,
    TaskQueueSnapshot,
    task_category_label_zh,
    task_state_label_zh,
)
from wield.ui_kit.theme import WieldTheme
from wield.ui_kit.tokens import MONO_FONT_FAMILY
from wield.ui_kit.widgets import WieldPaneHeader, repolish_widget

TASK_ROW_HEIGHT = 70
ConfirmActionCallback = Callable[[str, str], bool]


def _parse_theme_color(spec: str) -> QColor:
    cleaned = spec.strip()
    if cleaned.lower().startswith("rgba(") and cleaned.endswith(")"):
        parts = [p.strip() for p in cleaned[5:-1].split(",")]
        if len(parts) == 4:
            with contextlib.suppress(ValueError):
                r, g, b = int(float(parts[0])), int(float(parts[1])), int(float(parts[2]))
                alpha_f = float(parts[3])
                a = int(round(alpha_f * 255)) if alpha_f <= 1.0 else int(round(alpha_f))
                return QColor(r, g, b, max(0, min(255, a)))
    return QColor(cleaned)


class TaskQueueRoles(IntEnum):
    ITEM = int(Qt.ItemDataRole.UserRole) + 1
    TASK_ID = int(Qt.ItemDataRole.UserRole) + 2


def _build_task_queue_qss(theme: WieldTheme) -> str:
    t = theme.tokens
    hc_border = f"1px solid {t.border_hairline}"
    return f"""
QWidget#TaskQueueSidebar, QWidget#TaskQueuePanel {{
    background-color: transparent;
}}

QPushButton#TaskQueueNavButton {{
    background-color: transparent;
    color: {t.text_secondary};
    border: none;
    border-radius: 6px;
    padding: 6px 10px;
    text-align: left;
    font-size: 13px;
}}

QPushButton#TaskQueueNavButton:hover {{
    background-color: {t.surface_hover};
    color: {t.text_primary};
}}

QPushButton#TaskQueueNavButton:checked {{
    background-color: {t.surface_selected};
    color: {t.text_primary};
    font-weight: 600;
}}

QFrame#TaskQueueSummaryCard {{
    background-color: {t.surface_subtle};
    border: {hc_border};
    border-radius: 8px;
}}

QLineEdit#TaskQueueSearchInput {{
    background-color: {t.surface_subtle};
    color: {t.text_primary};
    border: {hc_border};
    border-radius: 6px;
    padding: 4px 10px;
    font-size: 13px;
    selection-background-color: {t.accent_primary};
    selection-color: {t.accent_text};
}}

QLineEdit#TaskQueueSearchInput:focus {{
    background-color: {t.surface_elevated};
    border: 1px solid {t.accent_primary};
}}

QPushButton#TaskQueueActionButton {{
    background-color: {t.surface_subtle};
    color: {t.text_primary};
    border: {hc_border};
    border-radius: 6px;
    padding: 4px 10px;
    font-size: 12px;
    font-weight: 500;
}}

QPushButton#TaskQueueActionButton:hover {{
    background-color: {t.surface_hover};
}}

QPushButton#TaskQueueActionButton:disabled {{
    color: {t.text_muted};
    background-color: transparent;
}}

QPushButton#TaskQueueActionButton:focus,
QPushButton#TaskQueueDangerButton:focus,
QPushButton#TaskQueuePauseButton:focus {{
    border: 2px solid {t.accent_primary};
    outline: none;
}}

QPushButton#TaskQueuePauseButton {{
    background-color: {t.surface_subtle};
    color: {t.text_primary};
    border: {hc_border};
    border-radius: 6px;
    padding: 4px 12px;
    font-size: 12px;
    font-weight: 600;
}}

QPushButton#TaskQueuePauseButton:hover {{
    background-color: {t.surface_hover};
}}

QPushButton#TaskQueuePauseButton[paused="true"] {{
    background-color: {t.accent_cta_bg};
    color: {t.accent_cta_text};
    border: none;
    border-bottom: 1px solid {t.accent_cta_border_bottom};
}}

QPushButton#TaskQueuePauseButton[paused="true"]:hover {{
    background-color: {t.accent_cta_hover};
}}

QPushButton#TaskQueuePauseButton[paused="true"]:pressed {{
    background-color: {t.accent_cta_pressed};
}}

QPushButton#TaskQueuePauseButton[paused="true"]:focus {{
    border: 2px solid {t.accent_primary};
    outline: none;
}}

QPushButton#TaskQueuePauseButton:disabled {{
    color: {t.text_muted};
    background-color: transparent;
    border: {hc_border};
}}

QFrame#TaskQueuePausedBanner {{
    background-color: {t.surface_subtle};
    border: 1px solid {t.status_warn};
    border-radius: 8px;
}}

QLabel#TaskQueuePausedBannerText {{
    color: {t.text_primary};
    font-size: 12px;
    font-weight: 500;
    background: transparent;
}}

QPushButton#TaskQueueDangerButton {{
    background-color: {t.surface_subtle};
    color: {t.status_err};
    border: {hc_border};
    border-radius: 6px;
    padding: 4px 10px;
    font-size: 12px;
    font-weight: 600;
}}

QPushButton#TaskQueueDangerButton:hover {{
    background-color: {t.surface_hover};
}}

QPushButton#TaskQueueDangerButton:disabled {{
    color: {t.text_muted};
    background-color: transparent;
}}

QListView#TaskQueueListView {{
    background-color: transparent;
    border: none;
    outline: none;
}}

QLabel#TaskQueueSectionTitle {{
    color: {t.text_primary};
    font-size: 16px;
    font-weight: 600;
}}

QLabel#TaskQueueMetaText {{
    color: {t.text_muted};
    font-size: 12px;
}}
"""


def _default_confirm_dialog(parent: QWidget, title: str, message: str) -> bool:
    if (
        os.environ.get("WIELD_QUIET", "").strip() == "1"
        or os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen"
    ):
        return True
    box = QMessageBox(parent)
    box.setWindowTitle(title)
    box.setText(message)
    box.setIcon(QMessageBox.Icon.Warning)
    confirm_btn = box.addButton("确认执行", QMessageBox.ButtonRole.AcceptRole)
    cancel_btn = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(cancel_btn)
    box.setEscapeButton(cancel_btn)
    box.exec()
    return box.clickedButton() is confirm_btn


class TaskQueueListModel(QAbstractListModel):
    """Virtualized list model backing 1,000+ queued/running/finished tasks."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._items: list[TaskQueueItem] = []

    def set_items(self, items: Sequence[TaskQueueItem]) -> None:
        incoming = list(items)
        if len(incoming) == len(self._items) and all(
            old.task_id == new.task_id for old, new in zip(self._items, incoming, strict=True)
        ):
            self._items = incoming
            if incoming:
                self.dataChanged.emit(self.index(0, 0), self.index(len(incoming) - 1, 0))
            return
        self.beginResetModel()
        self._items = incoming
        self.endResetModel()

    def item_at(self, row: int) -> TaskQueueItem | None:
        if 0 <= row < len(self._items):
            return self._items[row]
        return None

    def row_for_task_id(self, task_id: str) -> int:
        for i, item in enumerate(self._items):
            if item.task_id == task_id:
                return i
        return -1

    def rowCount(self, parent: QModelIndex | QPersistentModelIndex = QModelIndex()) -> int:  # noqa: B008
        if parent.isValid():
            return 0
        return len(self._items)

    def data(self, index: QModelIndex | QPersistentModelIndex, role: int = int(Qt.ItemDataRole.DisplayRole)) -> object:
        if not index.isValid():
            return None
        row = index.row()
        if row < 0 or row >= len(self._items):
            return None
        item = self._items[row]
        if role == int(Qt.ItemDataRole.DisplayRole):
            return item.title
        if role == int(Qt.ItemDataRole.ToolTipRole):
            parts = [item.title]
            if item.subtitle:
                parts.append(item.subtitle)
            if item.detail:
                parts.append(item.detail)
            return "\n".join(parts)
        if role == int(TaskQueueRoles.ITEM):
            return item
        if role == int(TaskQueueRoles.TASK_ID):
            return item.task_id
        return None


class TaskQueueItemDelegate(QStyledItemDelegate):
    """Calm borderless row delegate painting task state, category, metadata, and slim progress bar."""

    def __init__(self, theme: WieldTheme, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex | QPersistentModelIndex) -> QSize:
        del index
        return QSize(max(240, option.rect.width()), TASK_ROW_HEIGHT)

    def paint(
        self,
        painter: QPainter,
        option: QStyleOptionViewItem,
        index: QModelIndex | QPersistentModelIndex,
    ) -> None:
        item = index.data(int(TaskQueueRoles.ITEM))
        if not isinstance(item, TaskQueueItem):
            super().paint(painter, option, index)
            return

        t = self._theme.tokens
        is_selected = bool(option.state & QStyle.StateFlag.State_Selected)
        is_hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)

        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        rect = option.rect
        card = QRectF(rect.x() + 4, rect.y() + 3, max(0, rect.width() - 8), max(0, rect.height() - 6))
        if is_selected:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(_parse_theme_color(t.surface_selected))
            painter.drawRoundedRect(card, 8.0, 8.0)
        elif is_hovered:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(_parse_theme_color(t.surface_hover))
            painter.drawRoundedRect(card, 8.0, 8.0)
        elif item.state == "running":
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(_parse_theme_color(t.surface_subtle))
            painter.drawRoundedRect(card, 8.0, 8.0)

        left = int(card.x()) + 12
        right = int(card.right()) - 12
        width = max(80, right - left)

        # Status badge (right side of line 1)
        if item.state == "queued" and item.queue_index is not None:
            badge_text = f"◷ 排队 #{item.queue_index + 1}"
            badge_color = QColor(t.text_secondary)
        elif item.state == "running":
            pct = max(0, min(100, int(round(item.progress_ratio * 100))))
            badge_text = f"◐ 进行中 {pct}%"
            badge_color = QColor(t.accent_primary)
        elif item.state == "completed":
            badge_text = "● 已完成"
            badge_color = QColor(t.status_ok)
        elif item.state == "cancelled":
            badge_text = "⊘ 已取消"
            badge_color = QColor(t.status_warn)
        else:
            badge_text = "▲ 失败"
            badge_color = QColor(t.status_err)

        badge_font = QFont(option.font)
        badge_font.setFamilies([MONO_FONT_FAMILY, "Consolas", "monospace"])
        badge_font.setPixelSize(11)
        badge_font.setWeight(QFont.Weight.DemiBold)
        badge_fm = QFontMetrics(badge_font)
        badge_w = badge_fm.horizontalAdvance(badge_text) + 6

        # Category tag (left of title)
        cat_text = task_category_label_zh(item.category)
        cat_font = QFont(option.font)
        cat_font.setPixelSize(11)
        cat_font.setWeight(QFont.Weight.Medium)
        cat_fm = QFontMetrics(cat_font)
        cat_w = cat_fm.horizontalAdvance(cat_text) + 12
        cat_rect = QRectF(left, card.y() + 10, cat_w, 18)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(_parse_theme_color(t.surface_hover if not is_selected else t.surface_elevated))
        painter.drawRoundedRect(cat_rect, 4.0, 4.0)
        painter.setFont(cat_font)
        painter.setPen(QColor(t.text_secondary))
        painter.drawText(cat_rect, Qt.AlignmentFlag.AlignCenter, cat_text)

        # Title
        title_left = left + int(cat_w) + 8
        title_w = max(40, right - title_left - badge_w - 8)
        title_font = QFont(option.font)
        title_font.setPixelSize(13)
        title_font.setWeight(QFont.Weight.DemiBold if item.state == "running" else QFont.Weight.Medium)
        title_fm = QFontMetrics(title_font)
        painter.setFont(title_font)
        painter.setPen(QColor(t.text_primary))
        painter.drawText(
            QRect(title_left, int(card.y()) + 9, title_w, 20),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            title_fm.elidedText(item.title, Qt.TextElideMode.ElideMiddle, title_w),
        )

        # Right status text
        painter.setFont(badge_font)
        painter.setPen(badge_color)
        painter.drawText(
            QRect(right - badge_w, int(card.y()) + 9, badge_w, 20),
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            badge_text,
        )

        # Line 2: subtitle + detail
        meta_parts = [p for p in (item.subtitle, item.detail) if p]
        meta_text = " · ".join(meta_parts) if meta_parts else task_state_label_zh(item.state)
        meta_font = QFont(option.font)
        meta_font.setPixelSize(11)
        meta_fm = QFontMetrics(meta_font)
        painter.setFont(meta_font)
        painter.setPen(QColor(t.text_muted))
        painter.drawText(
            QRect(left, int(card.y()) + 33, width, 16),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            meta_fm.elidedText(meta_text, Qt.TextElideMode.ElideRight, width),
        )

        # Slim progress bar for running tasks
        if item.state == "running":
            bar_y = card.bottom() - 8
            track = QRectF(left, bar_y, width, 4.0)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(_parse_theme_color(t.surface_hover))
            painter.drawRoundedRect(track, 2.0, 2.0)
            ratio = max(0.0, min(1.0, float(item.progress_ratio)))
            if ratio > 0.0:
                fill_w = max(6.0, width * ratio)
                fill = QRectF(left, bar_y, min(float(width), fill_w), 4.0)
                painter.setBrush(QColor(t.accent_primary))
                painter.drawRoundedRect(fill, 2.0, 2.0)

        painter.restore()


class TaskQueueSidebar(QWidget):
    """Left filter navigation sidebar for `task_queue`."""

    filter_changed = Signal(str)
    toggle_pause_requested = Signal()
    clear_queue_requested = Signal()
    cancel_all_requested = Signal()

    def __init__(self, *, theme: WieldTheme, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("TaskQueueSidebar")
        self._theme = theme
        self._current_filter: TaskQueueFilter = "all"
        self._nav_buttons: dict[TaskQueueFilter, QPushButton] = {}
        self._build_ui()
        self._apply_theme()
        self._theme.theme_changed.connect(self._on_theme_changed)

    def _on_theme_changed(self, _mode: str) -> None:
        self._apply_theme()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self._header = WieldPaneHeader("任务队列", parent=self)
        layout.addWidget(self._header)

        body = QWidget(self)
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(8, 10, 8, 10)
        body_layout.setSpacing(6)

        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        for flt_key, label in TASK_FILTER_ENTRIES:
            btn = QPushButton(f"{label}  (0)", body)
            btn.setObjectName("TaskQueueNavButton")
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setMinimumHeight(32)
            btn.setAccessibleName(f"任务筛选：{label}")
            if flt_key == "all":
                btn.setChecked(True)

            def _on_click(_checked: bool = False, k: TaskQueueFilter = flt_key) -> None:
                self.set_filter(k, emit_signal=True)

            btn.clicked.connect(_on_click)
            self._group.addButton(btn)
            self._nav_buttons[flt_key] = btn
            body_layout.addWidget(btn)

        body_layout.addSpacing(8)

        # Compact live overview card
        card = QFrame(body)
        card.setObjectName("TaskQueueSummaryCard")
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(10, 10, 10, 10)
        card_layout.setSpacing(4)
        self._asr_stat_label = QLabel("字幕识别：空闲", card)
        self._asr_stat_label.setObjectName("TaskQueueMetaText")
        self._asr_stat_label.setWordWrap(True)
        self._asr_stat_label.setMinimumWidth(0)
        self._dl_stat_label = QLabel("模型下载：空闲", card)
        self._dl_stat_label.setObjectName("TaskQueueMetaText")
        self._dl_stat_label.setWordWrap(True)
        self._dl_stat_label.setMinimumWidth(0)
        card_layout.addWidget(self._asr_stat_label)
        card_layout.addWidget(self._dl_stat_label)
        body_layout.addWidget(card)

        body_layout.addStretch(1)

        self._pause_resume_btn = QPushButton("暂停队列", body)
        self._pause_resume_btn.setObjectName("TaskQueuePauseButton")
        self._pause_resume_btn.setProperty("paused", False)
        self._pause_resume_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._pause_resume_btn.setMinimumHeight(32)
        self._pause_resume_btn.setEnabled(False)
        self._pause_resume_btn.setAccessibleName("暂停后台任务队列")
        self._pause_resume_btn.setToolTip("温和暂停队列：当前识别完成后停止派发后续等待任务，不丢失等待列表")
        self._pause_resume_btn.clicked.connect(self.toggle_pause_requested.emit)
        body_layout.addWidget(self._pause_resume_btn)

        self._clear_queue_btn = QPushButton("清空等待队列", body)
        self._clear_queue_btn.setObjectName("TaskQueueActionButton")
        self._clear_queue_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._clear_queue_btn.setMinimumHeight(32)
        self._clear_queue_btn.setAccessibleName("清空全部等待中的任务队列")
        self._clear_queue_btn.setToolTip("仅移除尚未开始的等待队列项，不中断当前进行中的任务")
        self._clear_queue_btn.clicked.connect(self.clear_queue_requested.emit)
        body_layout.addWidget(self._clear_queue_btn)

        self._cancel_all_btn = QPushButton("停止当前并清空队列", body)
        self._cancel_all_btn.setObjectName("TaskQueueDangerButton")
        self._cancel_all_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._cancel_all_btn.setMinimumHeight(32)
        self._cancel_all_btn.setAccessibleName("取消全部进行中与排队任务")
        self._cancel_all_btn.setToolTip("停止当前运行中的转写/下载并清空全部等待队列")
        self._cancel_all_btn.clicked.connect(self.cancel_all_requested.emit)
        body_layout.addWidget(self._cancel_all_btn)

        layout.addWidget(body, 1)

    def _apply_theme(self) -> None:
        self.setStyleSheet(_build_task_queue_qss(self._theme))

    @property
    def current_filter(self) -> TaskQueueFilter:
        return self._current_filter

    @property
    def pause_resume_button(self) -> QPushButton:
        return self._pause_resume_btn

    @property
    def asr_stat_label(self) -> QLabel:
        return self._asr_stat_label

    @property
    def clear_queue_button(self) -> QPushButton:
        return self._clear_queue_btn

    @property
    def cancel_all_button(self) -> QPushButton:
        return self._cancel_all_btn

    def set_filter(self, flt: TaskQueueFilter, *, emit_signal: bool = False) -> None:
        self._current_filter = flt
        btn = self._nav_buttons.get(flt)
        if btn is not None and not btn.isChecked():
            btn.setChecked(True)
        if emit_signal:
            self.filter_changed.emit(flt)

    def update_snapshot(self, snap: TaskQueueSnapshot) -> None:
        for flt_key, label in TASK_FILTER_ENTRIES:
            btn = self._nav_buttons.get(flt_key)
            if btn is not None:
                count = snap.count_for_filter(flt_key)
                btn.setText(f"{label}  ({count})")
        if snap.pausing_draining:
            self._asr_stat_label.setText(f"字幕识别：当前收尾中 · 已暂停 {snap.asr_queued_count}")
        elif snap.queue_paused:
            self._asr_stat_label.setText(f"字幕识别：已暂停 · 排队 {snap.asr_queued_count}")
        elif snap.asr_running_count > 0 or snap.asr_queued_count > 0:
            self._asr_stat_label.setText(f"字幕识别：运行 {snap.asr_running_count} · 排队 {snap.asr_queued_count}")
        else:
            self._asr_stat_label.setText("字幕识别：空闲")
        if snap.download_active_count > 0:
            self._dl_stat_label.setText(f"模型下载：进行中 {snap.download_active_count}")
        else:
            self._dl_stat_label.setText("模型下载：空闲")

        can_toggle_pause = snap.queue_paused or snap.asr_running_count > 0 or snap.asr_queued_count > 0
        self._pause_resume_btn.setEnabled(can_toggle_pause)
        self._pause_resume_btn.setProperty("paused", snap.queue_paused)
        if snap.queue_paused:
            self._pause_resume_btn.setText("继续队列")
            self._pause_resume_btn.setAccessibleName("继续后台任务队列")
            self._pause_resume_btn.setToolTip("解除队列暂停，按原顺序继续串行识别等待中的任务")
        else:
            self._pause_resume_btn.setText("暂停队列")
            self._pause_resume_btn.setAccessibleName("暂停后台任务队列")
            self._pause_resume_btn.setToolTip("温和暂停队列：当前识别完成后停止派发后续等待任务，不丢失等待列表")
        repolish_widget(self._pause_resume_btn)

        self._clear_queue_btn.setEnabled(snap.queued_count > 0)
        self._cancel_all_btn.setEnabled((snap.running_count + snap.queued_count) > 0)


class TaskQueuePanel(QWidget):
    """Main virtualized task-queue dashboard with search, reorder, remove, cancel, retry, and navigation."""

    def __init__(
        self,
        *,
        controller: TaskQueueController,
        theme: WieldTheme,
        confirm_handler: ConfirmActionCallback | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("TaskQueuePanel")
        self._controller = controller
        self._theme = theme
        self._confirm_handler = confirm_handler
        self._state_filter: TaskQueueFilter = "all"
        self._model = TaskQueueListModel(parent=self)
        self._delegate = TaskQueueItemDelegate(theme, parent=self)

        self._build_ui()
        self._wire_signals()
        self._apply_theme()
        self._theme.theme_changed.connect(self._on_theme_changed)
        self.apply_snapshot(self._controller.snapshot)

    def _on_theme_changed(self, _mode: str) -> None:
        self._apply_theme()

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        # Header row: title + search + utility actions (compact min-width so 960x640 never overlaps)
        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(8)

        self._title_label = QLabel("任务队列管理", self)
        self._title_label.setObjectName("TaskQueueSectionTitle")
        top_row.addWidget(self._title_label, 0)

        top_row.addStretch(1)

        self._search_input = QLineEdit(self)
        self._search_input.setObjectName("TaskQueueSearchInput")
        self._search_input.setPlaceholderText("搜索任务文件名、路径或模型...")
        self._search_input.setClearButtonEnabled(True)
        self._search_input.setMinimumWidth(150)
        self._search_input.setMaximumWidth(280)
        self._search_input.setMinimumHeight(32)
        self._search_input.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._search_input.setAccessibleName("搜索任务队列")
        top_row.addWidget(self._search_input, 1)

        self._pause_resume_btn = QPushButton("暂停队列", self)
        self._pause_resume_btn.setObjectName("TaskQueuePauseButton")
        self._pause_resume_btn.setProperty("paused", False)
        self._pause_resume_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._pause_resume_btn.setMinimumHeight(32)
        self._pause_resume_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._pause_resume_btn.setEnabled(False)
        self._pause_resume_btn.setAccessibleName("暂停后台任务队列")
        self._pause_resume_btn.setToolTip("温和暂停队列：当前识别完成后停止派发后续等待任务，不丢失等待列表")
        top_row.addWidget(self._pause_resume_btn, 0)

        self._clear_history_btn = QPushButton("清空历史", self)
        self._clear_history_btn.setObjectName("TaskQueueActionButton")
        self._clear_history_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._clear_history_btn.setMinimumHeight(32)
        self._clear_history_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._clear_history_btn.setAccessibleName("清空已完成与失败历史记录")
        top_row.addWidget(self._clear_history_btn, 0)

        self._refresh_btn = QPushButton("刷新", self)
        self._refresh_btn.setObjectName("TaskQueueActionButton")
        self._refresh_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._refresh_btn.setMinimumHeight(32)
        self._refresh_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._refresh_btn.setAccessibleName("刷新任务队列列表")
        top_row.addWidget(self._refresh_btn, 0)
        layout.addLayout(top_row)

        # Full-width summary line beneath header (wraps cleanly without inflating header min-width)
        self._summary_label = QLabel("当前无活跃或等待任务", self)
        self._summary_label.setObjectName("TaskQueueMetaText")
        self._summary_label.setWordWrap(True)
        self._summary_label.setMinimumWidth(0)
        layout.addWidget(self._summary_label)

        # Slim contextual paused status banner (visible only while ASR queue is paused)
        self._paused_banner = QFrame(self)
        self._paused_banner.setObjectName("TaskQueuePausedBanner")
        self._paused_banner.setVisible(False)
        banner_layout = QHBoxLayout(self._paused_banner)
        banner_layout.setContentsMargins(12, 8, 12, 8)
        banner_layout.setSpacing(8)

        self._paused_banner_label = QLabel("", self._paused_banner)
        self._paused_banner_label.setObjectName("TaskQueuePausedBannerText")
        self._paused_banner_label.setWordWrap(True)
        self._paused_banner_label.setMinimumWidth(0)
        banner_layout.addWidget(self._paused_banner_label, 1)

        self._stop_requeue_btn = QPushButton("立即停止当前并放回队首", self._paused_banner)
        self._stop_requeue_btn.setObjectName("TaskQueueActionButton")
        self._stop_requeue_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._stop_requeue_btn.setMinimumHeight(32)
        self._stop_requeue_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._stop_requeue_btn.setAccessibleName("立即停止当前识别并放回队首")
        self._stop_requeue_btn.setToolTip("立即中止当前运行中的识别任务释放显存/算力，并将其无损放回等待队列第 1 位")
        self._stop_requeue_btn.setVisible(False)
        banner_layout.addWidget(self._stop_requeue_btn, 0)

        self._banner_resume_btn = QPushButton("继续队列", self._paused_banner)
        self._banner_resume_btn.setObjectName("TaskQueuePauseButton")
        self._banner_resume_btn.setProperty("paused", True)
        self._banner_resume_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._banner_resume_btn.setMinimumHeight(32)
        self._banner_resume_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._banner_resume_btn.setAccessibleName("继续执行等待中的任务队列")
        self._banner_resume_btn.setToolTip("解除队列暂停并按原顺序继续串行识别")
        banner_layout.addWidget(self._banner_resume_btn, 0)
        layout.addWidget(self._paused_banner)

        # Contextual selection action strip
        act_row = QHBoxLayout()
        act_row.setContentsMargins(0, 0, 0, 0)
        act_row.setSpacing(6)

        self._move_top_btn = self._make_action_btn("置顶", "将选中的等待任务移至队首")
        self._move_up_btn = self._make_action_btn("上移", "将选中的等待任务前移一位")
        self._move_down_btn = self._make_action_btn("下移", "将选中的等待任务后移一位")
        self._remove_btn = self._make_action_btn("移出队列", "将选中的等待任务从队列中移除")
        self._cancel_btn = self._make_action_btn("取消任务", "取消选中的进行中任务", danger=True)
        self._retry_btn = self._make_action_btn("重试", "将选中的失败/已取消任务重新加入队列")
        self._open_btn = self._make_action_btn("查看目标", "在字幕工坊或模型中心打开对应条目")

        for btn in (
            self._move_top_btn,
            self._move_up_btn,
            self._move_down_btn,
            self._remove_btn,
            self._cancel_btn,
            self._retry_btn,
            self._open_btn,
        ):
            act_row.addWidget(btn)
        act_row.addStretch(1)
        layout.addLayout(act_row)

        # Virtualized list view
        self._list_view = QListView(self)
        self._list_view.setObjectName("TaskQueueListView")
        self._list_view.setModel(self._model)
        self._list_view.setItemDelegate(self._delegate)
        self._list_view.setUniformItemSizes(True)
        self._list_view.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self._list_view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._list_view.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self._list_view.setMouseTracking(True)
        self._list_view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._list_view.setAccessibleName("后台任务队列列表")
        layout.addWidget(self._list_view, 1)

        self._empty_label = QLabel(
            "当前暂无后台任务。\n在字幕工坊点击「开始识别」「批量识别」或在模型中心下载组件时，所有任务都会统一汇总在此管理。",
            self,
        )
        self._empty_label.setObjectName("TaskQueueMetaText")
        self._empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._empty_label.setWordWrap(True)
        layout.addWidget(self._empty_label, 1)

    def _make_action_btn(self, text: str, tooltip: str, *, danger: bool = False) -> QPushButton:
        btn = QPushButton(text, self)
        btn.setObjectName("TaskQueueDangerButton" if danger else "TaskQueueActionButton")
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setMinimumHeight(30)
        btn.setAccessibleName(text)
        btn.setToolTip(tooltip)
        btn.setEnabled(False)
        return btn

    def _wire_signals(self) -> None:
        self._search_input.textChanged.connect(lambda _txt: self._rebuild_visible_rows())
        self._pause_resume_btn.clicked.connect(self._controller.toggle_queue_pause)
        self._stop_requeue_btn.clicked.connect(lambda _c=False: self._controller.pause_queue(stop_current=True))
        self._banner_resume_btn.clicked.connect(self._controller.resume_queue)
        self._refresh_btn.clicked.connect(self._controller.refresh)
        self._clear_history_btn.clicked.connect(self._controller.clear_history)

        self._move_top_btn.clicked.connect(lambda _c=False: self._on_move_selected(target_index=0))
        self._move_up_btn.clicked.connect(lambda _c=False: self._on_move_selected(delta=-1))
        self._move_down_btn.clicked.connect(lambda _c=False: self._on_move_selected(delta=1))
        self._remove_btn.clicked.connect(self._on_remove_selected)
        self._cancel_btn.clicked.connect(self._on_cancel_selected)
        self._retry_btn.clicked.connect(self._on_retry_selected)
        self._open_btn.clicked.connect(self._on_open_selected)

        sel = self._list_view.selectionModel()
        if sel is not None:
            sel.selectionChanged.connect(lambda *_args: self._sync_action_buttons())
        self._list_view.doubleClicked.connect(self._on_double_clicked)
        self._list_view.customContextMenuRequested.connect(self._on_context_menu)

    def _apply_theme(self) -> None:
        self.setStyleSheet(_build_task_queue_qss(self._theme))
        vp = self._list_view.viewport()
        if vp is not None:
            vp.update()

    @property
    def list_model(self) -> TaskQueueListModel:
        return self._model

    @property
    def list_view(self) -> QListView:
        return self._list_view

    @property
    def search_input(self) -> QLineEdit:
        return self._search_input

    @property
    def summary_label(self) -> QLabel:
        return self._summary_label

    @property
    def pause_resume_button(self) -> QPushButton:
        return self._pause_resume_btn

    @property
    def paused_banner(self) -> QFrame:
        return self._paused_banner

    @property
    def paused_banner_label(self) -> QLabel:
        return self._paused_banner_label

    @property
    def stop_requeue_button(self) -> QPushButton:
        return self._stop_requeue_btn

    @property
    def banner_resume_button(self) -> QPushButton:
        return self._banner_resume_btn

    @property
    def move_top_button(self) -> QPushButton:
        return self._move_top_btn

    @property
    def move_up_button(self) -> QPushButton:
        return self._move_up_btn

    @property
    def move_down_button(self) -> QPushButton:
        return self._move_down_btn

    @property
    def remove_button(self) -> QPushButton:
        return self._remove_btn

    @property
    def cancel_button(self) -> QPushButton:
        return self._cancel_btn

    @property
    def retry_button(self) -> QPushButton:
        return self._retry_btn

    @property
    def open_button(self) -> QPushButton:
        return self._open_btn

    def set_state_filter(self, flt: TaskQueueFilter) -> None:
        self._state_filter = flt
        self._rebuild_visible_rows()

    def apply_snapshot(self, snap: TaskQueueSnapshot) -> None:
        parts: list[str] = []
        if snap.pausing_draining:
            parts.append("队列已暂停（当前任务收尾中）")
        elif snap.queue_paused:
            parts.append("队列已暂停")
        if snap.running_count > 0:
            parts.append(f"进行中 {snap.running_count}")
        if snap.queued_count > 0:
            parts.append(f"等待中 {snap.queued_count}")
        if snap.completed_count > 0:
            parts.append(f"已完成 {snap.completed_count}")
        if snap.failed_count > 0:
            parts.append(f"失败/已取消 {snap.failed_count}")
        self._summary_label.setText(" · ".join(parts) if parts else "当前无活跃或等待任务")

        can_toggle_pause = snap.queue_paused or snap.asr_running_count > 0 or snap.asr_queued_count > 0
        self._pause_resume_btn.setEnabled(can_toggle_pause)
        self._pause_resume_btn.setProperty("paused", snap.queue_paused)
        if snap.queue_paused:
            self._pause_resume_btn.setText("继续队列")
            self._pause_resume_btn.setAccessibleName("继续后台任务队列")
            self._pause_resume_btn.setToolTip("解除队列暂停，按原顺序继续串行识别等待中的任务")
        else:
            self._pause_resume_btn.setText("暂停队列")
            self._pause_resume_btn.setAccessibleName("暂停后台任务队列")
            self._pause_resume_btn.setToolTip("温和暂停队列：当前识别完成后停止派发后续等待任务，不丢失等待列表")
        repolish_widget(self._pause_resume_btn)

        self._paused_banner.setVisible(snap.queue_paused)
        if snap.queue_paused:
            if snap.pausing_draining:
                self._paused_banner_label.setText("⏸ 队列已暂停：当前识别完成后将停止继续派发，不会丢失等待队列")
                self._stop_requeue_btn.setVisible(True)
            else:
                self._paused_banner_label.setText(f"⏸ 队列已暂停：剩余 {snap.asr_queued_count} 项等待任务保留原顺序")
                self._stop_requeue_btn.setVisible(False)
        else:
            self._stop_requeue_btn.setVisible(False)

        self._clear_history_btn.setEnabled((snap.completed_count + snap.failed_count) > 0)
        self._rebuild_visible_rows()

    def _rebuild_visible_rows(self) -> None:
        selected_ids = {item.task_id for item in self.selected_items()}
        vbar = self._list_view.verticalScrollBar()
        saved_scroll = int(vbar.value()) if vbar is not None else 0
        rows = self._controller.filtered_items(
            state_filter=self._state_filter,
            query=self._search_input.text(),
        )
        self._model.set_items(rows)
        has_rows = len(rows) > 0
        self._list_view.setVisible(has_rows)
        self._empty_label.setVisible(not has_rows)

        if vbar is not None and has_rows:
            vbar.setValue(max(vbar.minimum(), min(vbar.maximum(), saved_scroll)))

        if selected_ids and has_rows:
            sel = self._list_view.selectionModel()
            if sel is not None:
                from PySide6.QtCore import QItemSelectionModel

                for row_idx, item in enumerate(rows):
                    if item.task_id in selected_ids:
                        sel.select(
                            self._model.index(row_idx, 0),
                            QItemSelectionModel.SelectionFlag.Select,
                        )
        self._sync_action_buttons()

    def selected_items(self) -> list[TaskQueueItem]:
        sel = self._list_view.selectionModel()
        if sel is None:
            return []
        seen: set[str] = set()
        out: list[TaskQueueItem] = []
        for idx in sel.selectedIndexes():
            item = idx.data(int(TaskQueueRoles.ITEM))
            if isinstance(item, TaskQueueItem) and item.task_id not in seen:
                seen.add(item.task_id)
                out.append(item)
        return out

    def _sync_action_buttons(self) -> None:
        selected = self.selected_items()
        single = selected[0] if len(selected) == 1 else None
        can_reorder_single = single is not None and single.can_reorder
        q_total = self._controller.snapshot.asr_queued_count
        q_idx = single.queue_index if single is not None else None

        self._move_top_btn.setEnabled(can_reorder_single and q_idx is not None and q_idx > 0)
        self._move_up_btn.setEnabled(can_reorder_single and q_idx is not None and q_idx > 0)
        self._move_down_btn.setEnabled(can_reorder_single and q_idx is not None and q_idx + 1 < q_total)
        self._remove_btn.setEnabled(any(item.can_remove for item in selected))
        self._cancel_btn.setEnabled(any(item.can_cancel for item in selected))
        self._retry_btn.setEnabled(any(item.can_retry for item in selected))
        self._open_btn.setEnabled(single is not None and single.can_open)

    def confirm_action(self, title: str, message: str) -> bool:
        if self._confirm_handler is not None:
            return bool(self._confirm_handler(title, message))
        return _default_confirm_dialog(self, title, message)

    def request_clear_queue(self) -> int:
        queued = self._controller.snapshot.queued_count
        if queued <= 0:
            return 0
        if not self.confirm_action(
            "清空等待队列", f"确认移除全部 {queued} 个等待中的任务？当前正在运行的任务不受影响。"
        ):
            return 0
        return self._controller.clear_queued_tasks()

    def request_cancel_all(self) -> bool:
        snap = self._controller.snapshot
        total = snap.running_count + snap.queued_count
        if total <= 0:
            return False
        if not self.confirm_action(
            "停止全部后台任务",
            f"确认取消当前 {snap.running_count} 个进行中任务，并清空 {snap.queued_count} 个等待队列任务？",
        ):
            return False
        self._controller.cancel_all_tasks()
        return True

    def _on_move_selected(self, *, target_index: int | None = None, delta: int = 0) -> None:
        selected = self.selected_items()
        if len(selected) != 1 or not selected[0].can_reorder:
            return
        self._controller.move_queued_task(selected[0], target_index=target_index, delta=delta)

    def _on_remove_selected(self) -> None:
        removable = [item for item in self.selected_items() if item.can_remove]
        if removable:
            self._controller.remove_queued_tasks(removable)

    def _on_cancel_selected(self) -> None:
        cancellable = [item for item in self.selected_items() if item.can_cancel]
        for item in cancellable:
            self._controller.cancel_task(item)

    def _on_retry_selected(self) -> None:
        retryable = [item for item in self.selected_items() if item.can_retry]
        for item in retryable:
            self._controller.retry_task(item)

    def _on_open_selected(self) -> None:
        selected = self.selected_items()
        if len(selected) == 1 and selected[0].can_open:
            self._controller.open_task_target(selected[0])

    def _on_double_clicked(self, index: QModelIndex) -> None:
        if not index.isValid():
            return
        item = index.data(int(TaskQueueRoles.ITEM))
        if isinstance(item, TaskQueueItem) and item.can_open:
            self._controller.open_task_target(item)

    def _on_context_menu(self, pos: QPoint) -> None:
        index = self._list_view.indexAt(pos)
        if not index.isValid():
            return
        item = index.data(int(TaskQueueRoles.ITEM))
        if not isinstance(item, TaskQueueItem):
            return
        menu = QMenu(self)
        try:
            if item.can_open:
                act_open = QAction("查看目标位置", menu)
                act_open.triggered.connect(lambda _c=False, it=item: self._controller.open_task_target(it))
                menu.addAction(act_open)
            if item.can_reorder:
                act_top = QAction("置顶（下一个识别）", menu)
                act_top.triggered.connect(
                    lambda _c=False, it=item: self._controller.move_queued_task(it, target_index=0)
                )
                menu.addAction(act_top)
            if item.can_remove:
                act_rm = QAction("从等待队列移除", menu)
                act_rm.triggered.connect(lambda _c=False, it=item: self._controller.remove_queued_tasks([it]))
                menu.addAction(act_rm)
            if item.can_cancel:
                act_cancel = QAction("取消该任务", menu)
                act_cancel.triggered.connect(lambda _c=False, it=item: self._controller.cancel_task(it))
                menu.addAction(act_cancel)
            if item.can_retry:
                act_retry = QAction("重试加入队列", menu)
                act_retry.triggered.connect(lambda _c=False, it=item: self._controller.retry_task(it))
                menu.addAction(act_retry)
            vp = self._list_view.viewport()
            if vp is not None and not menu.isEmpty():
                with contextlib.suppress(RuntimeError):
                    menu.exec(vp.mapToGlobal(pos))
        finally:
            menu.deleteLater()
