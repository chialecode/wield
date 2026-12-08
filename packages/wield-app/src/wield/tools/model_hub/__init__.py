"""Model & Component Download Management Center (`model_hub`, `dock_only`).

Pure-Python `ModelHubController` is exported directly without pulling in `PySide6`;
Qt widget classes are loaded lazily via PEP 562 `__getattr__`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from wield.tools.model_hub.controller import (
    CATEGORY_ENTRIES,
    COMPANION_ALIGNER_ENGINE,
    COMPANION_ALIGNER_HINT_ZH,
    DEFAULT_SUBTITLE_BUNDLE_ID,
    ESSENTIAL_SUBTITLE_BUNDLE_IDS,
    HF_PRIVACY_LOCK_NOTICE,
    HF_SEARCH_PRESETS,
    KIND_FILTER_ENTRIES,
    PRIVACY_LOCK_BANNER_TEXT,
    AssetCategory,
    AssetItemState,
    AssetKindFilter,
    BundleReadiness,
    HfRepoInspectState,
    HfSearchState,
    HubSummary,
    ModelHubController,
    ModelHubListener,
    StatusTone,
    asset_capability_zh,
    asset_display_title,
    custom_hf_asset_id,
    engine_display_name,
    format_bytes,
    format_count,
    format_scene_tags_zh,
    format_speed,
    format_used_by_apps_zh,
    is_companion_aligner_engine,
    license_pill_text,
    scene_tag_label_zh,
    status_label_zh,
    status_pill_text,
    status_semantic_tone,
)

if TYPE_CHECKING:
    from wield.tools.model_hub.left_sidebar import ModelHubLeftSidebar as ModelHubLeftSidebar
    from wield.tools.model_hub.main_panel import (
        AssetCardWidget as AssetCardWidget,
        HfSearchResultCard as HfSearchResultCard,
        ModelHubMainPanel as ModelHubMainPanel,
    )
    from wield.tools.model_hub.module import ModelHubModule as ModelHubModule, ModelHubQtBridge as ModelHubQtBridge
    from wield.tools.model_hub.right_sidebar import ModelHubRightSidebar as ModelHubRightSidebar


def __getattr__(name: str) -> object:
    if name == "ModelHubLeftSidebar":
        from wield.tools.model_hub.left_sidebar import ModelHubLeftSidebar

        return ModelHubLeftSidebar
    if name in {"AssetCardWidget", "HfSearchResultCard", "ModelHubMainPanel"}:
        from wield.tools.model_hub import main_panel

        return getattr(main_panel, name)
    if name == "ModelHubRightSidebar":
        from wield.tools.model_hub.right_sidebar import ModelHubRightSidebar

        return ModelHubRightSidebar
    if name in {"ModelHubModule", "ModelHubQtBridge"}:
        from wield.tools.model_hub import module

        return getattr(module, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "AssetCardWidget",
    "AssetCategory",
    "AssetItemState",
    "AssetKindFilter",
    "BundleReadiness",
    "CATEGORY_ENTRIES",
    "COMPANION_ALIGNER_ENGINE",
    "COMPANION_ALIGNER_HINT_ZH",
    "DEFAULT_SUBTITLE_BUNDLE_ID",
    "ESSENTIAL_SUBTITLE_BUNDLE_IDS",
    "HF_PRIVACY_LOCK_NOTICE",
    "HF_SEARCH_PRESETS",
    "HfRepoInspectState",
    "HfSearchResultCard",
    "HfSearchState",
    "HubSummary",
    "KIND_FILTER_ENTRIES",
    "ModelHubController",
    "ModelHubLeftSidebar",
    "ModelHubListener",
    "ModelHubMainPanel",
    "ModelHubModule",
    "ModelHubQtBridge",
    "ModelHubRightSidebar",
    "PRIVACY_LOCK_BANNER_TEXT",
    "StatusTone",
    "asset_capability_zh",
    "asset_display_title",
    "custom_hf_asset_id",
    "engine_display_name",
    "format_bytes",
    "format_count",
    "format_scene_tags_zh",
    "format_speed",
    "format_used_by_apps_zh",
    "is_companion_aligner_engine",
    "license_pill_text",
    "scene_tag_label_zh",
    "status_label_zh",
    "status_pill_text",
    "status_semantic_tone",
]
