"""值班台与现场报工的两条读取原语隔离：回看已发布的正式版本只读它自有的归档（排程行、版本批次头、待料工序），
批次删除、同号重建或登记撤出都不改变回看；待排池、现场待报队列、报工模板与报工提交只认当前在用底盘，值班台的现场
催报、报工与停机评估及人员机台资格告警也只评估当前正式计划的在用任务。"""

import csv
import re
from io import BytesIO, StringIO

import pytest
from flask import g
from openpyxl import load_workbook

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_dashboard import DashboardAnalysisQuery
from core.services.workbench.dashboard.analysis import read_dashboard_analysis
from core.services.workbench.dashboard.service import WorkbenchDashboardService
from core.services.workbench.execution.field_report_files_codec import decode_reports, encode_reports
from core.services.workbench.execution.field_workspace import FieldWorkspaceService
from core.services.workbench.execution.field_workspace_scope import normalize_scope
from core.shared.local_datetime import datetime_to_us
from data.repositories.workbench_execution_repo import in_use_schedule_row_sql
from data.repositories.workbench_report_facts_repo import WorkbenchReportFactsRepository
from tests.workbench.batch_support import delete_batch, withdraw_batch
from tests.workbench.dashboard_support import DashboardCase, follow
from tests.workbench.execution_ledger_support import (
    NOW,
    LedgerCase,
    current_database,
    publish_official_plan,
)
from tests.workbench.field_workspace_support import BASE, FieldAPI, success
from tests.workbench.point_downstream_support import ACTUAL, FIELD, app_for, read_body

# V1 发布时两批的零件名与交期；之后同号重建的 B1 换成另一套，回看 V1 仍是这里的值。
V1_HEADS = {"B1": ("一号件", "2026-09-20"), "B2": ("二号件", "2026-09-21")}


@pytest.fixture(name="archive_case")
def archive_case(tmp_path):
    path = tmp_path / "version-archive-field.sqlite"
    conn = current_database(path)
    conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T1','Turning')")
    conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M1','Lathe')")
    conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T1')")
    conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O1','Operator')")
    conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M1')")
    conn.execute("INSERT INTO Parts(part_no,part_name) VALUES ('P1','Part')")
    for batch_id, (part_name, due_date) in V1_HEADS.items():
        conn.execute("INSERT INTO Batches(batch_id,part_no,part_name,quantity,due_date) VALUES (?,'P1',?,10,?)",
                     (batch_id, part_name, due_date))
    case = LedgerCase(conn)
    ops = {"B1": case.op("OP-B1", batch="B1"), "B2": case.op("OP-B2", batch="B2")}
    # B1 未开工，B2 正常在制；两批一起发布 V1。
    publish_official_plan(conn, 1, [
        {"op_id": ops["B1"], "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T10:00:00"},
        {"op_id": ops["B2"], "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T10:00:00", "end_time": "2026-09-09T12:00:00"},
    ])
    conn.commit()
    case.path, case.ops = path, ops
    case.v1_tasks = {batch_id: case.task(1, op_id) for batch_id, op_id in ops.items()}
    case.v1_refs = {batch_id: case.ref("batch", batch_id) for batch_id in V1_HEADS}
    yield case
    conn.close()


def _withdraw_b1(case):
    withdraw_batch(case.conn, "B1")


def _delete_b1(case):
    """未开工的 B1 先从当前正式版撤出，再连同工序一起删除：它的批次与工序身份失效，V1 的排程行与版本批次头仍在。"""
    _withdraw_b1(case)
    delete_batch(case.conn, "B1")


def _publish_v2_with_b2(case):
    """发布只排 B2 的 V2（B2 那道工序挪到次日），B1 不在 V2 里。"""
    publish_official_plan(case.conn, 2, [
        {"op_id": case.ops["B2"], "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-10T08:00:00", "end_time": "2026-09-10T10:00:00"},
    ])


def _dashboard(case):
    reader = WorkbenchDashboardService(case.conn)
    with reader.read_snapshot():
        sources = reader.load(NOW)
    return sources, reader.project(sources)


