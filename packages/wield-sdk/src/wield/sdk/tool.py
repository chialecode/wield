"""Runtime extension protocols for Wield tools with strictly zero GUI toolkit coupling."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from wield.sdk.manifest import ToolManifest


@dataclass(frozen=True, slots=True)
class ToolContext:
    """Read-only host context injected into a WieldTool upon activation."""

    channel: str
    gateway_base_url: str | None = None
    privacy_lock: bool = False
    data_dir: str | None = None


@runtime_checkable
class WieldTool(Protocol):
    """GUI-agnostic contract implemented by dockable and standalone Wield tools."""

    @property
    def manifest(self) -> ToolManifest:
        """Return the static ToolManifest describing this tool."""
        ...

    def create_widget(self, context: ToolContext) -> object:
        """Lazily build and return the tool's UI widget or headless handle."""
        ...

    def handle_payload(self, payload: Mapping[str, object]) -> bool:
        """Handle an inbound URI, CLI, or clipboard handoff payload."""
        ...

    def can_close(self) -> bool:
        """Return True iff the tool has no active unsaved work blocking close."""
        ...

    def shutdown(self) -> None:
        """Release tool resources cleanly before exit."""
        ...
