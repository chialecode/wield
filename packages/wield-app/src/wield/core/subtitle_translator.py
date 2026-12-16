"""Pure-Python 2-stage Japanese polish & anime-radio Chinese subtitle translation engine.

Design invariants:
- Strictly headless (zero `PySide6`, zero `wield.gateway`, zero `wield.tools` imports) and never
  loaded during light tray/CLI startup.
- Routes every LLM request exclusively through L1 loopback endpoints (`/internal/llm/chat` and
  `/internal/llm/test`) via `HttpLlmGatewayClient` (`httpx.Client(trust_env=False)`), preserving
  `403 offline_privacy_lock_active` blocks and secret redaction.
- Supports sliding-window batching (`batch_size=20` + `context_window=3` read-only previous cues),
  bound `GlossaryEntry` injection via `format_glossary_llm_compact` (preserving `角色↔声优` notes
  and aliases), 2-stage `polish_only` / `polish_and_translate` / `translate_only` pipelines,
  optional reflection pass, strict JSON cue-ID alignment with 1 automatic corrective retry,
  streaming per-batch SQLite writeback, cancellation, resume, failed-batch retry, and partial
  segment re-translation.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import contextlib
from dataclasses import dataclass
import json
import logging
import re
import threading
from typing import Protocol, runtime_checkable

import httpx

from wield.core.config import LlmProviderEntry
from wield.core.media_store import MediaStore
from wield.core.paths import WieldPaths
from wield.sdk.gateway_types import (
    DEFAULT_GATEWAY_HOST,
    DEFAULT_GATEWAY_PORT,
    GATEWAY_LLM_CHAT_PATH,
    GATEWAY_LLM_TEST_PATH,
    GatewayDiscovery,
)
from wield.sdk.glossary_types import GlossaryEntry, format_glossary_llm_compact
from wield.sdk.llm_types import (
    LlmChatMessage,
    LlmChatRequest,
    LlmChatResponse,
    LlmPromptStyle,
    LlmTestRequest,
    LlmTestResponse,
    SubtitleTranslationMode,
)
from wield.sdk.media_types import TranscriptSegment
from wield.sdk.vault_types import redact_secrets_in_text

LOGGER = logging.getLogger("wield.core.subtitle_translator")

OFFLINE_PRIVACY_ERROR_CODE = "offline_privacy_lock_active"
MAX_GLOSSARY_PROMPT_CHARS = 12_000
MAX_RETRY_ECHO_CHARS = 1_200

_FATAL_ERROR_CODES: frozenset[str] = frozenset(
    {
        OFFLINE_PRIVACY_ERROR_CODE,
        "secret_not_configured",
        "vault_error",
    }
)

_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)


class LlmGatewayError(RuntimeError):
    """Structured redacted error raised when L1 `/internal/llm/*` returns a failure."""

    def __init__(
        self,
        detail: str,
        *,
        status_code: int = 0,
        error_code: str = "llm_gateway_error",
    ) -> None:
        self.status_code = int(status_code)
        self.error_code = str(error_code or "llm_gateway_error")
        self.detail = redact_secrets_in_text(str(detail or "").strip()) or self.error_code
        super().__init__(self.detail)

    @property
    def is_privacy_blocked(self) -> bool:
        return self.status_code == 403 and self.error_code == OFFLINE_PRIVACY_ERROR_CODE


class OfflinePrivacyLockError(LlmGatewayError):
    """Raised when L1 blocks a non-loopback LLM call under Global Offline Privacy Lock (`403`)."""

    def __init__(self, detail: str = "") -> None:
        cleaned = redact_secrets_in_text(detail.strip())
        message = (
            f"纯离线隐私锁已开启（{OFFLINE_PRIVACY_ERROR_CODE}）：已阻断云端 LLM 请求。"
            "如需离线润色/翻译，请切换至本机回环（127.0.0.1）OpenAI 兼容服务，或关闭全局纯离线隐私锁。"
        )
        if cleaned and OFFLINE_PRIVACY_ERROR_CODE not in cleaned:
            message = f"{message}（{cleaned}）"
        super().__init__(message, status_code=403, error_code=OFFLINE_PRIVACY_ERROR_CODE)


class _BatchAlignmentError(RuntimeError):
    """Internal error raised when LLM output fails strict JSON cue-ID alignment after retry."""


def _discover_gateway_base_url(paths: WieldPaths | None) -> str:
    if paths is not None:
        discovery_file = paths.run / "gateway.json"
        if discovery_file.is_file():
            try:
                raw = json.loads(discovery_file.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    return GatewayDiscovery.from_dict(raw).base_url
            except (OSError, json.JSONDecodeError, ValueError):
                pass
    return f"http://{DEFAULT_GATEWAY_HOST}:{DEFAULT_GATEWAY_PORT}"


def _extract_gateway_error(resp: httpx.Response) -> tuple[str, str]:
    error_code = f"http_{resp.status_code}"
    detail = ""
    try:
        parsed = resp.json()
    except ValueError:
        parsed = None
    if isinstance(parsed, Mapping):
        raw_err = parsed.get("error")
        if isinstance(raw_err, str) and raw_err.strip():
            error_code = raw_err.strip()
        raw_detail = parsed.get("detail") or parsed.get("message")
        if isinstance(raw_detail, str) and raw_detail.strip():
            detail = raw_detail.strip()
    if not detail:
        raw_text = resp.text.strip()
        detail = raw_text[:400] if raw_text else f"L1 gateway returned HTTP {resp.status_code}"
    return error_code, redact_secrets_in_text(detail)


@runtime_checkable
class LlmGatewayClient(Protocol):
    """Injectable loopback HTTP client contract for L1 `/internal/llm/{chat,test}`."""

    def chat(self, request: LlmChatRequest) -> LlmChatResponse: ...

    def test_connection(self, request: LlmTestRequest) -> LlmTestResponse: ...

    def close(self) -> None: ...


class HttpLlmGatewayClient:
    """Loopback-only `httpx` client (`trust_env=False`) calling L1 `/internal/llm/{chat,test}`."""

    def __init__(
        self,
        base_url: str | None = None,
        *,
        paths: WieldPaths | None = None,
        transport: httpx.BaseTransport | None = None,
        timeout_sec: float = 120.0,
    ) -> None:
        resolved = (base_url or _discover_gateway_base_url(paths)).rstrip("/")
        self._base_url = resolved
        self._transport = transport
        self._timeout_sec = max(1.0, float(timeout_sec))
        self._client = httpx.Client(
            base_url=self._base_url,
            transport=self._transport,
            trust_env=False,
            timeout=httpx.Timeout(
                connect=min(10.0, self._timeout_sec),
                read=self._timeout_sec,
                write=min(30.0, self._timeout_sec),
                pool=5.0,
            ),
        )
        self._closed = False

    @property
    def base_url(self) -> str:
        return self._base_url

    def _raise_for_gateway_response(self, resp: httpx.Response) -> None:
        if 200 <= resp.status_code < 300:
            return
        error_code, detail = _extract_gateway_error(resp)
        if resp.status_code == 403 and error_code == OFFLINE_PRIVACY_ERROR_CODE:
            raise OfflinePrivacyLockError(detail)
        raise LlmGatewayError(detail, status_code=resp.status_code, error_code=error_code)

    def chat(self, request: LlmChatRequest) -> LlmChatResponse:
        effective_read = max(self._timeout_sec, float(request.timeout_sec) + 10.0)
        req_timeout = httpx.Timeout(
            connect=min(10.0, effective_read),
            read=effective_read,
            write=min(30.0, effective_read),
            pool=5.0,
        )
        try:
            resp = self._client.post(
                GATEWAY_LLM_CHAT_PATH,
                json=request.to_dict(),
                timeout=req_timeout,
            )
        except httpx.TimeoutException as exc:
            raise LlmGatewayError(
                f"请求本地 AI 网关超时：{redact_secrets_in_text(str(exc))}",
                status_code=504,
                error_code="gateway_timeout",
            ) from exc
        except httpx.HTTPError as exc:
            raise LlmGatewayError(
                f"无法连接本地 AI 网关：{redact_secrets_in_text(str(exc))}",
                status_code=502,
                error_code="gateway_network_error",
            ) from exc

        self._raise_for_gateway_response(resp)
        try:
            data = resp.json()
        except ValueError as exc:
            raise LlmGatewayError(
                "本地 AI 网关返回了无效的 JSON 响应",
                status_code=502,
                error_code="invalid_gateway_response",
            ) from exc
        if not isinstance(data, Mapping):
            raise LlmGatewayError(
                "本地 AI 网关返回的 JSON 根节点不是对象",
                status_code=502,
                error_code="invalid_gateway_response",
            )
        return LlmChatResponse.from_dict(data)

    def test_connection(self, request: LlmTestRequest) -> LlmTestResponse:
        effective_read = max(10.0, float(request.timeout_sec) + 5.0)
        req_timeout = httpx.Timeout(
            connect=min(10.0, effective_read),
            read=effective_read,
            write=min(15.0, effective_read),
            pool=5.0,
        )
        try:
            resp = self._client.post(
                GATEWAY_LLM_TEST_PATH,
                json=request.to_dict(),
                timeout=req_timeout,
            )
        except httpx.TimeoutException as exc:
            raise LlmGatewayError(
                f"连接测试超时：{redact_secrets_in_text(str(exc))}",
                status_code=504,
                error_code="gateway_timeout",
            ) from exc
        except httpx.HTTPError as exc:
            raise LlmGatewayError(
                f"无法连接本地 AI 网关进行测试：{redact_secrets_in_text(str(exc))}",
                status_code=502,
                error_code="gateway_network_error",
            ) from exc

        self._raise_for_gateway_response(resp)
        try:
            data = resp.json()
        except ValueError as exc:
            raise LlmGatewayError(
                "连接测试接口返回了无效的 JSON 响应",
                status_code=502,
                error_code="invalid_gateway_response",
            ) from exc
        if not isinstance(data, Mapping):
            raise LlmGatewayError(
                "连接测试接口返回的 JSON 根节点不是对象",
                status_code=502,
                error_code="invalid_gateway_response",
            )
        return LlmTestResponse.from_dict(data)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with contextlib.suppress(Exception):
            self._client.close()


@dataclass(frozen=True, slots=True)
class TranslationOptions:
    """Configuration controlling a single subtitle polishing / translation run."""

    provider_id: str = ""
    model: str = ""
    mode: SubtitleTranslationMode = "polish_and_translate"
    prompt_style: LlmPromptStyle = "anime_radio"
    batch_size: int = 20
    context_window: int = 3
    enable_reflection: bool = False
    resume_unfinished: bool = True
    target_indices: tuple[int, ...] | None = None
    source_language: str = "ja"
    target_language: str = "zh-CN"


@dataclass(frozen=True, slots=True)
class TranslationStateSnapshot:
    """Point-in-time progress & failure snapshot emitted by the subtitle translator."""

    active: bool = False
    media_key: str = ""
    mode: SubtitleTranslationMode = "polish_and_translate"
    completed_batches: int = 0
    total_batches: int = 0
    completed_segments: int = 0
    total_segments: int = 0
    failed_batch_indices: tuple[int, ...] = ()
    status_text: str = ""
    error_message: str = ""
    cancelled: bool = False

    @property
    def progress_ratio(self) -> float:
        if self.total_segments > 0:
            return max(0.0, min(1.0, self.completed_segments / float(self.total_segments)))
        if self.total_batches > 0:
            return max(0.0, min(1.0, self.completed_batches / float(self.total_batches)))
        return 0.0


def _build_glossary_block(entries: Sequence[GlossaryEntry]) -> str:
    if not entries:
        return ""
    compact = format_glossary_llm_compact(entries, only_enabled=True).strip()
    if not compact:
        return ""
    if len(compact) > MAX_GLOSSARY_PROMPT_CHARS:
        compact = compact[:MAX_GLOSSARY_PROMPT_CHARS].rsplit("\n", 1)[0].rstrip() + "\n...(术语表已按上限截断)"
    return compact


def build_polish_messages(
    *,
    cues: Sequence[TranscriptSegment],
    previous_context: Sequence[TranscriptSegment],
    glossary_entries: Sequence[GlossaryEntry],
    options: TranslationOptions,
) -> tuple[LlmChatMessage, ...]:
    """Construct Stage-1 source-language ASR polishing prompt with read-only context and glossary."""
    glossary_text = _build_glossary_block(glossary_entries)
    if options.prompt_style == "anime_radio":
        style_rules = (
            "你是精通日本二次元、动画与声优电台/生放送（Anime & Seiyuu Radio）的日语听校专家。\n"
            "任务（阶段一：日文原字幕润色与听校）：\n"
            "1. 修正离线 ASR 常见的日语同音异字（同音異義語）、人名/角色名/声优昵称/作品名汉字误写、"
            "片假名拆分错误及漏标点。\n"
            "2. 保留声优电台口语氛围、吐槽节奏与敬语/语气词，仅整理明显无意义的识别乱码或重复结巴，"
            "严禁篡改原意或凭空杜撰台词。\n"
            "3. 严格遵守术语表中的作品名、角色名、声优名、别名及「角色↔声优」对应关系。\n"
        )
    else:
        style_rules = (
            f"你是专业的 {options.source_language} 语音转写校对专家。\n"
            "任务（阶段一：原字幕听校润色）：\n"
            "1. 修正离线 ASR 的同音错字、专有名词拼写与标点断句。\n"
            "2. 保持原句语义与说话人语气不变，不增删实际台词。\n"
        )

    system_parts = [
        style_rules,
        (
            "输出协议（严格遵守）：\n"
            '- 必须仅输出一个合法的 JSON 对象，格式为：{"items": [{"id": <整数>, "polished": "<润色后原文>"}, ...]}。\n'
            "- `previous_context` 仅供理解前文语境（只读），绝对不要将其中的 id 输出到 `items` 中。\n"
            "- `items` 必须与 `cues` 中的每个 `id` 一一对应，数量完全一致，不得遗漏、合并或新增任何 id。"
        ),
    ]
    if glossary_text:
        system_parts.append("【绑定术语表（请严格遵循，含角色↔声优对应备注）】\n" + glossary_text)

    user_payload: dict[str, object] = {
        "source_language": options.source_language,
        "previous_context": [
            {
                "id": seg.index,
                "source": seg.effective_source_text,
            }
            for seg in previous_context
        ],
        "cues": [
            {
                "id": seg.index,
                "raw": seg.text,
            }
            for seg in cues
        ],
    }

    return (
        LlmChatMessage(role="system", content="\n\n".join(system_parts)),
        LlmChatMessage(
            role="user",
            content="请按要求润色以下 `cues` 中的每一条字幕，并仅输出严格对齐的 JSON：\n"
            + json.dumps(user_payload, ensure_ascii=False),
        ),
    )


def build_translate_messages(
    *,
    cues: Sequence[tuple[int, str]],
    previous_context: Sequence[TranscriptSegment],
    glossary_entries: Sequence[GlossaryEntry],
    options: TranslationOptions,
) -> tuple[LlmChatMessage, ...]:
    """Construct Stage-2 Chinese subtitle translation prompt with read-only bilingual context & glossary."""
    glossary_text = _build_glossary_block(glossary_entries)
    if options.prompt_style == "anime_radio":
        style_rules = (
            f"你是资深动画与声优电台/生放送字幕组翻译（{options.source_language} -> {options.target_language}）。\n"
            "任务（阶段二：声优电台意译）：\n"
            "1. 将润色后的源语言台词意译为自然、地道、贴合国内二次元观众语感的简体中文字幕，避免生硬机翻腔。\n"
            "2. 准确区分声优本人与所配角色（参考术语表中的「角色↔声优」备注与昵称映射），"
            "保留电台接梗、吐槽、互动感与语气层次。\n"
            "3. 字幕应精炼易读，贴合画面播放节奏，不凭空添加原文未表达的剧情。\n"
        )
    else:
        style_rules = (
            f"你是专业的音视频字幕翻译专家（{options.source_language} -> {options.target_language}）。\n"
            "任务（阶段二：字幕翻译）：\n"
            "1. 将源语言字幕准确、自然、流畅地翻译为目标语言，术语前后保持一致。\n"
            "2. 语句精炼易读，忠实于原意。\n"
        )

    system_parts = [
        style_rules,
        (
            "输出协议（严格遵守）：\n"
            '- 必须仅输出一个合法的 JSON 对象，格式为：{"items": [{"id": <整数>, "translated": "<中文译文>"}, ...]}。\n'
            "- `previous_context` 仅供上下文衔接（只读），绝对不要将其中的 id 输出到 `items` 中。\n"
            "- `items` 必须与 `cues` 中的每个 `id` 一一对应，数量完全一致，不得遗漏、合并或新增任何 id。"
        ),
    ]
    if glossary_text:
        system_parts.append("【绑定术语表（请严格统一译名，注意角色↔声优备注与别名）】\n" + glossary_text)

    user_payload: dict[str, object] = {
        "source_language": options.source_language,
        "target_language": options.target_language,
        "previous_context": [
            {
                "id": seg.index,
                "source": seg.effective_source_text,
                "translated": seg.translated_text,
            }
            for seg in previous_context
        ],
        "cues": [
            {
                "id": seg_idx,
                "source": src_text,
            }
            for seg_idx, src_text in cues
        ],
    }

    return (
        LlmChatMessage(role="system", content="\n\n".join(system_parts)),
        LlmChatMessage(
            role="user",
            content="请按要求翻译以下 `cues` 中的每一条字幕，并仅输出严格对齐的 JSON：\n"
            + json.dumps(user_payload, ensure_ascii=False),
        ),
    )


def build_reflection_messages(
    *,
    draft_cues: Sequence[tuple[int, str, str]],
    previous_context: Sequence[TranscriptSegment],
    glossary_entries: Sequence[GlossaryEntry],
    options: TranslationOptions,
) -> tuple[LlmChatMessage, ...]:
    """Construct optional reflection/refinement pass reviewing draft translations against source & glossary."""
    glossary_text = _build_glossary_block(glossary_entries)
    style_hint = (
        "重点检查声优电台口语自然度、吐槽接梗流畅度、人称与敬语转换、以及「角色↔声优」称呼是否准确。"
        if options.prompt_style == "anime_radio"
        else "重点检查术语一致性、忠实度与表达自然度。"
    )
    system_parts = [
        (
            f"你是字幕审校专家（{options.source_language} -> {options.target_language}）。\n"
            "任务（反思精校）：审阅并润色下方初译稿（`draft`），修正漏译、误译、术语偏差和翻译腔。\n"
            f"{style_hint}\n"
            '- 必须仅输出一个合法的 JSON 对象：{"items": [{"id": <整数>, "translated": "<精校后译文>"}, ...]}。\n'
            "- `previous_context` 仅供上下文参考（只读），严禁输出其 id；`items` 必须与 `cues` 的每个 id 精确一一对应。"
        )
    ]
    if glossary_text:
        system_parts.append("【绑定术语表】\n" + glossary_text)

    user_payload: dict[str, object] = {
        "previous_context": [
            {
                "id": seg.index,
                "source": seg.effective_source_text,
                "translated": seg.translated_text,
            }
            for seg in previous_context
        ],
        "cues": [
            {
                "id": seg_idx,
                "source": src_text,
                "draft": draft_text,
            }
            for seg_idx, src_text, draft_text in draft_cues
        ],
    }

    return (
        LlmChatMessage(role="system", content="\n\n".join(system_parts)),
        LlmChatMessage(
            role="user",
            content="请对以下初译稿进行审校润色，并仅输出严格对齐的 JSON：\n"
            + json.dumps(user_payload, ensure_ascii=False),
        ),
    )


def _extract_json_payload(raw_content: str) -> object:
    text = str(raw_content or "").strip()
    if not text:
        raise ValueError("LLM returned empty response")

    candidates: list[str] = [text]
    for match in _CODE_FENCE_RE.finditer(text):
        fenced = match.group(1).strip()
        if fenced:
            candidates.append(fenced)

    first_brace = text.find("{")
    last_brace = text.rfind("}")
    if first_brace != -1 and last_brace > first_brace:
        candidates.append(text[first_brace : last_brace + 1])

    first_bracket = text.find("[")
    last_bracket = text.rfind("]")
    if first_bracket != -1 and last_bracket > first_bracket:
        candidates.append(text[first_bracket : last_bracket + 1])

    last_exc: Exception | None = None
    for cand in candidates:
        try:
            return json.loads(cand)
        except ValueError as exc:
            last_exc = exc
            continue
    raise ValueError(f"Failed to parse JSON from LLM response: {last_exc}")


def _parse_int_id(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if stripped and (stripped.isdigit() or (stripped.startswith("-") and stripped[1:].isdigit())):
            return int(stripped)
    return None


def parse_aligned_cue_response(
    raw_content: str,
    *,
    expected_ids: Sequence[int],
    field_name: str,
    fallback_fields: Sequence[str] = (),
) -> dict[int, str]:
    """Parse and strictly validate JSON cue-ID alignment against `expected_ids`."""
    payload = _extract_json_payload(raw_content)

    raw_items: object
    if isinstance(payload, list):
        raw_items = payload
    elif isinstance(payload, Mapping):
        raw_items = None
        for container_key in ("items", "segments", "subtitles", "cues", "results"):
            cand = payload.get(container_key)
            if isinstance(cand, list):
                raw_items = cand
                break
        if raw_items is None:
            raise ValueError("JSON object must contain an 'items' array")
    else:
        raise ValueError("JSON root must be an object containing 'items' or a JSON array")

    expected_set = set(expected_ids)
    mapped: dict[int, str] = {}
    unexpected_ids: list[int] = []
    duplicate_ids: list[int] = []

    assert isinstance(raw_items, list)
    for entry in raw_items:
        if not isinstance(entry, Mapping):
            raise ValueError("Each item in 'items' must be a JSON object")
        cue_id = _parse_int_id(entry.get("id", entry.get("index")))
        if cue_id is None:
            raise ValueError("Each item must include an integer 'id'")
        if cue_id not in expected_set:
            unexpected_ids.append(cue_id)
            continue
        if cue_id in mapped:
            duplicate_ids.append(cue_id)
            continue

        raw_val: object = entry.get(field_name)
        if raw_val is None:
            for alt in fallback_fields:
                if entry.get(alt) is not None:
                    raw_val = entry.get(alt)
                    break
        if raw_val is None or not isinstance(raw_val, str):
            raise ValueError(f"Item id={cue_id} is missing string field {field_name!r}")
        mapped[cue_id] = raw_val.replace("\r\n", "\n").replace("\r", "\n").strip()

    missing_ids = [cid for cid in expected_ids if cid not in mapped]
    errors: list[str] = []
    if missing_ids:
        errors.append(f"missing ids: {missing_ids}")
    if unexpected_ids:
        errors.append(f"unexpected ids: {unexpected_ids}")
    if duplicate_ids:
        errors.append(f"duplicate ids: {duplicate_ids}")
    if errors:
        raise ValueError("Cue ID alignment failed (" + "; ".join(errors) + ")")

    return mapped


def _segment_needs_work(seg: TranscriptSegment, mode: SubtitleTranslationMode) -> bool:
    if mode == "polish_only":
        return not seg.has_polish
    if mode == "translate_only":
        return not seg.has_translation
    return (not seg.has_polish) or (not seg.has_translation)


def plan_translation_batches(
    segments: Sequence[TranscriptSegment],
    options: TranslationOptions,
    *,
    only_batch_indices: Sequence[int] | None = None,
) -> list[tuple[int, list[TranscriptSegment]]]:
    """Partition `segments` into deterministic `(batch_index, cues)` chunks."""
    batch_size = max(1, int(options.batch_size))
    if not segments:
        return []

    if options.target_indices is not None:
        target_set = {int(i) for i in options.target_indices}
        selected = [seg for seg in segments if seg.index in target_set]
        if not selected:
            return []
        batches = [
            (batch_idx, list(selected[start : start + batch_size]))
            for batch_idx, start in enumerate(range(0, len(selected), batch_size))
        ]
        if only_batch_indices is not None:
            wanted = {int(idx) for idx in only_batch_indices}
            return [(b_idx, cues) for b_idx, cues in batches if b_idx in wanted]
        return batches

    all_batches = [
        (batch_idx, list(segments[start : start + batch_size]))
        for batch_idx, start in enumerate(range(0, len(segments), batch_size))
    ]
    if only_batch_indices is not None:
        wanted = {int(idx) for idx in only_batch_indices}
        return [(b_idx, cues) for b_idx, cues in all_batches if b_idx in wanted]
    return all_batches


class SubtitleTranslator:
    """Thread-safe, cancellable 2-stage subtitle polishing & Chinese translation engine."""

    def _invoke_aligned_stage(
        self,
        *,
        client: LlmGatewayClient,
        provider: LlmProviderEntry,
        model: str,
        messages: tuple[LlmChatMessage, ...],
        expected_ids: Sequence[int],
        field_name: str,
        fallback_fields: Sequence[str],
        cancel_event: threading.Event | None,
    ) -> dict[int, str]:
        current_messages = messages
        last_error = ""
        for attempt in range(2):
            if cancel_event is not None and cancel_event.is_set():
                return {}
            req = LlmChatRequest(
                base_url=provider.base_url,
                model=model,
                messages=current_messages,
                provider_id=provider.provider_id,
                kind=provider.kind,
                secret_id=provider.secret_id,
                temperature=provider.temperature,
                timeout_sec=provider.timeout_sec,
                response_format_json=True,
            )
            resp = client.chat(req)
            try:
                return parse_aligned_cue_response(
                    resp.content,
                    expected_ids=expected_ids,
                    field_name=field_name,
                    fallback_fields=fallback_fields,
                )
            except ValueError as exc:
                last_error = str(exc)
                if attempt == 0:
                    if cancel_event is not None and cancel_event.is_set():
                        return {}
                    echo = resp.content[:MAX_RETRY_ECHO_CHARS]
                    corrective = (
                        f"你刚才的输出未能通过严格的字幕 ID 对齐校验（{last_error}）。\n"
                        f'请仅输出一个合法 JSON 对象 `{{"items": [{{"id": ..., "{field_name}": "..."}}]}}`，'
                        f"严格覆盖以下全部 id（顺序不限，不得遗漏或包含额外 id）：{list(expected_ids)}。"
                    )
                    current_messages = (
                        *messages,
                        LlmChatMessage(role="assistant", content=echo),
                        LlmChatMessage(role="user", content=corrective),
                    )
                    continue
                raise _BatchAlignmentError(f"JSON 字幕对齐校验失败（重试后仍无效）：{last_error}") from exc
        raise _BatchAlignmentError(f"JSON 字幕对齐校验失败：{last_error}")

    @staticmethod
    def _gather_previous_context(
        live_segments: Sequence[TranscriptSegment],
        first_target_index: int,
        context_window: int,
    ) -> list[TranscriptSegment]:
        if context_window <= 0 or not live_segments:
            return []
        pos = -1
        for i, seg in enumerate(live_segments):
            if seg.index == first_target_index:
                pos = i
                break
        if pos <= 0:
            return []
        start = max(0, pos - context_window)
        return list(live_segments[start:pos])

    def translate_media(
        self,
        *,
        media_key: str,
        provider: LlmProviderEntry,
        options: TranslationOptions,
        client: LlmGatewayClient,
        store_context: Callable[[], contextlib.AbstractContextManager[MediaStore]],
        glossary_entries: Sequence[GlossaryEntry] = (),
        cancel_event: threading.Event | None = None,
        on_state_change: Callable[[TranslationStateSnapshot], None] | None = None,
        on_segments_updated: Callable[[str, list[TranscriptSegment]], None] | None = None,
        only_batch_indices: Sequence[int] | None = None,
    ) -> TranslationStateSnapshot:
        """Execute a full, resumed, retried, or partial translation run with streaming DB persistence."""
        model = (options.model or provider.model).strip()
        context_window = max(0, int(options.context_window))

        def _emit(snapshot: TranslationStateSnapshot) -> TranslationStateSnapshot:
            if on_state_change is not None:
                on_state_change(snapshot)
            return snapshot

        with store_context() as store:
            live_segments = store.get_segments(media_key)

        if not live_segments:
            return _emit(
                TranslationStateSnapshot(
                    active=False,
                    media_key=media_key,
                    mode=options.mode,
                    status_text="当前视频暂无字幕可处理",
                    error_message="当前视频尚未生成字幕，请先执行离线语音识别",
                )
            )

        planned_batches = plan_translation_batches(
            live_segments,
            options,
            only_batch_indices=only_batch_indices,
        )
        if not planned_batches:
            return _emit(
                TranslationStateSnapshot(
                    active=False,
                    media_key=media_key,
                    mode=options.mode,
                    status_text="未找到匹配的待处理字幕",
                )
            )

        total_batches = len(planned_batches)
        total_segments = sum(len(cues) for _, cues in planned_batches)
        resume_enabled = (
            bool(options.resume_unfinished) and options.target_indices is None and only_batch_indices is None
        )

        # Mark media running in DB.
        try:
            with store_context() as store:
                store.set_media_translation_status(
                    media_key,
                    "running",
                    model=model,
                    source_language=options.source_language,
                )
        except KeyError:
            return _emit(
                TranslationStateSnapshot(
                    active=False,
                    media_key=media_key,
                    mode=options.mode,
                    cancelled=True,
                    status_text="目标视频已不存在，任务已停止",
                )
            )

        completed_batches = 0
        completed_segments = 0
        failed_batches: list[int] = []
        last_error = ""
        cancelled = False
        media_deleted = False

        _emit(
            TranslationStateSnapshot(
                active=True,
                media_key=media_key,
                mode=options.mode,
                completed_batches=0,
                total_batches=total_batches,
                completed_segments=0,
                total_segments=total_segments,
                failed_batch_indices=(),
                status_text=f"正在准备 AI 润色与翻译（0/{total_batches} 批）...",
            )
        )

        seg_pos_by_index: dict[int, int] = {seg.index: pos for pos, seg in enumerate(live_segments)}

        for batch_no, (batch_idx, batch_cues) in enumerate(planned_batches, start=1):
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                break

            # Refresh each cue from latest `live_segments` snapshot.
            current_cues = [
                live_segments[seg_pos_by_index[cue.index]] if cue.index in seg_pos_by_index else cue
                for cue in batch_cues
            ]
            if resume_enabled:
                pending_cues = [cue for cue in current_cues if _segment_needs_work(cue, options.mode)]
                if not pending_cues:
                    completed_batches += 1
                    completed_segments += len(current_cues)
                    _emit(
                        TranslationStateSnapshot(
                            active=True,
                            media_key=media_key,
                            mode=options.mode,
                            completed_batches=completed_batches,
                            total_batches=total_batches,
                            completed_segments=completed_segments,
                            total_segments=total_segments,
                            failed_batch_indices=tuple(failed_batches),
                            status_text=(
                                f"已跳过已完成批次 {batch_no}/{total_batches}"
                                f"（{completed_segments}/{total_segments} 条）"
                            ),
                        )
                    )
                    continue
            else:
                pending_cues = current_cues

            already_done_in_batch = len(current_cues) - len(pending_cues)
            prev_context = self._gather_previous_context(
                live_segments,
                pending_cues[0].index,
                context_window,
            )

            try:
                polished_by_id: dict[int, str] = {}

                # ---- Stage 1: Source-language ASR Polish ----
                if options.mode in ("polish_only", "polish_and_translate"):
                    polish_targets = (
                        [cue for cue in pending_cues if not cue.has_polish]
                        if resume_enabled and options.mode == "polish_and_translate"
                        else list(pending_cues)
                    )
                    if polish_targets:
                        _emit(
                            TranslationStateSnapshot(
                                active=True,
                                media_key=media_key,
                                mode=options.mode,
                                completed_batches=completed_batches,
                                total_batches=total_batches,
                                completed_segments=completed_segments,
                                total_segments=total_segments,
                                failed_batch_indices=tuple(failed_batches),
                                status_text=f"正在润色第 {batch_no}/{total_batches} 批原文...",
                            )
                        )
                        polish_msgs = build_polish_messages(
                            cues=polish_targets,
                            previous_context=prev_context,
                            glossary_entries=glossary_entries,
                            options=options,
                        )
                        polished_by_id = self._invoke_aligned_stage(
                            client=client,
                            provider=provider,
                            model=model,
                            messages=polish_msgs,
                            expected_ids=[cue.index for cue in polish_targets],
                            field_name="polished",
                            fallback_fields=("text", "polished_text"),
                            cancel_event=cancel_event,
                        )
                        if cancel_event is not None and cancel_event.is_set():
                            cancelled = True
                            break

                        # Persist Stage 1 immediately so polish progress survives interruption or Stage 2 failure.
                        polish_updates = [(cid, p_text, None) for cid, p_text in polished_by_id.items()]
                        with store_context() as store:
                            store.update_segment_bilingual_batch(
                                media_key,
                                polish_updates,
                                translation_model=model,
                            )
                            live_segments = store.get_segments(media_key)
                        seg_pos_by_index = {seg.index: pos for pos, seg in enumerate(live_segments)}
                        if on_segments_updated is not None:
                            on_segments_updated(media_key, list(live_segments))

                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    break

                # ---- Stage 2: Anime-Radio Chinese Translation (+ optional Reflection) ----
                if options.mode in ("polish_and_translate", "translate_only"):
                    translate_targets: list[tuple[int, str]] = []
                    for cue in pending_cues:
                        latest = live_segments[seg_pos_by_index[cue.index]] if cue.index in seg_pos_by_index else cue
                        if resume_enabled and latest.has_translation:
                            continue
                        src_text = polished_by_id.get(cue.index) or latest.effective_source_text
                        translate_targets.append((cue.index, src_text))

                    if translate_targets:
                        _emit(
                            TranslationStateSnapshot(
                                active=True,
                                media_key=media_key,
                                mode=options.mode,
                                completed_batches=completed_batches,
                                total_batches=total_batches,
                                completed_segments=completed_segments,
                                total_segments=total_segments,
                                failed_batch_indices=tuple(failed_batches),
                                status_text=f"正在翻译第 {batch_no}/{total_batches} 批中文字幕...",
                            )
                        )
                        trans_msgs = build_translate_messages(
                            cues=translate_targets,
                            previous_context=prev_context,
                            glossary_entries=glossary_entries,
                            options=options,
                        )
                        translated_by_id = self._invoke_aligned_stage(
                            client=client,
                            provider=provider,
                            model=model,
                            messages=trans_msgs,
                            expected_ids=[cid for cid, _ in translate_targets],
                            field_name="translated",
                            fallback_fields=("translated_text", "translation"),
                            cancel_event=cancel_event,
                        )
                        if cancel_event is not None and cancel_event.is_set():
                            cancelled = True
                            break

                        # Optional reflection refinement pass.
                        if options.enable_reflection:
                            _emit(
                                TranslationStateSnapshot(
                                    active=True,
                                    media_key=media_key,
                                    mode=options.mode,
                                    completed_batches=completed_batches,
                                    total_batches=total_batches,
                                    completed_segments=completed_segments,
                                    total_segments=total_segments,
                                    failed_batch_indices=tuple(failed_batches),
                                    status_text=f"正在反思精校第 {batch_no}/{total_batches} 批译文...",
                                )
                            )
                            draft_triples = [
                                (cid, src_text, translated_by_id[cid]) for cid, src_text in translate_targets
                            ]
                            reflect_msgs = build_reflection_messages(
                                draft_cues=draft_triples,
                                previous_context=prev_context,
                                glossary_entries=glossary_entries,
                                options=options,
                            )
                            try:
                                reflected_by_id = self._invoke_aligned_stage(
                                    client=client,
                                    provider=provider,
                                    model=model,
                                    messages=reflect_msgs,
                                    expected_ids=[cid for cid, _ in translate_targets],
                                    field_name="translated",
                                    fallback_fields=("translated_text", "refined", "translation"),
                                    cancel_event=cancel_event,
                                )
                            except _BatchAlignmentError as exc:
                                LOGGER.warning(
                                    "Reflection pass failed alignment for batch %d (%s); keeping Stage-2 draft.",
                                    batch_idx,
                                    exc,
                                )
                            else:
                                if cancel_event is not None and cancel_event.is_set():
                                    cancelled = True
                                    break
                                translated_by_id = reflected_by_id

                        trans_updates = [(cid, None, t_text) for cid, t_text in translated_by_id.items()]
                        with store_context() as store:
                            store.update_segment_bilingual_batch(
                                media_key,
                                trans_updates,
                                translation_model=model,
                            )
                            live_segments = store.get_segments(media_key)
                        seg_pos_by_index = {seg.index: pos for pos, seg in enumerate(live_segments)}
                        if on_segments_updated is not None:
                            on_segments_updated(media_key, list(live_segments))

                completed_batches += 1
                completed_segments += already_done_in_batch + len(pending_cues)
                _emit(
                    TranslationStateSnapshot(
                        active=True,
                        media_key=media_key,
                        mode=options.mode,
                        completed_batches=completed_batches,
                        total_batches=total_batches,
                        completed_segments=completed_segments,
                        total_segments=total_segments,
                        failed_batch_indices=tuple(failed_batches),
                        status_text=(
                            f"已完成 {completed_batches}/{total_batches} 批（{completed_segments}/{total_segments} 条）"
                        ),
                    )
                )

            except KeyError:
                media_deleted = True
                cancelled = True
                break
            except OfflinePrivacyLockError as exc:
                failed_batches.append(batch_idx)
                last_error = exc.detail
                LOGGER.warning("Translation aborted by offline privacy lock on batch %d: %s", batch_idx, exc.detail)
                break
            except LlmGatewayError as exc:
                failed_batches.append(batch_idx)
                last_error = exc.detail
                LOGGER.warning(
                    "LLM gateway error on batch %d (code=%s, status=%d): %s",
                    batch_idx,
                    exc.error_code,
                    exc.status_code,
                    exc.detail,
                )
                if exc.error_code in _FATAL_ERROR_CODES or exc.status_code in {401, 403}:
                    break
            except _BatchAlignmentError as exc:
                failed_batches.append(batch_idx)
                last_error = str(exc)
                LOGGER.warning("Batch %d failed JSON alignment: %s", batch_idx, last_error)
            except Exception as exc:
                failed_batches.append(batch_idx)
                last_error = redact_secrets_in_text(f"批次 {batch_no} 处理异常：{exc}")
                LOGGER.exception("Unexpected error during translation batch %d", batch_idx)

        # Finalize media-level translation status safely.
        if media_deleted:
            final_status_text = "目标视频已被删除，AI 润色与翻译已安全停止"
        elif cancelled:
            final_db_status = "cancelled"
            final_status_text = (
                f"已取消 AI 润色与翻译（已保留 {completed_segments}/{total_segments} 条进度）"
                if completed_segments > 0
                else "已取消 AI 润色与翻译"
            )
            with contextlib.suppress(KeyError), store_context() as store:
                store.set_media_translation_status(media_key, final_db_status, model=model)
        elif not failed_batches:
            final_status_text = (
                f"AI 润色完成（{completed_segments} 条）"
                if options.mode == "polish_only"
                else f"AI 润色与翻译完成（{completed_segments} 条）"
            )
            with contextlib.suppress(KeyError), store_context() as store:
                store.set_media_translation_status(media_key, "completed", model=model)
        else:
            final_db_status = "partial" if completed_batches > 0 else "failed"
            if completed_batches > 0:
                final_status_text = (
                    f"部分完成：{completed_batches}/{total_batches} 批成功，{len(failed_batches)} 批失败（可重试）"
                )
            else:
                final_status_text = f"AI 润色与翻译失败：{last_error}" if last_error else "AI 润色与翻译失败"
            with contextlib.suppress(KeyError), store_context() as store:
                store.set_media_translation_status(media_key, final_db_status, model=model)

        return _emit(
            TranslationStateSnapshot(
                active=False,
                media_key=media_key,
                mode=options.mode,
                completed_batches=completed_batches,
                total_batches=total_batches,
                completed_segments=completed_segments,
                total_segments=total_segments,
                failed_batch_indices=tuple(failed_batches),
                status_text=final_status_text,
                error_message="" if cancelled else last_error,
                cancelled=cancelled,
            )
        )


__all__ = [
    "HttpLlmGatewayClient",
    "LlmGatewayClient",
    "LlmGatewayError",
    "MAX_GLOSSARY_PROMPT_CHARS",
    "OFFLINE_PRIVACY_ERROR_CODE",
    "OfflinePrivacyLockError",
    "SubtitleTranslator",
    "TranslationOptions",
    "TranslationStateSnapshot",
    "build_polish_messages",
    "build_reflection_messages",
    "build_translate_messages",
    "parse_aligned_cue_response",
    "plan_translation_batches",
]
