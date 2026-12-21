"""从当前正式计划撤出一批：只在最新正式版登记一条永久撤出记录，版本归档与活表都不动；登记后这批的读票、排产检查与受理票、
撤出前算出的候选一起过期，现场不再给它登记报工。撤出门对外协、报工、不在计划的拒绝先后见
``test_batch_plan_membership.py`` 的参数化用例，这里锁定登记本身、重复撤出、换版后不在计划与输入准入。"""

import getpass
from contextlib import nullcontext
from datetime import date, datetime

import pytest

from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.batch.facts import BLOCKER_MESSAGES
from core.services.workbench.execution.field_report_files_codec import decode_reports
from core.services.workbench.run.preflight import PreflightService
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests._support.sqlite_snapshot import table_rows
from tests.workbench.batch_support import BASE, assert_error, batch_database, detail, post, ref_for, withdraw_batch
from tests.workbench.execution_ledger_support import ledger_case as _ledger_case  # noqa: F401
from tests.workbench.field_workspace_support import BASE as FIELD_BASE
from tests.workbench.field_workspace_support import FieldAPI
from tests.workbench.plan_catalog_support import insert_schedule_row
from tests.workbench.run_candidate_adoption_support import INTENT
from tests.workbench.run_candidate_adoption_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_candidate_adoption_support import service as adoption_service
from tests.workbench.run_jobs_support import service as run_service

_batch_fixture = batch_database
WITHDRAW = {"declared_operator": "调度员", "reason": "客户改期"}
_ARCHIVE_TABLES = ("ScheduleHistory", "Schedule", "ScheduleVersionBatches", "ScheduleDeferredOperations",
                   "ScheduleFrozenSegments", "ScheduleVersionRelations", "ScheduleCriticalChain",
                   "Batches", "BatchOperations")


def _archive(conn):
    """撤出不该动的版本归档与活表：只读这几张表的全部行。"""
    return {table: table_rows(conn, table) for table in _ARCHIVE_TABLES}


def _withdrawals(conn):
    return [tuple(row) for row in conn.execute(
        "SELECT version,batch_ref,batch_id,withdrawn_at,local_operator,declared_operator,reason,request_key "
        "FROM ScheduleBatchWithdrawals ORDER BY rowid")]


def test_withdraw_registers_once_on_the_latest_version_and_rejects_a_repeat(batch_client):
    """B1 在当前正式版 v7：撤出写一条登记（本机操作者、声明经办人、原因与命令请求键）和同事务回执，版本归档与活表不动；
    旧读票过期，详情改为“已撤出”、可以删除；拿撤出前的写票再撤一次被“已经撤出”拦下。"""
    client, conn = batch_client, batch_client.batch_conn
    ref = ref_for(client, key="B1")
    before = detail(client, ref)
    assert before["data"]["write_context"]["capabilities"]["batch.withdraw"] is True
    stored = _archive(conn)
    response = post(client, "withdraw", WITHDRAW, key="withdraw-request-00001", ref=ref, context=before["data"]["write_context"])
    assert response.status_code == 200, response.get_json()
    outcome = response.get_json()
    assert outcome["result"] == "committed"
    withdrawn_at = outcome["data"]["withdrawn_at"]
    assert outcome["data"] == {"entity_ref": ref, "business_code": "B1", "version": 7, "withdrawn_at": withdrawn_at}
    assert _withdrawals(conn) == [(7, ref, "B1", withdrawn_at, getpass.getuser(), "调度员", "客户改期", "withdraw-request-00001")]
    assert conn.execute("SELECT action FROM WorkbenchCommandReceipts WHERE request_key='withdraw-request-00001'").fetchone()[0] \
        == "batch.withdraw"
    assert _archive(conn) == stored

    stale = client.get(BASE + "/" + ref, query_string={"snapshot_ref": before["meta"]["snapshot_ref"]})
    assert_error(stale, "snapshot_stale", 409)
    entity = detail(client, ref)["data"]
    assert entity["plan_membership"] == {"state": "withdrawn", "version": 7}
    assert entity["write_context"]["capabilities"]["batch.delete"] is True
    assert {"action": "batch.withdraw", "message": BLOCKER_MESSAGES["withdrawn"]} in entity["write_context"]["blocked_reasons"]
    repeat = post(client, "withdraw", WITHDRAW, key="withdraw-request-00002", ref=ref, context=before["data"]["write_context"])
    assert assert_error(repeat, "constraint_conflict", 409)["error"]["message"] == BLOCKER_MESSAGES["withdrawn"]
    assert len(_withdrawals(conn)) == 1


def test_a_newer_version_without_the_batch_leaves_nothing_to_withdraw(batch_client):
    """拿到撤出写票后又发布了不含 B1 的新正式版：B1 已不在当前计划，撤出被“不需要撤出”拦下，不写登记。"""
    client, conn = batch_client, batch_client.batch_conn
    ref = ref_for(client, key="B1")
    context = detail(client, ref)["data"]["write_context"]
    free_op = conn.execute("SELECT id FROM BatchOperations WHERE batch_id='FREE-001'").fetchone()[0]
    conn.execute("UPDATE BatchOperations SET setup_us = 0 WHERE id = ?", (free_op,))
    insert_schedule_row(conn, 8, free_op, "2026-09-10T08:00:00", "2026-09-10T09:00:00")
    conn.commit()
    response = post(client, "withdraw", WITHDRAW, key="withdraw-not-in-plan-01", ref=ref, context=context)
    assert assert_error(response, "constraint_conflict", 409)["error"]["message"] == BLOCKER_MESSAGES["not_in_plan"]
    assert _withdrawals(conn) == []


