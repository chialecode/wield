"""Unit & offscreen GUI tests for Subtitle Studio original directory-hierarchy layout (Issue #82).

Pure-Python SQLite range-scan, 10,000-row aggregation performance, and static architecture
guard tests run without `PySide6`. `@pytest.mark.gui` tests exercise `MediaDirectoryTreeModel`,
`MediaTreeItemDelegate`, SVG 1.1 icons, and `SubtitleLeftSidebar` cleanly under
`WIELD_QUIET=1` + `QT_QPA_PLATFORM=offscreen`.
"""

from __future__ import annotations

import ast
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, cast

import pytest

from wield.core.config import ConfigManager
from wield.core.db import LATEST_SCHEMA_VERSION, get_schema_version
from wield.core.media_store import (
    DirectoryFileCount,
    MediaStore,
    ScannedMediaRecord,
    compute_media_key,
)
from wield.core.paths import resolve_paths
from wield.media.player_protocol import MockMediaPlayerBackend
from wield.platform import NullWindowChromeBackend
from wield.sdk.media_types import AsrEngineKind, TranscriptSegment, TranscriptStatus
from wield.tools.subtitle_studio.controller import SubtitleStudioController

REPO_ROOT = Path(__file__).resolve().parents[2]
STUDIO_PKG_DIR = REPO_ROOT / "packages" / "wield-app" / "src" / "wield" / "tools" / "subtitle_studio"
HEX_COLOR_RE = re.compile(r"#[0-9A-Fa-f]{6}\b")


def _make_10k_nested_records(root_dir: Path) -> list[ScannedMediaRecord]:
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


def _make_record(root_dir: Path, rel_path: str, *, ext: str | None = None, idx: int = 0) -> ScannedMediaRecord:
    norm_rel = rel_path.replace("\\", "/")
    name = norm_rel.rsplit("/", 1)[-1]
    effective_ext = ext if ext is not None else Path(name).suffix.lower()
    return ScannedMediaRecord(
        abs_path=str(root_dir / Path(*norm_rel.split("/"))),
        rel_path=rel_path,
        display_name=name,
        ext=effective_ext,
        size_bytes=12_000_000 + idx * 1_024,
        mtime_ns=1_765_000_000_000_000_000 + idx,
        duration_ms=600_000 + idx * 1_000,
    )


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


def _make_controller(tmp_path: Path, *, store: MediaStore) -> SubtitleStudioController:
    paths = resolve_paths(channel="wield-sandbox", env={"WIELD_HOME": str(tmp_path / "home")})
    paths.ensure_dirs()
    cfg_mgr = ConfigManager(paths.config / "config.toml")
    return SubtitleStudioController(
        media_store=store,
        config_manager=cfg_mgr,
        paths=paths,
        player=MockMediaPlayerBackend(default_duration_ms=120_000),
    )


# =============================================================================
# Part 1: Pure-Python SQLite Tree Queries, Performance & Architecture Guardrails
# =============================================================================