def _delivery_heads(items):
    return {row["batch_id"]: (row["batch_ref"], row["part_label"], row["due_date"]) for row in items}


def _field_task_refs(api):
    reading = api.read(size=100)
    template = api.client.post(BASE + "/files/template",
                               json={**reading["data"]["scope"], "snapshot_ref": reading["meta"]["snapshot_ref"]})
    assert template.status_code == 200, template.get_data(as_text=True)
    listed = [row["task_ref"] for row in reading["data"]["tasks"]]
    assert reading["data"]["summary"]["tasks"] == len(listed)
    return listed, [row["values"]["task_ref"] for row in decode_reports(template.data, parsed_times={})]


def _create(case, task_ref):
    return case.command("create", task_ref, case.values(1))


def _report_scope_tasks(case, version):
    """正式计划 ``version`` 的现场分析整个范围的对照工序（每道一行），按跳转身份列出。"""
    repo = WorkbenchReportFactsRepository(case.conn)
    rows = repo.plan_rows(version, repo.closed_out_batch_ids(version), finish_bounds_us=None, batch_id=None, limit=10)
    return sorted(row["task_ref"] for row in rows)


def _report_detail_tasks(case, version, batch_id):
    """正式计划 ``version`` 的现场分析里 ``batch_id`` 那道工序的单道工序详情，按跳转身份列出。"""
    operation_ref = case.conn.execute(
        "SELECT operation_ref FROM Schedule WHERE task_ref = ?", (case.v1_tasks[batch_id],)).fetchone()[0]
    rows = WorkbenchReportFactsRepository(case.conn).operation_plan_rows(
        version, operation_ref, finish_bounds_us=None, batch_id=None)
    return [row["task_ref"] for row in rows]


def test_dashboard_reviews_v1_from_its_own_archive_after_b1_is_deleted_and_recreated(archive_case):
    case = archive_case
    _delete_b1(case)
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,part_name,quantity,due_date) "
                      "VALUES ('B1','P1','新一号件',10,'2026-12-31')")
    case.op("OP-B1-NEW", batch="B1")
    case.conn.commit()
    new_b1_ref = case.ref("batch", "B1")
    assert new_b1_ref != case.v1_refs["B1"]

    sources, data = _dashboard(case)
    v1_heads = {batch_id: (case.v1_refs[batch_id], *head) for batch_id, head in V1_HEADS.items()}
    # 交付按 V1 的批次头：B1 仍是发布时的身份、零件名与交期，不串到同号新建的 B1。
    assert _delivery_heads(sources.facts.delivery_items) == v1_heads
    assert sources.facts.has_plan_batch_ref(case.v1_refs["B1"]) and not sources.facts.has_plan_batch_ref(new_b1_ref)
    assert data["plan"]["plan_ref"] == case.plan_ref(1)
    # 待排池按当前在用底盘：同号新建的 B1 是另一个身份，没有排进 V1，就是待排批次。
    assert [row["ref"] for row in sources.facts.pending_batches()] == [new_b1_ref]

    timeline, *_ = read_dashboard_analysis(case.conn, query=DashboardAnalysisQuery("timeline", size=100), as_of=NOW)
    assert {(task["task_ref"], task["batch_ref"]) for task in timeline["tasks"]} == {
        (case.v1_tasks[batch_id], case.v1_refs[batch_id]) for batch_id in V1_HEADS}
    located, *_ = read_dashboard_analysis(
        case.conn, query=DashboardAnalysisQuery("timeline", locate_batch_ref=case.v1_refs["B1"]), as_of=NOW)
    assert located["located_batch"] is True
    delivery, *_ = read_dashboard_analysis(case.conn, query=DashboardAnalysisQuery("delivery", size=100), as_of=NOW)
    assert _delivery_heads(delivery["deliveries"]) == v1_heads


