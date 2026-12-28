"""Real SQLite connections: state, immutable history and receipt commit together."""

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from threading import Barrier

import pytest

from core.infrastructure.database import get_connection
from core.models.workbench_command import WorkbenchCommandRejected
from tests.workbench.wb_ledger_support import dashboard_case as _dashboard_case  # noqa: F401
from tests.workbench.wb_ledger_support import external_case as _external_case  # noqa: F401
from tests.workbench.wb_ledger_support import external_handling_case as _handling_case  # noqa: F401
from tests.workbench.wb_ledger_support import follow, ledger_counts, make_isolated_app, mount_route_client
from web.read_cache import get_read_cache
from web.routes.workbench import dashboard as dashboard_route
from web.routes.workbench.dashboard import register_dashboard_routes
from web.routes.workbench.outsourcing import register_outsourcing_routes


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
    assert winner["result"] == "committed" and winner.get("receipt_ref")
    assert len(case.history(item["item_ref"])) == 1
    assert sum(row == "stale_write" for row in results) == 1


@pytest.mark.parametrize(
    "mode,drifts",
    [
        pytest.param("unrelated", 1, id="unrelated-log-commits-once"),
        pytest.param("domain", 1, id="domain-material-commit-retries"),
        pytest.param("domain", 2, id="domain-drift-twice-stale"),
    ],
)
def test_handling_projects_outside_any_transaction_while_another_writer_commits(
    external_handling_case, monkeypatch, mode, drifts
):
    """三段式看板处置：读事务外投影目标条目时本线程没有 SQLite 事务、本连接不发一条 SQL，生产默认 DELETE 回滚日志模式下
    另一条连接（busy_timeout=200ms）能立刻 BEGIN IMMEDIATE → INSERT → COMMIT。域外操作日志不推进看板修订，一轮直接提交；
    Materials 仍属看板域，推进看板修订：漂移一轮时锁外重读重算后照常写入处置，连续两轮漂移返回 snapshot_stale，
    处置状态、历史与命令回执一行都不写。"""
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
                    if mode == "unrelated":
                        other.execute(
                            "INSERT INTO OperationLogs(log_level, module, action) VALUES ('INFO', 'test', 'unrelated')"
                        )
                    else:
                        other.execute(
                            "INSERT INTO Materials(material_id,name) VALUES (?,?)",
                            ("LOCK-FREE-" + str(len(windows)), "并发写者"),
                        )
                    other.execute("COMMIT")
            return project(reader, *args, **kwargs)
        finally:
            case.conn.set_trace_callback(None)
            windows.append(window)

    monkeypatch.setattr(WorkbenchDashboardService, "project_command_item", project_outside_transactions)
    key = f"external-handling-lock-free-{mode}-{drifts}"
    if drifts == 1:
        assert case.command(item, follow(), key=key)["result"] == "committed"
    else:
        with pytest.raises(WorkbenchCommandRejected) as rejected:
            case.command(item, follow(), key=key)
        assert (rejected.value.code, rejected.value.status) == ("snapshot_stale", 409)

    expected_rounds = 1 if mode == "unrelated" else 2
    assert [(window["in_transaction"], window["sql"]) for window in windows] == [(False, [])] * expected_rounds
    assert [window["journal_mode"] for window in windows[:drifts]] == ["delete"] * drifts
    assert not case.conn.in_transaction
    if mode == "domain":
        assert (
            case.conn.execute("SELECT COUNT(*) FROM Materials WHERE material_id LIKE 'LOCK-FREE-%'").fetchone()[0]
            == drifts
        )
    if drifts == 1:
        assert len(case.history(item["item_ref"])) == 1
    else:
        assert ledger_counts(case.conn) == counts


