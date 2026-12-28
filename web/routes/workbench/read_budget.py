"""Bounded semaphore admission for costly, independent materialized read snapshots."""

import threading
from contextlib import contextmanager
from typing import Iterator


class _SlotThreadState(threading.local):
    holding_slot: bool = False


_THREAD_STATE = _SlotThreadState()


class ReadBudget:
    def __init__(self, capacity: int) -> None:
        self._semaphore = threading.Semaphore(capacity)

    @contextmanager
    def slot(self) -> Iterator[None]:
        if _THREAD_STATE.holding_slot:
            raise RuntimeError("Nested ReadBudget.slot() acquisition is forbidden")
        self._semaphore.acquire()
        _THREAD_STATE.holding_slot = True
        try:
            yield
        finally:
            _THREAD_STATE.holding_slot = False
            self._semaphore.release()


# Plan-derived views queue on bounded slot pools so short read transactions do not stretch under GIL contention.
PLAN_READ_SLOTS = ReadBudget(2)
FIELD_READ_SLOTS = ReadBudget(2)