def test_field_reads_and_reports_keep_only_in_use_tasks_after_b1_is_deleted(archive_case):
    case = archive_case
    _delete_b1(case)
    case.conn.commit()
    api = FieldAPI(case)

    # 现场待报队列与分次报工模板只含身份仍有效的 B2 任务；删掉的 B1 不再出现，也不报 500。
    assert _field_task_refs(api) == ([case.v1_tasks["B2"]], [case.v1_tasks["B2"]])
    with pytest.raises(WorkbenchCommandRejected) as rejected:
        _create(case, case.v1_tasks["B1"])
    assert (rejected.value.code, rejected.value.status) == ("entity_not_found", 404)
    assert _create(case, case.v1_tasks["B2"])["result"] == "committed"


def test_withdrawn_batch_leaves_the_in_use_chassis_but_stays_in_the_v1_archive(archive_case):
    case = archive_case
    _withdraw_b1(case)
    case.conn.commit()
    api = FieldAPI(case)

    # 现场只认当前在用底盘：撤出的 B1 不进待报队列与模板，报工提交被拒；B2 照常登记。
    assert _field_task_refs(api) == ([case.v1_tasks["B2"]], [case.v1_tasks["B2"]])
    with pytest.raises(WorkbenchCommandRejected) as rejected:
        _create(case, case.v1_tasks["B1"])
    assert (rejected.value.code, rejected.value.status) == ("plan_not_writable", 409)
    assert _create(case, case.v1_tasks["B2"])["result"] == "committed"
    assert success(api.client.post(BASE + "/tasks", json={"size": 100}))["data"]["summary"]["reports"] == 1
    # 现场分析范围同样扣掉登记撤出的行：没有整批完工的 B1 也没有结案退出，整个范围与单道工序详情都没有它。
    assert _report_scope_tasks(case, 1) == [case.v1_tasks["B2"]]
    assert _report_detail_tasks(case, 1, "B1") == []

    # 值班台回看 V1 仍按它自己的归档评估 B1 的交付；待排池按在用底盘把撤出的 B1 放回待排。
    sources, _ = _dashboard(case)
    assert _delivery_heads(sources.facts.delivery_items) == {
        batch_id: (case.v1_refs[batch_id], *head) for batch_id, head in V1_HEADS.items()}
    assert [row["ref"] for row in sources.facts.pending_batches()] == [case.v1_refs["B1"]]


def test_batch_closed_out_of_v1_enters_the_v2_report_scope_once_through_closeout(archive_case):
    case = archive_case
    # B1 在 V1 按台账整批完工，V2 只排 B2：B1 整批结案退出，不在 V2 的在用底盘里，只经结案退出一支进入 V2 的现场分析
    # 范围，跳转身份是它最后排入的 V1 任务；B2 是 V2 里的在用任务。
    assert case.command("create", case.v1_tasks["B1"], case.values(10))["result"] == "committed"
    _publish_v2_with_b2(case)
    case.conn.commit()
    v2_b2 = case.task(2, case.ops["B2"])

    repo = WorkbenchReportFactsRepository(case.conn)
    assert repo.closed_out_batch_ids(2) == {"B1"} and repo.closed_out_batch_ids(2, batch_id="B1") == {"B1"}
    assert repo.closed_out_batch_ids(2, batch_id="B2") == frozenset()
    assert _report_scope_tasks(case, 2) == sorted([case.v1_tasks["B1"], v2_b2])
    assert _report_detail_tasks(case, 2, "B1") == [case.v1_tasks["B1"]]


def _field_export(case, plan_ref, *, template):
    reader = FieldWorkspaceService(case.conn)
    with reader.read_snapshot() as ws_scope:
        read = reader.prepare_read(ws_scope, normalize_scope({"plan_ref": plan_ref}))
        cohort = reader.export_cohort(ws_scope, read, template=template, row_limit=5000)
    return [task["task_ref"] for task in cohort["tasks"]]


