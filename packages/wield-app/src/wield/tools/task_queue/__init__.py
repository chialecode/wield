"""Unified dock-only background task queue management module (`task_queue`).

Pure-Python contracts and `TaskQueueController` are eagerly exported with zero `PySide6`
imports; Qt Widgets (`TaskQueueModule`, `TaskQueuePanel`, `TaskQueueSidebar`) load lazily
via PEP 562 `__getattr__`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from wield.tools.task_queue.controller import (
    TASK_FILTER_ENTRIES,
    TaskCategory,
    TaskItemState,
    TaskQueueActions,
    TaskQueueController,
    TaskQueueFilter,
    TaskQueueItem,
    TaskQueueSnapshot,
    build_task_queue_snapshot,
    task_category_label_zh,
    task_state_label_zh,
)

if TYPE_CHECKING:
    from wield.tools.task_queue.module import TaskQueueModule
    from wield.tools.task_queue.panel import TaskQueueListModel, TaskQueuePanel, TaskQueueSidebar

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "TaskQueueModule": ("wield.tools.task_queue.module", "TaskQueueModule"),
    "TaskQueuePanel": ("wield.tools.task_queue.panel", "TaskQueuePanel"),
    "TaskQueueSidebar": ("wield.tools.task_queue.panel", "TaskQueueSidebar"),
    "TaskQueueListModel": ("wield.tools.task_queue.panel", "TaskQueueListModel"),
}


def __getattr__(name: str) -> Any:
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    import importlib

    mod = importlib.import_module(module_name)
    return getattr(mod, attr_name)


__all__ = [
    "TASK_FILTER_ENTRIES",
    "TaskCategory",
    "TaskItemState",
    "TaskQueueActions",
    "TaskQueueController",
    "TaskQueueFilter",
    "TaskQueueItem",
    "TaskQueueListModel",
    "TaskQueueModule",
    "TaskQueuePanel",
    "TaskQueueSidebar",
    "TaskQueueSnapshot",
    "build_task_queue_snapshot",
    "task_category_label_zh",
    "task_state_label_zh",
]