def test_subtitle_studio_zero_hex_11_files_and_no_ctypes_guardrail() -> None:
    py_files = sorted(STUDIO_PKG_DIR.glob("*.py"))
    assert len(py_files) == 11, f"Expected exactly 11 files in subtitle_studio/, found {[p.name for p in py_files]}"
    for py_file in py_files:
        text = py_file.read_text(encoding="utf-8")
        assert HEX_COLOR_RE.findall(text) == [], f"Hardcoded hex literal found in {py_file.name}"
        tree = ast.parse(text, filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert "ctypes" not in alias.name.lower().split(".")
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert "ctypes" not in node.module.lower().split(".")


def test_sqlite_directory_queries_10k_perf_prefix_bounds_and_unicode_paths(tmp_path: Path) -> None:
    store = MediaStore(tmp_path / "workspace.db")
    try:
        assert get_schema_version(store.connection) == LATEST_SCHEMA_VERSION

        root_dir = tmp_path / "recordings"
        root_dir.mkdir()
        records = _make_10k_nested_records(root_dir)
        # Add tricky sibling prefix collision traps, direct root files, Windows separators, and CJK/emoji paths.
        extra_records = [
            _make_record(root_dir, "root_direct_a.mp4", idx=10_001),
            _make_record(root_dir, "root_direct_b.ts", idx=10_002),
            _make_record(root_dir, "2026-12/direct_in_month.mp4", idx=10_003),
            _make_record(root_dir, "2026-120/trap_zero.mp4", idx=10_004),
            _make_record(root_dir, "2026-12-extra/trap_dash.mp4", idx=10_005),
            _make_record(root_dir, "2026-12_extra/trap_underscore.mp4", idx=10_006),
            _make_record(root_dir, "2026-12.mp4", idx=10_007),
            _make_record(root_dir, r"2026-12\day-01\win_sep_clip.flv", idx=10_008),
            _make_record(root_dir, "中文 目录/第01季 [直播, 备份]/🎬现场/clip_unicode.mp4", idx=10_009),
            _make_record(root_dir, "中文 目录/第01季 [直播, 备份]/🎬现场/子目录/nested_unicode.mp4", idx=10_010),
        ]
        scan = store.sync_scanned_records(root_dir, [*records, *extra_records], label="主录播库")
        root_id = scan.root_id
        assert scan.total_found == 10_010

        # Add an unrooted file (root_id IS NULL) to verify root_id_is_null queries.
        standalone = tmp_path / "standalone_clip.mp4"
        standalone.write_bytes(b"mp4-standalone")
        standalone_entry = store.register_media_file(standalone, root_id=None, rel_path="standalone_clip.mp4")

        # Mark one record completed for status filtering checks.
        key_42 = compute_media_key(records[42].abs_path)
        store.begin_transcription(key_42, AsrEngineKind.SENSEVOICE, "sensevoice-small-int8")
        store.append_segments(key_42, [TranscriptSegment(index=0, start_ms=0, end_ms=2_000, text="测试片段")])
        store.finish_transcription(key_42, TranscriptStatus.COMPLETED)

        # 1. Single-pass directory aggregation over >10,000 rows is fast & accurate.
        t0 = time.perf_counter()
        buckets = store.list_directory_counts()
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 500.0, f"list_directory_counts on 10k rows took {elapsed_ms:.1f}ms"
        assert sum(b.direct_file_count for b in buckets) == 10_011
        bucket_map = {(b.root_id, b.dir_rel): b.direct_file_count for b in buckets}
        assert bucket_map[(root_id, "")] == 3  # root_direct_a.mp4, root_direct_b.ts, 2026-12.mp4
        assert bucket_map[(root_id, "2026-12")] == 1
        assert bucket_map[(root_id, "2026-12/day-01")] == 335  # 334 from 10k + win_sep_clip.flv
        assert bucket_map[(root_id, "2026-120")] == 1
        assert bucket_map[(root_id, "中文 目录/第01季 [直播, 备份]/🎬现场")] == 1
        assert bucket_map[(None, "")] == 1
        assert all(isinstance(b, DirectoryFileCount) for b in buckets)

        # 2. Verify SQLite index usage via EXPLAIN QUERY PLAN.
        plan_rows = store.connection.execute(
            """
            EXPLAIN QUERY PLAN
            SELECT media_key FROM media_files
            WHERE root_id = ? AND rel_path > ? AND rel_path < ?
            """,
            (root_id, "2026-12/", "2026-120"),
        ).fetchall()
        plan_text = " ".join(str(r["detail"]) for r in plan_rows)
        assert "idx_media_files_root_rel" in plan_text

        # 3. Direct files in "2026-12" MUST exclude nested day-XX and sibling 2026-120 / 2026-12-extra / 2026-12.mp4!
        direct_month = store.query_directory_files(root_id=root_id, dir_rel="2026-12")
        assert [e.display_name for e in direct_month] == ["direct_in_month.mp4"]

        # 4. Direct root files (dir_rel == "") exclude all subdirectory files.
        direct_root = store.query_directory_files(root_id=root_id, dir_rel="", sort_by="display_name")
        assert [e.display_name for e in direct_root] == ["2026-12.mp4", "root_direct_a.mp4", "root_direct_b.ts"]

        # 5. Windows backslash dir_rel input + pagination work seamlessly.
        page0 = store.query_directory_files(root_id=root_id, dir_rel=r"2026-12\day-01", limit=200, offset=0)
        page1 = store.query_directory_files(root_id=root_id, dir_rel="2026-12/day-01/", limit=200, offset=200)
        assert len(page0) == 200
        assert len(page1) == 135
        assert len({e.media_key for e in (*page0, *page1)}) == 335
        assert any(e.display_name == "win_sep_clip.flv" for e in (*page0, *page1))

        # 6. CJK + emoji + spaces + brackets + commas folder direct vs nested files.
        uni_dir = "中文 目录/第01季 [直播, 备份]/🎬现场"
        uni_files = store.query_directory_files(root_id=root_id, dir_rel=uni_dir)
        assert [e.display_name for e in uni_files] == ["clip_unicode.mp4"]

        # 7. Unrooted query (root_id_is_null=True).
        unrooted_files = store.query_directory_files(root_id=None, dir_rel="", root_id_is_null=True)
        assert [e.media_key for e in unrooted_files] == [standalone_entry.media_key]

        # 8. Subtree key collection includes nested children, excludes sibling traps, and honors filters & limit.
        subtree_uni = store.collect_subtree_media_keys(root_id=root_id, dir_rel=uni_dir, limit=50)
        assert len(subtree_uni) == 2
        subtree_month_completed = store.collect_subtree_media_keys(
            root_id=root_id,
            dir_rel="2026-12",
            status=TranscriptStatus.COMPLETED,
            limit=50,
        )
        assert subtree_month_completed == [key_42]
        subtree_month_flv = store.collect_subtree_media_keys(
            root_id=root_id,
            dir_rel="2026-12",
            ext=".flv",
            limit=50,
        )
        assert len(subtree_month_flv) == 50
        subtree_trap_check = store.collect_subtree_media_keys(
            root_id=root_id,
            dir_rel="2026-12",
            query="trap_",
            limit=50,
        )
        assert subtree_trap_check == []
        subtree_root_all = store.collect_subtree_media_keys(root_id=root_id, dir_rel="", limit=25)
        assert len(subtree_root_all) == 25
    finally:
        store.close()


# =============================================================================
# Part 2: SVG 1.1 Icons, Tree Model Virtualization & Delegate Painting Tests
# =============================================================================


@pytest.mark.gui
def test_new_tree_icons_are_valid_svg11_and_render_visible_pixels_in_light_and_dark(qapp) -> None:
    del qapp
    from PySide6.QtCore import QByteArray
    from PySide6.QtSvg import QSvgRenderer

    from wield.ui_kit.icons import BUILTIN_ICON_PATHS, build_svg_document, clear_icon_cache, render_svg_pixmap
    from wield.ui_kit.theme import WieldTheme

    new_icons = ("folder_tree", "list_flat", "chevron_right", "chevron_down")
    for mode in ("light", "dark"):
        clear_icon_cache()
        theme = WieldTheme(mode=mode, use_system_accent=False, chrome_backend=NullWindowChromeBackend())
        color = theme.tokens.text_primary
        for name in new_icons:
            assert name in BUILTIN_ICON_PATHS
            doc = build_svg_document(name, color)
            assert "<symbol" not in doc and "<use" not in doc
            assert "rgba(" not in doc.lower()
            renderer = QSvgRenderer(QByteArray(doc.encode("utf-8")))
            assert renderer.isValid() is True

            for dpr in (1.0, 1.5):
                pm = render_svg_pixmap(name, 16, color, dpr)
                img = pm.toImage()
                visible_pixels = sum(
                    1 for y in range(img.height()) for x in range(img.width()) if img.pixelColor(x, y).alpha() > 20
                )
                assert visible_pixels > 8, f"Icon {name!r} ({mode}, dpr={dpr}) rendered invisible"


@pytest.mark.gui
def test_tree_model_layouts_single_multi_unrooted_pruning_and_qt_model_tester(qapp, tmp_path: Path) -> None:
    del qapp
    from PySide6.QtCore import QModelIndex
    from PySide6.QtTest import QAbstractItemModelTester

    from wield.tools.subtitle_studio.file_model import MediaDirectoryTreeModel, MediaFileRoles

    store = MediaStore(tmp_path / "layouts.db")
    try:
        model = MediaDirectoryTreeModel(store)
        tester = QAbstractItemModelTester(model, QAbstractItemModelTester.FailureReportingMode.Fatal)

        # 1. Empty store -> 0 rows.
        assert model.rowCount() == 0
        assert model.folder_count == 0
        assert model.show_root_nodes is False

        # 2. Unrooted-only files -> depth 0 shows files directly (zero wasted indent).
        solo_a = tmp_path / "solo_a.mp4"
        solo_b = tmp_path / "solo_b.ts"
        solo_a.write_bytes(b"a")
        solo_b.write_bytes(b"b")
        store.register_media_file(solo_a, root_id=None, rel_path="solo_a.mp4")
        store.register_media_file(solo_b, root_id=None, rel_path="solo_b.ts")
        assert model.refresh() == 2
        assert model.show_root_nodes is False
        assert model.rowCount() == 2
        assert model.data(model.index(0, 0), int(MediaFileRoles.IS_FOLDER)) is False
        assert model.data(model.index(0, 0), int(MediaFileRoles.DISPLAY_NAME)) == "solo_a.mp4"

        # 3. Single root ONLY (after clearing unrooted) -> depth 0 shows direct subfolders + direct root files!
        store.delete_media_entries([compute_media_key(solo_a), compute_media_key(solo_b)])
        root1_dir = tmp_path / "course_a"
        root1_dir.mkdir()
        r1 = store.sync_scanned_records(
            root1_dir,
            [
                _make_record(root1_dir, "top_clip.mp4", idx=1),
                _make_record(root1_dir, "2026/week01/lec01.mp4", idx=2),
                _make_record(root1_dir, "2026/week01/lec02.flv", idx=3),
                _make_record(root1_dir, "2026/week02/lec03.ts", idx=4),
            ],
            label="课程A",
        )
        assert model.refresh() == 4
        assert model.show_root_nodes is False
        # Depth 0: folder "2026" (row 0) + direct file "top_clip.mp4" (row 1).
        assert model.rowCount() == 2
        idx_2026 = model.index(0, 0)
        assert model.data(idx_2026, int(MediaFileRoles.IS_FOLDER)) is True
        assert model.data(idx_2026, int(MediaFileRoles.IS_ROOT_FOLDER)) is False
        assert model.data(idx_2026, int(MediaFileRoles.DISPLAY_NAME)) == "2026"
        assert model.data(idx_2026, int(MediaFileRoles.FOLDER_FILE_COUNT)) == 3  # rolled-up intermediate ancestor!
        assert Path(str(model.data(idx_2026, int(MediaFileRoles.FOLDER_PATH)))) == (root1_dir / "2026")
        idx_top_file = model.index(1, 0)
        assert model.data(idx_top_file, int(MediaFileRoles.IS_FOLDER)) is False
        assert model.data(idx_top_file, int(MediaFileRoles.DISPLAY_NAME)) == "top_clip.mp4"
        assert model.parent(idx_2026) == QModelIndex()
        assert model.parent(idx_top_file) == QModelIndex()

        # Drill down: 2026 -> week01 -> lec01.mp4, lec02.flv
        assert model.rowCount(idx_2026) == 2
        idx_w1 = model.index(0, 0, idx_2026)
        assert model.data(idx_w1, int(MediaFileRoles.DISPLAY_NAME)) == "week01"
        assert model.data(idx_w1, int(MediaFileRoles.FOLDER_FILE_COUNT)) == 2
        assert model.parent(idx_w1) == idx_2026
        idx_lec1 = model.index(0, 0, idx_w1)
        assert model.data(idx_lec1, int(MediaFileRoles.IS_FOLDER)) is False
        assert model.data(idx_lec1, int(MediaFileRoles.DISPLAY_NAME)) == "lec01.mp4"
        assert model.parent(idx_lec1) == idx_w1

        # 4. Mixed rooted + unrooted -> shows root folder nodes at depth 0!
        store.register_media_file(solo_a, root_id=None, rel_path="solo_a.mp4")
        assert model.refresh() == 5
        assert model.show_root_nodes is True
        assert model.rowCount() == 2
        idx_root_a = model.index(0, 0)
        idx_unrooted = model.index(1, 0)
        assert model.data(idx_root_a, int(MediaFileRoles.IS_ROOT_FOLDER)) is True
        assert model.data(idx_root_a, int(MediaFileRoles.DISPLAY_NAME)) == "课程A"
        assert model.data(idx_root_a, int(MediaFileRoles.FOLDER_FILE_COUNT)) == 4
        assert model.data(idx_unrooted, int(MediaFileRoles.IS_ROOT_FOLDER)) is True
        assert model.data(idx_unrooted, int(MediaFileRoles.FOLDER_ROOT_ID)) is None
        assert model.data(idx_unrooted, int(MediaFileRoles.FOLDER_PATH)) == ""
        assert model.data(idx_unrooted, int(MediaFileRoles.FOLDER_FILE_COUNT)) == 1
        assert model.data(model.index(0, 0, idx_unrooted), int(MediaFileRoles.DISPLAY_NAME)) == "solo_a.mp4"

        # 5. Multi-root (>=2 roots) -> shows root folder nodes at depth 0; selecting specific root unwraps!
        store.delete_media_entries([compute_media_key(solo_a)])
        root2_dir = tmp_path / "course_b"
        root2_dir.mkdir()
        r2 = store.sync_scanned_records(
            root2_dir,
            [_make_record(root2_dir, "season2/ep01.flv", idx=10)],
            label="课程B",
        )
        assert model.refresh() == 5
        assert model.show_root_nodes is True
        assert model.rowCount() == 2
        assert model.data(model.index(0, 0), int(MediaFileRoles.DISPLAY_NAME)) == "课程A"
        assert model.data(model.index(1, 0), int(MediaFileRoles.DISPLAY_NAME)) == "课程B"

        # Select specific root -> unwraps root node (zero wasted indent).
        assert model.set_filters(root_id=r2.root_id, update_root=True) == 1
        assert model.show_root_nodes is False
        assert model.rowCount() == 1
        assert model.data(model.index(0, 0), int(MediaFileRoles.DISPLAY_NAME)) == "season2"
        assert model.data(model.index(0, 0), int(MediaFileRoles.IS_ROOT_FOLDER)) is False

        # 6. Search / status / ext filtering prunes empty branches cleanly.
        assert model.set_filters(root_id=None, update_root=True, query="lec03") == 1
        assert model.rowCount() == 1  # Only 课程A survives; 课程B pruned!
        idx_ra_filtered = model.index(0, 0)
        assert model.data(idx_ra_filtered, int(MediaFileRoles.DISPLAY_NAME)) == "课程A"
        assert model.data(idx_ra_filtered, int(MediaFileRoles.FOLDER_FILE_COUNT)) == 1
        idx_2026_f = model.index(0, 0, idx_ra_filtered)
        assert model.rowCount(idx_2026_f) == 1  # week01 pruned, only week02 remains!
        assert model.data(model.index(0, 0, idx_2026_f), int(MediaFileRoles.DISPLAY_NAME)) == "week02"

        assert model.set_filters(query="", ext=".flv", update_ext=True) == 2
        assert model.rowCount() == 2  # Both 课程A (lec02.flv) and 课程B (ep01.flv) match!

        assert (
            model.set_filters(ext=None, update_ext=True, root_id=r1.root_id, update_root=True, query="no_such_file")
            == 0
        )
        assert model.rowCount() == 0
        assert model.folder_count == 0
        del tester
    finally:
        store.close()


@pytest.mark.gui
def test_tree_model_lazy_paging_zero_per_file_alloc_and_zero_db_hit_in_size_hint(
    qapp,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del qapp
    from PySide6.QtWidgets import QStyleOptionViewItem

    from wield.tools.subtitle_studio.file_model import (
        FOLDER_ROW_HEIGHT,
        MEDIA_ROW_HEIGHT,
        MediaDirectoryTreeModel,
        MediaFileRoles,
        MediaTreeItemDelegate,
    )
    from wield.ui_kit.theme import WieldTheme

    store = MediaStore(tmp_path / "lazy_10k.db")
    try:
        root_dir = tmp_path / "huge"
        root_dir.mkdir()
        records = _make_10k_nested_records(root_dir)
        # Add a single large folder with 600 direct files to verify multi-page LRU & singleton file pointer.
        for i in range(600):
            records.append(_make_record(root_dir, f"bulk/clip_{i:04d}.mp4", idx=20_000 + i))
        store.sync_scanned_records(root_dir, records, label="海量录播")

        query_calls = 0
        orig_query = store.query_directory_files

        def _spy_query(*args: Any, **kwargs: Any):
            nonlocal query_calls
            query_calls += 1
            return orig_query(*args, **kwargs)

        monkeypatch.setattr(store, "query_directory_files", _spy_query)

        model = MediaDirectoryTreeModel(store, page_size=200, max_cached_pages=4)
        theme = WieldTheme(mode="dark", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
        delegate = MediaTreeItemDelegate(theme)
        opt = QStyleOptionViewItem()

        # Building trie over 10,600 rows loads ZERO MediaFileEntry rows!
        assert model.total_count == 10_600
        assert query_calls == 0
        assert model.cached_page_count == 0

        # Find "bulk" folder at depth 0 (2026-12 is row 0, bulk is row 1).
        bulk_idx = model.index(1, 0)
        assert model.data(bulk_idx, int(MediaFileRoles.DISPLAY_NAME)) == "bulk"
        assert model.rowCount(bulk_idx) == 600
        assert delegate.sizeHint(opt, bulk_idx).height() == FOLDER_ROW_HEIGHT

        # Zero per-file Python node allocation AND zero SQLite hits across all 600 sizeHint() calls!
        first_file_idx = model.index(0, 0, bulk_idx)
        last_file_idx = model.index(599, 0, bulk_idx)
        assert first_file_idx.internalPointer() is last_file_idx.internalPointer()

        for row in range(600):
            idx = model.index(row, 0, bulk_idx)
            assert delegate.sizeHint(opt, idx).height() == MEDIA_ROW_HEIGHT
        assert query_calls == 0
        assert model.cached_page_count == 0

        # Reading first and last file loads strictly 2 pages via bounded LRU cache!
        assert model.data(first_file_idx, int(MediaFileRoles.DISPLAY_NAME)) == "clip_0000.mp4"
        assert model.data(last_file_idx, int(MediaFileRoles.DISPLAY_NAME)) == "clip_0599.mp4"
        assert query_calls == 2
        assert model.cached_page_count == 2

        # Re-reading row 10 hits cached page 0 with ZERO additional SQL queries!
        assert model.data(model.index(10, 0, bulk_idx), int(MediaFileRoles.DISPLAY_NAME)) == "clip_0010.mp4"
        assert query_calls == 2

        # Reading across >max_cached_pages (4) evicts oldest pages to stay strictly bounded!
        idx_2026 = model.index(0, 0)
        for day_row in range(6):
            day_idx = model.index(day_row, 0, idx_2026)
            _ = model.data(model.index(0, 0, day_idx), int(MediaFileRoles.DISPLAY_NAME))
        assert model.cached_page_count <= 4
    finally:
        store.close()


@pytest.mark.gui
def test_tree_delegate_paints_folders_and_files_in_light_and_dark_themes(qapp, tmp_path: Path) -> None:
    del qapp
    from PySide6.QtCore import QRect
    from PySide6.QtGui import QColor, QImage, QPainter
    from PySide6.QtWidgets import QStyle, QStyleOptionViewItem

    from wield.tools.subtitle_studio.file_model import (
        FOLDER_ROW_HEIGHT,
        MEDIA_ROW_HEIGHT,
        MediaDirectoryTreeModel,
        MediaTreeItemDelegate,
    )
    from wield.ui_kit.theme import WieldTheme

    store = MediaStore(tmp_path / "paint.db")
    try:
        r_a = tmp_path / "root_a"
        r_b = tmp_path / "root_b"
        r_a.mkdir()
        r_b.mkdir()
        store.sync_scanned_records(r_a, [_make_record(r_a, "sub/sample_done.mp4", idx=1)], label="目录A")
        store.sync_scanned_records(r_b, [_make_record(r_b, "clip_b.ts", idx=2)], label="目录B")

        done_key = compute_media_key(r_a / "sub" / "sample_done.mp4")
        store.begin_transcription(done_key, AsrEngineKind.SENSEVOICE, "sensevoice-small-int8")
        store.append_segments(done_key, [TranscriptSegment(index=0, start_ms=0, end_ms=1_500, text="你好")])
        store.finish_transcription(done_key, TranscriptStatus.COMPLETED)

        model = MediaDirectoryTreeModel(store)
        model.set_active_media_key(done_key)
        root_idx = model.index(0, 0)
        sub_idx = model.index(0, 0, root_idx)
        file_idx = model.index(0, 0, sub_idx)

        for mode in ("light", "dark"):
            theme = WieldTheme(mode=mode, use_system_accent=False, chrome_backend=NullWindowChromeBackend())
            delegate = MediaTreeItemDelegate(theme)
            bg_color = QColor(theme.tokens.surface_sidebar)

            for idx, row_h, extra_state in (
                (root_idx, FOLDER_ROW_HEIGHT, QStyle.StateFlag.State_Open),
                (sub_idx, FOLDER_ROW_HEIGHT, QStyle.StateFlag.State_MouseOver),
                (file_idx, MEDIA_ROW_HEIGHT, QStyle.StateFlag.State_Selected),
            ):
                img = QImage(240, row_h, QImage.Format.Format_ARGB32)
                img.fill(bg_color)
                painter = QPainter(img)
                opt = QStyleOptionViewItem()
                opt.rect = QRect(0, 0, 240, row_h)
                opt.state = QStyle.StateFlag.State_Enabled | extra_state
                delegate.paint(painter, opt, idx)
                painter.end()

                changed_pixels = sum(
                    1 for y in range(img.height()) for x in range(img.width()) if img.pixelColor(x, y) != bg_color
                )
                assert changed_pixels > 50, f"Delegate painted blank row in {mode} theme (row_h={row_h})"
    finally:
        store.close()


# =============================================================================
# Part 3: SubtitleLeftSidebar Tree/Flat Toggle, Auto-Expand, Menus & Keyboard
# =============================================================================


@pytest.mark.gui
def test_left_sidebar_view_toggle_auto_expand_persistence_click_menus_and_delete_key(
    qapp,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from PySide6.QtCore import QItemSelectionModel, Qt
    from PySide6.QtGui import QKeyEvent
    from PySide6.QtWidgets import QMenu

    from wield.tools.subtitle_studio.file_model import MediaFileRoles
    from wield.tools.subtitle_studio.left_sidebar import SubtitleLeftSidebar
    from wield.ui_kit.theme import WieldTheme

    store = MediaStore(tmp_path / "sidebar.db")
    ctrl = _make_controller(tmp_path, store=store)
    theme = WieldTheme(mode="light", use_system_accent=False, chrome_backend=NullWindowChromeBackend())
    try:
        r1_dir = tmp_path / "root_one"
        r2_dir = tmp_path / "root_two"
        r1_dir.mkdir()
        r2_dir.mkdir()

        r1_recs = [
            _make_record(r1_dir, "2026-12/day-01/alpha.mp4", idx=1),
            _make_record(r1_dir, "2026-12/day-01/beta.mp4", idx=2),
            _make_record(r1_dir, "2026-12/day-02/gamma.ts", idx=3),
        ]
        r2_recs = [
            _make_record(r2_dir, "archive/delta.flv", idx=4),
        ]
        store.sync_scanned_records(r1_dir, r1_recs, label="录播一")
        store.sync_scanned_records(r2_dir, r2_recs, label="录播二")

        # Register an unrooted file too so we test unrooted folder context menu disabling.
        solo = tmp_path / "solo_outside.mp4"
        solo.write_bytes(b"solo")
        solo_entry = store.register_media_file(solo, root_id=None, rel_path="solo_outside.mp4")

        key_alpha = compute_media_key(r1_recs[0].abs_path)
        key_beta = compute_media_key(r1_recs[1].abs_path)
        key_gamma = compute_media_key(r1_recs[2].abs_path)

        sidebar = SubtitleLeftSidebar(ctrl, theme=theme)
        sidebar.resize(180, 600)
        sidebar.show()
        qapp.processEvents()

        try:
            # 1. Default mode is "tree", fits 180px cleanly, root nodes expanded by default, flat model synced!
            assert sidebar.view_mode == "tree"
            assert sidebar.active_view is sidebar.tree_view
            assert sidebar.tree_view.objectName() == "SubtitleFileTreeView"
            assert sidebar.tree_view.isHeaderHidden() is True
            assert sidebar.tree_view.rootIsDecorated() is False
            assert sidebar.tree_view.expandsOnDoubleClick() is False
            assert sidebar.view_mode_button.icon_name == "folder_tree"
            assert sidebar.file_model.rowCount() == 5
            assert sidebar.tree_model.total_count == 5

            # Narrow 180px width check: root_combo and view_mode_button never overlap and stay inside sidebar.
            rc_rect = sidebar.root_combo.geometry()
            vm_rect = sidebar.view_mode_button.geometry()
            assert not rc_rect.intersects(vm_rect)
            assert vm_rect.right() <= sidebar.width()

            # Root nodes expanded by default (3 top-level: 录播一, 录播二, 未归属视频).
            assert sidebar.root_combo.itemText(0) == "全部视频目录"
            assert sidebar.tree_model.rowCount() == 3
            assert (
                sidebar.tree_model.data(sidebar.tree_model.index(2, 0), int(MediaFileRoles.DISPLAY_NAME))
                == "未归属视频"
            )
            idx_r1 = sidebar.tree_model.index(0, 0)
            idx_r2 = sidebar.tree_model.index(1, 0)
            idx_unrooted = sidebar.tree_model.index(2, 0)
            assert sidebar.tree_view.isExpanded(idx_r1) is True
            assert sidebar.tree_view.isExpanded(idx_r2) is True
            assert sidebar.tree_view.isExpanded(idx_unrooted) is True

            # 2. Single-click folder toggles expand/collapse cleanly without fighting double-click!
            idx_month = sidebar.tree_model.index(0, 0, idx_r1)
            assert sidebar.tree_model.data(idx_month, int(MediaFileRoles.DISPLAY_NAME)) == "2026-12"
            assert sidebar.tree_view.isExpanded(idx_month) is False
            sidebar.tree_view.clicked.emit(idx_month)
            assert sidebar.tree_view.isExpanded(idx_month) is True

            idx_day01 = sidebar.tree_model.index(0, 0, idx_month)
            sidebar.tree_view.clicked.emit(idx_day01)
            assert sidebar.tree_view.isExpanded(idx_day01) is True

            # Clicking a file emits media_selected(media_key) cleanly!
            selected_media: list[str] = []
            sidebar.media_selected.connect(selected_media.append)
            idx_alpha = sidebar.tree_model.index(0, 0, idx_day01)
            sidebar.tree_view.clicked.emit(idx_alpha)
            assert selected_media == [key_alpha]

            # 3. Expanded-state preservation across refresh_list()!
            sidebar.refresh_list()
            idx_r1_after = sidebar.tree_model.index(0, 0)
            idx_month_after = sidebar.tree_model.index(0, 0, idx_r1_after)
            idx_day01_after = sidebar.tree_model.index(0, 0, idx_month_after)
            idx_day02_after = sidebar.tree_model.index(1, 0, idx_month_after)
            assert sidebar.tree_view.isExpanded(idx_month_after) is True
            assert sidebar.tree_view.isExpanded(idx_day01_after) is True
            assert sidebar.tree_view.isExpanded(idx_day02_after) is False

            # 4. Auto-expand on search (empty -> non-empty), then restore pre-search expanded state when cleared!
            assert sidebar.set_search_query_immediate("gamma") == 1
            assert sidebar.file_model.rowCount() == 1  # file_model stays filter-synced even in tree mode!
            idx_r1_s = sidebar.tree_model.index(0, 0)
            idx_month_s = sidebar.tree_model.index(0, 0, idx_r1_s)
            idx_day02_s = sidebar.tree_model.index(0, 0, idx_month_s)
            assert sidebar.tree_model.data(idx_day02_s, int(MediaFileRoles.DISPLAY_NAME)) == "day-02"
            assert sidebar.tree_view.isExpanded(idx_month_s) is True
            assert sidebar.tree_view.isExpanded(idx_day02_s) is True

            # Clearing search restores pre-search expanded state (day-01 expanded, day-02 collapsed!).
            assert sidebar.set_search_query_immediate("") == 5
            idx_r1_c = sidebar.tree_model.index(0, 0)
            idx_month_c = sidebar.tree_model.index(0, 0, idx_r1_c)
            idx_day01_c = sidebar.tree_model.index(0, 0, idx_month_c)
            idx_day02_c = sidebar.tree_model.index(1, 0, idx_month_c)
            assert sidebar.tree_view.isExpanded(idx_day01_c) is True
            assert sidebar.tree_view.isExpanded(idx_day02_c) is False

            # 5. Folder context menu actions + signals!
            opened_folder_paths: list[str] = []
            copied_raw_paths: list[str] = []
            enqueued_batches: list[list[str]] = []
            sidebar.open_folder_path_requested.connect(opened_folder_paths.append)
            sidebar.copy_raw_path_requested.connect(copied_raw_paths.append)
            sidebar.enqueue_selected_requested.connect(enqueued_batches.append)

            folder_menu = sidebar.build_folder_context_menu(idx_month_c)
            folder_actions = {act.text(): act for act in folder_menu.actions() if not act.isSeparator()}
            assert "折叠此文件夹" in folder_actions
            assert "展开子目录" in folder_actions
            assert "在资源管理器中打开文件夹" in folder_actions
            assert "复制文件夹路径" in folder_actions
            assert "将此文件夹内视频加入转写队列" in folder_actions

            folder_actions["展开子目录"].trigger()
            assert sidebar.tree_view.isExpanded(idx_day02_c) is True
            folder_actions["在资源管理器中打开文件夹"].trigger()
            folder_actions["复制文件夹路径"].trigger()
            folder_actions["将此文件夹内视频加入转写队列"].trigger()
            expected_month_path = os.path.normpath(str(r1_dir / "2026-12"))
            assert opened_folder_paths == [expected_month_path]
            assert copied_raw_paths == [expected_month_path]
            assert enqueued_batches == [[key_alpha, key_beta, key_gamma]]
            folder_menu.deleteLater()

            # Unrooted folder disables disk path actions cleanly.
            unrooted_menu = sidebar.build_folder_context_menu(sidebar.tree_model.index(2, 0))
            unrooted_actions = {act.text(): act for act in unrooted_menu.actions() if not act.isSeparator()}
            assert unrooted_actions["在资源管理器中打开文件夹"].isEnabled() is False
            assert unrooted_actions["复制文件夹路径"].isEnabled() is False
            assert unrooted_actions["将此文件夹内视频加入转写队列"].isEnabled() is True
            unrooted_menu.deleteLater()

            # 6. File context menu: single-select, multi-select, and active-ASR disabled guard!
            delete_requests: list[list[str]] = []
            sidebar.delete_source_files_requested.connect(delete_requests.append)

            alpha_entry = store.get_media_file(key_alpha)
            assert alpha_entry is not None
            single_menu = sidebar.build_file_context_menu(alpha_entry, selected_keys=[key_alpha])
            single_actions = {act.text(): act for act in single_menu.actions() if not act.isSeparator()}
            assert "在资源管理器中显示" in single_actions
            assert "打开所在文件夹" in single_actions
            assert "复制文件路径" in single_actions
            assert "删除源文件（移入回收站）..." in single_actions
            assert single_actions["删除源文件（移入回收站）..."].isEnabled() is True
            single_actions["删除源文件（移入回收站）..."].trigger()
            assert delete_requests == [[key_alpha]]
            single_menu.deleteLater()

            multi_menu = sidebar.build_file_context_menu(alpha_entry, selected_keys=[key_alpha, key_beta])
            multi_actions = {act.text(): act for act in multi_menu.actions() if not act.isSeparator()}
            assert "删除选中的 2 个源文件（移入回收站）..." in multi_actions
            multi_actions["删除选中的 2 个源文件（移入回收站）..."].trigger()
            assert delete_requests[-1] == [key_alpha, key_beta]
            multi_menu.deleteLater()

            # Active ASR disables delete action when all selected files are transcribing.
            monkeypatch.setattr(ctrl, "is_media_actively_transcribing", lambda k: k == key_alpha)
            active_menu = sidebar.build_file_context_menu(alpha_entry, selected_keys=[key_alpha])
            active_actions = {act.text(): act for act in active_menu.actions() if not act.isSeparator()}
            assert active_actions["删除源文件（移入回收站）..."].isEnabled() is False
            active_menu.deleteLater()
            monkeypatch.setattr(ctrl, "is_media_actively_transcribing", lambda _k: False)

            # 7. Keyboard Delete key in tree_view: ignores folder-only selection, emits for file selection!
            delete_requests.clear()
            tree_sel = sidebar.tree_view.selectionModel()
            assert tree_sel is not None
            tree_sel.select(idx_month_c, QItemSelectionModel.SelectionFlag.ClearAndSelect)
            del_ev = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Delete, Qt.KeyboardModifier.NoModifier)
            qapp.sendEvent(sidebar.tree_view, del_ev)
            assert delete_requests == []

            idx_a_cur = sidebar.tree_model.index(0, 0, idx_day01_c)
            idx_b_cur = sidebar.tree_model.index(1, 0, idx_day01_c)
            tree_sel.select(idx_a_cur, QItemSelectionModel.SelectionFlag.ClearAndSelect)
            tree_sel.select(idx_b_cur, QItemSelectionModel.SelectionFlag.Select)
            del_ev2 = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Delete, Qt.KeyboardModifier.NoModifier)
            qapp.sendEvent(sidebar.tree_view, del_ev2)
            assert delete_requests == [[key_alpha, key_beta]]

            # Right-clicking folder vs file via _on_tree_context_menu pops appropriate menu!
            popped: list[QMenu] = []
            monkeypatch.setattr(sidebar, "_exec_context_menu", lambda m, _pos: popped.append(m))
            folder_rect = sidebar.tree_view.visualRect(idx_month_c)
            assert not folder_rect.isEmpty()
            sidebar._on_tree_context_menu(folder_rect.center())
            assert len(popped) == 1
            assert any("资源管理器中打开文件夹" in a.text() for a in popped[0].actions())
            popped[0].deleteLater()

            # 8. Filter menu view mode + expand/collapse all + view_mode_button toggle!
            mode_events: list[str] = []
            sidebar.view_mode_changed.connect(mode_events.append)

            fmenu = sidebar.build_filter_menu()
            f_actions = {act.text(): act for act in fmenu.actions() if not act.isSeparator()}
            assert f_actions["按目录层级显示"].isChecked() is True
            assert f_actions["按扁平列表显示"].isChecked() is False
            assert f_actions["展开全部文件夹"].isEnabled() is True
            assert f_actions["折叠全部文件夹"].isEnabled() is True

            f_actions["折叠全部文件夹"].trigger()
            assert sidebar.tree_view.isExpanded(idx_r1_c) is False
            # Collapsed root stays collapsed across refresh_list()!
            sidebar.refresh_list()
            assert sidebar.tree_view.isExpanded(sidebar.tree_model.index(0, 0)) is False

            f_actions["展开全部文件夹"].trigger()
            assert sidebar.tree_view.isExpanded(sidebar.tree_model.index(0, 0)) is True
            fmenu.deleteLater()

            # Toggle to flat mode via view_mode_button.
            sidebar.view_mode_button.click()
            assert sidebar.view_mode == "flat"
            assert sidebar.active_view is sidebar.list_view
            assert sidebar.view_mode_button.icon_name == "list_flat"
            assert mode_events == ["flat"]

            # Delete key in flat list_view also emits delete_source_files_requested!
            delete_requests.clear()
            list_sel = sidebar.list_view.selectionModel()
            assert list_sel is not None
            list_sel.select(sidebar.file_model.index(0, 0), QItemSelectionModel.SelectionFlag.ClearAndSelect)
            del_ev3 = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Delete, Qt.KeyboardModifier.NoModifier)
            qapp.sendEvent(sidebar.list_view, del_ev3)
            assert len(delete_requests) == 1 and len(delete_requests[0]) == 1

            # Filtering while in flat mode lazily marks tree dirty, and switching back refreshes tree cleanly!
            assert sidebar.set_search_query_immediate(solo_entry.display_name) == 1
            sidebar.view_mode_button.click()
            assert sidebar.view_mode == "tree"
            assert sidebar.active_view is sidebar.tree_view
            assert sidebar.view_mode_button.icon_name == "folder_tree"
            assert mode_events == ["flat", "tree"]
            assert sidebar.tree_model.total_count == 1

            # 9. Regression (P0): Folder context menu survives background refresh_list() and pruned folders safely!
            sidebar.set_search_query_immediate("")
            sidebar.expand_all_folders()
            idx_r1_live = sidebar.tree_model.index(0, 0)
            idx_month_live = sidebar.tree_model.index(0, 0, idx_r1_live)
            assert sidebar.tree_model.is_folder_index(idx_month_live)
            stale_menu = sidebar.build_folder_context_menu(idx_month_live)
            stale_actions = {act.text(): act for act in stale_menu.actions() if not act.isSeparator()}

            # Reset model completely while menu is still open -> old _TreeFolderNode objects are replaced!
            sidebar.refresh_list()
            enqueue_after_reset: list[list[str]] = []
            sidebar.enqueue_selected_requested.connect(enqueue_after_reset.append)
            stale_actions["折叠此文件夹"].trigger()
            refreshed_month = sidebar.tree_model.index(0, 0, sidebar.tree_model.index(0, 0))
            assert sidebar.tree_view.isExpanded(refreshed_month) is False
            stale_actions["展开子目录"].trigger()
            assert sidebar.tree_view.isExpanded(refreshed_month) is True
            stale_actions["将此文件夹内视频加入转写队列"].trigger()
            assert len(enqueue_after_reset) == 1 and len(enqueue_after_reset[0]) >= 2

            # Now prune that folder completely via search filter -> stale actions become safe no-ops!
            sidebar.set_search_query_immediate(solo_entry.display_name)
            enqueue_after_reset.clear()
            stale_actions["折叠此文件夹"].trigger()
            stale_actions["展开子目录"].trigger()
            stale_actions["将此文件夹内视频加入转写队列"].trigger()
            assert enqueue_after_reset == []
            stale_menu.deleteLater()

            # 10. Regression (P2): Numpad KeypadModifier with Key_Delete / Key_Enter still works on tree_view!
            sidebar.set_search_query_immediate("")
            sidebar.expand_all_folders()
            idx_r1_kp = sidebar.tree_model.index(0, 0)
            idx_month_kp = sidebar.tree_model.index(0, 0, idx_r1_kp)
            idx_day01_kp = sidebar.tree_model.index(0, 0, idx_month_kp)
            idx_a_kp = sidebar.tree_model.index(0, 0, idx_day01_kp)
            tree_sel = sidebar.tree_view.selectionModel()
            assert tree_sel is not None
            tree_sel.setCurrentIndex(
                idx_month_kp,
                QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Current,
            )
            assert sidebar.tree_view.isExpanded(idx_month_kp) is True
            kp_enter = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Enter, Qt.KeyboardModifier.KeypadModifier)
            qapp.sendEvent(sidebar.tree_view, kp_enter)
            assert sidebar.tree_view.isExpanded(idx_month_kp) is False
            qapp.sendEvent(sidebar.tree_view, kp_enter)
            assert sidebar.tree_view.isExpanded(idx_month_kp) is True

            delete_requests.clear()
            tree_sel.setCurrentIndex(
                idx_a_kp,
                QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Current,
            )
            kp_del = QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Delete, Qt.KeyboardModifier.KeypadModifier)
            qapp.sendEvent(sidebar.tree_view, kp_del)
            assert delete_requests == [[key_alpha]]

            # 11. Regression (P1): Transient sqlite3.OperationalError during refresh() leaves models consistent!
            import sqlite3

            orig_list_counts = store.list_directory_counts
            orig_count_media = store.count_media_files
            prev_tree_total = sidebar.tree_model.total_count
            prev_flat_total = sidebar.file_model.total_count

            def _raise_busy(*_a: object, **_kw: object) -> Any:
                raise sqlite3.OperationalError("database is locked")

            monkeypatch.setattr(store, "list_directory_counts", _raise_busy)
            with pytest.raises(sqlite3.OperationalError):
                sidebar.tree_model.refresh()
            assert sidebar.tree_model.total_count == prev_tree_total
            assert sidebar.tree_model.rowCount() > 0

            monkeypatch.setattr(store, "count_media_files", _raise_busy)
            with pytest.raises(sqlite3.OperationalError):
                sidebar.file_model.refresh()
            assert sidebar.file_model.total_count == prev_flat_total
            assert sidebar.file_model.rowCount() == prev_flat_total

            monkeypatch.setattr(store, "list_directory_counts", orig_list_counts)
            monkeypatch.setattr(store, "count_media_files", orig_count_media)
            assert sidebar.tree_model.refresh() == prev_tree_total
            assert sidebar.file_model.refresh() == prev_flat_total
        finally:
            sidebar.shutdown()
            sidebar.close()
            sidebar.deleteLater()
    finally:
        ctrl.close()
        store.close()
