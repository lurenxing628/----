"""Singleflight, bounded-byte LRU, cross-version deadlock freedom, lifecycle drain and route cache contracts."""

from __future__ import annotations

import json
import threading
import time
import traceback
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta
from typing import Any, Callable, List, Sequence, Tuple, TypeVar

import pytest
from flask import Flask

from core.errors import AppError, BusinessError, ErrorCode, ValidationError
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.shared.strict_json import canonical_json
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.dashboard_support import NOW as DASHBOARD_NOW
from tests.workbench.dashboard_support import api as dashboard_api
from tests.workbench.dashboard_support import dashboard_case as _dashboard_case  # noqa: F401
from tests.workbench.plan_read_support import BASE as PLAN_BASE
from tests.workbench.plan_read_support import NIGHT_END, NIGHT_START, assert_error, plan_read_api  # noqa: F401
from tests.workbench.request_lifecycle_support import PATHS, request_case  # noqa: F401
from tests.workbench.run_candidate_support import BASE, api, compute_two_objectives, traced_api
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_decision_support import add_pair
from web.api_responses import encode_json_bytes, query_payload, query_success_bytes, query_success_chunks
from web.bootstrap.workbench_request_lifecycle import install_workbench_request_lifecycle
from web.bootstrap.workbench_request_lifecycle_state import WorkbenchRequestLifecycle, bind_frame
from web.read_cache import (
    DEFAULT_MAX_BYTES,
    DEFAULT_MAX_ENTRIES,
    DEFAULT_MAX_ENTRY_BYTES,
    DEFAULT_MAX_SNAPSHOT_SLOTS,
    CachedValue,
    PrivateRequestAbort,
    WorkbenchReadCache,
    get_read_cache,
)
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


def test_zero_copy_json_response_bytes_match_canonical_query_payload_and_enforce_limit():
    app = Flask("zero-copy-json")
    data = {"z": [1, True, None, "中文"], "a": {"k": 42}}
    snapshot = {"snapshot_ref": "tok-123", "as_of": "2026-09-09T08:00:00"}
    warnings = [{"code": "w1", "message": "提示"}]

    with app.app_context():
        resp = query_success_bytes(encode_json_bytes(data), snapshot, warnings, byte_limit=1024 * 1024)
        assert resp.status_code == 200
        assert resp.content_type == "application/json; charset=utf-8"
        assert resp.headers["Cache-Control"] == "no-store"
        raw = resp.get_data()
        assert int(resp.headers["Content-Length"]) == len(raw)

        parsed = json.loads(raw.decode("utf-8"))
        expected_envelope = query_payload(data, snapshot, warnings)
        expected_envelope["meta"]["request_ref"] = parsed["meta"]["request_ref"]
        assert raw == canonical_json(expected_envelope).encode("utf-8")

        chunked = query_success_chunks(
            (b'{"a":{"k":42},"z":[1,true,null,"', "中文".encode(), b'"]}'),
            snapshot,
            warnings,
            byte_limit=1024 * 1024,
        )
        raw_chunked = chunked.get_data()
        parsed_chunked = json.loads(raw_chunked.decode("utf-8"))
        expected_envelope["meta"]["request_ref"] = parsed_chunked["meta"]["request_ref"]
        assert raw_chunked == canonical_json(expected_envelope).encode("utf-8")
        assert int(chunked.headers["Content-Length"]) == len(raw_chunked)

        with pytest.raises(WorkbenchCommandRejected) as exc_info:
            query_success_bytes(
                encode_json_bytes(data), snapshot, warnings, byte_limit=len(raw) - 1, too_large_code="custom_limit"
            )
        assert exc_info.value.status == 413
        assert exc_info.value.code == "custom_limit"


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
        return CachedValue.encoded_bytes(data)

    def worker() -> bytes:
        barrier.wait(timeout=10)
        return cache.get_or_compute(
            ("k", 1),
            slot_budget=budget,
            open_snapshot=open_snapshot,
            read_actual_key=lambda _ctx: ("k", 1),
            load=compute, project=_as_is,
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
    assert default_cache._max_entry_bytes == DEFAULT_MAX_ENTRY_BYTES == 24 * 1024 * 1024
    assert default_cache._max_entries == DEFAULT_MAX_ENTRIES == 2048
    assert default_cache._max_snapshot_slots == DEFAULT_MAX_SNAPSHOT_SLOTS == 8

    unit_probe = WorkbenchReadCache()
    assert (
        unit_probe.get_or_compute(
            "a",
            slot_budget=ReadBudget(1),
            open_snapshot=lambda: nullcontext(None),
            read_actual_key=lambda _c: "a",
            load=lambda _c, _pub: b"x" * 200,
            project=_as_is,
            encode=CachedValue.encoded_bytes,
        )
        == b"x" * 200
    )
    unit_bytes = unit_probe._total_bytes
    assert unit_bytes == 201
    cache = WorkbenchReadCache(
        max_bytes=unit_bytes * 2 + 50,
        max_entry_bytes=unit_bytes + 50,
        max_entries=3,
    )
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
            load=_compute,
            project=_as_is,
            encode=CachedValue.encoded_bytes,
        )
        return value, calls

    val_a, calls_a = fetch_key("a", 200)
    val_b, calls_b = fetch_key("b", 200)
    assert len(val_a) == 200 and calls_a == 1
    assert len(val_b) == 200 and calls_b == 1
    assert cache._total_bytes == unit_bytes * 2
    # Touch "a" via LRU hit (0 compute) so "b" becomes LRU.
    assert fetch_key("a", 200) == (b"x" * 200, 0)
    val_c, calls_c = fetch_key("c", 200)
    assert len(val_c) == 200 and calls_c == 1
    assert fetch_key("a", 200) == (b"x" * 200, 0)
    assert fetch_key("c", 200) == (b"x" * 200, 0)
    assert cache._total_bytes == unit_bytes * 2

    # Key bytes also enforce max_entry_bytes (long key pushes total over max_entry_bytes -> not inserted).
    long_key = "k" * 160
    assert len(long_key.encode("utf-8")) + 120 > unit_bytes + 50
    assert fetch_key(long_key, 120) == (b"x" * 120, 1)
    assert fetch_key(long_key, 120) == (b"x" * 120, 1)
    assert cache._total_bytes == unit_bytes * 2
    # "b" was evicted when "c" was inserted, so fetching "b" recomputes.
    assert fetch_key("b", 200) == (b"x" * 200, 1)
    assert cache._total_bytes == unit_bytes * 2

    # Entry larger than max_entry_bytes is shared across the same Singleflight wave but never stored in LRU.
    big_barrier = threading.Barrier(6)
    big_calls = 0

    def big_compute(_c: Any, _pub: Callable[[Any], None]) -> bytes:
        nonlocal big_calls
        big_calls += 1
        time.sleep(0.03)
        return b"B" * 600

    def big_worker() -> bytes:
        big_barrier.wait(timeout=10)
        return cache.get_or_compute(
            "big",
            slot_budget=budget,
            open_snapshot=lambda: nullcontext(None),
            read_actual_key=lambda _c: "big",
            load=big_compute,
            project=_as_is,
            encode=CachedValue.encoded_bytes,
        )

    big_results = _run_daemon_threads([big_worker] * 6)

    assert big_calls == 1
    assert all(res == b"B" * 600 for res in big_results)
    # Subsequent call recomputes because the oversized entry was never stored in LRU.
    assert cache.get_or_compute(
        "big",
        slot_budget=budget,
        open_snapshot=lambda: nullcontext(None),
        read_actual_key=lambda _c: "big",
        load=big_compute,
        project=_as_is,
        encode=CachedValue.encoded_bytes,
    ) == b"B" * 600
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
            load=v1_compute,
            project=_as_is,
            encode=CachedValue.encoded_bytes,
        )

    def run_v2() -> bytes:
        assert v1_entered_snapshot.wait(5)
        # V2 registers _inflight[("k", 2)] then blocks on budget.slot() held by V1!
        return cache.get_or_compute(
            ("k", 2),
            slot_budget=budget,
            open_snapshot=lambda: nullcontext("v2-ctx"),
            read_actual_key=lambda _c: ("k", 2),
            load=v2_compute,
            project=_as_is,
            encode=CachedValue.encoded_bytes,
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
        load=v2_compute,
        project=_as_is,
        encode=CachedValue.encoded_bytes,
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
        load=check_v1_miss,
        project=_as_is,
        encode=CachedValue.wave_only,
    ) == b"v1-miss"
    assert probe_v1_misses == 1

    # Second case: V1->V2 where V2 is already in LRU -> immediate reuse, 0 compute, no V1 LRU insert.
    res = cache.get_or_compute(
        ("k", 1),
        slot_budget=budget,
        open_snapshot=lambda: nullcontext("ctx"),
        read_actual_key=lambda _c: ("k", 2),
        load=v1_compute,
        project=_as_is,
        encode=CachedValue.encoded_bytes,
    )
    assert res == b'{"v":2}'
    assert v1_compute_calls == 0
    assert cache.get_or_compute(
        ("k", 1),
        slot_budget=budget,
        open_snapshot=lambda: nullcontext("ctx"),
        read_actual_key=lambda _c: ("k", 1),
        load=check_v1_miss,
        project=_as_is,
        encode=CachedValue.wave_only,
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
                load=compute_404,
                project=_as_is,
                encode=CachedValue.encoded_bytes,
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
                load=compute_500,
                project=_as_is,
                encode=CachedValue.encoded_bytes,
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
                load=compute_app_error,
                project=_as_is,
                encode=CachedValue.encoded_bytes,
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
            load=compute_app_error,
            project=_as_is,
            encode=CachedValue.encoded_bytes,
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
                    load=wave_compute,
                    project=_as_is,
                    encode=CachedValue.encoded_bytes,
                )
            return exc_info.value

        wave_excs = _run_daemon_threads([wave_worker] * 6)

        assert wave_calls == 1
        assert len({id(exc) for exc in wave_excs}) == 6
        assert all(type(exc) is expected_type for exc in wave_excs)
        for exc in wave_excs:
            assert_single_get_or_compute_frame(exc)
        assert len(cache._entries) == 0


def test_plan_read_cache_hits_shares_alias_invalidates_on_db_write_and_never_shares_409(plan_api):
    ref = plan_api.ref()

    # Cold read via /workspace populates cache.
    plan_api.statements.clear()
    ws = plan_api.read("/" + ref + "/workspace")
    cold_schedule_reads = sum("FROM SCHEDULE " in sql.upper() for sql in plan_api.statements)
    assert cold_schedule_reads >= 1
    token = ws["meta"]["snapshot_ref"]

    # Alias /plans/<ref> hits the exact same projection_id="plan_workspace" cache entry -> 0 Schedule SQL!
    plan_api.statements.clear()
    alias = plan_api.read("/" + ref, snapshot_ref=token)
    assert alias["data"] == ws["data"]
    assert alias["meta"]["snapshot_ref"] == token
    assert alias["meta"]["as_of"] == ws["meta"]["as_of"]
    assert alias["meta"]["request_ref"] != ws["meta"]["request_ref"]
    assert not any("FROM SCHEDULE " in sql.upper() for sql in plan_api.statements)

    # Stale token on cached entry returns 409 immediately with 0 Schedule SQL and does not poison cache.
    plan_api.statements.clear()
    assert_error(plan_api.get("/" + ref + "/workspace", snapshot_ref="expired-token"), "snapshot_stale", status=409)
    assert not any("FROM SCHEDULE " in sql.upper() for sql in plan_api.statements)

    # Mismatched scope token on uncached range rejects 409 in precheck with 0 Schedule SQL.
    plan_api.statements.clear()
    assert_error(
        plan_api.get("/" + ref + "/workspace", snapshot_ref=token, range_start=NIGHT_START, range_end=NIGHT_END),
        "snapshot_stale",
        status=409,
    )
    assert not any("FROM SCHEDULE " in sql.upper() for sql in plan_api.statements)

    # Real DB write advances WorkbenchSourceRevisions trigger -> immediate cache invalidation!
    with plan_api.db() as conn:
        conn.execute("UPDATE Machines SET name='Renamed lathe' WHERE machine_id='PRIVATE-M1'")

    plan_api.statements.clear()
    refreshed = plan_api.read("/" + ref + "/workspace")
    assert any("FROM SCHEDULE " in sql.upper() for sql in plan_api.statements)
    machine_labels = [r["label"] for r in refreshed["data"]["resources"] if r["kind"] == "machine"]
    assert "Renamed lathe" not in machine_labels
    cal_machine_labels = [r["label"] for r in refreshed["data"]["projections"]["calendar"]["resources"] if r["kind"] == "machine"]
    assert "Renamed lathe" in cal_machine_labels
    # Old token is now rejected 409 even though the new version is cached.
    assert_error(plan_api.get("/" + ref + "/workspace", snapshot_ref=token), "snapshot_stale", status=409)


def test_decision_resource_workspace_cache_dual_tokens_byte_identity_and_status_progression(candidate_case):
    case = candidate_case
    add_pair(case)
    case.conn.commit()
    client, statements = traced_api(case)

    # 1. Unfinished run (queued): never enters LRU; completing the run immediately shows candidates.
    pending = case.accept(key="cache-progression-run")
    pending_ref = pending["run_ref"]
    pending_path = BASE + "/runs/" + pending_ref + "/decision/resource-workspace"
    r_pending = client.get(pending_path)
    assert r_pending.status_code == 200
    body_pending = r_pending.get_json()
    assert body_pending["data"]["candidates"] == [] and body_pending["data"]["resource_result"] is None
    assert len(get_read_cache(case.app)._entries) == 0

    finished = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(pending_ref, admit_claim=nullcontext(True))
    assert finished is not None and finished["state"] == "complete"
    refs = [row["candidate_ref"] for row in finished["candidates"]]
    query = {"range_start": "2026-09-09T08:00:00", "range_end": "2026-09-09T16:00:00",
             "selected_candidate_ref": refs[-1], "reference_candidate_ref": refs[0]}

    # 2. Terminal run cold read populates cache and produces exact canonical_json bytes.
    statements.clear()
    cold_resp = client.get(pending_path, query_string=query)
    assert cold_resp.status_code == 200
    assert cold_resp.content_type == "application/json; charset=utf-8"
    assert cold_resp.headers["Cache-Control"] == "no-store"
    cold_raw = cold_resp.get_data()
    assert int(cold_resp.headers["Content-Length"]) == len(cold_raw)
    cold_json = json.loads(cold_raw.decode("utf-8"))
    assert cold_raw == canonical_json(cold_json).encode("utf-8")
    assert any("WorkbenchRunDecisionReadModels" in sql for sql in statements)

    # 3. Cache hit: 0 reads of WorkbenchRunDecisionReadModels / WorkbenchRunCandidateReadModels!
    summary_tok = cold_json["meta"]["snapshot_ref"]
    resource_tok = cold_json["data"]["resource_result"]["meta"]["snapshot_ref"]
    statements.clear()
    hit_resp = client.get(pending_path, query_string={**query, "snapshot_ref": summary_tok, "resource_snapshot_ref": resource_tok})
    assert hit_resp.status_code == 200
    hit_raw = hit_resp.get_data()
    hit_json = json.loads(hit_raw.decode("utf-8"))
    assert hit_raw == canonical_json(hit_json).encode("utf-8")
    assert not any("WorkbenchRunDecisionReadModels" in sql or "WorkbenchRunCandidateReadModels" in sql for sql in statements)
    assert hit_json["meta"]["snapshot_ref"] == summary_tok
    assert hit_json["data"]["resource_result"]["meta"]["snapshot_ref"] == resource_tok
    assert hit_json["data"]["resource_query"]["snapshot_ref"] == resource_tok
    assert hit_json["meta"]["request_ref"] != cold_json["meta"]["request_ref"]
    assert hit_json["data"]["resource_result"]["meta"]["request_ref"] != cold_json["data"]["resource_result"]["meta"]["request_ref"]

    # 3b. Resource-only token on cache hit inherits resource as_of into summary meta;
    # summary-only token inherits summary as_of into resource meta.
    from core.services.workbench.facts.candidate_store import CandidateStore
    from core.services.workbench.run.decision_source import DecisionSource, admit_decision_query
    from web.routes.workbench.read_context import bind_read_snapshot

    with CandidateStore(case.conn).snapshot():
        src = DecisionSource(CandidateStore(case.conn), pending_ref, admitted_query=admit_decision_query(**query))
        src_state, src_scope = src.state(), {"kind": "run-decision", **src.scope}
    old_sum = bind_read_snapshot(src_scope, src_state, as_of="2026-09-09T08:01:00")
    old_res = bind_read_snapshot(
        {**src_scope, "filters": cold_json["data"]["resource_result"]["data"]["filters"]},
        src_state,
        as_of="2026-09-09T08:02:00",
    )
    only_sum_hit = client.get(pending_path, query_string={**query, "snapshot_ref": old_sum["snapshot_ref"]}).get_json()
    assert only_sum_hit["meta"]["as_of"] == only_sum_hit["data"]["resource_result"]["meta"]["as_of"] == old_sum["as_of"]
    only_res_hit = client.get(pending_path, query_string={**query, "resource_snapshot_ref": old_res["snapshot_ref"]}).get_json()
    assert only_res_hit["meta"]["as_of"] == only_res_hit["data"]["resource_result"]["meta"]["as_of"] == old_res["as_of"]

    # 4. Stale resource_snapshot_ref on cache hit returns outer 200 + inner 409 with 0 read-model SQL.
    statements.clear()
    stale_res_resp = client.get(pending_path, query_string={**query, "resource_snapshot_ref": "expired-res-tok"})
    assert stale_res_resp.status_code == 200
    stale_res_raw = stale_res_resp.get_data()
    stale_res_json = json.loads(stale_res_raw.decode("utf-8"))
    assert stale_res_raw == canonical_json(stale_res_json).encode("utf-8")
    assert not any("WorkbenchRunDecisionReadModels" in sql for sql in statements)
    assert stale_res_json["data"]["resource_result"]["ok"] is False
    assert stale_res_json["data"]["resource_result"]["status"] == 409
    assert stale_res_json["data"]["resource_result"]["error"]["code"] == "snapshot_stale"
    assert stale_res_json["data"]["resource_query"]["snapshot_ref"] == "expired-res-tok"

    # 5. Stale summary snapshot_ref returns outer 409 with 0 read-model SQL.
    statements.clear()
    stale_sum_resp = client.get(pending_path, query_string={**query, "snapshot_ref": "expired-sum-tok"})
    assert stale_sum_resp.status_code == 409
    assert stale_sum_resp.get_json()["error"]["code"] == "snapshot_stale"
    assert not any("WorkbenchRunDecisionReadModels" in sql for sql in statements)