def test_reviewing_v1_reads_its_own_archive_after_b1_is_withdrawn_and_v2_published(archive_case):
    case = archive_case
    _withdraw_b1(case)
    _publish_v2_with_b2(case)
    # 活表批次与零件改名后，回看 V1 仍按 V1 批次头冻结的零件名。
    case.conn.execute("UPDATE Batches SET part_name = '改名件' WHERE batch_id IN ('B1', 'B2')")
    case.conn.execute("UPDATE Parts SET part_name = '改名零件' WHERE part_no = 'P1'")
    case.conn.commit()
    api, v1 = FieldAPI(case), case.plan_ref(1)
    v1_tasks = [case.v1_tasks["B1"], case.v1_tasks["B2"]]

    # 当前正式计划 V2 只有在用的 B2。
    assert [row["task_ref"] for row in api.read(size=100)["data"]["tasks"]] == [case.task(2, case.ops["B2"])]
    # 显式选 V1：汇总、分页含撤出的 B1，零件名、来源与目标量按 V1 自己的排程行与批次头。
    reading = api.read(plan_ref=v1, size=100)["data"]
    assert reading["summary"]["tasks"] == 2
    assert [(row["task_ref"], row["part_name"], row["source"]) for row in reading["tasks"]] == [
        (case.v1_tasks[batch_id], V1_HEADS[batch_id][0], "internal") for batch_id in ("B1", "B2")]
    assert [row["execution"]["target_quantity"] for row in reading["tasks"]] == [10, 10]
    # 搜索、定位按同一份归档；B1 的详情回看 V1 原任务，不能在它上面新增报工。
    searched = api.read(plan_ref=v1, query=V1_HEADS["B1"][0])["data"]
    assert [row["task_ref"] for row in searched["tasks"]] == [case.v1_tasks["B1"]]
    located = api.read(plan_ref=v1, size=1, task_ref=case.v1_tasks["B2"])["data"]
    assert located["page"]["number"] == 2 and [row["task_ref"] for row in located["tasks"]] == [case.v1_tasks["B2"]]
    detail = api.read("/tasks/" + case.v1_tasks["B1"], plan_ref=v1)["data"]["task"]
    assert (detail["part_name"], detail["source"]) == (V1_HEADS["B1"][0], "internal")
    assert (detail["execution"]["current_task_ref"], detail["execution"]["comparison_task_ref"]) == (
        None, case.v1_tasks["B1"])
    assert detail["execution"]["write_context"]["capabilities"] == {"create": False}
    # 普通报工导出与页面同一份归档；分次报工模板只给在用任务。
    assert _field_export(case, v1, template=False) == v1_tasks
    assert _field_export(case, v1, template=True) == [case.v1_tasks["B2"]]


def _measures(execution):
    """一道工序执行情况里随它所对的工作变化的几项：目标数量、依据与缺口。"""
    return execution["target_quantity"], execution["target_basis"], [gap["code"] for gap in execution["data_gaps"]]


_LIVE_WORK_TABLES = re.compile(r"\b(?:BatchOperations|Batches)\b")


def _live_work_reads(statements):
    """``statements`` 里读活表批次工序或批次的语句。"""
    return [sql for sql in statements if _LIVE_WORK_TABLES.search(sql)]


