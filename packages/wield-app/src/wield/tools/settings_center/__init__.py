"""Native Settings & About Center (`settings_center`, `dock_only`).

Pure-Python configuration helpers, category metadata, and `LICENSE` / `THIRD-PARTY-NOTICES.txt`
loaders live here with zero `PySide6` imports so headless Linux CI runs them without Qt GUI
dependencies. Qt widgets are loaded lazily via PEP 562 `__getattr__`.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from wield.core.config import AsrEngineName, ConfigManager, ThemeMode, WieldConfig
from wield.core.lifecycle import resolve_launcher_exe, resolve_runtime_version
from wield.core.paths import WieldPaths
from wield.media.asset_catalog import MANAGED_ASSETS, validate_http_url
from wield.sdk.model_types import AssetKind

if TYPE_CHECKING:
    from wield.tools.settings_center.left_sidebar import (
        SettingsCenterLeftSidebar as SettingsCenterLeftSidebar,
    )
    from wield.tools.settings_center.module import SettingsCenterModule as SettingsCenterModule
    from wield.tools.settings_center.panel import SettingsCenterPanel as SettingsCenterPanel

SettingsCategoryId = Literal["appearance", "storage", "sources", "asr", "about"]

SETTINGS_CATEGORIES: tuple[tuple[SettingsCategoryId, str, str], ...] = (
    ("appearance", "外观与界面", "切换浅色、深色或跟随系统外观，并按需控制强调色风格"),
    ("storage", "存储与路径", "查看通道数据与用户导出目录，或将模型权重迁移至非系统盘"),
    ("sources", "下载源与工具", "官方源直连策略、自定义端点覆写与本机外部工具路径"),
    ("asr", "语音识别（ASR）", "配置字幕工坊离线语音识别的默认引擎、语言、静音检测与线程数"),
    ("about", "关于与许可", "查看版本通道摘要、MIT 许可证与第三方开源软件声明"),
)

QT_LGPL_SOURCE_URL = "https://download.qt.io/official_releases/qt/"
PYSIDE6_REPO_URL = "https://code.qt.io/cgit/pyside/pyside-setup.git/"

THEME_MODE_OPTIONS: tuple[tuple[ThemeMode, str], ...] = (
    ("system", "跟随系统"),
    ("light", "浅色"),
    ("dark", "深色"),
)

ASR_ENGINE_OPTIONS: tuple[tuple[AsrEngineName, str], ...] = (
    ("sensevoice", "SenseVoiceSmall（默认普通话 · 推荐）"),
    ("paraformer", "Paraformer-zh（中文高精度）"),
    ("whisper", "Whisper（多语种可选）"),
)

ASR_LANGUAGE_PRESETS: tuple[str, ...] = ("zh", "auto", "en", "ja", "ko", "yue")

_FALLBACK_MIT_SUMMARY = (
    "MIT License\n\n"
    "Copyright (c) 2026 ChialeCode\n\n"
    "Wield source code and documentation are distributed under the MIT License."
)

_FALLBACK_THIRD_PARTY_SUMMARY = (
    "THIRD-PARTY SOFTWARE NOTICES AND INFORMATION\n\n"
    "Wield uses PySide6-Essentials and shiboken6 dynamically linked under LGPL-3.0-only.\n"
    f"Qt Source Archive: {QT_LGPL_SOURCE_URL}\n"
    f"PySide6 Repository: {PYSIDE6_REPO_URL}\n"
)


@dataclass(frozen=True, slots=True)
class LegalDocuments:
    """Loaded verbatim MIT `LICENSE` and `THIRD-PARTY-NOTICES.txt` texts."""

    license_text: str
    license_path: Path | None
    notices_text: str
    notices_path: Path | None


def parse_settings_category(category_id: str) -> SettingsCategoryId:
    """Validate and narrow a settings category identifier string to `SettingsCategoryId`."""
    if category_id == "appearance":
        return "appearance"
    if category_id == "storage":
        return "storage"
    if category_id == "sources":
        return "sources"
    if category_id == "asr":
        return "asr"
    if category_id == "about":
        return "about"
    raise KeyError(f"Unknown settings category: {category_id!r}")


_FOLLOW_SYSTEM_ACCENT_FIELD = "follow_system_accent"


def config_supports_follow_system_accent(config: WieldConfig | None = None) -> bool:
    """Return True when `WieldConfig` exposes the optional `follow_system_accent` field."""
    model_fields: object = getattr(WieldConfig, "model_fields", None)
    if isinstance(model_fields, dict) and _FOLLOW_SYSTEM_ACCENT_FIELD in model_fields:
        return True
    return config is not None and hasattr(config, _FOLLOW_SYSTEM_ACCENT_FIELD)


def get_follow_system_accent(config: WieldConfig) -> bool:
    """Read optional `follow_system_accent` from `config`, defaulting to `False`."""
    return bool(getattr(config, _FOLLOW_SYSTEM_ACCENT_FIELD, False))


def resolve_documents_dir(paths: WieldPaths) -> Path:
    """Return `paths.documents` when available on `WieldPaths`, falling back to `paths.workspace`."""
    raw = getattr(paths, "documents", None)
    if isinstance(raw, Path):
        return raw
    return paths.workspace


def resolve_effective_models_dir(paths: WieldPaths, config: WieldConfig) -> Path:
    """Return the active models directory honoring `config.models_dir` when set."""
    raw = config.models_dir.strip()
    if raw:
        return Path(raw).expanduser().resolve()
    return paths.models


def locate_legal_file(
    filename: str,
    *,
    app_root: Path | None = None,
    repo_root: Path | None = None,
) -> Path | None:
    """Locate `LICENSE` or `THIRD-PARTY-NOTICES.txt` in an installed directory or source checkout."""
    candidates: list[Path] = []
    if app_root is not None:
        base = app_root.expanduser().resolve()
        candidates.extend([base / filename, base / "licenses" / filename, base.parent / filename])
    else:
        launcher = resolve_launcher_exe()
        if launcher is not None:
            base = launcher.parent.resolve()
            candidates.extend([base / filename, base / "licenses" / filename])

    if repo_root is not None:
        candidates.append(repo_root.expanduser().resolve() / filename)
    else:
        here = Path(__file__).resolve()
        for parent in here.parents:
            candidate = parent / filename
            if candidate.is_file():
                candidates.append(candidate)
                break

    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def load_legal_documents(
    *,
    app_root: Path | None = None,
    repo_root: Path | None = None,
) -> LegalDocuments:
    """Load verbatim `LICENSE` and `THIRD-PARTY-NOTICES.txt` (DEC-003) with safe fallback."""
    license_path = locate_legal_file("LICENSE", app_root=app_root, repo_root=repo_root)
    notices_path = locate_legal_file("THIRD-PARTY-NOTICES.txt", app_root=app_root, repo_root=repo_root)

    if license_path is not None:
        try:
            license_text = license_path.read_text(encoding="utf-8")
        except OSError:
            license_text = _FALLBACK_MIT_SUMMARY
    else:
        license_text = _FALLBACK_MIT_SUMMARY

    if notices_path is not None:
        try:
            notices_text = notices_path.read_text(encoding="utf-8")
        except OSError:
            notices_text = _FALLBACK_THIRD_PARTY_SUMMARY
    else:
        notices_text = _FALLBACK_THIRD_PARTY_SUMMARY

    return LegalDocuments(
        license_text=license_text,
        license_path=license_path,
        notices_text=notices_text,
        notices_path=notices_path,
    )


def default_model_id_for_engine(engine: AsrEngineName) -> str:
    """Return the canonical curated ASR `asset_id` matching `engine`, or `""` if none exists."""
    engine_lower = engine.strip().lower()
    matching = [
        spec
        for spec in MANAGED_ASSETS
        if spec.kind == AssetKind.ASR_MODEL and spec.engine.strip().lower() == engine_lower
    ]
    for spec in matching:
        if spec.default_recommended:
            return spec.asset_id
    return matching[0].asset_id if matching else ""


def engine_matches_model_id(engine: AsrEngineName, model_id: str) -> bool:
    """Return True iff `model_id` is a curated ASR asset whose engine matches `engine`."""
    cleaned = model_id.strip()
    if not cleaned:
        return False
    engine_lower = engine.strip().lower()
    for spec in MANAGED_ASSETS:
        if spec.asset_id == cleaned and spec.kind == AssetKind.ASR_MODEL:
            return spec.engine.strip().lower() == engine_lower
    return False


def apply_settings_update(
    config_manager: ConfigManager,
    *,
    theme: ThemeMode | None = None,
    follow_system_accent: bool | None = None,
    models_dir: str | None = None,
    custom_hf_endpoint: str | None = None,
    ffmpeg_path: str | None = None,
    mpv_path: str | None = None,
    asr_engine: AsrEngineName | None = None,
    asr_language: str | None = None,
    asr_vad_enabled: bool | None = None,
    asr_num_threads: int | None = None,
) -> WieldConfig:
    """Validate and atomically persist updated settings into `config.toml`."""
    validated_hf: str | None = None
    if custom_hf_endpoint is not None:
        cleaned_hf = custom_hf_endpoint.strip().rstrip("/")
        validated_hf = validate_http_url(cleaned_hf) if cleaned_hf else ""

    normalized_models: str | None = None
    if models_dir is not None:
        cleaned_models = models_dir.strip()
        normalized_models = str(Path(cleaned_models).expanduser().resolve()) if cleaned_models else ""

    def _apply(cfg: WieldConfig) -> WieldConfig:
        if theme is not None:
            cfg.theme = theme
        if follow_system_accent is not None and config_supports_follow_system_accent(cfg):
            setattr(cfg, _FOLLOW_SYSTEM_ACCENT_FIELD, bool(follow_system_accent))
        if normalized_models is not None:
            cfg.models_dir = normalized_models
        if validated_hf is not None:
            cfg.custom_hf_endpoint = validated_hf
        if ffmpeg_path is not None or mpv_path is not None:
            next_tools = dict(cfg.tool_paths)
            if ffmpeg_path is not None:
                val = ffmpeg_path.strip()
                if val:
                    next_tools["ffmpeg"] = val
                else:
                    next_tools.pop("ffmpeg", None)
            if mpv_path is not None:
                val = mpv_path.strip()
                if val:
                    next_tools["mpv"] = val
                else:
                    next_tools.pop("mpv", None)
            cfg.tool_paths = next_tools
        if asr_engine is not None:
            cfg.asr.default_engine = asr_engine
            if not engine_matches_model_id(asr_engine, cfg.asr.default_model_id):
                cfg.asr.default_model_id = default_model_id_for_engine(asr_engine)
        if asr_language is not None:
            cfg.asr.language = asr_language.strip() or "zh"
        if asr_vad_enabled is not None:
            cfg.asr.vad_enabled = bool(asr_vad_enabled)
        if asr_num_threads is not None:
            cfg.asr.num_threads = max(1, min(64, int(asr_num_threads)))
        return cfg

    return config_manager.update(_apply)


def __getattr__(name: str) -> object:
    if name == "SettingsCenterLeftSidebar":
        from wield.tools.settings_center.left_sidebar import SettingsCenterLeftSidebar

        return SettingsCenterLeftSidebar
    if name == "SettingsCenterPanel":
        from wield.tools.settings_center.panel import SettingsCenterPanel

        return SettingsCenterPanel
    if name == "SettingsCenterModule":
        from wield.tools.settings_center.module import SettingsCenterModule

        return SettingsCenterModule
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "ASR_ENGINE_OPTIONS",
    "ASR_LANGUAGE_PRESETS",
    "LegalDocuments",
    "PYSIDE6_REPO_URL",
    "QT_LGPL_SOURCE_URL",
    "SETTINGS_CATEGORIES",
    "SettingsCategoryId",
    "SettingsCenterLeftSidebar",
    "SettingsCenterModule",
    "SettingsCenterPanel",
    "THEME_MODE_OPTIONS",
    "apply_settings_update",
    "config_supports_follow_system_accent",
    "default_model_id_for_engine",
    "engine_matches_model_id",
    "get_follow_system_accent",
    "load_legal_documents",
    "locate_legal_file",
    "parse_settings_category",
    "resolve_documents_dir",
    "resolve_effective_models_dir",
    "resolve_runtime_version",
]
