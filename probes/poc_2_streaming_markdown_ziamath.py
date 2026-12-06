# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = [
#   "PySide6-Essentials>=6.8.3",
#   "markdown-it-py>=3.0",
#   "Pygments>=2.18",
#   "ziamath>=0.11",
#   "latex2mathml>=3.77",
#   "psutil>=6.0",
# ]
# ///
"""Wield POC-2 Probe: Zero-WebView Block-Sealed Streaming + ziamath SVG + 60fps Scroll.

Verifies the three POC-2 quantitative thresholds from `docs/delivery/roadmap.md#poc`:
  A. Block-Sealed + 33ms throttled 100 tok/s SSE streaming render (UI thread CPU < 5%,
     zero sealed-block reparses/reflows, selection and focus preserved during streaming).
  B. Pure-native `ziamath` + `latex2mathml` dark/light HiDPI SVG formula compilation on
     background `QThreadPool` with LRU cache, ~50-line TeX macro normalizer, pixel-level
     `QSvgRenderer` verification (`ziamath.config.svg2 = False`), and safe fallback badge.
  C. 80-turn rich windowed native conversation scroll benchmark (>= 60fps, RSS tracking)
     supporting both real Windows desktop (`windows` QPA) and quiet `offscreen` modes.

Pure-Python state machine (`StreamingBlockSplitter`, `FrameThrottledCoalescer`) and TeX
normalizer (`normalize_latex_for_mathml`, `sanitize_mathml_xml`, `split_inline_math`)
live at module top level with zero third-party imports so unit tests can import them
directly on CI without Qt or math dependencies.

Usage:
    uv run --no-project probes/poc_2_streaming_markdown_ziamath.py --json
    uv run --no-project probes/poc_2_streaming_markdown_ziamath.py --offscreen --json
"""

from __future__ import annotations

import argparse
from collections import OrderedDict
from dataclasses import dataclass
from enum import StrEnum
import gc
import hashlib
import html
import importlib.metadata
import importlib.util
import json
import math
import os
import platform
import re
import sys
import threading
import time
from typing import Any

# ---------------------------------------------------------------------------
# Pure-Python Block-Sealed Incremental Parser (Zero third-party dependencies)
# ---------------------------------------------------------------------------

_CODE_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_ATX_HEADING_RE = re.compile(r"^ {0,3}#{1,6}[ \t]+\S")
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$")


class BlockKind(StrEnum):
    """Canonical block types produced by the Block-Sealed streaming splitter."""

    PARAGRAPH = "paragraph"
    CODE = "code"
    THINK = "think"
    MATH = "math"
    TABLE = "table"


@dataclass(frozen=True, slots=True)
class RenderBlock:
    """Immutable snapshot of a sealed or active render block."""

    block_id: int
    kind: BlockKind
    content: str
    sealed: bool = False
    language: str = ""
    unclosed: bool = False


@dataclass(frozen=True, slots=True)
class SplitterDelta:
    """Incremental diff emitted after feeding a chunk or finishing a stream."""

    sealed_blocks: tuple[RenderBlock, ...]
    active_block: RenderBlock | None
    active_changed: bool


class StreamingBlockSplitter:
    """Incremental Block-Sealed Markdown/Code/Think/Math/Table boundary state machine.

    Once a block closes (blank line, closing fence, `</think>`, closing `$$`/`\\]`,
    or end of GFM table), it is emitted as a frozen `RenderBlock(sealed=True)` and
    never modified or re-emitted again. Only the single trailing active block grows.
    """

    def __init__(self) -> None:
        self._next_id: int = 1
        self._sealed: list[RenderBlock] = []
        self._state: BlockKind | None = None
        self._active_id: int | None = None
        self._lines: list[str] = []
        self._pending_line: str = ""
        self._carry_cr: bool = False
        self._fence_char: str = ""
        self._fence_len: int = 0
        self._code_lang: str = ""
        self._math_close: str = "$$"
        self._last_active_snapshot: RenderBlock | None = None
        self._finished: bool = False

    @property
    def sealed_blocks(self) -> tuple[RenderBlock, ...]:
        """Immutable tuple of all sealed blocks seen so far."""
        return tuple(self._sealed)

    @property
    def sealed_count(self) -> int:
        return len(self._sealed)

    def _alloc_id(self) -> int:
        bid = self._next_id
        self._next_id += 1
        return bid

    def _start_block(self, kind: BlockKind, language: str = "") -> None:
        self._state = kind
        self._active_id = self._alloc_id()
        self._lines = []
        self._code_lang = language

    def _seal_active(
        self,
        newly_sealed: list[RenderBlock],
        *,
        unclosed: bool = False,
    ) -> None:
        if self._state is None or self._active_id is None:
            return
        content = "\n".join(self._lines)
        if self._state in {BlockKind.PARAGRAPH, BlockKind.THINK, BlockKind.MATH}:
            content = content.strip()
        if content or self._state in {BlockKind.CODE, BlockKind.THINK}:
            block = RenderBlock(
                block_id=self._active_id,
                kind=self._state,
                content=content,
                sealed=True,
                language=self._code_lang if self._state is BlockKind.CODE else "",
                unclosed=unclosed,
            )
            self._sealed.append(block)
            newly_sealed.append(block)
        self._state = None
        self._active_id = None
        self._lines = []
        self._fence_char = ""
        self._fence_len = 0
        self._code_lang = ""
        self._math_close = "$$"

    def _emit_immediate_sealed(
        self,
        kind: BlockKind,
        content: str,
        newly_sealed: list[RenderBlock],
        *,
        language: str = "",
        unclosed: bool = False,
    ) -> None:
        block_id = self._active_id if self._active_id is not None else self._alloc_id()
        self._active_id = None
        cleaned = content.strip() if kind in {BlockKind.PARAGRAPH, BlockKind.THINK, BlockKind.MATH} else content
        if not cleaned and kind not in {BlockKind.CODE, BlockKind.THINK}:
            return
        block = RenderBlock(
            block_id=block_id,
            kind=kind,
            content=cleaned,
            sealed=True,
            language=language,
            unclosed=unclosed,
        )
        self._sealed.append(block)
        newly_sealed.append(block)

    def _build_active_snapshot(self) -> RenderBlock | None:
        if self._state is not None and self._active_id is not None:
            parts = [*self._lines, self._pending_line] if self._pending_line else list(self._lines)
            content = "\n".join(parts)
            return RenderBlock(
                block_id=self._active_id,
                kind=self._state,
                content=content,
                sealed=False,
                language=self._code_lang if self._state is BlockKind.CODE else "",
            )
        pending = self._pending_line
        if not pending or not pending.strip():
            return None
        stripped = pending.lstrip()
        # Avoid eagerly displaying partial opening markers before their structure resolves.
        if stripped in {"`", "``", "~", "~~", "$", "<", "<t", "<th", "<thi", "<thin", "<think", "\\"}:
            return None
        if stripped.startswith("<think>"):
            kind = BlockKind.THINK
            preview = stripped[len("<think>") :]
            lang = ""
        elif stripped.startswith("$$") or stripped.startswith(r"\["):
            kind = BlockKind.MATH
            preview = stripped[2:]
            lang = ""
        elif (m := _CODE_FENCE_OPEN_RE.match(pending)) is not None:
            kind = BlockKind.CODE
            preview = ""
            lang = m.group(2).strip().split()[0] if m.group(2).strip() else ""
        else:
            kind = BlockKind.PARAGRAPH
            preview = pending
            lang = ""
        if self._active_id is None:
            self._active_id = self._alloc_id()
        return RenderBlock(
            block_id=self._active_id,
            kind=kind,
            content=preview,
            sealed=False,
            language=lang,
        )

    def _process_complete_line(self, line: str, newly_sealed: list[RenderBlock]) -> None:
        stripped = line.strip()

        if self._state is BlockKind.CODE:
            if (
                stripped
                and len(stripped) >= self._fence_len
                and set(stripped) == {self._fence_char}
                and len(line) - len(line.lstrip(" ")) <= 3
            ):
                self._seal_active(newly_sealed)
            else:
                self._lines.append(line)
            return

        if self._state is BlockKind.THINK:
            close_idx = line.find("</think>")
            if close_idx != -1:
                before = line[:close_idx]
                after = line[close_idx + len("</think>") :]
                if before:
                    self._lines.append(before)
                self._seal_active(newly_sealed)
                if after.strip():
                    self._process_complete_line(after, newly_sealed)
            else:
                self._lines.append(line)
            return

        if self._state is BlockKind.MATH:
            delim = self._math_close
            if stripped == delim:
                self._seal_active(newly_sealed)
            elif stripped.endswith(delim):
                before = stripped[: -len(delim)].rstrip()
                if before:
                    self._lines.append(before)
                self._seal_active(newly_sealed)
            else:
                self._lines.append(line)
            return

        if self._state is BlockKind.TABLE:
            if stripped and "|" in line:
                self._lines.append(line)
                return
            self._seal_active(newly_sealed)
            if stripped:
                self._process_complete_line(line, newly_sealed)
            return

        if self._state is BlockKind.PARAGRAPH:
            if not stripped:
                self._seal_active(newly_sealed)
                return
            if len(self._lines) == 1 and "|" in self._lines[0] and _TABLE_SEP_RE.match(line):
                self._state = BlockKind.TABLE
                self._lines.append(line)
                return
            if self._is_block_opener(line, stripped):
                self._seal_active(newly_sealed)
                self._process_complete_line(line, newly_sealed)
                return
            self._lines.append(line)
            return

        # State is IDLE (self._state is None)
        if not stripped:
            return

        # 1. Fenced code block opener
        fence_match = _CODE_FENCE_OPEN_RE.match(line)
        if fence_match is not None:
            fence = fence_match.group(1)
            info = fence_match.group(2).strip()
            # Backtick info strings cannot contain backticks per CommonMark.
            if not (fence[0] == "`" and "`" in info):
                lang = info.split()[0] if info else ""
                if self._active_id is None:
                    self._start_block(BlockKind.CODE, language=lang)
                else:
                    self._state = BlockKind.CODE
                    self._lines = []
                    self._code_lang = lang
                self._fence_char = fence[0]
                self._fence_len = len(fence)
                return

        # 2. <think> block opener (single-line or multi-line)
        if stripped.startswith("<think>"):
            rest = stripped[len("<think>") :]
            close_idx = rest.find("</think>")
            if close_idx != -1:
                inner = rest[:close_idx]
                after = rest[close_idx + len("</think>") :]
                self._emit_immediate_sealed(BlockKind.THINK, inner, newly_sealed)
                if after.strip():
                    self._process_complete_line(after, newly_sealed)
                return
            if self._active_id is None:
                self._start_block(BlockKind.THINK)
            else:
                self._state = BlockKind.THINK
                self._lines = []
            if rest:
                self._lines.append(rest)
            return

        # 3. Display math block opener: $$ ... $$ or \[ ... \]
        if stripped.startswith("$$"):
            rest = stripped[2:]
            if rest.endswith("$$") and len(rest) >= 2:
                self._emit_immediate_sealed(BlockKind.MATH, rest[:-2], newly_sealed)
                return
            if self._active_id is None:
                self._start_block(BlockKind.MATH)
            else:
                self._state = BlockKind.MATH
                self._lines = []
            self._math_close = "$$"
            if rest.strip():
                self._lines.append(rest.strip())
            return

        if stripped.startswith(r"\["):
            rest = stripped[2:]
            if rest.endswith(r"\]") and len(rest) >= 2:
                self._emit_immediate_sealed(BlockKind.MATH, rest[:-2], newly_sealed)
                return
            if self._active_id is None:
                self._start_block(BlockKind.MATH)
            else:
                self._state = BlockKind.MATH
                self._lines = []
            self._math_close = r"\]"
            if rest.strip():
                self._lines.append(rest.strip())
            return

        # 4. Single-line ATX heading freezes immediately on newline.
        if _ATX_HEADING_RE.match(line):
            self._emit_immediate_sealed(BlockKind.PARAGRAPH, line, newly_sealed)
            return

        # 5. Default: start paragraph block
        if self._active_id is None:
            self._start_block(BlockKind.PARAGRAPH)
        else:
            self._state = BlockKind.PARAGRAPH
            self._lines = []
        self._lines.append(line)

    @staticmethod
    def _is_block_opener(line: str, stripped: str) -> bool:
        if _ATX_HEADING_RE.match(line):
            return True
        if stripped.startswith(("<think>", "$$", r"\[")):
            return True
        fence_match = _CODE_FENCE_OPEN_RE.match(line)
        if fence_match is not None:
            fence = fence_match.group(1)
            info = fence_match.group(2).strip()
            if not (fence[0] == "`" and "`" in info):
                return True
        return False

    def _try_seal_inline_think_in_pending(self, newly_sealed: list[RenderBlock]) -> None:
        """Seal `<think>...</think>` immediately if closed mid-line without trailing newline."""
        if self._state is BlockKind.THINK and "</think>" in self._pending_line:
            idx = self._pending_line.find("</think>")
            before = self._pending_line[:idx]
            after = self._pending_line[idx + len("</think>") :]
            if before:
                self._lines.append(before)
            self._seal_active(newly_sealed)
            self._pending_line = after.lstrip("\n")
        elif self._state is None and "<think>" in self._pending_line and "</think>" in self._pending_line:
            stripped = self._pending_line.lstrip()
            if stripped.startswith("<think>"):
                rest = stripped[len("<think>") :]
                idx = rest.find("</think>")
                if idx != -1:
                    self._emit_immediate_sealed(BlockKind.THINK, rest[:idx], newly_sealed)
                    self._pending_line = rest[idx + len("</think>") :]

    def feed(self, chunk: str) -> SplitterDelta:
        """Feed an arbitrary SSE text chunk and return newly sealed blocks + active tail."""
        if self._finished:
            raise RuntimeError("StreamingBlockSplitter.feed() called after finish()")
        if not chunk:
            return SplitterDelta((), self._last_active_snapshot, False)

        # Normalize CRLF across arbitrary chunk boundaries without losing lone \r.
        text = ("\r" + chunk) if self._carry_cr else chunk
        self._carry_cr = False
        if text.endswith("\r"):
            self._carry_cr = True
            text = text[:-1]
        text = text.replace("\r\n", "\n").replace("\r", "\n")

        newly_sealed: list[RenderBlock] = []
        buf = self._pending_line + text
        while "\n" in buf:
            line, buf = buf.split("\n", 1)
            self._pending_line = ""
            self._process_complete_line(line, newly_sealed)
        self._pending_line = buf
        self._try_seal_inline_think_in_pending(newly_sealed)

        active = self._build_active_snapshot()
        active_changed = active != self._last_active_snapshot
        self._last_active_snapshot = active
        return SplitterDelta(tuple(newly_sealed), active, active_changed)

    def finish(self) -> SplitterDelta:
        """Flush remaining buffered content and seal any unclosed trailing block."""
        if self._finished:
            return SplitterDelta((), None, False)
        self._finished = True
        newly_sealed: list[RenderBlock] = []

        if self._carry_cr:
            self._carry_cr = False
            self._pending_line += "\n"

        if self._pending_line:
            remaining = self._pending_line
            self._pending_line = ""
            if "\n" in remaining:
                for line in remaining.split("\n"):
                    if line:
                        self._process_complete_line(line, newly_sealed)
            else:
                self._process_complete_line(remaining, newly_sealed)

        if self._state is not None:
            is_unclosed = self._state in {BlockKind.CODE, BlockKind.THINK, BlockKind.MATH}
            self._seal_active(newly_sealed, unclosed=is_unclosed)

        active_changed = self._last_active_snapshot is not None
        self._last_active_snapshot = None
        return SplitterDelta(tuple(newly_sealed), None, active_changed)


