"""Offscreen Qt widget tests for Wield's 5-region `MainDockWindow` and `GlobalStatusBar`.

Note: `wield.ui_kit` and `wield.workbench` import `PySide6` and are imported lazily inside
test functions so pytest collection never pulls `PySide6` into pure-Python tests.
"""

from __future__ import annotations

import os
import sys
from typing import TYPE_CHECKING, cast

import pytest

from wield.platform import (
    HTBOTTOM,
    HTBOTTOMLEFT,
    HTBOTTOMRIGHT,
    HTCAPTION,
    HTCLIENT,
    HTLEFT,
    HTMAXBUTTON,
    HTRIGHT,
    HTTOP,
    HTTOPLEFT,
    HTTOPRIGHT,
    NullWindowChromeBackend,
    PhysicalRect,
)
from wield.sdk.events import (
    AsrJobCompletedEvent,
    AsrJobStartedEvent,
    GatewayEvent,
    GatewayEventKind,
    PrivacyLockChangedEvent,
    SlotStateChangedEvent,
    VramTelemetryEvent,
)

if TYPE_CHECKING:
    from wield.workbench import MainDockWindow


class _FakeHitTestBackend(NullWindowChromeBackend):
    """Test double simulating a live Win11 HWND geometry at 150% DPI for `WM_NCHITTEST` verification."""

    def __init__(
        self,
        win_rect: PhysicalRect,
        *,
        dpi: int = 144,
        maximized: bool = False,
        client_origin: tuple[int, int] | None = None,
    ) -> None:
        self._win_rect = win_rect
        self._dpi = dpi
        self._maximized = maximized
        self._client_origin = client_origin

    @property
    def is_supported(self) -> bool:
        return True

    @property
    def is_windows_11(self) -> bool:
        return True

    def is_valid_window(self, hwnd: int) -> bool:
        return False  # Do not call real Win32 APIs during offscreen showEvent

    def get_window_rect(self, hwnd: int) -> PhysicalRect | None:
        return self._win_rect

    def get_client_origin_screen(self, hwnd: int) -> tuple[int, int] | None:
        if self._client_origin is not None:
            return self._client_origin
        return (self._win_rect.left, self._win_rect.top)

    def get_window_dpi(self, hwnd: int) -> int:
        return self._dpi

    def is_maximized(self, hwnd: int) -> bool:
        return self._maximized


@pytest.fixture(scope="module")
def qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    os.environ.setdefault("WIELD_QUIET", "1")
    try:
        from PySide6.QtWidgets import QApplication
    except ImportError as exc:
        msg = str(exc)
        if sys.platform.startswith("linux") and ("libEGL.so.1" in msg or "libGL.so.1" in msg):
            pytest.skip(f"headless Linux runner lacks OpenGL/EGL shared library required by PySide6: {msg}")
        raise

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return cast(QApplication, app)


def _register_standard_modules(win: MainDockWindow):
    from PySide6.QtWidgets import QLabel

    sub_left = QLabel("录播目录树")
    sub_main = QLabel("内嵌 mpv 视口")
    sub_right = QLabel("流式字幕时间轴")
    sub_bottom = QLabel("播放控制条")
    sub_bottom.setFixedHeight(52)
    win.register_module(
        "subtitle_studio",
        "字幕工坊",
        "subtitle_studio",
        main_widget=sub_main,
        left_sidebar=sub_left,
        right_sidebar=sub_right,
        bottom_bar=sub_bottom,
        position="top",
    )

    hub_left = QLabel("资产分类树")
    hub_main = QLabel("模型与组件下载管理")
    win.register_module(
        "model_hub",
        "模型与组件中心",
        "model_hub",
        main_widget=hub_main,
        left_sidebar=hub_left,
        right_sidebar=None,
        bottom_bar=None,
        position="top",
    )

    settings_main = QLabel("统一设置中心")
    win.register_module(
        "settings_center",
        "设置",
        "settings_center",
        main_widget=settings_main,
        left_sidebar=None,
        right_sidebar=None,
        bottom_bar=None,
        position="bottom",
    )
    return {
        "sub_left": sub_left,
        "sub_main": sub_main,
        "sub_right": sub_right,
        "sub_bottom": sub_bottom,
        "hub_left": hub_left,
        "hub_main": hub_main,
        "settings_main": settings_main,
    }


