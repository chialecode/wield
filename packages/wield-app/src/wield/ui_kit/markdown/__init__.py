"""Reusable native zero-WebView streaming Markdown & Math rendering kit (`wield.ui_kit.markdown`).

Keeps `__init__.py` strictly free of eager `PySide6` imports so headless controllers and
pure-Python Linux CI tests can import `splitter` and `math_renderer` without Qt GUI libs.
Import Qt block widgets directly from `wield.ui_kit.markdown.blocks`.
"""

from __future__ import annotations

from wield.ui_kit.markdown.math_renderer import (
    DEFAULT_MATH_CACHE_SIZE,
    CompiledMathResult,
    ThreadSafeMathCompiler,
    detect_math_render_issues,
    get_shared_math_compiler,
    normalize_latex_for_mathml,
    normalize_svg11_color,
    sanitize_mathml_xml,
)
from wield.ui_kit.markdown.splitter import (
    BlockKind,
    FrameThrottledCoalescer,
    RenderBlock,
    SplitterDelta,
    StreamingBlockSplitter,
    StreamingThinkTagExtractor,
    extract_think_content,
    split_inline_math,
)

__all__ = [
    "BlockKind",
    "CompiledMathResult",
    "DEFAULT_MATH_CACHE_SIZE",
    "FrameThrottledCoalescer",
    "RenderBlock",
    "SplitterDelta",
    "StreamingBlockSplitter",
    "StreamingThinkTagExtractor",
    "ThreadSafeMathCompiler",
    "detect_math_render_issues",
    "extract_think_content",
    "get_shared_math_compiler",
    "normalize_latex_for_mathml",
    "normalize_svg11_color",
    "sanitize_mathml_xml",
    "split_inline_math",
]