def test_deleted_b1_keeps_the_target_its_v1_row_froze_in_v1_field_and_actual_gantt(archive_case):
    case = archive_case
    _delete_b1(case)
    case.conn.commit()
    api, client, v1 = FieldAPI(case), app_for(case).test_client(), case.plan_ref(1)
    b1, b2 = case.v1_tasks["B1"], case.v1_tasks["B2"]
    # B1 按 V1 排程行冻结的整批 10 件作目标，不因活表批次已删变成目标未知；工序身份按活表失效，仍标已删除。
    frozen = {b1: (10, "batch", ["operation_retired"]), b2: (10, "batch", [])}

    # V1 仍是当前正式计划：现场按活表只列在用的 B2；实际甘特看任一正式版本都按那一版的排程行，三条装载路径同口径。
    assert [row["task_ref"] for row in api.read(size=100)["data"]["tasks"]] == [b2]
    listed = read_body(client, ACTUAL, plan_ref=v1)
    on_m1 = read_body(client, ACTUAL, plan_ref=v1, resource_type="machine", resource_ref=case.ref("machine", "M1"))
    for workspace in (listed, on_m1):
        assert {item["task"]["task_ref"]: _measures(item["execution"]) for item in workspace["data"]["items"]} == frozen
    exported = client.post(ACTUAL + "/export", json={"plan_ref": v1, "format": "csv",
                                                     "snapshot_ref": listed["meta"]["snapshot_ref"]})
    assert exported.status_code == 200, exported.get_json()
    assert {row["任务编号"]: row["目标数量"] for row in csv.DictReader(StringIO(exported.data.decode("utf-8-sig")))} == {
        b1: "10", b2: "10"}

    # 发布 V2 后回看 V1：分页、详情与普通报工导出同样按 V1 排程行冻结的工作。
    _publish_v2_with_b2(case)
    case.conn.commit()
    statements = api.app.ak_statements
    start = len(statements)
    reading = api.read(plan_ref=v1, size=100)
    assert {row["task_ref"]: _measures(row["execution"]) for row in reading["data"]["tasks"]} == frozen
    exported = api.client.post(BASE + "/files/export",
                               json={**reading["data"]["scope"], "snapshot_ref": reading["meta"]["snapshot_ref"]})
    assert exported.status_code == 200, exported.get_data(as_text=True)
    book = load_workbook(BytesIO(exported.data))
    assert [row[:3] for row in book["工序汇总"].iter_rows(min_row=2, values_only=True)] == [
        ("B1", "1 Turning", 10), ("B2", "1 Turning", 10)]
    book.close()
    # 分页与普通报工导出的工作量都取 V1 排程行冻结的列，工序只读身份是否有效：不连批次工序与活表批次。
    assert _live_work_reads(statements[start:]) == []
    start = len(statements)
    detail = api.read("/tasks/" + b1, plan_ref=v1)["data"]["task"]["execution"]
    assert _measures(detail) == frozen[b1] and detail["write_context"]["capabilities"] == {"create": False}
    # 详情的写票与能否写入按活表工序判断，照常读活表工序与批次。
    assert _live_work_reads(statements[start:]) != []


def _actual_items(workspace):
    return {item["item_ref"]: item for item in workspace["items"] if item["category"] == "actual"}


@pytest.mark.parametrize("retire", [_withdraw_b1, _delete_b1], ids=["withdrawn", "deleted"])
def test_dashboard_stops_assessing_b1_once_it_leaves_the_in_use_chassis(archive_case, retire):
    case = archive_case
    # 设备 M1 在 B1、B2 两道工序的计划时段里都有一段停机。
    case.conn.execute(
        "INSERT INTO MachineDowntimes(machine_id,start_time,end_time,start_us,end_us,reason_code,reason_detail) "
        "VALUES ('M1','2026-09-09 09:00:00','2026-09-09 11:00:00',?,?,'maintenance','保养')",
        (datetime_to_us(NOW.replace(day=9, hour=9)), datetime_to_us(NOW.replace(day=9, hour=11))))
    case.conn.commit()
    dash = DashboardCase(case.path, case.conn, case.ops["B1"])
    with dash.app.app_context():
        workspace, _ = dash.read()
        actual = _actual_items(workspace)
        by_task = {item["source"]["task_ref"]: item for item in actual.values()}
        assert {task: item["risk"]["code"] for task, item in by_task.items()} == {
            case.v1_tasks["B1"]: "feedback_pending", case.v1_tasks["B2"]: "feedback_pending"}
        # B1 退出在用底盘前已有人跟进它的待报提醒。
        dash.command(by_task[case.v1_tasks["B1"]], follow())
        b1_item_ref = by_task[case.v1_tasks["B1"]]["item_ref"]
        retire(case)
        case.conn.commit()

        workspace, _ = dash.read()
        actual = _actual_items(workspace)
        current = {item["source"]["task_ref"] for item in actual.values() if item["source_state"] == "current"}
        assert current == {case.v1_tasks["B2"]}
        # 已退出的 B1 不再报待反馈，原有跟进转为当前未评估；单条读取同一结论。
        assert actual[b1_item_ref]["source_state"] == "not_currently_evaluated"
        assert actual[b1_item_ref]["handling"]["status"] == "following"
        reader = WorkbenchDashboardService(case.conn)
        with reader.read_snapshot():
            single = reader.read_command_item(b1_item_ref, NOW)
        assert single["source_state"] == "not_currently_evaluated"
    # 报工条数（未缓存报工观察时的概览补数同口径）与停机影响只计在用的 B2；时间线照常展示 V1 归档的两道任务。
    for section in ("overview", "actual", "downtime", "timeline"):
        data, *_ = read_dashboard_analysis(case.conn, query=DashboardAnalysisQuery(section, size=100), as_of=NOW)
        totals = data["pagination"]["totals"]
        assert (totals["execution"], totals["overlaps"], totals["tasks"]) == (1, 1, 2), section
    downtime, *_ = read_dashboard_analysis(case.conn, query=DashboardAnalysisQuery("downtime", size=100), as_of=NOW)
    assert [row["task_ref"] for row in downtime["overlaps"]] == [case.v1_tasks["B2"]]


