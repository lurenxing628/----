"""WorkbenchReadCache 并发、快照失效、淘汰和停机清理契约。"""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Callable, List, Sequence, Tuple, TypeVar

import pytest

from core.services.workbench.plan.queries import WorkbenchPlanQueryService
from tests.workbench.wb_catalog_support import ledger_case as ledger_fixture  # noqa: F401
from web.api_responses import encode_json_bytes
from web.read_cache import CachedValue, WorkbenchReadCache, get_read_cache
from web.routes.workbench.plan_reads import PLAN_READ_SLOTS
from web.routes.workbench.read_budget import ReadBudget
from web.runtime_host import REQUEST_LIFECYCLE_EXTENSION, install_wall_clock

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


@pytest.fixture
def db_path(ledger_case):
    """让共享客户端读到已发布第一版计划的用例库。"""
    return ledger_case.conn.execute("PRAGMA database_list").fetchone()["file"]


@pytest.mark.parametrize("stale_first", [False, True], ids=["fresh-leader", "stale-leader"])
def test_same_wave_checks_each_snapshot_after_plan_publish(app_client, ledger_case, monkeypatch, stale_first):
    app = app_client.application
    cache = get_read_cache(app)
    path = f"/api/workbench/v1/plans/{ledger_case.plan_ref(1)}/workspace"
    first = app_client.get(path, buffered=True).get_json()
    assert first["data"]["plan"]["is_current_official"] is True
    old_ticket = {"snapshot_ref": first["meta"]["snapshot_ref"]}
    cache.clear()

    # 两次请求都探到第一版，并且跟随者已经加入同一波，再发布第二版。
    ready = threading.Event()
    joined = threading.Event()
    slot = PLAN_READ_SLOTS.slot

    @contextmanager
    def publish_before_snapshot():
        if not ready.is_set():
            (flight,) = cache._inflight.values()
            wait = flight.event.wait

            def follower_wait():
                joined.set()
                assert wait(5)

            monkeypatch.setattr(flight.event, "wait", follower_wait)
            ready.set()
            assert joined.wait(5)
            ledger_case.plan(2, [ledger_case.op_id])
        with slot():
            yield

    monkeypatch.setattr(PLAN_READ_SLOTS, "slot", publish_before_snapshot)

    def read(stale):
        if stale != stale_first:
            assert ready.wait(5)
        return app.test_client().get(path, query_string=old_ticket if stale else {}, buffered=True)

    fresh, stale = _run_daemon_threads([lambda: read(False), lambda: read(True)])
    assert fresh.status_code == 200
    assert fresh.get_json()["data"]["plan"]["is_current_official"] is False
    # 新结果进了缓存，重放旧票也必须拒绝。
    for rejected in (stale, app_client.get(path, query_string=old_ticket, buffered=True)):
        assert rejected.status_code == 409
        assert rejected.get_json()["error"]["code"] == "snapshot_stale"


def test_dashboard_rebuilds_after_other_modules_evict_its_snapshots(app_client, monkeypatch):
    install_wall_clock(app_client.application, lambda: datetime(2026, 9, 12, 12))
    cache = get_read_cache(app_client.application)
    monkeypatch.setattr(cache, "_max_snapshot_slots", 2)
    observed_keys = []
    orig_get_or_compute = cache.get_or_compute

    def record_keys(probe_key, *args, **kwargs):
        observed_keys.append(probe_key)
        return orig_get_or_compute(probe_key, *args, **kwargs)

    path = "/api/workbench/v1/dashboard"
    with monkeypatch.context() as patch:
        patch.setattr(cache, "get_or_compute", record_keys)
        first = app_client.get(path, buffered=True).get_json()
    initial = {key for key in observed_keys if cache.get_cached(key) is not None}
    assert initial

    for module in ("analytics", "calibration"):
        assert app_client.get(f"/api/workbench/v1/{module}", buffered=True).status_code == 200
    assert all(cache.get_cached(key) is None for key in initial)

    replay = app_client.get(path, query_string={"snapshot_ref": first["meta"]["snapshot_ref"]}, buffered=True)
    assert replay.status_code == 200
    assert replay.get_json()["data"] == first["data"]
    assert all(cache.get_cached(key) is not None for key in initial)


def test_shutdown_clears_cache_and_blocks_inflight_backfill(app_client, ledger_case, monkeypatch):
    app = app_client.application
    cache = get_read_cache(app)
    gate = app.extensions[REQUEST_LIFECYCLE_EXTENSION]
    assert cache.put_encoded_bytes("resident", b"old")
    path = f"/api/workbench/v1/plans/{ledger_case.plan_ref(1)}/workspace"
    loaded = threading.Event()
    resume = threading.Event()
    observed_keys = []
    orig_get_or_compute = cache.get_or_compute
    workspace = WorkbenchPlanQueryService.workspace

    def record_keys(probe_key, *args, **kwargs):
        observed_keys.append(probe_key)
        return orig_get_or_compute(probe_key, *args, **kwargs)

    def pause_after_load(*args, **kwargs):
        result = workspace(*args, **kwargs)
        loaded.set()
        assert resume.wait(5)
        return result

    monkeypatch.setattr(cache, "get_or_compute", record_keys)
    monkeypatch.setattr(WorkbenchPlanQueryService, "workspace", pause_after_load)

    def drain():
        assert loaded.wait(5)
        try:
            drained = gate.shutdown(wait=False)
            assert cache.get_cached("resident") is None
            return drained
        finally:
            resume.set()

    status, drained = _run_daemon_threads([lambda: app.test_client().get(path, buffered=True).status_code, drain])
    assert status == 200
    assert drained is False
    assert observed_keys and all(cache.get_cached(key) is None for key in observed_keys)
    assert cache.put_encoded_bytes("after-shutdown", b"blocked") is False
    assert cache.get_cached("after-shutdown") is None
