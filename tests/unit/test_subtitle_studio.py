"""Pure-Python & offscreen Qt widget tests for Wield Subtitle Studio (Issue #24).

Pure-Python controller, SSE client, 10,000-row indexing, FTS5 search jump, SRT/TXT export,
and static architecture guard tests run with zero `PySide6` import (full Ubuntu CI coverage).
`@pytest.mark.gui` tests run offscreen on Windows (and skip cleanly on headless Linux runners
missing `libEGL.so.1`, matching `tests/unit/test_ui_shell.py`).
"""

from __future__ import annotations

import ast
from collections.abc import Callable, Iterator
from dataclasses import replace
import json
import os
from pathlib import Path
import queue
import re
import sys
import threading
import time
from typing import Literal, cast

import httpx
import pytest

from wield.core.config import AsrConfig, ConfigManager, CustomAsrModelEntry, WieldConfig
from wield.core.media_store import (
    MediaStore,
    ScannedMediaRecord,
    compute_media_key,
)
from wield.core.paths import resolve_paths
from wield.media.asset_catalog import sanitize_hf_repo_slug
from wield.media.player_protocol import MockMediaPlayerBackend, VideoFrameGeometry
from wield.platform import NullWindowChromeBackend, TrashResult
from wield.sdk.events import (
    AsrJobCompletedEvent,
    AsrJobFailedEvent,
    AsrJobStartedEvent,
    AsrSegmentReadyEvent,
    GatewayEvent,
    GatewayEventKind,
)
from wield.sdk.media_types import (
    AsrEngineKind,
    AsrJobProgress,
    AsrJobRequest,
    PlaybackSnapshot,
    PlaybackState,
    TranscriptSegment,
    TranscriptStatus,
)
from wield.tools.subtitle_studio.controller import (
    SEEK_GUARD_WINDOW_SEC,
    SPEED_PRESETS,
    DependencyReadiness,
    HttpAsrGatewayClient,
    SourceFileDeleteSummary,
    SubtitleStudioController,
    default_export_dir,
    find_active_segment_index,
    find_adjacent_segment,
    format_duration_compact,
    format_file_size,
    format_time_hms,
    inspect_studio_dependencies,
    parse_sse_lines,
    reveal_path_in_file_manager,
    status_display_label,
    status_symbol_glyph,
    step_speed,
    validate_asr_model_dir,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
STUDIO_PKG_DIR = REPO_ROOT / "packages" / "wield-app" / "src" / "wield" / "tools" / "subtitle_studio"
HEX_COLOR_RE = re.compile(r"#[0-9A-Fa-f]{6}\b")


class _FakeAsrGatewayClient:
    """Deterministic in-memory `AsrGatewayClient` double for offline unit & GUI tests."""

    def __init__(self, *, events: list[GatewayEvent] | None = None) -> None:
        self.submitted: list[tuple[AsrJobRequest, str]] = []
        self.cancelled: list[str] = []
        self._events = list(events or [])
        self.closed = False

    def submit_asr_job(self, request: AsrJobRequest, *, media_key: str = "") -> AsrJobProgress:
        self.submitted.append((request, media_key))
        return AsrJobProgress(
            job_id=request.job_id,
            status=TranscriptStatus.QUEUED,
            progress_ratio=0.0,
        )

    def cancel_asr_job(self, job_id: str) -> AsrJobProgress | None:
        self.cancelled.append(job_id)
        return AsrJobProgress(
            job_id=job_id,
            status=TranscriptStatus.CANCELLED,
            error_message="Cancelled by test",
        )

    def iter_events(
        self,
        *,
        last_event_id: int | None = None,
        stop_event: threading.Event | None = None,
    ) -> Iterator[GatewayEvent]:
        for ev in self._events:
            if stop_event is not None and stop_event.is_set():
                break
            if last_event_id is not None and ev.sequence <= last_event_id:
                continue
            yield ev

    def close(self) -> None:
        self.closed = True


def _make_10k_records(root_dir: Path) -> list[ScannedMediaRecord]:
    exts = (".mp4", ".ts", ".flv")
    records: list[ScannedMediaRecord] = []
    for idx in range(10_000):
        ext = exts[idx % 3]
        folder = f"2026-12/day-{(idx % 30) + 1:02d}"
        name = f"录播合集_第{idx:05d}期_普通话专场{ext}"
        rel_path = f"{folder}/{name}"
        abs_path = str(root_dir / folder / name)
        records.append(
            ScannedMediaRecord(
                abs_path=abs_path,
                rel_path=rel_path,
                display_name=name,
                ext=ext,
                size_bytes=50_000_000 + (idx % 200) * 1_000_000,
                mtime_ns=1_765_000_000_000_000_000 + idx,
                duration_ms=3_600_000 + (idx % 60) * 10_000,
            )
        )
    return records


@pytest.fixture(scope="module")
def qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    os.environ.setdefault("WIELD_QUIET", "1")
    try:
        from PySide6.QtWidgets import QApplication
    except ImportError as exc:
        msg = str(exc)
        if sys.platform.startswith("linux") and ("libEGL.so.1" in msg or "libGL.so.1" in msg):
            pytest.skip(f"headless Linux runner lacks OpenGL/EGL shared library required by PySide6: {msg}")
        raise

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    return cast(QApplication, app)


# =============================================================================
# Part 1: Pure-Python Compliance, Helpers, Gateway Client & Controller Tests
# =============================================================================


def test_subtitle_studio_architecture_zero_hex_zero_webview_and_pep420_namespace() -> None:
    # PEP 420 namespace package: tools/__init__.py MUST NOT exist.
    tools_init = STUDIO_PKG_DIR.parent / "__init__.py"
    assert not tools_init.exists(), "wield/tools/__init__.py must not exist (PEP 420 namespace isolation)"

    py_files = sorted(STUDIO_PKG_DIR.glob("*.py"))
    assert len(py_files) == 11

    forbidden_mods = {
        "ctypes",
        "winreg",
        "qtwebengine",
        "qtwebenginecore",
        "qtwebenginewidgets",
        "qtwebview",
        "qtmultimedia",
        "qtmultimediawidgets",
        "webview2",
        "pywebview",
        "pyqt6",
    }

    for py_file in py_files:
        text = py_file.read_text(encoding="utf-8")
        assert HEX_COLOR_RE.findall(text) == [], f"Hardcoded hex color found in {py_file.name}"

        tree = ast.parse(text, filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    segs = {s.lower() for s in alias.name.split(".")}
                    assert not (segs & forbidden_mods), f"Forbidden import {alias.name} in {py_file.name}"
                    assert not alias.name.startswith("wield.tools.model_hub")
                    assert not alias.name.startswith("wield.tools.settings_center")
                    if py_file.name in {"controller.py", "__init__.py", "gb_subtitle.py"}:
                        assert alias.name.split(".")[0].lower() != "pyside6"
            elif isinstance(node, ast.ImportFrom) and node.module:
                segs = {s.lower() for s in node.module.split(".")}
                assert not (segs & forbidden_mods), f"Forbidden import {node.module} in {py_file.name}"
                if node.module.startswith("wield.tools."):
                    assert node.module.startswith("wield.tools.subtitle_studio")
                if py_file.name in {"controller.py", "__init__.py", "gb_subtitle.py"}:
                    assert node.module.split(".")[0].lower() != "pyside6"


def test_gb_broadcast_subtitle_fixed_frame_anchoring_single_and_bilingual_engine() -> None:
    from wield.tools.subtitle_studio.gb_subtitle import (
        GB_BILINGUAL_INTER_LANG_GAP_RATIO,
        GB_BOTTOM_MARGIN_RATIO,
        GB_BOTTOM_MARGIN_RATIO_CONTROLS,
        GB_BOTTOM_MARGIN_RATIO_HIDDEN,
        GB_PRIMARY_FONT_FAMILY,
        GB_SECONDARY_JA_FONT_FAMILY,
        GB_SECONDARY_LATIN_FONT_FAMILY,
        VideoFrameBox,
        build_mpv_gb_ass_overlay,
        compute_gb_subtitle_layout,
        escape_ass_text,
        format_gb_subtitle_lines,
        resolve_gb_secondary_font,
    )

    # 1. Empty / whitespace returns empty tuple and empty ASS overlay.
    assert format_gb_subtitle_lines("   \n\t ") == ()
    assert build_mpv_gb_ass_overlay("   ") == ""

    # 2. Fixed frame-anchored margin: controls_visible & controls_margin_ratio NEVER shift subtitle position!
    assert GB_BOTTOM_MARGIN_RATIO == pytest.approx(0.06)
    assert GB_BOTTOM_MARGIN_RATIO_HIDDEN == pytest.approx(GB_BOTTOM_MARGIN_RATIO)
    assert GB_BOTTOM_MARGIN_RATIO_CONTROLS == pytest.approx(GB_BOTTOM_MARGIN_RATIO)

    short_hidden = compute_gb_subtitle_layout("欢迎来到本地字幕工坊。", controls_visible=False)
    short_shown = compute_gb_subtitle_layout(
        "欢迎来到本地字幕工坊。",
        controls_visible=True,
        controls_margin_ratio=0.25,
    )
    assert short_hidden.lines == ("欢迎来到本地字幕工坊。",)
    assert short_hidden.font_px_1080p == 54  # GY/T 357 5.0% of 1080p
    assert short_hidden.bottom_margin_ratio == pytest.approx(GB_BOTTOM_MARGIN_RATIO)
    assert short_shown == short_hidden

    # 3. Single-language GY/T 357 sizing tiers: 54px (1 line) / 48px (balanced 2 lines) / 44px (dense 2 lines).
    med_layout = compute_gb_subtitle_layout("今天我们测试离线语音转字幕，支持毫秒级精准跳转与国标显示。")
    assert len(med_layout.lines) == 2
    assert med_layout.lines[0].endswith("，")
    assert not med_layout.lines[1].startswith(("，", "。", "！", "？", "）"))
    assert med_layout.font_px_1080p == 48

    dense_sentence = (
        "这是一句高密度广播电视规范测试台词内容非常长超过十八点四个汉字宽度"
        "用于验证密集双行字幕自动缩放到四十四像素并且依然清晰易读。"
    )
    dense_layout = compute_gb_subtitle_layout(dense_sentence)
    assert len(dense_layout.lines) == 2
    assert dense_layout.font_px_1080p == 44

    # 4. ASCII words/versions stay intact without mid-token split.
    tech_lines = format_gb_subtitle_lines("当前已切换至离线模型 Qwen3-1.7B 进行高质量实时转写。")
    assert len(tech_lines) == 2
    assert "Qwen3-1.7B" in tech_lines[0] or "Qwen3-1.7B" in tech_lines[1]

    # 5. Extreme run-on utterance caps strictly to <= 2 lines with graceful ellipsis, preserving
    # kinsoku (no orphan opening bracket at line 1 end, no Japanese small kana at line 2 start) and version integrity.
    extreme = (
        "这是一段非常非常长的连续口播字幕内容，用于验证广播电视国标规范"
        "在超过两行容量上限时能够自动保持最多两行并且不会遮挡视频中心画面。"
    )
    extreme_lines = format_gb_subtitle_lines(extreme)
    assert len(extreme_lines) == 2
    assert extreme_lines[1].endswith("…")

    extreme_paren = "一二三四五六七八九十一二三四五六七八九（括号里面是很长很长很长很长的一段补充说明内容用于测试边界）"
    paren_lines = format_gb_subtitle_lines(extreme_paren)
    assert len(paren_lines) == 2
    assert not paren_lines[0].endswith(("（", "(", "【", "《", "「"))

    extreme_ver = (
        "这是一段超过两行容量上限的中文技术说明测试 Qwen3-1.7B "
        "模型在极端超长句重切时绝不能把版本号截断成两半并且需要保持排版美观。"
    )
    ver_lines = format_gb_subtitle_lines(extreme_ver)
    assert len(ver_lines) == 2
    assert "Qwen3-1.7B" in ver_lines[0] or "Qwen3-1.7B" in ver_lines[1]

    extreme_en = (
        "This is a deliberately very long English broadcast subtitle sentence where "
        "the quick brown fox jumps over the lazy dog without splitting mid-word anywhere."
    )
    en_lines = format_gb_subtitle_lines(extreme_en)
    assert len(en_lines) == 2
    assert not en_lines[0].endswith(("the laz", "jum", "qui"))

    ja_lines = format_gb_subtitle_lines("今日はとってもいい天気ですね、みんなでいっしょにライブを見に行きましょう！")
    assert len(ja_lines) == 2
    assert not ja_lines[1].startswith(("っ", "ょ", "ー", "、", "！"))

    # 6. ASS injection escaping neutralizes braces, `\N` control sequences, and embedded CR/LF newlines.
    escaped = escape_ass_text("{\\b0}测试\\N换行\n第二行\r\n第三行")
    assert r"\{" in escaped and r"\}" in escaped
    assert r"\N" not in escaped
    assert "\n" not in escaped and "\r" not in escaped

    # 7. Native mpv ASS overlay uses broadcast 98% white (`&HFAFAFA&`), 2.2px border, and ZERO shift on controls toggle.
    ass_hidden = build_mpv_gb_ass_overlay("国标规范实时字幕测试", controls_visible=False)
    ass_shown = build_mpv_gb_ass_overlay(
        "国标规范实时字幕测试",
        controls_visible=True,
        controls_margin_ratio=0.25,
    )
    assert ass_hidden == ass_shown
    assert "\n" not in ass_hidden
    assert r"\an2" in ass_hidden
    assert rf"\fn{GB_PRIMARY_FONT_FAMILY}\b1\fs54" in ass_hidden
    assert r"\1c&HFAFAFA&\3c&H000000&\4c&H000000&\1a&H00&\3a&H00&\4a&H66&" in ass_hidden
    assert r"\bord2.2\shad1.4" in ass_hidden
    y_1080 = int(round(1080 * (1.0 - GB_BOTTOM_MARGIN_RATIO)))
    assert y_1080 == 1015
    assert rf"\pos(960,{y_1080})" in ass_hidden
    assert r"\clip(" not in ass_hidden

    # 8. Active video frame anchoring (letterbox & pillarbox): stays strictly inside active frame, never in black bars!
    letterbox_ass = build_mpv_gb_ass_overlay(
        "黑边锚定测试",
        frame_box=VideoFrameBox(0, 120, 1920, 1080),
        res_x=1920,
        res_y=1320,
    )
    expected_lb_y = 120 + int(round(1080 * (1.0 - GB_BOTTOM_MARGIN_RATIO)))  # 1135 (inside 120..1200, not 1200..1320!)
    assert rf"\pos(960,{expected_lb_y})" in letterbox_ass
    assert r"\clip(0,120,1920,1200)" in letterbox_ass
    assert r"\fs54" in letterbox_ass

    scaled_lb_ass = build_mpv_gb_ass_overlay(
        "缩放画幅测试",
        frame_box=(0, 120, 1280, 720),
        res_x=1280,
        res_y=960,
    )
    expected_720_y = 120 + int(round(720 * (1.0 - GB_BOTTOM_MARGIN_RATIO)))
    assert rf"\pos(640,{expected_720_y})" in scaled_lb_ass
    assert r"\fs36" in scaled_lb_ass  # 54 * (720 / 1080) == 36 (exact 5.0% of 720p active frame)

    asym_pillar_ass = build_mpv_gb_ass_overlay(
        "左右黑边居中测试",
        frame_box=(100, 50, 1520, 980),
        res_x=1920,
        res_y=1080,
    )
    expected_asym_x = 100 + 1520 // 2  # 860
    expected_asym_y = 50 + int(round(980 * (1.0 - GB_BOTTOM_MARGIN_RATIO)))
    assert rf"\pos({expected_asym_x},{expected_asym_y})" in asym_pillar_ass

    # 9. Language-aware secondary font selection (Japanese -> Yu Gothic UI, Latin -> Arial, fallback -> YaHei).
    assert resolve_gb_secondary_font("ja", "東京") == GB_SECONDARY_JA_FONT_FAMILY
    assert resolve_gb_secondary_font("jpn", "東京") == GB_SECONDARY_JA_FONT_FAMILY
    assert resolve_gb_secondary_font("", "今日はいい天気ですね") == GB_SECONDARY_JA_FONT_FAMILY
    assert resolve_gb_secondary_font("en", "Good morning") == GB_SECONDARY_LATIN_FONT_FAMILY
    assert resolve_gb_secondary_font("", "Good morning everyone!") == GB_SECONDARY_LATIN_FONT_FAMILY
    assert resolve_gb_secondary_font("", "纯中文回退") == GB_PRIMARY_FONT_FAMILY

    # 10. Bilingual dual-subtitle (Chinese TOP / Japanese BOTTOM): exact 75% hierarchy, 2 ASS events, y_top < y_bottom.
    bilingual = compute_gb_subtitle_layout(
        "今天的天气真不错呢。",
        secondary_text="今日はいい天気ですね。",
        secondary_lang="ja",
    )
    assert bilingual.is_bilingual is True
    assert bilingual.font_px_1080p == 48
    assert bilingual.secondary_font_px_1080p == 36
    assert bilingual.secondary_font_px_1080p / bilingual.font_px_1080p == pytest.approx(0.75)
    assert bilingual.primary_font_family == GB_PRIMARY_FONT_FAMILY
    assert bilingual.secondary_font_family == GB_SECONDARY_JA_FONT_FAMILY
    assert bilingual.inter_lang_gap_ratio == pytest.approx(GB_BILINGUAL_INTER_LANG_GAP_RATIO)
    assert bilingual.total_lines <= 3

    bilingual_ass = build_mpv_gb_ass_overlay(bilingual)
    ass_lines = bilingual_ass.split("\n")
    assert len(ass_lines) == 2
    prim_ev, sec_ev = ass_lines
    assert rf"\fn{GB_PRIMARY_FONT_FAMILY}\b1\fs48" in prim_ev
    assert r"\1c&HFAFAFA&" in prim_ev and r"\bord2.2\shad1.4" in prim_ev
    assert "今天的天气真不错呢。" in prim_ev
    assert rf"\fn{GB_SECONDARY_JA_FONT_FAMILY}\b0\fs36" in sec_ev
    assert r"\1c&HF0F0F0&" in sec_ev and r"\bord1.8\shad1.2" in sec_ev
    assert "今日はいい天気ですね。" in sec_ev

    pos_re = re.compile(r"\\pos\((\d+),(\d+)\)")
    m_prim = pos_re.search(prim_ev)
    m_sec = pos_re.search(sec_ev)
    assert m_prim is not None and m_sec is not None
    assert int(m_prim.group(1)) == 960 and int(m_sec.group(1)) == 960
    assert int(m_sec.group(2)) == y_1080
    assert int(m_prim.group(2)) < int(m_sec.group(2))

    # English secondary selects Arial.
    en_bilingual_ass = build_mpv_gb_ass_overlay(
        "欢迎观看直播录播。",
        secondary_text="Welcome to the recorded livestream.",
        secondary_lang="en",
    )
    en_prim, en_sec = en_bilingual_ass.split("\n")
    assert rf"\fn{GB_PRIMARY_FONT_FAMILY}\b1\fs48" in en_prim
    assert rf"\fn{GB_SECONDARY_LATIN_FONT_FAMILY}\b0\fs36" in en_sec

    # 11. Bilingual line budget strictly <= 3 lines: 2-line Chinese caps Japanese to 1 line & scales 44px / 32px.
    long_zh_bilingual = compute_gb_subtitle_layout(
        "今天我们一起完整回顾这场演唱会，从开场曲到安可都精彩纷呈。",
        secondary_text="今日はこのライブのオープニングからアンコールまで全部一緒に振り返っていきましょうね。",
        secondary_lang="ja",
    )
    assert len(long_zh_bilingual.lines) == 2
    assert len(long_zh_bilingual.secondary_lines) == 1
    assert long_zh_bilingual.total_lines <= 3
    assert long_zh_bilingual.font_px_1080p == 44
    assert long_zh_bilingual.secondary_font_px_1080p == 32

    # 1-line Chinese + long Japanese allows up to 2 secondary lines (still <= 3 total!).
    long_ja_bilingual = compute_gb_subtitle_layout(
        "欢迎来到直播间。",
        secondary_text="皆さんこんばんは、今日も配信に来てくれて本当にありがとうございます、最後まで楽しんでくださいね。",
        secondary_lang="ja",
    )
    assert len(long_ja_bilingual.lines) == 1
    assert len(long_ja_bilingual.secondary_lines) == 2
    assert long_ja_bilingual.total_lines == 3
    long_ja_ass_prim, long_ja_ass_sec = build_mpv_gb_ass_overlay(long_ja_bilingual).split("\n")
    m_p2 = pos_re.search(long_ja_ass_prim)
    m_s2 = pos_re.search(long_ja_ass_sec)
    assert m_p2 is not None and m_s2 is not None
    # With 2 secondary lines, primary sits noticeably higher above secondary than 1-line secondary!
    assert (int(m_s2.group(2)) - int(m_p2.group(2))) > (int(m_sec.group(2)) - int(m_prim.group(2)))

    # 12. Real desktop Main Dock letterbox (610x343) preserves GB ~75% bilingual ratio; 9:16 pillarbox in
    # 960x540 shrinks cleanly inside active width and emits libass `\clip(...)` to prevent black-bar spillover!
    fs_re = re.compile(r"\\fs(\d+)")
    dock_lb_ass = build_mpv_gb_ass_overlay(
        long_zh_bilingual,
        frame_box=VideoFrameBox(0, 168, 610, 343),
        res_x=610,
        res_y=680,
    )
    dock_prim_ev, dock_sec_ev = dock_lb_ass.split("\n")
    m_dfs_p = fs_re.search(dock_prim_ev)
    m_dfs_s = fs_re.search(dock_sec_ev)
    assert m_dfs_p is not None and m_dfs_s is not None
    dock_ratio = int(m_dfs_s.group(1)) / float(int(m_dfs_p.group(1)))
    assert 0.70 <= dock_ratio <= 0.78, f"Expected GB ~75% bilingual ratio on 610x343, got {dock_ratio:.3f}"
    assert r"\clip(0,168,610,511)" in dock_prim_ev and r"\clip(0,168,610,511)" in dock_sec_ev

    portrait_ass = build_mpv_gb_ass_overlay(
        long_zh_bilingual,
        frame_box=VideoFrameBox(328, 0, 304, 540),
        res_x=960,
        res_y=540,
    )
    port_prim_ev, port_sec_ev = portrait_ass.split("\n")
    m_pfs_p = fs_re.search(port_prim_ev)
    m_pfs_s = fs_re.search(port_sec_ev)
    assert m_pfs_p is not None and m_pfs_s is not None
    assert r"\clip(328,0,632,540)" in port_prim_ev and r"\clip(328,0,632,540)" in port_sec_ev
    from wield.tools.subtitle_studio.gb_subtitle import text_visual_width

    max_prim_em = max(text_visual_width(line) for line in long_zh_bilingual.lines)
    max_sec_em = max(text_visual_width(line) for line in long_zh_bilingual.secondary_lines)
    assert int(m_pfs_p.group(1)) * max_prim_em <= 304
    assert int(m_pfs_s.group(1)) * max_sec_em <= 304


def test_formatting_speed_stepping_and_segment_binary_search() -> None:
    assert format_time_hms(0) == "00:00:00"
    assert format_time_hms(3_723_450) == "01:02:03"
    assert format_time_hms(-500) == "00:00:00"

    assert format_duration_compact(None) == "--:--"
    assert format_duration_compact(125_000) == "02:05"
    assert format_duration_compact(3_661_000) == "01:01:01"

    assert format_file_size(512) == "512 B"
    assert format_file_size(2_048) == "2 KB"
    assert format_file_size(12_582_912) == "12.0 MB"
    assert format_file_size(2_147_483_648) == "2.00 GB"

    assert status_display_label(TranscriptStatus.COMPLETED, 42) == "已转写 · 42 条"
    assert status_display_label(TranscriptStatus.RUNNING) == "转写中"
    assert status_display_label(TranscriptStatus.UNTRANSCRIBED) == "未转写"
    assert status_symbol_glyph(TranscriptStatus.COMPLETED) != status_symbol_glyph(TranscriptStatus.FAILED)

    assert step_speed(1.0, 1) == 1.25
    assert step_speed(1.0, -1) == 0.75
    assert step_speed(3.0, 1) == SPEED_PRESETS[-1]
    assert step_speed(0.75, -1) == SPEED_PRESETS[0]

    segs = [
        TranscriptSegment(index=0, start_ms=1_000, end_ms=3_000, text="欢迎来到直播间"),
        TranscriptSegment(index=1, start_ms=5_000, end_ms=8_000, text="今天聊本地 AI 网关"),
        TranscriptSegment(index=2, start_ms=8_000, end_ms=12_000, text="显存单核仲裁非常关键"),
    ]
    assert find_active_segment_index(segs, 500) == -1
    assert find_active_segment_index(segs, 1_500) == 0
    assert find_active_segment_index(segs, 4_000) == -1
    assert find_active_segment_index(segs, 8_000) == 2

    assert find_adjacent_segment(segs, 6_000, -1) == segs[0]
    assert find_adjacent_segment(segs, 6_000, 1) == segs[2]
    assert find_adjacent_segment(segs, 4_000, -1) == segs[0]
    assert find_adjacent_segment(segs, 4_000, 1) == segs[1]


def test_reveal_path_in_file_manager_uses_safe_argv_without_shell(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    media_dir = tmp_path / "中文 录播 目录"
    media_dir.mkdir()
    sample = media_dir / "2026-12-07 直播 & 测试.mp4"
    sample.write_bytes(b"mp4-sample")

    # 1. Injectable runner receives exact ["explorer.exe", "/select,<normpath>"] with zero quote-wrapping
    captured_argv: list[list[str]] = []
    assert reveal_path_in_file_manager(sample, platform="win32", runner=captured_argv.append) is True
    assert captured_argv == [["explorer.exe", f"/select,{os.path.normpath(str(sample))}"]]
    assert '"' not in captured_argv[0][1]

    # 2. Delegating with an injectable FileOpsBackend passes path & options cleanly without spawning Explorer
    backend_calls: list[tuple[Path, bool, bool]] = []

    class _StubFileOpsBackend:
        @property
        def is_supported(self) -> bool:
            return True

        def reveal_path(
            self,
            path: Path,
            *,
            select_directory: bool = False,
            fallback_to_parent: bool = True,
            open_dir_fallback: Callable[[Path], bool] | None = None,
        ) -> bool:
            del open_dir_fallback
            backend_calls.append((path, select_directory, fallback_to_parent))
            return True

        def open_directory(self, directory: Path) -> bool:
            del directory
            return True

        def move_to_trash(self, path: Path, *, allow_directory: bool = False) -> TrashResult:
            del path, allow_directory
            return TrashResult(ok=True)

    assert (
        reveal_path_in_file_manager(
            sample,
            platform="win32",
            backend=_StubFileOpsBackend(),
            select_directory=False,
            fallback_to_parent=True,
        )
        is True
    )
    assert backend_calls == [(sample, False, True)]

    # 3. WIELD_QUIET=1 never spawns real explorer.exe or Win32 Shell when no runner/backend is injected
    monkeypatch.setenv("WIELD_QUIET", "1")
    assert reveal_path_in_file_manager(sample, platform="win32") is False

    # 4. Non-Windows or missing file falls back cleanly to opening the parent directory
    fallback_dirs: list[Path] = []
    assert (
        reveal_path_in_file_manager(
            sample,
            platform="linux",
            open_dir_fallback=lambda d: fallback_dirs.append(d) or True,
        )
        is True
    )
    assert fallback_dirs == [media_dir]

    missing = media_dir / "deleted_clip.ts"
    fallback_dirs.clear()
    assert (
        reveal_path_in_file_manager(
            missing,
            platform="win32",
            runner=captured_argv.append,
            open_dir_fallback=lambda d: fallback_dirs.append(d) or True,
        )
        is True
    )
    assert fallback_dirs == [media_dir]

    # 5. Empty or null-byte paths are rejected
    assert reveal_path_in_file_manager("", platform="win32", runner=captured_argv.append) is False
    assert reveal_path_in_file_manager("bad\x00path.mp4", platform="win32", runner=captured_argv.append) is False


def test_controller_library_view_mode_persistence_and_validation(tmp_path: Path) -> None:
    paths = resolve_paths(channel="wield-sandbox", env={"WIELD_HOME": str(tmp_path / "home")})
    paths.ensure_dirs()
    cfg_mgr = ConfigManager(paths.config / "config.toml")
    store = MediaStore(":memory:")
    ctrl = SubtitleStudioController(
        media_store=store,
        config_manager=cfg_mgr,
        paths=paths,
        player=MockMediaPlayerBackend(),
        gateway_client=_FakeAsrGatewayClient(),
    )
    try:
        assert ctrl.library_view_mode == "tree"
        assert ctrl.config.subtitle_studio.library_view_mode == "tree"

        assert ctrl.set_library_view_mode("flat") == "flat"
        assert ctrl.library_view_mode == "flat"
        assert cfg_mgr.load().subtitle_studio.library_view_mode == "flat"

        assert ctrl.set_library_view_mode("tree") == "tree"
        assert cfg_mgr.load().subtitle_studio.library_view_mode == "tree"

        with pytest.raises(ValueError, match="Unsupported library_view_mode"):
            ctrl.set_library_view_mode("grid")  # type: ignore[arg-type]
        assert ctrl.library_view_mode == "tree"
    finally:
        ctrl.close()
        store.close()


def test_controller_delete_source_files_safe_lifecycle_unlock_asr_guard_and_errors(tmp_path: Path) -> None:
    from wield.core.glossary_store import GlossaryStore

    paths = resolve_paths(channel="wield-sandbox", env={"WIELD_HOME": str(tmp_path / "home")})
    paths.ensure_dirs()
    db_path = paths.workspace / "workspace.db"
    store = MediaStore(db_path)
    gstore = GlossaryStore(store.connection, owns_connection=False)

    media_root = tmp_path / "archive"
    media_root.mkdir()
    clip_active = media_root / "01_正在播放.mp4"
    clip_queued = media_root / "02_队列中.ts"
    clip_asr = media_root / "03_正在识别.mp4"
    clip_retry = media_root / "04_解锁重试.mp4"
    clip_missing = media_root / "05_磁盘已删.mp4"
    clip_locked = media_root / "06_外部锁定.flv"
    clip_unavail = media_root / "07_网络盘禁删.mp4"
    clip_unrelated = media_root / "08_保留播放.mp4"
    for fp in (
        clip_active,
        clip_queued,
        clip_asr,
        clip_retry,
        clip_missing,
        clip_locked,
        clip_unavail,
        clip_unrelated,
    ):
        fp.write_bytes(b"synthetic-media")

    store.scan_directory(media_root)
    k_active = compute_media_key(clip_active)
    k_queued = compute_media_key(clip_queued)
    k_asr = compute_media_key(clip_asr)
    k_retry = compute_media_key(clip_retry)
    k_missing = compute_media_key(clip_missing)
    k_locked = compute_media_key(clip_locked)
    k_unavail = compute_media_key(clip_unavail)
    k_unrelated = compute_media_key(clip_unrelated)

    # Seed transcripts + FTS5 + glossary bindings on clip_active and clip_locked to verify cascade vs preservation.
    gset = gstore.create_glossary("删除级联测试术语库")
    for k, text in (
        (k_active, "当前播放待删文件专属词条"),
        (k_locked, "外部锁定保留文件专属词条"),
    ):
        store.begin_transcription(k, AsrEngineKind.SENSEVOICE, "sensevoice-small-int8")
        store.append_segments(k, [TranscriptSegment(index=0, start_ms=0, end_ms=2_000, text=text)])
        store.finish_transcription(k, TranscriptStatus.COMPLETED)
        gstore.bind_glossary("media", k, gset.glossary_id)

    player = MockMediaPlayerBackend()
    fake_gw = _FakeAsrGatewayClient()
    ctrl = SubtitleStudioController(
        media_store=store,
        glossary_store=gstore,
        paths=paths,
        player=player,
        gateway_client=fake_gw,
    )
    lib_events: list[int] = []
    asr_events: list[int] = []
    ctrl.add_library_listener(lambda: lib_events.append(1))
    ctrl.add_asr_state_listener(lambda snap: asr_events.append(snap.queue_length))

    try:
        # 1. Open clip_active in player and start ASR on clip_asr with clip_queued waiting in queue.
        ctrl.open_media(k_active, autoplay=True)
        assert ctrl.current_media_key == k_active
        assert player.snapshot.state == PlaybackState.PLAYING

        assert ctrl.enqueue_batch_transcription([k_asr, k_queued], start_sse=False) == 2
        assert ctrl.is_media_actively_transcribing(k_asr) is True
        assert ctrl.is_media_queued(k_queued) is True

        trashed_paths: list[Path] = []

        def _ok_trash(p: Path) -> TrashResult:
            trashed_paths.append(p)
            p.unlink(missing_ok=True)
            return TrashResult(ok=True, trashed_path=f"recycle://{p.name}")

        lib_events.clear()
        asr_events.clear()
        player.commands.clear()
        summary = ctrl.delete_source_files([k_active, k_queued, k_asr, k_active], trash_handler=_ok_trash)
        assert isinstance(summary, SourceFileDeleteSummary)
        assert summary.requested_count == 3  # deduplicated
        assert summary.deleted_count == 2
        assert summary.missing_removed_count == 0
        assert summary.skipped_active_asr_count == 1
        assert summary.failed_count == 0

        by_key = {item.media_key: item for item in summary.items}
        assert by_key[k_active].deleted is True
        assert by_key[k_active].released_player is True
        assert by_key[k_active].trashed_path == f"recycle://{clip_active.name}"
        assert ("stop",) in player.commands

        assert by_key[k_queued].deleted is True
        assert by_key[k_queued].removed_from_queue is True
        assert ctrl.is_media_queued(k_queued) is False

        assert by_key[k_asr].deleted is False
        assert by_key[k_asr].skipped_active_asr is True
        assert store.get_media_file(k_asr) is not None
        assert clip_asr.exists()

        # Active media cleared & DB/FTS5/glossary bindings cascaded cleanly for deleted rows.
        assert ctrl.current_media_key is None
        assert ctrl.current_media is None
        assert ctrl.current_segments == ()
        assert store.get_media_file(k_active) is None
        assert store.get_media_file(k_queued) is None
        assert store.search_subtitles("当前播放待删文件专属词条") == []
        assert gstore.list_bindings(scope_kind="media", scope_key=k_active) == []
        assert len(lib_events) >= 1
        assert asr_events[-1] == 0

        # 2. Deleting a missing-on-disk file cleans DB while leaving unrelated active playback untouched!
        ctrl.open_media(k_unrelated, autoplay=True)
        clip_missing.unlink()
        player.commands.clear()
        missing_summary = ctrl.delete_source_files(
            [k_missing],
            trash_handler=lambda _p: TrashResult(ok=False, error="not found", error_code="not_found"),
        )
        assert missing_summary.deleted_count == 0
        assert missing_summary.missing_removed_count == 1
        assert missing_summary.failed_count == 0
        assert missing_summary.items[0].deleted is True
        assert missing_summary.items[0].already_missing is True
        assert missing_summary.items[0].released_player is False
        assert store.get_media_file(k_missing) is None
        assert ctrl.current_media_key == k_unrelated
        assert player.snapshot.state == PlaybackState.PLAYING
        assert ("stop",) not in player.commands

        # 3. Transient `file_locked` right after `player.stop()` escalates to `player.close()` and succeeds!
        ctrl.open_media(k_retry, autoplay=True)
        player.commands.clear()
        retry_attempts: list[bool] = []

        def _unlock_after_close(p: Path) -> TrashResult:
            retry_attempts.append(player.is_running)
            if player.is_running:
                return TrashResult(ok=False, error="sharing violation", error_code="file_locked")
            p.unlink(missing_ok=True)
            return TrashResult(ok=True, trashed_path=f"recycle://{p.name}")

        retry_summary = ctrl.delete_source_files([k_retry], trash_handler=_unlock_after_close)
        assert retry_summary.deleted_count == 1
        assert retry_summary.failed_count == 0
        assert retry_summary.items[0].released_player is True
        assert ("stop",) in player.commands
        assert ("close",) in player.commands
        assert retry_attempts == [True, True, False]
        assert store.get_media_file(k_retry) is None

        # 4. Persistent failure (`file_locked` / `trash_unavailable`) preserves DB & transcripts!
        err_codes: dict[Path, Literal["file_locked", "trash_unavailable"]] = {
            clip_locked: "file_locked",
            clip_unavail: "trash_unavailable",
        }
        fail_summary = ctrl.delete_source_files(
            [k_locked, k_unavail],
            trash_handler=lambda p: TrashResult(
                ok=False,
                error="blocked",
                error_code=err_codes[p],
            ),
        )
        assert fail_summary.deleted_count == 0
        assert fail_summary.failed_count == 2
        fail_by_key = {item.media_key: item for item in fail_summary.items}
        assert fail_by_key[k_locked].error_code == "file_locked"
        assert "占用" in (fail_by_key[k_locked].error or "")
        assert fail_by_key[k_unavail].error_code == "trash_unavailable"
        assert "回收站" in (fail_by_key[k_unavail].error or "")
        # DB rows, subtitles, and glossary bindings MUST remain intact when trash fails!
        assert store.get_media_file(k_locked) is not None
        assert store.get_media_file(k_unavail) is not None
        assert len(store.search_subtitles("外部锁定保留文件专属词条")) == 1
        assert len(gstore.list_bindings(scope_kind="media", scope_key=k_locked)) == 1
    finally:
        ctrl.close()
        store.close()


def test_http_asr_gateway_client_and_sse_parser_enforce_trust_env_false() -> None:
    sse_payload = (
        ": keepalive\n\n"
        "id: 1\n"
        "event: asr.segment.ready\n"
        'data: {"event_type":"asr.segment.ready","timestamp_utc":"2026-12-06T12:00:00Z","sequence":1,'
        '"channel":"wield-sandbox","payload":{"timestamp_utc":"2026-12-06T12:00:00Z","job_id":"job-9",'
        '"segment":{"index":0,"start_ms":1000,"end_ms":3500,"text":"大家好，今天演示字幕工坊"},'
        '"progress_ratio":0.5,"processed_ms":3500,"total_ms":7000}}\n\n'
        "id: 2\n"
        "event: asr.job.completed\n"
        'data: {"event_type":"asr.job.completed","timestamp_utc":"2026-12-06T12:00:02Z","sequence":2,'
        '"channel":"wield-sandbox","payload":{"timestamp_utc":"2026-12-06T12:00:02Z","job_id":"job-9",'
        '"media_key":"k1","segment_count":1,"duration_ms":7000}}\n\n'
    )
    parsed = list(parse_sse_lines(sse_payload.splitlines()))
    assert len(parsed) == 2
    assert parsed[0].event_type == GatewayEventKind.ASR_SEGMENT_READY
    assert isinstance(parsed[0].payload, AsrSegmentReadyEvent)
    assert parsed[0].payload.segment.text == "大家好，今天演示字幕工坊"
    assert parsed[1].event_type == GatewayEventKind.ASR_JOB_COMPLETED

    seen_requests: list[tuple[str, str]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append((request.method, request.url.path))
        if request.method == "POST" and request.url.path == "/internal/asr/jobs":
            body = json.loads(request.content.decode("utf-8"))
            return httpx.Response(202, json={"job_id": body["job_id"], "status": "queued", "progress_ratio": 0.0})
        if request.method == "DELETE" and request.url.path.startswith("/internal/asr/jobs/"):
            jid = request.url.path.rsplit("/", 1)[-1]
            return httpx.Response(200, json={"job_id": jid, "status": "cancelled"})
        if request.method == "GET" and request.url.path == "/internal/events":
            return httpx.Response(200, text=sse_payload, headers={"content-type": "text/event-stream"})
        return httpx.Response(404)

    client = HttpAsrGatewayClient("http://127.0.0.1:11480", transport=httpx.MockTransport(_handler))
    try:
        assert client._client._trust_env is False
        prog = client.submit_asr_job(
            AsrJobRequest(job_id="job-9", media_path="sample.ts", engine=AsrEngineKind.SENSEVOICE),
            media_key="k1",
        )
        assert prog.job_id == "job-9"
        assert prog.status == TranscriptStatus.QUEUED

        events = list(client.iter_events())
        assert len(events) == 2

        cancelled = client.cancel_asr_job("job-9")
        assert cancelled is not None and cancelled.status == TranscriptStatus.CANCELLED
        assert ("POST", "/internal/asr/jobs") in seen_requests
        assert ("GET", "/internal/events") in seen_requests
        assert ("DELETE", "/internal/asr/jobs/job-9") in seen_requests
    finally:
        client.close()


def test_controller_batch_asr_sse_streaming_fts5_jump_and_export(tmp_path: Path) -> None:
    paths = resolve_paths(channel="wield-sandbox", env={"WIELD_HOME": str(tmp_path / "home")})
    paths.ensure_dirs()
    cfg_mgr = ConfigManager(paths.config / "config.toml")
    media_root = tmp_path / "recordings"
    media_root.mkdir()
    rec1 = media_root / "2026-12-01_主讲录播.ts"
    rec2 = media_root / "2026-12-02_答疑复盘.mp4"
    rec1.write_bytes(b"ts-data")
    rec2.write_bytes(b"mp4-data")

    store = MediaStore(paths.workspace / "workspace.db")
    player = MockMediaPlayerBackend(default_duration_ms=120_000)
    fake_gw = _FakeAsrGatewayClient()
    ctrl = SubtitleStudioController(
        media_store=store,
        config_manager=cfg_mgr,
        paths=paths,
        player=player,
        gateway_client=fake_gw,
    )
    try:
        # Readiness check detects missing local tools/models cleanly
        readiness = ctrl.check_readiness()
        assert readiness.is_playback_ready is False
        assert "mpv-win64" in readiness.missing_for_playback
        assert readiness.is_asr_ready is False
        assert "ffmpeg-essentials" in readiness.missing_for_asr

        root = ctrl.add_library_root(media_root)
        assert root.root_path in cfg_mgr.load().subtitle_studio.library_roots
        scan = ctrl.scan_root_sync(media_root)
        assert scan.total_found == 2

        key1 = compute_media_key(rec1)
        key2 = compute_media_key(rec2)
        ctrl.open_media(key1, autoplay=False)
        assert ctrl.current_media_key == key1

        # Serial batch queue: enqueue rec1 and rec2 -> rec1 starts immediately
        queued = ctrl.enqueue_batch_transcription([key1, key2], start_sse=False)
        assert queued == 2
        assert len(fake_gw.submitted) == 1
        job1_id = fake_gw.submitted[0][0].job_id

        # Deliver live SSE events for job 1
        seg0 = TranscriptSegment(index=0, start_ms=2_500, end_ms=6_000, text="欢迎收看普通话录播测试")
        seg1 = TranscriptSegment(index=1, start_ms=12_300, end_ms=16_800, text="这里重点介绍显存单核仲裁机制")
        ctrl.handle_gateway_event(
            GatewayEvent(
                event_type=GatewayEventKind.ASR_JOB_STARTED,
                timestamp_utc="2026-12-06T12:00:00Z",
                sequence=1,
                payload=AsrJobStartedEvent(
                    timestamp_utc="2026-12-06T12:00:00Z",
                    job_id=job1_id,
                    media_path=str(rec1),
                ),
            )
        )
        ctrl.handle_gateway_event(
            GatewayEvent(
                event_type=GatewayEventKind.ASR_SEGMENT_READY,
                timestamp_utc="2026-12-06T12:00:01Z",
                sequence=2,
                payload=AsrSegmentReadyEvent(
                    timestamp_utc="2026-12-06T12:00:01Z",
                    job_id=job1_id,
                    segment=seg0,
                    progress_ratio=0.4,
                    processed_ms=6_000,
                    total_ms=16_800,
                ),
            )
        )
        ctrl.handle_gateway_event(
            GatewayEvent(
                event_type=GatewayEventKind.ASR_SEGMENT_READY,
                timestamp_utc="2026-12-06T12:00:02Z",
                sequence=3,
                payload=AsrSegmentReadyEvent(
                    timestamp_utc="2026-12-06T12:00:02Z",
                    job_id=job1_id,
                    segment=seg1,
                    progress_ratio=0.9,
                    processed_ms=16_800,
                    total_ms=16_800,
                ),
            )
        )
        assert len(ctrl.current_segments) == 2
        assert len(store.get_segments(key1)) == 2

        # Completing job 1 automatically advances serial queue to job 2!
        ctrl.handle_gateway_event(
            GatewayEvent(
                event_type=GatewayEventKind.ASR_JOB_COMPLETED,
                timestamp_utc="2026-12-06T12:00:03Z",
                sequence=4,
                payload=AsrJobCompletedEvent(
                    timestamp_utc="2026-12-06T12:00:03Z",
                    job_id=job1_id,
                    media_key=key1,
                    segment_count=2,
                    duration_ms=16_800,
                ),
            )
        )
        assert len(fake_gw.submitted) == 2
        job2_id = fake_gw.submitted[1][0].job_id
        seg_rec2 = TranscriptSegment(index=0, start_ms=45_678, end_ms=51_200, text="答疑环节讲解量子计算入门")
        ctrl.handle_gateway_event(
            GatewayEvent(
                event_type=GatewayEventKind.ASR_SEGMENT_READY,
                timestamp_utc="2026-12-06T12:00:04Z",
                sequence=5,
                payload=AsrSegmentReadyEvent(
                    timestamp_utc="2026-12-06T12:00:04Z",
                    job_id=job2_id,
                    segment=seg_rec2,
                    progress_ratio=1.0,
                    processed_ms=51_200,
                    total_ms=51_200,
                ),
            )
        )
        ctrl.handle_gateway_event(
            GatewayEvent(
                event_type=GatewayEventKind.ASR_JOB_COMPLETED,
                timestamp_utc="2026-12-06T12:00:05Z",
                sequence=6,
                payload=AsrJobCompletedEvent(
                    timestamp_utc="2026-12-06T12:00:05Z",
                    job_id=job2_id,
                    media_key=key2,
                    segment_count=1,
                    duration_ms=51_200,
                ),
            )
        )

        # Export SRT & TXT to default exports directory
        srt_path = ctrl.export_current_subtitles(fmt="srt")
        txt_path = ctrl.export_current_subtitles(fmt="txt", include_timestamps=True)
        assert srt_path.parent == default_export_dir(paths)
        assert srt_path.is_file()
        srt_text = srt_path.read_text(encoding="utf-8")
        assert "00:00:02,500 --> 00:00:06,000" in srt_text
        assert "显存单核仲裁机制" in srt_text
        assert "[00:00:12,300 --> 00:00:16,800] 这里重点介绍显存单核仲裁机制" in txt_path.read_text(encoding="utf-8")

        # Cross-file Mandarin FTS5 search hit jumps from rec1 -> rec2 at exact millisecond
        hits = ctrl.search_all_subtitles("量子计算")
        assert len(hits) == 1
        assert hits[0].media_key == key2
        assert ctrl.jump_to_search_hit(hits[0], autoplay=True) is True
        assert ctrl.current_media_key == key2
        assert ("seek_ms", 45_678, True) in player.commands
        assert player.snapshot.position_ms == 45_678
        assert player.snapshot.state == PlaybackState.PLAYING

        # Cancellation path
        job3 = ctrl.start_transcription(key1, start_sse=False)
        assert job3 is not None
        assert ctrl.cancel_active_transcription() is True
        assert job3 in fake_gw.cancelled
        entry1 = store.get_media_file(key1)
        assert entry1 is not None and entry1.transcript_status == TranscriptStatus.CANCELLED

        # Failure event path
        job4 = ctrl.start_transcription(key1, start_sse=False)
        assert job4 is not None
        ctrl.handle_gateway_event(
            GatewayEvent(
                event_type=GatewayEventKind.ASR_JOB_FAILED,
                timestamp_utc="2026-12-06T12:00:09Z",
                sequence=7,
                payload=AsrJobFailedEvent(
                    timestamp_utc="2026-12-06T12:00:09Z",
                    job_id=job4,
                    error_message="synthetic decode error",
                    cancelled=False,
                ),
            )
        )
        entry1_failed = store.get_media_file(key1)
        assert entry1_failed is not None and entry1_failed.transcript_status == TranscriptStatus.FAILED
    finally:
        ctrl.close()
        store.close()


def test_dependency_readiness_detects_installed_local_assets(tmp_path: Path) -> None:
    paths = resolve_paths(channel="wield-sandbox", env={"WIELD_HOME": str(tmp_path / "home")})
    paths.ensure_dirs()
    (paths.bin / "mpv").mkdir(parents=True, exist_ok=True)
    (paths.bin / "mpv" / "mpv.exe").write_bytes(b"mpv")
    (paths.bin / "ffmpeg").mkdir(parents=True, exist_ok=True)
    (paths.bin / "ffmpeg" / "ffmpeg.exe").write_bytes(b"ffmpeg")
    (paths.bin / "ffmpeg" / "ffprobe.exe").write_bytes(b"ffprobe")
    (paths.models / "vad").mkdir(parents=True, exist_ok=True)
    (paths.models / "vad" / "silero_vad_v5.onnx").write_bytes(b"vad")
    asr_dir = paths.models / "asr" / "sensevoice-small-int8"
    asr_dir.mkdir(parents=True, exist_ok=True)
    (asr_dir / "model.int8.onnx").write_bytes(b"model")
    (asr_dir / "tokens.txt").write_text("zh\n", encoding="utf-8")
    env_dir = paths.envs / "asr-cpu"
    env_dir.mkdir(parents=True, exist_ok=True)
    (env_dir / "pyvenv.cfg").write_text("home = .\n", encoding="utf-8")
    py_bin = env_dir / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    py_bin.parent.mkdir(parents=True, exist_ok=True)
    py_bin.write_bytes(b"py")

    ready = inspect_studio_dependencies(paths, WieldConfig())
    assert ready.is_playback_ready is True
    assert ready.is_asr_ready is True
    assert ready.missing_for_playback == ()
    assert ready.missing_for_asr == ()
    assert ready.active_asr_display_name == "SenseVoiceSmall INT8"
    assert ready.active_asr_engine == "SenseVoice"


def test_dependency_readiness_supports_all_9_asr_engines_and_custom_hf_models(tmp_path: Path) -> None:
    paths = resolve_paths(channel="wield-sandbox", env={"WIELD_HOME": str(tmp_path / "home")})
    paths.ensure_dirs()
    (paths.bin / "mpv").mkdir(parents=True, exist_ok=True)
    (paths.bin / "mpv" / "mpv.exe").write_bytes(b"mpv")
    (paths.bin / "ffmpeg").mkdir(parents=True, exist_ok=True)
    (paths.bin / "ffmpeg" / "ffmpeg.exe").write_bytes(b"ffmpeg")
    (paths.bin / "ffmpeg" / "ffprobe.exe").write_bytes(b"ffprobe")
    (paths.models / "vad").mkdir(parents=True, exist_ok=True)
    (paths.models / "vad" / "silero_vad_v5.onnx").write_bytes(b"vad")
    env_dir = paths.envs / "asr-cpu"
    env_dir.mkdir(parents=True, exist_ok=True)
    (env_dir / "pyvenv.cfg").write_text("home = .\n", encoding="utf-8")
    py_bin = env_dir / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    py_bin.parent.mkdir(parents=True, exist_ok=True)
    py_bin.write_bytes(b"py")

    def _write_files(base: Path, rel_files: tuple[str, ...]) -> None:
        for rel in rel_files:
            target = base / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"synthetic-weights")

    # Curated 7 ASR engine layouts
    curated_cases: list[tuple[str, str, tuple[str, ...], str]] = [
        ("sensevoice", "sensevoice-small-int8", ("model.int8.onnx", "tokens.txt"), "SenseVoice"),
        ("paraformer", "paraformer-zh-int8", ("model.int8.onnx", "tokens.txt"), "Paraformer"),
        ("firered_asr2_ctc", "firered-asr2-ctc-int8", ("model.int8.onnx", "tokens.txt"), "FireRedASR2-CTC"),
        (
            "firered_asr2_aed",
            "firered-asr2-aed-int8",
            ("encoder.int8.onnx", "decoder.int8.onnx", "tokens.txt"),
            "FireRedASR2-AED",
        ),
        (
            "funasr_nano",
            "funasr-nano-int8",
            ("encoder_adaptor.int8.onnx", "llm.int8.onnx", "embedding.int8.onnx", "Qwen3-0.6B/tokenizer.json"),
            "Fun-ASR-Nano",
        ),
        (
            "qwen3_asr",
            "qwen3-asr-0.6b-int8",
            ("conv_frontend.onnx", "encoder.int8.onnx", "decoder.int8.onnx", "tokenizer/vocab.json"),
            "Qwen3-ASR",
        ),
        (
            "whisper",
            "whisper-large-v3-turbo-int8",
            ("turbo-encoder.int8.onnx", "turbo-decoder.int8.onnx", "turbo-tokens.txt"),
            "Whisper",
        ),
    ]

    for engine, model_id, rel_files, expected_engine_label in curated_cases:
        cfg = WieldConfig(asr=AsrConfig(default_engine=engine, default_model_id=model_id))  # type: ignore[arg-type]
        # Before installing files -> missing_for_asr includes model_id
        before = inspect_studio_dependencies(paths, cfg)
        assert before.is_asr_ready is False
        assert model_id in before.missing_for_asr

        # Partial layout (missing first file) -> still not ready
        model_dir = paths.models / "asr" / model_id
        _write_files(model_dir, rel_files[1:])
        partial = inspect_studio_dependencies(paths, cfg)
        assert partial.is_asr_ready is False
        assert model_id in partial.missing_for_asr

        # Complete layout -> ready!
        _write_files(model_dir, (rel_files[0],))
        ready = inspect_studio_dependencies(paths, cfg)
        assert ready.is_asr_ready is True
        assert ready.asr_model_dir == model_dir.resolve()
        assert ready.active_asr_engine == expected_engine_label
        assert ready.active_asr_model_id == model_id

    # Custom HF models for the remaining 2 engines: transducer & cohere_transcribe
    trans_repo = "csukuangfj2/sherpa-onnx-zipformer-zh-punct-int8"
    trans_slug = sanitize_hf_repo_slug(trans_repo)
    trans_entry = CustomAsrModelEntry(
        asset_id=f"hf-{trans_slug}",
        display_name="Zipformer ZH Punct INT8",
        hf_repo_id=trans_repo,
        engine="transducer",
        relative_target=f"models/asr/hf/{trans_slug}",
    )
    trans_cfg = WieldConfig(
        asr=AsrConfig(default_engine="transducer", default_model_id=trans_entry.asset_id),
        custom_asr_models=[trans_entry],
    )
    trans_dir = paths.models / "asr" / "hf" / trans_slug
    _write_files(trans_dir, ("encoder-epoch-99-avg-1.int8.onnx", "decoder-epoch-99-avg-1.onnx", "tokens.txt"))
    assert inspect_studio_dependencies(paths, trans_cfg).is_asr_ready is False  # missing joiner
    _write_files(trans_dir, ("joiner-epoch-99-avg-1.int8.onnx",))
    trans_ready = inspect_studio_dependencies(paths, trans_cfg)
    assert trans_ready.is_asr_ready is True
    assert trans_ready.asr_model_dir == trans_dir.resolve()
    assert trans_ready.active_asr_display_name == "Zipformer ZH Punct INT8"
    assert trans_ready.active_asr_engine == "Transducer"

    cohere_repo = "csukuangfj2/sherpa-onnx-cohere-transcribe-14-lang-int8"
    cohere_slug = sanitize_hf_repo_slug(cohere_repo)
    cohere_entry = CustomAsrModelEntry(
        asset_id=f"hf-{cohere_slug}",
        display_name="Cohere Transcribe 14-Lang INT8",
        hf_repo_id=cohere_repo,
        engine="cohere_transcribe",
        relative_target=f"models/asr/hf/{cohere_slug}",
    )
    cohere_cfg = WieldConfig(
        asr=AsrConfig(default_engine="cohere_transcribe", default_model_id=cohere_entry.asset_id),
        custom_asr_models=[cohere_entry],
    )
    cohere_dir = paths.models / "asr" / "hf" / cohere_slug
    _write_files(cohere_dir, ("encoder.int8.onnx", "decoder.int8.onnx", "tokens.txt"))
    cohere_ready = inspect_studio_dependencies(paths, cohere_cfg)
    assert cohere_ready.is_asr_ready is True
    assert cohere_ready.asr_model_dir == cohere_dir.resolve()
    assert cohere_ready.active_asr_display_name == "Cohere Transcribe 14-Lang INT8"
    assert cohere_ready.active_asr_engine == "Cohere Transcribe"

    # 10th engine: qwen3_asr_torch -> requires safetensors + config.json + tokenizer AND envs/asr-torch-cuda!
    qwen3_torch_cfg = WieldConfig(asr=AsrConfig(default_engine="qwen3_asr_torch", default_model_id="qwen3-asr-1.7b-hf"))
    qwen3_torch_dir = paths.models / "asr" / "qwen3-asr-1.7b-hf"

    # validate_asr_model_dir rejects missing config, empty safetensors, or missing tokenizer
    assert validate_asr_model_dir(qwen3_torch_dir, "qwen3_asr_torch") is False
    qwen3_torch_dir.mkdir(parents=True, exist_ok=True)
    (qwen3_torch_dir / "config.json").write_text('{"model_type": "qwen3_asr"}', encoding="utf-8")
    (qwen3_torch_dir / "model.safetensors").write_bytes(b"")  # empty -> invalid!
    (qwen3_torch_dir / "tokenizer.json").write_text('{"version": "1.0"}', encoding="utf-8")
    assert validate_asr_model_dir(qwen3_torch_dir, "qwen3_asr_torch") is False

    (qwen3_torch_dir / "model.safetensors").write_bytes(b"SAFETENSORS-BYTES")
    assert validate_asr_model_dir(qwen3_torch_dir, "qwen3_asr_torch") is True

    # Also accepts vocab.json when tokenizer.json is absent
    (qwen3_torch_dir / "tokenizer.json").unlink()
    assert validate_asr_model_dir(qwen3_torch_dir, "qwen3_asr_torch") is False
    (qwen3_torch_dir / "vocab.json").write_text('{"a": 0}', encoding="utf-8")
    assert validate_asr_model_dir(qwen3_torch_dir, "qwen3_asr_torch") is True

    # Even though envs/asr-cpu is installed, qwen3_asr_torch requires envs/asr-torch-cuda!
    missing_cuda_env = inspect_studio_dependencies(paths, qwen3_torch_cfg)
    assert missing_cuda_env.is_asr_ready is False
    assert missing_cuda_env.asr_model_dir == qwen3_torch_dir.resolve()
    assert missing_cuda_env.asr_env_python is None
    assert "asr-env-torch-cuda" in missing_cuda_env.missing_for_asr
    assert "asr-env-cpu" not in missing_cuda_env.missing_for_asr
    assert "隔离 ASR PyTorch CUDA 环境 (envs/asr-torch-cuda)" in missing_cuda_env.asr_readiness_hint

    # Missing pyvenv.cfg inside envs/asr-torch-cuda stays not ready
    torch_env_dir = paths.envs / "asr-torch-cuda"
    torch_py_bin = torch_env_dir / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    torch_py_bin.parent.mkdir(parents=True, exist_ok=True)
    torch_py_bin.write_bytes(b"py-torch")
    assert inspect_studio_dependencies(paths, qwen3_torch_cfg).is_asr_ready is False

    # Adding pyvenv.cfg completes envs/asr-torch-cuda readiness!
    (torch_env_dir / "pyvenv.cfg").write_text("home = .\n", encoding="utf-8")
    qwen3_torch_ready = inspect_studio_dependencies(paths, qwen3_torch_cfg)
    assert qwen3_torch_ready.is_asr_ready is True
    assert qwen3_torch_ready.asr_env_python == torch_py_bin
    assert qwen3_torch_ready.active_asr_display_name == "Qwen3-ASR-1.7B (PyTorch CUDA)"
    assert qwen3_torch_ready.active_asr_engine == "Qwen3-ASR (PyTorch CUDA)"
    assert qwen3_torch_ready.asr_readiness_hint == ""

    # SubtitleStudioController propagates config.asr.use_forced_aligner in AsrJobRequest!
    media_root = tmp_path / "qwen3_media"
    media_root.mkdir()
    sample_vid = media_root / "qwen3_align_test.mp4"
    sample_vid.write_bytes(b"mp4")
    store = MediaStore(":memory:")
    store.scan_directory(media_root)
    vid_key = compute_media_key(sample_vid)
    fake_gw = _FakeAsrGatewayClient()
    ctrl_true = SubtitleStudioController(
        media_store=store,
        config=WieldConfig(
            asr=AsrConfig(
                default_engine="qwen3_asr_torch",
                default_model_id="qwen3-asr-1.7b-hf",
                use_forced_aligner=True,
            )
        ),
        paths=paths,
        player=MockMediaPlayerBackend(),
        gateway_client=fake_gw,
    )
    try:
        assert ctrl_true.start_transcription(vid_key, start_sse=False) is not None
        req_true = fake_gw.submitted[-1][0]
        assert req_true.engine == AsrEngineKind.QWEN3_ASR_TORCH
        assert req_true.model_id == "qwen3-asr-1.7b-hf"
        assert req_true.use_forced_aligner is True

        ctrl_true.cancel_active_transcription()
        ctrl_true._config.asr.use_forced_aligner = False
        assert ctrl_true.start_transcription(vid_key, start_sse=False) is not None
        req_false = fake_gw.submitted[-1][0]
        assert req_false.use_forced_aligner is False

        # Session language override + hotword prompt passthrough (also feeds Issue #54 Bangumi glossaries!)
        assert ctrl_true.asr_language_override is None
        assert ctrl_true.asr_prompt == ""
        option_events: list[tuple[str, str]] = []
        ctrl_true.add_asr_options_listener(lambda lang, prompt: option_events.append((lang, prompt)))

        assert ctrl_true.set_asr_language("ja") == "ja"
        assert ctrl_true.asr_language_override == "ja"
        assert ctrl_true.effective_asr_language == "ja"
        assert ctrl_true.set_asr_prompt("  千早爱音、高松灯、羊宫妃那  ") == "千早爱音、高松灯、羊宫妃那"
        assert ctrl_true.asr_prompt == "千早爱音、高松灯、羊宫妃那"
        assert option_events[-1] == ("ja", "千早爱音、高松灯、羊宫妃那")

        ctrl_true.cancel_active_transcription()
        assert ctrl_true.start_transcription(vid_key, start_sse=False) is not None
        req_ja = fake_gw.submitted[-1][0]
        assert req_ja.language == "ja"
        assert req_ja.prompt == "千早爱音、高松灯、羊宫妃那"

        # Resetting override restores global config language; oversized prompt bounds cleanly <= 4096 chars
        assert ctrl_true.set_asr_language("") == "zh"
        assert ctrl_true.asr_language_override is None
        bounded_prompt = ctrl_true.set_asr_prompt("あ" * 5000)
        assert len(bounded_prompt) == 4096
    finally:
        ctrl_true.close()
        store.close()

    # 11th engine: whisper_torch (anime-whisper-hf) requires safetensors + config.json + vocab.json & asr-torch-cuda!
    whisper_torch_cfg = WieldConfig(
        asr=AsrConfig(default_engine="whisper_torch", default_model_id="anime-whisper-hf", language="ja")
    )
    anime_dir = paths.models / "asr" / "anime-whisper-hf"
    assert validate_asr_model_dir(anime_dir, "whisper_torch") is False
    assert inspect_studio_dependencies(paths, whisper_torch_cfg).is_asr_ready is False
    assert "anime-whisper-hf" in inspect_studio_dependencies(paths, whisper_torch_cfg).missing_for_asr

    anime_dir.mkdir(parents=True, exist_ok=True)
    (anime_dir / "config.json").write_text('{"model_type": "whisper"}', encoding="utf-8")
    (anime_dir / "model.safetensors").write_bytes(b"ANIME-WHISPER-WEIGHTS")
    (anime_dir / "vocab.json").write_text('{"a": 0}', encoding="utf-8")
    assert validate_asr_model_dir(anime_dir, "whisper_torch") is True

    # Without envs/asr-torch-cuda -> not ready even when envs/asr-cpu exists!
    (torch_env_dir / "pyvenv.cfg").unlink()
    missing_whisper_env = inspect_studio_dependencies(paths, whisper_torch_cfg)
    assert missing_whisper_env.is_asr_ready is False
    assert "asr-env-torch-cuda" in missing_whisper_env.missing_for_asr
    assert "asr-env-cpu" not in missing_whisper_env.missing_for_asr

    # Restoring envs/asr-torch-cuda makes whisper_torch fully ready via check_asr_dependencies()!
    (torch_env_dir / "pyvenv.cfg").write_text("home = .\n", encoding="utf-8")
    whisper_ready = inspect_studio_dependencies(paths, whisper_torch_cfg)
    assert whisper_ready.is_asr_ready is True
    assert whisper_ready.asr_model_dir == anime_dir.resolve()
    assert whisper_ready.asr_env_python == torch_py_bin
    assert whisper_ready.active_asr_display_name == "Anime-Whisper (PyTorch CUDA)"
    assert whisper_ready.active_asr_engine == "Whisper (PyTorch CUDA)"
    store_w = MediaStore(":memory:")
    ctrl_w = SubtitleStudioController(
        media_store=store_w,
        config=whisper_torch_cfg,
        paths=paths,
        player=MockMediaPlayerBackend(),
    )
    try:
        assert ctrl_w.check_asr_dependencies().is_asr_ready is True
    finally:
        ctrl_w.close()
        store_w.close()


def test_subtitle_studio_glossary_binding_merges_hotwords_prompt(tmp_path: Path) -> None:
    """Issue #54: bound media/root glossaries merge cleanly with manual hotwords into Qwen3-ASR requests."""
    from wield.core.glossary_store import GlossaryStore
    from wield.sdk.glossary_types import GlossaryCategory

    db_path = tmp_path / "workspace.db"
    lib_dir = tmp_path / "anime_radio"
    lib_dir.mkdir()
    ep1 = lib_dir / "mygo_radio_01.mp4"
    ep1.write_bytes(b"synthetic-radio")

    mstore = MediaStore(db_path)
    gstore = GlossaryStore(db_path)
    fake_gw = _FakeAsrGatewayClient()
    try:
        scan = mstore.scan_directory(lib_dir, label="MyGO电台")
        ep1_key = compute_media_key(ep1)

        g_root = gstore.create_glossary("通用电台词库")
        gstore.add_entry(
            g_root.glossary_id,
            source_term="迷子集会",
            category=GlossaryCategory.CUSTOM,
        )
        g_media = gstore.create_glossary("MyGO 专有名词")
        gstore.add_entry(
            g_media.glossary_id,
            source_term="高松燈",
            aliases=("ともりん",),
            category=GlossaryCategory.CHARACTER,
        )
        gstore.add_entry(
            g_media.glossary_id,
            source_term="羊宮妃那",
            aliases=("羊ちゃん",),
            category=GlossaryCategory.SEIYUU,
        )
        gstore.add_entry(
            g_media.glossary_id,
            source_term="停用词条",
            enabled=False,
            category=GlossaryCategory.CUSTOM,
        )

        cfg = WieldConfig(
            asr=AsrConfig(default_engine="qwen3_asr_torch", default_model_id="qwen3-asr-1.7b-hf", language="ja")
        )
        ctrl = SubtitleStudioController(
            media_store=mstore,
            glossary_store=gstore,
            config=cfg,
            player=MockMediaPlayerBackend(),
            gateway_client=fake_gw,
        )
        try:
            ctrl.open_media(ep1_key, autoplay=False)
            assert ctrl.media_root_id_for(ep1_key) == scan.root_id

            # Bind root glossary + media glossary + manual extra hotwords
            ctrl.set_single_bound_glossary("root", scan.root_id, g_root.glossary_id)
            ctrl.set_single_bound_glossary("media", ep1_key, g_media.glossary_id)
            ctrl.set_asr_prompt("羊宮妃那、千早愛音")  # duplicate 羊宮妃那 must dedup cleanly!

            eff = ctrl.effective_asr_prompt
            assert "高松燈" in eff
            assert "ともりん" in eff
            assert "羊宮妃那" in eff
            assert "羊ちゃん" in eff
            assert "迷子集会" in eff
            assert "千早愛音" in eff
            assert "停用词条" not in eff
            assert eff.split("、").count("羊宮妃那") == 1
            assert not eff.startswith("-")

            assert ctrl.start_transcription(ep1_key, start_sse=False) is not None
            submitted_req = fake_gw.submitted[-1][0]
            assert submitted_req.engine is AsrEngineKind.QWEN3_ASR_TORCH
            assert submitted_req.prompt == eff

            # Unbinding media glossary leaves root glossary + manual hotwords
            ctrl.set_single_bound_glossary("media", ep1_key, None)
            assert "高松燈" not in ctrl.bound_glossary_prompt
            assert "迷子集会" in ctrl.bound_glossary_prompt
        finally:
            ctrl.close()
    finally:
        gstore.close(checkpoint=True)
        mstore.close(checkpoint=True)


def test_multithreaded_sse_streaming_and_background_player_snapshot_on_disk_db(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression test: off-owner-thread SSE & player callbacks never hit SQLite check_same_thread errors."""
    db_path = tmp_path / "workspace.db"
    # Default check_same_thread=True!
    store = MediaStore(db_path)
    media_root = tmp_path / "recordings"
    media_root.mkdir()
    rec1 = media_root / "线程测试_01.ts"
    rec2 = media_root / "线程测试_02.mp4"
    rec1.write_bytes(b"ts")
    rec2.write_bytes(b"mp4")
    store.scan_directory(media_root)
    key1 = compute_media_key(rec1)
    key2 = compute_media_key(rec2)

    class _StreamingQueueGateway:
        def __init__(self) -> None:
            self.submitted: list[tuple[AsrJobRequest, str]] = []
            self.submitted_event = threading.Event()
            self.second_submitted_event = threading.Event()
            self.events: queue.Queue[GatewayEvent | None] = queue.Queue()

        def submit_asr_job(self, request: AsrJobRequest, *, media_key: str = "") -> AsrJobProgress:
            self.submitted.append((request, media_key))
            if len(self.submitted) == 1:
                self.submitted_event.set()
            elif len(self.submitted) >= 2:
                self.second_submitted_event.set()
            return AsrJobProgress(job_id=request.job_id, status=TranscriptStatus.QUEUED)

        def cancel_asr_job(self, job_id: str) -> AsrJobProgress | None:
            return AsrJobProgress(job_id=job_id, status=TranscriptStatus.CANCELLED)

        def iter_events(
            self,
            *,
            last_event_id: int | None = None,
            stop_event: threading.Event | None = None,
        ) -> Iterator[GatewayEvent]:
            del last_event_id
            while stop_event is None or not stop_event.is_set():
                try:
                    ev = self.events.get(timeout=0.05)
                except queue.Empty:
                    continue
                if ev is None:
                    break
                yield ev

        def close(self) -> None:
            self.events.put(None)

    gateway = _StreamingQueueGateway()
    player = MockMediaPlayerBackend(default_duration_ms=0)
    ctrl = SubtitleStudioController(
        media_store=store,
        player=player,
        gateway_client=gateway,
    )

    duration_write_calls: list[tuple[str, int, int]] = []
    orig_update_duration = MediaStore.update_media_duration

    def _spy_update_duration(self_store: MediaStore, media_key: str, duration_ms: int) -> None:
        duration_write_calls.append((media_key, duration_ms, threading.get_ident()))
        orig_update_duration(self_store, media_key, duration_ms)

    monkeypatch.setattr(MediaStore, "update_media_duration", _spy_update_duration)

    try:
        ctrl.open_media(key1, autoplay=False)

        # (a) Start real daemon SSE worker thread via enqueue_batch_transcription(..., start_sse=True)
        assert ctrl.enqueue_batch_transcription([key1, key2], start_sse=True) == 2
        assert gateway.submitted_event.wait(timeout=3.0)
        job1_id = gateway.submitted[0][0].job_id

        seg0 = TranscriptSegment(index=0, start_ms=1_000, end_ms=3_000, text="后台线程流式字幕第一条")
        seg1 = TranscriptSegment(index=1, start_ms=3_500, end_ms=6_200, text="后台线程流式字幕第二条")
        gateway.events.put(
            GatewayEvent(
                event_type=GatewayEventKind.ASR_JOB_STARTED,
                timestamp_utc="2026-12-06T12:00:00Z",
                sequence=1,
                payload=AsrJobStartedEvent(
                    timestamp_utc="2026-12-06T12:00:00Z",
                    job_id=job1_id,
                    media_path=str(rec1),
                ),
            )
        )
        gateway.events.put(
            GatewayEvent(
                event_type=GatewayEventKind.ASR_SEGMENT_READY,
                timestamp_utc="2026-12-06T12:00:01Z",
                sequence=2,
                payload=AsrSegmentReadyEvent(
                    timestamp_utc="2026-12-06T12:00:01Z",
                    job_id=job1_id,
                    segment=seg0,
                    progress_ratio=0.5,
                    processed_ms=3_000,
                    total_ms=6_200,
                ),
            )
        )
        gateway.events.put(
            GatewayEvent(
                event_type=GatewayEventKind.ASR_SEGMENT_READY,
                timestamp_utc="2026-12-06T12:00:02Z",
                sequence=3,
                payload=AsrSegmentReadyEvent(
                    timestamp_utc="2026-12-06T12:00:02Z",
                    job_id=job1_id,
                    segment=seg1,
                    progress_ratio=1.0,
                    processed_ms=6_200,
                    total_ms=6_200,
                ),
            )
        )
        gateway.events.put(
            GatewayEvent(
                event_type=GatewayEventKind.ASR_JOB_COMPLETED,
                timestamp_utc="2026-12-06T12:00:03Z",
                sequence=4,
                payload=AsrJobCompletedEvent(
                    timestamp_utc="2026-12-06T12:00:03Z",
                    job_id=job1_id,
                    media_key=key1,
                    segment_count=2,
                    duration_ms=6_200,
                ),
            )
        )

        # Completing job 1 on the SSE thread must advance the serial queue to job 2!
        assert gateway.second_submitted_event.wait(timeout=3.0)
        assert ctrl.last_sse_error == ""
        assert len(gateway.submitted) == 2
        job2_id = gateway.submitted[1][0].job_id

        seg_rec2 = TranscriptSegment(index=0, start_ms=5_000, end_ms=8_000, text="第二个任务在后台线程完成")
        gateway.events.put(
            GatewayEvent(
                event_type=GatewayEventKind.ASR_SEGMENT_READY,
                timestamp_utc="2026-12-06T12:00:04Z",
                sequence=5,
                payload=AsrSegmentReadyEvent(
                    timestamp_utc="2026-12-06T12:00:04Z",
                    job_id=job2_id,
                    segment=seg_rec2,
                    progress_ratio=1.0,
                    processed_ms=8_000,
                    total_ms=8_000,
                ),
            )
        )
        gateway.events.put(
            GatewayEvent(
                event_type=GatewayEventKind.ASR_JOB_COMPLETED,
                timestamp_utc="2026-12-06T12:00:05Z",
                sequence=6,
                payload=AsrJobCompletedEvent(
                    timestamp_utc="2026-12-06T12:00:05Z",
                    job_id=job2_id,
                    media_key=key2,
                    segment_count=1,
                    duration_ms=8_000,
                ),
            )
        )
        gateway.events.put(None)

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            e2 = store.get_media_file(key2)
            if e2 is not None and e2.transcript_status == TranscriptStatus.COMPLETED:
                break
            time.sleep(0.02)

        assert ctrl.last_sse_error == ""
        assert store.get_segments(key1) == [seg0, seg1]
        assert store.get_segments(key2) == [seg_rec2]
        entry1 = store.get_media_file(key1)
        entry2 = store.get_media_file(key2)
        assert entry1 is not None and entry1.transcript_status == TranscriptStatus.COMPLETED
        assert entry2 is not None and entry2.transcript_status == TranscriptStatus.COMPLETED

        # (b) Background IPC thread firing playback snapshots persists duration_ms once without repeated writes
        bg_errors: list[BaseException] = []

        def _bg_player_ticks() -> None:
            try:
                base = player.snapshot
                player._emit(replace(base, state=PlaybackState.PLAYING, duration_ms=98_765, position_ms=12_000))
                player._emit(replace(base, state=PlaybackState.PLAYING, duration_ms=98_765, position_ms=13_000))
                player._emit(replace(base, state=PlaybackState.PLAYING, duration_ms=98_765, position_ms=14_000))
            except BaseException as exc:  # pragma: no cover
                bg_errors.append(exc)

        bg_thread = threading.Thread(target=_bg_player_ticks, name="test-bg-mpv-ipc")
        bg_thread.start()
        bg_thread.join(timeout=3.0)
        assert not bg_thread.is_alive()
        assert bg_errors == []

        persisted_entry1 = store.get_media_file(key1)
        assert persisted_entry1 is not None and persisted_entry1.duration_ms == 98_765
        assert ctrl.current_media is not None and ctrl.current_media.duration_ms == 98_765
        assert len(duration_write_calls) == 1
        assert duration_write_calls[0][0] == key1
        assert duration_write_calls[0][1] == 98_765
        assert duration_write_calls[0][2] != threading.get_ident()

        # (c) HttpAsrGatewayClient.close() closes active sse_client cleanly
        http_client = HttpAsrGatewayClient("http://127.0.0.1:11480")
        dummy_sse = httpx.Client(trust_env=False)
        http_client._active_sse_client = dummy_sse
        http_client.close()
        assert dummy_sse.is_closed is True
        assert http_client._active_sse_client is None
    finally:
        ctrl.close()
        store.close()


def test_seek_guard_blocks_stale_mpv_time_pos_and_auto_recovers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue #50: stale in-flight mpv time-pos after seek_ms/jump_to_segment never reverts position or active row."""

    class _AsyncSeekPlayerBackend(MockMediaPlayerBackend):
        """Simulates real async mpv IPC where seek_ms/play do not emit updated time-pos synchronously."""

        def seek_ms(self, position_ms: int, *, exact: bool = True) -> None:
            clamped = max(0, int(position_ms))
            if self._snapshot.duration_ms > 0:
                clamped = min(clamped, self._snapshot.duration_ms)
            self.commands.append(("seek_ms", clamped, exact))

        def play(self) -> None:
            self.commands.append(("play",))

    fake_now = [1_000.0]
    monkeypatch.setattr(time, "monotonic", lambda: fake_now[0])

    store = MediaStore(":memory:")
    media_root = tmp_path / "long_rec"
    media_root.mkdir()
    rec = media_root / "2026-12-07_一小时直播录播.ts"
    rec.write_bytes(b"ts-data")
    store.scan_directory(media_root)
    key = compute_media_key(rec)

    segments = [
        TranscriptSegment(
            index=i,
            start_ms=i * 6_000,
            end_ms=i * 6_000 + 5_000,
            text=f"第{i}句测试普通话字幕内容",
        )
        for i in range(450)
    ]
    store.begin_transcription(key, AsrEngineKind.SENSEVOICE, "sensevoice-small-int8")
    store.append_segments(key, segments)
    store.finish_transcription(key, TranscriptStatus.COMPLETED)

    player = _AsyncSeekPlayerBackend(default_duration_ms=3_600_000)
    ctrl = SubtitleStudioController(
        media_store=store,
        player=player,
        gateway_client=_FakeAsrGatewayClient(),
    )
    observed: list[tuple[int, int]] = []
    ctrl.add_playback_listener(lambda snap, idx, _seg: observed.append((snap.position_ms, idx)))

    try:
        ctrl.open_media(key, autoplay=False)
        # Start playing around minute 25 (segment #250: 1_500_000..1_505_000 ms)
        player._emit(
            PlaybackSnapshot(
                state=PlaybackState.PLAYING,
                media_path=str(rec),
                position_ms=25 * 60 * 1_000,
                duration_ms=3_600_000,
            )
        )
        assert ctrl.active_segment_index == 250
        assert ctrl.playback_snapshot.position_ms == 25 * 60 * 1_000

        # 1. jump_to_segment to minute 26 (segment #260: 1_560_000 ms) -> optimistic update immediately!
        observed.clear()
        ctrl.jump_to_segment(segments[260], autoplay=True)
        assert ctrl.playback_snapshot.position_ms == 26 * 60 * 1_000
        assert ctrl.active_segment_index == 260
        assert observed[-1] == (26 * 60 * 1_000, 260)

        # Stale in-flight pre-seek time-pos from minute 25 arrives within the guard window:
        # position_ms & active_segment_index MUST NOT revert, while speed/volume/state still update!
        fake_now[0] += 0.10
        player._emit(
            PlaybackSnapshot(
                state=PlaybackState.PLAYING,
                media_path=str(rec),
                position_ms=25 * 60 * 1_000 + 400,
                duration_ms=3_600_000,
                speed=1.5,
                volume=72.0,
            )
        )
        assert ctrl.playback_snapshot.position_ms == 26 * 60 * 1_000
        assert ctrl.active_segment_index == 260
        assert ctrl.playback_snapshot.speed == pytest.approx(1.5)
        assert ctrl.playback_snapshot.volume == pytest.approx(72.0)

        # Landed post-seek snapshot near minute 26 clears the guard and resumes normal tracking
        fake_now[0] += 0.10
        player._emit(
            PlaybackSnapshot(
                state=PlaybackState.PLAYING,
                media_path=str(rec),
                position_ms=26 * 60 * 1_000 + 250,
                duration_ms=3_600_000,
                speed=1.5,
                volume=72.0,
            )
        )
        assert ctrl.playback_snapshot.position_ms == 26 * 60 * 1_000 + 250
        assert ctrl.active_segment_index == 260

        # Normal playback progression after guard clears
        fake_now[0] += 0.10
        player._emit(
            PlaybackSnapshot(
                state=PlaybackState.PLAYING,
                media_path=str(rec),
                position_ms=26 * 60 * 1_000 + 12_500,
                duration_ms=3_600_000,
                speed=1.5,
                volume=72.0,
            )
        )
        assert ctrl.active_segment_index == 262
        assert ctrl.playback_snapshot.position_ms == 26 * 60 * 1_000 + 12_500

        # 2. seek_ms to minute 35 (2_100_000 ms, segment #350) blocks stale minute 26 snapshots
        ctrl.seek_ms(35 * 60 * 1_000, exact=True)
        assert ctrl.playback_snapshot.position_ms == 35 * 60 * 1_000
        assert ctrl.active_segment_index == 350

        fake_now[0] += 0.20
        player._emit(
            PlaybackSnapshot(
                state=PlaybackState.PLAYING,
                media_path=str(rec),
                position_ms=26 * 60 * 1_000 + 13_000,
                duration_ms=3_600_000,
            )
        )
        assert ctrl.playback_snapshot.position_ms == 35 * 60 * 1_000
        assert ctrl.active_segment_index == 350

        # 3. Guard auto-expires cleanly once SEEK_GUARD_WINDOW_SEC elapses
        fake_now[0] += SEEK_GUARD_WINDOW_SEC + 0.05
        player._emit(
            PlaybackSnapshot(
                state=PlaybackState.PLAYING,
                media_path=str(rec),
                position_ms=30 * 60 * 1_000,
                duration_ms=3_600_000,
            )
        )
        assert ctrl.playback_snapshot.position_ms == 30 * 60 * 1_000
        assert ctrl.active_segment_index == 300
    finally:
        ctrl.close()
        store.close()


def test_real_mpv_subprocess_player_seek_guard_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue #50: real MpvSubprocessPlayer + InMemoryIpcTransport never snaps back on stale mpv time-pos."""
    from wield.media.mpv_backend import InMemoryIpcTransport, ManagedProcess, MpvSubprocessPlayer

    class _StubProc:
        def __init__(self, pid: int = 61001) -> None:
            self._pid = pid
            self._running = True

        @property
        def pid(self) -> int:
            return self._pid

        @property
        def is_running(self) -> bool:
            return self._running

        def terminate(self, timeout_sec: float = 2.0) -> None:
            del timeout_sec
            self._running = False

        def close(self) -> None:
            self._running = False

    class _StubLauncher:
        def spawn(self, argv: list[str]) -> ManagedProcess:
            del argv
            return _StubProc()

    class _EchoingNonMpvAsyncBackend:
        """Non-mpv async backend that emits synchronous optimistic echo during seek_ms()."""

        def __init__(self) -> None:
            self._snapshot = PlaybackSnapshot(
                state=PlaybackState.PAUSED,
                media_path="echo.ts",
                position_ms=25 * 60 * 1_000,
                duration_ms=3_600_000,
            )
            self._listeners: list[object] = []

        @property
        def snapshot(self) -> PlaybackSnapshot:
            return self._snapshot

        @property
        def is_running(self) -> bool:
            return True

        def add_listener(self, cb):
            self._listeners.append(cb)
            return lambda: self._listeners.remove(cb) if cb in self._listeners else None

        def add_frame_geometry_listener(self, cb):
            del cb
            return lambda: None

        def emit(self, snap: PlaybackSnapshot) -> None:
            self._snapshot = snap
            for cb in list(self._listeners):
                cb(snap)  # type: ignore[operator]

        def start(self, wid: int | None = None) -> None:
            del wid

        def load_file(self, path: Path, *, autoplay: bool = True) -> None:
            self.emit(
                replace(
                    self._snapshot,
                    media_path=str(path),
                    state=PlaybackState.PLAYING if autoplay else PlaybackState.PAUSED,
                    position_ms=0,
                )
            )

        def play(self) -> None:
            self.emit(replace(self._snapshot, state=PlaybackState.PLAYING))

        def pause(self) -> None:
            self.emit(replace(self._snapshot, state=PlaybackState.PAUSED))

        def toggle_pause(self) -> None:
            self.pause() if self._snapshot.state == PlaybackState.PLAYING else self.play()

        def seek_ms(self, position_ms: int, *, exact: bool = True) -> None:
            del exact
            # Synchronous optimistic echo (NOT yet confirmed by underlying async engine!)
            self.emit(replace(self._snapshot, position_ms=max(0, int(position_ms))))

        def step_ms(self, delta_ms: int) -> None:
            self.seek_ms(self._snapshot.position_ms + delta_ms, exact=True)

        def set_speed(self, speed: float) -> None:
            self.emit(replace(self._snapshot, speed=float(speed)))

        def set_volume(self, volume: int) -> None:
            self.emit(replace(self._snapshot, volume=float(volume)))

        def set_muted(self, muted: bool) -> None:
            self.emit(replace(self._snapshot, muted=bool(muted)))

        def load_subtitle(self, path: Path) -> None:
            del path

        def stop(self) -> None:
            self.emit(replace(self._snapshot, state=PlaybackState.IDLE, media_path="", position_ms=0))

        def close(self) -> None:
            pass

        def probe_media(self, path: Path):
            raise NotImplementedError(path)

    fake_now = [3_000.0]
    monkeypatch.setattr(time, "monotonic", lambda: fake_now[0])

    store = MediaStore(":memory:")
    media_root = tmp_path / "mpv_long"
    media_root.mkdir()
    rec = media_root / "2026-12-07_mpv实机长录播.ts"
    rec.write_bytes(b"ts-data")
    store.scan_directory(media_root)
    key = compute_media_key(rec)

    segments = [
        TranscriptSegment(
            index=i,
            start_ms=i * 6_000,
            end_ms=i * 6_000 + 5_000,
            text=f"第{i}句真实mpv状态机测试字幕",
        )
        for i in range(450)
    ]
    store.begin_transcription(key, AsrEngineKind.SENSEVOICE, "sensevoice-small-int8")
    store.append_segments(key, segments)
    store.finish_transcription(key, TranscriptStatus.COMPLETED)

    transport = InMemoryIpcTransport()
    mpv_player = MpvSubprocessPlayer(
        mpv_path=tmp_path / "mpv.exe",
        process_launcher=_StubLauncher(),
        ipc_transport=transport,
    )
    ctrl = SubtitleStudioController(
        media_store=store,
        player=mpv_player,
        gateway_client=_FakeAsrGatewayClient(),
    )

    try:
        # Scenario 1: open_media(seek_ms=26:00) + file-loaded + time-pos: 0.0 MUST NOT snap back to #0
        ctrl.open_media(key, autoplay=True, seek_ms=26 * 60 * 1_000)
        assert ctrl.playback_snapshot.position_ms == 26 * 60 * 1_000
        assert ctrl.active_segment_index == 260

        fake_now[0] += 1.0  # large .ts load takes 1s before file-loaded
        transport.feed_message({"event": "property-change", "name": "duration", "data": 3600.0})
        transport.feed_message({"event": "property-change", "name": "time-pos", "data": 0.0})
        assert ctrl.playback_snapshot.position_ms == 26 * 60 * 1_000
        assert ctrl.active_segment_index == 260

        transport.feed_message({"event": "file-loaded"})
        assert transport.sent_commands[-1]["command"] == ["seek", 1560.0, "absolute+exact"]
        fake_now[0] += 0.1
        transport.feed_message({"event": "property-change", "name": "time-pos", "data": 0.0})
        assert ctrl.playback_snapshot.position_ms == 26 * 60 * 1_000
        assert ctrl.active_segment_index == 260

        # Landed post-seek time-pos clears guard
        fake_now[0] += 0.1
        transport.feed_message({"event": "property-change", "name": "time-pos", "data": 1560.15})
        assert ctrl.playback_snapshot.position_ms == 1_560_150
        assert ctrl.active_segment_index == 260
        assert mpv_player.has_active_seek_guard is False

        # Scenario 2: PAUSED at minute 25 (#250) -> jump_to_segment(#260, autoplay=True)
        # + async pause=False / speed / volume + stale time-pos=1500.3 MUST stay at #260!
        ctrl.pause()
        transport.feed_message({"event": "property-change", "name": "pause", "data": True})
        transport.feed_message({"event": "property-change", "name": "time-pos", "data": 1500.0})
        assert ctrl.playback_snapshot.state == PlaybackState.PAUSED
        assert ctrl.active_segment_index == 250

        ctrl.jump_to_segment(segments[260], autoplay=True)
        assert ctrl.playback_snapshot.position_ms == 26 * 60 * 1_000
        assert ctrl.active_segment_index == 260
        assert mpv_player.has_active_seek_guard is True

        fake_now[0] += 0.08
        transport.feed_message({"event": "property-change", "name": "pause", "data": False})
        transport.feed_message({"event": "property-change", "name": "speed", "data": 1.5})
        transport.feed_message({"event": "property-change", "name": "volume", "data": 72.0})
        assert ctrl.playback_snapshot.state == PlaybackState.PLAYING
        assert ctrl.playback_snapshot.speed == pytest.approx(1.5)
        assert ctrl.playback_snapshot.volume == pytest.approx(72.0)
        assert ctrl.playback_snapshot.position_ms == 26 * 60 * 1_000
        assert ctrl.active_segment_index == 260

        fake_now[0] += 0.08
        transport.feed_message({"event": "property-change", "name": "time-pos", "data": 1500.3})
        assert ctrl.playback_snapshot.position_ms == 26 * 60 * 1_000
        assert ctrl.active_segment_index == 260

        # Exact landing (1560.0) clears both mpv & controller guards, so 1572.0 advances immediately
        fake_now[0] += 0.08
        transport.feed_message({"event": "property-change", "name": "time-pos", "data": 1560.0})
        assert mpv_player.has_active_seek_guard is False
        fake_now[0] += 0.05
        transport.feed_message({"event": "property-change", "name": "time-pos", "data": 1572.0})
        assert ctrl.playback_snapshot.position_ms == 1_572_000
        assert ctrl.active_segment_index == 262

        # Scenario 3: seek_ms(35:00) + stale time-pos=1500.6 stays at #350; deadline expiry auto-recovers
        ctrl.seek_ms(35 * 60 * 1_000, exact=True)
        assert ctrl.playback_snapshot.position_ms == 35 * 60 * 1_000
        assert ctrl.active_segment_index == 350

        fake_now[0] += 0.15
        transport.feed_message({"event": "property-change", "name": "time-pos", "data": 1500.6})
        assert ctrl.playback_snapshot.position_ms == 35 * 60 * 1_000
        assert ctrl.active_segment_index == 350

        fake_now[0] += SEEK_GUARD_WINDOW_SEC + 0.05
        transport.feed_message({"event": "property-change", "name": "time-pos", "data": 1800.0})
        assert ctrl.playback_snapshot.position_ms == 1_800_000
        assert ctrl.active_segment_index == 300
    finally:
        ctrl.close()
        mpv_player.close()

    # Scenario 4: Non-mpv async backend with synchronous optimistic echo inside seek_ms() stays guarded!
    echo_player = _EchoingNonMpvAsyncBackend()
    ctrl_echo = SubtitleStudioController(
        media_store=store,
        player=echo_player,  # type: ignore[arg-type]
        gateway_client=_FakeAsrGatewayClient(),
    )
    try:
        ctrl_echo.open_media(key, autoplay=False)
        echo_player.emit(
            PlaybackSnapshot(
                state=PlaybackState.PAUSED,
                media_path=str(rec),
                position_ms=25 * 60 * 1_000,
                duration_ms=3_600_000,
            )
        )
        ctrl_echo.jump_to_segment(segments[260], autoplay=True)
        assert ctrl_echo.playback_snapshot.position_ms == 26 * 60 * 1_000
        assert ctrl_echo.active_segment_index == 260

        fake_now[0] += 0.10
        echo_player.emit(
            PlaybackSnapshot(
                state=PlaybackState.PLAYING,
                media_path=str(rec),
                position_ms=25 * 60 * 1_000 + 300,
                duration_ms=3_600_000,
            )
        )
        assert ctrl_echo.playback_snapshot.position_ms == 26 * 60 * 1_000
        assert ctrl_echo.active_segment_index == 260

        fake_now[0] += 0.10
        echo_player.emit(
            PlaybackSnapshot(
                state=PlaybackState.PLAYING,
                media_path=str(rec),
                position_ms=26 * 60 * 1_000 + 100,
                duration_ms=3_600_000,
            )
        )
        assert ctrl_echo.playback_snapshot.position_ms == 26 * 60 * 1_000 + 100
    finally:
        ctrl_echo.close()
        store.close()


# =============================================================================
# Part 2: Offscreen Qt Widget & MainDockWindow Integration Tests
# =============================================================================


@pytest.mark.gui
def test_virtualized_10000_media_model_filtering_and_background_scan(qapp, tmp_path: Path) -> None:
    from wield.tools.subtitle_studio.file_model import MediaFileRoles
    from wield.tools.subtitle_studio.module import SubtitleStudioModule
    from wield.ui_kit.theme import WieldTheme
    from wield.workbench import MainDockWindow

    db_path = tmp_path / "workspace.db"
    store = MediaStore(db_path)
    media_root = tmp_path / "livestreams"
    media_root.mkdir()
    records = _make_10k_records(media_root)
    store.sync_scanned_records(media_root, records)

    # Mark 2 files with distinct statuses to verify status filter bar
    key_done = compute_media_key(records[42].abs_path)
    store.begin_transcription(key_done, AsrEngineKind.SENSEVOICE, "sensevoice-small-int8")
    store.append_segments(key_done, [TranscriptSegment(index=0, start_ms=1000, end_ms=4000, text="第42期录播开场")])
    store.finish_transcription(key_done, TranscriptStatus.COMPLETED)

    key_fail = compute_media_key(records[100].abs_path)
    store.begin_transcription(key_fail, AsrEngineKind.SENSEVOICE, "sensevoice-small-int8")
    store.finish_transcription(key_fail, TranscriptStatus.FAILED)

    theme = WieldTheme(mode="dark", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
    win = MainDockWindow(theme=theme, chrome_backend=NullWindowChromeBackend())
    player = MockMediaPlayerBackend()
    module = SubtitleStudioModule(
        media_store=store,
        theme=theme,
        player=player,
        gateway_client=_FakeAsrGatewayClient(),
    )
    module.register_on(win)
    win.show()
    qapp.processEvents()

    try:
        model = module.left_sidebar.file_model
        assert model.rowCount() == 10_000
        assert module.left_sidebar.list_view.uniformItemSizes() is True

        # Touch first & last row -> LRU keeps bounded page count (virtualized pagination!)
        first_name = model.data(model.index(0, 0), int(MediaFileRoles.DISPLAY_NAME))
        last_name = model.data(model.index(9_999, 0), int(MediaFileRoles.DISPLAY_NAME))
        assert isinstance(first_name, str) and "普通话专场" in first_name
        assert isinstance(last_name, str) and "普通话专场" in last_name
        assert model.cached_page_count <= 4

        # Filename filtering
        assert module.left_sidebar.set_search_query_immediate("第00042期") == 1
        assert module.left_sidebar.set_search_query_immediate("") == 10_000

        # Status filtering
        assert module.left_sidebar.set_status_filter(TranscriptStatus.COMPLETED) == 1
        assert module.left_sidebar.set_status_filter(TranscriptStatus.FAILED) == 1
        assert module.left_sidebar.set_status_filter(TranscriptStatus.UNTRANSCRIBED) == 9_998
        assert module.left_sidebar.set_status_filter(None) == 10_000

        # Non-blocking background QThread directory scan on a second real folder
        scan_dir = tmp_path / "fresh_recordings"
        scan_dir.mkdir()
        (scan_dir / "新建录播_A.mp4").write_bytes(b"mp4")
        (scan_dir / "新建录播_B.ts").write_bytes(b"ts")
        (scan_dir / "新建录播_C.flv").write_bytes(b"flv")
        (scan_dir / "ignore.txt").write_text("not media", encoding="utf-8")

        scan_results: list[object] = []
        module.left_sidebar.scan_finished.connect(scan_results.append)
        module.left_sidebar.add_and_scan_root(scan_dir)

        deadline = time.monotonic() + 5.0
        while not scan_results and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.02)

        assert len(scan_results) == 1
        assert module.left_sidebar.file_model.rowCount() == 3
    finally:
        module.close()
        win.close()
        win.deleteLater()
        store.close()


@pytest.mark.gui
def test_click_to_seek_streaming_sse_follow_play_sticky_scroll_and_fts5_jump(qapp, tmp_path: Path) -> None:
    from wield.tools.subtitle_studio.module import SubtitleStudioModule
    from wield.ui_kit.theme import WieldTheme
    from wield.workbench import MainDockWindow

    paths = resolve_paths(channel="wield-sandbox", env={"WIELD_HOME": str(tmp_path / "home")})
    paths.ensure_dirs()
    store = MediaStore(paths.workspace / "workspace.db")
    media_root = tmp_path / "media"
    media_root.mkdir()
    file_a = media_root / "早间直播_01.ts"
    file_b = media_root / "晚间复盘_02.flv"
    file_a.write_bytes(b"a")
    file_b.write_bytes(b"b")
    store.scan_directory(media_root)

    key_a = compute_media_key(file_a)
    key_b = compute_media_key(file_b)

    segs_a = [
        TranscriptSegment(index=i, start_ms=i * 3_000, end_ms=i * 3_000 + 2_500, text=f"第{i}句普通话直播演示台词")
        for i in range(40)
    ]
    store.begin_transcription(key_a, AsrEngineKind.SENSEVOICE, "sensevoice-small-int8")
    store.append_segments(key_a, segs_a)
    store.finish_transcription(key_a, TranscriptStatus.COMPLETED)

    segs_b = [
        TranscriptSegment(index=0, start_ms=5_000, end_ms=9_000, text="晚间复盘开场介绍"),
        TranscriptSegment(index=1, start_ms=88_420, end_ms=93_000, text="这里演示跨录播毫秒级精准跳转功能"),
    ]
    store.begin_transcription(key_b, AsrEngineKind.SENSEVOICE, "sensevoice-small-int8")
    store.append_segments(key_b, segs_b)
    store.finish_transcription(key_b, TranscriptStatus.COMPLETED)

    player = MockMediaPlayerBackend(default_duration_ms=200_000)
    fake_gw = _FakeAsrGatewayClient()
    theme = WieldTheme(mode="dark", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
    win = MainDockWindow(theme=theme, chrome_backend=NullWindowChromeBackend())
    module = SubtitleStudioModule(
        media_store=store,
        theme=theme,
        paths=paths,
        player=player,
        gateway_client=fake_gw,
    )
    module.register_on(win)
    win.show()
    qapp.processEvents()

    try:
        module.open_media(key_a, autoplay=False)
        qapp.processEvents()
        assert module.right_sidebar.subtitle_model.rowCount() == 40

        # 1. Click subtitle row #5 -> exact seek_ms(15_000, exact=True) + autoplay + on-video GY/T subtitle
        assert module.bottom_bar is None
        assert win.is_bottom_bar_visible("subtitle_studio") is False
        idx_row5 = module.right_sidebar.subtitle_model.index(5, 0)
        module.right_sidebar.subtitle_list_view.clicked.emit(idx_row5)
        qapp.processEvents()
        assert ("seek_ms", 15_000, True) in player.commands
        assert player.snapshot.state == PlaybackState.PLAYING
        assert "第5句普通话直播演示台词" in module.main_widget.active_video_subtitle_text
        assert "第5句普通话直播演示台词" in player.last_subtitle_overlay
        assert module.right_sidebar.subtitle_model.active_raw_index == 5

        # 2. Follow-play highlight updates as playback advances; sticky-scroll detaches on manual scroll
        player.simulate_position_ms(30_500)  # segment #10 (30000..32500)
        qapp.processEvents()
        assert module.right_sidebar.subtitle_model.active_raw_index == 10
        assert module.right_sidebar.follow_detached is False
        assert module.right_sidebar.back_to_current_button.isVisibleTo(module.right_sidebar) is False

        module.right_sidebar.detach_follow_play()
        qapp.processEvents()
        assert module.right_sidebar.follow_detached is True
        assert module.right_sidebar.back_to_current_button.isVisibleTo(module.right_sidebar) is True

        # Clicking "回到当前播放" re-attaches sticky follow-play cleanly
        module.right_sidebar.back_to_current_button.click()
        qapp.processEvents()
        assert module.right_sidebar.follow_detached is False
        assert module.right_sidebar.back_to_current_button.isVisibleTo(module.right_sidebar) is False

        # 3. Real-time streaming SSE append updates both timeline model and SQLite DB live
        job_id = module.controller.start_transcription(key_a, start_sse=False)
        assert job_id is not None
        qapp.processEvents()
        assert module.right_sidebar.transcribe_button.text() == "取消识别"
        assert module.right_sidebar.subtitle_model.rowCount() == 0

        live_seg = TranscriptSegment(index=0, start_ms=1_200, end_ms=4_800, text="流式识别刚刚吐出的第一句字幕")
        module.controller.handle_gateway_event(
            GatewayEvent(
                event_type=GatewayEventKind.ASR_SEGMENT_READY,
                timestamp_utc="2026-12-06T12:10:00Z",
                sequence=10,
                payload=AsrSegmentReadyEvent(
                    timestamp_utc="2026-12-06T12:10:00Z",
                    job_id=job_id,
                    segment=live_seg,
                    progress_ratio=0.5,
                    processed_ms=4_800,
                    total_ms=9_600,
                ),
            )
        )
        qapp.processEvents()
        assert module.right_sidebar.subtitle_model.rowCount() == 1
        assert module.right_sidebar.subtitle_model.segment_at_row(0) == live_seg
        assert store.get_segments(key_a) == [live_seg]

        # 4. Cross-file Mandarin FTS5 search hit click loads file_b and seeks straight to 88_420ms
        module.right_sidebar.tabs.setCurrentIndex(1)
        module.right_sidebar.search_input.setText("毫秒级精准跳转")
        module.right_sidebar.trigger_cross_search_immediate()
        qapp.processEvents()
        assert module.right_sidebar.search_hit_model.rowCount() == 1

        hit_idx = module.right_sidebar.search_hit_model.index(0, 0)
        module.right_sidebar.search_hit_view.clicked.emit(hit_idx)
        qapp.processEvents()
        assert module.controller.current_media_key == key_b
        assert ("seek_ms", 88_420, True) in player.commands
        assert module.right_sidebar.tabs.currentIndex() == 0
        assert module.right_sidebar.subtitle_model.active_raw_index == 1
        assert "跨录播毫秒级精准跳转功能" in module.main_widget.active_video_subtitle_text.replace("\n", "")
        assert "跨录播毫秒级精准跳转功能" in player.last_subtitle_overlay.replace(r"\N", "")
    finally:
        module.close()
        win.close()
        win.deleteLater()
        store.close()


@pytest.mark.gui
def test_controls_accessibility_missing_mpv_routing_export_and_shortcut_isolation(qapp, tmp_path: Path) -> None:
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QAbstractButton, QLabel

    from wield.tools.subtitle_studio.module import SubtitleStudioModule
    from wield.ui_kit.theme import WieldTheme
    from wield.workbench import MainDockWindow

    paths = resolve_paths(channel="wield-sandbox", env={"WIELD_HOME": str(tmp_path / "home")})
    paths.ensure_dirs()
    store = MediaStore(paths.workspace / "workspace.db")
    media_root = tmp_path / "clips"
    media_root.mkdir()
    clip = media_root / "快捷键测试.mp4"
    clip.write_bytes(b"clip")
    radio_clip = media_root / "声优电台测试.mp4"
    radio_clip.write_bytes(b"radio")
    store.scan_directory(media_root)
    key = compute_media_key(clip)
    radio_key = compute_media_key(radio_clip)
    store.begin_transcription(key, AsrEngineKind.SENSEVOICE, "sensevoice-small-int8")
    store.append_segments(
        key,
        [
            TranscriptSegment(index=0, start_ms=1_000, end_ms=4_000, text="第一句字幕"),
            TranscriptSegment(index=1, start_ms=10_000, end_ms=14_000, text="第二句字幕"),
        ],
    )
    store.finish_transcription(key, TranscriptStatus.COMPLETED)

    theme = WieldTheme(mode="dark", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
    win = MainDockWindow(theme=theme, chrome_backend=NullWindowChromeBackend())
    player = MockMediaPlayerBackend(default_duration_ms=60_000)
    gateway = _FakeAsrGatewayClient()
    module = SubtitleStudioModule(
        media_store=store,
        theme=theme,
        paths=paths,
        player=player,
        gateway_client=gateway,
    )
    module.register_on(win)
    win.register_module("model_hub", "模型与组件中心", "model_hub", main_widget=QLabel("模型中心"))
    win.show()
    qapp.processEvents()

    try:
        # Verify lazy native HWND isolation (never eagerly promotes sibling chrome widgets to Win32 HWNDs!)
        from PySide6.QtCore import QCoreApplication

        assert QCoreApplication.testAttribute(Qt.ApplicationAttribute.AA_DontCreateNativeWidgetSiblings) is True
        assert module.main_widget.video_surface.testAttribute(Qt.WidgetAttribute.WA_DontCreateNativeAncestors) is True
        assert module.main_widget.video_surface.testAttribute(Qt.WidgetAttribute.WA_NativeWindow) is False
        assert module.main_widget.video_surface.has_native_window() is False

        # Verify CSS rgba(...) semantic token parsing produces translucent (non-black) QColor
        from wield.tools.subtitle_studio.file_model import parse_theme_color

        rgba_col = parse_theme_color(theme.tokens.accent_subtle)
        assert rgba_col.isValid() and 0 < rgba_col.alpha() < 255
        assert (rgba_col.red(), rgba_col.green(), rgba_col.blue()) != (0, 0, 0)

        # Right sidebar displays compact active ASR model cleanly (full name in tooltip) without overlapping buttons!
        rs = module.right_sidebar
        assert rs.asr_model_label.full_text() == "SenseVoice"
        assert rs.asr_model_label.text().startswith("Sense")
        assert "SenseVoiceSmall" in rs.asr_model_label.toolTip()
        module.controller._config.asr.default_engine = "firered_asr2_ctc"
        module.controller._config.asr.default_model_id = "firered-asr2-ctc-int8"
        module.refresh_readiness()
        win.resize(1280, 800)
        qapp.processEvents()
        qapp.processEvents()
        assert rs.asr_model_label.full_text() == "FireRed2-CTC"
        assert rs.asr_model_label.text().startswith("Fire")
        assert "FireRedASR2-CTC INT8" in rs.asr_model_label.toolTip()
        lbl = rs.asr_model_label
        assert lbl.fontMetrics().horizontalAdvance(lbl.text()) <= lbl.contentsRect().width() + 1

        def _assert_zero_asr_card_overlap(case_name: str) -> None:
            card = rs._asr_card
            card_rect = card.rect()
            visible_widgets = [w for w in rs.asr_control_widgets if w.isVisibleTo(card)]
            for idx_a, wa in enumerate(visible_widgets):
                ra = wa.geometry()
                assert ra.left() >= card_rect.left() and ra.right() <= card_rect.right(), (
                    f"{case_name}: {wa.objectName()} clipped outside card ({ra} vs {card_rect})"
                )
                for wb in visible_widgets[idx_a + 1 :]:
                    rb = wb.geometry()
                    assert not ra.intersects(rb), (
                        f"{case_name}: overlap between {wa.objectName()} ({ra}) and {wb.objectName()} ({rb})"
                    )

        _assert_zero_asr_card_overlap("1280x800-firered-ready")

        # Even when "装组件" warning button is ALSO visible alongside FireRedASR2-CTC INT8 at 1280x800, ZERO overlap!
        rs.set_readiness(
            DependencyReadiness(
                missing_for_asr=("firered-asr2-ctc-int8",),
                active_asr_display_name="FireRedASR2-CTC INT8",
                active_asr_engine="FireRedASR2-CTC",
                active_asr_model_id="firered-asr2-ctc-int8",
            ),
            allow_injected_gateway=False,
        )
        qapp.processEvents()
        qapp.processEvents()
        assert rs.missing_deps_button.isVisibleTo(rs) is True
        _assert_zero_asr_card_overlap("1280x800-firered-missing-deps")

        # Qwen3-ASR-1.7B displays compact "Qwen3-1.7B" (full name + PyTorch CUDA in tooltip) with ZERO overlap!
        module.controller._config.asr.default_engine = "qwen3_asr_torch"
        module.controller._config.asr.default_model_id = "qwen3-asr-1.7b-hf"
        module.refresh_readiness()
        qapp.processEvents()
        qapp.processEvents()
        assert rs.asr_model_label.full_text() == "Qwen3-1.7B"
        assert rs.asr_model_label.text().startswith("Qwen3")
        qwen_lbl = rs.asr_model_label
        assert qwen_lbl.fontMetrics().horizontalAdvance(qwen_lbl.text()) <= qwen_lbl.contentsRect().width() + 1
        qwen_tip = qwen_lbl.toolTip()
        assert "Qwen3-ASR-1.7B" in qwen_tip and "PyTorch CUDA" in qwen_tip
        _assert_zero_asr_card_overlap("1280x800-qwen3-1.7b-ready")

        rs.set_readiness(
            DependencyReadiness(
                missing_for_asr=("asr-env-torch-cuda",),
                active_asr_display_name="Qwen3-ASR-1.7B (PyTorch CUDA)",
                active_asr_engine="Qwen3-ASR (PyTorch CUDA)",
                active_asr_model_id="qwen3-asr-1.7b-hf",
                asr_readiness_hint=(
                    "缺少：隔离 ASR PyTorch CUDA 环境 (envs/asr-torch-cuda)；请前往「模型与组件中心」安装。"
                ),
            ),
            allow_injected_gateway=False,
        )
        qapp.processEvents()
        qapp.processEvents()
        assert rs.missing_deps_button.isVisibleTo(rs) is True
        assert "隔离 ASR PyTorch CUDA 环境 (envs/asr-torch-cuda)" in rs.missing_deps_button.toolTip()
        _assert_zero_asr_card_overlap("1280x800-qwen3-1.7b-missing-deps")

        # Issue #55: Anime-Whisper compact label, quick language switcher, hotwords dialog + auto-skip note,
        # and strict non-overlap / non-clipping audit across 1280x800, 1100x720, and 960x640!
        module.controller._config.asr.default_engine = "whisper_torch"
        module.controller._config.asr.default_model_id = "anime-whisper-hf"
        module.refresh_readiness()
        qapp.processEvents()
        qapp.processEvents()
        assert rs.asr_model_label.full_text() == "Anime-Whisper"
        assert "Anime-Whisper" in rs.asr_model_label.toolTip()

        # Quick language selector (>=32px height, 自动/中文/日语/英语) updates override & forwards to gateway
        lang_combo = rs.language_combo
        assert lang_combo.minimumHeight() >= 32
        assert [lang_combo.itemText(i) for i in range(lang_combo.count())] == ["自动", "中文", "日语", "英语"]
        ja_idx = lang_combo.findData("ja")
        assert ja_idx >= 0
        lang_combo.setCurrentIndex(ja_idx)
        qapp.processEvents()
        assert module.controller.asr_language_override == "ja"
        assert module.controller.effective_asr_language == "ja"

        # Hotwords modal shows clear anti-hallucination auto-skip note, safe button defaults, and :focus rings!
        anime_dlg = rs.build_hotwords_dialog()
        assert "Anime-Whisper" in anime_dlg.engine_note_label.text()
        assert "跳过" in anime_dlg.engine_note_label.text()
        assert anime_dlg.clear_button.isDefault() is False
        assert anime_dlg.clear_button.autoDefault() is False
        assert anime_dlg.cancel_button.isDefault() is False
        assert anime_dlg.cancel_button.autoDefault() is False
        assert anime_dlg.apply_button.isDefault() is True
        dlg_qss = anime_dlg.styleSheet()
        assert "SubtitleHotwordsGhostBtn:focus" in dlg_qss
        assert "SubtitleHotwordsPrimaryBtn:focus" in dlg_qss
        assert "2px solid" in dlg_qss
        anime_dlg.editor.setPlainText("千早爱音、高松灯、羊宫妃那")
        assert anime_dlg.prompt_text() == "千早爱音、高松灯、羊宫妃那"
        anime_dlg.close()

        # Programmatic controller.set_asr_prompt(...) (used by Issue #54 glossary hub) syncs hotwords active indicator!
        module.controller.set_asr_prompt("千早爱音、高松灯、羊宫妃那")
        qapp.processEvents()
        assert rs.hotwords_button.text() == "热词•"
        assert rs.hotwords_button.property("active") is True
        assert rs.hotwords_button.property("promptSkipped") is True
        assert "Anime-Whisper" in rs.hotwords_button.toolTip()

        # Non-prompt CPU engine (SenseVoice) also sets promptSkipped=True with clear tooltip notice!
        module.controller._config.asr.default_engine = "sensevoice"
        module.controller._config.asr.default_model_id = "sensevoice-small-int8"
        module.refresh_readiness()
        qapp.processEvents()
        assert rs.hotwords_button.property("promptSkipped") is True
        assert "暂不支持热词提示" in rs.hotwords_button.toolTip()

        # Switching to Qwen3-ASR-1.7B updates hotwords dialog note to prompt-supported and submits ja + prompt!
        module.controller._config.asr.default_engine = "qwen3_asr_torch"
        module.controller._config.asr.default_model_id = "qwen3-asr-1.7b-hf"
        module.refresh_readiness()
        qapp.processEvents()
        # Issue #54: AsrHotwordsDialog multi-scope binding preservation, live summary, standalone file
        # isolation (root_id=None must NOT inherit roots[0]), and "管理术语库..." routing!
        from wield.core.glossary_store import GlossaryStore
        from wield.sdk.glossary_types import GlossaryCategory

        gstore_gui = GlossaryStore(store.connection, owns_connection=False)
        g_gui = gstore_gui.create_glossary("电台绑定测试集")
        gstore_gui.add_entry(
            g_gui.glossary_id,
            source_term="高松燈",
            aliases=("ともりん",),
            category=GlossaryCategory.CHARACTER,
        )
        g_root_only = gstore_gui.create_glossary("目录术语集")
        gstore_gui.add_entry(
            g_root_only.glossary_id,
            source_term="迷子集会",
            category=GlossaryCategory.CUSTOM,
        )
        module.controller._glossary_store = gstore_gui
        module.open_media(radio_key, autoplay=False)
        qapp.processEvents()

        # Verify standalone file (root_id=None) does NOT inherit RootA's bound glossary in UI or ASR!
        standalone_clip = tmp_path / "standalone_outside_roots.mp4"
        standalone_clip.write_bytes(b"mp4")
        standalone_entry = store.register_media_file(standalone_clip)
        root_dir_a = tmp_path / "bound_root_a"
        root_dir_a.mkdir()
        (root_dir_a / "root_ep.mp4").write_bytes(b"mp4")
        scan_a = store.scan_directory(root_dir_a, label="RootA")
        module._on_roots_changed(store.list_library_roots())
        module.controller.set_single_bound_glossary("root", scan_a.root_id, g_root_only.glossary_id)
        module.controller.set_asr_prompt("")
        assert module.open_media(standalone_entry.media_key, autoplay=False) is not None
        qapp.processEvents()
        # standalone_entry has root_id=None, so RootA binding MUST NOT leak into UI or ASR!
        assert module.controller.media_root_id_for(standalone_entry.media_key) is None
        assert module.controller.bound_glossary_prompt == ""
        assert rs.hotwords_button.text() == "热词"

        # Now open media inside RootA so both media & root scopes are active in AsrHotwordsDialog!
        root_ep_key = compute_media_key((root_dir_a / "root_ep.mp4").resolve())
        assert module.open_media(root_ep_key, autoplay=False) is not None
        qapp.processEvents()
        assert rs.hotwords_button.text() == "热词•"

        bind_dlg = rs.build_hotwords_dialog()
        assert bind_dlg.scope_combo.count() == 2  # media + root
        assert bind_dlg.glossary_combo.count() == 3  # none + g_gui + g_root_only
        assert "SubtitleHotwordsCombo:focus" in bind_dlg.styleSheet()
        # Select g_gui on "media" scope -> live summary updates immediately!
        media_g_idx = bind_dlg.glossary_combo.findData(g_gui.glossary_id)
        assert media_g_idx >= 1
        bind_dlg.glossary_combo.setCurrentIndex(media_g_idx)
        assert "电台绑定测试集" in bind_dlg.bound_summary_label.text()
        assert bind_dlg.modified_bindings() == {"media": g_gui.glossary_id}
        # Switch to "root" scope without changing it -> "media" modification must NOT be dropped and
        # unchanged "root" must NOT appear in modified_bindings()!
        root_scope_idx = bind_dlg.scope_combo.findData("root")
        assert root_scope_idx >= 0
        bind_dlg.scope_combo.setCurrentIndex(root_scope_idx)
        assert bind_dlg.selected_glossary_id() == g_root_only.glossary_id
        assert bind_dlg.modified_bindings() == {"media": g_gui.glossary_id}
        # Switch back to "media" -> pending selection is still preserved!
        media_scope_idx = bind_dlg.scope_combo.findData("media")
        bind_dlg.scope_combo.setCurrentIndex(media_scope_idx)
        assert bind_dlg.selected_glossary_id() == g_gui.glossary_id
        # Clicking "管理术语库..." sets open_glossary_hub_requested
        bind_dlg.open_glossary_hub_button.click()
        assert bind_dlg.open_glossary_hub_requested is True
        bind_dlg.close()

        # Applying binding updates right sidebar "热词•" even with empty manual prompt
        module.open_media(radio_key, autoplay=False)
        qapp.processEvents()
        module.controller.set_asr_prompt("")
        module.controller.set_single_bound_glossary("media", radio_key, g_gui.glossary_id)
        qapp.processEvents()
        assert rs.hotwords_button.text() == "热词•"
        assert "电台绑定测试集" in rs.hotwords_button.toolTip()
        module.controller.set_single_bound_glossary("media", radio_key, None)
        module.controller.set_single_bound_glossary("root", scan_a.root_id, None)
        module.controller._glossary_store = None
        module.refresh_glossaries()
        qapp.processEvents()

        module.controller.set_asr_prompt("千早爱音、高松灯、羊宫妃那")
        qapp.processEvents()
        assert rs.hotwords_button.property("promptSkipped") is False
        qwen_dlg = rs.build_hotwords_dialog()
        assert "支持上下文热词注入" in qwen_dlg.engine_note_label.text()
        qwen_dlg.close()

        module.open_media(radio_key, autoplay=False)
        qapp.processEvents()
        assert module.controller.start_transcription(radio_key, start_sse=False) is not None
        assert gateway.submitted[-1][0].language == "ja"
        assert gateway.submitted[-1][0].prompt == "千早爱音、高松灯、羊宫妃那"
        module.controller.cancel_active_transcription()
        qapp.processEvents()

        # Responsive layout & non-overlap audit across 1280x800, 1100x720, and 960x640 (worst case: Anime-Whisper +
        # active hotwords indicator + missing-deps warning button ALL visible with both sidebars open)!
        rs.set_readiness(
            DependencyReadiness(
                missing_for_asr=("anime-whisper-hf", "asr-env-torch-cuda"),
                active_asr_display_name="Anime-Whisper (PyTorch CUDA)",
                active_asr_engine="Whisper (PyTorch CUDA)",
                active_asr_model_id="anime-whisper-hf",
            ),
            allow_injected_gateway=False,
            active_engine_key="whisper_torch",
        )

        def _assert_immersive_bar_clean(bar_widget: object, host_w: int, case_name: str) -> None:
            from wield.tools.subtitle_studio.immersive_bar import BilibiliImmersiveBar

            assert isinstance(bar_widget, BilibiliImmersiveBar)
            assert bar_widget.width() == host_w, (
                f"{case_name}: bar width {bar_widget.width()} != host_surface width {host_w}"
            )
            bar_rect = bar_widget.rect()
            vis = [w for w in bar_widget.controls_row_widgets if w.isVisibleTo(bar_widget)]
            assert bar_widget.play_pause_button in vis
            assert bar_widget.subtitle_toggle_button in vis
            assert bar_widget.speed_combo in vis
            assert bar_widget.mute_button in vis
            for idx_a, wa in enumerate(vis):
                ra = wa.geometry()
                assert bar_rect.contains(ra), f"{case_name}: {wa.objectName()} clipped ({ra} vs {bar_rect})"
                for wb in vis[idx_a + 1 :]:
                    rb = wb.geometry()
                    assert not ra.intersects(rb), (
                        f"{case_name}: overlap between {wa.objectName()} ({ra}) and {wb.objectName()} ({rb})"
                    )

        for win_w, win_h in ((1280, 800), (1100, 720), (960, 640)):
            win.resize(win_w, win_h)
            for _ in range(3):
                qapp.processEvents()
            _assert_zero_asr_card_overlap(f"{win_w}x{win_h}-anime-whisper-hotwords-missing-deps")
            card_rect = rs._asr_card.rect()
            for fixed_w in (
                rs.language_combo,
                rs.hotwords_button,
                rs.missing_deps_button,
                rs.transcribe_button,
                rs.export_button,
            ):
                assert fixed_w.isVisibleTo(rs._asr_card) is True
                assert card_rect.contains(fixed_w.geometry()), (
                    f"{win_w}x{win_h}: {fixed_w.objectName()} clipped outside {card_rect}: {fixed_w.geometry()}"
                )
                assert fixed_w.height() >= 32, f"{win_w}x{win_h}: {fixed_w.objectName()} height < 32"
                assert fixed_w.width() >= fixed_w.sizeHint().width(), (
                    f"{win_w}x{win_h}: {fixed_w.objectName()} width "
                    f"{fixed_w.width()} < sizeHint {fixed_w.sizeHint().width()}"
                )
            _assert_immersive_bar_clean(
                module.immersive_bar,
                module.main_widget.video_surface.width(),
                f"{win_w}x{win_h}-embedded-immersive",
            )

        # Audit Right Sidebar at its narrowest MainDockWindow splitter width (240px) with missing_deps visible!
        win.splitter.setSizes([240, 800, 240])
        for _ in range(3):
            qapp.processEvents()
        _assert_zero_asr_card_overlap("240px-narrow-right-sidebar")
        assert rs.transcribe_button.width() >= rs.transcribe_button.sizeHint().width()
        rs_qss = rs.styleSheet()
        assert "SubtitleQueueLinkButton:focus" in rs_qss
        assert "SubtitleNoticeCloseButton:focus" in rs_qss

        win.resize(1280, 800)
        win.splitter.setSizes([248, 644, 336])
        module.controller.set_asr_prompt("")
        module.controller.set_asr_language("")
        module.refresh_readiness()
        qapp.processEvents()

        # Verify Play/Pause SVG icon renders real visible pixels (guards against CSS3 rgba(...) SVG drop!)
        def _count_visible_icon_pixels(btn: QAbstractButton) -> int:
            img = btn.icon().pixmap(16, 16).toImage()
            return sum(1 for y in range(img.height()) for x in range(img.width()) if img.pixelColor(x, y).alpha() > 0)

        assert _count_visible_icon_pixels(module.immersive_bar.play_pause_button) > 20

        # Immersive bar & right-sidebar ASR controls accessibility & >=32x32 hit targets
        for btn in module.immersive_bar.findChildren(QAbstractButton):
            assert btn.accessibleName().strip(), f"Missing accessibleName on {btn.objectName()}"
            assert btn.toolTip().strip(), f"Missing toolTip on {btn.objectName()}"
            assert btn.minimumWidth() >= 32 or btn.width() >= 32
            assert btn.minimumHeight() >= 32 or btn.height() >= 32
        for btn in (rs.hotwords_button, rs.transcribe_button, rs.export_button, rs.missing_deps_button):
            assert btn.accessibleName().strip(), f"Missing accessibleName on {btn.objectName()}"
            assert btn.toolTip().strip(), f"Missing toolTip on {btn.objectName()}"
            assert btn.minimumHeight() >= 32

        module.open_media(key, autoplay=False)
        qapp.processEvents()

        # Single click & press-drag-release on _ImmersiveSeekBar emit seek_ms_requested EXACTLY once each!
        from PySide6.QtCore import QPoint

        seek_emissions: list[int] = []
        module.immersive_bar.seek_ms_requested.connect(seek_emissions.append)
        slider = module.immersive_bar.timeline_slider
        mid_pt = QPoint(slider.width() // 2, slider.height() - 8)
        QTest.mouseClick(slider, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, mid_pt)
        qapp.processEvents()
        assert len(seek_emissions) == 1

        seek_emissions.clear()
        p_start = QPoint(max(16, int(slider.width() * 0.2)), slider.height() - 8)
        p_end = QPoint(max(24, int(slider.width() * 0.8)), slider.height() - 8)
        QTest.mousePress(slider, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, p_start)
        QTest.mouseMove(slider, p_end)
        qapp.processEvents()
        assert seek_emissions == [], "Drag start/move must preview time only without firing early seek"
        QTest.mouseRelease(slider, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, p_end)
        qapp.processEvents()
        assert len(seek_emissions) == 1 and seek_emissions[0] > 35_000
        module.immersive_bar.seek_ms_requested.disconnect(seek_emissions.append)
        player.simulate_position_ms(0)
        qapp.processEvents()

        # Immersive bar subtitle toggle & auto-hide lift for GY/T broadcast video subtitles
        player.simulate_position_ms(2_000)  # inside "第一句字幕" (1000..4000)
        qapp.processEvents()
        assert "第一句字幕" in player.last_subtitle_overlay
        assert module.immersive_bar.subtitle_toggle_button.isChecked() is True
        module.immersive_bar.subtitle_toggle_button.click()
        qapp.processEvents()
        assert module.main_widget.subtitles_enabled is False
        assert player.last_subtitle_overlay == ""
        module.immersive_bar.subtitle_toggle_button.click()
        qapp.processEvents()
        assert module.main_widget.subtitles_enabled is True
        assert "第一句字幕" in player.last_subtitle_overlay

        # Auto-hide & pointer wake of immersive bar MUST keep GB subtitle strictly frame-anchored (zero shift)!
        player.play()
        qapp.processEvents()
        overlay_when_bar_visible = player.last_subtitle_overlay
        overlays_before_toggle = len(player.subtitle_overlays)
        assert r"\pos(960,1015)" in overlay_when_bar_visible
        module.immersive_bar._on_auto_hide_timeout()
        qapp.processEvents()
        assert module.immersive_bar.is_controls_visible is False
        assert player.last_subtitle_overlay == overlay_when_bar_visible
        assert len(player.subtitle_overlays) == overlays_before_toggle
        player.simulate_pointer_activity(hover=True)
        qapp.processEvents()
        assert module.immersive_bar.is_controls_visible is True
        assert player.last_subtitle_overlay == overlay_when_bar_visible
        assert len(player.subtitle_overlays) == overlays_before_toggle
        player.pause()
        player.simulate_position_ms(0)
        qapp.processEvents()

        # Export SRT & TXT through module facade
        exported_srt = module.export_subtitles(fmt="srt")
        exported_txt = module.export_subtitles(fmt="txt")
        assert exported_srt.is_file() and "第一句字幕" in exported_srt.read_text(encoding="utf-8")
        assert exported_txt.is_file() and "第二句字幕" in exported_txt.read_text(encoding="utf-8")

        # Keyboard shortcuts when player panel has focus
        module.main_widget.setFocus()
        qapp.processEvents()
        QTest.keyClick(module.main_widget, Qt.Key.Key_Space)
        assert player.snapshot.state == PlaybackState.PLAYING

        QTest.keyClick(module.main_widget, Qt.Key.Key_Right)
        assert player.snapshot.position_ms == 5_000

        QTest.keyClick(module.main_widget, Qt.Key.Key_Left)
        assert player.snapshot.position_ms == 0

        QTest.keyClick(module.main_widget, Qt.Key.Key_Down)
        assert player.snapshot.position_ms == 1_000

        QTest.keyClick(module.main_widget, Qt.Key.Key_Down)
        assert player.snapshot.position_ms == 10_000

        QTest.keyClick(module.main_widget, Qt.Key.Key_Up)
        assert player.snapshot.position_ms == 1_000

        QTest.keyClick(module.main_widget, Qt.Key.Key_BracketRight)
        assert player.snapshot.speed == pytest.approx(1.25)

        QTest.keyClick(module.main_widget, Qt.Key.Key_BracketLeft)
        assert player.snapshot.speed == pytest.approx(1.0)

        # CJK IME composition guard blocks Space from toggling playback
        module.main_widget.set_ime_composing(True)
        before_cmds = len(player.commands)
        QTest.keyClick(module.main_widget, Qt.Key.Key_Space)
        assert len(player.commands) == before_cmds
        module.main_widget.set_ime_composing(False)

        # Typing Space / Left / Right in search boxes MUST NOT trigger playback controls!
        for line_edit in (
            module.left_sidebar.search_input,
            module.right_sidebar.timeline_filter_input,
            module.right_sidebar.search_input,
        ):
            line_edit.setFocus()
            qapp.processEvents()
            cmds_before = len(player.commands)
            QTest.keyClick(line_edit, Qt.Key.Key_A)
            QTest.keyClick(line_edit, Qt.Key.Key_Space)
            QTest.keyClick(line_edit, Qt.Key.Key_Left)
            QTest.keyClick(line_edit, Qt.Key.Key_Right)
            qapp.processEvents()
            assert len(player.commands) == cmds_before
            assert " " in line_edit.text()

        # Missing mpv empty state emits open_module_requested("model_hub") and activates model_hub
        missing_module = SubtitleStudioModule(
            media_store=store,
            theme=theme,
            paths=paths,
            player=None,
            readiness_checker=lambda: DependencyReadiness(
                missing_for_playback=("mpv-win64",),
                missing_for_asr=("ffmpeg-essentials",),
            ),
        )
        requested_targets: list[str] = []
        missing_module.open_module_requested.connect(requested_targets.append)
        assert missing_module.main_widget.is_missing_mpv_visible is True
        missing_module.main_widget.missing_mpv_button.click()
        assert requested_targets == ["model_hub"]
        missing_module.close()
    finally:
        module.close()
        win.close()
        win.deleteLater()
        store.close()


@pytest.mark.gui
def test_file_list_right_click_context_menu_selects_row_and_wires_actions(
    qapp,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QMenu

    from wield.tools.subtitle_studio.module import SubtitleStudioModule
    from wield.ui_kit.theme import WieldTheme
    from wield.workbench import MainDockWindow

    paths = resolve_paths(channel="wield-sandbox", env={"WIELD_HOME": str(tmp_path / "home")})
    paths.ensure_dirs()
    store = MediaStore(paths.workspace / "workspace.db")
    media_root = tmp_path / "clips"
    media_root.mkdir()
    clip_a = media_root / "01_开场演示.mp4"
    clip_b = media_root / "02_右键菜单测试.ts"
    clip_a.write_bytes(b"a")
    clip_b.write_bytes(b"b")
    store.scan_directory(media_root)

    revealed_paths: list[Path] = []
    opened_folders: list[Path] = []
    copied_paths: list[str] = []
    fake_gw = _FakeAsrGatewayClient()

    theme = WieldTheme(mode="light", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
    win = MainDockWindow(theme=theme, chrome_backend=NullWindowChromeBackend())
    module = SubtitleStudioModule(
        media_store=store,
        theme=theme,
        paths=paths,
        player=MockMediaPlayerBackend(),
        gateway_client=fake_gw,
        reveal_file_handler=lambda p: revealed_paths.append(p) or True,
        open_folder_handler=lambda d: opened_folders.append(d) or True,
        copy_path_handler=copied_paths.append,
    )
    module.register_on(win)
    win.show()
    qapp.processEvents()

    try:
        module.left_sidebar.set_view_mode("flat", emit_signal=False)
        qapp.processEvents()
        list_view = module.left_sidebar.list_view
        assert list_view.contextMenuPolicy() == Qt.ContextMenuPolicy.CustomContextMenu
        idx_b = module.left_sidebar.file_model.index(1, 0)
        assert idx_b.isValid()
        row_rect = list_view.visualRect(idx_b)
        assert not row_rect.isEmpty()

        popped_menus: list[QMenu] = []

        def _capture_exec(menu: QMenu, _global_pos: object) -> None:
            popped_menus.append(menu)

        monkeypatch.setattr(module.left_sidebar, "_exec_context_menu", _capture_exec)
        module.left_sidebar._on_context_menu(row_rect.center())
        qapp.processEvents()

        # Right-clicking an unselected row selects it immediately
        sel_model = list_view.selectionModel()
        assert sel_model is not None and sel_model.isSelected(idx_b) is True
        assert len(popped_menus) == 1

        menu = popped_menus[0]
        action_map = {act.text(): act for act in menu.actions() if not act.isSeparator()}
        assert "在资源管理器中显示" in action_map
        assert "打开所在文件夹" in action_map
        assert "复制文件路径" in action_map
        assert "开始 AI 字幕识别" in action_map
        assert any(act.isSeparator() for act in menu.actions())

        # Trigger every context menu action safely without spawning real Explorer or touching real clipboard
        action_map["在资源管理器中显示"].trigger()
        action_map["打开所在文件夹"].trigger()
        action_map["复制文件路径"].trigger()
        action_map["开始 AI 字幕识别"].trigger()
        qapp.processEvents()

        # Both "在资源管理器中显示" and "打开所在文件夹" select the file when present on disk!
        assert revealed_paths == [clip_b.resolve(), clip_b.resolve()]
        assert opened_folders == []
        assert copied_paths == [os.path.normpath(str(clip_b.resolve()))]
        assert len(fake_gw.submitted) == 1
        assert Path(fake_gw.submitted[0][0].media_path).resolve() == clip_b.resolve()

        # When the file is missing on disk, open_media_folder falls back cleanly to opening the parent folder!
        clip_a.unlink()
        assert module.open_media_folder(compute_media_key(clip_a.resolve())) is True
        assert opened_folders == [media_root.resolve()]
    finally:
        module.close()
        win.close()
        win.deleteLater()
        store.close()


@pytest.mark.gui
def test_long_subtitle_timeline_click_and_seek_zero_upward_jump(qapp, tmp_path: Path) -> None:
    """Issue #50: 450 wrapped Chinese subtitle rows stay anchored on click and re-attach on progress seek."""
    from PySide6.QtCore import QPoint, QPointF, Qt
    from PySide6.QtGui import QWheelEvent
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QAbstractItemView, QListView, QStyleOptionViewItem

    from wield.tools.subtitle_studio.module import SubtitleStudioModule
    from wield.ui_kit.theme import WieldTheme
    from wield.workbench import MainDockWindow

    class _DelayedSeekPlayer(MockMediaPlayerBackend):
        """Async mpv-like test double: seek_ms/play do not emit updated time-pos synchronously."""

        def seek_ms(self, position_ms: int, *, exact: bool = True) -> None:
            clamped = max(0, int(position_ms))
            if self._snapshot.duration_ms > 0:
                clamped = min(clamped, self._snapshot.duration_ms)
            self.commands.append(("seek_ms", clamped, exact))

        def play(self) -> None:
            self.commands.append(("play",))

    paths = resolve_paths(channel="wield-sandbox", env={"WIELD_HOME": str(tmp_path / "home")})
    paths.ensure_dirs()
    store = MediaStore(paths.workspace / "workspace.db")
    media_root = tmp_path / "long_recordings"
    media_root.mkdir()
    rec = media_root / "2026-12-07_45分钟深度技术录播.mp4"
    rec.write_bytes(b"mp4-long")
    store.scan_directory(media_root)
    key = compute_media_key(rec)

    # 450 variable-length wrapped Chinese segments (> old batchSize=120), 6s per cue (45 minutes total)
    long_phrases = (
        "短句开场。",
        "这一段会展开介绍本地离线语音识别与显存单核仲裁在长录播场景下的流式处理细节，确保自动换行达到两到三行高度。",
        "中段说明：字幕时间轴支持毫秒级精准跳转与全文检索，点击任意字幕条目应稳定停留在当前视口位置而不会向上回跳。",
        "超长技术复盘片段：当录播包含数百条不等高多行中文字幕时，列表视图必须使用精确单次布局并结合真实视口宽度计算换行高度，否则在第120条之后点击高亮会触发累计高度重算从而导致剧烈向上跳动。",
    )
    segments = [
        TranscriptSegment(
            index=i,
            start_ms=i * 6_000,
            end_ms=i * 6_000 + 5_000,
            text=f"第{i:03d}条：{long_phrases[i % len(long_phrases)]}",
        )
        for i in range(450)
    ]
    store.begin_transcription(key, AsrEngineKind.SENSEVOICE, "sensevoice-small-int8")
    store.append_segments(key, segments)
    store.finish_transcription(key, TranscriptStatus.COMPLETED)

    player = _DelayedSeekPlayer(default_duration_ms=3_600_000)
    theme = WieldTheme(mode="dark", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
    win = MainDockWindow(theme=theme, chrome_backend=NullWindowChromeBackend())
    module = SubtitleStudioModule(
        media_store=store,
        theme=theme,
        paths=paths,
        player=player,
        gateway_client=_FakeAsrGatewayClient(),
    )
    module.register_on(win)
    win.resize(1280, 800)
    win.show()
    qapp.processEvents()

    try:
        module.open_media(key, autoplay=False)
        qapp.processEvents()
        qapp.processEvents()

        # Simulate active playback currently sitting around minute 25 (#250)
        player.simulate_position_ms(25 * 60 * 1_000)
        qapp.processEvents()

        sidebar = module.right_sidebar
        view = sidebar.subtitle_list_view
        model = sidebar.subtitle_model
        vp = view.viewport()
        assert vp is not None

        assert model.rowCount() == 450
        assert model.active_raw_index == 250
        assert view.layoutMode() == QListView.LayoutMode.SinglePass

        # Verify delegate sizeHint reads real viewport width (even when option.rect is empty)
        opt = QStyleOptionViewItem()
        opt.font = view.font()
        idx_3 = model.index(3, 0)
        hint_3 = view.itemDelegate().sizeHint(opt, idx_3)
        expected_avail_w = max(140, vp.width() - 32) if vp.width() > 40 else 260
        assert hint_3.width() == expected_avail_w + 32
        assert hint_3.height() > 54  # multi-line wrapped Chinese cue

        # Scroll down past old batchSize=120 to segment #260 (minute 26: 1_560_000 ms) and detach follow-play
        idx_260 = model.index(260, 0)
        view.scrollTo(idx_260, QAbstractItemView.ScrollHint.PositionAtCenter)
        qapp.processEvents()
        sidebar.detach_follow_play()
        qapp.processEvents()
        assert sidebar.follow_detached is True
        assert sidebar.back_to_current_button.isVisibleTo(sidebar) is True

        vp_rect = vp.rect()
        before_rect = view.visualRect(idx_260)
        assert not before_rect.isEmpty() and vp_rect.contains(before_rect)

        # Real mouse click on segment #260 -> MUST fire single seek, re-attach follow-play, and NOT jump upward!
        player.commands.clear()
        QTest.mouseClick(vp, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, before_rect.center())
        qapp.processEvents()
        qapp.processEvents()

        seek_cmds = [cmd for cmd in player.commands if cmd[0] == "seek_ms"]
        assert seek_cmds == [("seek_ms", 260 * 6_000, True)]
        assert model.active_raw_index == 260
        assert sidebar.follow_detached is False
        assert sidebar.back_to_current_button.isVisibleTo(sidebar) is False
        assert module.immersive_bar.time_label.text().startswith("00:26:00")

        # Stale in-flight mpv time-pos from minute 25 arrives right after click -> MUST NOT snap list back!
        player.simulate_position_ms(25 * 60 * 1_000 + 300)
        qapp.processEvents()
        assert model.active_raw_index == 260
        assert module.immersive_bar.time_label.text().startswith("00:26:00")

        after_rect = view.visualRect(idx_260)
        assert not after_rect.isEmpty()
        assert vp_rect.contains(after_rect), (
            f"Clicked row #260 jumped out of viewport! before={before_rect}, after={after_rect}, vp={vp_rect}"
        )
        assert abs(after_rect.top() - before_rect.top()) <= 4

        # Landed post-seek snapshot clears guard
        player.simulate_position_ms(260 * 6_000 + 150)
        qapp.processEvents()
        assert model.active_raw_index == 260

        # Manual wheel scroll still detaches cleanly without fighting the user
        wheel_ev = QWheelEvent(
            QPointF(vp_rect.center()),
            QPointF(vp.mapToGlobal(vp_rect.center())),
            QPoint(0, 0),
            QPoint(0, 120),
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase,
            False,
        )
        qapp.sendEvent(vp, wheel_ev)
        qapp.processEvents()
        assert sidebar.follow_detached is True
        assert sidebar.back_to_current_button.isVisibleTo(sidebar) is True

        # Seeking via immersive progress bar to minute 35 (segment #350: 2_100_000 ms) re-attaches & centers #350!
        module.immersive_bar.seek_ms_requested.emit(35 * 60 * 1_000)
        qapp.processEvents()
        qapp.processEvents()

        idx_350 = model.index(350, 0)
        rect_350 = view.visualRect(idx_350)
        assert model.active_raw_index == 350
        assert sidebar.follow_detached is False
        assert sidebar.back_to_current_button.isVisibleTo(sidebar) is False
        assert not rect_350.isEmpty() and vp.rect().intersects(rect_350), (
            f"Progress bar seek to minute 35 did not scroll row #350 into viewport: {rect_350} vs {vp.rect()}"
        )

        # Seeking into a silent gap (between #350 and #351: 2_105_500 ms) still keeps list anchored at minute 35
        sidebar.detach_follow_play()
        assert sidebar.follow_detached is True
        module.immersive_bar.seek_ms_requested.emit(35 * 60 * 1_000 + 5_500)
        qapp.processEvents()
        assert sidebar.follow_detached is False
        assert vp.rect().intersects(view.visualRect(idx_350))

        # Issue #52 / #69: Error notice lives in Right Sidebar (strictly single-line, dismissible, never on video!)
        routed_targets: list[str] = []
        module.open_module_requested.connect(routed_targets.append)
        module._on_error_occurred("ASR 转写失败：第一行\n第二行日志不准撑大主视频")
        qapp.processEvents()
        assert sidebar.notice_bar.isVisibleTo(sidebar) is True
        assert sidebar.notice_label.wordWrap() is False
        assert "\n" not in sidebar.notice_label.full_text()
        assert sidebar.notice_logs_button.isVisibleTo(sidebar) is True
        sidebar.notice_logs_button.click()
        qapp.processEvents()
        assert routed_targets == ["settings_center:logs"]
        sidebar.notice_dismiss_button.click()
        qapp.processEvents()
        assert sidebar.notice_bar.isVisibleTo(sidebar) is False

        # Unified comfort-zone scroll UX: autoScroll is disabled, clicking & follow-play inside
        # [14%, 72%] never jerks the viewport, while clicking near the bottom (>72%) glides smoothly
        # into upper-middle (~38%) revealing upcoming cues below.
        assert view.hasAutoScroll() is False
        idx_200 = model.index(200, 0)
        view.scrollTo(idx_200, QAbstractItemView.ScrollHint.PositionAtCenter)
        qapp.processEvents()
        vbar = view.verticalScrollBar()
        assert vbar is not None
        scroll_before_mid_click = vbar.value()
        rect_200 = view.visualRect(idx_200)
        QTest.mouseClick(vp, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, rect_200.center())
        qapp.processEvents()
        assert abs(vbar.value() - scroll_before_mid_click) <= 2

        # Simulate mpv landing 30ms early on a frame boundary right before #200's start_ms:
        # highlight must stay pinned on #200 (zero `-1 -> 200` flicker or spurious jump)!
        player.simulate_position_ms(200 * 6_000 - 30)
        qapp.processEvents()
        assert model.active_raw_index == 200
        assert abs(vbar.value() - scroll_before_mid_click) <= 2

        # Confirm arrival inside #200 (releases pin & guard), then advance to #201 inside comfort zone -> zero yank!
        player.simulate_position_ms(200 * 6_000 + 200)
        qapp.processEvents()
        player.simulate_position_ms(201 * 6_000 + 500)
        qapp.processEvents()
        assert model.active_raw_index == 201
        assert abs(vbar.value() - scroll_before_mid_click) <= 2

        # Find a visible row in the lower edge (>72% of viewport height) and click it -> MUST scroll down
        # consistently into the upper-middle comfort zone (~38% from top) so upcoming rows appear below.
        vp_h = vp.height()
        bottom_row: int | None = None
        for r in range(202, 230):
            r_rect = view.visualRect(model.index(r, 0))
            if not r_rect.isEmpty() and r_rect.bottom() > int(vp_h * 0.75) and r_rect.center().y() < vp_h - 4:
                bottom_row = r
                break
        assert bottom_row is not None
        scroll_before_bottom_click = vbar.value()
        bottom_rect = view.visualRect(model.index(bottom_row, 0))
        QTest.mouseClick(vp, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, bottom_rect.center())
        qapp.processEvents()
        assert vbar.value() > scroll_before_bottom_click, "Clicking a lower-edge cue must glide list downward"
        settled_rect = view.visualRect(model.index(bottom_row, 0))
        assert settled_rect.top() >= int(vp_h * 0.14) and settled_rect.bottom() <= int(vp_h * 0.72), (
            f"Clicked lower-edge cue should settle inside comfort zone: {settled_rect} in vp_h={vp_h}"
        )
    finally:
        module.close()
        win.close()
        win.deleteLater()
        store.close()


def test_post_seek_pin_survives_sync_optimistic_echo_and_early_mpv_frame_boundary(tmp_path: Path) -> None:
    """Real `MpvSubprocessPlayer` emits a sync optimistic seek echo with `has_active_seek_guard=True`
    before `mpv.exe` lands on an audio/video frame boundary 10-40ms before `segment.start_ms`.
    The post-seek pin MUST NOT clear on the optimistic echo and MUST hold the clicked row steady.
    """

    class _SyncEchoMpvLikePlayer:
        def __init__(self) -> None:
            self._snapshot = PlaybackSnapshot(
                state=PlaybackState.PAUSED,
                position_ms=0,
                duration_ms=120_000,
                media_path="fake.mp4",
            )
            self._listeners: list[Callable[[PlaybackSnapshot], None]] = []
            self.has_active_seek_guard = False

        @property
        def is_running(self) -> bool:
            return True

        @property
        def snapshot(self) -> PlaybackSnapshot:
            return self._snapshot

        def add_listener(self, cb: Callable[[PlaybackSnapshot], None]) -> Callable[[], None]:
            self._listeners.append(cb)

            def _unsub() -> None:
                if cb in self._listeners:
                    self._listeners.remove(cb)

            return _unsub

        def add_frame_geometry_listener(self, cb: object) -> Callable[[], None]:
            del cb
            return lambda: None

        def _emit(self, snap: PlaybackSnapshot) -> None:
            self._snapshot = snap
            for cb in list(self._listeners):
                cb(snap)

        def start(self, wid: int | None = None) -> None:
            del wid

        def load_file(self, path: Path | str, *, autoplay: bool = True) -> None:
            self._emit(
                PlaybackSnapshot(
                    state=PlaybackState.PLAYING if autoplay else PlaybackState.PAUSED,
                    position_ms=0,
                    duration_ms=120_000,
                    media_path=str(path),
                )
            )

        def seek_ms(self, position_ms: int, *, exact: bool = True) -> None:
            del exact
            # Mirrors real `MpvSubprocessPlayer.seek_ms`: arms guard and synchronously echoes target_ms.
            self.has_active_seek_guard = True
            self._emit(
                PlaybackSnapshot(
                    state=self._snapshot.state,
                    position_ms=position_ms,
                    duration_ms=self._snapshot.duration_ms,
                    media_path=self._snapshot.media_path,
                )
            )

        def play(self) -> None:
            self._emit(
                PlaybackSnapshot(
                    state=PlaybackState.PLAYING,
                    position_ms=self._snapshot.position_ms,
                    duration_ms=self._snapshot.duration_ms,
                    media_path=self._snapshot.media_path,
                )
            )

        def pause(self) -> None:
            pass

        def toggle_pause(self) -> None:
            pass

        def step_ms(self, delta_ms: int) -> None:
            del delta_ms

        def set_speed(self, speed: float) -> None:
            del speed

        def set_volume(self, volume: int) -> None:
            del volume

        def set_muted(self, muted: bool) -> None:
            del muted

        def close(self) -> None:
            pass

        def simulate_mpv_time_pos(self, pos_ms: int, *, guard_active: bool = False) -> None:
            self.has_active_seek_guard = guard_active
            self._emit(
                PlaybackSnapshot(
                    state=PlaybackState.PLAYING,
                    position_ms=pos_ms,
                    duration_ms=self._snapshot.duration_ms,
                    media_path=self._snapshot.media_path,
                )
            )

    paths = resolve_paths(channel="wield-sandbox", env={"WIELD_HOME": str(tmp_path / "home")})
    paths.ensure_dirs()
    store = MediaStore(paths.workspace / "workspace.db")
    media_root = tmp_path / "recs"
    media_root.mkdir()
    rec = media_root / "clip.mp4"
    rec.write_bytes(b"mp4")
    store.scan_directory(media_root)
    key = compute_media_key(rec)
    segs = [
        TranscriptSegment(index=0, start_ms=10_000, end_ms=14_000, text="第一句"),
        TranscriptSegment(index=1, start_ms=20_000, end_ms=24_000, text="第二句"),
        TranscriptSegment(index=2, start_ms=30_000, end_ms=34_000, text="第三句"),
    ]
    store.begin_transcription(key, AsrEngineKind.SENSEVOICE, "sensevoice-small-int8")
    store.append_segments(key, segs)
    store.finish_transcription(key, TranscriptStatus.COMPLETED)

    player = _SyncEchoMpvLikePlayer()
    ctrl = SubtitleStudioController(
        media_store=store,
        paths=paths,
        player=player,  # type: ignore[arg-type]
        gateway_client=_FakeAsrGatewayClient(),
    )
    observed_indices: list[int] = []
    ctrl.add_playback_listener(lambda _snap, idx, _seg: observed_indices.append(idx))
    try:
        ctrl.open_media(key, autoplay=False)
        observed_indices.clear()

        # Click segment #1 (start_ms=20_000): sync optimistic echo fires while has_active_seek_guard=True.
        ctrl.jump_to_segment(segs[1], autoplay=True)
        assert ctrl.active_segment_index == 1

        # Stale pre-seek time-pos arrives while guard is active -> still pinned on #1.
        player.simulate_mpv_time_pos(11_000, guard_active=True)
        assert ctrl.active_segment_index == 1

        # Real mpv seek finishes 30ms BEFORE start_ms (19_970ms, inside silent gap before #1):
        # highlight MUST remain pinned at #1 with ZERO `-1 -> 1` flicker!
        player.simulate_mpv_time_pos(19_970, guard_active=False)
        assert ctrl.active_segment_index == 1
        assert -1 not in observed_indices

        # Playback enters #1 cleanly (20_050ms) -> releases pin; advancing to #2 follows normally.
        player.simulate_mpv_time_pos(20_050, guard_active=False)
        assert ctrl.active_segment_index == 1
        player.simulate_mpv_time_pos(30_100, guard_active=False)
        assert ctrl.active_segment_index == 2
    finally:
        ctrl.close()
        store.close()


@pytest.mark.gui
def test_right_sidebar_progress_bar_indeterminate_determinate_and_hidden_reset(qapp) -> None:
    del qapp
    from wield.tools.subtitle_studio.controller import AsrStateSnapshot
    from wield.tools.subtitle_studio.right_sidebar import SubtitleRightSidebar
    from wield.ui_kit.theme import WieldTheme

    theme = WieldTheme(mode="dark", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
    sidebar = SubtitleRightSidebar(theme=theme)
    try:
        # 1. Model loading (0/0) -> indeterminate pulsing range (0, 0).
        sidebar.update_asr_state(AsrStateSnapshot(active=True, progress_ratio=0.0, processed_ms=0, total_ms=0))
        assert sidebar.progress_bar.minimum() == 0 and sidebar.progress_bar.maximum() == 0

        # 2. Unknown total duration (processed_ms > 0, total_ms == 0) -> stays indeterminate (0, 0)!
        sidebar.update_asr_state(AsrStateSnapshot(active=True, progress_ratio=0.0, processed_ms=15_000, total_ms=0))
        assert sidebar.progress_bar.maximum() == 0

        # 3. Known progress (50%) -> determinate (0, 100) with value 50.
        sidebar.update_asr_state(
            AsrStateSnapshot(active=True, progress_ratio=0.5, processed_ms=60_000, total_ms=120_000)
        )
        assert sidebar.progress_bar.maximum() == 100
        assert sidebar.progress_bar.value() == 50

        # 4. Hidden after indeterminate -> resets range back to (0, 100) so idle timer stops cleanly!
        sidebar.update_asr_state(AsrStateSnapshot(active=True, progress_ratio=0.0, processed_ms=0, total_ms=0))
        assert sidebar.progress_bar.maximum() == 0
        sidebar.update_asr_state(AsrStateSnapshot(active=False, queue_length=0))
        assert sidebar.progress_bar.maximum() == 100
        assert sidebar.progress_bar.value() == 0
    finally:
        sidebar.shutdown()
        sidebar.deleteLater()


@pytest.mark.gui
def test_immersive_bar_floating_width_shutdown_guard_and_cold_start_mpv_osd(qapp, tmp_path: Path) -> None:
    """Regression coverage for PR #70 P1-2 (floating width), P1-3 (cold-start mpv OSD), and P2-2 (shutdown guard)."""
    from wield.media.mpv_backend import InMemoryIpcTransport, MpvSubprocessPlayer
    from wield.tools.subtitle_studio.immersive_bar import BilibiliImmersiveBar
    from wield.tools.subtitle_studio.module import SubtitleStudioModule
    from wield.ui_kit.theme import WieldTheme
    from wield.workbench import MainDockWindow

    class _StubProc:
        def __init__(self) -> None:
            self.running = True

        @property
        def pid(self) -> int:
            return 99999

        @property
        def is_running(self) -> bool:
            return self.running

        def terminate(self, *, timeout_sec: float = 1.5) -> None:
            del timeout_sec
            self.running = False

        def close(self) -> None:
            self.running = False

    class _StubLauncher:
        def spawn(self, argv: list[str]) -> _StubProc:
            del argv
            return _StubProc()

    paths = resolve_paths(channel="wield-sandbox", env={"WIELD_HOME": str(tmp_path / "home")})
    paths.ensure_dirs()
    store = MediaStore(paths.workspace / "workspace.db")
    media_root = tmp_path / "cold"
    media_root.mkdir()
    clip = media_root / "cold_start.mp4"
    clip.write_bytes(b"mp4")
    store.scan_directory(media_root)
    key = compute_media_key(clip)
    store.begin_transcription(key, AsrEngineKind.SENSEVOICE, "sensevoice-small-int8")
    store.append_segments(
        key,
        [TranscriptSegment(index=0, start_ms=500, end_ms=5_000, text="冷启动首句国标字幕")],
    )
    store.finish_transcription(key, TranscriptStatus.COMPLETED)

    transport = InMemoryIpcTransport()
    mpv_player = MpvSubprocessPlayer(
        mpv_path=tmp_path / "mpv.exe",
        process_launcher=_StubLauncher(),  # type: ignore[arg-type]
        ipc_transport=transport,
    )
    theme = WieldTheme(mode="dark", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
    win = MainDockWindow(theme=theme, chrome_backend=NullWindowChromeBackend())
    module = SubtitleStudioModule(
        media_store=store,
        theme=theme,
        paths=paths,
        player=mpv_player,
        gateway_client=_FakeAsrGatewayClient(),
    )
    module.register_on(win)
    win.resize(1280, 800)
    win.show()
    qapp.processEvents()

    floating_bar = BilibiliImmersiveBar(
        theme=theme,
        host_surface=module.main_widget.video_surface,
        floating_overlay=True,
    )
    try:
        # 1. Cold-start open_media(seek_ms=1000) when mpv was NOT running MUST still push osd-overlay after start!
        assert mpv_player.is_running is False
        module.open_media(key, autoplay=False, seek_ms=1_000)
        qapp.processEvents()
        assert mpv_player.is_running is True
        osd_cmds = [
            cmd
            for c in transport.sent_commands
            if isinstance((cmd := c.get("command")), dict) and cmd.get("name") == "osd-overlay"
        ]
        assert any(
            cmd.get("format") == "ass-events" and "冷启动首句国标字幕" in str(cmd.get("data", "")) for cmd in osd_cmds
        ), f"Expected initial osd-overlay on cold-start open_media, got {osd_cmds}"

        # 2. Floating Qt.Tool bar width matches video_surface EXACTLY across 1280x800, 1100x720, and 960x640,
        #    even with long >=1h HH:MM:SS timestamps!
        floating_bar.update_playback(
            PlaybackSnapshot(
                state=PlaybackState.PAUSED,
                media_path=str(clip),
                position_ms=3_661_000,
                duration_ms=7_200_000,
            )
        )
        for win_w, win_h in ((1280, 800), (1100, 720), (960, 640)):
            win.resize(win_w, win_h)
            for _ in range(3):
                qapp.processEvents()
            floating_bar.sync_geometry()
            qapp.processEvents()
            surf_w = module.main_widget.video_surface.width()
            assert floating_bar.width() == surf_w, (
                f"{win_w}x{win_h}: floating Qt.Tool width {floating_bar.width()} overflowed surface {surf_w}"
            )
            bar_rect = floating_bar.rect()
            vis = [w for w in floating_bar.controls_row_widgets if w.isVisibleTo(floating_bar)]
            for idx_a, wa in enumerate(vis):
                ra = wa.geometry()
                assert bar_rect.contains(ra), f"{win_w}x{win_h}: floating {wa.objectName()} clipped"
                for wb in vis[idx_a + 1 :]:
                    assert not ra.intersects(wb.geometry()), (
                        f"{win_w}x{win_h}: floating overlap {wa.objectName()} vs {wb.objectName()}"
                    )

        # 3. Shutdown race guard: queued _schedule_sync() & late pointer_activity NEVER re-show a closed bar!
        floating_bar._schedule_sync()
        floating_bar.shutdown()
        floating_bar.notify_pointer_activity(hover=True)
        qapp.processEvents()
        assert floating_bar.isVisible() is False
    finally:
        floating_bar.shutdown()
        floating_bar.deleteLater()
        module.close()
        win.close()
        win.deleteLater()
        store.close()


@pytest.mark.gui
def test_frame_anchored_osd_dimensions_and_bilingual_rendering_in_mpv_and_qt(qapp, tmp_path: Path) -> None:
    """Verify mpv `osd-dimensions` active-frame anchoring, zero toolbar shift, and bilingual mpv+Qt rendering."""
    from wield.media.mpv_backend import InMemoryIpcTransport, MpvSubprocessPlayer
    from wield.tools.subtitle_studio.gb_subtitle import (
        GB_BOTTOM_MARGIN_RATIO,
        GB_PRIMARY_FONT_FAMILY,
        GB_SECONDARY_JA_FONT_FAMILY,
    )
    from wield.tools.subtitle_studio.module import SubtitleStudioModule
    from wield.ui_kit.theme import WieldTheme
    from wield.workbench import MainDockWindow

    class _StubProc:
        def __init__(self) -> None:
            self.running = True

        @property
        def pid(self) -> int:
            return 99998

        @property
        def is_running(self) -> bool:
            return self.running

        def terminate(self, *, timeout_sec: float = 1.5) -> None:
            del timeout_sec
            self.running = False

        def close(self) -> None:
            self.running = False

    class _StubLauncher:
        def spawn(self, argv: list[str]) -> _StubProc:
            del argv
            return _StubProc()

    paths = resolve_paths(channel="wield-sandbox", env={"WIELD_HOME": str(tmp_path / "home")})
    paths.ensure_dirs()
    store = MediaStore(paths.workspace / "workspace.db")
    media_root = tmp_path / "bilingual"
    media_root.mkdir()
    clip = media_root / "jp_live.mp4"
    clip.write_bytes(b"mp4")
    store.scan_directory(media_root)
    key = compute_media_key(clip)
    store.begin_transcription(key, AsrEngineKind.SENSEVOICE, "sensevoice-small-int8")
    store.append_segments(
        key,
        [TranscriptSegment(index=0, start_ms=500, end_ms=5_000, text="单语初始字幕")],
    )
    store.finish_transcription(key, TranscriptStatus.COMPLETED)

    transport = InMemoryIpcTransport()
    mpv_player = MpvSubprocessPlayer(
        mpv_path=tmp_path / "mpv.exe",
        process_launcher=_StubLauncher(),  # type: ignore[arg-type]
        ipc_transport=transport,
    )
    theme = WieldTheme(mode="dark", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
    win = MainDockWindow(theme=theme, chrome_backend=NullWindowChromeBackend())
    module = SubtitleStudioModule(
        media_store=store,
        theme=theme,
        paths=paths,
        player=mpv_player,
        gateway_client=_FakeAsrGatewayClient(),
    )
    module.register_on(win)
    win.resize(1280, 800)
    win.show()
    qapp.processEvents()

    try:
        module.open_media(key, autoplay=True, seek_ms=1_000)
        transport.feed_message({"event": "file-loaded"})
        qapp.processEvents()

        # 1. Feed letterboxed `osd-dimensions` (1280x960 OSD with 120px top/bottom black bars -> 1280x720 active video).
        transport.sent_commands.clear()
        transport.feed_message(
            {
                "event": "property-change",
                "name": "osd-dimensions",
                "data": {"w": 1280, "h": 960, "ml": 0, "mr": 0, "mt": 120, "mb": 120},
            }
        )
        qapp.processEvents()

        assert module.main_widget.video_frame_geometry == VideoFrameGeometry(1280, 960, 0, 0, 120, 120)
        assert module.main_widget.overlay_resolution == (1280, 960)
        osd_cmds = [
            cmd
            for c in transport.sent_commands
            if isinstance((cmd := c.get("command")), dict) and cmd.get("name") == "osd-overlay"
        ]
        assert osd_cmds, "Expected osd-overlay re-dispatch when osd-dimensions changes"
        latest_osd = osd_cmds[-1]
        assert latest_osd["res_x"] == 1280
        assert latest_osd["res_y"] == 960
        expected_y = 120 + int(round(720 * (1.0 - GB_BOTTOM_MARGIN_RATIO)))  # 797 (inside 120..840 active video)
        assert rf"\pos(640,{expected_y})" in str(latest_osd["data"])
        assert r"\fs36" in str(latest_osd["data"])

        # 2. Showing/hiding immersive bar emits ZERO additional osd-overlay commands and keeps ASS byte-identical!
        transport.sent_commands.clear()
        ass_before_hide = module.main_widget.active_ass_overlay
        module.immersive_bar._on_auto_hide_timeout()
        qapp.processEvents()
        assert module.immersive_bar.is_controls_visible is False
        assert module.main_widget.active_ass_overlay == ass_before_hide
        assert transport.sent_commands == []
        module.immersive_bar.wake_controls()
        qapp.processEvents()
        assert module.immersive_bar.is_controls_visible is True
        assert module.main_widget.active_ass_overlay == ass_before_hide
        assert transport.sent_commands == []

        # 3. Bilingual TranscriptSegment switches both mpv ASS and Qt `_NativeVideoSurface` into GB dual-subtitle mode!
        bilingual_seg = TranscriptSegment(
            index=1,
            start_ms=1_000,
            end_ms=5_000,
            text="今日はいい天気ですね。",
            translated_text="今天的天气真不错呢。",
            language="ja",
        )
        transport.sent_commands.clear()
        module.main_widget.set_active_caption(bilingual_seg)
        qapp.processEvents()

        layout = module.main_widget.active_gb_subtitle_layout
        assert layout.is_bilingual is True
        assert layout.lines == ("今天的天气真不错呢。",)
        assert layout.secondary_lines == ("今日はいい天気ですね。",)
        assert layout.primary_font_family == GB_PRIMARY_FONT_FAMILY
        assert layout.secondary_font_family == GB_SECONDARY_JA_FONT_FAMILY

        bilingual_osd_cmds = [
            cmd
            for c in transport.sent_commands
            if isinstance((cmd := c.get("command")), dict) and cmd.get("name") == "osd-overlay"
        ]
        assert bilingual_osd_cmds
        bilingual_ass = str(bilingual_osd_cmds[-1]["data"])
        ev_prim, ev_sec = bilingual_ass.split("\n")
        assert "今天的天气真不错呢。" in ev_prim and rf"\fn{GB_PRIMARY_FONT_FAMILY}\b1" in ev_prim
        assert "今日はいい天気ですね。" in ev_sec and rf"\fn{GB_SECONDARY_JA_FONT_FAMILY}\b0" in ev_sec
        pos_re = re.compile(r"\\pos\((\d+),(\d+)\)")
        m_p = pos_re.search(ev_prim)
        m_s = pos_re.search(ev_sec)
        assert m_p is not None and m_s is not None
        assert int(m_p.group(1)) == 640 and int(m_s.group(1)) == 640
        assert int(m_s.group(2)) == expected_y
        assert int(m_p.group(2)) < int(m_s.group(2))

        # 4. Qt `_NativeVideoSurface.paintEvent` paints bright pixels strictly inside active frame (not black bars)!
        module.immersive_bar._on_auto_hide_timeout()
        surface = module.main_widget.video_surface
        surface.set_overlay_state(visible=False)
        surface.resize(640, 480)
        qapp.processEvents()
        image = surface.grab().toImage()
        w, h = image.width(), image.height()
        # Letterbox (1280x960, mt=120, mb=120) maps to 12.5% top/bottom black bars on 640x480 -> y=60..420 active.
        top_bar_end = int(h * 0.12)
        bot_bar_start = int(h * 0.88)

        def _count_bright_pixels(y0: int, y1: int) -> int:
            count = 0
            for yy in range(max(0, y0), min(h, y1)):
                for xx in range(0, w, 2):
                    c = image.pixelColor(xx, yy)
                    if c.red() >= 180 and c.green() >= 180 and c.blue() >= 180:
                        count += 1
            return count

        assert _count_bright_pixels(bot_bar_start, h) == 0, "Subtitles must NEVER paint into bottom letterbox black bar"
        assert _count_bright_pixels(0, top_bar_end) == 0, "Subtitles must NEVER paint into top letterbox black bar"
        assert _count_bright_pixels(int(h * 0.65), bot_bar_start) > 40, (
            "Expected visible painted GB bilingual subtitle pixels in active video frame lower safe zone"
        )

        # 4b. Narrow pillarbox Qt pixel audit (9:16 in 640x360 & 4:3 in 320x220 with 2+1 bilingual):
        # ZERO painted pixels may spill into left/right black bars!
        dense_bilingual_seg = TranscriptSegment(
            index=2,
            start_ms=1_000,
            end_ms=5_000,
            text="今日はこのライブのオープニングからアンコールまで全部一緒に振り返っていきましょうね。",
            translated_text="今天我们一起完整回顾这场演唱会，从开场曲到安可都精彩纷呈。",
            language="ja",
        )
        module.main_widget.set_active_caption(dense_bilingual_seg)
        for surf_w, surf_h, ml, mr in ((640, 360, 219, 218), (320, 220, 40, 40)):
            module.main_widget.set_video_frame_geometry(VideoFrameGeometry(surf_w, surf_h, ml, mr, 0, 0))
            surface.resize(surf_w, surf_h)
            qapp.processEvents()
            p_img = surface.grab().toImage()
            pw, ph = p_img.width(), p_img.height()
            frame_left = ml
            frame_right = surf_w - mr
            outside_bright = 0
            inside_bright = 0
            for yy in range(ph):
                for xx in range(pw):
                    c = p_img.pixelColor(xx, yy)
                    if c.red() >= 160 and c.green() >= 160 and c.blue() >= 160:
                        if xx < frame_left or xx >= frame_right:
                            outside_bright += 1
                        else:
                            inside_bright += 1
            assert outside_bright == 0, (
                f"Pillarbox {surf_w}x{surf_h} (ml={ml}, mr={mr}) leaked {outside_bright} bright pixels into black bars"
            )
            assert inside_bright > 20, f"Expected visible bilingual pixels inside {surf_w}x{surf_h} active frame"

        # 5. Closing module unsubscribes frame geometry listener cleanly.
        module.close()
        transport.feed_message(
            {
                "event": "property-change",
                "name": "osd-dimensions",
                "data": {"w": 1920, "h": 1080, "ml": 0, "mr": 0, "mt": 0, "mb": 0},
            }
        )
        qapp.processEvents()
        assert module.main_widget.video_frame_geometry is None
    finally:
        module.close()
        win.close()
        win.deleteLater()
        store.close()


@pytest.mark.gui
def test_shortcut_filter_blocks_horizontal_and_vertical_keys_on_tree_view(qapp) -> None:
    """SubtitleShortcutFilter lets Left/Right collapse/expand a focused QTreeView instead of seeking video."""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QListView, QTreeView, QVBoxLayout, QWidget

    from wield.tools.subtitle_studio.player_panel import SubtitlePlayerPanel, SubtitleShortcutFilter
    from wield.ui_kit.theme import WieldTheme

    theme = WieldTheme(mode="dark", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
    host = QWidget()
    layout = QVBoxLayout(host)
    panel = SubtitlePlayerPanel(theme=theme, uses_injected_player=True, parent=host)
    list_view = QListView(host)
    tree_view = QTreeView(host)
    layout.addWidget(panel)
    layout.addWidget(list_view)
    layout.addWidget(tree_view)

    step_ms_events: list[int] = []
    step_sub_events: list[int] = []
    panel.step_ms_requested.connect(step_ms_events.append)
    panel.step_subtitle_requested.connect(step_sub_events.append)

    flt = SubtitleShortcutFilter(
        panel,
        vertical_blocked_widgets=(list_view, tree_view),
        horizontal_blocked_widgets=(tree_view,),
        parent=host,
    )
    for w in (host, panel, list_view, tree_view):
        w.installEventFilter(flt)
        for child in w.findChildren(QWidget):
            child.installEventFilter(flt)

    host.show()
    qapp.processEvents()
    try:
        # Tree view focused: Left/Right AND Up/Down must NOT fire playback shortcuts!
        tree_view.setFocus()
        qapp.processEvents()
        QTest.keyClick(tree_view, Qt.Key.Key_Left)
        QTest.keyClick(tree_view, Qt.Key.Key_Right)
        QTest.keyClick(tree_view, Qt.Key.Key_Up)
        QTest.keyClick(tree_view, Qt.Key.Key_Down)
        qapp.processEvents()
        assert step_ms_events == []
        assert step_sub_events == []

        # List view focused: Up/Down blocked, Left/Right still step video!
        list_view.setFocus()
        qapp.processEvents()
        QTest.keyClick(list_view, Qt.Key.Key_Up)
        QTest.keyClick(list_view, Qt.Key.Key_Down)
        QTest.keyClick(list_view, Qt.Key.Key_Right)
        qapp.processEvents()
        assert step_sub_events == []
        assert step_ms_events == [5_000]

        # Player panel focused: all 4 arrows active!
        panel.setFocus()
        qapp.processEvents()
        QTest.keyClick(panel, Qt.Key.Key_Left)
        QTest.keyClick(panel, Qt.Key.Key_Down)
        qapp.processEvents()
        assert step_ms_events == [5_000, -5_000]
        assert step_sub_events == [1]
    finally:
        panel.shutdown()
        host.close()
        host.deleteLater()


@pytest.mark.gui
def test_module_delete_source_files_quiet_guard_confirm_reset_cache_reveal_and_tree_shortcuts(
    qapp,
    tmp_path: Path,
) -> None:
    """Issue #82 integration tests: safe delete flow, player reset, cache DB reveal, view mode, and tree Left/Right."""
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    from wield.tools.subtitle_studio.module import SubtitleStudioModule, compile_subtitle_studio_qss
    from wield.ui_kit.theme import WieldTheme
    from wield.workbench import MainDockWindow

    paths = resolve_paths(channel="wield-sandbox", env={"WIELD_HOME": str(tmp_path / "home")})
    paths.ensure_dirs()
    cfg_mgr = ConfigManager(paths.config / "config.toml")
    db_path = paths.workspace / "workspace.db"
    store = MediaStore(db_path)

    media_root = tmp_path / "studio_root"
    sub_dir = media_root / "2026-12"
    sub_dir.mkdir(parents=True)
    clip_1 = sub_dir / "ep01.mp4"
    clip_2 = sub_dir / "ep02.ts"
    clip_3 = sub_dir / "ep03.flv"
    for fp in (clip_1, clip_2, clip_3):
        fp.write_bytes(b"media-bytes")

    store.scan_directory(media_root)
    k1 = compute_media_key(clip_1)
    k2 = compute_media_key(clip_2)
    k3 = compute_media_key(clip_3)
    store.begin_transcription(k1, AsrEngineKind.SENSEVOICE, "sensevoice-small-int8")
    store.append_segments(k1, [TranscriptSegment(index=0, start_ms=0, end_ms=3_000, text="待删录播测试字幕")])
    store.finish_transcription(k1, TranscriptStatus.COMPLETED)

    revealed_paths: list[Path] = []
    opened_folders: list[Path] = []
    copied_paths: list[str] = []
    confirm_responses: list[bool] = [False]
    confirm_seen_names: list[list[str]] = []
    trash_results_by_name: dict[str, TrashResult] = {}

    def _confirm_handler(entries):
        confirm_seen_names.append([e.display_name for e in entries])
        return confirm_responses.pop(0) if confirm_responses else False

    def _trash_handler(p: Path) -> TrashResult:
        res = trash_results_by_name.get(p.name)
        if res is not None:
            return res
        p.unlink(missing_ok=True)
        return TrashResult(ok=True, trashed_path=f"recycle://{p.name}")

    player = MockMediaPlayerBackend(default_duration_ms=60_000)
    fake_gw = _FakeAsrGatewayClient()
    theme = WieldTheme(mode="dark", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
    win = MainDockWindow(theme=theme, chrome_backend=NullWindowChromeBackend())

    # 1. Verify QSS styles QTreeView#SubtitleFileTreeView and transparent ::branch without hex literals.
    qss = compile_subtitle_studio_qss(theme.tokens)
    assert "QTreeView#SubtitleFileTreeView" in qss
    assert "QTreeView#SubtitleFileTreeView::branch" in qss

    # 2. Safe quiet/offscreen default: module with NO confirm_delete_source_handler NEVER deletes files!
    guarded_module = SubtitleStudioModule(
        media_store=store,
        theme=theme,
        config_manager=cfg_mgr,
        paths=paths,
        player=MockMediaPlayerBackend(),
        gateway_client=_FakeAsrGatewayClient(),
        trash_file_handler=_trash_handler,
    )
    try:
        quiet_res = guarded_module.delete_source_files([k1])
        assert quiet_res.deleted_count == 0
        assert store.get_media_file(k1) is not None
        assert clip_1.exists()
    finally:
        guarded_module.close()

    module = SubtitleStudioModule(
        media_store=store,
        theme=theme,
        config_manager=cfg_mgr,
        paths=paths,
        player=player,
        gateway_client=fake_gw,
        reveal_file_handler=lambda p: revealed_paths.append(p) or True,
        open_folder_handler=lambda d: opened_folders.append(d) or True,
        copy_path_handler=copied_paths.append,
        confirm_delete_source_handler=_confirm_handler,
        trash_file_handler=_trash_handler,
    )
    module.register_on(win)
    win.resize(1280, 800)
    win.show()
    qapp.processEvents()

    try:
        # 3. View mode signal persists library_view_mode cleanly to config.toml!
        module.left_sidebar.set_view_mode("flat", emit_signal=True)
        qapp.processEvents()
        assert cfg_mgr.load().subtitle_studio.library_view_mode == "flat"
        module.left_sidebar.set_view_mode("tree", emit_signal=True)
        qapp.processEvents()
        assert cfg_mgr.load().subtitle_studio.library_view_mode == "tree"

        # 4. Folder path open & raw path copy signals wire cleanly.
        assert module.open_folder_path(str(sub_dir)) is True
        assert opened_folders == [sub_dir]
        assert module.copy_raw_path(str(sub_dir)) == os.path.normpath(str(sub_dir))
        assert copied_paths == [os.path.normpath(str(sub_dir))]

        # 5. Cache dialog reveals `workspace.db` via reveal_file_handler and falls back to parent on False!
        revealed_paths.clear()
        opened_folders.clear()
        dlg = module.open_cache_manager()
        try:
            dlg.open_db_dir_button.click()
            qapp.processEvents()
            assert revealed_paths == [db_path]
            assert opened_folders == []

            # Simulate reveal returning False -> falls back to open_folder_handler(db_path.parent)
            dlg._reveal_file_handler = lambda _p: False
            dlg.open_db_dir_button.click()
            qapp.processEvents()
            assert opened_folders == [db_path.parent]
        finally:
            dlg.close()
            dlg.deleteLater()

        # 6. SubtitleShortcutFilter blocks Left/Right/Up/Down on tree_view while main_widget still steps!
        module.open_media(k1, autoplay=False)
        qapp.processEvents()
        player.simulate_position_ms(10_000)
        qapp.processEvents()
        tree_view = module.left_sidebar.tree_view
        tree_view.setFocus()
        qapp.processEvents()
        cmds_before = len(player.commands)
        QTest.keyClick(tree_view, Qt.Key.Key_Left)
        QTest.keyClick(tree_view, Qt.Key.Key_Right)
        QTest.keyClick(tree_view, Qt.Key.Key_Up)
        QTest.keyClick(tree_view, Qt.Key.Key_Down)
        qapp.processEvents()
        assert len(player.commands) == cmds_before

        # Focused on main_widget -> Left/Right still step playback ±5s!
        module.main_widget.setFocus()
        qapp.processEvents()
        QTest.keyClick(module.main_widget, Qt.Key.Key_Right)
        qapp.processEvents()
        assert player.snapshot.position_ms == 15_000

        # 7. Delete source files: Cancel -> nothing deleted; Confirm -> trashes, resets player title & subtitles!
        confirm_responses[:] = [False]
        cancel_res = module.delete_source_files([k1])
        assert cancel_res.deleted_count == 0
        assert confirm_seen_names[-1] == ["ep01.mp4"]
        assert store.get_media_file(k1) is not None
        assert clip_1.exists()

        confirm_responses[:] = [True]
        ok_res = module.delete_source_files([k1])
        qapp.processEvents()
        assert ok_res.deleted_count == 1
        assert store.get_media_file(k1) is None
        assert not clip_1.exists()
        assert module.controller.current_media is None
        assert module.main_widget.media_title_label.text() == "未选择视频"
        assert module.main_widget._snapshot.state == PlaybackState.IDLE
        assert module.main_widget._snapshot.position_ms == 0
        assert module.main_widget._snapshot.duration_ms == 0
        assert module.main_widget.immersive_bar.timeline_slider.value() == 0
        assert "00:00:00 / 00:00:00" in module.main_widget.immersive_bar.time_label.text()
        assert module.right_sidebar.subtitle_model.rowCount() == 0
        assert "回收站" in module.right_sidebar.notice_label.full_text()
        assert module.right_sidebar.notice_bar.property("errorTone") is False

        # Verify set_media_entry(None) also resets immersive bar snapshot even when mpv was never running
        module.main_widget.update_playback(
            PlaybackSnapshot(state=PlaybackState.PAUSED, position_ms=42_000, duration_ms=120_000),
            None,
        )
        assert module.main_widget._snapshot.position_ms == 42_000
        assert module.main_widget.immersive_bar.timeline_slider.value() > 0
        module.main_widget.set_media_entry(None)
        assert module.main_widget._snapshot.state == PlaybackState.IDLE
        assert module.main_widget._snapshot.position_ms == 0
        assert module.main_widget._snapshot.duration_ms == 0
        assert module.main_widget.immersive_bar.timeline_slider.value() == 0
        assert "00:00:00 / 00:00:00" in module.main_widget.immersive_bar.time_label.text()

        # 8. Delete failure (`file_locked`) preserves DB row and activates errorTone notice!
        trash_results_by_name[clip_2.name] = TrashResult(ok=False, error="locked", error_code="file_locked")
        confirm_responses[:] = [True]
        err_res = module.delete_source_files([k2])
        qapp.processEvents()
        assert err_res.failed_count == 1
        assert store.get_media_file(k2) is not None
        assert module.right_sidebar.notice_bar.property("errorTone") is True
        assert "占用" in module.right_sidebar.notice_label.full_text()

        # 9. Active ASR started WHILE confirmation dialog is open is caught by live re-check!
        def _start_asr_during_confirm(entries):
            del entries
            module.controller.start_transcription(k3, start_sse=False)
            return True

        module._confirm_delete_source_handler = _start_asr_during_confirm
        race_res = module.delete_source_files([k3])
        qapp.processEvents()
        assert race_res.skipped_active_asr_count == 1
        assert race_res.deleted_count == 0
        assert store.get_media_file(k3) is not None
        assert clip_3.exists()

        # 9b. Regression (P0): Mixed batch [k3_active_asr, k2_normal] where k3 finishes ASR DURING modal
        # MUST NOT trash unconfirmed k3, and MUST merge pre-skipped k3 into summary in original order!
        clip_4 = sub_dir / "ep04.mp4"
        clip_4.write_bytes(b"media-bytes-4")
        store.scan_directory(media_root)
        k4 = compute_media_key(clip_4)
        qapp.processEvents()

        mixed_confirm_seen: list[list[str]] = []

        def _finish_asr_during_mixed_confirm(entries):
            mixed_confirm_seen.append([e.display_name for e in entries])
            # Cancel/finish k3's active ASR while the confirmation dialog is open!
            module.controller.cancel_active_transcription()
            return True

        module._confirm_delete_source_handler = _finish_asr_during_mixed_confirm
        trash_results_by_name.clear()
        mixed_res = module.delete_source_files([k3, k4])
        qapp.processEvents()
        assert mixed_confirm_seen == [["ep04.mp4"]]
        assert mixed_res.requested_count == 2
        assert mixed_res.deleted_count == 1
        assert mixed_res.skipped_active_asr_count == 1
        assert mixed_res.failed_count == 0
        assert [item.media_key for item in mixed_res.items] == [k3, k4]
        assert mixed_res.items[0].skipped_active_asr is True and mixed_res.items[0].deleted is False
        assert mixed_res.items[1].deleted is True
        assert store.get_media_file(k3) is not None and clip_3.exists()
        assert store.get_media_file(k4) is None and not clip_4.exists()

        # 10. End-to-end UI wiring: view_mode_button click, folder menu actions, Delete key & right-click delete!
        module._confirm_delete_source_handler = _confirm_handler
        trash_results_by_name.clear()

        # Toggle via view_mode_button click (tree -> flat -> tree) and verify config persistence
        assert module.left_sidebar.view_mode == "tree"
        module.left_sidebar.view_mode_button.click()
        qapp.processEvents()
        assert module.left_sidebar.view_mode == "flat"
        assert cfg_mgr.load().subtitle_studio.library_view_mode == "flat"
        module.left_sidebar.view_mode_button.click()
        qapp.processEvents()
        assert module.left_sidebar.view_mode == "tree"
        assert cfg_mgr.load().subtitle_studio.library_view_mode == "tree"

        # Folder context menu actions wire straight into SubtitleStudioModule
        opened_folders.clear()
        copied_paths.clear()
        tm = module.left_sidebar.tree_model
        folder_idx = tm.index(0, 0)
        assert tm.is_folder_index(folder_idx)
        folder_menu = module.left_sidebar.build_folder_context_menu(folder_idx)
        folder_actions = {act.text(): act for act in folder_menu.actions() if not act.isSeparator()}
        folder_actions["在资源管理器中打开文件夹"].trigger()
        folder_actions["复制文件夹路径"].trigger()
        qapp.processEvents()
        assert opened_folders == [sub_dir.resolve()]
        assert copied_paths == [os.path.normpath(str(sub_dir.resolve()))]
        folder_menu.deleteLater()

        # Expand folder, select ep02.ts in tree_view, press Delete key -> confirm -> fake trash handler
        from PySide6.QtCore import QItemSelectionModel

        tree_view.expand(folder_idx)
        qapp.processEvents()
        file_idx_0 = tm.index(0, 0, folder_idx)
        assert not tm.is_folder_index(file_idx_0)
        tree_view.setFocus()
        sel_model = tree_view.selectionModel()
        assert sel_model is not None
        sel_model.setCurrentIndex(
            file_idx_0,
            QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Current,
        )
        qapp.processEvents()
        confirm_responses[:] = [True]
        QTest.keyClick(tree_view, Qt.Key.Key_Delete)
        qapp.processEvents()
        assert not clip_2.exists()
        assert store.get_media_file(k2) is None

        # Folder expansion survives refresh; right-click "删除源文件（移入回收站）..." deletes last file & prunes folder
        folder_idx_after = tm.index(0, 0)
        assert tree_view.isExpanded(folder_idx_after) is True
        last_file_idx = tm.index(0, 0, folder_idx_after)
        last_entry = tm.entry_for_index(last_file_idx)
        assert last_entry is not None and last_entry.media_key == k3
        file_menu = module.left_sidebar.build_file_context_menu(last_entry)
        file_actions = {act.text(): act for act in file_menu.actions() if not act.isSeparator()}
        confirm_responses[:] = [True]
        file_actions["删除源文件（移入回收站）..."].trigger()
        qapp.processEvents()
        file_menu.deleteLater()
        assert not clip_3.exists()
        assert store.get_media_file(k3) is None
        assert tm.rowCount() == 0
    finally:
        module.close()
        win.close()
        win.deleteLater()
        store.close()
