"""Official Bangumi API v0 (`https://api.bgm.tv`) proper-noun glossary extractor.

Enforces Wield architectural invariants (`DEC-014`, `DEC-019`, `DEC-027`):
- Defaults strictly to official `https://api.bgm.tv` (injectable `base_url` for loopback tests only).
- Routes 100% of HTTP traffic through `OfflineGuardedTransport` + `[network]` proxy settings with
  `trust_env=False` and 0-byte hard blocking when `privacy_lock=True`.
- Sends compliant `User-Agent: WIELD/wield (https://api.github.com/repositories/1516792026)`.
- Uses polite bounded concurrency (`max_workers <= 3`), cancellable execution, and graceful fallback
  when individual character/person detail endpoints return HTTP 404.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import re
import threading
from urllib.parse import urlsplit

import httpx

from wield.core.config import NetworkConfig
from wield.media.asset_catalog import validate_http_url
from wield.media.network import (
    OfflineGuardedTransport,
    OfflinePrivacyBlockedError,
    assert_url_allowed_by_privacy_lock,
)
from wield.sdk.glossary_types import (
    BangumiExtractOptions,
    BangumiSubjectSummary,
    GlossaryCategory,
    GlossaryEntry,
    normalize_glossary_term_key,
)

OFFICIAL_BANGUMI_API_BASE = "https://api.bgm.tv"
BANGUMI_USER_AGENT = "WIELD/wield (https://api.github.com/repositories/1516792026)"
BANGUMI_WEB_HOSTS: frozenset[str] = frozenset(
    {
        "bgm.tv",
        "www.bgm.tv",
        "bangumi.tv",
        "www.bangumi.tv",
        "chii.in",
        "www.chii.in",
    }
)

_PURE_DIGITS_RE = re.compile(r"^#?(\d{1,10})$")
_SUBJECT_PREFIX_RE = re.compile(r"^(?:bgm:subject:|subject/)(\d{1,10})(?:/.*)?$", re.IGNORECASE)
_SUBJECT_PATH_RE = re.compile(r"^/subject/(\d{1,10})(?:/.*)?$", re.IGNORECASE)
_NICKNAME_SPLIT_RE = re.compile(r"[、，,/／;；\n]+")

_KANA_KEYS: frozenset[str] = frozenset({"纯假名", "純仮名", "平假名", "片假名", "假名", "かな", "カナ", "读音"})
_ROMAJI_KEYS: frozenset[str] = frozenset({"罗马字", "羅馬字", "罗马音", "romaji"})
_NICKNAME_KEYS: frozenset[str] = frozenset({"昵称", "暱稱", "爱称", "愛稱", "通称", "通稱", "简称", "簡稱", "艺名"})
_CN_NAME_KEYS: frozenset[str] = frozenset({"简体中文名", "中文名", "译名"})

_ROLE_PRIORITY_MAP: dict[str, int] = {
    "主角": 0,
    "配角": 1,
    "客串": 2,
    "闲角": 3,
}


class BangumiClientError(RuntimeError):
    """Raised when a Bangumi API v0 request fails or returns unexpected data."""


class BangumiCancelledError(BangumiClientError):
    """Raised when an in-flight Bangumi API v0 search or extraction is cancelled."""


@dataclass(frozen=True, slots=True)
class BangumiExtractProgress:
    """Live progress snapshot emitted while extracting a Bangumi subject glossary."""

    stage: str
    completed: int
    total: int
    message: str


@dataclass(frozen=True, slots=True)
class BangumiExtractResult:
    """Extracted subject summary, structured glossary entries, and non-fatal warnings."""

    subject: BangumiSubjectSummary
    entries: tuple[GlossaryEntry, ...]
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class InfoboxExtractedFields:
    """Structured Chinese name, reading, and deduplicated aliases parsed from Bangumi `infobox`."""

    cn_name: str = ""
    reading: str = ""
    aliases: tuple[str, ...] = ()


ProgressCallback = Callable[[BangumiExtractProgress], None]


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


def _clean_space(value: str) -> str:
    return " ".join(value.replace("\r\n", "\n").replace("\r", "\n").split())


def _dedup_terms(
    terms: Sequence[str],
    *,
    exclude: Sequence[str] = (),
) -> tuple[str, ...]:
    excluded = {normalize_glossary_term_key(item) for item in exclude if item.strip()}
    seen: set[str] = set()
    ordered: list[str] = []
    for raw in terms:
        cleaned = _clean_space(raw)
        key = normalize_glossary_term_key(cleaned)
        if not cleaned or not key or key in excluded or key in seen:
            continue
        seen.add(key)
        ordered.append(cleaned)
    return tuple(ordered)


def parse_bangumi_subject_input(raw: str) -> tuple[int | None, str]:
    """Classify user input as either direct Bangumi `(subject_id, "")` or keyword `(None, keyword)`.

    Accepts:
    - Official Bangumi subject URLs (`bgm.tv/subject/<id>`, `bangumi.tv/subject/<id>`,
      `chii.in/subject/<id>`, with or without scheme, subpaths, query params, or fragments)
    - Pure numeric subject IDs (`428735`, `#428735`, `subject/428735`, `bgm:subject:428735`)
    - Free-text search keywords
    """
    cleaned = raw.strip()
    if not cleaned:
        return None, ""

    m_digits = _PURE_DIGITS_RE.match(cleaned)
    if m_digits:
        sid = int(m_digits.group(1))
        return (sid, "") if sid > 0 else (None, cleaned)

    m_prefix = _SUBJECT_PREFIX_RE.match(cleaned)
    if m_prefix:
        sid = int(m_prefix.group(1))
        return (sid, "") if sid > 0 else (None, cleaned)

    candidate_url = cleaned
    lower = cleaned.lower()
    if not lower.startswith(("http://", "https://")):
        host_head = lower.split("/", 1)[0]
        if host_head in BANGUMI_WEB_HOSTS:
            candidate_url = f"https://{cleaned}"
        else:
            return None, cleaned

    parsed = urlsplit(candidate_url)
    host = (parsed.hostname or "").strip().lower()
    if host in BANGUMI_WEB_HOSTS:
        m_path = _SUBJECT_PATH_RE.match(parsed.path or "")
        if m_path:
            sid = int(m_path.group(1))
            if sid > 0:
                return sid, ""

    return None, cleaned


def _extract_first_infobox_str(val: object) -> str:
    if isinstance(val, str):
        return _clean_space(val)
    if isinstance(val, Sequence) and not isinstance(val, bytes):
        for sub in val:
            if isinstance(sub, Mapping):
                sv = _clean_space(str(sub.get("v") or ""))
                if sv:
                    return sv
            elif isinstance(sub, str):
                sv = _clean_space(sub)
                if sv:
                    return sv
    return ""


def extract_infobox_fields(
    infobox: object,
    *,
    primary_name: str = "",
    fallback_cn_name: str = "",
    split_generic_aliases: bool = False,
) -> InfoboxExtractedFields:
    """Extract `简体中文名`, `纯假名`/`罗马字` reading, and aliases/nicknames from Bangumi `infobox`."""
    cn_name = _clean_space(fallback_cn_name)
    kana_reading = ""
    romaji_reading = ""
    raw_aliases: list[str] = []

    if isinstance(infobox, Sequence) and not isinstance(infobox, str | bytes):
        for item in infobox:
            if not isinstance(item, Mapping):
                continue
            key = _clean_space(str(item.get("key") or ""))
            key_lower = key.lower()
            val = item.get("value")
            if not key or val is None:
                continue

            if key in _CN_NAME_KEYS:
                extracted_cn = _extract_first_infobox_str(val)
                if extracted_cn and not cn_name:
                    cn_name = extracted_cn
                continue

            if key in _KANA_KEYS or key_lower in _KANA_KEYS:
                extracted_kana = _extract_first_infobox_str(val)
                if extracted_kana and not kana_reading:
                    kana_reading = extracted_kana
                continue

            if key in _ROMAJI_KEYS or key_lower in _ROMAJI_KEYS:
                extracted_romaji = _extract_first_infobox_str(val)
                if extracted_romaji and not romaji_reading:
                    romaji_reading = extracted_romaji
                continue

            if key in _NICKNAME_KEYS:
                if isinstance(val, str):
                    raw_aliases.extend(_NICKNAME_SPLIT_RE.split(val))
                elif isinstance(val, Sequence) and not isinstance(val, bytes):
                    for sub in val:
                        if isinstance(sub, Mapping):
                            raw_aliases.extend(_NICKNAME_SPLIT_RE.split(str(sub.get("v") or "")))
                        elif isinstance(sub, str):
                            raw_aliases.extend(_NICKNAME_SPLIT_RE.split(sub))
                continue

            if key == "别名":
                if isinstance(val, str):
                    if split_generic_aliases:
                        raw_aliases.extend(_NICKNAME_SPLIT_RE.split(val))
                    else:
                        raw_aliases.append(val)
                elif isinstance(val, Sequence) and not isinstance(val, bytes):
                    for sub in val:
                        if isinstance(sub, str):
                            if split_generic_aliases:
                                raw_aliases.extend(_NICKNAME_SPLIT_RE.split(sub))
                            else:
                                raw_aliases.append(sub)
                            continue
                        if not isinstance(sub, Mapping):
                            continue
                        sub_k = _clean_space(str(sub.get("k") or ""))
                        sub_v = str(sub.get("v") or "")
                        cleaned_v = _clean_space(sub_v)
                        if not cleaned_v:
                            continue
                        sub_k_lower = sub_k.lower()
                        if sub_k in _KANA_KEYS or sub_k_lower in _KANA_KEYS:
                            if not kana_reading:
                                kana_reading = cleaned_v
                            else:
                                raw_aliases.append(cleaned_v)
                        elif sub_k in _ROMAJI_KEYS or sub_k_lower in _ROMAJI_KEYS:
                            if not romaji_reading:
                                romaji_reading = cleaned_v
                            raw_aliases.append(cleaned_v)
                        elif sub_k in _NICKNAME_KEYS:
                            raw_aliases.extend(_NICKNAME_SPLIT_RE.split(sub_v))
                        else:
                            if split_generic_aliases and any(sep in sub_v for sep in ("、", "，", "；", "/")):
                                raw_aliases.extend(_NICKNAME_SPLIT_RE.split(sub_v))
                            else:
                                raw_aliases.append(cleaned_v)

    reading = kana_reading or romaji_reading
    aliases = _dedup_terms(raw_aliases, exclude=(primary_name, cn_name, reading))
    return InfoboxExtractedFields(cn_name=cn_name, reading=reading, aliases=aliases)


def _subject_summary_from_payload(payload: Mapping[str, object]) -> BangumiSubjectSummary:
    subject_id = max(0, _coerce_int(payload.get("id", payload.get("subject_id")), 0))
    name = _clean_space(str(payload.get("name") or ""))
    name_cn = _clean_space(str(payload.get("name_cn") or ""))
    infobox = payload.get("infobox")
    fields = extract_infobox_fields(infobox, primary_name=name, fallback_cn_name=name_cn)
    effective_cn = name_cn or fields.cn_name
    subject_type = _coerce_int(payload.get("type", payload.get("subject_type")), 2)
    date_str = _clean_space(str(payload.get("date") or ""))
    summary_text = _clean_space(str(payload.get("summary") or ""))
    url = f"https://bgm.tv/subject/{subject_id}" if subject_id > 0 else ""
    return BangumiSubjectSummary(
        subject_id=subject_id,
        name=name,
        name_cn=effective_cn,
        subject_type=subject_type,
        date=date_str,
        summary=summary_text,
        url=url,
        aliases=fields.aliases,
    )


def _character_role_priority(relation: str) -> int:
    cleaned = relation.strip()
    return _ROLE_PRIORITY_MAP.get(cleaned, 4)


class BangumiApiClient:
    """Offline-Privacy-Lock guarded client for Official Bangumi API v0 (`https://api.bgm.tv`)."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        privacy_lock_getter: Callable[[], bool] | None = None,
        network_config_getter: Callable[[], NetworkConfig] | None = None,
        access_token_getter: Callable[[], str] | None = None,
        allowed_lan_hosts: Collection[str] = (),
        timeout_sec: float = 15.0,
        inner_transport: httpx.BaseTransport | None = None,
    ) -> None:
        raw_base = (base_url or "").strip().rstrip("/")
        self._base_url = validate_http_url(raw_base) if raw_base else OFFICIAL_BANGUMI_API_BASE
        self._privacy_lock_getter: Callable[[], bool] = (
            privacy_lock_getter if privacy_lock_getter is not None else (lambda: False)
        )
        self._network_config_getter = network_config_getter
        self._access_token_getter = access_token_getter
        self._allowed_lan_hosts = frozenset(item.strip().lower() for item in allowed_lan_hosts if item.strip())
        self._timeout_sec = float(timeout_sec)
        self._inner_transport = inner_transport

    @property
    def base_url(self) -> str:
        return self._base_url

    def _check_cancelled(self, cancel_event: threading.Event | None) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise BangumiCancelledError("Bangumi extraction was cancelled")

    def _headers(self) -> dict[str, str]:
        headers = {
            "User-Agent": BANGUMI_USER_AGENT,
            "Accept": "application/json",
        }
        if self._access_token_getter is not None:
            token = self._access_token_getter().strip()
            if token:
                headers["Authorization"] = f"Bearer {token}"
        return headers

    def _build_client(self) -> httpx.Client:
        transport = OfflineGuardedTransport(
            privacy_lock_getter=self._privacy_lock_getter,
            inner_transport=self._inner_transport,
            network_config_getter=self._network_config_getter,
            allowed_lan_hosts=self._allowed_lan_hosts,
        )
        return httpx.Client(
            transport=transport,
            trust_env=False,
            follow_redirects=True,
            timeout=httpx.Timeout(self._timeout_sec),
            headers=self._headers(),
        )

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, object] | None = None,
        json_body: Mapping[str, object] | None = None,
        allow_404: bool = False,
        cancel_event: threading.Event | None = None,
        client: httpx.Client | None = None,
    ) -> object | None:
        self._check_cancelled(cancel_event)
        url = f"{self._base_url}{path}"
        assert_url_allowed_by_privacy_lock(
            url,
            privacy_lock=self._privacy_lock_getter(),
            allowed_lan_hosts=self._allowed_lan_hosts,
        )

        str_params = {k: str(v) for k, v in params.items()} if params else None
        owns_client = client is None
        active_client = client if client is not None else self._build_client()
        try:
            response = active_client.request(method, url, params=str_params, json=json_body)
        except OfflinePrivacyBlockedError:
            raise
        except httpx.HTTPError as exc:
            raise BangumiClientError(f"Network error calling Bangumi API ({url}): {exc}") from exc
        finally:
            if owns_client:
                active_client.close()

        self._check_cancelled(cancel_event)
        if allow_404 and response.status_code == 404:
            return None
        if response.status_code != 200:
            raise BangumiClientError(f"Bangumi API returned HTTP {response.status_code} for {url}")
        try:
            return response.json()
        except ValueError as exc:
            raise BangumiClientError(f"Invalid JSON returned by Bangumi API ({url}): {exc}") from exc

    def search_subjects(
        self,
        keyword: str,
        *,
        subject_types: Sequence[int] = (2, 3, 4),
        limit: int = 10,
        offset: int = 0,
        cancel_event: threading.Event | None = None,
    ) -> list[BangumiSubjectSummary]:
        """Search Bangumi subjects via `POST /v0/search/subjects`."""
        cleaned = _clean_space(keyword)
        if not cleaned:
            return []
        bounded_limit = max(1, min(25, int(limit)))
        bounded_offset = max(0, int(offset))
        body: dict[str, object] = {"keyword": cleaned}
        clean_types = [int(t) for t in subject_types if int(t) > 0]
        if clean_types:
            body["filter"] = {"type": clean_types}

        payload = self._request_json(
            "POST",
            "/v0/search/subjects",
            params={"limit": bounded_limit, "offset": bounded_offset},
            json_body=body,
            cancel_event=cancel_event,
        )
        if not isinstance(payload, Mapping):
            raise BangumiClientError("Unexpected Bangumi search response format (expected JSON object)")
        raw_data = payload.get("data")
        if not isinstance(raw_data, Sequence) or isinstance(raw_data, str | bytes):
            return []

        results: list[BangumiSubjectSummary] = []
        for item in raw_data:
            if isinstance(item, Mapping):
                summary = _subject_summary_from_payload(item)
                if summary.subject_id > 0:
                    results.append(summary)
        return results

    def extract_subject_glossary(
        self,
        subject_id: int,
        *,
        options: BangumiExtractOptions | None = None,
        on_progress: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> BangumiExtractResult:
        """Extract up to 4 proper-noun layers (work, characters, seiyuu, staff) for `subject_id`."""
        sid = int(subject_id)
        if sid <= 0:
            raise ValueError(f"Bangumi subject_id must be positive, got {subject_id!r}")
        opts = options if options is not None else BangumiExtractOptions()
        max_workers = max(1, min(3, int(opts.max_workers)))
        delay_sec = max(0.0, float(opts.request_delay_ms) / 1000.0)
        warnings: list[str] = []

        def _report(stage: str, completed: int, total: int, message: str) -> None:
            if on_progress is not None:
                on_progress(BangumiExtractProgress(stage=stage, completed=completed, total=total, message=message))

        def _polite_sleep() -> None:
            if delay_sec <= 0.0:
                return
            if cancel_event is not None:
                if cancel_event.wait(delay_sec):
                    raise BangumiCancelledError("Bangumi extraction was cancelled")
            else:
                threading.Event().wait(delay_sec)

        with self._build_client() as client:
            # --- Layer (a): Work metadata (`GET /v0/subjects/{id}`) ---
            _report("work", 0, 1, f"正在获取 Bangumi 条目 #{sid} 基本信息...")
            subject_raw = self._request_json(
                "GET",
                f"/v0/subjects/{sid}",
                cancel_event=cancel_event,
                client=client,
            )
            if not isinstance(subject_raw, Mapping):
                raise BangumiClientError(f"Unexpected payload for Bangumi subject #{sid}")

            subject_summary = _subject_summary_from_payload(subject_raw)
            work_fields = extract_infobox_fields(
                subject_raw.get("infobox"),
                primary_name=subject_summary.name,
                fallback_cn_name=subject_summary.name_cn,
            )
            entries: list[GlossaryEntry] = []
            sort_idx = 0

            if opts.include_work:
                work_source = subject_summary.name or subject_summary.name_cn
                if work_source:
                    entries.append(
                        GlossaryEntry(
                            category=GlossaryCategory.WORK,
                            source_term=work_source,
                            reading=work_fields.reading,
                            target_term=subject_summary.name_cn or work_fields.cn_name,
                            aliases=work_fields.aliases,
                            notes=f"Bangumi 条目 #{sid}",
                            enabled=True,
                            source_provider="bangumi",
                            source_ref=f"bgm:subject:{sid}",
                            sort_order=sort_idx,
                        )
                    )
                    sort_idx += 1
            _report("work", 1, 1, f"已获取作品：{subject_summary.display_title}")

            # --- Layers (b) & (c): Characters & Seiyuu (`GET /v0/subjects/{id}/characters`) ---
            selected_chars: list[dict[str, object]] = []
            seiyuu_order: list[int] = []
            seiyuu_base_name: dict[int, str] = {}
            seiyuu_voiced_chars: dict[int, list[str]] = {}

            if opts.include_characters or opts.include_seiyuu:
                _report("characters", 0, 1, "正在获取角色与声优关系表...")
                chars_raw = self._request_json(
                    "GET",
                    f"/v0/subjects/{sid}/characters",
                    allow_404=True,
                    cancel_event=cancel_event,
                    client=client,
                )
                char_items: list[dict[str, object]] = []
                if isinstance(chars_raw, Sequence) and not isinstance(chars_raw, str | bytes):
                    for idx, item in enumerate(chars_raw):
                        if isinstance(item, Mapping):
                            cid = _coerce_int(item.get("id"), 0)
                            cname = _clean_space(str(item.get("name") or ""))
                            if cid > 0 and cname:
                                char_items.append(
                                    {
                                        "id": cid,
                                        "name": cname,
                                        "relation": _clean_space(str(item.get("relation") or "")),
                                        "actors": item.get("actors") or (),
                                        "_orig_idx": idx,
                                    }
                                )
                elif chars_raw is None:
                    warnings.append(f"条目 #{sid} 暂无角色列表（HTTP 404）")

                if opts.prioritize_main_roles:
                    char_items.sort(
                        key=lambda c: (_character_role_priority(str(c["relation"])), int(c["_orig_idx"]))  # type: ignore[arg-type]
                    )

                cap_chars = max(0, int(opts.max_characters))
                selected_chars = char_items[:cap_chars] if cap_chars > 0 else char_items

                # Collect unique seiyuu referenced by the selected characters (preserving character order).
                cap_seiyuu = max(0, int(opts.max_seiyuu))
                for char_rec in selected_chars:
                    char_name = str(char_rec["name"])
                    raw_actors = char_rec.get("actors")
                    if not isinstance(raw_actors, Sequence) or isinstance(raw_actors, str | bytes):
                        continue
                    for actor in raw_actors:
                        if not isinstance(actor, Mapping):
                            continue
                        pid = _coerce_int(actor.get("id"), 0)
                        aname = _clean_space(str(actor.get("name") or ""))
                        if pid <= 0 or not aname:
                            continue
                        if pid not in seiyuu_base_name:
                            if cap_seiyuu > 0 and len(seiyuu_order) >= cap_seiyuu:
                                continue
                            seiyuu_order.append(pid)
                            seiyuu_base_name[pid] = aname
                            seiyuu_voiced_chars[pid] = []
                        if char_name not in seiyuu_voiced_chars[pid]:
                            seiyuu_voiced_chars[pid].append(char_name)

            # Concurrent bounded detail fetch for character & person infoboxes (max_workers <= 3).
            char_details: dict[int, Mapping[str, object] | None] = {}
            person_details: dict[int, Mapping[str, object] | None] = {}

            char_ids_to_fetch = (
                [int(c["id"]) for c in selected_chars]  # type: ignore[arg-type]
                if (opts.include_characters and opts.fetch_character_details)
                else []
            )
            person_ids_to_fetch = list(seiyuu_order) if (opts.include_seiyuu and opts.fetch_person_details) else []
            detail_total = len(char_ids_to_fetch) + len(person_ids_to_fetch)

            if detail_total > 0:
                _report(
                    "details", 0, detail_total, f"正在并发补充 {detail_total} 项角色与声优详情（并发≤{max_workers}）..."
                )
                completed_details = 0

                def _fetch_one(kind: str, item_id: int) -> tuple[str, int, Mapping[str, object] | None, str | None]:
                    self._check_cancelled(cancel_event)
                    _polite_sleep()
                    endpoint = f"/v0/characters/{item_id}" if kind == "character" else f"/v0/persons/{item_id}"
                    try:
                        data = self._request_json(
                            "GET",
                            endpoint,
                            allow_404=True,
                            cancel_event=cancel_event,
                            client=client,
                        )
                    except (OfflinePrivacyBlockedError, BangumiCancelledError):
                        raise
                    except BangumiClientError as exc:
                        return kind, item_id, None, f"{kind} #{item_id} 详情获取失败：{exc}"
                    if data is None:
                        return kind, item_id, None, f"{kind} #{item_id} 返回 404，已回退基础名称"
                    if isinstance(data, Mapping):
                        return kind, item_id, data, None
                    return kind, item_id, None, f"{kind} #{item_id} 详情格式异常，已回退基础名称"

                with ThreadPoolExecutor(max_workers=max_workers) as pool:
                    futures: list[Future[tuple[str, int, Mapping[str, object] | None, str | None]]] = []
                    for cid in char_ids_to_fetch:
                        futures.append(pool.submit(_fetch_one, "character", cid))
                    for pid in person_ids_to_fetch:
                        futures.append(pool.submit(_fetch_one, "person", pid))
                    try:
                        for fut in as_completed(futures):
                            self._check_cancelled(cancel_event)
                            kind, item_id, data, warn = fut.result()
                            if kind == "character":
                                char_details[item_id] = data
                            else:
                                person_details[item_id] = data
                            if warn:
                                warnings.append(warn)
                            completed_details += 1
                            _report(
                                "details",
                                completed_details,
                                detail_total,
                                f"正在提取角色与声优详情 ({completed_details}/{detail_total})...",
                            )
                    except BaseException:
                        for pending in futures:
                            pending.cancel()
                        raise

            # Emit Character entries (layer b).
            if opts.include_characters:
                for char_rec in selected_chars:
                    cid = int(char_rec["id"])  # type: ignore[arg-type]
                    cname = str(char_rec["name"])
                    relation = str(char_rec["relation"])
                    detail = char_details.get(cid)
                    fields = (
                        extract_infobox_fields(detail.get("infobox"), primary_name=cname, split_generic_aliases=True)
                        if isinstance(detail, Mapping)
                        else InfoboxExtractedFields()
                    )

                    actor_names: list[str] = []
                    raw_actors = char_rec.get("actors")
                    if isinstance(raw_actors, Sequence) and not isinstance(raw_actors, str | bytes):
                        for actor in raw_actors:
                            if isinstance(actor, Mapping):
                                aname = _clean_space(str(actor.get("name") or ""))
                                if aname and aname not in actor_names:
                                    actor_names.append(aname)

                    note_parts: list[str] = []
                    if relation:
                        note_parts.append(relation)
                    if actor_names:
                        note_parts.append(f"CV: {'、'.join(actor_names)}")

                    entries.append(
                        GlossaryEntry(
                            category=GlossaryCategory.CHARACTER,
                            source_term=cname,
                            reading=fields.reading,
                            target_term=fields.cn_name,
                            aliases=fields.aliases,
                            notes="；".join(note_parts),
                            enabled=True,
                            source_provider="bangumi",
                            source_ref=f"bgm:character:{cid}",
                            sort_order=sort_idx,
                        )
                    )
                    sort_idx += 1

            # Emit Seiyuu entries (layer c).
            if opts.include_seiyuu:
                for pid in seiyuu_order:
                    aname = seiyuu_base_name[pid]
                    detail = person_details.get(pid)
                    fields = (
                        extract_infobox_fields(detail.get("infobox"), primary_name=aname, split_generic_aliases=True)
                        if isinstance(detail, Mapping)
                        else InfoboxExtractedFields()
                    )
                    voiced = seiyuu_voiced_chars.get(pid, [])
                    note = f"配音角色：{'、'.join(voiced)}" if voiced else ""
                    entries.append(
                        GlossaryEntry(
                            category=GlossaryCategory.SEIYUU,
                            source_term=aname,
                            reading=fields.reading,
                            target_term=fields.cn_name,
                            aliases=fields.aliases,
                            notes=note,
                            enabled=True,
                            source_provider="bangumi",
                            source_ref=f"bgm:person:{pid}",
                            sort_order=sort_idx,
                        )
                    )
                    sort_idx += 1

            # --- Layer (d): Optional Staff (`GET /v0/subjects/{id}/persons`) ---
            if opts.include_staff:
                _report("staff", 0, 1, "正在获取制作人员列表...")
                staff_raw = self._request_json(
                    "GET",
                    f"/v0/subjects/{sid}/persons",
                    allow_404=True,
                    cancel_event=cancel_event,
                    client=client,
                )
                if isinstance(staff_raw, Sequence) and not isinstance(staff_raw, str | bytes):
                    staff_order: list[int] = []
                    staff_names: dict[int, str] = {}
                    staff_relations: dict[int, list[str]] = {}
                    cap_staff = max(0, int(opts.max_staff))

                    for item in staff_raw:
                        if not isinstance(item, Mapping):
                            continue
                        pid = _coerce_int(item.get("id"), 0)
                        pname = _clean_space(str(item.get("name") or ""))
                        rel = _clean_space(str(item.get("relation") or ""))
                        if pid <= 0 or not pname:
                            continue
                        if pid not in staff_names:
                            if cap_staff > 0 and len(staff_order) >= cap_staff:
                                continue
                            staff_order.append(pid)
                            staff_names[pid] = pname
                            staff_relations[pid] = []
                        if rel and rel not in staff_relations[pid]:
                            staff_relations[pid].append(rel)

                    for pid in staff_order:
                        rels = staff_relations.get(pid, [])
                        entries.append(
                            GlossaryEntry(
                                category=GlossaryCategory.STAFF,
                                source_term=staff_names[pid],
                                reading="",
                                target_term="",
                                aliases=(),
                                notes="、".join(rels),
                                enabled=True,
                                source_provider="bangumi",
                                source_ref=f"bgm:person:{pid}",
                                sort_order=sort_idx,
                            )
                        )
                        sort_idx += 1
                elif staff_raw is None:
                    warnings.append(f"条目 #{sid} 暂无制作人员列表（HTTP 404）")
                _report("staff", 1, 1, "制作人员提取完成")

        _report("done", 1, 1, f"提取完成：共 {len(entries)} 条词条")
        return BangumiExtractResult(
            subject=subject_summary,
            entries=tuple(entries),
            warnings=tuple(warnings),
        )


__all__ = [
    "BANGUMI_USER_AGENT",
    "BANGUMI_WEB_HOSTS",
    "BangumiApiClient",
    "BangumiCancelledError",
    "BangumiClientError",
    "BangumiExtractProgress",
    "BangumiExtractResult",
    "InfoboxExtractedFields",
    "OFFICIAL_BANGUMI_API_BASE",
    "extract_infobox_fields",
    "parse_bangumi_subject_input",
]
