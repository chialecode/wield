"""Categorized Settings & About Center panel (`settings_center`, `dock_only`).

Displays a single active category page inside a `QStackedWidget` paired with
`SettingsCenterLeftSidebar`:
1. `appearance` — 外观与界面（主题模式热切换 + 可选跟随 Windows 系统强调色开关）
2. `storage` — 存储与路径（运行通道、目录模式、应用数据/导出/模型目录、浏览与快捷打开）
3. `network` — 网络与代理（纯离线隐私锁与回环直连声明、代理模式、系统代理探测、手动代理校验、NO_PROXY 与连通性测试）
4. `sources` — 下载源与工具（DEC-019 官方源说明、自定义 `HF_ENDPOINT`、手动 `ffmpeg`/`mpv` 路径）
5. `asr` — 语音识别（ASR）（仅列出本地已下载的精选与自定义 HF 模型、语言、VAD、字级对齐与线程数）
6. `llm` — 大模型（LLM）服务（统一 OpenAI 兼容服务配置、AES-256-GCM 密钥托管、连通测试与翻译默认项）
7. `logs` — 运行日志（查看并筛选 `gateway.log` 与 `app.log`，支持自动刷新、复制与打开日志目录）
8. `about` — 关于与许可（版本与通道摘要、MIT 声明、`LICENSE` 与 `THIRD-PARTY-NOTICES.txt` 只读阅读器）
"""

from __future__ import annotations

from collections.abc import Callable
import os
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any

import httpx
from PySide6.QtCore import QPointF, QRectF, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QCloseEvent,
    QColor,
    QDesktopServices,
    QGuiApplication,
    QHideEvent,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
    QShowEvent,
)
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
import shiboken6

from wield.core.config import (
    AsrEngineName,
    ConfigManager,
    NetworkConfig,
    ProxyMode,
    ThemeMode,
    WieldConfig,
    config_path_for,
)
from wield.core.lifecycle import resolve_launcher_exe
from wield.core.paths import WieldPaths
from wield.core.vault import SecretVault
from wield.media.asset_catalog import OFFICIAL_HUGGINGFACE_BASE, validate_http_url
from wield.media.network import (
    OfflinePrivacyBlockedError,
    SystemProxyInfo,
    detect_system_proxy,
    test_endpoint_connectivity,
)
from wield.sdk.vault_types import VaultError, redact_secrets_in_text
from wield.tools.settings_center import (
    ASR_LANGUAGE_PRESETS,
    PROXY_MODE_OPTIONS,
    PYSIDE6_REPO_URL,
    QT_LGPL_SOURCE_URL,
    SETTINGS_CATEGORIES,
    THEME_MODE_OPTIONS,
    AsrModelOption,
    LegalDocuments,
    LogLevelFilter,
    LogSource,
    SettingsCategoryId,
    apply_settings_update,
    config_supports_follow_system_accent,
    get_follow_system_accent,
    list_installed_asr_model_options,
    load_legal_documents,
    parse_asr_engine,
    parse_proxy_mode,
    parse_settings_category,
    read_recent_logs,
    resolve_connectivity_probe_url,
    resolve_documents_dir,
    resolve_effective_models_dir,
    resolve_runtime_version,
    validate_proxy_url_input,
)
from wield.tools.settings_center.llm_page import LlmSettingsPage, LlmTestHandler, VaultResetConfirmer
from wield.ui_kit.theme import WieldTheme
from wield.ui_kit.tokens import MONO_FONT_FAMILY
from wield.ui_kit.widgets import repolish_widget

ThemeSwitchCallback = Callable[[ThemeMode], None]
FilePicker = Callable[[str, str], str]
DirPicker = Callable[[str, str], str]
DirectoryOpener = Callable[[Path], None]
ClipboardWriter = Callable[[str], None]
SystemProxyDetector = Callable[[], SystemProxyInfo]
ConnectivityTester = Callable[[str, NetworkConfig, bool], tuple[bool, int, str]]

ASR_MODEL_ID_ROLE = int(Qt.ItemDataRole.UserRole)
ASR_ENGINE_ROLE = int(Qt.ItemDataRole.UserRole) + 1

_ELAPSED_MS_RE = re.compile(r"\((\d+)\s*ms\)\s*$")
_PRIVACY_BLOCKED_MSG_ZH = "纯离线隐私锁已阻断外网请求"
_EMPTY_ASR_PLACEHOLDER_ZH = "暂未下载任何 ASR 模型（请先在模型中心下载）"
_UNINSTALLED_ASR_WARNING_ZH = "当前配置模型尚未下载，下拉列表仅显示本地已下载模型"

_LOG_SOURCE_OPTIONS: tuple[tuple[LogSource, str, str], ...] = (
    ("all", "全部日志", "按时间戳合并显示网关与主程序的最新运行日志"),
    ("gateway", "网关与 ASR", "仅显示 L1 本地网关与离线 ASR Worker 日志（gateway.log）"),
    ("app", "主程序", "仅显示 L0 桌面主程序与界面模块日志（app.log）"),
)

_LOG_LEVEL_OPTIONS: tuple[tuple[LogLevelFilter, str, str], ...] = (
    ("all", "全部级别", "显示 INFO、WARNING、ERROR 等全部级别日志"),
    ("warn_error", "仅警告与错误", "仅保留 WARNING 与 ERROR 级别异常日志"),
)


def _default_open_directory(directory: Path) -> None:
    if os.environ.get("WIELD_QUIET", "").strip() == "1":
        return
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
    proxy_checked_border = f"1px solid {t.border_strong}" if theme.high_contrast else f"1px solid {t.border_hairline}"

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
QLabel#SettingsAsrMeta {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 12px;
    color: {t.text_muted};
    background: transparent;
}}
QLabel#SettingsInlineError {{
    font-size: 12px;
    font-weight: 500;
    color: {err_color};
    background: transparent;
}}
QLabel#SettingsMutedWarn {{
    font-size: 12px;
    font-weight: 500;
    color: {t.status_warn};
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
QFrame#SettingsPrivacyBanner {{
    background-color: {t.surface_subtle};
    border: {hc_border};
    border-radius: 10px;
}}
QFrame#SettingsPrivacyBanner[privacyLock="true"] {{
    background-color: {t.status_offline_lock_bg};
    border: 1px solid {t.status_offline_lock_border};
}}
QLabel#SettingsPrivacyBannerTitle {{
    font-size: 13px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
}}
QLabel#SettingsPrivacyBannerTitle[privacyLock="true"] {{
    color: {t.status_offline_lock};
}}
QLabel#SettingsPrivacyBannerPill {{
    font-size: 11px;
    font-weight: 600;
    color: {t.text_secondary};
    background-color: {selected_bg};
    border: none;
    border-radius: 5px;
    padding: 2px 8px;
}}
QLabel#SettingsPrivacyBannerPill[privacyLock="true"] {{
    color: {t.status_offline_lock};
    background-color: {t.status_offline_lock_bg};
    border: 1px solid {t.status_offline_lock_border};
}}
QLabel#SettingsPrivacyBannerBody {{
    font-size: 12px;
    color: {t.text_secondary};
    background: transparent;
}}
QFrame#SettingsSegmentTrack {{
    background-color: {t.surface_subtle};
    border: {hc_border};
    border-radius: 10px;
}}
QPushButton#SettingsProxyModeBtn {{
    background: transparent;
    color: {t.text_secondary};
    border: 1px solid transparent;
    border-radius: 7px;
    padding: 6px 14px;
    font-size: 12px;
    font-weight: 500;
}}
QPushButton#SettingsProxyModeBtn:hover {{
    background-color: {hover_bg};
    color: {t.text_primary};
}}
QPushButton#SettingsProxyModeBtn:checked {{
    background-color: {t.surface_elevated};
    color: {t.text_primary};
    border: {proxy_checked_border};
    font-weight: 600;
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
QLineEdit#SettingsInput:disabled {{
    color: {t.text_muted};
    background-color: {t.surface_subtle};
}}
QLineEdit#SettingsInput:hover,
QComboBox#SettingsCombo:hover,
QSpinBox#SettingsSpin:hover {{
    background-color: {hover_bg};
}}
QLineEdit#SettingsInput:disabled:hover {{
    background-color: {t.surface_subtle};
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
QPushButton#SettingsSegmentBtn:focus,
QPushButton#SettingsProxyModeBtn:focus {{
    border: 2px solid {t.accent_primary};
    outline: none;
}}
QFrame#SettingsFooterBar {{
    background: transparent;
    border-top: 1px solid {t.border_hairline};
}}
QLabel#SettingsFeedback,
QLabel#SettingsConnectivityResult {{
    font-size: 12px;
    font-weight: 500;
    color: {t.text_muted};
    background: transparent;
}}
QLabel#SettingsFeedback[tone="ok"],
QLabel#SettingsConnectivityResult[tone="ok"] {{
    color: {t.status_ok};
}}
QLabel#SettingsConnectivityResult[tone="lock"] {{
    color: {t.status_offline_lock};
}}
QLabel#SettingsFeedback[tone="err"],
QLabel#SettingsConnectivityResult[tone="err"] {{
    color: {err_color};
}}
QTabWidget#SettingsLegalTabs::pane {{
    border: none;
    background: transparent;
}}
QPlainTextEdit#SettingsLegalViewer,
QPlainTextEdit#SettingsLogViewer {{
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


