"""Loopback OpenAI-compatible Gateway API (`/v1/*`) settings section (`settings_center`, `dock_only`).

Pure `PySide6-Essentials` Qt Widgets (strictly zero WebView, zero hex color literals,
zero `ctypes`/`winreg`, zero cross-tool imports) hosted inside `LlmSettingsPage`:
- Toggle `[gateway].expose_openai_api` and `[gateway].require_api_key`
- Display live loopback base URL (`http://127.0.0.1:<port>/v1`) + one-click copy
- Manage `GATEWAY_API_KEY_SECRET_ID` (`wld-gw-` + 32 random URL-safe bytes) strictly in `vault.enc`:
  - Masked hint badge (`未生成` / `wld-gw-…xxxx`)
  - Generate / Rotate key (reveals freshly generated plaintext ONCE with one-click copy; auto-clears)
  - Clear key from `vault.enc`
- Default gateway provider selector + read-only OpenAI client config snippet with one-click copy
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
import os
import secrets

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QGuiApplication, QHideEvent
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from wield.core.config import GatewayApiConfig
from wield.core.vault import SecretVault
from wield.sdk.gateway_types import DEFAULT_GATEWAY_HOST, DEFAULT_GATEWAY_PORT
from wield.sdk.vault_types import (
    GATEWAY_API_KEY_PREFIX,
    GATEWAY_API_KEY_SECRET_ID,
    SecretEntryMeta,
    VaultError,
    redact_secrets_in_text,
)
from wield.ui_kit.theme import WieldTheme
from wield.ui_kit.tokens import MONO_FONT_FAMILY
from wield.ui_kit.widgets import (
    ButtonSize,
    ButtonVariant,
    WieldCheckBox,
    WieldComboBox,
    WieldInfoTip,
    apply_button_variant,
    make_info_tip_button,
    repolish_widget,
)

ClipboardWriter = Callable[[str], None]
_GATEWAY_KEY_RANDOM_BYTES = 32
_PLACEHOLDER_KEY_TOKEN = "<YOUR_WIELD_GATEWAY_API_KEY>"


def generate_gateway_api_key() -> str:
    """Generate a high-entropy Wield gateway API key (`wld-gw-` + 32 random URL-safe bytes)."""
    return f"{GATEWAY_API_KEY_PREFIX}{secrets.token_urlsafe(_GATEWAY_KEY_RANDOM_BYTES)}"


def build_openai_client_snippet(
    v1_base_url: str,
    *,
    require_api_key: bool,
    masked_hint: str = "",
    default_model: str = "wield/default",
) -> str:
    """Render a read-only OpenAI Python SDK snippet using strictly masked placeholders (never raw secrets)."""
    clean_url = v1_base_url.strip().rstrip("/") or f"http://{DEFAULT_GATEWAY_HOST}:{DEFAULT_GATEWAY_PORT}/v1"
    model_id = default_model.strip() or "wield/default"
    if not require_api_key:
        key_line = '    api_key="not-required",  # 当前未开启 Bearer 鉴权'
    elif masked_hint:
        key_line = f'    api_key="{_PLACEHOLDER_KEY_TOKEN}",  # 当前已配置：{masked_hint}'
    else:
        key_line = f'    api_key="{_PLACEHOLDER_KEY_TOKEN}",  # 请先点击上方「生成密钥」'
    return (
        "from openai import OpenAI\n\n"
        "client = OpenAI(\n"
        f'    base_url="{clean_url}",\n'
        f"{key_line}\n"
        ")\n"
        f'# 示例模型 ID："{model_id}" 或 "<provider_id>/<model>"'
    )


def _format_v1_base_url(gateway_base_url: str) -> str:
    cleaned = gateway_base_url.strip().rstrip("/")
    if not cleaned:
        cleaned = f"http://{DEFAULT_GATEWAY_HOST}:{DEFAULT_GATEWAY_PORT}"
    if cleaned.endswith("/v1"):
        return cleaned
    return f"{cleaned}/v1"


def _make_section_btn(
    text: str,
    *,
    variant: ButtonVariant = "secondary",
    size: ButtonSize = "md",
    accessible_name: str,
    tooltip: str,
    parent: QWidget,
) -> QPushButton:
    btn = QPushButton(text, parent)
    btn.setCursor(Qt.CursorShape.PointingHandCursor)
    btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
    btn.setAccessibleName(accessible_name)
    btn.setAccessibleDescription(tooltip)
    btn.setToolTip(tooltip)
    apply_button_variant(btn, variant, size=size)
    btn.setMinimumSize(32, 34 if size == "md" else 32)
    return btn


def _make_info_tip(
    tooltip: str,
    *,
    theme: WieldTheme,
    accessible_name: str = "说明",
    parent: QWidget | None = None,
) -> WieldInfoTip:
    tip = make_info_tip_button(tooltip, theme=theme, accessible_name=accessible_name, parent=parent)
    tip.setFixedSize(32, 32)
    tip.setIconSize(QSize(14, 14))
    return tip


def _compile_gateway_section_qss(theme: WieldTheme) -> str:
    t = theme.tokens
    hc_border = f"1px solid {t.border_strong}" if theme.high_contrast else "none"
    card_border = f"1px solid {t.border_strong}" if theme.high_contrast else f"1px solid {t.border_hairline}"
    return f"""
