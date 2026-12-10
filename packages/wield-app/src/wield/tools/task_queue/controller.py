"""Pure-Python controller and DTOs for Wield's unified Background Task Queue (`task_queue`).

Maintains strict zero-cross-tool-import DAG hygiene: `WieldDesktopShell` injects snapshot
providers and action callbacks connecting `SubtitleStudioController` and `ModelHubController`
without `task_queue` importing either tool package directly.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
import threading
from typing import Literal

TaskCategory = Literal["asr", "download"]
TaskItemState = Literal["running", "queued", "completed", "failed", "cancelled"]
TaskQueueFilter = Literal["all", "running", "queued", "completed", "failed"]

TASK_FILTER_ENTRIES: tuple[tuple[TaskQueueFilter, str], ...] = (
    ("all", "全部任务"),
    ("running", "进行中"),
    ("queued", "等待队列"),
    ("completed", "已完成"),
    ("failed", "失败与已取消"),
)

_STATE_LABELS_ZH: dict[TaskItemState, str] = {
    "running": "进行中",
    "queued": "等待中",
    "completed": "已完成",
    "failed": "失败",
    "cancelled": "已取消",
}

_CATEGORY_LABELS_ZH: dict[TaskCategory, str] = {
    "asr": "字幕识别",
    "download": "模型下载",
}


def task_state_label_zh(state: TaskItemState) -> str:
    return _STATE_LABELS_ZH.get(state, str(state))


def task_category_label_zh(category: TaskCategory) -> str:
    return _CATEGORY_LABELS_ZH.get(category, str(category))


@dataclass(frozen=True, slots=True)
class TaskQueueItem:
    """Normalized immutable view model for one running, queued, or finished background task."""

    task_id: str
    category: TaskCategory
    state: TaskItemState
    title: str
    subtitle: str = ""
    detail: str = ""
    progress_ratio: float = 0.0
    media_key: str | None = None
    asset_id: str | None = None
    queue_index: int | None = None
    can_cancel: bool = False
    can_remove: bool = False
    can_reorder: bool = False
    can_retry: bool = False
    can_open: bool = False
    updated_at: str = ""


@dataclass(frozen=True, slots=True)
class TaskQueueSnapshot:
    """Aggregate snapshot of all tracked background tasks and summary counters."""

    items: tuple[TaskQueueItem, ...] = ()
    running_count: int = 0
    queued_count: int = 0
    completed_count: int = 0
    failed_count: int = 0
    asr_running_count: int = 0
    asr_queued_count: int = 0
    download_active_count: int = 0
    queue_paused: bool = False
    pausing_draining: bool = False

    @property
    def total_active_badge_count(self) -> int:
        """Total pending + running tasks surfaced on `GlobalStatusBar` (`后台: N`)."""
        return self.running_count + self.queued_count

    def count_for_filter(self, flt: TaskQueueFilter) -> int:
        if flt == "all":
            return len(self.items)
        if flt == "running":
            return self.running_count
        if flt == "queued":
            return self.queued_count
        if flt == "completed":
            return self.completed_count
        return self.failed_count


@dataclass(slots=True)
class TaskQueueActions:
    """Host-wired callbacks bridging `TaskQueueController` to owning modules cleanly."""

    snapshot_provider: Callable[[], Sequence[TaskQueueItem]] | None = None
    cancel_task: Callable[[TaskQueueItem], bool] | None = None
    remove_queued_tasks: Callable[[Sequence[TaskQueueItem]], int] | None = None
    move_queued_task: Callable[[TaskQueueItem, int | None, int], bool] | None = None
    clear_queued_tasks: Callable[[], int] | None = None
    cancel_all_tasks: Callable[[], None] | None = None
    retry_task: Callable[[TaskQueueItem], bool] | None = None
    open_task_target: Callable[[TaskQueueItem], None] | None = None
    clear_history: Callable[[], None] | None = None
    is_queue_paused: Callable[[], bool] | None = None
    pause_queue: Callable[[bool], bool] | None = None
    resume_queue: Callable[[], bool] | None = None


def build_task_queue_snapshot(
    items: Sequence[TaskQueueItem],
    *,
    queue_paused: bool = False,
) -> TaskQueueSnapshot:
    """Aggregate normalized items into a `TaskQueueSnapshot`."""
    ordered = tuple(items)
    running = 0
    queued = 0
    completed = 0
    failed = 0
    asr_running = 0
    asr_queued = 0
    dl_active = 0
    for item in ordered:
        if item.state == "running":
            running += 1
            if item.category == "asr":
                asr_running += 1
            elif item.category == "download":
                dl_active += 1
        elif item.state == "queued":
            queued += 1
            if item.category == "asr":
                asr_queued += 1
            elif item.category == "download":
                dl_active += 1
        elif item.state == "completed":
            completed += 1
        else:
            failed += 1
    paused_flag = bool(queue_paused)
    return TaskQueueSnapshot(
        items=ordered,
        running_count=running,
        queued_count=queued,
        completed_count=completed,
        failed_count=failed,
        asr_running_count=asr_running,
        asr_queued_count=asr_queued,
        download_active_count=dl_active,
        queue_paused=paused_flag,
        pausing_draining=paused_flag and asr_running > 0,
    )


class TaskQueueController:
    """Thread-safe pure-Python controller backing `TaskQueueModule`."""

    def __init__(self, actions: TaskQueueActions | None = None) -> None:
        self._lock = threading.RLock()
        self._actions = actions if actions is not None else TaskQueueActions()
        self._snapshot = TaskQueueSnapshot()
        self._listeners: list[Callable[[TaskQueueSnapshot], None]] = []

    def set_actions(self, actions: TaskQueueActions) -> None:
        with self._lock:
            self._actions = actions
        self.refresh()

    @property
    def snapshot(self) -> TaskQueueSnapshot:
        with self._lock:
            return self._snapshot

    def add_listener(self, cb: Callable[[TaskQueueSnapshot], None]) -> Callable[[], None]:
        with self._lock:
            self._listeners.append(cb)

        def _unsub() -> None:
            with self._lock:
                if cb in self._listeners:
                    self._listeners.remove(cb)

        return _unsub

    def _notify(self, snap: TaskQueueSnapshot) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for cb in listeners:
            cb(snap)

    def refresh(self) -> TaskQueueSnapshot:
        with self._lock:
            provider = self._actions.snapshot_provider
            paused_getter = self._actions.is_queue_paused
        raw_items: Sequence[TaskQueueItem] = provider() if provider is not None else ()
        is_paused = bool(paused_getter()) if paused_getter is not None else False
        snap = build_task_queue_snapshot(raw_items, queue_paused=is_paused)
        with self._lock:
            self._snapshot = snap
        self._notify(snap)
        return snap

    def filtered_items(
        self,
        *,
        state_filter: TaskQueueFilter = "all",
        query: str = "",
    ) -> list[TaskQueueItem]:
        """Return snapshot items filtered by category state and case-insensitive substring query."""
        snap = self.snapshot
        needle = query.strip().lower()
        out: list[TaskQueueItem] = []
        for item in snap.items:
            if state_filter == "running" and item.state != "running":
                continue
            if state_filter == "queued" and item.state != "queued":
                continue
            if state_filter == "completed" and item.state != "completed":
                continue
            if state_filter == "failed" and item.state not in {"failed", "cancelled"}:
                continue
            if needle:
                haystack = f"{item.title} {item.subtitle} {item.detail}".lower()
                if needle not in haystack:
                    continue
            out.append(item)
        return out

    def cancel_task(self, item: TaskQueueItem) -> bool:
        with self._lock:
            fn = self._actions.cancel_task
        if fn is None:
            return False
        ok = bool(fn(item))
        self.refresh()
        return ok

    def remove_queued_tasks(self, items: Sequence[TaskQueueItem]) -> int:
        with self._lock:
            fn = self._actions.remove_queued_tasks
        if fn is None:
            return 0
        removed = int(fn(items))
        self.refresh()
        return removed

    def move_queued_task(
        self,
        item: TaskQueueItem,
        *,
        target_index: int | None = None,
        delta: int = 0,
    ) -> bool:
        with self._lock:
            fn = self._actions.move_queued_task
        if fn is None:
            return False
        moved = bool(fn(item, target_index, delta))
        self.refresh()
        return moved

    def clear_queued_tasks(self) -> int:
        with self._lock:
            fn = self._actions.clear_queued_tasks
        if fn is None:
            return 0
        cleared = int(fn())
        self.refresh()
        return cleared

    def cancel_all_tasks(self) -> None:
        with self._lock:
            fn = self._actions.cancel_all_tasks
        if fn is not None:
            fn()
        self.refresh()

    def retry_task(self, item: TaskQueueItem) -> bool:
        with self._lock:
            fn = self._actions.retry_task
        if fn is None:
            return False
        ok = bool(fn(item))
        self.refresh()
        return ok

    def open_task_target(self, item: TaskQueueItem) -> None:
        with self._lock:
            fn = self._actions.open_task_target
        if fn is not None:
            fn(item)

    def clear_history(self) -> None:
        with self._lock:
            fn = self._actions.clear_history
        if fn is not None:
            fn()
        self.refresh()

    def pause_queue(self, *, stop_current: bool = False) -> bool:
        with self._lock:
            fn = self._actions.pause_queue
        if fn is None:
            return False
        ok = bool(fn(bool(stop_current)))
        self.refresh()
        return ok

    def resume_queue(self) -> bool:
        with self._lock:
            fn = self._actions.resume_queue
        if fn is None:
            return False
        ok = bool(fn())
        self.refresh()
        return ok

    def toggle_queue_pause(self) -> bool:
        with self._lock:
            paused_getter = self._actions.is_queue_paused
            cached_paused = self._snapshot.queue_paused
        currently_paused = bool(paused_getter()) if paused_getter is not None else cached_paused
        if currently_paused:
            return self.resume_queue()
        return self.pause_queue(stop_current=False)
