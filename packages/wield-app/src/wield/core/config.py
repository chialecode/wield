"""Atomic comment-preserving TOML configuration management for Wield.

Reads `config.toml` with standard-library `tomllib`, validates with Pydantic v2
(`WieldConfig`), and writes updates with `tomlkit` + `atomic_write_text` so
user comments and layout are preserved across round-trips. Corrupt or
schema-invalid configuration files are atomically backed up to
`config.toml.bak.<ts>` and replaced with clean defaults without crashing.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import math
from pathlib import Path
import threading
import tomllib
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, ValidationError, field_validator
import tomlkit
from tomlkit.container import Container
from tomlkit.exceptions import TOMLKitError
from tomlkit.items import AoT, Item, Table
from watchfiles import watch as watch_files

from wield.core.paths import WieldPaths, atomic_write_bytes, atomic_write_text
from wield.sdk.llm_types import (
    LlmPromptStyle,
    LlmProviderKind,
    SubtitleDisplayMode,
    SubtitleTranslationMode,
    validate_llm_base_url,
)

DEFAULT_CONFIG_FILENAME = "config.toml"

ThemeMode = Literal["system", "light", "dark"]
ProxyMode = Literal["system", "direct", "custom"]
LibraryViewMode = Literal["tree", "flat"]
AsrEngineName = Literal[
    "sensevoice",
    "paraformer",
    "firered_asr2_ctc",
    "firered_asr2_aed",
    "funasr_nano",
    "qwen3_asr",
    "qwen3_asr_torch",
    "whisper",
    "whisper_torch",
    "transducer",
    "cohere_transcribe",
]

ALLOWED_PROXY_SCHEMES: frozenset[str] = frozenset({"http", "https", "socks5", "socks5h"})
_DYNAMIC_MAP_KEYS: frozenset[str] = frozenset({"custom_download_urls", "tool_paths"})
_AOT_KEYS: frozenset[str] = frozenset({"custom_asr_models", "custom_llm_models", "readonly_model_mounts", "providers"})


def _validate_proxy_url_string(url: str) -> str:
    """Validate optional outbound proxy URL (empty, or http/https/socks5/socks5h with host and no credentials)."""
    cleaned = url.strip()
    if not cleaned:
        return ""
    if any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
        raise ValueError("Proxy URL must not contain whitespace or control characters")
    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in ALLOWED_PROXY_SCHEMES:
        raise ValueError(f"Unsupported proxy URL scheme: {parsed.scheme!r}; expected http, https, socks5, or socks5h")
    if not parsed.hostname:
        raise ValueError(f"Proxy URL is missing hostname: {cleaned!r}")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Credentials embedded in proxy URL are not allowed")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError(f"Invalid proxy URL port in {cleaned!r}") from exc
    return cleaned


class NetworkConfig(BaseModel):
    """Outbound proxy & bypass preferences persisted under `[network]`.

    Strictly subordinate to Offline Privacy Lock (`privacy_lock = true` blocks all
    non-loopback traffic with zero bytes transmitted) and loopback isolation.
    """

    model_config = ConfigDict(extra="ignore", validate_assignment=True)

    proxy_mode: ProxyMode = "system"
    proxy_url: str = ""
    no_proxy: str = ""

    @field_validator("proxy_url", mode="before")
    @classmethod
    def _validate_proxy_url(cls, value: object) -> str:
        if value is None:
            return ""
        if not isinstance(value, str):
            raise ValueError("proxy_url must be a string")
        return _validate_proxy_url_string(value)

    @field_validator("no_proxy", mode="before")
    @classmethod
    def _normalize_no_proxy(cls, value: object) -> str:
        if value is None:
            return ""
        if not isinstance(value, str):
            raise ValueError("no_proxy must be a string")
        return value.strip()


class CustomAsrModelEntry(BaseModel):
    """User-downloaded custom Hugging Face ASR model metadata persisted under `[[custom_asr_models]]`."""

    model_config = ConfigDict(extra="ignore", validate_assignment=True)

    asset_id: str
    display_name: str
    hf_repo_id: str
    engine: str
    license_spdx: str = ""
    relative_target: str = ""
    size_bytes: StrictInt = Field(default=0, ge=0)

    @field_validator("asset_id", "display_name", "hf_repo_id", "engine", mode="before")
    @classmethod
    def _require_non_empty_str(cls, value: object) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("Required custom ASR model field must be a non-empty string")
        return value.strip()


class CustomLlmModelEntry(BaseModel):
    """User-downloaded custom Hugging Face GGUF LLM metadata persisted under `[[custom_llm_models]]`."""

    model_config = ConfigDict(extra="ignore", validate_assignment=True)

    asset_id: str
    display_name: str
    hf_repo_id: str
    quant_label: str = ""
    filenames: list[str] = Field(default_factory=list)
    license_spdx: str = ""
    relative_target: str = ""
    size_bytes: StrictInt = Field(default=0, ge=0)

    @field_validator("asset_id", "display_name", "hf_repo_id", mode="before")
    @classmethod
    def _require_non_empty_str(cls, value: object) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("Required custom LLM model field must be a non-empty string")
        return value.strip()

    @field_validator("quant_label", "license_spdx", "relative_target", mode="before")
    @classmethod
    def _normalize_optional_str(cls, value: object) -> str:
        if value is None:
            return ""
        if not isinstance(value, str):
            raise ValueError("Optional custom LLM model field must be a string")
        return value.strip()

    @field_validator("filenames", mode="before")
    @classmethod
    def _validate_filenames(cls, value: object) -> list[str]:
        if value is None:
            return []
        if not isinstance(value, list):
            raise ValueError("filenames must be a list of relative file names")
        cleaned: list[str] = []
        for item in value:
            if not isinstance(item, str):
                raise ValueError("Each custom LLM filename must be a string")
            name = item.strip()
            if not name:
                continue
            if name.startswith(("/", "\\")) or "\\" in name or ".." in name.split("/"):
                raise ValueError(f"Invalid relative GGUF filename: {item!r}")
            cleaned.append(name)
        return cleaned


class ReadonlyModelMountEntry(BaseModel):
    """Zero-copy read-only external local model directory persisted under `[[readonly_model_mounts]]`."""

    model_config = ConfigDict(extra="ignore", validate_assignment=True)

    mount_id: str
    path: str
    label: str = ""
    readonly: StrictBool = True

    @field_validator("mount_id", mode="before")
    @classmethod
    def _validate_mount_id(cls, value: object) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("mount_id must be a non-empty string")
        cleaned = value.strip()
        if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
            raise ValueError("mount_id must not contain whitespace or control characters")
        return cleaned

    @field_validator("path", mode="before")
    @classmethod
    def _validate_path(cls, value: object) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("path must be a non-empty string")
        return value.strip()

    @field_validator("label", mode="before")
    @classmethod
    def _normalize_label(cls, value: object) -> str:
        if value is None:
            return ""
        if not isinstance(value, str):
            raise ValueError("label must be a string")
        return value.strip()

    @field_validator("readonly", mode="after")
    @classmethod
    def _enforce_readonly_true(cls, value: bool) -> bool:
        if value is not True:
            raise ValueError("readonly_model_mounts entries must enforce readonly = true (DEC-011)")
        return True


class GatewayApiConfig(BaseModel):
    """L1 loopback OpenAI-compatible exposed API settings persisted under `[gateway]` (DEC-013 / DEC-028)."""

    model_config = ConfigDict(extra="ignore", validate_assignment=True)

    expose_openai_api: StrictBool = True
    require_api_key: StrictBool = True
    default_provider_id: str = ""
    default_model: str = ""
    exposed_provider_ids: list[str] = Field(default_factory=list)

    @field_validator("default_provider_id", "default_model", mode="before")
    @classmethod
    def _normalize_optional_str(cls, value: object) -> str:
        if value is None:
            return ""
        if not isinstance(value, str):
            raise ValueError("Gateway API string field must be a string")
        return value.strip()

    @field_validator("exposed_provider_ids", mode="before")
    @classmethod
    def _normalize_exposed_provider_ids(cls, value: object) -> list[str]:
        if value is None:
            return []
        if not isinstance(value, list):
            raise ValueError("exposed_provider_ids must be a list of provider IDs")
        seen: set[str] = set()
        ordered: list[str] = []
        for item in value:
            if not isinstance(item, str):
                raise ValueError("Each exposed_provider_ids entry must be a string")
            cleaned = item.strip()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                ordered.append(cleaned)
        return ordered


class AsrConfig(BaseModel):
    """Offline ASR preferences persisted under `[asr]`."""

    model_config = ConfigDict(extra="ignore", validate_assignment=True)

    default_engine: AsrEngineName = "sensevoice"
    default_model_id: str = "sensevoice-small-int8"
    language: str = "zh"
    vad_enabled: StrictBool = True
    use_forced_aligner: StrictBool = True
    num_threads: StrictInt = Field(default=4, ge=1, le=64)


class LlmProviderEntry(BaseModel):
    """Configured cloud or local OpenAI-compatible LLM provider persisted under `[[llm.providers]]`.

    Never persists plaintext API keys: `secret_id` references an entry in encrypted `vault.enc`
    (or stays empty for unauthenticated loopback services).
    """

    model_config = ConfigDict(extra="ignore", validate_assignment=True)

    provider_id: str
    display_name: str
    kind: LlmProviderKind = "openai_compat"
    base_url: str
    model: str = ""
    secret_id: str = ""
    enabled: StrictBool = True
    timeout_sec: float = Field(default=60.0, ge=1.0, le=600.0)
    temperature: float = Field(default=0.2, ge=0.0, le=2.0)

    @field_validator("provider_id", mode="before")
    @classmethod
    def _validate_provider_id(cls, value: object) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("provider_id must be a non-empty string")
        cleaned = value.strip()
        if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
            raise ValueError("provider_id must not contain whitespace or control characters")
        return cleaned

    @field_validator("display_name", mode="before")
    @classmethod
    def _validate_display_name(cls, value: object) -> str:
        if not isinstance(value, str) or not value.strip():
            raise ValueError("display_name must be a non-empty string")
        return value.strip()

    @field_validator("base_url", mode="before")
    @classmethod
    def _validate_base_url(cls, value: object) -> str:
        if not isinstance(value, str):
            raise ValueError("base_url must be a string")
        return validate_llm_base_url(value)

    @field_validator("model", "secret_id", mode="before")
    @classmethod
    def _normalize_optional_str(cls, value: object) -> str:
        if value is None:
            return ""
        if not isinstance(value, str):
            raise ValueError("Optional LLM provider field must be a string")
        return value.strip()

    @field_validator("timeout_sec", "temperature", mode="before")
    @classmethod
    def _reject_bool_and_non_finite_float(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("Numeric LLM provider field must be a finite number, not a boolean")
        if isinstance(value, int | float) and not math.isfinite(float(value)):
            raise ValueError("Numeric LLM provider field must be finite")
        return value


class LlmConfig(BaseModel):
    """LLM routing, chat workbench defaults, and bilingual subtitle translation preferences under `[llm]`."""

    model_config = ConfigDict(extra="ignore", validate_assignment=True)

    default_translation_provider_id: str = ""
    default_chat_provider_id: str = ""
    default_chat_model: str = ""
    default_llm_model_id: str = ""
    chat_system_prompt: str = ""
    chat_temperature: float = Field(default=0.7, ge=0.0, le=2.0)
    chat_max_tokens: StrictInt = Field(default=0, ge=0, le=1_000_000)
    chat_context_turns: StrictInt = Field(default=20, ge=0, le=500)
    batch_size: StrictInt = Field(default=20, ge=1, le=200)
    context_window: StrictInt = Field(default=3, ge=0, le=20)
    translation_mode: SubtitleTranslationMode = "polish_and_translate"
    enable_reflection: StrictBool = False
    prompt_style: LlmPromptStyle = "anime_radio"
    providers: list[LlmProviderEntry] = Field(default_factory=list)

    @field_validator(
        "default_translation_provider_id",
        "default_chat_provider_id",
        "default_chat_model",
        "default_llm_model_id",
        mode="before",
    )
    @classmethod
    def _normalize_optional_id_str(cls, value: object) -> str:
        if value is None:
            return ""
        if not isinstance(value, str):
            raise ValueError("LLM default identifier field must be a string")
        return value.strip()

    @field_validator("chat_system_prompt", mode="before")
    @classmethod
    def _normalize_chat_system_prompt(cls, value: object) -> str:
        if value is None:
            return ""
        if not isinstance(value, str):
            raise ValueError("chat_system_prompt must be a string")
        return value

    @field_validator("chat_temperature", mode="before")
    @classmethod
    def _reject_bool_and_non_finite_chat_temp(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("chat_temperature must be a finite number, not a boolean")
        if isinstance(value, int | float) and not math.isfinite(float(value)):
            raise ValueError("chat_temperature must be finite")
        return value

    @field_validator("providers")
    @classmethod
    def _validate_unique_provider_ids(cls, providers: list[LlmProviderEntry]) -> list[LlmProviderEntry]:
        seen: set[str] = set()
        for entry in providers:
            if entry.provider_id in seen:
                raise ValueError(f"Duplicate LLM provider_id: {entry.provider_id!r}")
            seen.add(entry.provider_id)
        return providers


class SubtitleStudioConfig(BaseModel):
    """Subtitle Studio workspace & layout preferences persisted under `[subtitle_studio]`."""

    model_config = ConfigDict(extra="ignore", validate_assignment=True)

    library_roots: list[str] = Field(default_factory=list)
    last_opened_root: str = ""
    library_view_mode: LibraryViewMode = "tree"
    subtitle_display_mode: SubtitleDisplayMode = "bilingual_tgt_top"
    default_speed: float = Field(default=1.0, ge=0.25, le=4.0)
    auto_follow_subtitle: StrictBool = True
    left_sidebar_visible: StrictBool = True
    right_sidebar_visible: StrictBool = True
    bottom_bar_visible: StrictBool = True

    @field_validator("default_speed", mode="before")
    @classmethod
    def _reject_bool_and_non_finite_speed(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("default_speed must be a finite number, not a boolean")
        if isinstance(value, int | float) and not math.isfinite(float(value)):
            raise ValueError("default_speed must be finite")
        return value


class WieldConfig(BaseModel):
    """Root Wield desktop configuration validated with Pydantic v2."""

    model_config = ConfigDict(extra="ignore", validate_assignment=True)

    theme: ThemeMode = "system"
    follow_system_accent: StrictBool = False
    privacy_lock: StrictBool = False
    models_dir: str = ""
    custom_hf_endpoint: str = ""
    custom_download_urls: dict[str, str] = Field(default_factory=dict)
    tool_paths: dict[str, str] = Field(default_factory=dict)
    network: NetworkConfig = Field(default_factory=NetworkConfig)
    gateway: GatewayApiConfig = Field(default_factory=GatewayApiConfig)
    asr: AsrConfig = Field(default_factory=AsrConfig)
    llm: LlmConfig = Field(default_factory=LlmConfig)
    subtitle_studio: SubtitleStudioConfig = Field(default_factory=SubtitleStudioConfig)
    custom_asr_models: list[CustomAsrModelEntry] = Field(default_factory=list)
    custom_llm_models: list[CustomLlmModelEntry] = Field(default_factory=list)
    readonly_model_mounts: list[ReadonlyModelMountEntry] = Field(default_factory=list)

    @field_validator("custom_llm_models")
    @classmethod
    def _validate_unique_custom_llm_asset_ids(
        cls,
        models: list[CustomLlmModelEntry],
    ) -> list[CustomLlmModelEntry]:
        seen: set[str] = set()
        for entry in models:
            if entry.asset_id in seen:
                raise ValueError(f"Duplicate custom LLM asset_id: {entry.asset_id!r}")
            seen.add(entry.asset_id)
        return models

    @field_validator("readonly_model_mounts")
    @classmethod
    def _validate_unique_readonly_mount_ids(
        cls,
        mounts: list[ReadonlyModelMountEntry],
    ) -> list[ReadonlyModelMountEntry]:
        seen: set[str] = set()
        for entry in mounts:
            if entry.mount_id in seen:
                raise ValueError(f"Duplicate readonly model mount_id: {entry.mount_id!r}")
            seen.add(entry.mount_id)
        return mounts


@dataclass(frozen=True, slots=True)
class ConfigLoadResult:
    """Outcome of loading `config.toml`, including corruption recovery metadata."""

    config: WieldConfig
    path: Path
    existed: bool
    recovered: bool
    backup_path: Path | None = None
    error: str = ""


def config_path_for(paths: WieldPaths) -> Path:
    """Return the canonical `config.toml` path for a resolved Wield channel."""
    return paths.config / DEFAULT_CONFIG_FILENAME


def _utc_backup_stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")


def _allocate_backup_path(config_path: Path) -> Path:
    stamp = _utc_backup_stamp()
    candidate = config_path.with_name(f"{config_path.name}.bak.{stamp}")
    counter = 1
    while candidate.exists():
        candidate = config_path.with_name(f"{config_path.name}.bak.{stamp}.{counter}")
        counter += 1
    return candidate


def _backup_corrupt_bytes(config_path: Path, raw_bytes: bytes) -> Path:
    backup_path = _allocate_backup_path(config_path)
    atomic_write_bytes(backup_path, raw_bytes)
    return backup_path


def _assign_preserving_trivia(container: Container | Table, key: str, value: object) -> None:
    """Assign a scalar or list value into a tomlkit container while keeping inline comments."""
    new_item: Item = tomlkit.item(value)
    if key in container:
        raw_existing = container.value.item(key) if isinstance(container, Table) else container.item(key)
        if isinstance(raw_existing, Item):
            existing_comment = raw_existing.trivia.comment
            existing_comment_ws = raw_existing.trivia.comment_ws
            existing_indent = raw_existing.trivia.indent
            if existing_indent:
                new_item.trivia.indent = existing_indent
            if existing_comment:
                new_item.trivia.comment_ws = existing_comment_ws or " "
                new_item.trivia.comment = existing_comment
    container[key] = new_item


def _build_aot_from_entries(entries: list[Mapping[str, Any]]) -> AoT:
    aot = tomlkit.aot()
    for entry in entries:
        tbl = tomlkit.table()
        for sub_key, sub_val in entry.items():
            tbl[sub_key] = sub_val
        aot.append(tbl)
    return aot


def _merge_mapping_into_toml(
    container: Container | Table,
    data: Mapping[str, Any],
    *,
    prune_unknown_keys: bool = False,
) -> None:
    """Recursively merge a validated dict into a tomlkit container preserving comments."""
    if prune_unknown_keys:
        existing_keys = list(container.keys())
        for existing_key in existing_keys:
            if existing_key not in data:
                del container[existing_key]

    for key, value in data.items():
        if key in _AOT_KEYS and isinstance(value, list):
            dict_entries = [item for item in value if isinstance(item, Mapping)]
            if dict_entries:
                container[key] = _build_aot_from_entries(dict_entries)
            elif key in container:
                del container[key]
        elif isinstance(value, Mapping):
            sub_prune = prune_unknown_keys or (key in _DYNAMIC_MAP_KEYS)
            existing = container.get(key)
            if isinstance(existing, Table):
                _merge_mapping_into_toml(existing, value, prune_unknown_keys=sub_prune)
            elif isinstance(existing, dict):
                # Convert inline/abstract table to a standard section table while keeping keys.
                new_table = tomlkit.table()
                _merge_mapping_into_toml(new_table, value, prune_unknown_keys=sub_prune)
                container[key] = new_table
            else:
                new_table = tomlkit.table()
                _merge_mapping_into_toml(new_table, value, prune_unknown_keys=sub_prune)
                container[key] = new_table
        else:
            _assign_preserving_trivia(container, key, value)


def _build_default_document(config: WieldConfig) -> tomlkit.TOMLDocument:
    """Build a fresh, cleanly commented TOML document from a `WieldConfig` model."""
    doc = tomlkit.document()
    doc.add(tomlkit.comment("Wield configuration (local-first, UTF-8 TOML)."))
    doc.add(tomlkit.comment("User comments are preserved across atomic saves."))
    doc.add(tomlkit.nl())

    payload = config.model_dump(mode="python")
    scalar_keys = ("theme", "follow_system_accent", "privacy_lock", "models_dir", "custom_hf_endpoint")
    for key in scalar_keys:
        doc[key] = payload[key]

    doc.add(tomlkit.nl())
    for table_key in ("custom_download_urls", "tool_paths", "network", "gateway", "asr", "llm", "subtitle_studio"):
        tbl = tomlkit.table()
        for sub_key, sub_val in payload[table_key].items():
            if sub_key in _AOT_KEYS and isinstance(sub_val, list):
                dict_entries = [item for item in sub_val if isinstance(item, Mapping)]
                if dict_entries:
                    tbl[sub_key] = _build_aot_from_entries(dict_entries)
            else:
                tbl[sub_key] = sub_val
        doc[table_key] = tbl

    for aot_key in ("custom_asr_models", "custom_llm_models", "readonly_model_mounts"):
        entries = payload.get(aot_key) or []
        if entries:
            doc[aot_key] = _build_aot_from_entries(entries)

    return doc


def render_config_toml(config: WieldConfig, *, existing_text: str | None = None) -> str:
    """Render `WieldConfig` to LF-normalized TOML, preserving comments from `existing_text`."""
    validated = WieldConfig.model_validate(config.model_dump(mode="python"))
    payload = validated.model_dump(mode="python")

    doc: tomlkit.TOMLDocument
    if existing_text is not None:
        try:
            doc = tomlkit.parse(existing_text)
        except TOMLKitError:
            doc = _build_default_document(validated)
        else:
            _merge_mapping_into_toml(doc, payload, prune_unknown_keys=False)
    else:
        doc = _build_default_document(validated)

    rendered = tomlkit.dumps(doc).replace("\r\n", "\n")
    if not rendered.endswith("\n"):
        rendered += "\n"
    return rendered


def load_config_with_status(path: Path) -> ConfigLoadResult:
    """Load `config.toml` via `tomllib` + Pydantic v2 with atomic corrupt-file backup recovery."""
    target = path.expanduser()
    if not target.is_file():
        return ConfigLoadResult(
            config=WieldConfig(),
            path=target,
            existed=False,
            recovered=False,
        )

    raw_bytes = target.read_bytes()
    try:
        text = raw_bytes.decode("utf-8-sig")
        parsed = tomllib.loads(text)
        config = WieldConfig.model_validate(parsed)
    except (UnicodeDecodeError, tomllib.TOMLDecodeError, ValidationError) as exc:
        backup_path = _backup_corrupt_bytes(target, raw_bytes)
        defaults = WieldConfig()
        atomic_write_text(target, render_config_toml(defaults))
        return ConfigLoadResult(
            config=defaults,
            path=target,
            existed=True,
            recovered=True,
            backup_path=backup_path,
            error=str(exc),
        )

    return ConfigLoadResult(
        config=config,
        path=target,
        existed=True,
        recovered=False,
    )


def load_config(path: Path) -> WieldConfig:
    """Load and validate `config.toml`, recovering cleanly to defaults on corruption."""
    return load_config_with_status(path).config


def save_config(config: WieldConfig, path: Path) -> Path:
    """Atomically save `config` to `path` while preserving existing TOML comments."""
    validated = WieldConfig.model_validate(config.model_dump(mode="python"))
    target = path.expanduser()
    existing_text: str | None = None

    if target.is_file():
        raw_bytes = target.read_bytes()
        try:
            candidate_text = raw_bytes.decode("utf-8-sig")
            tomlkit.parse(candidate_text)
        except (UnicodeDecodeError, TOMLKitError):
            _backup_corrupt_bytes(target, raw_bytes)
            existing_text = None
        else:
            existing_text = candidate_text

    rendered = render_config_toml(validated, existing_text=existing_text)
    atomic_write_text(target, rendered)
    return target


def update_config(path: Path, updater: Callable[[WieldConfig], WieldConfig | None]) -> WieldConfig:
    """Load `config.toml`, apply `updater`, and atomically persist the updated config."""
    current = load_config(path)
    updated = updater(current)
    final_cfg = current if updated is None else updated
    validated = WieldConfig.model_validate(final_cfg.model_dump(mode="python"))
    save_config(validated, path)
    return validated


class ConfigManager:
    """Thread-safe configuration store with optional `watchfiles` hot-reload notifications."""

    def __init__(self, path: Path) -> None:
        self._path = path.expanduser()
        self._lock = threading.RLock()
        self._last_digest: str | None = None
        self._stop_event: threading.Event | None = None
        self._watcher_thread: threading.Thread | None = None

    @property
    def path(self) -> Path:
        return self._path

    def _record_current_digest(self) -> None:
        if self._path.is_file():
            self._last_digest = hashlib.sha256(self._path.read_bytes()).hexdigest()
        else:
            self._last_digest = None

    def load_with_status(self) -> ConfigLoadResult:
        with self._lock:
            result = load_config_with_status(self._path)
            self._record_current_digest()
            return result

    def load(self) -> WieldConfig:
        return self.load_with_status().config

    def save(self, config: WieldConfig) -> Path:
        with self._lock:
            saved_path = save_config(config, self._path)
            self._record_current_digest()
            return saved_path

    def update(self, updater: Callable[[WieldConfig], WieldConfig | None]) -> WieldConfig:
        with self._lock:
            result = update_config(self._path, updater)
            self._record_current_digest()
            return result

    def start_watching(
        self,
        on_reload: Callable[[WieldConfig], None],
        *,
        debounce_ms: int = 120,
    ) -> None:
        """Start a daemon `watchfiles` watcher invoking `on_reload` on external config edits."""
        with self._lock:
            if self._watcher_thread is not None and self._watcher_thread.is_alive():
                return
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._record_current_digest()
            stop_event = threading.Event()
            self._stop_event = stop_event
            target_resolved = self._path.resolve()

            def _watch_loop() -> None:
                for changes in watch_files(
                    self._path.parent,
                    stop_event=stop_event,
                    debounce=debounce_ms,
                    rust_timeout=100,
                ):
                    if stop_event.is_set():
                        break
                    matched = any(Path(changed_path).resolve() == target_resolved for _chg, changed_path in changes)
                    if not matched or not self._path.is_file():
                        continue
                    with self._lock:
                        try:
                            digest = hashlib.sha256(self._path.read_bytes()).hexdigest()
                        except OSError:
                            continue
                        if digest == self._last_digest:
                            continue
                        reloaded = load_config(self._path)
                        self._record_current_digest()
                    on_reload(reloaded)

            thread = threading.Thread(
                target=_watch_loop,
                name=f"wield-config-watch-{self._path.name}",
                daemon=True,
            )
            self._watcher_thread = thread
            thread.start()

    def stop_watching(self, *, timeout: float = 2.0) -> None:
        """Stop the background `watchfiles` watcher cleanly."""
        with self._lock:
            stop_event = self._stop_event
            thread = self._watcher_thread
            self._stop_event = None
            self._watcher_thread = None
        if stop_event is not None:
            stop_event.set()
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)

    def __enter__(self) -> ConfigManager:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.stop_watching()


__all__ = [
    "ALLOWED_PROXY_SCHEMES",
    "AsrConfig",
    "AsrEngineName",
    "ConfigLoadResult",
    "ConfigManager",
    "CustomAsrModelEntry",
    "CustomLlmModelEntry",
    "DEFAULT_CONFIG_FILENAME",
    "GatewayApiConfig",
    "LibraryViewMode",
    "LlmConfig",
    "LlmPromptStyle",
    "LlmProviderEntry",
    "LlmProviderKind",
    "NetworkConfig",
    "ProxyMode",
    "ReadonlyModelMountEntry",
    "SubtitleDisplayMode",
    "SubtitleStudioConfig",
    "SubtitleTranslationMode",
    "ThemeMode",
    "WieldConfig",
    "config_path_for",
    "load_config",
    "load_config_with_status",
    "render_config_toml",
    "save_config",
    "update_config",
]
