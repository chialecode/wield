"""Pure-Python offline unit tests for POC-2 Block-Sealed parser & TeX macro normalizer.

Zero Qt / zero third-party heavy dependencies so this suite runs identically under
`ubuntu-24.04` CI (`python -B scripts/check.py --ci`) and Windows `--quick`.
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError
import importlib.util
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
PROBE_PATH = REPO_ROOT / "probes" / "poc_2_streaming_markdown_ziamath.py"


def _load_probe_module() -> Any:
    """Load `probes/poc_2_streaming_markdown_ziamath.py` dynamically with zero heavy deps."""
    mod_name = "wield_poc_2_probe_under_test"
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, PROBE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


def test_probe_module_imports_cleanly_without_qt_or_heavy_dependencies() -> None:
    mod = _load_probe_module()
    assert hasattr(mod, "StreamingBlockSplitter")
    assert hasattr(mod, "normalize_latex_for_mathml")
    # Importing the pure-Python core in a fresh interpreter must never pull Qt, WebView, or heavy deps.
    code = (
        "import importlib.util, sys\n"
        f"spec = importlib.util.spec_from_file_location('poc2_probe_check', {str(PROBE_PATH)!r})\n"
        "assert spec is not None and spec.loader is not None\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "sys.modules['poc2_probe_check'] = mod\n"
        "spec.loader.exec_module(mod)\n"
        "for heavy in ('PySide6', 'PySide6.QtWebEngineWidgets', 'ziamath', 'latex2mathml', 'markdown_it'):\n"
        "    assert heavy not in sys.modules, f'eager heavy import: {heavy}'\n"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"Probe eager-import check failed:\n{proc.stdout}\n{proc.stderr}"


def test_block_sealed_splits_all_block_types_and_preserves_immutability() -> None:
    mod = _load_probe_module()
    BlockKind = mod.BlockKind
    splitter = mod.StreamingBlockSplitter()

    sample = (
        "# Heading Title\n"
        "<think>\nStep 1: check VRAM.\nStep 2: seal block.\n</think>\n"
        "Intro paragraph line 1\n"
        "line 2 with $E = mc^2$.\n\n"
        "```python\n"
        "def f(x):\n"
        "    # $$ not math inside code $$\n"
        "    # <think> not think inside code </think>\n"
        "    return x + 1\n"
        "```\n\n"
        "$$\n"
        r"A = \begin{bmatrix} a & b \\ c & d \end{bmatrix}"
        "\n$$\n\n"
        "| Col A | Col B |\n"
        "| :--- | :---: |\n"
        "| 1 | 2 |\n\n"
        "Closing paragraph."
    )

    seen_sealed_ids: list[int] = []
    for tok in mod.tokenize_for_sse_simulation(sample):
        delta = splitter.feed(tok)
        for sb in delta.sealed_blocks:
            assert sb.sealed is True
            assert sb.block_id not in seen_sealed_ids
            seen_sealed_ids.append(sb.block_id)
    end_delta = splitter.finish()
    for sb in end_delta.sealed_blocks:
        assert sb.sealed is True
        assert sb.block_id not in seen_sealed_ids
        seen_sealed_ids.append(sb.block_id)

    blocks = splitter.sealed_blocks
    assert splitter.sealed_count == len(blocks) == 7
    assert [b.kind for b in blocks] == [
        BlockKind.PARAGRAPH,
        BlockKind.THINK,
        BlockKind.PARAGRAPH,
        BlockKind.CODE,
        BlockKind.MATH,
        BlockKind.TABLE,
        BlockKind.PARAGRAPH,
    ]
    assert blocks[0].content == "# Heading Title"
    assert "Step 1: check VRAM." in blocks[1].content
    assert blocks[3].language == "python"
    assert "$$ not math inside code $$" in blocks[3].content
    assert "<think> not think inside code </think>" in blocks[3].content
    assert r"\begin{bmatrix}" in blocks[4].content
    assert "| Col A | Col B |" in blocks[5].content
    assert blocks[6].content == "Closing paragraph."
    assert seen_sealed_ids == sorted(seen_sealed_ids)

    # Sealed blocks must be immutable frozen dataclasses.
    first_block: Any = blocks[0]
    with pytest.raises(FrozenInstanceError):
        first_block.content = "mutated"

    with pytest.raises(RuntimeError):
        splitter.feed("extra after finish")


@pytest.mark.parametrize("chunk_size", [1, 2, 3, 7, 19])
def test_block_sealed_chunk_boundary_invariance(chunk_size: int) -> None:
    """Feeding the exact same document at arbitrary chunk sizes yields identical sealed blocks."""
    mod = _load_probe_module()
    doc = mod.STREAM_DOCUMENT_SAMPLE

    # Reference parse via whole document
    ref = mod.StreamingBlockSplitter()
    ref.feed(doc)
    ref.finish()
    ref_sig = [(b.kind, b.language, b.content, b.unclosed) for b in ref.sealed_blocks]

    # Chunked parse with CRLF injection to verify cross-chunk \r + \n handling too
    crlf_doc = doc.replace("\n", "\r\n")
    chunked = mod.StreamingBlockSplitter()
    for i in range(0, len(crlf_doc), chunk_size):
        chunked.feed(crlf_doc[i : i + chunk_size])
    chunked.finish()
    chunked_sig = [(b.kind, b.language, b.content, b.unclosed) for b in chunked.sealed_blocks]

    assert chunked_sig == ref_sig
    assert len(chunked.sealed_blocks) >= 10


def test_block_sealed_inline_think_and_bracket_math_and_unclosed_eof() -> None:
    mod = _load_probe_module()
    BlockKind = mod.BlockKind

    # Mid-chunk </think> immediately followed by answer text + single-line $$ and \[...\]
    s1 = mod.StreamingBlockSplitter()
    for piece in ("<thi", "nk>fast ", "thought</thi", "nk>Answer!\n\n", "$$E=mc^2$$\n", r"\[x+y=z\]", "\n"):
        s1.feed(piece)
    s1.finish()
    assert [(b.kind, b.content, b.unclosed) for b in s1.sealed_blocks] == [
        (BlockKind.THINK, "fast thought", False),
        (BlockKind.PARAGRAPH, "Answer!", False),
        (BlockKind.MATH, "E=mc^2", False),
        (BlockKind.MATH, "x+y=z", False),
    ]

    # Unclosed math block at EOF must be flagged `unclosed=True` for safe monospace fallback.
    s2 = mod.StreamingBlockSplitter()
    s2.feed("$$\n\\frac{a}{")
    end2 = s2.finish()
    assert len(end2.sealed_blocks) == 1
    assert end2.sealed_blocks[0].kind is BlockKind.MATH
    assert end2.sealed_blocks[0].unclosed is True

    # Unclosed code fence at EOF must also flag `unclosed=True`.
    s3 = mod.StreamingBlockSplitter()
    s3.feed('~~~json\n{"a": 1')
    end3 = s3.finish()
    assert len(end3.sealed_blocks) == 1
    assert end3.sealed_blocks[0].kind is BlockKind.CODE
    assert end3.sealed_blocks[0].language == "json"
    assert end3.sealed_blocks[0].unclosed is True


def test_immediate_sealed_blocks_reuse_preallocated_active_id_zero_orphans() -> None:
    """Single-line immediate-sealed blocks spanning >=2 chunks must never orphan an active_id."""
    mod = _load_probe_module()
    BlockKind = mod.BlockKind

    # 1. Explicit multi-chunk single-line ATX heading, $$...$$, \[...\], and <think>...</think>
    #    (both newline-terminated and mid-line </think> followed immediately by answer text).
    chunk_sequences: list[tuple[str, list[str], list[Any]]] = [
        ("atx_heading", ["# Wield ", "Streaming ", "Title\n"], [BlockKind.PARAGRAPH]),
        ("single_line_dollars", ["$$E = ", "mc^2", "$$\n"], [BlockKind.MATH]),
        ("single_line_brackets", [r"\[x + ", r"y = z", "\\]\n"], [BlockKind.MATH]),
        ("single_line_think_nl", ["<think>fast ", "plan", "</think>\n"], [BlockKind.THINK]),
        (
            "single_line_think_inline_tail",
            ["<think>quick ", "note", "</think>Answer", "!\n"],
            [BlockKind.THINK, BlockKind.PARAGRAPH],
        ),
        (
            "stream_document_3tok_batches",
            [
                "".join(mod.tokenize_for_sse_simulation(mod.STREAM_DOCUMENT_SAMPLE)[i : i + 3])
                for i in range(0, len(mod.tokenize_for_sse_simulation(mod.STREAM_DOCUMENT_SAMPLE)), 3)
            ],
            [],
        ),
    ]

    for label, chunks, expected_kinds in chunk_sequences:
        splitter = mod.StreamingBlockSplitter()
        active_ids: set[int] = set()
        sealed_ids: set[int] = set()
        for chunk in chunks:
            delta = splitter.feed(chunk)
            for sb in delta.sealed_blocks:
                assert sb.block_id not in sealed_ids, f"{label}: duplicate sealed id {sb.block_id}"
                sealed_ids.add(sb.block_id)
            if delta.active_block is not None:
                active_ids.add(delta.active_block.block_id)
        end_delta = splitter.finish()
        for sb in end_delta.sealed_blocks:
            assert sb.block_id not in sealed_ids, f"{label}: duplicate sealed id {sb.block_id}"
            sealed_ids.add(sb.block_id)

        orphans = active_ids - sealed_ids
        assert orphans == set(), f"{label}: orphaned active_ids={sorted(orphans)}, sealed_ids={sorted(sealed_ids)}"
        assert sealed_ids == set(range(1, len(sealed_ids) + 1)), f"{label}: non-contiguous sealed_ids={sealed_ids}"
        if expected_kinds:
            assert [b.kind for b in splitter.sealed_blocks] == expected_kinds


def test_frame_throttled_coalescer_33ms_and_512_char_threshold() -> None:
    mod = _load_probe_module()
    c = mod.FrameThrottledCoalescer(interval_ms=33.0, max_chars=512)

    assert c.push("hel", 1.000) is None
    assert c.push("lo ", 1.015) is None
    assert c.push("world", 1.034) == "hello world"
    assert c.flush_count == 1

    # Exceeding 512 chars forces immediate flush even within 1ms.
    big = "x" * 520
    assert c.push(big, 1.035) == big
    assert c.flush_count == 2

    # Remaining buffered bytes drain on explicit flush().
    assert c.push("tail", 1.040) is None
    assert c.flush(1.045) == "tail"
    assert c.flush(1.050) is None


def test_tex_macro_normalizer_and_mathml_sanitizer_and_issue_detector() -> None:
    mod = _load_probe_module()

    norm1, rules1 = mod.normalize_latex_for_mathml(
        r"$$f(x) = \begin{dcases} \frac{1}{x} & x > 0 \\ 0 & x \le 0 \end{dcases}$$"
    )
    assert r"\begin{cases}" in norm1 and r"\end{cases}" in norm1
    assert "strip_display_dollars" in rules1
    assert "dcases_to_cases" in rules1

    norm2, rules2 = mod.normalize_latex_for_mathml(r"\begin{rcases} x = 1 \\ y = 2 \end{rcases}")
    assert r"\left." in norm2 and r"\right\}" in norm2
    assert "rcases_to_right_brace_matrix" in rules2

    norm3, rules3 = mod.normalize_latex_for_mathml(r"\begin{bmatrix*}[r] -1 & 2 \\ 3 & -4 \end{bmatrix*}")
    assert r"\begin{bmatrix}" in norm3 and r"\end{bmatrix}" in norm3
    assert "bmatrix*" not in norm3
    assert "starred_matrix_to_standard" in rules3

    norm4, rules4 = mod.normalize_latex_for_mathml(r"\begin{flalign*} a &= b \\ c &= d \end{flalign*}")
    assert r"\begin{align*}" in norm4 and r"\end{align*}" in norm4
    assert "flalign_to_align_star" in rules4

    norm5, rules5 = mod.normalize_latex_for_mathml(r"\begin{eqnarray*} a &=& b \\ c &=& d \end{eqnarray*}")
    assert r"\begin{align*}" in norm5 and "&=" in norm5 and "&=&" not in norm5
    assert "eqnarray_to_align_star" in rules5

    # \dd converts to \mathrm{d} without corrupting \ddots.
    norm6, rules6 = mod.normalize_latex_for_mathml(r"\int_0^1 \nicefrac{x^2}{2} \, \dd x + \ddots")
    assert r"\frac{x^2}{2}" in norm6
    assert r"\mathrm{d} x" in norm6
    assert r"\ddots" in norm6
    assert "nicefrac_to_frac" in rules6 and "dd_to_mathrm_d" in rules6

    norm7, rules7 = mod.normalize_latex_for_mathml(r"\text{100\% accuracy \& a\_b}")
    assert r"100% accuracy \& a_b" in norm7
    assert "unescape_text_percent_underscore" in rules7

    sanitized = mod.sanitize_mathml_xml(r"<math><mtext>a&#x000A0;\&&#x000A0;b & c &lt; d</mtext></math>")
    assert sanitized == "<math><mtext>a&#x000A0;&amp;&#x000A0;b &amp; c &lt; d</mtext></math>"

    assert "leaked_unknown_macro_in_mathml" in mod.detect_math_render_issues(
        r"\foo{x}",
        r"<math><mi>\foo</mi></math>",
    )
    assert "cjk_notdef_in_stix_math_font" in mod.detect_math_render_issues(
        r"\text{损失} = x^2",
        "<math><mtext>损失</mtext></math>",
    )
    assert mod.detect_math_render_issues(r"E = mc^2", "<math><mi>E</mi></math>") == []


def test_split_inline_math_preserves_code_spans_escaped_dollars_and_currency() -> None:
    mod = _load_probe_module()
    text = r"Cost is \$5 or `$x^2$` code, math is $E = mc^2$ and \(\alpha + \beta\), budget $10 and $20."
    segs = mod.split_inline_math(text)
    math_segs = [val for kind, val in segs if kind == "math"]
    assert math_segs == ["E = mc^2", r"\alpha + \beta"]
    rejoined_text = "".join(val for kind, val in segs if kind == "text")
    assert "`$x^2$`" in rejoined_text
    assert r"\$5" in rejoined_text
    assert "$10 and $20" in rejoined_text
