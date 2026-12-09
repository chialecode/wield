"""GY/T 301-2016 / GY/T 357-2021 broadcast-standard subtitle formatting & mpv ASS overlay builder.

Strictly pure Python (zero `PySide6` imports, zero hex `#RRGGBB` literals) so wrapping, typography
kinsoku rules, ASS escaping, and safe-zone geometry run and test cleanly on headless Linux CI.

Design baseline (Chinese broadcast/film HD 16:9 standard):
- Sans-serif Heiti (`Microsoft YaHei` bold), ~1/20 frame height (`52px` single-line / `46px` two-line
  at `1080p`, scaling gracefully down to `40px` for dense captions).
- Pure white fill (`&H00FFFFFF&`) + crisp `2.4px` black outline (`&H000000&`) + soft drop shadow
  (`1.4px`, `&H66000000&`) for legibility on both bright white and dark scenes.
- Bottom-center safe area (`~8%` bottom margin when playback controls are hidden; lifted to `~17%`
  when the Bilibili-style immersive overlay bar is visible).
- Strictly <= 2 balanced lines (~16 CJK width units per line) broken at natural punctuation/word
  boundaries with Chinese/Japanese kinsoku protection (no orphan line-start punctuation).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import unicodedata

GB_DEFAULT_RES_X = 1920
GB_DEFAULT_RES_Y = 1080
GB_DEFAULT_FONT_FAMILY = "Microsoft YaHei"
GB_MAX_CJK_PER_LINE = 16.0
GB_MAX_LINES = 2
GB_BOTTOM_MARGIN_RATIO_HIDDEN = 0.08  # ~86px at 1080p (within GY/T 8–10% action-safe bottom margin)
GB_BOTTOM_MARGIN_RATIO_CONTROLS = 0.175  # ~189px at 1080p (clears immersive player bar cleanly)
GB_SINGLE_LINE_FONT_RATIO = 52.0 / 1080.0
GB_TWO_LINE_FONT_RATIO = 46.0 / 1080.0
GB_DENSE_TWO_LINE_FONT_RATIO = 40.0 / 1080.0

_PREFERRED_BREAK_AFTER: frozenset[str] = frozenset(" ，。！？；：、,.!?;:…—–）)】》」』”’")
_NO_LINE_START: frozenset[str] = frozenset("，。！？；：、,.!?;:…—–）)】》」』”’%‰℃°·")
_NO_LINE_END: frozenset[str] = frozenset("（(【《「『“‘￥$")
_SPACE_CHARS: frozenset[str] = frozenset(" \t\u3000")


@dataclass(frozen=True, slots=True)
class GbSubtitleLayout:
    """Resolved broadcast subtitle lines and typography metrics for either mpv ASS or QPainter."""

    lines: tuple[str, ...]
    font_px_1080p: int
    bottom_margin_ratio: float

    @property
    def is_empty(self) -> bool:
        return not self.lines

    @property
    def display_text(self) -> str:
        return "\n".join(self.lines)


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
    """Wrap `text` into 1–2 balanced Chinese broadcast-standard subtitle lines."""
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


def compute_gb_subtitle_layout(
    text: str,
    *,
    controls_visible: bool = False,
    max_cjk_per_line: float = GB_MAX_CJK_PER_LINE,
    controls_margin_ratio: float | None = None,
) -> GbSubtitleLayout:
    """Compute broadcast-standard lines, base 1080p font size, and bottom safe margin ratio."""
    lines = format_gb_subtitle_lines(text, max_cjk_per_line=max_cjk_per_line, max_lines=GB_MAX_LINES)
    active_controls_margin = (
        max(GB_BOTTOM_MARGIN_RATIO_CONTROLS, min(0.45, float(controls_margin_ratio)))
        if controls_margin_ratio is not None
        else GB_BOTTOM_MARGIN_RATIO_CONTROLS
    )
    margin_ratio = active_controls_margin if controls_visible else GB_BOTTOM_MARGIN_RATIO_HIDDEN
    if not lines:
        return GbSubtitleLayout(lines=(), font_px_1080p=52, bottom_margin_ratio=margin_ratio)

    widest = max(text_visual_width(line) for line in lines)
    if len(lines) == 1 and widest <= max_cjk_per_line:
        font_px = int(round(GB_SINGLE_LINE_FONT_RATIO * GB_DEFAULT_RES_Y))
    elif widest > max_cjk_per_line * 1.15:
        font_px = int(round(GB_DENSE_TWO_LINE_FONT_RATIO * GB_DEFAULT_RES_Y))
    else:
        font_px = int(round(GB_TWO_LINE_FONT_RATIO * GB_DEFAULT_RES_Y))
    return GbSubtitleLayout(lines=lines, font_px_1080p=font_px, bottom_margin_ratio=margin_ratio)


def escape_ass_text(text: str) -> str:
    """Escape raw subtitle text so user/ASR characters can never inject ASS override tags or event splits."""
    if not text:
        return ""
    single_line = " ".join(text.replace("\r\n", "\n").replace("\r", "\n").split("\n")).strip()
    # Guard backslashes with U+2060 (WORD JOINER) so literal `\N`, `\n`, `\h` are never parsed as ASS escapes.
    safe = single_line.replace("\\", "\\\u2060")
    safe = safe.replace("{", r"\{").replace("}", r"\}")
    return safe


def build_mpv_gb_ass_overlay(
    text_or_lines: str | Sequence[str],
    *,
    controls_visible: bool = False,
    controls_margin_ratio: float | None = None,
    font_family: str = GB_DEFAULT_FONT_FAMILY,
    res_x: int = GB_DEFAULT_RES_X,
    res_y: int = GB_DEFAULT_RES_Y,
) -> str:
    """Build an ASS override event string for `mpv`'s `osd-overlay` (`format="ass-events"`)."""
    active_controls_margin = (
        max(GB_BOTTOM_MARGIN_RATIO_CONTROLS, min(0.45, float(controls_margin_ratio)))
        if controls_margin_ratio is not None
        else GB_BOTTOM_MARGIN_RATIO_CONTROLS
    )
    if isinstance(text_or_lines, str):
        layout = compute_gb_subtitle_layout(
            text_or_lines,
            controls_visible=controls_visible,
            controls_margin_ratio=active_controls_margin,
        )
        lines = layout.lines
        base_font_1080 = layout.font_px_1080p
        margin_ratio = layout.bottom_margin_ratio
    else:
        lines = tuple(line.strip() for line in text_or_lines if line and line.strip())[:GB_MAX_LINES]
        margin_ratio = active_controls_margin if controls_visible else GB_BOTTOM_MARGIN_RATIO_HIDDEN
        if not lines:
            return ""
        widest = max(text_visual_width(line) for line in lines)
        if len(lines) == 1 and widest <= GB_MAX_CJK_PER_LINE:
            base_font_1080 = int(round(GB_SINGLE_LINE_FONT_RATIO * GB_DEFAULT_RES_Y))
        elif widest > GB_MAX_CJK_PER_LINE * 1.15:
            base_font_1080 = int(round(GB_DENSE_TWO_LINE_FONT_RATIO * GB_DEFAULT_RES_Y))
        else:
            base_font_1080 = int(round(GB_TWO_LINE_FONT_RATIO * GB_DEFAULT_RES_Y))

    if not lines:
        return ""

    safe_res_x = max(320, int(res_x))
    safe_res_y = max(180, int(res_y))
    scale = safe_res_y / float(GB_DEFAULT_RES_Y)
    font_size = max(16, int(round(base_font_1080 * scale)))
    border_px = round(max(1.2, 2.4 * scale), 2)
    shadow_px = round(max(0.8, 1.4 * scale), 2)
    pos_x = safe_res_x // 2
    pos_y = max(font_size + 12, int(round(safe_res_y * (1.0 - margin_ratio))))
    safe_font = font_family.replace("{", "").replace("}", "").replace("\\", "").strip() or GB_DEFAULT_FONT_FAMILY

    body = r"\N".join(escape_ass_text(line) for line in lines)
    # ASS spec: `\1c`/`\3c`/`\4c` are 6-digit BGR (`&HBBGGRR&`); alphas use `\1a`/`\3a`/`\4a` (`&HAA&`).
    tags = (
        rf"{{\an2\pos({pos_x},{pos_y})\q2\fn{safe_font}\b1\fs{font_size}"
        rf"\1c&HFFFFFF&\3c&H000000&\4c&H000000&\1a&H00&\3a&H00&\4a&H66&\bord{border_px}\shad{shadow_px}\blur0.6}}"
    )
    return f"{tags}{body}"


__all__ = [
    "GB_BOTTOM_MARGIN_RATIO_CONTROLS",
    "GB_BOTTOM_MARGIN_RATIO_HIDDEN",
    "GB_DEFAULT_FONT_FAMILY",
    "GB_DEFAULT_RES_X",
    "GB_DEFAULT_RES_Y",
    "GB_MAX_CJK_PER_LINE",
    "GB_MAX_LINES",
    "GbSubtitleLayout",
    "build_mpv_gb_ass_overlay",
    "char_visual_width",
    "compute_gb_subtitle_layout",
    "escape_ass_text",
    "format_gb_subtitle_lines",
    "text_visual_width",
]
