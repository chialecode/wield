r"""Unit and isolated offscreen Qt GUI tests for `wield.ui_kit.markdown`.

Verifies:
- Pure-Python `StreamingBlockSplitter`, `StreamingThinkTagExtractor`, `FrameThrottledCoalescer`,
  `split_inline_math`, and `ThreadSafeMathCompiler` (zero top-level `PySide6` imports!).
- `ziamath.config.svg2 = False` enforcement, AMS macro normalizer (`\R`, `\mathbb`, `\text`,
  `dcases`, `rcases`, `bmatrix*`, `\nicefrac`, `\dd`, `\&`), 512-entry LRU cache hits, and
  graceful fallback on CJK/invalid TeX.
- Zero `#RRGGBB` hex literals across `wield/ui_kit/markdown/*.py`.
- Real `PySide6-Essentials` offscreen rendering in an isolated subprocess: non-zero visible
  pixel verification for `ziamath` SVG 1.1 on Dark & Light themes, `CodeBlockWidget` copy +
  wrap + Pygments highlight preserving selection, `ThinkingBlockWidget` collapse/expand, and
  `MarkdownMessageWidget` 33ms streaming coalescing with `WA_StaticContents`.
"""

from __future__ import annotations

import ast
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest

from wield.ui_kit.markdown.math_renderer import (
    ThreadSafeMathCompiler,
    normalize_latex_for_mathml,
    normalize_svg11_color,
    sanitize_mathml_xml,
)
from wield.ui_kit.markdown.splitter import (
    BlockKind,
    FrameThrottledCoalescer,
    StreamingBlockSplitter,
    StreamingThinkTagExtractor,
    extract_think_content,
    split_inline_math,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
MARKDOWN_PKG_DIR = REPO_ROOT / "packages" / "wield-app" / "src" / "wield" / "ui_kit" / "markdown"
_HEX_LITERAL_RE = re.compile(r"#[0-9a-fA-F]{6}\b")
_SKIP_NO_EGL_EXIT_CODE = 77


def test_markdown_pure_python_modules_have_zero_pyside6_and_zero_hex_literals() -> None:
    assert "PySide6" not in sys.modules
    for fname in ("__init__.py", "splitter.py", "math_renderer.py", "blocks.py"):
        fpath = MARKDOWN_PKG_DIR / fname
        source = fpath.read_text(encoding="utf-8")
        # Strip docstrings/comments when checking hex literals? Better: zero `#RRGGBB` in entire file!
        assert _HEX_LITERAL_RE.findall(source) == [], f"Hardcoded #RRGGBB literal found in {fname}"
        if fname != "blocks.py":
            tree = ast.parse(source, filename=str(fpath))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        assert not alias.name.lower().startswith("pyside6"), f"PySide6 import in {fname}"
                elif isinstance(node, ast.ImportFrom):
                    mod = (node.module or "").lower()
                    assert not mod.startswith("pyside6"), f"PySide6 import in {fname}"


def test_streaming_block_splitter_incremental_char_by_char() -> None:
    sample = (
        "# 架构说明\n\n"
        "<think>\n先分析需求\n再给出代码\n</think>\n"
        "下面是 **Python** 示例与公式 $E = mc^2$：\n\n"
        "```python\n"
        "# <think> inside code stays verbatim\n"
        "x = 1 + 2\n"
        "```\n\n"
        "$$\n"
        r"A = \begin{bmatrix} 1 & 2 \\ 3 & 4 \end{bmatrix}"
        "\n$$\n\n"
        "| 引擎 | 许可 |\n"
        "| :--- | :--- |\n"
        "| ziamath | MIT |\n"
        "| Pygments | BSD |\n\n"
        "结尾段落。"
    )

    splitter = StreamingBlockSplitter()
    seen_sealed_ids: list[int] = []
    for ch in sample:
        delta = splitter.feed(ch)
        for blk in delta.sealed_blocks:
            assert blk.sealed is True
            assert blk.block_id not in seen_sealed_ids
            seen_sealed_ids.append(blk.block_id)
    end_delta = splitter.finish()
    for blk in end_delta.sealed_blocks:
        seen_sealed_ids.append(blk.block_id)

    blocks = splitter.sealed_blocks
    kinds = [b.kind for b in blocks]
    assert kinds == [
        BlockKind.PARAGRAPH,  # heading
        BlockKind.THINK,
        BlockKind.PARAGRAPH,
        BlockKind.CODE,
        BlockKind.MATH,
        BlockKind.TABLE,
        BlockKind.PARAGRAPH,
    ]
    code_blk = blocks[3]
    assert code_blk.language == "python"
    assert "<think> inside code stays verbatim" in code_blk.content
    assert "x = 1 + 2" in code_blk.content
    assert "先分析需求" in blocks[1].content
    assert r"\begin{bmatrix}" in blocks[4].content
    assert "| ziamath | MIT |" in blocks[5].content
    assert blocks[6].content == "结尾段落。"


def test_streaming_think_tag_extractor_char_by_char_and_code_fence_safety() -> None:
    raw = "<think>\n第一步推理\n第二步验证\n</think>\n最终回答如下：\n```xml\n<think>literal inside code</think>\n```\n"
    extractor = StreamingThinkTagExtractor()
    c_acc: list[str] = []
    r_acc: list[str] = []
    for ch in raw:
        c, r = extractor.feed(ch)
        if c:
            c_acc.append(c)
        if r:
            r_acc.append(r)
    fc, fr = extractor.finish()
    c_acc.append(fc)
    r_acc.append(fr)

    content = "".join(c_acc)
    reasoning = "".join(r_acc)
    assert "第一步推理" in reasoning
    assert "第二步验证" in reasoning
    assert "最终回答如下" in content
    assert "<think>literal inside code</think>" in content
    assert "literal inside code" not in reasoning

    clean_c, clean_r = extract_think_content("<think>思考</think>正文")
    assert clean_r == "思考"
    assert clean_c == "正文"


def test_frame_coalescer_and_inline_math_splitter() -> None:
    coalescer = FrameThrottledCoalescer(interval_ms=33.0, max_chars=16)
    assert coalescer.push("hello", 1.000) is None
    assert coalescer.push(" world", 1.010) is None
    flushed = coalescer.push("!", 1.040)
    assert flushed == "hello world!"
    assert coalescer.flush_count == 1

    # Immediate flush on max_chars
    big = coalescer.push("x" * 20, 1.045)
    assert big == "x" * 20

    segs = split_inline_math(r"Price is \$5 and `$x$` is code, while $E=mc^2$ and \(\alpha+\beta\) are math.")
    math_parts = [val for kind, val in segs if kind == "math"]
    assert math_parts == ["E=mc^2", r"\alpha+\beta"]


def test_math_renderer_svg2_false_macros_lru_cache_and_safe_fallback() -> None:
    from ziamath.config import config as ziamath_config

    norm_r, rules_r = normalize_latex_for_mathml(r"x \in \R^n, \; \nicefrac{1}{2} \dd x")
    assert r"\mathbb{R}" in norm_r
    assert r"\frac{1}{2}" in norm_r
    assert r"\mathrm{d}" in norm_r
    assert "blackboard_shortcut_to_mathbb" in rules_r
    assert "nicefrac_to_frac" in rules_r
    assert "dd_to_mathrm_d" in rules_r

    norm_dcases, rules_dcases = normalize_latex_for_mathml(r"\begin{dcases} 1 & x>0 \\ 0 & x\le 0 \end{dcases}")
    assert r"\begin{cases}" in norm_dcases
    assert "dcases_to_cases" in rules_dcases

    assert "&amp;" in sanitize_mathml_xml(r"<mtext>100% & a_b</mtext>")
    assert normalize_svg11_color("rgba(243, 243, 243, 0.9)") == "rgb(243,243,243)"

    compiler = ThreadSafeMathCompiler(max_cache_entries=512)
    # Force svg2=True externally to confirm compiler ALWAYS locks svg2=False before render!
    ziamath_config.svg2 = True
    res1 = compiler.compile_svg(
        r"x \in \R^n, \; A = \begin{bmatrix*}[r] -1 & 2 \\ 3 & -4 \end{bmatrix*}", color="rgb(243,243,243)"
    )
    assert ziamath_config.svg2 is False
    assert res1.ok is True
    assert res1.from_cache is False
    assert "<svg" in res1.svg
    assert "<path" in res1.svg
    assert "<symbol" not in res1.svg

    # LRU cache hit
    res2 = compiler.compile_svg(
        r"x \in \R^n, \; A = \begin{bmatrix*}[r] -1 & 2 \\ 3 & -4 \end{bmatrix*}", color="rgb(243,243,243)"
    )
    assert res2.ok is True
    assert res2.from_cache is True
    assert compiler.cache_hits == 1

    # Invalid TeX & CJK graceful fallback (zero exceptions!)
    bad_tex = compiler.compile_svg(r"\frac{a}{", color="rgb(26,26,26)")
    assert bad_tex.ok is False
    assert bad_tex.fallback_reason != ""

    cjk_tex = compiler.compile_svg(r"\text{损失函数} = x^2", color="rgb(26,26,26)")
    assert cjk_tex.ok is False
    assert "cjk_notdef_in_stix_math_font" in cjk_tex.fallback_reason


def _exec_gui_case_in_subprocess(func_name: str, tmp_path: Path) -> None:
    code = (
        "import os, sys\n"
        "from pathlib import Path\n"
        "os.environ['WIELD_QUIET'] = '1'\n"
        "os.environ['QT_QPA_PLATFORM'] = 'offscreen'\n"
        "try:\n"
        "    import PySide6.QtWidgets\n"
        "except ImportError as exc:\n"
        "    if sys.platform != 'win32' and 'libEGL' in str(exc):\n"
        f"        sys.exit({_SKIP_NO_EGL_EXIT_CODE})\n"
        "    raise\n"
        "from tests.unit import test_markdown_blocks as mod\n"
        f"mod.{func_name}(Path(sys.argv[1]))\n"
    )
    env = os.environ.copy()
    env["WIELD_QUIET"] = "1"
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["PYTHONPATH"] = str(REPO_ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    proc = subprocess.run(
        [sys.executable, "-c", code, str(tmp_path)],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    if proc.returncode == _SKIP_NO_EGL_EXIT_CODE:
        pytest.skip("Headless Linux environment lacks libEGL.so.1 for PySide6 offscreen GUI test")
    assert proc.returncode == 0, (
        f"GUI subprocess failed (rc={proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )


def _count_visible_pixels(img: object) -> int:
    from PySide6.QtGui import QImage

    assert isinstance(img, QImage)
    if img.isNull() or img.width() <= 0 or img.height() <= 0:
        return 0
    raw = bytes(img.constBits())
    bpl = img.bytesPerLine()
    visible = 0
    for y in range(img.height()):
        row_off = y * bpl
        for x in range(img.width()):
            if raw[row_off + x * 4 + 3] > 20:
                visible += 1
    return visible


def _gui_case_markdown_blocks_e2e(_tmp_path: Path) -> None:
    from PySide6.QtCore import QCoreApplication, Qt
    from PySide6.QtGui import QTextCursor
    from PySide6.QtWidgets import QApplication

    from wield.platform import NullWindowChromeBackend
    from wield.ui_kit.markdown.blocks import (
        CodeBlockWidget,
        MarkdownMessageWidget,
        MathBlockWidget,
        ThinkingBlockWidget,
        render_math_svg_to_image,
        to_svg11_color,
    )
    from wield.ui_kit.theme import WieldTheme

    app = QApplication.instance()
    if app is None:
        app = QApplication([sys.argv[0]])
    assert isinstance(app, QApplication)

    dark_theme = WieldTheme(mode="dark", chrome_backend=NullWindowChromeBackend())
    light_theme = WieldTheme(mode="light", chrome_backend=NullWindowChromeBackend())

    # 1. Verify ziamath svg2=False renders >0 visible pixels on Dark and Light theme tokens
    compiler = ThreadSafeMathCompiler()
    for th in (dark_theme, light_theme):
        color = to_svg11_color(th.tokens.text_primary)
        res = compiler.compile_svg(r"A = \begin{bmatrix} a & b \\ c & d \end{bmatrix}", color=color, size=18.0)
        assert res.ok is True
        img = render_math_svg_to_image(res.svg, res.width_pt, res.height_pt, dpr=1.5)
        assert not img.isNull()
        assert _count_visible_pixels(img) > 100

    # 2. MathBlockWidget: valid formula + invalid/CJK TeX fallback
    math_ok = MathBlockWidget(dark_theme, compiler=compiler)
    math_ok.seal_math(r"E = mc^2", sync=True)
    assert math_ok.compiled_ok is True
    assert math_ok.fallback_used is False

    math_bad = MathBlockWidget(dark_theme, compiler=compiler)
    math_bad.seal_math(r"\frac{a}{", sync=True)
    assert math_bad.compiled_ok is False
    assert math_bad.fallback_used is True

    # 3. CodeBlockWidget: streaming -> seal -> copy button -> wrap toggle -> selection preserved
    copied: list[str] = []
    code_w = CodeBlockWidget(dark_theme, language="python", clipboard_copier=copied.append)
    assert code_w.editor.isUndoRedoEnabled() is False
    code_w.update_code("def add(a: int, b: int) -> int:\n")
    code_w.seal_code("def add(a: int, b: int) -> int:\n    return a + b\n", highlight_sync=True)
    assert code_w.is_sealed is True
    assert code_w.testAttribute(Qt.WidgetAttribute.WA_StaticContents) is True

    # Verify user text selection survives re-applying highlight spans!
    sel_cur = code_w.editor.textCursor()
    sel_cur.setPosition(4)
    sel_cur.setPosition(12, QTextCursor.MoveMode.KeepAnchor)
    code_w.editor.setTextCursor(sel_cur)
    code_w.apply_theme(light_theme)
    assert code_w.editor.textCursor().selectedText() == "add(a: i"

    code_w.copy_button.click()
    QCoreApplication.processEvents()
    assert len(copied) == 1 and "return a + b" in copied[0]
    assert code_w.copy_button.text() == "已复制"

    code_w.wrap_button.click()
    QCoreApplication.processEvents()
    assert code_w.wrap_button.isChecked() is True

    # 4. ThinkingBlockWidget: streaming -> sealed collapsed by default -> expand & collapse
    think_w = ThinkingBlockWidget(dark_theme)
    think_w.update_thinking("正在推导中...", duration_ms=1200)
    assert "正在思考" in think_w.header_text
    assert think_w.is_collapsed is False

    think_w.seal_thinking("完整推导步骤。", duration_ms=2400, collapse=True)
    assert think_w.is_sealed is True
    assert think_w.is_collapsed is True
    assert "思考过程 · 2.4s" in think_w.header_text

    think_w.toggle_collapse()
    assert think_w.is_collapsed is False
    think_w.toggle_collapse()
    assert think_w.is_collapsed is True

    # 5. MarkdownMessageWidget: streaming delta coalescing + inline math (unescaped <img>, escaped raw HTML) + zero QSS
    from PySide6.QtCore import QThreadPool

    from wield.ui_kit.markdown.blocks import ParagraphBlockWidget

    msg_w = MarkdownMessageWidget(dark_theme, compiler=compiler, clipboard_copier=copied.append)
    assert msg_w.styleSheet() == ""
    assert msg_w.testAttribute(Qt.WidgetAttribute.WA_StaticContents) is True
    msg_w.append_delta(reasoning_delta="先想一下", reasoning_duration_ms=800)
    msg_w.append_delta(
        "你好 **Wield**！缩放因子 $\\sqrt{d_k}$ 与安全转义 <script>alert(1)</script>。\n\n```python\nprint(42)\n```\n"
    )
    msg_w.flush_pending()
    msg_w.finish_stream(reasoning_duration_ms=1500)
    QThreadPool.globalInstance().waitForDone(3000)
    for _ in range(4):
        QCoreApplication.processEvents()

    assert msg_w.thinking_widget is not None
    assert msg_w.thinking_widget.is_collapsed is True
    assert msg_w.sealed_block_count >= 2
    assert any(isinstance(w, CodeBlockWidget) for w in msg_w.block_widgets)
    para_widgets = [w for w in msg_w.block_widgets if isinstance(w, ParagraphBlockWidget)]
    assert para_widgets
    plain_text = para_widgets[0].toPlainText()
    html_text = para_widgets[0].toHtml()
    assert "<img src=" not in plain_text, f"Inline math <img> leaked as raw text: {plain_text!r}"
    assert "math://" in html_text, f"Expected inline math resource in HTML: {html_text!r}"
    assert "&lt;script&gt;" in html_text, "Raw untrusted HTML must remain escaped"

    # Theme switch works cleanly
    msg_w.apply_theme(light_theme)
    QCoreApplication.processEvents()
    msg_w.cleanup()

    # 6. Regression: QTextBrowser blocks link navigation & non-math:// loadResource,
    #    inline-math sentinel resists HTML-entity forgery & href attribute breakout,
    #    and deleting widgets mid-QThreadPool work never crashes.
    from PySide6.QtCore import QUrl
    from PySide6.QtGui import QTextDocument

    from wield.ui_kit.markdown.blocks import (
        _PYGMENTS_FORMAT_CACHE,
        TableBlockWidget,
        _compute_pygments_spans,
    )

    # Off-thread Pygments lexing must NOT touch GUI-only _PYGMENTS_FORMAT_CACHE
    _PYGMENTS_FORMAT_CACHE.clear()
    spans_check = _compute_pygments_spans("def f(x):\n    return x + 1\n", "python", True)
    assert spans_check
    assert _PYGMENTS_FORMAT_CACHE == {}, "Off-thread _compute_pygments_spans must not construct QTextCharFormat"

    # Link navigation & local file loading blocked on ParagraphBlockWidget & TableBlockWidget
    sec_para = ParagraphBlockWidget(light_theme, compiler=compiler)
    assert sec_para.openLinks() is False
    assert sec_para.openExternalLinks() is False
    sec_para.seal_markdown(
        "[click](https://example.com/$x^2$) and &#87;IELDINLINEMATH1END and $y^2$ and [doc](LICENSE)"
    )
    QThreadPool.globalInstance().waitForDone(3000)
    for _ in range(4):
        QCoreApplication.processEvents()

    sec_html = sec_para.toHtml()
    sec_plain = sec_para.toPlainText()
    assert "click" in sec_plain
    assert 'href="https://example.com/x^2"' in sec_html, f"href attribute breakout or mangling: {sec_html!r}"
    assert "math://" in sec_html
    assert sec_html.count("math://") == 1, f"Only $y^2$ prose math should render as math:// img, got: {sec_html!r}"
    assert sec_para.loadResource(int(QTextDocument.ResourceType.HtmlResource), QUrl("LICENSE")) is None
    assert sec_para.loadResource(int(QTextDocument.ResourceType.ImageResource), QUrl("file:///etc/passwd")) is None
    assert (
        sec_para.loadResource(int(QTextDocument.ResourceType.ImageResource), QUrl("https://example.com/a.png")) is None
    )

    tbl_w = TableBlockWidget(light_theme)
    assert tbl_w._browser.openLinks() is False
    assert tbl_w._browser.openExternalLinks() is False
    assert tbl_w._browser.loadResource(int(QTextDocument.ResourceType.HtmlResource), QUrl("LICENSE")) is None

    # Rapid mid-flight destruction safety for parentless QThreadPool signals
    for _ in range(4):
        ephemeral_code = CodeBlockWidget(dark_theme, language="python")
        ephemeral_code.seal_code("for i in range(10):\n    print(i)\n", highlight_sync=False)
        ephemeral_math = MathBlockWidget(dark_theme, compiler=compiler)
        ephemeral_math.seal_math(r"\int_0^1 x^2\,dx", sync=False)
        ephemeral_para = ParagraphBlockWidget(dark_theme, compiler=compiler)
        ephemeral_para.seal_markdown(r"Inline $\alpha + \beta = \gamma$")
        ephemeral_code.deleteLater()
        ephemeral_math.deleteLater()
        ephemeral_para.deleteLater()
        QCoreApplication.processEvents()
    QThreadPool.globalInstance().waitForDone(3000)
    for _ in range(4):
        QCoreApplication.processEvents()
    sec_para.deleteLater()
    tbl_w.deleteLater()
    QCoreApplication.processEvents()


@pytest.mark.gui
def test_markdown_blocks_offscreen_gui_e2e(tmp_path: Path) -> None:
    _exec_gui_case_in_subprocess("_gui_case_markdown_blocks_e2e", tmp_path)
    assert "PySide6" not in sys.modules
