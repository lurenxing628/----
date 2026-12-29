"""WorkbenchReadCache 96 MiB / 24 槽容量、并发读预算、源版本推进、淘汰重建与停机封口契约。"""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager, nullcontext
from datetime import datetime
from typing import Any, Callable, List, Sequence, Tuple, TypeVar

import pytest

from core.services.workbench.plan.queries import WorkbenchPlanQueryService
from tests.workbench.wb_catalog_support import ledger_case as ledger_fixture  # noqa: F401
from web.api_responses import encode_json_bytes
from web.read_cache import (
    CachedValue,
    WorkbenchReadCache,
    get_read_cache,
)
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


def test_cache_defaults_evict_oldest_bytes_and_snapshots():
    cache = WorkbenchReadCache()
    # 同一份数据重复引用，每个单字节键和内容合计 1 MiB。
    payload = bytes(1024 * 1024 - 1)
    for idx in range(97):
        assert cache.put_encoded_bytes(bytes([idx]), payload)
    assert cache.get_cached(bytes([0])) is None
    assert all(cache.get_cached(bytes([i])) == payload for i in range(1, 97))

    budget = ReadBudget(1)
    for idx in range(25):
        key = f"snapshot-{idx}"
        cache.get_or_compute(
            key,
            slot_budget=budget,
            open_snapshot=nullcontext,
            read_actual_key=lambda _, k=key: k,
            load=lambda _, k=key: k,
            project=_as_is,
            encode=CachedValue.structured_snapshot,
        )
    assert cache.get_cached("snapshot-0") is None
    assert all(cache.get_cached(f"snapshot-{i}") == f"snapshot-{i}" for i in range(1, 25))
    assert cache.get_cached(bytes([1])) == payload


def test_cache_computes_and_encodes_outside_slot_and_serves_hits():
    cache = WorkbenchReadCache()
    budget = ReadBudget(2)
    compute_calls = 0
    encode_calls = 0
    lock = threading.Lock()
    slot_entries = 0
    active_slots = 0
    max_active_slots = 0
    in_slot_threads = set()
    in_tx_threads = set()
    load_states: List[Tuple[bool, bool]] = []
    project_states: List[Tuple[bool, bool]] = []
    encode_states: List[Tuple[bool, bool]] = []

    @contextmanager
    def open_snapshot():
        tid = threading.get_ident()
        with lock:
            in_tx_threads.add(tid)
        try:
            yield "ctx"
        finally:
            with lock:
                in_tx_threads.discard(tid)

    orig_slot = budget.slot

    @contextmanager
    def tracked_slot():
        nonlocal slot_entries, active_slots, max_active_slots
        with orig_slot():
            tid = threading.get_ident()
            with lock:
                in_slot_threads.add(tid)
                slot_entries += 1
                active_slots += 1
                max_active_slots = max(max_active_slots, active_slots)
            try:
                yield
            finally:
                with lock:
                    active_slots -= 1
                    in_slot_threads.discard(tid)

    budget.slot = tracked_slot  # type: ignore[method-assign]

    def load(_ctx: str) -> dict:
        nonlocal compute_calls
        tid = threading.get_ident()
        with lock:
            compute_calls += 1
            load_states.append((tid in in_slot_threads, tid in in_tx_threads))
        time.sleep(0.02)
        return {"value": 99}

    def project(loaded: dict) -> dict:
        tid = threading.get_ident()
        with lock:
            project_states.append((tid in in_slot_threads, tid in in_tx_threads))
        return loaded

    def encode(raw: dict) -> CachedValue[bytes]:
        nonlocal encode_calls
        tid = threading.get_ident()
        with lock:
            encode_calls += 1
            encode_states.append((tid in in_slot_threads, tid in in_tx_threads))
        return CachedValue.encoded_bytes(encode_json_bytes(raw))

    first = cache.get_or_compute(
        ("k", 1),
        slot_budget=budget,
        open_snapshot=open_snapshot,
        read_actual_key=lambda _ctx: ("k", 1),
        load=load,
        project=project,
        encode=encode,
    )
    assert first == b'{"value":99}'
    assert slot_entries == 1
    assert active_slots == 0
    assert compute_calls == 1
    assert encode_calls == 1
    assert load_states == [(True, True)]
    assert project_states == [(True, False)]
    assert encode_states == [(False, False)]

    # 命中缓存后并发读取不再触发计算、编码或占槽（累计入槽保持 1）
    hit_barrier = threading.Barrier(20)

    def cached_worker() -> bytes:
        hit_barrier.wait(timeout=10)
        return cache.get_or_compute(
            ("k", 1),
            slot_budget=budget,
            open_snapshot=open_snapshot,
            read_actual_key=lambda _ctx: ("k", 1),
            load=load,
            project=project,
            encode=encode,
        )

    hit_results = _run_daemon_threads([cached_worker] * 20)
    assert all(item == b'{"value":99}' for item in hit_results)
    assert slot_entries == 1
    assert active_slots == 0
    assert compute_calls == 1
    assert encode_calls == 1

    # 8 异键并发冷读受 ReadBudget(2) 限流，累计入槽 1 -> 1 -> 9，三阶段状态严格 (True,True)/(True,False)/(False,False)
    cold_barrier = threading.Barrier(8)

    def cold_worker(idx: int) -> bytes:
        cold_barrier.wait(timeout=10)
        key = ("cold", idx)
        return cache.get_or_compute(
            key,
            slot_budget=budget,
            open_snapshot=open_snapshot,
            read_actual_key=lambda _ctx: key,
            load=load,
            project=project,
            encode=encode,
        )

    cold_results = _run_daemon_threads([lambda i=i: cold_worker(i) for i in range(8)])
    assert all(item == b'{"value":99}' for item in cold_results)
    assert slot_entries == 9
    assert active_slots == 0
    assert max_active_slots <= 2
    assert compute_calls == 9
    assert encode_calls == 9
    assert load_states == [(True, True)] * 9
    assert project_states == [(True, False)] * 9
    assert encode_states == [(False, False)] * 9

    # 等槽期间同键（actual_key == probe_key）已被前序请求回填时，进快照核键后直接复用且仍遵守 accept_hit
    @contextmanager
    def backfilled_while_waiting():
        assert cache.put_encoded_bytes(("backfilled", 1), b'{"value":7}')
        with open_snapshot() as ctx:
            yield ctx

    reused = cache.get_or_compute(
        ("backfilled", 1),
        slot_budget=budget,
        open_snapshot=backfilled_while_waiting,
        read_actual_key=lambda _ctx: ("backfilled", 1),
        load=load,
        project=project,
        encode=encode,
        accept_hit=lambda payload: payload == b'{"value":7}',
    )
    assert reused == b'{"value":7}'

    cache.clear()
    recomputed = cache.get_or_compute(
        ("backfilled", 1),
        slot_budget=budget,
        open_snapshot=backfilled_while_waiting,
        read_actual_key=lambda _ctx: ("backfilled", 1),
        load=load,
        project=project,
        encode=encode,
        accept_hit=lambda payload: payload != b'{"value":7}',
    )
    assert recomputed == b'{"value":99}'


