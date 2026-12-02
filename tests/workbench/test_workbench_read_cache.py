"""Singleflight, bounded-byte LRU and cross-version scheduling contracts."""

from __future__ import annotations

import threading
import time
import traceback
from contextlib import contextmanager, nullcontext
from typing import Any, Callable, List, Sequence, Tuple, TypeVar

import pytest

from core.errors import AppError, BusinessError, ErrorCode, ValidationError
from core.models.workbench_command import WorkbenchCommandRejected
from web.api_responses import encode_json_bytes
from web.read_cache import (
    DEFAULT_MAX_BYTES,
    DEFAULT_MAX_ENTRIES,
    DEFAULT_MAX_ENTRY_BYTES,
    CachedValue,
    WorkbenchReadCache,
)
from web.routes.workbench.read_budget import ReadBudget

_ResT = TypeVar("_ResT")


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


@contextmanager
def _sync_flight_waiters(monkeypatch, expected_waiters: int):
    """Signal once ``expected_waiters`` followers have actually entered ``_Flight.event.wait()``."""
    from web import read_cache as rc_mod

    orig_flight_cls = rc_mod._Flight
    orig_wait = threading.Event.wait
    lock = threading.Lock()
    waiters = 0
    all_waiting = threading.Event()
    flight_event_ids = set()

    class _TrackedFlight(orig_flight_cls):
        __slots__ = ()

        def __init__(self) -> None:
            super().__init__()
            with lock:
                flight_event_ids.add(id(self.event))

    def tracked_wait(self, timeout=None):
        nonlocal waiters
        with lock:
            if id(self) in flight_event_ids:
                waiters += 1
                if waiters >= expected_waiters:
                    all_waiting.set()
        return orig_wait(self, timeout)

    with monkeypatch.context() as patch:
        patch.setattr(rc_mod, "_Flight", _TrackedFlight)
        patch.setattr(threading.Event, "wait", tracked_wait)
        yield all_waiting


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
        data = encode_json_bytes(raw)
        return CachedValue(payload=data, size_bytes=len(data))

    def worker() -> bytes:
        barrier.wait(timeout=10)
        return cache.get_or_compute(
            ("k", 1),
            slot_budget=budget,
            open_snapshot=open_snapshot,
            read_actual_key=lambda _ctx: ("k", 1),
            compute=compute,
            encode=encode,
        )

    results = _run_daemon_threads([worker] * 50)

    assert compute_calls == 1
    assert encode_calls == 1
    assert encoded_while_holding == [(False, False)]
    assert all(item == b'{"value":99}' for item in results)
    assert len(cache._entries) == 1


