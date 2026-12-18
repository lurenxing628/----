"""Ordinary command intent, nested domain transactions, RETURNING after_receipt atomicity, and replay."""

from datetime import date, datetime

import pytest

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.services.workbench.commands import WorkbenchCommandService, admit_command_intent
from data.repositories.op_type_repo import OpTypeRepository
from tests.workbench.resource_entity_support import identity_for
from web.routes.workbench.read_context import bind_read_snapshot, rebind_read_snapshot
from web.routes.workbench.write_context import admit_write_context, issue_write_context

KEY = "request-test-000000001"
INPUT = {"code": "TURN", "name": "Turning", "category": "internal"}


def create(conn, seen=None):
    def mutate(_context):
        if seen is not None:
            seen.append("create")
        with TransactionManager(conn).transaction():
            OpTypeRepository(conn).create(INPUT["code"], {"name": INPUT["name"], "category": "internal"})
        identity = identity_for(conn, "op_type", INPUT["code"])
        return WorkbenchCommandOutcome("committed", {"ref": identity.ref, "name": INPUT["name"]})
    return mutate


def run(conn, **overrides):
    arguments = {"request_key": KEY, "action": "op_type.create", "context_ref": "op_type.collection",
                 "normalized_input": INPUT, "admit_ticket": lambda: None, "guard": lambda _ticket: None,
                 "mutate": create(conn)}
    arguments.update(overrides)
    return WorkbenchCommandService(conn).execute(**arguments)


def test_one_intent_replays_exact_result_before_expired_guard(schema_conn):
    seen = []
    first = run(schema_conn, mutate=create(schema_conn, seen))

    def expired(_ticket):
        pytest.fail("A committed intent must replay without reusing an expired edit context")

    second = run(schema_conn, guard=expired, normalized_input=dict(reversed(list(INPUT.items()))))
    assert seen == ["create"]
    assert first["ok"] and not first["replayed"] and second["replayed"]
    assert {**first, "replayed": True} == second
    assert schema_conn.execute("SELECT COUNT(*) FROM OpTypes").fetchone()[0] == 1
    assert not schema_conn.in_transaction
    from flask import Flask

    app = Flask("content-binding")
    with app.app_context():
        raw = {"value": b"\x00", "date": date(2026, 5, 1)}
        context = issue_write_context("content-source", ["content.check"], raw)
        admit_write_context(context["write_token"], "content-source", "content.check").confirm(raw)
        read = bind_read_snapshot({"kind": "content-source"}, raw, as_of=datetime(2026, 5, 1, 8, 0))
        assert rebind_read_snapshot({"kind": "content-source"}, raw, read["snapshot_ref"]) == read
    row = WorkbenchCommandService(schema_conn).repo.get(KEY)
    assert row is not None and row["input_json"] is not None
    with pytest.raises(WorkbenchCommandRejected) as changed:
        run(schema_conn, guard=expired, normalized_input={**INPUT, "name": "Another name"})
    assert changed.value.code == "request_key_conflict"


def test_receipt_failure_rolled_back_before_commit_is_reported_not_saved(schema_conn, monkeypatch):
    service = WorkbenchCommandService(schema_conn)

    def unavailable(**_kwargs):
        raise OSError("fixture receipt storage unavailable")

    monkeypatch.setattr(service.repo, "insert", unavailable)
    with pytest.raises(WorkbenchCommandRejected) as error:
        service.execute(request_key=KEY, action="op_type.create", context_ref="op_type.collection",
                        normalized_input=INPUT, admit_ticket=lambda: None, guard=lambda _ticket: None,
                        mutate=create(schema_conn))
    assert (error.value.code, error.value.status) == ("storage_failure", 500)
    assert str(error.value) == "这次保存结果尚未确认，请直接重试核对上次结果；仍不行请联系维护人员。"
    assert isinstance(error.value.__cause__, OSError)
    assert schema_conn.execute("SELECT COUNT(*) FROM OpTypes").fetchone()[0] == 0
    assert schema_conn.execute("SELECT COUNT(*) FROM WorkbenchEntityRefs").fetchone()[0] == 0
    assert service.repo.get(KEY) is None and not schema_conn.in_transaction


