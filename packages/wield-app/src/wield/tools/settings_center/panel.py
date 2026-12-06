"""Categorized Settings & About Center panel (`settings_center`, `dock_only`).

Displays a single active category page inside a `QStackedWidget` paired with
`SettingsCenterLeftSidebar`:
1. `appearance` — 外观与界面（主题模式热切换 + 可选跟随 Windows 系统强调色开关）
2. `storage` — 存储与路径（运行通道、目录模式、应用数据/导出/模型目录、浏览与快捷打开）
3. `sources` — 下载源与工具（DEC-019 官方源说明、自定义 `HF_ENDPOINT`、手动 `ffmpeg`/`mpv` 路径）
4. `asr` — 语音识别（ASR）（默认引擎联动 `default_model_id`、默认语言、Silero VAD、CPU 线程数）
5. `about` — 关于与许可（版本与通道摘要、MIT 声明、`LICENSE` 与 `THIRD-PARTY-NOTICES.txt` 只读阅读器）
"""

from __future__ import annotations

from collections.abc import Callable
import os
from pathlib import Path
import sys

from PySide6.QtCore import QPointF, QRectF, Qt, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QPainter, QPainterPath, QPaintEvent, QPen
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QStackedWidget,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from wield.core.config import AsrEngineName, ConfigManager, ThemeMode, WieldConfig, config_path_for
from wield.core.lifecycle import resolve_launcher_exe
from wield.core.paths import WieldPaths
from wield.tools.settings_center import (
    ASR_ENGINE_OPTIONS,
    ASR_LANGUAGE_PRESETS,
    PYSIDE6_REPO_URL,
    QT_LGPL_SOURCE_URL,
    SETTINGS_CATEGORIES,
    THEME_MODE_OPTIONS,
    LegalDocuments,
    SettingsCategoryId,
    apply_settings_update,
    config_supports_follow_system_accent,
    get_follow_system_accent,
    load_legal_documents,
    parse_settings_category,
    resolve_documents_dir,
    resolve_effective_models_dir,
    resolve_runtime_version,
)
from wield.ui_kit.theme import WieldTheme
from wield.ui_kit.tokens import MONO_FONT_FAMILY
from wield.ui_kit.widgets import repolish_widget

ThemeSwitchCallback = Callable[[ThemeMode], None]
FilePicker = Callable[[str, str], str]
DirPicker = Callable[[str, str], str]
DirectoryOpener = Callable[[Path], None]


def _default_open_directory(directory: Path) -> None:
    target = directory.expanduser().resolve()
    target.mkdir(parents=True, exist_ok=True)
    QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))


def _alpha_tint(color_str: str, alpha: float) -> str:
    color = QColor(color_str)
    if not color.isValid():
        return color_str
    return f"rgba({color.red()}, {color.green()}, {color.blue()}, {alpha:.3f})"


def _surface_hover(theme: WieldTheme) -> str:
    raw: object = getattr(theme.tokens, "surface_hover", None)
    if isinstance(raw, str) and raw:
        return raw
    return _alpha_tint(theme.tokens.text_primary, 0.06 if theme.is_dark else 0.045)


def _surface_selected(theme: WieldTheme) -> str:
    raw: object = getattr(theme.tokens, "surface_selected", None)
    if isinstance(raw, str) and raw:
        return raw
    return _alpha_tint(theme.tokens.text_primary, 0.10 if theme.is_dark else 0.075)


def _danger_text(theme: WieldTheme) -> str:
    raw: object = getattr(theme.tokens, "status_err_muted", None)
    if isinstance(raw, str) and raw:
        return raw
    return theme.tokens.status_err


