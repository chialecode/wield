"""GY/T 301-2016 / GY/T 357-2021/2024 / GY/T 359 broadcast-standard single & bilingual subtitle engine.

Strictly pure Python (zero `PySide6` imports, zero hex color literals) so wrapping, typography,
language-aware font resolution, kinsoku rules, ASS escaping, and frame-anchored safe-zone geometry
run and test cleanly on headless Linux CI.

Design baseline (Chinese broadcast/network audiovisual standards):
- Fixed frame-anchored positioning: subtitles stay strictly locked to the active video frame at
  `6.0%` bottom safe margin (within GY/T 5%–8% bottom title-safe zone; `10%` horizontal safe margin
  centered on the active video frame) and NEVER shift vertically when the bottom toolbar toggles.
- Single-language Chinese (GY/T 357 / GY/T 301): `Microsoft YaHei` bold, `5.0% +/- 1%` of effective
  active frame height (`54px` single-line / `48px` balanced 2-line / `44px` dense 2-line at 1080p),
  broadcast white (`rgb(250, 250, 250)`, 98% luminance) + crisp `2.2px` black outline + soft `1.4px`
  black drop shadow (`\4a&H66&`), <= 2 balanced lines (~16 CJK em) with full CJK/Japanese kinsoku
  and Latin/version token protection.
- Bilingual dual-subtitle (GY/T 301 + GY/T 357 + GY/T 359, Chinese TOP / Japanese or Foreign BOTTOM):
  unified bottom-center stack anchored at the same fixed `6.0%` active frame safe margin; primary
  Chinese `Microsoft YaHei` bold (`48px` 1-line / `44px` 2-line at 1080p); secondary Japanese
  (`Yu Gothic UI`) or Latin (`Arial`) medium (`36px` = 75% of primary, scaling to `32px` when dense),
  soft broadcast white (`rgb(240, 240, 240)`, 94% luminance) + `1.8px` black outline + `1.2px` shadow,
  `0.22 x secondary_height` inter-language gap, and strict `<= 3` total lines budget.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import unicodedata

from wield.sdk.llm_types import SubtitleDisplayMode
from wield.sdk.media_types import TranscriptSegment

GB_DEFAULT_RES_X = 1920
GB_DEFAULT_RES_Y = 1080

GB_PRIMARY_FONT_FAMILY = "Microsoft YaHei"
GB_DEFAULT_FONT_FAMILY = GB_PRIMARY_FONT_FAMILY
GB_SECONDARY_JA_FONT_FAMILY = "Yu Gothic UI"
GB_SECONDARY_LATIN_FONT_FAMILY = "Arial"

GB_MAX_CJK_PER_LINE = 16.0
GB_MAX_LINES = 2
GB_BILINGUAL_MAX_TOTAL_LINES = 3

# Fixed active-video-frame title-safe margins (NEVER shifts with toolbar visibility).
GB_BOTTOM_MARGIN_RATIO = 0.06  # 6.0% of active video frame height (~65px at 1080p, inside GY/T 5%–8%)
GB_HORIZONTAL_SAFE_MARGIN_RATIO = 0.10  # 10% left & right title-safe zone (80% active width)
GB_BOTTOM_MARGIN_RATIO_HIDDEN = GB_BOTTOM_MARGIN_RATIO
GB_BOTTOM_MARGIN_RATIO_CONTROLS = GB_BOTTOM_MARGIN_RATIO

# Single-language Chinese font height ratios relative to active video frame height (GY/T 357 5.0% +/- 1%).
GB_SINGLE_LINE_FONT_RATIO = 54.0 / 1080.0  # 5.00% -> 54px at 1080p
GB_TWO_LINE_FONT_RATIO = 48.0 / 1080.0  # 4.44% -> 48px at 1080p
GB_DENSE_TWO_LINE_FONT_RATIO = 44.0 / 1080.0  # 4.07% -> 44px at 1080p

# Bilingual dual-subtitle font ratios (primary Chinese TOP, secondary Japanese/Foreign BOTTOM at 75%).
GB_BILINGUAL_PRIMARY_1LINE_RATIO = 48.0 / 1080.0  # 4.44% -> 48px at 1080p
GB_BILINGUAL_PRIMARY_2LINE_RATIO = 44.0 / 1080.0  # 4.07% -> 44px at 1080p
GB_BILINGUAL_SECONDARY_RATIO = 36.0 / 1080.0  # 3.33% -> 36px at 1080p (75% of 48px)
GB_BILINGUAL_SECONDARY_DENSE_RATIO = 32.0 / 1080.0  # 2.96% -> 32px at 1080p
GB_BILINGUAL_INTER_LANG_GAP_RATIO = 0.22  # ~8px at 1080p (relative to secondary font height)

# Broadcast luminance & stroke/shadow constants (zero hex color literals).
GB_PRIMARY_FILL_RGB: tuple[int, int, int] = (250, 250, 250)  # 98% broadcast white (GY/T 90%–100%)
GB_SECONDARY_FILL_RGB: tuple[int, int, int] = (240, 240, 240)  # 94% soft broadcast white
GB_PRIMARY_OUTLINE_PX_1080P = 2.2
GB_PRIMARY_SHADOW_PX_1080P = 1.4
GB_SECONDARY_OUTLINE_PX_1080P = 1.8
GB_SECONDARY_SHADOW_PX_1080P = 1.2

_JA_LANG_CODES: frozenset[str] = frozenset({"ja", "jp", "jpn", "japanese"})
_ZH_LANG_CODES: frozenset[str] = frozenset({"zh", "zho", "chi", "cmn", "yue", "chinese"})
_LATIN_LANG_CODES: frozenset[str] = frozenset(
    {
        "en",
        "eng",
        "english",
        "fr",
        "de",
        "es",
        "it",
        "pt",
        "nl",
        "sv",
        "no",
        "da",
        "fi",
        "pl",
        "cs",
        "ro",
        "tr",
        "vi",
        "id",
        "ms",
    }
)

_PREFERRED_BREAK_AFTER: frozenset[str] = frozenset(" ，。！？；：、,.!?;:…—–）)】》」』”’・")
_NO_LINE_START: frozenset[str] = frozenset(
    "，。！？；：、,.!?;:…—–）)】》」』”’%‰℃°·・ー〜～ぁぃぅぇぉっゃゅょゎァィゥェォッャュョヮヶヵ々ヽヾゝゞ"
)
_NO_LINE_END: frozenset[str] = frozenset("（(【《「『“‘￥¥$")
_SPACE_CHARS: frozenset[str] = frozenset(" \t\u3000")


@dataclass(frozen=True, slots=True)
class VideoFrameBox:
    """Active video frame rectangle `(x, y, width, height)` in OSD canvas coordinates."""

    x: int
    y: int
    width: int
    height: int

    @property
    def is_valid(self) -> bool:
        return self.width > 0 and self.height > 0

    def as_tuple(self) -> tuple[int, int, int, int]:
        return (self.x, self.y, self.width, self.height)


@dataclass(frozen=True, slots=True)
class GbSubtitleLayout:
    """Resolved single or bilingual broadcast subtitle lines and typography metrics for mpv ASS & QPainter."""

    lines: tuple[str, ...]
    font_px_1080p: int
    bottom_margin_ratio: float = GB_BOTTOM_MARGIN_RATIO
    secondary_lines: tuple[str, ...] = ()
    secondary_font_px_1080p: int = 36
    primary_font_family: str = GB_PRIMARY_FONT_FAMILY
    secondary_font_family: str = GB_SECONDARY_JA_FONT_FAMILY
    secondary_language: str = ""
    inter_lang_gap_ratio: float = GB_BILINGUAL_INTER_LANG_GAP_RATIO
    primary_language: str = ""

    @property
    def is_empty(self) -> bool:
        return (not self.lines) and (not self.secondary_lines)

    @property
    def is_bilingual(self) -> bool:
        return bool(self.lines) and bool(self.secondary_lines)

    @property
    def total_lines(self) -> int:
        return len(self.lines) + len(self.secondary_lines)

    @property
    def display_text(self) -> str:
        if self.lines and self.secondary_lines:
            return "\n".join((*self.lines, *self.secondary_lines))
        if self.lines:
            return "\n".join(self.lines)
        return "\n".join(self.secondary_lines)


def _contains_japanese_kana(text: str) -> bool:
    for ch in text:
        cp = ord(ch)
        if (
            0x3040 <= cp <= 0x30FF  # Hiragana + Katakana
            or 0x31F0 <= cp <= 0x31FF  # Katakana Phonetic Extensions
            or 0xFF66 <= cp <= 0xFF9F  # Halfwidth Katakana
        ):
            return True
    return False


def resolve_gb_secondary_font(lang: str = "", text: str = "") -> str:
    """Resolve the broadcast secondary-subtitle font family from language tag or script auto-detection."""
    norm = (lang or "").strip().lower().replace("_", "-")
    base = norm.split("-", 1)[0] if norm else ""

    if base in _JA_LANG_CODES:
        return GB_SECONDARY_JA_FONT_FAMILY
    if base in _LATIN_LANG_CODES:
        return GB_SECONDARY_LATIN_FONT_FAMILY
    if base in _ZH_LANG_CODES:
        return GB_PRIMARY_FONT_FAMILY

    sample = str(text or "")
    if _contains_japanese_kana(sample):
        return GB_SECONDARY_JA_FONT_FAMILY

    latin_count = 0
    cjk_count = 0
    for ch in sample:
        cp = ord(ch)
        if (0x0041 <= cp <= 0x005A) or (0x0061 <= cp <= 0x007A) or (0x00C0 <= cp <= 0x024F):
            latin_count += 1
        elif (0x4E00 <= cp <= 0x9FFF) or (0x3400 <= cp <= 0x4DBF):
            cjk_count += 1

    if latin_count > 0 and latin_count >= cjk_count:
        return GB_SECONDARY_LATIN_FONT_FAMILY
    return GB_PRIMARY_FONT_FAMILY


def char_visual_width(ch: str) -> float:
    """Approximate visual width in CJK em units (`1.0` for fullwidth/CJK, `0.55` for ASCII, `0.35` space)."""
    if not ch:
        return 0.0
    if ch in _SPACE_CHARS:
        return 0.35 if ch != "\u3000" else 0.75
    ea = unicodedata.east_asian_width(ch)
    if ea in ("W", "F"):
        return 1.0
    return 0.55


def text_visual_width(text: str) -> float:
    """Return total visual width of `text` in CJK character units."""
    return sum(char_visual_width(ch) for ch in text)


def _is_latin_word_char(ch: str) -> bool:
    return ("a" <= ch.lower() <= "z") or ("0" <= ch <= "9") or ch in {"_", "'", "-"}


def _truncate_line_to_width(text: str, max_width: float) -> str:
    if text_visual_width(text) <= max_width:
        return text.strip()
    limit = max(2.0, max_width - 1.0)
    acc = 0.0
    out: list[str] = []
    for ch in text:
        w = char_visual_width(ch)
        if acc + w > limit:
            break
        out.append(ch)
        acc += w
    trimmed = "".join(out).rstrip(" ，。！？；：、,.!?;:（(【《「『“‘")
    return f"{trimmed}…" if trimmed else "…"


def _find_best_two_line_split(
    cleaned: str,
    max_cjk_per_line: float,
    *,
    target_left_w: float | None = None,
) -> tuple[str, str]:
    """Find a balanced GY/T two-line breakpoint respecting punctuation, kinsoku, and Latin/version tokens."""
    n = len(cleaned)
    prefix_w: list[float] = [0.0] * (n + 1)
    for i, ch in enumerate(cleaned):
        prefix_w[i + 1] = prefix_w[i] + char_visual_width(ch)
    total_w = prefix_w[n]
    target_w = target_left_w if target_left_w is not None else (total_w / 2.0)

    best_idx = -1
    best_score = float("inf")

    for i in range(1, n):
        left_w = prefix_w[i]
        right_w = total_w - left_w
        if left_w < 1.5 or right_w < 1.0:
            continue
        if target_left_w is not None and left_w > max_cjk_per_line * 1.45:
            continue

        prev_ch = cleaned[i - 1]
        next_ch = cleaned[i]
        is_internal_dot = (
            prev_ch == "." and i >= 2 and _is_latin_word_char(cleaned[i - 2]) and _is_latin_word_char(next_ch)
        )

        # Score: lower is better. Balance around target + reward punctuation/space + penalize bad breaks.
        score = abs(left_w - target_w) * 1.15

        # Penalize overflowing the GY/T line target width (softly so dense utterances still balance cleanly).
        if left_w > max_cjk_per_line:
            score += (left_w - max_cjk_per_line) * 4.0
        if target_left_w is None and right_w > max_cjk_per_line:
            score += (right_w - max_cjk_per_line) * 3.5

        # Strongly prefer breaking right after sentence/clause punctuation or whitespace (never inside 1.7B / v0.42).
        if is_internal_dot:
            score += 22.0
        elif prev_ch in "。！？.!?":
            score -= 4.5
        elif prev_ch in "，；：、,;:" or prev_ch in _SPACE_CHARS:
            score -= 3.2
        elif prev_ch in _PREFERRED_BREAK_AFTER:
            score -= 2.0

        # Kinsoku penalties: never start line 2 with closing/clause punctuation or orphan an opener on line 1.
        if next_ch in _NO_LINE_START:
            score += 28.0
        if prev_ch in _NO_LINE_END:
            score += 24.0

        # Avoid slicing inside an ASCII word, version token, or multi-digit number.
        if _is_latin_word_char(prev_ch) and _is_latin_word_char(next_ch):
            score += 20.0

        if score < best_score:
            best_score = score
            best_idx = i

    if best_idx <= 0 or best_idx >= n:
        best_idx = max(1, n // 2)

    line1 = cleaned[:best_idx].strip()
    line2 = cleaned[best_idx:].strip()
    return line1, line2


def format_gb_subtitle_lines(
    text: str,
    *,
    max_cjk_per_line: float = GB_MAX_CJK_PER_LINE,
    max_lines: int = GB_MAX_LINES,
) -> tuple[str, ...]:
    """Wrap `text` into 1–2 balanced Chinese/Japanese broadcast-standard subtitle lines."""
    cleaned = " ".join(str(text or "").split()).strip()
    if not cleaned:
        return ()

    effective_max = max(6.0, float(max_cjk_per_line))
    if max_lines <= 1 or text_visual_width(cleaned) <= effective_max:
        if max_lines <= 1 and text_visual_width(cleaned) > effective_max * 1.4:
            return (_truncate_line_to_width(cleaned, effective_max * 1.4),)
        return (cleaned,)

    line1, line2 = _find_best_two_line_split(cleaned, effective_max)
    if not line2:
        return (line1,) if line1 else ()
    if not line1:
        return (line2,)

    # Allow slight natural overflow up to ~1.5x before gracefully re-splitting line 1 with kinsoku & word protection
    # and eliding ultra-long run-on line 2.
    hard_cap = effective_max * 1.5
    if text_visual_width(line1) > hard_cap:
        line1, line2 = _find_best_two_line_split(cleaned, effective_max, target_left_w=effective_max * 1.15)
        if text_visual_width(line1) > hard_cap:
            line1 = _truncate_line_to_width(line1, hard_cap)

    if text_visual_width(line2) > hard_cap:
        line2 = _truncate_line_to_width(line2, hard_cap)

    return (line1, line2) if line2 else (line1,)


def _compute_single_font_px_1080p(lines: tuple[str, ...], max_cjk_per_line: float) -> int:
    if not lines:
        return int(round(GB_SINGLE_LINE_FONT_RATIO * GB_DEFAULT_RES_Y))
    widest = max(text_visual_width(line) for line in lines)
    if len(lines) == 1 and widest <= max_cjk_per_line:
        return int(round(GB_SINGLE_LINE_FONT_RATIO * GB_DEFAULT_RES_Y))
    if widest > max_cjk_per_line * 1.15:
        return int(round(GB_DENSE_TWO_LINE_FONT_RATIO * GB_DEFAULT_RES_Y))
    return int(round(GB_TWO_LINE_FONT_RATIO * GB_DEFAULT_RES_Y))


def resolve_gb_primary_font(lang: str = "", text: str = "") -> str:
    """Resolve the broadcast primary-subtitle font family from language tag or script auto-detection."""
    return resolve_gb_secondary_font(lang=lang, text=text)


def resolve_segment_display_texts(
    segment: TranscriptSegment | None,
    mode: SubtitleDisplayMode = "bilingual_tgt_top",
    *,
    default_source_lang: str = "",
) -> tuple[str, str, str, str]:
    """Resolve `(primary_text, primary_lang, secondary_text, secondary_lang)` for `SubtitleDisplayMode`.

    Cleanly falls back to `effective_source_text` (polished text when present, else raw ASR text)
    whenever a cue has no translated text yet.
    """
    if segment is None:
        return ("", "", "", "")

    src = segment.effective_source_text.strip()
    tgt = segment.translated_text.strip()
    src_lang = segment.language.strip() or default_source_lang.strip()

    if mode == "original":
        return (src, src_lang, "", "")
    if mode == "translation_only":
        if tgt:
            return (tgt, "zh", "", "")
        return (src, src_lang, "", "")
    if mode == "bilingual_src_top":
        if src and tgt and src != tgt:
            return (src, src_lang, tgt, "zh")
        if src:
            return (src, src_lang, "", "")
        return (tgt, "zh", "", "")
    # Default: "bilingual_tgt_top" (Chinese TOP, Japanese/Original BOTTOM)
    if tgt and src and tgt != src:
        return (tgt, "zh", src, src_lang)
    if tgt:
        return (tgt, "zh", "", "")
    return (src, src_lang, "", "")


def compute_gb_subtitle_layout(
    text: str,
    *,
    secondary_text: str = "",
    secondary_lang: str = "",
    primary_lang: str = "",
    controls_visible: bool = False,
    max_cjk_per_line: float = GB_MAX_CJK_PER_LINE,
    controls_margin_ratio: float | None = None,
    primary_font_family: str | None = None,
) -> GbSubtitleLayout:
    """Compute frame-anchored single-language or bilingual GB subtitle layout and typography metrics.

    `controls_visible` and `controls_margin_ratio` are retained strictly as backward-compatible
    no-ops: subtitles are ALWAYS anchored to the active video frame at `GB_BOTTOM_MARGIN_RATIO`
    (`6.0%`) and never jump vertically when playback controls appear or hide.
    """
    del controls_visible, controls_margin_ratio

    lines = format_gb_subtitle_lines(text, max_cjk_per_line=max_cjk_per_line, max_lines=GB_MAX_LINES)
    sec_cleaned = " ".join(str(secondary_text or "").split()).strip()
    norm_prim_lang = str(primary_lang or "").strip().lower()
    norm_sec_lang = str(secondary_lang or "").strip().lower()

    if primary_font_family:
        eff_primary_font = primary_font_family
    elif norm_prim_lang:
        eff_primary_font = resolve_gb_primary_font(norm_prim_lang, text)
    else:
        eff_primary_font = GB_PRIMARY_FONT_FAMILY

    if not sec_cleaned:
        font_px = _compute_single_font_px_1080p(lines, max_cjk_per_line)
        return GbSubtitleLayout(
            lines=lines,
            font_px_1080p=font_px,
            bottom_margin_ratio=GB_BOTTOM_MARGIN_RATIO,
            secondary_lines=(),
            secondary_font_px_1080p=int(round(GB_BILINGUAL_SECONDARY_RATIO * GB_DEFAULT_RES_Y)),
            primary_font_family=eff_primary_font,
            secondary_font_family=GB_SECONDARY_JA_FONT_FAMILY,
            secondary_language="",
            inter_lang_gap_ratio=GB_BILINGUAL_INTER_LANG_GAP_RATIO,
            primary_language=norm_prim_lang,
        )

    # Bilingual mode: total line budget strictly <= 3 (primary <= 2; if primary == 2 then secondary <= 1).
    sec_max_lines = 1 if len(lines) >= GB_MAX_LINES else GB_MAX_LINES
    sec_max_cjk = max(12.0, float(max_cjk_per_line) * (48.0 / 36.0))
    sec_lines = format_gb_subtitle_lines(sec_cleaned, max_cjk_per_line=sec_max_cjk, max_lines=sec_max_lines)
    sec_font_family = resolve_gb_secondary_font(norm_sec_lang, sec_cleaned)

    prim_widest = max((text_visual_width(line) for line in lines), default=0.0)
    if len(lines) >= GB_MAX_LINES or prim_widest > max_cjk_per_line * 1.15:
        primary_font_px = int(round(GB_BILINGUAL_PRIMARY_2LINE_RATIO * GB_DEFAULT_RES_Y))
    else:
        primary_font_px = int(round(GB_BILINGUAL_PRIMARY_1LINE_RATIO * GB_DEFAULT_RES_Y))

    sec_widest = max((text_visual_width(line) for line in sec_lines), default=0.0)
    if len(lines) >= GB_MAX_LINES or sec_widest > sec_max_cjk * 1.15:
        secondary_font_px = int(round(GB_BILINGUAL_SECONDARY_DENSE_RATIO * GB_DEFAULT_RES_Y))
    else:
        secondary_font_px = int(round(GB_BILINGUAL_SECONDARY_RATIO * GB_DEFAULT_RES_Y))

    return GbSubtitleLayout(
        lines=lines,
        font_px_1080p=primary_font_px,
        bottom_margin_ratio=GB_BOTTOM_MARGIN_RATIO,
        secondary_lines=sec_lines,
        secondary_font_px_1080p=secondary_font_px,
        primary_font_family=eff_primary_font,
        secondary_font_family=sec_font_family,
        secondary_language=norm_sec_lang,
        inter_lang_gap_ratio=GB_BILINGUAL_INTER_LANG_GAP_RATIO,
        primary_language=norm_prim_lang,
    )


def compute_gb_layout_for_segment(
    segment: TranscriptSegment | None,
    *,
    mode: SubtitleDisplayMode = "bilingual_tgt_top",
    default_source_lang: str = "",
    max_cjk_per_line: float = GB_MAX_CJK_PER_LINE,
) -> GbSubtitleLayout:
    """Resolve display mode & language-aware fonts for `segment` and build its `GbSubtitleLayout`."""
    prim_text, prim_lang, sec_text, sec_lang = resolve_segment_display_texts(
        segment,
        mode=mode,
        default_source_lang=default_source_lang,
    )
    prim_font = resolve_gb_primary_font(prim_lang, prim_text) if prim_text else GB_PRIMARY_FONT_FAMILY
    return compute_gb_subtitle_layout(
        prim_text,
        secondary_text=sec_text,
        secondary_lang=sec_lang,
        primary_lang=prim_lang,
        max_cjk_per_line=max_cjk_per_line,
        primary_font_family=prim_font,
    )


def escape_ass_text(text: str) -> str:
    """Escape raw subtitle text so user/ASR characters can never inject ASS override tags or event splits."""
    if not text:
        return ""
    single_line = " ".join(text.replace("\r\n", "\n").replace("\r", "\n").split("\n")).strip()
    # Guard backslashes with U+2060 (WORD JOINER) so literal `\N`, `\n`, `\h` are never parsed as ASS escapes.
    safe = single_line.replace("\\", "\\\u2060")
    safe = safe.replace("{", r"\{").replace("}", r"\}")
    return safe


def _sanitize_ass_font_family(font_family: str, fallback: str) -> str:
    cleaned = font_family.replace("{", "").replace("}", "").replace("\\", "").strip()
    return cleaned or fallback


def _resolve_active_frame_box(
    frame_box: VideoFrameBox | tuple[int, int, int, int] | None,
    safe_res_x: int,
    safe_res_y: int,
) -> tuple[int, int, int, int]:
    if frame_box is None:
        return (0, 0, safe_res_x, safe_res_y)
    if isinstance(frame_box, VideoFrameBox):
        bx, by, bw, bh = frame_box.as_tuple()
    else:
        bx, by, bw, bh = (int(frame_box[0]), int(frame_box[1]), int(frame_box[2]), int(frame_box[3]))
    if bw <= 0 or bh <= 0:
        return (0, 0, safe_res_x, safe_res_y)
    fx = max(0, min(safe_res_x - 1, bx))
    fy = max(0, min(safe_res_y - 1, by))
    fw = max(1, min(safe_res_x - fx, bw))
    fh = max(1, min(safe_res_y - fy, bh))
    return (fx, fy, fw, fh)


def build_mpv_gb_ass_overlay(
    text_or_lines: str | Sequence[str] | GbSubtitleLayout,
    *,
    secondary_text: str = "",
    secondary_lang: str = "",
    primary_lang: str = "",
    controls_visible: bool = False,
    controls_margin_ratio: float | None = None,
    font_family: str | None = None,
    secondary_font_family: str | None = None,
    frame_box: VideoFrameBox | tuple[int, int, int, int] | None = None,
    res_x: int = GB_DEFAULT_RES_X,
    res_y: int = GB_DEFAULT_RES_Y,
) -> str:
    """Build frame-anchored single or bilingual ASS override events for `mpv` `osd-overlay` (`ass-events`).

    `controls_visible` and `controls_margin_ratio` are accepted as backward-compatible no-ops.
    When `frame_box` is provided (from `mpv` `osd-dimensions`), font scaling and bottom-center
    safe-zone anchoring bind strictly to the active video frame so subtitles never fall into
    letterbox/pillarbox black bars.
    """
    del controls_visible, controls_margin_ratio

    if isinstance(text_or_lines, GbSubtitleLayout):
        layout = text_or_lines
    elif isinstance(text_or_lines, str):
        layout = compute_gb_subtitle_layout(
            text_or_lines,
            secondary_text=secondary_text,
            secondary_lang=secondary_lang,
            primary_lang=primary_lang,
            primary_font_family=font_family,
        )
    else:
        prim_lines = tuple(line.strip() for line in text_or_lines if line and line.strip())[:GB_MAX_LINES]
        sec_cleaned = " ".join(str(secondary_text or "").split()).strip()
        if not prim_lines and not sec_cleaned:
            return ""
        if sec_cleaned:
            sec_max_lines = 1 if len(prim_lines) >= GB_MAX_LINES else GB_MAX_LINES
            sec_max_cjk = GB_MAX_CJK_PER_LINE * (48.0 / 36.0)
            sec_lines = format_gb_subtitle_lines(sec_cleaned, max_cjk_per_line=sec_max_cjk, max_lines=sec_max_lines)
            sec_font_resolved = resolve_gb_secondary_font(secondary_lang, sec_cleaned)
            prim_widest = max((text_visual_width(line) for line in prim_lines), default=0.0)
            prim_px = int(
                round(
                    (
                        GB_BILINGUAL_PRIMARY_2LINE_RATIO
                        if (len(prim_lines) >= GB_MAX_LINES or prim_widest > GB_MAX_CJK_PER_LINE * 1.15)
                        else GB_BILINGUAL_PRIMARY_1LINE_RATIO
                    )
                    * GB_DEFAULT_RES_Y
                )
            )
            sec_widest = max((text_visual_width(line) for line in sec_lines), default=0.0)
            sec_px = int(
                round(
                    (
                        GB_BILINGUAL_SECONDARY_DENSE_RATIO
                        if (len(prim_lines) >= GB_MAX_LINES or sec_widest > sec_max_cjk * 1.15)
                        else GB_BILINGUAL_SECONDARY_RATIO
                    )
                    * GB_DEFAULT_RES_Y
                )
            )
            layout = GbSubtitleLayout(
                lines=prim_lines,
                font_px_1080p=prim_px,
                bottom_margin_ratio=GB_BOTTOM_MARGIN_RATIO,
                secondary_lines=sec_lines,
                secondary_font_px_1080p=sec_px,
                primary_font_family=font_family or GB_PRIMARY_FONT_FAMILY,
                secondary_font_family=sec_font_resolved,
                secondary_language=str(secondary_lang or "").strip().lower(),
                inter_lang_gap_ratio=GB_BILINGUAL_INTER_LANG_GAP_RATIO,
            )
        else:
            layout = GbSubtitleLayout(
                lines=prim_lines,
                font_px_1080p=_compute_single_font_px_1080p(prim_lines, GB_MAX_CJK_PER_LINE),
                bottom_margin_ratio=GB_BOTTOM_MARGIN_RATIO,
                primary_font_family=font_family or GB_PRIMARY_FONT_FAMILY,
            )

    if layout.is_empty:
        return ""

    safe_res_x = max(320, int(res_x))
    safe_res_y = max(180, int(res_y))
    fx, fy, fw, fh = _resolve_active_frame_box(frame_box, safe_res_x, safe_res_y)
    scale = fh / float(GB_DEFAULT_RES_Y)

    # Respect the 10% horizontal title-safe zone uniformly on narrow/portrait active frames.
    safe_w = fw * (1.0 - 2.0 * GB_HORIZONTAL_SAFE_MARGIN_RATIO)
    h_fit = 1.0
    if layout.lines and safe_w > 0:
        prim_w_px = max(text_visual_width(line) for line in layout.lines) * (layout.font_px_1080p * scale)
        if prim_w_px > safe_w:
            h_fit = min(h_fit, safe_w / prim_w_px)
    if layout.secondary_lines and safe_w > 0:
        sec_w_px = max(text_visual_width(line) for line in layout.secondary_lines) * (
            layout.secondary_font_px_1080p * scale
        )
        if sec_w_px > safe_w:
            h_fit = min(h_fit, safe_w / sec_w_px)
    eff_scale = scale * h_fit

    pos_x = fx + fw // 2
    bottom_y = fy + int(round(fh * (1.0 - layout.bottom_margin_ratio)))

    prim_font = _sanitize_ass_font_family(font_family or layout.primary_font_family, GB_PRIMARY_FONT_FAMILY)
    sec_font = _sanitize_ass_font_family(
        secondary_font_family or layout.secondary_font_family, GB_SECONDARY_JA_FONT_FAMILY
    )

    prim_fs = max(6, int(round(layout.font_px_1080p * eff_scale)))
    prim_bord = round(max(0.6, GB_PRIMARY_OUTLINE_PX_1080P * eff_scale), 2)
    prim_shad = round(max(0.4, GB_PRIMARY_SHADOW_PX_1080P * eff_scale), 2)

    sec_fs = max(5, int(round(layout.secondary_font_px_1080p * eff_scale)))
    if layout.is_bilingual:
        sec_fs = min(sec_fs, max(5, int(round(prim_fs * 0.78))))
    sec_bord = round(max(0.5, GB_SECONDARY_OUTLINE_PX_1080P * eff_scale), 2)
    sec_shad = round(max(0.35, GB_SECONDARY_SHADOW_PX_1080P * eff_scale), 2)

    clip_tag = (
        rf"\clip({fx},{fy},{fx + fw},{fy + fh})" if (fx > 0 or fy > 0 or fw < safe_res_x or fh < safe_res_y) else ""
    )

    events: list[str] = []
    if layout.is_bilingual:
        sec_bottom_y = max(fy + sec_fs + 4, bottom_y)
        sec_block_h = int(round(sec_fs * (1.08 + 1.14 * max(0, len(layout.secondary_lines) - 1))))
        inter_gap = max(2, int(round(sec_fs * layout.inter_lang_gap_ratio)))
        prim_bottom_y = max(fy + prim_fs + 4, sec_bottom_y - sec_block_h - inter_gap)

        prim_body = r"\N".join(escape_ass_text(line) for line in layout.lines)
        prim_tags = (
            rf"{{\an2\pos({pos_x},{prim_bottom_y}){clip_tag}\q2\fn{prim_font}\b1\fs{prim_fs}"
            rf"\1c&HFAFAFA&\3c&H000000&\4c&H000000&\1a&H00&\3a&H00&\4a&H66&\bord{prim_bord}\shad{prim_shad}\blur0.6}}"
        )
        sec_body = r"\N".join(escape_ass_text(line) for line in layout.secondary_lines)
        sec_tags = (
            rf"{{\an2\pos({pos_x},{sec_bottom_y}){clip_tag}\q2\fn{sec_font}\b0\fs{sec_fs}"
            rf"\1c&HF0F0F0&\3c&H000000&\4c&H000000&\1a&H00&\3a&H00&\4a&H66&\bord{sec_bord}\shad{sec_shad}\blur0.5}}"
        )
        events.append(f"{prim_tags}{prim_body}")
        events.append(f"{sec_tags}{sec_body}")
    elif layout.lines:
        prim_bottom_y = max(fy + prim_fs + 4, bottom_y)
        prim_body = r"\N".join(escape_ass_text(line) for line in layout.lines)
        # ASS spec: `\1c`/`\3c`/`\4c` are 6-digit BGR (`&HBBGGRR&`); alphas use `\1a`/`\3a`/`\4a` (`&HAA&`).
        prim_tags = (
            rf"{{\an2\pos({pos_x},{prim_bottom_y}){clip_tag}\q2\fn{prim_font}\b1\fs{prim_fs}"
            rf"\1c&HFAFAFA&\3c&H000000&\4c&H000000&\1a&H00&\3a&H00&\4a&H66&\bord{prim_bord}\shad{prim_shad}\blur0.6}}"
        )
        events.append(f"{prim_tags}{prim_body}")
    elif layout.secondary_lines:
        sec_bottom_y = max(fy + sec_fs + 4, bottom_y)
        sec_body = r"\N".join(escape_ass_text(line) for line in layout.secondary_lines)
        sec_tags = (
            rf"{{\an2\pos({pos_x},{sec_bottom_y}){clip_tag}\q2\fn{sec_font}\b0\fs{sec_fs}"
            rf"\1c&HF0F0F0&\3c&H000000&\4c&H000000&\1a&H00&\3a&H00&\4a&H66&\bord{sec_bord}\shad{sec_shad}\blur0.5}}"
        )
        events.append(f"{sec_tags}{sec_body}")

    return "\n".join(events)


__all__ = [
    "GB_BILINGUAL_INTER_LANG_GAP_RATIO",
    "GB_BILINGUAL_MAX_TOTAL_LINES",
    "GB_BILINGUAL_PRIMARY_1LINE_RATIO",
    "GB_BILINGUAL_PRIMARY_2LINE_RATIO",
    "GB_BILINGUAL_SECONDARY_DENSE_RATIO",
    "GB_BILINGUAL_SECONDARY_RATIO",
    "GB_BOTTOM_MARGIN_RATIO",
    "GB_BOTTOM_MARGIN_RATIO_CONTROLS",
    "GB_BOTTOM_MARGIN_RATIO_HIDDEN",
    "GB_DEFAULT_FONT_FAMILY",
    "GB_DEFAULT_RES_X",
    "GB_DEFAULT_RES_Y",
    "GB_DENSE_TWO_LINE_FONT_RATIO",
    "GB_HORIZONTAL_SAFE_MARGIN_RATIO",
    "GB_MAX_CJK_PER_LINE",
    "GB_MAX_LINES",
    "GB_PRIMARY_FILL_RGB",
    "GB_PRIMARY_FONT_FAMILY",
    "GB_PRIMARY_OUTLINE_PX_1080P",
    "GB_PRIMARY_SHADOW_PX_1080P",
    "GB_SECONDARY_FILL_RGB",
    "GB_SECONDARY_JA_FONT_FAMILY",
    "GB_SECONDARY_LATIN_FONT_FAMILY",
    "GB_SECONDARY_OUTLINE_PX_1080P",
    "GB_SECONDARY_SHADOW_PX_1080P",
    "GB_SINGLE_LINE_FONT_RATIO",
    "GB_TWO_LINE_FONT_RATIO",
    "GbSubtitleLayout",
    "VideoFrameBox",
    "build_mpv_gb_ass_overlay",
    "char_visual_width",
    "compute_gb_layout_for_segment",
    "compute_gb_subtitle_layout",
    "escape_ass_text",
    "format_gb_subtitle_lines",
    "resolve_gb_primary_font",
    "resolve_gb_secondary_font",
    "resolve_segment_display_texts",
    "text_visual_width",
]