def test_after_receipt_receives_returning_ref_and_rolls_back_atomically(schema_conn):
    observed = []

    def fail_after(_receipt_ref, _committed_at_utc):
        raise RuntimeError("after_receipt boom")

    with pytest.raises(WorkbenchCommandRejected) as failed:
        run(
            schema_conn,
            mutate=lambda _ctx: WorkbenchCommandOutcome(
                "committed", {"ok": True}, after_receipt=fail_after
            ),
        )
    assert (failed.value.code, failed.value.status) == ("storage_failure", 500)
    assert WorkbenchCommandService(schema_conn).repo.get(KEY) is None
    assert not schema_conn.in_transaction

    def record_after(receipt_ref, committed_at_utc):
        assert schema_conn.in_transaction
        observed.append((receipt_ref, committed_at_utc))

    committed = run(
        schema_conn,
        mutate=lambda _ctx: WorkbenchCommandOutcome(
            "committed", {"ok": True}, after_receipt=record_after
        ),
    )
    assert len(observed) == 1
    assert observed[0][0] == committed["receipt_ref"] and observed[0][1].endswith("Z")
    row = schema_conn.execute(
        "SELECT receipt_ref, committed_at_utc FROM WorkbenchCommandReceipts WHERE request_key=?", (KEY,)
    ).fetchone()
    assert row is not None and (row["receipt_ref"], row["committed_at_utc"]) == observed[0]


def test_identical_replay_does_not_reread_the_saved_input(schema_conn):
    first = run(schema_conn)
    service = WorkbenchCommandService(schema_conn)
    replayed = service.execute(request_key=KEY, action="op_type.create", context_ref="op_type.collection",
                               normalized_input=dict(reversed(list(INPUT.items()))),
                               admit_ticket=lambda: pytest.fail("identical bytes replay before ticket admission"),
                               guard=lambda _ticket: pytest.fail("identical bytes replay directly"),
                               mutate=create(schema_conn))
    assert replayed == {**first, "replayed": True}


def test_guard_storage_failure_stays_a_rejection(schema_conn):
    from core.models.content import StoredJsonCorrupt

    def unreadable_guard(_ticket):
        raise StoredJsonCorrupt()

    with pytest.raises(StoredJsonCorrupt) as rejected:
        run(schema_conn, guard=unreadable_guard)
    assert (rejected.value.code, rejected.value.status) == ("storage_failure", 500)
    assert WorkbenchCommandService(schema_conn).repo.get(KEY) is None


def _file_db(tmp_path, name):
    """生产同款 DELETE 回滚日志文件库上的两条独立连接：A 跑命令，B 当并发写者（短锁等待，等不到锁就报错）。"""
    import logging

    from core.infrastructure.database import ensure_schema
    from tests._support.sqlite_connection import open_test_connection

    db_path = tmp_path / name
    ensure_schema(str(db_path), logging.getLogger("test_commands"))
    conn_a, conn_b = open_test_connection(db_path), open_test_connection(db_path, timeout=0.2)
    conn_b.execute("PRAGMA busy_timeout=200")
    assert conn_a.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    return conn_a, conn_b


def _commit_material(conn, material_id):
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("INSERT INTO Materials(material_id, name, unit) VALUES (?, ?, '件')", (material_id, material_id))
    conn.commit()


def _prefetch_with_phase2(conn, phase2):
    """命令的第一、二阶段：短读事务里取写标记后关闭读事务，再在零事务下跑 ``phase2()``。"""
    from core.services.workbench.command_prefetch import write_stamp

    def prefetch(ticket):
        with TransactionManager(conn).transaction():
            conn.execute("SELECT COUNT(*) FROM OpTypes").fetchone()
            stamp = write_stamp(conn)
        return phase2(ticket), stamp

    return prefetch


def test_prefetched_mutate_storage_error_is_reported_without_receipt(schema_conn):
    """``mutate`` 在写任何业务行之前抛存储错误（``OSError``）：命令按 storage_failure 拒绝、不留回执、写事务已收尾。"""
    service = WorkbenchCommandService(schema_conn)

    def unsaved(_facts):
        raise OSError("fixture storage failure under the write lock")

    with pytest.raises(WorkbenchCommandRejected) as rejected:
        service.execute_prefetched(
            request_key=KEY, action="op_type.create", context_ref="op_type.collection", normalized_input=INPUT,
            admit_ticket=lambda: "ticket",
            prefetch=_prefetch_with_phase2(schema_conn, lambda _ticket: "facts"),
            confirm_in_lock=lambda _ticket, _changed: None,
            mutate=unsaved,
        )
    assert rejected.value.code == "storage_failure"
    assert service.repo.get(KEY) is None
    assert not schema_conn.in_transaction