def test_lru_three_tier_budgets_and_oversized_singleflight_share_without_lru_insert():
    default_cache = WorkbenchReadCache()
    assert default_cache._max_bytes == DEFAULT_MAX_BYTES == 64 * 1024 * 1024
    assert default_cache._max_entry_bytes == DEFAULT_MAX_ENTRY_BYTES == 16 * 1024 * 1024
    assert default_cache._max_entries == DEFAULT_MAX_ENTRIES == 2048

    cache = WorkbenchReadCache(max_bytes=100, max_entry_bytes=40, max_entries=3)
    budget = ReadBudget(2)

    def fetch_key(key: str, size: int) -> Tuple[bytes, int]:
        calls = 0

        def _compute(_c: Any, _pub: Callable[[Any], None]) -> bytes:
            nonlocal calls
            calls += 1
            return b"x" * size

        value = cache.get_or_compute(
            key,
            slot_budget=budget,
            open_snapshot=lambda: nullcontext(None),
            read_actual_key=lambda _c: key,
            compute=_compute,
            encode=lambda b: CachedValue(payload=b, size_bytes=len(b)),
        )
        return value, calls

    val_a, calls_a = fetch_key("a", 35)
    val_b, calls_b = fetch_key("b", 35)
    assert len(val_a) == 35 and calls_a == 1
    assert len(val_b) == 35 and calls_b == 1
    # Resident key UTF-8 bytes are charged alongside payload size_bytes (35 + 1 = 36 each).
    assert cache._total_bytes == 72
    # Touch "a" via LRU hit (0 compute) so "b" becomes LRU.
    assert fetch_key("a", 35) == (b"x" * 35, 0)
    val_c, calls_c = fetch_key("c", 35)
    assert len(val_c) == 35 and calls_c == 1
    assert fetch_key("a", 35) == (b"x" * 35, 0)
    assert fetch_key("c", 35) == (b"x" * 35, 0)
    assert cache._total_bytes == 72

    # Key bytes also enforce max_entry_bytes (payload 20 + key 25 = 45 > 40 -> not inserted).
    assert fetch_key("k" * 25, 20) == (b"x" * 20, 1)
    assert fetch_key("k" * 25, 20) == (b"x" * 20, 1)
    assert cache._total_bytes == 72
    # "b" was evicted when "c" was inserted, so fetching "b" recomputes.
    assert fetch_key("b", 35) == (b"x" * 35, 1)
    assert cache._total_bytes == 72

    # Entry larger than max_entry_bytes (40) is shared across the same Singleflight wave but never stored in LRU.
    big_barrier = threading.Barrier(6)
    big_calls = 0

    def big_compute(_c: Any, _pub: Callable[[Any], None]) -> bytes:
        nonlocal big_calls
        big_calls += 1
        time.sleep(0.03)
        return b"B" * 60

    def big_worker() -> bytes:
        big_barrier.wait(timeout=10)
        return cache.get_or_compute(
            "big",
            slot_budget=budget,
            open_snapshot=lambda: nullcontext(None),
            read_actual_key=lambda _c: "big",
            compute=big_compute,
            encode=lambda b: CachedValue(payload=b, size_bytes=len(b)),
        )

    big_results = _run_daemon_threads([big_worker] * 6)

    assert big_calls == 1
    assert all(res == b"B" * 60 for res in big_results)
    # Subsequent call recomputes because the oversized entry was never stored in LRU.
    assert cache.get_or_compute(
        "big",
        slot_budget=budget,
        open_snapshot=lambda: nullcontext(None),
        read_actual_key=lambda _c: "big",
        compute=big_compute,
        encode=lambda b: CachedValue(payload=b, size_bytes=len(b)),
    ) == b"B" * 60
    assert big_calls == 2


