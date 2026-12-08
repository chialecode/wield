"""Pure-Python controller & isolated offscreen Qt GUI tests for `glossary_hub` (`dock_only`).

Hygiene guarantees:
- Zero top-level `PySide6` imports so pure-Python test runs stay 100% Qt-free.
- Zero real internet calls (all Bangumi requests go to local `127.0.0.1:0` loopback stub or
  `httpx.MockTransport`).
- Zero OS clipboard writes (injectable `clipboard_copier` verified).
- Offscreen Qt GUI test runs in an isolated child process with Linux-only `libEGL.so.1` skip guard
  while executing 100% real `PySide6` widgets across `1280x800`, `1100x720`, and `960x640` and
  Dark / Light / High-Contrast themes!
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import cast

import httpx
import pytest

from wield.core.config import WieldConfig
from wield.core.glossary_store import GlossaryStore
from wield.core.paths import WieldPaths, resolve_paths
from wield.media.bangumi_client import BangumiApiClient
from wield.sdk.glossary_types import BangumiExtractOptions, GlossaryCategory
from wield.tools.glossary_hub.controller import (
    PRIVACY_LOCK_BLOCKED_ERROR,
    GlossaryHubController,
    GlossaryHubListener,
    GlossaryImportState,
    GlossarySearchState,
    format_reading_aliases_cell,
    parse_reading_aliases_cell,
    sanitize_export_filename,
)

_SKIP_NO_EGL_EXIT_CODE = 77


def _make_paths(tmp_path: Path) -> WieldPaths:
    paths = resolve_paths(
        channel="wield-dev-test",
        env={"WIELD_HOME": str(tmp_path / "wield_home")},
        source_run=False,
    )
    paths.ensure_dirs()
    return paths


def _build_mock_bangumi_transport() -> httpx.MockTransport:
    """In-memory deterministic Bangumi API v0 transport supporting 2 subjects for multi-subject merge."""
    payloads: dict[str, tuple[int, object]] = {
        "/v0/subjects/100": (
            200,
            {
                "id": 100,
                "type": 2,
                "name": "BanG Dream! It's MyGO!!!!!",
                "name_cn": "迷途之子",
                "date": "2023-06-29",
                "infobox": [{"key": "别名", "value": [{"v": "マイゴ"}]}],
            },
        ),
        "/v0/subjects/100/characters": (
            200,
            [
                {
                    "id": 1001,
                    "name": "高松燈",
                    "relation": "主角",
                    "actors": [{"id": 2001, "name": "羊宮妃那"}],
                }
            ],
        ),
        "/v0/characters/1001": (
            200,
            {
                "id": 1001,
                "name": "高松燈",
                "infobox": [
                    {"key": "简体中文名", "value": "高松灯"},
                    {"key": "别名", "value": [{"k": "纯假名", "v": "たかまつ ともり"}, {"k": "昵称", "v": "ともりん"}]},
                ],
            },
        ),
        "/v0/persons/2001": (
            200,
            {
                "id": 2001,
                "name": "羊宮妃那",
                "infobox": [
                    {"key": "简体中文名", "value": "羊宫妃那"},
                    {"key": "别名", "value": [{"k": "纯假名", "v": "ようみや ひな"}, {"k": "昵称", "v": "羊ちゃん"}]},
                ],
            },
        ),
        "/v0/subjects/200": (
            200,
            {
                "id": 200,
                "type": 2,
                "name": "BanG Dream! Ave Mujica",
                "name_cn": "颂乐人偶",
                "date": "2025-01-02",
                "infobox": [{"key": "别名", "value": [{"v": "ムジカ"}]}],
            },
        ),
        "/v0/subjects/200/characters": (
            200,
            [
                {
                    "id": 1002,
                    "name": "豊川祥子",
                    "relation": "主角",
                    "actors": [{"id": 2001, "name": "羊宮妃那"}],  # overlapping seiyuu to verify smart dedup merge
                }
            ],
        ),
        "/v0/characters/1002": (
            200,
            {
                "id": 1002,
                "name": "豊川祥子",
                "infobox": [
                    {"key": "简体中文名", "value": "丰川祥子"},
                    {"key": "别名", "value": [{"k": "纯假名", "v": "とがわ さきこ"}]},
                ],
            },
        ),
    }

    def _handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path == "/v0/search/subjects":
            body = json.loads(request.content.decode("utf-8"))
            kw = str(body.get("keyword", "")).lower()
            items = []
            if "mygo" in kw or "bang" in kw:
                items.append(
                    {
                        "id": 100,
                        "type": 2,
                        "name": "BanG Dream! It's MyGO!!!!!",
                        "name_cn": "迷途之子",
                        "date": "2023-06-29",
                    }
                )
            if "mujica" in kw or "bang" in kw:
                items.append(
                    {
                        "id": 200,
                        "type": 2,
                        "name": "BanG Dream! Ave Mujica",
                        "name_cn": "颂乐人偶",
                        "date": "2025-01-02",
                    }
                )
            return httpx.Response(200, json={"data": items, "total": len(items)})
        code, data = payloads.get(path, (404, {"title": "Not Found"}))
        return httpx.Response(code, json=data)

    return httpx.MockTransport(_handler)


def test_glossary_hub_controller_is_pure_python_and_supports_full_workflow(tmp_path: Path) -> None:
    assert "PySide6" not in sys.modules
    assert (
        format_reading_aliases_cell("ようみや ひな", ("羊ちゃん", "ひなちゃん"))
        == "ようみや ひな | 羊ちゃん、ひなちゃん"
    )
    assert parse_reading_aliases_cell("ようみや ひな | 羊ちゃん、ひなちゃん") == (
        "ようみや ひな",
        ("羊ちゃん", "ひなちゃん"),
    )
    assert parse_reading_aliases_cell("ともりん、灯宝") == ("", ("ともりん", "灯宝"))

    paths = _make_paths(tmp_path)
    store = GlossaryStore(paths.workspace / "workspace.db")
    copied_texts: list[str] = []
    search_events: list[GlossarySearchState] = []
    import_events: list[GlossaryImportState] = []

    try:
        ctrl: GlossaryHubController | None = None
        client = BangumiApiClient(
            privacy_lock_getter=lambda: bool(ctrl.privacy_lock) if ctrl is not None else False,
            inner_transport=_build_mock_bangumi_transport(),
        )
        ctrl = GlossaryHubController(
            glossary_store=store,
            paths=paths,
            config=WieldConfig(privacy_lock=False),
            bangumi_client=client,
            clipboard_copier=copied_texts.append,
        )
        ctrl.add_listener(
            GlossaryHubListener(
                on_search_updated=search_events.append,
                on_import_updated=import_events.append,
            )
        )

        # 1. Keyword search via submit_bangumi_input
        assert ctrl.submit_bangumi_input("BanG") == "search"
        assert ctrl.wait_for_idle(timeout=5.0) is True
        assert len(ctrl.search_state.results) == 2

        # 2. Extract subject #100 into a new glossary set
        opts = BangumiExtractOptions(request_delay_ms=0)
        assert ctrl.submit_bangumi_input("https://bgm.tv/subject/100", options=opts) == "extract"
        assert ctrl.wait_for_idle(timeout=5.0) is True
        gid = ctrl.selected_glossary_id
        assert gid is not None
        entries_1 = ctrl.list_entries(gid)
        assert len(entries_1) == 3  # work + 高松燈 + 羊宮妃那

        # Manually edit seiyuu target_term before merging subject #200
        seiyuu_entry = next(e for e in entries_1 if e.category == GlossaryCategory.SEIYUU)
        ctrl.update_entry(seiyuu_entry.entry_id, target_term="小羊（手改保留）")

        # 3. Merge subject #200 into the SAME glossary set!
        assert ctrl.submit_bangumi_input("200", merge_into_selected=True, options=opts) == "extract"
        assert ctrl.wait_for_idle(timeout=5.0) is True
        assert ctrl.selected_glossary_id == gid
        entries_2 = ctrl.list_entries(gid)
        assert len(entries_2) == 5  # +work2 +豊川祥子; 羊宮妃那 deduplicated & merged!
        merged_seiyuu = next(e for e in entries_2 if e.category == GlossaryCategory.SEIYUU)
        assert merged_seiyuu.target_term == "小羊（手改保留）"
        assert "高松燈" in merged_seiyuu.notes and "豊川祥子" in merged_seiyuu.notes

        # 4. Injectable clipboard copy (zero OS clipboard pollution) & file export (.md/.json/.csv/.tsv)
        md_copied = ctrl.copy_export(gid, "llm_markdown")
        assert copied_texts[-1] == md_copied
        assert "小羊（手改保留）" in md_copied

        for kind in ("md", "json", "csv", "tsv"):
            exported = ctrl.export_to_file(gid, kind)
            assert exported.parent == paths.documents / "exports"
            assert exported.is_file()
            assert exported.stat().st_size > 0

        # 5. Privacy Lock hard-blocks Bangumi requests with 0 network calls
        ctrl.set_privacy_lock(True)
        assert ctrl.submit_bangumi_input("https://bgm.tv/subject/100") == "blocked"
        assert ctrl.search_state.error == PRIVACY_LOCK_BLOCKED_ERROR
        assert import_events[-1].stage == "done"
    finally:
        store.close(checkpoint=True)
    assert "PySide6" not in sys.modules


def test_sanitize_export_filename_truncation_and_windows_reserved_names() -> None:
    # Truncation at 80 chars must not leave trailing space/dot.
    trimmed = sanitize_export_filename("a" * 79 + " .x")
    assert trimmed == "a" * 79
    assert not trimmed.endswith((" ", ".", "_"))
    assert sanitize_export_filename("   ...___   ") == "glossary"

    # Windows reserved device names (case-insensitive, with or without dot suffix) must be guarded.
    for reserved in ("CON", "con", "nul", "PRN", "AUX", "COM1", "com9", "LPT1", "lpt9", "con.txt"):
        safe = sanitize_export_filename(reserved)
        assert safe.split(".", 1)[0].upper() not in {
            "CON",
            "PRN",
            "AUX",
            "NUL",
            *(f"COM{i}" for i in range(1, 10)),
            *(f"LPT{i}" for i in range(1, 10)),
        }
        assert len(safe) <= 80


def test_glossary_hub_controller_race_late_cancel_and_db_error_recovery(tmp_path: Path) -> None:
    """Regression tests for verifier-13 P1 findings: fast re-search race, late cancel, and DB write error."""
    import threading
    from unittest.mock import patch

    from wield.media.bangumi_client import BangumiExtractResult
    from wield.sdk.glossary_types import BangumiSubjectSummary, GlossaryEntry

    paths = _make_paths(tmp_path)
    store = GlossaryStore(paths.workspace / "workspace.db")
    try:
        # 1. Fast re-search race: stale "slow" thread must never overwrite or emit after "fast" completes.
        slow_entered = threading.Event()
        release_slow = threading.Event()

        class _RacyClient(BangumiApiClient):
            def search_subjects(self, keyword: str, *, subject_types=(2, 3, 4), limit=10, offset=0, cancel_event=None):
                del subject_types, limit, offset, cancel_event
                if keyword == "slow":
                    slow_entered.set()
                    release_slow.wait(timeout=3.0)
                    return []
                return [BangumiSubjectSummary(subject_id=100, name="FastHit", name_cn="快速命中")]

            def extract_subject_glossary(self, subject_id: int, *, options=None, on_progress=None, cancel_event=None):
                del options, on_progress
                if subject_id == 777 and cancel_event is not None:
                    # Simulate late cancel arriving right as extract_subject_glossary returns!
                    cancel_event.set()
                return BangumiExtractResult(
                    subject=BangumiSubjectSummary(subject_id=subject_id, name="TestWork", name_cn="测试作品"),
                    entries=(
                        GlossaryEntry(
                            category=GlossaryCategory.WORK,
                            source_term="TestWork",
                            target_term="测试作品",
                        ),
                    ),
                )

        search_trace: list[tuple[str, bool, int]] = []
        import_trace: list[tuple[bool, str, str]] = []
        error_trace: list[str] = []

        ctrl = GlossaryHubController(
            glossary_store=store,
            paths=paths,
            config=WieldConfig(privacy_lock=False),
            bangumi_client=_RacyClient(),
        )
        ctrl.add_listener(
            GlossaryHubListener(
                on_search_updated=lambda s: search_trace.append((s.query, s.loading, len(s.results))),
                on_import_updated=lambda s: import_trace.append((s.running, s.stage, s.error)),
                on_error=error_trace.append,
            )
        )

        ctrl.start_bangumi_search("slow")
        assert slow_entered.wait(timeout=2.0)
        ctrl.start_bangumi_search("fast")
        # Wait for "fast" to complete before releasing "slow"
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and (ctrl.search_state.loading or len(ctrl.search_state.results) != 1):
            time.sleep(0.01)
        assert ctrl.search_state.query == "fast"
        assert len(ctrl.search_state.results) == 1

        release_slow.set()
        assert ctrl.wait_for_idle(timeout=3.0) is True
        assert ctrl.search_state.query == "fast"
        assert len(ctrl.search_state.results) == 1
        assert search_trace[-1] == ("fast", False, 1)

        # 2. Late cancel after extract_subject_glossary() returns must clear running/is_busy cleanly!
        ctrl.start_bangumi_extract(777)
        assert ctrl.wait_for_idle(timeout=3.0) is True
        assert ctrl.is_busy is False
        assert ctrl.import_state.running is False
        assert ctrl.import_state.stage == "cancelled"
        assert import_trace[-1] == (False, "cancelled", "")

        # 3. DB persistence exception must clear running/is_busy cleanly and report error instead of hanging!
        with patch.object(GlossaryStore, "bulk_merge_entries", side_effect=RuntimeError("disk full simulated")):
            ctrl.start_bangumi_extract(888)
            assert ctrl.wait_for_idle(timeout=3.0) is True
        assert ctrl.is_busy is False
        assert ctrl.import_state.running is False
        assert ctrl.import_state.stage == "error"
        assert "disk full simulated" in ctrl.import_state.error
        assert any("disk full simulated" in msg for msg in error_trace)
    finally:
        store.close(checkpoint=True)


# =============================================================================
# Isolated Offscreen Qt GUI Verification (Responsive Layout, Focus Rings & E2E)
# =============================================================================


def _exec_gui_case_in_subprocess(func_name: str, tmp_path: Path) -> None:
    runner = (
        "import importlib.util, os, pathlib, sys\n"
        "os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')\n"
        "os.environ.setdefault('WIELD_QUIET', '1')\n"
        "try:\n"
        "    import PySide6.QtWidgets\n"
        "except ImportError as exc:\n"
        "    msg = str(exc)\n"
        "    if sys.platform.startswith('linux') and ('libEGL.so.1' in msg or 'libGL.so.1' in msg):\n"
        "        print(f'headless Linux runner lacks OpenGL/EGL shared library required by PySide6: {msg}')\n"
        f"        raise SystemExit({_SKIP_NO_EGL_EXIT_CODE})\n"
        "    raise\n"
        "spec = importlib.util.spec_from_file_location('_wield_glossary_hub_gui_child', sys.argv[1])\n"
        "assert spec is not None and spec.loader is not None\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "getattr(mod, sys.argv[2])(pathlib.Path(sys.argv[3]))\n"
    )
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env["WIELD_QUIET"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONUTF8"] = "1"
    proc = subprocess.run(
        [sys.executable, "-B", "-c", runner, str(Path(__file__).resolve()), func_name, str(tmp_path)],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0,
        timeout=60.0,
        check=False,
    )
    if proc.returncode == _SKIP_NO_EGL_EXIT_CODE and sys.platform.startswith("linux"):
        pytest.skip(proc.stdout.strip() or "headless Linux runner lacks EGL for PySide6")
    if proc.returncode != 0:
        detail = "\n".join(part for part in (proc.stdout.strip(), proc.stderr.strip()) if part)
        pytest.fail(f"Isolated GUI test {func_name} exited with {proc.returncode}:\n{detail}")


def _gui_case_glossary_hub_offscreen_e2e(tmp_path: Path) -> None:
    from PySide6.QtCore import QCoreApplication, Qt
    from PySide6.QtWidgets import QApplication

    from wield.platform import NullWindowChromeBackend
    from wield.tools.glossary_hub.main_panel import COL_ENABLED, COL_SOURCE, COL_TARGET
    from wield.tools.glossary_hub.module import GlossaryHubModule
    from wield.ui_kit.theme import WieldTheme
    from wield.workbench.main_dock import MainDockWindow

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    app = cast(QApplication, app)

    paths = _make_paths(tmp_path)
    store = GlossaryStore(paths.workspace / "workspace.db")
    copied: list[str] = []
    opened_dirs: list[Path] = []
    changed_ticks: list[int] = []

    theme = WieldTheme(mode="dark", chrome_backend=NullWindowChromeBackend())
    theme.apply_to_application(app)
    dock = MainDockWindow(theme=theme, chrome_backend=NullWindowChromeBackend(), backdrop="none")

    mod_ref: list[GlossaryHubModule] = []
    client = BangumiApiClient(
        privacy_lock_getter=lambda: mod_ref[0].controller.privacy_lock if mod_ref else False,
        inner_transport=_build_mock_bangumi_transport(),
    )
    module = GlossaryHubModule(
        glossary_store=store,
        paths=paths,
        theme=theme,
        config=WieldConfig(privacy_lock=False),
        bangumi_client=client,
        clipboard_copier=copied.append,
        directory_opener=opened_dirs.append,
        name_prompter=lambda _t, _l, default: (f"{default}-改名", True),
        delete_confirmer=lambda _t, _b: True,
    )
    mod_ref.append(module)
    module.glossaries_changed.connect(lambda: changed_ticks.append(1))

    try:
        module.register_on(dock, position="top")
        dock.activate_module("glossary_hub")
        dock.resize(1280, 800)
        dock.show()
        QCoreApplication.processEvents()

        assert "glossary_hub" in dock.registered_module_ids()
        assert module.main_panel.privacy_banner.isVisibleTo(module.main_panel) is False

        # 1. Search Bangumi via UI bar
        module.main_panel.bangumi_input.setText("BanG")
        module.main_panel.import_button.click()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            QCoreApplication.processEvents()
            if module.main_panel.search_results_list.count() == 2:
                break
            time.sleep(0.02)
        assert module.main_panel.search_results_list.count() == 2
        assert module.main_panel.search_results_box.isVisibleTo(module.main_panel) is True

        # 2. Extract subject #100 directly via UI input
        module.main_panel.bangumi_input.setText("bgm.tv/subject/100")
        module.main_panel.import_button.click()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            QCoreApplication.processEvents()
            if module.main_panel.entries_table.rowCount() == 3:
                break
            time.sleep(0.02)
        assert module.main_panel.entries_table.rowCount() == 3
        assert module.left_sidebar.list_widget.count() == 1
        assert len(changed_ticks) >= 1

        # 3. Inline edit target_term, empty source_term restore guard, & toggle enabled checkbox
        src_item = module.main_panel.entries_table.item(1, COL_SOURCE)
        assert src_item is not None
        orig_src = src_item.text()
        src_item.setText("   ")
        QCoreApplication.processEvents()
        assert src_item.text() == orig_src

        tgt_item = module.main_panel.entries_table.item(1, COL_TARGET)
        assert tgt_item is not None
        tgt_item.setText("高松灯（精校）")
        QCoreApplication.processEvents()
        assert "高松灯（精校）" in module.right_sidebar.preview_edit.toPlainText()

        chk_item = module.main_panel.entries_table.item(0, COL_ENABLED)
        assert chk_item is not None
        chk_item.setCheckState(Qt.CheckState.Unchecked)
        QCoreApplication.processEvents()
        assert "已启用 2 / 3 条" in module.right_sidebar.stats_label.text()

        # 4. Category filter pill & search filter
        module.main_panel.category_pill("seiyuu").click()
        QCoreApplication.processEvents()
        assert module.main_panel.entries_table.rowCount() == 1
        module.main_panel.category_pill("all").click()
        QCoreApplication.processEvents()
        assert module.main_panel.entries_table.rowCount() == 3

        # 5. Live preview across all 4 formats + injectable copy + file export + open dir
        for idx in range(module.right_sidebar.format_combo.count()):
            module.right_sidebar.format_combo.setCurrentIndex(idx)
            QCoreApplication.processEvents()
            assert module.right_sidebar.preview_edit.toPlainText().strip() != ""

        module.right_sidebar.copy_button.click()
        QCoreApplication.processEvents()
        assert len(copied) == 1 and copied[0] != ""

        module.right_sidebar.export_file_requested.emit("json")
        QCoreApplication.processEvents()
        assert list((paths.documents / "exports").glob("*.json"))

        module.right_sidebar.open_dir_button.click()
        QCoreApplication.processEvents()
        assert opened_dirs == [paths.documents / "exports"]

        # 6. Privacy Lock banner shows immediately & disables online import CTA
        dock.set_privacy_lock(True, emit_signal=True)
        QCoreApplication.processEvents()
        assert module.controller.privacy_lock is True
        assert module.main_panel.privacy_banner.isVisibleTo(module.main_panel) is True
        assert module.main_panel.import_button.isEnabled() is False
        dock.set_privacy_lock(False, emit_signal=True)
        QCoreApplication.processEvents()

        # 7. Responsive non-overlap & non-clipping check across 1280x800, 1100x720, and 960x640
        for win_w, win_h in ((1280, 800), (1100, 720), (960, 640)):
            dock.resize(win_w, win_h)
            for _ in range(3):
                QCoreApplication.processEvents()
            mp_rect = module.main_panel.rect()
            for widget in (
                module.main_panel.bangumi_input,
                module.main_panel.import_button,
                module.main_panel.search_input,
                module.main_panel.add_entry_button,
                module.main_panel.select_all_button,
                module.main_panel.deselect_all_button,
                module.main_panel.entries_table,
            ):
                assert widget.isVisibleTo(module.main_panel) is True
                top_left = widget.mapTo(module.main_panel, widget.rect().topLeft())
                box = widget.rect().translated(top_left)
                assert mp_rect.contains(box), f"{win_w}x{win_h}: {widget.objectName()} clipped: {box} not in {mp_rect}"
            # Verify toolbar widgets on the same row do not intersect
            row_widgets = (
                module.main_panel.search_input,
                module.main_panel.add_entry_button,
                module.main_panel.select_all_button,
                module.main_panel.deselect_all_button,
            )
            rects = [w.rect().translated(w.mapTo(module.main_panel, w.rect().topLeft())) for w in row_widgets]
            for i in range(len(rects)):
                for j in range(i + 1, len(rects)):
                    assert not rects[i].intersects(rects[j]), (
                        f"{win_w}x{win_h}: overlap between {row_widgets[i].objectName()} "
                        f"and {row_widgets[j].objectName()}"
                    )

        # 8. Focus rings (`2px solid`) present across dark, light, and high-contrast themes
        for mode in ("dark", "light"):
            theme.set_mode(mode, app=app)
            QCoreApplication.processEvents()
            for pane in (module.left_sidebar, module.main_panel, module.right_sidebar):
                qss = pane.styleSheet()
                assert ":focus" in qss
                assert "2px solid" in qss

        class _HcBackend(NullWindowChromeBackend):
            def is_high_contrast(self) -> bool:
                return True

        hc_theme = WieldTheme(mode="dark", chrome_backend=_HcBackend())
        assert hc_theme.high_contrast is True
        hc_module = GlossaryHubModule(
            glossary_store=store,
            paths=paths,
            theme=hc_theme,
            clipboard_copier=copied.append,
        )
        for pane in (hc_module.left_sidebar, hc_module.main_panel, hc_module.right_sidebar):
            qss = pane.styleSheet()
            assert ":focus" in qss
            assert "2px solid" in qss
        hc_module.shutdown()
    finally:
        module.shutdown()
        dock.force_close()
        store.close(checkpoint=True)


@pytest.mark.gui
def test_glossary_hub_offscreen_gui_e2e(tmp_path: Path) -> None:
    """Run full offscreen Qt GUI verification for `glossary_hub` in an isolated child process."""
    _exec_gui_case_in_subprocess("_gui_case_glossary_hub_offscreen_e2e", tmp_path)
    assert "PySide6" not in sys.modules