def _compile_settings_qss(theme: WieldTheme) -> str:
    t = theme.tokens
    hover_bg = _surface_hover(theme)
    selected_bg = _surface_selected(theme)
    err_color = _danger_text(theme)
    hc_border = f"1px solid {t.border_hairline}" if theme.high_contrast else "none"
    input_rest_border = f"1px solid {t.border_strong}" if theme.high_contrast else "1px solid transparent"

    return f"""
QWidget#SettingsCenterPanel {{
    background: transparent;
}}
QScrollArea#SettingsPageScroll {{
    background: transparent;
    border: none;
}}
QWidget#SettingsPageBody {{
    background: transparent;
}}
QLabel#SettingsPageTitle {{
    font-size: 18px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
}}
QLabel#SettingsPageSubtitle {{
    font-size: 13px;
    color: {t.text_muted};
    background: transparent;
}}
QLabel#SettingsGroupHeading {{
    font-size: 13px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
}}
QLabel#SettingsFieldLabel {{
    font-size: 13px;
    font-weight: 500;
    color: {t.text_primary};
    background: transparent;
}}
QLabel#SettingsFieldHint {{
    font-size: 12px;
    color: {t.text_muted};
    background: transparent;
}}
QFrame#SettingsDivider {{
    background-color: {t.border_hairline};
    min-height: 1px;
    max-height: 1px;
}}
QFrame#SettingsCallout {{
    background-color: {t.surface_subtle};
    border: {hc_border};
    border-radius: 10px;
}}
QLineEdit#SettingsReadOnly,
QLineEdit#SettingsInput,
QComboBox#SettingsCombo,
QSpinBox#SettingsSpin {{
    background-color: {t.surface_subtle};
    color: {t.text_primary};
    border: {input_rest_border};
    border-radius: 8px;
    padding: 6px 10px;
    font-size: 13px;
}}
QLineEdit#SettingsReadOnly {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 12px;
    color: {t.text_secondary};
    border: {hc_border};
}}
QLineEdit#SettingsInput {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 12px;
}}
QLineEdit#SettingsInput:hover,
QComboBox#SettingsCombo:hover,
QSpinBox#SettingsSpin:hover {{
    background-color: {hover_bg};
}}
QLineEdit#SettingsInput:focus,
QComboBox#SettingsCombo:focus,
QSpinBox#SettingsSpin:focus {{
    background-color: {t.surface_elevated};
    border: 2px solid {t.accent_primary};
    padding: 5px 9px;
}}
QSpinBox#SettingsSpin {{
    padding-right: 26px;
}}
QSpinBox#SettingsSpin::up-button,
QSpinBox#SettingsSpin::down-button {{
    border: none;
    background: transparent;
    width: 22px;
}}
QSpinBox#SettingsSpin::up-arrow,
QSpinBox#SettingsSpin::down-arrow {{
    image: none;
    width: 0px;
    height: 0px;
}}
QComboBox#SettingsCombo {{
    padding-right: 28px;
}}
QComboBox#SettingsCombo::drop-down {{
    border: none;
    background: transparent;
    width: 24px;
}}
QComboBox#SettingsCombo::down-arrow {{
    image: none;
    width: 0px;
    height: 0px;
}}
QComboBox#SettingsCombo QAbstractItemView {{
    background-color: {t.surface_elevated};
    color: {t.text_primary};
    border: 1px solid {t.border_hairline};
    border-radius: 8px;
    padding: 4px;
    selection-background-color: {selected_bg};
    selection-color: {t.text_primary};
    outline: none;
}}
QCheckBox#SettingsCheck {{
    spacing: 10px;
    font-size: 13px;
    color: {t.text_primary};
    background: transparent;
}}
QCheckBox#SettingsCheck::indicator {{
    width: 18px;
    height: 18px;
    background: transparent;
    border: none;
}}
QCheckBox#SettingsCheck:focus {{
    outline: 2px solid {t.accent_primary};
}}
QPushButton#SettingsPrimaryBtn {{
    background-color: {t.accent_primary};
    color: {t.accent_text};
    border: none;
    border-radius: 8px;
    padding: 7px 16px;
    font-size: 13px;
    font-weight: 600;
}}
QPushButton#SettingsPrimaryBtn:hover {{
    background-color: {t.accent_hover};
}}
QPushButton#SettingsPrimaryBtn:pressed {{
    background-color: {t.accent_pressed};
}}
QPushButton#SettingsTonalBtn {{
    background-color: {t.surface_subtle};
    color: {t.text_primary};
    border: {hc_border};
    border-radius: 8px;
    padding: 6px 14px;
    font-size: 12px;
    font-weight: 500;
}}
QPushButton#SettingsTonalBtn:hover {{
    background-color: {selected_bg};
}}
QPushButton#SettingsTonalBtn:pressed {{
    background-color: {selected_bg};
}}
QPushButton#SettingsGhostBtn {{
    background: transparent;
    color: {t.text_secondary};
    border: none;
    border-radius: 8px;
    padding: 6px 10px;
    font-size: 12px;
    font-weight: 500;
}}
QPushButton#SettingsGhostBtn:hover {{
    background-color: {hover_bg};
    color: {t.text_primary};
}}
QPushButton#SettingsGhostBtn:pressed {{
    background-color: {selected_bg};
}}
QPushButton#SettingsGhostBtn:disabled,
QPushButton#SettingsTonalBtn:disabled {{
    color: {t.text_muted};
}}
QPushButton#SettingsSegmentBtn {{
    background: transparent;
    color: {t.text_secondary};
    border: none;
    border-radius: 8px;
    padding: 6px 16px;
    font-size: 12px;
    font-weight: 600;
}}
QPushButton#SettingsSegmentBtn:hover {{
    background-color: {hover_bg};
    color: {t.text_primary};
}}
QPushButton#SettingsSegmentBtn:checked {{
    background-color: {selected_bg};
    color: {t.text_primary};
    border: {hc_border};
    font-weight: 600;
}}
QPushButton#SettingsPrimaryBtn:focus,
QPushButton#SettingsTonalBtn:focus,
QPushButton#SettingsGhostBtn:focus,
QPushButton#SettingsSegmentBtn:focus {{
    border: 2px solid {t.accent_primary};
    outline: none;
}}
QFrame#SettingsFooterBar {{
    background: transparent;
    border-top: 1px solid {t.border_hairline};
}}
QLabel#SettingsFeedback {{
    font-size: 12px;
    font-weight: 500;
    color: {t.text_muted};
    background: transparent;
}}
QLabel#SettingsFeedback[tone="ok"] {{
    color: {t.status_ok};
}}
QLabel#SettingsFeedback[tone="err"] {{
    color: {err_color};
}}
QTabWidget#SettingsLegalTabs::pane {{
    border: none;
    background: transparent;
}}
QPlainTextEdit#SettingsLegalViewer {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 12px;
    color: {t.text_primary};
    background-color: {t.surface_subtle};
    border: {hc_border};
    border-radius: 10px;
    padding: 12px 14px;
}}
"""