def test_cross_version_v1_to_v2_releases_slot_before_waiting_and_never_deadlocks():
    """With capacity=1, V1 leader discovers actual_key=V2 while V2 flight is already registered;
    V1 MUST exit transaction & release slot so V2 can acquire the slot and complete without deadlock."""
    cache = WorkbenchReadCache()
    budget = ReadBudget(1)
    v1_entered_snapshot = threading.Event()
    v2_registered_inflight = threading.Event()
    v1_compute_calls = 0
    v2_compute_calls = 0

    @contextmanager
    def v1_snapshot():
        v1_entered_snapshot.set()
        assert v2_registered_inflight.wait(5)
        yield "v1-ctx"

    def v1_read_actual(_ctx: str) -> Tuple[str, int]:
        return ("k", 2)

    def v1_compute(_ctx: str, _pub: Callable[[Any], None]) -> bytes:
        nonlocal v1_compute_calls
        v1_compute_calls += 1
        return b"should-not-run"

    def v2_compute(_ctx: Any, _pub: Callable[[Any], None]) -> bytes:
        nonlocal v2_compute_calls
        v2_compute_calls += 1
        return b'{"v":2}'

    def run_v1() -> bytes:
        return cache.get_or_compute(
            ("k", 1),
            slot_budget=budget,
            open_snapshot=v1_snapshot,
            read_actual_key=v1_read_actual,
            compute=v1_compute,
            encode=lambda b: CachedValue(payload=b, size_bytes=len(b)),
        )

    def run_v2() -> bytes:
        assert v1_entered_snapshot.wait(5)
        # V2 registers _inflight[("k", 2)] then blocks on budget.slot() held by V1!
        return cache.get_or_compute(
            ("k", 2),
            slot_budget=budget,
            open_snapshot=lambda: nullcontext("v2-ctx"),
            read_actual_key=lambda _c: ("k", 2),
            compute=v2_compute,
            encode=lambda b: CachedValue(payload=b, size_bytes=len(b)),
        )

    v1_out: List[Any] = []
    v2_out: List[Any] = []
    errors: List[BaseException] = []

    def thread_v1() -> None:
        try:
            v1_out.append(run_v1())
        except BaseException as exc:
            errors.append(exc)

    def thread_v2() -> None:
        try:
            v2_out.append(run_v2())
        except BaseException as exc:
            errors.append(exc)

    t_v1 = threading.Thread(target=thread_v1, daemon=True)
    t_v2 = threading.Thread(target=thread_v2, daemon=True)
    t_v1.start()
    t_v2.start()

    # Wait until V2 has registered ("k", 2) in _inflight, then let V1 proceed to read actual_key=("k", 2).
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with cache._lock:
            if ("k", 2) in cache._inflight:
                v2_registered_inflight.set()
                break
        time.sleep(0.002)
    assert v2_registered_inflight.is_set()

    t_v1.join(timeout=5)
    t_v2.join(timeout=5)
    assert not t_v1.is_alive() and not t_v2.is_alive()
    assert errors == []
    assert v1_out == [b'{"v":2}']
    assert v2_out == [b'{"v":2}']

    assert v1_compute_calls == 0
    assert v2_compute_calls == 1
    # ("k", 2) hits LRU without recomputing.
    assert cache.get_or_compute(
        ("k", 2),
        slot_budget=budget,
        open_snapshot=lambda: nullcontext("v2-ctx"),
        read_actual_key=lambda _c: ("k", 2),
        compute=v2_compute,
        encode=lambda b: CachedValue(payload=b, size_bytes=len(b)),
    ) == b'{"v":2}'
    assert v2_compute_calls == 1
    # Stale probe key V1 must NEVER be written into LRU.
    probe_v1_misses = 0

    def check_v1_miss(_ctx: Any, _pub: Callable[[Any], None]) -> bytes:
        nonlocal probe_v1_misses
        probe_v1_misses += 1
        return b"v1-miss"

    assert cache.get_or_compute(
        ("k", 1),
        slot_budget=budget,
        open_snapshot=lambda: nullcontext("ctx"),
        read_actual_key=lambda _c: ("k", 1),
        compute=check_v1_miss,
        encode=lambda b: CachedValue(payload=b, size_bytes=len(b), allow_lru=False),
    ) == b"v1-miss"
    assert probe_v1_misses == 1

    # Second case: V1->V2 where V2 is already in LRU -> immediate reuse, 0 compute, no V1 LRU insert.
    res = cache.get_or_compute(
        ("k", 1),
        slot_budget=budget,
        open_snapshot=lambda: nullcontext("ctx"),
        read_actual_key=lambda _c: ("k", 2),
        compute=v1_compute,
        encode=lambda b: CachedValue(payload=b, size_bytes=len(b)),
    )
    assert res == b'{"v":2}'
    assert v1_compute_calls == 0
    assert cache.get_or_compute(
        ("k", 1),
        slot_budget=budget,
        open_snapshot=lambda: nullcontext("ctx"),
        read_actual_key=lambda _c: ("k", 1),
        compute=check_v1_miss,
        encode=lambda b: CachedValue(payload=b, size_bytes=len(b), allow_lru=False),
    ) == b"v1-miss"
    assert probe_v1_misses == 2