QFrame#SettingsGatewayApiSection {{
    background-color: {t.surface_card};
    border: {card_border};
    border-radius: 12px;
}}
QLabel#SettingsGatewayLoopbackPill {{
    font-size: 11px;
    font-weight: 600;
    color: {t.text_secondary};
    background-color: {t.surface_input};
    border: {hc_border};
    border-radius: 10px;
    padding: 3px 10px;
}}
QLabel#SettingsKeyStatusBadge {{
    font-family: {MONO_FONT_FAMILY};
    font-size: 11px;
    font-weight: 600;
    color: {t.text_secondary};
    background-color: {t.surface_subtle};
    border: none;
    border-radius: 10px;
    padding: 3px 10px;
}}
QLabel#SettingsKeyStatusBadge[configured="true"] {{
    color: {t.status_ok};
    background-color: {t.status_ok_bg};
}}
QFrame#SettingsGatewayNewKeyBanner {{
    background-color: {t.accent_soft};
    border: {hc_border};
    border-radius: 10px;
}}
QLabel#SettingsGatewayNewKeyHint {{
    font-size: 12px;
    font-weight: 600;
    color: {t.text_primary};
    background: transparent;
}}
QLineEdit#SettingsGatewayReadonly {{
    background-color: {t.surface_subtle};
    color: {t.text_secondary};
    border: {hc_border};
    border-radius: 8px;
    padding: 6px 10px;
    font-family: {MONO_FONT_FAMILY};
    font-size: 12px;
}}
QPlainTextEdit#SettingsGatewaySnippet {{
    background-color: {t.surface_subtle};
    color: {t.text_primary};
    border: {hc_border};
    border-radius: 10px;
    padding: 10px 12px;
    font-family: {MONO_FONT_FAMILY};
    font-size: 12px;
}}
"""


class GatewayApiSectionWidget(QFrame):
    """Settings card for Wield's loopback-only OpenAI-compatible `/v1/*` API and Bearer key."""

    draft_changed = Signal()
    vault_changed = Signal()
    vault_error = Signal(object)
    status_feedback = Signal(str, bool)  # (message, is_error)

    def __init__(
        self,
        *,
        theme: WieldTheme,
        vault: SecretVault,
        gateway_base_url: str = "",
        clipboard_writer: ClipboardWriter | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("SettingsGatewayApiSection")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

        self._theme = theme
        self._vault = vault
        self._clipboard_writer = clipboard_writer
        self._v1_base_url = _format_v1_base_url(gateway_base_url)
        self._key_meta: SecretEntryMeta = SecretEntryMeta(secret_id=GATEWAY_API_KEY_SECRET_ID, configured=False)
        self._one_time_plaintext_key: str = ""
        self._preserved_default_model: str = ""
        self._preserved_exposed_provider_ids: list[str] = []
        self._syncing: bool = False

        self._build_ui()
        self.apply_theme()
        self._refresh_key_ui()
        self._refresh_snippet()

    # ------------------------------------------------------------------
    # Public Properties (for LlmSettingsPage & Unit Tests)
    # ------------------------------------------------------------------

    @property
    def expose_api_check(self) -> QCheckBox:
        return self._expose_api_check

    @property
    def require_api_key_check(self) -> QCheckBox:
        return self._require_api_key_check

    @property
    def base_url_field(self) -> QLineEdit:
        return self._base_url_field

    @property
    def copy_url_button(self) -> QPushButton:
        return self._copy_url_btn

    @property
    def api_key_status_label(self) -> QLabel:
        return self._api_key_status_label

    @property
    def generate_key_button(self) -> QPushButton:
        return self._generate_key_btn

    @property
    def clear_key_button(self) -> QPushButton:
        return self._clear_key_btn

    @property
    def new_key_banner(self) -> QFrame:
        return self._new_key_banner

    @property
    def new_key_field(self) -> QLineEdit:
        return self._new_key_field

    @property
    def copy_new_key_button(self) -> QPushButton:
        return self._copy_new_key_btn

    @property
    def dismiss_new_key_button(self) -> QPushButton:
        return self._dismiss_new_key_btn

    @property
    def default_provider_combo(self) -> QComboBox:
        return self._default_provider_combo

    @property
    def snippet_viewer(self) -> QPlainTextEdit:
        return self._snippet_viewer

    @property
    def copy_snippet_button(self) -> QPushButton:
        return self._copy_snippet_btn

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 18)
        root.setSpacing(12)

        head_row = QHBoxLayout()
        head_row.setContentsMargins(0, 0, 0, 0)
        head_row.setSpacing(6)

        heading = QLabel("对外提供兼容 API", self)
        heading.setObjectName("SettingsGroupHeading")
        head_row.addWidget(heading, 0, Qt.AlignmentFlag.AlignVCenter)

        loopback_pill = QLabel("本机回环", self)
        loopback_pill.setObjectName("SettingsGatewayLoopbackPill")
        head_row.addWidget(loopback_pill, 0, Qt.AlignmentFlag.AlignVCenter)

        head_row.addWidget(
            _make_info_tip(
                "仅在本机回环 127.0.0.1 暴露标准 OpenAI 兼容接口（/v1/models、/v1/chat/completions、/v1/embeddings），"
                "不监听局域网也不开放跨域，修改配置后即刻生效；开启「纯离线隐私锁」时自动拦截云端转发。",
                theme=self._theme,
                accessible_name="对外兼容 API 安全说明",
                parent=self,
            ),
            0,
            Qt.AlignmentFlag.AlignVCenter,
        )
        head_row.addStretch(1)
        root.addLayout(head_row)

        # Toggles
        toggles_col = QVBoxLayout()
        toggles_col.setContentsMargins(0, 0, 0, 0)
        toggles_col.setSpacing(6)

        self._expose_api_check = WieldCheckBox(
            "启用本机 OpenAI 兼容接口（/v1/*）",
            theme=self._theme,
            parent=self,
        )
        self._expose_api_check.setObjectName("SettingsCheck")
        self._expose_api_check.setMinimumSize(32, 32)
        self._expose_api_check.setChecked(True)
        self._expose_api_check.setAccessibleName("启用本机 OpenAI 兼容接口")
        self._expose_api_check.setToolTip("允许本机其他客户端通过 127.0.0.1 的 /v1/* 接口调用 Wield 网关")
        self._expose_api_check.toggled.connect(self._on_setting_changed)
        toggles_col.addWidget(self._expose_api_check)

        auth_row = QHBoxLayout()
        auth_row.setContentsMargins(0, 0, 0, 0)
        auth_row.setSpacing(4)
        self._require_api_key_check = WieldCheckBox(
            "要求 Bearer API Key 鉴权",
            theme=self._theme,
            parent=self,
        )
        self._require_api_key_check.setObjectName("SettingsCheck")
        self._require_api_key_check.setMinimumSize(32, 32)
        self._require_api_key_check.setChecked(True)
        self._require_api_key_check.setAccessibleName("要求 Bearer API Key 鉴权")
        self._require_api_key_check.setToolTip(
            "开启后所有 /v1/* 请求必须携带有效 Authorization: Bearer 密钥，未生成或错误密钥默认拒绝（401）"
        )
        self._require_api_key_check.toggled.connect(self._on_setting_changed)
        auth_row.addWidget(self._require_api_key_check, 0, Qt.AlignmentFlag.AlignVCenter)
        auth_row.addWidget(
            _make_info_tip(
                "推荐保持开启：所有 /v1/* 请求须携带有效 Authorization: Bearer 密钥，未生成或错误密钥将返回 401。",
                theme=self._theme,
                accessible_name="Bearer 鉴权说明",
                parent=self,
            ),
            0,
            Qt.AlignmentFlag.AlignVCenter,
        )
        auth_row.addStretch(1)
        toggles_col.addLayout(auth_row)
        root.addLayout(toggles_col)

        # Live loopback Base URL row
        url_col = QVBoxLayout()
        url_col.setContentsMargins(0, 2, 0, 0)
        url_col.setSpacing(6)
        url_lbl = QLabel("本机 API 根地址", self)
        url_lbl.setObjectName("SettingsFieldLabel")
        url_col.addWidget(url_lbl)

        url_row = QHBoxLayout()
        url_row.setContentsMargins(0, 0, 0, 0)
        url_row.setSpacing(8)

        self._base_url_field = QLineEdit(self._v1_base_url, self)
        self._base_url_field.setObjectName("SettingsGatewayReadonly")
        self._base_url_field.setReadOnly(True)
        self._base_url_field.setMinimumHeight(34)
        self._base_url_field.setAccessibleName("本机兼容 API 根地址")
        self._base_url_field.setToolTip("L1 本地网关正在监听的回环 OpenAI 兼容接口根地址")
        url_row.addWidget(self._base_url_field, 1)

        self._copy_url_btn = _make_section_btn(
            "复制地址",
            variant="ghost",
            size="md",
            accessible_name="复制本机兼容 API 根地址",
            tooltip="将本机 127.0.0.1 OpenAI 兼容 API 根地址复制到剪贴板",
            parent=self,
        )
        self._copy_url_btn.clicked.connect(self.copy_base_url)
        url_row.addWidget(self._copy_url_btn, 0)
        url_col.addLayout(url_row)
        root.addLayout(url_col)

        # Gateway API Key management row
        key_col = QVBoxLayout()
        key_col.setContentsMargins(0, 2, 0, 0)
        key_col.setSpacing(8)

        key_header = QHBoxLayout()
        key_header.setContentsMargins(0, 0, 0, 0)
        key_header.setSpacing(6)
        key_lbl = QLabel("网关访问密钥", self)
        key_lbl.setObjectName("SettingsFieldLabel")
        key_header.addWidget(key_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        key_header.addWidget(
            _make_info_tip(
                "高熵 wld-gw- 网关密钥仅经 AES-256-GCM 加密写入本通道 vault.enc，绝不写入 config.toml；"
                "轮换后原密钥立即失效，新密钥明文仅展示一次。",
                theme=self._theme,
                accessible_name="网关密钥安全说明",
                parent=self,
            ),
            0,
            Qt.AlignmentFlag.AlignVCenter,
        )
        key_header.addStretch(1)

        self._api_key_status_label = QLabel("未生成", self)
        self._api_key_status_label.setObjectName("SettingsKeyStatusBadge")
        self._api_key_status_label.setProperty("configured", "false")
        key_header.addWidget(self._api_key_status_label, 0, Qt.AlignmentFlag.AlignVCenter)
        key_col.addLayout(key_header)

        key_actions = QHBoxLayout()
        key_actions.setContentsMargins(0, 0, 0, 0)
        key_actions.setSpacing(8)

        self._generate_key_btn = _make_section_btn(
            "生成密钥",
            variant="secondary",
            size="md",
            accessible_name="生成或轮换本机网关 API Key",
            tooltip="生成新的高熵 wld-gw- 网关密钥并加密写入 vault.enc（原密钥将立即失效，仅展示一次）",
            parent=self,
        )
        self._generate_key_btn.clicked.connect(self.generate_or_rotate_api_key)
        key_actions.addWidget(self._generate_key_btn, 0)

        self._clear_key_btn = _make_section_btn(
            "清除密钥",
            variant="danger-ghost",
            size="md",
            accessible_name="清除本机网关 API Key",
            tooltip="从本地 vault.enc 删除网关 API Key（开启鉴权时 /v1/* 将拒绝全部请求）",
            parent=self,
        )
        self._clear_key_btn.clicked.connect(self.clear_api_key)
        key_actions.addWidget(self._clear_key_btn, 0)
        key_actions.addStretch(1)
        key_col.addLayout(key_actions)

        # One-time reveal banner (hidden until generate/rotate)
        self._new_key_banner = QFrame(self)
        self._new_key_banner.setObjectName("SettingsGatewayNewKeyBanner")
        self._new_key_banner.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._new_key_banner.setVisible(False)
        nk_layout = QVBoxLayout(self._new_key_banner)
        nk_layout.setContentsMargins(12, 10, 12, 10)
        nk_layout.setSpacing(8)

        nk_hint = QLabel(
            "新密钥仅展示这一次，请立即复制保存（已加密写入 vault.enc）：",
            self._new_key_banner,
        )
        nk_hint.setObjectName("SettingsGatewayNewKeyHint")
        nk_hint.setWordWrap(True)
        nk_layout.addWidget(nk_hint)

        nk_row = QHBoxLayout()
        nk_row.setContentsMargins(0, 0, 0, 0)
        nk_row.setSpacing(8)

        self._new_key_field = QLineEdit("", self._new_key_banner)
        self._new_key_field.setObjectName("SettingsGatewayReadonly")
        self._new_key_field.setReadOnly(True)
        self._new_key_field.setMinimumHeight(34)
        self._new_key_field.setAccessibleName("新生成的网关 API Key（仅展示一次）")
        self._new_key_field.setToolTip("新生成的网关访问密钥，隐藏或离开页面后将不再展示明文")
        nk_row.addWidget(self._new_key_field, 1)

        self._copy_new_key_btn = _make_section_btn(
            "复制新密钥",
            variant="tonal",
            size="md",
            accessible_name="复制新生成的网关 API Key",
            tooltip="将本次新生成的网关 API Key 复制到剪贴板",
            parent=self._new_key_banner,
        )
        self._copy_new_key_btn.clicked.connect(self.copy_new_api_key)
        nk_row.addWidget(self._copy_new_key_btn, 0)

        self._dismiss_new_key_btn = _make_section_btn(
            "隐藏",
            variant="ghost",
            size="md",
            accessible_name="隐藏一次性网关密钥展示区",
            tooltip="从界面清除本次新密钥明文展示（密文仍保留在 vault.enc）",
            parent=self._new_key_banner,
        )
        self._dismiss_new_key_btn.clicked.connect(self.dismiss_new_key_reveal)
        nk_row.addWidget(self._dismiss_new_key_btn, 0)

        nk_layout.addLayout(nk_row)
        key_col.addWidget(self._new_key_banner)
        root.addLayout(key_col)

        # Default gateway provider selector
        prov_col = QVBoxLayout()
        prov_col.setContentsMargins(0, 2, 0, 0)
        prov_col.setSpacing(6)
        prov_head = QHBoxLayout()
        prov_head.setContentsMargins(0, 0, 0, 0)
        prov_head.setSpacing(4)
        prov_lbl = QLabel("默认转发服务", self)
        prov_lbl.setObjectName("SettingsFieldLabel")
        prov_head.addWidget(prov_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        prov_head.addWidget(
            _make_info_tip(
                "当外部客户端请求模型名为 wield/default 时，自动路由到此 LLM 服务配置。",
                theme=self._theme,
                accessible_name="默认转发服务说明",
                parent=self,
            ),
            0,
            Qt.AlignmentFlag.AlignVCenter,
        )
        prov_head.addStretch(1)
        prov_col.addLayout(prov_head)

        self._default_provider_combo = WieldComboBox(theme=self._theme, parent=self)
        self._default_provider_combo.setObjectName("SettingsCombo")
        self._default_provider_combo.setMinimumHeight(36)
        self._default_provider_combo.setAccessibleName("对外网关默认转发 LLM 服务")
        self._default_provider_combo.setToolTip("当外部客户端请求模型名为 wield/default 时默认路由到的 LLM 服务配置")
        self._default_provider_combo.addItem("自动选择（跟随首个已启用服务）", "")
        self._default_provider_combo.currentIndexChanged.connect(self._on_setting_changed)
        prov_col.addWidget(self._default_provider_combo)
        root.addLayout(prov_col)

        # Read-only OpenAI client config snippet
        snip_col = QVBoxLayout()
        snip_col.setContentsMargins(0, 2, 0, 0)
        snip_col.setSpacing(6)

        snip_head = QHBoxLayout()
        snip_head.setContentsMargins(0, 0, 0, 0)
        snip_head.setSpacing(4)
        snip_lbl = QLabel("客户端接入示例", self)
        snip_lbl.setObjectName("SettingsFieldLabel")
        snip_head.addWidget(snip_lbl, 0, Qt.AlignmentFlag.AlignVCenter)
        snip_head.addWidget(
            _make_info_tip(
                "只读 OpenAI Python SDK 接入示例，密钥已自动脱敏为占位符，绝不直接暴露明文密钥。",
                theme=self._theme,
                accessible_name="接入示例说明",
                parent=self,
            ),
            0,
            Qt.AlignmentFlag.AlignVCenter,
        )
        snip_head.addStretch(1)

        self._copy_snippet_btn = _make_section_btn(
            "复制示例",
            variant="ghost",
            size="md",
            accessible_name="复制 OpenAI 客户端接入示例",
            tooltip="复制包含本机地址与脱敏密钥占位符的 OpenAI 客户端接入代码片段",
            parent=self,
        )
        self._copy_snippet_btn.clicked.connect(self.copy_client_snippet)
        snip_head.addWidget(self._copy_snippet_btn, 0)
        snip_col.addLayout(snip_head)

        self._snippet_viewer = QPlainTextEdit(self)
        self._snippet_viewer.setObjectName("SettingsGatewaySnippet")
        self._snippet_viewer.setReadOnly(True)
        self._snippet_viewer.setMinimumHeight(118)
        self._snippet_viewer.setMaximumHeight(140)
        self._snippet_viewer.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self._snippet_viewer.setAccessibleName("OpenAI 兼容客户端配置示例")
        self._snippet_viewer.setToolTip("仅展示脱敏密钥占位符，绝不直接明文泄露密钥")
        snip_col.addWidget(self._snippet_viewer)
        root.addLayout(snip_col)

    # ------------------------------------------------------------------
    # Theme, Lifecycle & Clipboard Helpers
    # ------------------------------------------------------------------

    def apply_theme(self) -> None:
        self.setStyleSheet(_compile_gateway_section_qss(self._theme))

    def set_clipboard_writer(self, writer: ClipboardWriter | None) -> None:
        self._clipboard_writer = writer

    def _copy_to_clipboard(self, text: str) -> None:
        if self._clipboard_writer is not None:
            self._clipboard_writer(text)
            return
        if os.environ.get("WIELD_QUIET", "").strip() == "1":
            return
        clipboard = QGuiApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(text)

    def hideEvent(self, event: QHideEvent) -> None:
        self.dismiss_new_key_reveal()
        super().hideEvent(event)

    # ------------------------------------------------------------------
    # State Sync & Config Serialization
    # ------------------------------------------------------------------

    def set_gateway_base_url(self, gateway_base_url: str) -> None:
        self._v1_base_url = _format_v1_base_url(gateway_base_url)
        self._base_url_field.setText(self._v1_base_url)
        self._base_url_field.setCursorPosition(0)
        self._refresh_snippet()

    def set_provider_options(
        self,
        providers: Sequence[tuple[str, str, bool]],
        *,
        selected_id: str | None = None,
    ) -> None:
        """Populate default gateway provider dropdown from `(provider_id, display_name, is_loopback)` tuples."""
        target_id = (
            selected_id if selected_id is not None else str(self._default_provider_combo.currentData() or "").strip()
        )
        self._syncing = True
        try:
            self._default_provider_combo.blockSignals(True)
            self._default_provider_combo.clear()
            self._default_provider_combo.addItem("自动选择（跟随首个已启用服务）", "")
            for pid, display_name, is_loopback in providers:
                label = f"{display_name}（本机回环）" if is_loopback else display_name
                self._default_provider_combo.addItem(label, pid)
            idx = self._default_provider_combo.findData(target_id)
            self._default_provider_combo.setCurrentIndex(idx if idx >= 0 else 0)
            self._default_provider_combo.blockSignals(False)
        finally:
            self._syncing = False

    def load_from_config(
        self,
        gateway_cfg: GatewayApiConfig,
        *,
        providers: Sequence[tuple[str, str, bool]],
        gateway_base_url: str = "",
    ) -> None:
        """Populate toggles and default provider from `WieldConfig.gateway` and clear any one-time reveal."""
        self.dismiss_new_key_reveal()
        self._preserved_default_model = gateway_cfg.default_model
        self._preserved_exposed_provider_ids = list(gateway_cfg.exposed_provider_ids)
        if gateway_base_url:
            self._v1_base_url = _format_v1_base_url(gateway_base_url)
            self._base_url_field.setText(self._v1_base_url)
            self._base_url_field.setCursorPosition(0)

        self._syncing = True
        try:
            self._expose_api_check.blockSignals(True)
            self._expose_api_check.setChecked(bool(gateway_cfg.expose_openai_api))
            self._expose_api_check.blockSignals(False)

            self._require_api_key_check.blockSignals(True)
            self._require_api_key_check.setChecked(bool(gateway_cfg.require_api_key))
            self._require_api_key_check.blockSignals(False)
        finally:
            self._syncing = False

        self.set_provider_options(providers, selected_id=gateway_cfg.default_provider_id)
        self._refresh_snippet()

    def build_gateway_config(self, *, valid_provider_ids: set[str] | None = None) -> GatewayApiConfig:
        """Build a validated `GatewayApiConfig` snapshot from current widget state."""
        default_pid = str(self._default_provider_combo.currentData() or "").strip()
        if valid_provider_ids is not None and default_pid and default_pid not in valid_provider_ids:
            default_pid = ""
        return GatewayApiConfig(
            expose_openai_api=bool(self._expose_api_check.isChecked()),
            require_api_key=bool(self._require_api_key_check.isChecked()),
            default_provider_id=default_pid,
            default_model=self._preserved_default_model,
            exposed_provider_ids=list(self._preserved_exposed_provider_ids),
        )

    def refresh_key_metadata(self, meta: SecretEntryMeta | None) -> None:
        if meta is not None and meta.configured:
            self._key_meta = meta
        else:
            self._key_meta = SecretEntryMeta(secret_id=GATEWAY_API_KEY_SECRET_ID, configured=False)
        self._refresh_key_ui()
        self._refresh_snippet()

    def _refresh_key_ui(self) -> None:
        if self._key_meta.configured:
            hint = self._key_meta.masked_hint or "••••"
            self._api_key_status_label.setText(f"已加密 · {hint}")
            self._api_key_status_label.setProperty("configured", "true")
            self._generate_key_btn.setText("轮换密钥")
            self._clear_key_btn.setEnabled(True)
        else:
            self._api_key_status_label.setText("未生成")
            self._api_key_status_label.setProperty("configured", "false")
            self._generate_key_btn.setText("生成密钥")
            self._clear_key_btn.setEnabled(False)
        repolish_widget(self._api_key_status_label)

    def _refresh_snippet(self) -> None:
        snippet = build_openai_client_snippet(
            self._v1_base_url,
            require_api_key=bool(self._require_api_key_check.isChecked()),
            masked_hint=self._key_meta.masked_hint if self._key_meta.configured else "",
        )
        self._snippet_viewer.setPlainText(snippet)

    def _on_setting_changed(self, *_args: object) -> None:
        if self._syncing:
            return
        self._refresh_snippet()
        self.draft_changed.emit()

    # ------------------------------------------------------------------
    # Actions: Generate / Rotate / Copy / Clear Gateway Key
    # ------------------------------------------------------------------

    def generate_or_rotate_api_key(self) -> str | None:
        """Generate a new `wld-gw-` API key, encrypt into `vault.enc`, and reveal plaintext ONCE."""
        was_configured = self._key_meta.configured
        new_key = generate_gateway_api_key()
        try:
            meta = self._vault.set_secret(GATEWAY_API_KEY_SECRET_ID, new_key)
        except VaultError as exc:
            self.vault_error.emit(exc)
            self.status_feedback.emit(
                f"生成网关密钥失败：{redact_secrets_in_text(str(exc), (new_key,))}",
                True,
            )
            return None

        self._key_meta = meta
        self._one_time_plaintext_key = new_key
        self._new_key_field.setText(new_key)
        self._new_key_field.setCursorPosition(0)
        self._new_key_banner.setVisible(True)
        self._refresh_key_ui()
        self._refresh_snippet()
        self.vault_changed.emit()
        action = "轮换" if was_configured else "生成"
        self.status_feedback.emit(
            f"已{action}本机网关 API Key（{meta.masked_hint}），请立即复制保存，页面切换后不再显示明文。",
            False,
        )
        return new_key

    def clear_api_key(self) -> bool:
        """Delete `GATEWAY_API_KEY_SECRET_ID` from `vault.enc` and wipe any one-time reveal."""
        try:
            self._vault.delete_secret(GATEWAY_API_KEY_SECRET_ID)
        except VaultError as exc:
            self.vault_error.emit(exc)
            self.status_feedback.emit(f"清除网关密钥失败：{redact_secrets_in_text(str(exc))}", True)
            return False

        self.dismiss_new_key_reveal()
        self._key_meta = SecretEntryMeta(secret_id=GATEWAY_API_KEY_SECRET_ID, configured=False)
        self._refresh_key_ui()
        self._refresh_snippet()
        self.vault_changed.emit()
        self.status_feedback.emit("已从本地密钥库清除本机网关 API Key。", False)
        return True

    def dismiss_new_key_reveal(self) -> None:
        """Clear the one-time plaintext reveal from memory and hide the reveal banner."""
        self._one_time_plaintext_key = ""
        self._new_key_field.clear()
        self._new_key_banner.setVisible(False)

    def copy_base_url(self) -> str:
        self._copy_to_clipboard(self._v1_base_url)
        self.status_feedback.emit(f"已复制本机 API 根地址：{self._v1_base_url}", False)
        return self._v1_base_url

    def copy_new_api_key(self) -> str:
        if not self._one_time_plaintext_key:
            self.status_feedback.emit("当前没有可复制的新生成密钥，请点击「轮换密钥」重新生成。", True)
            return ""
        self._copy_to_clipboard(self._one_time_plaintext_key)
        self.status_feedback.emit("已复制新生成的网关 API Key 到剪贴板。", False)
        return self._one_time_plaintext_key

    def copy_client_snippet(self) -> str:
        text = self._snippet_viewer.toPlainText()
        self._copy_to_clipboard(text)
        self.status_feedback.emit("已复制 OpenAI 兼容客户端配置示例（已脱敏）。", False)
        return text


__all__ = [
    "ClipboardWriter",
    "GatewayApiSectionWidget",
    "build_openai_client_snippet",
    "generate_gateway_api_key",
]
