"""Native Zero-WebView LLM Chat Workbench (`ai_workbench`, `dock_only`).

Keeps `__init__.py` strictly free of `PySide6` imports so pure-Python controller tests
and headless Linux CI runs never pull Qt GUI libraries.
"""

from __future__ import annotations

from wield.tools.ai_workbench.controller import (
    MODULE_ICON,
    MODULE_ID,
    MODULE_TITLE,
    NO_MODEL_SELECTED_ZH,
    NO_PROVIDER_CONFIGURED_ZH,
    OFFLINE_PRIVACY_ERROR_CODE,
    PRIVACY_LOCK_CHAT_BLOCKED_ZH,
    STARTER_PROMPTS,
    AiWorkbenchController,
    AiWorkbenchListener,
    HttpLlmStreamingClient,
    LlmClientError,
    LlmStreamingClient,
    ProviderOption,
    StreamingTurnUpdate,
    auto_title_from_prompt,
    is_provider_loopback,
)

__all__ = [
    "AiWorkbenchController",
    "AiWorkbenchListener",
    "HttpLlmStreamingClient",
    "LlmClientError",
    "LlmStreamingClient",
    "MODULE_ICON",
    "MODULE_ID",
    "MODULE_TITLE",
    "NO_MODEL_SELECTED_ZH",
    "NO_PROVIDER_CONFIGURED_ZH",
    "OFFLINE_PRIVACY_ERROR_CODE",
    "PRIVACY_LOCK_CHAT_BLOCKED_ZH",
    "ProviderOption",
    "STARTER_PROMPTS",
    "StreamingTurnUpdate",
    "auto_title_from_prompt",
    "is_provider_loopback",
]