def test_same_wave_failures_never_retry_storm_never_cache_and_never_stack_tracebacks():
    cache = WorkbenchReadCache()
    budget = ReadBudget(2)

    def assert_single_get_or_compute_frame(exc: BaseException) -> None:
        frames = [frame.name for frame in traceback.extract_tb(exc.__traceback__)]
        assert frames.count("get_or_compute") == 1

    # 1. Deterministic 404 rejection: shared across wave, distinct fresh instances, no traceback stacking, not in LRU.
    barrier = threading.Barrier(8)
    calls = 0

    def compute_404(_c: Any, _pub: Callable[[Any], None]) -> Any:
        nonlocal calls
        calls += 1
        time.sleep(0.03)
        raise WorkbenchCommandRejected("entity_not_found", "不存在", 404, fields=("ref",))

    def worker_404() -> WorkbenchCommandRejected:
        barrier.wait(timeout=10)
        with pytest.raises(WorkbenchCommandRejected) as exc_info:
            cache.get_or_compute(
                "missing",
                slot_budget=budget,
                open_snapshot=lambda: nullcontext(None),
                read_actual_key=lambda _c: "missing",
                compute=compute_404,
                encode=lambda v: CachedValue(payload=v, size_bytes=1),
            )
        return exc_info.value

    exceptions = _run_daemon_threads([worker_404] * 8)

    assert calls == 1
    assert len({id(exc) for exc in exceptions}) == 8
    assert all(exc.code == "entity_not_found" and exc.status == 404 and tuple(exc.fields) == ("ref",) for exc in exceptions)
    for exc in exceptions:
        assert_single_get_or_compute_frame(exc)
    assert len(cache._entries) == 0

    # 2. 500 WorkbenchCommandRejected: 1 leader + 10 followers ALL receive 500, compute executes ONCE, no LRU, no stack stacking.
    barrier_500 = threading.Barrier(11)
    calls_500 = 0

    def compute_500(_c: Any, _pub: Callable[[Any], None]) -> Any:
        nonlocal calls_500
        calls_500 += 1
        time.sleep(0.03)
        raise WorkbenchCommandRejected("storage_failure", "归档记录损坏", 500)

    def worker_500() -> WorkbenchCommandRejected:
        barrier_500.wait(timeout=10)
        with pytest.raises(WorkbenchCommandRejected) as exc_info:
            cache.get_or_compute(
                "corrupt-500",
                slot_budget=budget,
                open_snapshot=lambda: nullcontext(None),
                read_actual_key=lambda _c: "corrupt-500",
                compute=compute_500,
                encode=lambda v: CachedValue(payload=v, size_bytes=1),
            )
        return exc_info.value

    excs_500 = _run_daemon_threads([worker_500] * 11)

    assert calls_500 == 1
    assert len({id(exc) for exc in excs_500}) == 11
    assert all(exc.code == "storage_failure" and exc.status == 500 and str(exc) == "归档记录损坏" for exc in excs_500)
    for exc in excs_500:
        assert_single_get_or_compute_frame(exc)
    assert len(cache._entries) == 0

    # 3. 500 AppError: 1 leader + 10 followers ALL receive fresh AppError, compute executes ONCE, no LRU, no stack stacking.
    barrier_app = threading.Barrier(11)
    calls_app = 0

    def compute_app_error(_c: Any, _pub: Callable[[Any], None]) -> Any:
        nonlocal calls_app
        calls_app += 1
        time.sleep(0.03)
        raise AppError(
            ErrorCode.DB_QUERY_ERROR,
            "归档读模型损坏",
            details={"run_ref": "run-corrupt"},
            internal_details={"table": "WorkbenchRunDecisionReadModels"},
        )

    def worker_app_error() -> AppError:
        barrier_app.wait(timeout=10)
        with pytest.raises(AppError) as exc_info:
            cache.get_or_compute(
                "corrupt-app-error",
                slot_budget=budget,
                open_snapshot=lambda: nullcontext(None),
                read_actual_key=lambda _c: "corrupt-app-error",
                compute=compute_app_error,
                encode=lambda v: CachedValue(payload=v, size_bytes=1),
            )
        return exc_info.value

    excs_app = _run_daemon_threads([worker_app_error] * 11)

    assert calls_app == 1
    assert len({id(exc) for exc in excs_app}) == 11
    assert all(
        type(exc) is AppError
        and exc.code == ErrorCode.DB_QUERY_ERROR
        and exc.message == "归档读模型损坏"
        for exc in excs_app
    )
    for exc in excs_app:
        assert_single_get_or_compute_frame(exc)
    assert len(cache._entries) == 0

    # Subsequent wave on the same key runs compute again (proving 500 was never cached in LRU and _inflight cleared).
    with pytest.raises(AppError):
        cache.get_or_compute(
            "corrupt-app-error",
            slot_budget=budget,
            open_snapshot=lambda: nullcontext(None),
            read_actual_key=lambda _c: "corrupt-app-error",
            compute=compute_app_error,
            encode=lambda v: CachedValue(payload=v, size_bytes=1),
        )
    assert calls_app == 2
    assert len(cache._entries) == 0

    # 4. ValidationError / BusinessError / generic RuntimeError / BaseException all wake followers without retry storm.
    class _LeaderAbort(BaseException):
        pass

    cases = (
        ("val-err", ValidationError("参数非法", field="range_start"), ValidationError),
        ("biz-err", BusinessError(ErrorCode.NOT_FOUND, "方案不存在"), BusinessError),
        ("rt-err", RuntimeError("unexpected boom"), RuntimeError),
        ("base-err", _LeaderAbort("interrupted"), _LeaderAbort),
    )
    for key, raised, expected_type in cases:
        wave_barrier = threading.Barrier(6)
        wave_calls = 0

        def wave_compute(_c: Any, _pub: Callable[[Any], None], _exc: BaseException = raised) -> Any:
            nonlocal wave_calls
            wave_calls += 1
            time.sleep(0.02)
            raise _exc

        def wave_worker(_key: str = key, _expected: type = expected_type) -> BaseException:
            wave_barrier.wait(timeout=10)
            with pytest.raises(_expected) as exc_info:
                cache.get_or_compute(
                    _key,
                    slot_budget=budget,
                    open_snapshot=lambda: nullcontext(None),
                    read_actual_key=lambda _c, _k=_key: _k,
                    compute=wave_compute,
                    encode=lambda v: CachedValue(payload=v, size_bytes=1),
                )
            return exc_info.value

        wave_excs = _run_daemon_threads([wave_worker] * 6)

        assert wave_calls == 1
        assert len({id(exc) for exc in wave_excs}) == 6
        assert all(type(exc) is expected_type for exc in wave_excs)
        for exc in wave_excs:
            assert_single_get_or_compute_frame(exc)
        assert len(cache._entries) == 0


