"""Concurrency, FIFO ordering and BaseException safety for ReadBudget."""

from __future__ import annotations

import threading
import time
from typing import List

from web.routes.workbench.read_budget import ReadBudget


def _wait_queued_count(budget: ReadBudget, expected: int, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with budget._lock:
            if len(budget._waiting) == expected:
                return
        time.sleep(0.002)
    with budget._lock:
        assert len(budget._waiting) == expected


def test_read_budget_strict_fifo_prevents_barging(monkeypatch):
    budget = ReadBudget(1)
    order: List[str] = []
    errors: List[BaseException] = []
    barge_entered = threading.Event()
    first_holder_release = threading.Event()
    w0_handed_off = threading.Event()
    allow_w0_enter = threading.Event()
    orig_wait = threading.Event.wait
    w0_event_id = None

    def patched_wait(self, timeout=None):
        result = orig_wait(self, timeout)
        if w0_event_id is not None and id(self) == w0_event_id:
            w0_handed_off.set()
            assert allow_w0_enter.wait(5)
        return result

    monkeypatch.setattr(threading.Event, "wait", patched_wait)

    def holder() -> None:
        try:
            with budget.slot():
                barge_entered.set()
                assert first_holder_release.wait(5)
        except BaseException as exc:
            errors.append(exc)

    def waiter(name: str) -> None:
        try:
            with budget.slot():
                order.append(name)
        except BaseException as exc:
            errors.append(exc)

    holder_thread = threading.Thread(target=holder, daemon=True)
    holder_thread.start()
    assert barge_entered.wait(5)
    waiter_threads: List[threading.Thread] = []
    for idx in range(5):
        t = threading.Thread(target=waiter, args=(f"w{idx}",), daemon=True)
        t.start()
        waiter_threads.append(t)
        _wait_queued_count(budget, idx + 1)
    with budget._lock:
        w0_event_id = id(budget._waiting[0].event)

    # Release holder so ownership is handed off to w0 while w0 has not yet woken up,
    # then let a late-arriving barger attempt slot() — it must queue behind w1..w4, never steal w0's slot.
    first_holder_release.set()
    holder_thread.join(timeout=5)
    assert not holder_thread.is_alive()
    assert w0_handed_off.wait(5)
    barger_thread = threading.Thread(target=waiter, args=("barger",), daemon=True)
    barger_thread.start()
    _wait_queued_count(budget, 5)
    allow_w0_enter.set()

    for t in (*waiter_threads, barger_thread):
        t.join(timeout=5)
        assert not t.is_alive()

    assert errors == []
    assert order == ["w0", "w1", "w2", "w3", "w4", "barger"]
    assert budget._available == 1 and not budget._waiting


def test_read_budget_200_threads_no_starvation_no_leak_and_bounded_concurrency():
    budget = ReadBudget(2)
    barrier = threading.Barrier(200)
    active_lock = threading.Lock()
    active = 0
    peak = 0
    completed = 0
    errors: List[BaseException] = []

    def task() -> None:
        nonlocal active, peak, completed
        try:
            barrier.wait(timeout=10)
            with budget.slot():
                with active_lock:
                    active += 1
                    if active > peak:
                        peak = active
                time.sleep(0.0005)
                with active_lock:
                    active -= 1
                    completed += 1
        except BaseException as exc:
            with active_lock:
                errors.append(exc)

    threads = [threading.Thread(target=task, daemon=True) for _ in range(200)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)
        assert not t.is_alive()

    assert errors == []
    assert completed == 200
    assert peak <= 2
    assert budget._available == 2
    assert not budget._waiting