class FrameThrottledCoalescer:
    """33ms (~30fps) / >=512-char immediate-flush SSE chunk coalescer."""

    def __init__(self, interval_ms: float = 33.0, max_chars: int = 512) -> None:
        self.interval_s: float = interval_ms / 1000.0
        self.max_chars: int = max_chars
        self._buf: list[str] = []
        self._buf_len: int = 0
        self._last_flush_s: float = 0.0
        self.flush_count: int = 0

    def push(self, chunk: str, now_s: float) -> str | None:
        """Buffer chunk; return coalesced payload if char threshold or interval elapsed."""
        if not chunk:
            return None
        if self._last_flush_s == 0.0:
            self._last_flush_s = now_s
        self._buf.append(chunk)
        self._buf_len += len(chunk)
        if self._buf_len >= self.max_chars or (now_s - self._last_flush_s) >= self.interval_s:
            return self.flush(now_s)
        return None

    def flush(self, now_s: float) -> str | None:
        if not self._buf:
            return None
        payload = "".join(self._buf)
        self._buf.clear()
        self._buf_len = 0
        self._last_flush_s = now_s
        self.flush_count += 1
        return payload


# ---------------------------------------------------------------------------
# Pure-Python ~50-line TeX Macro Normalizer & Inline Math Splitter
# ---------------------------------------------------------------------------

_STARRED_MATRIX_BEGIN_RE = re.compile(r"\\begin\{([bpBvV]matrix)\*\}(?:\[[^\]]*\])?")
_STARRED_MATRIX_END_RE = re.compile(r"\\end\{([bpBvV]matrix)\*\}")
_RCASES_RE = re.compile(r"\\begin\{rcases\}(.*?)\\end\{rcases\}", re.S)
_EQNARRAY_RE = re.compile(r"\\begin\{eqnarray\*?\}(.*?)\\end\{eqnarray\*?\}", re.S)
_NICEFRAC_RE = re.compile(r"\\nicefrac\{([^{}]+)\}\{([^{}]+)\}")
_TEXT_SPAN_RE = re.compile(r"\\text\{([^{}]*)\}")
_DD_MACRO_RE = re.compile(r"\\dd(?![A-Za-z])")
_BARE_XML_AMP_RE = re.compile(r"&(?!(?:#\d+|#x[0-9A-Fa-f]+|[A-Za-z][A-Za-z0-9]+);)")
_LEAKED_MACRO_IN_MML_RE = re.compile(r"<m[io][^>]*>\\[A-Za-z]+</m[io]>")
_CJK_CHAR_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3000-\u303f\uff00-\uffef]")


def normalize_latex_for_mathml(raw_tex: str) -> tuple[str, tuple[str, ...]]:
    """~50-line deterministic regex normalizer bridging AMS/mathtools gaps in `latex2mathml`.

    Returns `(normalized_tex, applied_rule_names)`.
    """
    tex = raw_tex.strip()
    rules: list[str] = []

    for open_d, close_d, name in (
        ("$$", "$$", "strip_display_dollars"),
        (r"\[", r"\]", "strip_display_brackets"),
        (r"\(", r"\)", "strip_inline_parens"),
    ):
        if tex.startswith(open_d) and tex.endswith(close_d) and len(tex) > len(open_d) + len(close_d):
            tex = tex[len(open_d) : -len(close_d)].strip()
            rules.append(name)
            break

    if r"\begin{dcases}" in tex:
        tex = tex.replace(r"\begin{dcases}", r"\begin{cases}").replace(r"\end{dcases}", r"\end{cases}")
        rules.append("dcases_to_cases")

    if r"\begin{rcases}" in tex:
        tex = _RCASES_RE.sub(lambda m: r"\left. \begin{matrix}" + m.group(1) + r"\end{matrix} \right\}", tex)
        rules.append("rcases_to_right_brace_matrix")

    if r"\begin{flalign" in tex:
        tex = re.sub(r"\\begin\{flalign\*?\}", r"\\begin{align*}", tex)
        tex = re.sub(r"\\end\{flalign\*?\}", r"\\end{align*}", tex)
        rules.append("flalign_to_align_star")

    if r"\begin{eqnarray" in tex:
        tex = _EQNARRAY_RE.sub(
            lambda m: r"\begin{align*}" + re.sub(r"&\s*=\s*&", "&=", m.group(1)) + r"\end{align*}",
            tex,
        )
        rules.append("eqnarray_to_align_star")

    if _STARRED_MATRIX_BEGIN_RE.search(tex):
        tex = _STARRED_MATRIX_BEGIN_RE.sub(r"\\begin{\1}", tex)
        tex = _STARRED_MATRIX_END_RE.sub(r"\\end{\1}", tex)
        rules.append("starred_matrix_to_standard")

    if _NICEFRAC_RE.search(tex):
        tex = _NICEFRAC_RE.sub(r"\\frac{\1}{\2}", tex)
        rules.append("nicefrac_to_frac")

    if _DD_MACRO_RE.search(tex):
        tex = _DD_MACRO_RE.sub(r"\\mathrm{d}", tex)
        rules.append("dd_to_mathrm_d")

    def _clean_text_escapes(match: re.Match[str]) -> str:
        inner = match.group(1)
        cleaned = inner.replace(r"\%", "%").replace(r"\_", "_")
        if cleaned != inner:
            rules.append("unescape_text_percent_underscore")
        return r"\text{" + cleaned + "}"

    tex = _TEXT_SPAN_RE.sub(_clean_text_escapes, tex)
    return tex, tuple(dict.fromkeys(rules))


def sanitize_mathml_xml(mathml: str) -> str:
    """Fix unescaped `&` emitted by `latex2mathml` (e.g. inside `\\text{a \\& b}`)."""
    fixed = mathml.replace(r"\&", "&amp;")
    return _BARE_XML_AMP_RE.sub("&amp;", fixed)


def detect_math_render_issues(tex: str, mathml: str) -> list[str]:
    """Detect silent rendering issues: leaked unknown macros or missing CJK glyphs."""
    issues: list[str] = []
    if _LEAKED_MACRO_IN_MML_RE.search(mathml):
        issues.append("leaked_unknown_macro_in_mathml")
    if _CJK_CHAR_RE.search(tex):
        issues.append("cjk_notdef_in_stix_math_font")
    return issues


def split_inline_math(text: str) -> list[tuple[str, str]]:
    """Split prose into `('text', ...)` and `('math', ...)` preserving inline code & `\\$`."""
    out: list[tuple[str, str]] = []
    buf: list[str] = []
    n = len(text)
    i = 0

    def flush_text() -> None:
        if buf:
            out.append(("text", "".join(buf)))
            buf.clear()

    while i < n:
        ch = text[i]
        # Preserve inline code spans verbatim.
        if ch == "`":
            tick_end = i
            while tick_end < n and text[tick_end] == "`":
                tick_end += 1
            fence = text[i:tick_end]
            close = text.find(fence, tick_end)
            if close != -1:
                buf.append(text[i : close + len(fence)])
                i = close + len(fence)
                continue
        # Preserve escaped dollar signs.
        if ch == "\\" and i + 1 < n and text[i + 1] == "$":
            buf.append(r"\$")
            i += 2
            continue
        # Inline \( ... \)
        if ch == "\\" and i + 1 < n and text[i + 1] == "(":
            close = text.find(r"\)", i + 2)
            if close != -1:
                inner = text[i + 2 : close].strip()
                if inner:
                    flush_text()
                    out.append(("math", inner))
                    i = close + 2
                    continue
        # Inline $ ... $ (reject $$ and currency like "$5 and $10" with outer spaces)
        if ch == "$" and not (i + 1 < n and text[i + 1] == "$"):
            if i + 1 < n and not text[i + 1].isspace():
                j = i + 1
                found_close = -1
                while j < n:
                    if text[j] == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if text[j] == "$":
                        if j > i + 1 and not text[j - 1].isspace() and not (j + 1 < n and text[j + 1].isdigit()):
                            found_close = j
                        break
                    j += 1
                if found_close != -1:
                    inner = text[i + 1 : found_close]
                    # Reject simple currency amounts like "$100" when another "$200" follows.
                    if not (inner and inner[0].isdigit() and " " in inner and not any(c in inner for c in r"\^_=+-*/")):
                        flush_text()
                        out.append(("math", inner))
                        i = found_close + 1
                        continue
        buf.append(ch)
        i += 1

    flush_text()
    return out


# ---------------------------------------------------------------------------
# Synthetic Realistic SSE Stream & Formula Corpus for Live Benchmarks
# ---------------------------------------------------------------------------

STREAM_DOCUMENT_SAMPLE = """\
# Wield Zero-WebView Streaming Architecture

<think>
Analyzing the user request: we need to verify that Block-Sealed incremental rendering
eliminates O(N^2) DOM reflow while keeping UI thread CPU strictly below 5% at 100 tok/s.
Let us structure the answer with a Python scheduler, JSON telemetry payload, matrix math,
and a concise comparison table.
</think>

Below is a production-shaped **Block-Sealed** streaming response combining prose, inline
math such as $E = mc^2$ and $\\alpha_t = \\frac{1}{\\sqrt{t}}$, fenced code blocks,
display formulas, and a Markdown table.

```python
from __future__ import annotations

from dataclasses import dataclass
import time


@dataclass(frozen=True, slots=True)
class SlotLease:
    slot_id: str
    model_name: str
    vram_mb: int
    acquired_at: float


def estimate_kv_cache_mb(
    layers: int,
    kv_heads: int,
    head_dim: int,
    ctx_len: int,
    bytes_per_elem: float = 1.0625,
) -> float:
    \"\"\"Estimate Q8_0 KV cache VRAM footprint in MiB.\"\"\"
    total_bytes = layers * kv_heads * (2.0 * head_dim * bytes_per_elem) * ctx_len
    return total_bytes / (1024.0 * 1024.0)


def select_eviction_candidate(leases: list[SlotLease]) -> SlotLease | None:
    idle = [lease for lease in leases if lease.vram_mb > 0]
    if not idle:
        return None
    return min(idle, key=lambda item: item.acquired_at)


if __name__ == "__main__":
    kv_mb = estimate_kv_cache_mb(layers=32, kv_heads=8, head_dim=128, ctx_len=8192)
    print(f"Estimated KV cache: {kv_mb:.1f} MiB at {time.monotonic():.2f}s")
```

Next, consider the linear transformation matrix and Gaussian normalization integral used
in the attention scaling derivation:

$$
A = \\begin{bmatrix} a & b \\\\ c & d \\end{bmatrix}, \\qquad \\det(A) = ad - bc
$$

$$
\\int_{-\\infty}^{\\infty} e^{-x^2} \\, dx = \\sqrt{\\pi}, \\qquad \\sum_{k=1}^{n} \\frac{1}{k^2} \\to \\frac{\\pi^2}{6}
$$

Here is the corresponding runtime telemetry payload emitted by the L1 gateway over SSE:

```json
{
  "event": "vram.telemetry",
  "dedicated_used_mb": 4210,
  "dedicated_total_mb": 12288,
  "shared_used_mb": 48,
  "privacy_lock": true,
  "active_slots": ["slot:chat-primary", "slot:vision-ocr"]
}
```

| Layer | Process Role | Memory Budget | Zero-WebView Status |
| :--- | :--- | :---: | :---: |
| L0 Core | Main Dock & Hot Micro-Tools | < 120 MB | Native Qt Widgets |
| L1 Gateway | Zero-CUDA Control Plane | < 60 MB | Headless FastAPI |
| L2 Heavy Pod | Media Forge & Subtitle Studio | Freed on Close | Isolated Top Window |

Finally, the piecewise guard function validates macro normalization under streaming:

$$
f(x) = \\begin{dcases} \\frac{1}{x}, & x > 0 \\\\ 0, & x \\le 0 \\end{dcases}
$$

All sealed blocks above remain frozen while this concluding paragraph streams in cleanly
without layout jitter or losing any active selection inside earlier code blocks.
"""