def test_run_defaults_publish_atomically_with_store_key_and_never_backfill_when_sealed():
    cache = WorkbenchReadCache()
    budget = ReadBudget(2)
    version_key = ("run-v", 1)
    defaults = ("cand-default", "2026-09-09T08:00:00", "2026-09-09T16:00:00")
    canonical_key = ("decision", "summary", version_key, defaults)
    probe_key = ("decision", "summary", version_key, None)

    seen_defaults_in_encode: List[Any] = []
    seen_defaults_during_lru_put: List[Any] = []
    orig_put_lru = cache._put_lru_locked

    def observed_put_lru(key: Any, entry: CachedValue[Any]) -> None:
        seen_defaults_during_lru_put.append(cache._run_defaults.get(version_key))
        orig_put_lru(key, entry)

    cache._put_lru_locked = observed_put_lru  # type: ignore[method-assign]

    def encode(raw: bytes) -> CachedValue[bytes]:
        seen_defaults_in_encode.append(cache.get_run_defaults(version_key))
        return CachedValue(
            payload=raw,
            size_bytes=len(raw),
            store_key=canonical_key,
            run_defaults=defaults,
            version_key=version_key,
        )

    out = cache.get_or_compute(
        probe_key,
        slot_budget=budget,
        open_snapshot=lambda: nullcontext(None),
        read_actual_key=lambda _c: probe_key,
        compute=lambda _c, _pub: b'{"ok":true}',
        encode=encode,
    )
    assert out == b'{"ok":true}'
    assert seen_defaults_in_encode == [None]
    assert seen_defaults_during_lru_put == [None]
    assert cache.get_run_defaults(version_key) == defaults

    # Canonical store_key is already in LRU immediately when run_defaults becomes visible (0 compute).
    recomputed = 0

    def should_not_compute(_c: Any, _pub: Callable[[Any], None]) -> bytes:
        nonlocal recomputed
        recomputed += 1
        return b"unexpected"

    assert cache.get_or_compute(
        canonical_key,
        slot_budget=budget,
        open_snapshot=lambda: nullcontext(None),
        read_actual_key=lambda _c: canonical_key,
        compute=should_not_compute,
        encode=lambda b: CachedValue(payload=b, size_bytes=len(b)),
    ) == b'{"ok":true}'
    assert recomputed == 0

    # Once sealed, neither store_key nor run_defaults is written back.
    cache.seal_and_clear()
    assert cache.get_run_defaults(version_key) is None
    cache.get_or_compute(
        probe_key,
        slot_budget=budget,
        open_snapshot=lambda: nullcontext(None),
        read_actual_key=lambda _c: probe_key,
        compute=lambda _c, _pub: b'{"sealed":true}',
        encode=encode,
    )
    assert cache.get_run_defaults(version_key) is None
    assert len(cache._entries) == 0