class _AsrModelComboBox(_CalmComboBox):
    """Dynamic ASR model combobox storing `model_id` in `UserRole` and `engine` in `ASR_ENGINE_ROLE`.

    Falls back to matching `ASR_ENGINE_ROLE` when `findData(value)` is queried with an engine key
    so both exact model-ID selection and legacy engine-name lookups work seamlessly.
    """

    def findData(
        self,
        data: Any,
        /,
        role: int = ASR_MODEL_ID_ROLE,
        flags: Qt.MatchFlag = Qt.MatchFlag.MatchExactly | Qt.MatchFlag.MatchCaseSensitive,
    ) -> int:
        idx = super().findData(data, role, flags)
        if idx < 0 and role == ASR_MODEL_ID_ROLE:
            return super().findData(data, ASR_ENGINE_ROLE, flags)
        return idx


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
    open_module_requested = Signal(str)
    vault_changed = Signal()
    _connectivity_probe_finished = Signal(int, bool, int, str, bool)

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
        clipboard_writer: ClipboardWriter | None = None,
        system_proxy_detector: SystemProxyDetector | None = None,
        connectivity_tester: ConnectivityTester | None = None,
        connectivity_transport: httpx.BaseTransport | None = None,
        vault: SecretVault | None = None,
        gateway_base_url_getter: Callable[[], str] | None = None,
        llm_test_handler: LlmTestHandler | None = None,
        confirm_vault_reset_handler: VaultResetConfirmer | None = None,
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
        self._clipboard_writer = clipboard_writer
        self._system_proxy_detector = (
            system_proxy_detector if system_proxy_detector is not None else detect_system_proxy
        )
        self._connectivity_tester = connectivity_tester
        self._connectivity_transport = connectivity_transport
        self._vault = vault
        self._gateway_base_url_getter = gateway_base_url_getter
        self._llm_test_handler = llm_test_handler
        self._confirm_vault_reset_handler = confirm_vault_reset_handler

        self._config: WieldConfig = self._config_manager.load()
        self._privacy_lock: bool = bool(self._config.privacy_lock)
        self._selected_proxy_mode: ProxyMode = self._config.network.proxy_mode
        self._proxy_mode_buttons: dict[ProxyMode, QPushButton] = {}
        self._asr_options: tuple[AsrModelOption, ...] = ()
        self._log_source: LogSource = "all"
        self._log_level: LogLevelFilter = "all"
        self._log_source_buttons: dict[LogSource, QPushButton] = {}
        self._log_level_buttons: dict[LogLevelFilter, QPushButton] = {}
        self._logs_refresh_timer = QTimer(self)
        self._logs_refresh_timer.setInterval(2000)
        self._logs_refresh_timer.timeout.connect(self.refresh_logs)
        self._connectivity_req_id: int = 0
        self._connectivity_busy: bool = False
        self._current_category: SettingsCategoryId = "appearance"
        self._page_widgets: dict[SettingsCategoryId, QWidget] = {}

        self.setObjectName("SettingsCenterPanel")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        self._connectivity_probe_finished.connect(self._on_connectivity_probe_finished)
        self._build_ui()
        self.load_from_config(self._config)
        self.refresh_system_proxy()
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
            "network": self._build_network_page,
            "sources": self._build_sources_page,
            "asr": self._build_asr_page,
            "llm": self._build_llm_page,
            "logs": self._build_logs_page,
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
            accessible_name="保存目录、网络代理、下载源、ASR 与 LLM 设置",
            tooltip="校验并原子写入 config.toml（完整保留用户注释，密钥仅加密写入 vault.enc）",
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

        # Subtitle workspace DB & cache manager shortcut
        self._workspace_db_field = self._make_readonly("字幕索引与缓存数据库", body)
        workspace_db_col = QVBoxLayout()
        workspace_db_col.setContentsMargins(0, 2, 0, 2)
        workspace_db_col.setSpacing(6)
        workspace_db_col.addWidget(self._field_label("字幕索引与缓存数据库（workspace.db）", body))
        workspace_db_row = QHBoxLayout()
        workspace_db_row.setContentsMargins(0, 0, 0, 0)
        workspace_db_row.setSpacing(8)
        workspace_db_row.addWidget(self._workspace_db_field, 1)

        self._open_workspace_dir_btn = _make_btn(
            "打开目录",
            object_name="SettingsGhostBtn",
            accessible_name="打开字幕数据库目录",
            tooltip="在系统文件管理器中打开 workspace.db 所在目录",
            parent=body,
        )
        self._open_workspace_dir_btn.clicked.connect(lambda _checked=False: self._open_directory(self._paths.workspace))
        workspace_db_row.addWidget(self._open_workspace_dir_btn)

        self._manage_subtitle_cache_btn = _make_btn(
            "管理字幕缓存...",
            object_name="SettingsTonalBtn",
            accessible_name="管理字幕缓存与失效记录",
            tooltip="查看源视频已删除的孤立字幕缓存、清理缓存并压缩数据库",
            parent=body,
        )
        self._manage_subtitle_cache_btn.clicked.connect(
            lambda _checked=False: self.open_module_requested.emit("subtitle_studio:cache")
        )
        workspace_db_row.addWidget(self._manage_subtitle_cache_btn)
        workspace_db_col.addLayout(workspace_db_row)
        layout.addLayout(workspace_db_col)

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
    # Category 3: 网络与代理
    # ------------------------------------------------------------------

    def _build_network_page(self) -> QWidget:
        scroll, body, layout = self._create_category_page("network")
        layout.setSpacing(10)

        # 1. Privacy & Loopback Safety Banner (flat tonal strip)
        self._privacy_banner = QFrame(body)
        self._privacy_banner.setObjectName("SettingsPrivacyBanner")
        self._privacy_banner.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        banner_layout = QVBoxLayout(self._privacy_banner)
        banner_layout.setContentsMargins(14, 10, 14, 10)
        banner_layout.setSpacing(4)

        banner_head = QHBoxLayout()
        banner_head.setContentsMargins(0, 0, 0, 0)
        banner_head.setSpacing(10)

        self._privacy_banner_title = QLabel("纯离线隐私锁与本地回环隔离", self._privacy_banner)
        self._privacy_banner_title.setObjectName("SettingsPrivacyBannerTitle")
        banner_head.addWidget(self._privacy_banner_title, 1)

        self._privacy_banner_pill = QLabel("", self._privacy_banner)
        self._privacy_banner_pill.setObjectName("SettingsPrivacyBannerPill")
        self._privacy_banner_pill.setAccessibleName("纯离线隐私锁当前状态")
        banner_head.addWidget(self._privacy_banner_pill, 0)
        banner_layout.addLayout(banner_head)

        self._privacy_banner_body = QLabel("", self._privacy_banner)
        self._privacy_banner_body.setObjectName("SettingsPrivacyBannerBody")
        self._privacy_banner_body.setWordWrap(True)
        banner_layout.addWidget(self._privacy_banner_body)
        layout.addWidget(self._privacy_banner)

        # 2. Proxy mode segmented control
        mode_col = QVBoxLayout()
        mode_col.setContentsMargins(0, 2, 0, 0)
        mode_col.setSpacing(4)
        mode_col.addWidget(self._field_label("代理模式", body))
        mode_col.addWidget(
            self._field_hint(
                "控制模型下载与 Hugging Face 搜索的出站代理策略；保存后立即对后续外网请求生效。",
                body,
            )
        )

        track = QFrame(body)
        track.setObjectName("SettingsSegmentTrack")
        track.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        track_layout = QHBoxLayout(track)
        track_layout.setContentsMargins(3, 3, 3, 3)
        track_layout.setSpacing(4)

        self._proxy_mode_group = QButtonGroup(self)
        self._proxy_mode_group.setExclusive(True)
        mode_tooltips: dict[ProxyMode, str] = {
            "system": "自动读取操作系统与环境变量中的代理配置（推荐）",
            "direct": "忽略系统与环境变量代理，所有允许的外网请求均直接连接",
            "custom": "使用下方手动填写的 HTTP / HTTPS / SOCKS5 代理地址",
        }
        for mode_key, mode_label in PROXY_MODE_OPTIONS:
            btn = _make_btn(
                mode_label,
                object_name="SettingsProxyModeBtn",
                accessible_name=f"代理模式：{mode_label}",
                tooltip=mode_tooltips[mode_key],
                parent=track,
                checkable=True,
            )
            btn.setMinimumHeight(34)
            btn.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            btn.clicked.connect(self._make_proxy_mode_handler(mode_key))
            self._proxy_mode_group.addButton(btn)
            self._proxy_mode_buttons[mode_key] = btn
            track_layout.addWidget(btn, 1)

        mode_col.addWidget(track)
        layout.addLayout(mode_col)

        # 3. Current system proxy detection (read-only) + quiet ghost redetect button
        sys_col = QVBoxLayout()
        sys_col.setContentsMargins(0, 2, 0, 0)
        sys_col.setSpacing(4)
        sys_col.addWidget(self._field_label("当前系统代理探测（只读）", body))

        sys_row = QHBoxLayout()
        sys_row.setContentsMargins(0, 0, 0, 0)
        sys_row.setSpacing(8)

        self._system_proxy_field = self._make_readonly("当前系统代理探测结果", body)
        sys_row.addWidget(self._system_proxy_field, 1)

        self._redetect_proxy_btn = _make_btn(
            "重新探测",
            object_name="SettingsGhostBtn",
            accessible_name="重新探测系统代理",
            tooltip="重新读取当前操作系统与环境变量中的出站代理设置（内嵌凭据自动脱敏）",
            parent=body,
        )
        self._redetect_proxy_btn.clicked.connect(self._on_redetect_system_proxy)
        sys_row.addWidget(self._redetect_proxy_btn, 0)
        sys_col.addLayout(sys_row)

        self._system_proxy_hint = QLabel("", body)
        self._system_proxy_hint.setObjectName("SettingsFieldHint")
        self._system_proxy_hint.setWordWrap(True)
        sys_col.addWidget(self._system_proxy_hint)
        layout.addLayout(sys_col)

        layout.addWidget(self._divider(body))

        # 4. Manual proxy URL input with live/save validation
        url_col = QVBoxLayout()
        url_col.setContentsMargins(0, 0, 0, 0)
        url_col.setSpacing(4)
        url_col.addWidget(self._field_label("手动代理地址", body))
        url_col.addWidget(
            self._field_hint(
                "仅在「手动配置代理」模式下生效；支持 http://、https://、socks5://、socks5h://，禁止内嵌账号密码。",
                body,
            )
        )

        self._proxy_url_input = QLineEdit(body)
        self._proxy_url_input.setObjectName("SettingsInput")
        self._proxy_url_input.setMinimumHeight(34)
        self._proxy_url_input.setPlaceholderText("http://127.0.0.1:8080 或 socks5://127.0.0.1:1080")
        self._proxy_url_input.setAccessibleName("手动代理地址")
        self._proxy_url_input.setToolTip("填写手动出站代理地址（禁止包含 user:pass@ 明文凭据）")
        self._proxy_url_input.textChanged.connect(self._on_proxy_url_text_changed)
        url_col.addWidget(self._proxy_url_input)

        self._proxy_url_error_label = QLabel("", body)
        self._proxy_url_error_label.setObjectName("SettingsInlineError")
        self._proxy_url_error_label.setWordWrap(True)
        self._proxy_url_error_label.setAccessibleName("手动代理地址校验提示")
        self._proxy_url_error_label.setVisible(False)
        url_col.addWidget(self._proxy_url_error_label)
        layout.addLayout(url_col)

        # 5. NO_PROXY bypass list
        bypass_col = QVBoxLayout()
        bypass_col.setContentsMargins(0, 0, 0, 0)
        bypass_col.setSpacing(4)
        bypass_col.addWidget(self._field_label("不走代理列表（NO_PROXY）", body))

        self._no_proxy_input = QLineEdit(body)
        self._no_proxy_input.setObjectName("SettingsInput")
        self._no_proxy_input.setMinimumHeight(34)
        self._no_proxy_input.setPlaceholderText("例如：.corp.local, 10.0.0.0/8")
        self._no_proxy_input.setAccessibleName("不走代理列表")
        self._no_proxy_input.setToolTip("以英文逗号分隔不经过代理的主机名后缀或网段")
        bypass_col.addWidget(self._no_proxy_input)

        bypass_col.addWidget(
            self._field_hint(
                "以英文逗号分隔需直连的域名或网段；127.0.0.1, localhost, ::1 始终自动绕过代理且不可覆盖。",
                body,
            )
        )
        layout.addLayout(bypass_col)

        layout.addWidget(self._divider(body))

        # 6. Connectivity test section using live draft values
        probe_col = QVBoxLayout()
        probe_col.setContentsMargins(0, 0, 0, 0)
        probe_col.setSpacing(6)

        probe_header = QVBoxLayout()
        probe_header.setContentsMargins(0, 0, 0, 0)
        probe_header.setSpacing(2)
        probe_header.addWidget(self._field_label("连通性测试", body))
        self._connectivity_target_label = QLabel("", body)
        self._connectivity_target_label.setObjectName("SettingsFieldHint")
        self._connectivity_target_label.setWordWrap(True)
        probe_header.addWidget(self._connectivity_target_label)
        probe_col.addLayout(probe_header)

        probe_row = QHBoxLayout()
        probe_row.setContentsMargins(0, 0, 0, 0)
        probe_row.setSpacing(12)

        self._test_connectivity_btn = _make_btn(
            "测试 Hugging Face 连通性",
            object_name="SettingsTonalBtn",
            accessible_name="测试 Hugging Face 连通性",
            tooltip="使用当前表单草稿中的代理模式、地址与绕过列表探测目标 Hugging Face 端点连通性",
            parent=body,
        )
        self._test_connectivity_btn.clicked.connect(self._on_test_connectivity_clicked)
        probe_row.addWidget(self._test_connectivity_btn, 0)

        self._connectivity_result_label = QLabel("", body)
        self._connectivity_result_label.setObjectName("SettingsConnectivityResult")
        self._connectivity_result_label.setWordWrap(True)
        self._connectivity_result_label.setAccessibleName("连通性测试结果")
        probe_row.addWidget(self._connectivity_result_label, 1)

        probe_col.addLayout(probe_row)
        layout.addLayout(probe_col)

        layout.addStretch(1)
        return scroll

    # ------------------------------------------------------------------
    # Category 4: 下载源与工具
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
        self._hf_endpoint_input.textChanged.connect(self._refresh_connectivity_target_hint)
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
    # Category 5: 语音识别（ASR）
    # ------------------------------------------------------------------

    def _build_asr_page(self) -> QWidget:
        scroll, body, layout = self._create_category_page("asr")

        # Default ASR model / engine (strictly populated from locally installed & valid ASR models)
        engine_col = QVBoxLayout()
        engine_col.setContentsMargins(0, 2, 0, 2)
        engine_col.setSpacing(6)
        engine_col.addWidget(self._field_label("默认识别模型与引擎", body))
        engine_col.addWidget(
            self._field_hint(
                "仅列出本地已下载并通过权重校验的精选与自定义 Hugging Face 模型；"
                "保存时同步更新 default_model_id 与 default_engine。",
                body,
            )
        )
        asr_picker_row = QHBoxLayout()
        asr_picker_row.setContentsMargins(0, 0, 0, 0)
        asr_picker_row.setSpacing(8)

        self._asr_engine_combo = _AsrModelComboBox(theme=self._theme, parent=body)
        self._asr_engine_combo.setObjectName("SettingsCombo")
        self._asr_engine_combo.setMinimumHeight(36)
        self._asr_engine_combo.setAccessibleName("默认 ASR 模型与引擎")
        self._asr_engine_combo.setToolTip("选择字幕工坊离线转写默认使用的本地已安装语音识别模型与引擎")
        self._asr_engine_combo.currentIndexChanged.connect(self._on_asr_model_combo_changed)
        asr_picker_row.addWidget(self._asr_engine_combo, 1)

        self._asr_goto_hub_btn = _make_btn(
            "前往模型中心下载",
            object_name="SettingsGhostBtn",
            accessible_name="前往模型中心下载 ASR 模型",
            tooltip="切换到模型与组件中心下载离线语音识别模型",
            parent=body,
        )
        self._asr_goto_hub_btn.clicked.connect(lambda _checked=False: self.open_module_requested.emit("model_hub"))
        self._asr_goto_hub_btn.setVisible(False)
        asr_picker_row.addWidget(self._asr_goto_hub_btn, 0)
        engine_col.addLayout(asr_picker_row)

        self._asr_uninstalled_notice_label = QLabel("", body)
        self._asr_uninstalled_notice_label.setObjectName("SettingsMutedWarn")
        self._asr_uninstalled_notice_label.setWordWrap(True)
        self._asr_uninstalled_notice_label.setAccessibleName("ASR 模型未安装提示")
        self._asr_uninstalled_notice_label.setVisible(False)
        engine_col.addWidget(self._asr_uninstalled_notice_label)

        self._asr_selected_meta_label = QLabel("", body)
        self._asr_selected_meta_label.setObjectName("SettingsAsrMeta")
        self._asr_selected_meta_label.setWordWrap(True)
        engine_col.addWidget(self._asr_selected_meta_label)
        layout.addLayout(engine_col)

        # Default language
        lang_row = QHBoxLayout()
        lang_row.setContentsMargins(0, 4, 0, 4)
        lang_row.setSpacing(16)

        lang_copy = QVBoxLayout()
        lang_copy.setContentsMargins(0, 0, 0, 0)
        lang_copy.setSpacing(2)
        lang_copy.addWidget(self._field_label("默认识别语言", body))
        lang_copy.addWidget(
            self._field_hint("中文视频建议保持 zh，日文声优访谈/电台可选 ja，混合语种可切换为 auto。", body)
        )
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
        vad_col.addWidget(self._field_hint("在转写前过滤静音段与空白杂音，显著降低长视频字幕幻觉与漂移。", body))
        layout.addLayout(vad_col)

        # Optional Qwen3-ForcedAligner word/character-level alignment toggle
        aligner_col = QVBoxLayout()
        aligner_col.setContentsMargins(0, 4, 0, 4)
        aligner_col.setSpacing(4)
        self._asr_forced_aligner_check = _CalmCheckBox(
            "启用 Qwen3-ForcedAligner 字级精准对齐",
            theme=self._theme,
            parent=body,
        )
        self._asr_forced_aligner_check.setObjectName("SettingsCheck")
        self._asr_forced_aligner_check.setMinimumHeight(34)
        self._asr_forced_aligner_check.setAccessibleName("启用 Qwen3-ForcedAligner 字级精准对齐")
        self._asr_forced_aligner_check.setToolTip(
            "使用 Qwen3-ASR-1.7B 且模型中心已安装 Qwen3-ForcedAligner-0.6B 时自动启用字/词级精准对齐；"
            "可用显存低于 7.2 GB 时自动平滑回退至 VAD 分段时间戳"
        )
        aligner_col.addWidget(self._asr_forced_aligner_check)
        aligner_col.addWidget(
            self._field_hint(
                "当使用 Qwen3-ASR-1.7B 且已安装 Qwen3-ForcedAligner-0.6B 时自动启用字级精准时间戳；"
                "若空闲显存 < 7.2 GB，将自动平滑回退至 VAD 分段时间戳以保障稳定运行。",
                body,
            )
        )
        layout.addLayout(aligner_col)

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
    # Category 6: 大模型（LLM）服务
    # ------------------------------------------------------------------

    def _build_llm_page(self) -> QWidget:
        scroll, body, layout = self._create_category_page("llm")
        self._llm_page = LlmSettingsPage(
            paths=self._paths,
            theme=self._theme,
            vault=self._vault,
            gateway_base_url_getter=self._gateway_base_url_getter,
            llm_test_handler=self._llm_test_handler,
            confirm_vault_reset_handler=self._confirm_vault_reset_handler,
            clipboard_writer=self._clipboard_writer,
            privacy_lock=self._privacy_lock,
            parent=body,
        )
        self._llm_page.vault_changed.connect(self.vault_changed.emit)
        self._llm_page.status_feedback.connect(lambda msg, is_err: self._set_feedback(msg, error=is_err))
        layout.addWidget(self._llm_page)
        layout.addStretch(1)
        return scroll

    # ------------------------------------------------------------------
    # Category 7: 运行日志
    # ------------------------------------------------------------------

    def _build_logs_page(self) -> QWidget:
        scroll, body, layout = self._create_category_page("logs")
        layout.setSpacing(10)

        # Top controls row 1: source filter + level filter
        filters_row = QHBoxLayout()
        filters_row.setContentsMargins(0, 0, 0, 0)
        filters_row.setSpacing(10)

        source_track = QFrame(body)
        source_track.setObjectName("SettingsSegmentTrack")
        source_track.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        source_layout = QHBoxLayout(source_track)
        source_layout.setContentsMargins(3, 3, 3, 3)
        source_layout.setSpacing(4)

        self._log_source_group = QButtonGroup(self)
        self._log_source_group.setExclusive(True)
        for src_key, src_label, src_tip in _LOG_SOURCE_OPTIONS:
            btn = _make_btn(
                src_label,
                object_name="SettingsProxyModeBtn",
                accessible_name=f"日志来源：{src_label}",
                tooltip=src_tip,
                parent=source_track,
                checkable=True,
            )
            btn.setMinimumHeight(34)
            btn.clicked.connect(self._make_log_source_handler(src_key))
            self._log_source_group.addButton(btn)
            self._log_source_buttons[src_key] = btn
            source_layout.addWidget(btn)
        self._log_source_buttons["all"].setChecked(True)
        filters_row.addWidget(source_track, 0)

        level_track = QFrame(body)
        level_track.setObjectName("SettingsSegmentTrack")
        level_track.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        level_layout = QHBoxLayout(level_track)
        level_layout.setContentsMargins(3, 3, 3, 3)
        level_layout.setSpacing(4)

        self._log_level_group = QButtonGroup(self)
        self._log_level_group.setExclusive(True)
        for lvl_key, lvl_label, lvl_tip in _LOG_LEVEL_OPTIONS:
            btn = _make_btn(
                lvl_label,
                object_name="SettingsProxyModeBtn",
                accessible_name=f"日志级别：{lvl_label}",
                tooltip=lvl_tip,
                parent=level_track,
                checkable=True,
            )
            btn.setMinimumHeight(34)
            btn.clicked.connect(self._make_log_level_handler(lvl_key))
            self._log_level_group.addButton(btn)
            self._log_level_buttons[lvl_key] = btn
            level_layout.addWidget(btn)
        self._log_level_buttons["all"].setChecked(True)
        filters_row.addWidget(level_track, 0)
        filters_row.addStretch(1)
        layout.addLayout(filters_row)

        # Borderless search input
        self._logs_search_input = QLineEdit(body)
        self._logs_search_input.setObjectName("SettingsInput")
        self._logs_search_input.setMinimumHeight(36)
        self._logs_search_input.setPlaceholderText("筛选日志关键词...")
        self._logs_search_input.setAccessibleName("筛选日志关键词")
        self._logs_search_input.setToolTip("按关键词不区分大小写实时筛选当前日志条目")
        self._logs_search_input.textChanged.connect(self._on_logs_query_changed)
        layout.addWidget(self._logs_search_input)

        # Read-only monospace log viewer
        self._logs_viewer = QPlainTextEdit(body)
        self._logs_viewer.setObjectName("SettingsLogViewer")
        self._logs_viewer.setReadOnly(True)
        self._logs_viewer.setLineWrapMode(QPlainTextEdit.LineWrapMode.WidgetWidth)
        self._logs_viewer.setMinimumHeight(340)
        self._logs_viewer.setPlaceholderText("暂无匹配的运行日志（尚未生成日志文件或已被当前筛选条件过滤）")
        self._logs_viewer.setAccessibleName("运行日志只读视图")
        layout.addWidget(self._logs_viewer, 1)

        # Quiet action bar
        action_row = QHBoxLayout()
        action_row.setContentsMargins(0, 2, 0, 0)
        action_row.setSpacing(8)

        self._logs_refresh_btn = _make_btn(
            "刷新",
            object_name="SettingsTonalBtn",
            accessible_name="刷新运行日志",
            tooltip="立即重新读取最新的 gateway.log 与 app.log 内容",
            parent=body,
        )
        self._logs_refresh_btn.clicked.connect(self.refresh_logs)
        action_row.addWidget(self._logs_refresh_btn)

        self._logs_auto_refresh_check = _CalmCheckBox("自动刷新", theme=self._theme, parent=body)
        self._logs_auto_refresh_check.setObjectName("SettingsCheck")
        self._logs_auto_refresh_check.setMinimumSize(96, 34)
        self._logs_auto_refresh_check.setChecked(True)
        self._logs_auto_refresh_check.setAccessibleName("自动刷新运行日志")
        self._logs_auto_refresh_check.setToolTip("仅在停留在运行日志页面时每 2 秒自动读取最新日志")
        self._logs_auto_refresh_check.toggled.connect(self._on_logs_auto_refresh_toggled)
        action_row.addWidget(self._logs_auto_refresh_check)

        action_row.addStretch(1)

        self._logs_copy_btn = _make_btn(
            "复制日志",
            object_name="SettingsGhostBtn",
            accessible_name="复制当前显示的运行日志",
            tooltip="将当前筛选后的日志内容复制到系统剪贴板",
            parent=body,
        )
        self._logs_copy_btn.clicked.connect(self.copy_logs)
        action_row.addWidget(self._logs_copy_btn)

        self._logs_open_dir_btn = _make_btn(
            "打开日志目录",
            object_name="SettingsGhostBtn",
            accessible_name="打开运行日志目录",
            tooltip="在系统文件管理器中打开当前通道的 logs 目录",
            parent=body,
        )
        self._logs_open_dir_btn.clicked.connect(lambda _checked=False: self._open_directory(self._paths.logs))
        action_row.addWidget(self._logs_open_dir_btn)

        self._logs_clear_btn = _make_btn(
            "清空日志视图",
            object_name="SettingsGhostBtn",
            accessible_name="清空当前日志显示视图",
            tooltip="仅清空当前界面显示内容，不删除磁盘日志文件；点击「刷新」可重新载入",
            parent=body,
        )
        self._logs_clear_btn.clicked.connect(self.clear_log_view)
        action_row.addWidget(self._logs_clear_btn)
        layout.addLayout(action_row)

        self._logs_status_label = QLabel("", body)
        self._logs_status_label.setObjectName("SettingsFieldHint")
        self._logs_status_label.setWordWrap(True)
        self._logs_status_label.setAccessibleName("运行日志状态摘要")
        layout.addWidget(self._logs_status_label)

        return scroll

    # ------------------------------------------------------------------
    # Category 7: 关于与许可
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
            "自有源码与文档采用 MIT License（Copyright (c) 2026 WIELD）。\n"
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
    # Properties & Accessors (Backward-Compatible + Network/ASR API)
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
    def privacy_lock(self) -> bool:
        return self._privacy_lock

    @property
    def privacy_banner(self) -> QFrame:
        return self._privacy_banner

    @property
    def privacy_banner_pill(self) -> QLabel:
        return self._privacy_banner_pill

    @property
    def privacy_banner_body(self) -> QLabel:
        return self._privacy_banner_body

    @property
    def proxy_mode(self) -> ProxyMode:
        return self._selected_proxy_mode

    def proxy_mode_button(self, mode: ProxyMode) -> QPushButton:
        return self._proxy_mode_buttons[mode]

    @property
    def system_proxy_field(self) -> QLineEdit:
        return self._system_proxy_field

    @property
    def system_proxy_hint(self) -> QLabel:
        return self._system_proxy_hint

    @property
    def redetect_proxy_button(self) -> QPushButton:
        return self._redetect_proxy_btn

    @property
    def proxy_url_input(self) -> QLineEdit:
        return self._proxy_url_input

    @property
    def proxy_url_error_label(self) -> QLabel:
        return self._proxy_url_error_label

    @property
    def no_proxy_input(self) -> QLineEdit:
        return self._no_proxy_input

    @property
    def connectivity_target_label(self) -> QLabel:
        return self._connectivity_target_label

    @property
    def test_connectivity_button(self) -> QPushButton:
        return self._test_connectivity_btn

    @property
    def connectivity_result_label(self) -> QLabel:
        return self._connectivity_result_label

    @property
    def asr_engine_combo(self) -> QComboBox:
        return self._asr_engine_combo

    @property
    def asr_model_combo(self) -> QComboBox:
        return self._asr_engine_combo

    @property
    def asr_selected_meta_label(self) -> QLabel:
        return self._asr_selected_meta_label

    @property
    def asr_uninstalled_notice_label(self) -> QLabel:
        return self._asr_uninstalled_notice_label

    @property
    def asr_goto_hub_button(self) -> QPushButton:
        return self._asr_goto_hub_btn

    @property
    def logs_viewer(self) -> QPlainTextEdit:
        return self._logs_viewer

    @property
    def logs_search_input(self) -> QLineEdit:
        return self._logs_search_input

    @property
    def logs_refresh_button(self) -> QPushButton:
        return self._logs_refresh_btn

    @property
    def logs_auto_refresh_checkbox(self) -> QCheckBox:
        return self._logs_auto_refresh_check

    @property
    def logs_copy_button(self) -> QPushButton:
        return self._logs_copy_btn

    @property
    def logs_open_dir_button(self) -> QPushButton:
        return self._logs_open_dir_btn

    @property
    def logs_clear_button(self) -> QPushButton:
        return self._logs_clear_btn

    @property
    def logs_status_label(self) -> QLabel:
        return self._logs_status_label

    @property
    def logs_refresh_timer(self) -> QTimer:
        return self._logs_refresh_timer

    @property
    def log_source(self) -> LogSource:
        return self._log_source

    @property
    def log_level(self) -> LogLevelFilter:
        return self._log_level

    def log_source_button(self, source: LogSource) -> QPushButton:
        return self._log_source_buttons[source]

    def log_level_button(self, level: LogLevelFilter) -> QPushButton:
        return self._log_level_buttons[level]

    def asr_model_options(self) -> tuple[AsrModelOption, ...]:
        return self._asr_options

    def select_asr_model(self, model_id: str) -> bool:
        idx = self._asr_engine_combo.findData(model_id.strip(), ASR_MODEL_ID_ROLE)
        if idx < 0:
            return False
        self._asr_engine_combo.setCurrentIndex(idx)
        return True

    def selected_asr_model_id(self) -> str:
        raw = self._asr_engine_combo.currentData(ASR_MODEL_ID_ROLE)
        return str(raw).strip() if isinstance(raw, str) else ""

    def selected_asr_engine(self) -> AsrEngineName:
        raw = self._asr_engine_combo.currentData(ASR_ENGINE_ROLE)
        if isinstance(raw, str):
            parsed = parse_asr_engine(raw)
            if parsed is not None:
                return parsed
        return "sensevoice"

    @property
    def asr_language_combo(self) -> QComboBox:
        return self._asr_language_combo

    @property
    def asr_vad_checkbox(self) -> QCheckBox:
        return self._asr_vad_check

    @property
    def asr_forced_aligner_checkbox(self) -> QCheckBox:
        return self._asr_forced_aligner_check

    @property
    def asr_threads_spinbox(self) -> QSpinBox:
        return self._asr_threads_spin

    @property
    def llm_page(self) -> LlmSettingsPage:
        return self._llm_page

    def set_gateway_base_url(self, base_url: str) -> None:
        """Update the live L1 gateway base URL used by LLM connection testing."""
        self._llm_page.set_gateway_base_url(base_url)

    @property
    def reset_button(self) -> QPushButton:
        return self._reset_btn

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
    def workspace_db_field(self) -> QLineEdit:
        return self._workspace_db_field

    @property
    def manage_subtitle_cache_button(self) -> QPushButton:
        return self._manage_subtitle_cache_btn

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
        self._footer_bar.setVisible(valid not in {"logs", "about"})
        if valid == "network":
            self._refresh_connectivity_target_hint()
        elif valid == "llm":
            self._llm_page.refresh_vault_state()
            self._llm_page.refresh_gateway_base_url()
        elif valid == "logs":
            self.refresh_logs()
        self._sync_logs_timer()
        if changed:
            self.category_changed.emit(valid)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._sync_logs_timer()

    def hideEvent(self, event: QHideEvent) -> None:
        if self._logs_refresh_timer.isActive():
            self._logs_refresh_timer.stop()
        super().hideEvent(event)

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._logs_refresh_timer.isActive():
            self._logs_refresh_timer.stop()
        super().closeEvent(event)

    # ------------------------------------------------------------------
    # In-App Log Viewer Helpers (`设置 → 运行日志`)
    # ------------------------------------------------------------------

    def _sync_logs_timer(self) -> None:
        should_run = self.isVisible() and self._current_category == "logs" and self._logs_auto_refresh_check.isChecked()
        if should_run:
            if not self._logs_refresh_timer.isActive():
                self._logs_refresh_timer.start()
        elif self._logs_refresh_timer.isActive():
            self._logs_refresh_timer.stop()

    def _make_log_source_handler(self, source: LogSource) -> Callable[[bool], None]:
        def _handle(_checked: bool = False) -> None:
            self.set_log_source(source)

        return _handle

    def _make_log_level_handler(self, level: LogLevelFilter) -> Callable[[bool], None]:
        def _handle(_checked: bool = False) -> None:
            self.set_log_level(level)

        return _handle

    def set_log_source(self, source: LogSource) -> None:
        self._log_source = source
        for key, btn in self._log_source_buttons.items():
            btn.blockSignals(True)
            btn.setChecked(key == source)
            btn.blockSignals(False)
            btn.update()
        self.refresh_logs()

    def set_log_level(self, level: LogLevelFilter) -> None:
        self._log_level = level
        for key, btn in self._log_level_buttons.items():
            btn.blockSignals(True)
            btn.setChecked(key == level)
            btn.blockSignals(False)
            btn.update()
        self.refresh_logs()

    def _on_logs_query_changed(self, _text: str) -> None:
        self.refresh_logs()

    def _on_logs_auto_refresh_toggled(self, _checked: bool) -> None:
        self._sync_logs_timer()

    def refresh_logs(self) -> list[str]:
        """Reload recent lines from `gateway.log` and/or `app.log` and auto-scroll to latest."""
        lines = read_recent_logs(
            self._paths.logs,
            source=self._log_source,
            level=self._log_level,
            query=self._logs_search_input.text(),
            max_lines=500,
        )
        new_text = "\n".join(lines)
        if self._logs_viewer.toPlainText() != new_text:
            self._logs_viewer.setPlainText(new_text)
        scrollbar = self._logs_viewer.verticalScrollBar()
        if scrollbar is not None:
            scrollbar.setValue(scrollbar.maximum())
        self._logs_status_label.setText(f"共显示 {len(lines)} 行 · 日志目录：{self._paths.logs}")
        return lines

    def copy_logs(self) -> str:
        """Copy currently displayed log lines to clipboard (guarded cleanly in quiet test mode)."""
        text = self._logs_viewer.toPlainText()
        if self._clipboard_writer is not None:
            self._clipboard_writer(text)
        elif os.environ.get("WIELD_QUIET", "").strip() != "1":
            clipboard = QGuiApplication.clipboard()
            if clipboard is not None:
                clipboard.setText(text)
        line_count = len(text.splitlines()) if text else 0
        self._logs_status_label.setText(f"已复制 {line_count} 行日志到剪贴板 · 日志目录：{self._paths.logs}")
        return text

    def clear_log_view(self) -> None:
        """Clear the in-app log display without removing on-disk log files."""
        self._logs_viewer.clear()
        self._logs_status_label.setText(
            f"已清空日志视图（磁盘日志文件未删除，点击「刷新」可重新载入） · {self._paths.logs}"
        )

    # ------------------------------------------------------------------
    # Network & Privacy Lock Helpers
    # ------------------------------------------------------------------

    def set_privacy_lock(self, enabled: bool) -> None:
        """Update live Offline Privacy Lock status shown on the Network & Proxy banner and LLM page."""
        self._privacy_lock = bool(enabled)
        self._refresh_privacy_banner()
        self._llm_page.set_privacy_lock(self._privacy_lock)

    def _refresh_privacy_banner(self) -> None:
        locked = self._privacy_lock
        lock_prop = "true" if locked else "false"
        self._privacy_banner.setProperty("privacyLock", lock_prop)
        self._privacy_banner_title.setProperty("privacyLock", lock_prop)
        self._privacy_banner_pill.setProperty("privacyLock", lock_prop)

        if locked:
            self._privacy_banner_pill.setText("纯离线隐私锁：已开启")
            self._privacy_banner_body.setText(
                "全局「纯离线隐私锁」当前已激活：代理配置已被覆盖，所有非回环外网请求均在传输层物理阻断"
                "（0 字节外发）；L0 ↔ L1 本地回环通信（127.0.0.1 / ::1 / localhost，trust_env=False）保持直连可用。"
            )
        else:
            self._privacy_banner_pill.setText("纯离线隐私锁：未开启")
            self._privacy_banner_body.setText(
                "L0 ↔ L1 本地回环通信（127.0.0.1 / ::1 / localhost）始终强制直连（trust_env=False），"
                "绝不经过任何代理。开启全局「纯离线隐私锁」后，将立即覆盖代理配置"
                "并物理阻断一切非回环外网请求（0 字节外发）。"
            )

        repolish_widget(self._privacy_banner)
        repolish_widget(self._privacy_banner_title)
        repolish_widget(self._privacy_banner_pill)

    def _make_proxy_mode_handler(self, mode: ProxyMode) -> Callable[[bool], None]:
        def _handle(_checked: bool = False) -> None:
            self.set_proxy_mode(mode)

        return _handle

    def set_proxy_mode(self, mode: ProxyMode) -> None:
        """Select a proxy mode in the form and toggle manual proxy URL availability."""
        valid_mode = parse_proxy_mode(mode)
        self._selected_proxy_mode = valid_mode
        for key, btn in self._proxy_mode_buttons.items():
            btn.blockSignals(True)
            btn.setChecked(key == valid_mode)
            btn.blockSignals(False)
            btn.update()
        self._proxy_url_input.setEnabled(valid_mode == "custom")
        self._validate_proxy_url_live(show_empty_error=False)

    def refresh_system_proxy(self) -> SystemProxyInfo:
        """Probe OS/environment proxy settings and render the redacted read-only summary."""
        info = self._system_proxy_detector()
        self._system_proxy_field.setText(info.summary or "Direct (no system proxy detected)")
        self._system_proxy_field.setCursorPosition(0)
        if info.enabled:
            self._system_proxy_hint.setText(
                "已探测到系统/环境代理（内嵌凭据已自动脱敏）；仅在「跟随系统代理」模式下生效。"
            )
        else:
            self._system_proxy_hint.setText("未检测到系统代理；「跟随系统代理」模式下将按直连方式请求目标地址。")
        return info

    def _on_redetect_system_proxy(self) -> None:
        self.refresh_system_proxy()

    def _on_proxy_url_text_changed(self, _text: str) -> None:
        self._validate_proxy_url_live(show_empty_error=False)

    def _validate_proxy_url_live(self, *, show_empty_error: bool) -> str | None:
        raw = self._proxy_url_input.text()
        required = show_empty_error and self._selected_proxy_mode == "custom"
        _, err = validate_proxy_url_input(raw, required=required)
        if err is not None:
            self._proxy_url_error_label.setText(err)
            self._proxy_url_error_label.setVisible(True)
        else:
            self._proxy_url_error_label.setText("")
            self._proxy_url_error_label.setVisible(False)
        return err

    def _refresh_connectivity_target_hint(self, *_args: object) -> None:
        raw = self._hf_endpoint_input.text().strip().rstrip("/")
        target = raw if raw else OFFICIAL_HUGGINGFACE_BASE
        self._connectivity_target_label.setText(f"使用当前表单中的代理草稿配置与离线隐私锁状态测试目标端点：{target}")

    def _set_connectivity_result(self, message: str, *, tone: str) -> None:
        self._connectivity_result_label.setText(message)
        self._connectivity_result_label.setProperty("tone", tone)
        repolish_widget(self._connectivity_result_label)

    def _on_test_connectivity_clicked(self) -> None:
        self.start_connectivity_test()

    def start_connectivity_test(self) -> bool:
        """Run a background connectivity probe using live draft form values; returns False on invalid input."""
        if self._connectivity_busy:
            return False

        proxy_mode = self._selected_proxy_mode
        proxy_err = self._validate_proxy_url_live(show_empty_error=(proxy_mode == "custom"))
        if proxy_err is not None:
            self._set_connectivity_result(f"连接失败：{proxy_err}", tone="err")
            return False

        raw_hf = self._hf_endpoint_input.text()
        try:
            target_url = resolve_connectivity_probe_url(raw_hf)
        except ValueError as exc:
            self._set_connectivity_result(f"连接失败：自定义 HF_ENDPOINT 无效（{exc}）", tone="err")
            return False

        draft_url = self._proxy_url_input.text().strip()
        draft_no_proxy = self._no_proxy_input.text().strip()
        try:
            draft_network = NetworkConfig(
                proxy_mode=proxy_mode,
                proxy_url=draft_url,
                no_proxy=draft_no_proxy,
            )
        except ValueError as exc:
            self._set_connectivity_result(f"连接失败：{exc}", tone="err")
            return False

        draft_privacy_lock = bool(self._privacy_lock)
        self._connectivity_req_id += 1
        req_id = self._connectivity_req_id
        self._connectivity_busy = True
        self._test_connectivity_btn.setEnabled(False)
        self._set_connectivity_result("正在测试连通性...", tone="busy")

        tester = self._connectivity_tester
        transport = self._connectivity_transport

        def _worker() -> None:
            started = time.monotonic()
            ok = False
            elapsed_ms = 0
            detail = ""
            blocked = False
            try:
                if tester is not None:
                    ok, _status, detail = tester(target_url, draft_network, draft_privacy_lock)
                else:
                    ok, _status, detail = test_endpoint_connectivity(
                        target_url,
                        network_cfg=draft_network,
                        privacy_lock=draft_privacy_lock,
                        timeout_sec=5.0,
                        transport=transport,
                    )
                match = _ELAPSED_MS_RE.search(detail)
                if match is not None:
                    elapsed_ms = int(match.group(1))
                else:
                    elapsed_ms = max(0, int(round((time.monotonic() - started) * 1000.0)))
            except OfflinePrivacyBlockedError:
                ok = False
                blocked = True
                elapsed_ms = 0
                detail = _PRIVACY_BLOCKED_MSG_ZH
            except Exception as exc:
                ok = False
                elapsed_ms = max(0, int(round((time.monotonic() - started) * 1000.0)))
                detail = str(exc) or exc.__class__.__name__

            if shiboken6.isValid(self):
                self._connectivity_probe_finished.emit(req_id, ok, elapsed_ms, detail, blocked)

        threading.Thread(
            target=_worker,
            name=f"wield-connectivity-probe-{req_id}",
            daemon=True,
        ).start()
        return True

    def _on_connectivity_probe_finished(
        self,
        req_id: int,
        ok: bool,
        elapsed_ms: int,
        detail: str,
        blocked: bool,
    ) -> None:
        if req_id != self._connectivity_req_id:
            return
        self._connectivity_busy = False
        self._test_connectivity_btn.setEnabled(True)
        if blocked:
            self._set_connectivity_result(_PRIVACY_BLOCKED_MSG_ZH, tone="lock")
        elif ok:
            self._set_connectivity_result(f"连通正常 · {elapsed_ms} ms", tone="ok")
        else:
            self._set_connectivity_result(f"连接失败：{detail}", tone="err")

    # ------------------------------------------------------------------
    # Dynamic ASR Model Selector Helpers (Installed Models Only)
    # ------------------------------------------------------------------

    def _rebuild_asr_model_combo(self, config: WieldConfig) -> None:
        options = list_installed_asr_model_options(self._paths, config)
        self._asr_options = options

        self._asr_engine_combo.blockSignals(True)
        self._asr_engine_combo.clear()

        if not options:
            self._asr_engine_combo.addItem(_EMPTY_ASR_PLACEHOLDER_ZH, "")
            self._asr_engine_combo.setItemData(0, "", ASR_ENGINE_ROLE)
            self._asr_engine_combo.setCurrentIndex(0)
            self._asr_engine_combo.setEnabled(False)
            self._asr_engine_combo.blockSignals(False)
            self._asr_goto_hub_btn.setVisible(True)
            self._asr_uninstalled_notice_label.setText("")
            self._asr_uninstalled_notice_label.setVisible(False)
            self._refresh_asr_selected_meta()
            return

        self._asr_engine_combo.setEnabled(True)
        self._asr_goto_hub_btn.setVisible(False)
        for opt in options:
            idx = self._asr_engine_combo.count()
            self._asr_engine_combo.addItem(opt.label, opt.model_id)
            self._asr_engine_combo.setItemData(idx, opt.engine, ASR_ENGINE_ROLE)
            tip = f"模型 ID：{opt.model_id} · 引擎：{opt.engine}"
            if opt.hf_repo_id:
                tip = f"{tip} · HF：{opt.hf_repo_id}"
            self._asr_engine_combo.setItemData(idx, tip, Qt.ItemDataRole.ToolTipRole)

        saved_model_id = config.asr.default_model_id.strip()
        target_idx = self._asr_engine_combo.findData(saved_model_id, ASR_MODEL_ID_ROLE) if saved_model_id else -1
        if target_idx >= 0:
            self._asr_engine_combo.setCurrentIndex(target_idx)
            self._asr_uninstalled_notice_label.setText("")
            self._asr_uninstalled_notice_label.setVisible(False)
        else:
            self._asr_engine_combo.setCurrentIndex(0)
            self._asr_uninstalled_notice_label.setText(_UNINSTALLED_ASR_WARNING_ZH)
            self._asr_uninstalled_notice_label.setVisible(True)

        self._asr_engine_combo.blockSignals(False)
        self._refresh_asr_selected_meta()

    def _on_asr_model_combo_changed(self, _index: int) -> None:
        self._refresh_asr_selected_meta()

    def _refresh_asr_selected_meta(self) -> None:
        if not self._asr_options:
            self._asr_selected_meta_label.setText("未检测到本地已下载的 ASR 模型权重，请先前往「模型与组件中心」下载。")
            return
        idx = self._asr_engine_combo.currentIndex()
        if 0 <= idx < len(self._asr_options):
            opt = self._asr_options[idx]
            origin = "自定义 HF" if opt.is_custom else "官方精选"
            env_hint = "  ·  隔离 PyTorch CUDA 环境" if opt.engine in {"qwen3_asr_torch", "whisper_torch"} else ""
            self._asr_selected_meta_label.setText(
                f"当前选定：引擎 {opt.engine}  ·  模型 ID {opt.model_id}  ·  {origin}{env_hint}"
            )
        else:
            self._asr_selected_meta_label.setText("")

    # ------------------------------------------------------------------
    # Data Binding & Actions
    # ------------------------------------------------------------------

    def load_from_config(self, config: WieldConfig) -> None:
        """Populate every form widget from `config` without emitting spurious change signals."""
        self._config = config.model_copy(deep=True)
        self._privacy_lock = bool(config.privacy_lock)
        self._refresh_privacy_banner()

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
        self._workspace_db_field.setText(str(self._paths.workspace / "workspace.db"))
        self._workspace_db_field.setCursorPosition(0)

        self._models_dir_input.setText(config.models_dir)
        self._hf_endpoint_input.setText(config.custom_hf_endpoint)
        self._ffmpeg_input.setText(config.tool_paths.get("ffmpeg", ""))
        self._mpv_input.setText(config.tool_paths.get("mpv", ""))

        # Network & proxy fields
        self._proxy_url_input.blockSignals(True)
        self._proxy_url_input.setText(config.network.proxy_url)
        self._proxy_url_input.blockSignals(False)
        self._no_proxy_input.setText(config.network.no_proxy)
        self.set_proxy_mode(config.network.proxy_mode)
        self._refresh_connectivity_target_hint()

        # Dynamic ASR model selector + parameters
        self._rebuild_asr_model_combo(config)
        self._asr_language_combo.setCurrentText(config.asr.language)
        self._asr_vad_check.setChecked(bool(config.asr.vad_enabled))
        self._asr_forced_aligner_check.setChecked(bool(config.asr.use_forced_aligner))
        self._asr_threads_spin.setValue(int(config.asr.num_threads))
        self._llm_page.load_from_config(config)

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
        """Validate and atomically persist directory, network proxy, download source, and ASR defaults."""
        proxy_mode = self._selected_proxy_mode
        proxy_err = self._validate_proxy_url_live(show_empty_error=(proxy_mode == "custom"))
        if proxy_err is not None:
            self._set_feedback(f"配置校验失败：{proxy_err}", error=True)
            return False

        selected_model_id = self.selected_asr_model_id()
        selected_engine = self.selected_asr_engine()
        has_installed_asr = bool(self._asr_options) and bool(selected_model_id)
        follow_accent = (
            self._follow_accent_check.isChecked() if config_supports_follow_system_accent(self._config) else None
        )

        llm_config, llm_err = self._llm_page.validate_and_build_config()
        if llm_err is not None or llm_config is None:
            self._set_feedback(f"配置校验失败：{llm_err or 'LLM 配置无效'}", error=True)
            return False

        gateway_config = self._llm_page.validate_and_build_gateway_config(
            valid_provider_ids={entry.provider_id for entry in llm_config.providers},
        )

        # Validate non-secret config fields before committing secrets or touching `config.toml` so
        # a validation failure (e.g., invalid `custom_hf_endpoint`) leaves both vault & disk clean.
        cleaned_hf = self._hf_endpoint_input.text().strip().rstrip("/")
        if cleaned_hf:
            try:
                validate_http_url(cleaned_hf)
            except ValueError as exc:
                self._set_feedback(f"配置校验失败：{exc}", error=True)
                return False

        try:
            llm_config = self._llm_page.commit_pending_secrets(llm_config)
        except VaultError as exc:
            self._set_feedback(f"密钥保存失败：{redact_secrets_in_text(str(exc))}", error=True)
            return False

        try:
            updated = apply_settings_update(
                self._config_manager,
                follow_system_accent=follow_accent,
                models_dir=self._models_dir_input.text(),
                custom_hf_endpoint=self._hf_endpoint_input.text(),
                ffmpeg_path=self._ffmpeg_input.text(),
                mpv_path=self._mpv_input.text(),
                network_proxy_mode=proxy_mode,
                network_proxy_url=self._proxy_url_input.text(),
                network_no_proxy=self._no_proxy_input.text(),
                asr_engine=selected_engine if has_installed_asr else None,
                asr_model_id=selected_model_id if has_installed_asr else None,
                asr_language=self._asr_language_combo.currentText(),
                asr_vad_enabled=self._asr_vad_check.isChecked(),
                asr_use_forced_aligner=self._asr_forced_aligner_check.isChecked(),
                asr_num_threads=self._asr_threads_spin.value(),
                llm_config=llm_config,
                gateway_config=gateway_config,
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
    "ASR_ENGINE_ROLE",
    "ASR_MODEL_ID_ROLE",
    "ClipboardWriter",
    "ConnectivityTester",
    "DirPicker",
    "DirectoryOpener",
    "FilePicker",
    "SettingsCenterPanel",
    "SystemProxyDetector",
    "ThemeSwitchCallback",
]
