"""High-DPI tinted monochrome SVG icon engine (`TintedSvgIconEngine`) for Wield.

Provides built-in clean geometric SVG 1.1 vector icons (MIT/ISC compatible, zero SVG 2
`<symbol>`/`<use>` constructs that Qt 6.12 `QSvgRenderer` drops silently) cached by
`(name, px, color, dpr)` for crisp rendering at 100% / 125% / 150% / 175% / 200% scaling.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import math
from types import MappingProxyType

from PySide6.QtCore import QByteArray, QRect, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QIcon, QIconEngine, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

ColorResolver = Callable[[QIcon.Mode, QIcon.State], str]
IconCacheKey = tuple[str, int, str, float]

DEFAULT_ICON_CACHE_MAX_SIZE = 512

# Clean geometric SVG 1.1 vector bodies on a 24x24 grid (stroke="currentColor").
_RAW_ICON_PATHS: dict[str, str] = {
    "subtitle_studio": (
        '<rect x="2.5" y="4.5" width="19" height="15" rx="2.5" />'
        '<line x1="6.5" y1="12.5" x2="11.5" y2="12.5" />'
        '<line x1="14" y1="12.5" x2="17.5" y2="12.5" />'
        '<line x1="6.5" y1="16" x2="14.5" y2="16" />'
    ),
    "glossary_hub": (
        '<path d="M4.5 4.5h11.5a2 2 0 0 1 2 2v13a1.5 1.5 0 0 0-1.5-1.5H4.5Z" />'
        '<path d="M4.5 4.5v15a2 2 0 0 0 2 2h12.5" />'
        '<line x1="8" y1="8.5" x2="14.5" y2="8.5" />'
        '<line x1="8" y1="12" x2="13" y2="12" />'
    ),
    "model_hub": (
        '<path d="M12 2.8 4.2 7.2v9.6L12 21.2l7.8-4.4V7.2Z" />'
        '<polyline points="4.4 7.4 12 11.8 19.6 7.4" />'
        '<line x1="12" y1="11.8" x2="12" y2="21.1" />'
    ),
    "settings_center": (
        '<circle cx="12" cy="12" r="3.2" />'
        '<path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06'
        "a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09"
        "a1.65 1.65 0 0 0-1-1.51 1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06"
        "a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09"
        "a1.65 1.65 0 0 0 1.51-1 1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06"
        "a1.65 1.65 0 0 0 1.82.33h.08a1.65 1.65 0 0 0 .92-1.51V3a2 2 0 1 1 4 0v.09"
        "a1.65 1.65 0 0 0 .92 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06"
        "a1.65 1.65 0 0 0-.33 1.82v.08a1.65 1.65 0 0 0 1.51.92H21a2 2 0 1 1 0 4h-.09"
        'a1.65 1.65 0 0 0-1.51 1Z" />'
    ),
    "sidebar_left": ('<rect x="3" y="3.5" width="18" height="17" rx="2.5" /><line x1="9" y1="3.5" x2="9" y2="20.5" />'),
    "sidebar_right": (
        '<rect x="3" y="3.5" width="18" height="17" rx="2.5" /><line x1="15" y1="3.5" x2="15" y2="20.5" />'
    ),
    "bottom_panel": ('<rect x="3" y="3.5" width="18" height="17" rx="2.5" /><line x1="3" y1="15" x2="21" y2="15" />'),
    "lock": ('<rect x="4.5" y="11" width="15" height="9.5" rx="2" /><path d="M7.5 11V7.5a4.5 4.5 0 0 1 9 0V11" />'),
    "unlock": ('<rect x="4.5" y="11" width="15" height="9.5" rx="2" /><path d="M7.5 11V7.5a4.5 4.5 0 0 1 8.5-2.1" />'),
    "play": '<polygon points="7 4.5 19.5 12 7 19.5 7 4.5" />',
    "pause": (
        '<rect x="6" y="4.5" width="4" height="15" rx="1" /><rect x="14" y="4.5" width="4" height="15" rx="1" />'
    ),
    "search": '<circle cx="11" cy="11" r="6.8" /><line x1="20.5" y1="20.5" x2="16" y2="16" />',
    "folder": ('<path d="M3 6.5a2 2 0 0 1 2-2h4.2l2 2.4H19a2 2 0 0 1 2 2v8.6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2Z" />'),
    "folder_plus": (
        '<path d="M3 6.5a2 2 0 0 1 2-2h4.2l2 2.4H19a2 2 0 0 1 2 2v8.6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2Z" />'
        '<line x1="12" y1="10.5" x2="12" y2="16.5" />'
        '<line x1="9" y1="13.5" x2="15" y2="13.5" />'
    ),
    "folder_tree": (
        '<line x1="3.5" y1="4.5" x2="12" y2="4.5" />'
        '<path d="M5 4.5v12a2 2 0 0 0 2 2h3.5" />'
        '<line x1="5" y1="10.5" x2="10.5" y2="10.5" />'
        '<rect x="10.5" y="7.75" width="9.5" height="5.5" rx="1.5" />'
        '<rect x="10.5" y="15.75" width="9.5" height="5.5" rx="1.5" />'
    ),
    "list_flat": (
        '<line x1="8.5" y1="6.5" x2="20" y2="6.5" />'
        '<line x1="8.5" y1="12" x2="20" y2="12" />'
        '<line x1="8.5" y1="17.5" x2="20" y2="17.5" />'
        '<circle cx="4.8" cy="6.5" r="1.1" fill="currentColor" stroke="none" />'
        '<circle cx="4.8" cy="12" r="1.1" fill="currentColor" stroke="none" />'
        '<circle cx="4.8" cy="17.5" r="1.1" fill="currentColor" stroke="none" />'
    ),
    "chevron_right": '<polyline points="9 6 15 12 9 18" />',
    "chevron_down": '<polyline points="6 9 12 15 18 9" />',
    "chevron_up": '<polyline points="6 15 12 9 18 15" />',
    "sliders": (
        '<line x1="4" y1="7" x2="20" y2="7" />'
        '<line x1="4" y1="12" x2="20" y2="12" />'
        '<line x1="4" y1="17" x2="20" y2="17" />'
        '<circle cx="9" cy="7" r="2" fill="currentColor" stroke="none" />'
        '<circle cx="15" cy="12" r="2" fill="currentColor" stroke="none" />'
        '<circle cx="10" cy="17" r="2" fill="currentColor" stroke="none" />'
    ),
    "task_queue": (
        '<rect x="3.5" y="4.5" width="4" height="4" rx="1" />'
        '<line x1="10" y1="6.5" x2="20.5" y2="6.5" />'
        '<rect x="3.5" y="10" width="4" height="4" rx="1" />'
        '<line x1="10" y1="12" x2="20.5" y2="12" />'
        '<rect x="3.5" y="15.5" width="4" height="4" rx="1" />'
        '<line x1="10" y1="17.5" x2="20.5" y2="17.5" />'
    ),
    "database": (
        '<ellipse cx="12" cy="6" rx="7.5" ry="2.8" />'
        '<path d="M4.5 6v6c0 1.55 3.36 2.8 7.5 2.8s7.5-1.25 7.5-2.8V6" />'
        '<path d="M4.5 12v6c0 1.55 3.36 2.8 7.5 2.8s7.5-1.25 7.5-2.8v-6" />'
    ),
    "download": (
        '<path d="M12 3.5v11.5" />'
        '<polyline points="7.5 11 12 15.5 16.5 11" />'
        '<path d="M4 17.5v1.5a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-1.5" />'
    ),
    "trash": (
        '<polyline points="3.5 6 5.5 6 20.5 6" />'
        '<path d="M18.5 6v13a2 2 0 0 1-2 2h-9a2 2 0 0 1-2-2V6" />'
        '<path d="M8.5 6V4.5a1.5 1.5 0 0 1 1.5-1.5h4a1.5 1.5 0 0 1 1.5 1.5V6" />'
        '<line x1="10" y1="10.5" x2="10" y2="16.5" />'
        '<line x1="14" y1="10.5" x2="14" y2="16.5" />'
    ),
    "minimize": '<line x1="5.5" y1="12" x2="18.5" y2="12" />',
    "maximize": '<rect x="5.5" y="5.5" width="13" height="13" rx="1.5" />',
    "restore": (
        '<rect x="5" y="8" width="10.5" height="10.5" rx="1.5" />'
        '<path d="M8.5 8V6.5A1.5 1.5 0 0 1 10 5h7.5A1.5 1.5 0 0 1 19 6.5V14a1.5 1.5 0 0 1-1.5 1.5H16" />'
    ),
    "close": '<line x1="6" y1="6" x2="18" y2="18" /><line x1="18" y1="6" x2="6" y2="18" />',
    "vram": (
        '<rect x="6" y="6" width="12" height="12" rx="2" />'
        '<rect x="9.5" y="9.5" width="5" height="5" rx="0.5" />'
        '<line x1="9" y1="2.5" x2="9" y2="6" />'
        '<line x1="15" y1="2.5" x2="15" y2="6" />'
        '<line x1="9" y1="18" x2="9" y2="21.5" />'
        '<line x1="15" y1="18" x2="15" y2="21.5" />'
        '<line x1="2.5" y1="9" x2="6" y2="9" />'
        '<line x1="2.5" y1="15" x2="6" y2="15" />'
        '<line x1="18" y1="9" x2="21.5" y2="9" />'
        '<line x1="18" y1="15" x2="21.5" y2="15" />'
    ),
    "refresh": (
        '<path d="M20 11a8 8 0 0 0-14.3-4.9L4 8" />'
        '<polyline points="4 3.5 4 8 8.5 8" />'
        '<path d="M4 13a8 8 0 0 0 14.3 4.9L20 16" />'
        '<polyline points="20 20.5 20 16 15.5 16" />'
    ),
    "detach": (
        '<path d="M14 4h6v6" />'
        '<line x1="10" y1="14" x2="20" y2="4" />'
        '<path d="M18 13v5a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h5" />'
    ),
    "shortcut": (
        '<path d="M10 13a5 5 0 0 0 7.1.2l2.4-2.4a5 5 0 0 0-7.1-7.1L11 5.1" />'
        '<path d="M14 11a5 5 0 0 0-7.1-.2L4.5 13.2a5 5 0 0 0 7.1 7.1l1.4-1.4" />'
    ),
    "terminal": (
        '<rect x="3" y="4" width="18" height="16" rx="2.5" />'
        '<polyline points="7.5 9.5 10.5 12 7.5 14.5" />'
        '<line x1="12.5" y1="14.5" x2="16.5" y2="14.5" />'
    ),
    "warning": (
        '<path d="M10.3 3.9 2.4 17.5a2 2 0 0 0 1.7 3h15.8a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0Z" />'
        '<line x1="12" y1="9.5" x2="12" y2="13.8" />'
        '<circle cx="12" cy="17.1" r="0.8" fill="currentColor" stroke="none" />'
    ),
    "wield_brand": (
        '<rect x="2.5" y="3.5" width="19" height="17" rx="4" />'
        '<polyline points="6.5 8.5 9.2 15.8 12 10.5 14.8 15.8 17.5 8.5" />'
    ),
    "ai_workbench": (
        '<path d="M7 3.5h10.5A2.5 2.5 0 0 1 20 6v8a2.5 2.5 0 0 1-2.5 2.5H9.5L4.5 20.5V6A2.5 2.5 0 0 1 7 3.5Z" />'
        '<path d="M12.2 6.8 13.1 9.1 15.4 10 13.1 10.9 12.2 13.2 11.3 10.9 9 10 11.3 9.1Z" />'
    ),
    "chat": (
        '<path d="M7 3.5h10.5A2.5 2.5 0 0 1 20 6v8a2.5 2.5 0 0 1-2.5 2.5H9.5L4.5 20.5V6A2.5 2.5 0 0 1 7 3.5Z" />'
        '<line x1="8.2" y1="8.5" x2="16.2" y2="8.5" />'
        '<line x1="8.2" y1="12" x2="13.8" y2="12" />'
    ),
    "send": ('<path d="M21 3.5 10.5 14" /><polygon points="21 3.5 14.5 20.5 10.5 14 3.5 10 21 3.5" />'),
    "stop": '<rect x="5.5" y="5.5" width="13" height="13" rx="2.2" />',
    "copy": (
        '<rect x="9" y="9" width="11" height="11" rx="2" />'
        '<path d="M5 15H4.5A1.5 1.5 0 0 1 3 13.5v-9A1.5 1.5 0 0 1 4.5 3h9A1.5 1.5 0 0 1 15 4.5V5" />'
    ),
    "check": '<polyline points="4.5 12.5 9.5 17.5 19.5 6.5" />',
    "sparkles": (
        '<path d="M12 3 13.9 8.6 19.5 10.5 13.9 12.4 12 18 10.1 12.4 4.5 10.5 10.1 8.6Z" />'
        '<line x1="18.5" y1="3.5" x2="18.5" y2="6.5" />'
        '<line x1="17" y1="5" x2="20" y2="5" />'
        '<line x1="5.5" y1="16.5" x2="5.5" y2="19.5" />'
        '<line x1="4" y1="18" x2="7" y2="18" />'
    ),
    "brain": (
        '<path d="M9.5 4.5a3 3 0 0 0-3 3c0 .4.08.8.22 1.15A3 3 0 0 0 4.5 11.5'
        'a3 3 0 0 0 1.4 2.55A3 3 0 0 0 8.5 19a3 3 0 0 0 3.5-2.95V4.5a2.5 2.5 0 0 0-2.5 0Z" />'
        '<path d="M14.5 4.5a3 3 0 0 1 3 3c0 .4-.08.8-.22 1.15a3 3 0 0 1 2.22 2.85'
        ' 3 3 0 0 1-1.4 2.55A3 3 0 0 1 15.5 19a3 3 0 0 1-3.5-2.95V4.5a2.5 2.5 0 0 1 2.5 0Z" />'
    ),
    "key": (
        '<circle cx="8" cy="14.5" r="4" />'
        '<path d="M11 11.5 19.5 3" />'
        '<line x1="16.5" y1="6" x2="19.5" y2="9" />'
        '<line x1="14" y1="8.5" x2="16.5" y2="11" />'
    ),
    "plus": '<line x1="12" y1="5" x2="12" y2="19" /><line x1="5" y1="12" x2="19" y2="12" />',
    "edit": ('<path d="M12 20h8" /><path d="M16.5 3.5a2.12 2.12 0 0 1 3 3L8 18l-4 1 1-4Z" />'),
    "hard_drive": (
        '<line x1="20.5" y1="13" x2="3.5" y2="13" />'
        '<path d="M5.4 5.2 3.5 13v5a2 2 0 0 0 2 2h13a2 2 0 0 0 2-2v-5'
        'l-1.9-7.8A2 2 0 0 0 16.7 3.8H7.3a2 2 0 0 0-1.9 1.4Z" />'
        '<circle cx="7.5" cy="16.5" r="0.9" fill="currentColor" stroke="none" />'
        '<circle cx="11" cy="16.5" r="0.9" fill="currentColor" stroke="none" />'
    ),
    "pin": ('<path d="M12 17v4.5" /><path d="M6.5 13.5h11l-1.5-3.5V5.5l1.5-2h-11l1.5 2V10Z" />'),
    "server": (
        '<rect x="3.5" y="4" width="17" height="6.5" rx="1.8" />'
        '<rect x="3.5" y="13.5" width="17" height="6.5" rx="1.8" />'
        '<circle cx="7.2" cy="7.25" r="0.9" fill="currentColor" stroke="none" />'
        '<circle cx="7.2" cy="16.75" r="0.9" fill="currentColor" stroke="none" />'
    ),
    "info": (
        '<circle cx="12" cy="12" r="9.2" />'
        '<line x1="12" y1="11.2" x2="12" y2="16.4" />'
        '<circle cx="12" cy="7.8" r="0.95" fill="currentColor" stroke="none" />'
    ),
    "more_horizontal": (
        '<circle cx="6" cy="12" r="1.25" fill="currentColor" stroke="none" />'
        '<circle cx="12" cy="12" r="1.25" fill="currentColor" stroke="none" />'
        '<circle cx="18" cy="12" r="1.25" fill="currentColor" stroke="none" />'
    ),
}

BUILTIN_ICON_PATHS: Mapping[str, str] = MappingProxyType(_RAW_ICON_PATHS)

REQUIRED_ICON_NAMES: tuple[str, ...] = (
    "subtitle_studio",
    "glossary_hub",
    "model_hub",
    "settings_center",
    "sidebar_left",
    "sidebar_right",
    "bottom_panel",
    "lock",
    "unlock",
    "play",
    "pause",
    "search",
    "folder",
    "download",
    "trash",
    "minimize",
    "maximize",
    "restore",
    "close",
    "vram",
    "refresh",
)


@dataclass(slots=True)
class IconCacheStats:
    """Introspection snapshot for `TintedSvgIconEngine` pixmap cache."""

    entries: int
    hits: int
    misses: int


class _SvgPixmapCache:
    """Process-wide bounded LRU cache keyed strictly by `(name, px, color, dpr)`."""

    def __init__(self, max_size: int = DEFAULT_ICON_CACHE_MAX_SIZE) -> None:
        self._max_size = max_size
        self._store: OrderedDict[IconCacheKey, QPixmap] = OrderedDict()
        self.hits = 0
        self.misses = 0

    def get(self, key: IconCacheKey) -> QPixmap | None:
        pm = self._store.get(key)
        if pm is not None:
            self._store.move_to_end(key)
            self.hits += 1
            return pm
        self.misses += 1
        return None

    def put(self, key: IconCacheKey, pixmap: QPixmap) -> None:
        self._store[key] = pixmap
        self._store.move_to_end(key)
        while len(self._store) > self._max_size:
            self._store.popitem(last=False)

    def clear(self) -> None:
        self._store.clear()
        self.hits = 0
        self.misses = 0

    def stats(self) -> IconCacheStats:
        return IconCacheStats(entries=len(self._store), hits=self.hits, misses=self.misses)

    def keys(self) -> tuple[IconCacheKey, ...]:
        return tuple(self._store.keys())


_ICON_CACHE = _SvgPixmapCache()


def normalize_dpr(dpr: float) -> float:
    """Normalize DPR to two decimal places so `(name, px, color, dpr)` cache keys stay deterministic."""
    clamped = max(1.0, float(dpr))
    return round(clamped, 2)


def build_svg_document(name: str, color: str, *, stroke_width: float = 1.75) -> str:
    """Build a complete SVG 1.1 document for `name` tinted with `color`."""
    body = BUILTIN_ICON_PATHS.get(name)
    if body is None:
        raise KeyError(f"Unknown built-in icon name: {name!r}")
    tinted_body = body.replace("currentColor", color)
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" '
        f'fill="none" stroke="{color}" stroke-width="{stroke_width:.2f}" '
        'stroke-linecap="round" stroke-linejoin="round">'
        f"{tinted_body}"
        "</svg>"
    )


def render_svg_pixmap(
    name: str,
    px: int,
    color: str,
    dpr: float = 1.0,
    *,
    stroke_width: float = 1.75,
) -> QPixmap:
    """Render (or fetch cached) high-DPI tinted `QPixmap` keyed by `(name, px, color, dpr)`."""
    logical_px = max(1, int(px))
    norm_dpr = normalize_dpr(dpr)
    norm_color = color.strip().lower()
    cache_key: IconCacheKey = (name, logical_px, norm_color, norm_dpr)

    cached = _ICON_CACHE.get(cache_key)
    if cached is not None:
        return cached

    svg_xml = build_svg_document(name, color, stroke_width=stroke_width)
    renderer = QSvgRenderer(QByteArray(svg_xml.encode("utf-8")))
    phys_px = max(1, int(math.ceil(logical_px * norm_dpr)))
    pixmap = QPixmap(phys_px, phys_px)
    pixmap.fill(Qt.GlobalColor.transparent)
    if renderer.isValid():
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        renderer.render(painter, QRectF(0.0, 0.0, float(phys_px), float(phys_px)))
        painter.end()
    pixmap.setDevicePixelRatio(norm_dpr)
    _ICON_CACHE.put(cache_key, pixmap)
    return pixmap


def clear_icon_cache() -> None:
    """Clear the global SVG pixmap cache (for theme switches and isolated tests)."""
    _ICON_CACHE.clear()


def icon_cache_stats() -> IconCacheStats:
    """Return current cache entry count, hit count, and miss count."""
    return _ICON_CACHE.stats()


def icon_cache_keys() -> tuple[IconCacheKey, ...]:
    """Return all currently cached `(name, px, color, dpr)` keys."""
    return _ICON_CACHE.keys()


def _dim_color_hex(color: str) -> str:
    qcolor = QColor(color)
    if not qcolor.isValid():
        return color
    qcolor.setAlpha(115)
    return qcolor.name(QColor.NameFormat.HexArgb)


class TintedSvgIconEngine(QIconEngine):
    """`QIconEngine` rendering Wield's monochrome SVG icons at exact paint-time DPR and theme color."""

    def __init__(
        self,
        name: str,
        color: str | ColorResolver,
        *,
        stroke_width: float = 1.75,
        default_dpr: float = 1.0,
    ) -> None:
        super().__init__()
        if name not in BUILTIN_ICON_PATHS:
            raise KeyError(f"Unknown built-in icon name: {name!r}")
        self._name = name
        self._color = color
        self._stroke_width = stroke_width
        self._default_dpr = normalize_dpr(default_dpr)

    @property
    def icon_name(self) -> str:
        return self._name

    def resolve_color(self, mode: QIcon.Mode, state: QIcon.State) -> str:
        if callable(self._color):
            return self._color(mode, state)
        if mode == QIcon.Mode.Disabled:
            return _dim_color_hex(self._color)
        return self._color

    def paint(self, painter: QPainter, rect: QRect, mode: QIcon.Mode, state: QIcon.State) -> None:
        if rect.isEmpty():
            return
        device = painter.device()
        dpr = float(device.devicePixelRatioF()) if device is not None else self._default_dpr
        px = max(1, min(rect.width(), rect.height()))
        color = self.resolve_color(mode, state)
        pixmap = render_svg_pixmap(self._name, px, color, dpr, stroke_width=self._stroke_width)
        target_x = rect.x() + (rect.width() - px) // 2
        target_y = rect.y() + (rect.height() - px) // 2
        painter.drawPixmap(QRect(target_x, target_y, px, px), pixmap)

    def pixmap(self, size: QSize, mode: QIcon.Mode, state: QIcon.State) -> QPixmap:
        px = max(1, min(size.width(), size.height()))
        color = self.resolve_color(mode, state)
        return render_svg_pixmap(self._name, px, color, self._default_dpr, stroke_width=self._stroke_width)

    def clone(self) -> QIconEngine:
        return TintedSvgIconEngine(
            self._name,
            self._color,
            stroke_width=self._stroke_width,
            default_dpr=self._default_dpr,
        )


def make_tinted_icon(
    name: str,
    color: str | ColorResolver,
    *,
    stroke_width: float = 1.75,
    default_dpr: float = 1.0,
) -> QIcon:
    """Create a `QIcon` backed by `TintedSvgIconEngine`."""
    return QIcon(TintedSvgIconEngine(name, color, stroke_width=stroke_width, default_dpr=default_dpr))
