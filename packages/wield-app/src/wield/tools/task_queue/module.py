"""Dock-only module registration wrapper for Wield's unified Background Task Queue (`task_queue`)."""

from __future__ import annotations

import contextlib

from PySide6.QtCore import QObject, Signal
import shiboken6

from wield.tools.task_queue.controller import (
    TaskQueueActions,
    TaskQueueController,
    TaskQueueFilter,
    TaskQueueSnapshot,
)
from wield.tools.task_queue.panel import ConfirmActionCallback, TaskQueuePanel, TaskQueueSidebar
from wield.ui_kit.theme import WieldTheme
from wield.workbench.main_dock import MainDockWindow, ModuleRegistration, RailPosition


class TaskQueueModule(QObject):
    """Mounts `TaskQueueSidebar` + `TaskQueuePanel` onto `MainDockWindow` with thread-safe updates."""

    snapshot_updated = Signal(object)  # TaskQueueSnapshot

    def __init__(
        self,
        *,
        theme: WieldTheme,
        controller: TaskQueueController | None = None,
        actions: TaskQueueActions | None = None,
        confirm_handler: ConfirmActionCallback | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._theme = theme
        self._controller = controller if controller is not None else TaskQueueController(actions)
        self._closed = False

        self._sidebar = TaskQueueSidebar(theme=theme)
        self._panel = TaskQueuePanel(
            controller=self._controller,
            theme=theme,
            confirm_handler=confirm_handler,
        )

        self._sidebar.filter_changed.connect(self._on_filter_changed)
        self._sidebar.toggle_pause_requested.connect(self._controller.toggle_queue_pause)
        self._sidebar.clear_queue_requested.connect(self._panel.request_clear_queue)
        self._sidebar.cancel_all_requested.connect(self._panel.request_cancel_all)
        self.snapshot_updated.connect(self._apply_snapshot_on_gui)
        self._unsubscribe = self._controller.add_listener(self._on_controller_snapshot)
        self._apply_snapshot_on_gui(self._controller.snapshot)

    @property
    def controller(self) -> TaskQueueController:
        return self._controller

    @property
    def sidebar(self) -> TaskQueueSidebar:
        return self._sidebar

    @property
    def panel(self) -> TaskQueuePanel:
        return self._panel

    def register_on(
        self,
        main_dock: MainDockWindow,
        *,
        position: RailPosition = "bottom",
    ) -> ModuleRegistration:
        """Register `task_queue` onto `MainDockWindow` as a dock-only management page."""
        return main_dock.register_module(
            "task_queue",
            "任务队列",
            "task_queue",
            main_widget=self._panel,
            left_sidebar=self._sidebar,
            right_sidebar=None,
            bottom_bar=None,
            position=position,
        )

    def refresh(self) -> TaskQueueSnapshot:
        return self._controller.refresh()

    def _on_filter_changed(self, raw_filter: str) -> None:
        valid: set[str] = {"all", "running", "queued", "completed", "failed"}
        flt: TaskQueueFilter = raw_filter if raw_filter in valid else "all"  # type: ignore[assignment]
        self._panel.set_state_filter(flt)

    def _on_controller_snapshot(self, snap: TaskQueueSnapshot) -> None:
        if self._closed:
            return
        with contextlib.suppress(RuntimeError):
            if shiboken6.isValid(self):
                self.snapshot_updated.emit(snap)

    def _apply_snapshot_on_gui(self, snap_obj: object) -> None:
        if self._closed or not isinstance(snap_obj, TaskQueueSnapshot):
            return
        if shiboken6.isValid(self._sidebar):
            self._sidebar.update_snapshot(snap_obj)
        if shiboken6.isValid(self._panel):
            self._panel.apply_snapshot(snap_obj)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._unsubscribe()