def test_prefetched_phase2_holds_no_lock_and_drift_is_retried_once_then_stale(tmp_path):
    """第二阶段零事务：DELETE 模式下另一连接此时能立刻提交；从第一阶段读事务关闭到写锁里核票，连接 A 在开写事务的
    BEGIN IMMEDIATE 之外零 SQL。变一轮锁外重取后提交，连变两轮 409 且零脏写。"""
    from core.infrastructure.transaction import has_active_transaction_on_current_thread

    conn_a, conn_b = _file_db(tmp_path, "prefetch-drift.sqlite")
    try:
        windows, phases, locks = [], [], []

        def phase2_writes_concurrently(drift_rounds):
            def phase2(ticket):
                round_no = len(phases) + 1
                window = []
                windows.append(window)
                conn_a.set_trace_callback(lambda sql: window.append((conn_a.in_transaction, sql)))
                assert has_active_transaction_on_current_thread() is False and not conn_a.in_transaction
                if round_no <= drift_rounds:
                    _commit_material(conn_b, f"DRIFT-{drift_rounds}-{round_no}")
                phases.append((ticket, round_no))
                return f"prepared-{round_no}"
            return phase2

        def confirm_in_lock(ticket, facts_changed):
            assert conn_a.in_transaction
            conn_a.set_trace_callback(None)
            locks.append((ticket, facts_changed))

        def outside_transactions():
            """每一轮从第二阶段开始到写锁里核票，连接 A 在事务之外发出的 SQL。"""
            return [[sql for in_transaction, sql in window if not in_transaction] for window in windows]

        prepared_seen = []

        def mutate(prepared):
            prepared_seen.append(prepared)
            return create(conn_a)(prepared)

        committed = WorkbenchCommandService(conn_a).execute_prefetched(
            request_key=KEY, action="op_type.create", context_ref="op_type.collection", normalized_input=INPUT,
            admit_ticket=lambda: "ticket",
            prefetch=_prefetch_with_phase2(conn_a, phase2_writes_concurrently(1)),
            confirm_in_lock=confirm_in_lock, mutate=mutate,
        )
        assert committed["ok"] and not committed["replayed"]
        assert outside_transactions() == [["BEGIN IMMEDIATE"]] * 2
        assert phases == [("ticket", 1), ("ticket", 2)]
        assert locks == [("ticket", True), ("ticket", False)]
        assert prepared_seen == ["prepared-2"]

        windows.clear()
        phases.clear()
        locks.clear()
        with pytest.raises(WorkbenchCommandRejected) as stale:
            WorkbenchCommandService(conn_a).execute_prefetched(
                request_key="request-test-000000002", action="op_type.create", context_ref="op_type.collection",
                normalized_input={**INPUT, "code": "MILL"},
                admit_ticket=lambda: "ticket",
                prefetch=_prefetch_with_phase2(conn_a, phase2_writes_concurrently(2)),
                confirm_in_lock=confirm_in_lock,
                mutate=lambda _prepared: pytest.fail("facts changed twice must not write"),
            )
        assert stale.value.code == "snapshot_stale"
        assert outside_transactions() == [["BEGIN IMMEDIATE"]] * 2
        assert locks == [("ticket", True), ("ticket", True)]
        assert WorkbenchCommandService(conn_a).repo.get("request-test-000000002") is None
        assert conn_a.execute("SELECT COUNT(*) FROM OpTypes").fetchone()[0] == 1
        assert conn_a.execute("SELECT COUNT(*) FROM Materials WHERE material_id LIKE 'DRIFT-%'").fetchone()[0] == 3
        assert not conn_a.in_transaction
    finally:
        conn_a.close()
        conn_b.close()


