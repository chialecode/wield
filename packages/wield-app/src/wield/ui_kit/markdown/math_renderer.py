r"""Zero-WebView `ziamath` + `latex2mathml` SVG 1.1 formula compiler with LRU cache.

Enforces POC-2 & `LESSONS.md` invariants:
- Always locks `ziamath.config.svg2 = False` before rendering so output uses SVG 1.1
  `<path>` elements instead of SVG 2 `<symbol>/<use href>` (which Qt 6.12 `QSvgRenderer`
  silently renders as 0 visible pixels!).
- Applies Wield's deterministic AMS/mathtools macro normalizer (`\R`, `\N`, `\Z`, `\Q`, `\C`,
  `dcases`, `rcases`, `flalign*`, `eqnarray*`, starred matrices, `\nicefrac`, `\dd`,
  `\text{...}` escapes) + MathML XML bare `&` sanitizer.
- Detects leaked unknown macros and CJK glyphs (absent in `STIXTwoMath`) so callers can
  safely degrade to a clean copyable monospace badge with zero crashes.
- Strictly zero `PySide6` imports so headless Linux CI tests compile & verify SVG output directly.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import re
import threading
import time
import xml.etree.ElementTree as ET

DEFAULT_MATH_CACHE_SIZE = 512

_STARRED_MATRIX_BEGIN_RE = re.compile(r"\\begin\{([bpBvV]matrix)\*\}(?:\[[^\]]*\])?")
_STARRED_MATRIX_END_RE = re.compile(r"\\end\{([bpBvV]matrix)\*\}")
_RCASES_RE = re.compile(r"\\begin\{rcases\}(.*?)\\end\{rcases\}", re.S)
_EQNARRAY_RE = re.compile(r"\\begin\{eqnarray\*?\}(.*?)\\end\{eqnarray\*?\}", re.S)
_NICEFRAC_RE = re.compile(r"\\nicefrac\{([^{}]+)\}\{([^{}]+)\}")
_TEXT_SPAN_RE = re.compile(r"\\text\{([^{}]*)\}")
_DD_MACRO_RE = re.compile(r"\\dd(?![A-Za-z])")
_BLACKBOARD_SHORTCUT_RE = re.compile(r"\\([RNZQC])(?![A-Za-z])")
_BARE_XML_AMP_RE = re.compile(r"&(?!(?:#\d+|#x[0-9A-Fa-f]+|[A-Za-z][A-Za-z0-9]+);)")
_LEAKED_MACRO_IN_MML_RE = re.compile(r"<m[io][^>]*>\\[A-Za-z]+</m[io]>")
_CJK_CHAR_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3000-\u303f\uff00-\uffef]")
_RGBA_COLOR_RE = re.compile(
    r"^rgba?\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*(?:,\s*[0-9]*\.?[0-9]+\s*)?\)$",
    re.IGNORECASE,
)


def normalize_svg11_color(color_str: str) -> str:
    """Convert any CSS color token (`rgba(...)` / `#RRGGBB` / named) into SVG 1.1 safe syntax.

    Qt 6.12 `QSvgRenderer` silently drops CSS3 `rgba(...)` stroke/fill values (`LESSONS.md`).
    """
    cleaned = color_str.strip()
    if not cleaned:
        return "black"
    match = _RGBA_COLOR_RE.match(cleaned)
    if match:
        r = max(0, min(255, int(match.group(1))))
        g = max(0, min(255, int(match.group(2))))
        b = max(0, min(255, int(match.group(3))))
        return f"rgb({r},{g},{b})"
    return cleaned


def normalize_latex_for_mathml(raw_tex: str) -> tuple[str, tuple[str, ...]]:
    """Deterministic macro normalizer bridging AMS/mathtools gaps in `latex2mathml`.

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

    if _BLACKBOARD_SHORTCUT_RE.search(tex):
        tex = _BLACKBOARD_SHORTCUT_RE.sub(r"\\mathbb{\1}", tex)
        rules.append("blackboard_shortcut_to_mathbb")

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
    """Escape bare `&` emitted by `latex2mathml` (e.g. inside `\\text{100\\% \\& a\\_b}`)."""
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


