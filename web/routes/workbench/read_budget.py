"""FIFO admission for costly, independent materialized read snapshots."""

import threading
from collections import OrderedDict, deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from threading import Event, Lock
from typing import Deque, Optional
from typing import OrderedDict as OrderedDictType

from core.models.workbench_command import WorkbenchCommandRejected

_MAX_TRACKED_LANES = 512
_SUPERSEDED_MESSAGE = "筛选条件已更新，前一次读取已取消。"


class _SlotThreadState(threading.local):
    holding_slot: bool = False


_THREAD_STATE = _SlotThreadState()


@dataclass(eq=False)
class _Waiter:
    lane: Optional[str]
    seq: Optional[int] = None
    event: Event = field(default_factory=Event)
    superseded: bool = False


class ReadBudget:
    def __init__(self, capacity: int):
        self._available = capacity
        self._lock = Lock()
        self._waiting: Deque[_Waiter] = deque()
        self._seq: int = 0
        self._latest_lane_seq: OrderedDictType[str, int] = OrderedDict()

    def _register_lane_locked(self, lane: str) -> int:
        self._seq += 1
        seq = self._seq
        self._latest_lane_seq[lane] = seq
        self._latest_lane_seq.move_to_end(lane)
        if self._waiting:
            kept: Deque[_Waiter] = deque()
            for waiter in self._waiting:
                if waiter.lane == lane and waiter.seq is not None and waiter.seq < seq:
                    waiter.superseded = True
                    waiter.event.set()
                else:
                    kept.append(waiter)
            self._waiting = kept
        if len(self._latest_lane_seq) > _MAX_TRACKED_LANES:
            active_lanes = {w.lane for w in self._waiting if w.lane}
            for old_lane in list(self._latest_lane_seq):
                if len(self._latest_lane_seq) <= _MAX_TRACKED_LANES:
                    break
                if old_lane != lane and old_lane not in active_lanes:
                    del self._latest_lane_seq[old_lane]
        return seq

    def register_lane(self, lane: Optional[str]) -> Optional[int]:
        if not lane:
            return None
        with self._lock:
            return self._register_lane_locked(lane)

    def is_lane_superseded(self, lane: Optional[str], lane_seq: Optional[int]) -> bool:
        if not lane or lane_seq is None:
            return False
        with self._lock:
            return self._latest_lane_seq.get(lane, 0) > lane_seq

    def _release_locked(self) -> None:
        if self._waiting:
            next_waiter = self._waiting.popleft()
            next_waiter.event.set()
        else:
            self._available += 1

    @contextmanager
    def slot(self, lane: Optional[str] = None, *, lane_seq: Optional[int] = None):
        if _THREAD_STATE.holding_slot:
            raise RuntimeError("Nested ReadBudget.slot() acquisition is forbidden")
        ticket: Optional[_Waiter] = None
        with self._lock:
            if lane:
                if lane_seq is None:
                    effective_seq: Optional[int] = self._register_lane_locked(lane)
                else:
                    if self._latest_lane_seq.get(lane, 0) > lane_seq:
                        raise WorkbenchCommandRejected("request_superseded", _SUPERSEDED_MESSAGE, 499)
                    effective_seq = lane_seq
            else:
                effective_seq = None
            if self._available > 0:
                self._available -= 1
            else:
                ticket = _Waiter(lane, effective_seq)
                self._waiting.append(ticket)
        if ticket is not None:
            ticket.event.wait()
            if ticket.superseded:
                raise WorkbenchCommandRejected("request_superseded", _SUPERSEDED_MESSAGE, 499)
        _THREAD_STATE.holding_slot = True
        try:
            yield
        finally:
            _THREAD_STATE.holding_slot = False
            with self._lock:
                self._release_locked()


# Plan-derived views queue on bounded slot pools so short read transactions do not stretch under GIL contention.
PLAN_READ_SLOTS = ReadBudget(2)
FIELD_READ_SLOTS = ReadBudget(2)
