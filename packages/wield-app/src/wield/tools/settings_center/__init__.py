"""Native Settings & About Center (`settings_center`, `dock_only`).

Pure-Python configuration helpers, category metadata, network proxy validation,
dynamic ASR model option builders, and `LICENSE` / `THIRD-PARTY-NOTICES.txt`
loaders live here with zero `PySide6` imports so headless Linux CI runs them
without Qt GUI dependencies. Qt widgets are loaded lazily via PEP 562 `__getattr__`.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
import re
from typing import TYPE_CHECKING, Literal

from wield.core.config import (
    AsrEngineName,
    ConfigManager,
    CustomAsrModelEntry,
    LlmConfig,
    LlmPromptStyle,
    LlmProviderEntry,
    LlmProviderKind,
    ProxyMode,
    SubtitleTranslationMode,
    ThemeMode,
    WieldConfig,
)
from wield.core.lifecycle import resolve_launcher_exe, resolve_runtime_version
from wield.core.logging_setup import LogLevelFilter, LogSource, read_recent_logs
from wield.core.paths import WieldPaths
from wield.media.asset_catalog import (
    MANAGED_ASSETS,
    OFFICIAL_HUGGINGFACE_BASE,
    make_custom_hf_asset_spec,
    resolve_asset_target_path,
    validate_asr_model_dir,
    validate_http_url,
)
from wield.media.downloader import AssetDownloader
from wield.media.network import validate_proxy_url
from wield.sdk.llm_types import validate_llm_base_url
from wield.sdk.model_types import AssetInstallStatus, AssetKind

if TYPE_CHECKING:
    from wield.tools.settings_center.left_sidebar import (
        SettingsCenterLeftSidebar as SettingsCenterLeftSidebar,
    )
    from wield.tools.settings_center.llm_page import LlmSettingsPage as LlmSettingsPage
    from wield.tools.settings_center.module import SettingsCenterModule as SettingsCenterModule
    from wield.tools.settings_center.panel import SettingsCenterPanel as SettingsCenterPanel

SettingsCategoryId = Literal["appearance", "storage", "network", "sources", "asr", "llm", "logs", "about"]

SETTINGS_CATEGORIES: tuple[tuple[SettingsCategoryId, str, str], ...] = (
    ("appearance", "外观与界面", "切换浅色、深色或跟随系统外观，并按需控制强调色风格"),
    ("storage", "存储与路径", "查看通道数据与用户导出目录，或将模型权重迁移至非系统盘"),
    ("network", "网络与代理", "配置出站代理模式、绕过规则与连通性探测，严格服从纯离线隐私锁"),
    ("sources", "下载源与工具", "官方源直连策略、自定义端点覆写与本机外部工具路径"),
    ("asr", "语音识别（ASR）", "配置字幕工坊离线语音识别的默认模型、语言、静音检测与线程数"),
    (
        "llm",
        "大模型（LLM）服务",
        "配置云端 OpenAI 兼容 API 与本机 Ollama / LM Studio，加密托管密钥并设置双语字幕默认参数",
    ),
    ("logs", "运行日志", "查看网关、ASR 与主程序运行日志，支持按来源、级别与关键词筛选"),
    ("about", "关于与许可", "查看版本通道摘要、MIT 许可证与第三方开源软件声明"),
)

QT_LGPL_SOURCE_URL = "https://download.qt.io/official_releases/qt/"
PYSIDE6_REPO_URL = "https://code.qt.io/cgit/pyside/pyside-setup.git/"

THEME_MODE_OPTIONS: tuple[tuple[ThemeMode, str], ...] = (
    ("system", "跟随系统"),
    ("light", "浅色"),
    ("dark", "深色"),
)

PROXY_MODE_OPTIONS: tuple[tuple[ProxyMode, str], ...] = (
    ("system", "跟随系统代理（推荐）"),
    ("direct", "不使用代理（直连）"),
    ("custom", "手动配置代理"),
)

ASR_ENGINE_OPTIONS: tuple[tuple[AsrEngineName, str], ...] = (
    ("sensevoice", "SenseVoiceSmall INT8（默认普通话 · 推荐）"),
    ("firered_asr2_ctc", "FireRedASR2-CTC INT8（普通话 + 中英 SOTA）"),
    ("firered_asr2_aed", "FireRedASR2-AED INT8（高精度编解码）"),
    ("funasr_nano", "Fun-ASR-Nano INT8（方言与口语 LLM-ASR）"),
    ("qwen3_asr", "Qwen3-ASR 0.6B INT8（多语种与高速语流）"),
    ("qwen3_asr_torch", "Qwen3-ASR-1.7B (PyTorch CUDA 旗舰)"),
    ("whisper_torch", "Anime-Whisper (PyTorch CUDA · 日文动漫/声优)"),
    ("paraformer", "Paraformer-zh INT8（中文长播稳健）"),
    ("whisper", "Whisper Large-v3-Turbo INT8（多语种可选）"),
)

_COMPANION_ALIGNER_ENGINE = "qwen3_forced_aligner"

_CURATED_ASR_OPTION_LABELS: dict[str, str] = {
    "qwen3-asr-1.7b-hf": "Qwen3-ASR-1.7B (PyTorch CUDA 旗舰)",
    "anime-whisper-hf": "Anime-Whisper (PyTorch CUDA · 日文动漫/声优)",
}

ASR_LANGUAGE_PRESETS: tuple[str, ...] = ("zh", "auto", "en", "ja", "ko", "yue")

LLM_PROVIDER_KIND_OPTIONS: tuple[tuple[LlmProviderKind, str], ...] = (
    ("openai_compat", "OpenAI 兼容云端"),
    ("ollama", "本机 Ollama"),
    ("lm_studio", "本机 LM Studio"),
)

LLM_TRANSLATION_MODE_OPTIONS: tuple[tuple[SubtitleTranslationMode, str], ...] = (
    ("polish_and_translate", "两阶段：日文润色 + 中文翻译（推荐）"),
    ("polish_only", "仅原文润色（去口语废词与专有名词校对）"),
    ("translate_only", "直接翻译（跳过原文润色）"),
)

LLM_PROMPT_STYLE_OPTIONS: tuple[tuple[LlmPromptStyle, str], ...] = (
    ("anime_radio", "动画 / 声优电台风格（推荐）"),
    ("general", "通用字幕翻译风格"),
)


@dataclass(frozen=True, slots=True)
class LlmProviderPreset:
    """One-click LLM provider preset template (zero secrets, loopback presets work offline)."""

    preset_id: str
    label: str
    display_name: str
    kind: LlmProviderKind
    base_url: str
    model: str
    timeout_sec: float = 60.0
    temperature: float = 0.2
    requires_api_key: bool = True


LLM_PROVIDER_PRESETS: tuple[LlmProviderPreset, ...] = (
    LlmProviderPreset(
        preset_id="openai-compat",
        label="OpenAI 兼容云端",
        display_name="OpenAI 兼容云端",
        kind="openai_compat",
        base_url="https://api.openai.com/v1",
        model="gpt-4o-mini",
        timeout_sec=60.0,
        temperature=0.2,
        requires_api_key=True,
    ),
    LlmProviderPreset(
        preset_id="ollama-local",
        label="本机 Ollama",
        display_name="本机 Ollama",
        kind="ollama",
        base_url="http://127.0.0.1:11434/v1",
        model="qwen2.5:14b",
        timeout_sec=120.0,
        temperature=0.2,
        requires_api_key=False,
    ),
    LlmProviderPreset(
        preset_id="lm-studio-local",
        label="本机 LM Studio",
        display_name="本机 LM Studio",
        kind="lm_studio",
        base_url="http://127.0.0.1:1234/v1",
        model="",
        timeout_sec=120.0,
        temperature=0.2,
        requires_api_key=False,
    ),
)

_PROVIDER_ID_CLEAN_RE = re.compile(r"[^a-z0-9._-]+")

_FALLBACK_MIT_SUMMARY = (
    "MIT License\n\n"
    "Copyright (c) 2026 WIELD\n\n"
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


@dataclass(frozen=True, slots=True)
class AsrModelOption:
    """Selectable ASR model entry for Settings Center (curated or user-downloaded HF)."""

    model_id: str
    engine: AsrEngineName
    display_name: str
    label: str
    is_custom: bool = False
    hf_repo_id: str = ""


def parse_settings_category(category_id: str) -> SettingsCategoryId:
    """Validate and narrow a settings category identifier string to `SettingsCategoryId`."""
    if category_id == "appearance":
        return "appearance"
    if category_id == "storage":
        return "storage"
    if category_id == "network":
        return "network"
    if category_id == "sources":
        return "sources"
    if category_id == "asr":
        return "asr"
    if category_id == "llm":
        return "llm"
    if category_id == "logs":
        return "logs"
    if category_id == "about":
        return "about"
    raise KeyError(f"Unknown settings category: {category_id!r}")


def make_llm_secret_id(provider_id: str) -> str:
    """Build the canonical `vault.enc` secret identifier for an LLM provider profile."""
    cleaned = provider_id.strip()
    if not cleaned:
        raise ValueError("provider_id must not be empty")
    return f"llm:{cleaned}"


def generate_unique_provider_id(base_slug: str, existing_ids: Collection[str]) -> str:
    """Return a clean, whitespace-free, unique `provider_id` based on `base_slug`."""
    cleaned = _PROVIDER_ID_CLEAN_RE.sub("-", base_slug.strip().lower()).strip("-._")
    stem = cleaned or "llm-provider"
    used = {item.strip() for item in existing_ids if item.strip()}
    if stem not in used:
        return stem
    counter = 2
    while f"{stem}-{counter}" in used:
        counter += 1
    return f"{stem}-{counter}"


def create_provider_from_preset(
    preset: LlmProviderPreset,
    existing_ids: Collection[str] = (),
) -> LlmProviderEntry:
    """Instantiate a validated `LlmProviderEntry` draft from a preset template."""
    provider_id = generate_unique_provider_id(preset.preset_id, existing_ids)
    suffix = provider_id[len(preset.preset_id) :] if provider_id.startswith(preset.preset_id) else ""
    display_name = preset.display_name if not suffix else f"{preset.display_name} ({suffix.lstrip('-')})"
    return LlmProviderEntry(
        provider_id=provider_id,
        display_name=display_name,
        kind=preset.kind,
        base_url=preset.base_url,
        model=preset.model,
        secret_id="",
        enabled=True,
        timeout_sec=preset.timeout_sec,
        temperature=preset.temperature,
    )


def format_llm_base_url_error_zh(exc: ValueError) -> str:
    """Translate `validate_llm_base_url` errors into concise, actionable Chinese messages."""
    raw = str(exc)
    lower = raw.lower()
    if "credentials" in lower:
        return "禁止在 API 地址中内嵌账号密码（user:pass@），请使用下方的安全 API Key 输入框。"
    if "unsupported llm base url scheme" in lower:
        return "仅支持 http:// 或 https:// 协议的 OpenAI 兼容服务地址。"
    if "missing a valid hostname" in lower:
        return "API 地址缺少有效主机名（例如 https://api.openai.com/v1 或 http://127.0.0.1:11434/v1）。"
    if "query" in lower or "fragment" in lower:
        return "API 根地址不能包含查询参数（?）或锚点（#）。"
    if "whitespace or control" in lower:
        return "API 地址不能包含空格或控制字符。"
    if "port" in lower:
        return "API 地址端口无效，请填写合法端口（1–65535）。"
    if "must not be empty" in lower:
        return "请填写有效的 API 根地址。"
    return f"API 根地址格式无效：{raw}"


def validate_llm_base_url_input(url: str) -> tuple[str, str | None]:
    """Validate draft LLM base URL input and return `(normalized_url, chinese_error_or_none)`."""
    try:
        normalized = validate_llm_base_url(url)
    except ValueError as exc:
        return "", format_llm_base_url_error_zh(exc)
    return normalized, None


def parse_proxy_mode(mode: str) -> ProxyMode:
    """Validate and narrow a proxy mode string to `ProxyMode`."""
    cleaned = mode.strip().lower()
    if cleaned == "system":
        return "system"
    if cleaned == "direct":
        return "direct"
    if cleaned == "custom":
        return "custom"
    raise ValueError(f"不支持的代理模式：{mode!r}")


def parse_asr_engine(engine: str) -> AsrEngineName | None:
    """Narrow a raw engine string to `AsrEngineName`, returning `None` if unsupported."""
    cleaned = engine.strip().lower()
    if cleaned == "sensevoice":
        return "sensevoice"
    if cleaned == "paraformer":
        return "paraformer"
    if cleaned == "firered_asr2_ctc":
        return "firered_asr2_ctc"
    if cleaned == "firered_asr2_aed":
        return "firered_asr2_aed"
    if cleaned == "funasr_nano":
        return "funasr_nano"
    if cleaned == "qwen3_asr":
        return "qwen3_asr"
    if cleaned == "qwen3_asr_torch":
        return "qwen3_asr_torch"
    if cleaned == "whisper":
        return "whisper"
    if cleaned == "whisper_torch":
        return "whisper_torch"
    if cleaned == "transducer":
        return "transducer"
    if cleaned == "cohere_transcribe":
        return "cohere_transcribe"
    return None


def format_proxy_url_error_zh(exc: ValueError) -> str:
    """Translate `validate_proxy_url` errors into concise, actionable Chinese messages."""
    raw = str(exc)
    lower = raw.lower()
    if "credentials" in lower:
        return "禁止在代理地址中内嵌账号密码（user:pass@），系统不会向 config.toml 写入明文凭据。"
    if "unsupported proxy url scheme" in lower:
        return "不支持的代理协议，仅支持 http://、https://、socks5:// 或 socks5h://。"
    if "missing hostname" in lower:
        return "代理地址缺少主机名（例如 http://127.0.0.1:8080 或 socks5://127.0.0.1:1080）。"
    if "whitespace or control characters" in lower:
        return "代理地址不能包含空格或控制字符。"
    if "invalid proxy url port" in lower:
        return "代理地址端口无效，请填写合法端口（1–65535）。"
    if "must not be empty" in lower:
        return "手动代理模式下请填写有效的代理地址（例如 http://127.0.0.1:8080 或 socks5://127.0.0.1:1080）。"
    return f"代理地址格式无效：{raw}"


def validate_proxy_url_input(
    proxy_url: str,
    *,
    required: bool = False,
) -> tuple[str, str | None]:
    """Validate draft `proxy_url` input and return `(normalized_url, chinese_error_or_none)`."""
    cleaned = proxy_url.strip()
    if not cleaned:
        if required:
            return (
                "",
                "手动代理模式下请填写有效的代理地址（例如 http://127.0.0.1:8080 或 socks5://127.0.0.1:1080）。",
            )
        return "", None
    try:
        validated = validate_proxy_url(cleaned)
    except ValueError as exc:
        return "", format_proxy_url_error_zh(exc)
    return validated, None


def resolve_connectivity_probe_url(custom_hf_endpoint: str) -> str:
    """Resolve the active Hugging Face endpoint URL to probe (defaults to official source)."""
    cleaned = custom_hf_endpoint.strip().rstrip("/")
    if not cleaned:
        return OFFICIAL_HUGGINGFACE_BASE
    return validate_http_url(cleaned)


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


def list_asr_model_options(config: WieldConfig | None = None) -> tuple[AsrModelOption, ...]:
    """Build the ordered list of selectable primary ASR models (excluding companion aligners)."""
    options: list[AsrModelOption] = []
    seen_ids: set[str] = set()

    for spec in MANAGED_ASSETS:
        if spec.kind != AssetKind.ASR_MODEL:
            continue
        if spec.engine.strip().lower() == _COMPANION_ALIGNER_ENGINE:
            continue
        engine = parse_asr_engine(spec.engine)
        if engine is None or spec.asset_id in seen_ids:
            continue
        seen_ids.add(spec.asset_id)
        suffix = " · 推荐" if spec.default_recommended else ""
        display_name = _CURATED_ASR_OPTION_LABELS.get(spec.asset_id, spec.display_name)
        options.append(
            AsrModelOption(
                model_id=spec.asset_id,
                engine=engine,
                display_name=display_name,
                label=f"{display_name}{suffix}",
                is_custom=False,
                hf_repo_id=spec.hf_repo_id,
            )
        )

    custom_entries: Sequence[CustomAsrModelEntry] = config.custom_asr_models if config is not None else ()
    for entry in custom_entries:
        asset_id = entry.asset_id.strip()
        if not asset_id or asset_id in seen_ids:
            continue
        if entry.engine.strip().lower() == _COMPANION_ALIGNER_ENGINE:
            continue
        engine = parse_asr_engine(entry.engine)
        if engine is None:
            continue
        seen_ids.add(asset_id)
        repo_tag = f" · {entry.hf_repo_id}" if entry.hf_repo_id.strip() else ""
        options.append(
            AsrModelOption(
                model_id=asset_id,
                engine=engine,
                display_name=entry.display_name,
                label=f"{entry.display_name}（自定义 HF{repo_tag}）",
                is_custom=True,
                hf_repo_id=entry.hf_repo_id,
            )
        )

    return tuple(options)


def list_installed_asr_model_options(
    paths: WieldPaths,
    config: WieldConfig,
) -> tuple[AsrModelOption, ...]:
    """Return ONLY locally installed & weight-validated ASR models (curated + custom HF, excluding aligners)."""
    effective_models = resolve_effective_models_dir(paths, config)
    effective_paths = replace(paths, models=effective_models) if effective_models != paths.models else paths
    downloader = AssetDownloader(
        effective_paths,
        privacy_lock=config.privacy_lock,
        custom_download_urls=config.custom_download_urls,
        custom_hf_endpoint=config.custom_hf_endpoint,
        tool_paths=config.tool_paths,
    )

    options: list[AsrModelOption] = []
    seen_ids: set[str] = set()

    for spec in MANAGED_ASSETS:
        if spec.kind != AssetKind.ASR_MODEL:
            continue
        if spec.engine.strip().lower() == _COMPANION_ALIGNER_ENGINE:
            continue
        engine = parse_asr_engine(spec.engine)
        if engine is None or spec.asset_id in seen_ids:
            continue
        try:
            status = downloader.inspect_asset(spec)
            target_dir = (
                Path(status.local_path) if status.local_path else resolve_asset_target_path(spec, effective_paths)
            )
        except (KeyError, ValueError, OSError):
            continue
        if status.status != AssetInstallStatus.INSTALLED or not validate_asr_model_dir(target_dir, engine):
            continue
        seen_ids.add(spec.asset_id)
        suffix = " · 推荐" if spec.default_recommended else ""
        display_name = _CURATED_ASR_OPTION_LABELS.get(spec.asset_id, spec.display_name)
        options.append(
            AsrModelOption(
                model_id=spec.asset_id,
                engine=engine,
                display_name=display_name,
                label=f"{display_name}{suffix}",
                is_custom=False,
                hf_repo_id=spec.hf_repo_id,
            )
        )

    for entry in config.custom_asr_models:
        asset_id = entry.asset_id.strip()
        if not asset_id or asset_id in seen_ids:
            continue
        if entry.engine.strip().lower() == _COMPANION_ALIGNER_ENGINE:
            continue
        engine = parse_asr_engine(entry.engine)
        if engine is None:
            continue
        try:
            custom_spec = make_custom_hf_asset_spec(entry)
            target_dir = resolve_asset_target_path(custom_spec, effective_paths)
        except (ValueError, OSError):
            continue
        if not target_dir.is_dir() or not validate_asr_model_dir(target_dir, engine):
            continue
        seen_ids.add(asset_id)
        repo_tag = f" · {entry.hf_repo_id}" if entry.hf_repo_id.strip() else ""
        options.append(
            AsrModelOption(
                model_id=asset_id,
                engine=engine,
                display_name=entry.display_name,
                label=f"{entry.display_name}（自定义 HF{repo_tag}）",
                is_custom=True,
                hf_repo_id=entry.hf_repo_id,
            )
        )

    return tuple(options)


def default_model_id_for_engine(
    engine: AsrEngineName,
    *,
    custom_models: Sequence[CustomAsrModelEntry] = (),
) -> str:
    """Return the canonical ASR `asset_id` matching `engine`, preferring curated models."""
    engine_lower = engine.strip().lower()
    matching = [
        spec
        for spec in MANAGED_ASSETS
        if spec.kind == AssetKind.ASR_MODEL and spec.engine.strip().lower() == engine_lower
    ]
    for spec in matching:
        if spec.default_recommended:
            return spec.asset_id
    if matching:
        return matching[0].asset_id
    for entry in custom_models:
        if entry.engine.strip().lower() == engine_lower and entry.asset_id.strip():
            return entry.asset_id.strip()
    return ""


def resolve_engine_for_model_id(
    model_id: str,
    *,
    custom_models: Sequence[CustomAsrModelEntry] = (),
) -> AsrEngineName | None:
    """Resolve the `AsrEngineName` corresponding to a curated or custom HF ASR `model_id`."""
    cleaned = model_id.strip()
    if not cleaned:
        return None
    for spec in MANAGED_ASSETS:
        if spec.asset_id == cleaned and spec.kind == AssetKind.ASR_MODEL:
            return parse_asr_engine(spec.engine)
    for entry in custom_models:
        if entry.asset_id.strip() == cleaned:
            return parse_asr_engine(entry.engine)
    return None


def engine_matches_model_id(
    engine: AsrEngineName,
    model_id: str,
    *,
    custom_models: Sequence[CustomAsrModelEntry] = (),
) -> bool:
    """Return True iff `model_id` is a curated or custom ASR model whose engine matches `engine`."""
    resolved = resolve_engine_for_model_id(model_id, custom_models=custom_models)
    return resolved == engine


def apply_settings_update(
    config_manager: ConfigManager,
    *,
    theme: ThemeMode | None = None,
    follow_system_accent: bool | None = None,
    models_dir: str | None = None,
    custom_hf_endpoint: str | None = None,
    ffmpeg_path: str | None = None,
    mpv_path: str | None = None,
    network_proxy_mode: ProxyMode | None = None,
    network_proxy_url: str | None = None,
    network_no_proxy: str | None = None,
    asr_engine: AsrEngineName | None = None,
    asr_model_id: str | None = None,
    asr_language: str | None = None,
    asr_vad_enabled: bool | None = None,
    asr_use_forced_aligner: bool | None = None,
    asr_num_threads: int | None = None,
    llm_config: LlmConfig | None = None,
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

    validated_proxy_mode: ProxyMode | None = None
    if network_proxy_mode is not None:
        validated_proxy_mode = parse_proxy_mode(network_proxy_mode)

    validated_proxy_url: str | None = None
    if network_proxy_url is not None:
        validated_proxy_url, proxy_err = validate_proxy_url_input(
            network_proxy_url,
            required=(validated_proxy_mode == "custom"),
        )
        if proxy_err is not None:
            raise ValueError(proxy_err)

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

        if validated_proxy_mode is not None or validated_proxy_url is not None or network_no_proxy is not None:
            next_mode = validated_proxy_mode if validated_proxy_mode is not None else cfg.network.proxy_mode
            next_url = validated_proxy_url if validated_proxy_url is not None else cfg.network.proxy_url
            if next_mode == "custom":
                _, custom_err = validate_proxy_url_input(next_url, required=True)
                if custom_err is not None:
                    raise ValueError(custom_err)
            cfg.network.proxy_mode = next_mode
            if validated_proxy_url is not None:
                cfg.network.proxy_url = validated_proxy_url
            if network_no_proxy is not None:
                cfg.network.no_proxy = network_no_proxy.strip()

        if asr_model_id is not None:
            cleaned_mid = asr_model_id.strip()
            if cleaned_mid and any(
                spec.asset_id == cleaned_mid and spec.engine.strip().lower() == _COMPANION_ALIGNER_ENGINE
                for spec in MANAGED_ASSETS
            ):
                raise ValueError(f"{cleaned_mid} 是可选配套对齐模型，不能设为默认主 ASR 模型。")
            inferred_engine = resolve_engine_for_model_id(cleaned_mid, custom_models=cfg.custom_asr_models)
            if cleaned_mid:
                cfg.asr.default_model_id = cleaned_mid
                if inferred_engine is not None:
                    cfg.asr.default_engine = inferred_engine
                elif asr_engine is not None:
                    cfg.asr.default_engine = asr_engine
            elif asr_engine is not None:
                cfg.asr.default_engine = asr_engine
                cfg.asr.default_model_id = default_model_id_for_engine(
                    asr_engine,
                    custom_models=cfg.custom_asr_models,
                )
        elif asr_engine is not None:
            cfg.asr.default_engine = asr_engine
            if not engine_matches_model_id(
                asr_engine,
                cfg.asr.default_model_id,
                custom_models=cfg.custom_asr_models,
            ):
                cfg.asr.default_model_id = default_model_id_for_engine(
                    asr_engine,
                    custom_models=cfg.custom_asr_models,
                )

        if asr_language is not None:
            cfg.asr.language = asr_language.strip() or "zh"
        if asr_vad_enabled is not None:
            cfg.asr.vad_enabled = bool(asr_vad_enabled)
        if asr_use_forced_aligner is not None:
            cfg.asr.use_forced_aligner = bool(asr_use_forced_aligner)
        if asr_num_threads is not None:
            cfg.asr.num_threads = max(1, min(64, int(asr_num_threads)))
        if llm_config is not None:
            cfg.llm = LlmConfig.model_validate(llm_config.model_dump(mode="python"))
        return cfg

    return config_manager.update(_apply)


def __getattr__(name: str) -> object:
    if name == "SettingsCenterLeftSidebar":
        from wield.tools.settings_center.left_sidebar import SettingsCenterLeftSidebar

        return SettingsCenterLeftSidebar
    if name == "LlmSettingsPage":
        from wield.tools.settings_center.llm_page import LlmSettingsPage

        return LlmSettingsPage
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
    "AsrModelOption",
    "LLM_PROMPT_STYLE_OPTIONS",
    "LLM_PROVIDER_KIND_OPTIONS",
    "LLM_PROVIDER_PRESETS",
    "LLM_TRANSLATION_MODE_OPTIONS",
    "LegalDocuments",
    "LlmProviderPreset",
    "LlmSettingsPage",
    "LogLevelFilter",
    "LogSource",
    "PROXY_MODE_OPTIONS",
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
    "create_provider_from_preset",
    "default_model_id_for_engine",
    "engine_matches_model_id",
    "format_llm_base_url_error_zh",
    "format_proxy_url_error_zh",
    "generate_unique_provider_id",
    "get_follow_system_accent",
    "list_asr_model_options",
    "list_installed_asr_model_options",
    "load_legal_documents",
    "locate_legal_file",
    "make_llm_secret_id",
    "parse_asr_engine",
    "parse_proxy_mode",
    "parse_settings_category",
    "read_recent_logs",
    "resolve_connectivity_probe_url",
    "resolve_documents_dir",
    "resolve_effective_models_dir",
    "resolve_engine_for_model_id",
    "resolve_runtime_version",
    "validate_llm_base_url_input",
    "validate_proxy_url_input",
]
