"""Asyncio Server-Sent Events (SSE) broadcaster for `GET /internal/events`."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncIterator
import json
import threading

from wield.gateway.telemetry import utc_now_iso
from wield.sdk.events import GatewayEvent, GatewayEventKind, GatewayEventPayload


def format_sse_event(event: GatewayEvent) -> str:
    """Serialize a `GatewayEvent` into a standard UTF-8 SSE frame."""
    data = json.dumps(event.to_dict(), ensure_ascii=False, separators=(",", ":"))
    return f"id: {event.sequence}\nevent: {event.event_type}\ndata: {data}\n\n"


def format_sse_comment(comment: str = "keepalive") -> str:
    """Serialize an SSE comment line used for keepalive heartbeats."""
    cleaned = comment.replace("\r", " ").replace("\n", " ").strip()
    return f": {cleaned}\n\n"


class _Subscriber:
    __slots__ = ("loop", "queue")

    def __init__(self, loop: asyncio.AbstractEventLoop, queue: asyncio.Queue[GatewayEvent | None]) -> None:
        self.loop = loop
        self.queue = queue


def _push_nonblocking(queue: asyncio.Queue[GatewayEvent | None], item: GatewayEvent | None) -> None:
    if queue.full():
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            pass
    try:
        queue.put_nowait(item)
    except asyncio.QueueFull:
        pass


class EventSubscription:
    """Timeout-safe SSE subscription handle backed by an `asyncio.Queue`."""

    def __init__(
        self,
        bus: GatewayEventBus,
        subscriber: _Subscriber,
        replay: list[GatewayEvent],
        *,
        last_event_id: int | None,
        closed_initially: bool = False,
    ) -> None:
        self._bus = bus
        self._subscriber = subscriber
        self._replay: deque[GatewayEvent] = deque(replay)
        self._last_sent_seq = last_event_id if last_event_id is not None else 0
        self._closed = closed_initially

    async def next_event(self, *, timeout: float | None = None) -> tuple[bool, GatewayEvent | None]:
        """Return `(timed_out, event)`. When `event is None` and `timed_out is False`, stream ended."""
        while self._replay:
            ev = self._replay.popleft()
            if ev.sequence > self._last_sent_seq:
                self._last_sent_seq = ev.sequence
                return False, ev

        if self._closed:
            return False, None

        while True:
            try:
                if timeout is None:
                    item = await self._subscriber.queue.get()
                else:
                    item = await asyncio.wait_for(self._subscriber.queue.get(), timeout=timeout)
            except TimeoutError:
                return True, None
            if item is None:
                self._closed = True
                return False, None
            if item.sequence <= self._last_sent_seq:
                continue
            self._last_sent_seq = item.sequence
            return False, item

    def close(self) -> None:
        if not self._closed:
            self._closed = True
        self._bus._unsubscribe(self._subscriber)


DEFAULT_EVENT_BUS_MAX_HISTORY = 1024
DEFAULT_EVENT_BUS_MAX_QUEUE_SIZE = 4096


class GatewayEventBus:
    """Thread-safe in-memory pub/sub bus with bounded `Last-Event-ID` replay for SSE clients."""

    def __init__(self, *, channel: str = "wield-sandbox", max_history: int = DEFAULT_EVENT_BUS_MAX_HISTORY) -> None:
        self._channel = channel
        self._lock = threading.RLock()
        self._sequence = 0
        self._history: deque[GatewayEvent] = deque(maxlen=max(1, max_history))
        self._subscribers: set[_Subscriber] = set()
        self._closed = False

    @property
    def current_sequence(self) -> int:
        with self._lock:
            return self._sequence

    @property
    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)

    def _unsubscribe(self, subscriber: _Subscriber) -> None:
        with self._lock:
            self._subscribers.discard(subscriber)

    def publish(
        self,
        event_type: GatewayEventKind | str,
        payload: GatewayEventPayload,
        *,
        timestamp_utc: str | None = None,
    ) -> GatewayEvent:
        """Publish a `GatewayEvent` to history and all active SSE subscribers."""
        with self._lock:
            self._sequence += 1
            event = GatewayEvent(
                event_type=str(event_type),
                timestamp_utc=timestamp_utc or utc_now_iso(),
                sequence=self._sequence,
                channel=self._channel,
                payload=payload,
            )
            self._history.append(event)
            subs = list(self._subscribers)

        try:
            current_loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None

        for sub in subs:
            if sub.loop.is_closed():
                continue
            if current_loop is sub.loop:
                _push_nonblocking(sub.queue, event)
            else:
                try:
                    sub.loop.call_soon_threadsafe(_push_nonblocking, sub.queue, event)
                except RuntimeError:
                    pass
        return event

    def open_subscription(
        self,
        *,
        last_event_id: int | None = None,
        max_queue_size: int = DEFAULT_EVENT_BUS_MAX_QUEUE_SIZE,
    ) -> EventSubscription:
        """Synchronously register an SSE subscriber before yielding so zero live events are missed."""
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[GatewayEvent | None] = asyncio.Queue(maxsize=max(1, max_queue_size))
        subscriber = _Subscriber(loop=loop, queue=queue)

        with self._lock:
            replay = [ev for ev in self._history if last_event_id is not None and ev.sequence > last_event_id]
            if self._closed:
                return EventSubscription(
                    self,
                    subscriber,
                    replay,
                    last_event_id=last_event_id,
                    closed_initially=True,
                )
            self._subscribers.add(subscriber)

        return EventSubscription(self, subscriber, replay, last_event_id=last_event_id)

    async def subscribe(
        self,
        *,
        last_event_id: int | None = None,
        max_queue_size: int = DEFAULT_EVENT_BUS_MAX_QUEUE_SIZE,
    ) -> AsyncIterator[GatewayEvent]:
        """Yield buffered replay events (when `last_event_id` is given) followed by live events."""
        sub = self.open_subscription(last_event_id=last_event_id, max_queue_size=max_queue_size)
        try:
            while True:
                _, event = await sub.next_event()
                if event is None:
                    break
                yield event
        finally:
            sub.close()

    def close(self) -> None:
        """Signal all active SSE subscribers to terminate cleanly."""
        with self._lock:
            self._closed = True
            subs = list(self._subscribers)
            self._subscribers.clear()

        try:
            current_loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None

        for sub in subs:
            if sub.loop.is_closed():
                continue
            if current_loop is sub.loop:
                _push_nonblocking(sub.queue, None)
            else:
                try:
                    sub.loop.call_soon_threadsafe(_push_nonblocking, sub.queue, None)
                except RuntimeError:
                    pass
