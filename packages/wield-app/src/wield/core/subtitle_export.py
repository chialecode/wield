"""Pure-Python bilingual subtitle exporters for SubRip (`.srt`), plain text (`.txt`), and ASS (`.ass`).

Strictly stdlib + `wield.sdk` (zero `PySide6`, zero hex color literals). Produces standards-compliant
UTF-8 LF outputs with GY/T 301 / GY/T 357 / GY/T 359 distinct `Primary`/`Secondary` ASS styles,
strict ASS control-character/override-tag escaping, and clean fallback when a cue has no polish or
translation yet.
"""

from __future__ import annotations

from collections.abc import Sequence

from wield.sdk.llm_types import SubtitleExportVariant
from wield.sdk.media_types import TranscriptSegment

ASS_DEFAULT_RES_X = 1920
ASS_DEFAULT_RES_Y = 1080

ASS_ZH_FONT_FAMILY = "Microsoft YaHei"
ASS_JA_FONT_FAMILY = "Yu Gothic UI"

# ASS BGR color constants (`&HAABBGGRR`, zero `#RRGGBB` hex literals).
ASS_PRIMARY_COLOUR = "&H00FAFAFA"  # 98% broadcast white (GY/T 301/357)
ASS_SECONDARY_COLOUR = "&H00F0F0F0"  # 94% soft broadcast white
ASS_OUTLINE_COLOUR = "&H00000000"  # crisp black outline
ASS_SHADOW_COLOUR = "&H66000000"  # soft 40% black shadow


def _normalize_cue_text(raw: str) -> str:
    """Normalize line endings and strip leading/trailing whitespace without dropping internal lines."""
    normalized = str(raw or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.strip() for line in normalized.split("\n")]
    non_empty = [line for line in lines if line]
    return "\n".join(non_empty)


def _strip_ass_control_chars(text: str) -> str:
    """Remove ASCII control characters (except LF) and DEL from ASS header/dialogue text."""
    return "".join(ch for ch in text if (ord(ch) >= 32 and ord(ch) != 127) or ch == "\n")


