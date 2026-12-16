"""Main scrollable flat-tonal card panel, contextual app bundle strip & HF search view for `model_hub`.

Renders:
- Calm translucent teal Offline Privacy Lock banner (icon + text + accessible name, zero harsh border)
- `QStackedWidget` seamlessly switching between:
  1. Catalog view: quiet wrapping asset-kind filter pills (`全部类型` / `ASR 语音模型` / `VAD` / `独立工具`
     / `隔离运行环境`), dynamic contextual App Bundle Readiness Strip (shown only when a specific app
     with registered `APP_BUNDLES` is active), and flat tonal `AssetCardWidget` cards with subtle shared
     app usage metadata and concise scene tags
  2. LM Studio-style **Hugging Face 搜索** view: borderless soft-fill search bar, sort selector,
     quick preset filter chips, loading/empty/privacy-blocked states, and flat tonal
     `HfSearchResultCard` rows with compatibility badges and `查看文件` / `下载` / `取消` actions
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Literal

from PySide6.QtCore import QPoint, QRect, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QMouseEvent
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLayoutItem,
    QLineEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from wield.media.asset_catalog import app_display_name_zh
from wield.media.llm_catalog import is_permissive_llm_license
from wield.sdk.model_types import (
    AssetDownloadProgress,
    AssetInstallStatus,
    AssetKind,
    HfSearchModelSummary,
    LocalLlmModelRecord,
)
from wield.tools.model_hub.controller import (
    COMPANION_ALIGNER_HINT_ZH,
    HF_GGUF_SEARCH_PRESETS,
    HF_PRIVACY_LOCK_NOTICE,
    HF_SEARCH_PRESETS,
    KIND_FILTER_ENTRIES,
    LLM_READY_STATUS_HINT_ZH,
    PRIVACY_LOCK_BANNER_TEXT,
    AssetItemState,
    AssetKindFilter,
    BundleReadiness,
    HfSearchMode,
    HfSearchState,
    asset_capability_zh,
    asset_display_title,
    engine_display_name,
    format_bytes,
    format_count,
    format_scene_tags_zh,
    format_speed,
    format_used_by_apps_zh,
    is_companion_aligner_engine,
    license_pill_text,
    status_pill_text,
    status_semantic_tone,
)
from wield.ui_kit.icons import make_tinted_icon
from wield.ui_kit.theme import WieldTheme
from wield.ui_kit.tokens import MONO_FONT_FAMILY
from wield.ui_kit.widgets import repolish_widget

MainViewMode = Literal["catalog", "hf_search"]

_HF_SORT_OPTIONS: tuple[tuple[str, str], ...] = (
    ("按下载量", "downloads"),
    ("按点赞数", "likes"),
    ("最近更新", "lastModified"),
)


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


def _danger_hover_bg(theme: WieldTheme) -> str:
    raw: object = getattr(theme.tokens, "status_err_hover_bg", None)
    if isinstance(raw, str) and raw:
        return raw
    return _alpha_tint(theme.tokens.status_err, 0.12 if theme.is_dark else 0.10)


class _ChipButton(QPushButton):
    """Filter/preset pill whose `sizeHint` reserves `:checked` DemiBold text width so glyphs never clip."""

    def sizeHint(self) -> QSize:
        hint = super().sizeHint()
        text = self.text()
        if not text:
            return hint
        base_font = self.font()
        bold_font = QFont(base_font)
        bold_font.setWeight(QFont.Weight.DemiBold)
        bold_width = QFontMetrics(bold_font).horizontalAdvance(text)
        base_width = QFontMetrics(base_font).horizontalAdvance(text)
        delta = max(0, bold_width - base_width) + 6
        return QSize(hint.width() + delta, hint.height())


class _FlowLayout(QLayout):
    """Minimal pure-Qt wrapping layout so preset chips sit on 1 row wide and wrap cleanly narrow."""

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
    hover_bg = _surface_hover(theme)
    selected_bg = _surface_selected(theme)
    danger_fg = _danger_text(theme)
    danger_bg = _danger_hover_bg(theme)
    hc_border = f"1px solid {t.border_hairline}" if theme.high_contrast else "none"
    hc_selected_border = f"1px solid {t.border_strong}" if theme.high_contrast else "none"
    input_rest_border = f"1px solid {t.border_strong}" if theme.high_contrast else "1px solid transparent"

    return f"""
