"""Deterministic vector icon generator for Wield release and dev channels.

Zero third-party dependencies (Python 3.12 standard library only). Generates the
pure-vector SVG masters (`1024x1024` design grid) and deterministically rasterizes
them with 2x2 supersampling (`2048x2048` subpixel grid) + alpha-weighted box
averaging into multi-resolution `.ico` and `.png` assets under `packaging/assets/`.

Usage:
    python -B scripts/generate_icons.py            # write packaging/assets/*
    python -B scripts/generate_icons.py --check    # verify committed assets match byte-for-byte
    python -B scripts/generate_icons.py --preview <out.png>  # emit visual inspection strip
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import math
from pathlib import Path
import re
import struct
import sys
import zlib

sys.dont_write_bytecode = True

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ASSETS_DIR = REPO_ROOT / "packaging" / "assets"

CANVAS_SIZE = 1024
SUPERSAMPLE = 2
GRID_SIZE = CANVAS_SIZE * SUPERSAMPLE  # 2048x2048 subpixel grid

ICO_SIZES: tuple[int, ...] = (16, 24, 32, 48, 64, 128, 256)
PNG_SIZE = 256

# Brand palette (RGBA tuples)
COLOR_TRANSPARENT = (0, 0, 0, 0)
COLOR_BG = (0x3C, 0x40, 0x43, 0xFF)  # #3C4043 flat dark gray
COLOR_FG = (0xFF, 0xFF, 0xFF, 0xFF)  # #FFFFFF pure white
COLOR_DEV_PILL = (0xF3, 0xA1, 0x15, 0xFF)  # #F3A115 amber badge
COLOR_DEV_TEXT = (0x20, 0x21, 0x24, 0xFF)  # #202124 dark badge glyph

PALETTE: tuple[tuple[int, int, int, int], ...] = (
    COLOR_TRANSPARENT,
    COLOR_BG,
    COLOR_FG,
    COLOR_DEV_PILL,
    COLOR_DEV_TEXT,
)

# Exact background & DEV badge geometry on the 1024x1024 grid
BG_RECT = (48.0, 48.0, 928.0, 928.0, 200.0)  # x, y, w, h, rx
DEV_PILL_RECT = (560.0, 800.0, 400.0, 160.0, 52.0)  # x, y, w, h, rx
DEV_GLYPH_PATH = (
    "M636 839H670A40 40 0 0 1 710 879V885A40 40 0 0 1 670 925H636Z"
    "M654 857V907H670A22 22 0 0 0 692 885V879A22 22 0 0 0 670 857Z"
    "M726 839H782V857H744V873H776V891H744V907H782V925H726Z"
    "M796 839H815L840 903L865 839H884L850 925H830Z"
)

# Geometric "W" parameters on the 1024x1024 grid:
# - Cap height: y = 250..780 (530 units tall, 20-unit clearance above DEV pill at y=800)
# - Horizontal stroke width: 110 units; terminal corner radius: 28 units
# - Centered strictly on x = 512
W_TOP_Y = 250.0
W_BOTTOM_Y = 780.0
W_PEAK_Y = 380.0
W_STROKE_WIDTH = 110.0
W_TERMINAL_RADIUS = 28.0
W_TOP_OUTER_LEFT = 196.0
W_BOTTOM_OUTER_LEFT = 296.0

_SVG_TOKEN_RE = re.compile(r"[MmHhVvLlAaZz]|[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?")


def _line_intersection(
    p1: tuple[float, float],
    p2: tuple[float, float],
    p3: tuple[float, float],
    p4: tuple[float, float],
) -> tuple[float, float]:
    """Return the intersection point of lines (p1-p2) and (p3-p4)."""
    x1, y1 = p1
    x2, y2 = p2
    x3, y3 = p3
    x4, y4 = p4
    denom = (x1 - x2) * (y3 - y4) - (y1 - y2) * (x3 - x4)
    if abs(denom) < 1e-9:
        raise ValueError("Parallel lines have no intersection")
    det1 = x1 * y2 - y1 * x2
    det2 = x3 * y4 - y3 * x4
    ix = (det1 * (x3 - x4) - (x1 - x2) * det2) / denom
    iy = (det1 * (y3 - y4) - (y1 - y2) * det2) / denom
    return ix, iy


def _fmt_coord(value: float) -> str:
    rounded = round(value, 2)
    if abs(rounded - round(rounded)) < 1e-6:
        return str(int(round(rounded)))
    text = f"{rounded:.2f}".rstrip("0").rstrip(".")
    return "0" if text == "-0" else text


def build_w_letter_path() -> str:
    """Construct the symmetric geometric 'W' SVG path with exact r=28 outer terminal fillets."""
    cx = CANVAS_SIZE / 2.0  # 512.0
    sw = W_STROKE_WIDTH
    r = W_TERMINAL_RADIUS

    # Left half outer & inner edge endpoints (mirrored symmetrically across x = 512)
    tl_out = (W_TOP_OUTER_LEFT, W_TOP_Y)  # (196, 250)
    tl_in = (W_TOP_OUTER_LEFT + sw, W_TOP_Y)  # (306, 250)
    bl_out = (W_BOTTOM_OUTER_LEFT, W_BOTTOM_Y)  # (296, 780)
    bl_in = (W_BOTTOM_OUTER_LEFT + sw, W_BOTTOM_Y)  # (406, 780)
    peak_l = (cx - sw / 2.0, W_PEAK_Y)  # (457, 380)
    peak_r = (cx + sw / 2.0, W_PEAK_Y)  # (567, 380)

    # Inner left trough: intersection of left-outer stroke's inner edge and inner-left rising edge
    trough_l = _line_intersection(tl_in, bl_in, peak_l, bl_out)
    # Center crotch: intersection of inner-left lower edge with vertical axis x = 512
    crotch_c = _line_intersection(peak_r, bl_in, (cx, 0.0), (cx, float(CANVAS_SIZE)))

    # Mirror right half strictly around x = 512
    def _mirror(pt: tuple[float, float]) -> tuple[float, float]:
        return (2.0 * cx - pt[0], pt[1])

    tr_in = _mirror(tl_in)
    tr_out = _mirror(tl_out)
    br_in = _mirror(bl_in)
    br_out = _mirror(bl_out)
    trough_r = _mirror(trough_l)

    # Clockwise polygon vertices with per-vertex corner radius (outer terminals r=28, inner valleys sharp)
    vertices: list[tuple[tuple[float, float], float]] = [
        (tl_out, r),
        (tl_in, r),
        (trough_l, 0.0),
        (peak_l, r),
        (peak_r, r),
        (trough_r, 0.0),
        (tr_in, r),
        (tr_out, r),
        (br_out, r),
        (br_in, r),
        (crotch_c, 0.0),
        (bl_in, r),
        (bl_out, r),
    ]

    count = len(vertices)
    segments: list[tuple[tuple[float, float], tuple[float, float] | None, float, int]] = []
    for idx in range(count):
        prev_pt = vertices[(idx - 1) % count][0]
        curr_pt, radius = vertices[idx]
        next_pt = vertices[(idx + 1) % count][0]
        if radius <= 0.0:
            segments.append((curr_pt, None, 0.0, 0))
            continue

        v1x, v1y = prev_pt[0] - curr_pt[0], prev_pt[1] - curr_pt[1]
        v2x, v2y = next_pt[0] - curr_pt[0], next_pt[1] - curr_pt[1]
        len1 = math.hypot(v1x, v1y)
        len2 = math.hypot(v2x, v2y)
        u1x, u1y = v1x / len1, v1y / len1
        u2x, u2y = v2x / len2, v2y / len2

        dot = max(-1.0, min(1.0, u1x * u2x + u1y * u2y))
        theta = math.acos(dot)
        dist = radius / math.tan(theta / 2.0)
        t1 = (curr_pt[0] + u1x * dist, curr_pt[1] + u1y * dist)
        t2 = (curr_pt[0] + u2x * dist, curr_pt[1] + u2y * dist)

        # In SVG screen coordinates (y-down), cross((T1 - prev), (next - T2)) > 0 means clockwise -> sweep=1
        cross = (-u1x) * u2y - (-u1y) * u2x
        sweep = 1 if cross > 0.0 else 0
        segments.append((t1, t2, radius, sweep))

    parts: list[str] = []
    first_t1 = segments[0][0]
    parts.append(f"M{_fmt_coord(first_t1[0])} {_fmt_coord(first_t1[1])}")
    for idx, (t1, t2, radius, sweep) in enumerate(segments):
        if idx > 0:
            parts.append(f"L{_fmt_coord(t1[0])} {_fmt_coord(t1[1])}")
        if t2 is not None and radius > 0.0:
            rs = _fmt_coord(radius)
            parts.append(f"A{rs} {rs} 0 0 {sweep} {_fmt_coord(t2[0])} {_fmt_coord(t2[1])}")
    parts.append("Z")
    return "".join(parts)


W_LETTER_PATH = build_w_letter_path()


def build_svg(*, dev: bool) -> str:
    """Return canonical UTF-8 SVG document for the release or dev channel icon."""
    bx, by, bw, bh, brx = BG_RECT
    lines = [
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1024 1024">',
        (
            f'  <rect x="{_fmt_coord(bx)}" y="{_fmt_coord(by)}" '
            f'width="{_fmt_coord(bw)}" height="{_fmt_coord(bh)}" '
            f'rx="{_fmt_coord(brx)}" fill="#3C4043"/>'
        ),
        f'  <path d="{W_LETTER_PATH}" fill="#FFFFFF"/>',
    ]
    if dev:
        px, py, pw, ph, prx = DEV_PILL_RECT
        lines.append(
            f'  <rect x="{_fmt_coord(px)}" y="{_fmt_coord(py)}" '
            f'width="{_fmt_coord(pw)}" height="{_fmt_coord(ph)}" '
            f'rx="{_fmt_coord(prx)}" fill="#F3A115"/>'
        )
        lines.append(f'  <path d="{DEV_GLYPH_PATH}" fill="#202124" fill-rule="evenodd"/>')
    lines.append("</svg>")
    return "\n".join(lines) + "\n"


def _arc_to_points(
    x1: float,
    y1: float,
    rx: float,
    ry: float,
    rotation_deg: float,
    large_arc: int,
    sweep: int,
    x2: float,
    y2: float,
    *,
    steps_per_radian: float = 48.0,
) -> list[tuple[float, float]]:
    """Sample an SVG elliptical arc (per W3C SVG 1.1 F.6.5) into fine polyline points."""
    if abs(x1 - x2) < 1e-9 and abs(y1 - y2) < 1e-9:
        return []
    rx = abs(rx)
    ry = abs(ry)
    if rx < 1e-9 or ry < 1e-9:
        return [(x2, y2)]

    phi = math.radians(rotation_deg % 360.0)
    cos_phi = math.cos(phi)
    sin_phi = math.sin(phi)

    dx2 = (x1 - x2) / 2.0
    dy2 = (y1 - y2) / 2.0
    x1p = cos_phi * dx2 + sin_phi * dy2
    y1p = -sin_phi * dx2 + cos_phi * dy2

    lam = (x1p * x1p) / (rx * rx) + (y1p * y1p) / (ry * ry)
    if lam > 1.0:
        scale = math.sqrt(lam)
        rx *= scale
        ry *= scale

    num = max(0.0, rx * rx * ry * ry - rx * rx * y1p * y1p - ry * ry * x1p * x1p)
    den = rx * rx * y1p * y1p + ry * ry * x1p * x1p
    coef = math.sqrt(num / den) if den > 1e-12 else 0.0
    if large_arc == sweep:
        coef = -coef

    cxp = coef * (rx * y1p / ry)
    cyp = coef * (-ry * x1p / rx)

    cx = cos_phi * cxp - sin_phi * cyp + (x1 + x2) / 2.0
    cy = sin_phi * cxp + cos_phi * cyp + (y1 + y2) / 2.0

    def _vec_angle(ux: float, uy: float, vx: float, vy: float) -> float:
        dot = ux * vx + uy * vy
        mag = math.hypot(ux, uy) * math.hypot(vx, vy)
        ang = math.acos(max(-1.0, min(1.0, dot / mag))) if mag > 1e-12 else 0.0
        if ux * vy - uy * vx < 0.0:
            ang = -ang
        return ang

    ux, uy = (x1p - cxp) / rx, (y1p - cyp) / ry
    vx, vy = (-x1p - cxp) / rx, (-y1p - cyp) / ry
    theta1 = _vec_angle(1.0, 0.0, ux, uy)
    dtheta = _vec_angle(ux, uy, vx, vy)
    if sweep == 0 and dtheta > 0.0:
        dtheta -= 2.0 * math.pi
    elif sweep == 1 and dtheta < 0.0:
        dtheta += 2.0 * math.pi

    steps = max(8, int(math.ceil(abs(dtheta) * steps_per_radian)))
    points: list[tuple[float, float]] = []
    for i in range(1, steps + 1):
        t = theta1 + dtheta * (i / steps)
        cos_t = math.cos(t)
        sin_t = math.sin(t)
        px = cos_phi * rx * cos_t - sin_phi * ry * sin_t + cx
        py = sin_phi * rx * cos_t + cos_phi * ry * sin_t + cy
        points.append((px, py))
    return points


def _parse_svg_path_subpaths(path_d: str) -> list[list[tuple[float, float]]]:
    """Parse an SVG path string (`M/H/V/L/A/Z`) into closed polyline subpaths."""
    tokens = _SVG_TOKEN_RE.findall(path_d)
    subpaths: list[list[tuple[float, float]]] = []
    current: list[tuple[float, float]] = []
    cx = cy = sx = sy = 0.0
    cmd = ""
    idx = 0
    total = len(tokens)

    while idx < total:
        tok = tokens[idx]
        if tok.isalpha():
            cmd = tok
            idx += 1
            if cmd in {"Z", "z"}:
                if current:
                    if current[-1] != (sx, sy):
                        current.append((sx, sy))
                    subpaths.append(current)
                    current = []
                cx, cy = sx, sy
            continue

        if cmd in {"M", "m"}:
            nx = float(tokens[idx])
            ny = float(tokens[idx + 1])
            idx += 2
            if cmd == "m":
                nx += cx
                ny += cy
            if current:
                subpaths.append(current)
            current = [(nx, ny)]
            cx, cy = sx, sy = nx, ny
            cmd = "L" if cmd == "M" else "l"
        elif cmd in {"L", "l"}:
            nx = float(tokens[idx])
            ny = float(tokens[idx + 1])
            idx += 2
            if cmd == "l":
                nx += cx
                ny += cy
            current.append((nx, ny))
            cx, cy = nx, ny
        elif cmd in {"H", "h"}:
            nx = float(tokens[idx])
            idx += 1
            if cmd == "h":
                nx += cx
            current.append((nx, cy))
            cx = nx
        elif cmd in {"V", "v"}:
            ny = float(tokens[idx])
            idx += 1
            if cmd == "v":
                ny += cy
            current.append((cx, ny))
            cy = ny
        elif cmd in {"A", "a"}:
            rx = float(tokens[idx])
            ry = float(tokens[idx + 1])
            rot = float(tokens[idx + 2])
            large_arc = int(float(tokens[idx + 3]))
            sweep = int(float(tokens[idx + 4]))
            nx = float(tokens[idx + 5])
            ny = float(tokens[idx + 6])
            idx += 7
            if cmd == "a":
                nx += cx
                ny += cy
            current.extend(_arc_to_points(cx, cy, rx, ry, rot, large_arc, sweep, nx, ny))
            cx, cy = nx, ny
        else:
            raise ValueError(f"Unsupported SVG path command {cmd!r}")

    if current:
        subpaths.append(current)
    return subpaths


def _overlay_span(
    spans: list[tuple[int, int, int]],
    start: int,
    end: int,
    color_idx: int,
) -> list[tuple[int, int, int]]:
    """Paint opaque interval `[start, end)` with `color_idx` over sorted non-overlapping spans."""
    if start >= end:
        return spans
    out: list[tuple[int, int, int]] = []
    inserted = False
    for s0, s1, c in spans:
        if s1 <= start:
            out.append((s0, s1, c))
        elif s0 >= end:
            if not inserted:
                out.append((start, end, color_idx))
                inserted = True
            out.append((s0, s1, c))
        else:
            if s0 < start:
                out.append((s0, start, c))
            if not inserted:
                out.append((start, end, color_idx))
                inserted = True
            if s1 > end:
                out.append((end, s1, c))
    if not inserted:
        out.append((start, end, color_idx))

    # Coalesce adjacent spans sharing the same color index
    merged: list[tuple[int, int, int]] = []
    for seg in out:
        if merged and merged[-1][1] == seg[0] and merged[-1][2] == seg[2]:
            merged[-1] = (merged[-1][0], seg[1], seg[2])
        else:
            merged.append(seg)
    return merged


def _paint_rounded_rect(
    row_spans: list[list[tuple[int, int, int]]],
    rect: tuple[float, float, float, float, float],
    color_idx: int,
) -> None:
    """Rasterize an axis-aligned rounded rectangle onto the 2048x2048 scanline span table."""
    x, y, w, h, rx = rect
    x0_g = x * SUPERSAMPLE
    y0_g = y * SUPERSAMPLE
    x1_g = (x + w) * SUPERSAMPLE
    y1_g = (y + h) * SUPERSAMPLE
    r_g = min(rx * SUPERSAMPLE, (x1_g - x0_g) / 2.0, (y1_g - y0_g) / 2.0)

    row_start = max(0, int(math.floor(y0_g)))
    row_end = min(GRID_SIZE, int(math.ceil(y1_g)))

    top_cy = y0_g + r_g
    bot_cy = y1_g - r_g
    r_sq = r_g * r_g

    for row in range(row_start, row_end):
        sy = row + 0.5
        if sy < y0_g or sy > y1_g:
            continue
        if sy < top_cy:
            dy = top_cy - sy
            inset = r_g - math.sqrt(max(0.0, r_sq - dy * dy))
        elif sy > bot_cy:
            dy = sy - bot_cy
            inset = r_g - math.sqrt(max(0.0, r_sq - dy * dy))
        else:
            inset = 0.0

        left = x0_g + inset
        right = x1_g - inset
        # Sample centers are at `col + 0.5`; pixel col is inside iff `left <= col + 0.5 < right`
        c0 = max(0, int(math.ceil(left - 0.5)))
        c1 = min(GRID_SIZE, int(math.ceil(right - 0.5)))
        if c0 < c1:
            row_spans[row] = _overlay_span(row_spans[row], c0, c1, color_idx)


def _paint_svg_path_evenodd(
    row_spans: list[list[tuple[int, int, int]]],
    path_d: str,
    color_idx: int,
) -> None:
    """Rasterize an SVG path using exact scanline even-odd winding on the 2048x2048 grid."""
    subpaths = _parse_svg_path_subpaths(path_d)
    # Collect non-horizontal edges in grid coordinates: (y_min, y_max, x_at_ymin, dx_per_dy)
    edges: list[tuple[float, float, float, float]] = []
    min_y_all = float(GRID_SIZE)
    max_y_all = 0.0

    for poly in subpaths:
        if len(poly) < 2:
            continue
        for i in range(len(poly) - 1):
            x1, y1 = poly[i][0] * SUPERSAMPLE, poly[i][1] * SUPERSAMPLE
            x2, y2 = poly[i + 1][0] * SUPERSAMPLE, poly[i + 1][1] * SUPERSAMPLE
            if abs(y1 - y2) < 1e-9:
                continue
            if y1 > y2:
                x1, y1, x2, y2 = x2, y2, x1, y1
            slope = (x2 - x1) / (y2 - y1)
            edges.append((y1, y2, x1, slope))
            if y1 < min_y_all:
                min_y_all = y1
            if y2 > max_y_all:
                max_y_all = y2

    if not edges:
        return

    row_start = max(0, int(math.floor(min_y_all)))
    row_end = min(GRID_SIZE, int(math.ceil(max_y_all)))

    for row in range(row_start, row_end):
        sy = row + 0.5
        xs: list[float] = []
        for y_min, y_max, x_start, slope in edges:
            if y_min <= sy < y_max:
                xs.append(x_start + (sy - y_min) * slope)
        if len(xs) < 2:
            continue
        xs.sort()
        spans = row_spans[row]
        for pair_idx in range(0, len(xs) - 1, 2):
            c0 = max(0, int(math.ceil(xs[pair_idx] - 0.5)))
            c1 = min(GRID_SIZE, int(math.ceil(xs[pair_idx + 1] - 0.5)))
            if c0 < c1:
                spans = _overlay_span(spans, c0, c1, color_idx)
        row_spans[row] = spans


def render_supersampled_spans(*, dev: bool) -> list[list[tuple[int, int, int]]]:
    """Render the icon onto the 2048x2048 supersampled span grid."""
    row_spans: list[list[tuple[int, int, int]]] = [[] for _ in range(GRID_SIZE)]
    _paint_rounded_rect(row_spans, BG_RECT, 1)
    _paint_svg_path_evenodd(row_spans, W_LETTER_PATH, 2)
    if dev:
        _paint_rounded_rect(row_spans, DEV_PILL_RECT, 3)
        _paint_svg_path_evenodd(row_spans, DEV_GLYPH_PATH, 4)
    return row_spans


def downsample_spans_rgba(
    row_spans: Sequence[Sequence[tuple[int, int, int]]],
    target_size: int,
) -> bytes:
    """Downsample 2048x2048 supersampled spans to `target_size x target_size` RGBA bytes.

    Uses exact alpha-weighted box averaging (`rgb = round(sum(c*a)/sum(a))`,
    `alpha = round(sum(a)/count)`), with exact fractional overlap weights for
    non-power-of-two icon dimensions such as 24x24 and 48x48.
    """
    scale = GRID_SIZE / float(target_size)
    out = bytearray(target_size * target_size * 4)

    # Precompute destination pixel horizontal bounds [x_start, x_end] in grid coords
    col_bounds = [(col * scale, (col + 1) * scale) for col in range(target_size)]

    for dst_y in range(target_size):
        gy_start = dst_y * scale
        gy_end = (dst_y + 1) * scale
        r_start = max(0, int(math.floor(gy_start)))
        r_end = min(GRID_SIZE, int(math.ceil(gy_end)))

        # Per-column premultiplied accumulators: r_a, g_a, b_a, alpha_sum
        acc_r = [0.0] * target_size
        acc_g = [0.0] * target_size
        acc_b = [0.0] * target_size
        acc_a = [0.0] * target_size
        row_area = scale * scale

        for gy in range(r_start, r_end):
            wy = min(gy + 1.0, gy_end) - max(float(gy), gy_start)
            if wy <= 0.0:
                continue
            spans = row_spans[gy]
            if not spans:
                continue
            for sx0, sx1, color_idx in spans:
                r_c, g_c, b_c, a_c = PALETTE[color_idx]
                if a_c == 0:
                    continue
                dst_x0 = max(0, int(math.floor(sx0 / scale)))
                dst_x1 = min(target_size, int(math.ceil(sx1 / scale)))
                ra_c = r_c * a_c
                ga_c = g_c * a_c
                ba_c = b_c * a_c
                for dst_x in range(dst_x0, dst_x1):
                    gx_start, gx_end = col_bounds[dst_x]
                    wx = min(float(sx1), gx_end) - max(float(sx0), gx_start)
                    if wx <= 0.0:
                        continue
                    w = wx * wy
                    acc_r[dst_x] += ra_c * w
                    acc_g[dst_x] += ga_c * w
                    acc_b[dst_x] += ba_c * w
                    acc_a[dst_x] += a_c * w

        row_offset = dst_y * target_size * 4
        for dst_x in range(target_size):
            a_sum = acc_a[dst_x]
            if a_sum <= 1e-9:
                continue
            alpha = min(255, max(0, int(round(a_sum / row_area))))
            if alpha == 0:
                continue
            red = min(255, max(0, int(round(acc_r[dst_x] / a_sum))))
            green = min(255, max(0, int(round(acc_g[dst_x] / a_sum))))
            blue = min(255, max(0, int(round(acc_b[dst_x] / a_sum))))
            pos = row_offset + dst_x * 4
            out[pos] = red
            out[pos + 1] = green
            out[pos + 2] = blue
            out[pos + 3] = alpha

    return bytes(out)


def _png_chunk(chunk_type: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(chunk_type)
    crc = zlib.crc32(payload, crc) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + chunk_type + payload + struct.pack(">I", crc)


def encode_rgba_png(width: int, height: int, rgba: bytes) -> bytes:
    """Encode 32bpp RGBA pixel buffer into a deterministic PNG byte stream."""
    expected = width * height * 4
    if len(rgba) != expected:
        raise ValueError(f"RGBA buffer length mismatch: expected {expected}, got {len(rgba)}")
    stride = width * 4
    raw = bytearray()
    for y in range(height):
        raw.append(0)  # filter type 0 (None)
        row_start = y * stride
        raw.extend(rgba[row_start : row_start + stride])
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    compressed = zlib.compress(bytes(raw), level=9)
    return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", compressed) + _png_chunk(b"IEND", b"")


def encode_ico_from_png_frames(frames: Sequence[tuple[int, bytes]]) -> bytes:
    """Pack PNG-encoded RGBA frames into a standard Windows `.ico` container."""
    count = len(frames)
    if count == 0:
        raise ValueError("ICO requires at least one frame")
    header = struct.pack("<HHH", 0, 1, count)
    offset = 6 + 16 * count
    entries = bytearray()
    payloads = bytearray()
    for size, png_bytes in frames:
        dim_byte = 0 if size >= 256 else size
        entries.extend(
            struct.pack(
                "<BBBBHHII",
                dim_byte,
                dim_byte,
                0,  # color palette count
                0,  # reserved
                1,  # color planes
                32,  # bits per pixel
                len(png_bytes),
                offset,
            )
        )
        payloads.extend(png_bytes)
        offset += len(png_bytes)
    return header + bytes(entries) + bytes(payloads)


def build_channel_assets(*, dev: bool) -> dict[str, bytes]:
    """Build deterministic SVG, PNG, and multi-resolution ICO bytes for one channel."""
    stem = "icon-dev" if dev else "icon"
    svg_bytes = build_svg(dev=dev).encode("utf-8")
    spans = render_supersampled_spans(dev=dev)
    frames: list[tuple[int, bytes]] = []
    png_256 = b""
    for size in ICO_SIZES:
        rgba = downsample_spans_rgba(spans, size)
        png_bytes = encode_rgba_png(size, size, rgba)
        frames.append((size, png_bytes))
        if size == PNG_SIZE:
            png_256 = png_bytes
    ico_bytes = encode_ico_from_png_frames(frames)
    return {
        f"{stem}.svg": svg_bytes,
        f"{stem}.png": png_256,
        f"{stem}.ico": ico_bytes,
    }


def generate_all_assets() -> dict[str, bytes]:
    """Generate all committed release and dev channel icon assets."""
    assets: dict[str, bytes] = {}
    assets.update(build_channel_assets(dev=False))
    assets.update(build_channel_assets(dev=True))
    return assets


def render_preview_strip_png() -> bytes:
    """Render a side-by-side visual inspection sheet (256/64/32/24/16 px on light & dark bands)."""
    preview_sizes = (256, 64, 32, 24, 16)
    pad = 24
    col_widths = [s + pad for s in preview_sizes]
    width = pad + sum(col_widths)
    row_h = 256 + pad * 2
    height = row_h * 4  # release-light, dev-light, release-dark, dev-dark
    buf = bytearray(width * height * 4)

    def _fill_rect(x0: int, y0: int, rw: int, rh: int, rgba: tuple[int, int, int, int]) -> None:
        r, g, b, a = rgba
        for yy in range(y0, y0 + rh):
            base = yy * width * 4
            for xx in range(x0, x0 + rw):
                p = base + xx * 4
                buf[p] = r
                buf[p + 1] = g
                buf[p + 2] = b
                buf[p + 3] = a

    def _blit_alpha(dst_x: int, dst_y: int, size: int, src_rgba: bytes) -> None:
        for yy in range(size):
            d_row = (dst_y + yy) * width * 4
            s_row = yy * size * 4
            for xx in range(size):
                sp = s_row + xx * 4
                sa = src_rgba[sp + 3]
                if sa == 0:
                    continue
                dp = d_row + (dst_x + xx) * 4
                inv = 255 - sa
                buf[dp] = (src_rgba[sp] * sa + buf[dp] * inv + 127) // 255
                buf[dp + 1] = (src_rgba[sp + 1] * sa + buf[dp + 1] * inv + 127) // 255
                buf[dp + 2] = (src_rgba[sp + 2] * sa + buf[dp + 2] * inv + 127) // 255
                buf[dp + 3] = 255

    rel_spans = render_supersampled_spans(dev=False)
    dev_spans = render_supersampled_spans(dev=True)
    rows_spec = (
        (rel_spans, (244, 246, 248, 255)),
        (dev_spans, (244, 246, 248, 255)),
        (rel_spans, (24, 26, 29, 255)),
        (dev_spans, (24, 26, 29, 255)),
    )
    for row_idx, (spans, bg) in enumerate(rows_spec):
        y_top = row_idx * row_h
        _fill_rect(0, y_top, width, row_h, bg)
        cur_x = pad
        for size in preview_sizes:
            rgba = downsample_spans_rgba(spans, size)
            y_pos = y_top + (row_h - size) // 2
            _blit_alpha(cur_x, y_pos, size, rgba)
            cur_x += size + pad

    return encode_rgba_png(width, height, bytes(buf))


def write_or_check_assets(assets_dir: Path, *, check_only: bool) -> tuple[bool, list[str]]:
    """Write assets to `assets_dir` or verify existing files match deterministic output."""
    expected = generate_all_assets()
    mismatches: list[str] = []
    if check_only:
        for name, data in sorted(expected.items()):
            path = assets_dir / name
            if not path.is_file():
                mismatches.append(f"missing {name}")
            elif path.read_bytes() != data:
                mismatches.append(f"outdated {name}")
        return (len(mismatches) == 0), mismatches

    assets_dir.mkdir(parents=True, exist_ok=True)
    for name, data in sorted(expected.items()):
        path = assets_dir / name
        path.write_bytes(data)
    return True, []


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_ASSETS_DIR,
        help="Target directory for generated icons (default: packaging/assets).",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify committed icons match deterministic output without writing.",
    )
    parser.add_argument(
        "--preview",
        type=Path,
        default=None,
        help="Optional output path for a visual preview strip PNG.",
    )
    args = parser.parse_args(argv)

    ok, mismatches = write_or_check_assets(args.out_dir, check_only=args.check)
    if args.preview is not None:
        args.preview.parent.mkdir(parents=True, exist_ok=True)
        args.preview.write_bytes(render_preview_strip_png())

    if not ok:
        print(
            "generate_icons: mismatch detected ("
            + ", ".join(mismatches)
            + "); run `python -B scripts/generate_icons.py`",
            file=sys.stderr,
        )
        return 1

    action = "verified" if args.check else "generated"
    print(f"generate_icons: {action} 6 channel icon asset(s) in {args.out_dir.as_posix()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
