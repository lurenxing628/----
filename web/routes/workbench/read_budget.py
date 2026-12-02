"""FIFO admission for costly, independent materialized read snapshots."""

from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from threading import Event, Lock
from typing import Deque, Optional

from core.models.workbench_command import WorkbenchCommandRejected


@dataclass(eq=False)
class _Waiter:
    lane: Optional[str]
    event: Event = field(default_factory=Event)
    superseded: bool = False


class ReadBudget:
    def __init__(self, capacity: int):
        self._available = capacity
        self._lock = Lock()
        self._waiting: Deque[_Waiter] = deque()

    def _release_locked(self) -> None:
        if self._waiting:
            next_waiter = self._waiting.popleft()
            next_waiter.event.set()
        else:
            self._available += 1

    @contextmanager
    def slot(self, lane: Optional[str] = None):
        ticket: Optional[_Waiter] = None
        with self._lock:
            if lane and self._waiting:
                for waiter in self._waiting:
                    if waiter.lane == lane:
                        waiter.superseded = True
                        self._waiting.remove(waiter)
                        waiter.event.set()
                        break
            if self._available > 0:
                self._available -= 1
            else:
                ticket = _Waiter(lane)
                self._waiting.append(ticket)
        if ticket is not None:
            ticket.event.wait()
            if ticket.superseded:
                raise WorkbenchCommandRejected("request_superseded", "筛选条件已更新，前一次读取已取消。", 499)
        try:
            yield
        finally:
            with self._lock:
                self._release_locked()


# Plan-derived views (dashboard, field tasks) queue on their own bounded slot pool:
# bounded concurrency keeps short read transactions from stretching under GIL contention.
PLAN_READ_SLOTS = ReadBudget(2)
