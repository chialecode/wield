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
    HTBOTTOMRIGHT,
    HTCAPTION,
    HTCLIENT,
    HTLEFT,
    HTMAXBUTTON,
    HTTOPLEFT,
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

    def __init__(self, win_rect: PhysicalRect, *, dpi: int = 144, maximized: bool = False) -> None:
        self._win_rect = win_rect
        self._dpi = dpi
        self._maximized = maximized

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
        window_title_prefix="WIELD Dev",
    )
    assert dev_win.windowTitle() == "WIELD Dev"
    assert dev_win._brand_title_label.text() == "WIELD"
    dev_win.close()
    dev_win.deleteLater()

    assert win.registered_module_ids() == ("subtitle_studio", "model_hub", "settings_center")
    assert win.active_module_id == "subtitle_studio"
    assert win.is_left_sidebar_visible() is True
    assert win.is_right_sidebar_visible() is True
    assert win.is_bottom_bar_visible() is True
    assert win.bottom_bar_frame.height() >= 52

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
    win = MainDockWindow(theme=theme, chrome_backend=NullWindowChromeBackend())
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

    # VRAM green -> yellow (Sysmem overflow) -> red -> CPU fallback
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
            ),
        )
    )
    assert win.status_bar.vram_bar.property("vramLevel") == "ok"
    assert "[正常]" in win.status_bar.vram_label.text()
    assert "SenseVoiceSmall" in win.status_bar.model_label.text()

    win.status_bar.set_vram_usage(4096, 12288, shared_used_mb=1024)
    assert win.status_bar.vram_bar.property("vramLevel") == "warn"
    assert "[偏高]" in win.status_bar.vram_label.text()
    assert "Sysmem" in win.status_bar.vram_label.text()

    win.status_bar.set_vram_usage(11500, 12288, shared_used_mb=0)
    assert win.status_bar.vram_bar.property("vramLevel") == "err"
    assert "[紧张]" in win.status_bar.vram_label.text()

    win.status_bar.set_vram_usage(0, 0)
    assert "CPU" in win.status_bar.vram_label.text()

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
    assert win.compute_hit_test_for_hwnd(1, (100 + round(450 * dpr), 100 + round(20 * dpr))) == HTCAPTION
    # Unmaximized resize hotzones
    assert win.compute_hit_test_for_hwnd(1, (100, 100)) == HTTOPLEFT
    assert win.compute_hit_test_for_hwnd(1, (102, 500)) == HTLEFT
    assert win.compute_hit_test_for_hwnd(1, (100 + 1919, 100 + 1199)) == HTBOTTOMRIGHT

    win.close()
    win.deleteLater()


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
    assert "#1A1A1A" in win.styleSheet()
    win.theme.set_mode("dark", app=qapp)
    assert "#F3F3F3" in win.styleSheet()

    win.close()
    win.deleteLater()