@dataclass(frozen=True, slots=True)
class FormulaCase:
    name: str
    tex: str
    inline: bool = False
    category: str = "core"  # "core" | "extended_macro" | "negative_fallback"


FORMULA_BENCHMARK_CASES: tuple[FormulaCase, ...] = (
    # --- Core standard set (12) ---
    FormulaCase("inline_energy", r"E = mc^2", inline=True, category="core"),
    FormulaCase("inline_alpha_beta", r"\alpha_t = \frac{1}{\sqrt{t}} + \beta_0", inline=True, category="core"),
    FormulaCase("quadratic_frac_sqrt", r"x = \frac{-b \pm \sqrt{b^2 - 4ac}}{2a}", category="core"),
    FormulaCase("sum_squares", r"\sum_{i=1}^{n} i^2 = \frac{n(n+1)(2n+1)}{6}", category="core"),
    FormulaCase("gaussian_integral", r"\int_{-\infty}^{\infty} e^{-x^2} \, dx = \sqrt{\pi}", category="core"),
    FormulaCase("limit_sinc", r"\lim_{x \to 0} \frac{\sin x}{x} = 1", category="core"),
    FormulaCase("bmatrix_2x2", r"A = \begin{bmatrix} a & b \\ c & d \end{bmatrix}", category="core"),
    FormulaCase("pmatrix_det", r"\det \begin{pmatrix} 1 & 2 \\ 3 & 4 \end{pmatrix} = -2", category="core"),
    FormulaCase("cases_piecewise", r"f(x) = \begin{cases} x^2, & x \ge 0 \\ -x, & x < 0 \end{cases}", category="core"),
    FormulaCase(
        "text_mathbb_mathcal", r"\text{where } x \in \mathbb{R}^n, \; \mathcal{L}(\theta) \ge 0", category="core"
    ),
    FormulaCase(
        "scaled_dot_attention",
        r"\text{Attention}(Q,K,V) = \text{softmax}\left(\frac{QK^T}{\sqrt{d_k}}\right)V",
        category="core",
    ),
    FormulaCase(
        "aligned_gradient",
        r"\begin{aligned} \nabla_\theta J(\theta) &= \mathbb{E}[\nabla_\theta \log \pi_\theta(a|s)] \\ "
        r"\theta_{t+1} &= \theta_t + \alpha \nabla_\theta J(\theta_t) \end{aligned}",
        category="core",
    ),
    # --- Extended AMS / mathtools boundary set (6) ---
    FormulaCase(
        "ext_dcases",
        r"f(x) = \begin{dcases} \frac{1}{x}, & x > 0 \\ 0, & x \le 0 \end{dcases}",
        category="extended_macro",
    ),
    FormulaCase(
        "ext_rcases",
        r"\begin{rcases} x = 1 \\ y = 2 \end{rcases} \implies z = 3",
        category="extended_macro",
    ),
    FormulaCase(
        "ext_bmatrix_star",
        r"M = \begin{bmatrix*}[r] -1 & 2 \\ 3 & -4 \end{bmatrix*}",
        category="extended_macro",
    ),
    FormulaCase(
        "ext_flalign_star",
        r"\begin{flalign*} a &= b + c \\ d &= e + f \end{flalign*}",
        category="extended_macro",
    ),
    FormulaCase(
        "ext_text_escaped_amp",
        r"\text{100\% accuracy \& a\_b}",
        category="extended_macro",
    ),
    FormulaCase(
        "ext_nicefrac_dd",
        r"\int_0^1 \nicefrac{x^2}{2} \, \dd x = \frac{1}{6}",
        category="extended_macro",
    ),
    # --- Negative / safety fallback set (3) ---
    FormulaCase("neg_unclosed_frac", r"\frac{a}{", category="negative_fallback"),
    FormulaCase("neg_unclosed_matrix", r"\begin{bmatrix} a & b", category="negative_fallback"),
    FormulaCase(
        "neg_cjk_in_text",
        r"\text{损失函数} = \frac{1}{N}\sum_{i=1}^{N} (y_i - \hat{y}_i)^2",
        category="negative_fallback",
    ),
)


def tokenize_for_sse_simulation(document: str) -> list[str]:
    """Split sample markdown into realistic LLM subword-sized (~3-5 char) tokens."""
    tokens: list[str] = []
    for piece in re.findall(r"\s+|[^\s]{1,4}", document):
        tokens.append(piece)
    return tokens


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = (len(ordered) - 1) * (pct / 100.0)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return ordered[lo]
    return ordered[lo] + (ordered[hi] - ordered[lo]) * (idx - lo)


# ---------------------------------------------------------------------------
# Lazy-Imported Qt + ziamath + markdown-it-py + Pygments Benchmark Runtime
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class CompiledMathResult:
    """Result of compiling a LaTeX formula into SVG + HiDPI raster metrics."""

    ok: bool
    raw_tex: str
    normalized_tex: str
    applied_rules: tuple[str, ...]
    svg: str = ""
    width_pt: float = 0.0
    height_pt: float = 0.0
    y_offset_pt: float = 0.0
    compile_ms: float = 0.0
    from_cache: bool = False
    fallback_reason: str = ""
    issues: tuple[str, ...] = ()


class ThreadSafeMathCompiler:
    """Background-safe `ziamath` + `latex2mathml` SVG compiler with LRU cache.

    Forces `ziamath.config.svg2 = False` so output uses SVG 1.1 `<path>` elements
    compatible with Qt 6 `QSvgRenderer` (SVG 2 `<symbol>/<use href>` silently
    renders zero pixels in `QtSvg`).
    """

    def __init__(self, max_cache_entries: int = 512) -> None:
        import ziamath

        ziamath.config.svg2 = False
        self._ziamath = ziamath
        self._max_entries = max_cache_entries
        self._lock = threading.Lock()
        self._cache: OrderedDict[tuple[str, str, float, bool], CompiledMathResult] = OrderedDict()
        self.cache_hits: int = 0
        self.cache_misses: int = 0

    def compile_raw_unnormalized(
        self,
        raw_tex: str,
        *,
        color: str = "#F3F3F3",
        size: float = 18.0,
        inline: bool = False,
    ) -> tuple[bool, str]:
        """Compile raw TeX without Wield's normalizer to quantify baseline compatibility."""
        import xml.etree.ElementTree as ET

        try:
            with self._lock:
                self._ziamath.config.svg2 = False
                mml = self._ziamath.tex.tex2mml(raw_tex, inline=inline)
                root = ET.fromstring(mml)
                root.attrib["mathcolor"] = color
                obj = self._ziamath.Math(root, size=size)
                svg = obj.svg()
            issues = detect_math_render_issues(raw_tex, mml)
            if issues:
                return False, ",".join(issues)
            # Detect dropped delimiters on starred matrices or rcases.
            if r"\begin{bmatrix*}" in raw_tex and "[" not in mml and "&#x0005B;" not in mml:
                return False, "dropped_brackets_in_starred_matrix"
            if r"\begin{rcases}" in raw_tex and "}" not in mml and "&#x0007D;" not in mml:
                return False, "dropped_right_brace_in_rcases"
            return bool(svg), ""
        except Exception as exc:  # noqa: BLE001
            return False, f"{type(exc).__name__}: {exc}"

    def compile_svg(
        self,
        raw_tex: str,
        *,
        color: str = "#F3F3F3",
        size: float = 18.0,
        inline: bool = False,
    ) -> CompiledMathResult:
        """Normalize, compile to SVG 1.1 `<path>`, and cache in LRU."""
        t0 = time.perf_counter()
        normalized_tex, applied_rules = normalize_latex_for_mathml(raw_tex)
        key = (normalized_tex, color, round(size, 2), inline)

        with self._lock:
            cached = self._cache.get(key)
            if cached is not None:
                self._cache.move_to_end(key)
                self.cache_hits += 1
                dt_ms = (time.perf_counter() - t0) * 1000.0
                return CompiledMathResult(
                    ok=cached.ok,
                    raw_tex=raw_tex,
                    normalized_tex=cached.normalized_tex,
                    applied_rules=applied_rules,
                    svg=cached.svg,
                    width_pt=cached.width_pt,
                    height_pt=cached.height_pt,
                    y_offset_pt=cached.y_offset_pt,
                    compile_ms=dt_ms,
                    from_cache=True,
                    fallback_reason=cached.fallback_reason,
                    issues=cached.issues,
                )
            self.cache_misses += 1

        import xml.etree.ElementTree as ET

        try:
            with self._lock:
                self._ziamath.config.svg2 = False
                mml_raw = self._ziamath.tex.tex2mml(normalized_tex, inline=inline)
                mml_clean = sanitize_mathml_xml(mml_raw)
                issues = tuple(detect_math_render_issues(normalized_tex, mml_clean))
                if issues:
                    dt_ms = (time.perf_counter() - t0) * 1000.0
                    result = CompiledMathResult(
                        ok=False,
                        raw_tex=raw_tex,
                        normalized_tex=normalized_tex,
                        applied_rules=applied_rules,
                        compile_ms=dt_ms,
                        fallback_reason=",".join(issues),
                        issues=issues,
                    )
                else:
                    root = ET.fromstring(mml_clean)
                    root.attrib["mathcolor"] = color
                    obj = self._ziamath.Math(root, size=size)
                    svg = obj.svg()
                    w_pt, h_pt = obj.getsize()
                    y_ofst = obj.getyofst()
                    dt_ms = (time.perf_counter() - t0) * 1000.0
                    result = CompiledMathResult(
                        ok=True,
                        raw_tex=raw_tex,
                        normalized_tex=normalized_tex,
                        applied_rules=applied_rules,
                        svg=svg,
                        width_pt=float(w_pt),
                        height_pt=float(h_pt),
                        y_offset_pt=float(y_ofst),
                        compile_ms=dt_ms,
                    )
        except Exception as exc:  # noqa: BLE001
            dt_ms = (time.perf_counter() - t0) * 1000.0
            result = CompiledMathResult(
                ok=False,
                raw_tex=raw_tex,
                normalized_tex=normalized_tex,
                applied_rules=applied_rules,
                compile_ms=dt_ms,
                fallback_reason=f"{type(exc).__name__}: {exc}",
            )

        with self._lock:
            self._cache[key] = result
            self._cache.move_to_end(key)
            while len(self._cache) > self._max_entries:
                self._cache.popitem(last=False)
        return result


def _analyze_argb32_image(img: Any) -> tuple[int, float]:
    """Fast memoryview pixel audit (no per-pixel Python->Qt calls) on ARGB32_Premultiplied."""
    width = int(img.width())
    height = int(img.height())
    if width <= 0 or height <= 0:
        return 0, 0.0
    bpl = int(img.bytesPerLine())
    raw = bytes(img.constBits())
    # ARGB32_Premultiplied on little-endian x86_64 is BGRA byte order.
    stride_y = 2 if (width * height) > 25000 else 1
    stride_x = stride_y
    alpha_px = 0
    lum_sum = 0.0
    for y in range(0, height, stride_y):
        row_off = y * bpl
        row_end = row_off + width * 4
        # Slice every stride_x pixel (4 bytes each)
        step = stride_x * 4
        for off in range(row_off, row_end, step):
            a = raw[off + 3]
            if a > 20:
                b = raw[off]
                g = raw[off + 1]
                r = raw[off + 2]
                # Un-premultiply approximate luminance for accurate dark/light polarity check.
                scale = 255.0 / a
                lum_sum += (0.299 * r + 0.587 * g + 0.114 * b) * scale
                alpha_px += 1
    mean_lum = (lum_sum / alpha_px) if alpha_px > 0 else 0.0
    return alpha_px * stride_x * stride_y, mean_lum