def test_read_at_stamp_drift_settles_under_the_lock_replay_first_then_stale(tmp_path):
    """第二轮第二阶段的同戳补读撞上并发提交：先在写锁里核回执（同键已成即 200 重放），没有回执才 409 snapshot_stale。"""
    from core.services.workbench.command_prefetch import FactsChanged, read_at_stamp, write_stamp

    conn_a, conn_b = _file_db(tmp_path, "read-at-stamp.sqlite")
    try:
        def prefetch_reading_after(on_drift):
            def prefetch(_ticket):
                with TransactionManager(conn_a).transaction():
                    stamp = write_stamp(conn_a)
                on_drift()
                return read_at_stamp(conn_a, stamp, lambda: conn_a.execute("SELECT COUNT(*) FROM Materials").fetchone()[0]), stamp
            return prefetch

        # 同键已由另一连接提交：补读漂移后写锁里命中回执，200 重放。
        winner = WorkbenchCommandService(conn_b)
        drifts = []

        def same_key_commits():
            drifts.append("same-key")
            if len(drifts) == 2:
                winner.execute(request_key=KEY, action="op_type.create", context_ref="op_type.collection",
                               normalized_input=INPUT, admit_ticket=lambda: None, guard=lambda _ticket: None,
                               mutate=create(conn_b))
            else:
                _commit_material(conn_b, "DRIFT-SAME-1")

        replayed = WorkbenchCommandService(conn_a).execute_prefetched(
            request_key=KEY, action="op_type.create", context_ref="op_type.collection", normalized_input=INPUT,
            admit_ticket=lambda: "ticket", prefetch=prefetch_reading_after(same_key_commits),
            confirm_in_lock=lambda _ticket, changed: None,
            mutate=lambda _prepared: pytest.fail("a replayed key must not write"),
        )
        assert drifts == ["same-key", "same-key"]
        assert replayed["replayed"] is True and replayed["data"]["name"] == INPUT["name"]

        plain_drifts = []

        def unrelated_commit():
            plain_drifts.append(True)
            _commit_material(conn_b, f"DRIFT-PLAIN-{len(plain_drifts)}")

        with pytest.raises(FactsChanged):
            WorkbenchCommandService(conn_a).execute_prefetched(
                request_key="request-test-000000004", action="op_type.create", context_ref="op_type.collection",
                normalized_input=INPUT, admit_ticket=lambda: "ticket", prefetch=prefetch_reading_after(unrelated_commit),
                confirm_in_lock=lambda _ticket, changed: None, mutate=lambda _prepared: pytest.fail("must not write"),
            )
        assert len(plain_drifts) == 2
        assert WorkbenchCommandService(conn_a).repo.get("request-test-000000004") is None
        assert not conn_a.in_transaction
    finally:
        conn_a.close()
        conn_b.close()


@pytest.mark.parametrize("drifts", [1, 2])
def test_read_only_entry_reruns_once_on_stamp_drift_then_reports_stale(tmp_path, drifts):
    """只读入口的同戳补读撞上并发提交：整轮重跑一次读到新事实；连续两轮都撞上就 409 snapshot_stale。"""
    from core.services.workbench.command_prefetch import FactsChanged, read_at_stamp, run_with_stamp_retry, write_stamp

    conn_a, conn_b = _file_db(tmp_path, "read-retry.sqlite")
    rounds = []
    try:
        def read_page():
            with TransactionManager(conn_a).transaction():
                seen = conn_a.execute("SELECT COUNT(*) FROM Materials").fetchone()[0]
                stamp = write_stamp(conn_a)
            if len(rounds) < drifts:
                _commit_material(conn_b, f"READ-DRIFT-{len(rounds)}")
            rounds.append(seen)
            return seen, read_at_stamp(conn_a, stamp, lambda: conn_a.execute("SELECT COUNT(*) FROM Materials").fetchone()[0])

        if drifts == 1:
            assert run_with_stamp_retry(read_page) == (1, 1)
        else:
            with pytest.raises(FactsChanged):
                run_with_stamp_retry(read_page)
        assert rounds == [0, 1]
        assert not conn_a.in_transaction
    finally:
        conn_a.close()
        conn_b.close()