@pytest.mark.parametrize("payload, status, path", [
    ({"declared_operator": "调度员"}, 400, None),
    ({**WITHDRAW, "version": 7}, 400, None),
    ({**WITHDRAW, "declared_operator": "  "}, 422, "declared_operator"),
    ({**WITHDRAW, "reason": ""}, 422, "reason"),
    ({**WITHDRAW, "declared_operator": "长" * 201}, 422, "declared_operator"),
])
def test_withdraw_input_needs_a_declared_operator_and_a_reason(batch_client, payload, status, path):
    """输入只收经办人与撤出原因两项：缺项或多项按形状不对拒绝；留空、超长按字段指明。"""
    client, conn = batch_client, batch_client.batch_conn
    error = assert_error(post(client, "withdraw", payload, key="withdraw-input-000001", ref=ref_for(client, key="B1")),
                         "invalid_input", status)["error"]
    assert [item["path"] for item in error["fields"]] == ([path] if path else [])
    assert _withdrawals(conn) == []


def _candidate(case, key, *batches, **settings):
    accepted = case.accept(key="withdraw-run-request-" + key, settings=case.settings(*batches, **settings))
    run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert run["state"] == "complete", run
    return run["candidates"][0]["candidate_ref"]


def _adopt(case, key, ref):
    adopter = adoption_service(case.conn)
    checked = adopter.preview(ref)
    assert checked["validation"]["can_adopt"], checked
    outcome = adopter.adopt(ref, checked["write_context"]["write_token"], "withdraw-adopt-request-" + key, INTENT)
    assert outcome["result"] == "committed", outcome
    return outcome["data"]["official_plan"]


def test_withdrawing_the_last_batch_expires_tickets_and_candidates_then_reselecting_runs_again(candidate_case):
    """v1 只排了 B1。撤出前已拿到的排产受理票与已算出的候选，在撤出后受理与采用都按数据已更新拦下；空选排产检查只报
    “没有能排产的工序”，不会发 0 行正式版；重新勾选 B1 照常排产并采用，B1 回到当前计划。"""
    case = candidate_case
    v1 = _adopt(case, "v1", _candidate(case, "v1", "B1"))
    settings = case.settings("B1", start_date="2026-09-11")
    earlier = _candidate(case, "earlier", "B1", start_date="2026-09-11")
    earlier_token = adoption_service(case.conn).preview(earlier)["write_context"]["write_token"]
    intent_ref, run_token = case.intent(settings)

    withdraw_batch(case.conn, "B1")
    with pytest.raises(WorkbenchCommandRejected) as run_stale:
        run_service(case.conn).accept(intent_ref, run_token, "withdraw-stale-run-000001")
    assert run_stale.value.code == "snapshot_stale"
    with pytest.raises(WorkbenchCommandRejected) as preview_stale:
        adoption_service(case.conn).preview(earlier)
    with pytest.raises(WorkbenchCommandRejected) as adopt_stale:
        adoption_service(case.conn).adopt(earlier, earlier_token, "withdraw-stale-adopt-0001", INTENT)
    assert preview_stale.value.code == adopt_stale.value.code == "snapshot_stale"
    empty = PreflightService(case.conn).evaluate_input(
        dict(settings, batch_refs=[]),
        material_day=date.today().isoformat(),
        evaluated_at=datetime(2026, 9, 10, 12),
    )
    assert [item["code"] for item in empty.blockers] == ["no_eligible_tasks"]

    v2 = _adopt(case, "reselect", _candidate(case, "reselect", "B1", start_date="2026-09-11"))
    assert v2["version"] == v1["version"] + 1
    assert {row[0] for row in case.conn.execute("SELECT batch_id FROM ScheduleVersionBatches WHERE version=?",
                                                (v2["version"],))} == {"B1"}


def test_after_withdrawal_the_field_has_no_task_and_an_old_report_gets_the_withdrawn_message(ledger_case):
    """撤出唯一一批 B1 后：现场待报队列与报工模板都没有任务；拿 v1 的旧任务报工被拒，说明还没排产或已从当前计划撤出。"""
    case = ledger_case
    task = case.task(1, case.op_id)
    withdraw_batch(case.conn, "B1")
    api = FieldAPI(case)
    reading = api.read(size=100)
    assert reading["data"]["tasks"] == []
    template = api.client.post(FIELD_BASE + "/files/template",
                               json={**reading["data"]["scope"], "snapshot_ref": reading["meta"]["snapshot_ref"]})
    assert template.status_code == 200, template.get_data(as_text=True)
    assert decode_reports(template.data, parsed_times={}) == []
    with pytest.raises(WorkbenchCommandRejected) as rejected:
        case.command("create", task, case.values(1))
    assert (rejected.value.code, rejected.value.status, str(rejected.value)) == (
        "plan_not_writable", 409, "这道工序在当前正式计划里没有可登记的安排：还没排产，或所在批次已从当前计划撤出。需要做时请重新排产。")