def test_run_defaults_are_not_published_when_entry_skips_or_exceeds_lru():
    """MIN13：allow_lru=False 或超过字节上限未写入 LRU 时，绝不发布悬挂的 run_defaults。"""
    cache = WorkbenchReadCache(max_bytes=100, max_entry_bytes=40, max_entries=4)
    budget = ReadBudget(2)

    cache.get_or_compute(
        "no-lru-key",
        slot_budget=budget,
        open_snapshot=lambda: nullcontext(None),
        read_actual_key=lambda _c: "no-lru-key",
        compute=lambda _c, _pub: b"ok",
        encode=lambda b: CachedValue(
            payload=b,
            size_bytes=len(b),
            allow_lru=False,
            run_defaults=("cand-a", "candidates", "selected_batches"),
            version_key=("run-ver-1",),
        ),
    )
    assert cache.get_run_defaults(("run-ver-1",)) is None
    assert len(cache._entries) == 0

    cache.get_or_compute(
        "oversized-key",
        slot_budget=budget,
        open_snapshot=lambda: nullcontext(None),
        read_actual_key=lambda _c: "oversized-key",
        compute=lambda _c, _pub: b"x" * 60,
        encode=lambda b: CachedValue(
            payload=b,
            size_bytes=len(b),
            allow_lru=True,
            run_defaults=("cand-b", "candidates", "selected_batches"),
            version_key=("run-ver-2",),
        ),
    )
    assert cache.get_run_defaults(("run-ver-2",)) is None
    assert len(cache._entries) == 0