def test_execute_prefetched_replays_when_concurrent_commit_causes_prefetch_rejection(schema_conn):
    service = WorkbenchCommandService(schema_conn)
    intent = {
        "request_key": "concurrent-prefetch-replay-01",
        "action": "op_type.create",
        "context_ref": "op_type.collection",
        "normalized_input": INPUT,
    }
    committed = []

    def racing_prefetch(_ticket):
        # Simulate another connection committing the exact same request_key after the outer replay check,
        # causing this request's prefetch to reject on the updated facts (e.g. input_already_used).
        committed.append(
            service.execute(**intent, admit_ticket=lambda: None, guard=lambda _ticket: None, mutate=create(schema_conn))
        )
        raise WorkbenchCommandRejected("input_already_used", "这份检查结果已经开始过排产。")

    replayed = service.execute_prefetched(
        **intent,
        admit_ticket=lambda: "ticket",
        prefetch=racing_prefetch,
        confirm_in_lock=lambda _ticket, _changed: pytest.fail("confirm must not run when concurrent receipt already committed"),
        mutate=lambda _checked: pytest.fail("mutate must not run when concurrent receipt already committed"),
    )
    assert len(committed) == 1
    assert replayed == {**committed[0], "replayed": True}

    # Same request_key with a different input still reports request_key_conflict instead of the prefetch rejection.
    with pytest.raises(WorkbenchCommandRejected) as conflict:
        service.execute_prefetched(
            **{**intent, "normalized_input": {**INPUT, "name": "Different"}},
            admit_ticket=lambda: "ticket",
            prefetch=lambda _ticket: (_ for _ in ()).throw(WorkbenchCommandRejected("stale_write", "过期")),
            confirm_in_lock=lambda _ticket, _changed: None,
            mutate=create(schema_conn),
        )
    assert conflict.value.code == "request_key_conflict"

    # When no receipt exists, prefetch rejection surfaces unchanged.
    with pytest.raises(WorkbenchCommandRejected) as plain:
        service.execute_prefetched(
            request_key="uncommitted-prefetch-reject-01",
            action="op_type.create",
            context_ref="op_type.collection",
            normalized_input=INPUT,
            admit_ticket=lambda: "ticket",
            prefetch=lambda _ticket: (_ for _ in ()).throw(WorkbenchCommandRejected("input_already_used", "已使用")),
            confirm_in_lock=lambda _ticket, _changed: None,
            mutate=create(schema_conn),
        )
    assert plain.value.code == "input_already_used"


def test_execute_prefetched_waits_for_inflight_begin_immediate_commit_and_replays_200(tmp_path):
    """M3：双 SQLite 连接真实并发下，首请求持 BEGIN IMMEDIATE 尚未 commit、重试预检票已过期时，等待写锁后必须命中回执回放 200。"""
    import logging
    import time
    from threading import Event, Thread

    from core.infrastructure.database import ensure_schema
    from core.models.content import content_text
    from data.repositories.workbench_command_repo import WorkbenchCommandRepository
    from tests._support.sqlite_connection import open_test_connection

    db_path = tmp_path / "concurrent_prefetch_replay.db"
    ensure_schema(str(db_path), logging.getLogger("test_commands"))
    conn1 = open_test_connection(db_path)
    conn2 = open_test_connection(db_path)
    try:
        conn1.execute("PRAGMA busy_timeout=5000")
        conn2.execute("PRAGMA busy_timeout=5000")
        request_key = "concurrent-inflight-replay-001"
        action = "op_type.create"
        context_ref = "op_type.collection"
        input_text = content_text(INPUT, json_input=True)

        # 连接 1 持 BEGIN IMMEDIATE 写回执但尚未 commit（模拟首请求在途）。
        conn1.execute("BEGIN IMMEDIATE")
        OpTypeRepository(conn1).create(INPUT["code"], {"name": INPUT["name"], "category": "internal"})
        identity = identity_for(conn1, "op_type", INPUT["code"])
        expected_result, _at = WorkbenchCommandRepository(conn1).insert(
            request_key=request_key,
            receipt_ref="a" * 32,
            action=action,
            context_ref=context_ref,
            input_json=input_text,
            outcome=WorkbenchCommandOutcome("committed", {"ref": identity.ref, "name": INPUT["name"]}),
        )

        prefetch_rejected = Event()
        outcome = {}

        def retry_worker():
            def expired_prefetch(_ticket):
                prefetch_rejected.set()
                raise WorkbenchCommandRejected("stale_write", "预检票已过期。")

            try:
                outcome["result"] = WorkbenchCommandService(conn2).execute_prefetched(
                    request_key=request_key,
                    action=action,
                    context_ref=context_ref,
                    normalized_input=INPUT,
                    admit_ticket=lambda: "ticket",
                    prefetch=expired_prefetch,
                    confirm_in_lock=lambda _ticket, _changed: pytest.fail("在途同键提交后不应再核票"),
                    mutate=lambda _checked: pytest.fail("在途同键提交后不应再走 mutate"),
                )
            except Exception as exc:  # noqa: BLE001
                outcome["error"] = exc

        worker = Thread(target=retry_worker)
        worker.start()
        assert prefetch_rejected.wait(5)
        # 等连接 2 真正进入 BEGIN IMMEDIATE 等待连接 1 释放写锁，再提交连接 1。
        time.sleep(0.05)
        assert worker.is_alive()
        conn1.commit()
        worker.join(5)
        assert not worker.is_alive()
        assert "error" not in outcome, outcome.get("error")
        assert outcome["result"] == {**expected_result, "replayed": True}
    finally:
        if conn1.in_transaction:
            conn1.rollback()
        conn1.close()
        conn2.close()


