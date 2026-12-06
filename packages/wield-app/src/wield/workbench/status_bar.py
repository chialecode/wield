"""28px global workbench status bar with Privacy Lock, VRAM guardrail, and SSE event ingestion."""

from __future__ import annotations

from collections.abc import Sequence

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QProgressBar, QPushButton, QToolButton, QWidget

from wield.sdk.events import (
    AsrJobCompletedEvent,
    AsrJobFailedEvent,
    AsrJobStartedEvent,
    GatewayEvent,
    PrivacyLockChangedEvent,
    SlotStateChangedEvent,
    VramTelemetryEvent,
)
from wield.ui_kit.icons import make_tinted_icon
from wield.ui_kit.theme import WieldTheme
from wield.ui_kit.widgets import make_theme_icon_resolver, repolish_widget

STATUS_BAR_HEIGHT = 28
SYSMEM_OVERFLOW_WARN_MB = 512


def _make_separator(parent: QWidget) -> QFrame:
    sep = QFrame(parent)
    sep.setObjectName("WieldStatusSep")
    sep.setFrameShape(QFrame.Shape.NoFrame)
    sep.setFixedWidth(1)
    return sep


class GlobalStatusBar(QFrame):
    """28px always-visible bottom status bar synced with L1 gateway SSE events.

    Every status indicator provides icon/glyph + text + accessibleName (never color-only).
    """

    privacy_lock_toggled = Signal(bool)
    panic_free_vram_requested = Signal()
    jobs_clicked = Signal()
    left_pane_toggle_requested = Signal()
    bottom_pane_toggle_requested = Signal()
    right_pane_toggle_requested = Signal()

    def __init__(self, *, theme: WieldTheme, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme
        self._privacy_lock_enabled = False
        self._gateway_connected = False
        self._gateway_port = 11480
        self._active_jobs: set[str] = set()
        self._active_job_count = 0
        self._active_slots: dict[str, str] = {}
        self._vram_used_mb = 0
        self._vram_total_mb = 0
        self._vram_shared_mb = 0

        self.setObjectName("WieldStatusBar")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setFixedHeight(STATUS_BAR_HEIGHT)
        self.setProperty("privacyLock", False)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 0, 8, 0)
        layout.setSpacing(8)

        # 1. Gateway status indicator (symbol + text + accessibleName)
        self._gateway_label = QLabel("○ 网关 离线", self)
        self._gateway_label.setObjectName("WieldStatusGateway")
        self._gateway_label.setProperty("gatewayState", "offline")
        self._gateway_label.setAccessibleName("本地网关状态：离线")
        self._gateway_label.setToolTip("L1 本地 AI 网关连接状态（默认 127.0.0.1:11480）")
        layout.addWidget(self._gateway_label)

        layout.addWidget(_make_separator(self))

        # 2. 1-click Offline Privacy Lock toggle button (icon + text + teal highlight)
        self._privacy_button = QPushButton("在线模式", self)
        self._privacy_button.setObjectName("WieldPrivacyLockButton")
        self._privacy_button.setCheckable(True)
        self._privacy_button.setChecked(False)
        self._privacy_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._privacy_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._privacy_button.setFixedHeight(22)
        self._privacy_button.setIconSize(QSize(13, 13))
        self._privacy_button.setProperty("privacyLock", False)
        self._privacy_button.setAccessibleName("纯离线隐私锁：已关闭")
        self._privacy_button.setAccessibleDescription("一键开启后在传输层物理阻断所有非回环网络请求")
        self._privacy_button.setToolTip("纯离线隐私锁（关闭）：点击立即切换为全局纯离线模式")
        self._privacy_button.clicked.connect(self._on_privacy_clicked)
        layout.addWidget(self._privacy_button)

        layout.addWidget(_make_separator(self))

        # 3. Active model summary
        self._model_label = QLabel("已载: 空闲", self)
        self._model_label.setObjectName("WieldStatusModel")
        self._model_label.setAccessibleName("当前驻留模型：空闲")
        self._model_label.setToolTip("当前由 L1 网关托管的本地算力模型摘要")
        layout.addWidget(self._model_label)

        layout.addStretch(1)

        # 4. VRAM gauge + label + Panic Free VRAM button
        self._vram_bar = QProgressBar(self)
        self._vram_bar.setObjectName("WieldVramBar")
        self._vram_bar.setRange(0, 100)
        self._vram_bar.setValue(0)
        self._vram_bar.setTextVisible(False)
        self._vram_bar.setFixedSize(68, 8)
        self._vram_bar.setProperty("vramLevel", "ok")
        self._vram_bar.setAccessibleName("GPU 显存水位")
        layout.addWidget(self._vram_bar, 0, Qt.AlignmentFlag.AlignVCenter)

        self._vram_label = QLabel("CPU 模式", self)
        self._vram_label.setObjectName("WieldStatusVramLabel")
        self._vram_label.setProperty("vramLevel", "ok")
        self._vram_label.setAccessibleName("显存状态：CPU 模式")
        self._vram_label.setToolTip("GPU 独显与共享内存水位（含 Sysmem 溢出预警）")
        layout.addWidget(self._vram_label)

        self._panic_vram_button = QPushButton("清显存", self)
        self._panic_vram_button.setObjectName("WieldPanicVramButton")
        self._panic_vram_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._panic_vram_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._panic_vram_button.setFixedHeight(22)
        self._panic_vram_button.setIconSize(QSize(13, 13))
        self._panic_vram_button.setAccessibleName("一键释放显存")
        self._panic_vram_button.setAccessibleDescription("立即终止全部受管算力槽位并确定性归还显存")
        self._panic_vram_button.setToolTip("一键释放显存（Panic Free VRAM）")
        self._panic_vram_button.clicked.connect(self.panic_free_vram_requested.emit)
        layout.addWidget(self._panic_vram_button)

        layout.addWidget(_make_separator(self))

        # 5. Active job queue count
        self._jobs_button = QPushButton("后台: 0", self)
        self._jobs_button.setObjectName("WieldStatusJobsButton")
        self._jobs_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._jobs_button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self._jobs_button.setFixedHeight(22)
        self._jobs_button.setProperty("hasActiveJobs", False)
        self._jobs_button.setAccessibleName("后台活跃任务：0")
        self._jobs_button.setToolTip("当前活跃的后台转写、下载或推理任务数")
        self._jobs_button.clicked.connect(self.jobs_clicked.emit)
        layout.addWidget(self._jobs_button)

        layout.addWidget(_make_separator(self))

        # 6. Quick pane toggle buttons
        self._left_pane_btn = self._create_pane_toggle(
            "sidebar_left",
            "状态栏：切换左侧边栏",
            "切换左侧边栏 (Ctrl+B)",
            self.left_pane_toggle_requested.emit,
        )
        self._bottom_pane_btn = self._create_pane_toggle(
            "bottom_panel",
            "状态栏：切换底部控制栏",
            "切换底部控制栏 (Ctrl+J)",
            self.bottom_pane_toggle_requested.emit,
        )
        self._right_pane_btn = self._create_pane_toggle(
            "sidebar_right",
            "状态栏：切换右侧边栏",
            "切换右侧边栏 (Ctrl+Alt+B)",
            self.right_pane_toggle_requested.emit,
        )
        layout.addWidget(self._left_pane_btn)
        layout.addWidget(self._bottom_pane_btn)
        layout.addWidget(self._right_pane_btn)

        self._refresh_icons()
        self._theme.theme_changed.connect(self._on_theme_changed)

    def _create_pane_toggle(
        self,
        icon_name: str,
        accessible_name: str,
        tooltip: str,
        callback: object,
    ) -> QToolButton:
        btn = QToolButton(self)
        btn.setObjectName("WieldStatusPaneButton")
        btn.setCheckable(True)
        btn.setChecked(True)
        btn.setCursor(Qt.CursorShape.PointingHandCursor)
        btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        btn.setFixedSize(24, 22)
        btn.setIconSize(QSize(13, 13))
        btn.setAccessibleName(accessible_name)
        btn.setAccessibleDescription(tooltip)
        btn.setToolTip(tooltip)
        btn.setProperty("wieldIconName", icon_name)
        if callable(callback):
            btn.clicked.connect(callback)
        return btn

    @property
    def privacy_lock_enabled(self) -> bool:
        return self._privacy_lock_enabled

    @property
    def active_job_count(self) -> int:
        return self._active_job_count

    @property
    def gateway_label(self) -> QLabel:
        return self._gateway_label

    @property
    def privacy_button(self) -> QPushButton:
        return self._privacy_button

    @property
    def model_label(self) -> QLabel:
        return self._model_label

    @property
    def vram_bar(self) -> QProgressBar:
        return self._vram_bar

    @property
    def vram_label(self) -> QLabel:
        return self._vram_label

    @property
    def panic_vram_button(self) -> QPushButton:
        return self._panic_vram_button

    @property
    def jobs_button(self) -> QPushButton:
        return self._jobs_button

    def _refresh_icons(self) -> None:
        tokens = self._theme.tokens
        if self._privacy_lock_enabled:
            self._privacy_button.setIcon(make_tinted_icon("lock", tokens.status_offline_lock))
        else:
            self._privacy_button.setIcon(
                make_tinted_icon("unlock", make_theme_icon_resolver(self._theme, normal_attr="text_secondary"))
            )

        self._panic_vram_button.setIcon(
            make_tinted_icon(
                "vram",
                make_theme_icon_resolver(
                    self._theme,
                    normal_attr="text_secondary",
                    active_attr="status_err",
                ),
            )
        )

        for btn in (self._left_pane_btn, self._bottom_pane_btn, self._right_pane_btn):
            icon_name = str(btn.property("wieldIconName"))
            resolver = make_theme_icon_resolver(
                self._theme,
                normal_attr="text_secondary",
                active_attr="text_primary",
                checked_attr="text_primary",
                checked_getter=btn.isChecked,
            )
            btn.setIcon(make_tinted_icon(icon_name, resolver))
            btn.update()

    def _on_theme_changed(self, _resolved: str) -> None:
        self._refresh_icons()
        repolish_widget(self)

    def _on_privacy_clicked(self, checked: bool) -> None:
        self.set_privacy_lock(checked, emit_signal=True)

    def set_gateway_status(
        self,
        connected: bool,
        *,
        host: str = "127.0.0.1",
        port: int = 11480,
        state: str | None = None,
    ) -> None:
        """Update gateway endpoint address and health state (symbol + text + accessibleName)."""
        self._gateway_connected = connected
        self._gateway_port = port
        resolved_state = state if state is not None else ("online" if connected else "offline")
        if resolved_state == "online":
            text = f"● 网关 :{port}"
            accessible = f"本地网关已连接：{host}:{port}"
        elif resolved_state == "connecting":
            text = f"◐ 网关 :{port}"
            accessible = f"本地网关正在连接：{host}:{port}"
        elif resolved_state == "error":
            text = "× 网关 异常"
            accessible = f"本地网关异常：{host}:{port}"
        else:
            text = "○ 网关 离线"
            accessible = "本地网关状态：离线"

        self._gateway_label.setText(text)
        self._gateway_label.setProperty("gatewayState", resolved_state)
        self._gateway_label.setAccessibleName(accessible)
        self._gateway_label.setToolTip(accessible)
        repolish_widget(self._gateway_label)

    def set_privacy_lock(self, enabled: bool, *, emit_signal: bool = False) -> None:
        """Update global Offline Privacy Lock visual state (teal icon + text + accessibleName)."""
        flag = bool(enabled)
        changed = self._privacy_lock_enabled != flag
        self._privacy_lock_enabled = flag

        self._privacy_button.blockSignals(True)
        self._privacy_button.setChecked(flag)
        self._privacy_button.blockSignals(False)

        if flag:
            self._privacy_button.setText("纯离线锁")
            self._privacy_button.setAccessibleName("纯离线隐私锁：已开启")
            self._privacy_button.setToolTip("纯离线隐私锁已开启（已物理阻断非回环请求）：点击解锁")
        else:
            self._privacy_button.setText("在线模式")
            self._privacy_button.setAccessibleName("纯离线隐私锁：已关闭")
            self._privacy_button.setToolTip("纯离线隐私锁（关闭）：点击立即切换为全局纯离线模式")

        self.setProperty("privacyLock", flag)
        self._privacy_button.setProperty("privacyLock", flag)
        self._refresh_icons()
        repolish_widget(self._privacy_button)
        repolish_widget(self)

        if emit_signal and changed:
            self.privacy_lock_toggled.emit(flag)

    def set_active_model(self, summary: str) -> None:
        """Update the active loaded model summary text."""
        cleaned = summary.strip() or "空闲"
        self._model_label.setText(f"已载: {cleaned}")
        self._model_label.setAccessibleName(f"当前驻留模型：{cleaned}")
        self._model_label.setToolTip(f"当前由 L1 网关托管的模型：{cleaned}")

    def set_vram_usage(
        self,
        used_mb: int,
        total_mb: int,
        *,
        shared_used_mb: int = 0,
        active_slots: Sequence[str] = (),
    ) -> None:
        """Update VRAM guardrail progress bar and text (green/yellow/red + glyph + Sysmem warning)."""
        self._vram_used_mb = max(0, int(used_mb))
        self._vram_total_mb = max(0, int(total_mb))
        self._vram_shared_mb = max(0, int(shared_used_mb))

        if self._vram_total_mb <= 0:
            self._vram_bar.setValue(0)
            self._vram_bar.setProperty("vramLevel", "ok")
            self._vram_label.setText("CPU 模式")
            self._vram_label.setProperty("vramLevel", "ok")
            self._vram_label.setAccessibleName("显存状态：CPU 模式（未检测到独立显存）")
            self._vram_bar.setAccessibleName("显存水位：CPU 模式")
        else:
            ratio = min(1.0, self._vram_used_mb / float(self._vram_total_mb))
            pct = round(ratio * 100)
            used_gb = self._vram_used_mb / 1024.0
            total_gb = self._vram_total_mb / 1024.0
            sysmem_overflow = self._vram_shared_mb >= SYSMEM_OVERFLOW_WARN_MB

            if ratio >= 0.90:
                level = "err"
                tag = "[紧张]"
            elif ratio >= 0.75 or sysmem_overflow:
                level = "warn"
                tag = "[偏高]"
            else:
                level = "ok"
                tag = "[正常]"

            overflow_suffix = " Sysmem!" if sysmem_overflow else ""
            text = f"VRAM {used_gb:.1f}/{total_gb:.1f}G {tag}{overflow_suffix}"
            self._vram_bar.setValue(pct)
            self._vram_bar.setProperty("vramLevel", level)
            self._vram_label.setText(text)
            self._vram_label.setProperty("vramLevel", level)
            accessible = f"显存占用 {used_gb:.1f} GB / {total_gb:.1f} GB（{pct}%）"
            if sysmem_overflow:
                accessible += f"，检测到共享内存溢出 {self._vram_shared_mb} MB"
            self._vram_label.setAccessibleName(accessible)
            self._vram_bar.setAccessibleName(accessible)
            self._vram_label.setToolTip(accessible)

        repolish_widget(self._vram_bar)
        repolish_widget(self._vram_label)

        if active_slots:
            self.set_active_model(", ".join(active_slots))

    def set_active_jobs(self, count: int) -> None:
        """Update active background job queue counter."""
        clamped = max(0, int(count))
        self._active_job_count = clamped
        self._jobs_button.setText(f"后台: {clamped}")
        self._jobs_button.setProperty("hasActiveJobs", clamped > 0)
        self._jobs_button.setAccessibleName(f"后台活跃任务：{clamped}")
        repolish_widget(self._jobs_button)

    def sync_pane_toggle_states(
        self,
        *,
        left_visible: bool,
        left_enabled: bool,
        bottom_visible: bool,
        bottom_enabled: bool,
        right_visible: bool,
        right_enabled: bool,
    ) -> None:
        """Keep status bar quick pane toggle buttons synchronized with `MainDockWindow`."""
        for btn, visible, enabled in (
            (self._left_pane_btn, left_visible, left_enabled),
            (self._bottom_pane_btn, bottom_visible, bottom_enabled),
            (self._right_pane_btn, right_visible, right_enabled),
        ):
            btn.blockSignals(True)
            btn.setEnabled(enabled)
            btn.setChecked(visible and enabled)
            btn.blockSignals(False)
        self._refresh_icons()

    def apply_gateway_event(self, event: GatewayEvent) -> None:
        """Ingest a typed `wield.sdk.events.GatewayEvent` from L1 SSE and update status widgets."""
        payload = event.payload
        if isinstance(payload, VramTelemetryEvent):
            self.set_vram_usage(
                payload.dedicated_used_mb,
                payload.dedicated_total_mb,
                shared_used_mb=payload.shared_used_mb,
                active_slots=payload.active_slots,
            )
            if not payload.active_slots:
                self._active_slots.clear()
                self.set_active_model("空闲")
        elif isinstance(payload, PrivacyLockChangedEvent):
            self.set_privacy_lock(payload.enabled, emit_signal=False)
        elif isinstance(payload, SlotStateChangedEvent):
            if payload.state in ("loading", "ready", "busy", "idle"):
                self._active_slots[payload.slot_id] = payload.capability or payload.slot_id
            else:
                self._active_slots.pop(payload.slot_id, None)
            self.set_active_model(", ".join(self._active_slots.values()) if self._active_slots else "空闲")
        elif isinstance(payload, AsrJobStartedEvent):
            self._active_jobs.add(payload.job_id)
            self.set_active_jobs(len(self._active_jobs))
        elif isinstance(payload, (AsrJobCompletedEvent, AsrJobFailedEvent)):
            self._active_jobs.discard(payload.job_id)
            self.set_active_jobs(len(self._active_jobs))
