"""Pure-Python Block-Sealed streaming Markdown splitter and `<think>` tag extractor.

Promotes Wield POC-2's verified zero-WebView incremental state machine into reusable
production infrastructure with zero third-party or `PySide6` dependencies so both
Qt UI widgets and headless Linux controllers/tests share identical boundary parsing.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
import re

_CODE_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_ATX_HEADING_RE = re.compile(r"^ {0,3}#{1,6}[ \t]+\S")
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$")

_PARTIAL_OPEN_MARKERS: frozenset[str] = frozenset(
    {"`", "``", "~", "~~", "$", "<", "<t", "<th", "<thi", "<thin", "<think", "\\"}
)
_OPEN_THINK_TAG = "<think>"
_CLOSE_THINK_TAG = "</think>"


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


def _trim_partial_suffix(text: str, tag: str) -> str:
    """Trim any incomplete trailing prefix of `tag` from `text` during live preview."""
    max_k = min(len(text), len(tag) - 1)
    for k in range(max_k, 0, -1):
        if text.endswith(tag[:k]):
            return text[:-k]
    return text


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

    @property
    def is_finished(self) -> bool:
        return self._finished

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
            pending_view = (
                _trim_partial_suffix(self._pending_line, _CLOSE_THINK_TAG)
                if self._state is BlockKind.THINK
                else self._pending_line
            )
            parts = [*self._lines, pending_view] if pending_view else list(self._lines)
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
        if stripped in _PARTIAL_OPEN_MARKERS:
            return None
        if stripped.startswith(_OPEN_THINK_TAG):
            kind = BlockKind.THINK
            preview = _trim_partial_suffix(stripped[len(_OPEN_THINK_TAG) :], _CLOSE_THINK_TAG)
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
            close_idx = line.find(_CLOSE_THINK_TAG)
            if close_idx != -1:
                before = line[:close_idx]
                after = line[close_idx + len(_CLOSE_THINK_TAG) :]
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
        if stripped.startswith(_OPEN_THINK_TAG):
            rest = stripped[len(_OPEN_THINK_TAG) :]
            close_idx = rest.find(_CLOSE_THINK_TAG)
            if close_idx != -1:
                inner = rest[:close_idx]
                after = rest[close_idx + len(_CLOSE_THINK_TAG) :]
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
        if stripped.startswith((_OPEN_THINK_TAG, "$$", r"\[")):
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
        if self._state is BlockKind.THINK and _CLOSE_THINK_TAG in self._pending_line:
            idx = self._pending_line.find(_CLOSE_THINK_TAG)
            before = self._pending_line[:idx]
            after = self._pending_line[idx + len(_CLOSE_THINK_TAG) :]
            if before:
                self._lines.append(before)
            self._seal_active(newly_sealed)
            self._pending_line = after.lstrip("\n")
        elif self._state is None and _OPEN_THINK_TAG in self._pending_line and _CLOSE_THINK_TAG in self._pending_line:
            stripped = self._pending_line.lstrip()
            if stripped.startswith(_OPEN_THINK_TAG):
                rest = stripped[len(_OPEN_THINK_TAG) :]
                idx = rest.find(_CLOSE_THINK_TAG)
                if idx != -1:
                    self._emit_immediate_sealed(BlockKind.THINK, rest[:idx], newly_sealed)
                    self._pending_line = rest[idx + len(_CLOSE_THINK_TAG) :]

    def feed(self, chunk: str) -> SplitterDelta:
        """Feed an arbitrary SSE text chunk and return newly sealed blocks + active tail."""
        if self._finished:
            raise RuntimeError("StreamingBlockSplitter.feed() called after finish()")
        if not chunk:
            return SplitterDelta((), self._last_active_snapshot, False)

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


class StreamingThinkTagExtractor:
    """Incremental `<think>...</think>` splitter for models embedding reasoning in `content`.

    Safely buffers partial opening/closing tag prefixes across arbitrary token boundaries
    while ignoring `<think>` markers inside fenced code blocks (`` ``` `` / `~~~`).
    """

    def __init__(self) -> None:
        self._in_think: bool = False
        self._buf: str = ""
        self._in_code_fence: bool = False
        self._fence_char: str = ""
        self._fence_len: int = 0
        self._line_buf: str = ""

    @property
    def in_think(self) -> bool:
        return self._in_think

    def _update_fence_state(self, emitted_content: str) -> None:
        """Track fenced code blocks on emitted prose so `<think>` in code stays verbatim."""
        if not emitted_content:
            return
        combined = self._line_buf + emitted_content
        while "\n" in combined:
            line, combined = combined.split("\n", 1)
            stripped = line.strip()
            if self._in_code_fence:
                if (
                    stripped
                    and len(stripped) >= self._fence_len
                    and set(stripped) == {self._fence_char}
                    and len(line) - len(line.lstrip(" ")) <= 3
                ):
                    self._in_code_fence = False
                    self._fence_char = ""
                    self._fence_len = 0
            else:
                m = _CODE_FENCE_OPEN_RE.match(line)
                if m is not None:
                    fence = m.group(1)
                    info = m.group(2).strip()
                    if not (fence[0] == "`" and "`" in info):
                        self._in_code_fence = True
                        self._fence_char = fence[0]
                        self._fence_len = len(fence)
        self._line_buf = combined

    @staticmethod
    def _partial_tag_tail_len(text: str, tag: str) -> int:
        max_k = min(len(text), len(tag) - 1)
        for k in range(max_k, 0, -1):
            if text.endswith(tag[:k]):
                return k
        return 0

    def feed(self, chunk: str) -> tuple[str, str]:
        """Consume `chunk` and return `(content_delta, reasoning_delta)`."""
        if not chunk:
            return "", ""

        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        buf = self._buf + chunk
        self._buf = ""

        while buf:
            if self._in_think:
                close_idx = buf.find(_CLOSE_THINK_TAG)
                if close_idx != -1:
                    if close_idx > 0:
                        reasoning_parts.append(buf[:close_idx])
                    buf = buf[close_idx + len(_CLOSE_THINK_TAG) :]
                    self._in_think = False
                    # Swallow a single leading newline immediately after `</think>` for clean prose start.
                    if buf.startswith("\r\n"):
                        buf = buf[2:]
                    elif buf.startswith("\n"):
                        buf = buf[1:]
                    continue
                tail_len = self._partial_tag_tail_len(buf, _CLOSE_THINK_TAG)
                if tail_len > 0:
                    if len(buf) > tail_len:
                        reasoning_parts.append(buf[:-tail_len])
                    self._buf = buf[-tail_len:]
                else:
                    reasoning_parts.append(buf)
                break

            # Not inside <think>
            if self._in_code_fence:
                # Scan line-by-line until fence closes so code blocks never trigger <think>.
                nl_idx = buf.find("\n")
                if nl_idx == -1:
                    content_parts.append(buf)
                    self._update_fence_state(buf)
                    break
                segment = buf[: nl_idx + 1]
                content_parts.append(segment)
                self._update_fence_state(segment)
                buf = buf[nl_idx + 1 :]
                continue

            open_idx = buf.find(_OPEN_THINK_TAG)
            if open_idx != -1:
                before = buf[:open_idx]
                if before:
                    # Check if a code fence opened inside `before` before `<think>`!
                    self._update_fence_state(before)
                    content_parts.append(before)
                    if self._in_code_fence:
                        # The `<think>` occurred inside a newly opened code fence; emit literally.
                        literal = _OPEN_THINK_TAG
                        content_parts.append(literal)
                        self._update_fence_state(literal)
                        buf = buf[open_idx + len(_OPEN_THINK_TAG) :]
                        continue
                self._in_think = True
                buf = buf[open_idx + len(_OPEN_THINK_TAG) :]
                if buf.startswith("\r\n"):
                    buf = buf[2:]
                elif buf.startswith("\n"):
                    buf = buf[1:]
                continue

            tail_len = self._partial_tag_tail_len(buf, _OPEN_THINK_TAG)
            if tail_len > 0:
                emit = buf[:-tail_len]
                if emit:
                    content_parts.append(emit)
                    self._update_fence_state(emit)
                self._buf = buf[-tail_len:]
            else:
                content_parts.append(buf)
                self._update_fence_state(buf)
            break

        return "".join(content_parts), "".join(reasoning_parts)

    def finish(self) -> tuple[str, str]:
        """Flush any buffered partial tag tail at end of stream."""
        rem = self._buf
        self._buf = ""
        if not rem:
            return "", ""
        if self._in_think:
            return "", rem
        self._update_fence_state(rem)
        return rem, ""


def extract_think_content(text: str) -> tuple[str, str]:
    """Convenience helper splitting a complete string into `(clean_content, reasoning_content)`."""
    extractor = StreamingThinkTagExtractor()
    c1, r1 = extractor.feed(text)
    c2, r2 = extractor.finish()
    return (c1 + c2).strip(), (r1 + r2).strip()


class FrameThrottledCoalescer:
    """33ms (~30Hz) / >=512-char immediate-flush SSE chunk coalescer."""

    def __init__(self, interval_ms: float = 33.0, max_chars: int = 512) -> None:
        self.interval_s: float = max(0.001, float(interval_ms) / 1000.0)
        self.max_chars: int = max(1, int(max_chars))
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
        # Inline $ ... $ (reject $$ and currency amounts like "$5 and $10")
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
                    if not (inner and inner[0].isdigit() and " " in inner and not any(c in inner for c in r"\^_=+-*/")):
                        flush_text()
                        out.append(("math", inner))
                        i = found_close + 1
                        continue
        buf.append(ch)
        i += 1

    flush_text()
    return out


__all__ = [
    "BlockKind",
    "FrameThrottledCoalescer",
    "RenderBlock",
    "SplitterDelta",
    "StreamingBlockSplitter",
    "StreamingThinkTagExtractor",
    "extract_think_content",
    "split_inline_math",
]