def test_report_row_list_input_replays_with_its_own_shape(schema_conn):
    # 报工逐行提交时原提交是行列表（production_report.py 的 items），重放按列表读回执。
    ref = "a" * 48
    rows = [{"action": "report", "ref": ref, "payload": {"completed_quantity": 1}}]
    intent = {"action": "execution.report", "context_ref": ref}
    first = run(schema_conn, normalized_input=rows, **intent)
    assert run(schema_conn, normalized_input=rows, **intent) == {**first, "replayed": True}
    with pytest.raises(WorkbenchCommandRejected) as changed:
        run(schema_conn, normalized_input=[{**rows[0], "payload": {"completed_quantity": 2}}], **intent)
    assert changed.value.code == "request_key_conflict"


def test_response_counts_and_sends_the_same_strict_utf8_envelope(monkeypatch):
    from flask import Flask

    from web import api_responses

    encoded = []
    canonical = api_responses.canonical_json

    def encode(value):
        content = canonical(value)
        encoded.append(content)
        return content

    monkeypatch.setattr(api_responses, "canonical_json", encode)
    with Flask("actual-output-budget").app_context():
        data, snapshot = {"label": "加工中文"}, {"as_of": "2026-10-15T12:00:00"}
        response = api_responses.query_success(data, snapshot)
        actual_bytes = len(response.data)
        assert response.data == encoded[0].encode("utf-8") and "加工中文".encode() in response.data
        assert len(encoded) == 1
        exact = api_responses.query_success(data, snapshot, byte_limit=actual_bytes)
        assert len(exact.data) == actual_bytes and len(encoded) == 2
        with pytest.raises(WorkbenchCommandRejected) as rejected:
            api_responses.query_success(data, snapshot, byte_limit=actual_bytes - 1)
        assert rejected.value.code == "query_too_large" and rejected.value.status == 413 and len(encoded) == 3
        with pytest.raises(ValueError):
            api_responses.query_success({"value": float("nan")}, snapshot)


def test_command_input_admission_keeps_json_types_and_returns_stored_shape(schema_conn):
    for value in (date(2026, 10, 15), b"raw", float("inf")):
        with pytest.raises(WorkbenchCommandRejected) as rejected:
            run(schema_conn, normalized_input={"value": value})
        assert rejected.value.code == "invalid_input"
    first = run(schema_conn, mutate=lambda _: WorkbenchCommandOutcome("committed", {"values": [1, "中文"]}))
    assert first["data"]["values"] == [1, "中文"]
    assert run(schema_conn, mutate=lambda _: pytest.fail("must replay")) == {**first, "replayed": True}