QWidget#ModelHubMainPanel {{
    background: transparent;
}}
QScrollArea#ModelHubMainScroll,
QScrollArea#ModelHubHfScroll {{
    background: transparent;
    border: none;
}}
QWidget#ModelHubMainScrollBody,
QWidget#ModelHubHfScrollBody {{
    background: transparent;
}}
QFrame#ModelHubHeaderFrame {{
    background: transparent;
    border: none;
}}
QLabel#ModelHubPageTitle {{
    font-size: 18px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
}}
QLabel#ModelHubPageSubtitle {{
    font-size: 13px;
    color: {t.text_muted};
    background: transparent;
}}
QFrame#ModelHubPrivacyBanner {{
    background-color: {t.status_offline_lock_bg};
    border: {hc_border};
    border-radius: 10px;
}}
QLabel#ModelHubPrivacyBannerText {{
    font-size: 12px;
    font-weight: 500;
    color: {t.status_offline_lock};
    background: transparent;
}}
QFrame#ModelHubAssetCard,
QFrame#ModelHubHfCard {{
    background-color: {t.surface_subtle};
    border: {hc_border};
    border-radius: 10px;
}}
QFrame#ModelHubAssetCard:hover,
QFrame#ModelHubHfCard:hover {{
    background-color: {hover_bg};
}}
QFrame#ModelHubAssetCard[selected="true"],
QFrame#ModelHubHfCard[selected="true"] {{
    background-color: {selected_bg};
    border: {hc_selected_border};
}}
QLabel#ModelHubCardTitle {{
    font-size: 14px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
}}
QLabel#ModelHubHfRepoTitle {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 13px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
}}
QLabel#ModelHubSourceTag {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 11px;
    color: {t.text_muted};
    background: transparent;
}}
QLabel#ModelHubStatusText {{
    font-size: 12px;
    font-weight: 500;
    color: {t.text_muted};
    background: transparent;
    border: none;
    padding: 0px;
}}
QLabel#ModelHubStatusText[tone="accent"] {{
    color: {t.accent_primary};
}}
QLabel#ModelHubStatusText[tone="ok"] {{
    color: {t.status_ok};
}}
QLabel#ModelHubStatusText[tone="warn"] {{
    color: {t.status_warn};
}}
QLabel#ModelHubStatusText[tone="err"] {{
    color: {danger_fg};
}}
QLabel#ModelHubStatusText[tone="muted"] {{
    color: {t.text_muted};
}}
QLabel#ModelHubMetaLine {{
    font-size: 12px;
    color: {t.text_secondary};
    background: transparent;
}}
QLabel#ModelHubUsageLine {{
    font-size: 11px;
    color: {t.text_muted};
    background: transparent;
}}
QLabel#ModelHubUsageLine[shared="true"] {{
    color: {t.text_secondary};
    font-weight: 500;
}}
QFrame#ModelHubBundleStrip {{
    background-color: {t.surface_subtle};
    border: {hc_border};
    border-radius: 10px;
}}
QLabel#ModelHubBundleTitle {{
    font-size: 13px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
}}
QLabel#ModelHubBundleReadiness {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 12px;
    font-weight: 600;
    color: {t.text_secondary};
    background: transparent;
}}
QLabel#ModelHubBundleReadiness[allReady="true"] {{
    color: {t.status_ok};
}}
QLabel#ModelHubBundleDesc {{
    font-size: 12px;
    color: {t.text_muted};
    background: transparent;
}}
QComboBox#ModelHubBundleCombo {{
    background-color: {t.surface_elevated};
    color: {t.text_primary};
    border: {input_rest_border};
    border-radius: 8px;
    padding: 5px 10px;
    font-size: 12px;
    font-weight: 500;
}}
QComboBox#ModelHubBundleCombo:hover {{
    background-color: {hover_bg};
}}
QComboBox#ModelHubBundleCombo:focus {{
    border: 2px solid {t.accent_primary};
}}
QComboBox#ModelHubBundleCombo::drop-down {{
    border: none;
    width: 18px;
}}
QComboBox#ModelHubBundleCombo QAbstractItemView {{
    background-color: {t.surface_elevated};
    color: {t.text_primary};
    border: 1px solid {t.border_hairline};
    border-radius: 8px;
    selection-background-color: {selected_bg};
    selection-color: {t.text_primary};
}}
QPushButton#ModelHubKindChip {{
    background-color: {t.surface_subtle};
    color: {t.text_secondary};
    border: {hc_border};
    border-radius: 8px;
    padding: 5px 14px;
    font-size: 12px;
    font-weight: 500;
}}
QPushButton#ModelHubKindChip:hover {{
    background-color: {hover_bg};
    color: {t.text_primary};
}}
QPushButton#ModelHubKindChip:checked {{
    background-color: {selected_bg};
    color: {t.text_primary};
    border: {hc_selected_border};
    font-weight: 600;
}}
QPushButton#ModelHubBundleAction {{
    background-color: {t.accent_primary};
    color: {t.accent_text};
    border: none;
    border-radius: 8px;
    padding: 6px 14px;
    font-size: 12px;
    font-weight: 600;
}}
QPushButton#ModelHubBundleAction:hover {{
    background-color: {t.accent_hover};
}}
QPushButton#ModelHubBundleAction:pressed {{
    background-color: {t.accent_pressed};
}}
QPushButton#ModelHubBundleAction:disabled {{
    background-color: {selected_bg};
    color: {t.text_muted};
    border: none;
}}
QPushButton#ModelHubBundleAction[running="true"] {{
    background-color: {selected_bg};
    color: {t.text_primary};
    border: none;
}}
QPushButton#ModelHubBundleAction[running="true"]:hover {{
    background-color: {danger_bg};
    color: {danger_fg};
}}
QLabel#ModelHubCardMessage {{
    font-size: 12px;
    color: {t.text_muted};
    background: transparent;
}}
QLabel#ModelHubCardMessage[tone="err"] {{
    color: {danger_fg};
    font-weight: 500;
}}
QLabel#ModelHubCardMessage[tone="warn"] {{
    color: {t.status_warn};
}}
QLabel#ModelHubCardMessage[tone="ok"] {{
    color: {t.status_ok};
}}
QLabel#ModelHubMountedSectionTitle {{
    font-size: 13px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
    padding: 8px 2px 2px 2px;
}}
QFrame#ModelHubMountedCard {{
    background-color: {t.surface_subtle};
    border: {hc_border};
    border-radius: 10px;
}}
QFrame#ModelHubMountedCard:hover {{
    background-color: {hover_bg};
}}
QLabel#ModelHubCompanionHint {{
    font-size: 11px;
    font-weight: 500;
    color: {t.text_muted};
    background-color: {selected_bg};
    border: {hc_border};
    border-radius: 6px;
    padding: 4px 10px;
}}
QProgressBar#ModelHubProgressBar {{
    background-color: {selected_bg};
    border: none;
    border-radius: 2px;
}}
QProgressBar#ModelHubProgressBar::chunk {{
    background-color: {t.accent_primary};
    border-radius: 2px;
}}
QProgressBar#ModelHubProgressBar[tone="warn"]::chunk {{
    background-color: {t.status_warn};
}}
QLabel#ModelHubProgressReadout {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 11px;
    color: {t.text_muted};
    background: transparent;
}}
QLineEdit#ModelHubHfSearchInput {{
    background-color: {t.surface_subtle};
    color: {t.text_primary};
    border: {input_rest_border};
    border-radius: 9px;
    padding: 6px 12px;
    font-size: 13px;
}}
QLineEdit#ModelHubHfSearchInput:hover {{
    background-color: {hover_bg};
}}
QLineEdit#ModelHubHfSearchInput:focus {{
    background-color: {t.surface_elevated};
    border: 2px solid {t.accent_primary};
    padding: 5px 11px;
}}
QComboBox#ModelHubHfSortCombo {{
    background-color: {t.surface_subtle};
    color: {t.text_secondary};
    border: {input_rest_border};
    border-radius: 9px;
    padding: 6px 10px;
    font-size: 12px;
}}
QComboBox#ModelHubHfSortCombo:hover {{
    background-color: {hover_bg};
    color: {t.text_primary};
}}
QComboBox#ModelHubHfSortCombo:focus {{
    border: 2px solid {t.accent_primary};
}}
QComboBox#ModelHubHfSortCombo::drop-down {{
    border: none;
    width: 18px;
}}
QComboBox#ModelHubHfSortCombo QAbstractItemView {{
    background-color: {t.surface_elevated};
    color: {t.text_primary};
    border: 1px solid {t.border_hairline};
    border-radius: 8px;
    selection-background-color: {selected_bg};
    selection-color: {t.text_primary};
}}
QPushButton#ModelHubPresetChip {{
    background-color: {t.surface_subtle};
    color: {t.text_secondary};
    border: {hc_border};
    border-radius: 8px;
    padding: 4px 11px;
    font-size: 12px;
    font-weight: 500;
}}
QPushButton#ModelHubPresetChip:hover {{
    background-color: {hover_bg};
    color: {t.text_primary};
}}
QPushButton#ModelHubPresetChip:checked {{
    background-color: {selected_bg};
    color: {t.text_primary};
    font-weight: 600;
}}
QPushButton#ModelHubPresetChip:disabled {{
    color: {t.text_muted};
}}
QLabel#ModelHubHfStatusLabel {{
    font-size: 12px;
    color: {t.text_muted};
    background: transparent;
}}
QLabel#ModelHubHfStatusLabel[tone="err"] {{
    color: {danger_fg};
    font-weight: 500;
}}
QLabel#ModelHubHfStatusLabel[tone="lock"] {{
    color: {t.status_offline_lock};
    font-weight: 500;
}}
QFrame#ModelHubHfEmptyCard {{
    background-color: {t.surface_subtle};
    border: {hc_border};
    border-radius: 10px;
}}
QLabel#ModelHubHfEmptyTitle {{
    font-size: 14px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
}}
QLabel#ModelHubHfEmptyDesc {{
    font-size: 12px;
    color: {t.text_muted};
    background: transparent;
}}
QPushButton#ModelHubActionPrimary {{
    background-color: {t.accent_primary};
    color: {t.accent_text};
    border: none;
    border-radius: 8px;
    padding: 6px 14px;
    font-size: 12px;
    font-weight: 600;
}}
QPushButton#ModelHubActionPrimary:hover {{
    background-color: {t.accent_hover};
}}
QPushButton#ModelHubActionPrimary:pressed {{
    background-color: {t.accent_pressed};
}}
QPushButton#ModelHubActionPrimary:disabled {{
    background-color: {t.surface_subtle};
    color: {t.text_muted};
    border: none;
}}
QPushButton#ModelHubActionGhost {{
    background: transparent;
    color: {t.text_secondary};
    border: none;
    border-radius: 8px;
    padding: 6px 10px;
    font-size: 12px;
    font-weight: 500;
}}
QPushButton#ModelHubActionGhost:hover {{
    background-color: {hover_bg};
    color: {t.text_primary};
}}
QPushButton#ModelHubActionGhost:pressed {{
    background-color: {selected_bg};
}}
QPushButton#ModelHubActionGhost:disabled {{
    color: {t.text_muted};
    background: transparent;
}}
QPushButton#ModelHubActionDanger {{
    background: transparent;
    color: {t.text_secondary};
    border: none;
    border-radius: 8px;
    padding: 6px 10px;
    font-size: 12px;
    font-weight: 500;
}}
QPushButton#ModelHubActionDanger:hover {{
    background-color: {danger_bg};
    color: {danger_fg};
}}
QPushButton#ModelHubActionDanger:pressed {{
    background-color: {danger_bg};
    color: {danger_fg};
}}
QPushButton#ModelHubActionDanger:disabled {{
    color: {t.text_muted};
    background: transparent;
}}
QPushButton#ModelHubActionPrimary:focus,
QPushButton#ModelHubActionGhost:focus,
QPushButton#ModelHubActionDanger:focus,
QPushButton#ModelHubPresetChip:focus,
QPushButton#ModelHubKindChip:focus,
QPushButton#ModelHubBundleAction:focus {{
    border: 2px solid {t.accent_primary};
    outline: none;
}}
"""


def _make_action_button(
    text: str,
    *,
    object_name: str,
    accessible_name: str,
    tooltip: str,
    parent: QWidget,
) -> QPushButton:
    btn = QPushButton(text, parent)
    btn.setObjectName(object_name)
    btn.setMinimumSize(32, 32)
    btn.setCursor(Qt.CursorShape.PointingHandCursor)
    btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
    btn.setAccessibleName(accessible_name)
    btn.setAccessibleDescription(tooltip)
    btn.setToolTip(tooltip)
    return btn


def _format_hf_date(raw_iso: str) -> str:
    cleaned = raw_iso.strip()
    if len(cleaned) >= 10 and cleaned[4] == "-" and cleaned[7] == "-":
        return cleaned[:10]
    return ""


class AssetCardWidget(QFrame):
    """Flat tonal card representing one `ManagedAssetSpec` with calm inline metadata & actions."""

    selected = Signal(str)
    download_requested = Signal(str)
    cancel_requested = Signal(str)
    set_default_requested = Signal(str)
    locate_local_requested = Signal(str)
    open_dir_requested = Signal(str)
    delete_requested = Signal(str)

    def __init__(self, state: AssetItemState, *, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._asset_id = state.spec.asset_id
        self._state = state
        self._is_selected = False

        self.setObjectName("ModelHubAssetCard")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setProperty("selected", False)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

        self._build_ui()
        self.update_state(state)

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 15, 18, 15)
        layout.setSpacing(5)

        # Row 1: Crisp asset title + single quiet borderless status label
        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(12)

        self._title_label = QLabel(self)
        self._title_label.setObjectName("ModelHubCardTitle")
        self._title_label.setWordWrap(True)
        self._title_label.setMinimumWidth(0)
        self._title_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        top_row.addWidget(self._title_label, 1)

        self._status_pill = QLabel(self)
        self._status_pill.setObjectName("ModelHubStatusText")
        top_row.addWidget(self._status_pill, 0, Qt.AlignmentFlag.AlignTop)

        layout.addLayout(top_row)

        # Row 2: Single unified quiet secondary-text metadata subtitle (zero competing bordered badges)
        self._meta_label = QLabel(self)
        self._meta_label.setObjectName("ModelHubMetaLine")
        self._meta_label.setWordWrap(True)
        self._meta_label.setMinimumWidth(0)
        layout.addWidget(self._meta_label)

        # Row 2b: Subtle shared app usage & concise scene tags line (zero bordered pills)
        self._usage_label = QLabel(self)
        self._usage_label.setObjectName("ModelHubUsageLine")
        self._usage_label.setProperty("shared", False)
        self._usage_label.setWordWrap(True)
        self._usage_label.setMinimumWidth(0)
        self._usage_label.setVisible(False)
        layout.addWidget(self._usage_label)

        # Row 3: Quiet monospace Hugging Face source repo tag (visible only for HF-backed assets)
        self._source_tag_label = QLabel(self)
        self._source_tag_label.setObjectName("ModelHubSourceTag")
        self._source_tag_label.setWordWrap(True)
        self._source_tag_label.setMinimumWidth(0)
        self._source_tag_label.setVisible(False)
        layout.addWidget(self._source_tag_label)

        # Row 4: Concise Chinese capability description or error/warning detail
        self._desc_label = QLabel(self)
        self._desc_label.setObjectName("ModelHubCardMessage")
        self._desc_label.setWordWrap(True)
        self._desc_label.setMinimumWidth(0)
        layout.addWidget(self._desc_label)

        # Row 5: Slim 4px rounded progress bar (shown only during active download/verify or partial resume)
        self._progress_box = QWidget(self)
        prog_layout = QVBoxLayout(self._progress_box)
        prog_layout.setContentsMargins(0, 4, 0, 2)
        prog_layout.setSpacing(4)

        self._progress_bar = QProgressBar(self._progress_box)
        self._progress_bar.setObjectName("ModelHubProgressBar")
        self._progress_bar.setFixedHeight(4)
        self._progress_bar.setTextVisible(False)
        self._progress_bar.setRange(0, 1000)
        self._progress_bar.setAccessibleName("资产下载进度")
        prog_layout.addWidget(self._progress_bar)

        self._progress_readout = QLabel(self._progress_box)
        self._progress_readout.setObjectName("ModelHubProgressReadout")
        self._progress_readout.setWordWrap(True)
        self._progress_readout.setMinimumWidth(0)
        prog_layout.addWidget(self._progress_readout)

        self._progress_box.setVisible(False)
        layout.addWidget(self._progress_box)

        # Row 6: Action buttons (one calm primary download CTA + borderless neutral ghosts + restrained delete)
        actions_row = QHBoxLayout()
        actions_row.setContentsMargins(0, 4, 0, 0)
        actions_row.setSpacing(6)

        self._download_btn = _make_action_button(
            "下载",
            object_name="ModelHubActionPrimary",
            accessible_name="下载资产",
            tooltip="从配置源下载并校验 SHA-256",
            parent=self,
        )
        self._download_btn.clicked.connect(lambda _checked=False: self.download_requested.emit(self._asset_id))
        actions_row.addWidget(self._download_btn)

        self._set_default_btn = _make_action_button(
            "设为默认",
            object_name="ModelHubActionGhost",
            accessible_name="设为默认 ASR 模型",
            tooltip="将此模型设为字幕工坊默认离线普通话识别模型",
            parent=self,
        )
        self._set_default_btn.clicked.connect(lambda _checked=False: self.set_default_requested.emit(self._asset_id))
        actions_row.addWidget(self._set_default_btn)

        self._companion_hint_label = QLabel(COMPANION_ALIGNER_HINT_ZH, self)
        self._companion_hint_label.setObjectName("ModelHubCompanionHint")
        self._companion_hint_label.setAccessibleName(COMPANION_ALIGNER_HINT_ZH)
        self._companion_hint_label.setToolTip(
            "可选配套对齐模型：开启「Qwen3-ForcedAligner 字级精准对齐」后将自动协同 Qwen3-ASR-1.7B 运行"
        )
        self._companion_hint_label.setVisible(False)
        actions_row.addWidget(self._companion_hint_label, 0, Qt.AlignmentFlag.AlignVCenter)

        self._locate_btn = _make_action_button(
            "指定本地路径...",
            object_name="ModelHubActionGhost",
            accessible_name="指定本地可执行文件路径",
            tooltip="手动选择本机已有可执行文件（纯离线模式下同样可用）",
            parent=self,
        )
        self._locate_btn.clicked.connect(lambda _checked=False: self.locate_local_requested.emit(self._asset_id))
        actions_row.addWidget(self._locate_btn)

        self._open_dir_btn = _make_action_button(
            "打开目录",
            object_name="ModelHubActionGhost",
            accessible_name="在文件管理器中打开所在目录",
            tooltip="打开当前资产所在的本地目录",
            parent=self,
        )
        self._open_dir_btn.clicked.connect(lambda _checked=False: self.open_dir_requested.emit(self._asset_id))
        actions_row.addWidget(self._open_dir_btn)

        actions_row.addStretch(1)

        self._cancel_btn = _make_action_button(
            "取消",
            object_name="ModelHubActionDanger",
            accessible_name="取消下载",
            tooltip="取消当前下载并保留断点以便继续下载",
            parent=self,
        )
        self._cancel_btn.clicked.connect(lambda _checked=False: self.cancel_requested.emit(self._asset_id))
        actions_row.addWidget(self._cancel_btn)

        self._delete_btn = _make_action_button(
            "删除",
            object_name="ModelHubActionDanger",
            accessible_name="删除已安装资产",
            tooltip="删除本地托管资产文件以释放磁盘空间",
            parent=self,
        )
        self._delete_btn.clicked.connect(lambda _checked=False: self.delete_requested.emit(self._asset_id))
        actions_row.addWidget(self._delete_btn)

        layout.addLayout(actions_row)

    @property
    def asset_id(self) -> str:
        return self._asset_id

    @property
    def title_label(self) -> QLabel:
        return self._title_label

    @property
    def desc_label(self) -> QLabel:
        return self._desc_label

    @property
    def companion_hint_label(self) -> QLabel:
        return self._companion_hint_label

    @property
    def meta_label(self) -> QLabel:
        return self._meta_label

    @property
    def usage_label(self) -> QLabel:
        return self._usage_label

    @property
    def source_tag_label(self) -> QLabel:
        return self._source_tag_label

    @property
    def download_button(self) -> QPushButton:
        return self._download_btn

    @property
    def cancel_button(self) -> QPushButton:
        return self._cancel_btn

    @property
    def set_default_button(self) -> QPushButton:
        return self._set_default_btn

    @property
    def locate_button(self) -> QPushButton:
        return self._locate_btn

    @property
    def open_dir_button(self) -> QPushButton:
        return self._open_dir_btn

    @property
    def delete_button(self) -> QPushButton:
        return self._delete_btn

    @property
    def status_pill(self) -> QLabel:
        return self._status_pill

    @property
    def progress_bar(self) -> QProgressBar:
        return self._progress_bar

    @property
    def progress_readout(self) -> QLabel:
        return self._progress_readout

    def set_selected(self, is_selected: bool) -> None:
        flag = bool(is_selected)
        if self._is_selected == flag:
            return
        self._is_selected = flag
        self.setProperty("selected", flag)
        repolish_widget(self)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.selected.emit(self._asset_id)
        super().mousePressEvent(event)

    def update_state(self, state: AssetItemState) -> None:
        """Bind `AssetItemState` cleanly to header, metadata, HF tag, progress bar, and actions."""
        self._state = state
        spec = state.spec
        prog = state.progress
        status = prog.status

        display_title = asset_display_title(spec)
        self._title_label.setText(display_title)

        tone = status_semantic_tone(status)
        pill_text = status_pill_text(status)
        self._status_pill.setText(pill_text)
        self._status_pill.setProperty("tone", tone)
        self._status_pill.setAccessibleName(f"{display_title} 状态：{pill_text}")
        repolish_widget(self._status_pill)

        # Single quiet secondary-text metadata line (no competing bordered badges)
        display_bytes = (
            prog.total_bytes
            if status == AssetInstallStatus.INSTALLED and prog.total_bytes > 0
            else (spec.size_bytes if spec.size_bytes > 0 else prog.total_bytes)
        )
        lic_text = license_pill_text(spec)
        meta_parts: list[str] = [engine_display_name(spec.engine)]
        if spec.version and spec.version != "hf":
            meta_parts.append(spec.version)
        if display_bytes > 0:
            meta_parts.append(format_bytes(display_bytes))
        meta_parts.append(lic_text)
        if spec.default_recommended:
            meta_parts.append("推荐")
        if state.is_custom_hf:
            meta_parts.append("Hugging Face 自定义")
        is_companion = state.is_companion_aligner or is_companion_aligner_engine(spec.engine)
        if is_companion:
            meta_parts.append("配套对齐")
        if state.is_default_asr and not is_companion:
            meta_parts.append("当前默认")
        if state.is_default_llm:
            meta_parts.append("当前默认 LLM")
        if state.is_readonly:
            meta_parts.append("只读挂载")
        elif state.is_manual_override:
            meta_parts.append("手动路径")
        elif state.is_queued and not state.is_active_download:
            meta_parts.append("排队中")

        self._meta_label.setText(" · ".join(meta_parts))
        is_gpl_isolated = spec.kind == AssetKind.BINARY_TOOL and "GPL" in spec.license_spdx.upper()
        self._meta_label.setToolTip(
            f"SPDX 许可：{spec.license_spdx or '未标注'}"
            + ("（独立子进程臂长隔离，绝不同进程链接）" if is_gpl_isolated else "")
        )

        # Quiet app usage & concise scene tags subtitle
        apps_text = format_used_by_apps_zh(spec.used_by_apps)
        unique_apps = {a.strip() for a in spec.used_by_apps if a.strip()}
        is_shared = len(unique_apps) >= 2
        tags_text = format_scene_tags_zh(spec.scene_tags)
        usage_parts: list[str] = []
        if apps_text:
            usage_parts.append(apps_text if is_shared else f"适用：{apps_text}")
        if tags_text:
            usage_parts.append(tags_text)
        if usage_parts:
            self._usage_label.setText("  ·  ".join(usage_parts))
            self._usage_label.setProperty("shared", is_shared)
            self._usage_label.setVisible(True)
            repolish_widget(self._usage_label)
        else:
            self._usage_label.setText("")
            self._usage_label.setVisible(False)

        # Quiet HF repo source tag
        hf_repo = spec.hf_repo_id.strip()
        if hf_repo:
            self._source_tag_label.setText(f"HF · {hf_repo}")
            self._source_tag_label.setToolTip(f"官方 Hugging Face 仓库：{hf_repo}")
            self._source_tag_label.setVisible(True)
        else:
            self._source_tag_label.setVisible(False)

        # Concise Chinese capability description or error/warning feedback
        cap_desc = asset_capability_zh(spec, is_custom_hf=state.is_custom_hf)
        if status in (AssetInstallStatus.ERROR, AssetInstallStatus.CORRUPTED):
            detail = prog.message.strip() or "资产校验或下载失败，请重试。"
            self._desc_label.setText(detail)
            self._desc_label.setProperty("tone", "err")
        elif status == AssetInstallStatus.CANCELLED:
            detail = prog.message.strip() or "已取消下载"
            self._desc_label.setText(f"{detail} — {cap_desc}")
            self._desc_label.setProperty("tone", "warn")
        elif spec.kind == AssetKind.LLM_MODEL and status == AssetInstallStatus.INSTALLED:
            self._desc_label.setText(f"{LLM_READY_STATUS_HINT_ZH}\n{cap_desc}")
            self._desc_label.setProperty("tone", "ok")
        else:
            self._desc_label.setText(cap_desc)
            self._desc_label.setProperty("tone", "normal")
        repolish_widget(self._desc_label)

        # Slim 4px progress bar strip
        show_progress = state.is_active_download or state.has_partial
        self._progress_box.setVisible(show_progress)
        if show_progress:
            total = prog.total_bytes if prog.total_bytes > 0 else spec.size_bytes
            downloaded = prog.downloaded_bytes if state.is_active_download else state.partial_bytes
            if status == AssetInstallStatus.VERIFYING:
                self._progress_bar.setRange(0, 0)
                self._progress_bar.setProperty("tone", "warn")
                self._progress_readout.setText(f"正在校验 SHA-256 · {format_bytes(downloaded)}")
            elif state.is_active_download:
                self._progress_bar.setProperty("tone", "accent")
                stage_msg = prog.message.strip()
                if spec.kind == AssetKind.COMPONENT_ENV:
                    if downloaded > 0 and total > 0:
                        self._progress_bar.setRange(0, 1000)
                        ratio = min(1.0, max(0.0, downloaded / float(total)))
                        self._progress_bar.setValue(int(round(ratio * 1000)))
                        pct = int(round(ratio * 100))
                        readout = (
                            f"{format_bytes(downloaded)} / {format_bytes(total)} ({pct}%) · "
                            f"{format_speed(prog.speed_bps)}"
                        )
                        if stage_msg:
                            readout = f"{readout} · {stage_msg}"
                        self._progress_readout.setText(readout)
                    elif downloaded > 0:
                        self._progress_bar.setRange(0, 0)
                        readout = f"{format_bytes(downloaded)} · {format_speed(prog.speed_bps)}"
                        if stage_msg:
                            readout = f"{readout} · {stage_msg}"
                        self._progress_readout.setText(readout)
                    else:
                        self._progress_bar.setRange(0, 0)
                        self._progress_readout.setText(stage_msg or "正在准备隔离环境...")
                elif total > 0:
                    self._progress_bar.setRange(0, 1000)
                    ratio = min(1.0, max(0.0, downloaded / float(total)))
                    self._progress_bar.setValue(int(round(ratio * 1000)))
                    pct = int(round(ratio * 100))
                    self._progress_readout.setText(
                        f"{format_bytes(downloaded)} / {format_bytes(total)} ({pct}%) · {format_speed(prog.speed_bps)}"
                    )
                else:
                    self._progress_bar.setRange(0, 0)
                    self._progress_readout.setText(f"{format_bytes(downloaded)} · {format_speed(prog.speed_bps)}")
            else:
                self._progress_bar.setProperty("tone", "warn")
                if total > 0:
                    self._progress_bar.setRange(0, 1000)
                    ratio = min(1.0, max(0.0, downloaded / float(total)))
                    self._progress_bar.setValue(int(round(ratio * 1000)))
                    pct = int(round(ratio * 100))
                    self._progress_readout.setText(
                        f"已保留断点：{format_bytes(downloaded)} / {format_bytes(total)} ({pct}%)"
                    )
                else:
                    self._progress_bar.setRange(0, 1000)
                    self._progress_bar.setValue(0)
                    self._progress_readout.setText(f"已保留断点：{format_bytes(downloaded)}")
            repolish_widget(self._progress_bar)

        # Context-aware action buttons
        is_installed = status == AssetInstallStatus.INSTALLED
        is_binary_tool = spec.kind == AssetKind.BINARY_TOOL
        is_asr_model = spec.kind == AssetKind.ASR_MODEL
        is_llm_model = spec.kind == AssetKind.LLM_MODEL

        show_download = not is_installed and not state.is_active_download
        self._download_btn.setVisible(show_download)
        if show_download:
            dl_label = "继续下载" if state.has_partial else "下载"
            self._download_btn.setText(dl_label)
            self._download_btn.setAccessibleName(f"{dl_label} {display_title}")
            if state.is_blocked_by_privacy_lock:
                self._download_btn.setEnabled(False)
                self._download_btn.setToolTip("纯离线隐私锁已开启：已阻断外部下载，请使用本地路径")
            else:
                self._download_btn.setEnabled(True)
                self._download_btn.setToolTip(
                    f"从 {state.effective_url} {'断点续传' if state.has_partial else '下载'}并校验 SHA-256"
                )

        self._cancel_btn.setVisible(state.is_active_download)
        self._cancel_btn.setEnabled(status == AssetInstallStatus.DOWNLOADING)
        self._cancel_btn.setAccessibleName(f"取消下载 {display_title}")

        can_set_default = is_installed and ((is_asr_model and not is_companion) or is_llm_model)
        self._set_default_btn.setVisible(can_set_default)
        if can_set_default:
            is_cur_default = state.is_default_llm if is_llm_model else state.is_default_asr
            if is_cur_default:
                self._set_default_btn.setText("已设为默认")
                self._set_default_btn.setEnabled(False)
                self._set_default_btn.setToolTip(
                    "当前已是默认本地 GGUF 大语言模型" if is_llm_model else "当前已是字幕工坊默认离线 ASR 模型"
                )
            else:
                self._set_default_btn.setText("设为默认")
                self._set_default_btn.setEnabled(True)
                self._set_default_btn.setToolTip(
                    f"将 {display_title} 设为默认本地 GGUF 大语言模型"
                    if is_llm_model
                    else f"将 {display_title} 设为默认 ASR 模型"
                )

        self._companion_hint_label.setVisible(is_companion)
        if is_companion:
            self._companion_hint_label.setText(COMPANION_ALIGNER_HINT_ZH)

        self._locate_btn.setVisible(is_binary_tool and not state.is_active_download)
        self._locate_btn.setEnabled(True)
        self._locate_btn.setAccessibleName(f"为 {display_title} 指定本地路径")

        self._open_dir_btn.setVisible(is_installed)
        self._open_dir_btn.setEnabled(is_installed)
        self._open_dir_btn.setAccessibleName(f"打开 {display_title} 所在目录")

        show_delete = is_installed or state.has_partial or status == AssetInstallStatus.CORRUPTED or state.is_custom_hf
        self._delete_btn.setVisible(show_delete and not state.is_active_download)
        if show_delete:
            self._delete_btn.setEnabled(state.is_deletable)
            if state.is_readonly:
                self._delete_btn.setToolTip("外部只读挂载目录受保护，禁止删除原文件")
            elif state.is_manual_override and not state.is_deletable:
                self._delete_btn.setToolTip("当前使用外部手动指定路径，不会删除本机文件；可在右侧清除路径覆写")
            else:
                self._delete_btn.setToolTip(f"删除 Wield 托管的 {display_title} 本地文件")
            self._delete_btn.setAccessibleName(f"删除 {display_title}")


class MountedLlmCardWidget(QFrame):
    """Flat tonal card for a zero-copy read-only external local GGUF model (never deletable on disk)."""

    open_dir_requested = Signal(str)
    remove_mount_requested = Signal(str)

    def __init__(self, record: LocalLlmModelRecord, *, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._record = record
        self.setObjectName("ModelHubMountedCard")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self._build_ui()
        self.update_record(record)

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 14, 18, 14)
        layout.setSpacing(5)

        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(10)

        self._title_label = QLabel(self)
        self._title_label.setObjectName("ModelHubCardTitle")
        self._title_label.setWordWrap(True)
        self._title_label.setMinimumWidth(0)
        self._title_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        top_row.addWidget(self._title_label, 1)

        self._badge_label = QLabel("● 只读外部目录", self)
        self._badge_label.setObjectName("ModelHubStatusText")
        self._badge_label.setProperty("tone", "ok")
        top_row.addWidget(self._badge_label, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(top_row)

        self._meta_label = QLabel(self)
        self._meta_label.setObjectName("ModelHubMetaLine")
        self._meta_label.setWordWrap(True)
        self._meta_label.setMinimumWidth(0)
        layout.addWidget(self._meta_label)

        self._path_label = QLabel(self)
        self._path_label.setObjectName("ModelHubSourceTag")
        self._path_label.setWordWrap(True)
        self._path_label.setMinimumWidth(0)
        layout.addWidget(self._path_label)

        self._status_hint_label = QLabel(LLM_READY_STATUS_HINT_ZH, self)
        self._status_hint_label.setObjectName("ModelHubCardMessage")
        self._status_hint_label.setProperty("tone", "ok")
        self._status_hint_label.setWordWrap(True)
        self._status_hint_label.setMinimumWidth(0)
        layout.addWidget(self._status_hint_label)

        actions_row = QHBoxLayout()
        actions_row.setContentsMargins(0, 4, 0, 0)
        actions_row.setSpacing(6)

        self._open_dir_btn = _make_action_button(
            "打开目录",
            object_name="ModelHubActionGhost",
            accessible_name="打开外部只读 GGUF 所在目录",
            tooltip="在系统文件管理器中打开该外部只读 GGUF 权重所在目录",
            parent=self,
        )
        self._open_dir_btn.clicked.connect(
            lambda _checked=False: self.open_dir_requested.emit(str(Path(self._record.primary_path).parent))
        )
        actions_row.addWidget(self._open_dir_btn)

        actions_row.addStretch(1)

        self._remove_mount_btn = _make_action_button(
            "移除挂载",
            object_name="ModelHubActionDanger",
            accessible_name="移除只读外部模型目录挂载",
            tooltip="仅从 Wield 配置移除挂载索引，绝不删除磁盘上的原始 GGUF 文件",
            parent=self,
        )
        self._remove_mount_btn.clicked.connect(
            lambda _checked=False: self.remove_mount_requested.emit(self._record.mount_id)
        )
        actions_row.addWidget(self._remove_mount_btn)
        layout.addLayout(actions_row)

    @property
    def record(self) -> LocalLlmModelRecord:
        return self._record

    @property
    def title_label(self) -> QLabel:
        return self._title_label

    @property
    def badge_label(self) -> QLabel:
        return self._badge_label

    @property
    def meta_label(self) -> QLabel:
        return self._meta_label

    @property
    def status_hint_label(self) -> QLabel:
        return self._status_hint_label

    @property
    def remove_mount_button(self) -> QPushButton:
        return self._remove_mount_btn

    def update_record(self, record: LocalLlmModelRecord) -> None:
        self._record = record
        self._title_label.setText(record.display_name)
        self._badge_label.setText("● 只读外部目录")
        self._badge_label.setAccessibleName(f"{record.display_name} 状态：只读外部目录")

        parts: list[str] = ["GGUF"]
        if record.quant_label:
            parts.append(record.quant_label)
        if record.architecture:
            parts.append(record.architecture)
        if record.parameter_label:
            parts.append(record.parameter_label)
        if record.context_length > 0:
            ctx_k = record.context_length // 1024
            parts.append(f"{ctx_k}K 上下文" if ctx_k >= 1 else f"{record.context_length} 上下文")
        if len(record.shard_paths) > 1:
            parts.append(f"{len(record.shard_paths)} 分片")
        if record.size_bytes > 0:
            parts.append(format_bytes(record.size_bytes))
        self._meta_label.setText(" · ".join(parts))

        self._path_label.setText(record.primary_path)
        self._path_label.setToolTip(record.primary_path)
        self._open_dir_btn.setAccessibleName(f"打开 {record.display_name} 所在目录")
        self._remove_mount_btn.setAccessibleName(f"移除 {record.display_name} 所在只读挂载")
        self._remove_mount_btn.setVisible(bool(record.mount_id))


class HfSearchResultCard(QFrame):
    """Flat tonal card representing one Hugging Face search result row."""

    selected = Signal(str)
    inspect_requested = Signal(str)
    download_requested = Signal(str)
    cancel_requested = Signal(str)

    def __init__(
        self,
        summary: HfSearchModelSummary,
        *,
        is_installed: bool = False,
        download_progress: AssetDownloadProgress | None = None,
        privacy_lock: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._repo_id = summary.repo_id
        self._summary = summary
        self._is_selected = False

        self.setObjectName("ModelHubHfCard")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setProperty("selected", False)
        self.setMinimumWidth(0)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

        self._build_ui()
        self.update_view(
            summary,
            is_installed=is_installed,
            download_progress=download_progress,
            privacy_lock=privacy_lock,
        )

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 14, 18, 14)
        layout.setSpacing(6)

        # Row 1: Monospace repo_id + detected sherpa-onnx engine compatibility label
        top_row = QHBoxLayout()
        top_row.setContentsMargins(0, 0, 0, 0)
        top_row.setSpacing(10)

        self._repo_label = QLabel(self)
        self._repo_label.setObjectName("ModelHubHfRepoTitle")
        self._repo_label.setWordWrap(True)
        self._repo_label.setMinimumWidth(0)
        self._repo_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        top_row.addWidget(self._repo_label, 1)

        self._compat_badge = QLabel(self)
        self._compat_badge.setObjectName("ModelHubStatusText")
        top_row.addWidget(self._compat_badge, 0, Qt.AlignmentFlag.AlignTop)

        layout.addLayout(top_row)

        # Row 2: Downloads · Likes · License · Size · Updated
        self._meta_label = QLabel(self)
        self._meta_label.setObjectName("ModelHubMetaLine")
        self._meta_label.setWordWrap(True)
        self._meta_label.setMinimumWidth(0)
        layout.addWidget(self._meta_label)

        # Row 3: Slim 4px progress bar (only when downloading / verifying / partial / error)
        self._progress_box = QWidget(self)
        prog_layout = QVBoxLayout(self._progress_box)
        prog_layout.setContentsMargins(0, 3, 0, 2)
        prog_layout.setSpacing(4)

        self._progress_bar = QProgressBar(self._progress_box)
        self._progress_bar.setObjectName("ModelHubProgressBar")
        self._progress_bar.setFixedHeight(4)
        self._progress_bar.setTextVisible(False)
        self._progress_bar.setRange(0, 1000)
        self._progress_bar.setAccessibleName("Hugging Face 仓库下载进度")
        prog_layout.addWidget(self._progress_bar)

        self._progress_readout = QLabel(self._progress_box)
        self._progress_readout.setObjectName("ModelHubProgressReadout")
        self._progress_readout.setWordWrap(True)
        self._progress_readout.setMinimumWidth(0)
        prog_layout.addWidget(self._progress_readout)

        self._progress_box.setVisible(False)
        layout.addWidget(self._progress_box)

        # Row 4: Actions (`查看文件`, `下载`, `取消`)
        actions_row = QHBoxLayout()
        actions_row.setContentsMargins(0, 4, 0, 0)
        actions_row.setSpacing(6)

        self._download_btn = _make_action_button(
            "下载",
            object_name="ModelHubActionPrimary",
            accessible_name="下载 Hugging Face 模型",
            tooltip="按运行时文件清单断点下载并自动校验 LFS SHA-256",
            parent=self,
        )
        self._download_btn.clicked.connect(lambda _checked=False: self.download_requested.emit(self._repo_id))
        actions_row.addWidget(self._download_btn)

        self._inspect_btn = _make_action_button(
            "查看文件",
            object_name="ModelHubActionGhost",
            accessible_name="查看仓库运行时文件树",
            tooltip="在右侧边栏查看该仓库的运行时文件清单、大小与 SHA-256 摘要",
            parent=self,
        )
        self._inspect_btn.clicked.connect(lambda _checked=False: self.inspect_requested.emit(self._repo_id))
        actions_row.addWidget(self._inspect_btn)

        actions_row.addStretch(1)

        self._cancel_btn = _make_action_button(
            "取消",
            object_name="ModelHubActionDanger",
            accessible_name="取消仓库下载",
            tooltip="取消当前下载并保留已下载的断点文件",
            parent=self,
        )
        self._cancel_btn.clicked.connect(lambda _checked=False: self.cancel_requested.emit(self._repo_id))
        self._cancel_btn.setVisible(False)
        actions_row.addWidget(self._cancel_btn)

        layout.addLayout(actions_row)

    @property
    def repo_id(self) -> str:
        return self._repo_id

    @property
    def compat_badge(self) -> QLabel:
        return self._compat_badge

    @property
    def meta_label(self) -> QLabel:
        return self._meta_label

    @property
    def inspect_button(self) -> QPushButton:
        return self._inspect_btn

    @property
    def download_button(self) -> QPushButton:
        return self._download_btn

    @property
    def cancel_button(self) -> QPushButton:
        return self._cancel_btn

    @property
    def progress_bar(self) -> QProgressBar:
        return self._progress_bar

    def set_selected(self, is_selected: bool) -> None:
        flag = bool(is_selected)
        if self._is_selected == flag:
            return
        self._is_selected = flag
        self.setProperty("selected", flag)
        repolish_widget(self)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self.selected.emit(self._repo_id)
        super().mousePressEvent(event)

    def update_view(
        self,
        summary: HfSearchModelSummary,
        *,
        is_installed: bool = False,
        download_progress: AssetDownloadProgress | None = None,
        privacy_lock: bool = False,
    ) -> None:
        self._summary = summary
        self._repo_id = summary.repo_id
        self._repo_label.setText(summary.repo_id)

        if summary.detected_engine == "gguf":
            badge_text = "● GGUF 大语言模型" + (" · 已安装" if is_installed else "")
            badge_tone = "ok"
        elif summary.detected_engine:
            eng_name = engine_display_name(summary.detected_engine)
            badge_text = f"● 兼容 · {eng_name}" + (" · 已安装" if is_installed else "")
            badge_tone = "ok"
        else:
            badge_text = "○ 通用文件" + (" · 已安装" if is_installed else "")
            badge_tone = "muted"
        self._compat_badge.setText(badge_text)
        self._compat_badge.setProperty("tone", badge_tone)
        self._compat_badge.setAccessibleName(f"{summary.repo_id} 兼容性：{badge_text}")
        repolish_widget(self._compat_badge)

        lic_display = summary.license_spdx or "未标注许可"
        if summary.detected_engine == "gguf" and not is_permissive_llm_license(summary.license_spdx):
            lic_display = f"⚠ {lic_display}"
        meta_parts: list[str] = [
            f"下载 {format_count(summary.downloads)}",
            f"点赞 {format_count(summary.likes)}",
            lic_display,
        ]
        if summary.estimated_size_bytes > 0:
            meta_parts.append(f"约 {format_bytes(summary.estimated_size_bytes)}")
        date_str = _format_hf_date(summary.last_modified)
        if date_str:
            meta_parts.append(f"更新 {date_str}")
        self._meta_label.setText(" · ".join(meta_parts))

        self._inspect_btn.setText("选择量化" if summary.detected_engine == "gguf" else "查看文件")
        self._inspect_btn.setAccessibleName(f"查看 {summary.repo_id} 运行时文件树")
        self._download_btn.setAccessibleName(f"下载 {summary.repo_id}")
        self._cancel_btn.setAccessibleName(f"取消下载 {summary.repo_id}")

        self.update_progress(download_progress, is_installed=is_installed, privacy_lock=privacy_lock)

    def update_progress(
        self,
        progress: AssetDownloadProgress | None,
        *,
        is_installed: bool = False,
        privacy_lock: bool = False,
    ) -> None:
        status = progress.status if progress is not None else AssetInstallStatus.NOT_INSTALLED
        is_active = status in (AssetInstallStatus.DOWNLOADING, AssetInstallStatus.VERIFYING)
        has_partial = status == AssetInstallStatus.CANCELLED and progress is not None and progress.downloaded_bytes > 0
        is_failed = status in (AssetInstallStatus.ERROR, AssetInstallStatus.CORRUPTED)

        show_prog = is_active or has_partial or is_failed
        self._progress_box.setVisible(show_prog)
        if show_prog and progress is not None:
            total = progress.total_bytes if progress.total_bytes > 0 else self._summary.estimated_size_bytes
            downloaded = progress.downloaded_bytes
            if status == AssetInstallStatus.VERIFYING:
                self._progress_bar.setRange(0, 0)
                self._progress_bar.setProperty("tone", "warn")
                self._progress_readout.setText(progress.message or "正在校验 SHA-256...")
            elif status == AssetInstallStatus.DOWNLOADING:
                self._progress_bar.setProperty("tone", "accent")
                if total > 0:
                    self._progress_bar.setRange(0, 1000)
                    ratio = min(1.0, max(0.0, downloaded / float(total)))
                    self._progress_bar.setValue(int(round(ratio * 1000)))
                    pct = int(round(ratio * 100))
                    dl_str = format_bytes(downloaded)
                    tot_str = format_bytes(total)
                    spd_str = format_speed(progress.speed_bps)
                    self._progress_readout.setText(f"{dl_str} / {tot_str} ({pct}%) · {spd_str}")
                else:
                    self._progress_bar.setRange(0, 0)
                    self._progress_readout.setText(progress.message or "正在下载...")
            elif has_partial:
                self._progress_bar.setProperty("tone", "warn")
                if total > 0:
                    self._progress_bar.setRange(0, 1000)
                    ratio = min(1.0, max(0.0, downloaded / float(total)))
                    self._progress_bar.setValue(int(round(ratio * 1000)))
                self._progress_readout.setText(f"已保留断点：{format_bytes(downloaded)}")
            else:
                self._progress_bar.setRange(0, 1000)
                self._progress_bar.setValue(0)
                self._progress_bar.setProperty("tone", "warn")
                self._progress_readout.setText(progress.message or "下载失败")
            repolish_widget(self._progress_bar)

        self._download_btn.setVisible(not is_active)
        if not is_active:
            if has_partial:
                self._download_btn.setText("继续下载")
            elif is_installed or status == AssetInstallStatus.INSTALLED:
                self._download_btn.setText("重新下载")
            else:
                self._download_btn.setText("下载")
            self._download_btn.setEnabled(not privacy_lock)
            self._download_btn.setToolTip(
                "纯离线隐私锁已开启：已阻断 Hugging Face 下载"
                if privacy_lock
                else f"下载 {self._repo_id} 运行时文件到本地模型目录"
            )

        self._cancel_btn.setVisible(is_active)
        self._cancel_btn.setEnabled(status == AssetInstallStatus.DOWNLOADING)


class ModelHubMainPanel(QWidget):
    """Main canvas hosting the Privacy Lock banner + stacked Catalog and Hugging Face Search views."""

    asset_selected = Signal(str)
    download_requested = Signal(str)
    cancel_requested = Signal(str)
    set_default_requested = Signal(str)
    locate_local_requested = Signal(str)
    open_dir_requested = Signal(str)
    delete_requested = Signal(str)
    refresh_requested = Signal()
    kind_filter_changed = Signal(str)
    bundle_preset_changed = Signal(str)
    bundle_install_requested = Signal(str)
    bundle_cancel_requested = Signal()

    # Hugging Face Search view signals
    hf_search_requested = Signal(str, str)  # (query, sort)
    hf_search_mode_changed = Signal(str)
    hf_gguf_search_requested = Signal()
    hf_repo_selected = Signal(str)
    hf_repo_inspect_requested = Signal(str)
    hf_repo_download_requested = Signal(str)
    hf_repo_cancel_requested = Signal(str)

    # Read-only external GGUF mount signals
    open_local_path_requested = Signal(str)
    remove_readonly_mount_requested = Signal(str)

    def __init__(self, *, theme: WieldTheme, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme
        self._view_mode: MainViewMode = "catalog"
        self._active_app_id: str = "all"
        self._active_kind_filter: AssetKindFilter = "all"
        self._kind_buttons: dict[AssetKindFilter, QPushButton] = {}
        self._kind_labels: dict[AssetKindFilter, str] = {}
        self._bundle_entries: tuple[BundleReadiness, ...] = ()
        self._selected_bundle_id: str | None = None
        self._bundle_running_for_selected = False
        self._any_bundle_running = False
        self._cards: dict[str, AssetCardWidget] = {}
        self._mounted_cards: dict[str, MountedLlmCardWidget] = {}
        self._mounted_records: tuple[LocalLlmModelRecord, ...] = ()
        self._selected_asset_id: str | None = None
        self._privacy_lock_active = False

        # HF search view state
        self._hf_search_mode: HfSearchMode = "all"
        self._hf_cards: dict[str, HfSearchResultCard] = {}
        self._hf_preset_buttons: list[QPushButton] = []
        self._hf_gguf_preset_buttons: list[QPushButton] = []
        self._selected_hf_repo_id: str | None = None
        self._last_hf_state = HfSearchState()
        self._installed_hf_repos: dict[str, str] = {}

        self.setObjectName("ModelHubMainPanel")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        self._build_ui()
        self._apply_theme_qss()
        self._theme.theme_changed.connect(self._on_theme_changed)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Clean borderless page header
        header_frame = QFrame(self)
        header_frame.setObjectName("ModelHubHeaderFrame")
        header_layout = QHBoxLayout(header_frame)
        header_layout.setContentsMargins(24, 18, 24, 10)
        header_layout.setSpacing(12)

        title_col = QVBoxLayout()
        title_col.setContentsMargins(0, 0, 0, 0)
        title_col.setSpacing(3)

        self._header_title = QLabel("模型与组件下载中心", header_frame)
        self._header_title.setObjectName("ModelHubPageTitle")
        title_col.addWidget(self._header_title)

        self._header_subtitle = QLabel(
            "默认直连官方 Hugging Face 与发布源（DEC-019），支持多文件断点续传、SHA-256 强制校验与独立进程隔离",
            header_frame,
        )
        self._header_subtitle.setObjectName("ModelHubPageSubtitle")
        self._header_subtitle.setWordWrap(True)
        title_col.addWidget(self._header_subtitle)
        header_layout.addLayout(title_col, 1)

        self._refresh_btn = _make_action_button(
            "刷新",
            object_name="ModelHubActionGhost",
            accessible_name="刷新全部资产状态",
            tooltip="重新扫描磁盘并刷新模型与组件状态",
            parent=header_frame,
        )
        self._refresh_btn.clicked.connect(self.refresh_requested.emit)
        header_layout.addWidget(self._refresh_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        root.addWidget(header_frame)

        # Soft translucent teal Offline Privacy Lock banner (icon + text, zero harsh border)
        banner_wrap = QWidget(self)
        banner_wrap_layout = QVBoxLayout(banner_wrap)
        banner_wrap_layout.setContentsMargins(24, 4, 24, 4)
        banner_wrap_layout.setSpacing(0)

        self._privacy_banner = QFrame(banner_wrap)
        self._privacy_banner.setObjectName("ModelHubPrivacyBanner")
        self._privacy_banner.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._privacy_banner.setAccessibleName("纯离线隐私锁提示横幅")
        banner_layout = QHBoxLayout(self._privacy_banner)
        banner_layout.setContentsMargins(14, 10, 14, 10)
        banner_layout.setSpacing(10)

        self._privacy_icon_label = QLabel(self._privacy_banner)
        self._privacy_icon_label.setFixedSize(18, 18)
        self._privacy_icon_label.setAccessibleName("锁图标")
        banner_layout.addWidget(self._privacy_icon_label, 0, Qt.AlignmentFlag.AlignVCenter)

        self._privacy_text_label = QLabel(PRIVACY_LOCK_BANNER_TEXT, self._privacy_banner)
        self._privacy_text_label.setObjectName("ModelHubPrivacyBannerText")
        self._privacy_text_label.setWordWrap(True)
        banner_layout.addWidget(self._privacy_text_label, 1)

        banner_wrap_layout.addWidget(self._privacy_banner)
        self._privacy_banner_wrap = banner_wrap
        self._privacy_banner_wrap.setVisible(False)
        root.addWidget(banner_wrap)

        # Stacked content: Page 0 = Catalog cards, Page 1 = Hugging Face Search
        self._view_stack = QStackedWidget(self)
        self._view_stack.setObjectName("ModelHubViewStack")

        self._catalog_page = self._build_catalog_page()
        self._hf_search_page = self._build_hf_search_page()
        self._view_stack.addWidget(self._catalog_page)
        self._view_stack.addWidget(self._hf_search_page)
        self._view_stack.setCurrentIndex(0)

        root.addWidget(self._view_stack, 1)

        self._refresh_banner_icon()

    def _build_catalog_page(self) -> QWidget:
        page = QWidget(self)
        page.setObjectName("ModelHubCatalogPage")
        page_layout = QVBoxLayout(page)
        page_layout.setContentsMargins(0, 0, 0, 0)
        page_layout.setSpacing(0)

        # Top catalog controls: (a) Kind filter pill strip + (b) dynamic contextual App Bundle Strip
        controls = QWidget(page)
        controls_layout = QVBoxLayout(controls)
        controls_layout.setContentsMargins(24, 6, 24, 8)
        controls_layout.setSpacing(10)

        # (a) Quiet wrapping asset kind filter pills
        self._kind_group = QButtonGroup(self)
        self._kind_group.setExclusive(True)
        kind_wrap = QWidget(controls)
        kind_layout = _FlowLayout(kind_wrap, h_spacing=6, v_spacing=6)
        kind_layout.setContentsMargins(0, 0, 0, 0)
        self._kind_wrap = kind_wrap
        self._kind_layout = kind_layout
        self._kind_buttons.clear()
        self._kind_labels.clear()
        for kind_key, kind_label in KIND_FILTER_ENTRIES:
            chip = _ChipButton(kind_label, kind_wrap)
            chip.setObjectName("ModelHubKindChip")
            chip.setCheckable(True)
            chip.setMinimumSize(32, 32)
            chip.setCursor(Qt.CursorShape.PointingHandCursor)
            chip.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            chip.setAccessibleName(f"按资产类型筛选：{kind_label}")
            chip.setToolTip(f"仅显示「{kind_label}」")
            chip.clicked.connect(self._make_kind_handler(kind_key))
            self._kind_group.addButton(chip)
            self._kind_buttons[kind_key] = chip
            self._kind_labels[kind_key] = kind_label
            kind_layout.addWidget(chip)
        self._kind_buttons["all"].setChecked(True)
        controls_layout.addWidget(kind_wrap)

        # Optional quick CTA to jump directly into Hugging Face GGUF search when viewing LLM/ai_workbench
        self._gguf_search_cta_btn = _make_action_button(
            "从 Hugging Face 搜索 GGUF 模型",
            object_name="ModelHubActionGhost",
            accessible_name="从 Hugging Face 搜索 GGUF 模型",
            tooltip="打开 Hugging Face GGUF 在线检索与量化版本选择器（纯离线隐私锁开启时自动阻断）",
            parent=controls,
        )
        self._gguf_search_cta_btn.clicked.connect(self.hf_gguf_search_requested.emit)
        self._gguf_search_cta_btn.setVisible(False)
        controls_layout.addWidget(self._gguf_search_cta_btn, 0, Qt.AlignmentFlag.AlignLeft)

        # (b) Contextual App Bundle Readiness Strip (shown only for specific apps with APP_BUNDLES)
        self._bundle_strip_wrap = QWidget(controls)
        bundle_wrap_layout = QVBoxLayout(self._bundle_strip_wrap)
        bundle_wrap_layout.setContentsMargins(0, 0, 0, 0)
        bundle_wrap_layout.setSpacing(0)

        self._bundle_strip = QFrame(self._bundle_strip_wrap)
        self._bundle_strip.setObjectName("ModelHubBundleStrip")
        self._bundle_strip.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._bundle_strip.setAccessibleName("当前应用推荐套件就绪条")
        strip_layout = QVBoxLayout(self._bundle_strip)
        strip_layout.setContentsMargins(16, 12, 16, 12)
        strip_layout.setSpacing(8)

        # Row 1: App/suite title + right-aligned readiness counter (zero horizontal crowding)
        strip_header_row = QHBoxLayout()
        strip_header_row.setContentsMargins(0, 0, 0, 0)
        strip_header_row.setSpacing(10)

        self._bundle_title_label = QLabel("", self._bundle_strip)
        self._bundle_title_label.setObjectName("ModelHubBundleTitle")
        self._bundle_title_label.setWordWrap(True)
        self._bundle_title_label.setMinimumWidth(0)
        self._bundle_title_label.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        strip_header_row.addWidget(self._bundle_title_label, 1, Qt.AlignmentFlag.AlignVCenter)

        self._bundle_readiness_label = QLabel("已就绪 0 / 0", self._bundle_strip)
        self._bundle_readiness_label.setObjectName("ModelHubBundleReadiness")
        self._bundle_readiness_label.setProperty("allReady", False)
        self._bundle_readiness_label.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._bundle_readiness_label.setAccessibleName("应用套件已就绪组件数")
        strip_header_row.addWidget(self._bundle_readiness_label, 0, Qt.AlignmentFlag.AlignVCenter)

        strip_layout.addLayout(strip_header_row)

        # Row 2: Elide-safe preset selector (when >1 preset) + unclipped primary action CTA
        strip_controls_row = QHBoxLayout()
        strip_controls_row.setContentsMargins(0, 0, 0, 0)
        strip_controls_row.setSpacing(10)

        self._bundle_preset_combo = QComboBox(self._bundle_strip)
        self._bundle_preset_combo.setObjectName("ModelHubBundleCombo")
        self._bundle_preset_combo.setMinimumSize(64, 32)
        self._bundle_preset_combo.setMaximumWidth(280)
        self._bundle_preset_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self._bundle_preset_combo.setMinimumContentsLength(4)
        self._bundle_preset_combo.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._bundle_preset_combo.view().setMinimumWidth(240)
        self._bundle_preset_combo.setAccessibleName("选择应用推荐套件预设")
        self._bundle_preset_combo.setToolTip("切换当前应用的推荐组件套件预设方案")
        self._bundle_preset_combo.currentIndexChanged.connect(self._on_bundle_combo_changed)
        strip_controls_row.addWidget(self._bundle_preset_combo, 100, Qt.AlignmentFlag.AlignVCenter)

        strip_controls_row.addStretch(1)

        self._bundle_action_btn = QPushButton("一键安装缺失项", self._bundle_strip)
        self._bundle_action_btn.setObjectName("ModelHubBundleAction")
        self._bundle_action_btn.setProperty("running", False)
        self._bundle_action_btn.setMinimumSize(32, 34)
        self._bundle_action_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._bundle_action_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._bundle_action_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._bundle_action_btn.setAccessibleName("一键安装当前应用套件缺失项")
        self._bundle_action_btn.setToolTip("按序下载并校验当前应用推荐套件中缺失的组件")
        self._bundle_action_btn.clicked.connect(self._on_bundle_action_clicked)
        strip_controls_row.addWidget(self._bundle_action_btn, 0, Qt.AlignmentFlag.AlignVCenter)

        strip_layout.addLayout(strip_controls_row)

        # Row 3: Concise wrapping bundle description
        self._bundle_desc_label = QLabel("", self._bundle_strip)
        self._bundle_desc_label.setObjectName("ModelHubBundleDesc")
        self._bundle_desc_label.setWordWrap(True)
        self._bundle_desc_label.setMinimumWidth(0)
        strip_layout.addWidget(self._bundle_desc_label)

        bundle_wrap_layout.addWidget(self._bundle_strip)
        self._bundle_strip_wrap.setVisible(False)
        controls_layout.addWidget(self._bundle_strip_wrap)

        page_layout.addWidget(controls, 0)

        # Scrollable catalog cards area
        scroll = QScrollArea(page)
        scroll.setObjectName("ModelHubMainScroll")
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self._cards_body = QWidget(scroll)
        self._cards_body.setObjectName("ModelHubMainScrollBody")
        self._cards_body.setMinimumWidth(0)
        self._cards_layout = QVBoxLayout(self._cards_body)
        self._cards_layout.setContentsMargins(24, 4, 24, 20)
        self._cards_layout.setSpacing(10)

        self._catalog_empty_card = QFrame(self._cards_body)
        self._catalog_empty_card.setObjectName("ModelHubHfEmptyCard")
        self._catalog_empty_card.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        empty_layout = QVBoxLayout(self._catalog_empty_card)
        empty_layout.setContentsMargins(20, 18, 20, 18)
        empty_layout.setSpacing(6)

        empty_title = QLabel("当前筛选下暂无匹配组件", self._catalog_empty_card)
        empty_title.setObjectName("ModelHubHfEmptyTitle")
        empty_layout.addWidget(empty_title)

        empty_desc = QLabel(
            "当前应用与资产类型组合下没有已注册的组件，可切换左侧应用或重置为「全部类型」。",
            self._catalog_empty_card,
        )
        empty_desc.setObjectName("ModelHubHfEmptyDesc")
        empty_desc.setWordWrap(True)
        empty_layout.addWidget(empty_desc)

        self._catalog_empty_reset_btn = _make_action_button(
            "显示全部类型",
            object_name="ModelHubActionGhost",
            accessible_name="重置资产类型筛选为全部类型",
            tooltip="清除资产类型筛选并展示当前应用的全部组件",
            parent=self._catalog_empty_card,
        )
        self._catalog_empty_reset_btn.clicked.connect(lambda _checked=False: self._select_kind_filter("all"))
        empty_layout.addWidget(self._catalog_empty_reset_btn, 0, Qt.AlignmentFlag.AlignLeft)
        self._catalog_empty_card.setVisible(False)
        self._cards_layout.addWidget(self._catalog_empty_card)

        self._mounted_section = QWidget(self._cards_body)
        self._mounted_section.setObjectName("ModelHubMountedSection")
        self._mounted_section_layout = QVBoxLayout(self._mounted_section)
        self._mounted_section_layout.setContentsMargins(0, 6, 0, 0)
        self._mounted_section_layout.setSpacing(8)

        self._mounted_section_title = QLabel(
            "已挂载外部只读 GGUF 模型（零拷贝 · 永不删除原文件）", self._mounted_section
        )
        self._mounted_section_title.setObjectName("ModelHubMountedSectionTitle")
        self._mounted_section_title.setWordWrap(True)
        self._mounted_section_layout.addWidget(self._mounted_section_title)

        self._mounted_cards_layout = QVBoxLayout()
        self._mounted_cards_layout.setContentsMargins(0, 0, 0, 0)
        self._mounted_cards_layout.setSpacing(8)
        self._mounted_section_layout.addLayout(self._mounted_cards_layout)
        self._mounted_section.setVisible(False)
        self._cards_layout.addWidget(self._mounted_section)

        self._cards_layout.addStretch(1)

        scroll.setWidget(self._cards_body)
        page_layout.addWidget(scroll, 1)
        return page

    def _build_hf_search_page(self) -> QWidget:
        page = QWidget(self)
        page.setObjectName("ModelHubHfSearchPage")
        page_layout = QVBoxLayout(page)
        page_layout.setContentsMargins(0, 0, 0, 0)
        page_layout.setSpacing(0)

        # Top search controls (borderless soft-fill search bar + sort + primary CTA + preset chips)
        controls = QWidget(page)
        controls_layout = QVBoxLayout(controls)
        controls_layout.setContentsMargins(24, 8, 24, 10)
        controls_layout.setSpacing(10)

        search_row = QHBoxLayout()
        search_row.setContentsMargins(0, 0, 0, 0)
        search_row.setSpacing(8)

        self._hf_search_input = QLineEdit(controls)
        self._hf_search_input.setObjectName("ModelHubHfSearchInput")
        self._hf_search_input.setMinimumSize(140, 38)
        self._hf_search_input.setPlaceholderText("搜索 Hugging Face 模型，或粘贴 owner/repo / 链接...")
        self._hf_search_input.setAccessibleName("搜索 Hugging Face 模型")
        self._hf_search_input.setToolTip("输入关键词、owner/repo 仓库名或完整 Hugging Face 模型页链接后按回车搜索")
        self._hf_search_input.returnPressed.connect(self._emit_hf_search)
        search_row.addWidget(self._hf_search_input, 1)

        self._hf_sort_combo = QComboBox(controls)
        self._hf_sort_combo.setObjectName("ModelHubHfSortCombo")
        self._hf_sort_combo.setMinimumSize(102, 38)
        self._hf_sort_combo.setAccessibleName("搜索结果排序方式")
        self._hf_sort_combo.setToolTip("选择 Hugging Face 搜索结果排序依据")
        for label, key in _HF_SORT_OPTIONS:
            self._hf_sort_combo.addItem(label, key)
        search_row.addWidget(self._hf_sort_combo, 0)

        self._hf_search_btn = _make_action_button(
            "搜索",
            object_name="ModelHubActionPrimary",
            accessible_name="执行 Hugging Face 模型搜索",
            tooltip="从 Hugging Face Hub 检索匹配的模型仓库（遵循代理与纯离线锁策略）",
            parent=controls,
        )
        self._hf_search_btn.setMinimumSize(72, 38)
        self._hf_search_btn.clicked.connect(self._emit_hf_search)
        search_row.addWidget(self._hf_search_btn, 0)

        controls_layout.addLayout(search_row)

        # Search mode switcher: 全部 / 语音模型 vs 大语言模型 (GGUF)
        self._hf_mode_group = QButtonGroup(self)
        self._hf_mode_group.setExclusive(True)
        mode_row = QHBoxLayout()
        mode_row.setContentsMargins(0, 0, 0, 0)
        mode_row.setSpacing(6)

        self._hf_mode_all_btn = _ChipButton("全部 / 语音模型", controls)
        self._hf_mode_all_btn.setObjectName("ModelHubKindChip")
        self._hf_mode_all_btn.setCheckable(True)
        self._hf_mode_all_btn.setChecked(True)
        self._hf_mode_all_btn.setMinimumSize(32, 32)
        self._hf_mode_all_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._hf_mode_all_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._hf_mode_all_btn.setAccessibleName("搜索模式：全部与语音模型")
        self._hf_mode_all_btn.setToolTip("搜索 Hugging Face 语音识别与通用仓库")
        self._hf_mode_all_btn.clicked.connect(lambda _checked=False: self.set_hf_search_mode("all"))
        self._hf_mode_group.addButton(self._hf_mode_all_btn)
        mode_row.addWidget(self._hf_mode_all_btn)

        self._hf_mode_gguf_btn = _ChipButton("大语言模型（GGUF）", controls)
        self._hf_mode_gguf_btn.setObjectName("ModelHubKindChip")
        self._hf_mode_gguf_btn.setCheckable(True)
        self._hf_mode_gguf_btn.setMinimumSize(32, 32)
        self._hf_mode_gguf_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self._hf_mode_gguf_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._hf_mode_gguf_btn.setAccessibleName("搜索模式：Hugging Face GGUF 大语言模型")
        self._hf_mode_gguf_btn.setToolTip("仅检索含 GGUF 权重的大语言模型并支持量化版本选择（Q4_K_M / Q5_K_M / Q8_0）")
        self._hf_mode_gguf_btn.clicked.connect(lambda _checked=False: self.set_hf_search_mode("gguf"))
        self._hf_mode_group.addButton(self._hf_mode_gguf_btn)
        mode_row.addWidget(self._hf_mode_gguf_btn)
        mode_row.addStretch(1)
        controls_layout.addLayout(mode_row)

        # Quick preset filter chips (wrapping cleanly across narrow and wide widths)
        self._hf_asr_chips_wrap = QWidget(controls)
        chips_layout = _FlowLayout(self._hf_asr_chips_wrap, h_spacing=6, v_spacing=6)
        chips_layout.setContentsMargins(0, 0, 0, 0)
        self._hf_preset_buttons.clear()
        for chip_label, chip_query in HF_SEARCH_PRESETS:
            chip = _ChipButton(chip_label, self._hf_asr_chips_wrap)
            chip.setObjectName("ModelHubPresetChip")
            chip.setMinimumSize(32, 32)
            chip.setCursor(Qt.CursorShape.PointingHandCursor)
            chip.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            chip.setAccessibleName(f"快捷搜索：{chip_label}")
            chip.setToolTip(f"快速搜索「{chip_query}」")
            chip.clicked.connect(lambda _checked=False, q=chip_query: self._trigger_preset_search(q))
            chips_layout.addWidget(chip)
            self._hf_preset_buttons.append(chip)
        controls_layout.addWidget(self._hf_asr_chips_wrap)

        self._hf_gguf_chips_wrap = QWidget(controls)
        gguf_chips_layout = _FlowLayout(self._hf_gguf_chips_wrap, h_spacing=6, v_spacing=6)
        gguf_chips_layout.setContentsMargins(0, 0, 0, 0)
        self._hf_gguf_preset_buttons.clear()
        for chip_label, chip_query in HF_GGUF_SEARCH_PRESETS:
            chip = _ChipButton(chip_label, self._hf_gguf_chips_wrap)
            chip.setObjectName("ModelHubPresetChip")
            chip.setMinimumSize(32, 32)
            chip.setCursor(Qt.CursorShape.PointingHandCursor)
            chip.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            chip.setAccessibleName(f"快捷搜索 GGUF：{chip_label}")
            chip.setToolTip(f"快速搜索 GGUF 仓库「{chip_query}」")
            chip.clicked.connect(lambda _checked=False, q=chip_query: self._trigger_preset_search(q))
            gguf_chips_layout.addWidget(chip)
            self._hf_gguf_preset_buttons.append(chip)
        self._hf_gguf_chips_wrap.setVisible(False)
        controls_layout.addWidget(self._hf_gguf_chips_wrap)

        self._hf_status_label = QLabel(
            "输入关键词、粘贴 owner/repo 仓库名，或点击上方快捷标签探索兼容 sherpa-onnx 与 "
            "Qwen3-ASR (PyTorch CUDA) 的离线模型。",
            controls,
        )
        self._hf_status_label.setObjectName("ModelHubHfStatusLabel")
        self._hf_status_label.setWordWrap(True)
        controls_layout.addWidget(self._hf_status_label)

        page_layout.addWidget(controls, 0)

        # Scrollable HF search results list
        hf_scroll = QScrollArea(page)
        hf_scroll.setObjectName("ModelHubHfScroll")
        hf_scroll.setFrameShape(QFrame.Shape.NoFrame)
        hf_scroll.setWidgetResizable(True)
        hf_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        self._hf_results_body = QWidget(hf_scroll)
        self._hf_results_body.setObjectName("ModelHubHfScrollBody")
        self._hf_results_body.setMinimumWidth(0)
        self._hf_results_layout = QVBoxLayout(self._hf_results_body)
        self._hf_results_layout.setContentsMargins(24, 4, 24, 20)
        self._hf_results_layout.setSpacing(10)

        # Calm empty/guidance placeholder shown before search or when results are empty
        self._hf_empty_card = QFrame(self._hf_results_body)
        self._hf_empty_card.setObjectName("ModelHubHfEmptyCard")
        self._hf_empty_card.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        empty_layout = QVBoxLayout(self._hf_empty_card)
        empty_layout.setContentsMargins(20, 20, 20, 20)
        empty_layout.setSpacing(6)

        self._hf_empty_title = QLabel("发现更多兼容的离线语音模型", self._hf_empty_card)
        self._hf_empty_title.setObjectName("ModelHubHfEmptyTitle")
        empty_layout.addWidget(self._hf_empty_title)

        self._hf_empty_desc = QLabel(
            "支持直接搜索关键词或粘贴 Hugging Face 仓库链接"
            "（如 Qwen/Qwen3-ASR-1.7B-hf 或 csukuangfj2/sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25）。\n"
            "系统会自动识别兼容的 sherpa-onnx 与 Qwen3-ASR (PyTorch CUDA) 引擎、过滤冗余 FP32 与示例音频，"
            "并在下载后自动注册至 ASR 模型列表。",
            self._hf_empty_card,
        )
        self._hf_empty_desc.setObjectName("ModelHubHfEmptyDesc")
        self._hf_empty_desc.setWordWrap(True)
        empty_layout.addWidget(self._hf_empty_desc)

        self._hf_results_layout.addWidget(self._hf_empty_card)
        self._hf_results_layout.addStretch(1)

        hf_scroll.setWidget(self._hf_results_body)
        page_layout.addWidget(hf_scroll, 1)
        return page

    # ------------------------------------------------------------------
    # Properties & View Mode Switching
    # ------------------------------------------------------------------

    @property
    def view_mode(self) -> MainViewMode:
        return self._view_mode

    @property
    def view_stack(self) -> QStackedWidget:
        return self._view_stack

    @property
    def privacy_banner(self) -> QFrame:
        return self._privacy_banner

    @property
    def privacy_banner_text_label(self) -> QLabel:
        return self._privacy_text_label

    @property
    def hf_search_input(self) -> QLineEdit:
        return self._hf_search_input

    @property
    def hf_search_button(self) -> QPushButton:
        return self._hf_search_btn

    @property
    def hf_sort_combo(self) -> QComboBox:
        return self._hf_sort_combo

    @property
    def hf_preset_buttons(self) -> tuple[QPushButton, ...]:
        return tuple(self._hf_preset_buttons)

    @property
    def hf_gguf_preset_buttons(self) -> tuple[QPushButton, ...]:
        return tuple(self._hf_gguf_preset_buttons)

    @property
    def hf_mode_gguf_button(self) -> QPushButton:
        return self._hf_mode_gguf_btn

    @property
    def hf_mode_all_button(self) -> QPushButton:
        return self._hf_mode_all_btn

    @property
    def hf_search_mode(self) -> HfSearchMode:
        return self._hf_search_mode

    @property
    def hf_gguf_search_cta_button(self) -> QPushButton:
        return self._gguf_search_cta_btn

    def set_hf_search_mode(self, mode: HfSearchMode, *, emit_signal: bool = True) -> None:
        normalized: HfSearchMode = "gguf" if mode == "gguf" else "all"
        changed = self._hf_search_mode != normalized
        self._hf_search_mode = normalized
        self._hf_mode_all_btn.blockSignals(True)
        self._hf_mode_gguf_btn.blockSignals(True)
        self._hf_mode_all_btn.setChecked(normalized == "all")
        self._hf_mode_gguf_btn.setChecked(normalized == "gguf")
        self._hf_mode_all_btn.blockSignals(False)
        self._hf_mode_gguf_btn.blockSignals(False)
        self._hf_asr_chips_wrap.setVisible(normalized == "all")
        self._hf_gguf_chips_wrap.setVisible(normalized == "gguf")
        if normalized == "gguf":
            self._hf_search_input.setPlaceholderText("搜索 Hugging Face GGUF 大模型，或粘贴 owner/repo / 链接...")
        else:
            self._hf_search_input.setPlaceholderText("搜索 Hugging Face 模型，或粘贴 owner/repo / 链接...")
        if changed and emit_signal:
            self.hf_search_mode_changed.emit(normalized)

    @property
    def hf_status_label(self) -> QLabel:
        return self._hf_status_label

    @property
    def active_kind_filter(self) -> AssetKindFilter:
        return self._active_kind_filter

    def kind_filter_button(self, kind: AssetKindFilter) -> QPushButton:
        return self._kind_buttons[kind]

    @property
    def bundle_strip(self) -> QFrame:
        return self._bundle_strip

    @property
    def bundle_title_label(self) -> QLabel:
        return self._bundle_title_label

    @property
    def bundle_preset_combo(self) -> QComboBox:
        return self._bundle_preset_combo

    @property
    def bundle_readiness_label(self) -> QLabel:
        return self._bundle_readiness_label

    @property
    def bundle_description_label(self) -> QLabel:
        return self._bundle_desc_label

    @property
    def bundle_action_button(self) -> QPushButton:
        return self._bundle_action_btn

    @property
    def selected_bundle_id(self) -> str | None:
        return self._selected_bundle_id

    def is_bundle_strip_visible(self) -> bool:
        return self._bundle_strip_wrap.isVisibleTo(self)

    def set_kind_filter(self, kind: AssetKindFilter, *, emit_signal: bool = True) -> None:
        self._select_kind_filter(kind, emit_signal=emit_signal)

    def _make_kind_handler(self, kind: AssetKindFilter) -> Callable[[bool], None]:
        def _handle(_checked: bool = False) -> None:
            self._select_kind_filter(kind)

        return _handle

    def _select_kind_filter(self, kind: AssetKindFilter, *, emit_signal: bool = True) -> None:
        btn = self._kind_buttons[kind]
        btn.blockSignals(True)
        btn.setChecked(True)
        btn.blockSignals(False)
        for chip in self._kind_buttons.values():
            repolish_widget(chip)
            chip.updateGeometry()
        self._kind_layout.invalidate()
        self._kind_wrap.updateGeometry()
        changed = self._active_kind_filter != kind
        self._active_kind_filter = kind
        self._sync_gguf_search_cta_visibility()
        if changed and emit_signal:
            self.kind_filter_changed.emit(kind)

    def _sync_gguf_search_cta_visibility(self) -> None:
        show_cta = self._view_mode == "catalog" and (
            self._active_app_id == "ai_workbench" or self._active_kind_filter == "llm_model"
        )
        self._gguf_search_cta_btn.setVisible(show_cta)

    def update_kind_counts(self, counts: Mapping[str, int]) -> None:
        """Update asset kind filter pill labels with counts scoped to the active app filter."""
        for kind_key, base_label in self._kind_labels.items():
            count = counts.get(kind_key, 0)
            chip = self._kind_buttons[kind_key]
            chip.setText(f"{base_label} ({count})")
            chip.updateGeometry()
        self._kind_layout.invalidate()
        self._kind_wrap.updateGeometry()

    def set_app_bundle_context(
        self,
        app_id: str,
        bundles: Sequence[BundleReadiness],
        *,
        selected_bundle_id: str | None = None,
        any_bundle_running: bool = False,
    ) -> None:
        """Show or hide the contextual App Bundle Readiness Strip for the active app."""
        self._active_app_id = app_id
        self._bundle_entries = tuple(bundles)
        self._any_bundle_running = bool(any_bundle_running)

        if app_id == "all" or not self._bundle_entries:
            self._selected_bundle_id = None
            self._bundle_running_for_selected = False
            self._bundle_strip_wrap.setVisible(False)
            self._bundle_strip.setVisible(False)
            return

        self._bundle_strip_wrap.setVisible(True)
        self._bundle_strip.setVisible(True)

        desired_items = [(entry.bundle.bundle_id, entry.bundle.display_name) for entry in self._bundle_entries]
        existing_items = [
            (str(self._bundle_preset_combo.itemData(i)), self._bundle_preset_combo.itemText(i))
            for i in range(self._bundle_preset_combo.count())
        ]
        if desired_items != existing_items:
            self._bundle_preset_combo.blockSignals(True)
            self._bundle_preset_combo.clear()
            for bid, bname in desired_items:
                self._bundle_preset_combo.addItem(bname, bid)
            self._bundle_preset_combo.blockSignals(False)

        valid_ids = [entry.bundle.bundle_id for entry in self._bundle_entries]
        chosen_id = selected_bundle_id if selected_bundle_id in valid_ids else valid_ids[0]
        self._selected_bundle_id = chosen_id

        combo_idx = self._bundle_preset_combo.findData(chosen_id)
        if combo_idx >= 0 and self._bundle_preset_combo.currentIndex() != combo_idx:
            self._bundle_preset_combo.blockSignals(True)
            self._bundle_preset_combo.setCurrentIndex(combo_idx)
            self._bundle_preset_combo.blockSignals(False)

        active_entry = next(entry for entry in self._bundle_entries if entry.bundle.bundle_id == chosen_id)
        app_label = app_display_name_zh(app_id)
        multi_presets = len(self._bundle_entries) > 1
        self._bundle_preset_combo.setVisible(multi_presets)
        if multi_presets:
            self._bundle_title_label.setText(f"{app_label} · 推荐套件")
        else:
            self._bundle_title_label.setText(f"{app_label} · {active_entry.bundle.display_name}")

        self._render_bundle_entry(active_entry)

    def _render_bundle_entry(self, entry: BundleReadiness) -> None:
        self._bundle_running_for_selected = entry.is_running
        if entry.all_ready:
            self._bundle_readiness_label.setText(f"● 已就绪 {entry.ready_count} / {entry.total_count}")
        else:
            self._bundle_readiness_label.setText(f"已就绪 {entry.ready_count} / {entry.total_count}")
        self._bundle_readiness_label.setProperty("allReady", entry.all_ready)
        repolish_widget(self._bundle_readiness_label)

        missing_n = len(entry.missing_asset_ids)
        desc = entry.bundle.description.strip()
        if missing_n > 0 and entry.missing_size_bytes > 0:
            size_hint = f"预计下载 {format_bytes(entry.missing_size_bytes)}"
            desc = f"{desc} · {size_hint}" if desc else size_hint
        self._bundle_desc_label.setText(desc)
        self._bundle_desc_label.setVisible(bool(desc))

        self._bundle_action_btn.setProperty("running", entry.is_running)
        if entry.is_running:
            self._bundle_action_btn.setEnabled(True)
            self._bundle_action_btn.setText("取消安装")
            self._bundle_action_btn.setAccessibleName(f"取消安装 {entry.bundle.display_name}")
            self._bundle_action_btn.setToolTip("停止当前及后续排队中的套件下载（已下断点保留）")
        elif self._any_bundle_running:
            self._bundle_action_btn.setEnabled(False)
            self._bundle_action_btn.setText("其他套件安装中...")
            self._bundle_action_btn.setAccessibleName("其他套件正在安装中")
            self._bundle_action_btn.setToolTip("请等待当前套件完成或取消后再启动另一个套件")
        elif entry.all_ready:
            self._bundle_action_btn.setEnabled(False)
            self._bundle_action_btn.setText("已全部就绪")
            self._bundle_action_btn.setAccessibleName(f"{entry.bundle.display_name} 已全部就绪")
            self._bundle_action_btn.setToolTip("当前预设包含的全部组件均已安装就绪")
        elif entry.total_count == 0 or missing_n == 0:
            self._bundle_action_btn.setEnabled(False)
            self._bundle_action_btn.setText("暂无可安装组件")
            self._bundle_action_btn.setAccessibleName(f"{entry.bundle.display_name} 暂无可安装组件")
            self._bundle_action_btn.setToolTip("当前预设未匹配到可托管安装的目录组件")
        elif entry.is_blocked_by_privacy_lock:
            self._bundle_action_btn.setEnabled(False)
            self._bundle_action_btn.setText(f"一键安装缺失项 ({missing_n})")
            self._bundle_action_btn.setAccessibleName(f"一键安装 {entry.bundle.display_name} 缺失项（纯离线锁已阻断）")
            self._bundle_action_btn.setToolTip("纯离线隐私锁已开启，已阻断外部模型与工具下载")
        else:
            self._bundle_action_btn.setEnabled(True)
            self._bundle_action_btn.setText(f"一键安装缺失项 ({missing_n})")
            self._bundle_action_btn.setAccessibleName(f"一键安装 {entry.bundle.display_name} 缺失的 {missing_n} 项组件")
            missing_list = ", ".join(entry.missing_asset_ids)
            self._bundle_action_btn.setToolTip(f"按序安装缺失的 {missing_n} 项组件：{missing_list}")
        repolish_widget(self._bundle_action_btn)
        self._bundle_action_btn.updateGeometry()

    def _on_bundle_combo_changed(self, index: int) -> None:
        if index < 0:
            return
        data = self._bundle_preset_combo.itemData(index)
        if not isinstance(data, str) or not data:
            return
        self._selected_bundle_id = data
        entry = next((item for item in self._bundle_entries if item.bundle.bundle_id == data), None)
        if entry is not None:
            self._render_bundle_entry(entry)
        self.bundle_preset_changed.emit(data)

    def _on_bundle_action_clicked(self) -> None:
        if self._bundle_running_for_selected:
            self.bundle_cancel_requested.emit()
        elif self._selected_bundle_id:
            self.bundle_install_requested.emit(self._selected_bundle_id)

    def set_view_mode(self, mode: MainViewMode, *, app_id: str = "all") -> None:
        self._view_mode = mode
        is_hf = mode == "hf_search"
        self._view_stack.setCurrentIndex(1 if is_hf else 0)
        self._refresh_btn.setVisible(not is_hf)
        if is_hf:
            self._header_title.setText("Hugging Face 在线模型搜索")
            self._header_subtitle.setText(
                "检索兼容 sherpa-onnx 与 Qwen3-ASR (PyTorch CUDA) 的离线语音模型或粘贴 owner/repo，"
                "自动剔除冗余文件并校验 SHA-256"
            )
            self._sync_hf_controls_enabled()
        else:
            self._active_app_id = app_id
            if app_id != "all":
                self._header_title.setText(f"模型与组件 · {app_display_name_zh(app_id)}")
            else:
                self._header_title.setText("模型与组件下载中心")
            self._header_subtitle.setText(
                "默认直连官方 Hugging Face 与发布源（DEC-019），支持多文件断点续传、SHA-256 强制校验与独立进程隔离"
            )
        self._sync_gguf_search_cta_visibility()

    def is_privacy_banner_visible(self) -> bool:
        return self._privacy_banner_wrap.isVisibleTo(self)

    def set_privacy_lock_banner(self, enabled: bool) -> None:
        self._privacy_lock_active = bool(enabled)
        self._privacy_banner_wrap.setVisible(self._privacy_lock_active)
        self._privacy_banner.setVisible(self._privacy_lock_active)
        self._sync_hf_controls_enabled()
        for repo_id, card in self._hf_cards.items():
            installed = repo_id.lower() in self._installed_hf_repos
            card.download_button.setEnabled(not self._privacy_lock_active)
            if self._privacy_lock_active:
                card.download_button.setToolTip("纯离线隐私锁已开启：已阻断 Hugging Face 下载")
            elif installed:
                card.download_button.setToolTip(f"重新下载 {repo_id} 运行时文件到本地模型目录")

    def _sync_hf_controls_enabled(self) -> None:
        blocked = self._privacy_lock_active
        loading = self._last_hf_state.loading
        self._hf_search_btn.setEnabled((not blocked) and (not loading))
        self._hf_search_btn.setText("搜索中..." if loading else "搜索")
        for chip in self._hf_preset_buttons:
            chip.setEnabled((not blocked) and (not loading))
        for chip in self._hf_gguf_preset_buttons:
            chip.setEnabled((not blocked) and (not loading))

    # ------------------------------------------------------------------
    # Managed Catalog Cards
    # ------------------------------------------------------------------

    def card_for(self, asset_id: str) -> AssetCardWidget | None:
        return self._cards.get(asset_id)

    def visible_asset_ids(self) -> list[str]:
        if self._view_mode != "catalog":
            return []
        return [aid for aid, card in self._cards.items() if not card.isHidden()]

    def set_selected_asset(self, asset_id: str | None) -> None:
        self._selected_asset_id = asset_id
        for aid, card in self._cards.items():
            card.set_selected(aid == asset_id)

    def mounted_llm_card_for(self, model_id: str) -> MountedLlmCardWidget | None:
        return self._mounted_cards.get(model_id)

    def visible_mounted_llm_ids(self) -> list[str]:
        if self._view_mode != "catalog" or self._mounted_section.isHidden():
            return []
        return [mid for mid, card in self._mounted_cards.items() if not card.isHidden()]

    def set_mounted_llm_models(self, records: Sequence[LocalLlmModelRecord], *, show: bool = True) -> None:
        """Render read-only external mounted local GGUF model cards below the managed catalog."""
        readonly_records = tuple(rec for rec in records if rec.readonly)
        self._mounted_records = readonly_records

        for card in self._mounted_cards.values():
            self._mounted_cards_layout.removeWidget(card)
            card.hide()
            card.setParent(None)
            card.deleteLater()
        self._mounted_cards.clear()

        if not show or not readonly_records:
            self._mounted_section.setVisible(False)
            return

        for rec in readonly_records:
            card = MountedLlmCardWidget(rec, parent=self._mounted_section)
            card.open_dir_requested.connect(self.open_local_path_requested.emit)
            card.remove_mount_requested.connect(self.remove_readonly_mount_requested.emit)
            self._mounted_cards[rec.model_id] = card
            self._mounted_cards_layout.addWidget(card)
        self._mounted_section.setVisible(True)

    def set_assets(self, states: Sequence[AssetItemState], *, selected_asset_id: str | None = None) -> None:
        """Render or update cards for `states` in canonical order."""
        desired_ids = [st.spec.asset_id for st in states]
        existing_ids = list(self._cards.keys())

        if desired_ids == existing_ids and desired_ids:
            for st in states:
                self._cards[st.spec.asset_id].update_state(st)
            self._catalog_empty_card.setVisible(False)
        else:
            for card in self._cards.values():
                self._cards_layout.removeWidget(card)
                card.hide()
                card.setParent(None)
                card.deleteLater()
            self._cards.clear()

            while self._cards_layout.count() > 0:
                item = self._cards_layout.takeAt(0)
                if item is not None:
                    w = item.widget()
                    if w is not None and w not in (self._catalog_empty_card, self._mounted_section):
                        w.hide()
                        w.setParent(None)
                        w.deleteLater()

            self._cards_layout.addWidget(self._catalog_empty_card)

            if states:
                self._catalog_empty_card.setVisible(False)
                for st in states:
                    card = AssetCardWidget(st, parent=self._cards_body)
                    card.selected.connect(self._on_card_selected)
                    card.download_requested.connect(self.download_requested.emit)
                    card.cancel_requested.connect(self.cancel_requested.emit)
                    card.set_default_requested.connect(self.set_default_requested.emit)
                    card.locate_local_requested.connect(self.locate_local_requested.emit)
                    card.open_dir_requested.connect(self.open_dir_requested.emit)
                    card.delete_requested.connect(self.delete_requested.emit)
                    self._cards[st.spec.asset_id] = card
                    self._cards_layout.addWidget(card)
            else:
                self._catalog_empty_card.setVisible(True)

            self._cards_layout.addWidget(self._mounted_section)
            self._cards_layout.addStretch(1)

        if selected_asset_id is not None:
            self._selected_asset_id = selected_asset_id
        if self._selected_asset_id not in self._cards:
            self._selected_asset_id = desired_ids[0] if desired_ids else None
        self.set_selected_asset(self._selected_asset_id)

    def update_single_asset(self, state: AssetItemState) -> None:
        card = self._cards.get(state.spec.asset_id)
        if card is not None:
            card.update_state(state)

    def _on_card_selected(self, asset_id: str) -> None:
        self.set_selected_asset(asset_id)
        self.asset_selected.emit(asset_id)

    # ------------------------------------------------------------------
    # Hugging Face Search Results
    # ------------------------------------------------------------------

    def hf_result_card_for(self, repo_id: str) -> HfSearchResultCard | None:
        return self._hf_cards.get(repo_id)

    def visible_hf_repo_ids(self) -> list[str]:
        return list(self._hf_cards.keys())

    def set_selected_hf_repo(self, repo_id: str | None) -> None:
        self._selected_hf_repo_id = repo_id
        for rid, card in self._hf_cards.items():
            card.set_selected(rid == repo_id)

    def set_hf_search_state(
        self,
        state: HfSearchState,
        *,
        installed_repos: Mapping[str, str] | None = None,
        active_downloads: Mapping[str, AssetDownloadProgress] | None = None,
        selected_repo_id: str | None = None,
    ) -> None:
        """Bind `HfSearchState` to status text, empty/blocked placeholders, and result cards."""
        self._last_hf_state = state
        if installed_repos is not None:
            self._installed_hf_repos = {k.lower(): v for k, v in installed_repos.items()}
        downloads_map = active_downloads or {}

        self._sync_hf_controls_enabled()

        if state.blocked_by_privacy_lock or self._privacy_lock_active:
            self._hf_status_label.setText(state.error or HF_PRIVACY_LOCK_NOTICE)
            self._hf_status_label.setProperty("tone", "lock")
        elif state.loading:
            q_display = f"「{state.query}」" if state.query else ""
            self._hf_status_label.setText(f"正在从 Hugging Face 检索 {q_display}...")
            self._hf_status_label.setProperty("tone", "normal")
        elif state.error:
            self._hf_status_label.setText(state.error)
            self._hf_status_label.setProperty("tone", "err")
        elif state.results:
            self._hf_status_label.setText(f"共找到 {len(state.results)} 个模型 · 点击任意卡片在右侧查看运行时文件树")
            self._hf_status_label.setProperty("tone", "normal")
        elif state.query:
            self._hf_status_label.setText(f"未找到与「{state.query}」匹配的模型。")
            self._hf_status_label.setProperty("tone", "normal")
        else:
            self._hf_status_label.setText(
                "输入关键词、粘贴 owner/repo 仓库名，或点击上方快捷标签探索兼容 sherpa-onnx 与 "
                "Qwen3-ASR (PyTorch CUDA) 的离线模型。"
            )
            self._hf_status_label.setProperty("tone", "normal")
        repolish_widget(self._hf_status_label)

        desired_ids = [item.repo_id for item in state.results]
        existing_ids = list(self._hf_cards.keys())

        if desired_ids == existing_ids and desired_ids:
            for item in state.results:
                self._hf_cards[item.repo_id].update_view(
                    item,
                    is_installed=item.repo_id.lower() in self._installed_hf_repos,
                    download_progress=downloads_map.get(item.repo_id),
                    privacy_lock=self._privacy_lock_active,
                )
            self._hf_empty_card.setVisible(False)
        else:
            for card in self._hf_cards.values():
                self._hf_results_layout.removeWidget(card)
                card.hide()
                card.setParent(None)
                card.deleteLater()
            self._hf_cards.clear()

            # Remove stretch at the end cleanly before re-inserting cards.
            while self._hf_results_layout.count() > 0:
                layout_item = self._hf_results_layout.takeAt(0)
                if layout_item is not None and layout_item.widget() is self._hf_empty_card:
                    continue

            self._hf_results_layout.addWidget(self._hf_empty_card)

            if state.results:
                self._hf_empty_card.setVisible(False)
                for item in state.results:
                    card = HfSearchResultCard(
                        item,
                        is_installed=item.repo_id.lower() in self._installed_hf_repos,
                        download_progress=downloads_map.get(item.repo_id),
                        privacy_lock=self._privacy_lock_active,
                        parent=self._hf_results_body,
                    )
                    card.selected.connect(self._on_hf_card_selected)
                    card.inspect_requested.connect(self._on_hf_card_inspect)
                    card.download_requested.connect(self.hf_repo_download_requested.emit)
                    card.cancel_requested.connect(self.hf_repo_cancel_requested.emit)
                    self._hf_cards[item.repo_id] = card
                    self._hf_results_layout.addWidget(card)
            else:
                self._hf_empty_card.setVisible(True)
                if state.blocked_by_privacy_lock or self._privacy_lock_active:
                    self._hf_empty_title.setText("纯离线隐私锁已开启")
                    self._hf_empty_desc.setText(
                        "已物理阻断 Hugging Face 在线搜索与模型下载（0 字节外发）。\n"
                        "如需在线检索新模型，请先点击底部状态栏关闭纯离线隐私锁。"
                    )
                elif state.loading:
                    self._hf_empty_title.setText("正在连接 Hugging Face Hub...")
                    self._hf_empty_desc.setText("正在获取模型列表与文件清单元数据，请稍候。")
                elif state.error:
                    self._hf_empty_title.setText("无法完成 Hugging Face 搜索")
                    self._hf_empty_desc.setText(
                        f"{state.error}\n"
                        "可在「设置 → 网络与代理」配置代理，或在「下载源与工具」配置自定义 HF_ENDPOINT。"
                    )
                elif state.query:
                    self._hf_empty_title.setText("未找到匹配的 Hugging Face 模型")
                    self._hf_empty_desc.setText(
                        "请尝试更简短的关键词（如 sherpa-onnx zh），或直接粘贴完整的 owner/repo 仓库地址。"
                    )
                else:
                    self._hf_empty_title.setText("发现更多兼容的离线语音模型")
                    self._hf_empty_desc.setText(
                        "支持直接搜索关键词或粘贴 Hugging Face 仓库链接"
                        "（如 Qwen/Qwen3-ASR-1.7B-hf 或 csukuangfj2/sherpa-onnx-qwen3-asr-0.6B-int8-2026-03-25）。\n"
                        "系统会自动识别兼容的 sherpa-onnx 与 Qwen3-ASR (PyTorch CUDA) 引擎、过滤冗余 FP32 与示例音频，"
                        "并在下载后自动注册至 ASR 模型列表。"
                    )

            self._hf_results_layout.addStretch(1)

        if selected_repo_id is not None:
            self._selected_hf_repo_id = selected_repo_id
        if self._selected_hf_repo_id not in self._hf_cards:
            self._selected_hf_repo_id = desired_ids[0] if desired_ids else None
        self.set_selected_hf_repo(self._selected_hf_repo_id)

    def update_hf_download_progress(
        self,
        repo_id: str,
        progress: AssetDownloadProgress,
        *,
        is_installed: bool = False,
    ) -> None:
        card = self._hf_cards.get(repo_id)
        if card is not None:
            card.update_progress(progress, is_installed=is_installed, privacy_lock=self._privacy_lock_active)

    def _emit_hf_search(self) -> None:
        query = self._hf_search_input.text().strip()
        sort_data = self._hf_sort_combo.currentData()
        sort_key = str(sort_data) if isinstance(sort_data, str) and sort_data else "downloads"
        self.hf_search_requested.emit(query, sort_key)

    def _trigger_preset_search(self, query: str) -> None:
        self._hf_search_input.setText(query)
        self._emit_hf_search()

    def _on_hf_card_selected(self, repo_id: str) -> None:
        self.set_selected_hf_repo(repo_id)
        self.hf_repo_selected.emit(repo_id)

    def _on_hf_card_inspect(self, repo_id: str) -> None:
        self.set_selected_hf_repo(repo_id)
        self.hf_repo_inspect_requested.emit(repo_id)

    # ------------------------------------------------------------------
    # Theme Sync
    # ------------------------------------------------------------------

    def _refresh_banner_icon(self) -> None:
        icon = make_tinted_icon("lock", self._theme.tokens.status_offline_lock)
        self._privacy_icon_label.setPixmap(icon.pixmap(QSize(18, 18)))

    def _apply_theme_qss(self) -> None:
        self.setStyleSheet(_compile_main_panel_qss(self._theme))
        self._refresh_banner_icon()

    def _on_theme_changed(self, _resolved: str) -> None:
        self._apply_theme_qss()


__all__ = ["AssetCardWidget", "HfSearchResultCard", "MainViewMode", "ModelHubMainPanel", "MountedLlmCardWidget"]
