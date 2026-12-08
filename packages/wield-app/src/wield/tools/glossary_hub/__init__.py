"""Independent `dock_only` Glossary & Proper-Noun Management Center (`glossary_hub`).

Pure-Python `GlossaryHubController` and formatting helpers load without importing `PySide6`;
Qt widgets and `GlossaryHubModule` are loaded lazily via PEP 562 `__getattr__`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from wield.tools.glossary_hub.controller import (
    PRIVACY_LOCK_BANNER_TEXT,
    PRIVACY_LOCK_BLOCKED_ERROR,
    ExportFileKind,
    GlossaryHubController,
    GlossaryHubListener,
    GlossaryHubSummary,
    GlossaryImportState,
    GlossarySearchState,
    format_reading_aliases_cell,
    parse_reading_aliases_cell,
    sanitize_export_filename,
)

if TYPE_CHECKING:
    from wield.tools.glossary_hub.left_sidebar import GlossaryHubLeftSidebar as GlossaryHubLeftSidebar
    from wield.tools.glossary_hub.main_panel import GlossaryHubMainPanel as GlossaryHubMainPanel
    from wield.tools.glossary_hub.module import (
        MODULE_ICON as MODULE_ICON,
        MODULE_ID as MODULE_ID,
        MODULE_TITLE as MODULE_TITLE,
        GlossaryHubModule as GlossaryHubModule,
        GlossaryHubQtBridge as GlossaryHubQtBridge,
    )
    from wield.tools.glossary_hub.right_sidebar import GlossaryHubRightSidebar as GlossaryHubRightSidebar


def __getattr__(name: str) -> object:
    if name == "GlossaryHubLeftSidebar":
        from wield.tools.glossary_hub.left_sidebar import GlossaryHubLeftSidebar

        return GlossaryHubLeftSidebar
    if name == "GlossaryHubMainPanel":
        from wield.tools.glossary_hub.main_panel import GlossaryHubMainPanel

        return GlossaryHubMainPanel
    if name == "GlossaryHubRightSidebar":
        from wield.tools.glossary_hub.right_sidebar import GlossaryHubRightSidebar

        return GlossaryHubRightSidebar
    if name in {"GlossaryHubModule", "GlossaryHubQtBridge", "MODULE_ICON", "MODULE_ID", "MODULE_TITLE"}:
        from wield.tools.glossary_hub import module

        return getattr(module, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "ExportFileKind",
    "GlossaryHubController",
    "GlossaryHubLeftSidebar",
    "GlossaryHubListener",
    "GlossaryHubMainPanel",
    "GlossaryHubModule",
    "GlossaryHubQtBridge",
    "GlossaryHubRightSidebar",
    "GlossaryHubSummary",
    "GlossaryImportState",
    "GlossarySearchState",
    "MODULE_ICON",
    "MODULE_ID",
    "MODULE_TITLE",
    "PRIVACY_LOCK_BANNER_TEXT",
    "PRIVACY_LOCK_BLOCKED_ERROR",
    "format_reading_aliases_cell",
    "parse_reading_aliases_cell",
    "sanitize_export_filename",
]