def test_external_source_digest_ignores_unrelated_plan_clock_and_rejects_receipt_mutation(external_handling_case):
    case = external_handling_case
    ref = case.register()
    item = case.item("external")

    # Advancing the global plan clock or editing batch/supplier remarks must not invalidate the external source_digest.
    case.plan(2)
    case.conn.execute("UPDATE Batches SET remark = '仅改外协批次备注' WHERE batch_id = 'XB1'")
    case.conn.execute("UPDATE Suppliers SET remark = '仅改供应商备注' WHERE supplier_id = 'XS1'")
    case.conn.commit()
    committed = case.command(item, follow(), key="external-ignore-plan-clock-01")
    assert committed["result"] == "committed"

    # Mutating the supplier name invalidates the external item's source_revision and triggers 409 stale_write.
    refreshed_before_name = case.item("external")
    case.conn.execute("UPDATE Suppliers SET name = 'Supplier Renamed' WHERE supplier_id = 'XS1'")
    case.conn.commit()
    with pytest.raises(WorkbenchCommandRejected) as name_rejected:
        case.command(
            refreshed_before_name, follow(remark="After supplier rename"), key="external-stale-after-rename-01"
        )
    assert (name_rejected.value.code, name_rejected.value.status) == ("stale_write", 409)

    # Mutating the receipt's own facts invalidates the external item's source_revision and triggers 409 stale_write.
    refreshed = case.item("external")
    case.returned(ref)
    with pytest.raises(WorkbenchCommandRejected) as rejected:
        case.command(refreshed, follow(remark="After return mutation"), key="external-stale-after-return-01")
    assert (rejected.value.code, rejected.value.status) == ("stale_write", 409)


