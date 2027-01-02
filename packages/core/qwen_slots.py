"""Single-loop admission for the shared llama.cpp endpoint. No message data is queued here."""

from __future__ import annotations

import asyncio
import math
import sqlite3
import time
from collections import Counter, defaultdict, deque
from dataclasses import dataclass, field

PRIORITY = {"judge": 0, "sticker": 1, "url": 2}
WAIT_LIMIT = {"judge": 6.0, "sticker": 11.0, "url": 3.0}
RESERVE = {"judge": 4.0, "sticker": 9.0, "url": 12.0}


def effective_limit(controls, maximum):
    """The worker deployment is always the hard ceiling, including after a restart."""
    if not isinstance(controls, dict):
        return 1
    value = controls.get("concurrency", maximum)
    return min(maximum, value) if type(value) is int and value > 0 else 1


@dataclass(eq=False)
class _Waiter:
    task: str
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    cancelled: bool = False


class QwenSlots:
    """All modifications of the order, counters, and wakeups happen without an await."""

    def __init__(self, owner):
        self.owner = owner
        self.running = Counter()
        self.waiters: list[_Waiter] = []
        self.durations = defaultdict(lambda: deque(maxlen=64))

    @property
    def waiting(self):
        return dict(Counter(w.task for w in self.waiters))

    @property
    def full(self):
        maximum = self.owner.settings.local_llm_max_concurrency
        if not self.owner.active or self.owner.active >= maximum:
            return self.owner.active >= maximum
        # Read again at admission. A lower cap drains active work without cancelling it.
        try:
            controls = self.owner.db.get_state("chat_controls", str(self.owner.settings.bot_qq), {})
        except (ValueError, sqlite3.Error):
            return True
        return self.owner.active >= effective_limit(controls, maximum)

    def reserve(self, task):
        values = self.durations.get(task)
        if values and len(values) >= 5:
            p95 = sorted(values)[math.ceil(len(values) * 0.95) - 1]
            return max(RESERVE[task], p95)
        return RESERVE[task]

    def _wake(self):
        if self.waiters and not self.full:
            self.waiters[0].ready.set()

    def _start(self, task):
        self.owner.active += 1
        self.running[task] += 1

    def try_now(self, task):
        if self.full or self.waiters:
            return False
        self._start(task)
        return True

    def release(self, task):
        self.owner.active -= 1
        self.running[task] -= 1
        if not self.running[task]:
            del self.running[task]
        self._wake()

    def close(self):
        for waiter in self.waiters:
            waiter.cancelled = True
            waiter.ready.set()

    async def acquire(self, task, trace):
        if self.try_now(task):
            return ""
        # Only interactive requests have an in-memory wait budget. Background
        # jobs retain their own durable queue and never double-queue here.
        if task not in PRIORITY or "deadline" not in trace or not (self.running or self.waiters):
            return "busy"
        start = time.monotonic()
        until = min(start + WAIT_LIMIT[task], trace["deadline"] - self.reserve(task))
        waiter = _Waiter(task)
        self.waiters.append(waiter)
        self.waiters.sort(key=lambda w: PRIORITY[w.task])  # stable FIFO within a priority
        result = "cancelled"
        try:
            while True:
                if waiter.cancelled:
                    raise asyncio.CancelledError
                if not trace["allowed"]():
                    result = "revoked"
                    return result
                remaining = until - time.monotonic()
                if remaining <= 0:
                    result = "timeout"
                    return "queue_timeout"
                if self.waiters[0] is waiter and not self.full:
                    self._start(task)
                    result = "acquired"
                    return ""
                waiter.ready.clear()
                try:
                    async with asyncio.timeout(min(remaining, 0.5)):
                        await waiter.ready.wait()
                except TimeoutError:
                    pass
        finally:
            self.waiters.remove(waiter)
            trace.setdefault("waits", []).append((result, (time.monotonic() - start) * 1000))
            self._wake()