@pytest.mark.gui
def test_main_dock_geometry_regions_and_registration_contract(qapp) -> None:
    from PySide6.QtWidgets import QLabel

    from wield.ui_kit.theme import WieldTheme
    from wield.workbench import (
        ACTIVITY_RAIL_WIDTH,
        MIN_WINDOW_HEIGHT,
        MIN_WINDOW_WIDTH,
        STATUS_BAR_HEIGHT,
        TITLEBAR_HEIGHT,
        MainDockWindow,
    )

    theme = WieldTheme(mode="dark", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
    win = MainDockWindow(theme=theme, chrome_backend=NullWindowChromeBackend())
    _register_standard_modules(win)
    win.show()
    qapp.processEvents()

    assert win.minimumWidth() == MIN_WINDOW_WIDTH == 960
    assert win.minimumHeight() == MIN_WINDOW_HEIGHT == 640
    assert win.titlebar.height() == TITLEBAR_HEIGHT == 40
    assert win.activity_rail.width() == ACTIVITY_RAIL_WIDTH == 52
    assert win.status_bar.height() == STATUS_BAR_HEIGHT == 28

    # ALL-CAPS brand title and zero DEV banner in titlebar (docs/ui.md#layout, DEC-024)
    assert win._brand_title_label.text() == "WIELD"
    assert win.windowTitle() == "WIELD — 字幕工坊"
    for label in win.titlebar.findChildren(QLabel):
        assert "DEV" not in label.text().upper()

    # Optional dev channel window title prefix keeps titlebar brand strictly ALL-CAPS "WIELD"
    dev_win = MainDockWindow(
        theme=theme,
        chrome_backend=NullWindowChromeBackend(),
        window_title_prefix="WIELD Sandbox",
    )
    assert dev_win.windowTitle() == "WIELD Sandbox"
    assert dev_win._brand_title_label.text() == "WIELD"
    dev_win.close()
    dev_win.deleteLater()

    assert win.registered_module_ids() == ("subtitle_studio", "model_hub", "settings_center")
    assert win.active_module_id == "subtitle_studio"
    assert win.is_left_sidebar_visible() is True
    assert win.is_right_sidebar_visible() is True
    assert win.is_bottom_bar_visible() is True
    assert win.bottom_bar_frame.height() >= 52
    # Bottom-bar layout toggle button is temporarily hidden in the titlebar while left/right stay visible.
    assert win._left_toggle_btn.isVisibleTo(win) is True
    assert win._right_toggle_btn.isVisibleTo(win) is True
    assert win._bottom_toggle_btn.isVisibleTo(win) is False

    # Validation guards
    with pytest.raises(ValueError):
        win.register_module("", "空", "folder", main_widget=QLabel("x"))
    with pytest.raises(ValueError):
        win.register_module("subtitle_studio", "重复", "folder", main_widget=QLabel("x"))
    with pytest.raises(KeyError):
        win.activate_module("nonexistent_module")

    win.close()
    win.deleteLater()


@pytest.mark.gui
def test_fixed_standalone_titlebar_actions_respect_manifest(qapp) -> None:
    from wield.ui_kit.theme import WieldTheme
    from wield.workbench import MainDockWindow

    theme = WieldTheme(mode="dark", use_system_accent=False, chrome_backend=NullWindowChromeBackend())

    # MVP-1 default: titlebar hides inactive standalone placeholder buttons to stay ultra-clean
    default_win = MainDockWindow(theme=theme, chrome_backend=NullWindowChromeBackend())
    _register_standard_modules(default_win)
    default_win.show()
    qapp.processEvents()
    assert default_win.active_module_id == "subtitle_studio"
    assert default_win.show_standalone_actions is False
    assert default_win.standalone_actions_visible is False
    default_win.close()
    default_win.deleteLater()

    # V1 opt-in (`show_standalone_actions=True`): strictly gated by fixed ToolManifest
    win = MainDockWindow(theme=theme, chrome_backend=NullWindowChromeBackend(), show_standalone_actions=True)
    _register_standard_modules(win)
    win.show()
    qapp.processEvents()

    # subtitle_studio is in the official fixed standalone list (detached_and_direct)
    assert win.active_module_id == "subtitle_studio"
    assert win.standalone_actions_visible is True

    detached: list[str] = []
    shortcuts: list[str] = []
    cli_infos: list[str] = []
    win.detach_requested.connect(detached.append)
    win.shortcut_requested.connect(shortcuts.append)
    win.cli_uri_info_requested.connect(cli_infos.append)

    win._detach_button.click()
    win._shortcut_button.click()
    win._cli_uri_button.click()
    assert detached == ["subtitle_studio"]
    assert shortcuts == ["subtitle_studio"]
    assert cli_infos == ["subtitle_studio"]

    # model_hub and settings_center are dock_only -> standalone strip MUST hide
    win.activate_module("model_hub")
    assert win.standalone_actions_visible is False

    win.activate_module("settings_center")
    assert win.standalone_actions_visible is False

    win.activate_module("subtitle_studio")
    assert win.standalone_actions_visible is True

    win.close()
    win.deleteLater()


@pytest.mark.gui
def test_collapsible_sidebars_and_per_module_bottom_bar_independence(qapp) -> None:
    from PySide6.QtWidgets import QLabel

    from wield.ui_kit.theme import WieldTheme
    from wield.workbench import MainDockWindow

    theme = WieldTheme(mode="dark", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
    win = MainDockWindow(theme=theme, chrome_backend=NullWindowChromeBackend())
    _register_standard_modules(win)
    win.register_module(
        "ai_workbench",
        "大模型工作台",
        "search",
        main_widget=QLabel("对话流"),
        left_sidebar=QLabel("会话列表"),
        right_sidebar=None,
        bottom_bar=QLabel("输入指令栏"),
        position="top",
    )
    win.show()
    qapp.processEvents()

    left_events: list[bool] = []
    right_events: list[bool] = []
    bottom_events: list[tuple[str, bool]] = []
    win.left_sidebar_toggled.connect(left_events.append)
    win.right_sidebar_toggled.connect(right_events.append)
    win.bottom_bar_toggled.connect(lambda mid, vis: bottom_events.append((mid, vis)))

    # Toggle left & right sidebars
    assert win.toggle_left_sidebar() is False
    assert win.is_left_sidebar_visible() is False
    assert win.toggle_left_sidebar() is True
    assert win.is_left_sidebar_visible() is True
    assert left_events == [False, True]

    assert win.toggle_right_sidebar() is False
    assert win.is_right_sidebar_visible() is False
    assert win.toggle_right_sidebar() is True
    assert win.is_right_sidebar_visible() is True
    assert right_events == [False, True]

    # Switching to model_hub (no right sidebar, no bottom bar) hides those regions cleanly
    win.activate_module("model_hub")
    assert win.is_left_sidebar_visible() is True
    assert win.is_right_sidebar_visible() is False
    assert win.is_bottom_bar_visible() is False

    # Per-module bottom bar visibility independence
    win.activate_module("subtitle_studio")
    assert win.is_bottom_bar_visible() is True
    assert win.toggle_bottom_bar() is False
    assert win.is_bottom_bar_visible("subtitle_studio") is False
    assert win.bottom_bar_frame.isVisibleTo(win) is False

    # ai_workbench still has its own bottom bar visible!
    win.activate_module("ai_workbench")
    assert win.is_bottom_bar_visible("ai_workbench") is True
    assert win.bottom_bar_frame.isVisibleTo(win) is True

    # Switching back to subtitle_studio remembers that subtitle_studio hid its bottom bar
    win.activate_module("subtitle_studio")
    assert win.is_bottom_bar_visible("subtitle_studio") is False
    assert win.bottom_bar_frame.isVisibleTo(win) is False
    assert bottom_events == [("subtitle_studio", False)]

    win.close()
    win.deleteLater()


@pytest.mark.gui
def test_keyboard_shortcuts_are_window_scoped_and_toggle_panes(qapp) -> None:
    from PySide6.QtCore import Qt

    from wield.ui_kit.theme import WieldTheme
    from wield.workbench import MainDockWindow

    theme = WieldTheme(mode="dark", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
    win = MainDockWindow(theme=theme, chrome_backend=NullWindowChromeBackend())
    _register_standard_modules(win)
    win.show()
    qapp.processEvents()

    assert win._shortcut_left.key().toString() == "Ctrl+B"
    assert win._shortcut_right.key().toString() == "Ctrl+Alt+B"
    assert win._shortcut_bottom.key().toString() == "Ctrl+J"
    for shortcut in (win._shortcut_left, win._shortcut_right, win._shortcut_bottom):
        assert shortcut.context() == Qt.ShortcutContext.WindowShortcut

    win._shortcut_left.activated.emit()
    assert win.is_left_sidebar_visible() is False
    win._shortcut_right.activated.emit()
    assert win.is_right_sidebar_visible() is False
    win._shortcut_bottom.activated.emit()
    assert win.is_bottom_bar_visible() is False

    win.close()
    win.deleteLater()


@pytest.mark.gui
def test_status_bar_privacy_lock_vram_guardrail_and_sse_events(qapp) -> None:
    from wield.ui_kit.theme import WieldTheme
    from wield.workbench import MainDockWindow

    theme = WieldTheme(mode="dark", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
    win = MainDockWindow(theme=theme, chrome_backend=NullWindowChromeBackend())
    _register_standard_modules(win)
    win.show()
    qapp.processEvents()

    lock_changes: list[bool] = []
    panic_clicks: list[int] = []
    win.privacy_lock_toggled.connect(lock_changes.append)
    win.panic_free_vram_requested.connect(lambda: panic_clicks.append(1))

    # Gateway online indicator (symbol + text + accessibleName)
    win.status_bar.set_gateway_status(True, port=11480)
    assert "11480" in win.status_bar.gateway_label.text()
    assert win.status_bar.gateway_label.property("gatewayState") == "online"

    # 1-click Privacy Lock toggle switches both status bar and titlebar chrome to teal lock state
    win.status_bar.privacy_button.click()
    assert win.is_privacy_lock_enabled() is True
    assert win.status_bar.property("privacyLock") is True
    assert win.titlebar.property("privacyLock") is True
    assert win._privacy_badge.isVisibleTo(win) is True
    assert "纯离线" in win.status_bar.privacy_button.text()
    assert "已开启" in win.status_bar.privacy_button.accessibleName()
    assert lock_changes == [True]

    # SSE event ingestion: PrivacyLockChangedEvent, VramTelemetryEvent, SlotStateChangedEvent, ASR job lifecycle
    win.apply_gateway_event(
        GatewayEvent(
            event_type=GatewayEventKind.PRIVACY_LOCK_CHANGED,
            timestamp_utc="2026-12-06T12:00:00Z",
            sequence=1,
            payload=PrivacyLockChangedEvent(timestamp_utc="2026-12-06T12:00:00Z", enabled=False),
        )
    )
    assert win.is_privacy_lock_enabled() is False
    assert win._privacy_badge.isVisibleTo(win) is False

    # Bottom-right redundant pane layout buttons are removed (titlebar owns layout toggles).
    from PySide6.QtWidgets import QToolButton

    status_pane_btns = win.status_bar.findChildren(QToolButton, "WieldStatusPaneButton")
    assert status_pane_btns == []

    # Live CPU & RAM metrics replace fixed compute-mode labels (never display "CPU 模式").
    assert "CPU 模式" not in win.status_bar.vram_label.text()
    win.status_bar.set_system_metrics(24.6, 18.4, 64.0, mem_percent=28.8)
    assert win.status_bar.cpu_label.text() == "CPU 25%"
    assert win.status_bar.cpu_label.property("metricLevel") == "ok"
    assert win.status_bar.mem_label.text() == "内存 18.4/64.0G"
    assert win.status_bar.mem_label.property("metricLevel") == "ok"

    win.status_bar.set_system_metrics(95.0, 59.2, 64.0, mem_percent=92.5)
    assert win.status_bar.cpu_label.property("metricLevel") == "err"
    assert win.status_bar.mem_label.property("metricLevel") == "err"

    # GPU utilization + VRAM green -> yellow (Sysmem overflow) -> red -> discrete GPU absent fallback
    win.apply_gateway_event(
        GatewayEvent(
            event_type=GatewayEventKind.VRAM_UPDATED,
            timestamp_utc="2026-12-06T12:00:01Z",
            sequence=2,
            payload=VramTelemetryEvent(
                timestamp_utc="2026-12-06T12:00:01Z",
                dedicated_used_mb=2048,
                dedicated_total_mb=12288,
                shared_used_mb=64,
                active_slots=("SenseVoiceSmall",),
                gpu_util_percent=41,
            ),
        )
    )
    assert win.status_bar.vram_bar.property("vramLevel") == "ok"
    assert win.status_bar.vram_bar.isVisibleTo(win) is True
    assert "GPU 41% · 2.0/12.0G" in win.status_bar.vram_label.text()
    assert "CPU 模式" not in win.status_bar.vram_label.text()
    assert "SenseVoiceSmall" in win.status_bar.model_label.text()

    win.status_bar.set_vram_usage(4096, 12288, shared_used_mb=1024, gpu_util_percent=65)
    assert win.status_bar.vram_bar.property("vramLevel") == "warn"
    assert "[偏高]" in win.status_bar.vram_label.text()
    assert "Sysmem" in win.status_bar.vram_label.text()

    win.status_bar.set_vram_usage(11500, 12288, shared_used_mb=0)
    assert win.status_bar.vram_bar.property("vramLevel") == "err"
    assert "[紧张]" in win.status_bar.vram_label.text()

    win.status_bar.set_vram_usage(0, 0, gpu_available=False)
    assert "GPU 无独显" in win.status_bar.vram_label.text()
    assert "CPU 模式" not in win.status_bar.vram_label.text()
    assert win.status_bar.vram_bar.isVisibleTo(win) is False

    # Slot & ASR job count sync
    win.apply_gateway_event(
        GatewayEvent(
            event_type=GatewayEventKind.SLOT_STATE_CHANGED,
            timestamp_utc="2026-12-06T12:00:02Z",
            sequence=3,
            payload=SlotStateChangedEvent(
                timestamp_utc="2026-12-06T12:00:02Z",
                slot_id="asr-0",
                capability="SenseVoice",
                state="ready",
            ),
        )
    )
    assert "SenseVoice" in win.status_bar.model_label.text()

    # Empty active_slots telemetry clears any stale cached slot entries cleanly
    win.apply_gateway_event(
        GatewayEvent(
            event_type=GatewayEventKind.VRAM_UPDATED,
            timestamp_utc="2026-12-06T12:00:02.5Z",
            sequence=3,
            payload=VramTelemetryEvent(
                timestamp_utc="2026-12-06T12:00:02.5Z",
                dedicated_used_mb=0,
                dedicated_total_mb=12288,
                active_slots=(),
            ),
        )
    )
    assert win.status_bar._active_slots == {}
    assert "空闲" in win.status_bar.model_label.text()

    win.apply_gateway_event(
        GatewayEvent(
            event_type=GatewayEventKind.ASR_JOB_STARTED,
            timestamp_utc="2026-12-06T12:00:03Z",
            sequence=4,
            payload=AsrJobStartedEvent(
                timestamp_utc="2026-12-06T12:00:03Z",
                job_id="job-1",
                media_path="sample.ts",
            ),
        )
    )
    assert win.status_bar.active_job_count == 1
    assert win.status_bar.jobs_button.property("hasActiveJobs") is True

    win.apply_gateway_event(
        GatewayEvent(
            event_type=GatewayEventKind.ASR_JOB_COMPLETED,
            timestamp_utc="2026-12-06T12:00:10Z",
            sequence=5,
            payload=AsrJobCompletedEvent(
                timestamp_utc="2026-12-06T12:00:10Z",
                job_id="job-1",
            ),
        )
    )
    assert win.status_bar.active_job_count == 0
    assert win.status_bar.jobs_button.property("hasActiveJobs") is False

    # Panic Free VRAM button
    win.status_bar.panic_vram_button.click()
    assert panic_clicks == [1]

    win.close()
    win.deleteLater()


@pytest.mark.gui
def test_window_visibility_signal_and_hide_on_close(qapp) -> None:
    from wield.ui_kit.theme import WieldTheme
    from wield.workbench import MainDockWindow

    theme = WieldTheme(mode="dark", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
    win = MainDockWindow(theme=theme, chrome_backend=NullWindowChromeBackend(), hide_on_close=True)
    events: list[bool] = []
    win.window_visibility_changed.connect(events.append)

    win.show()
    qapp.processEvents()
    assert events == [True]

    # close() with hide_on_close=True hides to tray and emits False
    win.close()
    qapp.processEvents()
    assert win.isVisible() is False
    assert events == [True, False]

    # Re-show and force_close
    win.show()
    qapp.processEvents()
    assert events == [True, False, True]
    win.force_close()
    qapp.processEvents()
    assert events == [True, False, True, False]
    win.deleteLater()


@pytest.mark.gui
def test_frameless_hit_test_returns_htmaxbutton_9_on_maximize_button(qapp) -> None:
    from wield.ui_kit.theme import WieldTheme
    from wield.workbench import MainDockWindow

    # Logical 1280x800 at 150% DPI (144) -> physical 1920x1200 starting at (100, 100)
    win_rect = PhysicalRect(100, 100, 100 + 1920, 100 + 1200)
    fake_backend = _FakeHitTestBackend(win_rect, dpi=144, maximized=False)
    theme = WieldTheme(mode="dark", use_system_accent=False, chrome_backend=fake_backend)
    win = MainDockWindow(theme=theme, chrome_backend=fake_backend)
    _register_standard_modules(win)
    win.resize(1280, 800)
    win.show()
    qapp.processEvents()

    dpr = 1.5
    max_btn = win._max_button_widget
    max_origin = max_btn.mapTo(win, max_btn.rect().center())
    max_cx = 100 + round(max_origin.x() * dpr)
    max_cy = 100 + round(max_origin.y() * dpr)
    assert win.compute_hit_test_for_hwnd(1, (max_cx, max_cy)) == HTMAXBUTTON == 9

    min_btn = win._min_button
    min_origin = min_btn.mapTo(win, min_btn.rect().center())
    min_pt = (100 + round(min_origin.x() * dpr), 100 + round(min_origin.y() * dpr))
    assert win.compute_hit_test_for_hwnd(1, min_pt) == HTCLIENT

    close_btn = win._close_button
    close_origin = close_btn.mapTo(win, close_btn.rect().center())
    close_pt = (100 + round(close_origin.x() * dpr), 100 + round(close_origin.y() * dpr))
    assert win.compute_hit_test_for_hwnd(1, close_pt) == HTCLIENT

    # Empty center of titlebar drags window (HTCAPTION)
    assert win.resize_border == 8
    assert win.compute_hit_test_for_hwnd(1, (100 + round(450 * dpr), 100 + round(20 * dpr))) == HTCAPTION
    # Unmaximized 8-way resize hotzones (all 4 corners + all 4 edges)
    assert win.compute_hit_test_for_hwnd(1, (100, 100)) == HTTOPLEFT
    assert win.compute_hit_test_for_hwnd(1, (100 + 1919, 100)) == HTTOPRIGHT
    assert win.compute_hit_test_for_hwnd(1, (100, 100 + 1199)) == HTBOTTOMLEFT
    assert win.compute_hit_test_for_hwnd(1, (100 + 1919, 100 + 1199)) == HTBOTTOMRIGHT
    assert win.compute_hit_test_for_hwnd(1, (102, 500)) == HTLEFT
    assert win.compute_hit_test_for_hwnd(1, (100 + 1916, 500)) == HTRIGHT
    assert win.compute_hit_test_for_hwnd(1, (700, 104)) == HTTOP
    assert win.compute_hit_test_for_hwnd(1, (700, 100 + 1196)) == HTBOTTOM

    win.close()
    win.deleteLater()

    # Maximized oversized WS_THICKFRAME rect (-12,-12) aligns titlebar top to client_origin (0,0)
    max_backend = _FakeHitTestBackend(
        PhysicalRect(-12, -12, 1932, 1212),
        dpi=144,
        maximized=True,
        client_origin=(0, 0),
    )
    max_win = MainDockWindow(theme=theme, chrome_backend=max_backend)
    _register_standard_modules(max_win)
    max_win.resize(1280, 800)
    max_win.show()
    qapp.processEvents()
    # 38 logical px (= 57 physical px at 150% DPI) is still inside the 40px titlebar!
    assert max_win.compute_hit_test_for_hwnd(1, (round(450 * dpr), round(38 * dpr))) == HTCAPTION
    assert max_win.compute_hit_test_for_hwnd(1, (round(450 * dpr), round(45 * dpr))) == HTCLIENT
    max_win.close()
    max_win.deleteLater()


@pytest.mark.gui
def test_frameless_native_siblings_guard_and_client_drag_resize_fallback(qapp, monkeypatch: pytest.MonkeyPatch) -> None:
    from PySide6.QtCore import QCoreApplication, QEvent, QPointF, Qt
    from PySide6.QtGui import QMouseEvent

    from wield.core.lifecycle import configure_qt_application_attributes
    from wield.ui_kit.theme import WieldTheme
    from wield.workbench import MainDockWindow

    configure_qt_application_attributes()
    assert QCoreApplication.testAttribute(Qt.ApplicationAttribute.AA_DontCreateNativeWidgetSiblings) is True

    theme = WieldTheme(mode="light", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
    win = MainDockWindow(theme=theme, chrome_backend=NullWindowChromeBackend())
    _register_standard_modules(win)
    win.resize(1280, 800)
    win.show()
    qapp.processEvents()

    assert QCoreApplication.testAttribute(Qt.ApplicationAttribute.AA_DontCreateNativeWidgetSiblings) is True

    wh = win.windowHandle()
    assert wh is not None
    moves: list[bool] = []
    resizes: list[Qt.Edge] = []
    monkeypatch.setattr(wh, "startSystemMove", lambda: moves.append(True) or True)
    monkeypatch.setattr(wh, "startSystemResize", lambda edges: resizes.append(edges) or True)

    # 1. Left-click on empty titlebar triggers belt-and-suspenders startSystemMove()
    press_tb = QMouseEvent(
        QEvent.Type.MouseButtonPress,
        QPointF(420.0, 20.0),
        QPointF(420.0, 20.0),
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    assert win._handle_client_mouse_press(press_tb.position().toPoint(), press_tb) is True
    assert moves == [True]

    # 2. Left double-click on empty titlebar calls toggle_maximize_restore()
    toggled: list[bool] = []
    monkeypatch.setattr(win, "toggle_maximize_restore", lambda: toggled.append(True))
    dbl_tb = QMouseEvent(
        QEvent.Type.MouseButtonDblClick,
        QPointF(420.0, 20.0),
        QPointF(420.0, 20.0),
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    assert win._handle_client_mouse_dblclick(dbl_tb.position().toPoint(), dbl_tb) is True
    assert toggled == [True]

    # 3. Left-click on all 8 unmaximized 8px border zones calls startSystemResize(edges)
    edge_samples = (
        (2.0, 2.0, Qt.Edge.TopEdge | Qt.Edge.LeftEdge),
        (1277.0, 2.0, Qt.Edge.TopEdge | Qt.Edge.RightEdge),
        (2.0, 797.0, Qt.Edge.BottomEdge | Qt.Edge.LeftEdge),
        (1277.0, 797.0, Qt.Edge.BottomEdge | Qt.Edge.RightEdge),
        (2.0, 400.0, Qt.Edge.LeftEdge),
        (1277.0, 400.0, Qt.Edge.RightEdge),
        (420.0, 2.0, Qt.Edge.TopEdge),
        (420.0, 797.0, Qt.Edge.BottomEdge),
    )
    for x, y, expected_edge in edge_samples:
        ev = QMouseEvent(
            QEvent.Type.MouseButtonPress,
            QPointF(x, y),
            QPointF(x, y),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
            Qt.KeyboardModifier.NoModifier,
        )
        assert win._handle_client_mouse_press(ev.position().toPoint(), ev) is True
        assert resizes[-1] == expected_edge

    win.close()
    win.deleteLater()


@pytest.mark.windows
@pytest.mark.hardware
def test_real_win11_frameless_zero_blocking_child_hwnds_and_nchittest(tmp_path) -> None:
    """Real Windows 11 desktop verification: 0 child HWNDs cover titlebar/edges & WM_NCHITTEST works."""
    if sys.platform != "win32":
        pytest.skip("Windows-only real desktop Win32 WM_NCHITTEST verification")

    import subprocess

    script = f"""
import ctypes, os, sys
from pathlib import Path
from PySide6.QtCore import QCoreApplication, QPoint, Qt
from PySide6.QtWidgets import QApplication
from wield.core.lifecycle import configure_qt_application_attributes
from wield.core.paths import resolve_paths
from wield.platform import (
    HTBOTTOM, HTBOTTOMLEFT, HTBOTTOMRIGHT, HTCAPTION, HTLEFT, HTMAXBUTTON,
    HTRIGHT, HTTOP, HTTOPLEFT, HTTOPRIGHT, WM_NCHITTEST,
    WindowsChromeBackend, pack_lparam_screen_pos,
)
from wield.workbench.app_shell import WieldDesktopShell

configure_qt_application_attributes()
assert QCoreApplication.testAttribute(Qt.ApplicationAttribute.AA_DontCreateNativeWidgetSiblings) is True
app = QApplication([])
paths = resolve_paths(channel="wield-test", env={{"WIELD_HOME": str(Path({str(tmp_path)!r}) / "home")}})
paths.ensure_dirs()
(paths.bin / "mpv").mkdir(parents=True, exist_ok=True)
(paths.bin / "mpv" / "mpv.exe").write_bytes(b"mpv")
backend = WindowsChromeBackend()
shell = WieldDesktopShell(
    paths=paths,
    hide_on_close=False,
    chrome_backend=backend,
    auto_start_gateway=False,
)
dock = shell.main_dock
dock.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
dock.resize(1280, 800)
dock.move(80, 80)
dock.show()
app.processEvents()
app.processEvents()

try:
    hwnd = int(dock.winId())
    win_rect = backend.get_window_rect(hwnd)
    assert win_rect is not None
    dpi = backend.get_window_dpi(hwnd)
    dpr = max(1.0, dpi / 96.0)
    border_px = max(1, round(dock.resize_border * dpr))
    titlebar_px = max(1, round(40 * dpr))

    # 1. Idle: ZERO native child HWNDs inside MainDockWindow!
    idle_children = backend.list_child_window_rects(hwnd)
    assert idle_children == [], f"Expected 0 child HWNDs at idle, found {{idle_children}}"

    def assert_video_hwnd_aligned(label: str, child_wid: int) -> None:
        surface = shell.subtitle_studio.main_widget.video_surface
        origin = backend.get_client_origin_screen(hwnd)
        assert origin is not None
        actual = backend.get_window_rect(child_wid)
        assert actual is not None, f"{{label}}: GetWindowRect returned None"
        cur_dpi = backend.get_window_dpi(hwnd)
        cur_dpr = max(1.0, cur_dpi / 96.0)
        tl = surface.mapTo(dock, QPoint(0, 0))
        exp_left = origin[0] + round(tl.x() * cur_dpr)
        exp_top = origin[1] + round(tl.y() * cur_dpr)
        exp_w = round(surface.width() * cur_dpr)
        exp_h = round(surface.height() * cur_dpr)
        assert abs(actual.left - exp_left) <= 2, f"{{label}}: left mismatch actual={{actual}} exp_left={{exp_left}}"
        assert abs(actual.top - exp_top) <= 2, f"{{label}}: top mismatch actual={{actual}} exp_top={{exp_top}}"
        assert abs(actual.width - exp_w) <= 2, f"{{label}}: width mismatch actual={{actual}} exp_w={{exp_w}}"
        assert abs(actual.height - exp_h) <= 2, f"{{label}}: height mismatch actual={{actual}} exp_h={{exp_h}}"
        # Ensure wh.setGeometry never corrupted widget-local geometry inside QStackedWidget
        assert surface.pos() == QPoint(0, 0), f"{{label}}: local pos shifted to {{surface.pos()}}"

    # 2. FIRST-CALL alignment (without moving/resizing MainDockWindow!): child HWND aligns <= 2px immediately
    vid_wid = shell.subtitle_studio.main_widget.native_wid_if_valid()
    assert vid_wid is not None and vid_wid > 0
    assert_video_hwnd_aligned("first-call-immediate", vid_wid)
    app.processEvents()
    app.processEvents()
    assert_video_hwnd_aligned("first-call-after-events", vid_wid)

    # 2b. ZERO child HWNDs cover titlebar or 8px outer resize borders!
    active_children = backend.list_child_window_rects(hwnd)
    assert len(active_children) == 1, f"Sibling promotion regressed! child HWNDs={{active_children}}"
    for child_hwnd, crect in active_children:
        assert crect.top >= win_rect.top + titlebar_px, (
            f"Child {{child_hwnd}} covers titlebar: {{crect}} vs {{win_rect}}"
        )
        assert crect.left >= win_rect.left + border_px, f"Child {{child_hwnd}} covers left edge"
        assert crect.right <= win_rect.right - border_px, f"Child {{child_hwnd}} covers right edge"
        assert crect.bottom <= win_rect.bottom - border_px, f"Child {{child_hwnd}} covers bottom edge"

    # 2c. Toggling left sidebar and resizing splitter keeps child HWND aligned within <= 2px!
    assert dock.toggle_left_sidebar() is False
    app.processEvents()
    app.processEvents()
    assert_video_hwnd_aligned("left-sidebar-collapsed", vid_wid)

    assert dock.toggle_left_sidebar() is True
    app.processEvents()
    app.processEvents()
    assert_video_hwnd_aligned("left-sidebar-expanded", vid_wid)

    dock.splitter.setSizes([310, 620, 290])
    app.processEvents()
    app.processEvents()
    assert_video_hwnd_aligned("splitter-dragged", vid_wid)

    # 3. Live SendMessageW(hwnd, WM_NCHITTEST, ...) returns HTCAPTION, HTMAXBUTTON, and all 8 resize edges!
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t]
    user32.SendMessageW.restype = ctypes.c_ssize_t

    def hit(px: int, py: int) -> int:
        return int(user32.SendMessageW(hwnd, WM_NCHITTEST, 0, pack_lparam_screen_pos(px, py)))

    mid_x = (win_rect.left + win_rect.right) // 2
    mid_y = (win_rect.top + win_rect.bottom) // 2
    assert hit(win_rect.left + 1, win_rect.top + 1) == HTTOPLEFT
    assert hit(win_rect.right - 2, win_rect.top + 1) == HTTOPRIGHT
    assert hit(win_rect.left + 1, win_rect.bottom - 2) == HTBOTTOMLEFT
    assert hit(win_rect.right - 2, win_rect.bottom - 2) == HTBOTTOMRIGHT
    assert hit(win_rect.left + 2, mid_y) == HTLEFT
    assert hit(win_rect.right - 2, mid_y) == HTRIGHT
    assert hit(mid_x, win_rect.top + 2) == HTTOP
    assert hit(mid_x, win_rect.bottom - 2) == HTBOTTOM
    assert hit(mid_x, win_rect.top + round(22 * dpr)) == HTCAPTION

    client_origin = backend.get_client_origin_screen(hwnd) or (win_rect.left, win_rect.top)
    max_btn = dock._max_button_widget
    max_pt = max_btn.mapTo(dock, max_btn.rect().center())
    max_phys = (client_origin[0] + round(max_pt.x() * dpr), client_origin[1] + round(max_pt.y() * dpr))
    assert hit(*max_phys) == HTMAXBUTTON
finally:
    shell.close_all(shutdown_gateway=False)
    app.processEvents()
"""
    env = dict(os.environ)
    env.pop("QT_QPA_PLATFORM", None)
    env.pop("WIELD_QUIET", None)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUTF8"] = "1"
    proc = subprocess.run(
        [sys.executable, "-B", "-c", script],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        timeout=30.0,
        check=False,
    )
    assert proc.returncode == 0, f"Real Win11 WM_NCHITTEST probe failed:\n{proc.stdout}\n{proc.stderr}"


@pytest.mark.gui
def test_accessibility_names_hit_targets_and_theme_hot_switch(qapp) -> None:
    from PySide6.QtWidgets import QAbstractButton

    from wield.ui_kit.theme import WieldTheme
    from wield.workbench import MainDockWindow

    theme = WieldTheme(mode="dark", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
    win = MainDockWindow(theme=theme, chrome_backend=NullWindowChromeBackend())
    _register_standard_modules(win)
    win.show()
    qapp.processEvents()

    # All buttons in titlebar & activity rail have accessibleName, toolTip, and >= 32x32 hit targets
    for container in (win.titlebar, win.activity_rail):
        for btn in container.findChildren(QAbstractButton):
            assert btn.accessibleName().strip(), f"Missing accessibleName on {btn.objectName()}"
            assert btn.toolTip().strip(), f"Missing toolTip on {btn.objectName()}"
            assert btn.width() >= 32 or btn.minimumWidth() >= 32, f"Narrow hit target on {btn.objectName()}"
            assert btn.height() >= 32 or btn.minimumHeight() >= 32, f"Short hit target on {btn.objectName()}"

    # All status bar interactive buttons have accessibleName & toolTip
    for btn in win.status_bar.findChildren(QAbstractButton):
        assert btn.accessibleName().strip(), f"Missing accessibleName on {btn.objectName()}"
        assert btn.toolTip().strip(), f"Missing toolTip on {btn.objectName()}"

    # Live Light <-> Dark hot switch updates window QSS cleanly
    win.theme.set_mode("light", app=qapp)
    assert "#1D1D1F" in win.styleSheet()
    win.theme.set_mode("dark", app=qapp)
    assert "#F5F5F7" in win.styleSheet()

    win.close()
    win.deleteLater()


@pytest.mark.gui
def test_win11_predicted_backdrop_avoids_show_event_theme_rebuild_and_falls_back_cleanly(qapp) -> None:
    from PySide6.QtCore import Qt

    from wield.platform import ChromeApplyResult
    from wield.ui_kit.frameless import predict_system_backdrop
    from wield.ui_kit.theme import WieldTheme
    from wield.workbench import MainDockWindow

    class _FakeWin11Backend(NullWindowChromeBackend):
        def __init__(self, *, build: int = 26100, high_contrast: bool = False, fail_backdrop: bool = False) -> None:
            self._build = build
            self._hc = high_contrast
            self._fail_backdrop = fail_backdrop

        @property
        def is_supported(self) -> bool:
            return True

        @property
        def is_windows_11(self) -> bool:
            return self._build >= 22000

        @property
        def windows_build(self) -> int:
            return self._build

        def is_high_contrast(self) -> bool:
            return self._hc

        def is_valid_window(self, hwnd: int) -> bool:
            return hwnd > 0

        def apply_window_chrome(
            self,
            hwnd: int,
            *,
            dark: bool,
            backdrop: str = "mica_alt",
            rounded_corners: bool = True,
        ) -> ChromeApplyResult:
            applied_kind = "none" if self._fail_backdrop or self._build < 22621 else backdrop
            return ChromeApplyResult(
                applied=True,
                backdrop_applied=applied_kind,  # type: ignore[arg-type]
                rounded_corners=rounded_corners,
                dark_mode=dark,
                frame_extended=True,
                windows_build=self._build,
            )

    # Pure prediction checks across OS builds and accessibility modes
    assert predict_system_backdrop(_FakeWin11Backend(build=26100), "mica_alt") is True
    assert predict_system_backdrop(_FakeWin11Backend(build=22621), "mica") is True
    assert predict_system_backdrop(_FakeWin11Backend(build=22000), "mica_alt") is False
    assert predict_system_backdrop(_FakeWin11Backend(build=19045), "mica_alt") is False
    assert predict_system_backdrop(_FakeWin11Backend(build=26100, high_contrast=True), "mica_alt") is False
    assert predict_system_backdrop(_FakeWin11Backend(build=26100), "none") is False
    assert predict_system_backdrop(NullWindowChromeBackend(), "mica_alt") is False

    # Happy path: Win11 22H2+ Mica Alt matches predicted backdrop -> ZERO theme_changed rebuild inside showEvent!
    win11_ok = _FakeWin11Backend(build=26100)
    theme_ok = WieldTheme(
        mode="dark",
        use_system_accent=False,
        backdrop_enabled=predict_system_backdrop(win11_ok, "mica_alt"),
        chrome_backend=win11_ok,
    )
    theme_ok.apply_to_application(qapp)
    theme_changes: list[str] = []
    theme_ok.theme_changed.connect(theme_changes.append)

    win_ok = MainDockWindow(
        theme=theme_ok,
        chrome_backend=win11_ok,
        backdrop="mica_alt",
        inherit_app_stylesheet=True,
    )
    assert win_ok.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground) is True
    assert win_ok.property("backdropActive") is True
    assert win_ok.styleSheet() == ""
    win_ok.show()
    qapp.processEvents()
    assert theme_changes == [], "Win11 showEvent must not trigger full theme/style rebuild when backdrop matches"
    assert win_ok.chrome_result.backdrop_applied == "mica_alt"
    assert win_ok.property("backdropActive") is True
    # Live Light <-> Dark hot switch under inherit_app_stylesheet=True refreshes app QSS cleanly without duplicating it.
    theme_ok.set_mode("light", app=qapp)
    assert "#1D1D1F" in qapp.styleSheet()
    assert win_ok.styleSheet() == ""
    theme_ok.set_mode("dark", app=qapp)
    assert "#F5F5F7" in qapp.styleSheet()
    win_ok.close()
    win_ok.deleteLater()

    # Fallback path: if DWM unexpectedly refuses backdrop at runtime, window cleanly reverts to opaque solid surface.
    win11_fail = _FakeWin11Backend(build=26100, fail_backdrop=True)
    theme_fail = WieldTheme(
        mode="dark",
        use_system_accent=False,
        backdrop_enabled=predict_system_backdrop(win11_fail, "mica_alt"),
        chrome_backend=win11_fail,
    )
    theme_fail.apply_to_application(qapp)
    fail_changes: list[str] = []
    theme_fail.theme_changed.connect(fail_changes.append)

    win_fail = MainDockWindow(
        theme=theme_fail,
        chrome_backend=win11_fail,
        backdrop="mica_alt",
        inherit_app_stylesheet=True,
    )
    win_fail.show()
    qapp.processEvents()
    assert win_fail.property("backdropActive") is False
    assert win_fail.testAttribute(Qt.WidgetAttribute.WA_TranslucentBackground) is False
    assert win_fail.testAttribute(Qt.WidgetAttribute.WA_NoSystemBackground) is False
    assert theme_fail.backdrop_enabled is False
    assert len(fail_changes) == 1
    grabbed = win_fail.grab().toImage()
    assert grabbed.pixelColor(grabbed.width() // 2, grabbed.height() // 2).alpha() == 255
    win_fail.close()
    win_fail.deleteLater()
