"""Wield Subtitle Studio tool package (`wield.tools.subtitle_studio`).

Pure-Python controller, gateway client, dependency readiness, and formatting helpers load
without importing `PySide6` so headless Linux CI runners without `libEGL.so.1` can import
and test the controller cleanly. Qt widget classes load lazily via PEP 562 `__getattr__`.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

from wield.tools.subtitle_studio.controller import (
    DEFAULT_MODEL_ID_BY_ENGINE,
    DEFAULT_STEP_MS,
    MAX_ASR_PROMPT_CHARS,
    PROMPT_CAPABLE_ASR_ENGINES,
    QUICK_ASR_LANGUAGE_OPTIONS,
    SPEED_PRESETS,
    AsrGatewayClient,
    AsrStateSnapshot,
    DependencyReadiness,
    ExportFormat,
    HttpAsrGatewayClient,
    SubtitleStudioController,
    default_export_dir,
    discover_gateway_base_url,
    find_active_segment_index,
    find_adjacent_segment,
    format_duration_compact,
    format_file_size,
    format_missing_asr_dependency_zh,
    format_time_hms,
    inspect_studio_dependencies,
    merge_asr_hotwords_prompts,
    normalize_session_asr_prompt,
    parse_sse_lines,
    resolve_media_store_db_path,
    reveal_path_in_file_manager,
    scan_filesystem_media_records,
    status_display_label,
    status_symbol_glyph,
    step_speed,
)
from wield.tools.subtitle_studio.gb_subtitle import (
    GB_BOTTOM_MARGIN_RATIO_CONTROLS,
    GB_BOTTOM_MARGIN_RATIO_HIDDEN,
    GB_DEFAULT_FONT_FAMILY,
    GB_DEFAULT_RES_X,
    GB_DEFAULT_RES_Y,
    GB_MAX_CJK_PER_LINE,
    GB_MAX_LINES,
    GbSubtitleLayout,
    build_mpv_gb_ass_overlay,
    compute_gb_subtitle_layout,
    escape_ass_text,
    format_gb_subtitle_lines,
)

if TYPE_CHECKING:
    from wield.tools.subtitle_studio.control_bar import (
        CONTROL_BAR_HEIGHT,
        AsrHotwordsDialog,
        SubtitleControlBar,
        compact_asr_model_label,
    )
    from wield.tools.subtitle_studio.file_model import (
        DEFAULT_PAGE_SIZE,
        MAX_CACHED_PAGES,
        MEDIA_ROW_HEIGHT,
        MediaFileItemDelegate,
        MediaFileListModel,
        MediaFileRoles,
        format_media_meta_line,
    )
    from wield.tools.subtitle_studio.immersive_bar import (
        IMMERSIVE_BAR_HEIGHT,
        BilibiliImmersiveBar,
    )
    from wield.tools.subtitle_studio.left_sidebar import (
        SEARCH_DEBOUNCE_MS,
        STATUS_FILTER_OPTIONS,
        SubtitleLeftSidebar,
    )
    from wield.tools.subtitle_studio.module import (
        MODULE_ICON,
        MODULE_ID,
        MODULE_TITLE,
        SubtitleStudioModule,
        compile_subtitle_studio_qss,
    )
    from wield.tools.subtitle_studio.player_panel import (
        SubtitlePlayerPanel,
        SubtitleShortcutFilter,
        is_text_input_widget,
        should_ignore_playback_shortcut,
    )
    from wield.tools.subtitle_studio.right_sidebar import (
        CROSS_SEARCH_DEBOUNCE_MS,
        SEARCH_HIT_ROW_HEIGHT,
        SUBTITLE_ROW_MIN_HEIGHT,
        SearchHitDelegate,
        SearchHitListModel,
        SearchHitRoles,
        SubtitleItemDelegate,
        SubtitleListModel,
        SubtitleRightSidebar,
        SubtitleRoles,
    )

_LAZY_EXPORTS: dict[str, str] = {
    "AsrHotwordsDialog": "wield.tools.subtitle_studio.control_bar",
    "BilibiliImmersiveBar": "wield.tools.subtitle_studio.immersive_bar",
    "CONTROL_BAR_HEIGHT": "wield.tools.subtitle_studio.control_bar",
    "IMMERSIVE_BAR_HEIGHT": "wield.tools.subtitle_studio.immersive_bar",
    "SubtitleControlBar": "wield.tools.subtitle_studio.control_bar",
    "compact_asr_model_label": "wield.tools.subtitle_studio.control_bar",
    "DEFAULT_PAGE_SIZE": "wield.tools.subtitle_studio.file_model",
    "MAX_CACHED_PAGES": "wield.tools.subtitle_studio.file_model",
    "MEDIA_ROW_HEIGHT": "wield.tools.subtitle_studio.file_model",
    "MediaFileItemDelegate": "wield.tools.subtitle_studio.file_model",
    "MediaFileListModel": "wield.tools.subtitle_studio.file_model",
    "MediaFileRoles": "wield.tools.subtitle_studio.file_model",
    "format_media_meta_line": "wield.tools.subtitle_studio.file_model",
    "SEARCH_DEBOUNCE_MS": "wield.tools.subtitle_studio.left_sidebar",
    "STATUS_FILTER_OPTIONS": "wield.tools.subtitle_studio.left_sidebar",
    "SubtitleLeftSidebar": "wield.tools.subtitle_studio.left_sidebar",
    "MODULE_ICON": "wield.tools.subtitle_studio.module",
    "MODULE_ID": "wield.tools.subtitle_studio.module",
    "MODULE_TITLE": "wield.tools.subtitle_studio.module",
    "SubtitleStudioModule": "wield.tools.subtitle_studio.module",
    "compile_subtitle_studio_qss": "wield.tools.subtitle_studio.module",
    "SubtitlePlayerPanel": "wield.tools.subtitle_studio.player_panel",
    "SubtitleShortcutFilter": "wield.tools.subtitle_studio.player_panel",
    "is_text_input_widget": "wield.tools.subtitle_studio.player_panel",
    "should_ignore_playback_shortcut": "wield.tools.subtitle_studio.player_panel",
    "CROSS_SEARCH_DEBOUNCE_MS": "wield.tools.subtitle_studio.right_sidebar",
    "SEARCH_HIT_ROW_HEIGHT": "wield.tools.subtitle_studio.right_sidebar",
    "SUBTITLE_ROW_MIN_HEIGHT": "wield.tools.subtitle_studio.right_sidebar",
    "SearchHitDelegate": "wield.tools.subtitle_studio.right_sidebar",
    "SearchHitListModel": "wield.tools.subtitle_studio.right_sidebar",
    "SearchHitRoles": "wield.tools.subtitle_studio.right_sidebar",
    "SubtitleItemDelegate": "wield.tools.subtitle_studio.right_sidebar",
    "SubtitleListModel": "wield.tools.subtitle_studio.right_sidebar",
    "SubtitleRightSidebar": "wield.tools.subtitle_studio.right_sidebar",
    "SubtitleRoles": "wield.tools.subtitle_studio.right_sidebar",
}


def __getattr__(name: str) -> Any:
    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = importlib.import_module(module_name)
    value = getattr(module, name)
    globals()[name] = value
    return value


__all__ = [
    "AsrGatewayClient",
    "AsrHotwordsDialog",
    "AsrStateSnapshot",
    "BilibiliImmersiveBar",
    "CONTROL_BAR_HEIGHT",
    "CROSS_SEARCH_DEBOUNCE_MS",
    "DEFAULT_MODEL_ID_BY_ENGINE",
    "DEFAULT_PAGE_SIZE",
    "DEFAULT_STEP_MS",
    "DependencyReadiness",
    "ExportFormat",
    "GB_BOTTOM_MARGIN_RATIO_CONTROLS",
    "GB_BOTTOM_MARGIN_RATIO_HIDDEN",
    "GB_DEFAULT_FONT_FAMILY",
    "GB_DEFAULT_RES_X",
    "GB_DEFAULT_RES_Y",
    "GB_MAX_CJK_PER_LINE",
    "GB_MAX_LINES",
    "GbSubtitleLayout",
    "HttpAsrGatewayClient",
    "IMMERSIVE_BAR_HEIGHT",
    "MAX_ASR_PROMPT_CHARS",
    "MAX_CACHED_PAGES",
    "MEDIA_ROW_HEIGHT",
    "MODULE_ICON",
    "MODULE_ID",
    "MODULE_TITLE",
    "MediaFileItemDelegate",
    "MediaFileListModel",
    "MediaFileRoles",
    "PROMPT_CAPABLE_ASR_ENGINES",
    "QUICK_ASR_LANGUAGE_OPTIONS",
    "SEARCH_DEBOUNCE_MS",
    "SEARCH_HIT_ROW_HEIGHT",
    "SPEED_PRESETS",
    "STATUS_FILTER_OPTIONS",
    "SUBTITLE_ROW_MIN_HEIGHT",
    "SearchHitDelegate",
    "SearchHitListModel",
    "SearchHitRoles",
    "SubtitleControlBar",
    "SubtitleItemDelegate",
    "SubtitleLeftSidebar",
    "SubtitleListModel",
    "SubtitlePlayerPanel",
    "SubtitleRightSidebar",
    "SubtitleRoles",
    "SubtitleShortcutFilter",
    "SubtitleStudioController",
    "SubtitleStudioModule",
    "build_mpv_gb_ass_overlay",
    "compact_asr_model_label",
    "compile_subtitle_studio_qss",
    "compute_gb_subtitle_layout",
    "default_export_dir",
    "discover_gateway_base_url",
    "escape_ass_text",
    "find_active_segment_index",
    "find_adjacent_segment",
    "format_duration_compact",
    "format_file_size",
    "format_gb_subtitle_lines",
    "format_media_meta_line",
    "format_missing_asr_dependency_zh",
    "format_time_hms",
    "inspect_studio_dependencies",
    "is_text_input_widget",
    "merge_asr_hotwords_prompts",
    "normalize_session_asr_prompt",
    "parse_sse_lines",
    "resolve_media_store_db_path",
    "reveal_path_in_file_manager",
    "scan_filesystem_media_records",
    "should_ignore_playback_shortcut",
    "status_display_label",
    "status_symbol_glyph",
    "step_speed",
]