@dataclass(frozen=True, slots=True)
class CompiledMathResult:
    """Immutable result of compiling a LaTeX expression into SVG 1.1 `<path>` markup."""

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
    """Thread-safe `ziamath` + `latex2mathml` SVG 1.1 compiler with bounded 512-entry LRU cache."""

    def __init__(self, max_cache_entries: int = DEFAULT_MATH_CACHE_SIZE) -> None:
        self._max_entries = max(1, int(max_cache_entries))
        self._lock = threading.Lock()
        self._cache: OrderedDict[tuple[str, str, float, bool], CompiledMathResult] = OrderedDict()
        self.cache_hits: int = 0
        self.cache_misses: int = 0

    @property
    def cache_size(self) -> int:
        with self._lock:
            return len(self._cache)

    def clear_cache(self) -> None:
        with self._lock:
            self._cache.clear()
            self.cache_hits = 0
            self.cache_misses = 0

    def compile_svg(
        self,
        raw_tex: str,
        *,
        color: str = "black",
        size: float = 18.0,
        inline: bool = False,
    ) -> CompiledMathResult:
        """Normalize TeX, compile to SVG 1.1 `<path>` with `svg2=False`, and cache in LRU."""
        t0 = time.perf_counter()
        svg_color = normalize_svg11_color(color)
        normalized_tex, applied_rules = normalize_latex_for_mathml(raw_tex)
        key = (normalized_tex, svg_color.lower(), round(float(size), 2), bool(inline))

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

        if not normalized_tex:
            dt_ms = (time.perf_counter() - t0) * 1000.0
            result = CompiledMathResult(
                ok=False,
                raw_tex=raw_tex,
                normalized_tex="",
                applied_rules=applied_rules,
                compile_ms=dt_ms,
                fallback_reason="empty_tex_expression",
            )
            self._store_cache(key, result)
            return result

        try:
            with self._lock:
                from ziamath.config import config as ziamath_config
                from ziamath.tex import tex2mml
                from ziamath.zmath import Math as ZiamathMath

                # Mandatory LESSONS.md & POC-2 rule: ALWAYS enforce svg2=False before rendering.
                ziamath_config.svg2 = False
                mml_raw = str(tex2mml(normalized_tex, inline=inline))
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
                    root.attrib["mathcolor"] = svg_color
                    obj = ZiamathMath(root, size=float(size))
                    svg = str(obj.svg())
                    w_pt, h_pt = obj.getsize()
                    y_ofst = obj.getyofst()
                    dt_ms = (time.perf_counter() - t0) * 1000.0
                    result = CompiledMathResult(
                        ok=bool(svg),
                        raw_tex=raw_tex,
                        normalized_tex=normalized_tex,
                        applied_rules=applied_rules,
                        svg=svg,
                        width_pt=float(w_pt),
                        height_pt=float(h_pt),
                        y_offset_pt=float(y_ofst),
                        compile_ms=dt_ms,
                        fallback_reason="" if svg else "empty_svg_output",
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

        self._store_cache(key, result)
        return result

    def _store_cache(self, key: tuple[str, str, float, bool], result: CompiledMathResult) -> None:
        with self._lock:
            self._cache[key] = result
            self._cache.move_to_end(key)
            while len(self._cache) > self._max_entries:
                self._cache.popitem(last=False)


_SHARED_COMPILER_LOCK = threading.Lock()
_SHARED_COMPILER: ThreadSafeMathCompiler | None = None


def get_shared_math_compiler() -> ThreadSafeMathCompiler:
    """Return the process-wide lazy `ThreadSafeMathCompiler` singleton (512-entry LRU)."""
    global _SHARED_COMPILER
    with _SHARED_COMPILER_LOCK:
        if _SHARED_COMPILER is None:
            _SHARED_COMPILER = ThreadSafeMathCompiler(max_cache_entries=DEFAULT_MATH_CACHE_SIZE)
        return _SHARED_COMPILER


__all__ = [
    "CompiledMathResult",
    "DEFAULT_MATH_CACHE_SIZE",
    "ThreadSafeMathCompiler",
    "detect_math_render_issues",
    "get_shared_math_compiler",
    "normalize_latex_for_mathml",
    "normalize_svg11_color",
    "sanitize_mathml_xml",
]