def _authorization_issue(case):
    data, *_ = read_dashboard_analysis(case.conn, query=DashboardAnalysisQuery("pressure", size=100), as_of=NOW)
    return next(row for row in data["issues"] if row["code"] == "assignment_not_authorized")


def test_pressure_authorization_issue_counts_only_in_use_operations(archive_case):
    case = archive_case
    # B1、B2 共用设备 M1 与人员 O1；解除 O1 的 M1 操作授权后，两道工序都没有现行资格。
    case.conn.execute("DELETE FROM OperatorMachine WHERE operator_id = 'O1' AND machine_id = 'M1'")
    case.conn.commit()
    assert _authorization_issue(case)["operation_count"] == 2
    # 撤出 B1 后它的归档行照常占用资源，现行资格告警只计在用的 B2。
    _withdraw_b1(case)
    case.conn.commit()
    assert _authorization_issue(case)["operation_count"] == 1


def test_archived_page_ticket_vouches_only_for_the_archive_page_and_serves_detail_export_and_template(archive_case):
    """页面票只证明页面所见：回看 V1 的页面票只绑它归档读到的六键，改了活表批次资料，同一张票照常续读列表、详情、
    普通导出与分次模板；同样的改动让当前正式计划 V2 的页面票过期。"""
    case = archive_case
    _publish_v2_with_b2(case)
    case.conn.commit()
    api, v1 = FieldAPI(case), case.plan_ref(1)
    archived = api.read(plan_ref=v1, size=100)
    current = api.read(size=100)
    token = archived["meta"]["snapshot_ref"]
    # 批次备注只在活表批次上，回看 V1 的页面不读它；改它推进批次来源修订。
    case.conn.execute("UPDATE Batches SET remark = '预检后改的备注' WHERE batch_id = 'B2'")
    case.conn.commit()

    relisted = api.read(plan_ref=v1, size=100, snapshot_ref=token)
    assert relisted["meta"]["snapshot_ref"] == token and relisted["data"]["tasks"] == archived["data"]["tasks"]
    detail = api.client.post(BASE + "/tasks/" + case.v1_tasks["B2"], json={"plan_ref": v1, "snapshot_ref": token})
    assert detail.status_code == 200, detail.get_json()
    assert detail.get_json()["meta"]["snapshot_ref"] == token
    for mode in ("export", "template"):
        response = api.client.post(BASE + "/files/" + mode, json={**archived["data"]["scope"], "snapshot_ref": token})
        assert response.status_code == 200, (mode, response.get_data(as_text=True))
        assert response.headers["X-Workbench-Snapshot-Ref"] == token
    stale = api.client.post(BASE + "/tasks", json={**current["data"]["scope"], "size": 100,
                                                    "snapshot_ref": current["meta"]["snapshot_ref"]})
    assert (stale.status_code, stale.get_json()["error"]["code"]) == (409, "snapshot_stale")


_PLAN_TASK_ROWS = "s.retention_reason\n    FROM Schedule s\n    JOIN ScheduleHistory h ON h.version=s.version"