def test_lifecycle_drain_hooks_seal_and_clear_on_all_three_transitions_outside_lock(tmp_path):
    # 1. shutdown transition + in-flight leader cannot backfill after seal_and_clear, and drain hook fires once.
    app1 = Flask("drain-shutdown")
    app1.config["DATABASE_PATH"] = str(tmp_path / "drain1.db")
    gate1 = install_workbench_request_lifecycle(app1)
    seal_calls: List[int] = []
    orig_register = gate1.register_drain_hook

    def tracked_register(hook):
        def wrapped():
            seal_calls.append(1)
            hook()
        return orig_register(wrapped)

    gate1.register_drain_hook = tracked_register  # type: ignore[method-assign]
    cache1 = get_read_cache(app1)
    # Repeated calls return the same cache without registering duplicate hooks.
    assert get_read_cache(app1) is cache1
    gate1.register_drain_hook = orig_register  # type: ignore[method-assign]

    lock_held_in_hook: List[bool] = []
    probe_errors: List[BaseException] = []

    def check_not_locked() -> None:
        # Acquire _condition from another thread to prove caller does NOT hold the RLock!
        acquired = threading.Event()

        def probe() -> None:
            try:
                if gate1._condition.acquire(blocking=False):
                    try:
                        acquired.set()
                    finally:
                        gate1._condition.release()
            except BaseException as exc:
                probe_errors.append(exc)

        t = threading.Thread(target=probe, daemon=True)
        t.start()
        t.join(timeout=2)
        assert not t.is_alive()
        lock_held_in_hook.append(not acquired.is_set())

    gate1.register_drain_hook(check_not_locked)
    budget = ReadBudget(2)
    cache1.get_or_compute(
        "preexisting",
        slot_budget=budget,
        open_snapshot=lambda: nullcontext(None),
        read_actual_key=lambda _c: "preexisting",
        load=lambda _c, _pub: b"old",
        project=_as_is,
        encode=CachedValue.encoded_bytes,
    )
    assert len(cache1._entries) == 1

    # Start an in-flight computation, trigger shutdown while it runs, verify it returns value but does NOT backfill LRU.
    entered = threading.Event()
    proceed = threading.Event()

    def slow_compute(_c: Any, _pub: Callable[[Any], None]) -> bytes:
        entered.set()
        assert proceed.wait(5)
        return b"late-value"

    inflight_result: List[bytes] = []
    inflight_errors: List[BaseException] = []

    def run_inflight() -> None:
        try:
            inflight_result.append(
                cache1.get_or_compute(
                    "inflight",
                    slot_budget=budget,
                    open_snapshot=lambda: nullcontext(None),
                    read_actual_key=lambda _c: "inflight",
                    load=slow_compute,
                    project=_as_is,
                    encode=CachedValue.encoded_bytes,
                )
            )
        except BaseException as exc:
            inflight_errors.append(exc)

    t_inflight = threading.Thread(target=run_inflight, daemon=True)
    t_inflight.start()
    assert entered.wait(5)
    assert gate1.shutdown(wait=True) is True
    assert cache1._sealed is True and len(cache1._entries) == 0 and cache1._total_bytes == 0
    assert seal_calls == [1]
    assert probe_errors == []
    assert lock_held_in_hook == [False]
    proceed.set()
    t_inflight.join(timeout=5)
    assert not t_inflight.is_alive()
    assert inflight_errors == []
    assert inflight_result == [b"late-value"]

    assert len(cache1._entries) == 0 and cache1._total_bytes == 0
    recompute_after_seal = 0

    def after_seal_compute(_c: Any, _pub: Callable[[Any], None]) -> bytes:
        nonlocal recompute_after_seal
        recompute_after_seal += 1
        return b"fresh-after-seal"

    assert cache1.get_or_compute(
        "inflight",
        slot_budget=budget,
        open_snapshot=lambda: nullcontext(None),
        read_actual_key=lambda _c: "inflight",
        load=after_seal_compute,
        project=_as_is,
        encode=CachedValue.encoded_bytes,
    ) == b"fresh-after-seal"
    assert recompute_after_seal == 1
    assert len(cache1._entries) == 0 and cache1._total_bytes == 0

    # Registering a hook after already leaving accepting runs immediately outside lock.
    late_called = []
    gate1.register_drain_hook(lambda: late_called.append(True))
    assert late_called == [True]

    # 2. maintenance_owner transition seals & clears cache (mount lifecycle BEFORE get_read_cache).
    app2 = Flask("drain-maintenance")
    app2.config["DATABASE_PATH"] = str(tmp_path / "drain2.db")
    gate2 = install_workbench_request_lifecycle(app2)
    cache2 = get_read_cache(app2)
    cache2.get_or_compute(
        "k",
        slot_budget=budget,
        open_snapshot=lambda: nullcontext(None),
        read_actual_key=lambda _c: "k",
        load=lambda _c, _pub: b"v",
        project=_as_is,
        encode=CachedValue.encoded_bytes,
    )
    assert len(cache2._entries) == 1
    from web.bootstrap.workbench_request_lifecycle_state import RequestFrame

    ticket2 = gate2.admit(app2)
    assert ticket2 is not None
    frame2 = RequestFrame(app2, gate2)
    frame2.ticket = ticket2
    with bind_frame(frame2):
        owner = gate2.maintenance_owner()
        assert owner is not None
        assert cache2._sealed is True and len(cache2._entries) == 0
    gate2.release(ticket2)

    # 3. release failure transition seals & clears cache.
    gate3 = WorkbenchRequestLifecycle(str(tmp_path / "drain3.db"))
    cache3 = WorkbenchReadCache()
    gate3.register_drain_hook(cache3.seal_and_clear)
    cache3.get_or_compute(
        "k",
        slot_budget=budget,
        open_snapshot=lambda: nullcontext(None),
        read_actual_key=lambda _c: "k",
        load=lambda _c, _pub: b"v",
        project=_as_is,
        encode=CachedValue.encoded_bytes,
    )
    assert len(cache3._entries) == 1
    ticket3 = gate3.admit(app2)
    assert ticket3 is not None
    ticket3.failures.append("simulated_close_failure")
    gate3.release(ticket3)
    assert gate3.status["state"] == "stopping"
    assert cache3._sealed is True and len(cache3._entries) == 0


def test_plan_stale_token_across_version_change_returns_409_zero_wide_reads_and_single_snapshot_cold_read(
    plan_api, monkeypatch
):
    from core.services.workbench.plan.queries import WorkbenchPlanQueryService
    from tests.workbench.plan_read_support import add_tasks

    with plan_api.db() as conn:
        add_tasks(conn, 2, start="2026-09-10T08:00:00", end="2026-09-10T09:00:00")
    ref = plan_api.ref()
    ws_v1 = plan_api.read("/" + ref + "/workspace")
    v1_token = ws_v1["meta"]["snapshot_ref"]
    assert ws_v1["data"]["task_count"] == 3

    # Valid-token cold read of /tasks opens only ONE read snapshot (no separate prebind snapshot).
    snapshot_entries = 0
    orig_read_snapshot = WorkbenchPlanQueryService.read_snapshot

    @contextmanager
    def counted_snapshot(self):
        nonlocal snapshot_entries
        snapshot_entries += 1
        with orig_read_snapshot(self) as ctx:
            yield ctx

    with monkeypatch.context() as patch:
        patch.setattr(WorkbenchPlanQueryService, "read_snapshot", counted_snapshot)
        page1_v1 = plan_api.read("/" + ref + "/tasks", snapshot_ref=v1_token, page=1, size=2)
    assert page1_v1["data"]["task_count"] == 3
    assert snapshot_entries == 1

    # Advance to V2 via real machine rename (never delete rows from frozen Schedule versions).
    with plan_api.db() as conn:
        conn.execute("UPDATE Machines SET name='Lathe V2' WHERE machine_id='PRIVATE-M1'")

    for page_no in (1, 2, 3):
        plan_api.statements.clear()
        assert_error(
            plan_api.get("/" + ref + "/tasks", snapshot_ref=v1_token, page=page_no, size=2),
            "snapshot_stale",
            status=409,
        )
        assert not any("FROM SCHEDULE " in sql.upper() for sql in plan_api.statements)

    # Fresh V2 snapshot across the same 3 tasks (size=2): page 1 -> 200, page 2 -> 200, page 3 -> 400.
    ws_v2 = plan_api.read("/" + ref + "/workspace")
    v2_token = ws_v2["meta"]["snapshot_ref"]
    v2_page1 = plan_api.read("/" + ref + "/tasks", snapshot_ref=v2_token, page=1, size=2)
    assert v2_page1["data"]["task_count"] == 3 and len(v2_page1["data"]["tasks"]) == 2
    v2_page2 = plan_api.read("/" + ref + "/tasks", snapshot_ref=v2_token, page=2, size=2)
    assert v2_page2["data"]["task_count"] == 3 and len(v2_page2["data"]["tasks"]) == 1
    assert_error(
        plan_api.get("/" + ref + "/tasks", snapshot_ref=v2_token, page=3, size=2),
        "invalid_input",
        status=400,
    )

    # Also verify concurrent probe=V1 -> snapshot=V2 race: leader with V1 token aborts privately with 409,
    # zero heavy compute runs for leader, and same-wave tokenless follower wakes up and succeeds with V2!
    cache = WorkbenchReadCache()
    budget = ReadBudget(2)
    leader_in_snapshot = threading.Event()
    compute_calls = 0

    def leader_compute(_ctx: str, publish_binding: Callable[[Any], None]) -> bytes:
        binding_fact = ("scope", ("v", b"2"))
        publish_binding(binding_fact)
        raise PrivateRequestAbort(WorkbenchCommandRejected("snapshot_stale", "已过期", 409))

    def compute_v2(_ctx: str, _pub: Callable[[Any], None]) -> bytes:
        nonlocal compute_calls
        compute_calls += 1
        return b'{"v":2}'

    leader_exc: List[BaseException] = []
    follower_res: List[bytes] = []
    follower_errors: List[BaseException] = []

    with _sync_flight_waiters(monkeypatch, 1) as follower_waiting:
        @contextmanager
        def open_snap():
            leader_in_snapshot.set()
            assert follower_waiting.wait(5)
            yield "v2-ctx"

        def run_leader() -> None:
            try:
                cache.get_or_compute(
                    ("k", 1),
                    slot_budget=budget,
                    open_snapshot=open_snap,
                    read_actual_key=lambda _c: ("k", 2),
                    load=leader_compute,
                    project=_as_is,
                    encode=CachedValue.encoded_bytes,
                )
            except BaseException as exc:
                leader_exc.append(exc)

        def run_follower() -> None:
            try:
                assert leader_in_snapshot.wait(5)
                res = cache.get_or_compute(
                    ("k", 1),
                    slot_budget=budget,
                    open_snapshot=lambda: nullcontext("v2-ctx"),
                    read_actual_key=lambda _c: ("k", 2),
                    load=compute_v2,
                    project=_as_is,
                    encode=CachedValue.encoded_bytes,
                )
                follower_res.append(res)
            except BaseException as exc:
                follower_errors.append(exc)

        t_leader = threading.Thread(target=run_leader, daemon=True)
        t_follower = threading.Thread(target=run_follower, daemon=True)
        t_leader.start()
        t_follower.start()
        t_leader.join(timeout=5)
        t_follower.join(timeout=5)

    assert not t_leader.is_alive() and not t_follower.is_alive()
    assert follower_errors == []
    assert len(leader_exc) == 1 and isinstance(leader_exc[0], WorkbenchCommandRejected) and leader_exc[0].status == 409
    assert follower_res == [b'{"v":2}']
    assert compute_calls == 1