def format_srt_timestamp(ms: int) -> str:
    """Format milliseconds into standard SubRip `HH:MM:SS,mmm` notation."""
    clamped = max(0, int(ms))
    hours, rem = divmod(clamped, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    seconds, millis = divmod(rem, 1_000)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{millis:03d}"


def format_ass_timestamp(ms: int) -> str:
    """Format milliseconds into standard ASS v4+ `H:MM:SS.cc` centisecond notation."""
    clamped = max(0, int(ms))
    total_cs = (clamped + 5) // 10
    hours, rem = divmod(total_cs, 360_000)
    minutes, rem = divmod(rem, 6_000)
    seconds, centis = divmod(rem, 100)
    return f"{hours}:{minutes:02d}:{seconds:02d}.{centis:02d}"


def escape_ass_dialogue_text(text: str) -> str:
    """Strictly escape subtitle dialogue for ASS `[Events]` lines.

    - Strips ASCII control characters (`< 0x20`, `0x7F`) except normalized line breaks.
    - Neutralizes literal backslashes with U+2060 (WORD JOINER) so user/ASR text such as
      `\\N`, `\\n`, or `\\h` can never inject ASS control codes.
    - Escapes `{` and `}` so raw text can never open or close ASS override tag blocks.
    - Converts real multi-line breaks into ASS hard line breaks (`\\N`).
    """
    normalized = _normalize_cue_text(text)
    if not normalized:
        return ""
    cleaned = _strip_ass_control_chars(normalized)
    escaped_lines: list[str] = []
    for line in cleaned.split("\n"):
        safe = line.replace("\\", "\\\u2060")
        safe = safe.replace("{", r"\{").replace("}", r"\}")
        if safe:
            escaped_lines.append(safe)
    return r"\N".join(escaped_lines)


def _format_srt_blocks(cues: Sequence[tuple[int, int, str]]) -> str:
    blocks: list[str] = []
    cue_no = 1
    for start_ms, end_ms, body in cues:
        cleaned = _normalize_cue_text(body)
        if not cleaned:
            continue
        start = max(0, int(start_ms))
        end = max(start, int(end_ms))
        blocks.append(f"{cue_no}\n{format_srt_timestamp(start)} --> {format_srt_timestamp(end)}\n{cleaned}")
        cue_no += 1
    if not blocks:
        return ""
    return "\n\n".join(blocks) + "\n"


def export_raw_srt(segments: Sequence[TranscriptSegment]) -> str:
    """Export raw ASR transcript segments (`seg.text`) to UTF-8 SubRip (`.srt`)."""
    return _format_srt_blocks([(seg.start_ms, seg.end_ms, seg.text) for seg in segments])


def export_plain_txt(
    segments: Sequence[TranscriptSegment],
    *,
    include_timestamps: bool = False,
) -> str:
    """Export transcript segments to clean plain UTF-8 text (optional timestamps)."""
    lines: list[str] = []
    for seg in segments:
        text = _normalize_cue_text(seg.text)
        if not text:
            continue
        if include_timestamps:
            start = max(0, int(seg.start_ms))
            end = max(start, int(seg.end_ms))
            lines.append(f"[{format_srt_timestamp(start)} --> {format_srt_timestamp(end)}] {text}")
        else:
            lines.append(text)
    if not lines:
        return ""
    return "\n".join(lines) + "\n"


def export_polished_srt(segments: Sequence[TranscriptSegment]) -> str:
    """Export polished source subtitles to `.srt`, falling back cleanly to raw `text` when unpolished."""
    return _format_srt_blocks([(seg.start_ms, seg.end_ms, seg.effective_source_text) for seg in segments])


def export_translated_srt(
    segments: Sequence[TranscriptSegment],
    *,
    fallback_to_source: bool = True,
) -> str:
    """Export translated subtitles to `.srt`, optionally falling back to `effective_source_text`."""
    cues: list[tuple[int, int, str]] = []
    for seg in segments:
        translated = _normalize_cue_text(seg.translated_text)
        if translated:
            cues.append((seg.start_ms, seg.end_ms, translated))
        elif fallback_to_source:
            cues.append((seg.start_ms, seg.end_ms, seg.effective_source_text))
    return _format_srt_blocks(cues)


def export_bilingual_srt(
    segments: Sequence[TranscriptSegment],
    *,
    translation_on_top: bool = True,
) -> str:
    """Export dual-language subtitles to `.srt` (`translation_on_top=True` puts target above source)."""
    cues: list[tuple[int, int, str]] = []
    for seg in segments:
        source = _normalize_cue_text(seg.effective_source_text)
        translated = _normalize_cue_text(seg.translated_text)
        if source and translated and source != translated:
            body = f"{translated}\n{source}" if translation_on_top else f"{source}\n{translated}"
        else:
            body = translated or source
        if body:
            cues.append((seg.start_ms, seg.end_ms, body))
    return _format_srt_blocks(cues)


def export_bilingual_ass(
    segments: Sequence[TranscriptSegment],
    *,
    translation_on_top: bool = True,
    title: str = "",
    play_res_x: int = ASS_DEFAULT_RES_X,
    play_res_y: int = ASS_DEFAULT_RES_Y,
) -> str:
    """Export dual-language subtitles to standards-compliant ASS v4+ with distinct `Primary`/`Secondary` GY/T styles."""
    res_x = max(320, int(play_res_x))
    res_y = max(180, int(play_res_y))
    scale = res_y / float(ASS_DEFAULT_RES_Y)

    safe_title = _strip_ass_control_chars(str(title or "")).replace("\n", " ").strip() or "Wield Bilingual Subtitles"

    primary_font = ASS_ZH_FONT_FAMILY if translation_on_top else ASS_JA_FONT_FAMILY
    secondary_font = ASS_JA_FONT_FAMILY if translation_on_top else ASS_ZH_FONT_FAMILY

    primary_fs = max(12, int(round(48.0 * scale)))
    secondary_fs = max(10, int(round(36.0 * scale)))
    primary_outline = round(max(0.8, 2.2 * scale), 2)
    primary_shadow = round(max(0.5, 1.4 * scale), 2)
    secondary_outline = round(max(0.6, 1.8 * scale), 2)
    secondary_shadow = round(max(0.4, 1.2 * scale), 2)
    margin_lr = max(16, int(round(res_x * 0.10)))
    margin_v = max(12, int(round(res_y * 0.06)))

    lines: list[str] = [
        "[Script Info]",
        f"Title: {safe_title}",
        "ScriptType: v4.00+",
        "Collisions: Normal",
        "WrapStyle: 0",
        "ScaledBorderAndShadow: yes",
        f"PlayResX: {res_x}",
        f"PlayResY: {res_y}",
        "YCbCr Matrix: TV.709",
        "",
        "[V4+ Styles]",
        (
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
            "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, "
            "Shadow, Alignment, MarginL, MarginR, MarginV, Encoding"
        ),
        (
            f"Style: Primary,{primary_font},{primary_fs},{ASS_PRIMARY_COLOUR},{ASS_PRIMARY_COLOUR},"
            f"{ASS_OUTLINE_COLOUR},{ASS_SHADOW_COLOUR},-1,0,0,0,100,100,0,0,1,"
            f"{primary_outline},{primary_shadow},2,{margin_lr},{margin_lr},{margin_v},1"
        ),
        (
            f"Style: Secondary,{secondary_font},{secondary_fs},{ASS_SECONDARY_COLOUR},{ASS_SECONDARY_COLOUR},"
            f"{ASS_OUTLINE_COLOUR},{ASS_SHADOW_COLOUR},0,0,0,0,100,100,0,0,1,"
            f"{secondary_outline},{secondary_shadow},2,{margin_lr},{margin_lr},{margin_v},1"
        ),
        "",
        "[Events]",
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text",
    ]

    for seg in segments:
        source_raw = _normalize_cue_text(seg.effective_source_text)
        translated_raw = _normalize_cue_text(seg.translated_text)
        if not source_raw and not translated_raw:
            continue

        start_ms = max(0, int(seg.start_ms))
        end_ms = max(start_ms, int(seg.end_ms))
        start_ts = format_ass_timestamp(start_ms)
        end_ts = format_ass_timestamp(end_ms)

        if source_raw and translated_raw and source_raw != translated_raw:
            top_text = translated_raw if translation_on_top else source_raw
            bottom_text = source_raw if translation_on_top else translated_raw
            top_escaped = escape_ass_dialogue_text(top_text)
            bottom_escaped = escape_ass_dialogue_text(bottom_text)
            # Emit bottom (`Secondary`) before top (`Primary`) so `Collisions: Normal` stacks Primary above Secondary.
            if bottom_escaped:
                lines.append(f"Dialogue: 0,{start_ts},{end_ts},Secondary,,0,0,0,,{bottom_escaped}")
            if top_escaped:
                lines.append(f"Dialogue: 0,{start_ts},{end_ts},Primary,,0,0,0,,{top_escaped}")
        else:
            solo_escaped = escape_ass_dialogue_text(translated_raw or source_raw)
            if solo_escaped:
                lines.append(f"Dialogue: 0,{start_ts},{end_ts},Primary,,0,0,0,,{solo_escaped}")

    return "\n".join(lines) + "\n"


def export_subtitles_variant(
    segments: Sequence[TranscriptSegment],
    fmt: SubtitleExportVariant = "srt",
    *,
    include_timestamps: bool = False,
    title: str = "",
) -> tuple[str, str]:
    """Render any supported `SubtitleExportVariant` and return `(utf8_content, default_file_suffix)`."""
    if fmt == "srt":
        return export_raw_srt(segments), ".srt"
    if fmt == "txt":
        return export_plain_txt(segments, include_timestamps=include_timestamps), ".txt"
    if fmt == "polished_srt":
        return export_polished_srt(segments), ".polished.srt"
    if fmt == "translated_srt":
        return export_translated_srt(segments), ".translated.srt"
    if fmt in ("bilingual_srt", "bilingual_srt_tgt_top"):
        return export_bilingual_srt(segments, translation_on_top=True), ".bilingual.srt"
    if fmt == "bilingual_srt_src_top":
        return export_bilingual_srt(segments, translation_on_top=False), ".bilingual.src_top.srt"
    if fmt in ("bilingual_ass", "bilingual_ass_tgt_top"):
        return export_bilingual_ass(segments, translation_on_top=True, title=title), ".bilingual.ass"
    if fmt == "bilingual_ass_src_top":
        return export_bilingual_ass(segments, translation_on_top=False, title=title), ".bilingual.src_top.ass"
    raise ValueError(f"Unsupported subtitle export format: {fmt!r}")


__all__ = [
    "ASS_DEFAULT_RES_X",
    "ASS_DEFAULT_RES_Y",
    "ASS_JA_FONT_FAMILY",
    "ASS_OUTLINE_COLOUR",
    "ASS_PRIMARY_COLOUR",
    "ASS_SECONDARY_COLOUR",
    "ASS_SHADOW_COLOUR",
    "ASS_ZH_FONT_FAMILY",
    "escape_ass_dialogue_text",
    "export_bilingual_ass",
    "export_bilingual_srt",
    "export_plain_txt",
    "export_polished_srt",
    "export_raw_srt",
    "export_subtitles_variant",
    "export_translated_srt",
    "format_ass_timestamp",
    "format_srt_timestamp",
]