def _archived_task_row_reads(statements):
    """按计划编号读某一版发布时任务行的语句（``archived_task_rows``）：和在用任务行是同一条查询，只是不带在用底盘条件。"""
    in_use = in_use_schedule_row_sql("s")
    return [sql for sql in statements if _PLAN_TASK_ROWS in sql and in_use not in sql]


@pytest.mark.parametrize("max_operations", [None, 1], ids=["one-chunk", "chunked"])
def test_readers_holding_the_viewed_versions_task_rows_read_no_archived_task_rows(archive_case, monkeypatch,
                                                                                   max_operations):
    """现场列表、详情、普通导出、报工文件导入与实际甘特两条装载路径读出的都是所看那一版的任务行：台账直接拿它们的
    任务编号作对照任务，不再按计划编号回查版本归档任务；超过单次装载上限分块读时同样不查。报表与值班台的行不保证是
    对照版的任务，仍按计划编号回查（对照组）。"""
    from core.services.execution import ledger_reader

    case = archive_case
    _publish_v2_with_b2(case)
    case.conn.commit()
    v1, v2 = case.plan_ref(1), case.plan_ref(2)
    b1, b2, v2_b2 = case.v1_tasks["B1"], case.v1_tasks["B2"], case.task(2, case.ops["B2"])
    _create(case, v2_b2)
    if max_operations is not None:
        monkeypatch.setattr(ledger_reader, "MAX_OPERATIONS", max_operations)
    app, statements = app_for(case), []

    @app.before_request
    def trace():
        g.db.set_trace_callback(statements.append)

    client = app.test_client()
    archived = read_body(client, FIELD + "/tasks", plan_ref=v1, size=100)
    current = read_body(client, FIELD + "/tasks", size=100)
    # 对照任务就是这一页的行；B1 不在 V2，回看 V1 时它没有当前任务。
    assert {row["task_ref"]: (row["execution"]["comparison_task_ref"], row["execution"]["current_task_ref"])
            for row in archived["data"]["tasks"]} == {b1: (b1, None), b2: (b2, v2_b2)}
    assert [(row["task_ref"], row["execution"]["comparison_task_ref"]) for row in current["data"]["tasks"]] == [
        (v2_b2, v2_b2)]
    for plan_ref, task_ref in ((v1, b1), (v1, b2), (v2, v2_b2)):
        execution = read_body(client, FIELD + "/tasks/" + task_ref, plan_ref=plan_ref)["data"]["task"]["execution"]
        assert execution["comparison_task_ref"] == task_ref
    for reading in (archived, current):
        exported = client.post(FIELD + "/files/export",
                               json={**reading["data"]["scope"], "snapshot_ref": reading["meta"]["snapshot_ref"]})
        assert exported.status_code == 200, exported.get_data(as_text=True)
    template = client.post(FIELD + "/files/template",
                           json={**current["data"]["scope"], "snapshot_ref": current["meta"]["snapshot_ref"]})
    [row] = [item["values"] for item in decode_reports(template.data, parsed_times={})]
    filled = dict(row, report_no="", completed_quantity=1, actual_start="2026-09-10 08:00:00",
                  actual_end="2026-09-10 09:00:00", effective_processing_hours=1.0,
                  planned_machine_label=None, planned_operator_label=None)
    preview = client.post(FIELD + "/files/preview", content_type="multipart/form-data",
                          data={"file": (BytesIO(encode_reports([filled], summaries=(), metadata=())), "f.xlsx")})
    assert preview.status_code == 200 and preview.get_json()["data"]["can_confirm"] is True, preview.get_json()
    machine = case.ref("machine", "M1")
    for body in ({"plan_ref": v1}, {"plan_ref": v1, "resource_type": "machine", "resource_ref": machine}):
        items = read_body(client, ACTUAL, **body)["data"]["items"]
        assert {item["task"]["task_ref"]: item["execution"]["comparison_task_ref"] for item in items} == {b1: b1, b2: b2}
    assert _archived_task_row_reads(statements) == []

    # 对照组：按计划编号对照的装载（报表、值班台）照常回查版本归档任务，说明上面的查法认得出这条查询。
    traced = []
    case.conn.set_trace_callback(traced.append)
    try:
        with case.ledger.read_snapshot() as scope:
            case.ledger.load(scope, list(dict.fromkeys(row["operation_ref"] for row in archived["data"]["tasks"])),
                             comparison_plan_ref=v1, include_history=False)
    finally:
        case.conn.set_trace_callback(None)
    assert _archived_task_row_reads(traced) != []