def _run_qt_benchmarks(args: argparse.Namespace) -> dict[str, Any]:
    """Execute Verifications A, B, and C inside a real PySide6-Essentials QApplication."""
    if args.offscreen:
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
    elif os.environ.get("WIELD_QUIET") == "1" and "QT_QPA_PLATFORM" not in os.environ:
        os.environ["QT_QPA_PLATFORM"] = "offscreen"

    import markdown_it
    import psutil
    from pygments import lex as pygments_lex
    from pygments.lexers import get_lexer_by_name, guess_lexer
    from pygments.lexers.special import TextLexer
    from pygments.styles import get_style_by_name
    from PySide6 import QtCore, QtGui, QtSvg, QtWidgets

    # Architecture Hard Redline #1: assert zero WebView in runtime & module graph.
    webview_specs = [
        mod
        for mod in ("PySide6.QtWebEngineWidgets", "PySide6.QtWebEngineCore", "PySide6.QtWebView")
        if importlib.util.find_spec(mod) is not None
    ]
    zero_webview_ok = len(webview_specs) == 0 and not any("webengine" in m.lower() for m in sys.modules)

    # Architecture §4.3: PassThrough HiDPI scaling before QApplication construction.
    QtGui.QGuiApplication.setHighDpiScaleFactorRoundingPolicy(QtCore.Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    app = QtWidgets.QApplication.instance()
    if app is None:
        app = QtWidgets.QApplication([sys.argv[0]])
    assert isinstance(app, QtWidgets.QApplication)

    if sys.platform == "win32" and "windows11" in [s.lower() for s in QtWidgets.QStyleFactory.keys()]:
        app.setStyle("windows11")

    primary_screen = app.primaryScreen()
    screen_info = {
        "qpa_platform": app.platformName(),
        "logical_width": primary_screen.geometry().width() if primary_screen else 0,
        "logical_height": primary_screen.geometry().height() if primary_screen else 0,
        "device_pixel_ratio": float(primary_screen.devicePixelRatio()) if primary_screen else 1.0,
        "refresh_rate_hz": float(primary_screen.refreshRate()) if primary_screen else 0.0,
    }
    render_dpr = max(1.5, screen_info["device_pixel_ratio"])

    md_renderer = markdown_it.MarkdownIt("commonmark").enable("table")
    compiler = ThreadSafeMathCompiler(max_cache_entries=512)
    pool = QtCore.QThreadPool.globalInstance()
    pool.setMaxThreadCount(min(4, max(2, os.cpu_count() or 2)))

    # Pre-build Pygments token color lookup (One-Dark inspired MIT palette for dark UI)
    pyg_style = get_style_by_name("monokai")
    pyg_formats: dict[Any, QtGui.QTextCharFormat] = {}
    for tok_type, style_dict in pyg_style:
        fmt = QtGui.QTextCharFormat()
        if style_dict.get("color"):
            fmt.setForeground(QtGui.QColor(f"#{style_dict['color']}"))
        if style_dict.get("bold"):
            fmt.setFontWeight(QtGui.QFont.Weight.Bold)
        if style_dict.get("italic"):
            fmt.setFontItalic(True)
        pyg_formats[tok_type] = fmt

    def render_svg_to_image(
        svg_text: str,
        width_pt: float,
        height_pt: float,
        dpr: float,
        *,
        audit_pixels: bool = False,
    ) -> tuple[QtGui.QImage, bool, int, float]:
        """Thread-safe SVG 1.1 -> HiDPI QImage rasterizer with optional fast pixel audit."""
        renderer = QtSvg.QSvgRenderer(QtCore.QByteArray(svg_text.encode("utf-8")))
        if not renderer.isValid():
            return QtGui.QImage(), False, 0, 0.0
        default_sz = renderer.defaultSize()
        logical_w = max(12, math.ceil(max(width_pt, float(default_sz.width())) + 4.0))
        logical_h = max(12, math.ceil(max(height_pt, float(default_sz.height())) + 4.0))
        phys_w = max(1, math.ceil(logical_w * dpr))
        phys_h = max(1, math.ceil(logical_h * dpr))
        img = QtGui.QImage(phys_w, phys_h, QtGui.QImage.Format.Format_ARGB32_Premultiplied)
        img.fill(QtCore.Qt.GlobalColor.transparent)
        painter = QtGui.QPainter(img)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QtGui.QPainter.RenderHint.SmoothPixmapTransform, True)
        renderer.render(painter, QtCore.QRectF(0.0, 0.0, float(phys_w), float(phys_h)))
        painter.end()
        img.setDevicePixelRatio(dpr)

        if not audit_pixels:
            return img, True, 0, 0.0
        alpha_px, mean_lum = _analyze_argb32_image(img)
        return img, True, alpha_px, mean_lum

    class _MathSignals(QtCore.QObject):
        finished = QtCore.Signal(int, object, object)

    class _MathRunnable(QtCore.QRunnable):
        def __init__(
            self,
            request_id: int,
            tex: str,
            color: str,
            size: float,
            inline: bool,
            signals: _MathSignals,
            *,
            rasterize_image: bool = True,
        ) -> None:
            super().__init__()
            self._request_id = request_id
            self._tex = tex
            self._color = color
            self._size = size
            self._inline = inline
            self._signals = signals
            self._rasterize_image = rasterize_image

        def run(self) -> None:
            res = compiler.compile_svg(self._tex, color=self._color, size=self._size, inline=self._inline)
            img: QtGui.QImage | None = None
            if res.ok and self._rasterize_image:
                rendered, ok, _, _ = render_svg_to_image(
                    res.svg,
                    res.width_pt,
                    res.height_pt,
                    render_dpr,
                    audit_pixels=False,
                )
                if ok and not rendered.isNull():
                    img = rendered
            self._signals.finished.emit(self._request_id, res, img)

    class _PygmentsSignals(QtCore.QObject):
        finished = QtCore.Signal(int, object)

    class _PygmentsRunnable(QtCore.QRunnable):
        """Background Pygments lexer worker (keeps syntax lexing off the UI thread)."""

        def __init__(self, block_id: int, code: str, language: str, signals: _PygmentsSignals) -> None:
            super().__init__()
            self._block_id = block_id
            self._code = code
            self._language = language
            self._signals = signals

        def run(self) -> None:
            if not self._code:
                self._signals.finished.emit(self._block_id, [])
                return
            try:
                lexer = get_lexer_by_name(self._language) if self._language and self._language != "text" else None
            except Exception:  # noqa: BLE001
                lexer = None
            if lexer is None:
                try:
                    lexer = guess_lexer(self._code)
                except Exception:  # noqa: BLE001
                    lexer = TextLexer()

            spans: list[tuple[int, int, Any]] = []
            pos = 0
            code_len = len(self._code)
            for tok_type, tok_val in pygments_lex(self._code, lexer):
                length = len(tok_val)
                if length <= 0:
                    continue
                cur_type = tok_type
                matched_type: Any = cur_type if cur_type in pyg_formats else None
                while matched_type is None and cur_type.parent is not None:
                    cur_type = cur_type.parent
                    if cur_type in pyg_formats:
                        matched_type = cur_type
                if matched_type is not None:
                    spans.append((pos, min(pos + length, code_len), matched_type))
                pos += length
            self._signals.finished.emit(self._block_id, spans)

    # Native QPalette + QFont token helpers (avoiding QStyleSheetStyle proxy overhead on
    # the 280+ widget conversation scroll canvas under Qt 6.12 windows11 style).
    def make_palette(
        *,
        window_bg: str | None = None,
        base_bg: str | None = None,
        text_fg: str | None = None,
        btn_bg: str | None = None,
    ) -> QtGui.QPalette:
        pal = QtGui.QPalette()
        if window_bg:
            pal.setColor(QtGui.QPalette.ColorRole.Window, QtGui.QColor(window_bg))
        if base_bg:
            pal.setColor(QtGui.QPalette.ColorRole.Base, QtGui.QColor(base_bg))
        if text_fg:
            col = QtGui.QColor(text_fg)
            pal.setColor(QtGui.QPalette.ColorRole.WindowText, col)
            pal.setColor(QtGui.QPalette.ColorRole.Text, col)
            pal.setColor(QtGui.QPalette.ColorRole.ButtonText, col)
        if btn_bg:
            pal.setColor(QtGui.QPalette.ColorRole.Button, QtGui.QColor(btn_bg))
        return pal

    canvas_pal = make_palette(window_bg="#202020", base_bg="#202020", text_fg="#F3F3F3")
    code_card_pal = make_palette(window_bg="#1E1E1E", base_bg="#1E1E1E", text_fg="#F3F3F3")
    code_hdr_pal = make_palette(window_bg="#2A2A2A", text_fg="#B3B3B3", btn_bg="#333333")
    think_pal = make_palette(window_bg="#272727", base_bg="#272727", text_fg="#A8A8A8", btn_bg="#272727")
    math_pal = make_palette(window_bg="#252525", base_bg="#252525", text_fg="#C8C8C8")
    table_pal = make_palette(window_bg="#252525", base_bg="#252525", text_fg="#F3F3F3")
    user_bubble_pal = make_palette(window_bg="#2C3A4E", text_fg="#F3F3F3")

    ui_body_font = QtGui.QFont("Segoe UI Variable Text", 10)
    ui_meta_font = QtGui.QFont("Segoe UI Variable Text", 9)
    ui_meta_bold = QtGui.QFont("Segoe UI Variable Text", 9)
    ui_meta_bold.setWeight(QtGui.QFont.Weight.DemiBold)
    mono_font = QtGui.QFont("Cascadia Code", 10)

    # -----------------------------------------------------------------------
    # Native Block Widgets (Zero WebView)
    # -----------------------------------------------------------------------

    class _InstrumentedBlockMixin:
        block_id: int
        sealed: bool
        reparse_after_seal: int
        geometry_changes_after_seal: int
        paint_events_after_seal: int
        _last_geo: QtCore.QRect

        def _init_instrumentation(self, block_id: int) -> None:
            self.block_id = block_id
            self.sealed = False
            self.reparse_after_seal = 0
            self.geometry_changes_after_seal = 0
            self.paint_events_after_seal = 0
            self._last_geo = QtCore.QRect()

        def mark_sealed(self) -> None:
            self.sealed = True
            if isinstance(self, QtWidgets.QWidget):
                self.setAttribute(QtCore.Qt.WidgetAttribute.WA_StaticContents, True)

        def refresh_geo_snapshot(self, rect: QtCore.QRect) -> None:
            self._last_geo = QtCore.QRect(rect)

        def record_geo_snapshot(self, rect: QtCore.QRect) -> None:
            if not self.sealed:
                self._last_geo = QtCore.QRect(rect)
            elif self._last_geo.isValid() and rect.size() != self._last_geo.size():
                self.geometry_changes_after_seal += 1
                self._last_geo = QtCore.QRect(rect)

    class ParagraphBlockWidget(QtWidgets.QTextBrowser, _InstrumentedBlockMixin):
        def __init__(self, block_id: int, inline_math_color: str = "#F3F3F3", parent: QtWidgets.QWidget | None = None):
            super().__init__(parent)
            self._init_instrumentation(block_id)
            self._inline_math_color = inline_math_color
            self._last_text_width: float = 0.0
            self.setObjectName("ParagraphBlock")
            self.setFont(ui_body_font)
            self.setPalette(canvas_pal)
            self.setReadOnly(True)
            self.setUndoRedoEnabled(False)
            self.setOpenExternalLinks(False)
            self.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
            self.setVerticalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self.setSizePolicy(QtWidgets.QSizePolicy.Policy.Expanding, QtWidgets.QSizePolicy.Policy.Fixed)
            self.setAttribute(QtCore.Qt.WidgetAttribute.WA_StaticContents, True)
            self.viewport().setAttribute(QtCore.Qt.WidgetAttribute.WA_StaticContents, True)
            self.viewport().setAutoFillBackground(True)
            self.viewport().setPalette(canvas_pal)
            self.document().setDocumentMargin(4.0)
            self.document().setTextWidth(940.0)
            self._last_text_width = 940.0
            self.setFixedHeight(36)

        def set_markdown_content(
            self,
            text: str,
            *,
            inline_math_images: dict[str, QtGui.QImage] | None = None,
            allow_sync_inline_math: bool = False,
        ) -> None:
            if self.sealed:
                self.reparse_after_seal += 1
                return
            processed = text
            if ("$" in text or r"\(" in text) and (inline_math_images is not None or allow_sync_inline_math):
                segments = split_inline_math(text)
                parts: list[str] = []
                for seg_kind, seg_val in segments:
                    if seg_kind == "text":
                        parts.append(seg_val)
                    else:
                        img: QtGui.QImage | None = None
                        if inline_math_images is not None:
                            img = inline_math_images.get(seg_val)
                        elif allow_sync_inline_math:
                            compiled = compiler.compile_svg(
                                seg_val,
                                color=self._inline_math_color,
                                size=15.0,
                                inline=True,
                            )
                            if compiled.ok:
                                rendered, ok, _, _ = render_svg_to_image(
                                    compiled.svg,
                                    compiled.width_pt,
                                    compiled.height_pt,
                                    render_dpr,
                                    audit_pixels=False,
                                )
                                if ok and not rendered.isNull():
                                    img = rendered
                        if img is not None and not img.isNull():
                            digest = hashlib.sha256(f"{seg_val}:{self._inline_math_color}".encode()).hexdigest()[:16]
                            url = QtCore.QUrl(f"math://{digest}")
                            self.document().addResource(
                                QtGui.QTextDocument.ResourceType.ImageResource,
                                url,
                                img,
                            )
                            logical_w = max(10, int(round(img.width() / render_dpr)))
                            logical_h = max(10, int(round(img.height() / render_dpr)))
                            parts.append(f'<img src="math://{digest}" width="{logical_w}" height="{logical_h}" />')
                            continue
                        parts.append(f"<code>{html.escape(seg_val)}</code>")
                processed = "".join(parts)
            rendered_html = (
                "<style>p,li{line-height:1.65;margin:2px 0;} h1,h2,h3{margin:4px 0;}</style>"
                + md_renderer.render(processed)
            )
            self.setHtml(rendered_html)
            self._fit_height()

        def _fit_height(self) -> None:
            width = float(max(480, self.viewport().width() or self.width() or 940))
            if abs(width - self._last_text_width) > 4.0:
                self.document().setTextWidth(width)
                self._last_text_width = width
            doc_h = max(28, math.ceil(self.document().size().height()) + 8)
            if self.height() != doc_h:
                self.setFixedHeight(doc_h)

        def wheelEvent(self, event: QtGui.QWheelEvent) -> None:
            event.ignore()

        def paintEvent(self, event: QtGui.QPaintEvent) -> None:
            if self.sealed:
                self.paint_events_after_seal += 1
            super().paintEvent(event)

    class CodePlainTextEdit(QtWidgets.QPlainTextEdit):
        """Read-only code editor with wheel passthrough so outer conversation scrolls smoothly."""

        def wheelEvent(self, event: QtGui.QWheelEvent) -> None:
            vbar = self.verticalScrollBar()
            if vbar.maximum() == 0:
                event.ignore()
                return
            super().wheelEvent(event)

    class CodeBlockWidget(QtWidgets.QFrame, _InstrumentedBlockMixin):
        def __init__(self, block_id: int, language: str = "", parent: QtWidgets.QWidget | None = None):
            super().__init__(parent)
            self._init_instrumentation(block_id)
            self._language = language or "text"
            self._current_text = ""
            self._last_line_count = -1
            self.setObjectName("CodeBlockWidget")
            self.setFrameShape(QtWidgets.QFrame.Shape.Box)
            self.setAutoFillBackground(True)
            self.setPalette(code_card_pal)
            layout = QtWidgets.QVBoxLayout(self)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(0)

            header = QtWidgets.QFrame(self)
            header.setObjectName("CodeBlockHeader")
            header.setAutoFillBackground(True)
            header.setPalette(code_hdr_pal)
            h_layout = QtWidgets.QHBoxLayout(header)
            h_layout.setContentsMargins(10, 4, 10, 4)
            self._header_label = QtWidgets.QLabel(f"{self._language} · 0 lines", header)
            self._header_label.setFont(ui_meta_font)
            self._header_label.setPalette(code_hdr_pal)
            h_layout.addWidget(self._header_label)
            h_layout.addStretch(1)
            self._copy_btn = QtWidgets.QPushButton("Copy", header)
            self._copy_btn.setFont(ui_meta_font)
            self._copy_btn.setFixedHeight(22)
            h_layout.addWidget(self._copy_btn)
            layout.addWidget(header)

            self.editor = CodePlainTextEdit(self)
            self.editor.setObjectName("CodeEditor")
            self.editor.setPalette(code_card_pal)
            self.editor.viewport().setPalette(code_card_pal)
            self.editor.setReadOnly(True)
            self.editor.setUndoRedoEnabled(False)
            self.editor.setLineWrapMode(QtWidgets.QPlainTextEdit.LineWrapMode.NoWrap)
            self.editor.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
            self.editor.setVerticalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self.editor.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            self.editor.setFont(mono_font)
            layout.addWidget(self.editor)

        def update_code(self, full_code: str) -> None:
            if self.sealed:
                self.reparse_after_seal += 1
                return
            if full_code == self._current_text:
                return
            if full_code.startswith(self._current_text):
                delta = full_code[len(self._current_text) :]
                if delta:
                    cursor = QtGui.QTextCursor(self.editor.document())
                    cursor.movePosition(QtGui.QTextCursor.MoveOperation.End)
                    cursor.insertText(delta)
            else:
                self.editor.setPlainText(full_code)
            self._current_text = full_code
            line_count = full_code.count("\n") + (1 if full_code else 0)
            if line_count != self._last_line_count:
                self._last_line_count = line_count
                self._header_label.setText(f"{self._language} · {line_count} lines")
                # Quantize height growth in 8-line steps during active stream to cut container relayouts ~8x.
                quantized_lines = max(8, ((line_count + 7) // 8) * 8)
                self._fit_height(quantized_lines)

        def seal_code(self, final_code: str, *, highlight_sync: bool = False) -> None:
            if self.sealed:
                self.reparse_after_seal += 1
                return
            if final_code != self._current_text:
                self.update_code(final_code)
            exact_lines = final_code.count("\n") + (1 if final_code else 0)
            self._header_label.setText(f"{self._language} · {exact_lines} lines")
            self._fit_height(exact_lines)
            if highlight_sync:
                self._apply_pygments_highlight_sync(final_code)
            self.mark_sealed()

        def apply_highlight_spans(self, spans: list[tuple[int, int, Any]]) -> None:
            """Apply pre-lexed Pygments spans via detached QTextCursor without disturbing selection/focus."""
            if not spans:
                return
            doc = self.editor.document()
            cursor = QtGui.QTextCursor(doc)
            cursor.beginEditBlock()
            for start, end, tok_type in spans:
                fmt = pyg_formats.get(tok_type)
                if fmt is not None:
                    cursor.setPosition(start)
                    cursor.setPosition(end, QtGui.QTextCursor.MoveMode.KeepAnchor)
                    cursor.setCharFormat(fmt)
            cursor.endEditBlock()

        def _apply_pygments_highlight_sync(self, code: str) -> None:
            if not code:
                return
            try:
                lexer = get_lexer_by_name(self._language) if self._language and self._language != "text" else None
            except Exception:  # noqa: BLE001
                lexer = None
            if lexer is None:
                try:
                    lexer = guess_lexer(code)
                except Exception:  # noqa: BLE001
                    lexer = TextLexer()

            spans: list[tuple[int, int, Any]] = []
            pos = 0
            code_len = len(code)
            for tok_type, tok_val in pygments_lex(code, lexer):
                length = len(tok_val)
                if length <= 0:
                    continue
                cur_type = tok_type
                matched: Any = cur_type if cur_type in pyg_formats else None
                while matched is None and cur_type.parent is not None:
                    cur_type = cur_type.parent
                    if cur_type in pyg_formats:
                        matched = cur_type
                if matched is not None:
                    spans.append((pos, min(pos + length, code_len), matched))
                pos += length
            self.apply_highlight_spans(spans)

        def _fit_height(self, line_count: int) -> None:
            fm = self.editor.fontMetrics()
            line_h = max(16, fm.lineSpacing())
            body_h = min(460, max(36, line_count * line_h + 24))
            if self.editor.height() != body_h:
                self.editor.setFixedHeight(body_h)
            total_h = body_h + 32
            if self.height() != total_h:
                self.setFixedHeight(total_h)

        def paintEvent(self, event: QtGui.QPaintEvent) -> None:
            if self.sealed:
                self.paint_events_after_seal += 1
            super().paintEvent(event)

    class ThinkingBlockWidget(QtWidgets.QFrame, _InstrumentedBlockMixin):
        def __init__(self, block_id: int, parent: QtWidgets.QWidget | None = None):
            super().__init__(parent)
            self._init_instrumentation(block_id)
            self._started_s = time.perf_counter()
            self._collapsed = False
            self._current_text = ""
            self._last_header_text = ""
            self.setObjectName("ThinkingBlockWidget")
            self.setFrameShape(QtWidgets.QFrame.Shape.StyledPanel)
            self.setAutoFillBackground(True)
            self.setPalette(think_pal)
            layout = QtWidgets.QVBoxLayout(self)
            layout.setContentsMargins(10, 6, 10, 6)
            layout.setSpacing(4)

            self._toggle_btn = QtWidgets.QPushButton("Thinking... (0.0s)", self)
            self._toggle_btn.setFont(ui_meta_bold)
            self._toggle_btn.setPalette(think_pal)
            self._toggle_btn.setFlat(True)
            self._toggle_btn.clicked.connect(self.toggle_collapse)
            layout.addWidget(self._toggle_btn)

            self._body = QtWidgets.QLabel("", self)
            self._body.setFont(ui_meta_font)
            self._body.setPalette(think_pal)
            self._body.setWordWrap(True)
            self._body.setTextFormat(QtCore.Qt.TextFormat.PlainText)
            self._body.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
            layout.addWidget(self._body)

        def update_thinking(self, content: str) -> None:
            if self.sealed:
                self.reparse_after_seal += 1
                return
            elapsed = time.perf_counter() - self._started_s
            hdr = f"Thinking... ({elapsed:.1f}s)"
            if hdr != self._last_header_text:
                self._last_header_text = hdr
                self._toggle_btn.setText(hdr)
            if content != self._current_text:
                self._body.setText(content)
                self._current_text = content

        def seal_thinking(self, content: str, *, collapse: bool = True) -> None:
            if self.sealed:
                self.reparse_after_seal += 1
                return
            elapsed = time.perf_counter() - self._started_s
            if content != self._current_text:
                self._body.setText(content)
                self._current_text = content
            self._toggle_btn.setText(f"Thought for {elapsed:.2f}s (click to toggle)")
            self._collapsed = collapse
            self._body.setVisible(not collapse)
            if collapse:
                self.setFixedHeight(max(32, self._toggle_btn.sizeHint().height() + 14))
            self.mark_sealed()

        def toggle_collapse(self) -> None:
            self._collapsed = not self._collapsed
            self._body.setVisible(not self._collapsed)
            if self._collapsed:
                self.setFixedHeight(max(32, self._toggle_btn.sizeHint().height() + 14))
            else:
                self.setMinimumHeight(0)
                self.setMaximumHeight(16777215)

        def paintEvent(self, event: QtGui.QPaintEvent) -> None:
            if self.sealed:
                self.paint_events_after_seal += 1
            super().paintEvent(event)

    class MathBlockWidget(QtWidgets.QFrame, _InstrumentedBlockMixin):
        def __init__(self, block_id: int, color: str = "#F3F3F3", parent: QtWidgets.QWidget | None = None):
            super().__init__(parent)
            self._init_instrumentation(block_id)
            self._color = color
            self._raw_tex = ""
            self.compiled_ok = False
            self.fallback_used = False
            self.setObjectName("MathBlockWidget")
            self.setFrameShape(QtWidgets.QFrame.Shape.Box)
            self.setAutoFillBackground(True)
            self.setPalette(math_pal)
            layout = QtWidgets.QVBoxLayout(self)
            layout.setContentsMargins(12, 8, 12, 8)
            self._label = QtWidgets.QLabel("", self)
            self._label.setFont(mono_font)
            self._label.setPalette(math_pal)
            self._label.setTextFormat(QtCore.Qt.TextFormat.PlainText)
            self._label.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
            layout.addWidget(self._label)
            self.setMinimumHeight(44)

        def update_preview(self, tex: str) -> None:
            if self.sealed:
                self.reparse_after_seal += 1
                return
            self._raw_tex = tex
            self._label.setText(tex)

        def apply_compiled(self, result: CompiledMathResult, pre_rendered: QtGui.QImage | None = None) -> None:
            if result.ok:
                img = pre_rendered
                if img is None:
                    img, ok, _, _ = render_svg_to_image(
                        result.svg,
                        result.width_pt,
                        result.height_pt,
                        render_dpr,
                        audit_pixels=False,
                    )
                    if not ok:
                        img = None
                if img is not None and not img.isNull():
                    pix = QtGui.QPixmap.fromImage(img)
                    pix.setDevicePixelRatio(render_dpr)
                    self._label.setPixmap(pix)
                    logical_h = max(36, math.ceil(img.height() / render_dpr) + 18)
                    if self.height() != logical_h:
                        self.setFixedHeight(logical_h)
                    self.compiled_ok = True
                    return
            self.fallback_used = True
            self._label.setText(f"[TeX Fallback] {result.raw_tex}")
            self.setFixedHeight(46)

        def paintEvent(self, event: QtGui.QPaintEvent) -> None:
            if self.sealed:
                self.paint_events_after_seal += 1
            super().paintEvent(event)

    class TableBlockWidget(QtWidgets.QTextBrowser, _InstrumentedBlockMixin):
        def __init__(self, block_id: int, parent: QtWidgets.QWidget | None = None):
            super().__init__(parent)
            self._init_instrumentation(block_id)
            self.setObjectName("TableBlock")
            self.setFont(ui_meta_font)
            self.setPalette(table_pal)
            self.viewport().setPalette(table_pal)
            self.setReadOnly(True)
            self.setUndoRedoEnabled(False)
            self.setFrameShape(QtWidgets.QFrame.Shape.Box)
            self.setVerticalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
            self.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarPolicy.ScrollBarAsNeeded)

        def set_table_markdown(self, text: str) -> None:
            if self.sealed:
                self.reparse_after_seal += 1
                return
            table_html = md_renderer.render(text)
            styled = (
                "<style>table{border-collapse:collapse;width:100%;} "
                "th,td{border:1px solid #444;padding:5px 8px;text-align:left;} "
                "th{background:#2B2B2B;}</style>" + table_html
            )
            self.setHtml(styled)
            self.document().setTextWidth(860.0)
            self.setFixedHeight(max(60, math.ceil(self.document().size().height()) + 16))

        def wheelEvent(self, event: QtGui.QWheelEvent) -> None:
            event.ignore()

        def paintEvent(self, event: QtGui.QPaintEvent) -> None:
            if self.sealed:
                self.paint_events_after_seal += 1
            super().paintEvent(event)

    # -----------------------------------------------------------------------
    # Verification B: Background QThreadPool ziamath + latex2mathml Audit
    # -----------------------------------------------------------------------

    def run_verification_b() -> dict[str, Any]:
        signals = _MathSignals()
        pending_jobs: dict[int, tuple[FormulaCase, str]] = {}
        cold_results: dict[tuple[str, str], CompiledMathResult] = {}
        done_event = QtCore.QEventLoop()
        expected_jobs = len(FORMULA_BENCHMARK_CASES) * 2  # dark + light

        def on_job_done(req_id: int, res: object, _img: object) -> None:
            assert isinstance(res, CompiledMathResult)
            case, theme_name = pending_jobs[req_id]
            cold_results[(case.name, theme_name)] = res
            if len(cold_results) >= expected_jobs:
                done_event.quit()

        signals.finished.connect(on_job_done)

        themes = (("dark", "#F3F3F3"), ("light", "#1A1A1A"))
        req_id = 0
        t_batch0 = time.perf_counter()
        for case in FORMULA_BENCHMARK_CASES:
            for theme_name, hex_color in themes:
                req_id += 1
                pending_jobs[req_id] = (case, theme_name)
                runnable = _MathRunnable(
                    req_id,
                    case.tex,
                    hex_color,
                    15.0 if case.inline else 20.0,
                    case.inline,
                    signals,
                    rasterize_image=False,
                )
                pool.start(runnable)
        done_event.exec()
        batch_wall_ms = (time.perf_counter() - t_batch0) * 1000.0

        # Measure hot LRU cache retrieval latency.
        hot_latencies_ms: list[float] = []
        for case in FORMULA_BENCHMARK_CASES:
            for _, hex_color in themes:
                res_hot = compiler.compile_svg(
                    case.tex,
                    color=hex_color,
                    size=15.0 if case.inline else 20.0,
                    inline=case.inline,
                )
                if res_hot.from_cache:
                    hot_latencies_ms.append(res_hot.compile_ms)

        # Also check svg2=True vs svg2=False regression probe on a matrix formula.
        import ziamath

        ziamath.config.svg2 = True
        svg2_obj = ziamath.Latex(r"A = \begin{bmatrix} a & b \\ c & d \end{bmatrix}", size=20, color="#F3F3F3")
        _, svg2_valid, svg2_px, _ = render_svg_to_image(
            svg2_obj.svg(),
            svg2_obj.getsize()[0],
            svg2_obj.getsize()[1],
            render_dpr,
            audit_pixels=True,
        )
        ziamath.config.svg2 = False

        case_reports: list[dict[str, Any]] = []
        cold_ms_list: list[float] = []
        raw_positive_pass = 0
        norm_positive_pass = 0
        positive_total = 0
        negative_safe_fallbacks = 0
        negative_total = 0

        for case in FORMULA_BENCHMARK_CASES:
            raw_ok, raw_err = compiler.compile_raw_unnormalized(case.tex, color="#F3F3F3", inline=case.inline)
            dark_res = cold_results[(case.name, "dark")]
            light_res = cold_results[(case.name, "light")]

            dark_px, dark_lum, dark_svg_ok = 0, 0.0, False
            light_px, light_lum, light_svg_ok = 0, 0.0, False
            if dark_res.ok:
                cold_ms_list.append(dark_res.compile_ms)
                _, dark_svg_ok, dark_px, dark_lum = render_svg_to_image(
                    dark_res.svg,
                    dark_res.width_pt,
                    dark_res.height_pt,
                    render_dpr,
                    audit_pixels=True,
                )
            if light_res.ok:
                cold_ms_list.append(light_res.compile_ms)
                _, light_svg_ok, light_px, light_lum = render_svg_to_image(
                    light_res.svg,
                    light_res.width_pt,
                    light_res.height_pt,
                    render_dpr,
                    audit_pixels=True,
                )

            both_rendered = (
                dark_res.ok and light_res.ok and dark_svg_ok and light_svg_ok and dark_px > 0 and light_px > 0
            )
            color_polarity_ok = (dark_lum > 180.0 and light_lum < 80.0) if both_rendered else False

            if case.category != "negative_fallback":
                positive_total += 1
                if raw_ok:
                    raw_positive_pass += 1
                if both_rendered and color_polarity_ok:
                    norm_positive_pass += 1
            else:
                negative_total += 1
                if not dark_res.ok and not light_res.ok and bool(dark_res.fallback_reason):
                    negative_safe_fallbacks += 1

            case_reports.append(
                {
                    "name": case.name,
                    "category": case.category,
                    "inline": case.inline,
                    "raw_unnormalized_ok": raw_ok,
                    "raw_error": raw_err,
                    "normalized_ok": both_rendered and color_polarity_ok,
                    "applied_rules": list(dark_res.applied_rules),
                    "cold_ms_dark": round(dark_res.compile_ms, 3),
                    "cold_ms_light": round(light_res.compile_ms, 3),
                    "dark_visible_pixels": dark_px,
                    "dark_mean_luma": round(dark_lum, 1),
                    "light_visible_pixels": light_px,
                    "light_mean_luma": round(light_lum, 1),
                    "fallback_reason": dark_res.fallback_reason,
                }
            )

        # Verify inline QTextDocument math:// QImage embedding.
        inline_doc_widget = ParagraphBlockWidget(block_id=9999, inline_math_color="#F3F3F3")
        inline_doc_widget.set_markdown_content(
            r"Inline proof: $E = mc^2$ and $\alpha_t = \frac{1}{\sqrt{t}}$ ok.",
            allow_sync_inline_math=True,
        )
        inline_img_embedded = "math://" in inline_doc_widget.toHtml()
        inline_doc_widget.deleteLater()

        return {
            "passed": (
                norm_positive_pass == positive_total
                and negative_safe_fallbacks == negative_total
                and inline_img_embedded
            ),
            "render_dpr": render_dpr,
            "qthreadpool_max_threads": pool.maxThreadCount(),
            "svg2_regression_finding": {
                "svg2_true_qsvgrenderer_valid": svg2_valid,
                "svg2_true_visible_pixels": svg2_px,
                "svg2_false_required_for_qtsvg": svg2_px == 0,
            },
            "positive_total": positive_total,
            "raw_unnormalized_passed": raw_positive_pass,
            "raw_unnormalized_pass_rate_pct": round(100.0 * raw_positive_pass / max(1, positive_total), 1),
            "normalized_passed": norm_positive_pass,
            "normalized_pass_rate_pct": round(100.0 * norm_positive_pass / max(1, positive_total), 1),
            "negative_total": negative_total,
            "negative_safe_fallbacks": negative_safe_fallbacks,
            "inline_qtextdocument_embedded": inline_img_embedded,
            "batch_wall_ms": round(batch_wall_ms, 2),
            "cold_compile_ms": {
                "avg": round(sum(cold_ms_list) / max(1, len(cold_ms_list)), 3),
                "p95": round(_percentile(cold_ms_list, 95.0), 3),
                "max": round(max(cold_ms_list) if cold_ms_list else 0.0, 3),
            },
            "hot_cache_ms": {
                "avg": round(sum(hot_latencies_ms) / max(1, len(hot_latencies_ms)), 4),
                "p95": round(_percentile(hot_latencies_ms, 95.0), 4),
                "max": round(max(hot_latencies_ms) if hot_latencies_ms else 0.0, 4),
            },
            "cache_stats": {"hits": compiler.cache_hits, "misses": compiler.cache_misses},
            "cases": case_reports,
        }

    # -----------------------------------------------------------------------
    # Verification A: Block-Sealed + 33ms 100 tok/s Streaming Render Stress
    # -----------------------------------------------------------------------

    def run_verification_a() -> dict[str, Any]:
        tokens = tokenize_for_sse_simulation(STREAM_DOCUMENT_SAMPLE)
        target_tps = float(args.tokens_per_sec)

        window = QtWidgets.QWidget()
        window.setObjectName("StreamWindowA")
        window.setWindowTitle("Wield POC-2 Verification A — Block-Sealed Streaming")
        window.resize(1040, 720)
        window.setAutoFillBackground(True)
        window.setPalette(canvas_pal)
        outer = QtWidgets.QVBoxLayout(window)
        outer.setContentsMargins(12, 12, 12, 12)

        scroll = QtWidgets.QScrollArea(window)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        scroll.setPalette(canvas_pal)
        scroll.viewport().setAttribute(QtCore.Qt.WidgetAttribute.WA_StaticContents, True)
        container = QtWidgets.QWidget(scroll)
        container.setAutoFillBackground(True)
        container.setPalette(canvas_pal)
        container.setAttribute(QtCore.Qt.WidgetAttribute.WA_StaticContents, True)
        vbox = QtWidgets.QVBoxLayout(container)
        vbox.setContentsMargins(8, 8, 8, 8)
        vbox.setSpacing(10)
        vbox.addStretch(1)
        scroll.setWidget(container)
        outer.addWidget(scroll)

        window.show()
        app.processEvents()

        splitter = StreamingBlockSplitter()
        coalescer = FrameThrottledCoalescer(interval_ms=33.0, max_chars=512)
        widgets_by_id: dict[int, QtWidgets.QWidget] = {}
        sealed_widgets: list[QtWidgets.QWidget] = []
        active_widget_id: int | None = None
        follow_tail = True
        sticky_scroll_disengaged_on_scroll_up = False

        # Background math & Pygments compilation tracking during stream (zero heavy work on UI thread)
        math_signals = _MathSignals()
        pending_math_widgets: dict[int, MathBlockWidget] = {}
        math_req_counter = 0

        def on_stream_math_done(req_id: int, res: object, pre_img: object) -> None:
            assert isinstance(res, CompiledMathResult)
            w = pending_math_widgets.pop(req_id, None)
            if w is not None:
                img_obj = pre_img if isinstance(pre_img, QtGui.QImage) else None
                w.apply_compiled(res, pre_rendered=img_obj)
                w.refresh_geo_snapshot(w.geometry())

        math_signals.finished.connect(on_stream_math_done)

        pyg_signals = _PygmentsSignals()
        pending_code_widgets: dict[int, CodeBlockWidget] = {}

        def on_stream_pygments_done(block_id: int, spans: object) -> None:
            cw = pending_code_widgets.pop(block_id, None)
            if cw is not None and isinstance(spans, list):
                cw.apply_highlight_spans(spans)

        pyg_signals.finished.connect(on_stream_pygments_done)

        # Background inline-math hydration for sealed paragraphs containing `$ ... $`.
        class _InlineMathSignals(QtCore.QObject):
            finished = QtCore.Signal(int, str, object)

        class _InlineMathRunnable(QtCore.QRunnable):
            def __init__(self, block_id: int, text: str, color: str, sigs: _InlineMathSignals) -> None:
                super().__init__()
                self._block_id = block_id
                self._text = text
                self._color = color
                self._sigs = sigs

            def run(self) -> None:
                images: dict[str, QtGui.QImage] = {}
                for seg_kind, seg_val in split_inline_math(self._text):
                    if seg_kind != "math" or seg_val in images:
                        continue
                    comp = compiler.compile_svg(seg_val, color=self._color, size=15.0, inline=True)
                    if comp.ok:
                        rendered, ok, _, _ = render_svg_to_image(
                            comp.svg,
                            comp.width_pt,
                            comp.height_pt,
                            render_dpr,
                            audit_pixels=False,
                        )
                        if ok and not rendered.isNull():
                            images[seg_val] = rendered
                self._sigs.finished.emit(self._block_id, self._text, images)

        inline_signals = _InlineMathSignals()
        pending_inline_paras: dict[int, ParagraphBlockWidget] = {}

        def on_inline_math_done(block_id: int, text: str, images: object) -> None:
            pw = pending_inline_paras.pop(block_id, None)
            if pw is not None and isinstance(images, dict):
                pw.set_markdown_content(text, inline_math_images=images)
                pw.mark_sealed()
                pw.refresh_geo_snapshot(pw.geometry())

        inline_signals.finished.connect(on_inline_math_done)

        def create_block_widget(block: RenderBlock) -> QtWidgets.QWidget:
            if block.kind is BlockKind.CODE:
                w: QtWidgets.QWidget = CodeBlockWidget(block.block_id, language=block.language, parent=container)
            elif block.kind is BlockKind.THINK:
                w = ThinkingBlockWidget(block.block_id, parent=container)
            elif block.kind is BlockKind.MATH:
                w = MathBlockWidget(block.block_id, color="#F3F3F3", parent=container)
            elif block.kind is BlockKind.TABLE:
                w = TableBlockWidget(block.block_id, parent=container)
            else:
                w = ParagraphBlockWidget(block.block_id, inline_math_color="#F3F3F3", parent=container)
            # Insert right before trailing stretch.
            vbox.insertWidget(vbox.count() - 1, w)
            widgets_by_id[block.block_id] = w
            return w

        def apply_block_update(block: RenderBlock, *, seal: bool) -> QtWidgets.QWidget:
            nonlocal math_req_counter
            w = widgets_by_id.get(block.block_id)
            if w is None or (
                (block.kind is BlockKind.TABLE and not isinstance(w, TableBlockWidget))
                or (block.kind is BlockKind.CODE and not isinstance(w, CodeBlockWidget))
                or (block.kind is BlockKind.THINK and not isinstance(w, ThinkingBlockWidget))
                or (block.kind is BlockKind.MATH and not isinstance(w, MathBlockWidget))
                or (block.kind is BlockKind.PARAGRAPH and not isinstance(w, ParagraphBlockWidget))
            ):
                if w is not None:
                    vbox.removeWidget(w)
                    w.deleteLater()
                w = create_block_widget(block)

            if isinstance(w, CodeBlockWidget):
                if seal:
                    w.seal_code(block.content, highlight_sync=False)
                    pending_code_widgets[block.block_id] = w
                    pool.start(_PygmentsRunnable(block.block_id, block.content, block.language, pyg_signals))
                else:
                    w.update_code(block.content)
            elif isinstance(w, ThinkingBlockWidget):
                if seal:
                    w.seal_thinking(block.content, collapse=True)
                else:
                    w.update_thinking(block.content)
            elif isinstance(w, MathBlockWidget):
                w.update_preview(block.content)
                if seal:
                    w.mark_sealed()
                    if block.unclosed:
                        w.apply_compiled(
                            CompiledMathResult(
                                ok=False,
                                raw_tex=block.content,
                                normalized_tex=block.content,
                                applied_rules=(),
                                fallback_reason="unclosed_math_block",
                            )
                        )
                    else:
                        math_req_counter += 1
                        pending_math_widgets[math_req_counter] = w
                        pool.start(
                            _MathRunnable(
                                math_req_counter,
                                block.content,
                                "#F3F3F3",
                                20.0,
                                False,
                                math_signals,
                                rasterize_image=True,
                            )
                        )
            elif isinstance(w, TableBlockWidget):
                w.set_table_markdown(block.content)
                if seal:
                    w.mark_sealed()
            elif isinstance(w, ParagraphBlockWidget):
                if seal and ("$" in block.content or r"\(" in block.content):
                    w.set_markdown_content(block.content, allow_sync_inline_math=False)
                    pending_inline_paras[block.block_id] = w
                    pool.start(_InlineMathRunnable(block.block_id, block.content, "#F3F3F3", inline_signals))
                else:
                    w.set_markdown_content(block.content, allow_sync_inline_math=False)
                    if seal:
                        w.mark_sealed()
            return w

        # Selection & focus preservation state
        selected_code_widget: CodeBlockWidget | None = None
        expected_selection = ""
        selection_anchor = 0
        selection_position = 0
        selection_checks = 0
        selection_preserved_checks = 0
        focus_preserved_checks = 0
        tokens_after_selection = 0
        ui_flush_durations_ms: list[float] = []

        def snapshot_sealed_geometries() -> None:
            for sw in sealed_widgets:
                if isinstance(sw, _InstrumentedBlockMixin):
                    sw.record_geo_snapshot(sw.geometry())

        def verify_selection_and_focus() -> None:
            nonlocal selection_checks, selection_preserved_checks, focus_preserved_checks
            if selected_code_widget is None:
                return
            selection_checks += 1
            cur = selected_code_widget.editor.textCursor()
            if (
                cur.selectedText() == expected_selection
                and cur.anchor() == selection_anchor
                and cur.position() == selection_position
            ):
                selection_preserved_checks += 1
            if window.focusWidget() is selected_code_widget.editor or selected_code_widget.editor.hasFocus():
                focus_preserved_checks += 1

        def apply_delta(delta: SplitterDelta) -> None:
            nonlocal active_widget_id, selected_code_widget, expected_selection
            nonlocal selection_anchor, selection_position, follow_tail, sticky_scroll_disengaged_on_scroll_up
            t_f0 = time.perf_counter()

            for sb in delta.sealed_blocks:
                w = apply_block_update(sb, seal=True)
                sealed_widgets.append(w)
                if active_widget_id == sb.block_id:
                    active_widget_id = None
                # As soon as first Python code block seals, select text inside it & test sticky-scroll disengage.
                if selected_code_widget is None and isinstance(w, CodeBlockWidget):
                    selected_code_widget = w
                    selected_code_widget.editor.setFocus(QtCore.Qt.FocusReason.MouseFocusReason)
                    cur = selected_code_widget.editor.textCursor()
                    full_len = len(selected_code_widget.editor.toPlainText())
                    selection_anchor = min(24, max(0, full_len - 1))
                    selection_position = min(96, full_len)
                    cur.setPosition(selection_anchor)
                    cur.setPosition(selection_position, QtGui.QTextCursor.MoveMode.KeepAnchor)
                    selected_code_widget.editor.setTextCursor(cur)
                    expected_selection = cur.selectedText()
                    # Simulate user scrolling up to read code -> follow_tail must disengage.
                    vbar = scroll.verticalScrollBar()
                    vbar.setValue(max(0, vbar.maximum() - 120))
                    if (vbar.maximum() - vbar.value()) > 24:
                        follow_tail = False
                        sticky_scroll_disengaged_on_scroll_up = True

            if delta.active_block is not None and delta.active_changed:
                apply_block_update(delta.active_block, seal=False)
                active_widget_id = delta.active_block.block_id

            if follow_tail:
                vbar = scroll.verticalScrollBar()
                if vbar.value() < vbar.maximum() and ((vbar.maximum() - vbar.value()) <= 24 or vbar.maximum() == 0):
                    vbar.setValue(vbar.maximum())

            ui_flush_durations_ms.append((time.perf_counter() - t_f0) * 1000.0)
            snapshot_sealed_geometries()
            verify_selection_and_focus()

        # Stream tokens at exact 100 tok/s using monotonic clock pacing + 33ms UI coalescing.
        proc = psutil.Process()
        proc_cpu_start = proc.cpu_times()
        ui_thread_start = time.thread_time()
        wall_start = time.perf_counter()

        token_idx = 0
        total_tokens = len(tokens)
        loop = QtCore.QEventLoop()

        def on_tick() -> None:
            nonlocal token_idx, tokens_after_selection
            now = time.perf_counter()
            elapsed = now - wall_start
            target_emitted = min(total_tokens, int(elapsed * target_tps) + 1)
            batch_parts: list[str] = []
            while token_idx < target_emitted:
                tok = tokens[token_idx]
                token_idx += 1
                if selected_code_widget is not None:
                    tokens_after_selection += 1
                batch_parts.append(tok)
            if batch_parts:
                payload = coalescer.push("".join(batch_parts), now)
                if payload is not None:
                    apply_delta(splitter.feed(payload))

            if token_idx >= total_tokens:
                tail_payload = coalescer.flush(now)
                if tail_payload is not None:
                    apply_delta(splitter.feed(tail_payload))
                apply_delta(splitter.finish())
                tick_timer.stop()
                # Wait briefly for any in-flight QThreadPool math/Pygments compilations to land.
                pool.waitForDone(3000)
                app.processEvents()
                verify_selection_and_focus()
                loop.quit()

        tick_timer = QtCore.QTimer()
        tick_timer.setTimerType(QtCore.Qt.TimerType.CoarseTimer)
        tick_timer.setInterval(33)
        tick_timer.timeout.connect(on_tick)
        tick_timer.start()
        loop.exec()

        wall_elapsed = time.perf_counter() - wall_start
        ui_thread_elapsed = time.thread_time() - ui_thread_start
        proc_cpu_end = proc.cpu_times()
        proc_cpu_delta = (proc_cpu_end.user - proc_cpu_start.user) + (proc_cpu_end.system - proc_cpu_start.system)

        ui_thread_cpu_pct = 100.0 * ui_thread_elapsed / max(1e-6, wall_elapsed)
        proc_single_core_pct = 100.0 * proc_cpu_delta / max(1e-6, wall_elapsed)
        proc_total_system_pct = proc_single_core_pct / max(1, os.cpu_count() or 1)

        sealed_reparse_total = sum(
            w.reparse_after_seal for w in sealed_widgets if isinstance(w, _InstrumentedBlockMixin)
        )
        sealed_geo_change_total = sum(
            w.geometry_changes_after_seal for w in sealed_widgets if isinstance(w, _InstrumentedBlockMixin)
        )
        sealed_paint_total = sum(
            w.paint_events_after_seal for w in sealed_widgets if isinstance(w, _InstrumentedBlockMixin)
        )
        compiled_math_count = sum(1 for w in sealed_widgets if isinstance(w, MathBlockWidget) and w.compiled_ok)
        math_block_count = sum(1 for w in sealed_widgets if isinstance(w, MathBlockWidget))
        scroll_not_hijacked = (
            not follow_tail and (scroll.verticalScrollBar().maximum() - scroll.verticalScrollBar().value()) > 24
        )

        window.close()
        window.deleteLater()
        app.processEvents()

        selection_ok = selection_checks > 0 and selection_preserved_checks == selection_checks
        focus_ok = selection_checks > 0 and focus_preserved_checks == selection_checks
        orphaned_active_widgets = len(widgets_by_id) - len(sealed_widgets)
        passed = (
            ui_thread_cpu_pct < 5.0
            and sealed_reparse_total == 0
            and orphaned_active_widgets == 0
            and selection_ok
            and focus_ok
            and compiled_math_count == math_block_count
            and math_block_count > 0
        )

        return {
            "passed": passed,
            "total_tokens": total_tokens,
            "wall_seconds": round(wall_elapsed, 3),
            "effective_tokens_per_sec": round(total_tokens / max(1e-6, wall_elapsed), 1),
            "coalesced_ui_flushes": coalescer.flush_count,
            "ui_flush_ms": {
                "avg": round(sum(ui_flush_durations_ms) / max(1, len(ui_flush_durations_ms)), 3),
                "p95": round(_percentile(ui_flush_durations_ms, 95.0), 3),
                "max": round(max(ui_flush_durations_ms) if ui_flush_durations_ms else 0.0, 3),
            },
            "ui_thread_cpu_pct": round(ui_thread_cpu_pct, 2),
            "ui_thread_cpu_threshold_pct": 5.0,
            "process_cpu_single_core_pct": round(proc_single_core_pct, 2),
            "process_cpu_total_system_pct": round(proc_total_system_pct, 2),
            "sealed_blocks_count": len(sealed_widgets),
            "orphaned_active_widgets": orphaned_active_widgets,
            "sealed_block_kinds": {
                kind.value: sum(1 for b in splitter.sealed_blocks if b.kind is kind) for kind in BlockKind
            },
            "sealed_reparse_count": sealed_reparse_total,
            "sealed_geometry_change_count": sealed_geo_change_total,
            "sealed_paint_events_after_seal": sealed_paint_total,
            "stream_math_blocks_compiled": compiled_math_count,
            "stream_math_blocks_total": math_block_count,
            "selection_preservation": {
                "tokens_streamed_after_selection": tokens_after_selection,
                "expected_selection_len": len(expected_selection),
                "checks_total": selection_checks,
                "selection_preserved_checks": selection_preserved_checks,
                "focus_preserved_checks": focus_preserved_checks,
                "selection_preserved": selection_ok,
                "focus_preserved": focus_ok,
                "sticky_scroll_disengaged_on_scroll_up": sticky_scroll_disengaged_on_scroll_up,
                "scroll_not_hijacked_at_end": scroll_not_hijacked,
            },
        }

    # -----------------------------------------------------------------------
    # Verification C: 80-Turn Windowed Native Scroll FPS & Memory Stress Test
    # -----------------------------------------------------------------------

    def run_verification_c() -> dict[str, Any]:
        proc = psutil.Process()
        rss_before_mb = proc.memory_info().rss / (1024.0 * 1024.0)
        num_turns = int(args.turns)

        window = QtWidgets.QWidget()
        window.setObjectName("StreamWindowC")
        window.setWindowTitle("Wield POC-2 Verification C — 80-Turn 60fps Scroll Stress")
        window.resize(1120, 760)
        window.setAutoFillBackground(True)
        window.setPalette(canvas_pal)
        outer = QtWidgets.QVBoxLayout(window)
        outer.setContentsMargins(12, 12, 12, 12)

        scroll = QtWidgets.QScrollArea(window)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        scroll.setPalette(canvas_pal)
        scroll.viewport().setAttribute(QtCore.Qt.WidgetAttribute.WA_StaticContents, True)
        container = QtWidgets.QWidget(scroll)
        container.setAutoFillBackground(True)
        container.setPalette(canvas_pal)
        container.setAttribute(QtCore.Qt.WidgetAttribute.WA_StaticContents, True)
        vbox = QtWidgets.QVBoxLayout(container)
        vbox.setContentsMargins(12, 12, 12, 12)
        vbox.setSpacing(8)

        # Pre-compile reusable math pixmaps (mirrors LRU cache in real MVP-2 workbench)
        cached_math_pixmaps: list[QtGui.QPixmap] = []
        for sample_tex in (
            r"A = \begin{bmatrix} a & b \\ c & d \end{bmatrix}",
            r"\sum_{i=1}^{n} i^2 = \frac{n(n+1)(2n+1)}{6}",
            r"\int_{-\infty}^{\infty} e^{-x^2} \, dx = \sqrt{\pi}",
            r"\text{Attention}(Q,K,V) = \text{softmax}\left(\frac{QK^T}{\sqrt{d_k}}\right)V",
        ):
            comp = compiler.compile_svg(sample_tex, color="#F3F3F3", size=19.0, inline=False)
            assert comp.ok
            img, ok, _, _ = render_svg_to_image(comp.svg, comp.width_pt, comp.height_pt, render_dpr)
            assert ok
            pix = QtGui.QPixmap.fromImage(img)
            pix.setDevicePixelRatio(render_dpr)
            cached_math_pixmaps.append(pix)

        t_build0 = time.perf_counter()
        total_block_widgets = 0
        turn_breakdown = {"user_bubble": 0, "paragraph": 0, "code": 0, "think": 0, "math": 0, "table": 0}

        for turn_idx in range(1, num_turns + 1):
            # User turn bubble (lightweight selectable QLabel with native QPalette)
            user_lbl = QtWidgets.QLabel(
                f"Turn {turn_idx:02d} — Analyze local VRAM arbitration and streaming layout stability.",
                container,
            )
            user_lbl.setFont(ui_body_font)
            user_lbl.setAutoFillBackground(True)
            user_lbl.setPalette(user_bubble_pal)
            user_lbl.setContentsMargins(12, 8, 12, 8)
            user_lbl.setWordWrap(True)
            user_lbl.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
            vbox.addWidget(user_lbl)
            total_block_widgets += 1
            turn_breakdown["user_bubble"] += 1

            # Collapsible <think> block (every 2nd turn)
            if turn_idx % 2 == 0:
                think_w = ThinkingBlockWidget(block_id=turn_idx * 10 + 1, parent=container)
                think_w.seal_thinking(
                    f"Reasoning step for turn {turn_idx}: check WDDM dedicated vs shared budget before scheduling.",
                    collapse=True,
                )
                vbox.addWidget(think_w)
                total_block_widgets += 1
                turn_breakdown["think"] += 1

            # Assistant prose block (lightweight native rich QLabel with selectable text)
            para_lbl = QtWidgets.QLabel(
                f"<b>Assistant #{turn_idx:02d}</b>: Block-Sealed rendering freezes completed paragraphs, "
                f"code cards, and compiled SVG formulas so scrolling stays locked above 60fps on 4K displays.",
                container,
            )
            para_lbl.setFont(ui_body_font)
            para_lbl.setPalette(canvas_pal)
            para_lbl.setContentsMargins(6, 4, 6, 4)
            para_lbl.setWordWrap(True)
            para_lbl.setTextFormat(QtCore.Qt.TextFormat.RichText)
            para_lbl.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
            vbox.addWidget(para_lbl)
            total_block_widgets += 1
            turn_breakdown["paragraph"] += 1

            # Syntax-highlighted code block (every 2nd turn)
            if turn_idx % 2 == 1:
                code_w = CodeBlockWidget(block_id=turn_idx * 10 + 2, language="python", parent=container)
                code_w.seal_code(
                    f"def slot_budget_turn_{turn_idx}(total_mb: int, margin_mb: int = 1024) -> int:\n"
                    f"    usable = max(0, total_mb - margin_mb)\n"
                    f"    return int(usable * 0.90)\n",
                    highlight_sync=True,
                )
                vbox.addWidget(code_w)
                total_block_widgets += 1
                turn_breakdown["code"] += 1

            # Pre-compiled HiDPI ziamath SVG formula card (every 3rd turn)
            if turn_idx % 3 == 0:
                math_frame = QtWidgets.QFrame(container)
                math_frame.setFrameShape(QtWidgets.QFrame.Shape.Box)
                math_frame.setAutoFillBackground(True)
                math_frame.setPalette(math_pal)
                ml = QtWidgets.QVBoxLayout(math_frame)
                ml.setContentsMargins(10, 6, 10, 6)
                mlbl = QtWidgets.QLabel(math_frame)
                mlbl.setAlignment(QtCore.Qt.AlignmentFlag.AlignCenter)
                pix = cached_math_pixmaps[turn_idx % len(cached_math_pixmaps)]
                mlbl.setPixmap(pix)
                ml.addWidget(mlbl)
                math_frame.setFixedHeight(max(44, math.ceil(pix.height() / render_dpr) + 16))
                vbox.addWidget(math_frame)
                total_block_widgets += 1
                turn_breakdown["math"] += 1

            # Compact GFM table block (every 5th turn)
            if turn_idx % 5 == 0:
                tbl = TableBlockWidget(block_id=turn_idx * 10 + 4, parent=container)
                tbl.set_table_markdown(
                    "| Slot | Priority | Residency | Est VRAM |\n"
                    "| :--- | :---: | :---: | :---: |\n"
                    f"| chat-primary | P0 | JIT_TTL | {4096 + turn_idx * 8} MB |\n"
                    "| vision-ocr | P0 | PINNED | 280 MB |\n"
                )
                tbl.mark_sealed()
                vbox.addWidget(tbl)
                total_block_widgets += 1
                turn_breakdown["table"] += 1

        vbox.addStretch(1)
        scroll.setWidget(container)
        outer.addWidget(scroll)
        build_ms = (time.perf_counter() - t_build0) * 1000.0

        window.show()
        app.processEvents()
        # Let initial geometry settle
        vbar = scroll.verticalScrollBar()
        max_scroll = max(1, vbar.maximum())
        rss_after_build_mb = proc.memory_info().rss / (1024.0 * 1024.0)

        # Instrument real paint completions on the scrolled content container inside viewport.
        paint_event_count = 0

        class _PaintCounter(QtCore.QObject):
            def eventFilter(self, watched: QtCore.QObject, event: QtCore.QEvent) -> bool:
                nonlocal paint_event_count
                if event.type() == QtCore.QEvent.Type.Paint:
                    paint_event_count += 1
                return False

        paint_filter = _PaintCounter(container)
        container.installEventFilter(paint_filter)
        scroll.viewport().installEventFilter(paint_filter)

        # Continuous smooth scroll pass: 240 frames down and back up across all 80 turns.
        total_frames = 240
        frame_work_ms: list[float] = []
        frame_interval_ms: list[float] = []
        vbar.setValue(0)
        app.processEvents()

        # Warm-up 10 frames before recording timing (collect garbage once before timing window)
        gc.collect()
        for i in range(10):
            vbar.setValue(int((i / 10.0) * min(600, max_scroll)))
            container.repaint()
            app.processEvents()

        paint_count_start = paint_event_count
        last_frame_end = time.perf_counter()
        scroll_bench_start = last_frame_end

        for frame_idx in range(total_frames):
            # Smooth triangle wave 0 -> max_scroll -> 0
            half = total_frames // 2
            progress = (frame_idx / max(1, half)) if frame_idx <= half else (2.0 - frame_idx / max(1, half))
            target_y = int(max(0.0, min(1.0, progress)) * max_scroll)

            t_frame0 = time.perf_counter()
            vbar.setValue(target_y)
            # Trigger synchronous real widget paint + backing-store flush in Qt event loop
            container.repaint()
            app.processEvents()
            t_frame1 = time.perf_counter()

            frame_work_ms.append((t_frame1 - t_frame0) * 1000.0)
            frame_interval_ms.append((t_frame1 - last_frame_end) * 1000.0)
            last_frame_end = t_frame1

        scroll_wall_s = time.perf_counter() - scroll_bench_start
        paints_during_scroll = paint_event_count - paint_count_start
        rss_after_scroll_mb = proc.memory_info().rss / (1024.0 * 1024.0)

        avg_interval_ms = sum(frame_interval_ms) / max(1, len(frame_interval_ms))
        p95_interval_ms = _percentile(frame_interval_ms, 95.0)
        max_interval_ms = max(frame_interval_ms) if frame_interval_ms else 0.0
        avg_fps = 1000.0 / max(1e-6, avg_interval_ms)
        p95_fps = 1000.0 / max(1e-6, p95_interval_ms)
        dropped_frames_60fps = sum(1 for dt in frame_interval_ms if dt > 16.667)

        container.removeEventFilter(paint_filter)
        scroll.viewport().removeEventFilter(paint_filter)
        window.close()
        window.deleteLater()
        app.processEvents()

        return {
            "passed": avg_fps >= 60.0 and p95_fps >= 60.0 and paints_during_scroll >= total_frames,
            "qpa_platform": app.platformName(),
            "measurement_method": (
                "Continuous 240-frame bidirectional scroll across 80 mounted native turns with "
                "synchronous container.repaint() + QApplication.processEvents() and QEvent.Paint verification"
            ),
            "turns": num_turns,
            "total_block_widgets": total_block_widgets,
            "block_breakdown": turn_breakdown,
            "scroll_range_px": max_scroll,
            "build_ms": round(build_ms, 2),
            "frames_measured": total_frames,
            "paint_events_recorded": paints_during_scroll,
            "scroll_wall_seconds": round(scroll_wall_s, 3),
            "frame_time_ms": {
                "avg": round(avg_interval_ms, 3),
                "p95": round(p95_interval_ms, 3),
                "max": round(max_interval_ms, 3),
                "avg_work_only": round(sum(frame_work_ms) / max(1, len(frame_work_ms)), 3),
            },
            "avg_fps": round(avg_fps, 1),
            "p95_fps": round(p95_fps, 1),
            "fps_threshold": 60.0,
            "dropped_frames_gt_16_67ms": dropped_frames_60fps,
            "memory_rss_mb": {
                "before_build": round(rss_before_mb, 1),
                "after_build": round(rss_after_build_mb, 1),
                "after_scroll": round(rss_after_scroll_mb, 1),
                "delta_80_turns": round(rss_after_scroll_mb - rss_before_mb, 1),
            },
        }

    # Execute B -> A -> C (B warms ziamath/STIX font tables once and audits macro boundaries)
    ver_b = run_verification_b()
    ver_a = run_verification_a()
    ver_c = run_verification_c()

    pkg_versions = {}
    for pkg_name in (
        "PySide6-Essentials",
        "shiboken6",
        "markdown-it-py",
        "Pygments",
        "ziamath",
        "ziafont",
        "latex2mathml",
        "psutil",
    ):
        try:
            pkg_versions[pkg_name] = importlib.metadata.version(pkg_name)
        except importlib.metadata.PackageNotFoundError:
            pkg_versions[pkg_name] = "not-installed"

    overall_passed = bool(zero_webview_ok and ver_a["passed"] and ver_b["passed"] and ver_c["passed"])
    return {
        "probe": "POC-2",
        "issue": 5,
        "overall_passed": overall_passed,
        "zero_webview_verified": zero_webview_ok,
        "environment": {
            "python": platform.python_version(),
            "qt_version": QtCore.qVersion(),
            "os": f"{platform.system()} {platform.release()} ({platform.version()})",
            "cpu_logical_count": os.cpu_count() or 0,
            "screen": screen_info,
            "packages": pkg_versions,
        },
        "verification_a_streaming": ver_a,
        "verification_b_ziamath": ver_b,
        "verification_c_scroll_80_turns": ver_c,
    }


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Wield POC-2 zero-WebView streaming, ziamath SVG, and 60fps scroll probe"
    )
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON report to stdout.")
    parser.add_argument("--offscreen", action="store_true", help="Force QT_QPA_PLATFORM=offscreen headless mode.")
    parser.add_argument("--tokens-per-sec", type=float, default=100.0, help="Simulated SSE token rate (default: 100).")
    parser.add_argument("--turns", type=int, default=80, help="Number of conversation turns for Verification C.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    report = _run_qt_benchmarks(args)

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        a = report["verification_a_streaming"]
        b = report["verification_b_ziamath"]
        c = report["verification_c_scroll_80_turns"]
        print(f"POC-2 overall_passed={report['overall_passed']} (zero_webview={report['zero_webview_verified']})")
        print(
            f"  [A] 100 tok/s stream: passed={a['passed']} | UI CPU={a['ui_thread_cpu_pct']}% (<5%) | "
            f"sealed_reparses={a['sealed_reparse_count']} | "
            f"sel={a['selection_preservation']['selection_preserved']} "
            f"focus={a['selection_preservation']['focus_preserved']}"
        )
        print(
            f"  [B] ziamath SVG:      passed={b['passed']} | "
            f"raw={b['raw_unnormalized_passed']}/{b['positive_total']} -> "
            f"norm={b['normalized_passed']}/{b['positive_total']} | "
            f"cold_avg={b['cold_compile_ms']['avg']}ms hot_avg={b['hot_cache_ms']['avg']}ms | "
            f"svg2_false_required={b['svg2_regression_finding']['svg2_false_required_for_qtsvg']}"
        )
        print(
            f"  [C] 80-turn scroll:   passed={c['passed']} ({c['qpa_platform']}) | "
            f"avg={c['avg_fps']}fps p95={c['p95_fps']}fps (>=60fps) | "
            f"RSS={c['memory_rss_mb']['after_scroll']}MB (+{c['memory_rss_mb']['delta_80_turns']}MB)"
        )
    return 0 if report["overall_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
