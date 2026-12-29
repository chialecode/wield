"""28px global workbench status bar with Privacy Lock, live CPU/RAM/GPU metrics, and SSE event ingestion."""

from __future__ import annotations

from collections.abc import Sequence

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QProgressBar, QPushButton, QWidget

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


def _format_gb_compact(gb: float) -> str:
    val = max(0.0, float(gb))
    if val >= 100.0:
        return f"{val:.0f}"
    return f"{val:.1f}"


class GlobalStatusBar(QFrame):
    """28px always-visible bottom status bar synced with system telemetry and L1 gateway SSE events.

    Every status indicator provides icon/glyph + text + accessibleName (never color-only).
    Pane layout toggle buttons live exclusively in the top titlebar to avoid duplication.
    """

    privacy_lock_toggled = Signal(bool)
    panic_free_vram_requested = Signal()
    jobs_clicked = Signal()

    def __init__(self, *, theme: WieldTheme, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._theme = theme
        self._privacy_lock_enabled = False
        self._gateway_connected = False
        self._gateway_port = 11480
        self._active_jobs: set[str] = set()
        self._active_job_count = 0
        self._jobs_badge_managed = False
        self._active_slots: dict[str, str] = {}
        self._cpu_percent: float | None = None
        self._mem_used_gb: float = 0.0
        self._mem_total_gb: float = 0.0
        self._mem_percent: float = 0.0
        self._vram_used_mb = 0
        self._vram_total_mb = 0
        self._vram_shared_mb = 0
        self._gpu_util_percent: int | None = None
        self._gpu_name: str = ""
        self._gpu_probed = False

        self.setObjectName("WieldStatusBar")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setFixedHeight(STATUS_BAR_HEIGHT)
        self.setProperty("privacyLock", False)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 0, 12, 0)
        layout.setSpacing(10)

        # 1. Gateway status indicator (symbol + text + accessibleName)
        self._gateway_label = QLabel("○ 网关 离线", self)
        self._gateway_label.setObjectName("WieldStatusGateway")
        self._gateway_label.setProperty("gatewayState", "offline")
        self._gateway_label.setAccessibleName("本地网关状态：离线")
        self._gateway_label.setToolTip("L1 本地 AI 网关连接状态（默认 127.0.0.1:11480）")
        layout.addWidget(self._gateway_label)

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

        # 4. Real-time system CPU & RAM telemetry (replaces fixed compute mode labels)
        self._cpu_label = QLabel("CPU --%", self)
        self._cpu_label.setObjectName("WieldStatusMetricLabel")
        self._cpu_label.setProperty("metricLevel", "ok")
        self._cpu_label.setAccessibleName("CPU 占用：等待采样")
        self._cpu_label.setToolTip("本机 CPU 实时占用率")
        layout.addWidget(self._cpu_label)

        self._mem_label = QLabel("内存 --", self)
        self._mem_label.setObjectName("WieldStatusMetricLabel")
        self._mem_label.setProperty("metricLevel", "ok")
        self._mem_label.setAccessibleName("系统内存占用：等待采样")
        self._mem_label.setToolTip("本机系统内存实时占用")
        layout.addWidget(self._mem_label)

        layout.addWidget(_make_separator(self))

        # 5. GPU utilization + VRAM gauge + Panic Free VRAM button
        self._vram_bar = QProgressBar(self)
        self._vram_bar.setObjectName("WieldVramBar")
        self._vram_bar.setRange(0, 100)
        self._vram_bar.setValue(0)
        self._vram_bar.setTextVisible(False)
        self._vram_bar.setFixedSize(56, 6)
        self._vram_bar.setProperty("vramLevel", "ok")
        self._vram_bar.setAccessibleName("GPU 显存水位")
        self._vram_bar.setVisible(False)
        layout.addWidget(self._vram_bar, 0, Qt.AlignmentFlag.AlignVCenter)

        self._vram_label = QLabel("GPU --", self)
        self._vram_label.setObjectName("WieldStatusVramLabel")
        self._vram_label.setProperty("vramLevel", "ok")
        self._vram_label.setAccessibleName("显卡状态：等待采样")
        self._vram_label.setToolTip("GPU 核心占用与独立显存水位（含 Sysmem 溢出预警）")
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

        # 6. Active job queue count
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

        self._refresh_icons()
        self._theme.theme_changed.connect(self._on_theme_changed)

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
    def cpu_label(self) -> QLabel:
        return self._cpu_label

    @property
    def mem_label(self) -> QLabel:
        return self._mem_label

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
        """Update the active loaded model summary text (compact on bar, full name in tooltip)."""
        cleaned = summary.strip() or "空闲"
        display = cleaned
        if ":" in display and " " not in display:
            display = display.rsplit(":", 1)[-1]
        if len(display) > 28:
            display = display[:27] + "…"
        self._model_label.setText(f"已载: {display}")
        self._model_label.setAccessibleName(f"当前驻留模型：{cleaned}")
        self._model_label.setToolTip(f"当前由 L1 网关托管的模型：{cleaned}")

    def set_system_metrics(
        self,
        cpu_percent: float | None,
        mem_used_gb: float,
        mem_total_gb: float,
        *,
        mem_percent: float = 0.0,
    ) -> None:
        """Update live CPU and system RAM telemetry indicators."""
        self._cpu_percent = None if cpu_percent is None else max(0.0, min(100.0, float(cpu_percent)))
        self._mem_used_gb = max(0.0, float(mem_used_gb))
        self._mem_total_gb = max(0.0, float(mem_total_gb))
        self._mem_percent = max(0.0, min(100.0, float(mem_percent)))

        if self._cpu_percent is None:
            self._cpu_label.setText("CPU --%")
            self._cpu_label.setProperty("metricLevel", "ok")
            self._cpu_label.setAccessibleName("CPU 占用：等待采样")
            self._cpu_label.setToolTip("本机 CPU 实时占用率")
        else:
            cpu_int = round(self._cpu_percent)
            cpu_level = "err" if cpu_int >= 92 else ("warn" if cpu_int >= 80 else "ok")
            self._cpu_label.setText(f"CPU {cpu_int}%")
            self._cpu_label.setProperty("metricLevel", cpu_level)
            cpu_desc = f"CPU 实时占用 {cpu_int}%"
            self._cpu_label.setAccessibleName(cpu_desc)
            self._cpu_label.setToolTip(cpu_desc)
        repolish_widget(self._cpu_label)

        if self._mem_total_gb <= 0.0:
            self._mem_label.setText("内存 --")
            self._mem_label.setProperty("metricLevel", "ok")
            self._mem_label.setAccessibleName("系统内存占用：等待采样")
            self._mem_label.setToolTip("本机系统内存实时占用")
        else:
            pct = round(self._mem_percent if self._mem_percent > 0 else (self._mem_used_gb / self._mem_total_gb) * 100)
            mem_level = "err" if pct >= 92 else ("warn" if pct >= 82 else "ok")
            used_str = _format_gb_compact(self._mem_used_gb)
            total_str = _format_gb_compact(self._mem_total_gb)
            self._mem_label.setText(f"内存 {used_str}/{total_str}G")
            self._mem_label.setProperty("metricLevel", mem_level)
            mem_desc = f"系统内存占用 {used_str} GB / {total_str} GB（{pct}%）"
            self._mem_label.setAccessibleName(mem_desc)
            self._mem_label.setToolTip(mem_desc)
        repolish_widget(self._mem_label)

    def set_vram_usage(
        self,
        used_mb: int,
        total_mb: int,
        *,
        shared_used_mb: int = 0,
        active_slots: Sequence[str] = (),
        gpu_util_percent: int | None = None,
        gpu_name: str = "",
        gpu_available: bool | None = None,
    ) -> None:
        """Update GPU utilization & VRAM guardrail bar (green/yellow/red + Sysmem warning, never 'CPU 模式')."""
        self._vram_used_mb = max(0, int(used_mb))
        self._vram_total_mb = max(0, int(total_mb))
        self._vram_shared_mb = max(0, int(shared_used_mb))
        if gpu_util_percent is not None:
            self._gpu_util_percent = max(0, min(100, int(gpu_util_percent)))
        elif self._vram_total_mb <= 0:
            self._gpu_util_percent = None
        if gpu_name.strip():
            self._gpu_name = gpu_name.strip()
        self._gpu_probed = True

        has_gpu = self._vram_total_mb > 0 and (gpu_available is not False)
        if not has_gpu:
            self._vram_bar.setValue(0)
            self._vram_bar.setProperty("vramLevel", "ok")
            self._vram_bar.setVisible(False)
            self._vram_label.setText("GPU 无独显")
            self._vram_label.setProperty("vramLevel", "ok")
            no_gpu_desc = "未检测到独立显卡或驱动遥测不可用"
            self._vram_label.setAccessibleName(no_gpu_desc)
            self._vram_label.setToolTip(no_gpu_desc)
            self._vram_bar.setAccessibleName(no_gpu_desc)
        else:
            ratio = min(1.0, self._vram_used_mb / float(self._vram_total_mb))
            pct = round(ratio * 100)
            used_gb = self._vram_used_mb / 1024.0
            total_gb = self._vram_total_mb / 1024.0
            sysmem_overflow = self._vram_shared_mb >= SYSMEM_OVERFLOW_WARN_MB

            if ratio >= 0.90:
                level = "err"
                tag = " [紧张]"
            elif ratio >= 0.75 or sysmem_overflow:
                level = "warn"
                tag = " [偏高]"
            else:
                level = "ok"
                tag = ""

            overflow_suffix = " Sysmem!" if sysmem_overflow else ""
            if self._gpu_util_percent is not None:
                text = f"GPU {self._gpu_util_percent}% · {used_gb:.1f}/{total_gb:.1f}G{tag}{overflow_suffix}"
            else:
                text = f"GPU {used_gb:.1f}/{total_gb:.1f}G{tag}{overflow_suffix}"

            self._vram_bar.setVisible(True)
            self._vram_bar.setValue(pct)
            self._vram_bar.setProperty("vramLevel", level)
            self._vram_label.setText(text)
            self._vram_label.setProperty("vramLevel", level)

            parts: list[str] = []
            if self._gpu_name:
                parts.append(self._gpu_name)
            if self._gpu_util_percent is not None:
                parts.append(f"核心占用 {self._gpu_util_percent}%")
            parts.append(f"显存 {used_gb:.1f} GB / {total_gb:.1f} GB（{pct}%）")
            if sysmem_overflow:
                parts.append(f"检测到共享内存溢出 {self._vram_shared_mb} MB")
            accessible = " · ".join(parts)
            self._vram_label.setAccessibleName(accessible)
            self._vram_bar.setAccessibleName(accessible)
            self._vram_label.setToolTip(accessible)

        repolish_widget(self._vram_bar)
        repolish_widget(self._vram_label)

        if active_slots:
            self.set_active_model(", ".join(active_slots))

    def set_jobs_badge_managed(self, managed: bool) -> None:
        """When True, `WieldDesktopShell` exclusively owns `后台: N` count & tooltip."""
        self._jobs_badge_managed = bool(managed)

    @property
    def gateway_active_job_count(self) -> int:
        return len(self._active_jobs)

    def set_active_jobs(self, count: int, *, tooltip: str | None = None) -> None:
        """Update active background job queue counter and optional breakdown tooltip."""
        clamped = max(0, int(count))
        self._active_job_count = clamped
        next_text = f"后台: {clamped}"
        if self._jobs_button.text() != next_text:
            self._jobs_button.setText(next_text)
        next_accessible = f"后台活跃与排队任务：{clamped}（点击打开任务队列）"
        if self._jobs_button.accessibleName() != next_accessible:
            self._jobs_button.setAccessibleName(next_accessible)
        next_tooltip = tooltip if tooltip else f"当前后台活跃与排队任务：{clamped}（点击打开任务队列管理页）"
        if self._jobs_button.toolTip() != next_tooltip:
            self._jobs_button.setToolTip(next_tooltip)
        has_active = clamped > 0
        if bool(self._jobs_button.property("hasActiveJobs")) != has_active:
            self._jobs_button.setProperty("hasActiveJobs", has_active)
            repolish_widget(self._jobs_button)

    def apply_gateway_event(self, event: GatewayEvent) -> None:
        """Ingest a typed `wield.sdk.events.GatewayEvent` from L1 SSE and update status widgets."""
        payload = event.payload
        if isinstance(payload, VramTelemetryEvent):
            self.set_vram_usage(
                payload.dedicated_used_mb,
                payload.dedicated_total_mb,
                shared_used_mb=payload.shared_used_mb,
                active_slots=payload.active_slots,
                gpu_util_percent=payload.gpu_util_percent,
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
            if not self._jobs_badge_managed:
                self.set_active_jobs(len(self._active_jobs))
        elif isinstance(payload, (AsrJobCompletedEvent, AsrJobFailedEvent)):
            self._active_jobs.discard(payload.job_id)
            if not self._jobs_badge_managed:
                self.set_active_jobs(len(self._active_jobs))
