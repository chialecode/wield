"""LLM Service & Encrypted Credential Settings Page (`settings_center`, `dock_only`).

Provides 100% pure `PySide6-Essentials` Qt Widgets (zero WebView, zero `#RRGGBB` hex literals,
zero `ctypes`/`winreg`, zero cross-tool imports) for:
- Unified OpenAI-compatible (cloud & local loopback) provider profile CRUD
- Blank-on-load password API Key management persisted strictly in `SecretVault` (`vault.enc`)
- Optional Bangumi Personal Access Token management under `BANGUMI_TOKEN_SECRET_ID`
- Non-blocking L1 `POST /internal/llm/test` connection testing & model discovery
- Default bilingual subtitle translation preferences (`[llm]` in `config.toml`)
- Explicit user-confirmed recovery banner on `VaultCorruptedError` / `VaultKeyMissingError`
"""

from __future__ import annotations

from collections.abc import Callable
import contextlib
from dataclasses import dataclass
import json
import os
from pathlib import Path
import threading
import time
from urllib.parse import urlsplit

import httpx
from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPaintEvent, QPen
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)
import shiboken6

from wield.core.config import (
    GatewayApiConfig,
    LlmConfig,
    LlmPromptStyle,
    LlmProviderEntry,
    LlmProviderKind,
    SubtitleTranslationMode,
    WieldConfig,
    config_path_for,
    update_config,
)
from wield.core.paths import WieldPaths
from wield.core.vault import SecretVault, create_default_vault
from wield.sdk.gateway_types import (
    DEFAULT_GATEWAY_HOST,
    DEFAULT_GATEWAY_PORT,
    GATEWAY_LLM_TEST_PATH,
    GatewayDiscovery,
)
from wield.sdk.llm_types import (
    LlmTestRequest,
    LlmTestResponse,
    is_loopback_host,
)
from wield.sdk.vault_types import (
    BANGUMI_TOKEN_SECRET_ID,
    GATEWAY_API_KEY_SECRET_ID,
    SecretEntryMeta,
    VaultCorruptedError,
    VaultError,
    VaultKeyMissingError,
    VaultUnavailableError,
    redact_secrets_in_text,
)
from wield.tools.settings_center import (
    LLM_PROMPT_STYLE_OPTIONS,
    LLM_PROVIDER_PRESETS,
    LLM_TRANSLATION_MODE_OPTIONS,
    LlmProviderPreset,
    create_provider_from_preset,
    make_llm_secret_id,
    validate_llm_base_url_input,
)
from wield.tools.settings_center.gateway_api_section import ClipboardWriter, GatewayApiSectionWidget
from wield.ui_kit.theme import WieldTheme
from wield.ui_kit.tokens import MONO_FONT_FAMILY
from wield.ui_kit.widgets import repolish_widget

LlmTestHandler = Callable[[LlmTestRequest], LlmTestResponse]
VaultResetConfirmer = Callable[[str, str], bool]

_OFFLINE_LLM_BLOCKED_ZH = (
    "纯离线隐私锁已开启，已 0 字节拦截外部地址连接测试；本机回环（127.0.0.1）服务仍可离线直连使用。"
)
_KEY_UNCONFIGURED_PLACEHOLDER_ZH = "本机无鉴权服务可留空；需要鉴权的服务请填写 API Key（仅加密写入 vault.enc）"
_BANGUMI_UNCONFIGURED_PLACEHOLDER_ZH = "可选：输入 Bangumi Personal Access Token 以提升 API 配额（留空也可正常提取）"


@dataclass
class _DraftProvider:
    """Mutable draft representation of an LLM provider while being edited in the Settings UI."""

    provider_id: str
    display_name: str
    kind: LlmProviderKind
    base_url: str
    model: str
    secret_id: str
    enabled: bool
    timeout_sec: float
    temperature: float

    @classmethod
    def from_entry(cls, entry: LlmProviderEntry) -> _DraftProvider:
        return cls(
            provider_id=entry.provider_id,
            display_name=entry.display_name,
            kind=entry.kind,
            base_url=entry.base_url,
            model=entry.model,
            secret_id=entry.secret_id,
            enabled=bool(entry.enabled),
            timeout_sec=float(entry.timeout_sec),
            temperature=float(entry.temperature),
        )