def test_field_follow_latest_omitting_plan_ref_tracks_new_official_version(archive_case):
    """省略 plan_ref 的跟随最新读取在发布 V2 后自动落到 V2，并支持按永久 operation_ref 跨版定位；显式传 V1 则固定看历史版。"""
    case = archive_case
    api = FieldAPI(case)
    v1 = case.plan_ref(1)
    op_b2 = case.conn.execute(
        "SELECT operation_ref FROM Schedule WHERE task_ref = ?", (case.v1_tasks["B2"],)).fetchone()[0]

    initial = api.read(query="B2", operation_ref=op_b2)
    assert initial["data"]["plan"]["plan_ref"] == v1
    assert initial["data"]["plan"]["is_current_official"] is True
    assert [row["task_ref"] for row in initial["data"]["tasks"]] == [case.v1_tasks["B2"]]

    _publish_v2_with_b2(case)
    case.conn.commit()
    v2, v2_b2 = case.plan_ref(2), case.task(2, case.ops["B2"])

    followed = api.read(query="B2", operation_ref=op_b2)
    assert followed["data"]["plan"]["plan_ref"] == v2
    assert followed["data"]["plan"]["is_current_official"] is True
    assert [row["task_ref"] for row in followed["data"]["tasks"]] == [v2_b2]

    pinned = api.read(plan_ref=v1, query="B2")
    assert pinned["data"]["plan"]["plan_ref"] == v1
    assert pinned["data"]["plan"]["is_current_official"] is False
    assert [row["task_ref"] for row in pinned["data"]["tasks"]] == [case.v1_tasks["B2"]]


def test_v1_current_ticket_stales_after_v2_publish_while_reissued_v1_archive_ticket_serves_detail(archive_case):
    """V1 为当前正式版时签发的页面票绑在 EXECUTION_SOURCE_KEYS 上；发布 V2 后该旧票读 V1 详情返 409 snapshot_stale，
    按 plan_ref=V1 重新读取取得归档读票后读详情返 200。"""
    case = archive_case
    api = FieldAPI(case)
    v1, v1_b2 = case.plan_ref(1), case.v1_tasks["B2"]

    initial = api.read(size=100)
    assert initial["data"]["plan"]["plan_ref"] == v1
    assert initial["data"]["plan"]["is_current_official"] is True
    v1_live_token = initial["meta"]["snapshot_ref"]

    _publish_v2_with_b2(case)
    case.conn.commit()

    stale_detail = api.client.post(BASE + "/tasks/" + v1_b2, json={"plan_ref": v1, "snapshot_ref": v1_live_token})
    assert (stale_detail.status_code, stale_detail.get_json()["error"]["code"]) == (409, "snapshot_stale")

    reissued = api.read(plan_ref=v1, check_task_ref=v1_b2, size=100)
    assert reissued["data"]["plan"]["plan_ref"] == v1
    assert reissued["data"]["plan"]["is_current_official"] is False
    assert reissued["data"]["checked_task"] == {"task_ref": v1_b2, "in_scope": True}
    archived_token = reissued["meta"]["snapshot_ref"]
    assert archived_token != v1_live_token

    detail = api.client.post(BASE + "/tasks/" + v1_b2, json={"plan_ref": v1, "snapshot_ref": archived_token})
    assert detail.status_code == 200, detail.get_json()
    assert detail.get_json()["meta"]["snapshot_ref"] == archived_token
    assert detail.get_json()["data"]["task"]["task_ref"] == v1_b2
