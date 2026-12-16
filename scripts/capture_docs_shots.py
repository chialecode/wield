"""Headless offscreen PySide6 UI screenshot & geometry assertion pipeline for Wield.

Generates deterministic, 100% synthetic documentation screenshots under
`QT_QPA_PLATFORM=offscreen` and `WIELD_QUIET=1` without reading or modifying
real user data, network endpoints, or host GPU state.

Usage:
    uv run --frozen --no-sync python -B scripts/capture_docs_shots.py --out-dir docs/assets
    uv run --frozen --no-sync python -B scripts/capture_docs_shots.py --check-only --report tmp/report.json
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
import getpass
import json
import math
import os
from pathlib import Path
import struct
import sys
import tempfile
from typing import Any, Literal
import zlib

sys.dont_write_bytecode = True

ThemeName = Literal["dark", "light"]

DEFAULT_WIDTH = 1280
DEFAULT_HEIGHT = 800
DEFAULT_THEMES: tuple[ThemeName, ...] = ("dark", "light")
DEFAULT_SCENES: tuple[str, ...] = (
    "subtitle_studio",
    "ai_workbench",
    "glossary_hub",
    "model_hub",
    "task_queue",
    "settings_privacy",
)

SCENE_FILE_STEMS: dict[str, str] = {
    "subtitle_studio": "wield-subtitle-studio",
    "ai_workbench": "wield-ai-workbench",
    "glossary_hub": "wield-glossary-hub",
    "model_hub": "wield-model-hub",
    "task_queue": "wield-task-queue",
    "settings_privacy": "wield-settings-privacy",
}

SKIP_NO_EGL_EXIT_CODE = 77
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


@dataclass(frozen=True, slots=True)
class RectBox:
    """Axis-aligned integer rectangle in window-local logical coordinates."""

    name: str
    x: int
    y: int
    width: int
    height: int

    @property
    def right(self) -> int:
        return self.x + self.width

    @property
    def bottom(self) -> int:
        return self.y + self.height

    def area(self) -> int:
        return max(0, self.width) * max(0, self.height)

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "x": self.x,
            "y": self.y,
            "width": self.width,
            "height": self.height,
        }


@dataclass(frozen=True, slots=True)
class PixelStats:
    """Pure-Python pixel distribution statistics decoded from an exported PNG."""

    width: int
    height: int
    file_bytes: int
    mean_luminance: float
    stddev_luminance: float
    distinct_color_buckets: int
    teal_pixel_count: int
    bright_stage_pixel_count: int

    def to_dict(self) -> dict[str, object]:
        return {
            "width": self.width,
            "height": self.height,
            "file_bytes": self.file_bytes,
            "mean_luminance": round(self.mean_luminance, 2),
            "stddev_luminance": round(self.stddev_luminance, 2),
            "distinct_color_buckets": self.distinct_color_buckets,
            "teal_pixel_count": self.teal_pixel_count,
            "bright_stage_pixel_count": self.bright_stage_pixel_count,
        }


@dataclass(slots=True)
class SceneAssertionResult:
    """Aggregated geometry, visibility, hygiene, and pixel check outcome for one shot."""

    scene: str
    theme: ThemeName
    width: int
    height: int
    output_path: str
    checks_run: int = 0
    failures: list[str] = field(default_factory=list)
    regions: list[RectBox] = field(default_factory=list)
    pixel_stats: PixelStats | None = None

    @property
    def passed(self) -> bool:
        return len(self.failures) == 0

    def to_dict(self) -> dict[str, object]:
        return {
            "scene": self.scene,
            "theme": self.theme,
            "width": self.width,
            "height": self.height,
            "output_path": self.output_path,
            "passed": self.passed,
            "checks_run": self.checks_run,
            "failures": list(self.failures),
            "regions": [r.to_dict() for r in self.regions],
            "pixel_stats": self.pixel_stats.to_dict() if self.pixel_stats is not None else None,
        }


# ---------------------------------------------------------------------------
# Pure-Python Layout Geometry & PNG Pixel Assertion Engine (Zero PySide6)
# ---------------------------------------------------------------------------


def check_non_zero_bounds(box: RectBox, *, min_width: int = 1, min_height: int = 1) -> list[str]:
    """Verify a widget or layout region has non-collapsed positive dimensions."""
    errs: list[str] = []
    if box.width < min_width:
        errs.append(f"{box.name}: width {box.width}px < required {min_width}px (collapsed)")
    if box.height < min_height:
        errs.append(f"{box.name}: height {box.height}px < required {min_height}px (collapsed)")
    return errs


def check_child_within_parent(
    child: RectBox,
    parent: RectBox,
    *,
    tolerance_px: int = 2,
) -> list[str]:
    """Verify `child` fits inside `parent` without severe overflow or clipping."""
    errs: list[str] = []
    if child.x < parent.x - tolerance_px:
        errs.append(f"{child.name}: left edge {child.x} escapes {parent.name} left {parent.x}")
    if child.y < parent.y - tolerance_px:
        errs.append(f"{child.name}: top edge {child.y} escapes {parent.name} top {parent.y}")
    if child.right > parent.right + tolerance_px:
        errs.append(f"{child.name}: right edge {child.right} clips past {parent.name} right {parent.right}")
    if child.bottom > parent.bottom + tolerance_px:
        errs.append(f"{child.name}: bottom edge {child.bottom} clips past {parent.name} bottom {parent.bottom}")
    return errs


def check_non_overlapping_regions(
    regions: Sequence[RectBox],
    *,
    tolerance_px: int = 1,
) -> list[str]:
    """Verify pairwise non-overlap across top-level layout regions."""
    errs: list[str] = []
    for i in range(len(regions)):
        a = regions[i]
        for j in range(i + 1, len(regions)):
            b = regions[j]
            overlap_x = min(a.right, b.right) - max(a.x, b.x)
            overlap_y = min(a.bottom, b.bottom) - max(a.y, b.y)
            if overlap_x > tolerance_px and overlap_y > tolerance_px:
                errs.append(f"layout regions overlap: {a.name} and {b.name} intersect by {overlap_x}x{overlap_y}px")
    return errs


def _paeth_predictor(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def decode_png_rgb_pixels(png_path: Path) -> tuple[int, int, int, bytes]:
    """Decode an 8-bit non-interlaced RGB/RGBA PNG into `(width, height, channels, raw_bytes)`."""
    data = png_path.read_bytes()
    if len(data) < 33 or data[:8] != PNG_SIGNATURE:
        raise ValueError(f"{png_path.name}: invalid PNG header signature")

    pos = 8
    width = 0
    height = 0
    bit_depth = 0
    color_type = 0
    interlace = 0
    idat_chunks: list[bytes] = []

    while pos + 12 <= len(data):
        chunk_len, chunk_type = struct.unpack(">I4s", data[pos : pos + 8])
        chunk_start = pos + 8
        chunk_end = chunk_start + chunk_len
        if chunk_end + 4 > len(data):
            raise ValueError(f"{png_path.name}: truncated PNG chunk {chunk_type!r}")
        chunk_data = data[chunk_start:chunk_end]
        pos = chunk_end + 4

        if chunk_type == b"IHDR":
            width, height, bit_depth, color_type, _comp, _filt, interlace = struct.unpack(">IIBBBBB", chunk_data)
        elif chunk_type == b"IDAT":
            idat_chunks.append(chunk_data)
        elif chunk_type == b"IEND":
            break

    if width <= 0 or height <= 0:
        raise ValueError(f"{png_path.name}: missing or invalid IHDR dimensions")
    if bit_depth != 8 or color_type not in (2, 6) or interlace != 0:
        raise ValueError(
            f"{png_path.name}: unsupported PNG format (bit_depth={bit_depth}, "
            f"color_type={color_type}, interlace={interlace})"
        )

    channels = 3 if color_type == 2 else 4
    stride = width * channels
    raw = zlib.decompress(b"".join(idat_chunks))
    expected_len = height * (stride + 1)
    if len(raw) < expected_len:
        raise ValueError(f"{png_path.name}: decompressed scanline buffer too short")

    out = bytearray(height * stride)
    prev_row = bytes(stride)
    src_offset = 0
    dst_offset = 0

    for _y in range(height):
        filt = raw[src_offset]
        src_offset += 1
        scan = raw[src_offset : src_offset + stride]
        src_offset += stride
        row = bytearray(stride)

        if filt == 0:
            row[:] = scan
        elif filt == 1:
            for i in range(stride):
                left = row[i - channels] if i >= channels else 0
                row[i] = (scan[i] + left) & 0xFF
        elif filt == 2:
            for i in range(stride):
                row[i] = (scan[i] + prev_row[i]) & 0xFF
        elif filt == 3:
            for i in range(stride):
                left = row[i - channels] if i >= channels else 0
                up = prev_row[i]
                row[i] = (scan[i] + ((left + up) >> 1)) & 0xFF
        elif filt == 4:
            for i in range(stride):
                left = row[i - channels] if i >= channels else 0
                up = prev_row[i]
                up_left = prev_row[i - channels] if i >= channels else 0
                row[i] = (scan[i] + _paeth_predictor(left, up, up_left)) & 0xFF
        else:
            raise ValueError(f"{png_path.name}: unsupported PNG filter type {filt}")

        out[dst_offset : dst_offset + stride] = row
        dst_offset += stride
        prev_row = bytes(row)

    return width, height, channels, bytes(out)


def analyze_png_pixels(
    png_path: Path,
    *,
    stage_box: RectBox | None = None,
    sample_stride: int = 2,
) -> PixelStats:
    """Compute luminance variance, color diversity, and semantic pixel counts on a PNG."""
    file_bytes = png_path.stat().st_size
    width, height, channels, raw = decode_png_rgb_pixels(png_path)
    step = max(1, int(sample_stride))
    row_bytes = width * channels

    lum_sum = 0.0
    lum_sq_sum = 0.0
    sample_count = 0
    buckets: set[tuple[int, int, int]] = set()
    teal_count = 0
    bright_stage_count = 0

    sx0 = sx1 = sy0 = sy1 = -1
    if stage_box is not None and stage_box.width > 0 and stage_box.height > 0:
        sx0 = max(0, stage_box.x)
        sx1 = min(width, stage_box.right)
        # Inspect lower half of video stage where GY/T 301/357 subtitles render.
        sy0 = max(0, stage_box.y + int(stage_box.height * 0.55))
        sy1 = min(height, stage_box.bottom)

    for y in range(0, height, step):
        row_off = y * row_bytes
        in_stage_y = sy0 <= y < sy1
        for x in range(0, width, step):
            idx = row_off + x * channels
            r = raw[idx]
            g = raw[idx + 1]
            b = raw[idx + 2]
            lum = 0.2126 * r + 0.7152 * g + 0.0722 * b
            lum_sum += lum
            lum_sq_sum += lum * lum
            sample_count += 1
            buckets.add((r >> 4, g >> 4, b >> 4))

            # Teal privacy-lock accent detection (`#0F766E` light / `#2DD4BF` dark)
            if g >= 95 and b >= 85 and (g - r) >= 24 and (b - r) >= 18:
                teal_count += 1

            if in_stage_y and sx0 <= x < sx1 and r >= 210 and g >= 210 and b >= 210:
                bright_stage_count += 1

    mean_lum = lum_sum / max(1, sample_count)
    variance = max(0.0, (lum_sq_sum / max(1, sample_count)) - (mean_lum * mean_lum))
    stddev_lum = math.sqrt(variance)

    return PixelStats(
        width=width,
        height=height,
        file_bytes=file_bytes,
        mean_luminance=mean_lum,
        stddev_luminance=stddev_lum,
        distinct_color_buckets=len(buckets),
        teal_pixel_count=teal_count,
        bright_stage_pixel_count=bright_stage_count,
    )


def check_png_pixel_variance(
    png_path: Path,
    *,
    expected_width: int,
    expected_height: int,
    theme: ThemeName,
    min_file_bytes: int = 8_000,
    max_file_bytes: int = 2_000_000,
    min_stddev: float = 6.0,
    min_buckets: int = 16,
    min_light_luminance: float = 160.0,
    require_teal: bool = False,
    stage_box: RectBox | None = None,
    require_bright_stage_text: bool = False,
) -> tuple[PixelStats, list[str]]:
    """Validate exported PNG dimensions, size bounds, non-blank variance, and theme polarity."""
    stats = analyze_png_pixels(png_path, stage_box=stage_box)
    errs: list[str] = []

    if stats.width != expected_width or stats.height != expected_height:
        errs.append(
            f"{png_path.name}: dimensions {stats.width}x{stats.height} != expected {expected_width}x{expected_height}"
        )
    if stats.file_bytes < min_file_bytes:
        errs.append(f"{png_path.name}: file size {stats.file_bytes}B < {min_file_bytes}B (likely blank)")
    if stats.file_bytes > max_file_bytes:
        errs.append(f"{png_path.name}: file size {stats.file_bytes}B > {max_file_bytes}B (excessively large)")
    if stats.stddev_luminance < min_stddev:
        errs.append(f"{png_path.name}: luminance stddev {stats.stddev_luminance:.2f} < {min_stddev:.2f} (blank/flat)")
    if stats.distinct_color_buckets < min_buckets:
        errs.append(
            f"{png_path.name}: only {stats.distinct_color_buckets} quantized color buckets "
            f"< {min_buckets} (flat render)"
        )

    if theme == "dark" and stats.mean_luminance > 95.0:
        errs.append(f"{png_path.name}: dark theme mean luminance {stats.mean_luminance:.1f} too bright (> 95.0)")
    if theme == "light" and stats.mean_luminance < min_light_luminance:
        errs.append(
            f"{png_path.name}: light theme mean luminance {stats.mean_luminance:.1f} "
            f"too dark (< {min_light_luminance:.1f})"
        )

    if require_teal and stats.teal_pixel_count < 25:
        errs.append(
            f"{png_path.name}: expected visible teal Privacy Lock chrome (>= 25 sampled px), "
            f"found {stats.teal_pixel_count}"
        )
    if require_bright_stage_text and stats.bright_stage_pixel_count < 12:
        errs.append(
            f"{png_path.name}: expected bright GY/T subtitle text pixels inside video stage (>= 12 sampled px), "
            f"found {stats.bright_stage_pixel_count}"
        )

    return stats, errs


def evaluate_scene_geometry(
    *,
    window_box: RectBox,
    top_regions: Sequence[RectBox],
    key_children: Sequence[tuple[RectBox, RectBox, int, int]],
    scanned_controls: Sequence[RectBox] = (),
) -> tuple[int, list[str]]:
    """Run deterministic geometry assertions on window, top regions, and key child widgets.

    `key_children` items are `(child_box, parent_box, min_width, min_height)`.
    Returns `(checks_run, failures)`.
    """
    failures: list[str] = []
    checks = 0

    checks += 1
    failures.extend(check_non_zero_bounds(window_box, min_width=960, min_height=640))

    for region in top_regions:
        checks += 2
        failures.extend(check_non_zero_bounds(region, min_width=24, min_height=24))
        failures.extend(check_child_within_parent(region, window_box, tolerance_px=2))

    checks += 1
    failures.extend(check_non_overlapping_regions(top_regions, tolerance_px=1))

    for child, parent, min_w, min_h in key_children:
        checks += 2
        failures.extend(check_non_zero_bounds(child, min_width=min_w, min_height=min_h))
        failures.extend(check_child_within_parent(child, parent, tolerance_px=3))

    for ctrl in scanned_controls:
        checks += 2
        failures.extend(check_non_zero_bounds(ctrl, min_width=4, min_height=8))
        failures.extend(check_child_within_parent(ctrl, window_box, tolerance_px=4))

    return checks, failures


def expected_asset_filenames(
    scenes: Sequence[str] = DEFAULT_SCENES,
    themes: Sequence[ThemeName] = DEFAULT_THEMES,
) -> tuple[str, ...]:
    """Return canonical exported PNG filenames for `(scenes, themes)`."""
    names: list[str] = []
    for scene in scenes:
        if scene not in SCENE_FILE_STEMS:
            raise ValueError(f"Unknown scene {scene!r}; expected one of {tuple(SCENE_FILE_STEMS)}")
        stem = SCENE_FILE_STEMS[scene]
        for theme in themes:
            names.append(f"{stem}-{theme}.png")
    return tuple(names)


# ---------------------------------------------------------------------------
# Offscreen PySide6 Capture Pipeline (Lazy Qt Imports, 100% Synthetic Data)
# ---------------------------------------------------------------------------


def _build_synthetic_workspace(base_tmp: Path) -> tuple[Any, Path, str, str]:
    """Populate a completely isolated temp `WieldPaths` with synthetic media, transcripts, and glossaries."""
    from wield.core.chat_store import ChatStore
    from wield.core.config import (
        AsrConfig,
        GatewayApiConfig,
        LlmConfig,
        LlmProviderEntry,
        NetworkConfig,
        SubtitleStudioConfig,
        WieldConfig,
        config_path_for,
        save_config,
    )
    from wield.core.glossary_store import GlossaryStore
    from wield.core.media_store import MediaStore, ScannedMediaRecord
    from wield.core.paths import resolve_paths
    from wield.sdk.chat_types import ChatGenerationParams
    from wield.sdk.glossary_types import GlossaryCategory, GlossaryEntry
    from wield.sdk.media_types import AsrEngineKind, TranscriptSegment, TranscriptStatus

    home_dir = base_tmp / "wield_home"
    paths = resolve_paths(
        channel="wield-dev-test",
        env={"WIELD_HOME": str(home_dir)},
        source_run=False,
    )
    paths.ensure_dirs()

    # Create synthetic installed tool/env fixtures (omit single-file SHA-pinned VAD stub so Model Hub stays clean).
    exe_suffix = ".exe" if sys.platform == "win32" else ""
    (paths.bin / "ffmpeg").mkdir(parents=True, exist_ok=True)
    (paths.bin / "ffmpeg" / f"ffmpeg{exe_suffix}").write_bytes(b"WIELD-SYNTHETIC-FFMPEG")
    (paths.bin / "ffmpeg" / f"ffprobe{exe_suffix}").write_bytes(b"WIELD-SYNTHETIC-FFPROBE")
    (paths.bin / "mpv").mkdir(parents=True, exist_ok=True)
    (paths.bin / "mpv" / f"mpv{exe_suffix}").write_bytes(b"WIELD-SYNTHETIC-MPV")

    cpu_env = paths.envs / "asr-cpu"
    py_rel = Path("Scripts/python.exe") if sys.platform == "win32" else Path("bin/python")
    (cpu_env / py_rel).parent.mkdir(parents=True, exist_ok=True)
    (cpu_env / "pyvenv.cfg").write_text("home = /synthetic/python\n", encoding="utf-8", newline="\n")
    (cpu_env / py_rel).write_bytes(b"WIELD-SYNTHETIC-PY")

    # Synthetic media library root with 6 fictional recordings (zero real personal files).
    media_root = base_tmp / "media_archive"
    media_root.mkdir(parents=True, exist_ok=True)
    synthetic_files = (
        ("2026-12-08_星港夜航广播_第42回.mp4", 428_500_000, 1_845_000),
        ("2026-12-06_本地离线字幕工坊架构分享.mp4", 612_300_000, 2_540_000),
        ("2026-12-04_星港夜航特别篇_声优对谈.ts", 894_100_000, 3_120_000),
        ("2026-12-02_广电双语排版与热词压测.flv", 245_800_000, 1_260_000),
        ("2026-11-29_深夜电台回放_第41回.mp4", 510_400_000, 2_100_000),
        ("2026-11-25_多引擎普通话基准样本.mp4", 198_200_000, 960_000),
    )

    records: list[ScannedMediaRecord] = []
    base_mtime = 1_796_700_000_000_000_000
    for idx, (filename, size_bytes, duration_ms) in enumerate(synthetic_files):
        fpath = media_root / filename
        fpath.write_bytes(b"WIELD-SYNTHETIC-MEDIA-STUB")
        records.append(
            ScannedMediaRecord(
                abs_path=str(fpath.resolve()),
                rel_path=filename,
                display_name=filename,
                ext=fpath.suffix.lower(),
                size_bytes=size_bytes,
                mtime_ns=base_mtime - idx * 86_400_000_000_000,
                duration_ms=duration_ms,
            )
        )

    cfg = WieldConfig(
        theme="dark",
        follow_system_accent=False,
        privacy_lock=False,
        network=NetworkConfig(
            proxy_mode="custom",
            proxy_url="socks5h://127.0.0.1:1080",
            no_proxy="localhost,127.0.0.1,192.168.0.0/16",
        ),
        asr=AsrConfig(
            default_engine="sensevoice",
            default_model_id="sensevoice-small-int8",
            language="zh",
            vad_enabled=True,
            use_forced_aligner=True,
            num_threads=4,
        ),
        subtitle_studio=SubtitleStudioConfig(
            library_roots=[str(media_root.resolve())],
            last_opened_root=str(media_root.resolve()),
            default_speed=1.0,
            auto_follow_subtitle=True,
            left_sidebar_visible=True,
            right_sidebar_visible=True,
            bottom_bar_visible=True,
        ),
        gateway=GatewayApiConfig(
            expose_openai_api=True,
            require_api_key=True,
            default_provider_id="local-qwen",
        ),
        llm=LlmConfig(
            default_translation_provider_id="local-qwen",
            default_chat_provider_id="local-qwen",
            default_chat_model="qwen3:8b",
            chat_system_prompt="使用清晰简洁的简体中文回答，必要时给出代码与数学公式。",
            chat_temperature=0.6,
            chat_max_tokens=2048,
            chat_context_turns=20,
            providers=[
                LlmProviderEntry(
                    provider_id="local-qwen",
                    display_name="本机推理服务",
                    kind="openai_compat",
                    base_url="http://127.0.0.1:11434/v1",
                    model="qwen3:8b",
                    secret_id="",
                    enabled=True,
                ),
                LlmProviderEntry(
                    provider_id="cloud-compat",
                    display_name="云端兼容接口",
                    kind="openai_compat",
                    base_url="https://api.example.invalid/v1",
                    model="deepseek-reasoner",
                    secret_id="llm:cloud-compat",
                    enabled=True,
                ),
            ],
        ),
    )
    save_config(cfg, config_path_for(paths))

    # Populate synthetic transcripts in workspace.db.
    media_store = MediaStore(paths.workspace / "workspace.db")
    try:
        scan = media_store.sync_scanned_records(media_root, records, label="2026-12 视频归档")
        first_path = media_root / synthetic_files[0][0]
        second_path = media_root / synthetic_files[1][0]
        third_path = media_root / synthetic_files[2][0]

        from wield.core.media_store import compute_media_key

        primary_media_key = compute_media_key(first_path.resolve())
        second_media_key = compute_media_key(second_path.resolve())
        third_media_key = compute_media_key(third_path.resolve())

        primary_segments = (
            TranscriptSegment(
                index=0,
                start_ms=4_200,
                end_ms=9_400,
                text="晚上好，欢迎收听《星港夜航》第 42 回特别广播。",
                confidence=0.97,
            ),
            TranscriptSegment(
                index=1,
                start_ms=10_100,
                end_ms=16_800,
                text="今晚我们先聊聊星港观测站的新章节录音花絮。",
                confidence=0.95,
            ),
            TranscriptSegment(
                index=2,
                start_ms=17_600,
                end_ms=25_200,
                text="开启纯离线隐私锁后，所有语音转写和字幕检索都在本机完成。",
                confidence=0.98,
            ),
            TranscriptSegment(
                index=3,
                start_ms=26_000,
                end_ms=33_400,
                text="绑定 Bangumi 专有名词术语库后，角色名和声优爱称识别更准确。",
                confidence=0.96,
            ),
            TranscriptSegment(
                index=4,
                start_ms=34_200,
                end_ms=41_800,
                text="接下来进入听众来信环节，先读一封来自云海港的留言。",
                confidence=0.94,
            ),
            TranscriptSegment(
                index=5,
                start_ms=42_500,
                end_ms=50_600,
                text="点击任意字幕时间戳即可毫秒级跳转回看对应视频片段。",
                confidence=0.97,
            ),
            TranscriptSegment(
                index=6,
                start_ms=51_400,
                end_ms=59_800,
                text="最后记得在右上角一键导出 UTF-8 SRT 或带时间戳的 TXT 文本。",
                confidence=0.96,
            ),
        )
        media_store.begin_transcription(primary_media_key, AsrEngineKind.SENSEVOICE, "sensevoice-small-int8")
        media_store.append_segments(primary_media_key, primary_segments)
        media_store.finish_transcription(primary_media_key, TranscriptStatus.COMPLETED, duration_ms=1_845_000)

        media_store.begin_transcription(second_media_key, AsrEngineKind.SENSEVOICE, "sensevoice-small-int8")
        media_store.append_segments(
            second_media_key,
            (
                TranscriptSegment(
                    index=0,
                    start_ms=2_000,
                    end_ms=8_500,
                    text="L1 网关控制面零 CUDA 加载，全部推理隔离在独立子进程槽位。",
                    confidence=0.96,
                ),
                TranscriptSegment(
                    index=1,
                    start_ms=9_200,
                    end_ms=16_000,
                    text="点击状态栏一键清显存可在一点五秒内确定性归还全部显存。",
                    confidence=0.95,
                ),
            ),
        )
        media_store.finish_transcription(second_media_key, TranscriptStatus.COMPLETED, duration_ms=2_540_000)

        media_store.begin_transcription(third_media_key, AsrEngineKind.QWEN3_ASR_TORCH, "qwen3-asr-1.7b-hf")
        media_store.append_segments(
            third_media_key,
            (
                TranscriptSegment(
                    index=0,
                    start_ms=3_000,
                    end_ms=9_800,
                    text="今夜の星港ラジオは特別ゲストと一緒にお届けします。",
                    confidence=0.94,
                ),
            ),
        )
        media_store.finish_transcription(third_media_key, TranscriptStatus.COMPLETED, duration_ms=3_120_000)
        del scan
    finally:
        media_store.close()

    # Populate synthetic multi-layer glossaries in workspace.db (100% fictional entries).
    glossary_store = GlossaryStore(paths.workspace / "workspace.db")
    try:
        g1 = glossary_store.create_glossary(
            "星港夜航广播剧术语库",
            description="用于示例展示的四层专有名词与热词映射表（合成数据）",
            source_language="ja",
            target_language="zh-CN",
            source_provider="bangumi",
            source_refs=("bgm:subject:900101",),
        )
        glossary_store.bulk_merge_entries(
            g1.glossary_id,
            (
                GlossaryEntry(
                    category=GlossaryCategory.WORK,
                    source_term="星港夜航ラジオ",
                    reading="ほしみなとやこうらじお",
                    target_term="星港夜航广播",
                    aliases=("星港ラジオ", "夜航回"),
                    notes="Bangumi 条目 #900101",
                    source_provider="bangumi",
                    source_ref="bgm:subject:900101",
                ),
                GlossaryEntry(
                    category=GlossaryCategory.CHARACTER,
                    source_term="白川 凛",
                    reading="しらかわ りん",
                    target_term="白川凛",
                    aliases=("凛ちゃん",),
                    notes="主角；CV: 朝日奈 悠",
                    source_provider="bangumi",
                    source_ref="bgm:character:91001",
                ),
                GlossaryEntry(
                    category=GlossaryCategory.CHARACTER,
                    source_term="霧島 蒼",
                    reading="きりしま あお",
                    target_term="雾岛苍",
                    aliases=("蒼くん",),
                    notes="主角；CV: 月森 奏",
                    source_provider="bangumi",
                    source_ref="bgm:character:91002",
                ),
                GlossaryEntry(
                    category=GlossaryCategory.CHARACTER,
                    source_term="雨宮 栞",
                    reading="あまみや しおり",
                    target_term="雨宫栞",
                    aliases=("しおりん",),
                    notes="配角；CV: 桜井 紬",
                    source_provider="bangumi",
                    source_ref="bgm:character:91003",
                ),
                GlossaryEntry(
                    category=GlossaryCategory.SEIYUU,
                    source_term="朝日奈 悠",
                    reading="あさひな ゆう",
                    target_term="朝日奈悠",
                    aliases=("あさひー", "ゆうちゃん"),
                    notes="配音角色：白川 凛",
                    source_provider="bangumi",
                    source_ref="bgm:person:92001",
                ),
                GlossaryEntry(
                    category=GlossaryCategory.SEIYUU,
                    source_term="月森 奏",
                    reading="つきもり かなで",
                    target_term="月森奏",
                    aliases=("かなでん",),
                    notes="配音角色：霧島 蒼",
                    source_provider="bangumi",
                    source_ref="bgm:person:92002",
                ),
                GlossaryEntry(
                    category=GlossaryCategory.SEIYUU,
                    source_term="桜井 紬",
                    reading="さくらい つむぎ",
                    target_term="樱井紬",
                    aliases=("つむつむ",),
                    notes="配音角色：雨宮 栞",
                    source_provider="bangumi",
                    source_ref="bgm:person:92003",
                ),
                GlossaryEntry(
                    category=GlossaryCategory.STAFF,
                    source_term="北原 誠",
                    reading="きたはら まこと",
                    target_term="北原诚",
                    aliases=(),
                    notes="音响监督",
                    source_provider="bangumi",
                    source_ref="bgm:person:93001",
                ),
                GlossaryEntry(
                    category=GlossaryCategory.CUSTOM,
                    source_term="雲海観測塔",
                    reading="うんかいかんそくとう",
                    target_term="云海观测塔",
                    aliases=("観測塔",),
                    notes="剧情固定地标专有名词",
                    source_provider="manual",
                ),
            ),
        )
        glossary_store.bind_glossary("media", primary_media_key, g1.glossary_id)

        g2 = glossary_store.create_glossary(
            "技术分享会中英术语表",
            description="本地 AI 与音视频工程常用专有名词",
            source_language="en",
            target_language="zh-CN",
            source_provider="manual",
        )
        glossary_store.bulk_merge_entries(
            g2.glossary_id,
            (
                GlossaryEntry(
                    category=GlossaryCategory.CUSTOM,
                    source_term="Silero VAD",
                    target_term="Silero VAD 语音端点检测",
                    notes="强制 CPU ONNX 切分",
                ),
                GlossaryEntry(
                    category=GlossaryCategory.CUSTOM,
                    source_term="Job Object",
                    target_term="Windows 作业对象",
                    notes="Per-Slot 进程生命周期隔离",
                ),
                GlossaryEntry(
                    category=GlossaryCategory.CUSTOM,
                    source_term="SQLite WAL",
                    target_term="SQLite WAL 预写日志",
                    notes="单写事务高并发模式",
                ),
            ),
        )
        primary_glossary_id = g1.glossary_id
    finally:
        glossary_store.close()

    # Populate synthetic AI Workbench sessions in workspace.db v4 (Markdown, code, <think>, LaTeX math).
    chat_store = ChatStore(paths.workspace / "workspace.db")
    try:
        s1 = chat_store.create_session(
            title="注意力机制与异步限流器",
            provider_id="local-qwen",
            model="qwen3:8b",
            system_prompt="使用清晰简洁的简体中文回答，必要时给出代码与数学公式。",
            params=ChatGenerationParams(
                system_prompt="使用清晰简洁的简体中文回答，必要时给出代码与数学公式。",
                temperature=0.6,
                max_tokens=2048,
                context_turns=20,
                stream=True,
            ),
        )
        chat_store.set_session_pinned(s1.session_id, True)
        chat_store.append_message(
            s1.session_id,
            "user",
            "请写出 Scaled Dot-Product Attention 的公式，并给出一个 Python 3.12 令牌桶异步限流器示例。",
            model="qwen3:8b",
            provider_id="local-qwen",
        )
        chat_store.append_message(
            s1.session_id,
            "assistant",
            (
                "### 1. Scaled Dot-Product Attention\n\n"
                "$$\n"
                r"\mathrm{Attention}(Q, K, V) = \mathrm{softmax}\!\left(\frac{Q K^T}{\sqrt{d_k}}\right) V"
                "\n$$\n\n"
                "缩放因子 $\\sqrt{d_k}$ 用来抑制高维点积方差膨胀，避免 softmax 进入梯度饱和区。\n\n"
                "### 2. Python 3.12 异步令牌桶\n\n"
                "```python\n"
                "import asyncio, time\n\n"
                "class AsyncTokenBucket:\n"
                "    def __init__(self, rate: float, capacity: float) -> None:\n"
                "        self._rate, self._cap, self._tokens = rate, capacity, capacity\n"
                "        self._last = time.monotonic()\n"
                "        self._lock = asyncio.Lock()\n\n"
                "    async def acquire(self, cost: float = 1.0) -> None:\n"
                "        async with self._lock:\n"
                "            now = time.monotonic()\n"
                "            self._tokens = min(self._cap, self._tokens + (now - self._last) * self._rate)\n"
                "            self._last = now\n"
                "            if self._tokens < cost:\n"
                "                await asyncio.sleep((cost - self._tokens) / self._rate)\n"
                "            self._tokens = max(0.0, self._tokens - cost)\n"
                "```\n"
            ),
            reasoning_content=(
                "1. 先给出标准 Scaled Dot-Product Attention 公式，并解释分母 sqrt(d_k) 抑制方差的作用。\n"
                "2. 再用标准库 asyncio.Lock 与 monotonic 时钟写出无第三方依赖的令牌桶限流器。"
            ),
            reasoning_duration_ms=1_420,
            model="qwen3:8b",
            provider_id="local-qwen",
            status="completed",
            finish_reason="stop",
            prompt_tokens=64,
            completion_tokens=218,
            total_tokens=282,
            latency_ms=2_150,
        )

        s2 = chat_store.create_session(
            title="SQLite WAL 并发读写策略",
            provider_id="local-qwen",
            model="qwen3:8b",
        )
        chat_store.append_message(
            s2.session_id,
            "user",
            "为什么本地桌面应用适合采用单写 WAL 模式？",
            model="qwen3:8b",
            provider_id="local-qwen",
        )
        chat_store.append_message(
            s2.session_id,
            "assistant",
            "WAL 模式下读事务不阻塞写事务，配合 `BEGIN IMMEDIATE` 与 `busy_timeout` 可显著降低 `SQLITE_BUSY`。",
            model="qwen3:8b",
            provider_id="local-qwen",
            status="completed",
            finish_reason="stop",
            total_tokens=96,
            latency_ms=680,
        )
    finally:
        chat_store.close()

    return paths, media_root, primary_media_key, primary_glossary_id


def _widget_rect_in_window(widget: Any, window: Any, name: str) -> RectBox:
    from PySide6.QtCore import QPoint

    top_left = widget.mapTo(window, QPoint(0, 0))
    return RectBox(
        name=name,
        x=int(top_left.x()),
        y=int(top_left.y()),
        width=int(widget.width()),
        height=int(widget.height()),
    )


def _sanitize_displayed_temp_paths(dock: Any, paths: Any) -> None:
    """Replace machine-specific temp paths in visible read-only fields with portable placeholders."""
    from PySide6.QtWidgets import QLabel, QLineEdit

    replacements = [
        (str(paths.models.resolve()), "<WIELD_MODELS_DIR>"),
        (str(paths.models), "<WIELD_MODELS_DIR>"),
        (str(paths.exports.resolve()), "<WIELD_EXPORTS_DIR>"),
        (str(paths.root.resolve()), "<WIELD_HOME>"),
        (str(paths.root), "<WIELD_HOME>"),
    ]
    for widget in dock.findChildren(QLineEdit):
        text = widget.text()
        updated = text
        for old, new in replacements:
            if old and old in updated:
                updated = updated.replace(old, new)
        if updated != text:
            widget.setText(updated.replace("\\", "/"))
            widget.setCursorPosition(0)
    for widget in dock.findChildren(QLabel):
        text = widget.text()
        updated = text
        for old, new in replacements:
            if old and old in updated:
                updated = updated.replace(old, new)
        if updated != text:
            widget.setText(updated.replace("\\", "/"))


def _check_no_personal_data_leaked_in_ui(dock: Any, temp_root: Path) -> list[str]:
    """Assert zero visible labels/inputs contain the OS username or host temp path."""
    from PySide6.QtWidgets import QLabel, QLineEdit

    forbidden: list[str] = [str(temp_root.resolve()).lower(), str(temp_root).lower()]
    for candidate in (os.environ.get("USERNAME", ""), os.environ.get("USER", ""), getpass.getuser()):
        cleaned = candidate.strip().lower()
        if len(cleaned) >= 3:
            forbidden.append(f"\\{cleaned}\\")
            forbidden.append(f"/{cleaned}/")

    leaks: list[str] = []
    for widget in (*dock.findChildren(QLabel), *dock.findChildren(QLineEdit)):
        if not widget.isVisibleTo(dock):
            continue
        text = widget.text()
        if not text:
            continue
        low = text.lower()
        for token in forbidden:
            if token in low:
                leaks.append(f"visible widget {widget.objectName() or type(widget).__name__} leaked host path token")
                break
    return leaks


def _scan_visible_controls(pane: Any, dock: Any) -> list[RectBox]:
    """Collect visible interactive leaf controls inside `pane` (skipping offscreen scrolled items)."""
    from PySide6.QtWidgets import QAbstractScrollArea, QComboBox, QLineEdit, QPushButton

    controls: list[RectBox] = []
    pane_rect = _widget_rect_in_window(pane, dock, pane.objectName() or "pane")
    for cls in (QPushButton, QLineEdit, QComboBox):
        for idx, widget in enumerate(pane.findChildren(cls)):
            if not widget.isVisibleTo(dock):
                continue
            # Skip controls scrolled outside a QAbstractScrollArea (QScrollArea / QTableWidget) viewport vertically.
            parent = widget.parentWidget()
            scroll_clip: RectBox | None = None
            while parent is not None and parent is not pane:
                if isinstance(parent, QAbstractScrollArea):
                    vp = parent.viewport()
                    scroll_clip = _widget_rect_in_window(vp, dock, "scroll_viewport") if vp is not None else pane_rect
                    break
                parent = parent.parentWidget()
            box = _widget_rect_in_window(widget, dock, f"{widget.objectName() or cls.__name__}[{idx}]")
            if scroll_clip is not None:
                if box.bottom <= scroll_clip.y or box.y >= scroll_clip.bottom:
                    continue
                if box.y < scroll_clip.y or box.bottom > scroll_clip.bottom:
                    # Partially clipped by scroll viewport vertically is normal; still assert positive size & X bounds.
                    clamped_y = max(scroll_clip.y, min(scroll_clip.bottom - 8, box.y))
                    controls.append(
                        RectBox(box.name, box.x, clamped_y, box.width, max(min(box.height, scroll_clip.height), 8))
                    )
                    continue
            controls.append(box)
    return controls


def _process_qt_events(app: Any, rounds: int = 4) -> None:
    for _ in range(rounds):
        app.processEvents()


def _ensure_offscreen_fonts_loaded(app: Any) -> list[str]:
    """Load crisp system fonts into Qt's offscreen FreeType font database.

    On Windows, `QT_QPA_PLATFORM=offscreen` starts with an empty font database
    (`QFontDatabase.families() == []`), causing every glyph to render as tofu
    boxes unless TrueType/OpenType system fonts are explicitly registered.
    """
    from PySide6.QtGui import QFont, QFontDatabase

    families = list(QFontDatabase.families())
    if not families:
        candidates: list[Path] = []
        if sys.platform == "win32":
            windir_raw = os.environ.get("WINDIR") or os.environ.get("SystemRoot") or ""
            if windir_raw:
                win_fonts = Path(windir_raw) / "Fonts"
                for filename in (
                    "msyh.ttc",
                    "msyhbd.ttc",
                    "segoeui.ttf",
                    "segoeuib.ttf",
                    "seguisym.ttf",
                    "YuGothR.ttc",
                    "YuGothB.ttc",
                    "consola.ttf",
                    "arial.ttf",
                    "arialbd.ttf",
                ):
                    candidates.append(win_fonts / filename)
        else:
            for root_str in ("/usr/share/fonts", "/usr/local/share/fonts"):
                root = Path(root_str)
                if not root.is_dir():
                    continue
                for pattern in ("*NotoSansCJK*", "*NotoSans*", "*DejaVuSans*", "*LiberationSans*"):
                    candidates.extend(sorted(root.rglob(pattern))[:8])

        for font_path in candidates:
            if font_path.is_file():
                QFontDatabase.addApplicationFont(str(font_path))
        families = list(QFontDatabase.families())

    if "Microsoft YaHei UI" in families:
        fallbacks = [f for f in ("Segoe UI", "Segoe UI Symbol", "Yu Gothic UI", "Arial") if f in families]
        if fallbacks:
            QFont.insertSubstitutions("Microsoft YaHei UI", fallbacks)
        app.setFont(QFont("Microsoft YaHei UI", 9))
    else:
        for preferred in ("Microsoft YaHei", "Noto Sans CJK SC", "Segoe UI", "DejaVu Sans"):
            if preferred in families:
                app.setFont(QFont(preferred, 9))
                break
    return families


def capture_scenes(
    *,
    out_dir: Path,
    scenes: Sequence[str] = DEFAULT_SCENES,
    themes: Sequence[ThemeName] = DEFAULT_THEMES,
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
) -> list[SceneAssertionResult]:
    """Render all requested scenes & themes offscreen, assert geometry/pixels, and save PNGs."""
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    os.environ["WIELD_QUIET"] = "1"

    try:
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QApplication
    except ImportError as exc:
        msg = str(exc)
        if sys.platform.startswith("linux") and ("libEGL.so.1" in msg or "libGL.so.1" in msg):
            raise SystemExit(SKIP_NO_EGL_EXIT_CODE) from exc
        raise

    from wield.core.lifecycle import configure_qt_application_attributes
    from wield.media.network import SystemProxyInfo
    from wield.media.player_protocol import VideoFrameGeometry
    from wield.platform import NullWindowChromeBackend
    from wield.sdk.media_types import PlaybackSnapshot, PlaybackState, TranscriptSegment
    from wield.tools.task_queue.controller import TaskQueueActions, TaskQueueItem
    from wield.workbench.app_shell import WieldDesktopShell

    configure_qt_application_attributes()
    app = QApplication.instance()
    if not isinstance(app, QApplication):
        app = QApplication([])

    loaded_families = _ensure_offscreen_fonts_loaded(app)
    if not loaded_families:
        raise RuntimeError("No TrueType/OpenType font families available in Qt offscreen QFontDatabase")

    out_dir.mkdir(parents=True, exist_ok=True)
    results: list[SceneAssertionResult] = []

    with tempfile.TemporaryDirectory(prefix="wield-uishots-") as raw_tmp:
        tmp_root = Path(raw_tmp)
        paths, _media_root, primary_media_key, primary_glossary_id = _build_synthetic_workspace(tmp_root)

        shell = WieldDesktopShell(
            paths=paths,
            version="0.1.0",
            hide_on_close=False,
            chrome_backend=NullWindowChromeBackend(),
            backdrop="none",
            auto_start_gateway=False,
        )
        try:
            # Completely disable live host telemetry polling (incl. QEvent.Show restarts) and host proxy detection.
            shell._stop_resource_telemetry()
            shell._start_resource_telemetry = lambda: None  # type: ignore[method-assign]
            shell._on_telemetry_tick = lambda: None  # type: ignore[method-assign]
            shell.settings_center.panel._system_proxy_detector = lambda: SystemProxyInfo(
                enabled=False,
                summary="直连（未检测到系统代理）",
            )
            shell.settings_center.panel.refresh_system_proxy()

            dock = shell.main_dock
            dock.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
            dock.resize(width, height)
            dock.show()
            _process_qt_events(app, 6)
            shell._stop_resource_telemetry()

            def _apply_synthetic_status_bar() -> None:
                dock.status_bar.set_gateway_status(True, port=11480)
                dock.status_bar.set_system_metrics(18.0, 14.2, 32.0, mem_percent=44.4)
                shell._apply_vram_status_snapshot(
                    {
                        "telemetry": {
                            "available": True,
                            "backend": "nvml+pdh",
                            "gpu_name": "Synthetic RTX GPU",
                            "gpu_util_percent": 34,
                            "dedicated_total_mb": 12288,
                            "dedicated_used_mb": 3891,
                            "shared_used_mb": 96,
                        },
                        "active_slots": ["slot-001"],
                        "slots": [
                            {
                                "slot_id": "slot-001",
                                "capability": "slot:asr-batch",
                                "model_id": "sensevoice:sensevoice-small-int8",
                            }
                        ],
                    }
                )
                dock.status_bar.set_active_jobs(4, tooltip="运行中 2 · 等待队列 2")

            _apply_synthetic_status_bar()

            # Prepare Subtitle Studio synthetic opened recording + bilingual GY/T subtitle preview.
            studio = shell.subtitle_studio
            studio.left_sidebar.reload_roots(studio.controller.list_library_roots())
            studio.left_sidebar.refresh_list()
            studio.open_media(primary_media_key, autoplay=False)
            _process_qt_events(app, 4)

            active_bilingual = TranscriptSegment(
                index=2,
                start_ms=17_600,
                end_ms=25_200,
                text="オフライン保護を有効化し、音声認識をローカル完結。",
                translated_text="开启离线隐私锁，语音转写均在本机完成。",
                language="ja",
                confidence=0.98,
            )
            studio.main_widget.update_playback(
                PlaybackSnapshot(
                    state=PlaybackState.PAUSED,
                    media_path="2026-12-08_星港夜航广播_第42回.mp4",
                    position_ms=21_400,
                    duration_ms=1_845_000,
                    speed=1.0,
                    volume=85.0,
                    muted=False,
                ),
                active_bilingual,
            )
            studio.right_sidebar.set_active_segment_index(2)
            studio.refresh_readiness()
            studio.refresh_glossaries()

            # Prepare Glossary Hub synthetic active glossary.
            shell.glossary_hub.controller.select_glossary(primary_glossary_id)
            shell.glossary_hub._sync_all_views()

            # Prepare Model Hub synthetic view: select subtitle_studio app so bundle strip is prominent.
            shell.model_hub.left_sidebar.set_active_nav("subtitle_studio", emit_signal=True)
            shell.model_hub._on_asset_selected("qwen3-asr-1.7b-hf")
            _process_qt_events(app, 3)

            # Prepare Task Queue with rich synthetic running, queued, and completed items.
            synthetic_tasks = (
                TaskQueueItem(
                    task_id="asr:active:job-demo-1",
                    category="asr",
                    state="running",
                    title="2026-12-08_星港夜航广播_第42回.mp4",
                    subtitle="Qwen3-ASR (PyTorch CUDA) · qwen3-asr-1.7b-hf",
                    detail="正在流式识别字幕 · 00:19:42 / 00:30:45",
                    progress_ratio=0.64,
                    media_key=primary_media_key,
                    can_cancel=True,
                    can_open=True,
                ),
                TaskQueueItem(
                    task_id="download:firered-asr2-ctc-int8",
                    category="download",
                    state="running",
                    title="FireRedASR2-CTC INT8 (Mandarin + English SOTA)",
                    subtitle="firered-asr2-ctc-int8",
                    detail="下载 model.int8.onnx · 310.4 MB / 740.0 MB · 18.6 MB/s",
                    progress_ratio=0.42,
                    asset_id="firered-asr2-ctc-int8",
                    can_cancel=True,
                    can_open=True,
                ),
                TaskQueueItem(
                    task_id="asr:queue:q-1",
                    category="asr",
                    state="queued",
                    title="2026-12-06_本地离线字幕工坊架构分享.mp4",
                    subtitle="2026-12-06_本地离线字幕工坊架构分享.mp4 · 时长 42:20",
                    detail="等待串行识别",
                    media_key=primary_media_key,
                    queue_index=0,
                    can_remove=True,
                    can_reorder=True,
                    can_open=True,
                ),
                TaskQueueItem(
                    task_id="asr:queue:q-2",
                    category="asr",
                    state="queued",
                    title="2026-12-04_星港夜航特别篇_声优对谈.ts",
                    subtitle="2026-12-04_星港夜航特别篇_声优对谈.ts · 时长 52:00",
                    detail="等待串行识别",
                    media_key=primary_media_key,
                    queue_index=1,
                    can_remove=True,
                    can_reorder=True,
                    can_open=True,
                ),
                TaskQueueItem(
                    task_id="asr:history:1:done-1",
                    category="asr",
                    state="completed",
                    title="2026-11-29_深夜电台回放_第41回.mp4",
                    subtitle="SenseVoice · sensevoice-small-int8",
                    detail="转写完成 · 共 384 条字幕",
                    progress_ratio=1.0,
                    media_key=primary_media_key,
                    can_open=True,
                    updated_at="2026-12-08T14:22:00Z",
                ),
                TaskQueueItem(
                    task_id="asr:history:2:done-2",
                    category="asr",
                    state="completed",
                    title="2026-11-25_多引擎普通话基准样本.mp4",
                    subtitle="SenseVoice · sensevoice-small-int8",
                    detail="转写完成 · 共 192 条字幕",
                    progress_ratio=1.0,
                    media_key=primary_media_key,
                    can_open=True,
                    updated_at="2026-12-08T13:05:00Z",
                ),
            )
            shell.task_queue.controller.set_actions(
                TaskQueueActions(
                    snapshot_provider=lambda: synthetic_tasks,
                    is_queue_paused=lambda: False,
                )
            )
            shell.task_queue.refresh()
            _process_qt_events(app, 4)

            def _prepare_scene(scene_name: str) -> tuple[list[RectBox], list[tuple[RectBox, RectBox, int, int]], Any]:
                dock.set_left_sidebar_visible(True)
                dock.set_right_sidebar_visible(True)
                if scene_name == "settings_privacy":
                    dock.activate_module("settings_center")
                    shell.settings_center.select_category("network")
                    dock.set_privacy_lock(True, emit_signal=True)
                else:
                    dock.set_privacy_lock(False, emit_signal=True)
                    dock.activate_module(scene_name)
                    if scene_name == "subtitle_studio":
                        _process_qt_events(app, 3)
                        vw = max(1, int(studio.main_widget.video_surface.width()))
                        vh = max(1, int(studio.main_widget.video_surface.height()))
                        frame_h = min(vh, int(round(vw * 9.0 / 16.0)))
                        v_pad = max(0, (vh - frame_h) // 2)
                        studio.main_widget.video_surface.set_video_frame_geometry(
                            VideoFrameGeometry(
                                osd_width=vw,
                                osd_height=vh,
                                margin_top=v_pad,
                                margin_bottom=v_pad,
                            )
                        )
                    elif scene_name == "ai_workbench":
                        from PySide6.QtCore import QThreadPool

                        QThreadPool.globalInstance().waitForDone(3000)
                        _process_qt_events(app, 6)
                    elif scene_name == "model_hub":
                        shell.model_hub.left_sidebar.set_active_nav("subtitle_studio", emit_signal=True)
                        shell.model_hub._on_asset_selected("qwen3-asr-1.7b-hf")
                    elif scene_name == "task_queue":
                        shell.task_queue.refresh()
                _process_qt_events(app, 6)
                _apply_synthetic_status_bar()
                _sanitize_displayed_temp_paths(dock, paths)
                _process_qt_events(app, 3)

                top_regions = [
                    _widget_rect_in_window(dock.titlebar, dock, "titlebar"),
                    _widget_rect_in_window(dock.activity_rail, dock, "activity_rail"),
                    _widget_rect_in_window(dock.main_panel_frame, dock, "main_panel"),
                    _widget_rect_in_window(dock.status_bar, dock, "status_bar"),
                ]
                if dock.is_left_sidebar_visible():
                    top_regions.append(_widget_rect_in_window(dock.left_sidebar_frame, dock, "left_sidebar"))
                if dock.is_right_sidebar_visible():
                    top_regions.append(_widget_rect_in_window(dock.right_sidebar_frame, dock, "right_sidebar"))

                left_box = _widget_rect_in_window(dock.left_sidebar_frame, dock, "left_sidebar")
                main_box = _widget_rect_in_window(dock.main_panel_frame, dock, "main_panel")
                right_box = _widget_rect_in_window(dock.right_sidebar_frame, dock, "right_sidebar")
                title_box = _widget_rect_in_window(dock.titlebar, dock, "titlebar")
                status_box = _widget_rect_in_window(dock.status_bar, dock, "status_bar")

                key_children: list[tuple[RectBox, RectBox, int, int]] = [
                    (_widget_rect_in_window(dock._brand_title_label, dock, "brand_title"), title_box, 24, 12),
                    (_widget_rect_in_window(dock.status_bar.gateway_label, dock, "status_gateway"), status_box, 40, 12),
                    (
                        _widget_rect_in_window(dock.status_bar.privacy_button, dock, "status_privacy"),
                        status_box,
                        48,
                        18,
                    ),
                    (_widget_rect_in_window(dock.status_bar.vram_label, dock, "status_vram"), status_box, 40, 12),
                    (_widget_rect_in_window(dock.status_bar.jobs_button, dock, "status_jobs"), status_box, 40, 18),
                ]

                if scene_name == "subtitle_studio":
                    key_children.extend(
                        [
                            (
                                _widget_rect_in_window(studio.left_sidebar.active_view, dock, "studio_file_list"),
                                left_box,
                                120,
                                200,
                            ),
                            (
                                _widget_rect_in_window(studio.left_sidebar.search_input, dock, "studio_file_search"),
                                left_box,
                                100,
                                24,
                            ),
                            (
                                _widget_rect_in_window(studio.main_widget.video_surface, dock, "studio_video_stage"),
                                main_box,
                                320,
                                220,
                            ),
                            (
                                _widget_rect_in_window(studio.right_sidebar, dock, "studio_right_sidebar"),
                                right_box,
                                200,
                                300,
                            ),
                        ]
                    )
                    active_pane = studio.main_widget
                elif scene_name == "ai_workbench":
                    aw = shell.ai_workbench
                    key_children.extend(
                        [
                            (_widget_rect_in_window(aw.left_sidebar, dock, "ai_wb_left"), left_box, 160, 260),
                            (_widget_rect_in_window(aw.main_panel, dock, "ai_wb_main"), main_box, 320, 300),
                            (_widget_rect_in_window(aw.right_sidebar, dock, "ai_wb_right"), right_box, 200, 260),
                            (
                                _widget_rect_in_window(aw.main_panel.provider_combo, dock, "ai_wb_provider"),
                                main_box,
                                60,
                                24,
                            ),
                            (
                                _widget_rect_in_window(aw.main_panel.model_combo, dock, "ai_wb_model"),
                                main_box,
                                60,
                                24,
                            ),
                            (
                                _widget_rect_in_window(aw.main_panel.composer_edit, dock, "ai_wb_composer"),
                                main_box,
                                180,
                                36,
                            ),
                            (
                                _widget_rect_in_window(aw.main_panel.send_button, dock, "ai_wb_send"),
                                main_box,
                                32,
                                28,
                            ),
                        ]
                    )
                    active_pane = aw.main_panel
                elif scene_name == "glossary_hub":
                    gh = shell.glossary_hub
                    key_children.extend(
                        [
                            (_widget_rect_in_window(gh.left_sidebar, dock, "glossary_left"), left_box, 160, 260),
                            (_widget_rect_in_window(gh.main_panel, dock, "glossary_main"), main_box, 320, 300),
                            (_widget_rect_in_window(gh.right_sidebar, dock, "glossary_right"), right_box, 220, 300),
                        ]
                    )
                    active_pane = gh.main_panel
                elif scene_name == "model_hub":
                    mh = shell.model_hub
                    key_children.extend(
                        [
                            (_widget_rect_in_window(mh.left_sidebar, dock, "model_hub_left"), left_box, 160, 260),
                            (_widget_rect_in_window(mh.main_panel, dock, "model_hub_main"), main_box, 320, 300),
                            (_widget_rect_in_window(mh.right_sidebar, dock, "model_hub_right"), right_box, 220, 300),
                        ]
                    )
                    if height >= 760:
                        key_children.append(
                            (
                                _widget_rect_in_window(mh.right_sidebar.models_dir_field, dock, "models_dir_field"),
                                right_box,
                                120,
                                24,
                            )
                        )
                    active_pane = mh.main_panel
                elif scene_name == "task_queue":
                    tq = shell.task_queue
                    key_children.extend(
                        [
                            (_widget_rect_in_window(tq.sidebar, dock, "task_queue_sidebar"), left_box, 160, 260),
                            (_widget_rect_in_window(tq.panel, dock, "task_queue_panel"), main_box, 360, 300),
                        ]
                    )
                    active_pane = tq.panel
                elif scene_name == "settings_privacy":
                    sc = shell.settings_center
                    key_children.extend(
                        [
                            (_widget_rect_in_window(sc.left_sidebar, dock, "settings_left"), left_box, 160, 260),
                            (_widget_rect_in_window(sc.panel, dock, "settings_panel"), main_box, 360, 300),
                            (
                                _widget_rect_in_window(dock._privacy_badge, dock, "titlebar_privacy_badge"),
                                title_box,
                                40,
                                16,
                            ),
                        ]
                    )
                    active_pane = sc.panel
                else:
                    raise ValueError(f"Unsupported scene {scene_name!r}")

                return top_regions, key_children, active_pane

            for theme in themes:
                shell.theme.set_mode(theme, app=app)
                _process_qt_events(app, 5)

                for scene_name in scenes:
                    if scene_name not in SCENE_FILE_STEMS:
                        raise ValueError(f"Unknown scene {scene_name!r}")
                    top_regions, key_children, active_pane = _prepare_scene(scene_name)

                    stem = SCENE_FILE_STEMS[scene_name]
                    target_path = out_dir / f"{stem}-{theme}.png"
                    pixmap = dock.grab()
                    saved_ok = pixmap.save(str(target_path), "PNG")

                    win_box = RectBox("window", 0, 0, int(dock.width()), int(dock.height()))
                    scanned_controls = _scan_visible_controls(active_pane, dock)
                    checks, failures = evaluate_scene_geometry(
                        window_box=win_box,
                        top_regions=top_regions,
                        key_children=key_children,
                        scanned_controls=scanned_controls,
                    )

                    checks += 1
                    if not saved_ok or not target_path.is_file():
                        failures.append(f"failed to save screenshot to {target_path.name}")

                    checks += 1
                    failures.extend(_check_no_personal_data_leaked_in_ui(dock, tmp_root))

                    if scene_name == "settings_privacy":
                        checks += 2
                        if not dock.is_privacy_lock_enabled() or not dock._privacy_badge.isVisibleTo(dock):
                            failures.append("settings_privacy: titlebar Privacy Lock badge is not visible")
                        if shell.settings_center.panel.system_proxy_field.text() != "直连（未检测到系统代理）":
                            failures.append(
                                "settings_privacy: system proxy field leaked host value "
                                f"{shell.settings_center.panel.system_proxy_field.text()!r}"
                            )

                    checks += 1
                    if "14.2/32.0G" not in dock.status_bar.mem_label.text():
                        failures.append(
                            f"{scene_name}: status bar memory label drifted from synthetic baseline: "
                            f"{dock.status_bar.mem_label.text()!r}"
                        )

                    stage_box = (
                        _widget_rect_in_window(studio.main_widget.video_surface, dock, "video_stage")
                        if scene_name == "subtitle_studio"
                        else None
                    )
                    pixel_stats: PixelStats | None = None
                    if target_path.is_file():
                        checks += 6
                        pixel_stats, pix_errs = check_png_pixel_variance(
                            target_path,
                            expected_width=width,
                            expected_height=height,
                            theme=theme,
                            min_light_luminance=130.0 if scene_name == "subtitle_studio" else 160.0,
                            require_teal=(scene_name == "settings_privacy"),
                            stage_box=stage_box,
                            require_bright_stage_text=(scene_name == "subtitle_studio"),
                        )
                        failures.extend(pix_errs)

                    results.append(
                        SceneAssertionResult(
                            scene=scene_name,
                            theme=theme,
                            width=width,
                            height=height,
                            output_path=target_path.as_posix(),
                            checks_run=checks,
                            failures=failures,
                            regions=top_regions,
                            pixel_stats=pixel_stats,
                        )
                    )
        finally:
            shell.close_all(shutdown_gateway=False)
            _process_qt_events(app, 4)

    return results


def _parse_csv_choices(raw: str, valid: Iterable[str]) -> tuple[str, ...]:
    allowed = tuple(valid)
    items = [part.strip() for part in raw.split(",") if part.strip()]
    if not items:
        return allowed
    for item in items:
        if item not in allowed:
            raise argparse.ArgumentTypeError(f"unsupported value {item!r}; expected one of {allowed}")
    return tuple(items)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="capture_docs_shots.py",
        description="Render synthetic offscreen Wield UI screenshots and verify layout/pixel assertions.",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "docs" / "assets",
        help="Output directory for exported PNGs (default: docs/assets).",
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="Capture into a temporary directory and verify assertions without writing to --out-dir.",
    )
    parser.add_argument(
        "--scenes",
        type=str,
        default=",".join(DEFAULT_SCENES),
        help=f"Comma-separated scene list (default: {','.join(DEFAULT_SCENES)}).",
    )
    parser.add_argument(
        "--themes",
        type=str,
        default=",".join(DEFAULT_THEMES),
        help="Comma-separated theme list: dark,light (default: dark,light).",
    )
    parser.add_argument("--width", type=int, default=DEFAULT_WIDTH, help="Window logical width (default: 1280).")
    parser.add_argument("--height", type=int, default=DEFAULT_HEIGHT, help="Window logical height (default: 800).")
    parser.add_argument(
        "--report",
        type=Path,
        default=None,
        help="Optional JSON report path recording all geometry and pixel assertion metrics.",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    capture_fn: Callable[..., list[SceneAssertionResult]] = capture_scenes,
) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    scenes = _parse_csv_choices(args.scenes, DEFAULT_SCENES)
    themes_raw = _parse_csv_choices(args.themes, DEFAULT_THEMES)
    themes: tuple[ThemeName, ...] = tuple("dark" if t == "dark" else "light" for t in themes_raw)

    if args.check_only:
        with tempfile.TemporaryDirectory(prefix="wield-uishots-check-") as raw_out:
            results = capture_fn(
                out_dir=Path(raw_out),
                scenes=scenes,
                themes=themes,
                width=int(args.width),
                height=int(args.height),
            )
    else:
        results = capture_fn(
            out_dir=args.out_dir,
            scenes=scenes,
            themes=themes,
            width=int(args.width),
            height=int(args.height),
        )

    total_checks = sum(r.checks_run for r in results)
    failed_scenes = [r for r in results if not r.passed]

    if args.report is not None:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "total_shots": len(results),
            "total_checks": total_checks,
            "passed": len(failed_scenes) == 0,
            "results": [r.to_dict() for r in results],
        }
        args.report.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")

    for res in results:
        tag = "PASS" if res.passed else "FAIL"
        stats_note = ""
        if res.pixel_stats is not None:
            stats_note = (
                f" ({res.pixel_stats.width}x{res.pixel_stats.height}, "
                f"{res.pixel_stats.file_bytes // 1024}KB, "
                f"lum={res.pixel_stats.mean_luminance:.1f}±{res.pixel_stats.stddev_luminance:.1f}, "
                f"colors={res.pixel_stats.distinct_color_buckets})"
            )
        print(f"[{tag}] {res.scene:<18s} [{res.theme:<5s}] {res.checks_run} checks{stats_note}")
        for err in res.failures:
            print(f"       FAIL: {err}", file=sys.stderr)

    print(f"Summary: {len(results) - len(failed_scenes)}/{len(results)} shots passed ({total_checks} assertions).")
    return 1 if failed_scenes else 0


if __name__ == "__main__":
    raise SystemExit(main())
