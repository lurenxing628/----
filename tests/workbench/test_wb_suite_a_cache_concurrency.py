"""WorkbenchReadCache singleflight 并发安全与失败不缓存契约。"""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from typing import Any, Callable, List, Sequence, Tuple, TypeVar

import pytest

from web.api_responses import encode_json_bytes
from web.read_cache import CachedValue, WorkbenchReadCache
from web.routes.workbench.read_budget import ReadBudget

_ResT = TypeVar("_ResT")


def _as_is(loaded):
    return loaded


def _run_daemon_threads(tasks: Sequence[Callable[[], _ResT]], *, timeout: float = 10.0) -> List[_ResT]:
    results: List[Any] = [None] * len(tasks)
    errors: List[Tuple[int, BaseException]] = []
    err_lock = threading.Lock()

    def _run(idx: int, fn: Callable[[], _ResT]) -> None:
        try:
            results[idx] = fn()
        except BaseException as exc:
            with err_lock:
                errors.append((idx, exc))

    threads = [threading.Thread(target=_run, args=(idx, fn), daemon=True) for idx, fn in enumerate(tasks)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=timeout)
        assert not t.is_alive(), "daemon worker thread timed out"
    assert errors == [], f"unexpected worker errors: {errors!r}"
    return results


def test_singleflight_50_concurrent_requests_compute_once_and_encode_outside_slot():
    cache = WorkbenchReadCache()
    budget = ReadBudget(2)
    barrier = threading.Barrier(50)
    compute_calls = 0
    encode_calls = 0
    in_slot = False
    in_tx = False
    encoded_while_holding = []

    @contextmanager
    def open_snapshot():
        nonlocal in_tx
        in_tx = True
        try:
            yield "ctx"
        finally:
            in_tx = False

    orig_slot = budget.slot

    @contextmanager
    def tracked_slot():
        nonlocal in_slot
        with orig_slot():
            in_slot = True
            try:
                yield
            finally:
                in_slot = False

    budget.slot = tracked_slot  # type: ignore[method-assign]

    def compute(_ctx: str, _pub: Callable[[Any], None]) -> dict:
        nonlocal compute_calls
        compute_calls += 1
        time.sleep(0.03)
        return {"value": 99}

    def encode(raw: dict) -> CachedValue[bytes]:
        nonlocal encode_calls
        encode_calls += 1
        encoded_while_holding.append((in_slot, in_tx))
        return CachedValue.encoded_bytes(encode_json_bytes(raw))

    def worker() -> bytes:
        barrier.wait(timeout=10)
        return cache.get_or_compute(
            ("k", 1),
            slot_budget=budget,
            open_snapshot=open_snapshot,
            read_actual_key=lambda _ctx: ("k", 1),
            load=compute,
            project=_as_is,
            encode=encode,
        )

    results = _run_daemon_threads([worker] * 50)
    assert compute_calls == 1
    assert encode_calls == 1
    assert encoded_while_holding == [(False, False)]
    assert all(item == b'{"value":99}' for item in results)

    # 命中缓存后不再重复计算或编码
    follow_up = cache.get_or_compute(
        ("k", 1),
        slot_budget=budget,
        open_snapshot=open_snapshot,
        read_actual_key=lambda _ctx: ("k", 1),
        load=compute,
        project=_as_is,
        encode=encode,
    )
    assert follow_up == b'{"value":99}'
    assert compute_calls == 1
    assert encode_calls == 1


def test_singleflight_failure_is_not_cached_and_recovers_on_next_request():
    cache = WorkbenchReadCache()
    budget = ReadBudget(2)
    attempts = 0

    @contextmanager
    def open_snapshot():
        yield "ctx"

    def flaky_load(_ctx: str, _pub: Callable[[Any], None]) -> dict:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("transient read error")
        return {"ok": True}

    with pytest.raises(RuntimeError, match="transient read error"):
        cache.get_or_compute(
            ("k", 2),
            slot_budget=budget,
            open_snapshot=open_snapshot,
            read_actual_key=lambda _ctx: ("k", 2),
            load=flaky_load,
            project=_as_is,
            encode=lambda raw: CachedValue.encoded_bytes(encode_json_bytes(raw)),
        )

    recovered = cache.get_or_compute(
        ("k", 2),
        slot_budget=budget,
        open_snapshot=open_snapshot,
        read_actual_key=lambda _ctx: ("k", 2),
        load=flaky_load,
        project=_as_is,
        encode=lambda raw: CachedValue.encoded_bytes(encode_json_bytes(raw)),
    )
    assert attempts == 2
    assert recovered == b'{"ok":true}'
