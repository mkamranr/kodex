"""In-process event bus. Persists non-ephemeral events as the audit trail and fans out to subscribers."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any

from kodex.security.redaction import Redactor
from kodex.sessions.store import SessionStore
from kodex.shared.events import EPHEMERAL_EVENTS, Event

Subscriber = Callable[[Event], Awaitable[None] | None]


class EventBus:
    def __init__(self, store: SessionStore | None, redact: Redactor):
        self.store = store
        self.redact = redact
        self._subs: list[Subscriber] = []

    def subscribe(self, fn: Subscriber) -> Callable[[], None]:
        self._subs.append(fn)
        return lambda: self._subs.remove(fn) if fn in self._subs else None

    def queue(self, maxsize: int = 10_000) -> tuple[asyncio.Queue[Event], Callable[[], None]]:
        q: asyncio.Queue[Event] = asyncio.Queue(maxsize)

        def put(ev: Event) -> None:
            try:
                q.put_nowait(ev)
            except asyncio.QueueFull:
                pass
        return q, self.subscribe(put)

    async def publish(self, ev: Event) -> None:
        if self.store is not None and ev.session_id and ev.type not in EPHEMERAL_EVENTS:
            data = _redact_obj(ev.data, self.redact)
            self.store.append_event(ev.session_id, ev.type.value, data, turn_id=ev.turn_id, agent=ev.agent, ts=ev.ts)
        for fn in list(self._subs):
            try:
                r = fn(ev)
                if asyncio.iscoroutine(r):
                    await r
            except Exception:  # noqa: BLE001 - a broken renderer must not kill the agent
                pass


def _redact_obj(obj: Any, redact: Redactor) -> Any:
    if isinstance(obj, str):
        return redact(obj)
    if isinstance(obj, dict):
        return {k: _redact_obj(v, redact) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact_obj(v, redact) for v in obj]
    try:
        json.dumps(obj)
        return obj
    except TypeError:
        return redact(str(obj))