def test_token_clock_starts_under_the_registry_lock_and_preserves_receipt_replay(schema_conn, monkeypatch):
    from threading import Event, Thread
    from types import SimpleNamespace

    from flask import Flask

    from core.models.workbench_action_values import AtomicActionPreview
    from web import public_token_registry as tokens
    from web.routes.workbench.resource_action_context import EXPIRED_MESSAGE, IMPORT_MISMATCH_MESSAGE, PREVIEW_SCOPE
    from web.routes.workbench.write_context import admit_action_preview, retain_action_preview

    app, clock = Flask("token-lock-clock"), [1000.0]
    monkeypatch.setattr(tokens, "time", SimpleNamespace(time=lambda: clock[0]))
    original_lock, attempting = tokens._LOCK, Event()

    class ObservedLock:
        def __enter__(self):
            attempting.set()
            original_lock.acquire()

        def __exit__(self, *args):
            original_lock.release()

    def wait_across_clock(operation, before, after):
        result = {}

        def worker():
            with app.app_context():
                try:
                    result["value"] = operation()
                except Exception as exc:
                    result["error"] = exc

        attempting.clear()
        clock[0] = before
        # Keep the real registry lock held until this worker tries to acquire it.
        with original_lock:
            thread = Thread(target=worker)
            thread.start()
            assert attempting.wait(5)
            clock[0] = after
        thread.join(5)
        assert not thread.is_alive()
        return result

    preview = AtomicActionPreview.build("op_type.create", {}, [])

    def admit_preview(ref):
        return lambda: admit_action_preview(PREVIEW_SCOPE, ref, "op_type.create", ref, expired_message=EXPIRED_MESSAGE,
                                            mismatch_message=IMPORT_MISMATCH_MESSAGE)

    with app.app_context():
        ref, _ = retain_action_preview(PREVIEW_SCOPE, preview)
        issuer = tokens.PublicTokenIssuer("token-lock-reissue", ttl_seconds=100)
        original, original_expiry = issuer.issue_with_expiry("value", key="value")
    monkeypatch.setattr(tokens, "_LOCK", ObservedLock())
    renewed = wait_across_clock(lambda: issuer.issue_with_expiry("value", key="value"), 1040.0, 1060.0)
    assert renewed["value"][0] != original
    assert original_expiry == 1100.0 and renewed["value"][1] == 1160.0

    intent = {
        "context_ref": ref,
        "normalized_input": {"preview_ref": ref},
        "admit_ticket": admit_preview(ref),
        "guard": lambda ticket: ticket.confirm_live(),
    }
    changes = schema_conn.total_changes
    rejected = wait_across_clock(lambda: run(schema_conn, **intent), 1899.0, 1901.0)
    assert isinstance(rejected.get("error"), WorkbenchCommandRejected)
    assert rejected["error"].code == "stale_write" and rejected["error"].status == 409
    assert schema_conn.total_changes == changes
    assert schema_conn.execute("SELECT COUNT(*) FROM OpTypes").fetchone()[0] == 0
    assert WorkbenchCommandService(schema_conn).repo.get(KEY) is None

    with app.app_context():
        fresh, _ = retain_action_preview(PREVIEW_SCOPE, preview)
        intent.update(context_ref=fresh, normalized_input={"preview_ref": fresh}, admit_ticket=admit_preview(fresh))
        first = run(schema_conn, **intent)
        clock[0] = 2802.0
        with pytest.raises(WorkbenchCommandRejected, match="预检结果已过期"):
            intent["admit_ticket"]()
        assert run(schema_conn, **intent) == {**first, "replayed": True}
        assert schema_conn.execute("SELECT COUNT(*) FROM OpTypes").fetchone()[0] == 1


def test_step0_admit_ticket_runs_before_begin_immediate_and_replays_concurrent_commit(schema_conn):
    service = WorkbenchCommandService(schema_conn)
    sql_trace = []
    schema_conn.set_trace_callback(sql_trace.append)
    try:
        with pytest.raises(WorkbenchCommandRejected) as rejected:
            service.execute(
                request_key="step0-bad-ticket-01",
                action="op_type.create",
                context_ref="op_type.collection",
                normalized_input=INPUT,
                admit_ticket=lambda: (_ for _ in ()).throw(WorkbenchCommandRejected("stale_write", "过期")),
                guard=lambda _ticket: pytest.fail("Step 0 rejection must not reach guard"),
                mutate=lambda _checked: pytest.fail("Step 0 rejection must not reach mutate"),
            )
    finally:
        schema_conn.set_trace_callback(None)
    assert rejected.value.code == "stale_write"
    # 仅首查回执与失败后的并发同键复查触碰回执表，不执行任何领域表查询或写入。
    assert all("WorkbenchCommandReceipts" in s or s.strip().upper().startswith(("BEGIN", "COMMIT", "ROLLBACK")) for s in sql_trace), sql_trace

    committed = []

    def racing_admit():
        committed.append(
            service.execute(
                request_key="step0-concurrent-replay-01",
                action="op_type.create",
                context_ref="op_type.collection",
                normalized_input=INPUT,
                admit_ticket=lambda: None,
                guard=lambda _ticket: None,
                mutate=create(schema_conn),
            )
        )
        raise WorkbenchCommandRejected("stale_write", "过期")

    replayed = service.execute(
        request_key="step0-concurrent-replay-01",
        action="op_type.create",
        context_ref="op_type.collection",
        normalized_input=INPUT,
        admit_ticket=racing_admit,
        guard=lambda _ticket: pytest.fail("must replay"),
        mutate=lambda _checked: pytest.fail("must replay"),
    )
    assert len(committed) == 1 and replayed == {**committed[0], "replayed": True}


