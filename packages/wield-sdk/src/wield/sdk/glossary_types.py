"""Zero-dependency frozen contracts and pure-stdlib exporters for Wield's Glossary Hub (`glossary_hub`).

Provides:
- Immutable DTOs (`GlossaryCategory`, `GlossaryEntry`, `GlossarySet`, `GlossaryBinding`,
  `BangumiSubjectSummary`, `BangumiExtractOptions`) with `to_dict()` / `from_dict()`.
- Pure-stdlib exporters for LLM polishing/translation prompts and tabular files:
  `format_glossary_llm_markdown`, `format_glossary_llm_yaml`, `format_glossary_llm_compact`,
  `format_glossary_json`, `format_glossary_csv`, `format_glossary_tsv`.
- Deterministic ASR hotword prompt builder (`build_asr_hotwords_prompt`) prioritizing
  `work -> character -> seiyuu -> custom -> staff`, deduplicating source terms and Japanese
  nicknames, joining with `、`, and guaranteeing the prompt never begins with `-`.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import csv
from dataclasses import dataclass
from enum import StrEnum
import io
import json
from types import MappingProxyType
from typing import Literal
import unicodedata

GlossaryScopeKind = Literal["media", "root"]
GlossaryExportFormat = Literal[
    "llm_markdown",
    "llm_yaml",
    "llm_compact",
    "asr_hotwords",
    "json",
    "csv",
    "tsv",
]

DEFAULT_ASR_HOTWORDS_MAX_CHARS = 1200


class GlossaryCategory(StrEnum):
    """Canonical category of a glossary proper-noun entry."""

    WORK = "work"
    CHARACTER = "character"
    SEIYUU = "seiyuu"
    STAFF = "staff"
    CUSTOM = "custom"


GLOSSARY_CATEGORY_ORDER: tuple[GlossaryCategory, ...] = (
    GlossaryCategory.WORK,
    GlossaryCategory.CHARACTER,
    GlossaryCategory.SEIYUU,
    GlossaryCategory.STAFF,
    GlossaryCategory.CUSTOM,
)

ASR_HOTWORD_CATEGORY_PRIORITY: tuple[GlossaryCategory, ...] = (
    GlossaryCategory.WORK,
    GlossaryCategory.CHARACTER,
    GlossaryCategory.SEIYUU,
    GlossaryCategory.CUSTOM,
    GlossaryCategory.STAFF,
)

GLOSSARY_CATEGORY_LABELS_ZH: Mapping[GlossaryCategory, str] = MappingProxyType(
    {
        GlossaryCategory.WORK: "作品",
        GlossaryCategory.CHARACTER: "角色",
        GlossaryCategory.SEIYUU: "声优",
        GlossaryCategory.STAFF: "制作人员",
        GlossaryCategory.CUSTOM: "自定义",
    }
)


def _coerce_int(value: object, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return default
    return default


def _coerce_bool(value: object, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value != 0
    if isinstance(value, str):
        low = value.strip().lower()
        if low in {"1", "true", "yes", "on"}:
            return True
        if low in {"0", "false", "no", "off"}:
            return False
    return bool(value)


def _coerce_str_tuple(value: object) -> tuple[str, ...]:
    if value is None or isinstance(value, str | bytes):
        return ()
    if not isinstance(value, Sequence):
        return ()
    out: list[str] = []
    for item in value:
        cleaned = str(item).strip()
        if cleaned:
            out.append(cleaned)
    return tuple(out)


def _coerce_category(
    value: object,
    default: GlossaryCategory = GlossaryCategory.CUSTOM,
) -> GlossaryCategory:
    if value is None:
        return default
    if isinstance(value, GlossaryCategory):
        return value
    cleaned = str(value).strip().lower()
    try:
        return GlossaryCategory(cleaned)
    except ValueError:
        return default


def _coerce_scope_kind(value: object) -> GlossaryScopeKind:
    cleaned = str(value).strip().lower()
    if cleaned == "root":
        return "root"
    if cleaned == "media":
        return "media"
    raise ValueError(f"Unsupported glossary binding scope_kind: {value!r}; expected 'media' or 'root'")


def normalize_glossary_term_key(text: str) -> str:
    """Return a canonical NFKC + collapsed-whitespace + casefolded deduplication key."""
    normalized = unicodedata.normalize("NFKC", text)
    collapsed = " ".join(normalized.split())
    return collapsed.casefold()


def _clean_inline_text(text: str) -> str:
    return " ".join(text.replace("\r\n", "\n").replace("\r", "\n").split())


def _contains_japanese_or_cjk(text: str) -> bool:
    """Return True if `text` contains Hiragana, Katakana, or CJK ideographs."""
    for ch in text:
        code = ord(ch)
        if (
            0x3040 <= code <= 0x309F  # Hiragana
            or 0x30A0 <= code <= 0x30FF  # Katakana
            or 0x31F0 <= code <= 0x31FF  # Katakana Phonetic Extensions
            or 0xFF66 <= code <= 0xFF9D  # Halfwidth Katakana
            or 0x3400 <= code <= 0x4DBF  # CJK Extension A
            or 0x4E00 <= code <= 0x9FFF  # CJK Unified Ideographs
            or 0xF900 <= code <= 0xFAFF  # CJK Compatibility Ideographs
        ):
            return True
    return False


@dataclass(frozen=True, slots=True)
class GlossaryEntry:
    """Single proper-noun glossary record persisted in `workspace.db`."""

    entry_id: str = ""
    glossary_id: str = ""
    category: GlossaryCategory = GlossaryCategory.CUSTOM
    source_term: str = ""
    reading: str = ""
    target_term: str = ""
    aliases: tuple[str, ...] = ()
    notes: str = ""
    enabled: bool = True
    source_provider: str = "manual"
    source_ref: str = ""
    sort_order: int = 0
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "entry_id": self.entry_id,
            "glossary_id": self.glossary_id,
            "category": self.category.value,
            "source_term": self.source_term,
            "reading": self.reading,
            "target_term": self.target_term,
            "aliases": list(self.aliases),
            "notes": self.notes,
            "enabled": self.enabled,
            "source_provider": self.source_provider,
            "source_ref": self.source_ref,
            "sort_order": self.sort_order,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> GlossaryEntry:
        return cls(
            entry_id=str(payload.get("entry_id", "")),
            glossary_id=str(payload.get("glossary_id", "")),
            category=_coerce_category(payload.get("category"), GlossaryCategory.CUSTOM),
            source_term=str(payload.get("source_term", "")),
            reading=str(payload.get("reading", "")),
            target_term=str(payload.get("target_term", "")),
            aliases=_coerce_str_tuple(payload.get("aliases")),
            notes=str(payload.get("notes", "")),
            enabled=_coerce_bool(payload.get("enabled"), True),
            source_provider=str(payload.get("source_provider", "manual") or "manual"),
            source_ref=str(payload.get("source_ref", "")),
            sort_order=_coerce_int(payload.get("sort_order"), 0),
            created_at=str(payload.get("created_at", "")),
            updated_at=str(payload.get("updated_at", "")),
        )


@dataclass(frozen=True, slots=True)
class GlossarySet:
    """Named collection of proper-noun glossary entries persisted in `workspace.db`."""

    glossary_id: str
    name: str
    description: str = ""
    source_language: str = "ja"
    target_language: str = "zh-CN"
    source_provider: str = "manual"
    source_refs: tuple[str, ...] = ()
    entry_count: int = 0
    enabled_entry_count: int = 0
    created_at: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "glossary_id": self.glossary_id,
            "name": self.name,
            "description": self.description,
            "source_language": self.source_language,
            "target_language": self.target_language,
            "source_provider": self.source_provider,
            "source_refs": list(self.source_refs),
            "entry_count": self.entry_count,
            "enabled_entry_count": self.enabled_entry_count,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> GlossarySet:
        return cls(
            glossary_id=str(payload.get("glossary_id", "")),
            name=str(payload.get("name", "")),
            description=str(payload.get("description", "")),
            source_language=str(payload.get("source_language", "ja") or "ja"),
            target_language=str(payload.get("target_language", "zh-CN") or "zh-CN"),
            source_provider=str(payload.get("source_provider", "manual") or "manual"),
            source_refs=_coerce_str_tuple(payload.get("source_refs")),
            entry_count=max(0, _coerce_int(payload.get("entry_count"), 0)),
            enabled_entry_count=max(0, _coerce_int(payload.get("enabled_entry_count"), 0)),
            created_at=str(payload.get("created_at", "")),
            updated_at=str(payload.get("updated_at", "")),
        )


@dataclass(frozen=True, slots=True)
class GlossaryBinding:
    """Association binding a `GlossarySet` to a media file (`media`) or library root (`root`)."""

    binding_id: str
    scope_kind: GlossaryScopeKind
    scope_key: str
    glossary_id: str
    priority: int = 0
    created_at: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "binding_id": self.binding_id,
            "scope_kind": self.scope_kind,
            "scope_key": self.scope_key,
            "glossary_id": self.glossary_id,
            "priority": self.priority,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> GlossaryBinding:
        return cls(
            binding_id=str(payload.get("binding_id", "")),
            scope_kind=_coerce_scope_kind(payload.get("scope_kind", "media")),
            scope_key=str(payload.get("scope_key", "")),
            glossary_id=str(payload.get("glossary_id", "")),
            priority=_coerce_int(payload.get("priority"), 0),
            created_at=str(payload.get("created_at", "")),
        )


@dataclass(frozen=True, slots=True)
class BangumiSubjectSummary:
    """Lightweight summary of a Bangumi API v0 subject returned by search or subject lookup."""

    subject_id: int
    name: str
    name_cn: str = ""
    subject_type: int = 2
    date: str = ""
    summary: str = ""
    url: str = ""
    aliases: tuple[str, ...] = ()

    @property
    def display_title(self) -> str:
        """Prefer Chinese title with original title context when distinct."""
        cn = self.name_cn.strip()
        orig = self.name.strip()
        if cn and orig and cn != orig:
            return f"{cn} ({orig})"
        return cn or orig or f"Subject #{self.subject_id}"

    def to_dict(self) -> dict[str, object]:
        return {
            "subject_id": self.subject_id,
            "name": self.name,
            "name_cn": self.name_cn,
            "subject_type": self.subject_type,
            "date": self.date,
            "summary": self.summary,
            "url": self.url,
            "aliases": list(self.aliases),
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> BangumiSubjectSummary:
        subject_id = max(0, _coerce_int(payload.get("subject_id", payload.get("id")), 0))
        url = str(payload.get("url", "") or "").strip()
        if not url and subject_id > 0:
            url = f"https://bgm.tv/subject/{subject_id}"
        return cls(
            subject_id=subject_id,
            name=str(payload.get("name", "") or ""),
            name_cn=str(payload.get("name_cn", "") or ""),
            subject_type=_coerce_int(payload.get("subject_type", payload.get("type")), 2),
            date=str(payload.get("date", "") or ""),
            summary=str(payload.get("summary", "") or ""),
            url=url,
            aliases=_coerce_str_tuple(payload.get("aliases")),
        )


@dataclass(frozen=True, slots=True)
class BangumiExtractOptions:
    """Extraction options controlling Bangumi API v0 4-layer glossary extraction and rate politeness."""

    include_work: bool = True
    include_characters: bool = True
    include_seiyuu: bool = True
    include_staff: bool = False
    fetch_character_details: bool = True
    fetch_person_details: bool = True
    prioritize_main_roles: bool = True
    max_characters: int = 40
    max_seiyuu: int = 40
    max_staff: int = 20
    max_workers: int = 3
    request_delay_ms: int = 60

    def to_dict(self) -> dict[str, object]:
        return {
            "include_work": self.include_work,
            "include_characters": self.include_characters,
            "include_seiyuu": self.include_seiyuu,
            "include_staff": self.include_staff,
            "fetch_character_details": self.fetch_character_details,
            "fetch_person_details": self.fetch_person_details,
            "prioritize_main_roles": self.prioritize_main_roles,
            "max_characters": self.max_characters,
            "max_seiyuu": self.max_seiyuu,
            "max_staff": self.max_staff,
            "max_workers": self.max_workers,
            "request_delay_ms": self.request_delay_ms,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> BangumiExtractOptions:
        return cls(
            include_work=_coerce_bool(payload.get("include_work"), True),
            include_characters=_coerce_bool(payload.get("include_characters"), True),
            include_seiyuu=_coerce_bool(payload.get("include_seiyuu"), True),
            include_staff=_coerce_bool(payload.get("include_staff"), False),
            fetch_character_details=_coerce_bool(payload.get("fetch_character_details"), True),
            fetch_person_details=_coerce_bool(payload.get("fetch_person_details"), True),
            prioritize_main_roles=_coerce_bool(payload.get("prioritize_main_roles"), True),
            max_characters=max(0, _coerce_int(payload.get("max_characters"), 40)),
            max_seiyuu=max(0, _coerce_int(payload.get("max_seiyuu"), 40)),
            max_staff=max(0, _coerce_int(payload.get("max_staff"), 20)),
            max_workers=max(1, min(3, _coerce_int(payload.get("max_workers"), 3))),
            request_delay_ms=max(0, _coerce_int(payload.get("request_delay_ms"), 60)),
        )


# ---------------------------------------------------------------------------
# Pure-stdlib Formatters & Exporters
# ---------------------------------------------------------------------------


def _select_export_entries(
    entries: Sequence[GlossaryEntry],
    *,
    only_enabled: bool = True,
    category_order: tuple[GlossaryCategory, ...] = GLOSSARY_CATEGORY_ORDER,
) -> list[GlossaryEntry]:
    rank = {cat: idx for idx, cat in enumerate(category_order)}
    filtered = [e for e in entries if (not only_enabled or e.enabled) and _clean_inline_text(e.source_term)]
    return sorted(
        filtered,
        key=lambda e: (rank.get(e.category, len(rank)), e.sort_order, normalize_glossary_term_key(e.source_term)),
    )


def _escape_md_cell(text: str) -> str:
    cleaned = _clean_inline_text(text)
    return cleaned.replace("|", "\\|")


def _reading_and_aliases_display(entry: GlossaryEntry) -> str:
    parts: list[str] = []
    reading = _clean_inline_text(entry.reading)
    if reading:
        parts.append(reading)
    seen: set[str] = {normalize_glossary_term_key(reading)} if reading else set()
    alias_items: list[str] = []
    for raw in entry.aliases:
        cleaned = _clean_inline_text(raw)
        key = normalize_glossary_term_key(cleaned)
        if cleaned and key not in seen:
            seen.add(key)
            alias_items.append(cleaned)
    if alias_items:
        parts.append("、".join(alias_items))
    return " / ".join(parts)


def format_glossary_llm_markdown(
    entries: Sequence[GlossaryEntry],
    *,
    glossary_name: str = "",
    only_enabled: bool = True,
) -> str:
    """Format glossary entries as a clean Markdown table ready to paste into LLM prompts."""
    selected = _select_export_entries(entries, only_enabled=only_enabled)
    if not selected:
        return ""

    lines: list[str] = []
    title = _clean_inline_text(glossary_name)
    if title:
        lines.append(f"# 术语表：{title}")
        lines.append("")
    lines.append("请在润色与翻译字幕时统一使用以下专有名词与人物映射：")
    lines.append("")
    lines.append("| 类别 | 原文 | 读音 / 别名 | 目标译名 | 备注 |")
    lines.append("| :--- | :--- | :--- | :--- | :--- |")
    for entry in selected:
        cat_label = GLOSSARY_CATEGORY_LABELS_ZH.get(entry.category, entry.category.value)
        source_cell = _escape_md_cell(entry.source_term)
        reading_aliases_cell = _escape_md_cell(_reading_and_aliases_display(entry))
        target_cell = _escape_md_cell(entry.target_term)
        notes_cell = _escape_md_cell(entry.notes)
        lines.append(f"| {cat_label} | {source_cell} | {reading_aliases_cell} | {target_cell} | {notes_cell} |")
    return "\n".join(lines) + "\n"


def _yaml_quote(value: str) -> str:
    """Encode a string safely as a JSON/YAML double-quoted scalar (zero external deps)."""
    return json.dumps(value, ensure_ascii=False)


def format_glossary_llm_yaml(
    entries: Sequence[GlossaryEntry],
    *,
    glossary_name: str = "",
    only_enabled: bool = True,
) -> str:
    """Format glossary entries as valid UTF-8 YAML suitable for structured LLM system prompts."""
    selected = _select_export_entries(entries, only_enabled=only_enabled)
    if not selected:
        return ""

    lines: list[str] = []
    title = _clean_inline_text(glossary_name)
    if title:
        lines.append(f"glossary: {_yaml_quote(title)}")
    lines.append(f"count: {len(selected)}")
    lines.append("entries:")
    for entry in selected:
        lines.append(f"  - category: {entry.category.value}")
        lines.append(f"    source: {_yaml_quote(_clean_inline_text(entry.source_term))}")
        target = _clean_inline_text(entry.target_term)
        if target:
            lines.append(f"    target: {_yaml_quote(target)}")
        reading = _clean_inline_text(entry.reading)
        if reading:
            lines.append(f"    reading: {_yaml_quote(reading)}")
        cleaned_aliases = [_clean_inline_text(a) for a in entry.aliases if _clean_inline_text(a)]
        if cleaned_aliases:
            lines.append("    aliases:")
            for alias in cleaned_aliases:
                lines.append(f"      - {_yaml_quote(alias)}")
        notes = _clean_inline_text(entry.notes)
        if notes:
            lines.append(f"    notes: {_yaml_quote(notes)}")
    return "\n".join(lines) + "\n"


def format_glossary_llm_compact(
    entries: Sequence[GlossaryEntry],
    *,
    only_enabled: bool = True,
) -> str:
    """Format glossary entries as compact one-line-per-term mappings to save LLM prompt tokens."""
    selected = _select_export_entries(entries, only_enabled=only_enabled)
    if not selected:
        return ""

    lines: list[str] = []
    for entry in selected:
        cat_label = GLOSSARY_CATEGORY_LABELS_ZH.get(entry.category, entry.category.value)
        src = _clean_inline_text(entry.source_term)
        target = _clean_inline_text(entry.target_term)
        ra = _reading_and_aliases_display(entry)
        notes = _clean_inline_text(entry.notes)

        head = f"[{cat_label}] {src}"
        if ra:
            head += f" ({ra})"
        if target and normalize_glossary_term_key(target) != normalize_glossary_term_key(src):
            head += f" => {target}"
        if notes:
            head += f" | {notes}"
        lines.append(head)
    return "\n".join(lines) + "\n"


def format_glossary_json(
    entries: Sequence[GlossaryEntry],
    *,
    glossary: GlossarySet | None = None,
    glossary_name: str = "",
    only_enabled: bool = True,
) -> str:
    """Serialize glossary metadata and entries as deterministic UTF-8 JSON."""
    selected = _select_export_entries(entries, only_enabled=only_enabled)
    payload: dict[str, object] = {
        "schema_version": 1,
        "glossary": glossary.to_dict() if glossary is not None else {"name": _clean_inline_text(glossary_name)},
        "entries": [entry.to_dict() for entry in selected],
    }
    return json.dumps(payload, ensure_ascii=False, indent=2) + "\n"


def _format_delimited(
    entries: Sequence[GlossaryEntry],
    *,
    delimiter: str,
    only_enabled: bool = True,
) -> str:
    selected = _select_export_entries(entries, only_enabled=only_enabled)
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=delimiter, lineterminator="\n")
    writer.writerow(
        [
            "category",
            "source_term",
            "reading",
            "target_term",
            "aliases",
            "notes",
            "enabled",
            "source_provider",
            "source_ref",
        ]
    )
    for entry in selected:
        writer.writerow(
            [
                entry.category.value,
                _clean_inline_text(entry.source_term),
                _clean_inline_text(entry.reading),
                _clean_inline_text(entry.target_term),
                " | ".join(_clean_inline_text(a) for a in entry.aliases if _clean_inline_text(a)),
                _clean_inline_text(entry.notes),
                "true" if entry.enabled else "false",
                entry.source_provider,
                entry.source_ref,
            ]
        )
    return buf.getvalue()


def format_glossary_csv(
    entries: Sequence[GlossaryEntry],
    *,
    only_enabled: bool = True,
) -> str:
    """Format glossary entries as UTF-8 RFC 4180 CSV with LF line endings."""
    return _format_delimited(entries, delimiter=",", only_enabled=only_enabled)


def format_glossary_tsv(
    entries: Sequence[GlossaryEntry],
    *,
    only_enabled: bool = True,
) -> str:
    """Format glossary entries as UTF-8 TSV with LF line endings."""
    return _format_delimited(entries, delimiter="\t", only_enabled=only_enabled)


def _sanitize_hotword_token(raw: str) -> str:
    cleaned = _clean_inline_text(raw).lstrip("-–—•·* ")
    return cleaned.strip()


def build_asr_hotwords_prompt(
    entries: Sequence[GlossaryEntry],
    *,
    max_chars: int = DEFAULT_ASR_HOTWORDS_MAX_CHARS,
    only_enabled: bool = True,
) -> str:
    """Build a compact `、` -joined ASR hotword prompt from glossary entries.

    Priority order: `work -> character -> seiyuu -> custom -> staff`.
    Deduplicates source terms and Japanese/CJK nicknames case-insensitively (NFKC),
    bounds length strictly to `<= max_chars`, and guarantees the result never starts with `-`.
    """
    budget = max(0, int(max_chars))
    if budget == 0:
        return ""

    prioritized = _select_export_entries(
        entries,
        only_enabled=only_enabled,
        category_order=ASR_HOTWORD_CATEGORY_PRIORITY,
    )
    if not prioritized:
        return ""

    seen_keys: set[str] = set()
    selected_terms: list[str] = []
    current_len = 0

    def _try_append(raw_token: str) -> bool:
        nonlocal current_len
        token = _sanitize_hotword_token(raw_token)
        if not token:
            return False
        key = normalize_glossary_term_key(token)
        if not key or key in seen_keys:
            return False

        sep_len = 1 if selected_terms else 0
        if current_len + sep_len + len(token) > budget:
            if not selected_terms:
                clipped = token[:budget].lstrip("- ").strip()
                if clipped:
                    seen_keys.add(key)
                    selected_terms.append(clipped)
                    current_len = len(clipped)
                    return True
            return False

        seen_keys.add(key)
        selected_terms.append(token)
        current_len += sep_len + len(token)
        return True

    # Two-pass per category priority: keep every entry's primary `source_term` ahead of secondary
    # aliases within the same category so high-value main terms never get crowded out by many aliases.
    by_category: dict[GlossaryCategory, list[GlossaryEntry]] = {cat: [] for cat in ASR_HOTWORD_CATEGORY_PRIORITY}
    for entry in prioritized:
        by_category.setdefault(entry.category, []).append(entry)

    for cat in ASR_HOTWORD_CATEGORY_PRIORITY:
        cat_entries = by_category.get(cat, [])
        for entry in cat_entries:
            _try_append(entry.source_term)
        for entry in cat_entries:
            for alias in entry.aliases:
                if _contains_japanese_or_cjk(alias):
                    _try_append(alias)

    result = "、".join(selected_terms).lstrip("- ").strip()
    if len(result) > budget:
        result = result[:budget].rstrip("、 ").lstrip("- ").strip()
    return result


__all__ = [
    "ASR_HOTWORD_CATEGORY_PRIORITY",
    "BangumiExtractOptions",
    "BangumiSubjectSummary",
    "DEFAULT_ASR_HOTWORDS_MAX_CHARS",
    "GLOSSARY_CATEGORY_LABELS_ZH",
    "GLOSSARY_CATEGORY_ORDER",
    "GlossaryBinding",
    "GlossaryCategory",
    "GlossaryEntry",
    "GlossaryExportFormat",
    "GlossaryScopeKind",
    "GlossarySet",
    "build_asr_hotwords_prompt",
    "format_glossary_csv",
    "format_glossary_json",
    "format_glossary_llm_compact",
    "format_glossary_llm_markdown",
    "format_glossary_llm_yaml",
    "format_glossary_tsv",
    "normalize_glossary_term_key",
]