def test_decision_reference_workspace_process_and_resource_workspace_regressions(candidate_case, monkeypatch):
    from core.services.workbench.run import decision_resource_workspace as drw_mod
    from tests.workbench.run_candidate_adoption_support import INTENT, service
    from tests.workbench.run_candidate_support import compute

    case = candidate_case
    add_pair(case)
    case.conn.commit()
    # Adopt a formal plan first so reference-workspace has an available admission_official baseline.
    _, old_refs = compute(case, case.settings("B1"))
    adopter = service(case.conn)
    prev = adopter.preview(old_refs[0])
    assert prev["validation"]["can_adopt"] is True, prev
    adopter.adopt(old_refs[0], prev["write_context"]["write_token"], "cache-reg-adopt-v1", INTENT)
    case.config(algo_mode="improve", dispatch_mode="sgs", dispatch_rule="slack", search_depth_tier="fast", objective="min_overdue")
    accepted = case.accept(key="cache-reg-run-0002")
    finished = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert finished is not None and finished["state"] == "complete"
    run_ref = finished["run_ref"]
    refs = [row["candidate_ref"] for row in finished["candidates"]]
    client, statements = traced_api(case)
    cache = get_read_cache(case.app)

    # 1. [MAJOR 2] decision/reference-workspace cold read with valid snapshot_ref returns 200.
    ref_ws_path = BASE + "/runs/" + run_ref + "/decision/reference-workspace"
    ref_ws_query = {"selected_candidate_ref": refs[0], "comparison_mode": "admission_official"}
    r_ref1 = client.get(ref_ws_path, query_string=ref_ws_query)
    assert r_ref1.status_code == 200, r_ref1.get_json()
    ref_token = r_ref1.get_json()["meta"]["snapshot_ref"]
    cache.clear()
    r_ref2 = client.get(ref_ws_path, query_string={**ref_ws_query, "snapshot_ref": ref_token})
    assert r_ref2.status_code == 200, r_ref2.get_json()
    assert r_ref2.get_json()["meta"]["snapshot_ref"] == ref_token

    # 2. [MAJOR 3] decision/process cold read with valid token reads the decision read models; stale token reads 0 process_json.
    proc_path = BASE + "/runs/" + run_ref + "/decision/process"
    proc_query = {"selected_candidate_ref": refs[-1], "reference_candidate_ref": refs[0]}
    r_proc1 = client.get(proc_path, query_string=proc_query)
    assert r_proc1.status_code == 200, r_proc1.get_json()
    proc_token = r_proc1.get_json()["meta"]["snapshot_ref"]
    cache.clear()
    statements.clear()
    r_proc2 = client.get(proc_path, query_string={**proc_query, "snapshot_ref": proc_token})
    assert r_proc2.status_code == 200, r_proc2.get_json()
    assert any("WORKBENCHRUNDECISIONREADMODELS" in sql.upper() for sql in statements)

    # [MINOR 2] Normalized query key: explicit defaults page=1&size=20&sort=seq&order=asc hits the SAME LRU entry!
    statements.clear()
    r_proc_default_hit = client.get(
        proc_path,
        query_string={**proc_query, "page": "1", "size": "20", "sort": "seq", "order": "asc", "snapshot_ref": proc_token},
    )
    assert r_proc_default_hit.status_code == 200, r_proc_default_hit.get_json()
    assert not any("WORKBENCHRUNDECISIONREADMODELS" in sql.upper() for sql in statements)

    # Stale token on uncached process view: 0 process_json reads and 409.
    cache.clear()
    statements.clear()
    r_proc_stale = client.get(proc_path, query_string={**proc_query, "order": "desc", "snapshot_ref": proc_token})
    assert r_proc_stale.status_code == 409 and r_proc_stale.get_json()["error"]["code"] == "snapshot_stale"
    assert not any("PROCESS_JSON" in sql.upper() for sql in statements)

    # 3. [R5-MIN07] Invalid run_ref + empty snapshot_ref returns 400 invalid_input (reference(run_ref) validated before token).
    r_bad_ref = client.get(BASE + "/runs/bad-ref/decision/summary", query_string={"snapshot_ref": ""})
    assert r_bad_ref.status_code == 400 and r_bad_ref.get_json()["error"]["code"] == "invalid_input"

    # 4. [MAJOR 4] decision/resource-workspace preserves 422 / 422 / 404 precedence over stale outer summary token.
    rw_path = BASE + "/runs/" + run_ref + "/decision/resource-workspace"
    r_bad_thresh = client.get(rw_path, query_string={"pressure_threshold": "0", "snapshot_ref": "expired-outer"})
    assert r_bad_thresh.status_code == 422 and r_bad_thresh.get_json()["error"]["code"] == "invalid_input"
    r_bad_mode = client.get(rw_path, query_string={"comparison_mode": "bad", "snapshot_ref": "expired-outer"})
    assert r_bad_mode.status_code == 422 and r_bad_mode.get_json()["error"]["code"] == "invalid_input"
    r_missing_run = client.get(
        BASE + "/runs/" + "e" * 48 + "/decision/resource-workspace",
        query_string={"snapshot_ref": "expired-outer"},
    )
    assert r_missing_run.status_code == 404 and r_missing_run.get_json()["error"]["code"] == "entity_not_found"

    # 5. [OVER_DEFENSE 3] Stale inner resource_snapshot_ref cold read skips resource_details and does NOT cache partial entry.
    cache.clear()
    detail_calls: List[int] = []
    orig_resource_details = drw_mod.resource_details

    def tracked_resource_details(*args, **kwargs):
        detail_calls.append(1)
        return orig_resource_details(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(drw_mod, "resource_details", tracked_resource_details)
        r_stale_inner = client.get(
            rw_path,
            query_string={**proc_query, "resource_snapshot_ref": "expired-inner-tok"},
        )
    assert r_stale_inner.status_code == 200, r_stale_inner.get_json()
    body_stale_inner = r_stale_inner.get_json()
    assert body_stale_inner["data"]["resource_result"]["ok"] is False
    assert body_stale_inner["data"]["resource_result"]["status"] == 409
    assert body_stale_inner["data"]["resource_result"]["error"]["code"] == "snapshot_stale"
    assert detail_calls == []
    assert len(cache._entries) == 0

    # 6. [MINOR 5] Inner 500 in resource_details logs original traceback (exc_info has raising frame) and is not cached.
    logged_exc_infos: List[Any] = []
    orig_logger_error = case.app.logger.error

    def capture_logger_error(msg, *args, **kwargs):
        logged_exc_infos.append(kwargs.get("exc_info"))
        return orig_logger_error(msg, *args, **kwargs)

    def boom_resource_details(*_args, **_kwargs):
        raise WorkbenchCommandRejected("storage_failure", "模拟资源读取损坏", 500)

    with monkeypatch.context() as patch:
        patch.setattr(drw_mod, "resource_details", boom_resource_details)
        patch.setattr(case.app.logger, "error", capture_logger_error)
        r_inner_500 = client.get(rw_path, query_string=proc_query)
    assert r_inner_500.status_code == 200, r_inner_500.get_json()
    inner_500_body = r_inner_500.get_json()["data"]["resource_result"]
    assert inner_500_body["ok"] is False and inner_500_body["status"] == 500
    assert len(logged_exc_infos) == 1
    tb_frames = [f.name for f in traceback.extract_tb(logged_exc_infos[0].__traceback__)]
    assert "boom_resource_details" in tb_frames
    assert len(cache._entries) == 0


def test_decision_batches_other_scope_token_rejects_before_any_read_and_tokenless_reports_404(candidate_case, monkeypatch):
    from core.services.workbench.run import decision_queries as dq_mod

    case = candidate_case
    add_pair(case)
    case.conn.commit()
    accepted = case.accept(key="cache-r2-batches-404-wave")
    finished = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert finished is not None and finished["state"] == "complete"
    run_ref = finished["run_ref"]
    refs = [row["candidate_ref"] for row in finished["candidates"]]
    client = api(case)
    cache = get_read_cache(case.app)

    # A live token of another scope (the summary read): it resolves, but its known scope differs from the batches query.
    sum_resp = client.get(BASE + "/runs/" + run_ref + "/decision/summary")
    assert sum_resp.status_code == 200
    other_scope_token = sum_resp.get_json()["meta"]["snapshot_ref"]
    cache.clear()

    batches_path = BASE + "/runs/" + run_ref + "/decision/batches"
    query = {"selected_candidate_ref": refs[0], "batch_ref": "f" * 48}
    admit_reads: List[int] = []
    detail_reads: List[int] = []
    orig_admit = dq_mod.admit_detail_filters
    orig_decision_details = dq_mod.decision_details

    def counted_admit(*args, **kwargs):
        admit_reads.append(1)
        return orig_admit(*args, **kwargs)

    def counted_decision_details(*args, **kwargs):
        detail_reads.append(1)
        return orig_decision_details(*args, **kwargs)

    monkeypatch.setattr(dq_mod, "admit_detail_filters", counted_admit)
    monkeypatch.setattr(dq_mod, "decision_details", counted_decision_details)
    # The whole-request gate rejects the other scope's token on its known fields, before the read wave starts.
    stale = client.get(batches_path, query_string={**query, "snapshot_ref": other_scope_token})
    assert (stale.status_code, stale.get_json()["error"]["code"]) == (409, "snapshot_stale")
    assert admit_reads == [] and detail_reads == []
    # Without a token the request runs upfront detail admission alone and rejects the unknown batch before bind_snapshot/details.
    missing = client.get(batches_path, query_string=query)
    assert (missing.status_code, missing.get_json()["error"]["code"]) == (404, "entity_not_found")
    assert admit_reads == [1] and detail_reads == []


def test_tokened_follower_checks_failed_leaders_published_binding_and_gets_its_own_rejection(monkeypatch):
    """领跑者发布绑定后遇瞬时 500：同波次带票的跟随者先按自己的票核领跑者已发布的绑定，得到自己的 409，不继承领跑者的失败。"""
    cache, budget, in_compute, published = WorkbenchReadCache(), ReadBudget(2), threading.Event(), ("scope", ("canonical", b"v2"))
    def own_token(fact):  # 跟随者的票绑定在较早的事实上，核到领跑者发布的新事实即过期
        assert fact == published
        raise WorkbenchCommandRejected("snapshot_stale", "已过期", 409)
    def read(compute, admit_binding):
        with pytest.raises(WorkbenchCommandRejected) as rejected:
            cache.get_or_compute(("k", 1), slot_budget=budget, open_snapshot=lambda: nullcontext("ctx"), load=compute,
                                 project=_as_is, read_actual_key=lambda _c: ("k", 1), encode=CachedValue.encoded_bytes, admit_binding=admit_binding)
        return rejected.value.status, rejected.value.code
    with _sync_flight_waiters(monkeypatch, 1) as follower_waiting:
        def leader(_ctx, publish_binding):
            publish_binding(published)
            in_compute.set()
            assert follower_waiting.wait(5)
            raise WorkbenchCommandRejected("storage_failure", "瞬时读取失败", 500)
        outcomes = _run_daemon_threads([lambda: read(leader, None), lambda: in_compute.wait(5) and read(pytest.fail, own_token)])
    assert outcomes == [(500, "storage_failure"), (409, "snapshot_stale")]


def test_plan_tasks_50_stale_v1_tokens_on_v2_rename_all_409_in_single_snapshot(plan_api, monkeypatch):
    from core.services.workbench.plan.queries import WorkbenchPlanQueryService
    from web.routes.workbench import plan_reads as plan_reads_route

    ref = plan_api.ref()
    ws_v1 = plan_api.read("/" + ref + "/workspace")
    v1_token = ws_v1["meta"]["snapshot_ref"]
    # Clear workspace/tasks caches so all 50 requests probe V1 and race into V2.
    get_read_cache(plan_api.app).clear()

    snapshot_lock = threading.Lock()
    snapshot_opens = 0
    orig_read_snapshot = WorkbenchPlanQueryService.read_snapshot
    orig_read_revs = plan_reads_route.read_source_revisions
    probed_barrier = threading.Barrier(50)
    db_advanced = threading.Event()

    def barrier_probe(conn, keys):
        revs = orig_read_revs(conn, keys)
        if probed_barrier.wait(timeout=10) == 0:
            # Advance DB from V1 to V2 only after all 50 requests pass the out-of-slot V1 probe precheck.
            with plan_api.db() as wconn:
                wconn.execute("UPDATE Machines SET name='Renamed Lathe 50' WHERE machine_id='PRIVATE-M1'")
            db_advanced.set()
        assert db_advanced.wait(timeout=10)
        return revs

    with _sync_flight_waiters(monkeypatch, 49) as followers_waiting:
        @contextmanager
        def counted_snapshot(self):
            nonlocal snapshot_opens
            with snapshot_lock:
                snapshot_opens += 1
            with orig_read_snapshot(self) as ctx:
                assert followers_waiting.wait(10)
                yield ctx

        monkeypatch.setattr(plan_reads_route, "read_source_revisions", barrier_probe)
        monkeypatch.setattr(WorkbenchPlanQueryService, "read_snapshot", counted_snapshot)

        def worker() -> Tuple[int, str]:
            c = plan_api.app.test_client()
            resp = c.get(PLAN_BASE + "/" + ref + "/tasks", query_string={"snapshot_ref": v1_token})
            return resp.status_code, resp.get_json()["error"]["code"]

        results = _run_daemon_threads([worker] * 50, timeout=15.0)

    assert len(results) == 50
    assert all(item == (409, "snapshot_stale") for item in results)
    assert snapshot_opens == 1

    # Once DB is already at V2, a subsequent V1 token is rejected in out-of-slot precheck with 0 snapshots.
    snapshot_opens = 0
    monkeypatch.setattr(plan_reads_route, "read_source_revisions", orig_read_revs)
    late = plan_api.app.test_client().get(PLAN_BASE + "/" + ref + "/tasks", query_string={"snapshot_ref": v1_token})
    assert late.status_code == 409 and late.get_json()["error"]["code"] == "snapshot_stale"
    assert snapshot_opens == 0


def test_plan_workspace_tokenless_leader_v2_and_v1_token_follower_same_wave(plan_api, monkeypatch):
    from core.services.workbench.plan.queries import WorkbenchPlanQueryService
    from web.routes.workbench import plan_reads as plan_reads_route

    ref = plan_api.ref()
    ws_v1 = plan_api.read("/" + ref + "/workspace")
    v1_token = ws_v1["meta"]["snapshot_ref"]
    get_read_cache(plan_api.app).clear()

    leader_in_compute = threading.Event()
    orig_workspace = WorkbenchPlanQueryService.workspace
    orig_read_revs = plan_reads_route.read_source_revisions
    probed_barrier = threading.Barrier(2)
    db_advanced = threading.Event()

    def barrier_probe(conn, keys):
        revs = orig_read_revs(conn, keys)
        idx = probed_barrier.wait(timeout=10)
        if idx == 0:
            with plan_api.db() as wconn:
                wconn.execute("UPDATE Machines SET name='Renamed Lathe Wave' WHERE machine_id='PRIVATE-M1'")
            db_advanced.set()
        assert db_advanced.wait(timeout=10)
        if threading.current_thread().name == "follower":
            assert leader_in_compute.wait(5)
        return revs

    with _sync_flight_waiters(monkeypatch, 1) as follower_waiting:
        def paused_workspace(self, context, scope):
            leader_in_compute.set()
            assert follower_waiting.wait(5)
            return orig_workspace(self, context, scope)

        monkeypatch.setattr(plan_reads_route, "read_source_revisions", barrier_probe)
        monkeypatch.setattr(WorkbenchPlanQueryService, "workspace", paused_workspace)

        def run_leader() -> int:
            threading.current_thread().name = "leader"
            resp = plan_api.app.test_client().get(PLAN_BASE + "/" + ref + "/workspace")
            return resp.status_code

        def run_follower() -> Tuple[int, str]:
            threading.current_thread().name = "follower"
            resp = plan_api.app.test_client().get(
                PLAN_BASE + "/" + ref + "/workspace",
                query_string={"snapshot_ref": v1_token},
            )
            return resp.status_code, resp.get_json()["error"]["code"]

        leader_status, follower_status = _run_daemon_threads([run_leader, run_follower], timeout=10.0)

    assert leader_status == 200
    assert follower_status == (409, "snapshot_stale")


def test_decision_default_omission_and_explicit_back_navigation_share_cache_key(candidate_case):
    case = candidate_case
    add_pair(case)
    case.conn.commit()
    accepted = case.accept(key="cache-r2-default-merge")
    finished = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert finished is not None and finished["state"] == "complete"
    run_ref = finished["run_ref"]
    client, statements = traced_api(case)
    cache = get_read_cache(case.app)

    # 1. Cold read of /decision/summary omitting default candidate & default window.
    sum_path = BASE + "/runs/" + run_ref + "/decision/summary"
    statements.clear()
    cold_sum = client.get(sum_path)
    assert cold_sum.status_code == 200, cold_sum.get_json()
    cold_body = cold_sum.get_json()
    assert any("CONTEXT_JSON" in sql.upper() for sql in statements)
    default_sel = cold_body["data"]["scope"]["selected_candidate_ref"]
    default_start = cold_body["data"]["scope"]["range_start"]
    default_end = cold_body["data"]["scope"]["range_end"]
    assert default_sel is not None

    # 2. Back-navigation passing explicit default candidate, reference, and window -> SAME cache key, 0 context_json!
    statements.clear()
    back_sum = client.get(
        sum_path,
        query_string={
            "comparison_mode": "candidates",
            "selected_candidate_ref": default_sel,
            "reference_candidate_ref": default_sel,
            "range_start": default_start,
            "range_end": default_end,
        },
    )
    assert back_sum.status_code == 200, back_sum.get_json()
    assert back_sum.get_json()["data"] == cold_body["data"]
    assert not any("CONTEXT_JSON" in sql.upper() for sql in statements)

    # 3. Repeated omitted call also hits the exact same canonical default key (0 context_json).
    statements.clear()
    omitted_again = client.get(sum_path)
    assert omitted_again.status_code == 200
    assert omitted_again.get_json()["data"] == cold_body["data"]
    assert not any("CONTEXT_JSON" in sql.upper() for sql in statements)

    # 4. Same default-merge on /decision/resource-workspace: omitted cold read + explicit back-navigation hit!
    rw_path = BASE + "/runs/" + run_ref + "/decision/resource-workspace"
    cache.clear()
    statements.clear()
    rw_cold = client.get(rw_path)
    assert rw_cold.status_code == 200, rw_cold.get_json()
    assert any("CONTEXT_JSON" in sql.upper() for sql in statements)
    statements.clear()
    rw_back = client.get(
        rw_path,
        query_string={
            "selected_candidate_ref": default_sel,
            "reference_candidate_ref": default_sel,
            "range_start": default_start,
            "range_end": default_end,
        },
    )
    assert rw_back.status_code == 200, rw_back.get_json()
    assert not any("CONTEXT_JSON" in sql.upper() for sql in statements)

    # 5. admission_official mode never fills reference_candidate_ref with default_selected_candidate_ref.
    adm_resp = client.get(sum_path, query_string={"comparison_mode": "admission_official"})
    assert adm_resp.status_code == 200, adm_resp.get_json()
    assert adm_resp.get_json()["data"]["scope"]["comparison_mode"] == "admission_official"
    assert adm_resp.get_json()["data"]["scope"]["reference"]["kind"] == "admission_official"
    # Passing reference_candidate_ref under admission_official still returns 422!
    bad_adm = client.get(
        sum_path,
        query_string={"comparison_mode": "admission_official", "reference_candidate_ref": default_sel},
    )
    assert bad_adm.status_code == 422

    # 6. Detail routes requiring selected_candidate_ref still return 422 when omitted even after defaults are cached.
    batches_path = BASE + "/runs/" + run_ref + "/decision/batches"
    assert client.get(batches_path, query_string={"selected_candidate_ref": default_sel}).status_code == 200
    missing_sel = client.get(batches_path)
    assert missing_sel.status_code == 422


def test_effective_query_slice_encoding_matches_canonical_json_byte_for_byte():
    from web.routes.workbench.run_decision import _encode_effective_query_slices

    samples = [
        {
            "grain": "day",
            "heatmap_page": 1,
            "heatmap_size": 7,
            "order": "desc",
            "page": 1,
            "pressure_filter": "all",
            "pressure_threshold": 0.85,
            "resource_kind": "machine",
            "size": 20,
            "sort": "after_peak_utilization",
        },
        {
            "grain": "hour",
            "heatmap_page": 2,
            "heatmap_size": 14,
            "order": "asc",
            "page": 2,
            "pressure_filter": "high_pressure",
            "pressure_threshold": 0.9,
            "resource_kind": "operator",
            "size": 50,
            "sort": "label",
        },
    ]
    tokens = ["tok-abc-123", "令牌/\"special\""]
    for sample in samples:
        prefix, suffix = _encode_effective_query_slices(sample)
        assert prefix + b"," + suffix == canonical_json(sample).encode("utf-8")
        for tok in tokens:
            assembled = prefix + b',"snapshot_ref":' + encode_json_bytes(tok) + b"," + suffix
            expected = canonical_json({**sample, "snapshot_ref": tok}).encode("utf-8")
            assert assembled == expected


def test_plan_missing_ref_with_stale_token_returns_404_across_all_cached_routes(plan_api):
    missing_ref = "f" * 48
    for suffix in ("", "/workspace", "/tasks", "/baseline", "/gantt-graph", "/capacity"):
        assert_error(
            plan_api.get("/" + missing_ref + suffix, snapshot_ref="expired-token"),
            "entity_not_found",
            status=404,
        )


def test_decision_resource_workspace_stale_inner_token_same_wave_shares_summary_and_mixed_follower_reloads(
    candidate_case, monkeypatch
):
    from core.services.workbench.run import decision_resource_workspace as drw_mod

    case = candidate_case
    add_pair(case)
    case.conn.commit()
    accepted = case.accept(key="cache-r3-stale-inner-wave")
    finished = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert finished is not None and finished["state"] == "complete"
    run_ref = finished["run_ref"]
    refs = [row["candidate_ref"] for row in finished["candidates"]]
    api(case)
    cache = get_read_cache(case.app)
    rw_path = BASE + "/runs/" + run_ref + "/decision/resource-workspace"
    query = {"selected_candidate_ref": refs[-1], "reference_candidate_ref": refs[0]}

    orig_summary = drw_mod.decision_summary
    orig_details = drw_mod.resource_details

    # Part A: Cold cache, 20 concurrent requests with stale resource_snapshot_ref share 1 summary compute,
    # run 0 resource_details, return outer 200 + inner 409, and leave LRU empty.
    summary_calls = 0
    detail_calls = 0
    count_lock = threading.Lock()

    with _sync_flight_waiters(monkeypatch, 19) as followers_waiting:
        def paused_summary(*args, **kwargs):
            nonlocal summary_calls
            with count_lock:
                summary_calls += 1
            assert followers_waiting.wait(10)
            return orig_summary(*args, **kwargs)

        def counted_details(*args, **kwargs):
            nonlocal detail_calls
            with count_lock:
                detail_calls += 1
            return orig_details(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(drw_mod, "decision_summary", paused_summary)
            patch.setattr(drw_mod, "resource_details", counted_details)
            barrier = threading.Barrier(20)

            def stale_worker() -> Tuple[int, bool, int, str]:
                c = case.app.test_client()
                barrier.wait(timeout=10)
                resp = c.get(rw_path, query_string={**query, "resource_snapshot_ref": "expired-inner-wave"})
                body = resp.get_json()
                res = body["data"]["resource_result"]
                return resp.status_code, res["ok"], res["status"], res["error"]["code"]

            wave_results = _run_daemon_threads([stale_worker] * 20, timeout=15.0)

    assert len(wave_results) == 20
    assert all(item == (200, False, 409, "snapshot_stale") for item in wave_results)
    assert summary_calls == 1
    assert detail_calls == 0
    assert len(cache._entries) == 0

    # Part B: Mixed same-wave (stale inner token leader + tokenless follower):
    # leader skips resource_details and returns outer 200 + inner 409;
    # follower detects resource_loaded=False, reloads complete resource_details once, and populates LRU.
    cache.clear()
    summary_calls = 0
    detail_calls = 0
    leader_in_summary = threading.Event()
    first_wave_paused = False

    with _sync_flight_waiters(monkeypatch, 1) as follower_waiting:
        def mixed_summary(*args, **kwargs):
            nonlocal summary_calls, first_wave_paused
            with count_lock:
                summary_calls += 1
                should_pause = not first_wave_paused
                first_wave_paused = True
            if should_pause:
                leader_in_summary.set()
                assert follower_waiting.wait(10)
            return orig_summary(*args, **kwargs)

        def counted_details_mixed(*args, **kwargs):
            nonlocal detail_calls
            with count_lock:
                detail_calls += 1
            return orig_details(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(drw_mod, "decision_summary", mixed_summary)
            patch.setattr(drw_mod, "resource_details", counted_details_mixed)

            def run_stale_leader() -> Tuple[int, bool, int, str]:
                resp = case.app.test_client().get(
                    rw_path, query_string={**query, "resource_snapshot_ref": "expired-inner-mixed"}
                )
                res = resp.get_json()["data"]["resource_result"]
                return resp.status_code, res["ok"], res["status"], res["error"]["code"]

            def run_tokenless_follower() -> Tuple[int, bool, bool]:
                assert leader_in_summary.wait(5)
                resp = case.app.test_client().get(rw_path, query_string=query)
                res = resp.get_json()["data"]["resource_result"]
                return resp.status_code, res["ok"], isinstance(res.get("data"), dict)

            leader_res, follower_res = _run_daemon_threads([run_stale_leader, run_tokenless_follower], timeout=10.0)

    assert leader_res == (200, False, 409, "snapshot_stale")
    assert follower_res == (200, True, True)
    assert summary_calls == 2
    assert detail_calls == 1
    assert len(cache._entries) == 1

    # Subsequent request hits the populated LRU entry with 0 additional summary/detail computes.
    with monkeypatch.context() as patch:
        patch.setattr(drw_mod, "decision_summary", lambda *_a, **_kw: pytest.fail("should hit LRU"))
        patch.setattr(drw_mod, "resource_details", lambda *_a, **_kw: pytest.fail("should hit LRU"))
        cached_resp = case.app.test_client().get(rw_path, query_string=query)
        assert cached_resp.status_code == 200
        assert cached_resp.get_json()["data"]["resource_result"]["ok"] is True


def test_run_defaults_publish_atomically_with_store_key_and_never_backfill_when_sealed():
    cache = WorkbenchReadCache()
    budget = ReadBudget(2)
    version_key = ("run-v", 1)
    defaults = ("cand-default", "2026-09-09T08:00:00", "2026-09-09T16:00:00")
    canonical_key = ("decision", "summary", version_key, defaults)
    probe_key = ("decision", "summary", version_key, None)

    seen_defaults_in_encode: List[Any] = []
    seen_defaults_during_lru_put: List[Any] = []
    orig_put_lru = cache._put_prepared_locked

    def observed_put_lru(prepared: Any) -> None:
        seen_defaults_during_lru_put.append(cache._run_defaults.get(version_key))
        orig_put_lru(prepared)

    cache._put_prepared_locked = observed_put_lru  # type: ignore[method-assign]

    def encode(raw: bytes) -> CachedValue[bytes]:
        seen_defaults_in_encode.append(cache.get_run_defaults(version_key))
        return CachedValue.encoded_bytes(
            raw,
            store_key=canonical_key,
            run_defaults=defaults,
            version_key=version_key,
        )

    out = cache.get_or_compute(
        probe_key,
        slot_budget=budget,
        open_snapshot=lambda: nullcontext(None),
        read_actual_key=lambda _c: probe_key,
        load=lambda _c, _pub: b'{"ok":true}',
        project=_as_is,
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
        load=should_not_compute,
        project=_as_is,
        encode=CachedValue.encoded_bytes,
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
        load=lambda _c, _pub: b'{"sealed":true}',
        project=_as_is,
        encode=encode,
    )
    assert cache.get_run_defaults(version_key) is None
    assert len(cache._entries) == 0


def test_plan_workspace_and_export_resolve_selected_plan_only_once_per_request(plan_api, monkeypatch):
    from core.services.workbench.plan.read_context import PlanReadContext

    ref = plan_api.ref()
    resolve_calls: List[str] = []
    orig_resolve = PlanReadContext.resolve

    def counted_resolve(self, plan_ref):
        resolve_calls.append(plan_ref)
        return orig_resolve(self, plan_ref)

    monkeypatch.setattr(PlanReadContext, "resolve", counted_resolve)
    ws = plan_api.read("/" + ref + "/workspace")
    # Tokenless workspace read goes straight through selected() without a redundant pre-resolve().
    assert resolve_calls == []

    # Tokened export resolves the plan once before rebinding the snapshot, and selected() does not resolve again.
    export_resp = plan_api.get("/" + ref + "/export", format="csv", snapshot_ref=ws["meta"]["snapshot_ref"])
    assert export_resp.status_code == 200
    assert resolve_calls == [ref]


def test_run_defaults_are_not_published_when_entry_skips_or_exceeds_lru():
    """MIN13：wave_only 或超过字节上限未写入字节池时，绝不发布悬挂的 run_defaults。"""
    cache = WorkbenchReadCache(max_bytes=100, max_entry_bytes=40, max_entries=4)
    budget = ReadBudget(2)

    cache.get_or_compute(
        "no-lru-key",
        slot_budget=budget,
        open_snapshot=lambda: nullcontext(None),
        read_actual_key=lambda _c: "no-lru-key",
        load=lambda _c, _pub: b"ok",
        project=_as_is,
        encode=CachedValue.wave_only,
    )
    assert cache.get_run_defaults(("run-ver-1",)) is None
    assert len(cache._entries) == 0

    cache.get_or_compute(
        "oversized-key",
        slot_budget=budget,
        open_snapshot=lambda: nullcontext(None),
        read_actual_key=lambda _c: "oversized-key",
        load=lambda _c, _pub: b"x" * 60,
        project=_as_is,
        encode=lambda b: CachedValue.encoded_bytes(
            b,
            run_defaults=("cand-b", "candidates", "selected_batches"),
            version_key=("run-ver-2",),
        ),
    )
    assert cache.get_run_defaults(("run-ver-2",)) is None
    assert len(cache._entries) == 0


def test_run_decision_resource_workspace_and_export_reject_invalid_run_ref_with_400(candidate_case):
    """MIN8：resource-workspace 与 export 入口统一调用 reference(run_ref) 准入，非法格式直接返 400 invalid_input。"""
    client = api(candidate_case)
    for path in (
        BASE + "/runs/not-a-valid-ref/decision/resource-workspace",
        BASE + "/runs/not-a-valid-ref/decision/export?format=csv&section=overview&snapshot_ref=tok",
    ):
        resp = client.get(path)
        assert resp.status_code == 400, (path, resp.get_json())
        assert resp.get_json()["error"]["code"] == "invalid_input"


def test_run_defaults_evict_synchronously_when_last_version_entry_leaves_lru():
    """R5-MIN10：主条目与 _run_defaults 共进共退——同一 version_key 最后一个在册条目逐出时同步清理 _run_defaults。"""
    cache = WorkbenchReadCache(max_bytes=4096, max_entry_bytes=2048, max_entries=2)
    budget = ReadBudget(2)
    ver_a = ("ver", "run-a", 1)
    defaults_a = ("cand-a", "candidates", "selected_batches")

    def put(key: str, *, version_key: Any = None, run_defaults: Any = None) -> None:
        cache.get_or_compute(
            key,
            slot_budget=budget,
            open_snapshot=lambda: nullcontext(None),
            read_actual_key=lambda _c: key,
            load=lambda _c, _pub: b"ok",
            project=_as_is,
            encode=lambda b: CachedValue.encoded_bytes(
                b,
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
            load=lambda _c, _pub: b"ok",
            project=_as_is,
            encode=lambda b, v=ver, d=defaults: CachedValue.encoded_bytes(
                b, version_key=v, run_defaults=d
            ),
        )
    assert len(wide._entries) == 257
    assert len(wide._run_defaults) == 257
    for idx in range(257):
        assert wide.get_run_defaults(("ver", idx)) == (f"cand-{idx}", "candidates", "selected_batches")

    tiny = WorkbenchReadCache(max_bytes=4096, max_entry_bytes=2048, max_entries=1)
    ver_a = ("ver", "run-a", 1)
    ver_b = ("ver", "run-b", 1)
    defaults_a = ("cand-a", "candidates", "selected_batches")

    def put_tiny(key: str, *, version_key: Any, run_defaults: Any = None) -> None:
        tiny.get_or_compute(
            key,
            slot_budget=budget,
            open_snapshot=lambda: nullcontext(None),
            read_actual_key=lambda _c: key,
            load=lambda _c, _pub: b"ok",
            project=_as_is,
            encode=lambda b: CachedValue.encoded_bytes(
                b, version_key=version_key, run_defaults=run_defaults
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


def test_single_slot_interleaved_eviction_restores_run_defaults_with_zero_misses(candidate_case, monkeypatch):
    """R6-MIN04：max_entries=1 并发下 B 中途逐出 A 的旧条目后，A 写回新条目仍同步恢复 _run_defaults，后续默认查询零漏命中。"""
    from dataclasses import replace

    from web.read_cache import _CACHE_EXTENSION
    from web.routes.workbench import run_decision as rd_mod

    case = candidate_case
    add_pair(case)
    case.conn.commit()
    run_a = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        case.accept(key="single-slot-run-a")["run_ref"], admit_claim=nullcontext(True)
    )
    run_b = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        case.accept(key="single-slot-run-b")["run_ref"], admit_claim=nullcontext(True)
    )
    assert run_a is not None and run_b is not None
    run_a_ref, run_b_ref = run_a["run_ref"], run_b["run_ref"]
    client, statements = traced_api(case)
    tiny_cache = WorkbenchReadCache(max_entries=1)
    case.app.extensions[_CACHE_EXTENSION] = tiny_cache

    # 1) 预热 run A 的 summary，建立 _run_defaults[ver_a]。
    assert client.get(BASE + "/runs/" + run_a_ref + "/decision/summary").status_code == 200
    assert len(tiny_cache._run_defaults) == 1
    ver_a, expected_defaults = next(iter(tiny_cache._run_defaults.items()))

    def evict_with_run_b():
        def _run_b():
            resp_b = case.app.test_client().get(BASE + "/runs/" + run_b_ref + "/decision/summary")
            assert resp_b.status_code == 200
            assert tiny_cache.get_run_defaults(ver_a) is None

        _run_daemon_threads([_run_b])

    # 2) run A 读 overview 时，在它的读快照关闭之后、写回缓存之前（快照外的投影步骤）插入 run B，逐出 A 的旧条目并清空
    #    _run_defaults[ver_a]。
    orig_read_decision = rd_mod.load_run_decision
    interleaved = False

    def interleaved_read_decision(*args: Any, **kwargs: Any):
        loaded = orig_read_decision(*args, **kwargs)

        def project():
            nonlocal interleaved
            data = loaded.project()
            if not interleaved:
                interleaved = True
                evict_with_run_b()
            return data

        return replace(loaded, _projection=project)

    with monkeypatch.context() as patch:
        patch.setattr(rd_mod, "load_run_decision", interleaved_read_decision)
        resp_a_overview = client.get(BASE + "/runs/" + run_a_ref + "/decision")
    assert resp_a_overview.status_code == 200
    assert interleaved is True
    # A 写回新条目时必然重新挂载 _run_defaults[ver_a]。
    assert tiny_cache.get_run_defaults(ver_a) == expected_defaults

    # 3) 随后对 run A 默认 overview 发起请求，直接命中规范化 LRU 键，0 次读模型 SQL。
    statements.clear()
    hit_overview = client.get(BASE + "/runs/" + run_a_ref + "/decision")
    assert hit_overview.status_code == 200
    assert not any("WorkbenchRunDecisionReadModels" in sql for sql in statements)

    # 4) resource-workspace 同路径验证：预热 ver_a 后在快照外的投影步骤里由 run B 逐出，写回时同样恢复 _run_defaults[ver_a]。
    orig_read_rw = rd_mod.load_resource_workspace
    interleaved_rw = False

    def interleaved_read_rw(*args: Any, **kwargs: Any):
        loaded = orig_read_rw(*args, **kwargs)

        def summary():
            nonlocal interleaved_rw
            data = loaded._summary()
            if not interleaved_rw:
                interleaved_rw = True
                evict_with_run_b()
            return data

        return replace(loaded, _summary=summary)

    with monkeypatch.context() as patch:
        patch.setattr(rd_mod, "load_resource_workspace", interleaved_read_rw)
        resp_a_rw = client.get(BASE + "/runs/" + run_a_ref + "/decision/resource-workspace")
    assert resp_a_rw.status_code == 200
    assert interleaved_rw is True
    assert tiny_cache.get_run_defaults(ver_a) == expected_defaults

    statements.clear()
    hit_rw = client.get(BASE + "/runs/" + run_a_ref + "/decision/resource-workspace")
    assert hit_rw.status_code == 200
    assert not any("WorkbenchRunDecisionReadModels" in sql for sql in statements)


def test_project_runs_after_the_read_snapshot_closes_and_encode_after_the_slot_releases(tmp_path):
    """读快照只包住 ``load``：从 ``project`` 开始到取完结果，连接已无事务、零 SQL，DELETE 模式下另一连接在 ``project``
    时能立刻提交；``encode`` 时读额度已还。"""
    import logging

    from core.infrastructure.database import ensure_schema
    from core.infrastructure.transaction import TransactionManager, has_active_transaction_on_current_thread
    from tests._support.sqlite_connection import open_test_connection

    db_path = tmp_path / "read-cache-phases.sqlite"
    ensure_schema(str(db_path), logging.getLogger("read-cache-phases"))
    reader, writer = open_test_connection(db_path), open_test_connection(db_path, timeout=0.2)
    try:
        assert reader.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        reader.execute("INSERT INTO Materials(material_id, name, unit) VALUES ('M-1', '原料', '件')")
        reader.commit()
        held = []

        class _TrackedBudget(ReadBudget):
            @contextmanager
            def slot(self, lane=None):
                with super().slot(lane):
                    held.append(True)
                    try:
                        yield
                    finally:
                        held.pop()

        cache, budget = WorkbenchReadCache(), _TrackedBudget(1)
        statements, phases = [], []
        reader.set_trace_callback(lambda sql: statements.append((phases[-1] if phases else "snapshot", sql)))

        def load(_ctx, publish_binding):
            phases.append("load")
            assert reader.in_transaction
            rows = [dict(row) for row in reader.execute("SELECT material_id, name FROM Materials ORDER BY material_id")]
            publish_binding(("materials", len(rows)))
            return rows

        def project(rows):
            phases.append("project")
            assert not reader.in_transaction and has_active_transaction_on_current_thread() is False
            assert held == [True]
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("INSERT INTO Materials(material_id, name, unit) VALUES ('M-2', '并发', '件')")
            writer.commit()
            return [row["material_id"] for row in rows]

        def encode(ids):
            phases.append("encode")
            assert held == []
            data = encode_json_bytes(ids)
            return CachedValue.encoded_bytes(data)

        payload = cache.get_or_compute(
            ("materials", 1),
            slot_budget=budget,
            open_snapshot=lambda: TransactionManager(reader).transaction(),
            read_actual_key=lambda _ctx: ("materials", 1),
            load=load,
            project=project,
            encode=encode,
        )
        reader.set_trace_callback(None)
        assert payload == encode_json_bytes(["M-1"])
        assert phases == ["load", "project", "encode"]
        # 读库全在快照里（开快照，``load`` 的查询与退出快照时的收尾）；``project`` 起到取完结果，这条连接一条 SQL 也没发。
        assert {phase for phase, _sql in statements} == {"snapshot", "load"}
        assert reader.execute("SELECT COUNT(*) FROM Materials").fetchone()[0] == 2
    finally:
        reader.close()
        writer.close()


def _commit_rename_from_second_connection(path, name):
    """A DELETE-journal writer on its own connection commits at once (200 ms busy timeout) while the request projects."""
    from tests._support.sqlite_connection import open_test_connection

    writer = open_test_connection(path, timeout=0.2)
    try:
        assert writer.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("UPDATE Machines SET name=? WHERE machine_id IN ('PRIVATE-M1', 'M1')", (name,))
        writer.commit()
    finally:
        writer.close()


def test_plan_workspace_projects_after_its_snapshot_without_sql_and_a_stale_leader_spares_its_follower(
    plan_api, monkeypatch
):
    """计划工作区只在 load 里读库：project 时请求连接没有事务、零 SQL，另一连接此刻提交的改名不进本次响应；
    同波次里带过期票的领头请求在宽读前就 409 私自出局，无票跟随者自己重读并拿到新版本。"""
    from flask import g

    from core.infrastructure.transaction import has_active_transaction_on_current_thread
    from core.services.workbench.plan.queries import PlanWorkspaceLoad, WorkbenchPlanQueryService
    from core.services.workbench.plan.read_context import PlanReadContext

    ref = plan_api.ref()
    path = "/" + ref + "/workspace"
    original_project, projected_sql = PlanWorkspaceLoad.project, []

    def observed_project(self):
        assert not g.db.in_transaction and has_active_transaction_on_current_thread() is False
        _commit_rename_from_second_connection(plan_api.path, "Renamed During Project")
        before = len(plan_api.statements)
        data = original_project(self)
        projected_sql.append(len(plan_api.statements) - before)
        return data

    with monkeypatch.context() as patch:
        patch.setattr(PlanWorkspaceLoad, "project", observed_project)
        first = plan_api.read(path)
    first_text = json.dumps(first, ensure_ascii=False)
    assert projected_sql == [0]
    assert "Machine one" in first_text and "Renamed During Project" not in first_text
    second = plan_api.read(path)
    assert "Renamed During Project" in json.dumps(second, ensure_ascii=False)
    v2_token = second["meta"]["snapshot_ref"]
    get_read_cache(plan_api.app).clear()

    from web.routes.workbench import plan_reads as plan_reads_route

    leader_in_load, workspace_reads = threading.Event(), []
    original_resolve, original_workspace = PlanReadContext.resolve, WorkbenchPlanQueryService.workspace
    orig_read_revs = plan_reads_route.read_source_revisions
    probe_barrier = threading.Barrier(2)
    advanced_to_v3 = threading.Event()

    def barrier_probe(conn, keys):
        revs = orig_read_revs(conn, keys)
        if probe_barrier.wait(timeout=10) == 0:
            # Advance DB from V2 to V3 right after both requests pass the V2 out-of-slot precheck.
            with plan_api.db() as wconn:
                wconn.execute("UPDATE Machines SET name='Renamed Before Snapshot' WHERE machine_id='PRIVATE-M1'")
            advanced_to_v3.set()
        assert advanced_to_v3.wait(timeout=10)
        if threading.current_thread().name == "follower":
            assert leader_in_load.wait(5)
        return revs

    with _sync_flight_waiters(monkeypatch, 1) as follower_waiting:
        def paused_resolve(self, plan_ref):
            if not leader_in_load.is_set():
                leader_in_load.set()
                assert follower_waiting.wait(5)
            return original_resolve(self, plan_ref)

        def counted_workspace(self, context, scope):
            workspace_reads.append(1)
            return original_workspace(self, context, scope)

        monkeypatch.setattr(plan_reads_route, "read_source_revisions", barrier_probe)
        monkeypatch.setattr(PlanReadContext, "resolve", paused_resolve)
        monkeypatch.setattr(WorkbenchPlanQueryService, "workspace", counted_workspace)

        def run_leader():
            threading.current_thread().name = "leader"
            response = plan_api.app.test_client().get(PLAN_BASE + path, query_string={"snapshot_ref": v2_token})
            return response.status_code, response.get_json()["error"]["code"]

        def run_follower():
            threading.current_thread().name = "follower"
            response = plan_api.app.test_client().get(PLAN_BASE + path)
            return response.status_code, json.dumps(response.get_json(), ensure_ascii=False)

        leader, (follower_status, follower_text) = _run_daemon_threads([run_leader, run_follower])

    assert leader == (409, "snapshot_stale")
    assert follower_status == 200 and "Renamed Before Snapshot" in follower_text
    assert workspace_reads == [1]


def test_decision_overview_projects_after_its_snapshot_without_sql_and_a_stale_leader_spares_its_follower(
    candidate_case, monkeypatch
):
    """决策总览只在 load 里读归档：project 时请求连接没有事务、零 SQL，另一连接此刻能立刻提交；同波次里票面比较基准
    与默认不同的领头请求在宽读归档前就 409 私自出局，无票跟随者自己重读并拿到总览。"""
    from flask import g

    from core.infrastructure.transaction import has_active_transaction_on_current_thread
    from core.services.workbench.run import decision as decision_module
    from core.services.workbench.run.decision_session import DecisionLoad
    from core.services.workbench.run.decision_source import DecisionSource

    case = candidate_case
    run_ref, refs = compute_two_objectives(case)
    client, statements = traced_api(case)
    path = BASE + "/runs/" + run_ref + "/decision"
    original_project, projected_sql = DecisionLoad.project, []

    def observed_project(self):
        assert not g.db.in_transaction and has_active_transaction_on_current_thread() is False
        _commit_rename_from_second_connection(case.path, "Renamed During Project")
        before = len(statements)
        data = original_project(self)
        projected_sql.append(len(statements) - before)
        return data

    with monkeypatch.context() as patch:
        patch.setattr(DecisionLoad, "project", observed_project)
        first = client.get(path)
    assert first.status_code == 200, first.get_json()
    assert projected_sql == [0]
    assert case.conn.execute("SELECT name FROM Machines WHERE machine_id='M1'").fetchone()[0] == "Renamed During Project"
    default_reference = first.get_json()["data"]["scope"]["reference"]["candidate_ref"]
    other = next(ref for ref in refs if ref != default_reference)
    stale = client.get(path, query_string={"reference_candidate_ref": other})
    assert stale.status_code == 200
    # The request names no comparison field, so the token passes the known-field gate and fails only on binding.
    other_scope_token = stale.get_json()["meta"]["snapshot_ref"]
    get_read_cache(case.app).clear()

    leader_in_load, wide_reads = threading.Event(), []
    original_preload, original_materialize = DecisionSource.preload_official, decision_module.materialize_enriched

    with _sync_flight_waiters(monkeypatch, 1) as follower_waiting:
        def paused_preload(self):
            if not leader_in_load.is_set():
                leader_in_load.set()
                assert follower_waiting.wait(5)
            return original_preload(self)

        def counted_materialize(source, keys, **kwargs):
            wide_reads.append(1)
            return original_materialize(source, keys, **kwargs)

        monkeypatch.setattr(DecisionSource, "preload_official", paused_preload)
        monkeypatch.setattr(decision_module, "materialize_enriched", counted_materialize)

        def run_leader():
            response = case.app.test_client().get(path, query_string={"snapshot_ref": other_scope_token})
            return response.status_code, response.get_json()["error"]["code"]

        def run_follower():
            assert leader_in_load.wait(5)
            response = case.app.test_client().get(path)
            return response.status_code, response.get_json()["data"]["scope"]["reference"]["candidate_ref"]

        leader, follower = _run_daemon_threads([run_leader, run_follower])

    assert leader == (409, "snapshot_stale")
    assert follower == (200, default_reference)
    assert wide_reads == [1]


def test_read_budget_forbids_nested_slot_acquisition_even_across_distinct_pools():
    budget_a, budget_b = ReadBudget(2), ReadBudget(2)
    with budget_a.slot():
        with pytest.raises(RuntimeError, match="Nested ReadBudget.slot"):
            with budget_a.slot():
                pass
        with pytest.raises(RuntimeError, match="Nested ReadBudget.slot"):
            with budget_b.slot():
                pass
    # Exiting the outer slot restores thread state symmetrically.
    with budget_a.slot():
        pass
    with budget_b.slot():
        pass


def test_read_cache_same_lane_generation_cancels_stale_follower_without_kicking_newer_request(monkeypatch):
    """M-03 Safety+Liveness: verify both probe_flight (line 325) and wait_flight (line 433) wake-up
    lane_seq supersession checks deterministically, even when the retry target is already resident in LRU
    (so read_budget.slot() is never entered on retry and commenting out either wake-up check must fail)."""

    # Part 1: probe_flight wake-up check with pre-populated LRU on actual_key via public get_or_compute.
    cache1, budget1 = WorkbenchReadCache(), ReadBudget(1)
    leader_entered, allow_leader_abort = threading.Event(), threading.Event()
    out1, err1 = {}, {}
    follower_slot_entries = 0
    orig_slot1 = budget1.slot

    @contextmanager
    def counted_slot1(*args, **kwargs):
        nonlocal follower_slot_entries
        if kwargs.get("lane") == "lane-A":
            follower_slot_entries += 1
        with orig_slot1(*args, **kwargs):
            yield

    monkeypatch.setattr(budget1, "slot", counted_slot1)

    def run_p1_leader() -> None:
        try:
            cache1.get_or_compute(
                ("p1", "K_WAIT"),
                slot_budget=budget1,
                open_snapshot=lambda: nullcontext("ctx"),
                read_actual_key=lambda _ctx: ("p1", "K_CACHED_NEXT"),
                load=lambda _ctx, _pub: (
                    leader_entered.set(),
                    allow_leader_abort.wait(5),
                    (_ for _ in ()).throw(PrivateRequestAbort(WorkbenchCommandRejected("snapshot_stale", "stale", 409))),
                ),
                project=_as_is,
                encode=CachedValue.structured_snapshot,
                lane=None,
            )
        except BaseException as exc:
            err1["leader"] = exc

    def run_p1_follower(name: str, lane: str) -> None:
        try:
            out1[name] = cache1.get_or_compute(
                ("p1", "K_WAIT"),
                slot_budget=budget1,
                open_snapshot=lambda: nullcontext("ctx"),
                read_actual_key=lambda _ctx: ("p1", "K_WAIT"),
                load=lambda _ctx, _pub: "FRESH",
                project=_as_is,
                encode=CachedValue.structured_snapshot,
                lane=lane,
            )
        except BaseException as exc:
            err1[name] = exc

    with _sync_flight_waiters(monkeypatch, 2) as waiters_ready:
        t_lead = threading.Thread(target=run_p1_leader, daemon=True)
        t_lead.start()
        assert leader_entered.wait(5), "p1 leader did not enter load"

        t_stale = threading.Thread(target=run_p1_follower, args=("stale_a", "lane-A"), daemon=True)
        t_other = threading.Thread(target=run_p1_follower, args=("other_b", "lane-B"), daemon=True)
        t_stale.start()
        t_other.start()
        if not waiters_ready.wait(5):
            pytest.fail("probe_flight followers did not deterministically enter flight.event.wait()")

        # Warm ("p1", "K_CACHED_NEXT") via public get_or_compute(store_key=...) while leader is paused.
        assert (
            cache1.get_or_compute(
                ("p1", "SEED_NEXT"),
                slot_budget=ReadBudget(1),
                open_snapshot=lambda: nullcontext("ctx"),
                read_actual_key=lambda _ctx: ("p1", "SEED_NEXT"),
                load=lambda _ctx, _pub: "STALE_BYPASS",
                project=_as_is,
                encode=lambda v: CachedValue.structured_snapshot(v, store_key=("p1", "K_CACHED_NEXT")),
            )
            == "STALE_BYPASS"
        )
        # Supersede lane-A generation while stale_a is parked on probe_flight.event.wait().
        budget1.register_lane("lane-A")
        allow_leader_abort.set()
        for t in (t_lead, t_stale, t_other):
            t.join(timeout=5)
            assert not t.is_alive()

    assert isinstance(err1.get("leader"), WorkbenchCommandRejected) and err1["leader"].status == 409
    assert isinstance(err1.get("stale_a"), WorkbenchCommandRejected) and err1["stale_a"].status == 499
    assert "stale_a" not in out1
    assert follower_slot_entries == 0
    # Other-lane follower retries onto pre-populated actual_key LRU and succeeds.
    assert out1 == {"other_b": "STALE_BYPASS"}

    # Part 2: wait_flight wake-up check when V1 leader joins V2 inflight and wakes on abort.
    cache2, budget2 = WorkbenchReadCache(), ReadBudget(2)
    v2_entered, allow_v2_abort = threading.Event(), threading.Event()
    out2, err2 = {}, {}

    def run_v2_aborting_leader() -> None:
        try:
            cache2.get_or_compute(
                ("p2", "V2"),
                slot_budget=budget2,
                open_snapshot=lambda: nullcontext("ctx"),
                read_actual_key=lambda _ctx: ("p2", "V2_NEXT"),
                load=lambda _ctx, _pub: (
                    v2_entered.set(),
                    allow_v2_abort.wait(5),
                    (_ for _ in ()).throw(PrivateRequestAbort(WorkbenchCommandRejected("snapshot_stale", "stale", 409))),
                ),
                project=_as_is,
                encode=CachedValue.structured_snapshot,
                lane=None,
            )
        except BaseException as exc:
            err2["v2"] = exc

    def run_v1_joining_leader() -> None:
        try:
            out2["v1"] = cache2.get_or_compute(
                ("p2", "V1"),
                slot_budget=budget2,
                open_snapshot=lambda: nullcontext("ctx"),
                read_actual_key=lambda _ctx: ("p2", "V2"),
                load=lambda _ctx, _pub: "UNEXPECTED",
                project=_as_is,
                encode=CachedValue.structured_snapshot,
                lane="lane-W",
            )
        except BaseException as exc:
            err2["v1"] = exc

    with _sync_flight_waiters(monkeypatch, 1) as wait_flight_ready:
        t_v2 = threading.Thread(target=run_v2_aborting_leader, daemon=True)
        t_v2.start()
        assert v2_entered.wait(5), "v2 leader did not enter load"

        t_v1 = threading.Thread(target=run_v1_joining_leader, daemon=True)
        t_v1.start()
        if not wait_flight_ready.wait(5):
            pytest.fail("V1 leader did not deterministically enter wait_flight.event.wait()")

        # Warm ("p2", "V2_NEXT") via public get_or_compute(store_key=...) while V2 leader is paused.
        assert (
            cache2.get_or_compute(
                ("p2", "SEED_V2_NEXT"),
                slot_budget=ReadBudget(1),
                open_snapshot=lambda: nullcontext("ctx"),
                read_actual_key=lambda _ctx: ("p2", "SEED_V2_NEXT"),
                load=lambda _ctx, _pub: "WAIT_FLIGHT_BYPASS",
                project=_as_is,
                encode=lambda v: CachedValue.structured_snapshot(v, store_key=("p2", "V2_NEXT")),
            )
            == "WAIT_FLIGHT_BYPASS"
        )
        # Supersede lane-W while V1 is blocked on wait_flight.event.wait().
        budget2.register_lane("lane-W")
        allow_v2_abort.set()
        for t in (t_v2, t_v1):
            t.join(timeout=5)
            assert not t.is_alive()

    assert isinstance(err2.get("v2"), WorkbenchCommandRejected) and err2["v2"].status == 409
    assert isinstance(err2.get("v1"), WorkbenchCommandRejected) and err2["v1"].status == 499
    assert "v1" not in out2


def test_two_step_same_lane_shared_seq_prevents_old_req_from_kicking_newer_req_in_step2(
    dashboard_case, monkeypatch
):
    """S52-1 Safety+Liveness: Req 1 computes Step 1 chassis while same-lane Req 2 joins Step 1 as Follower;
    after Step 1 wakes both, Req 2 queues in Step 2 first and slower Req 1 enters Step 2 later.
    Because each request registers its lane sequence ONCE at entry and reuses it across Step 1 and Step 2,
    Req 1 MUST exit 499 and NEVER supersede the newer Req 2 (which MUST return 200)."""
    from web.routes.workbench import dashboard as dashboard_route
    from web.routes.workbench import dashboard_analysis as dashboard_analysis_route
    from web.runtime_host import install_wall_clock

    def wait_until(pred, msg: str) -> None:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if pred():
                return
            time.sleep(0.005)
        raise AssertionError(msg)

    # Part A: direct WorkbenchReadCache + ReadBudget two-step gating (proves get_or_compute rejects stale lane_seq).
    cache_a, budget_a = WorkbenchReadCache(), ReadBudget(1)
    step1_in_load = threading.Event()
    blocker_holding = threading.Event()
    release_blocker = threading.Event()
    req2_queued_step2 = threading.Event()
    res_a: dict = {}
    err_a: dict = {}

    with _sync_flight_waiters(monkeypatch, 1) as follower_waiting_a:
        def step1_load(_ctx: Any, _pub: Callable[[Any], None]) -> str:
            step1_in_load.set()
            assert follower_waiting_a.wait(5)
            return "shared-chassis"

        def hold_slot_a() -> None:
            assert step1_in_load.wait(5)
            with budget_a.slot():
                blocker_holding.set()
                assert release_blocker.wait(5)

        def run_req1_a() -> None:
            try:
                seq1 = budget_a.register_lane("lane-s52")
                chassis = cache_a.get_or_compute(
                    ("s52-step1", 1),
                    slot_budget=budget_a,
                    open_snapshot=lambda: nullcontext("ctx"),
                    read_actual_key=lambda _c: ("s52-step1", 1),
                    load=step1_load,
                    project=_as_is,
                    encode=CachedValue.structured_snapshot,
                    lane="lane-s52",
                    lane_seq=seq1,
                )
                assert chassis == "shared-chassis"
                assert req2_queued_step2.wait(5)
                res_a["req1"] = cache_a.get_or_compute(
                    ("s52-step2", "req1"),
                    slot_budget=budget_a,
                    open_snapshot=lambda: nullcontext("ctx"),
                    read_actual_key=lambda _c: ("s52-step2", "req1"),
                    load=lambda _c, _p: "board-req1",
                    project=_as_is,
                    encode=CachedValue.structured_snapshot,
                    lane="lane-s52",
                    lane_seq=seq1,
                )
            except BaseException as exc:
                err_a["req1"] = exc

        def run_req2_a() -> None:
            try:
                assert step1_in_load.wait(5)
                wait_until(lambda: len(budget_a._waiting) == 1, "blocker did not queue behind req1 in step1")
                seq2 = budget_a.register_lane("lane-s52")
                chassis = cache_a.get_or_compute(
                    ("s52-step1", 1),
                    slot_budget=budget_a,
                    open_snapshot=lambda: nullcontext("ctx"),
                    read_actual_key=lambda _c: ("s52-step1", 1),
                    load=step1_load,
                    project=_as_is,
                    encode=CachedValue.structured_snapshot,
                    lane="lane-s52",
                    lane_seq=seq2,
                )
                assert chassis == "shared-chassis"
                assert blocker_holding.wait(5)
                res_a["req2"] = cache_a.get_or_compute(
                    ("s52-step2", "req2"),
                    slot_budget=budget_a,
                    open_snapshot=lambda: nullcontext("ctx"),
                    read_actual_key=lambda _c: ("s52-step2", "req2"),
                    load=lambda _c, _p: "board-req2",
                    project=_as_is,
                    encode=CachedValue.structured_snapshot,
                    lane="lane-s52",
                    lane_seq=seq2,
                )
            except BaseException as exc:
                err_a["req2"] = exc

        t_req1_a = threading.Thread(target=run_req1_a, daemon=True)
        t_block_a = threading.Thread(target=hold_slot_a, daemon=True)
        t_req2_a = threading.Thread(target=run_req2_a, daemon=True)
        t_req1_a.start()
        t_block_a.start()
        t_req2_a.start()

        assert blocker_holding.wait(5)
        wait_until(lambda: len(budget_a._waiting) == 1, "req2 did not queue in step2")
        req2_queued_step2.set()

        t_req1_a.join(timeout=5)
        assert not t_req1_a.is_alive()
        assert isinstance(err_a.get("req1"), WorkbenchCommandRejected)
        assert err_a["req1"].code == "request_superseded" and err_a["req1"].status == 499
        assert len(budget_a._waiting) == 1 and budget_a._waiting[0].superseded is False

        release_blocker.set()
        t_block_a.join(timeout=5)
        t_req2_a.join(timeout=5)
        assert not t_block_a.is_alive() and not t_req2_a.is_alive()

    assert res_a == {"req2": "board-req2"}
    assert "req2" not in err_a

    # Part B: real Flask GET /api/workbench/v1/dashboard route with cross-second Step 2 keys.
    client = dashboard_api(dashboard_case)
    app = client.application
    tick_lock = threading.Lock()
    tick = [0]

    def advancing_clock() -> datetime:
        with tick_lock:
            offset = tick[0]
            tick[0] += 1
        return DASHBOARD_NOW + timedelta(seconds=offset)

    install_wall_clock(app, advancing_clock)
    budget_b = ReadBudget(1)
    req1_in_chassis = threading.Event()
    blocker_b_holding = threading.Event()
    release_blocker_b = threading.Event()
    req2_b_queued_step2 = threading.Event()
    req1_tid: List[int] = []
    http_out: dict = {}

    orig_capture = dashboard_analysis_route.capture_plan_chassis_facts
    orig_get_chassis = dashboard_route.get_dashboard_plan_chassis

    with _sync_flight_waiters(monkeypatch, 1) as follower_waiting_b:
        def gated_capture(conn, **kwargs):
            req1_in_chassis.set()
            assert follower_waiting_b.wait(5)
            return orig_capture(conn, **kwargs)

        def gated_get_chassis(conn, **kwargs):
            chassis = orig_get_chassis(conn, **kwargs)
            if req1_tid and threading.get_ident() == req1_tid[0]:
                assert req2_b_queued_step2.wait(5)
            else:
                assert blocker_b_holding.wait(5)
            return chassis

        with monkeypatch.context() as patch:
            patch.setattr(dashboard_route, "PLAN_READ_SLOTS", budget_b)
            patch.setattr(dashboard_analysis_route, "PLAN_READ_SLOTS", budget_b)
            patch.setattr(dashboard_analysis_route, "capture_plan_chassis_facts", gated_capture)
            patch.setattr(dashboard_route, "get_dashboard_plan_chassis", gated_get_chassis)

            def hold_slot_b() -> None:
                assert req1_in_chassis.wait(5)
                with budget_b.slot():
                    blocker_b_holding.set()
                    assert release_blocker_b.wait(5)

            def run_http_req1() -> None:
                req1_tid.append(threading.get_ident())
                resp = app.test_client().get(
                    "/api/workbench/v1/dashboard",
                    headers={"X-Workbench-Read-Lane": "dashboard-lane-s52"},
                )
                http_out["req1"] = (resp.status_code, resp.get_json())

            def run_http_req2() -> None:
                assert req1_in_chassis.wait(5)
                wait_until(lambda: len(budget_b._waiting) == 1, "blocker_b did not queue behind req1")
                resp = app.test_client().get(
                    "/api/workbench/v1/dashboard",
                    query_string={"category": "delivery"},
                    headers={"X-Workbench-Read-Lane": "dashboard-lane-s52"},
                )
                http_out["req2"] = (resp.status_code, resp.get_json())

            t1 = threading.Thread(target=run_http_req1, daemon=True)
            tb = threading.Thread(target=hold_slot_b, daemon=True)
            t2 = threading.Thread(target=run_http_req2, daemon=True)
            t1.start()
            tb.start()
            t2.start()

            assert blocker_b_holding.wait(5)
            wait_until(lambda: len(budget_b._waiting) == 1, "http req2 did not queue in Step 2")
            req2_b_queued_step2.set()

            t1.join(timeout=5)
            assert not t1.is_alive()
            assert http_out["req1"][0] == 499
            assert http_out["req1"][1]["error"]["code"] == "request_superseded"
            assert len(budget_b._waiting) == 1 and budget_b._waiting[0].superseded is False

            release_blocker_b.set()
            tb.join(timeout=5)
            t2.join(timeout=5)
            assert not tb.is_alive() and not t2.is_alive()

    assert http_out["req2"][0] == 200
    assert http_out["req2"][1]["data"]["scope"]["category"] == "delivery"


def test_actual_gantt_stale_token_skips_version_graph_load_and_returns_409(plan_api, monkeypatch):
    """S52-4 / N-11: with PLAN_READ_SLOTS(2) completely occupied, stale-token actual-gantt workspace and CSV
    export both return 409 snapshot_stale immediately without queuing or loading version_graph."""
    from concurrent.futures import ThreadPoolExecutor

    from flask import Blueprint

    from web.routes.workbench import actual_gantt as actual_gantt_route
    from web.routes.workbench.read_budget import PLAN_READ_SLOTS

    bp = Blueprint("actual_gantt_s52_test", __name__)
    actual_gantt_route.register_actual_gantt_routes(bp)
    plan_api.app.register_blueprint(bp)

    ref = plan_api.ref()
    client = plan_api.app.test_client()
    graph_calls: List[int] = []
    orig_get_graph = actual_gantt_route._get_actual_version_gantt_bytes

    def tracked_get_graph(cache, conn, version, **kwargs):
        graph_calls.append(int(version))
        return orig_get_graph(cache, conn, version, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(actual_gantt_route, "_get_actual_version_gantt_bytes", tracked_get_graph)

        first = client.post("/api/workbench/v1/actual-gantt", json={"plan_ref": ref})
        assert first.status_code == 200, first.get_json()
        token = first.get_json()["meta"]["snapshot_ref"]
        assert len(graph_calls) == 1

        # Matching token still calls _get_actual_version_gantt_bytes and succeeds.
        same = client.post("/api/workbench/v1/actual-gantt", json={"plan_ref": ref, "snapshot_ref": token})
        assert same.status_code == 200, same.get_json()
        assert len(graph_calls) == 2

        # Advance an ACTUAL_GANTT_SOURCE_KEYS source revision and clear cache.
        with plan_api.db() as conn:
            conn.execute("UPDATE Machines SET name='Gantt Stale Check' WHERE machine_id='PRIVATE-M1'")
        get_read_cache(plan_api.app).clear()
        graph_calls.clear()

        # Saturate both PLAN_READ_SLOTS(2) slots with unbounded wait so any slot acquisition blocks until finally.
        slot_entered = [threading.Event(), threading.Event()]
        release_slots = threading.Event()

        def hold_slot(idx: int) -> None:
            with PLAN_READ_SLOTS.slot():
                slot_entered[idx].set()
                release_slots.wait()

        holders = [threading.Thread(target=hold_slot, args=(i,), daemon=True) for i in range(2)]
        for h in holders:
            h.start()
        pool = ThreadPoolExecutor(max_workers=2)
        try:
            assert all(ev.wait(5) for ev in slot_entered), "failed to saturate PLAN_READ_SLOTS(2)"
            ws_fut = pool.submit(
                lambda: plan_api.app.test_client().post(
                    "/api/workbench/v1/actual-gantt",
                    json={"plan_ref": ref, "snapshot_ref": token},
                )
            )
            csv_fut = pool.submit(
                lambda: plan_api.app.test_client().post(
                    "/api/workbench/v1/actual-gantt/export",
                    json={"plan_ref": ref, "snapshot_ref": token, "format": "csv"},
                )
            )
            stale_ws = ws_fut.result(timeout=2)
            stale_csv = csv_fut.result(timeout=2)
            assert not release_slots.is_set()
            assert all(h.is_alive() for h in holders)
            assert stale_ws.status_code == 409, stale_ws.get_json()
            assert stale_ws.get_json()["error"]["code"] == "snapshot_stale"
            assert stale_csv.status_code == 409, stale_csv.get_json()
            assert stale_csv.get_json()["error"]["code"] == "snapshot_stale"
            assert graph_calls == []
        finally:
            release_slots.set()
            pool.shutdown(wait=True)
            for h in holders:
                h.join(timeout=5)
                assert not h.is_alive()


def test_cached_value_typed_factories_reject_direct_init_and_bare_containers():
    from dataclasses import dataclass

    @dataclass(frozen=True)
    class _ValidEnvelope:
        data: bytes

        def encoded_byte_count(self) -> int:
            return len(self.data)

    @dataclass(frozen=True)
    class _ValidSnapshot:
        label: str

    with pytest.raises(TypeError, match="cannot be instantiated directly"):
        CachedValue(b"raw", "encoded_bytes")

    with pytest.raises(TypeError, match="requires bytes or EncodedBytesPayload"):
        CachedValue.encoded_bytes({"not": "bytes"})  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="requires bytes or EncodedBytesPayload"):
        CachedValue.encoded_bytes(_ValidSnapshot("x"))  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="requires an immutable typed snapshot"):
        CachedValue.structured_snapshot({"bare": 1})  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="requires an immutable typed snapshot"):
        CachedValue.structured_snapshot([1, 2, 3])  # type: ignore[arg-type]

    with pytest.raises(TypeError, match="requires an immutable typed snapshot"):
        CachedValue.structured_snapshot({1, 2})  # type: ignore[arg-type]

    env = _ValidEnvelope(b"hello")
    assert CachedValue.encoded_bytes(b"abc").payload == b"abc"
    assert CachedValue.encoded_bytes(env).payload is env
    snap = _ValidSnapshot("ok")
    assert CachedValue.structured_snapshot(snap).payload is snap
    # wave_only allows arbitrary transient payloads without storing them.
    assert CachedValue.wave_only({"transient": True}).payload == {"transient": True}


def test_structured_snapshot_k2_eviction_shared_run_defaults_and_inflight_peak_release(monkeypatch):
    import gc
    import weakref
    from dataclasses import dataclass

    @dataclass(frozen=True)
    class _Snap:
        tag: str

    cache = WorkbenchReadCache(max_snapshot_slots=2)
    budget = ReadBudget(2)

    def put_snap(key: Any, tag: str, *, version_key: Any = None, run_defaults: Any = None) -> _Snap:
        return cache.get_or_compute(
            key,
            slot_budget=budget,
            open_snapshot=lambda: nullcontext(None),
            read_actual_key=lambda _c: key,
            load=lambda _c, _pub: _Snap(tag),
            project=_as_is,
            encode=lambda s: CachedValue.structured_snapshot(
                s, version_key=version_key, run_defaults=run_defaults
            ),
        )

    ver = ("shared-ver", 1)
    defaults = ("cand-1", "candidates", "selected_batches")
    s1 = put_snap(("snap", 1), "one", version_key=ver, run_defaults=defaults)
    s2 = put_snap(("snap", 2), "two")
    assert list(cache._snapshots) == [("snap", 1), ("snap", 2)]
    assert len(cache._entries) == 0
    assert cache.get_run_defaults(ver) == defaults

    # Also store a byte entry under the same version_key -> shared refcount becomes 2.
    assert cache.put_encoded_bytes(("bytes", 1), b"payload", version_key=ver) is True
    assert cache._version_entry_counts == {ver: 2}

    # Touch ("snap", 1) so ("snap", 2) becomes LRU; inserting ("snap", 3) evicts ("snap", 2).
    assert cache.get_cached(("snap", 1)) is s1
    s2_ref = weakref.ref(s2)
    del s2
    put_snap(("snap", 3), "three")
    gc.collect()
    assert list(cache._snapshots) == [("snap", 1), ("snap", 3)]
    assert s2_ref() is None

    # Inserting ("snap", 4) evicts ("snap", 1), dropping shared refcount from 2 to 1;
    # run_defaults MUST remain alive because ("bytes", 1) is still resident in _entries!
    put_snap(("snap", 4), "four")
    assert list(cache._snapshots) == [("snap", 3), ("snap", 4)]
    assert cache._version_entry_counts == {ver: 1}
    assert cache.get_run_defaults(ver) == defaults

    # wave_only shares across concurrent same-wave waiters without entering either container.
    wave_calls = 0

    with _sync_flight_waiters(monkeypatch, 3) as all_waiting:
        def wave_load(_c: Any, _pub: Callable[[Any], None]) -> _Snap:
            nonlocal wave_calls
            wave_calls += 1
            assert all_waiting.wait(timeout=5), "3 same-wave waiters did not enter _Flight.event.wait()"
            return _Snap("wave")

        def wave_worker() -> _Snap:
            return cache.get_or_compute(
                ("wave", 1),
                slot_budget=budget,
                open_snapshot=lambda: nullcontext(None),
                read_actual_key=lambda _c: ("wave", 1),
                load=wave_load,
                project=_as_is,
                encode=CachedValue.wave_only,
            )

        wave_results = _run_daemon_threads([wave_worker] * 4)
    assert wave_calls == 1
    assert all(res is wave_results[0] and res.tag == "wave" for res in wave_results)
    assert ("wave", 1) not in cache._entries and ("wave", 1) not in cache._snapshots

    # Verify get_or_compute drops loaded before encode() and raw_result before _finish_flights().
    class _BigLoaded:
        pass

    class _BigRaw:
        pass

    loaded_ref: List[weakref.ReferenceType[_BigLoaded]] = []
    raw_ref: List[weakref.ReferenceType[_BigRaw]] = []
    loaded_alive_in_encode: List[bool] = []
    raw_alive_in_finish: List[bool] = []

    orig_finish = cache._finish_flights

    def observed_finish(*args: Any, **kwargs: Any) -> None:
        gc.collect()
        if raw_ref:
            raw_alive_in_finish.append(raw_ref[0]() is not None)
        orig_finish(*args, **kwargs)

    cache._finish_flights = observed_finish  # type: ignore[method-assign]

    def load_big(_c: Any, _pub: Callable[[Any], None]) -> _BigLoaded:
        obj = _BigLoaded()
        loaded_ref.append(weakref.ref(obj))
        return obj

    def project_big(_loaded: _BigLoaded) -> _BigRaw:
        raw = _BigRaw()
        raw_ref.append(weakref.ref(raw))
        return raw

    def encode_big(_raw: _BigRaw) -> CachedValue[bytes]:
        gc.collect()
        loaded_alive_in_encode.append(loaded_ref[0]() is not None)
        return CachedValue.encoded_bytes(b"done")

    assert (
        cache.get_or_compute(
            ("peak-release", 1),
            slot_budget=budget,
            open_snapshot=lambda: nullcontext(None),
            read_actual_key=lambda _c: ("peak-release", 1),
            load=load_big,
            project=project_big,
            encode=encode_big,
        )
        == b"done"
    )
    assert loaded_alive_in_encode == [False]
    assert raw_alive_in_finish == [False]

    # seal_and_clear clears BOTH byte pool and snapshot slots and blocks late backfills into either.
    cache.seal_and_clear()
    assert len(cache._entries) == 0 and len(cache._snapshots) == 0
    assert cache._total_bytes == 0 and cache._version_entry_counts == {} and cache._run_defaults == {}
    assert cache.put_encoded_bytes(("after-seal", 1), b"x") is False
    assert put_snap(("after-seal", 2), "late").tag == "late"
    assert len(cache._entries) == 0 and len(cache._snapshots) == 0


def test_official_version_delivery_bytes_shared_across_plan_export_dashboard_overdue_and_actual_gantt(
    plan_api, monkeypatch
):
    """正式版含超期批次时：串行访问 /workspace -> /tasks?page=2 -> /gantt-graph -> /export -> 时间窗 /workspace
    -> 看板 /dashboard -> 报表 /reports/overdue：
    1) 普通计划 /workspace、/tasks、/gantt-graph 0 次读取 _GANTT_NODE_RESERVATION_COLUMNS 预约列且节点不含 reservation，
       并由同连接现场实际甘特 /actual-gantt 读取预约列与产出 reservation 作为正对照；
    2) 正式版超期诊断 Go 投影 build_official_plan_diagnosis_frame 仅执行 1 次，跨 4 入口共享
       ("official_version_delivery", version) 原始 JSON 字节（含 nav_facts 不含 check_targets），且 4 入口同批
       delay_diagnosis["check_targets"] 均非空并携带正确 carrier 导航字段；
    3) 现场实际甘特连续两次请求复用同一份 ("actual_version_gantt_bytes", version) 字节。"""
    from flask import Blueprint

    from core.services.workbench.plan import delivery as delivery_mod
    from data.repositories.schedule_plan_query_repo import _GANTT_NODE_RESERVATION_COLUMNS
    from tests.workbench.plan_catalog_support import insert_schedule_rows
    from web.routes.workbench import actual_gantt as actual_gantt_route
    from web.routes.workbench import dashboard as dashboard_route
    from web.routes.workbench import plan_reads as plan_reads_route
    from web.routes.workbench import reports as reports_route

    bp = Blueprint("serial_reuse_e2e_test", __name__)
    dashboard_route.register_dashboard_routes(bp)
    reports_route.register_report_routes(bp)
    actual_gantt_route.register_actual_gantt_routes(bp)
    plan_api.app.register_blueprint(bp)
    plan_api.app.extensions.setdefault("aps.ensure_request_db", lambda: None)

    # 构造 3 个独立批次（共 4 道工序）：
    # - CAT-B（窗内超期，交期 09-08，安排在 09-09T22:30~09-10T06:30）
    # - WIN-IN-ONTIME（窗内按期，交期 09-20，安排在 09-10T08:00~10:00）
    # - WIN-OUT-OVERDUE（窗外超期，交期 09-08，2 道工序全在 09-12，彻底落在 09-10 时间窗外）
    with plan_api.db() as conn:
        conn.execute("UPDATE Batches SET due_date = '2026-09-08' WHERE batch_id = 'CAT-B'")
        conn.execute("UPDATE ScheduleVersionBatches SET due_date = '2026-09-08' WHERE version = 3 AND batch_id = 'CAT-B'")
        conn.execute("INSERT INTO Batches(batch_id, part_no, quantity, due_date) VALUES ('WIN-IN-ONTIME', 'CAT-P', 1, '2026-09-20')")
        conn.execute("INSERT INTO Batches(batch_id, part_no, quantity, due_date) VALUES ('WIN-OUT-OVERDUE', 'CAT-P', 1, '2026-09-08')")
        in_op = conn.execute(
            "INSERT INTO BatchOperations(op_code, batch_id, seq, op_type_name, setup_us, unit_us) "
            "VALUES ('WIN-IN-OP1', 'WIN-IN-ONTIME', 1, 'In-window op', 0, 0)"
        ).lastrowid
        out_op1 = conn.execute(
            "INSERT INTO BatchOperations(op_code, batch_id, seq, op_type_name, setup_us, unit_us) "
            "VALUES ('WIN-OUT-OP1', 'WIN-OUT-OVERDUE', 1, 'Out-window op 1', 0, 0)"
        ).lastrowid
        out_op2 = conn.execute(
            "INSERT INTO BatchOperations(op_code, batch_id, seq, op_type_name, setup_us, unit_us) "
            "VALUES ('WIN-OUT-OP2', 'WIN-OUT-OVERDUE', 2, 'Out-window op 2', 0, 0)"
        ).lastrowid
        insert_schedule_rows(
            conn,
            3,
            [
                {
                    "op_id": in_op,
                    "start_time": "2026-09-10T08:00:00",
                    "end_time": "2026-09-10T10:00:00",
                    "machine_id": "PRIVATE-M1",
                    "operator_id": "PRIVATE-O1",
                },
                {
                    "op_id": out_op1,
                    "start_time": "2026-09-12T08:00:00",
                    "end_time": "2026-09-12T10:00:00",
                    "machine_id": "PRIVATE-M1",
                    "operator_id": "PRIVATE-O1",
                },
                {
                    "op_id": out_op2,
                    "start_time": "2026-09-12T10:00:00",
                    "end_time": "2026-09-12T12:00:00",
                    "machine_id": "PRIVATE-M1",
                    "operator_id": "PRIVATE-O1",
                },
            ],
        )
        task_refs_by_batch: dict = {}
        for b_id, t_ref in conn.execute("SELECT batch_id, task_ref FROM Schedule WHERE version = 3"):
            task_refs_by_batch.setdefault(b_id, set()).add(t_ref)
        batch_refs_by_id = {
            b_id: b_ref
            for b_id, b_ref in conn.execute("SELECT batch_id, batch_ref FROM ScheduleVersionBatches WHERE version = 3")
        }

    ref = plan_api.ref(3)
    cache = get_read_cache(plan_api.app)
    cache.clear()
    client = plan_api.app.test_client()

    diag_calls: List[int] = []
    orig_diag = delivery_mod.build_official_plan_diagnosis_frame

    def counted_diag(*args: Any, **kwargs: Any):
        diag_calls.append(1)
        return orig_diag(*args, **kwargs)

    actual_graph_input_calls: List[int] = []
    orig_actual_inputs = actual_gantt_route.read_actual_version_gantt_inputs

    def counted_actual_inputs(*args: Any, **kwargs: Any):
        actual_graph_input_calls.append(1)
        return orig_actual_inputs(*args, **kwargs)

    export_delivery_inputs: List[dict] = []
    orig_write_plan_export = plan_reads_route.write_plan_export

    def tracked_write_plan_export(data, snapshot, fmt):
        export_delivery_inputs.append(data)
        return orig_write_plan_export(data, snapshot, fmt)

    def _assert_official_nav_targets(diag: Any, expected_task_refs: set) -> None:
        assert diag is not None
        assert "nav_facts" not in diag
        targets = diag["check_targets"]
        assert isinstance(targets, list) and len(targets) >= 1, diag
        assert all(isinstance(t.get("view"), str) and isinstance(t.get("context"), dict) for t in targets)
        gantt_targets = [t for t in targets if t["view"] == "gantt" and t["context"].get("plan_ref") == ref]
        assert gantt_targets, targets
        selected_tasks = {
            t["context"]["selected_task_ref"] for t in gantt_targets if "selected_task_ref" in t["context"]
        }
        assert selected_tasks and selected_tasks <= expected_task_refs, (selected_tasks, expected_task_refs, targets)

    with monkeypatch.context() as patch:
        patch.setattr(delivery_mod, "build_official_plan_diagnosis_frame", counted_diag)
        patch.setattr(actual_gantt_route, "read_actual_version_gantt_inputs", counted_actual_inputs)
        patch.setattr(plan_reads_route, "write_plan_export", tracked_write_plan_export)

        # 0. Cold time-windowed /workspace baseline before warming full-version delivery bytes:
        #    must include only in-window batches (CAT-B, WIN-IN-ONTIME) and zero WIN-OUT-OVERDUE leakage.
        cold_win_ws = plan_api.read(
            "/" + ref + "/workspace",
            range_start="2026-09-10T00:00:00",
            range_end="2026-09-10T23:59:59",
        )
        cold_win_delivery = cold_win_ws["data"]["projections"]["delivery_risks"]
        assert {item["batch_id"] for item in cold_win_delivery["items"]} == {"CAT-B", "WIN-IN-ONTIME"}
        assert cold_win_delivery["summary"]["overdue_count"] == 1
        assert cold_win_delivery["summary"]["on_time_count"] == 1
        assert ("official_version_delivery", 3) not in cache._entries
        cache.clear()
        diag_calls.clear()

        # 1. /workspace cold read -> computes official delivery & Go diagnosis ONCE and caches bytes.
        plan_api.statements.clear()
        ws = plan_api.read("/" + ref + "/workspace")
        ws_token = ws["meta"]["snapshot_ref"]
        ws_delivery = ws["data"]["projections"]["delivery_risks"]
        assert {item["batch_id"] for item in ws_delivery["items"]} == {"CAT-B", "WIN-IN-ONTIME", "WIN-OUT-OVERDUE"}
        assert ws_delivery["summary"]["overdue_count"] == 2
        assert ws_delivery["summary"]["on_time_count"] == 1
        overdue_batch_ref = batch_refs_by_id["CAT-B"]
        ws_overdue_item = next(item for item in ws_delivery["items"] if item["batch_ref"] == overdue_batch_ref)
        _assert_official_nav_targets(ws_overdue_item["delay_diagnosis"], task_refs_by_batch["CAT-B"])
        ws_out_item = next(
            item for item in ws_delivery["items"] if item["batch_ref"] == batch_refs_by_id["WIN-OUT-OVERDUE"]
        )
        _assert_official_nav_targets(
            ws_out_item["delay_diagnosis"],
            task_refs_by_batch["WIN-OUT-OVERDUE"],
        )
        assert len(diag_calls) == 1
        assert ("official_version_delivery", 3) in cache._entries
        cached_delivery_bytes = cache._entries[("official_version_delivery", 3)].payload
        assert type(cached_delivery_bytes) is bytes
        cached_delivery_doc = json.loads(cached_delivery_bytes.decode("utf-8"))
        cached_item = next(
            item for item in cached_delivery_doc["items"] if item["batch_ref"] == overdue_batch_ref
        )
        assert cached_item["delay_diagnosis"] is not None
        assert "nav_facts" in cached_item["delay_diagnosis"]
        assert "check_targets" not in cached_item["delay_diagnosis"]
        assert not any(_GANTT_NODE_RESERVATION_COLUMNS in sql for sql in plan_api.statements)

        # 2. /tasks?page=2&size=2 and /gantt-graph -> 0 reservation-column reads, no reservation field on nodes.
        plan_api.statements.clear()
        tasks_p2 = plan_api.read("/" + ref + "/tasks", snapshot_ref=ws_token, page=2, size=2)
        assert len(tasks_p2["data"]["tasks"]) == 2
        gantt = plan_api.read("/" + ref + "/gantt-graph", snapshot_ref=ws_token)
        gantt_nodes = gantt["data"]["gantt_graph"]["nodes"]
        assert gantt["data"]["gantt_graph"]["node_count"] == 4
        assert len(gantt_nodes) == 4
        assert all("reservation" not in node for node in gantt_nodes)
        assert len(diag_calls) == 1
        assert not any(_GANTT_NODE_RESERVATION_COLUMNS in sql for sql in plan_api.statements)

        # 3. /export -> hits ("official_version_delivery", 3), 0 diagnosis calls, 0 reservation-column reads.
        plan_api.statements.clear()
        exp = plan_api.get("/" + ref + "/export", format="csv", snapshot_ref=ws_token)
        assert exp.status_code == 200
        assert len(diag_calls) == 1
        assert len(export_delivery_inputs) == 1
        export_item = next(
            item
            for item in export_delivery_inputs[0]["projections"]["delivery_risks"]["items"]
            if item["batch_ref"] == overdue_batch_ref
        )
        _assert_official_nav_targets(export_item["delay_diagnosis"], task_refs_by_batch["CAT-B"])
        assert not any(_GANTT_NODE_RESERVATION_COLUMNS in sql for sql in plan_api.statements)

        # 4. Time-windowed /workspace after warming full-version bytes -> exact parity with cold windowed read,
        #    zero out-of-window batch leakage, 0 diagnosis calls.
        win_ws = plan_api.read(
            "/" + ref + "/workspace",
            range_start="2026-09-10T00:00:00",
            range_end="2026-09-10T23:59:59",
        )
        warm_win_delivery = win_ws["data"]["projections"]["delivery_risks"]
        assert {item["batch_id"] for item in warm_win_delivery["items"]} == {"CAT-B", "WIN-IN-ONTIME"}
        assert warm_win_delivery == cold_win_delivery
        assert len(diag_calls) == 1

        # 5. Dashboard /dashboard -> builds DashboardPlanChassis reusing cached official delivery, 0 diagnosis calls!
        dash_resp = client.get("/api/workbench/v1/dashboard")
        assert dash_resp.status_code == 200, dash_resp.get_json()
        assert len(diag_calls) == 1
        dash_items = dash_resp.get_json()["data"]["items"]
        dash_delivery_item = next(
            item
            for item in dash_items
            if item["category"] == "delivery" and item["source"]["batch_ref"] == overdue_batch_ref
        )
        _assert_official_nav_targets(
            dash_delivery_item["delay_diagnosis"], task_refs_by_batch["CAT-B"]
        )

        # 6. Report /reports/overdue -> reuses cached official delivery (0 diagnosis calls, 0 Schedule full scan!)
        #    and attaches report_overdue check_targets while preserving dynamic overdue judgment.
        plan_api.statements.clear()
        overdue_resp = client.get("/api/workbench/v1/reports/overdue")
        assert overdue_resp.status_code == 200, overdue_resp.get_json()
        overdue_rows = overdue_resp.get_json()["data"]["rows"]
        overdue_row = next(row for row in overdue_rows if row["batch_ref"] == overdue_batch_ref)
        _assert_official_nav_targets(overdue_row["delay_diagnosis"], task_refs_by_batch["CAT-B"])
        assert len(diag_calls) == 1
        assert not any("FROM SCHEDULE " in sql.upper() for sql in plan_api.statements)

        # 7. Actual gantt (same-connection positive control): reads _GANTT_NODE_RESERVATION_COLUMNS & emits reservation,
        #    and two consecutive full-version reads share ("actual_version_gantt_bytes", 3) -> 1 build!
        plan_api.statements.clear()
        ag1 = client.post("/api/workbench/v1/actual-gantt", json={"plan_ref": ref})
        assert ag1.status_code == 200, ag1.get_json()
        assert any(_GANTT_NODE_RESERVATION_COLUMNS in sql for sql in plan_api.statements)
        ag1_nodes = ag1.get_json()["data"]["gantt_graph"]["nodes"]
        assert len(ag1_nodes) >= 1 and any(node.get("reservation") is not None for node in ag1_nodes)

        plan_api.statements.clear()
        ag2 = client.post(
            "/api/workbench/v1/actual-gantt",
            json={"plan_ref": ref, "snapshot_ref": ag1.get_json()["meta"]["snapshot_ref"]},
        )
        assert ag2.status_code == 200, ag2.get_json()
        assert not any(_GANTT_NODE_RESERVATION_COLUMNS in sql for sql in plan_api.statements)
        assert ("actual_version_gantt_bytes", 3) in cache._entries
        assert type(cache._entries[("actual_version_gantt_bytes", 3)].payload) is bytes
        assert len(actual_graph_input_calls) == 1
        assert ag1.get_json()["data"]["gantt_graph"] == ag2.get_json()["data"]["gantt_graph"]


@pytest.fixture
def mixed_read_app(plan_api):
    from flask import Blueprint

    from tests.workbench.plan_read_support import add_tasks
    from web.routes.workbench import calibration as calibration_route
    from web.routes.workbench import dashboard as dashboard_route
    from web.routes.workbench import reports as reports_route

    with plan_api.db() as conn:
        add_tasks(conn, 2, start="2026-09-10T08:00:00", end="2026-09-10T10:00:00")

    bp = Blueprint("mixed_working_set_test", __name__)
    dashboard_route.register_dashboard_routes(bp)
    calibration_route.register_calibration_routes(bp)
    reports_route.register_report_routes(bp)
    plan_api.app.register_blueprint(bp)
    plan_api.app.extensions.setdefault("aps.ensure_request_db", lambda: None)

    return plan_api.app


def test_default_slots_reuse_calibration_and_analytics_after_dashboard_refreshes(mixed_read_app):
    from web.runtime_host import install_wall_clock

    now = datetime(2026, 12, 22, 8)
    install_wall_clock(mixed_read_app, lambda: now)
    client = mixed_read_app.test_client()
    cache = get_read_cache(mixed_read_app)
    paths = ("/api/workbench/v1/calibration", "/api/workbench/v1/analytics")
    for path in paths:
        assert client.get(path).status_code == 200
    saved = {key: item.payload for key, item in cache._snapshots.items()}
    assert {key[0] for key in saved} == {"calibration_evaluated", "report_analytics_facts"}

    for _ in range(5):
        now += timedelta(seconds=5)
        response = client.get("/api/workbench/v1/dashboard")
        assert response.status_code == 200, response.get_json()
        assert response.get_json()["meta"]["as_of"] == now.isoformat()

    for path in paths:
        assert client.get(path).status_code == 200
    for key, payload in saved.items():
        assert cache._snapshots[key].payload is payload


def test_mixed_working_set_k2_snapshot_slots_eviction_and_gc(mixed_read_app, monkeypatch):
    """两个槽位下看板翻页复用，切换校准和复盘后旧看板可回收。"""
    import gc
    import weakref

    from core.services.workbench.dashboard import chassis as dash_chassis_mod
    from web.read_cache import _CACHE_EXTENSION
    from web.routes.workbench import dashboard as dashboard_route

    cache = WorkbenchReadCache(max_snapshot_slots=2)
    mixed_read_app.extensions[_CACHE_EXTENSION] = cache
    client = mixed_read_app.test_client()

    chassis_builds: List[int] = []
    board_builds: List[int] = []
    orig_build_chassis = dash_chassis_mod.build_plan_chassis
    orig_build_board = dash_chassis_mod.build_dashboard_board

    def tracked_chassis(*args: Any, **kwargs: Any):
        chassis_builds.append(1)
        return orig_build_chassis(*args, **kwargs)

    def tracked_board(*args: Any, **kwargs: Any):
        board_builds.append(1)
        return orig_build_board(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(dashboard_route, "build_dashboard_board", tracked_board)
        from web.routes.workbench import dashboard_analysis as dash_analysis_route

        patch.setattr(dash_analysis_route, "build_plan_chassis", tracked_chassis)

        # 1. Dashboard fills both K=2 slots (chassis + board); consecutive pagination causes 0 rebuilds.
        d1 = client.get("/api/workbench/v1/dashboard", query_string={"page": 1, "size": 1})
        assert d1.status_code == 200, d1.get_json()
        d1_body = d1.get_json()
        d_token = d1_body["meta"]["snapshot_ref"]
        assert d1_body["data"]["page"]["pages"] >= 2
        assert len(cache._snapshots) == 2
        assert len(chassis_builds) == 1 and len(board_builds) == 1

        d2 = client.get(
            "/api/workbench/v1/dashboard",
            query_string={"page": 2, "size": 1, "snapshot_ref": d_token},
        )
        assert d2.status_code == 200, d2.get_json()
        assert len(chassis_builds) == 1 and len(board_builds) == 1

        chassis_key = next(k for k in cache._snapshots if isinstance(k, tuple) and k[0] == "dashboard_plan_chassis")
        board_key = next(k for k in cache._snapshots if isinstance(k, tuple) and k[0] == "dashboard_board")
        chassis_ref = weakref.ref(cache._snapshots[chassis_key].payload)
        board_ref = weakref.ref(cache._snapshots[board_key].payload)

        # 2. Switch to Calibration + Report analytics -> both old dashboard snapshots are evicted and GC'd!
        cal = client.get("/api/workbench/v1/calibration")
        assert cal.status_code == 200, cal.get_json()
        assert len(cache._snapshots) == 2

        rep = client.get("/api/workbench/v1/analytics")
        assert rep.status_code == 200, rep.get_json()
        assert len(cache._snapshots) == 2
        gc.collect()
        assert chassis_ref() is None and board_ref() is None
        assert {k[0] for k in cache._snapshots if isinstance(k, tuple)} == {
            "calibration_evaluated",
            "report_analytics_facts",
        }


def test_b01_reports_catalog_stale_follower_never_accepts_v2_lru_after_private_abort(plan_api, monkeypatch):
    """B-01 / M-07: Wave 1 leader (cross-scope token) reads real V1, publishes V1 binding_fact and raises
    PrivateRequestAbort; V1-token follower passes Wave 1 admit_binding, pauses while real V2 is committed and
    V2 LRU is warmed, then retries into Wave 2 hitting V2 LRU directly and MUST still get 409 snapshot_stale."""
    from flask import Blueprint

    from core.services.workbench.report.facts import WorkbenchReportFacts
    from web.routes.workbench import reports as reports_route
    from web.routes.workbench import reports_catalog as reports_catalog_route

    bp = Blueprint("b01_reports_test", __name__)
    reports_route.register_report_routes(bp)
    plan_api.app.register_blueprint(bp)

    client = plan_api.app.test_client()
    cache = get_read_cache(plan_api.app)

    for path, other_path, patch_target, attr in (
        (
            "/api/workbench/v1/analytics",
            "/api/workbench/v1/reports/downtime",
            WorkbenchReportFacts,
            "read",
        ),
        (
            "/api/workbench/v1/reports/downtime",
            "/api/workbench/v1/analytics",
            reports_catalog_route,
            "catalog_facts",
        ),
    ):
        cache.clear()
        v1_resp = client.get(path)
        assert v1_resp.status_code == 200, v1_resp.get_json()
        v1_token = v1_resp.get_json()["meta"]["snapshot_ref"]

        wrong_resp = client.get(other_path)
        assert wrong_resp.status_code == 200, wrong_resp.get_json()
        wrong_token = wrong_resp.get_json()["meta"]["snapshot_ref"]
        cache.clear()

        leader_in_load = threading.Event()
        release_leader = threading.Event()
        follower_passed_wave1_admit = threading.Event()
        allow_follower_wave2 = threading.Event()
        admit_hits: List[bool] = []
        orig_fn = getattr(patch_target, attr)
        orig_get_or_compute = cache.get_or_compute

        def wrapped_load(*args, **kwargs):
            leader_in_load.set()
            if not release_leader.wait(5):
                pytest.fail("B-01 leader wait timed out")
            return orig_fn(*args, **kwargs)

        def wrapped_get_or_compute(probe_key, **kwargs):
            orig_admit = kwargs.get("admit_binding")
            if orig_admit is not None:

                def tracked_admit(binding_fact):
                    orig_admit(binding_fact)
                    admit_hits.append(True)
                    follower_passed_wave1_admit.set()
                    if not allow_follower_wave2.wait(5):
                        pytest.fail("B-01 follower Wave 2 release timed out")

                kwargs["admit_binding"] = tracked_admit
            return orig_get_or_compute(probe_key, **kwargs)

        out = {}

        def run_client(name: str, tok: str) -> None:
            c = plan_api.app.test_client()
            resp = c.get(path, query_string={"snapshot_ref": tok})
            out[name] = (resp.status_code, resp.get_json())

        with monkeypatch.context() as patch:
            patch.setattr(patch_target, attr, wrapped_load)
            patch.setattr(cache, "get_or_compute", wrapped_get_or_compute)
            with _sync_flight_waiters(monkeypatch, 1) as follower_waiting:
                t_lead = threading.Thread(target=run_client, args=("leader", wrong_token), daemon=True)
                t_lead.start()
                assert leader_in_load.wait(5), f"B-01 leader did not enter {attr}"

                t_foll = threading.Thread(target=run_client, args=("follower", v1_token), daemon=True)
                t_foll.start()
                if not follower_waiting.wait(5):
                    release_leader.set()
                    allow_follower_wave2.set()
                    pytest.fail("B-01 follower did not join Wave 1 flight")

                # Release Wave 1 leader: it finishes real V1 load, publishes real V1 binding_fact, and aborts 409.
                release_leader.set()
                t_lead.join(timeout=5)
                assert not t_lead.is_alive()
                assert follower_passed_wave1_admit.wait(5), f"B-01 follower did not pass Wave 1 admit_binding for {path}"

                # Leader's V1 snapshot is closed; commit real V2 write and warm V2 LRU before follower enters Wave 2.
                with plan_api.db() as conn:
                    conn.execute("UPDATE Machines SET name = name || '_v2' WHERE machine_id = 'PRIVATE-M1'")
                patch.setattr(patch_target, attr, orig_fn)
                patch.setattr(cache, "get_or_compute", orig_get_or_compute)
                warm_v2 = client.get(path)
                assert warm_v2.status_code == 200, warm_v2.get_json()

                allow_follower_wave2.set()
                t_foll.join(timeout=5)
                assert not t_foll.is_alive()

        assert admit_hits == [True]
        assert out["leader"][0] == 409, out["leader"]
        assert out["follower"][0] == 409, out["follower"]
        assert out["follower"][1]["error"]["code"] == "snapshot_stale"


def test_b02_reports_default_and_explicit_plan_ref_isolated_across_version_publish(plan_api, monkeypatch):
    """B-02: Under saturated PLAN_READ_SLOTS(2), concurrent omitted plan_ref and explicit plan_ref=V1
    queued across an official V2 publish MUST stay isolated in both arrival orders:
    omitted plan_ref -> 200 V2, explicit plan_ref=V1 -> 409 plan_not_current_official."""
    from flask import Blueprint

    from tests.workbench.plan_catalog_support import ensure_history_head, insert_schedule_row
    from tests.workbench.plan_read_support import NIGHT_END, NIGHT_START
    from web.routes.workbench import reports as reports_route
    from web.routes.workbench.read_budget import PLAN_READ_SLOTS

    bp = Blueprint("b02_reports_test", __name__)
    reports_route.register_report_routes(bp)
    plan_api.app.register_blueprint(bp)

    cache = get_read_cache(plan_api.app)

    with plan_api.db() as conn:
        op_id = conn.execute("SELECT id FROM BatchOperations ORDER BY id ASC LIMIT 1").fetchone()[0]
    next_version = 4

    for path in ("/api/workbench/v1/analytics", "/api/workbench/v1/reports/downtime"):
        for order in (("default", "explicit"), ("explicit", "default")):
            cache.clear()
            cur_version = next_version - 1
            v1_ref = plan_api.ref(cur_version)

            slot_entered = [threading.Event(), threading.Event()]
            release_slots = threading.Event()

            def hold_slot(idx: int) -> None:
                with PLAN_READ_SLOTS.slot():
                    slot_entered[idx].set()
                    release_slots.wait(5)

            holders = [threading.Thread(target=hold_slot, args=(i,), daemon=True) for i in range(2)]
            for h in holders:
                h.start()

            out: dict = {}

            def run_req(kind: str) -> None:
                c = plan_api.app.test_client()
                qs = {} if kind == "default" else {"plan_ref": v1_ref}
                resp = c.get(path, query_string=qs)
                out[kind] = (resp.status_code, resp.get_json())

            try:
                assert all(ev.wait(5) for ev in slot_entered), "failed to saturate PLAN_READ_SLOTS(2)"
                # Wait until both requests have probed V1 and parked on PLAN_READ_SLOTS.slot().
                queued = []
                queued_ready = threading.Event()
                orig_slot = PLAN_READ_SLOTS.slot

                @contextmanager
                def tracked_slot(*args, **kwargs):
                    queued.append(True)
                    if len(queued) >= 2:
                        queued_ready.set()
                    with orig_slot(*args, **kwargs):
                        yield

                with monkeypatch.context() as patch:
                    patch.setattr(PLAN_READ_SLOTS, "slot", tracked_slot)
                    workers = [threading.Thread(target=run_req, args=(k,), daemon=True) for k in order]
                    workers[0].start()
                    # Ensure strict arrival order between the first and second request.
                    deadline = time.monotonic() + 5.0
                    while len(queued) < 1 and time.monotonic() < deadline:
                        time.sleep(0.005)
                    assert len(queued) == 1, "first request did not reach PLAN_READ_SLOTS.slot()"
                    workers[1].start()
                    assert queued_ready.wait(5), "second request did not reach PLAN_READ_SLOTS.slot()"

                    # Publish new official version while both requests are queued on the read slot.
                    with plan_api.db() as conn:
                        ensure_history_head(conn, next_version, baseline_version=cur_version, baseline_ref=v1_ref)
                        insert_schedule_row(
                            conn,
                            next_version,
                            op_id,
                            NIGHT_START,
                            NIGHT_END,
                            machine_id="PRIVATE-M1",
                            operator_id="PRIVATE-O1",
                        )
                    v2_ref = plan_api.ref(next_version)
                    next_version += 1

                    release_slots.set()
                    for w in workers:
                        w.join(timeout=5)
                        assert not w.is_alive()
            finally:
                release_slots.set()
                for h in holders:
                    h.join(timeout=5)
                    assert not h.is_alive()

            assert out["default"][0] == 200, (path, order, out["default"])
            assert out["default"][1]["data"]["plan"]["plan_ref"] == v2_ref
            assert out["explicit"][0] == 409, (path, order, out["explicit"])
            assert out["explicit"][1]["error"]["code"] == "plan_not_current_official"


def _assert_two_read_slots_free(slot_budget) -> None:
    """验证 2 个读槽均已完整归还（两个并发线程可同时占满 2 槽且不阻塞）。"""
    entered = [threading.Event(), threading.Event()]
    release = threading.Event()
    errors: List[BaseException] = []

    def _acquire(idx: int) -> None:
        try:
            with slot_budget.slot():
                entered[idx].set()
                release.wait(5)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_acquire, args=(i,), daemon=True) for i in range(2)]
    for t in threads:
        t.start()
    try:
        assert all(ev.wait(5) for ev in entered), "failed to acquire both read slots concurrently"
    finally:
        release.set()
        for t in threads:
            t.join(timeout=5)
            assert not t.is_alive()
    assert errors == []


def test_a03_queued_stale_token_aborts_before_plan_window_index_and_actual_gantt_load(plan_api, monkeypatch):
    """A-03 排队并发实证：两读槽占满排队期间来源修订推进时，
    1) 计划时间窗 /tasks（plan_window_index）与现场全版 /actual-gantt（actual_version_gantt_bytes）
       旧票 Leader 进槽先核票，0 重查、0 回填缓存直接 409 snapshot_stale；
    2) 同波合法 Waiter 核验通过后正常重试 200，结束时 _inflight 清零且 2 个读槽完整恢复。"""
    from flask import Blueprint

    from core.models.content import content_text
    from core.models.workbench_plan_scope import PlanReadScope
    from core.services.workbench.facts.source_revisions import PLAN_SOURCE_KEYS, read_source_revisions
    from web.routes.workbench import actual_gantt as actual_gantt_route
    from web.routes.workbench import plan_reads as plan_reads_route
    from web.routes.workbench.read_budget import PLAN_READ_SLOTS
    from web.routes.workbench.read_context import fact_value, issue_read_facts_text

    bp = Blueprint("a03_plan_actual_test", __name__)
    actual_gantt_route.register_actual_gantt_routes(bp)
    plan_api.app.register_blueprint(bp)

    ref = plan_api.ref(3)
    cache = get_read_cache(plan_api.app)
    client = plan_api.app.test_client()
    win_start, win_end = "2026-09-10T00:00:00", "2026-09-11T00:00:00"
    plan_scope = PlanReadScope(ref, win_start, win_end)
    assert plan_scope.window is not None
    win_index_key = ("plan_window_index", 3, plan_scope.window.bounds_us)
    actual_graph_key = ("actual_version_gantt_bytes", 3)

    # --- 1. plan_window_index (/plans/<ref>/tasks) ---
    # 1a. Stale leader alone: queued while revisions advance -> 0 read_window_index_inputs, 0 cache backfill, 409.
    cache.clear()
    v1_ws = plan_api.read("/" + ref + "/workspace", range_start=win_start, range_end=win_end)
    v1_plan_token = v1_ws["meta"]["snapshot_ref"]
    cache.clear()

    win_load_calls: List[int] = []
    orig_win_inputs = plan_reads_route.read_window_index_inputs

    def tracked_win_inputs(*args, **kwargs):
        win_load_calls.append(1)
        return orig_win_inputs(*args, **kwargs)

    slot_entered = [threading.Event(), threading.Event()]
    release_slots = threading.Event()
    leader_queued = threading.Event()

    def hold_slot(idx: int) -> None:
        with PLAN_READ_SLOTS.slot():
            slot_entered[idx].set()
            release_slots.wait(5)

    holders = [threading.Thread(target=hold_slot, args=(i,), daemon=True) for i in range(2)]
    for h in holders:
        h.start()
    out: dict = {}

    try:
        assert all(ev.wait(5) for ev in slot_entered)
        orig_slot = PLAN_READ_SLOTS.slot

        @contextmanager
        def tracked_slot(*args, **kwargs):
            leader_queued.set()
            with orig_slot(*args, **kwargs):
                yield

        with monkeypatch.context() as patch:
            patch.setattr(plan_reads_route, "read_window_index_inputs", tracked_win_inputs)
            patch.setattr(PLAN_READ_SLOTS, "slot", tracked_slot)

            def run_stale_tasks() -> None:
                resp = plan_api.app.test_client().get(
                    PLAN_BASE + "/" + ref + "/tasks",
                    query_string={
                        "range_start": win_start,
                        "range_end": win_end,
                        "snapshot_ref": v1_plan_token,
                    },
                )
                out["stale_alone"] = (resp.status_code, resp.get_json())

            t_lead = threading.Thread(target=run_stale_tasks, daemon=True)
            t_lead.start()
            assert leader_queued.wait(5)
            # Advance PLAN_SOURCE_KEYS revision while Leader is queued on PLAN_READ_SLOTS.
            with plan_api.db() as conn:
                conn.execute("UPDATE Machines SET name = name || '_a03p1' WHERE machine_id = 'PRIVATE-M1'")
            release_slots.set()
            t_lead.join(timeout=5)
            assert not t_lead.is_alive()
    finally:
        release_slots.set()
        for h in holders:
            h.join(timeout=5)

    assert out["stale_alone"][0] == 409, out["stale_alone"]
    assert out["stale_alone"][1]["error"]["code"] == "snapshot_stale"
    assert win_load_calls == []
    assert win_index_key not in cache._snapshots
    assert cache._inflight == {}
    _assert_two_read_slots_free(PLAN_READ_SLOTS)

    # 1b. Stale leader + valid same-wave waiter on plan_window_index -> Leader 409, Waiter 200, 1 load total.
    cache.clear()
    v2_ws = plan_api.read("/" + ref + "/workspace", range_start=win_start, range_end=win_end)
    v2_plan_token = v2_ws["meta"]["snapshot_ref"]
    cache.clear()
    win_load_calls.clear()

    slot_entered = [threading.Event(), threading.Event()]
    release_slots = threading.Event()
    leader_queued = threading.Event()
    holders = [threading.Thread(target=hold_slot, args=(i,), daemon=True) for i in range(2)]
    for h in holders:
        h.start()

    try:
        assert all(ev.wait(5) for ev in slot_entered)
        orig_slot = PLAN_READ_SLOTS.slot

        @contextmanager
        def tracked_slot_wave(*args, **kwargs):
            leader_queued.set()
            with orig_slot(*args, **kwargs):
                yield

        with monkeypatch.context() as patch:
            patch.setattr(plan_reads_route, "read_window_index_inputs", tracked_win_inputs)
            patch.setattr(PLAN_READ_SLOTS, "slot", tracked_slot_wave)
            with _sync_flight_waiters(monkeypatch, 1) as waiter_joined:
                def run_tasks(name: str, tok: str) -> None:
                    resp = plan_api.app.test_client().get(
                        PLAN_BASE + "/" + ref + "/tasks",
                        query_string={
                            "range_start": win_start,
                            "range_end": win_end,
                            "snapshot_ref": tok,
                        },
                    )
                    out[name] = (resp.status_code, resp.get_json())

                t_lead = threading.Thread(target=run_tasks, args=("plan_leader", v2_plan_token), daemon=True)
                t_lead.start()
                assert leader_queued.wait(5)

                # Advance revisions to v3 and issue a real v3 token for the same-wave Waiter.
                with plan_api.db() as conn:
                    conn.execute("UPDATE Machines SET name = name || '_a03p2' WHERE machine_id = 'PRIVATE-M1'")
                    v3_revs = read_source_revisions(conn, PLAN_SOURCE_KEYS)
                with plan_api.app.app_context():
                    v3_plan_token = issue_read_facts_text(
                        content_text(plan_scope.scope()),
                        fact_value(v3_revs),
                        as_of="2026-09-10T10:00:00",
                    )["snapshot_ref"]

                t_wait = threading.Thread(target=run_tasks, args=("plan_waiter", v3_plan_token), daemon=True)
                t_wait.start()
                assert waiter_joined.wait(5)

                release_slots.set()
                t_lead.join(timeout=5)
                t_wait.join(timeout=5)
                assert not t_lead.is_alive() and not t_wait.is_alive()
    finally:
        release_slots.set()
        for h in holders:
            h.join(timeout=5)

    assert out["plan_leader"][0] == 409 and out["plan_leader"][1]["error"]["code"] == "snapshot_stale"
    assert out["plan_waiter"][0] == 200, out["plan_waiter"]
    assert len(win_load_calls) == 1
    assert win_index_key in cache._snapshots
    assert cache._inflight == {}
    _assert_two_read_slots_free(PLAN_READ_SLOTS)

    # --- 2. actual_version_gantt_bytes (POST /actual-gantt) ---
    # 2a. Stale leader alone -> 0 read_actual_version_gantt_inputs, 0 cache backfill, 409.
    cache.clear()
    ag_v1 = client.post("/api/workbench/v1/actual-gantt", json={"plan_ref": ref})
    assert ag_v1.status_code == 200, ag_v1.get_json()
    ag_v1_token = ag_v1.get_json()["meta"]["snapshot_ref"]
    cache.clear()

    ag_load_calls: List[int] = []
    orig_ag_inputs = actual_gantt_route.read_actual_version_gantt_inputs

    def tracked_ag_inputs(*args, **kwargs):
        ag_load_calls.append(1)
        return orig_ag_inputs(*args, **kwargs)

    slot_entered = [threading.Event(), threading.Event()]
    release_slots = threading.Event()
    leader_queued = threading.Event()
    holders = [threading.Thread(target=hold_slot, args=(i,), daemon=True) for i in range(2)]
    for h in holders:
        h.start()

    try:
        assert all(ev.wait(5) for ev in slot_entered)
        orig_slot = PLAN_READ_SLOTS.slot

        @contextmanager
        def tracked_slot_ag1(*args, **kwargs):
            leader_queued.set()
            with orig_slot(*args, **kwargs):
                yield

        with monkeypatch.context() as patch:
            patch.setattr(actual_gantt_route, "read_actual_version_gantt_inputs", tracked_ag_inputs)
            patch.setattr(PLAN_READ_SLOTS, "slot", tracked_slot_ag1)

            def run_ag_stale() -> None:
                resp = plan_api.app.test_client().post(
                    "/api/workbench/v1/actual-gantt",
                    json={"plan_ref": ref, "snapshot_ref": ag_v1_token},
                )
                out["ag_alone"] = (resp.status_code, resp.get_json())

            t_lead = threading.Thread(target=run_ag_stale, daemon=True)
            t_lead.start()
            assert leader_queued.wait(5)
            with plan_api.db() as conn:
                conn.execute("UPDATE Machines SET name = name || '_a03ag1' WHERE machine_id = 'PRIVATE-M1'")
            release_slots.set()
            t_lead.join(timeout=5)
            assert not t_lead.is_alive()
    finally:
        release_slots.set()
        for h in holders:
            h.join(timeout=5)

    assert out["ag_alone"][0] == 409 and out["ag_alone"][1]["error"]["code"] == "snapshot_stale"
    assert ag_load_calls == []
    assert actual_graph_key not in cache._entries
    assert cache._inflight == {}
    _assert_two_read_slots_free(PLAN_READ_SLOTS)

    # 2b. Stale leader + valid same-wave fresh waiter -> Leader 409, Waiter 200, 1 load total.
    cache.clear()
    ag_v2 = client.post("/api/workbench/v1/actual-gantt", json={"plan_ref": ref})
    assert ag_v2.status_code == 200, ag_v2.get_json()
    ag_v2_token = ag_v2.get_json()["meta"]["snapshot_ref"]
    cache.clear()
    ag_load_calls.clear()

    slot_entered = [threading.Event(), threading.Event()]
    release_slots = threading.Event()
    leader_queued = threading.Event()
    holders = [threading.Thread(target=hold_slot, args=(i,), daemon=True) for i in range(2)]
    for h in holders:
        h.start()

    try:
        assert all(ev.wait(5) for ev in slot_entered)
        orig_slot = PLAN_READ_SLOTS.slot

        @contextmanager
        def tracked_slot_ag2(*args, **kwargs):
            leader_queued.set()
            with orig_slot(*args, **kwargs):
                yield

        with monkeypatch.context() as patch:
            patch.setattr(actual_gantt_route, "read_actual_version_gantt_inputs", tracked_ag_inputs)
            patch.setattr(PLAN_READ_SLOTS, "slot", tracked_slot_ag2)
            with _sync_flight_waiters(monkeypatch, 1) as waiter_joined:
                def run_ag(name: str, body: dict) -> None:
                    resp = plan_api.app.test_client().post("/api/workbench/v1/actual-gantt", json=body)
                    out[name] = (resp.status_code, resp.get_json())

                t_lead = threading.Thread(
                    target=run_ag,
                    args=("ag_leader", {"plan_ref": ref, "snapshot_ref": ag_v2_token}),
                    daemon=True,
                )
                t_lead.start()
                assert leader_queued.wait(5)

                t_wait = threading.Thread(
                    target=run_ag,
                    args=("ag_waiter", {"plan_ref": ref}),
                    daemon=True,
                )
                t_wait.start()
                assert waiter_joined.wait(5)

                with plan_api.db() as conn:
                    conn.execute("UPDATE Machines SET name = name || '_a03ag2' WHERE machine_id = 'PRIVATE-M1'")
                release_slots.set()
                t_lead.join(timeout=5)
                t_wait.join(timeout=5)
                assert not t_lead.is_alive() and not t_wait.is_alive()
    finally:
        release_slots.set()
        for h in holders:
            h.join(timeout=5)

    assert out["ag_leader"][0] == 409 and out["ag_leader"][1]["error"]["code"] == "snapshot_stale"
    assert out["ag_waiter"][0] == 200, out["ag_waiter"]
    assert len(ag_load_calls) == 1
    assert actual_graph_key in cache._entries
    assert cache._inflight == {}
    _assert_two_read_slots_free(PLAN_READ_SLOTS)


def test_a201_leader_in_project_does_not_reject_valid_new_token_waiter(plan_api, monkeypatch):
    """A2-01 反向时序并发实证（时间窗 /tasks 与全版 /actual-gantt）：
    旧票 Leader 已通过槽内核票停在 project 阶段，此时修改 Machines.name 推进修订，新请求携带最新合法新票
    加入同一 flight 等待；放行后共享不可变制品仅构建 1 次、旧票 Leader 在后续主核票返回 409、
    合法新票 Waiter 不被旧 Leader 细粒度修订误拒，一次返回 200，结束时 _inflight 归零且 2 个读槽完整恢复。"""
    from flask import Blueprint

    from core.models.content import content_text
    from core.models.workbench_plan_scope import PlanReadScope
    from core.services.workbench.execution.actual_gantt_scope import ActualGanttScope
    from core.services.workbench.facts.source_revisions import ACTUAL_GANTT_SOURCE_KEYS, read_source_revisions
    from core.services.workbench.plan.queries import OfficialGanttGraphInputs
    from tests.workbench.plan_read_support import add_tasks
    from web.routes.workbench import actual_gantt as actual_gantt_route
    from web.routes.workbench import plan_reads as plan_reads_route
    from web.routes.workbench.read_budget import PLAN_READ_SLOTS
    from web.routes.workbench.read_context import fact_value, issue_read_facts

    bp = Blueprint("a201_reverse_order_test", __name__)
    actual_gantt_route.register_actual_gantt_routes(bp)
    plan_api.app.register_blueprint(bp)

    # 补 1 条窗内任务使窗口内共有 2 条任务，便于 Waiter 合法请求 page=2&size=1。
    with plan_api.db() as conn:
        add_tasks(conn, 1, start="2026-09-10T08:00:00", end="2026-09-10T10:00:00")

    ref = plan_api.ref(3)
    cache = get_read_cache(plan_api.app)
    client = plan_api.app.test_client()
    win_start, win_end = "2026-09-10T00:00:00", "2026-09-11T00:00:00"
    plan_scope = PlanReadScope(ref, win_start, win_end)
    assert plan_scope.window is not None
    win_index_key = ("plan_window_index", 3, plan_scope.window.bounds_us)
    actual_graph_key = ("actual_version_gantt_bytes", 3)

    # --- 1. plan_window_index (/plans/<ref>/tasks) ---
    cache.clear()
    old_ws = plan_api.read("/" + ref + "/workspace", range_start=win_start, range_end=win_end)
    old_plan_token = old_ws["meta"]["snapshot_ref"]
    cache.clear()

    win_load_calls: List[int] = []
    orig_win_inputs = plan_reads_route.read_window_index_inputs
    orig_group_frozen = plan_reads_route.group_frozen_segments
    leader_in_project = threading.Event()
    release_project = threading.Event()
    out: dict = {}

    def tracked_win_inputs(*args, **kwargs):
        win_load_calls.append(1)
        return orig_win_inputs(*args, **kwargs)

    def gated_group_frozen(rows):
        leader_in_project.set()
        assert release_project.wait(5)
        return orig_group_frozen(rows)

    with monkeypatch.context() as patch:
        patch.setattr(plan_reads_route, "read_window_index_inputs", tracked_win_inputs)
        patch.setattr(plan_reads_route, "group_frozen_segments", gated_group_frozen)
        with _sync_flight_waiters(monkeypatch, 1) as waiter_joined:
            def run_tasks(name: str, tok: str, page: int) -> None:
                resp = plan_api.app.test_client().get(
                    PLAN_BASE + "/" + ref + "/tasks",
                    query_string={
                        "range_start": win_start,
                        "range_end": win_end,
                        "page": str(page),
                        "size": "1",
                        "snapshot_ref": tok,
                    },
                )
                out[name] = (resp.status_code, resp.get_json())

            t_lead = threading.Thread(target=run_tasks, args=("plan_leader", old_plan_token, 1), daemon=True)
            t_lead.start()
            assert leader_in_project.wait(5)

            # 旧票 Leader 停在 project 期间设备改名推进修订，再通过真实 /workspace 拿合法新票。
            with plan_api.db() as conn:
                conn.execute("UPDATE Machines SET name = name || '_a201p' WHERE machine_id = 'PRIVATE-M1'")
            new_ws = plan_api.read("/" + ref + "/workspace", range_start=win_start, range_end=win_end)
            new_plan_token = new_ws["meta"]["snapshot_ref"]
            assert new_plan_token != old_plan_token

            t_wait = threading.Thread(target=run_tasks, args=("plan_waiter", new_plan_token, 2), daemon=True)
            t_wait.start()
            assert waiter_joined.wait(5)

            release_project.set()
            t_lead.join(timeout=5)
            t_wait.join(timeout=5)
            assert not t_lead.is_alive() and not t_wait.is_alive()

    assert out["plan_leader"][0] == 409 and out["plan_leader"][1]["error"]["code"] == "snapshot_stale"
    assert out["plan_waiter"][0] == 200, out["plan_waiter"]
    assert out["plan_waiter"][1]["meta"]["snapshot_ref"] == new_plan_token
    assert out["plan_waiter"][1]["data"]["page"]["number"] == 2
    assert len(win_load_calls) == 1
    assert win_index_key in cache._snapshots
    assert cache._inflight == {}
    _assert_two_read_slots_free(PLAN_READ_SLOTS)

    # --- 2. actual_version_gantt_bytes (POST /actual-gantt) ---
    cache.clear()
    ag_old = client.post("/api/workbench/v1/actual-gantt", json={"plan_ref": ref})
    assert ag_old.status_code == 200, ag_old.get_json()
    old_ag_token = ag_old.get_json()["meta"]["snapshot_ref"]
    cache.clear()

    ag_load_calls: List[int] = []
    orig_ag_inputs = actual_gantt_route.read_actual_version_gantt_inputs
    orig_ag_project = OfficialGanttGraphInputs.project
    ag_in_project = threading.Event()
    release_ag_project = threading.Event()

    def tracked_ag_inputs(*args, **kwargs):
        ag_load_calls.append(1)
        return orig_ag_inputs(*args, **kwargs)

    def gated_ag_project(self):
        ag_in_project.set()
        assert release_ag_project.wait(5)
        return orig_ag_project(self)

    with monkeypatch.context() as patch:
        patch.setattr(actual_gantt_route, "read_actual_version_gantt_inputs", tracked_ag_inputs)
        patch.setattr(OfficialGanttGraphInputs, "project", gated_ag_project)
        with _sync_flight_waiters(monkeypatch, 1) as waiter_joined:
            def run_ag(name: str, tok: str) -> None:
                resp = plan_api.app.test_client().post(
                    "/api/workbench/v1/actual-gantt",
                    json={"plan_ref": ref, "snapshot_ref": tok},
                )
                out[name] = (resp.status_code, resp.get_json())

            t_lead = threading.Thread(target=run_ag, args=("ag_leader", old_ag_token), daemon=True)
            t_lead.start()
            assert ag_in_project.wait(5)

            with plan_api.db() as conn:
                conn.execute("UPDATE Machines SET name = name || '_a201ag' WHERE machine_id = 'PRIVATE-M1'")
                new_ag_revs = read_source_revisions(conn, ACTUAL_GANTT_SOURCE_KEYS)
            ag_scope = ActualGanttScope.parse({"plan_ref": ref}).scope()
            with plan_api.app.app_context():
                new_ag_token = issue_read_facts(
                    ag_scope,
                    fact_value(content_text({"revisions": new_ag_revs})),
                    as_of="2026-09-10T10:00:00",
                )["snapshot_ref"]
            assert new_ag_token != old_ag_token

            t_wait = threading.Thread(target=run_ag, args=("ag_waiter", new_ag_token), daemon=True)
            t_wait.start()
            assert waiter_joined.wait(5)

            release_ag_project.set()
            t_lead.join(timeout=5)
            t_wait.join(timeout=5)
            assert not t_lead.is_alive() and not t_wait.is_alive()

    assert out["ag_leader"][0] == 409 and out["ag_leader"][1]["error"]["code"] == "snapshot_stale"
    assert out["ag_waiter"][0] == 200, out["ag_waiter"]
    assert out["ag_waiter"][1]["meta"]["snapshot_ref"] == new_ag_token
    assert len(ag_load_calls) == 1
    assert actual_graph_key in cache._entries
    assert cache._inflight == {}
    _assert_two_read_slots_free(PLAN_READ_SLOTS)


def test_a03_reference_workspace_explicit_window_stale_token_aborts_before_heavy_load(candidate_case, monkeypatch):
    """A-03 正式基准底盘实证：/decision/reference-workspace 持显式窗口旧票发省略窗口请求时，
    1) 槽内在 preload_official / saved_run / task_intervals / _saved_deliveries 之前即 409 snapshot_stale，
       0 重查、0 回填缓存；
    2) 同波 Waiter 携带不同 selected_candidate_ref 与自身合法票据时，不受 Leader 私有参数污染，重试 200，
       结束时 _inflight 清零且 2 个读槽完整恢复。"""
    from core.services.workbench.run import decision_workspace as dw_mod
    from core.services.workbench.run.decision_source import DecisionSource
    from tests.workbench.run_candidate_adoption_support import INTENT, service
    from tests.workbench.run_candidate_support import compute
    from web.routes.workbench.read_budget import PLAN_READ_SLOTS

    case = candidate_case
    add_pair(case)
    case.conn.commit()
    _, old_refs = compute(case, case.settings("B1"))
    adopter = service(case.conn)
    prev = adopter.preview(old_refs[0])
    assert prev["validation"]["can_adopt"] is True, prev
    adopter.adopt(old_refs[0], prev["write_context"]["write_token"], "a03-ref-adopt-v1", INTENT)
    case.config(
        algo_mode="improve",
        dispatch_mode="sgs",
        dispatch_rule="slack",
        search_depth_tier="fast",
        objective="min_overdue",
    )
    accepted = case.accept(key="a03-ref-run-0002")
    finished = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    assert finished is not None and finished["state"] == "complete"
    run_ref = finished["run_ref"]
    refs = [row["candidate_ref"] for row in finished["candidates"]]
    client, _statements = traced_api(case)
    cache = get_read_cache(case.app)
    ref_ws_path = BASE + "/runs/" + run_ref + "/decision/reference-workspace"

    # Obtain an explicit-window token (strictly narrower than default window) and a valid default-window token
    # for a different selected_candidate_ref (refs[-1]).
    r_default = client.get(
        ref_ws_path,
        query_string={"selected_candidate_ref": refs[-1], "comparison_mode": "admission_official"},
    )
    assert r_default.status_code == 200, r_default.get_json()
    default_scope = r_default.get_json()["data"]["scope"]
    waiter_valid_token = r_default.get_json()["meta"]["snapshot_ref"]
    explicit_start = default_scope["range_start"]
    explicit_end = (datetime.fromisoformat(explicit_start) + timedelta(hours=1)).isoformat()
    assert explicit_end != default_scope["range_end"]

    r_explicit = client.get(
        ref_ws_path,
        query_string={
            "selected_candidate_ref": refs[0],
            "comparison_mode": "admission_official",
            "range_start": explicit_start,
            "range_end": explicit_end,
        },
    )
    assert r_explicit.status_code == 200, r_explicit.get_json()
    explicit_window_token = r_explicit.get_json()["meta"]["snapshot_ref"]

    heavy_calls: List[str] = []
    orig_preload = DecisionSource.preload_official
    orig_intervals = DecisionSource.task_intervals
    orig_saved_deliveries = dw_mod._saved_deliveries

    def tracked_preload(self):
        heavy_calls.append("preload_official")
        return orig_preload(self)

    def tracked_intervals(self, key):
        heavy_calls.append("task_intervals")
        return orig_intervals(self, key)

    def tracked_saved_deliveries(source, batch_ref):
        heavy_calls.append("saved_deliveries")
        return orig_saved_deliveries(source, batch_ref)

    # 1. Alone: omitted-window request carrying explicit-window token -> 0 heavy calls, 0 cache backfill, 409.
    cache.clear()
    with monkeypatch.context() as patch:
        patch.setattr(DecisionSource, "preload_official", tracked_preload)
        patch.setattr(DecisionSource, "task_intervals", tracked_intervals)
        patch.setattr(dw_mod, "_saved_deliveries", tracked_saved_deliveries)
        r_stale = client.get(
            ref_ws_path,
            query_string={
                "selected_candidate_ref": refs[0],
                "comparison_mode": "admission_official",
                "snapshot_ref": explicit_window_token,
            },
        )
    assert r_stale.status_code == 409 and r_stale.get_json()["error"]["code"] == "snapshot_stale"
    assert heavy_calls == []
    assert not any(isinstance(k, tuple) and k[0] == "reference_workspace_base" for k in cache._snapshots)
    assert cache._inflight == {}
    _assert_two_read_slots_free(PLAN_READ_SLOTS)

    # 2. Same-wave concurrent: stale Leader (refs[0], explicit-window token, omitted window) +
    #    valid Waiter (refs[-1], valid default-window token) under saturated PLAN_READ_SLOTS(2).
    cache.clear()
    heavy_calls.clear()
    slot_entered = [threading.Event(), threading.Event()]
    release_slots = threading.Event()
    leader_queued = threading.Event()

    def hold_slot(idx: int) -> None:
        with PLAN_READ_SLOTS.slot():
            slot_entered[idx].set()
            release_slots.wait(5)

    holders = [threading.Thread(target=hold_slot, args=(i,), daemon=True) for i in range(2)]
    for h in holders:
        h.start()
    out: dict = {}

    try:
        assert all(ev.wait(5) for ev in slot_entered)
        orig_slot = PLAN_READ_SLOTS.slot

        @contextmanager
        def tracked_slot(*args, **kwargs):
            leader_queued.set()
            with orig_slot(*args, **kwargs):
                yield

        with monkeypatch.context() as patch:
            patch.setattr(DecisionSource, "preload_official", tracked_preload)
            patch.setattr(DecisionSource, "task_intervals", tracked_intervals)
            patch.setattr(dw_mod, "_saved_deliveries", tracked_saved_deliveries)
            patch.setattr(PLAN_READ_SLOTS, "slot", tracked_slot)
            with _sync_flight_waiters(monkeypatch, 1) as waiter_joined:
                def run_ref_req(name: str, qs: dict) -> None:
                    resp = case.app.test_client().get(ref_ws_path, query_string=qs)
                    out[name] = (resp.status_code, resp.get_json())

                t_lead = threading.Thread(
                    target=run_ref_req,
                    args=(
                        "leader",
                        {
                            "selected_candidate_ref": refs[0],
                            "comparison_mode": "admission_official",
                            "snapshot_ref": explicit_window_token,
                        },
                    ),
                    daemon=True,
                )
                t_lead.start()
                assert leader_queued.wait(5)

                t_wait = threading.Thread(
                    target=run_ref_req,
                    args=(
                        "waiter",
                        {
                            "selected_candidate_ref": refs[-1],
                            "comparison_mode": "admission_official",
                            "snapshot_ref": waiter_valid_token,
                        },
                    ),
                    daemon=True,
                )
                t_wait.start()
                assert waiter_joined.wait(5)

                release_slots.set()
                t_lead.join(timeout=5)
                t_wait.join(timeout=5)
                assert not t_lead.is_alive() and not t_wait.is_alive()
    finally:
        release_slots.set()
        for h in holders:
            h.join(timeout=5)

    assert out["leader"][0] == 409 and out["leader"][1]["error"]["code"] == "snapshot_stale"
    assert out["waiter"][0] == 200, out["waiter"]
    assert out["waiter"][1]["meta"]["snapshot_ref"] == waiter_valid_token
    assert out["waiter"][1]["data"]["candidate"]["candidate_ref"] == refs[-1]
    # Heavy loads ran ONCE (only for Waiter's Wave 2), never for Leader's aborted Wave 1.
    assert heavy_calls.count("preload_official") == 1
    assert heavy_calls.count("saved_deliveries") == 1
    assert any(isinstance(k, tuple) and k[0] == "reference_workspace_base" for k in cache._snapshots)
    assert cache._inflight == {}
    _assert_two_read_slots_free(PLAN_READ_SLOTS)