def test_run_defaults_evict_synchronously_when_last_version_entry_leaves_lru():
    """R5-MIN10：主条目与 _run_defaults 共进共退——同一 version_key 最后一个在册条目逐出时同步清理 _run_defaults。"""
    cache = WorkbenchReadCache(max_bytes=1024, max_entry_bytes=512, max_entries=2)
    budget = ReadBudget(2)
    ver_a = ("ver", "run-a", 1)
    defaults_a = ("cand-a", "candidates", "selected_batches")

    def put(key: str, *, version_key: Any = None, run_defaults: Any = None) -> None:
        cache.get_or_compute(
            key,
            slot_budget=budget,
            open_snapshot=lambda: nullcontext(None),
            read_actual_key=lambda _c: key,
            compute=lambda _c, _pub: b"ok",
            encode=lambda b: CachedValue(
                payload=b,
                size_bytes=len(b),
                version_key=version_key,
                run_defaults=run_defaults,
            ),
        )

    put("a-1", version_key=ver_a, run_defaults=defaults_a)
    put("a-2", version_key=ver_a)
    assert cache.get_run_defaults(ver_a) == defaults_a
    assert cache._version_entry_counts == {ver_a: 2}

    # 逐出 a-1 后 a-2 仍在册，run_defaults 保留且计数降为 1。
    put("other-1")
    assert cache.get_run_defaults(ver_a) == defaults_a
    assert cache._version_entry_counts == {ver_a: 1}

    # 逐出 a-2 后该版本再无在册主条目，_run_defaults 与计数同步清空。
    put("other-2")
    assert cache.get_run_defaults(ver_a) is None
    assert ver_a not in cache._run_defaults
    assert cache._version_entry_counts == {}


def test_run_defaults_retain_257_resident_versions_and_survive_single_slot_same_version_replace():
    """R6-MIN04 + R6-OD10：去掉独立 256 上限后 257 个驻留版本的默认索引全数保留；
    max_entries=1 同版本换条时先增计数再淘汰，不因短暂归零误删 _run_defaults。"""
    budget = ReadBudget(2)

    wide = WorkbenchReadCache(max_bytes=1024 * 1024, max_entry_bytes=4096, max_entries=512)
    for idx in range(257):
        ver = ("ver", idx)
        defaults = (f"cand-{idx}", "candidates", "selected_batches")
        wide.get_or_compute(
            f"key-{idx}",
            slot_budget=budget,
            open_snapshot=lambda: nullcontext(None),
            read_actual_key=lambda _c, k=f"key-{idx}": k,
            compute=lambda _c, _pub: b"ok",
            encode=lambda b, v=ver, d=defaults: CachedValue(
                payload=b, size_bytes=len(b), version_key=v, run_defaults=d
            ),
        )
    assert len(wide._entries) == 257
    assert len(wide._run_defaults) == 257
    for idx in range(257):
        assert wide.get_run_defaults(("ver", idx)) == (f"cand-{idx}", "candidates", "selected_batches")

    tiny = WorkbenchReadCache(max_bytes=1024, max_entry_bytes=512, max_entries=1)
    ver_a = ("ver", "run-a", 1)
    ver_b = ("ver", "run-b", 1)
    defaults_a = ("cand-a", "candidates", "selected_batches")

    def put_tiny(key: str, *, version_key: Any, run_defaults: Any = None) -> None:
        tiny.get_or_compute(
            key,
            slot_budget=budget,
            open_snapshot=lambda: nullcontext(None),
            read_actual_key=lambda _c: key,
            compute=lambda _c, _pub: b"ok",
            encode=lambda b: CachedValue(
                payload=b, size_bytes=len(b), version_key=version_key, run_defaults=run_defaults
            ),
        )

    put_tiny("a-1", version_key=ver_a, run_defaults=defaults_a)
    assert tiny.get_run_defaults(ver_a) == defaults_a
    # max_entries=1 下同版本换条 a-2（不带 run_defaults）挤出 a-1，ver_a 默认索引仍保留。
    put_tiny("a-2", version_key=ver_a)
    assert list(tiny._entries) == ["a-2"]
    assert tiny.get_run_defaults(ver_a) == defaults_a
    assert tiny._version_entry_counts == {ver_a: 1}
    # 换成另一版本 ver_b 挤出 a-2 后，ver_a 的默认索引与计数同步清除。
    put_tiny("b-1", version_key=ver_b)
    assert tiny.get_run_defaults(ver_a) is None
    assert ver_a not in tiny._run_defaults
    assert tiny._version_entry_counts == {ver_b: 1}
