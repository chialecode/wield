"""Immutable static ToolManifest registry enforcing Wield's Fixed Selective Standalone list.

Architecture baseline (7 product standalone capabilities / 8 static standalone tool IDs; stages aligned with DEC-023):
1. `snap_pin`        -> capability `snap_and_pin`         (L0 `micro_resident`, MVP-2)
2. `lingua_ocr`      -> capability `lingua_ocr_translate` (L0 `micro_resident`, MVP-2)
3. `media_forge`     -> capability `media_transcode`      (L2 `detached_and_direct`, MVP-2)
4a. `subtitle_studio` -> capability `speech_and_subtitle` (L2 `detached_and_direct`, MVP-1)
4b. `voice_dictation` -> capability `speech_and_subtitle` (L0 `micro_resident`, V1)
5. `ai_gateway`      -> capability `local_ai_gateway`     (L1 `headless_daemon`, MVP-1)
6. `batch_ocr`       -> capability `batch_ocr`            (L2 `detached_and_direct`, V1)
7. `quick_chat`      -> capability `quick_chat`           (L2 `detached_and_direct`, V1)

Management modules (`glossary_hub`, `task_queue`, `model_hub`, `settings_center` in MVP-1; `ai_workbench` in MVP-2)
are permanently locked to `dock_only`. No runtime mutation or user-customizable standalone API exists.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal

StandaloneMode = Literal[
    "dock_only",
    "micro_resident",
    "detached_and_direct",
    "headless_daemon",
]

ToolCategory = Literal[
    "visual_language",
    "media_audio",
    "ai_assistant",
    "gateway_service",
    "dock_management",
]

ProcessLayer = Literal["L0", "L1", "L2"]
GatewayDependency = Literal["none", "lazy", "required"]
DeliveryStage = Literal["MVP-1", "MVP-2", "V1", "V2"]


@dataclass(frozen=True, slots=True)
class ToolManifest:
    """Static read-only metadata for a built-in Wield tool or management module."""

    tool_id: str
    display_name: str
    category: ToolCategory
    capability_group: str | None
    standalone_mode: StandaloneMode
    process_layer: ProcessLayer
    supports_detached_window: bool
    supports_direct_launch: bool
    supports_cli: bool
    uri_host: str | None
    aumid_suffix: str
    requires_gateway: GatewayDependency
    stage: DeliveryStage
    cli_aliases: tuple[str, ...] = ()
    context_exts: tuple[str, ...] = ()

    @property
    def is_standalone(self) -> bool:
        """Return True iff this tool is part of the fixed standalone list."""
        return self.standalone_mode != "dock_only"

    def aumid(self, prefix: str = "Wield") -> str:
        """Build the Windows AppUserModelID for independent taskbar grouping."""
        return f"{prefix}.{self.aumid_suffix}"


_RAW_MANIFESTS: tuple[ToolManifest, ...] = (
    # --- Fixed Standalone List: 7 product capabilities mapped to 8 static tool IDs ---
    ToolManifest(
        tool_id="snap_pin",
        display_name="极速截图与贴图",
        category="visual_language",
        capability_group="snap_and_pin",
        standalone_mode="micro_resident",
        process_layer="L0",
        supports_detached_window=True,
        supports_direct_launch=True,
        supports_cli=True,
        uri_host="snap",
        aumid_suffix="Tool.SnapPin",
        requires_gateway="lazy",
        stage="MVP-2",
        cli_aliases=("snap",),
    ),
    ToolManifest(
        tool_id="lingua_ocr",
        display_name="划词与截图 OCR/翻译",
        category="visual_language",
        capability_group="lingua_ocr_translate",
        standalone_mode="micro_resident",
        process_layer="L0",
        supports_detached_window=True,
        supports_direct_launch=True,
        supports_cli=True,
        uri_host="translate",
        aumid_suffix="Tool.Lingua",
        requires_gateway="lazy",
        stage="MVP-2",
        cli_aliases=("translate",),
    ),
    ToolManifest(
        tool_id="media_forge",
        display_name="现代小丸音视频转码工坊",
        category="media_audio",
        capability_group="media_transcode",
        standalone_mode="detached_and_direct",
        process_layer="L2",
        supports_detached_window=True,
        supports_direct_launch=True,
        supports_cli=True,
        uri_host="transcode",
        aumid_suffix="Tool.MediaForge",
        requires_gateway="none",
        stage="MVP-2",
        cli_aliases=("transcode",),
        context_exts=(".mp4", ".mkv", ".mov", ".webm", ".avi", ".flv", ".ts", ".m4v"),
    ),
    ToolManifest(
        tool_id="subtitle_studio",
        display_name="音视频离线转字幕工坊",
        category="media_audio",
        capability_group="speech_and_subtitle",
        standalone_mode="detached_and_direct",
        process_layer="L2",
        supports_detached_window=True,
        supports_direct_launch=True,
        supports_cli=True,
        uri_host="asr",
        aumid_suffix="Tool.SubtitleStudio",
        requires_gateway="lazy",
        stage="MVP-1",
        cli_aliases=("asr",),
        context_exts=(".mp4", ".mkv", ".mov", ".mp3", ".wav", ".flac", ".m4a", ".ogg"),
    ),
    ToolManifest(
        tool_id="voice_dictation",
        display_name="按住说话实时语音听写",
        category="media_audio",
        capability_group="speech_and_subtitle",
        standalone_mode="micro_resident",
        process_layer="L0",
        supports_detached_window=True,
        supports_direct_launch=True,
        supports_cli=True,
        uri_host="dictate",
        aumid_suffix="Tool.VoiceDictation",
        requires_gateway="lazy",
        stage="V1",
        cli_aliases=("dictate",),
    ),
    ToolManifest(
        tool_id="ai_gateway",
        display_name="本地 AI 模型网关",
        category="gateway_service",
        capability_group="local_ai_gateway",
        standalone_mode="headless_daemon",
        process_layer="L1",
        supports_detached_window=False,
        supports_direct_launch=True,
        supports_cli=True,
        uri_host=None,
        aumid_suffix="Service.Gateway",
        requires_gateway="required",
        stage="MVP-1",
        cli_aliases=("gateway",),
    ),
    ToolManifest(
        tool_id="batch_ocr",
        display_name="批量图片/PDF 离线 OCR",
        category="visual_language",
        capability_group="batch_ocr",
        standalone_mode="detached_and_direct",
        process_layer="L2",
        supports_detached_window=True,
        supports_direct_launch=True,
        supports_cli=True,
        uri_host="ocr",
        aumid_suffix="Tool.BatchOCR",
        requires_gateway="lazy",
        stage="V1",
        cli_aliases=("ocr",),
        context_exts=(".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tiff", ".pdf"),
    ),
    ToolManifest(
        tool_id="quick_chat",
        display_name="AI 快捷伴随浮窗",
        category="ai_assistant",
        capability_group="quick_chat",
        standalone_mode="detached_and_direct",
        process_layer="L2",
        supports_detached_window=True,
        supports_direct_launch=True,
        supports_cli=True,
        uri_host="chat",
        aumid_suffix="Tool.QuickChat",
        requires_gateway="required",
        stage="V1",
        cli_aliases=("chat",),
    ),
    # --- Dock-Only Management Modules (permanently docked inside Main Dock) ---
    ToolManifest(
        tool_id="ai_workbench",
        display_name="大模型完整工作台",
        category="dock_management",
        capability_group=None,
        standalone_mode="dock_only",
        process_layer="L0",
        supports_detached_window=False,
        supports_direct_launch=False,
        supports_cli=False,
        uri_host=None,
        aumid_suffix="App.MainDock",
        requires_gateway="required",
        stage="MVP-2",
    ),
    ToolManifest(
        tool_id="glossary_hub",
        display_name="术语库与专有名词",
        category="dock_management",
        capability_group=None,
        standalone_mode="dock_only",
        process_layer="L0",
        supports_detached_window=False,
        supports_direct_launch=False,
        supports_cli=False,
        uri_host=None,
        aumid_suffix="App.MainDock",
        requires_gateway="none",
        stage="MVP-1",
    ),
    ToolManifest(
        tool_id="task_queue",
        display_name="后台任务队列",
        category="dock_management",
        capability_group=None,
        standalone_mode="dock_only",
        process_layer="L0",
        supports_detached_window=False,
        supports_direct_launch=False,
        supports_cli=False,
        uri_host=None,
        aumid_suffix="App.MainDock",
        requires_gateway="none",
        stage="MVP-1",
    ),
    ToolManifest(
        tool_id="model_hub",
        display_name="模型仓库与显存控制台",
        category="dock_management",
        capability_group=None,
        standalone_mode="dock_only",
        process_layer="L0",
        supports_detached_window=False,
        supports_direct_launch=False,
        supports_cli=False,
        uri_host=None,
        aumid_suffix="App.MainDock",
        requires_gateway="required",
        stage="MVP-1",
    ),
    ToolManifest(
        tool_id="settings_center",
        display_name="设置与全局热键中心",
        category="dock_management",
        capability_group=None,
        standalone_mode="dock_only",
        process_layer="L0",
        supports_detached_window=False,
        supports_direct_launch=False,
        supports_cli=False,
        uri_host=None,
        aumid_suffix="App.MainDock",
        requires_gateway="none",
        stage="MVP-1",
    ),
)

TOOL_MANIFESTS: Mapping[str, ToolManifest] = MappingProxyType({m.tool_id: m for m in _RAW_MANIFESTS})
_STANDALONE_MANIFESTS: tuple[ToolManifest, ...] = tuple(m for m in _RAW_MANIFESTS if m.is_standalone)
STANDALONE_TOOL_IDS: frozenset[str] = frozenset(m.tool_id for m in _STANDALONE_MANIFESTS)


def get_tool_manifest(tool_id: str) -> ToolManifest:
    """Return the immutable manifest for `tool_id`, raising KeyError if unknown."""
    try:
        return TOOL_MANIFESTS[tool_id]
    except KeyError as exc:
        raise KeyError(f"Unknown Wield tool_id: {tool_id!r}") from exc


def list_tool_manifests() -> tuple[ToolManifest, ...]:
    """Return all registered tool and management module manifests in canonical order."""
    return _RAW_MANIFESTS


def list_standalone_tools() -> tuple[ToolManifest, ...]:
    """Return only the fixed official standalone tools (8 static tool IDs)."""
    return _STANDALONE_MANIFESTS


def is_standalone_tool(tool_id: str) -> bool:
    """Return True iff `tool_id` is in the official fixed standalone list."""
    return tool_id in STANDALONE_TOOL_IDS