def test_external_receipt_flips_overdue_across_planned_second_reusing_l1_slot(external_handling_case, monkeypatch):
    """L1/L2 与外协统一核验对账：同一登记在 planned-1s、planned 整秒未超期，planned+1s 复用同一 L1 槽翻红且
    与外协列表/详情/看板详情完全一致；落库处置、跨计划发布后仍按原登记对账，回厂后恢复不超期。"""
    case = external_handling_case
    outsourcing_ref = case.register()  # PLANNED = "2026-09-09T12:00:00"

    clock = [datetime(2026, 9, 9, 11, 59, 59)]
    app = make_isolated_app("dash-external-l1-l2", clock=lambda: clock[0], TESTING=True)
    app.extensions["aps.ensure_request_db"] = lambda: None

    def register_both(bp):
        register_dashboard_routes(bp)
        register_outsourcing_routes(bp)

    client = mount_route_client(app, "workbench_dash_ext", register_both, lambda: get_connection(str(case.path)))

    l1_captures = [0]
    orig_capture = dashboard_route.capture_dashboard_board_raw
    orig_fallback = dashboard_route.capture_dashboard_board_raw_from_facts

    def spy_capture(*args, **kwargs):
        l1_captures[0] += 1
        return orig_capture(*args, **kwargs)

    def spy_fallback(*args, **kwargs):
        l1_captures[0] += 1
        return orig_fallback(*args, **kwargs)

    monkeypatch.setattr(dashboard_route, "capture_dashboard_board_raw", spy_capture)
    monkeypatch.setattr(dashboard_route, "capture_dashboard_board_raw_from_facts", spy_fallback)

    def assert_receipt_reconciled(expected_as_of: str, *, expected_overdue: bool, expected_awaiting: bool) -> dict:
        dash_list_resp = client.get("/api/workbench/v1/dashboard", query_string={"category": "external"})
        assert dash_list_resp.status_code == 200, dash_list_resp.get_json()
        dash_body = dash_list_resp.get_json()
        assert dash_body["meta"]["as_of"] == expected_as_of
        assert dash_body["data"]["categories"]["external"]["overdue_count"] == int(expected_overdue)
        assert dash_body["data"]["categories"]["external"]["known_risk_count"] == int(expected_overdue)
        assert len(dash_body["data"]["items"]) == 1
        dash_item = dash_body["data"]["items"][0]
        assert dash_item["source"]["outsourcing_ref"] == outsourcing_ref

        dash_detail_resp = client.get(
            f"/api/workbench/v1/dashboard/items/{dash_item['item_ref']}",
            query_string={"category": "external"},
        )
        assert dash_detail_resp.status_code == 200, dash_detail_resp.get_json()
        dash_detail_item = dash_detail_resp.get_json()["data"]["item"]

        out_list_resp = client.get("/api/workbench/v1/outsourcing/receipts")
        assert out_list_resp.status_code == 200, out_list_resp.get_json()
        out_list_item = next(
            row for row in out_list_resp.get_json()["data"]["items"] if row["outsourcing_ref"] == outsourcing_ref
        )

        out_detail_resp = client.get(f"/api/workbench/v1/outsourcing/receipts/{outsourcing_ref}")
        assert out_detail_resp.status_code == 200, out_detail_resp.get_json()
        out_detail_item = out_detail_resp.get_json()["data"]["item"]
        out_detail_without_reported = {k: v for k, v in out_detail_item.items() if k != "reported_quantities"}

        expected_risk_code = "outsourcing_overdue" if expected_overdue else "outsourcing_tracked"
        assert dash_item["source"]["receipt"] == dash_detail_item["source"]["receipt"]
        assert dash_item["source"]["receipt"] == out_list_item
        assert dash_item["source"]["receipt"] == out_detail_without_reported
        assert dash_item["source"]["receipt"]["overdue"] is expected_overdue
        assert dash_item["source"]["receipt"]["awaiting_return"] is expected_awaiting
        assert dash_item["source"]["receipt"]["can_preview"] is True
        assert dash_item["source"]["receipt"]["source_state"] == "current"
        assert dash_item["risk"]["active"] is expected_overdue
        assert dash_item["risk"]["code"] == expected_risk_code
        assert dash_detail_item["risk"] == dash_item["risk"]
        return dash_item

    # T1 = planned - 1s（11:59:59）：未超期
    assert_receipt_reconciled("2026-09-09T11:59:59", expected_overdue=False, expected_awaiting=True)
    assert l1_captures[0] == 1

    cache = get_read_cache(app)
    board_keys_before = [k for k in cache._snapshots if isinstance(k, tuple) and k and k[0] == "dashboard_board_raw"]
    assert len(board_keys_before) == 1

    # T2 = planned 整秒（12:00:00）：复用同一 L1 槽且仍未超期（严格 planned < now）
    clock[0] = datetime(2026, 9, 9, 12, 0, 0)
    assert_receipt_reconciled("2026-09-09T12:00:00", expected_overdue=False, expected_awaiting=True)
    assert l1_captures[0] == 1

    # T3 = planned + 1s（12:00:01）：复用同一 L1 槽、0 次二次 L1 查库，L2 与外协列表/详情同步翻红
    clock[0] = datetime(2026, 9, 9, 12, 0, 1)
    item = assert_receipt_reconciled("2026-09-09T12:00:01", expected_overdue=True, expected_awaiting=True)
    assert l1_captures[0] == 1
    board_keys_after = [k for k in cache._snapshots if isinstance(k, tuple) and k and k[0] == "dashboard_board_raw"]
    assert board_keys_after == board_keys_before

    # 翻红条目带有效 4 元组预期基线，可正常提交处置落库
    submitted = client.post(
        f"/api/workbench/v1/dashboard/items/{item['item_ref']}/transition",
        json={
            "request_key": "external-l1-l2-overdue-0001",
            "input": {
                **follow(remark="跨计划回厂时刻即时翻红处置"),
                "expected_handling_revision": item["handling_revision"],
                "expected_source_state": item["source_state"],
                "expected_risk_code": item["risk"]["code"],
                "expected_source_digest": item["source_digest"],
            },
        },
    )
    assert submitted.status_code == 200, submitted.get_json()
    assert submitted.get_json()["result"] == "committed"
    assert len(case.history(item["item_ref"])) == 1

    # 跨计划发布 v2 后仍按原登记对账且不失步
    case.plan(2)
    case.conn.commit()
    after_plan_item = assert_receipt_reconciled("2026-09-09T12:00:01", expected_overdue=True, expected_awaiting=True)
    assert after_plan_item["handling"]["status"] == "following"

    # 整单回厂后恢复不超期，且四处对账一致（因已有处置记录，看板仍保留该条目）
    case.returned(outsourcing_ref)
    returned_item = assert_receipt_reconciled("2026-09-09T12:00:01", expected_overdue=False, expected_awaiting=False)
    assert returned_item["source"]["receipt"]["confirmedState"] == "returned"
    assert returned_item["source"]["receipt"]["remaining_quantity"] == 0
