"""Real SQLite connections: state, immutable history and receipt commit together."""

import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from core.infrastructure.database import get_connection
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.commands import WorkbenchCommandService
from tests.workbench.wb_ledger_support import dashboard_case as _dashboard_case  # noqa: F401
from tests.workbench.wb_ledger_support import external_case as _external_case  # noqa: F401
from tests.workbench.wb_ledger_support import external_handling_case as _handling_case  # noqa: F401
from tests.workbench.wb_ledger_support import follow, ledger_counts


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
