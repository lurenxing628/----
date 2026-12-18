"""Real SQLite connections: state, immutable history and receipt commit together."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from core.infrastructure.database import get_connection
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.commands import WorkbenchCommandService
from tests.workbench.dashboard_external_handling_support import external_handling_case as _handling_case  # noqa: F401
from tests.workbench.dashboard_external_handling_support import ledger_counts
from tests.workbench.dashboard_external_support import external_case as _external_case  # noqa: F401
from tests.workbench.dashboard_support import dashboard_case as _dashboard_case  # noqa: F401
from tests.workbench.dashboard_support import follow


def test_competing_writes_reject_stale_loser_and_replay_winner_receipt(external_handling_case):
    case = external_handling_case
    case.register()
    item, barrier = case.item("external"), Barrier(2)

    def write(index):
        conn = get_connection(str(case.path))
        try:
            with case.app.app_context():
                barrier.wait(timeout=5)
                return case.command(item, follow(), key="external-handling-race-0" + str(index), conn=conn)
        except WorkbenchCommandRejected as error:
            return error.code
        finally:
            conn.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(write, range(2)))
    assert len(case.history(item["item_ref"])) == 1
    saved = case.conn.execute(
        "SELECT * FROM WorkbenchDashboardHistory WHERE item_ref=?",
        (item["item_ref"],),
    ).fetchone()
    assert "source_facts_json" not in saved.keys()
    archived = json.loads(saved["source_json"])
    assert archived["category"] == "external"
    assert archived["source"]["outsourcing_ref"] == item["source"]["outsourcing_ref"]
    winner = next(row for row in results if isinstance(row, dict))
    key = "external-handling-race-0" + ("0" if results[0] == winner else "1")
    replay = case.command(item, follow(), key=key)
    assert replay["replayed"] and replay["receipt_ref"] == winner["receipt_ref"]
    assert len(case.history(item["item_ref"])) == 1
    assert sum(row == "stale_write" for row in results) == 1


@pytest.mark.parametrize("drifts", [1, 2], ids=["unrelated-commit-retries", "drift-twice-stale"])
def test_handling_projects_outside_any_transaction_while_another_writer_commits(external_handling_case, monkeypatch,
                                                                                drifts):
    """三段式看板处置：读事务外投影目标条目时本线程没有 SQLite 事务、本连接不发一条 SQL，生产默认 DELETE 回滚日志模式下
    另一条连接（busy_timeout=200ms）能立刻 BEGIN IMMEDIATE → INSERT → COMMIT。那次提交推进了写入标记：漂移一轮时锁外
    重读重算后照常写入处置；连续两轮漂移返回 snapshot_stale，处置状态、历史与命令回执一行都不写。"""
    import sqlite3
    from contextlib import closing

    from core.infrastructure.transaction import has_active_transaction_on_current_thread
    from core.services.workbench.dashboard.service import WorkbenchDashboardService

    case = external_handling_case
    case.register()
    item, counts = case.item("external"), ledger_counts(case.conn)
    windows, project = [], WorkbenchDashboardService.project_command_item

    def project_outside_transactions(reader, *args, **kwargs):
        window = {"in_transaction": has_active_transaction_on_current_thread() or case.conn.in_transaction, "sql": []}
        case.conn.set_trace_callback(window["sql"].append)
        try:
            if len(windows) < drifts:
                with closing(sqlite3.connect(str(case.path), timeout=0.2, isolation_level=None)) as other:
                    other.execute("PRAGMA busy_timeout = 200")
                    window["journal_mode"] = other.execute("PRAGMA journal_mode").fetchone()[0]
                    other.execute("BEGIN IMMEDIATE")
                    other.execute("INSERT INTO Materials(material_id,name) VALUES (?,?)",
                                  ("LOCK-FREE-" + str(len(windows)), "并发写者"))
                    other.execute("COMMIT")
            return project(reader, *args, **kwargs)
        finally:
            case.conn.set_trace_callback(None)
            windows.append(window)

    monkeypatch.setattr(WorkbenchDashboardService, "project_command_item", project_outside_transactions)
    key = "external-handling-lock-free-0" + str(drifts)
    if drifts == 1:
        assert case.command(item, follow(), key=key)["result"] == "committed"
    else:
        with pytest.raises(WorkbenchCommandRejected) as rejected:
            case.command(item, follow(), key=key)
        assert (rejected.value.code, rejected.value.status) == ("snapshot_stale", 409)

    assert [(window["in_transaction"], window["sql"]) for window in windows] == [(False, [])] * 2
    assert [window["journal_mode"] for window in windows[:drifts]] == ["delete"] * drifts
    assert not case.conn.in_transaction
    assert case.conn.execute("SELECT COUNT(*) FROM Materials WHERE material_id LIKE 'LOCK-FREE-%'").fetchone()[0] == drifts
    if drifts == 1:
        assert len(case.history(item["item_ref"])) == 1
    else:
        assert ledger_counts(case.conn) == counts
        assert WorkbenchCommandService(case.conn).repo.get(key) is None


def test_handling_samples_its_clock_once_after_its_first_read_fixes_the_snapshot(external_handling_case):
    """处置在读事务里先发出首条读取定住读快照，之后才取唯一一次时钟。"""
    from core.services.workbench.dashboard.commands import WorkbenchDashboardCommandService
    from tests.workbench.dashboard_support import NOW
    from web.routes.workbench.read_budget import PLAN_READ_SLOTS
    from web.routes.workbench.write_context import admit_write_context

    case = external_handling_case
    case.register()
    item = case.item("external")
    sql, samples = [], []

    def clock():
        samples.append((case.conn.in_transaction, list(sql)))
        return NOW

    writer = WorkbenchDashboardCommandService(case.conn, clock=clock, actor_provider=lambda: "local-test-operator")
    case.conn.set_trace_callback(sql.append)
    try:
        result = writer.execute(
            "transition", item["item_ref"], follow(), request_key="external-handling-clock-01",
            admission=PLAN_READ_SLOTS.slot,
            admit_context=lambda ref, verb: admit_write_context(item["write_context"]["write_token"], ref, verb))
    finally:
        case.conn.set_trace_callback(None)
    assert result["result"] == "committed"
    [(in_transaction, before)] = samples
    begin = max(index for index, statement in enumerate(before) if statement.startswith("BEGIN"))
    assert in_transaction and any(statement.startswith("SELECT") for statement in before[begin + 1:])


@pytest.mark.parametrize("oversize", [False, True], ids=["encoded-before-lock", "oversize-rejects-before-lock"])
def test_handling_holds_its_read_budget_through_encoding_and_writes_only_the_encoded_texts(
    external_handling_case, monkeypatch, oversize
):
    """看板处置的读额度覆盖整个写前准备：投影、核票、取本机操作人和历史文本编码都在额度内，BEGIN IMMEDIATE 之前额度已
    释放；写锁内不再编码，落库的正是那三份已核过体积的文本。超过体积上限在写锁前 413 拒绝，状态、历史与回执一行不写。"""
    from contextlib import contextmanager

    from core.services.workbench.dashboard.commands import WorkbenchDashboardCommandService
    from data.repositories import workbench_dashboard_repo
    from tests.workbench.dashboard_support import NOW
    from web.routes.workbench.read_budget import PLAN_READ_SLOTS
    from web.routes.workbench.write_context import admit_write_context

    case = external_handling_case
    case.register()
    item, counts = case.item("external"), ledger_counts(case.conn)
    events, encoded = [], []
    original_encode = workbench_dashboard_repo.canonical_json

    @contextmanager
    def admission():
        with PLAN_READ_SLOTS.slot():
            events.append("budget_held")
            try:
                yield
            finally:
                events.append("budget_released")

    def actor():
        events.append("actor")
        return "local-test-operator"

    def tracked_encode(value):
        events.append("encode")
        encoded.append(original_encode(value))
        return encoded[-1]

    monkeypatch.setattr(workbench_dashboard_repo, "canonical_json", tracked_encode)
    if oversize:
        monkeypatch.setattr(workbench_dashboard_repo, "MAX_BYTES", 64)
    writer = WorkbenchDashboardCommandService(case.conn, clock=lambda: NOW, actor_provider=actor)
    key = "external-handling-budget-0" + str(int(oversize))
    case.conn.set_trace_callback(lambda sql: events.append(sql) if sql.startswith("BEGIN") else None)
    try:
        def run():
            return writer.execute(
                "transition", item["item_ref"], follow(), request_key=key, admission=admission,
                admit_context=lambda ref, verb: admit_write_context(item["write_context"]["write_token"], ref, verb))

        if oversize:
            with pytest.raises(WorkbenchCommandRejected) as rejected:
                run()
            assert (rejected.value.code, rejected.value.status) == ("query_too_large", 413)
        else:
            assert run()["result"] == "committed"
    finally:
        case.conn.set_trace_callback(None)

    held, released = events.index("budget_held"), events.index("budget_released")
    encodes = [index for index, event in enumerate(events) if event == "encode"]
    assert events.count("budget_held") == 1 and len(encodes) == len(encoded) == 3
    assert events[held + 1] == "BEGIN" and held < events.index("actor") < encodes[0] and encodes[-1] < released
    assert "BEGIN IMMEDIATE" not in events[:released] and events.index("BEGIN IMMEDIATE") > released
    if oversize:
        assert ledger_counts(case.conn) == counts
        assert WorkbenchCommandService(case.conn).repo.get(key) is None
        return
    stored = case.conn.execute(
        "SELECT before_json,after_json,source_json FROM WorkbenchDashboardHistory WHERE item_ref=?",
        (item["item_ref"],),
    ).fetchall()
    assert [tuple(row) for row in stored] == [tuple(encoded)]


def test_external_write_token_ignores_unrelated_plan_clock_and_rejects_receipt_mutation(external_handling_case):
    case = external_handling_case
    ref = case.register()
    item = case.item("external")

    # Advancing the global plan clock via an unrelated plan publish must not invalidate the external write_token.
    case.plan(2)
    case.conn.commit()
    committed = case.command(item, follow(), key="external-ignore-plan-clock-01")
    assert committed["result"] == "committed"

    # Mutating the receipt's own facts invalidates the external item's source_revision and triggers stale_write.
    refreshed = case.item("external")
    case.returned(ref)
    with pytest.raises(WorkbenchCommandRejected) as rejected:
        case.command(refreshed, follow(remark="After return mutation"), key="external-stale-after-return-01")
    assert rejected.value.code == "stale_write"