def test_failure_is_not_cached_and_recovers_on_next_request():
    cache = WorkbenchReadCache()
    budget = ReadBudget(2)
    attempts = 0

    @contextmanager
    def open_snapshot():
        yield "ctx"

    def flaky_load(_ctx: str) -> dict:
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

    assert cache.get_cached(("k", 2)) is None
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
    assert cache.get_cached(("k", 2)) == b'{"ok":true}'


@pytest.fixture
def db_path(ledger_case):
    """让共享客户端读到已发布第一版计划的用例库。"""
    return ledger_case.conn.execute("PRAGMA database_list").fetchone()["file"]


def test_plan_publish_advances_cache_and_rejects_stale_source_stamp(app_client, ledger_case):
    v1_ref = ledger_case.plan_ref(1)
    ws_path = f"/api/workbench/v1/plans/{v1_ref}/workspace"
    export_path = f"/api/workbench/v1/plans/{v1_ref}/export"

    first_resp = app_client.get(ws_path, buffered=True)
    assert first_resp.status_code == 200, first_resp.get_json()
    first = first_resp.get_json()
    assert first["data"]["plan"]["is_current_official"] is True
    assert set(first["meta"]) == {"as_of", "source_stamp"}
    v1_as_of = first["meta"]["as_of"]
    v1_stamp = first["meta"]["source_stamp"]

    ok_export = app_client.get(
        export_path,
        query_string={"format": "csv", "as_of": v1_as_of, "source_stamp": v1_stamp},
        buffered=True,
    )
    assert ok_export.status_code == 200
    assert ok_export.headers["X-Workbench-As-Of"] == v1_as_of
    ok_export.close()

    # 发布第 2 版正式计划：无需人工清缓存，新读自动按新源版本推进；旧 source_stamp 调导出被 409 拒收
    ledger_case.plan(2, [ledger_case.op_id])

    after_resp = app_client.get(ws_path, buffered=True)
    assert after_resp.status_code == 200, after_resp.get_json()
    after = after_resp.get_json()
    assert after["data"]["plan"]["is_current_official"] is False
    assert after["meta"]["source_stamp"] != v1_stamp

    stale_export = app_client.get(
        export_path,
        query_string={"format": "csv", "as_of": v1_as_of, "source_stamp": v1_stamp},
        buffered=True,
    )
    assert stale_export.status_code == 409
    assert stale_export.get_json()["error"]["code"] == "snapshot_stale"

    fresh_export = app_client.get(
        export_path,
        query_string={
            "format": "csv",
            "as_of": after["meta"]["as_of"],
            "source_stamp": after["meta"]["source_stamp"],
        },
        buffered=True,
    )
    assert fresh_export.status_code == 200
    assert fresh_export.headers["X-Workbench-As-Of"] == after["meta"]["as_of"]
    fresh_export.close()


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

    replay = app_client.get(path, buffered=True)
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