def _discover_gateway_url(paths: WieldPaths) -> str:
    discovery_file = paths.run / "gateway.json"
    if discovery_file.is_file():
        try:
            raw = json.loads(discovery_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return GatewayDiscovery.from_dict(raw).base_url
        except (OSError, ValueError):
            pass
    return f"http://{DEFAULT_GATEWAY_HOST}:{DEFAULT_GATEWAY_PORT}"


def _format_vault_error_zh(exc: BaseException) -> str:
    if isinstance(exc, VaultKeyMissingError):
        return (
            "检测到本地加密密钥库（vault.enc），但系统密钥环中未找到对应的主密钥。"
            "为防止误删原有密钥，系统不会静默覆盖；如无法恢复旧主密钥，请手动点击「备份并重置密钥库」。"
        )
    if isinstance(exc, VaultCorruptedError):
        return (
            "本地加密密钥库（vault.enc）校验失败或文件已损坏（AES-256-GCM 认证未通过）。"
            "系统不会静默覆盖原文件，请手动点击「备份并重置密钥库」以备份损坏文件并重新初始化。"
        )
    if isinstance(exc, VaultUnavailableError):
        return f"本地密钥存储后端暂不可用：{redact_secrets_in_text(str(exc))}"
    return f"本地密钥库读取异常：{redact_secrets_in_text(str(exc))}"


def _is_draft_loopback(base_url: str) -> bool:
    """Return True iff `base_url` parses to a strict loopback host (derived purely from URL)."""
    cleaned = base_url.strip()
    if not cleaned:
        return False
    try:
        host = urlsplit(cleaned).hostname or ""
    except ValueError:
        return False
    return is_loopback_host(host)


def _make_llm_btn(
    text: str,
    *,
    object_name: str,
    accessible_name: str,
    tooltip: str,
    parent: QWidget,
) -> QPushButton:
    btn = QPushButton(text, parent)
    btn.setObjectName(object_name)
    btn.setMinimumSize(32, 34)
    btn.setCursor(Qt.CursorShape.PointingHandCursor)
    btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
    btn.setAccessibleName(accessible_name)
    btn.setAccessibleDescription(tooltip)
    btn.setToolTip(tooltip)
    return btn


class _LlmComboBox(QComboBox):
    """Borderless `QComboBox` painting a theme-tinted chevron matching `SettingsCenterPanel`."""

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


class _LlmSpinBox(QSpinBox):
    """Borderless `QSpinBox` painting crisp theme-tinted up/down chevrons."""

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


class _LlmDoubleSpinBox(QDoubleSpinBox):
    """Borderless `QDoubleSpinBox` painting crisp theme-tinted up/down chevrons."""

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


class _LlmCheckBox(QCheckBox):
    """`QCheckBox` painting a clean rounded indicator strictly from `WieldTheme` tokens."""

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


def _compile_standalone_llm_qss(theme: WieldTheme) -> str:
    """Compile lightweight token-only QSS when `LlmSettingsPage` is hosted standalone in tests."""
    t = theme.tokens
    hc_border = f"1px solid {t.border_hairline}" if theme.high_contrast else "none"
    return f"""
QWidget#SettingsLlmPage {{
    background: transparent;
}}
QFrame#SettingsVaultErrorBanner {{
    background-color: {t.status_err_hover_bg};
    border: 1px solid {t.status_err};
    border-radius: 10px;
}}
QLabel#SettingsVaultErrorTitle {{
    font-size: 13px;
    font-weight: 600;
    color: {t.status_err};
    background: transparent;
}}
QLabel#SettingsVaultErrorBody {{
    font-size: 12px;
    color: {t.text_primary};
    background: transparent;
}}
QListWidget#SettingsLlmProviderList {{
    background-color: {t.surface_subtle};
    color: {t.text_primary};
    border: {hc_border};
    border-radius: 10px;
    padding: 4px;
    outline: none;
    font-size: 13px;
}}
QListWidget#SettingsLlmProviderList::item {{
    padding: 7px 10px;
    border-radius: 7px;
}}
QListWidget#SettingsLlmProviderList::item:hover {{
    background-color: {t.surface_hover};
}}
QListWidget#SettingsLlmProviderList::item:selected {{
    background-color: {t.surface_selected};
    color: {t.text_primary};
    font-weight: 600;
}}
QDoubleSpinBox#SettingsDoubleSpin {{
    background-color: {t.surface_subtle};
    color: {t.text_primary};
    border: 1px solid transparent;
    border-radius: 8px;
    padding: 6px 26px 6px 10px;
    font-size: 13px;
}}
QDoubleSpinBox#SettingsDoubleSpin:hover {{
    background-color: {t.surface_hover};
}}
QDoubleSpinBox#SettingsDoubleSpin:focus {{
    background-color: {t.surface_elevated};
    border: 2px solid {t.accent_primary};
    padding: 5px 25px 5px 9px;
}}
QDoubleSpinBox#SettingsDoubleSpin::up-button,
QDoubleSpinBox#SettingsDoubleSpin::down-button {{
    subcontrol-origin: border;
    width: 24px;
    border: none;
    background: transparent;
}}
QDoubleSpinBox#SettingsDoubleSpin::up-button {{
    subcontrol-position: top right;
}}
QDoubleSpinBox#SettingsDoubleSpin::down-button {{
    subcontrol-position: bottom right;
}}
QDoubleSpinBox#SettingsDoubleSpin::up-arrow,
QDoubleSpinBox#SettingsDoubleSpin::down-arrow {{
    image: none;
    width: 0px;
    height: 0px;
}}
QPushButton#SettingsDangerBtn {{
    background-color: {t.status_err_hover_bg};
    color: {t.status_err};
    border: 1px solid {t.status_err};
    border-radius: 8px;
    padding: 6px 14px;
    font-size: 12px;
    font-weight: 600;
}}
QPushButton#SettingsDangerBtn:hover {{
    background-color: {t.status_err};
    color: {t.accent_text};
}}
QPushButton#SettingsDangerBtn:focus {{
    border: 2px solid {t.accent_primary};
    outline: none;
}}
QLabel#SettingsKeyStatusBadge {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 12px;
    color: {t.text_secondary};
    background: transparent;
}}
QLabel#SettingsKeyStatusBadge[configured="true"] {{
    color: {t.status_ok};
}}
"""


class LlmSettingsPage(QWidget):
    """Settings page for LLM provider profiles, encrypted `vault.enc` credentials, and translation defaults."""

    vault_changed = Signal()
    draft_changed = Signal()
    status_feedback = Signal(str, bool)  # (message, is_error)
    _llm_test_finished = Signal(int, str, object, bool)  # (req_id, provider_id, LlmTestResponse, privacy_blocked)

    def __init__(
        self,
        *,
        paths: WieldPaths,
        theme: WieldTheme,
        vault: SecretVault | None = None,
        gateway_base_url_getter: Callable[[], str] | None = None,
        llm_test_handler: LlmTestHandler | None = None,
        confirm_vault_reset_handler: VaultResetConfirmer | None = None,
        clipboard_writer: ClipboardWriter | None = None,
        privacy_lock: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("SettingsLlmPage")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

        self._paths = paths
        self._theme = theme
        self._vault: SecretVault = vault if vault is not None else create_default_vault(paths)
        self._gateway_base_url_getter = gateway_base_url_getter
        self._override_gateway_url: str = ""
        self._llm_test_handler = llm_test_handler
        self._confirm_vault_reset_handler = confirm_vault_reset_handler
        self._clipboard_writer = clipboard_writer
        self._privacy_lock: bool = bool(privacy_lock)

        self._providers: list[_DraftProvider] = []
        self._selected_provider_id: str = ""
        self._pending_deleted_secret_ids: set[str] = set()
        self._secret_meta_by_id: dict[str, SecretEntryMeta] = {}
        self._vault_error_message: str = ""
        self._syncing_form: bool = False
        self._test_req_id: int = 0
        self._test_busy: bool = False
        self._preset_buttons: dict[str, QPushButton] = {}
        # Preserve chat workbench `[llm]` fields untouched by this settings form.
        self._loaded_chat_provider_id: str = ""
        self._loaded_chat_model: str = ""
        self._loaded_llm_model_id: str = ""
        self._loaded_chat_system_prompt: str = ""
        self._loaded_chat_temperature: float = 0.7
        self._loaded_chat_max_tokens: int = 0
        self._loaded_chat_context_turns: int = 20

        self._llm_test_finished.connect(self._on_llm_test_finished)
        self._build_ui()
        self._apply_theme_qss()
        self._theme.theme_changed.connect(self._on_theme_changed)
        self.refresh_vault_state()

    # ------------------------------------------------------------------
    # Public Properties (for SettingsCenterPanel & Unit Tests)
    # ------------------------------------------------------------------

    @property
    def vault(self) -> SecretVault:
        return self._vault

    @property
    def privacy_lock(self) -> bool:
        return self._privacy_lock

    @property
    def vault_error_banner(self) -> QFrame:
        return self._vault_error_banner

    @property
    def vault_error_label(self) -> QLabel:
        return self._vault_error_body

    @property
    def vault_reset_button(self) -> QPushButton:
        return self._vault_reset_btn

    @property
    def provider_list(self) -> QListWidget:
        return self._provider_list

    @property
    def preset_buttons(self) -> dict[str, QPushButton]:
        return dict(self._preset_buttons)

    @property
    def add_provider_button(self) -> QPushButton:
        return self._preset_buttons["openai-compat"]

    @property
    def add_local_provider_button(self) -> QPushButton:
        return self._preset_buttons["local-openai"]

    @property
    def delete_provider_button(self) -> QPushButton:
        return self._delete_provider_btn

    @property
    def name_input(self) -> QLineEdit:
        return self._name_input

    @property
    def base_url_input(self) -> QLineEdit:
        return self._base_url_input

    @property
    def base_url_error_label(self) -> QLabel:
        return self._base_url_error_label

    @property
    def model_combo(self) -> QComboBox:
        return self._model_combo

    @property
    def timeout_spin(self) -> QSpinBox:
        return self._timeout_spin

    @property
    def temperature_spin(self) -> QDoubleSpinBox:
        return self._temperature_spin

    @property
    def enabled_check(self) -> QCheckBox:
        return self._enabled_check

    @property
    def api_key_input(self) -> QLineEdit:
        return self._api_key_input

    @property
    def api_key_status_label(self) -> QLabel:
        return self._api_key_status_label

    @property
    def save_api_key_button(self) -> QPushButton:
        return self._save_api_key_btn

    @property
    def clear_api_key_button(self) -> QPushButton:
        return self._clear_api_key_btn

    @property
    def test_connection_button(self) -> QPushButton:
        return self._test_conn_btn

    @property
    def test_result_label(self) -> QLabel:
        return self._test_result_label

    @property
    def default_provider_combo(self) -> QComboBox:
        return self._default_provider_combo

    @property
    def translation_mode_combo(self) -> QComboBox:
        return self._translation_mode_combo

    @property
    def prompt_style_combo(self) -> QComboBox:
        return self._prompt_style_combo

    @property
    def batch_size_spin(self) -> QSpinBox:
        return self._batch_size_spin

    @property
    def context_window_spin(self) -> QSpinBox:
        return self._context_window_spin

    @property
    def reflection_check(self) -> QCheckBox:
        return self._reflection_check

    @property
    def bangumi_token_input(self) -> QLineEdit:
        return self._bangumi_token_input

    @property
    def bangumi_token_status_label(self) -> QLabel:
        return self._bangumi_token_status_label

    @property
    def save_bangumi_token_button(self) -> QPushButton:
        return self._save_bangumi_btn

    @property
    def clear_bangumi_token_button(self) -> QPushButton:
        return self._clear_bangumi_btn

    @property
    def gateway_api_section(self) -> GatewayApiSectionWidget:
        return self._gateway_api_section

    def set_clipboard_writer(self, writer: ClipboardWriter | None) -> None:
        self._clipboard_writer = writer
        self._gateway_api_section.set_clipboard_writer(writer)

    # ------------------------------------------------------------------
    # UI Construction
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
    def _divider(parent: QWidget) -> QFrame:
        line = QFrame(parent)
        line.setObjectName("SettingsDivider")
        line.setFrameShape(QFrame.Shape.HLine)
        line.setFixedHeight(1)
        return line

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(14)

        # 1. Vault Corruption / Missing Key Recovery Banner (hidden when vault is healthy)
        self._vault_error_banner = QFrame(self)
        self._vault_error_banner.setObjectName("SettingsVaultErrorBanner")
        self._vault_error_banner.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._vault_error_banner.setVisible(False)
        vb_layout = QVBoxLayout(self._vault_error_banner)
        vb_layout.setContentsMargins(14, 12, 14, 12)
        vb_layout.setSpacing(8)

        vb_title = QLabel("本地加密密钥库（vault.enc）需要手动恢复", self._vault_error_banner)
        vb_title.setObjectName("SettingsVaultErrorTitle")
        vb_layout.addWidget(vb_title)

        self._vault_error_body = QLabel("", self._vault_error_banner)
        self._vault_error_body.setObjectName("SettingsVaultErrorBody")
        self._vault_error_body.setWordWrap(True)
        vb_layout.addWidget(self._vault_error_body)

        vb_actions = QHBoxLayout()
        vb_actions.setContentsMargins(0, 2, 0, 0)
        vb_actions.setSpacing(8)
        self._vault_reset_btn = _make_llm_btn(
            "备份并重置密钥库",
            object_name="SettingsDangerBtn",
            accessible_name="备份损坏的密钥库并重新初始化",
            tooltip="将当前无法解密的 vault.enc 备份为 vault.enc.corrupt.<时间>.bak 后清空重建（需二次确认）",
            parent=self._vault_error_banner,
        )
        self._vault_reset_btn.clicked.connect(self.reset_corrupted_vault)
        vb_actions.addWidget(self._vault_reset_btn, 0)
        vb_actions.addStretch(1)
        vb_layout.addLayout(vb_actions)
        root.addWidget(self._vault_error_banner)

        # 2. Calm security & offline privacy lock notice
        callout = QFrame(self)
        callout.setObjectName("SettingsCallout")
        callout.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        callout_layout = QVBoxLayout(callout)
        callout_layout.setContentsMargins(14, 12, 14, 12)
        callout_layout.setSpacing(4)

        callout_title = QLabel("信封密钥隔离与纯离线锁策略", callout)
        callout_title.setObjectName("SettingsGroupHeading")
        callout_layout.addWidget(callout_title)

        self._privacy_note_label = QLabel(
            "统一支持标准 OpenAI 兼容接口（云端或本机 127.0.0.1 服务均可，本机无鉴权服务 API Key 留空即可）。"
            "所有 API Key 与访问令牌均经 AES-256-GCM 加密写入本通道 secrets/vault.enc"
            "（32 字节主密钥由系统凭据库托管），config.toml 绝不保存明文密钥；"
            "开启「纯离线隐私锁」时自动 0 字节拦截外部地址，本机回环地址自动直连放行。",
            callout,
        )
        self._privacy_note_label.setObjectName("SettingsFieldHint")
        self._privacy_note_label.setWordWrap(True)
        callout_layout.addWidget(self._privacy_note_label)
        root.addWidget(callout)

        # 3. Provider Profiles List + Unified Add Actions
        prov_section = QVBoxLayout()
        prov_section.setContentsMargins(0, 0, 0, 0)
        prov_section.setSpacing(8)
        prov_section.addWidget(self._field_label("LLM 服务配置列表", self))
        prov_section.addWidget(
            self._field_hint(
                "添加标准 OpenAI 兼容服务（支持云端或本机回环地址），随后在下方编辑接口地址并测试连接。",
                self,
            )
        )

        preset_row = QHBoxLayout()
        preset_row.setContentsMargins(0, 0, 0, 0)
        preset_row.setSpacing(8)
        for idx, preset in enumerate(LLM_PROVIDER_PRESETS):
            btn_style = "SettingsTonalBtn" if idx == 0 else "SettingsGhostBtn"
            tooltip = (
                "添加一个标准 OpenAI 兼容服务配置（支持云端或本机回环地址）"
                if preset.requires_api_key
                else "快速添加一个本机回环（127.0.0.1）OpenAI 兼容服务配置（无鉴权时 API Key 可留空）"
            )
            btn = _make_llm_btn(
                f"+ {preset.label}",
                object_name=btn_style,
                accessible_name=preset.label,
                tooltip=tooltip,
                parent=self,
            )
            btn.clicked.connect(self._make_preset_handler(preset))
            self._preset_buttons[preset.preset_id] = btn
            preset_row.addWidget(btn, 0)

        preset_row.addStretch(1)

        self._delete_provider_btn = _make_llm_btn(
            "删除所选配置",
            object_name="SettingsGhostBtn",
            accessible_name="删除当前选中的 LLM 服务配置",
            tooltip="从草稿配置列表中移除当前选中的 LLM 服务（点击底部保存设置生效）",
            parent=self,
        )
        self._delete_provider_btn.clicked.connect(self.delete_selected_provider)
        preset_row.addWidget(self._delete_provider_btn, 0)
        prov_section.addLayout(preset_row)

        self._provider_list = QListWidget(self)
        self._provider_list.setObjectName("SettingsLlmProviderList")
        self._provider_list.setMinimumHeight(96)
        self._provider_list.setMaximumHeight(140)
        self._provider_list.setAccessibleName("已配置的 LLM 服务列表")
        self._provider_list.setToolTip("选择要编辑或测试连接的 LLM 服务配置")
        self._provider_list.currentRowChanged.connect(self._on_provider_row_changed)
        prov_section.addWidget(self._provider_list)
        root.addLayout(prov_section)

        # 4. Selected Provider Detail Editor
        self._editor_box = QFrame(self)
        self._editor_box.setObjectName("SettingsCallout")
        self._editor_box.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        ed_layout = QVBoxLayout(self._editor_box)
        ed_layout.setContentsMargins(14, 14, 14, 14)
        ed_layout.setSpacing(10)

        self._editor_heading = QLabel("服务配置详情", self._editor_box)
        self._editor_heading.setObjectName("SettingsGroupHeading")
        ed_layout.addWidget(self._editor_heading)

        # Display Name
        name_col = QVBoxLayout()
        name_col.setContentsMargins(0, 0, 0, 0)
        name_col.setSpacing(4)
        name_col.addWidget(self._field_label("配置名称", self._editor_box))
        self._name_input = QLineEdit(self._editor_box)
        self._name_input.setObjectName("SettingsInput")
        self._name_input.setMinimumHeight(34)
        self._name_input.setPlaceholderText("例如：主力云端服务 或 本机推理服务")
        self._name_input.setAccessibleName("LLM 服务显示名称")
        self._name_input.setToolTip("在界面和默认翻译下拉框中展示的名称")
        self._name_input.textEdited.connect(self._on_editor_field_changed)
        name_col.addWidget(self._name_input)
        ed_layout.addLayout(name_col)

        # Base URL with live validation
        url_col = QVBoxLayout()
        url_col.setContentsMargins(0, 0, 0, 0)
        url_col.setSpacing(4)
        url_col.addWidget(self._field_label("API 根地址（Base URL）", self._editor_box))
        self._base_url_input = QLineEdit(self._editor_box)
        self._base_url_input.setObjectName("SettingsInput")
        self._base_url_input.setMinimumHeight(34)
        self._base_url_input.setPlaceholderText("例如 https://api.openai.com/v1 或本机 http://127.0.0.1:11434/v1")
        self._base_url_input.setAccessibleName("LLM API 根地址")
        self._base_url_input.setToolTip(
            "标准 OpenAI 兼容 API 根地址（支持云端或本机 127.0.0.1，仅限 http:// 或 https://，禁止内嵌账号密码与查询参数）"
        )
        self._base_url_input.textChanged.connect(self._on_base_url_changed)
        url_col.addWidget(self._base_url_input)

        self._base_url_error_label = QLabel("", self._editor_box)
        self._base_url_error_label.setObjectName("SettingsInlineError")
        self._base_url_error_label.setWordWrap(True)
        self._base_url_error_label.setVisible(False)
        url_col.addWidget(self._base_url_error_label)
        ed_layout.addLayout(url_col)

        # Model + Timeout + Temperature
        row_model = QHBoxLayout()
        row_model.setContentsMargins(0, 0, 0, 0)
        row_model.setSpacing(8)

        model_col = QVBoxLayout()
        model_col.setContentsMargins(0, 0, 0, 0)
        model_col.setSpacing(4)
        model_col.addWidget(self._field_label("默认模型名称", self._editor_box))
        self._model_combo = _LlmComboBox(theme=self._theme, parent=self._editor_box)
        self._model_combo.setObjectName("SettingsCombo")
        self._model_combo.setEditable(True)
        self._model_combo.setMinimumHeight(34)
        self._model_combo.setAccessibleName("LLM 默认模型名称")
        self._model_combo.setToolTip("可直接输入模型 ID，或点击下方「测试连接并拉取模型」自动填充可用列表")
        model_edit = self._model_combo.lineEdit()
        if model_edit is not None:
            model_edit.setPlaceholderText("例如：gpt-4o-mini、deepseek-chat、qwen2.5:14b")
            model_edit.setAccessibleName("LLM 模型名称输入")
        self._model_combo.currentTextChanged.connect(self._on_editor_field_changed)
        model_col.addWidget(self._model_combo)
        row_model.addLayout(model_col, 2)

        timeout_col = QVBoxLayout()
        timeout_col.setContentsMargins(0, 0, 0, 0)
        timeout_col.setSpacing(4)
        timeout_col.addWidget(self._field_label("超时（秒）", self._editor_box))
        self._timeout_spin = _LlmSpinBox(theme=self._theme, parent=self._editor_box)
        self._timeout_spin.setObjectName("SettingsSpin")
        self._timeout_spin.setRange(5, 600)
        self._timeout_spin.setValue(60)
        self._timeout_spin.setMinimumSize(82, 34)
        self._timeout_spin.setAccessibleName("LLM 单次请求超时秒数")
        self._timeout_spin.setToolTip("单批字幕翻译请求等待超时时间（5–600 秒）")
        self._timeout_spin.valueChanged.connect(self._on_editor_field_changed)
        timeout_col.addWidget(self._timeout_spin)
        row_model.addLayout(timeout_col, 0)

        temp_col = QVBoxLayout()
        temp_col.setContentsMargins(0, 0, 0, 0)
        temp_col.setSpacing(4)
        temp_col.addWidget(self._field_label("温度", self._editor_box))
        self._temperature_spin = _LlmDoubleSpinBox(theme=self._theme, parent=self._editor_box)
        self._temperature_spin.setObjectName("SettingsDoubleSpin")
        self._temperature_spin.setRange(0.0, 2.0)
        self._temperature_spin.setSingleStep(0.1)
        self._temperature_spin.setDecimals(2)
        self._temperature_spin.setValue(0.2)
        self._temperature_spin.setMinimumSize(82, 34)
        self._temperature_spin.setAccessibleName("LLM 采样温度")
        self._temperature_spin.setToolTip("字幕润色翻译推荐 0.1–0.3 以保持术语稳定与 JSON 格式对齐")
        self._temperature_spin.valueChanged.connect(self._on_editor_field_changed)
        temp_col.addWidget(self._temperature_spin)
        row_model.addLayout(temp_col, 0)

        ed_layout.addLayout(row_model)

        self._enabled_check = _LlmCheckBox("启用此 LLM 服务配置", theme=self._theme, parent=self._editor_box)
        self._enabled_check.setObjectName("SettingsCheck")
        self._enabled_check.setMinimumSize(32, 32)
        self._enabled_check.setAccessibleName("启用此 LLM 服务配置")
        self._enabled_check.setToolTip("关闭后该配置不会被自动选作字幕翻译服务")
        self._enabled_check.toggled.connect(self._on_editor_field_changed)
        ed_layout.addWidget(self._enabled_check)

        # API Key secure row (blank-on-load Password field!)
        key_col = QVBoxLayout()
        key_col.setContentsMargins(0, 2, 0, 0)
        key_col.setSpacing(4)

        key_header = QHBoxLayout()
        key_header.setContentsMargins(0, 0, 0, 0)
        key_header.setSpacing(8)
        key_header.addWidget(self._field_label("API Key（加密托管于 vault.enc）", self._editor_box))
        self._api_key_status_label = QLabel("未配置密钥", self._editor_box)
        self._api_key_status_label.setObjectName("SettingsKeyStatusBadge")
        self._api_key_status_label.setProperty("configured", "false")
        key_header.addWidget(self._api_key_status_label, 1)
        key_col.addLayout(key_header)

        key_row = QHBoxLayout()
        key_row.setContentsMargins(0, 0, 0, 0)
        key_row.setSpacing(8)

        self._api_key_input = QLineEdit(self._editor_box)
        self._api_key_input.setObjectName("SettingsInput")
        self._api_key_input.setEchoMode(QLineEdit.EchoMode.Password)
        self._api_key_input.setMinimumHeight(34)
        self._api_key_input.setPlaceholderText(_KEY_UNCONFIGURED_PLACEHOLDER_ZH)
        self._api_key_input.setAccessibleName("LLM API Key 输入框")
        self._api_key_input.setToolTip("密钥始终以掩码形式输入，仅加密写入本通道 vault.enc，永不写入 config.toml")
        key_row.addWidget(self._api_key_input, 1)

        self._save_api_key_btn = _make_llm_btn(
            "保存密钥",
            object_name="SettingsTonalBtn",
            accessible_name="将输入的 API Key 加密写入本地密钥库",
            tooltip="立即将输入框中的 API Key 加密写入 vault.enc 并清空明文输入栏",
            parent=self._editor_box,
        )
        self._save_api_key_btn.clicked.connect(self.save_active_provider_api_key)
        key_row.addWidget(self._save_api_key_btn, 0)

        self._clear_api_key_btn = _make_llm_btn(
            "清除密钥",
            object_name="SettingsGhostBtn",
            accessible_name="从本地密钥库删除当前配置的 API Key",
            tooltip="从本地 vault.enc 删除当前 LLM 服务对应的 API Key",
            parent=self._editor_box,
        )
        self._clear_api_key_btn.clicked.connect(self.clear_active_provider_api_key)
        key_row.addWidget(self._clear_api_key_btn, 0)
        key_col.addLayout(key_row)
        ed_layout.addLayout(key_col)

        # Connection test & model list fetch row
        test_row = QHBoxLayout()
        test_row.setContentsMargins(0, 4, 0, 0)
        test_row.setSpacing(10)

        self._test_conn_btn = _make_llm_btn(
            "测试连接并拉取模型",
            object_name="SettingsTonalBtn",
            accessible_name="测试 LLM 连接并拉取可用模型列表",
            tooltip="通过 L1 网关 POST /internal/llm/test 探测当前配置连通性并填充模型列表（自动服从纯离线隐私锁）",
            parent=self._editor_box,
        )
        self._test_conn_btn.clicked.connect(self.start_connection_test)
        test_row.addWidget(self._test_conn_btn, 0)

        self._test_result_label = QLabel("", self._editor_box)
        self._test_result_label.setObjectName("SettingsConnectivityResult")
        self._test_result_label.setWordWrap(True)
        self._test_result_label.setAccessibleName("LLM 连接测试结果")
        test_row.addWidget(self._test_result_label, 1)
        ed_layout.addLayout(test_row)

        root.addWidget(self._editor_box)
        root.addWidget(self._divider(self))

        # 5. Default Subtitle Translation Settings (`[llm]` in config.toml)
        trans_section = QVBoxLayout()
        trans_section.setContentsMargins(0, 0, 0, 0)
        trans_section.setSpacing(10)

        trans_heading = QLabel("字幕工坊默认 AI 润色 / 翻译配置", self)
        trans_heading.setObjectName("SettingsGroupHeading")
        trans_section.addWidget(trans_heading)

        # Default translation provider
        dp_col = QVBoxLayout()
        dp_col.setContentsMargins(0, 0, 0, 0)
        dp_col.setSpacing(4)
        dp_col.addWidget(self._field_label("默认翻译服务", self))
        self._default_provider_combo = _LlmComboBox(theme=self._theme, parent=self)
        self._default_provider_combo.setObjectName("SettingsCombo")
        self._default_provider_combo.setMinimumHeight(34)
        self._default_provider_combo.setAccessibleName("字幕翻译默认 LLM 服务")
        self._default_provider_combo.setToolTip("字幕工坊触发 AI 润色/翻译时默认使用的 LLM 服务配置")
        self._default_provider_combo.currentIndexChanged.connect(lambda _idx: self.draft_changed.emit())
        dp_col.addWidget(self._default_provider_combo)
        trans_section.addLayout(dp_col)

        # Mode + Style
        row_mode = QHBoxLayout()
        row_mode.setContentsMargins(0, 0, 0, 0)
        row_mode.setSpacing(8)

        mode_col = QVBoxLayout()
        mode_col.setContentsMargins(0, 0, 0, 0)
        mode_col.setSpacing(4)
        mode_col.addWidget(self._field_label("默认处理模式", self))
        self._translation_mode_combo = _LlmComboBox(theme=self._theme, parent=self)
        self._translation_mode_combo.setObjectName("SettingsCombo")
        self._translation_mode_combo.setMinimumHeight(34)
        self._translation_mode_combo.setAccessibleName("字幕默认处理模式")
        self._translation_mode_combo.setToolTip("选择两阶段润色翻译、仅原文润色或直接翻译")
        for mode_key, mode_label in LLM_TRANSLATION_MODE_OPTIONS:
            self._translation_mode_combo.addItem(mode_label, mode_key)
        self._translation_mode_combo.currentIndexChanged.connect(lambda _idx: self.draft_changed.emit())
        mode_col.addWidget(self._translation_mode_combo)
        row_mode.addLayout(mode_col, 1)

        style_col = QVBoxLayout()
        style_col.setContentsMargins(0, 0, 0, 0)
        style_col.setSpacing(4)
        style_col.addWidget(self._field_label("提示词风格", self))
        self._prompt_style_combo = _LlmComboBox(theme=self._theme, parent=self)
        self._prompt_style_combo.setObjectName("SettingsCombo")
        self._prompt_style_combo.setMinimumHeight(34)
        self._prompt_style_combo.setAccessibleName("字幕翻译提示词风格")
        self._prompt_style_combo.setToolTip("声优电台风格擅长处理角色↔声优呼称、动漫梗与口语氛围")
        for style_key, style_label in LLM_PROMPT_STYLE_OPTIONS:
            self._prompt_style_combo.addItem(style_label, style_key)
        self._prompt_style_combo.currentIndexChanged.connect(lambda _idx: self.draft_changed.emit())
        style_col.addWidget(self._prompt_style_combo)
        row_mode.addLayout(style_col, 1)
        trans_section.addLayout(row_mode)

        # Batch size + Context window
        row_window = QHBoxLayout()
        row_window.setContentsMargins(0, 0, 0, 0)
        row_window.setSpacing(12)

        batch_col = QVBoxLayout()
        batch_col.setContentsMargins(0, 0, 0, 0)
        batch_col.setSpacing(4)
        batch_col.addWidget(self._field_label("每批字幕条数", self))
        self._batch_size_spin = _LlmSpinBox(theme=self._theme, parent=self)
        self._batch_size_spin.setObjectName("SettingsSpin")
        self._batch_size_spin.setRange(1, 200)
        self._batch_size_spin.setValue(20)
        self._batch_size_spin.setMinimumSize(100, 34)
        self._batch_size_spin.setAccessibleName("每批翻译字幕条数")
        self._batch_size_spin.setToolTip("滑窗每批发送给 LLM 的字幕句数（默认 20，过大易影响对齐精度）")
        self._batch_size_spin.valueChanged.connect(lambda _v: self.draft_changed.emit())
        batch_col.addWidget(self._batch_size_spin)
        row_window.addLayout(batch_col, 0)

        ctx_col = QVBoxLayout()
        ctx_col.setContentsMargins(0, 0, 0, 0)
        ctx_col.setSpacing(4)
        ctx_col.addWidget(self._field_label("滑窗上下文句数", self))
        self._context_window_spin = _LlmSpinBox(theme=self._theme, parent=self)
        self._context_window_spin.setObjectName("SettingsSpin")
        self._context_window_spin.setRange(0, 20)
        self._context_window_spin.setValue(3)
        self._context_window_spin.setMinimumSize(100, 34)
        self._context_window_spin.setAccessibleName("滑窗上下文参考句数")
        self._context_window_spin.setToolTip("每批附带前 N 句已处理字幕作为只读上下文（默认 3）")
        self._context_window_spin.valueChanged.connect(lambda _v: self.draft_changed.emit())
        ctx_col.addWidget(self._context_window_spin)
        row_window.addLayout(ctx_col, 0)
        row_window.addStretch(1)
        trans_section.addLayout(row_window)

        self._reflection_check = _LlmCheckBox(
            "启用第二轮反思精修（更自然贴合口语氛围，耗时与 Token 约增加一倍）",
            theme=self._theme,
            parent=self,
        )
        self._reflection_check.setObjectName("SettingsCheck")
        self._reflection_check.setMinimumSize(32, 32)
        self._reflection_check.setAccessibleName("启用字幕翻译反思精修")
        self._reflection_check.setToolTip("对初译结果追加一轮审校反思，提升声优电台意译质量")
        self._reflection_check.toggled.connect(lambda _checked: self.draft_changed.emit())
        trans_section.addWidget(self._reflection_check)
        root.addLayout(trans_section)

        root.addWidget(self._divider(self))

        # 5b. Exposed Local OpenAI-Compatible API (`/v1/*` on 127.0.0.1)
        self._gateway_api_section = GatewayApiSectionWidget(
            theme=self._theme,
            vault=self._vault,
            gateway_base_url=self._resolve_gateway_base_url(),
            clipboard_writer=self._clipboard_writer,
            parent=self,
        )
        self._gateway_api_section.draft_changed.connect(self.draft_changed.emit)
        self._gateway_api_section.vault_changed.connect(self._on_gateway_api_vault_changed)
        self._gateway_api_section.vault_error.connect(self._on_gateway_api_vault_error)
        self._gateway_api_section.status_feedback.connect(self.status_feedback.emit)
        root.addWidget(self._gateway_api_section)

        root.addWidget(self._divider(self))

        # 6. Optional Bangumi Personal Access Token (stored in vault.enc under BANGUMI_TOKEN_SECRET_ID)
        bgm_section = QVBoxLayout()
        bgm_section.setContentsMargins(0, 0, 0, 0)
        bgm_section.setSpacing(6)

        bgm_header = QHBoxLayout()
        bgm_header.setContentsMargins(0, 0, 0, 0)
        bgm_header.setSpacing(8)
        bgm_header.addWidget(self._field_label("Bangumi Access Token（可选，加密托管于 vault.enc）", self))
        self._bangumi_token_status_label = QLabel("未配置（匿名公共配额）", self)
        self._bangumi_token_status_label.setObjectName("SettingsKeyStatusBadge")
        self._bangumi_token_status_label.setProperty("configured", "false")
        bgm_header.addWidget(self._bangumi_token_status_label, 1)
        bgm_section.addLayout(bgm_header)

        bgm_section.addWidget(
            self._field_hint(
                "术语库提取 Bangumi 专有名词时默认匿名可用；配置个人访问令牌（Personal Access Token）"
                "可提高限流额度并读取受限条目。令牌仅以密文存储在 vault.enc，永不写入 config.toml。",
                self,
            )
        )

        bgm_row = QHBoxLayout()
        bgm_row.setContentsMargins(0, 2, 0, 0)
        bgm_row.setSpacing(8)

        self._bangumi_token_input = QLineEdit(self)
        self._bangumi_token_input.setObjectName("SettingsInput")
        self._bangumi_token_input.setEchoMode(QLineEdit.EchoMode.Password)
        self._bangumi_token_input.setMinimumHeight(34)
        self._bangumi_token_input.setPlaceholderText(_BANGUMI_UNCONFIGURED_PLACEHOLDER_ZH)
        self._bangumi_token_input.setAccessibleName("Bangumi Access Token 输入框")
        self._bangumi_token_input.setToolTip("输入新的 Bangumi Access Token，留空保持当前已加密保存的值不变")
        bgm_row.addWidget(self._bangumi_token_input, 1)

        self._save_bangumi_btn = _make_llm_btn(
            "保存 Token",
            object_name="SettingsTonalBtn",
            accessible_name="将 Bangumi Access Token 加密写入密钥库",
            tooltip="立即加密保存 Bangumi Access Token 到 vault.enc 并清空输入栏",
            parent=self,
        )
        self._save_bangumi_btn.clicked.connect(self.save_bangumi_token)
        bgm_row.addWidget(self._save_bangumi_btn, 0)

        self._clear_bangumi_btn = _make_llm_btn(
            "清除 Token",
            object_name="SettingsGhostBtn",
            accessible_name="从密钥库移除 Bangumi Access Token",
            tooltip="从本地 vault.enc 删除已保存的 Bangumi Access Token",
            parent=self,
        )
        self._clear_bangumi_btn.clicked.connect(self.clear_bangumi_token)
        bgm_row.addWidget(self._clear_bangumi_btn, 0)
        bgm_section.addLayout(bgm_row)
        root.addLayout(bgm_section)

        self._sync_editor_to_selection()

    # ------------------------------------------------------------------
    # Theme & Live Gateway / Privacy Synchronization
    # ------------------------------------------------------------------

    def _apply_theme_qss(self) -> None:
        self.setStyleSheet(_compile_standalone_llm_qss(self._theme))

    def _on_theme_changed(self, _resolved: str) -> None:
        self._apply_theme_qss()
        self._gateway_api_section.apply_theme()

    def set_privacy_lock(self, enabled: bool) -> None:
        self._privacy_lock = bool(enabled)

    def set_gateway_base_url(self, base_url: str) -> None:
        self._override_gateway_url = base_url.strip().rstrip("/")
        self._gateway_api_section.set_gateway_base_url(self._resolve_gateway_base_url())

    def refresh_gateway_base_url(self) -> None:
        """Re-sync live gateway `/v1` base URL into `GatewayApiSectionWidget`."""
        self._gateway_api_section.set_gateway_base_url(self._resolve_gateway_base_url())

    def _resolve_gateway_base_url(self) -> str:
        if self._override_gateway_url:
            return self._override_gateway_url
        if self._gateway_base_url_getter is not None:
            resolved = self._gateway_base_url_getter().strip().rstrip("/")
            if resolved:
                return resolved
        return _discover_gateway_url(self._paths)

    # ------------------------------------------------------------------
    # Vault State & Explicit Recovery
    # ------------------------------------------------------------------

    def _on_gateway_api_vault_changed(self) -> None:
        self.refresh_vault_state()
        self.vault_changed.emit()

    def _on_gateway_api_vault_error(self, exc: object) -> None:
        if isinstance(exc, BaseException):
            self._show_vault_error(exc)

    def _gateway_provider_tuples(self) -> list[tuple[str, str, bool]]:
        return [
            (draft.provider_id, draft.display_name, _is_draft_loopback(draft.base_url)) for draft in self._providers
        ]

    def refresh_vault_state(self) -> bool:
        """Read masked secret metadata from `SecretVault` without touching plaintext secrets."""
        try:
            metas = self._vault.list_secret_metadata()
        except VaultError as exc:
            self._secret_meta_by_id = {}
            self._show_vault_error(exc)
            self._refresh_api_key_ui()
            self._refresh_bangumi_token_ui()
            self._gateway_api_section.refresh_key_metadata(None)
            self._rebuild_provider_list_labels()
            return False

        self._secret_meta_by_id = {m.secret_id: m for m in metas if m.configured}
        self._clear_vault_error()
        self._refresh_api_key_ui()
        self._refresh_bangumi_token_ui()
        self._gateway_api_section.refresh_key_metadata(self._secret_meta_by_id.get(GATEWAY_API_KEY_SECRET_ID))
        self._rebuild_provider_list_labels()
        return True

    def _show_vault_error(self, exc: BaseException) -> None:
        self._vault_error_message = _format_vault_error_zh(exc)
        self._vault_error_body.setText(self._vault_error_message)
        self._vault_error_banner.setVisible(True)

    def _clear_vault_error(self) -> None:
        self._vault_error_message = ""
        self._vault_error_body.setText("")
        self._vault_error_banner.setVisible(False)

    def reset_corrupted_vault(self) -> bool:
        """Explicit user-confirmed vault recovery: backs up broken `vault.enc` and resets cleanly."""
        title = "确认备份并重置密钥库"
        body = (
            "系统将把当前无法读取的 vault.enc 备份为同目录下的 vault.enc.corrupt.<时间戳>.bak，"
            "然后清空重置密钥库（已保存的 API Key 与 Bangumi Token 需重新输入）。是否继续？"
        )
        if self._confirm_vault_reset_handler is not None:
            confirmed = bool(self._confirm_vault_reset_handler(title, body))
        else:
            quiet = (
                os.environ.get("WIELD_QUIET", "").strip() == "1"
                or os.environ.get("QT_QPA_PLATFORM", "").strip().lower() == "offscreen"
            )
            if quiet:
                confirmed = False
            else:
                box = QMessageBox(self)
                box.setWindowTitle(title)
                box.setText(body)
                box.setIcon(QMessageBox.Icon.Warning)
                confirm_btn = box.addButton("备份并重置", QMessageBox.ButtonRole.DestructiveRole)
                cancel_btn = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
                box.setDefaultButton(cancel_btn)
                box.setEscapeButton(cancel_btn)
                box.exec()
                confirmed = box.clickedButton() is confirm_btn

        if not confirmed:
            return False

        try:
            backup_path = self._vault.backup_and_reset_vault()
        except Exception as exc:
            self._show_vault_error(exc)
            self.status_feedback.emit(f"重置密钥库失败：{redact_secrets_in_text(str(exc))}", True)
            return False

        self.refresh_vault_state()
        self.vault_changed.emit()
        if backup_path is not None:
            self.status_feedback.emit(f"已备份损坏密钥库至 {backup_path.name} 并完成重置。", False)
        else:
            self.status_feedback.emit("密钥库已重置。", False)
        return True

    # ------------------------------------------------------------------
    # Config Load / Build / Secret Commit
    # ------------------------------------------------------------------

    def load_from_config(self, config: WieldConfig) -> None:
        """Populate provider profiles and translation defaults from `config.llm` (keys stay blank)."""
        self._invalidate_inflight_test()
        self._pending_deleted_secret_ids.clear()
        self._privacy_lock = bool(config.privacy_lock)
        llm_cfg = config.llm
        self._loaded_chat_provider_id = llm_cfg.default_chat_provider_id
        self._loaded_chat_model = llm_cfg.default_chat_model
        self._loaded_llm_model_id = llm_cfg.default_llm_model_id
        self._loaded_chat_system_prompt = llm_cfg.chat_system_prompt
        self._loaded_chat_temperature = float(llm_cfg.chat_temperature)
        self._loaded_chat_max_tokens = int(llm_cfg.chat_max_tokens)
        self._loaded_chat_context_turns = int(llm_cfg.chat_context_turns)
        self._providers = [_DraftProvider.from_entry(entry) for entry in llm_cfg.providers]

        if self._selected_provider_id and any(p.provider_id == self._selected_provider_id for p in self._providers):
            target_id = self._selected_provider_id
        elif self._providers:
            target_id = self._providers[0].provider_id
        else:
            target_id = ""
        self._selected_provider_id = target_id

        # Always clear sensitive inputs on load (NEVER populate plaintext secrets).
        self._api_key_input.clear()
        self._bangumi_token_input.clear()

        self.refresh_vault_state()
        self._rebuild_provider_list(select_id=target_id)
        self._rebuild_default_provider_combo(selected_id=llm_cfg.default_translation_provider_id)

        self._translation_mode_combo.blockSignals(True)
        mode_idx = self._translation_mode_combo.findData(llm_cfg.translation_mode)
        self._translation_mode_combo.setCurrentIndex(mode_idx if mode_idx >= 0 else 0)
        self._translation_mode_combo.blockSignals(False)

        self._prompt_style_combo.blockSignals(True)
        style_idx = self._prompt_style_combo.findData(llm_cfg.prompt_style)
        self._prompt_style_combo.setCurrentIndex(style_idx if style_idx >= 0 else 0)
        self._prompt_style_combo.blockSignals(False)

        self._batch_size_spin.blockSignals(True)
        self._batch_size_spin.setValue(int(llm_cfg.batch_size))
        self._batch_size_spin.blockSignals(False)

        self._context_window_spin.blockSignals(True)
        self._context_window_spin.setValue(int(llm_cfg.context_window))
        self._context_window_spin.blockSignals(False)

        self._reflection_check.blockSignals(True)
        self._reflection_check.setChecked(bool(llm_cfg.enable_reflection))
        self._reflection_check.blockSignals(False)

        self._gateway_api_section.load_from_config(
            config.gateway,
            providers=self._gateway_provider_tuples(),
            gateway_base_url=self._resolve_gateway_base_url(),
        )

    def validate_and_build_config(self) -> tuple[LlmConfig | None, str | None]:
        """Validate all draft provider profiles and translation defaults without mutating disk."""
        validated_entries: list[LlmProviderEntry] = []
        seen_ids: set[str] = set()

        for draft in self._providers:
            pid = draft.provider_id.strip()
            if not pid:
                return None, "存在空的 LLM 服务配置标识。"
            if pid in seen_ids:
                return None, f"存在重复的 LLM 服务配置标识：{pid}"
            seen_ids.add(pid)

            display = draft.display_name.strip()
            if not display:
                return None, f"LLM 服务「{pid}」的名称不能为空。"

            norm_url, url_err = validate_llm_base_url_input(draft.base_url)
            if url_err is not None:
                return None, f"LLM 服务「{display}」地址无效：{url_err}"

            try:
                entry = LlmProviderEntry(
                    provider_id=pid,
                    display_name=display,
                    kind=draft.kind,
                    base_url=norm_url,
                    model=draft.model.strip(),
                    secret_id=draft.secret_id.strip(),
                    enabled=bool(draft.enabled),
                    timeout_sec=float(draft.timeout_sec),
                    temperature=float(draft.temperature),
                )
            except ValueError as exc:
                return None, f"LLM 服务「{display}」配置校验失败：{redact_secrets_in_text(str(exc))}"
            validated_entries.append(entry)

        default_pid = str(self._default_provider_combo.currentData() or "").strip()
        if default_pid and default_pid not in seen_ids:
            default_pid = ""

        raw_mode = str(self._translation_mode_combo.currentData() or "polish_and_translate")
        trans_mode: SubtitleTranslationMode
        if raw_mode == "polish_only":
            trans_mode = "polish_only"
        elif raw_mode == "translate_only":
            trans_mode = "translate_only"
        else:
            trans_mode = "polish_and_translate"

        raw_style = str(self._prompt_style_combo.currentData() or "anime_radio")
        prompt_style: LlmPromptStyle = "general" if raw_style == "general" else "anime_radio"

        try:
            cfg = LlmConfig(
                default_translation_provider_id=default_pid,
                default_chat_provider_id=self._loaded_chat_provider_id,
                default_chat_model=self._loaded_chat_model,
                default_llm_model_id=self._loaded_llm_model_id,
                chat_system_prompt=self._loaded_chat_system_prompt,
                chat_temperature=self._loaded_chat_temperature,
                chat_max_tokens=self._loaded_chat_max_tokens,
                chat_context_turns=self._loaded_chat_context_turns,
                batch_size=int(self._batch_size_spin.value()),
                context_window=int(self._context_window_spin.value()),
                translation_mode=trans_mode,
                enable_reflection=bool(self._reflection_check.isChecked()),
                prompt_style=prompt_style,
                providers=validated_entries,
            )
        except ValueError as exc:
            return None, f"LLM 默认配置校验失败：{redact_secrets_in_text(str(exc))}"
        return cfg, None

    def validate_and_build_gateway_config(
        self,
        *,
        valid_provider_ids: set[str] | None = None,
    ) -> GatewayApiConfig:
        """Build validated `[gateway]` settings from the exposed loopback API section."""
        ids = valid_provider_ids if valid_provider_ids is not None else {p.provider_id.strip() for p in self._providers}
        return self._gateway_api_section.build_gateway_config(valid_provider_ids=ids)

    def save_gateway_config(
        self,
        *,
        config_path: Path | None = None,
        valid_provider_ids: set[str] | None = None,
    ) -> GatewayApiConfig:
        """Atomically persist `[gateway]` settings into `config.toml` (zero secrets written)."""
        gateway_cfg = self.validate_and_build_gateway_config(valid_provider_ids=valid_provider_ids)
        target_path = config_path if config_path is not None else config_path_for(self._paths)

        def _apply_gateway(cfg: WieldConfig) -> WieldConfig:
            cfg.gateway = GatewayApiConfig.model_validate(gateway_cfg.model_dump(mode="python"))
            return cfg

        updated = update_config(target_path, _apply_gateway)
        return updated.gateway

    def commit_pending_secrets(
        self,
        llm_config: LlmConfig,
        *,
        config_path: Path | None = None,
    ) -> LlmConfig:
        """Persist any unsaved draft API key / Bangumi token to `SecretVault` and update `secret_id`."""
        updated_cfg = llm_config.model_copy(deep=True)
        changed = False

        # 1. Active provider draft API key (if typed)
        draft_key = self._api_key_input.text().strip()
        active_draft = self._current_draft()
        if draft_key and active_draft is not None:
            secret_id = active_draft.secret_id.strip() or make_llm_secret_id(active_draft.provider_id)
            try:
                self._vault.set_secret(secret_id, draft_key)
            except VaultError as exc:
                self._show_vault_error(exc)
                raise
            active_draft.secret_id = secret_id
            for entry in updated_cfg.providers:
                if entry.provider_id == active_draft.provider_id:
                    entry.secret_id = secret_id
            self._api_key_input.clear()
            changed = True

        # 2. Optional Bangumi token draft (if typed)
        draft_bgm = self._bangumi_token_input.text().strip()
        if draft_bgm:
            try:
                self._vault.set_secret(BANGUMI_TOKEN_SECRET_ID, draft_bgm)
            except VaultError as exc:
                self._show_vault_error(exc)
                raise
            self._bangumi_token_input.clear()
            changed = True

        # 3. Purge unreferenced secrets belonging to deleted provider drafts so re-adding a preset
        #    with the same `provider_id` can never inherit an old provider's credential.
        if self._pending_deleted_secret_ids:
            referenced_ids = {entry.secret_id.strip() for entry in updated_cfg.providers if entry.secret_id.strip()}
            orphaned_ids = sorted(self._pending_deleted_secret_ids - referenced_ids)
            for sid in orphaned_ids:
                try:
                    if self._vault.delete_secret(sid):
                        changed = True
                except VaultError as exc:
                    self._show_vault_error(exc)
                    raise
            self._pending_deleted_secret_ids.clear()

        if changed:
            self.refresh_vault_state()
            self.vault_changed.emit()

        # Persist `[gateway]` exposed API toggles & default provider before SettingsCenterPanel writes `[llm]`.
        valid_ids = {entry.provider_id for entry in updated_cfg.providers}
        self.save_gateway_config(config_path=config_path, valid_provider_ids=valid_ids)

        return updated_cfg

    # ------------------------------------------------------------------
    # Provider CRUD & Form Synchronization
    # ------------------------------------------------------------------

    def _make_preset_handler(self, preset: LlmProviderPreset) -> Callable[[bool], None]:
        def _handle(_checked: bool = False) -> None:
            self.add_preset_provider(preset.preset_id)

        return _handle

    def add_preset_provider(self, preset_id: str) -> LlmProviderEntry:
        """Add a new provider draft from one of `LLM_PROVIDER_PRESETS` and select it."""
        preset = next((p for p in LLM_PROVIDER_PRESETS if p.preset_id == preset_id), None)
        if preset is None:
            raise KeyError(f"Unknown LLM provider preset: {preset_id!r}")
        self._invalidate_inflight_test()
        entry = create_provider_from_preset(preset, existing_ids=[p.provider_id for p in self._providers])
        draft = _DraftProvider.from_entry(entry)
        self._providers.append(draft)
        self._selected_provider_id = draft.provider_id
        self._api_key_input.clear()
        self._rebuild_provider_list(select_id=draft.provider_id)
        prev_default = str(self._default_provider_combo.currentData() or "")
        self._rebuild_default_provider_combo(selected_id=prev_default or draft.provider_id)
        self._gateway_api_section.set_provider_options(self._gateway_provider_tuples())
        self._set_test_result("", tone="idle")
        self.draft_changed.emit()
        return entry

    def delete_selected_provider(self) -> bool:
        """Remove the currently selected provider from the draft list."""
        draft = self._current_draft()
        if draft is None:
            return False
        self._invalidate_inflight_test()
        removed_id = draft.provider_id
        removed_secret_id = draft.secret_id.strip()
        if removed_secret_id:
            self._pending_deleted_secret_ids.add(removed_secret_id)
        self._providers = [p for p in self._providers if p.provider_id != removed_id]
        next_id = self._providers[0].provider_id if self._providers else ""
        self._selected_provider_id = next_id
        self._api_key_input.clear()
        self._rebuild_provider_list(select_id=next_id)
        prev_default = str(self._default_provider_combo.currentData() or "")
        if prev_default == removed_id:
            prev_default = ""
        self._rebuild_default_provider_combo(selected_id=prev_default)
        self._gateway_api_section.set_provider_options(self._gateway_provider_tuples())
        self._set_test_result("", tone="idle")
        self.draft_changed.emit()
        return True

    def _current_draft(self) -> _DraftProvider | None:
        if not self._selected_provider_id:
            return None
        for provider in self._providers:
            if provider.provider_id == self._selected_provider_id:
                return provider
        return None

    def _format_provider_list_item(self, draft: _DraftProvider) -> str:
        model_part = draft.model.strip() or "未指定模型"
        key_meta = self._secret_meta_by_id.get(draft.secret_id) if draft.secret_id else None
        is_loopback = _is_draft_loopback(draft.base_url)
        if key_meta is not None and key_meta.configured:
            key_part = f"已配置密钥（{key_meta.masked_hint}）"
        elif is_loopback:
            key_part = "未配置密钥（免鉴权可留空）"
        else:
            key_part = "未配置密钥"
        disabled_tag = " [已停用]" if not draft.enabled else ""
        parts = [f"{draft.display_name}{disabled_tag}"]
        if is_loopback:
            parts.append("本机回环")
        parts.extend([model_part, key_part])
        return "  ·  ".join(parts)

    def _rebuild_provider_list(self, *, select_id: str) -> None:
        self._provider_list.blockSignals(True)
        self._provider_list.clear()
        target_row = -1
        for idx, draft in enumerate(self._providers):
            item = QListWidgetItem(self._format_provider_list_item(draft))
            item.setData(Qt.ItemDataRole.UserRole, draft.provider_id)
            item.setToolTip(f"ID: {draft.provider_id} · 地址: {draft.base_url}")
            self._provider_list.addItem(item)
            if draft.provider_id == select_id:
                target_row = idx
        if target_row < 0 and self._providers:
            target_row = 0
            self._selected_provider_id = self._providers[0].provider_id
        elif target_row < 0:
            self._selected_provider_id = ""
        if target_row >= 0:
            self._provider_list.setCurrentRow(target_row)
        self._provider_list.blockSignals(False)
        self._sync_editor_to_selection()

    def _rebuild_provider_list_labels(self) -> None:
        for idx, draft in enumerate(self._providers):
            item = self._provider_list.item(idx)
            if item is not None:
                item.setText(self._format_provider_list_item(draft))
                item.setToolTip(f"ID: {draft.provider_id} · 地址: {draft.base_url}")

    def _rebuild_default_provider_combo(self, *, selected_id: str) -> None:
        self._default_provider_combo.blockSignals(True)
        self._default_provider_combo.clear()
        self._default_provider_combo.addItem("自动选择首个已启用服务", "")
        for draft in self._providers:
            label = f"{draft.display_name}（本机回环）" if _is_draft_loopback(draft.base_url) else draft.display_name
            self._default_provider_combo.addItem(label, draft.provider_id)
        idx = self._default_provider_combo.findData(selected_id)
        self._default_provider_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self._default_provider_combo.blockSignals(False)

    def _on_provider_row_changed(self, row: int) -> None:
        self._invalidate_inflight_test()
        item = self._provider_list.item(row) if row >= 0 else None
        raw_id = item.data(Qt.ItemDataRole.UserRole) if item is not None else ""
        self._selected_provider_id = str(raw_id or "")
        self._api_key_input.clear()
        self._set_test_result("", tone="idle")
        self._sync_editor_to_selection()

    def _sync_editor_to_selection(self) -> None:
        draft = self._current_draft()
        has_sel = draft is not None
        self._delete_provider_btn.setEnabled(has_sel)
        for widget in (
            self._name_input,
            self._base_url_input,
            self._model_combo,
            self._timeout_spin,
            self._temperature_spin,
            self._enabled_check,
            self._api_key_input,
            self._save_api_key_btn,
            self._clear_api_key_btn,
            self._test_conn_btn,
        ):
            widget.setEnabled(has_sel)

        self._syncing_form = True
        try:
            if draft is None:
                self._editor_heading.setText("服务配置详情（点击上方「+ 添加服务」新增配置）")
                self._name_input.setText("")
                self._base_url_input.setText("")
                self._base_url_error_label.setVisible(False)
                self._model_combo.clear()
                self._model_combo.setEditText("")
                self._timeout_spin.setValue(60)
                self._temperature_spin.setValue(0.2)
                self._enabled_check.setChecked(True)
            else:
                self._editor_heading.setText(f"服务配置详情 · {draft.provider_id}")
                self._name_input.setText(draft.display_name)
                self._base_url_input.setText(draft.base_url)
                self._validate_base_url_live()
                self._model_combo.clear()
                if draft.model:
                    self._model_combo.addItem(draft.model)
                self._model_combo.setEditText(draft.model)
                self._timeout_spin.setValue(max(5, min(600, int(round(draft.timeout_sec)))))
                self._temperature_spin.setValue(max(0.0, min(2.0, float(draft.temperature))))
                self._enabled_check.setChecked(bool(draft.enabled))
        finally:
            self._syncing_form = False

        self._refresh_api_key_ui()

    def _on_base_url_changed(self, _text: str) -> None:
        self._validate_base_url_live()
        self._on_editor_field_changed()

    def _validate_base_url_live(self) -> str | None:
        raw = self._base_url_input.text()
        if not raw.strip() and self._current_draft() is None:
            self._base_url_error_label.setText("")
            self._base_url_error_label.setVisible(False)
            return None
        _, err = validate_llm_base_url_input(raw)
        if err is not None:
            self._base_url_error_label.setText(err)
            self._base_url_error_label.setVisible(True)
        else:
            self._base_url_error_label.setText("")
            self._base_url_error_label.setVisible(False)
        return err

    def _on_editor_field_changed(self, *_args: object) -> None:
        if self._syncing_form:
            return
        draft = self._current_draft()
        if draft is None:
            return
        draft.display_name = self._name_input.text().strip() or draft.display_name
        draft.base_url = self._base_url_input.text().strip()
        draft.model = self._model_combo.currentText().strip()
        draft.timeout_sec = float(self._timeout_spin.value())
        draft.temperature = float(self._temperature_spin.value())
        draft.enabled = bool(self._enabled_check.isChecked())

        self._refresh_api_key_ui()
        self._rebuild_provider_list_labels()
        cur_default = str(self._default_provider_combo.currentData() or "")
        self._rebuild_default_provider_combo(selected_id=cur_default)
        self._gateway_api_section.set_provider_options(self._gateway_provider_tuples())
        self.draft_changed.emit()

    # ------------------------------------------------------------------
    # Encrypted Credential UI Actions (NEVER Echo Raw Secrets!)
    # ------------------------------------------------------------------

    def _refresh_api_key_ui(self) -> None:
        draft = self._current_draft()
        if draft is None:
            self._api_key_input.setPlaceholderText(_KEY_UNCONFIGURED_PLACEHOLDER_ZH)
            self._api_key_status_label.setText("未选择配置")
            self._api_key_status_label.setProperty("configured", "false")
            self._clear_api_key_btn.setEnabled(False)
            repolish_widget(self._api_key_status_label)
            return

        meta = self._secret_meta_by_id.get(draft.secret_id) if draft.secret_id else None

        if meta is not None and meta.configured:
            hint = meta.masked_hint or "••••"
            self._api_key_input.setPlaceholderText(f"已配置（{hint}），留空保持不变")
            self._api_key_status_label.setText(f"已配置密钥（{hint}）")
            self._api_key_status_label.setProperty("configured", "true")
            self._clear_api_key_btn.setEnabled(True)
        else:
            self._api_key_input.setPlaceholderText(_KEY_UNCONFIGURED_PLACEHOLDER_ZH)
            self._api_key_status_label.setText(
                "未配置密钥（免鉴权可留空）" if _is_draft_loopback(draft.base_url) else "未配置密钥"
            )
            self._api_key_status_label.setProperty("configured", "false")
            self._clear_api_key_btn.setEnabled(False)
        repolish_widget(self._api_key_status_label)

    def _refresh_bangumi_token_ui(self) -> None:
        meta = self._secret_meta_by_id.get(BANGUMI_TOKEN_SECRET_ID)
        if meta is not None and meta.configured:
            hint = meta.masked_hint or "••••"
            self._bangumi_token_input.setPlaceholderText(f"已配置（{hint}），留空保持不变")
            self._bangumi_token_status_label.setText(f"已加密存储（{hint}）")
            self._bangumi_token_status_label.setProperty("configured", "true")
            self._clear_bangumi_btn.setEnabled(True)
        else:
            self._bangumi_token_input.setPlaceholderText(_BANGUMI_UNCONFIGURED_PLACEHOLDER_ZH)
            self._bangumi_token_status_label.setText("未配置（匿名公共配额）")
            self._bangumi_token_status_label.setProperty("configured", "false")
            self._clear_bangumi_btn.setEnabled(False)
        repolish_widget(self._bangumi_token_status_label)

    def save_active_provider_api_key(self) -> bool:
        """Encrypt and store the typed API Key into `SecretVault` without modifying `config.toml`."""
        draft = self._current_draft()
        if draft is None:
            return False
        raw_key = self._api_key_input.text().strip()
        if not raw_key:
            self.status_feedback.emit("请先输入新的 API Key 再点击保存密钥。", True)
            return False

        secret_id = draft.secret_id.strip() or make_llm_secret_id(draft.provider_id)
        try:
            meta = self._vault.set_secret(secret_id, raw_key)
        except VaultError as exc:
            self._show_vault_error(exc)
            self.status_feedback.emit(f"保存密钥失败：{redact_secrets_in_text(str(exc), (raw_key,))}", True)
            return False

        draft.secret_id = secret_id
        self._pending_deleted_secret_ids.discard(secret_id)
        self._api_key_input.clear()
        self.refresh_vault_state()
        self.vault_changed.emit()
        self.status_feedback.emit(
            f"已加密保存「{draft.display_name}」密钥（{meta.masked_hint}），点击「保存设置」即可同步配置。",
            False,
        )
        return True

    def clear_active_provider_api_key(self) -> bool:
        """Delete the active provider's API Key from `SecretVault`."""
        draft = self._current_draft()
        if draft is None:
            return False
        secret_id = draft.secret_id.strip()
        if not secret_id:
            return False
        try:
            self._vault.delete_secret(secret_id)
        except VaultError as exc:
            self._show_vault_error(exc)
            self.status_feedback.emit(f"清除密钥失败：{redact_secrets_in_text(str(exc))}", True)
            return False

        draft.secret_id = ""
        self._pending_deleted_secret_ids.discard(secret_id)
        self._api_key_input.clear()
        self.refresh_vault_state()
        self.vault_changed.emit()
        self.status_feedback.emit(f"已从本地密钥库清除「{draft.display_name}」的 API Key。", False)
        return True

    def save_bangumi_token(self) -> bool:
        """Encrypt and store optional Bangumi Access Token under `BANGUMI_TOKEN_SECRET_ID`."""
        raw_token = self._bangumi_token_input.text().strip()
        if not raw_token:
            self.status_feedback.emit("请先输入 Bangumi Access Token 再点击保存。", True)
            return False

        try:
            meta = self._vault.set_secret(BANGUMI_TOKEN_SECRET_ID, raw_token)
        except VaultError as exc:
            self._show_vault_error(exc)
            self.status_feedback.emit(
                f"保存 Bangumi Token 失败：{redact_secrets_in_text(str(exc), (raw_token,))}", True
            )
            return False

        self._bangumi_token_input.clear()
        self.refresh_vault_state()
        self.vault_changed.emit()
        self.status_feedback.emit(f"已加密保存 Bangumi Access Token（{meta.masked_hint}）。", False)
        return True

    def clear_bangumi_token(self) -> bool:
        """Remove stored Bangumi Access Token from `SecretVault`."""
        try:
            self._vault.delete_secret(BANGUMI_TOKEN_SECRET_ID)
        except VaultError as exc:
            self._show_vault_error(exc)
            self.status_feedback.emit(f"清除 Bangumi Token 失败：{redact_secrets_in_text(str(exc))}", True)
            return False

        self._bangumi_token_input.clear()
        self.refresh_vault_state()
        self.vault_changed.emit()
        self.status_feedback.emit("已清除 Bangumi Access Token，后续将使用匿名公共配额。", False)
        return True

    # ------------------------------------------------------------------
    # L1 `/internal/llm/test` Connection Test & Model Discovery
    # ------------------------------------------------------------------

    def _invalidate_inflight_test(self) -> None:
        """Invalidate any in-flight connection probe so stale callbacks cannot mutate a different provider."""
        self._test_req_id += 1
        self._test_busy = False
        if shiboken6.isValid(self._test_conn_btn):
            self._test_conn_btn.setEnabled(self._current_draft() is not None)

    def _set_test_result(self, message: str, *, tone: str) -> None:
        self._test_result_label.setText(message)
        self._test_result_label.setProperty("tone", tone)
        repolish_widget(self._test_result_label)

    def start_connection_test(self) -> bool:
        """Probe current draft provider via L1 `POST /internal/llm/test` (or injected handler)."""
        if self._test_busy:
            return False
        draft = self._current_draft()
        if draft is None:
            return False

        norm_url, url_err = validate_llm_base_url_input(self._base_url_input.text())
        if url_err is not None:
            self._base_url_error_label.setText(url_err)
            self._base_url_error_label.setVisible(True)
            self._set_test_result(f"测试失败：{url_err}", tone="err")
            return False

        tested_provider_id = draft.provider_id
        draft_override = self._api_key_input.text().strip()
        has_saved_secret = bool(draft.secret_id and draft.secret_id in self._secret_meta_by_id)
        req = LlmTestRequest(
            base_url=norm_url,
            kind=draft.kind,
            provider_id=tested_provider_id,
            model=self._model_combo.currentText().strip(),
            secret_id=draft.secret_id if has_saved_secret else "",
            api_key_override=draft_override,
            timeout_sec=min(30.0, max(5.0, float(draft.timeout_sec))),
        )

        self._test_req_id += 1
        req_id = self._test_req_id
        self._test_busy = True
        self._test_conn_btn.setEnabled(False)
        self._set_test_result("正在测试连接并拉取模型...", tone="busy")

        handler = self._llm_test_handler
        gateway_url = self._resolve_gateway_base_url()
        privacy_lock_snapshot = bool(self._privacy_lock)
        target_host = urlsplit(norm_url).hostname or ""
        target_is_loopback = is_loopback_host(target_host)

        def _worker() -> None:
            started = time.monotonic()
            blocked = False
            extra_secrets = (draft_override,) if draft_override else ()
            try:
                if handler is not None:
                    resp = handler(req)
                    blocked = (
                        resp.status_code == 403
                        or "offline_privacy_lock" in resp.message.lower()
                        or "纯离线隐私锁" in resp.message
                    )
                else:
                    resp, blocked = self._call_gateway_llm_test(
                        gateway_url=gateway_url,
                        request=req,
                        privacy_lock=privacy_lock_snapshot,
                        target_is_loopback=target_is_loopback,
                        extra_secrets=extra_secrets,
                    )
            except Exception as exc:
                latency_ms = max(0, int(round((time.monotonic() - started) * 1000.0)))
                resp = LlmTestResponse(
                    ok=False,
                    message=redact_secrets_in_text(str(exc) or exc.__class__.__name__, extra_secrets),
                    available_models=(),
                    latency_ms=latency_ms,
                    status_code=0,
                    is_local_loopback=target_is_loopback,
                )

            safe_resp = LlmTestResponse(
                ok=resp.ok,
                message=redact_secrets_in_text(resp.message, extra_secrets),
                available_models=resp.available_models,
                latency_ms=resp.latency_ms,
                status_code=resp.status_code,
                is_local_loopback=resp.is_local_loopback,
            )
            if shiboken6.isValid(self):
                with contextlib.suppress(RuntimeError):
                    self._llm_test_finished.emit(req_id, tested_provider_id, safe_resp, blocked)

        threading.Thread(
            target=_worker,
            name=f"wield-llm-test-{req_id}",
            daemon=True,
        ).start()
        return True

    @staticmethod
    def _call_gateway_llm_test(
        *,
        gateway_url: str,
        request: LlmTestRequest,
        privacy_lock: bool,
        target_is_loopback: bool,
        extra_secrets: tuple[str, ...],
    ) -> tuple[LlmTestResponse, bool]:
        started = time.monotonic()
        url = f"{gateway_url.rstrip('/')}{GATEWAY_LLM_TEST_PATH}"
        try:
            with httpx.Client(trust_env=False, timeout=httpx.Timeout(request.timeout_sec + 5.0)) as client:
                http_resp = client.post(url, json=request.to_dict())
        except httpx.HTTPError as exc:
            latency_ms = max(0, int(round((time.monotonic() - started) * 1000.0)))
            if privacy_lock and not target_is_loopback:
                return (
                    LlmTestResponse(
                        ok=False,
                        message=_OFFLINE_LLM_BLOCKED_ZH,
                        available_models=(),
                        latency_ms=0,
                        status_code=403,
                        is_local_loopback=False,
                    ),
                    True,
                )
            return (
                LlmTestResponse(
                    ok=False,
                    message=f"无法连接本地 L1 网关（{redact_secrets_in_text(str(exc), extra_secrets)}）",
                    available_models=(),
                    latency_ms=latency_ms,
                    status_code=0,
                    is_local_loopback=target_is_loopback,
                ),
                False,
            )

        latency_ms = max(0, int(round((time.monotonic() - started) * 1000.0)))
        try:
            payload = http_resp.json()
        except ValueError:
            payload = {}

        if http_resp.status_code == 403 and isinstance(payload, dict):
            if payload.get("error") == "offline_privacy_lock_active":
                return (
                    LlmTestResponse(
                        ok=False,
                        message=_OFFLINE_LLM_BLOCKED_ZH,
                        available_models=(),
                        latency_ms=latency_ms,
                        status_code=403,
                        is_local_loopback=False,
                    ),
                    True,
                )

        if 200 <= http_resp.status_code < 300 and isinstance(payload, dict):
            return LlmTestResponse.from_dict(payload), False

        detail = ""
        if isinstance(payload, dict):
            detail = str(payload.get("detail") or payload.get("message") or "")
        safe_detail = redact_secrets_in_text(detail, extra_secrets) or f"HTTP {http_resp.status_code}"
        return (
            LlmTestResponse(
                ok=False,
                message=safe_detail,
                available_models=(),
                latency_ms=latency_ms,
                status_code=int(http_resp.status_code),
                is_local_loopback=target_is_loopback,
            ),
            False,
        )

    def _on_llm_test_finished(
        self,
        req_id: int,
        provider_id: str,
        resp_obj: object,
        privacy_blocked: bool,
    ) -> None:
        if req_id != self._test_req_id or provider_id != self._selected_provider_id:
            return
        self._test_busy = False
        self._test_conn_btn.setEnabled(self._current_draft() is not None)
        if not isinstance(resp_obj, LlmTestResponse):
            return

        if privacy_blocked:
            msg = resp_obj.message if "纯离线隐私锁" in resp_obj.message else _OFFLINE_LLM_BLOCKED_ZH
            self._set_test_result(msg, tone="lock")
            return

        if resp_obj.ok:
            if resp_obj.available_models:
                self._populate_available_models(resp_obj.available_models)
                self._set_test_result(
                    f"连通正常 · {resp_obj.latency_ms} ms · 已拉取 {len(resp_obj.available_models)} 个模型",
                    tone="ok",
                )
            else:
                self._set_test_result(f"连通正常 · {resp_obj.latency_ms} ms", tone="ok")
        else:
            self._set_test_result(f"连接失败：{resp_obj.message}", tone="err")

    def _populate_available_models(self, models: tuple[str, ...]) -> None:
        current_text = self._model_combo.currentText().strip()
        self._syncing_form = True
        try:
            self._model_combo.clear()
            for name in models:
                self._model_combo.addItem(name)
            if current_text:
                if self._model_combo.findText(current_text) < 0:
                    self._model_combo.insertItem(0, current_text)
                self._model_combo.setEditText(current_text)
            elif models:
                self._model_combo.setCurrentIndex(0)
        finally:
            self._syncing_form = False
        self._on_editor_field_changed()


__all__ = [
    "LlmSettingsPage",
    "LlmTestHandler",
    "VaultResetConfirmer",
]