class _CalmComboBox(QComboBox):
    """Borderless `QComboBox` painting a crisp theme-tinted chevron across Light/Dark/offscreen styles."""

    def __init__(self, *, theme: WieldTheme, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme

    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pen = QPen(QColor(self._theme.tokens.text_secondary), 1.5)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        cx = float(self.width() - 15)
        cy = float(self.height()) / 2.0
        path = QPainterPath(QPointF(cx - 4.0, cy - 2.0))
        path.lineTo(QPointF(cx, cy + 2.2))
        path.lineTo(QPointF(cx + 4.0, cy - 2.0))
        painter.drawPath(path)
        painter.end()


class _CalmSpinBox(QSpinBox):
    """Borderless `QSpinBox` painting crisp theme-tinted up/down chevrons across Light/Dark styles."""

    def __init__(self, *, theme: WieldTheme, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme

    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pen = QPen(QColor(self._theme.tokens.text_secondary), 1.4)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        cx = float(self.width() - 13)
        cy = float(self.height()) / 2.0
        up_path = QPainterPath(QPointF(cx - 3.2, cy - 2.6))
        up_path.lineTo(QPointF(cx, cy - 5.8))
        up_path.lineTo(QPointF(cx + 3.2, cy - 2.6))
        down_path = QPainterPath(QPointF(cx - 3.2, cy + 2.6))
        down_path.lineTo(QPointF(cx, cy + 5.8))
        down_path.lineTo(QPointF(cx + 3.2, cy + 2.6))
        painter.drawPath(up_path)
        painter.drawPath(down_path)
        painter.end()


class _CalmCheckBox(QCheckBox):
    """`QCheckBox` painting a clean rounded indicator and checkmark strictly from `WieldTheme` tokens."""

    def __init__(self, text: str, *, theme: WieldTheme, parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self._theme = theme

    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        t = self._theme.tokens
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        size = 18.0
        y = (float(self.height()) - size) / 2.0
        box = QRectF(1.0, y, size, size)
        if self.isChecked():
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(t.accent_primary))
            painter.drawRoundedRect(box, 5.0, 5.0)
            check_pen = QPen(QColor(t.accent_text), 2.0)
            check_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            check_pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(check_pen)
            check = QPainterPath(QPointF(box.left() + 4.5, box.top() + 9.2))
            check.lineTo(QPointF(box.left() + 7.8, box.top() + 12.6))
            check.lineTo(QPointF(box.left() + 13.8, box.top() + 5.8))
            painter.drawPath(check)
        else:
            border_color = QColor(t.text_muted if self.isEnabled() else t.border_hairline)
            painter.setPen(QPen(border_color, 1.5))
            painter.setBrush(QColor(t.surface_elevated if self._theme.is_dark else t.surface_canvas))
            painter.drawRoundedRect(box.adjusted(0.75, 0.75, -0.75, -0.75), 4.5, 4.5)
        painter.end()


def _make_btn(
    text: str,
    *,
    object_name: str,
    accessible_name: str,
    tooltip: str,
    parent: QWidget,
    checkable: bool = False,
) -> QPushButton:
    btn = QPushButton(text, parent)
    btn.setObjectName(object_name)
    btn.setCheckable(checkable)
    btn.setMinimumSize(32, 34)
    btn.setCursor(Qt.CursorShape.PointingHandCursor)
    btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
    btn.setAccessibleName(accessible_name)
    btn.setAccessibleDescription(tooltip)
    btn.setToolTip(tooltip)
    return btn


class SettingsCenterPanel(QWidget):
    """Categorized Settings & About Center panel rendered inside a `QStackedWidget`."""

    theme_mode_changed = Signal(str)
    config_changed = Signal(object)
    category_changed = Signal(str)

    def __init__(
        self,
        *,
        paths: WieldPaths,
        theme: WieldTheme,
        config_manager: ConfigManager | None = None,
        version: str | None = None,
        legal_documents: LegalDocuments | None = None,
        on_theme_changed: ThemeSwitchCallback | None = None,
        file_picker: FilePicker | None = None,
        dir_picker: DirPicker | None = None,
        directory_opener: DirectoryOpener | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._paths = paths
        self._theme = theme
        self._config_manager = config_manager if config_manager is not None else ConfigManager(config_path_for(paths))
        self._version = version if version is not None else resolve_runtime_version()
        if legal_documents is not None:
            self._legal = legal_documents
        else:
            launcher = resolve_launcher_exe()
            inferred_app_root: Path | None = launcher.parent.resolve() if launcher is not None else None
            if inferred_app_root is None:
                exe_parents = Path(os.path.abspath(sys.executable)).parents
                if len(exe_parents) >= 4:
                    cand_root = exe_parents[3]
                    if (cand_root / "LICENSE").is_file() or (cand_root / "THIRD-PARTY-NOTICES.txt").is_file():
                        inferred_app_root = cand_root
            self._legal = load_legal_documents(app_root=inferred_app_root)

        self._on_theme_changed_cb = on_theme_changed
        self._file_picker = file_picker
        self._dir_picker = dir_picker
        self._directory_opener = directory_opener if directory_opener is not None else _default_open_directory
        self._config: WieldConfig = self._config_manager.load()
        self._current_category: SettingsCategoryId = "appearance"
        self._page_widgets: dict[SettingsCategoryId, QWidget] = {}

        self.setObjectName("SettingsCenterPanel")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        self._build_ui()
        self.load_from_config(self._config)
        self.set_category("appearance")
        self._apply_theme_qss()
        self._theme.theme_changed.connect(self._on_theme_updated)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self._category_stack = QStackedWidget(self)
        self._category_stack.setObjectName("SettingsCategoryStack")
        self._category_stack.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        builders: dict[SettingsCategoryId, Callable[[], QWidget]] = {
            "appearance": self._build_appearance_page,
            "storage": self._build_storage_page,
            "sources": self._build_sources_page,
            "asr": self._build_asr_page,
            "about": self._build_about_page,
        }
        for cat_id, _title, _subtitle in SETTINGS_CATEGORIES:
            page = builders[cat_id]()
            self._page_widgets[cat_id] = page
            self._category_stack.addWidget(page)

        root.addWidget(self._category_stack, 1)

        # Quiet footer action bar with inline save feedback
        self._footer_bar = QFrame(self)
        self._footer_bar.setObjectName("SettingsFooterBar")
        footer_layout = QHBoxLayout(self._footer_bar)
        footer_layout.setContentsMargins(28, 12, 28, 12)
        footer_layout.setSpacing(10)

        self._feedback_label = QLabel("", self._footer_bar)
        self._feedback_label.setObjectName("SettingsFeedback")
        self._feedback_label.setWordWrap(True)
        footer_layout.addWidget(self._feedback_label, 1)

        self._reset_btn = _make_btn(
            "撤销未保存更改",
            object_name="SettingsGhostBtn",
            accessible_name="撤销未保存的设置更改",
            tooltip="重新从磁盘 config.toml 读取当前配置",
            parent=self._footer_bar,
        )
        self._reset_btn.clicked.connect(self.reload_from_disk)
        footer_layout.addWidget(self._reset_btn)

        self._save_btn = _make_btn(
            "保存设置",
            object_name="SettingsPrimaryBtn",
            accessible_name="保存目录、下载源与 ASR 设置",
            tooltip="校验并原子写入 config.toml（完整保留用户注释）",
            parent=self._footer_bar,
        )
        self._save_btn.clicked.connect(self.save_settings)
        footer_layout.addWidget(self._save_btn)

        root.addWidget(self._footer_bar, 0)

    def _create_category_page(self, category_id: SettingsCategoryId) -> tuple[QScrollArea, QWidget, QVBoxLayout]:
        title_text = ""
        subtitle_text = ""
        for cid, title, subtitle in SETTINGS_CATEGORIES:
            if cid == category_id:
                title_text = title
                subtitle_text = subtitle
                break

        scroll = QScrollArea(self._category_stack)
        scroll.setObjectName("SettingsPageScroll")
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        outer = QWidget(scroll)
        outer.setObjectName("SettingsPageBody")
        outer_layout = QHBoxLayout(outer)
        outer_layout.setContentsMargins(28, 20, 28, 24)
        outer_layout.setSpacing(0)

        column = QWidget(outer)
        column.setMaximumWidth(780)
        column.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        col_layout = QVBoxLayout(column)
        col_layout.setContentsMargins(0, 0, 0, 0)
        col_layout.setSpacing(14)

        header_col = QVBoxLayout()
        header_col.setContentsMargins(0, 0, 0, 4)
        header_col.setSpacing(4)

        title_lbl = QLabel(title_text, column)
        title_lbl.setObjectName("SettingsPageTitle")
        header_col.addWidget(title_lbl)

        sub_lbl = QLabel(subtitle_text, column)
        sub_lbl.setObjectName("SettingsPageSubtitle")
        sub_lbl.setWordWrap(True)
        header_col.addWidget(sub_lbl)

        col_layout.addLayout(header_col)
        col_layout.addWidget(self._divider(column))

        outer_layout.addWidget(column, 1)
        outer_layout.addStretch(0)
        scroll.setWidget(outer)
        return scroll, column, col_layout

    # ------------------------------------------------------------------
    # Category 1: 外观与界面
    # ------------------------------------------------------------------

    def _build_appearance_page(self) -> QWidget:
        scroll, body, layout = self._create_category_page("appearance")

        # Theme Mode row
        theme_section = QVBoxLayout()
        theme_section.setContentsMargins(0, 4, 0, 4)
        theme_section.setSpacing(8)

        theme_header = QHBoxLayout()
        theme_header.setContentsMargins(0, 0, 0, 0)
        theme_header.setSpacing(16)

        theme_copy = QVBoxLayout()
        theme_copy.setContentsMargins(0, 0, 0, 0)
        theme_copy.setSpacing(2)
        theme_copy.addWidget(self._field_label("主题模式", body))
        theme_copy.addWidget(self._field_hint("支持跟随系统、浅色或深色模式，切换后即时生效", body))
        theme_header.addLayout(theme_copy, 1)

        self._theme_combo = _CalmComboBox(theme=self._theme, parent=body)
        self._theme_combo.setObjectName("SettingsCombo")
        self._theme_combo.setMinimumSize(156, 36)
        self._theme_combo.setAccessibleName("主题模式选择")
        self._theme_combo.setToolTip("立即热切换浅色、深色或跟随 Windows 系统外观")
        for mode_key, label in THEME_MODE_OPTIONS:
            self._theme_combo.addItem(label, mode_key)
        self._theme_combo.currentIndexChanged.connect(self._on_theme_combo_changed)
        theme_header.addWidget(self._theme_combo, 0, Qt.AlignmentFlag.AlignVCenter)
        theme_section.addLayout(theme_header)

        self._resolved_theme_label = QLabel("", body)
        self._resolved_theme_label.setObjectName("SettingsFieldHint")
        theme_section.addWidget(self._resolved_theme_label)
        layout.addLayout(theme_section)

        layout.addWidget(self._divider(body))

        # Optional Follow Windows System Accent toggle (default OFF for calm neutral chrome)
        accent_section = QVBoxLayout()
        accent_section.setContentsMargins(0, 4, 0, 4)
        accent_section.setSpacing(6)

        self._follow_accent_check = _CalmCheckBox("跟随 Windows 系统强调色", theme=self._theme, parent=body)
        self._follow_accent_check.setObjectName("SettingsCheck")
        self._follow_accent_check.setMinimumHeight(34)
        self._follow_accent_check.setAccessibleName("跟随 Windows 系统强调色")
        self._follow_accent_check.setToolTip("默认关闭以保持中性克制配色；开启后按系统强调色同步并自动校正对比度")
        self._follow_accent_check.toggled.connect(self._on_follow_accent_toggled)
        accent_section.addWidget(self._follow_accent_check)

        accent_section.addWidget(
            self._field_hint(
                "默认关闭以维持低噪中性配色；开启后读取 Windows 系统强调色并自动校正对比度。",
                body,
            )
        )
        layout.addLayout(accent_section)

        layout.addStretch(1)
        return scroll

    # ------------------------------------------------------------------
    # Category 2: 存储与路径
    # ------------------------------------------------------------------

    def _build_storage_page(self) -> QWidget:
        scroll, body, layout = self._create_category_page("storage")

        # Runtime channel & path mode (compact two-column row)
        meta_row = QHBoxLayout()
        meta_row.setContentsMargins(0, 2, 0, 2)
        meta_row.setSpacing(16)

        channel_col = QVBoxLayout()
        channel_col.setContentsMargins(0, 0, 0, 0)
        channel_col.setSpacing(6)
        channel_col.addWidget(self._field_label("运行通道", body))
        self._channel_field = self._make_readonly("运行通道", body)
        channel_col.addWidget(self._channel_field)
        meta_row.addLayout(channel_col, 1)

        mode_col = QVBoxLayout()
        mode_col.setContentsMargins(0, 0, 0, 0)
        mode_col.setSpacing(6)
        mode_col.addWidget(self._field_label("目录模式", body))
        self._mode_field = self._make_readonly("路径解析模式", body)
        mode_col.addWidget(self._mode_field)
        meta_row.addLayout(mode_col, 1)

        layout.addLayout(meta_row)

        # App data root
        self._root_field = self._make_readonly("应用数据目录", body)
        self._open_root_btn = _make_btn(
            "打开目录",
            object_name="SettingsGhostBtn",
            accessible_name="打开应用数据目录",
            tooltip="在系统文件管理器中打开应用数据目录",
            parent=body,
        )
        self._open_root_btn.clicked.connect(lambda _checked=False: self._open_directory(self._paths.root))
        layout.addLayout(self._make_path_display_block("应用数据目录", self._root_field, self._open_root_btn, body))

        # User documents / export dir
        self._documents_field = self._make_readonly("用户文档与导出目录", body)
        self._open_documents_btn = _make_btn(
            "打开目录",
            object_name="SettingsGhostBtn",
            accessible_name="打开用户文档与导出目录",
            tooltip="在系统文件管理器中打开用户文档与导出目录",
            parent=body,
        )
        self._open_documents_btn.clicked.connect(
            lambda _checked=False: self._open_directory(resolve_documents_dir(self._paths))
        )
        layout.addLayout(
            self._make_path_display_block("用户文档 / 导出目录", self._documents_field, self._open_documents_btn, body)
        )

        # Resolved active models dir
        self._resolved_models_field = self._make_readonly("当前生效模型目录", body)
        self._open_models_btn = _make_btn(
            "打开目录",
            object_name="SettingsGhostBtn",
            accessible_name="打开当前生效模型目录",
            tooltip="在系统文件管理器中打开当前模型权重目录",
            parent=body,
        )
        self._open_models_btn.clicked.connect(
            lambda _checked=False: self._open_directory(resolve_effective_models_dir(self._paths, self._config))
        )
        layout.addLayout(
            self._make_path_display_block("当前生效模型目录", self._resolved_models_field, self._open_models_btn, body)
        )

        layout.addWidget(self._divider(body))

        # Editable custom models_dir (non-system drive support)
        custom_models_col = QVBoxLayout()
        custom_models_col.setContentsMargins(0, 2, 0, 2)
        custom_models_col.setSpacing(6)
        custom_models_col.addWidget(self._field_label("自定义模型目录（支持非系统盘）", body))
        custom_models_col.addWidget(
            self._field_hint("留空则使用当前通道默认模型目录；更改后点击下方「保存设置」生效。", body)
        )

        models_input_row = QHBoxLayout()
        models_input_row.setContentsMargins(0, 2, 0, 0)
        models_input_row.setSpacing(8)

        self._models_dir_input = QLineEdit(body)
        self._models_dir_input.setObjectName("SettingsInput")
        self._models_dir_input.setMinimumHeight(36)
        self._models_dir_input.setPlaceholderText("留空使用通道默认模型目录（支持非系统盘路径）")
        self._models_dir_input.setAccessibleName("自定义模型存储目录")
        models_input_row.addWidget(self._models_dir_input, 1)

        self._browse_models_btn = _make_btn(
            "浏览选择非系统盘...",
            object_name="SettingsTonalBtn",
            accessible_name="浏览选择非系统盘模型目录",
            tooltip="选择用于存放模型权重的目录（支持非系统盘）",
            parent=body,
        )
        self._browse_models_btn.clicked.connect(self._on_browse_models_dir)
        models_input_row.addWidget(self._browse_models_btn)

        self._reset_models_btn = _make_btn(
            "恢复默认",
            object_name="SettingsGhostBtn",
            accessible_name="恢复默认模型存储目录",
            tooltip="清空自定义模型目录覆写，保存后恢复当前通道默认目录",
            parent=body,
        )
        self._reset_models_btn.clicked.connect(self._on_reset_models_dir_input)
        models_input_row.addWidget(self._reset_models_btn)

        custom_models_col.addLayout(models_input_row)
        layout.addLayout(custom_models_col)

        layout.addStretch(1)
        return scroll

    # ------------------------------------------------------------------
    # Category 3: 下载源与工具
    # ------------------------------------------------------------------

    def _build_sources_page(self) -> QWidget:
        scroll, body, layout = self._create_category_page("sources")

        # Calm DEC-019 notice strip
        notice = QFrame(body)
        notice.setObjectName("SettingsCallout")
        notice.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        notice_layout = QVBoxLayout(notice)
        notice_layout.setContentsMargins(14, 12, 14, 12)
        notice_layout.setSpacing(4)

        notice_title = QLabel("官方源直连策略（DEC-019）", notice)
        notice_title.setObjectName("SettingsGroupHeading")
        notice_layout.addWidget(notice_title)

        notice_body = QLabel(
            "依赖与模型下载默认直连官方上游源，不预置第三方镜像模板。"
            "开启全局纯离线隐私锁后，所有外部下载将被物理阻断，但手动指定的本机工具路径仍可正常使用。",
            notice,
        )
        notice_body.setObjectName("SettingsFieldHint")
        notice_body.setWordWrap(True)
        notice_layout.addWidget(notice_body)
        layout.addWidget(notice)

        # Custom HF_ENDPOINT
        hf_col = QVBoxLayout()
        hf_col.setContentsMargins(0, 4, 0, 2)
        hf_col.setSpacing(6)
        hf_col.addWidget(self._field_label("自定义 HF_ENDPOINT", body))
        hf_col.addWidget(self._field_hint("留空则直连官方源 https://huggingface.co；仅接受 http(s) 地址。", body))

        hf_row = QHBoxLayout()
        hf_row.setContentsMargins(0, 2, 0, 0)
        hf_row.setSpacing(8)
        self._hf_endpoint_input = QLineEdit(body)
        self._hf_endpoint_input.setObjectName("SettingsInput")
        self._hf_endpoint_input.setMinimumHeight(36)
        self._hf_endpoint_input.setPlaceholderText("留空默认直连官方源 https://huggingface.co（DEC-019）")
        self._hf_endpoint_input.setAccessibleName("自定义 HF_ENDPOINT")
        hf_row.addWidget(self._hf_endpoint_input, 1)

        self._clear_hf_btn = _make_btn(
            "清除",
            object_name="SettingsGhostBtn",
            accessible_name="清除自定义 HF_ENDPOINT",
            tooltip="清空自定义 HF_ENDPOINT 覆写并恢复直连官方源",
            parent=body,
        )
        self._clear_hf_btn.clicked.connect(lambda _checked=False: self._hf_endpoint_input.setText(""))
        hf_row.addWidget(self._clear_hf_btn)
        hf_col.addLayout(hf_row)
        layout.addLayout(hf_col)

        layout.addWidget(self._divider(body))

        # Manual ffmpeg.exe override
        ffmpeg_col = QVBoxLayout()
        ffmpeg_col.setContentsMargins(0, 2, 0, 2)
        ffmpeg_col.setSpacing(6)
        ffmpeg_col.addWidget(self._field_label("本机 ffmpeg.exe 路径", body))
        ffmpeg_col.addWidget(self._field_hint("留空则优先使用模型中心托管的 ffmpeg.exe（独立子进程隔离运行）。", body))

        ffmpeg_row = QHBoxLayout()
        ffmpeg_row.setContentsMargins(0, 2, 0, 0)
        ffmpeg_row.setSpacing(8)
        self._ffmpeg_input = QLineEdit(body)
        self._ffmpeg_input.setObjectName("SettingsInput")
        self._ffmpeg_input.setMinimumHeight(36)
        self._ffmpeg_input.setPlaceholderText("留空则优先使用模型中心托管的 ffmpeg.exe")
        self._ffmpeg_input.setAccessibleName("手动指定 ffmpeg 路径")
        ffmpeg_row.addWidget(self._ffmpeg_input, 1)

        self._browse_ffmpeg_btn = _make_btn(
            "选择...",
            object_name="SettingsTonalBtn",
            accessible_name="选择本机 ffmpeg 可执行文件",
            tooltip="手动指定本机 ffmpeg.exe 路径",
            parent=body,
        )
        self._browse_ffmpeg_btn.clicked.connect(lambda _checked=False: self._on_browse_tool("ffmpeg"))
        ffmpeg_row.addWidget(self._browse_ffmpeg_btn)

        self._clear_ffmpeg_btn = _make_btn(
            "清除",
            object_name="SettingsGhostBtn",
            accessible_name="清除手动 ffmpeg 路径",
            tooltip="清除手动指定的 ffmpeg.exe 路径",
            parent=body,
        )
        self._clear_ffmpeg_btn.clicked.connect(lambda _checked=False: self._ffmpeg_input.setText(""))
        ffmpeg_row.addWidget(self._clear_ffmpeg_btn)
        ffmpeg_col.addLayout(ffmpeg_row)
        layout.addLayout(ffmpeg_col)

        # Manual mpv.exe override
        mpv_col = QVBoxLayout()
        mpv_col.setContentsMargins(0, 4, 0, 2)
        mpv_col.setSpacing(6)
        mpv_col.addWidget(self._field_label("本机 mpv.exe 路径", body))
        mpv_col.addWidget(self._field_hint("留空则优先使用模型中心托管的 mpv.exe（独立子进程嵌入播放）。", body))

        mpv_row = QHBoxLayout()
        mpv_row.setContentsMargins(0, 2, 0, 0)
        mpv_row.setSpacing(8)
        self._mpv_input = QLineEdit(body)
        self._mpv_input.setObjectName("SettingsInput")
        self._mpv_input.setMinimumHeight(36)
        self._mpv_input.setPlaceholderText("留空则优先使用模型中心托管的 mpv.exe")
        self._mpv_input.setAccessibleName("手动指定 mpv 路径")
        mpv_row.addWidget(self._mpv_input, 1)

        self._browse_mpv_btn = _make_btn(
            "选择...",
            object_name="SettingsTonalBtn",
            accessible_name="选择本机 mpv 可执行文件",
            tooltip="手动指定本机 mpv.exe 路径",
            parent=body,
        )
        self._browse_mpv_btn.clicked.connect(lambda _checked=False: self._on_browse_tool("mpv"))
        mpv_row.addWidget(self._browse_mpv_btn)

        self._clear_mpv_btn = _make_btn(
            "清除",
            object_name="SettingsGhostBtn",
            accessible_name="清除手动 mpv 路径",
            tooltip="清除手动指定的 mpv.exe 路径",
            parent=body,
        )
        self._clear_mpv_btn.clicked.connect(lambda _checked=False: self._mpv_input.setText(""))
        mpv_row.addWidget(self._clear_mpv_btn)
        mpv_col.addLayout(mpv_row)
        layout.addLayout(mpv_col)

        layout.addStretch(1)
        return scroll

    # ------------------------------------------------------------------
    # Category 4: 语音识别（ASR）
    # ------------------------------------------------------------------

    def _build_asr_page(self) -> QWidget:
        scroll, body, layout = self._create_category_page("asr")

        # Default ASR engine
        engine_col = QVBoxLayout()
        engine_col.setContentsMargins(0, 2, 0, 2)
        engine_col.setSpacing(6)
        engine_col.addWidget(self._field_label("默认识别引擎", body))
        engine_col.addWidget(
            self._field_hint("切换引擎时会自动与对应的默认本地模型权重（default_model_id）保持联动一致。", body)
        )
        self._asr_engine_combo = _CalmComboBox(theme=self._theme, parent=body)
        self._asr_engine_combo.setObjectName("SettingsCombo")
        self._asr_engine_combo.setMinimumHeight(36)
        self._asr_engine_combo.setAccessibleName("默认 ASR 引擎")
        self._asr_engine_combo.setToolTip("选择字幕工坊离线转写默认使用的语音识别引擎")
        for engine_key, engine_label in ASR_ENGINE_OPTIONS:
            self._asr_engine_combo.addItem(engine_label, engine_key)
        engine_col.addWidget(self._asr_engine_combo)
        layout.addLayout(engine_col)

        # Default language
        lang_row = QHBoxLayout()
        lang_row.setContentsMargins(0, 4, 0, 4)
        lang_row.setSpacing(16)

        lang_copy = QVBoxLayout()
        lang_copy.setContentsMargins(0, 0, 0, 0)
        lang_copy.setSpacing(2)
        lang_copy.addWidget(self._field_label("默认识别语言", body))
        lang_copy.addWidget(self._field_hint("中文录播建议保持 zh；混合语种可切换为 auto。", body))
        lang_row.addLayout(lang_copy, 1)

        self._asr_language_combo = _CalmComboBox(theme=self._theme, parent=body)
        self._asr_language_combo.setObjectName("SettingsCombo")
        self._asr_language_combo.setEditable(True)
        self._asr_language_combo.setMinimumSize(156, 36)
        self._asr_language_combo.setAccessibleName("默认识别语言")
        self._asr_language_combo.setToolTip("默认语音识别语言代码（如 zh / auto / en / ja / ko / yue）")
        for lang in ASR_LANGUAGE_PRESETS:
            self._asr_language_combo.addItem(lang)
        lang_row.addWidget(self._asr_language_combo, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(lang_row)

        layout.addWidget(self._divider(body))

        # Force Silero VAD toggle
        vad_col = QVBoxLayout()
        vad_col.setContentsMargins(0, 4, 0, 4)
        vad_col.setSpacing(4)
        self._asr_vad_check = _CalmCheckBox(
            "强制前置 Silero VAD 静音过滤（推荐保持开启）",
            theme=self._theme,
            parent=body,
        )
        self._asr_vad_check.setObjectName("SettingsCheck")
        self._asr_vad_check.setMinimumHeight(34)
        self._asr_vad_check.setAccessibleName("启用 Silero VAD 语音活动检测")
        self._asr_vad_check.setToolTip("在离线转写前自动切分有效语音段，消除静音与底噪幻觉")
        vad_col.addWidget(self._asr_vad_check)
        vad_col.addWidget(self._field_hint("在转写前过滤静音段与空白杂音，显著降低长录播字幕幻觉与漂移。", body))
        layout.addLayout(vad_col)

        # CPU inference thread count
        threads_row = QHBoxLayout()
        threads_row.setContentsMargins(0, 4, 0, 4)
        threads_row.setSpacing(16)

        threads_copy = QVBoxLayout()
        threads_copy.setContentsMargins(0, 0, 0, 0)
        threads_copy.setSpacing(2)
        threads_copy.addWidget(self._field_label("CPU 推理线程数", body))
        threads_copy.addWidget(self._field_hint("范围 1–64；建议设为物理核心数的一半至全部核心。", body))
        threads_row.addLayout(threads_copy, 1)

        self._asr_threads_spin = _CalmSpinBox(theme=self._theme, parent=body)
        self._asr_threads_spin.setObjectName("SettingsSpin")
        self._asr_threads_spin.setRange(1, 64)
        self._asr_threads_spin.setMinimumSize(112, 36)
        self._asr_threads_spin.setAccessibleName("ASR 推理 CPU 线程数")
        self._asr_threads_spin.setToolTip("离线 ASR CPU 推理并发线程数（1–64）")
        threads_row.addWidget(self._asr_threads_spin, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(threads_row)

        layout.addStretch(1)
        return scroll

    # ------------------------------------------------------------------
    # Category 5: 关于与许可
    # ------------------------------------------------------------------

    def _build_about_page(self) -> QWidget:
        scroll, body, layout = self._create_category_page("about")

        # Calm flat tonal summary container
        summary_box = QFrame(body)
        summary_box.setObjectName("SettingsCallout")
        summary_box.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        sum_layout = QVBoxLayout(summary_box)
        sum_layout.setContentsMargins(16, 14, 16, 14)
        sum_layout.setSpacing(6)

        self._about_meta_label = QLabel(
            f"WIELD（Wield Integrated Extensible Local Dock）  ·  版本 {self._version}  ·  "
            f"通道 {self._paths.channel}（{self._paths.mode}）",
            summary_box,
        )
        self._about_meta_label.setObjectName("WieldMonoText")
        self._about_meta_label.setWordWrap(True)
        self._about_meta_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        sum_layout.addWidget(self._about_meta_label)

        summary = QLabel(
            "自有源码与文档采用 MIT License（Copyright (c) 2026 ChialeCode）。\n"
            "图形界面采用 PySide6-Essentials / Qt（LGPL-3.0-only）标准目录动态链接，"
            f"用户可自由替换 Qt 动态库；Qt 官方源码：{QT_LGPL_SOURCE_URL} ，"
            f"PySide6 源码仓库：{PYSIDE6_REPO_URL}",
            summary_box,
        )
        summary.setObjectName("SettingsFieldHint")
        summary.setWordWrap(True)
        summary.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        sum_layout.addWidget(summary)
        layout.addWidget(summary_box)

        # Clean borderless pill switcher paired with read-only QTabWidget
        switcher_row = QHBoxLayout()
        switcher_row.setContentsMargins(0, 4, 0, 0)
        switcher_row.setSpacing(6)

        self._legal_switch_group = QButtonGroup(self)
        self._legal_switch_group.setExclusive(True)

        self._view_license_btn = _make_btn(
            "LICENSE (MIT)",
            object_name="SettingsSegmentBtn",
            accessible_name="查看 Wield MIT 许可证全文",
            tooltip="切换到 LICENSE 原文视图",
            parent=body,
            checkable=True,
        )
        self._view_license_btn.setChecked(True)
        self._view_license_btn.clicked.connect(lambda _checked=False: self._legal_tabs.setCurrentIndex(0))
        self._legal_switch_group.addButton(self._view_license_btn)
        switcher_row.addWidget(self._view_license_btn)

        self._view_notices_btn = _make_btn(
            "THIRD-PARTY-NOTICES.txt",
            object_name="SettingsSegmentBtn",
            accessible_name="查看第三方开源许可声明与 PySide6 LGPLv3 信息",
            tooltip="切换到 THIRD-PARTY-NOTICES.txt 原文视图",
            parent=body,
            checkable=True,
        )
        self._view_notices_btn.clicked.connect(lambda _checked=False: self._legal_tabs.setCurrentIndex(1))
        self._legal_switch_group.addButton(self._view_notices_btn)
        switcher_row.addWidget(self._view_notices_btn)
        switcher_row.addStretch(1)
        layout.addLayout(switcher_row)

        self._legal_tabs = QTabWidget(body)
        self._legal_tabs.setObjectName("SettingsLegalTabs")
        self._legal_tabs.setAccessibleName("开源许可文档阅读器")
        tab_bar = self._legal_tabs.tabBar()
        if tab_bar is not None:
            tab_bar.setVisible(False)
        self._legal_tabs.currentChanged.connect(self._on_legal_tab_changed)

        self._license_viewer = QPlainTextEdit(self._legal_tabs)
        self._license_viewer.setObjectName("SettingsLegalViewer")
        self._license_viewer.setReadOnly(True)
        self._license_viewer.setMinimumHeight(340)
        self._license_viewer.setAccessibleName("MIT LICENSE 全文（只读）")
        self._license_viewer.setPlainText(self._legal.license_text)
        self._legal_tabs.addTab(self._license_viewer, "LICENSE (MIT)")

        self._notices_viewer = QPlainTextEdit(self._legal_tabs)
        self._notices_viewer.setObjectName("SettingsLegalViewer")
        self._notices_viewer.setReadOnly(True)
        self._notices_viewer.setMinimumHeight(340)
        self._notices_viewer.setAccessibleName("THIRD-PARTY-NOTICES.txt 全文（只读）")
        self._notices_viewer.setPlainText(self._legal.notices_text)
        self._legal_tabs.addTab(self._notices_viewer, "THIRD-PARTY-NOTICES.txt")

        layout.addWidget(self._legal_tabs, 1)
        return scroll

    # ------------------------------------------------------------------
    # Widget Factories
    # ------------------------------------------------------------------

    @staticmethod
    def _field_label(text: str, parent: QWidget) -> QLabel:
        lbl = QLabel(text, parent)
        lbl.setObjectName("SettingsFieldLabel")
        return lbl

    @staticmethod
    def _field_hint(text: str, parent: QWidget) -> QLabel:
        lbl = QLabel(text, parent)
        lbl.setObjectName("SettingsFieldHint")
        lbl.setWordWrap(True)
        return lbl

    @staticmethod
    def _make_readonly(accessible_name: str, parent: QWidget) -> QLineEdit:
        field = QLineEdit(parent)
        field.setObjectName("SettingsReadOnly")
        field.setReadOnly(True)
        field.setMinimumHeight(34)
        field.setAccessibleName(accessible_name)
        return field

    @staticmethod
    def _divider(parent: QWidget) -> QFrame:
        line = QFrame(parent)
        line.setObjectName("SettingsDivider")
        return line

    def _make_path_display_block(
        self,
        label_text: str,
        field: QLineEdit,
        open_btn: QPushButton,
        parent: QWidget,
    ) -> QVBoxLayout:
        block = QVBoxLayout()
        block.setContentsMargins(0, 2, 0, 2)
        block.setSpacing(6)
        block.addWidget(self._field_label(label_text, parent))

        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        row.addWidget(field, 1)
        row.addWidget(open_btn, 0)
        block.addLayout(row)
        return block

    # ------------------------------------------------------------------
    # Properties & Accessors (Backward-Compatible + New Category API)
    # ------------------------------------------------------------------

    @property
    def current_category(self) -> SettingsCategoryId:
        return self._current_category

    @property
    def category_stack(self) -> QStackedWidget:
        return self._category_stack

    @property
    def theme_combo(self) -> QComboBox:
        return self._theme_combo

    @property
    def follow_system_accent_checkbox(self) -> QCheckBox:
        return self._follow_accent_check

    @property
    def models_dir_input(self) -> QLineEdit:
        return self._models_dir_input

    @property
    def hf_endpoint_input(self) -> QLineEdit:
        return self._hf_endpoint_input

    @property
    def ffmpeg_input(self) -> QLineEdit:
        return self._ffmpeg_input

    @property
    def mpv_input(self) -> QLineEdit:
        return self._mpv_input

    @property
    def asr_engine_combo(self) -> QComboBox:
        return self._asr_engine_combo

    @property
    def asr_language_combo(self) -> QComboBox:
        return self._asr_language_combo

    @property
    def asr_vad_checkbox(self) -> QCheckBox:
        return self._asr_vad_check

    @property
    def asr_threads_spinbox(self) -> QSpinBox:
        return self._asr_threads_spin

    @property
    def save_button(self) -> QPushButton:
        return self._save_btn

    @property
    def feedback_label(self) -> QLabel:
        return self._feedback_label

    @property
    def legal_tabs(self) -> QTabWidget:
        return self._legal_tabs

    @property
    def license_viewer(self) -> QPlainTextEdit:
        return self._license_viewer

    @property
    def notices_viewer(self) -> QPlainTextEdit:
        return self._notices_viewer

    @property
    def about_meta_label(self) -> QLabel:
        return self._about_meta_label

    @property
    def resolved_models_field(self) -> QLineEdit:
        return self._resolved_models_field

    @property
    def documents_field(self) -> QLineEdit:
        return self._documents_field

    @property
    def view_license_button(self) -> QPushButton:
        return self._view_license_btn

    @property
    def view_notices_button(self) -> QPushButton:
        return self._view_notices_btn

    # ------------------------------------------------------------------
    # Category Switching
    # ------------------------------------------------------------------

    def set_category(self, category_id: str) -> None:
        """Switch the active stacked page to `category_id`."""
        valid = parse_settings_category(category_id)

        changed = self._current_category != valid
        self._current_category = valid
        self._category_stack.setCurrentWidget(self._page_widgets[valid])
        self._footer_bar.setVisible(valid != "about")
        if changed:
            self.category_changed.emit(valid)

    # ------------------------------------------------------------------
    # Data Binding & Actions
    # ------------------------------------------------------------------

    def load_from_config(self, config: WieldConfig) -> None:
        """Populate every form widget from `config` without emitting spurious change signals."""
        self._config = config.model_copy(deep=True)

        self._theme_combo.blockSignals(True)
        idx = self._theme_combo.findData(config.theme)
        self._theme_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self._theme_combo.blockSignals(False)
        self._refresh_resolved_theme_label()

        self._follow_accent_check.blockSignals(True)
        self._follow_accent_check.setChecked(get_follow_system_accent(config))
        self._follow_accent_check.blockSignals(False)

        self._channel_field.setText(self._paths.channel)
        self._mode_field.setText(self._paths.mode)
        self._root_field.setText(str(self._paths.root))
        self._root_field.setCursorPosition(0)
        self._resolved_models_field.setText(str(resolve_effective_models_dir(self._paths, config)))
        self._resolved_models_field.setCursorPosition(0)
        self._documents_field.setText(str(resolve_documents_dir(self._paths)))
        self._documents_field.setCursorPosition(0)

        self._models_dir_input.setText(config.models_dir)
        self._hf_endpoint_input.setText(config.custom_hf_endpoint)
        self._ffmpeg_input.setText(config.tool_paths.get("ffmpeg", ""))
        self._mpv_input.setText(config.tool_paths.get("mpv", ""))

        eng_idx = self._asr_engine_combo.findData(config.asr.default_engine)
        self._asr_engine_combo.setCurrentIndex(eng_idx if eng_idx >= 0 else 0)
        self._asr_language_combo.setCurrentText(config.asr.language)
        self._asr_vad_check.setChecked(bool(config.asr.vad_enabled))
        self._asr_threads_spin.setValue(int(config.asr.num_threads))

    def reload_from_disk(self) -> None:
        loaded = self._config_manager.load()
        self.load_from_config(loaded)
        self._set_feedback("已从 config.toml 重新载入", error=False)

    def _refresh_resolved_theme_label(self) -> None:
        resolved_zh = "深色" if self._theme.resolved_theme == "dark" else "浅色"
        self._resolved_theme_label.setText(f"当前生效外观：{resolved_zh}")

    def _on_theme_combo_changed(self, _index: int) -> None:
        raw_mode = self._theme_combo.currentData()
        mode: ThemeMode
        if raw_mode == "light":
            mode = "light"
        elif raw_mode == "dark":
            mode = "dark"
        else:
            mode = "system"

        self._theme.set_mode(mode)
        self._refresh_resolved_theme_label()
        updated = apply_settings_update(self._config_manager, theme=mode)
        self._config = updated
        if self._on_theme_changed_cb is not None:
            self._on_theme_changed_cb(mode)
        self._set_feedback("已保存", error=False)
        self.theme_mode_changed.emit(mode)
        self.config_changed.emit(updated)

    def _on_follow_accent_toggled(self, checked: bool) -> None:
        enabled = bool(checked)
        self._theme.set_use_system_accent(enabled)
        if config_supports_follow_system_accent(self._config):
            updated = apply_settings_update(self._config_manager, follow_system_accent=enabled)
            self._config = updated
            self.config_changed.emit(updated)
        self._set_feedback("已保存", error=False)

    def _open_directory(self, directory: Path) -> None:
        self._directory_opener(directory)

    def _on_browse_models_dir(self) -> None:
        current = self._models_dir_input.text().strip() or str(self._paths.models)
        title = "选择模型存储目录（支持非系统盘）"
        if self._dir_picker is not None:
            chosen = self._dir_picker(title, current)
        else:
            chosen = QFileDialog.getExistingDirectory(self, title, current)
        if chosen and chosen.strip():
            self._models_dir_input.setText(str(Path(chosen.strip()).expanduser().resolve()))

    def _on_reset_models_dir_input(self) -> None:
        self._models_dir_input.setText("")

    def _on_browse_tool(self, tool_key: str) -> None:
        field = self._ffmpeg_input if tool_key == "ffmpeg" else self._mpv_input
        current = field.text().strip()
        start_dir = str(Path(current).parent) if current else str(self._paths.bin)
        title = f"选择本机 {tool_key} 可执行文件"
        if self._file_picker is not None:
            chosen = self._file_picker(title, start_dir)
        else:
            chosen, _ = QFileDialog.getOpenFileName(
                self,
                title,
                start_dir,
                "Executable Files (*.exe);;All Files (*)",
            )
        if chosen and chosen.strip():
            field.setText(chosen.strip())

    def _on_legal_tab_changed(self, index: int) -> None:
        self._view_license_btn.blockSignals(True)
        self._view_notices_btn.blockSignals(True)
        self._view_license_btn.setChecked(index == 0)
        self._view_notices_btn.setChecked(index == 1)
        self._view_license_btn.blockSignals(False)
        self._view_notices_btn.blockSignals(False)

    def save_settings(self) -> bool:
        """Validate and atomically persist directory, download source, and ASR defaults."""
        raw_engine = self._asr_engine_combo.currentData()
        engine: AsrEngineName
        if raw_engine == "paraformer":
            engine = "paraformer"
        elif raw_engine == "whisper":
            engine = "whisper"
        else:
            engine = "sensevoice"

        follow_accent = (
            self._follow_accent_check.isChecked() if config_supports_follow_system_accent(self._config) else None
        )

        try:
            updated = apply_settings_update(
                self._config_manager,
                follow_system_accent=follow_accent,
                models_dir=self._models_dir_input.text(),
                custom_hf_endpoint=self._hf_endpoint_input.text(),
                ffmpeg_path=self._ffmpeg_input.text(),
                mpv_path=self._mpv_input.text(),
                asr_engine=engine,
                asr_language=self._asr_language_combo.currentText(),
                asr_vad_enabled=self._asr_vad_check.isChecked(),
                asr_num_threads=self._asr_threads_spin.value(),
            )
        except ValueError as exc:
            self._set_feedback(f"配置校验失败：{exc}", error=True)
            return False

        self.load_from_config(updated)
        self._set_feedback("已保存", error=False)
        self.config_changed.emit(updated)
        return True

    def _set_feedback(self, message: str, *, error: bool) -> None:
        self._feedback_label.setText(message)
        self._feedback_label.setProperty("tone", "err" if error else "ok")
        repolish_widget(self._feedback_label)

    def _apply_theme_qss(self) -> None:
        self.setStyleSheet(_compile_settings_qss(self._theme))

    def _on_theme_updated(self, _resolved: str) -> None:
        self._apply_theme_qss()
        self._refresh_resolved_theme_label()


__all__ = [
    "DirPicker",
    "DirectoryOpener",
    "FilePicker",
    "SettingsCenterPanel",
    "ThemeSwitchCallback",
]
