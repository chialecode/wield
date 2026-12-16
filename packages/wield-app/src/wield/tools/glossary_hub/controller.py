"""Pure-Python framework-agnostic controller for Wield's Glossary Hub (`glossary_hub`).

Strictly zero `PySide6` imports so glossary CRUD, Bangumi API v0 search/extraction,
Privacy Lock enforcement, multi-subject deduplicated merging, clipboard export, and
atomic file export are 100% testable headlessly on Linux & Windows CI.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
import contextlib
from dataclasses import dataclass
from pathlib import Path
import re
import threading
from typing import Literal

from wield.core.config import ConfigManager, NetworkConfig, WieldConfig
from wield.core.glossary_store import GlossaryStore, MergeEntriesResult, resolve_glossary_store_db_path
from wield.core.paths import WieldPaths, atomic_write_text
from wield.media.bangumi_client import (
    BangumiApiClient,
    BangumiCancelledError,
    BangumiClientError,
    BangumiExtractProgress,
    parse_bangumi_subject_input,
)
from wield.media.network import OfflinePrivacyBlockedError
from wield.sdk.glossary_types import (
    DEFAULT_ASR_HOTWORDS_MAX_CHARS,
    BangumiExtractOptions,
    BangumiSubjectSummary,
    GlossaryCategory,
    GlossaryEntry,
    GlossaryExportFormat,
    GlossarySet,
    build_asr_hotwords_prompt,
    format_glossary_csv,
    format_glossary_json,
    format_glossary_llm_compact,
    format_glossary_llm_markdown,
    format_glossary_llm_yaml,
    format_glossary_tsv,
)

ExportFileKind = Literal["md", "json", "csv", "tsv"]

PRIVACY_LOCK_BANNER_TEXT = (
    "纯离线隐私锁已开启：Bangumi 在线搜索与提取已物理阻断（0 字节外发），本地术语库编辑、绑定与导出仍可离线使用。"
)
PRIVACY_LOCK_BLOCKED_ERROR = "纯离线隐私锁已开启，已阻断 Bangumi 外网请求（0 字节外发）；关闭隐私锁后即可在线提取。"

_FILENAME_UNSAFE_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_ALIAS_SPLIT_RE = re.compile(r"[、，,;；]+")
_WINDOWS_RESERVED_FILENAMES: frozenset[str] = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


@dataclass(frozen=True, slots=True)
class GlossaryHubSummary:
    """Aggregate statistics displayed in the left sidebar footer."""

    glossary_count: int = 0
    total_entry_count: int = 0
    enabled_entry_count: int = 0
    active_glossary_entry_count: int = 0
    active_glossary_enabled_count: int = 0


@dataclass(frozen=True, slots=True)
class GlossarySearchState:
    """Snapshot of Bangumi keyword search state."""

    query: str = ""
    loading: bool = False
    results: tuple[BangumiSubjectSummary, ...] = ()
    error: str = ""


@dataclass(frozen=True, slots=True)
class GlossaryImportState:
    """Snapshot of Bangumi subject extraction and merge progress."""

    running: bool = False
    subject_id: int | None = None
    target_glossary_id: str | None = None
    stage: str = ""
    completed: int = 0
    total: int = 0
    message: str = ""
    error: str = ""
    warnings: tuple[str, ...] = ()
    last_merge: MergeEntriesResult | None = None


@dataclass(frozen=True, slots=True)
class GlossaryHubListener:
    """Optional observer callbacks subscribed by `GlossaryHubQtBridge` or tests."""

    on_glossaries_changed: Callable[[], None] | None = None
    on_entries_changed: Callable[[str | None], None] | None = None
    on_search_updated: Callable[[GlossarySearchState], None] | None = None
    on_import_updated: Callable[[GlossaryImportState], None] | None = None
    on_privacy_lock_changed: Callable[[bool], None] | None = None
    on_notice: Callable[[str], None] | None = None
    on_error: Callable[[str], None] | None = None


def format_reading_aliases_cell(reading: str, aliases: Sequence[str]) -> str:
    """Render `reading` and `aliases` into a single editable table cell (`读音 | 别名1、别名2`)."""
    r = " ".join(reading.split())
    clean_aliases = [" ".join(a.split()) for a in aliases if " ".join(a.split())]
    if r and clean_aliases:
        return f"{r} | {'、'.join(clean_aliases)}"
    if r:
        return r
    if clean_aliases:
        return "、".join(clean_aliases)
    return ""


def parse_reading_aliases_cell(raw_text: str) -> tuple[str, tuple[str, ...]]:
    """Parse an edited `读音与别名` cell back into `(reading, aliases)`.

    - If `|` (or `｜`) is present: left part is `reading`, right part is split into `aliases`.
    - If multiple items separated by `、` / `,` / `，` / `;` without `|`: treated as `aliases`
      (empty `reading`).
    - Otherwise a single token without separator is stored as `reading`.
    """
    cleaned = raw_text.replace("｜", "|").strip()
    if not cleaned:
        return "", ()
    if "|" in cleaned:
        left, _, right = cleaned.partition("|")
        reading = " ".join(left.split())
        aliases = tuple(part.strip() for part in _ALIAS_SPLIT_RE.split(right) if part.strip())
        return reading, aliases
    parts = [part.strip() for part in _ALIAS_SPLIT_RE.split(cleaned) if part.strip()]
    if len(parts) > 1:
        return "", tuple(parts)
    return " ".join(cleaned.split()), ()


def sanitize_export_filename(name: str, fallback: str = "glossary") -> str:
    """Convert a glossary display name into a safe cross-platform filename stem."""
    cleaned = _FILENAME_UNSAFE_RE.sub("_", name.strip()).strip(". _")
    cleaned = cleaned[:80].strip(". _")
    if not cleaned:
        return fallback
    head = cleaned.split(".", 1)[0].strip().upper()
    if head in _WINDOWS_RESERVED_FILENAMES:
        prefix = "glossary_"
        cleaned = f"{prefix}{cleaned}"[:80].strip(". _")
    return cleaned or fallback


class GlossaryHubController:
    """Headless orchestrator for Glossary Hub CRUD, Bangumi API v0 import, clipboard, and exports."""

    def __init__(
        self,
        *,
        glossary_store: GlossaryStore,
        paths: WieldPaths,
        config_manager: ConfigManager | None = None,
        config: WieldConfig | None = None,
        bangumi_client: BangumiApiClient | None = None,
        access_token_getter: Callable[[], str] | None = None,
        clipboard_copier: Callable[[str], None] | None = None,
    ) -> None:
        self._store = glossary_store
        self._store_owner_thread_id: int = threading.get_ident()
        self._store_db_path: Path | None = resolve_glossary_store_db_path(glossary_store)
        self._paths = paths
        self._config_manager = config_manager
        self._config: WieldConfig = (
            config.model_copy(deep=True)
            if config is not None
            else (config_manager.load() if config_manager is not None else WieldConfig())
        )
        self._lock = threading.RLock()
        self._privacy_lock: bool = bool(self._config.privacy_lock)
        self._network_config: NetworkConfig = self._config.network.model_copy(deep=True)
        self._clipboard_copier = clipboard_copier
        self._access_token_getter = access_token_getter

        self._bangumi_client: BangumiApiClient = (
            bangumi_client
            if bangumi_client is not None
            else BangumiApiClient(
                privacy_lock_getter=lambda: self.privacy_lock,
                network_config_getter=self._get_network_config,
                access_token_getter=access_token_getter,
            )
        )

        self._selected_glossary_id: str | None = None
        existing = self._store.list_glossaries()
        if existing:
            self._selected_glossary_id = existing[0].glossary_id

        self._search_state = GlossarySearchState()
        self._import_state = GlossaryImportState()
        self._search_cancel: threading.Event | None = None
        self._import_cancel: threading.Event | None = None
        self._search_thread: threading.Thread | None = None
        self._import_thread: threading.Thread | None = None
        self._worker_threads: list[threading.Thread] = []
        self._listeners: list[GlossaryHubListener] = []

    # ------------------------------------------------------------------
    # Properties & Listener Registration
    # ------------------------------------------------------------------

    @property
    def store(self) -> GlossaryStore:
        return self._store

    @property
    def paths(self) -> WieldPaths:
        return self._paths

    @property
    def export_dir(self) -> Path:
        return self._paths.documents / "exports"

    @property
    def privacy_lock(self) -> bool:
        with self._lock:
            return self._privacy_lock

    @property
    def selected_glossary_id(self) -> str | None:
        with self._lock:
            return self._selected_glossary_id

    @property
    def search_state(self) -> GlossarySearchState:
        with self._lock:
            return self._search_state

    @property
    def import_state(self) -> GlossaryImportState:
        with self._lock:
            return self._import_state

    @property
    def is_busy(self) -> bool:
        with self._lock:
            return bool(self._search_state.loading or self._import_state.running)

    def _get_network_config(self) -> NetworkConfig:
        with self._lock:
            return self._network_config.model_copy(deep=True)

    @contextlib.contextmanager
    def _borrow_store(self):
        """Yield a thread-safe `GlossaryStore` handle for the calling thread.

        For on-disk SQLite WAL databases, background worker threads open a short-lived
        connection closed without checkpointing. For `:memory:` databases, reuses
        `self._store` directly (callers using `:memory:` with background Bangumi workers
        must construct the store with `check_same_thread=False`).
        """
        if threading.get_ident() == self._store_owner_thread_id or self._store_db_path is None:
            yield self._store
            return
        worker_store = GlossaryStore(self._store_db_path)
        try:
            yield worker_store
        finally:
            worker_store.close(checkpoint=False)

    def add_listener(self, listener: GlossaryHubListener) -> Callable[[], None]:
        with self._lock:
            self._listeners.append(listener)

        def _unsubscribe() -> None:
            with self._lock:
                with contextlib.suppress(ValueError):
                    self._listeners.remove(listener)

        return _unsubscribe

    def _snapshot_listeners(self) -> list[GlossaryHubListener]:
        with self._lock:
            return list(self._listeners)

    def _emit_glossaries_changed(self) -> None:
        for listener in self._snapshot_listeners():
            if listener.on_glossaries_changed is not None:
                listener.on_glossaries_changed()

    def _emit_entries_changed(self, glossary_id: str | None) -> None:
        for listener in self._snapshot_listeners():
            if listener.on_entries_changed is not None:
                listener.on_entries_changed(glossary_id)

    def _emit_search_updated(self, state: GlossarySearchState) -> None:
        for listener in self._snapshot_listeners():
            if listener.on_search_updated is not None:
                listener.on_search_updated(state)

    def _emit_import_updated(self, state: GlossaryImportState) -> None:
        for listener in self._snapshot_listeners():
            if listener.on_import_updated is not None:
                listener.on_import_updated(state)

    def _emit_privacy_lock_changed(self, enabled: bool) -> None:
        for listener in self._snapshot_listeners():
            if listener.on_privacy_lock_changed is not None:
                listener.on_privacy_lock_changed(enabled)

    def _emit_notice(self, message: str) -> None:
        for listener in self._snapshot_listeners():
            if listener.on_notice is not None:
                listener.on_notice(message)

    def _emit_error(self, message: str) -> None:
        for listener in self._snapshot_listeners():
            if listener.on_error is not None:
                listener.on_error(message)

    # ------------------------------------------------------------------
    # Privacy Lock & Network Config Synchronization
    # ------------------------------------------------------------------

    def set_privacy_lock(self, enabled: bool) -> None:
        flag = bool(enabled)
        changed = False
        with self._lock:
            if self._privacy_lock != flag:
                self._privacy_lock = flag
                changed = True
            self._config.privacy_lock = flag
        if flag:
            self.cancel_bangumi_tasks()
        if changed:
            self._emit_privacy_lock_changed(flag)

    def reload_config(self, cfg: WieldConfig | None = None) -> WieldConfig:
        loaded = (
            cfg.model_copy(deep=True)
            if cfg is not None
            else (self._config_manager.load() if self._config_manager is not None else self._config)
        )
        prev_lock = self.privacy_lock
        with self._lock:
            self._config = loaded
            self._network_config = loaded.network.model_copy(deep=True)
            self._privacy_lock = bool(loaded.privacy_lock)
        if self._privacy_lock:
            self.cancel_bangumi_tasks()
        if prev_lock != self._privacy_lock:
            self._emit_privacy_lock_changed(self._privacy_lock)
        return loaded

    # ------------------------------------------------------------------
    # Glossary Set & Entry CRUD
    # ------------------------------------------------------------------

    def list_glossaries(self) -> list[GlossarySet]:
        with self._borrow_store() as store:
            return store.list_glossaries()

    def get_glossary(self, glossary_id: str) -> GlossarySet | None:
        with self._borrow_store() as store:
            return store.get_glossary(glossary_id)

    def summary(self) -> GlossaryHubSummary:
        glossaries = self.list_glossaries()
        total_entries = sum(g.entry_count for g in glossaries)
        enabled_entries = sum(g.enabled_entry_count for g in glossaries)
        active_id = self.selected_glossary_id
        active_total = 0
        active_enabled = 0
        for g in glossaries:
            if g.glossary_id == active_id:
                active_total = g.entry_count
                active_enabled = g.enabled_entry_count
                break
        return GlossaryHubSummary(
            glossary_count=len(glossaries),
            total_entry_count=total_entries,
            enabled_entry_count=enabled_entries,
            active_glossary_entry_count=active_total,
            active_glossary_enabled_count=active_enabled,
        )

    def select_glossary(self, glossary_id: str | None) -> str | None:
        with self._lock:
            self._selected_glossary_id = glossary_id
        self._emit_entries_changed(glossary_id)
        return glossary_id

    def create_glossary(
        self,
        name: str,
        *,
        description: str = "",
        source_language: str = "ja",
        target_language: str = "zh-CN",
    ) -> GlossarySet:
        with self._borrow_store() as store:
            created = store.create_glossary(
                name,
                description=description,
                source_language=source_language,
                target_language=target_language,
            )
        with self._lock:
            self._selected_glossary_id = created.glossary_id
        self._emit_glossaries_changed()
        self._emit_entries_changed(created.glossary_id)
        return created

    def rename_glossary(self, glossary_id: str, new_name: str) -> GlossarySet:
        with self._borrow_store() as store:
            updated = store.rename_glossary(glossary_id, new_name)
        self._emit_glossaries_changed()
        return updated

    def delete_glossary(self, glossary_id: str) -> bool:
        with self._borrow_store() as store:
            deleted = store.delete_glossary(glossary_id)
            remaining = store.list_glossaries()
        if deleted:
            with self._lock:
                if self._selected_glossary_id == glossary_id:
                    self._selected_glossary_id = remaining[0].glossary_id if remaining else None
                next_selected = self._selected_glossary_id
            self._emit_glossaries_changed()
            self._emit_entries_changed(next_selected)
        return deleted

    def list_entries(
        self,
        glossary_id: str | None = None,
        *,
        category: GlossaryCategory | str | None = None,
        search_query: str = "",
        only_enabled: bool = False,
    ) -> list[GlossaryEntry]:
        gid = glossary_id if glossary_id is not None else self.selected_glossary_id
        if not gid:
            return []
        with self._borrow_store() as store:
            return store.list_entries(
                gid,
                category=category,
                only_enabled=only_enabled,
                search_query=search_query,
            )

    def add_entry(
        self,
        glossary_id: str,
        *,
        source_term: str,
        category: GlossaryCategory | str = GlossaryCategory.CUSTOM,
        reading: str = "",
        target_term: str = "",
        aliases: Sequence[str] = (),
        notes: str = "",
        enabled: bool = True,
    ) -> GlossaryEntry:
        with self._borrow_store() as store:
            entry = store.add_entry(
                glossary_id,
                source_term=source_term,
                category=category,
                reading=reading,
                target_term=target_term,
                aliases=aliases,
                notes=notes,
                enabled=enabled,
            )
        self._emit_glossaries_changed()
        self._emit_entries_changed(glossary_id)
        return entry

    def update_entry(
        self,
        entry_id: str,
        *,
        category: GlossaryCategory | str | None = None,
        source_term: str | None = None,
        reading: str | None = None,
        target_term: str | None = None,
        aliases: Sequence[str] | None = None,
        notes: str | None = None,
        enabled: bool | None = None,
    ) -> GlossaryEntry:
        with self._borrow_store() as store:
            entry = store.update_entry(
                entry_id,
                category=category,
                source_term=source_term,
                reading=reading,
                target_term=target_term,
                aliases=aliases,
                notes=notes,
                enabled=enabled,
            )
        self._emit_glossaries_changed()
        self._emit_entries_changed(entry.glossary_id)
        return entry

    def set_entry_enabled(self, entry_id: str, enabled: bool) -> GlossaryEntry:
        return self.update_entry(entry_id, enabled=bool(enabled))

    def set_all_entries_enabled(
        self,
        glossary_id: str,
        enabled: bool,
        *,
        category: GlossaryCategory | str | None = None,
    ) -> int:
        with self._borrow_store() as store:
            affected = store.set_all_entries_enabled(glossary_id, enabled, category=category)
        self._emit_glossaries_changed()
        self._emit_entries_changed(glossary_id)
        return affected

    def delete_entry(self, entry_id: str) -> bool:
        with self._borrow_store() as store:
            existing = store.get_entry(entry_id)
            if existing is None:
                return False
            deleted = store.delete_entry(entry_id)
            gid = existing.glossary_id
        if deleted:
            self._emit_glossaries_changed()
            self._emit_entries_changed(gid)
        return deleted

    # ------------------------------------------------------------------
    # Bangumi Search & Background Cancellable Extraction
    # ------------------------------------------------------------------

    def submit_bangumi_input(
        self,
        raw_input: str,
        *,
        target_glossary_id: str | None = None,
        merge_into_selected: bool = False,
        options: BangumiExtractOptions | None = None,
    ) -> str:
        """Route user input to direct Bangumi extraction (URL/ID) or keyword search.

        Returns `"blocked"`, `"empty"`, `"extract"`, or `"search"`.
        """
        cleaned = raw_input.strip()
        if not cleaned:
            return "empty"
        if self.privacy_lock:
            self._emit_error(PRIVACY_LOCK_BLOCKED_ERROR)
            blocked_search = GlossarySearchState(
                query=cleaned, loading=False, results=(), error=PRIVACY_LOCK_BLOCKED_ERROR
            )
            with self._lock:
                self._search_state = blocked_search
            self._emit_search_updated(blocked_search)
            return "blocked"

        subject_id, keyword = parse_bangumi_subject_input(cleaned)
        if subject_id is not None:
            eff_target = target_glossary_id
            if eff_target is None and merge_into_selected:
                eff_target = self.selected_glossary_id
            self.start_bangumi_extract(subject_id, target_glossary_id=eff_target, options=options)
            return "extract"

        self.start_bangumi_search(keyword)
        return "search"

    def _commit_search_state(
        self,
        cancel_ev: threading.Event,
        state: GlossarySearchState,
        *,
        error_message: str | None = None,
    ) -> bool:
        """Atomically update search state and notify listeners iff `cancel_ev` is still active."""
        with self._lock:
            if self._search_cancel is not cancel_ev:
                return False
            self._search_state = state
        self._emit_search_updated(state)
        if error_message:
            self._emit_error(error_message)
        return True

    def _commit_import_state(
        self,
        cancel_ev: threading.Event,
        state: GlossaryImportState,
        *,
        selected_glossary_id: str | None = None,
        emit_glossaries: bool = False,
        emit_entries_gid: str | None = None,
        notice_message: str | None = None,
        error_message: str | None = None,
    ) -> bool:
        """Atomically update import state and notify listeners iff `cancel_ev` is still active."""
        with self._lock:
            if self._import_cancel is not cancel_ev:
                return False
            if selected_glossary_id is not None:
                self._selected_glossary_id = selected_glossary_id
            self._import_state = state
        if emit_glossaries:
            self._emit_glossaries_changed()
        if emit_entries_gid is not None:
            self._emit_entries_changed(emit_entries_gid)
        self._emit_import_updated(state)
        if notice_message:
            self._emit_notice(notice_message)
        if error_message:
            self._emit_error(error_message)
        return True

    def start_bangumi_search(
        self,
        keyword: str,
        *,
        subject_types: Sequence[int] = (2, 3, 4),
        limit: int = 10,
    ) -> None:
        cleaned = keyword.strip()
        if not cleaned:
            return
        if self.privacy_lock:
            state = GlossarySearchState(query=cleaned, loading=False, results=(), error=PRIVACY_LOCK_BLOCKED_ERROR)
            with self._lock:
                self._search_state = state
            self._emit_search_updated(state)
            self._emit_error(PRIVACY_LOCK_BLOCKED_ERROR)
            return

        with self._lock:
            if self._search_cancel is not None:
                self._search_cancel.set()
            cancel_ev = threading.Event()
            self._search_cancel = cancel_ev
            loading_state = GlossarySearchState(query=cleaned, loading=True, results=(), error="")
            self._search_state = loading_state

        self._emit_search_updated(loading_state)

        def _worker() -> None:
            try:
                results = self._bangumi_client.search_subjects(
                    cleaned,
                    subject_types=subject_types,
                    limit=limit,
                    cancel_event=cancel_ev,
                )
            except BangumiCancelledError:
                self._commit_search_state(
                    cancel_ev,
                    GlossarySearchState(query=cleaned, loading=False, results=(), error=""),
                )
                return
            except OfflinePrivacyBlockedError:
                self._commit_search_state(
                    cancel_ev,
                    GlossarySearchState(
                        query=cleaned,
                        loading=False,
                        results=(),
                        error=PRIVACY_LOCK_BLOCKED_ERROR,
                    ),
                    error_message=PRIVACY_LOCK_BLOCKED_ERROR,
                )
                return
            except (BangumiClientError, ValueError) as exc:
                self._commit_search_state(
                    cancel_ev,
                    GlossarySearchState(query=cleaned, loading=False, results=(), error=str(exc)),
                    error_message=f"Bangumi 搜索失败：{exc}",
                )
                return
            except Exception as exc:
                self._commit_search_state(
                    cancel_ev,
                    GlossarySearchState(query=cleaned, loading=False, results=(), error=str(exc)),
                    error_message=f"Bangumi 搜索异常：{exc}",
                )
                return

            if cancel_ev.is_set():
                self._commit_search_state(
                    cancel_ev,
                    GlossarySearchState(query=cleaned, loading=False, results=(), error=""),
                )
                return

            self._commit_search_state(
                cancel_ev,
                GlossarySearchState(query=cleaned, loading=False, results=tuple(results), error=""),
            )

        thread = threading.Thread(target=_worker, name="wield-bangumi-search", daemon=True)
        with self._lock:
            self._search_thread = thread
            self._worker_threads = [t for t in self._worker_threads if t.is_alive()]
            self._worker_threads.append(thread)
        thread.start()

    def clear_search_results(self) -> None:
        with self._lock:
            if self._search_cancel is not None:
                self._search_cancel.set()
            self._search_cancel = None
            cleared = GlossarySearchState()
            self._search_state = cleared
        self._emit_search_updated(cleared)

    def start_bangumi_extract(
        self,
        subject_id: int,
        *,
        target_glossary_id: str | None = None,
        options: BangumiExtractOptions | None = None,
    ) -> None:
        sid = int(subject_id)
        if sid <= 0:
            self._emit_error(f"无效的 Bangumi 条目 ID：{subject_id}")
            return
        if self.privacy_lock:
            blocked = GlossaryImportState(
                running=False,
                subject_id=sid,
                target_glossary_id=target_glossary_id,
                stage="blocked",
                error=PRIVACY_LOCK_BLOCKED_ERROR,
            )
            with self._lock:
                self._import_state = blocked
            self._emit_import_updated(blocked)
            self._emit_error(PRIVACY_LOCK_BLOCKED_ERROR)
            return

        opts = options if options is not None else BangumiExtractOptions()
        with self._lock:
            if self._import_cancel is not None:
                self._import_cancel.set()
            cancel_ev = threading.Event()
            self._import_cancel = cancel_ev
            initial = GlossaryImportState(
                running=True,
                subject_id=sid,
                target_glossary_id=target_glossary_id,
                stage="work",
                completed=0,
                total=1,
                message=f"正在准备提取 Bangumi 条目 #{sid}...",
            )
            self._import_state = initial
        self._emit_import_updated(initial)

        def _on_progress(prog: BangumiExtractProgress) -> None:
            if cancel_ev.is_set():
                return
            self._commit_import_state(
                cancel_ev,
                GlossaryImportState(
                    running=True,
                    subject_id=sid,
                    target_glossary_id=target_glossary_id,
                    stage=prog.stage,
                    completed=prog.completed,
                    total=prog.total,
                    message=prog.message,
                ),
            )

        def _worker() -> None:
            cancelled_state = GlossaryImportState(
                running=False,
                subject_id=sid,
                target_glossary_id=target_glossary_id,
                stage="cancelled",
                message="已取消 Bangumi 专有名词提取",
            )
            try:
                extracted = self._bangumi_client.extract_subject_glossary(
                    sid,
                    options=opts,
                    on_progress=_on_progress,
                    cancel_event=cancel_ev,
                )
            except BangumiCancelledError:
                self._commit_import_state(cancel_ev, cancelled_state)
                return
            except OfflinePrivacyBlockedError:
                self._commit_import_state(
                    cancel_ev,
                    GlossaryImportState(
                        running=False,
                        subject_id=sid,
                        target_glossary_id=target_glossary_id,
                        stage="blocked",
                        error=PRIVACY_LOCK_BLOCKED_ERROR,
                    ),
                    error_message=PRIVACY_LOCK_BLOCKED_ERROR,
                )
                return
            except (BangumiClientError, ValueError) as exc:
                self._commit_import_state(
                    cancel_ev,
                    GlossaryImportState(
                        running=False,
                        subject_id=sid,
                        target_glossary_id=target_glossary_id,
                        stage="error",
                        error=str(exc),
                    ),
                    error_message=f"Bangumi 提取失败：{exc}",
                )
                return
            except Exception as exc:
                self._commit_import_state(
                    cancel_ev,
                    GlossaryImportState(
                        running=False,
                        subject_id=sid,
                        target_glossary_id=target_glossary_id,
                        stage="error",
                        error=str(exc),
                    ),
                    error_message=f"Bangumi 提取异常：{exc}",
                )
                return

            if cancel_ev.is_set():
                self._commit_import_state(cancel_ev, cancelled_state)
                return

            try:
                with self._borrow_store() as store:
                    eff_gid = target_glossary_id
                    if eff_gid and store.get_glossary(eff_gid) is None:
                        eff_gid = None
                    if not eff_gid:
                        title = extracted.subject.name_cn or extracted.subject.name or f"Bangumi #{sid}"
                        created = store.create_glossary(
                            title,
                            description=f"Bangumi 条目 #{sid} 自动提取术语集",
                            source_language="ja",
                            target_language="zh-CN",
                            source_provider="bangumi",
                            source_refs=(f"bgm:subject:{sid}",),
                        )
                        eff_gid = created.glossary_id
                    merge_res = store.bulk_merge_entries(
                        eff_gid,
                        extracted.entries,
                        source_refs=(f"bgm:subject:{sid}",),
                        source_provider="bangumi",
                    )
            except Exception as exc:
                self._commit_import_state(
                    cancel_ev,
                    GlossaryImportState(
                        running=False,
                        subject_id=sid,
                        target_glossary_id=target_glossary_id,
                        stage="error",
                        error=f"写入术语库失败：{exc}",
                    ),
                    error_message=f"写入术语库失败：{exc}",
                )
                return

            if cancel_ev.is_set():
                self._commit_import_state(cancel_ev, cancelled_state)
                return

            msg = (
                f"已提取「{extracted.subject.display_title}」："
                f"新增 {merge_res.added} 条，更新 {merge_res.updated} 条，跳过重复 {merge_res.skipped} 条"
            )
            done = GlossaryImportState(
                running=False,
                subject_id=sid,
                target_glossary_id=eff_gid,
                stage="done",
                completed=1,
                total=1,
                message=msg,
                warnings=extracted.warnings,
                last_merge=merge_res,
            )
            self._commit_import_state(
                cancel_ev,
                done,
                selected_glossary_id=eff_gid,
                emit_glossaries=True,
                emit_entries_gid=eff_gid,
                notice_message=msg,
            )

        thread = threading.Thread(target=_worker, name=f"wield-bangumi-extract-{sid}", daemon=True)
        with self._lock:
            self._import_thread = thread
            self._worker_threads = [t for t in self._worker_threads if t.is_alive()]
            self._worker_threads.append(thread)
        thread.start()

    def cancel_bangumi_tasks(self) -> None:
        """Signal any active Bangumi search or extraction worker to stop promptly."""
        with self._lock:
            if self._search_cancel is not None:
                self._search_cancel.set()
            if self._import_cancel is not None:
                self._import_cancel.set()

    def wait_for_idle(self, timeout: float = 5.0) -> bool:
        """Wait until all spawned background Bangumi search and extraction threads finish."""
        with self._lock:
            candidates = list(self._worker_threads)
            for extra in (self._search_thread, self._import_thread):
                if extra is not None and extra not in candidates:
                    candidates.append(extra)
            threads = [t for t in candidates if t.is_alive()]
        for thread in threads:
            if thread is not threading.current_thread():
                thread.join(timeout=timeout)
        with self._lock:
            self._worker_threads = [t for t in self._worker_threads if t.is_alive()]
        return all(not t.is_alive() for t in threads)

    # ------------------------------------------------------------------
    # Export & Injectable Clipboard Helpers
    # ------------------------------------------------------------------

    def render_export(
        self,
        glossary_id: str | None,
        fmt: GlossaryExportFormat,
        *,
        only_enabled: bool = True,
        asr_max_chars: int = DEFAULT_ASR_HOTWORDS_MAX_CHARS,
    ) -> str:
        """Render the specified glossary into LLM Markdown/YAML/Compact, ASR hotwords, JSON, CSV, or TSV."""
        gid = glossary_id if glossary_id is not None else self.selected_glossary_id
        if not gid:
            return ""
        with self._borrow_store() as store:
            gset = store.get_glossary(gid)
            if gset is None:
                return ""
            entries = store.list_entries(gid, only_enabled=only_enabled)

        if fmt == "llm_markdown":
            return format_glossary_llm_markdown(entries, glossary_name=gset.name, only_enabled=only_enabled)
        if fmt == "llm_yaml":
            return format_glossary_llm_yaml(entries, glossary_name=gset.name, only_enabled=only_enabled)
        if fmt == "llm_compact":
            return format_glossary_llm_compact(entries, only_enabled=only_enabled)
        if fmt == "asr_hotwords":
            return build_asr_hotwords_prompt(entries, max_chars=asr_max_chars, only_enabled=only_enabled)
        if fmt == "json":
            return format_glossary_json(entries, glossary=gset, only_enabled=only_enabled)
        if fmt == "csv":
            return format_glossary_csv(entries, only_enabled=only_enabled)
        if fmt == "tsv":
            return format_glossary_tsv(entries, only_enabled=only_enabled)
        raise ValueError(f"Unsupported glossary export format: {fmt!r}")

    def copy_export(
        self,
        glossary_id: str | None,
        fmt: GlossaryExportFormat,
        *,
        only_enabled: bool = True,
    ) -> str:
        """Render `fmt` and pass it to the injected `clipboard_copier` without touching OS clipboard in tests."""
        text = self.render_export(glossary_id, fmt, only_enabled=only_enabled)
        if text and self._clipboard_copier is not None:
            self._clipboard_copier(text)
        return text

    def export_to_file(
        self,
        glossary_id: str | None,
        file_kind: ExportFileKind,
        *,
        output_path: Path | None = None,
        only_enabled: bool = True,
    ) -> Path:
        """Atomically export a glossary to `<documents>/exports/<slug>.<ext>` (`.md`/`.json`/`.csv`/`.tsv`)."""
        gid = glossary_id if glossary_id is not None else self.selected_glossary_id
        if not gid:
            raise ValueError("No glossary selected for export")
        with self._borrow_store() as store:
            gset = store.get_glossary(gid)
        if gset is None:
            raise KeyError(f"Unknown glossary_id: {gid!r}")

        fmt_map: dict[ExportFileKind, tuple[GlossaryExportFormat, str]] = {
            "md": ("llm_markdown", ".md"),
            "json": ("json", ".json"),
            "csv": ("csv", ".csv"),
            "tsv": ("tsv", ".tsv"),
        }
        if file_kind not in fmt_map:
            raise ValueError(f"Unsupported export file kind: {file_kind!r}")
        export_fmt, suffix = fmt_map[file_kind]
        content = self.render_export(gid, export_fmt, only_enabled=only_enabled)

        if output_path is not None:
            target = Path(output_path)
        else:
            out_dir = self.export_dir
            out_dir.mkdir(parents=True, exist_ok=True)
            stem = sanitize_export_filename(gset.name, fallback=gid.replace(":", "_"))
            target = out_dir / f"{stem}{suffix}"

        atomic_write_text(target, content)
        self._emit_notice(f"已导出术语集至：{target.name}")
        return target


__all__ = [
    "ExportFileKind",
    "GlossaryHubController",
    "GlossaryHubListener",
    "GlossaryHubSummary",
    "GlossaryImportState",
    "GlossarySearchState",
    "PRIVACY_LOCK_BANNER_TEXT",
    "PRIVACY_LOCK_BLOCKED_ERROR",
    "format_reading_aliases_cell",
    "parse_reading_aliases_cell",
    "sanitize_export_filename",
]