def test_concurrent_replay_reconstructs_public_result_outside_write_lock(schema_conn, monkeypatch):
    """AOD-1：写锁内并发回执复查命中后先退出 BEGIN IMMEDIATE 写事务，再调 public_result 重建公开回执。"""
    service = WorkbenchCommandService(schema_conn)
    intent = {
        "request_key": "aod1-outside-write-lock-01",
        "action": "op_type.create",
        "context_ref": "op_type.collection",
        "normalized_input": INPUT,
    }
    in_tx_on_public_result = []
    real_public_result = service.repo.public_result

    def observed_public_result(row):
        in_tx_on_public_result.append(schema_conn.in_transaction)
        return real_public_result(row)

    monkeypatch.setattr(service.repo, "public_result", observed_public_result)

    # 1. admit_ticket_or_replay 并发命中路径
    committed = []

    def racing_admit():
        committed.append(
            service.execute(**intent, admit_ticket=lambda: None, guard=lambda _ticket: None, mutate=create(schema_conn))
        )
        raise WorkbenchCommandRejected("stale_write", "过期")

    replayed = service.execute(
        **intent,
        admit_ticket=racing_admit,
        guard=lambda _ticket: pytest.fail("must replay"),
        mutate=lambda _checked: pytest.fail("must replay"),
    )
    assert replayed == {**committed[0], "replayed": True}
    assert in_tx_on_public_result == [False]

    # 2. _commit 写锁内复查命中路径
    in_tx_on_public_result.clear()
    prepared = admit_command_intent(action=intent["action"], context_ref=intent["context_ref"], normalized_input=INPUT)
    replayed_commit = service._commit(
        intent["request_key"],
        prepared.action,
        prepared.context_ref,
        prepared.input_text,
        lambda: pytest.fail("must replay"),
        lambda _checked: pytest.fail("must replay"),
    )
    assert replayed_commit == {**committed[0], "replayed": True}
    assert in_tx_on_public_result == [False]


def test_execute_prepared_requires_admitted_ticket_and_delivers_it_to_guard(schema_conn, monkeypatch):
    from core.services.workbench.commands import AdmittedTicket

    service = WorkbenchCommandService(schema_conn)
    intent = admit_command_intent(action="op_type.create", context_ref="op_type.collection", normalized_input=INPUT)
    admitted = service.admit_ticket_or_replay(
        request_key="prepared-ticket-0001", intent=intent, admit_ticket=lambda: ("typed-ticket", 42)
    )
    assert isinstance(admitted, AdmittedTicket)
    seen_tickets = []
    result = service.execute_prepared(
        request_key="prepared-ticket-0001",
        intent=intent,
        admitted_ticket=admitted,
        guard=lambda ticket: seen_tickets.append(ticket),
        mutate=create(schema_conn),
    )
    assert result["ok"] is True and result["replayed"] is False
    assert seen_tickets == [("typed-ticket", 42)]

    monkeypatch.setattr(
        service.repo,
        "get",
        lambda _key: (_ for _ in ()).throw(OSError("receipt lookup unavailable")),
    )
    with pytest.raises(WorkbenchCommandRejected) as replay_err:
        service.replay_prepared(request_key="prepared-ticket-0001", intent=intent)
    assert (replay_err.value.code, replay_err.value.status) == ("storage_failure", 500)
