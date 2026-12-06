"""Wield 5-region native workbench shell and global status bar."""

from __future__ import annotations

from wield.workbench.main_dock import (
    ACTIVITY_RAIL_WIDTH,
    DEFAULT_LEFT_SIDEBAR_WIDTH,
    DEFAULT_RIGHT_SIDEBAR_WIDTH,
    DEFAULT_WINDOW_HEIGHT,
    DEFAULT_WINDOW_WIDTH,
    MIN_WINDOW_HEIGHT,
    MIN_WINDOW_WIDTH,
    TITLEBAR_HEIGHT,
    MainDockWindow,
    ModuleRegistration,
    RailPosition,
)
from wield.workbench.status_bar import (
    STATUS_BAR_HEIGHT,
    SYSMEM_OVERFLOW_WARN_MB,
    GlobalStatusBar,
)

__all__ = [
    "ACTIVITY_RAIL_WIDTH",
    "DEFAULT_LEFT_SIDEBAR_WIDTH",
    "DEFAULT_RIGHT_SIDEBAR_WIDTH",
    "DEFAULT_WINDOW_HEIGHT",
    "DEFAULT_WINDOW_WIDTH",
    "GlobalStatusBar",
    "MIN_WINDOW_HEIGHT",
    "MIN_WINDOW_WIDTH",
    "MainDockWindow",
    "ModuleRegistration",
    "RailPosition",
    "STATUS_BAR_HEIGHT",
    "SYSMEM_OVERFLOW_WARN_MB",
    "TITLEBAR_HEIGHT",
]
