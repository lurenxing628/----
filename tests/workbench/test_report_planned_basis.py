"""报表中心、执行复盘与现场实际甘特的计划对比基准：按工序在当前正式计划及以前最新一次计划安排对照报工。

重排沿用实际写入的执行种子行（起止和设备是实际值）不当原计划；批次整批结案退出新版本后，原计划行留在旧版本，
报表仍按它对照，跳转去它最后排入的那份计划的任务。没完工就不在当前正式计划里的工序（转待料、撤排）不对照。
"""

import io

import openpyxl
import pytest

from core.models.duration import HOUR_US
from tests.workbench.execution_ledger_support import LedgerCase, current_database, publish_official_plan
from tests.workbench.point_downstream_support import ACTUAL, app_for, read, read_body

ANALYTICS = "/api/workbench/v1/analytics"
REVIEW = "/api/workbench/v1/reports/official-review"
DAY = {"plan_finish_date_from": "2026-09-09", "plan_finish_date_to": "2026-09-09"}
PLANNED_START, PLANNED_END = "2026-09-09T08:00:00", "2026-09-09T10:00:00"
ACTUAL_START, ACTUAL_END = "2026-09-09T09:00:00", "2026-09-09T11:30:00"
COMPARED = ("operation_ref", "task_ref", "task_plan_ref", "planned_start", "planned_end", "machine_ref",
            "confirmed_finish", "execution_state", "finish_deviation_minutes", "finish_late")


def _client(case):
    case.path = case.conn.execute("PRAGMA database_list").fetchone()[2]
    return app_for(case).test_client()


def _timed_op(case, code, *, batch, unit_us):
    """排正时长区间的自制工序显式带正定额工时，不造零工时定额排正时长的假夹具。"""
    return case.conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,setup_us,unit_us) "
        "VALUES (?,?,1,'T1','Turning','internal',0,?)",
        (code, batch, unit_us),
    ).lastrowid


@pytest.fixture(name="ledger_case")
def timed_ledger_case(tmp_path):
    """建 v1 前即设置合法定额工时（10 * 0.2 = 2h 匹配 08:00-10:00 班内排程），不事后篡改 BatchOperations。"""
    conn = current_database(tmp_path / "report-planned-basis.sqlite")
    conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T1','Turning')")
    conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M1','Lathe')")
    conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T1')")
    conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O1','Operator')")
    conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M1')")
    conn.execute("INSERT INTO Parts(part_no,part_name) VALUES ('P1','Part')")
    conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B1','P1',10)")
    case = LedgerCase(conn)
    case.op_id = _timed_op(case, "OP1", batch="B1", unit_us=HOUR_US // 5)
    case.plan(1, [case.op_id], start=PLANNED_START, end=PLANNED_END)
    yield case
    conn.close()


def _complete_on_m2(case, task_ref, start=ACTUAL_START, end=ACTUAL_END):
    """v1 计划在 M1 上 08:00–10:00；现场在 M2 上报完整批 10 件，默认 09:00–11:30，晚完成 90 分钟。"""
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','Mill')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M2')")
    case.conn.commit()
    case.command("create", task_ref, case.values(10, actual_start=start, actual_end=end,
                                                 actual_machine_ref=case.ref("machine", "M2")))


def _rerun_with_execution_seed(case, start=ACTUAL_START, end=ACTUAL_END, others=()):
    """完工后重排：v2 里这道工序是锁定执行种子行，起止和设备是现场实际；``others`` 是 v2 另外排的活跃计划行。"""
    _complete_on_m2(case, case.task(1, case.op_id), start, end)
    extra = list(others)
    if not extra:
        case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B_ACTIVE','P1',5)")
        active = _timed_op(case, "OP_ACTIVE", batch="B_ACTIVE", unit_us=HOUR_US // 5)
        extra.append({
            "op_id": active, "machine_id": "M2", "operator_id": "O1",
            "start_time": "2026-09-10T08:00:00", "end_time": "2026-09-10T09:00:00",
        })
    publish_official_plan(case.conn, 2, [{"op_id": case.op_id, "machine_id": "M2", "operator_id": "O1",
                                          "start_time": start, "end_time": end,
                                          "basis_kind": "execution_seed"}, *extra])
    case.conn.commit()
    return case.task(2, case.op_id), case.plan_ref(2)


def _operation(rows, operation_ref):
    (row,) = [row for row in rows if row["operation_ref"] == operation_ref]
    return {key: row[key] for key in COMPARED}


def _listing_and_detail(client, operation_ref, **scope):
    """整窗列表和同一快照下点开的单工序详情（详情续用列表的数据版本）。"""
    listing = read(client, ANALYTICS, **scope)
    detail = read(client, ANALYTICS + "/operations/" + operation_ref, **scope,
                  snapshot_ref=listing["meta"]["snapshot_ref"])
    return listing["data"], detail["data"]["detail"]["operation"]


def test_execution_seed_keeps_the_v1_planned_basis_and_jumps_to_the_v2_task(ledger_case):
    case = ledger_case
    task_ref, plan_ref = _rerun_with_execution_seed(case)
    operation_ref = case.conn.execute(
        "SELECT operation_ref FROM Schedule WHERE version = 2 AND op_id = ?", (case.op_id,)
    ).fetchone()[0]
    client = _client(case)
    expected = {"operation_ref": operation_ref, "task_ref": task_ref, "task_plan_ref": plan_ref,
                "planned_start": PLANNED_START, "planned_end": PLANNED_END, "machine_ref": case.ref("machine", "M1"),
                "confirmed_finish": ACTUAL_END, "execution_state": "complete",
                "finish_deviation_minutes": 90.0, "finish_late": True}
    # 报表中心与执行复盘读同一个分析入口；整份计划、计划完工日窗口和单工序详情给出同一个基准与跳转身份。
    for scope in ({}, DAY):
        listing, detail = _listing_and_detail(client, operation_ref, **scope)
        assert listing["plan"]["plan_ref"] == plan_ref
        assert _operation(listing["rows"], operation_ref) == expected, scope
        assert _operation([detail], operation_ref) == expected, scope

    # 正式执行复盘 XLSX 的计划列和完工偏差也按 v1 计划行。
    token = read(client, REVIEW)["meta"]["snapshot_ref"]
    response = client.get(REVIEW + "/export", query_string={"snapshot_ref": token, "format": "xlsx"})
    assert response.status_code == 200, response.get_data(as_text=True)
    sheet = openpyxl.load_workbook(io.BytesIO(response.get_data()), read_only=True)["计划和现场实际"]
    header, *values = [list(row) for row in sheet.iter_rows(values_only=True)]
    (row,) = [dict(zip(header, value)) for value in values if dict(zip(header, value))["批次"] == "B1"]
    assert (row["计划开始"], row["计划结束"], row["完工偏差"], row["计划资源"]) == (
        "2026-09-09 08:00:00", "2026-09-09 10:00:00", "晚完成 90 分钟", "Lathe / Operator")
    # 现场实际的开工、整道完工同样写空格分隔的工厂本地时刻。
    assert (row["实际开始"], row["实际结束"]) == ("2026-09-09 09:00:00", "2026-09-09 11:30:00")


def test_closed_out_batch_stays_in_the_report_with_its_last_plan_identity(ledger_case):
    case = ledger_case
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B2','P1',5)")
    other = _timed_op(case, "OP2", batch="B2", unit_us=2 * HOUR_US // 5)
    publish_official_plan(case.conn, 2, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": PLANNED_START, "end_time": PLANNED_END},
        {"op_id": other, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T10:00:00", "end_time": "2026-09-09T12:00:00"},
    ])
    case.conn.commit()
    last_task, last_plan = case.task(2, case.op_id), case.plan_ref(2)
    _complete_on_m2(case, last_task)
    # 批次 B1 整批完工结案，v3 只排 B2：B1 最后排入的是 v2。
    case.plan(3, [other], start="2026-09-10T08:00:00", end="2026-09-10T10:00:00")
    closed_ref, other_ref = (case.conn.execute("SELECT operation_ref FROM Schedule WHERE version = 2 AND op_id = ?",
                                               (op_id,)).fetchone()[0] for op_id in (case.op_id, other))
    client = _client(case)
    expected = {"operation_ref": closed_ref, "task_ref": last_task, "task_plan_ref": last_plan,
                "planned_start": PLANNED_START, "planned_end": PLANNED_END, "machine_ref": case.ref("machine", "M1"),
                "confirmed_finish": ACTUAL_END, "execution_state": "complete",
                "finish_deviation_minutes": 90.0, "finish_late": True}
    listing, detail = _listing_and_detail(client, closed_ref, **DAY)
    assert listing["plan"]["plan_ref"] == case.plan_ref(3)
    # 完工窗口只含 9 月 9 日：B2 在 v3 改到 9 月 10 日完工，不在窗口里。
    assert [row["operation_ref"] for row in listing["rows"]] == [closed_ref]
    assert _operation(listing["rows"], closed_ref) == expected
    assert {item["label"] for item in listing["choices"]["batch"]} == {"B1", "B2"}
    assert _operation([detail], closed_ref) == expected
    # 整份计划里 B2 按 v3 的任务跳转；按已结案批次筛选照样找得到 B1 的工序。
    whole = read(client, ANALYTICS)["data"]["rows"]
    assert {(row["operation_ref"], row["task_ref"], row["task_plan_ref"]) for row in whole} == {
        (closed_ref, last_task, last_plan), (other_ref, case.task(3, other), case.plan_ref(3))}
    by_batch = read(client, ANALYTICS, batch_ref=case.ref("batch", "B1"))["data"]["rows"]
    assert [row["operation_ref"] for row in by_batch] == [closed_ref]


def test_actual_gantt_draws_the_v1_planned_bar_for_an_execution_seed_task(ledger_case):
    case = ledger_case
    task_ref, plan_ref = _rerun_with_execution_seed(case)
    client = _client(case)
    data = read_body(client, ACTUAL, plan_ref=plan_ref)["data"]
    (item,) = [entry for entry in data["items"] if entry["task"]["task_ref"] == task_ref]
    task = item["task"]
    assert (task["task_ref"], task["plan_ref"]) == (task_ref, plan_ref)
    assert (task["start"], task["end"], task["machine_ref"]) == (PLANNED_START, PLANNED_END, case.ref("machine", "M1"))
    assert (item["deviation"]["finish_deviation_minutes"], item["deviation"]["finish_late"]) == (90.0, True)
    # 原计划条早于 v2 自己的计划跨度，时间轴把它也画进来；计划设备和实际设备都在资源目录里。
    assert data["axis_span"]["start"] == PLANNED_START
    assert {case.ref("machine", key) for key in ("M1", "M2")} <= {row["ref"] for row in data["resources"]}
    # 按计划设备 M1 筛选能找到这道工序。
    filtered = read_body(client, ACTUAL, plan_ref=plan_ref, resource_type="machine",
                         resource_ref=case.ref("machine", "M1"))["data"]
    assert [entry["task"]["task_ref"] for entry in filtered["items"]] == [task_ref]


def test_actual_gantt_scopes_and_orders_a_cross_day_execution_seed_by_its_v1_plan(ledger_case):
    """v1 计划 9 日 08:00–10:00 完工，现场 10 日 09:00–11:30 才做完，v2 沿用实际：时间窗、计划完工日和排序都按
    9 日的原计划算，不按 10 日的实际。"""
    case = ledger_case
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B2','P1',5)")
    other = _timed_op(case, "OP2", batch="B2", unit_us=7 * HOUR_US // 5)
    # B2 的工序在 v2 新排：9 日 09:00 开工、10 日 08:00 完工。
    seed_task, plan_ref = _rerun_with_execution_seed(case, "2026-09-10T09:00:00", "2026-09-10T11:30:00", others=[
        {"op_id": other, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T09:00:00", "end_time": "2026-09-10T08:00:00"}])
    other_task = case.task(2, other)
    client = _client(case)

    def items(**scope):
        return read_body(client, ACTUAL, plan_ref=plan_ref, **scope)["data"]["items"]

    def task_refs(**scope):
        return [item["task"]["task_ref"] for item in items(**scope)]

    # 按计划开工排：种子任务的原计划 9 日 08:00 开工，排在 9 日 09:00 开工的 B2 前面；9 日的时间窗也按原计划命中它。
    assert task_refs() == [seed_task, other_task]
    assert task_refs(range_start="2026-09-09T00:00:00", range_end="2026-09-10T00:00:00") == [seed_task, other_task]
    # 计划完工日按原计划的 9 日：筛 9 日命中它，计划条仍是原计划；筛 10 日只剩 B2。
    day9_data = read_body(client, ACTUAL, plan_ref=plan_ref, **DAY)["data"]
    (item,) = day9_data["items"]
    assert (item["task"]["task_ref"], item["task"]["start"], item["task"]["end"]) == (seed_task, PLANNED_START, PLANNED_END)
    assert task_refs(plan_finish_date_from="2026-09-10", plan_finish_date_to="2026-09-10") == [other_task]


def test_dashboard_keeps_v1_planned_basis_for_execution_seed_in_list_detail_and_analysis(ledger_case):
    """晚完工工序重排为 execution_seed 后，值班台整窗、单条详情与执行分析均按 v1 原计划起止报出真实晚完工告警，
    时间轴分析仍反映 v2 真实排程。"""
    from core.models.workbench_dashboard import DashboardAnalysisQuery
    from core.services.workbench.dashboard.service import WorkbenchDashboardService
    from tests.workbench.execution_ledger_support import NOW

    case = ledger_case
    task_ref, _ = _rerun_with_execution_seed(case)
    reader = WorkbenchDashboardService(case.conn)
    with reader.read_snapshot():
        sources = reader.load(NOW)
    data = reader.project(sources)
    (actual_item,) = [
        item for item in data["items"] if item["category"] == "actual" and item["source"]["task_ref"] == task_ref
    ]
    assert actual_item["risk"]["active"] is True
    assert actual_item["risk"]["code"] == "finish_late"
    assert (actual_item["source"]["planned_start"], actual_item["source"]["planned_end"]) == (
        PLANNED_START,
        PLANNED_END,
    )
    assert actual_item["source"]["finish_deviation_minutes"] == 90.0
    assert actual_item["source"]["risk_codes"] == ["finish_late"]

    # 交付证据透传 delivery_source，分类汇总透传双实绩计数。
    from core.services.workbench.dashboard.projection import delivery as project_dashboard_delivery

    delivery_items, delivery_cat = project_dashboard_delivery(sources.facts)
    delivery_by_batch = {item["source"]["evaluation"]["batch_id"]: item for item in delivery_items}
    assert delivery_by_batch["B1"]["source"]["delivery_source"] == delivery_by_batch["B1"]["source"]["evaluation"]["delivery_source"]
    assert delivery_by_batch["B_ACTIVE"]["source"]["delivery_source"] == "planned"
    assert delivery_cat["closed_out_batch_count"] == data["categories"]["delivery"]["closed_out_batch_count"]
    assert delivery_cat["completed_actual_batch_count"] == data["categories"]["delivery"]["completed_actual_batch_count"]

    # 单条详情与整窗一致：重排执行种子按计划基准计算偏差，不回退到实绩起止。
    with reader.read_snapshot():
        captured = reader.load_command_item(actual_item["item_ref"], reader.item_identity(actual_item["item_ref"]), NOW)
    detail = reader.project_command_item(captured)
    assert detail["source_state"] == "current"
    assert detail["risk"]["active"] is True and detail["risk"]["code"] == "finish_late"
    assert (detail["source"]["planned_start"], detail["source"]["planned_end"]) == (PLANNED_START, PLANNED_END)
    assert detail["source"]["finish_deviation_minutes"] == 90.0
    assert detail["source"]["risk_codes"] == ["finish_late"]

    from core.services.workbench.dashboard.analysis_projection import project_dashboard_analysis

    # 分析页签 actual 的 task 起止与原计划一致，timeline 仍保留 v2 真实排程（实绩起止）。
    actual_analysis = project_dashboard_analysis(sources.facts, query=DashboardAnalysisQuery("actual"))
    (actual_task,) = [row for row in actual_analysis["tasks"] if row["task_ref"] == task_ref]
    (actual_exec,) = [row for row in actual_analysis["execution"] if row["source"]["task_ref"] == task_ref]
    assert (actual_task["start"], actual_task["end"], actual_task["machine_ref"]) == (
        PLANNED_START,
        PLANNED_END,
        case.ref("machine", "M1"),
    )
    assert actual_exec["source"]["finish_deviation_minutes"] == 90.0
    assert actual_exec["source"]["risk_codes"] == ["finish_late"]

    timeline_analysis = project_dashboard_analysis(sources.facts, query=DashboardAnalysisQuery("timeline"))
    (timeline_task,) = [row for row in timeline_analysis["tasks"] if row["task_ref"] == task_ref]
    assert (timeline_task["start"], timeline_task["end"], timeline_task["machine_ref"]) == (
        ACTUAL_START,
        ACTUAL_END,
        case.ref("machine", "M2"),
    )


def test_execution_seed_exempt_from_constraints_and_dashboard_downtime_risk(ledger_case):
    """历史 execution_seed 行在计划行约束中豁免（不因班外/停机/撤权报错），且值班台停机重叠仅评估 planned 内部工序。"""
    from datetime import datetime

    from core.models.workbench_dashboard import DashboardAnalysisQuery
    from core.models.workbench_plan_scope import PlanReadScope
    from core.services.workbench.dashboard.service import WorkbenchDashboardService
    from core.services.workbench.plan.queries import WorkbenchPlanQueryService
    from core.shared.local_datetime import datetime_to_us
    from tests.workbench.execution_ledger_support import NOW

    case = ledger_case
    case.conn.execute(
        "INSERT INTO WorkbenchCalendarDefaults(singleton,periods_json) VALUES (1,?)",
        ('[{"start":"08:00","end":"16:00","day_offset":0}]',),
    )
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B_ACTIVE','P1',5)")
    active = _timed_op(case, "OP_ACTIVE", batch="B_ACTIVE", unit_us=HOUR_US // 5)
    case.conn.commit()
    # execution_seed 故意落在 18:00-20:00（班表外）、M2（稍后撤权并加停机）；B_ACTIVE 直接排在 M1 08:00-09:00（完全合规）。
    task_ref, plan_ref = _rerun_with_execution_seed(
        case,
        "2026-09-09T18:00:00",
        "2026-09-09T20:00:00",
        others=[{
            "op_id": active,
            "machine_id": "M1",
            "operator_id": "O1",
            "start_time": "2026-09-10T08:00:00",
            "end_time": "2026-09-10T09:00:00",
        }],
    )
    case.conn.execute("DELETE FROM OperatorMachine WHERE operator_id = 'O1' AND machine_id = 'M2'")
    case.conn.execute(
        "INSERT INTO MachineDowntimes(machine_id,start_time,end_time,start_us,end_us,reason_code,reason_detail,status) "
        "VALUES ('M2','2026-09-09 18:30:00','2026-09-09 19:30:00',?,?,'maintenance','After-the-fact maintenance','active')",
        (datetime_to_us(datetime(2026, 9, 9, 18, 30)), datetime_to_us(datetime(2026, 9, 9, 19, 30))),
    )
    case.conn.commit()

    # 1. 正式计划占用校验：execution_seed 豁免停机与撤权约束。
    plan_svc = WorkbenchPlanQueryService(case.conn)
    with plan_svc.read_snapshot() as context:
        loaded = plan_svc.capacity_projections(context, PlanReadScope(plan_ref))
    cap = loaded.project()
    assert cap["occupancy"]["issues"] == []

    # 2. 值班台压力约束、停机重叠列表、计数与单条详情均豁免 execution_seed。
    reader = WorkbenchDashboardService(case.conn)
    with reader.read_snapshot():
        sources = reader.load(NOW)
    assert sources.facts.pressure["issues"] == []
    assert sources.facts.downtime_overlap_count() == 0
    data = reader.project(sources)
    downtime_items = [item for item in data["items"] if item["category"] == "downtime"]
    assert downtime_items == []
    from core.services.workbench.dashboard.analysis_projection import project_dashboard_analysis

    downtime_analysis = project_dashboard_analysis(sources.facts, query=DashboardAnalysisQuery("downtime"))
    assert downtime_analysis["overlaps"] == []

    # 单条停机项加载遇到 execution_seed 直接跳过（不产生停机告警）。
    from core.services.workbench.dashboard.facts import DashboardFacts

    single = DashboardFacts(case.conn, NOW)
    with reader.read_snapshot():
        single.load_plan_item({"category": "downtime", "task_ref": task_ref})
    assert single.tasks == []


def test_multisegment_execution_seed_expands_actual_segments_without_false_overlap(ledger_case):
    """多段完工实绩（08:00-09:00 M1/O1 + 09:00-11:00 M2/O2）在正式计划占用与值班台压力中按真实分段展开：
    B2(09:30-10:30 M1/O1) 与之 0 重叠，分段涉及的 M2/O2 被纳入日历与占用资源；且两道历史实占一人看两机不报排程冲突。"""
    from core.models.workbench_dashboard import DashboardAnalysisQuery
    from core.models.workbench_plan_scope import PlanReadScope
    from core.services.workbench.dashboard.service import WorkbenchDashboardService
    from core.services.workbench.plan.queries import WorkbenchPlanQueryService
    from tests.workbench.execution_ledger_support import NOW

    case = ledger_case
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','Mill')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')")
    case.conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O2','Operator 2')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2')")
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B2','P1',5)")
    b2_op = _timed_op(case, "OP_B2", batch="B2", unit_us=HOUR_US // 5)
    case.conn.execute(
        "INSERT INTO WorkbenchCalendarDefaults(singleton,periods_json) VALUES (1,?)",
        ('[{"start":"08:00","end":"16:00","day_offset":0}]',),
    )
    case.conn.commit()

    # B1(10 件) 分两段完工：08:00-09:00 M1/O1(5 件)，09:00-11:00 M2/O2(5 件)。
    v1_task = case.task(1, case.op_id)
    case.command(
        "create",
        v1_task,
        case.values(
            5,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T09:00:00",
            effective_processing_hours=1.0,
            actual_machine_ref=case.ref("machine", "M1"),
            actual_operator_ref=case.ref("operator", "O1"),
        ),
    )
    case.command(
        "create",
        v1_task,
        case.values(
            5,
            actual_start="2026-09-09T09:00:00",
            actual_end="2026-09-09T11:00:00",
            effective_processing_hours=2.0,
            actual_machine_ref=case.ref("machine", "M2"),
            actual_operator_ref=case.ref("operator", "O2"),
        ),
    )
    # v2 中 B1 以首段 M1/O1 + 全段包络 08:00-11:00 记为 execution_seed，B2 在 09:30-10:30 占 M1/O1。
    publish_official_plan(
        case.conn,
        2,
        [
            {
                "op_id": case.op_id,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T11:00:00",
                "basis_kind": "execution_seed",
            },
            {
                "op_id": b2_op,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T09:30:00",
                "end_time": "2026-09-09T10:30:00",
            },
        ],
    )
    case.conn.commit()
    plan_ref = case.plan_ref(2)
    refs = {
        (kind, key): case.ref(kind, key)
        for kind, keys in (("machine", ("M1", "M2")), ("operator", ("O1", "O2")))
        for key in keys
    }

    # 1. 正式计划 workspace 与 capacity_projections 均按分段展开，M1/O1 与 B2 0 重叠，M2/O2 被纳入日历与占用。
    plan_svc = WorkbenchPlanQueryService(case.conn)
    with plan_svc.read_snapshot() as context:
        capacity = plan_svc.capacity_projections(context, PlanReadScope(plan_ref))
        workspace = plan_svc.workspace(context, PlanReadScope(plan_ref))
    cap, ws = capacity.project(), workspace.project()

    b1_v2_task = case.task(2, case.op_id)
    b2_v2_task = case.task(2, b2_op)
    for occ in (cap["occupancy"], ws["projections"]["occupancy"]):
        by_ref = {(row["kind"], row["resource_ref"]): row for row in occ["resources"]}
        assert set(by_ref) == {(kind, ref) for (kind, _), ref in refs.items()}
        for key, ref in refs.items():
            row = by_ref[key[0], ref]
            assert row["has_overlap"] is False, (key, row)
            assert row["overlap_hours"] == 0.0, (key, row)
            assert row["available_overlap_hours"] == 0.0, (key, row)
            assert row["conflict_segments"] == [], (key, row)
            assert row["occupied_hours"] == 2.0, (key, row)
        assert by_ref["machine", refs["machine", "M1"]]["task_refs"] == [b1_v2_task, b2_v2_task]
        assert by_ref["machine", refs["machine", "M2"]]["task_refs"] == [b1_v2_task]
        assert by_ref["operator", refs["operator", "O2"]]["task_refs"] == [b1_v2_task]
    cal_refs = {(row["kind"], row["resource_ref"]) for row in cap["calendar"]["resources"]}
    assert cal_refs == {(kind, ref) for (kind, _), ref in refs.items()}
    # 甘特任务条本身仍保留首尾包络 08:00-11:00。
    (b1_task,) = [t for t in ws["tasks"] if t["batch_id"] == "B1"]
    assert (b1_task["start"], b1_task["end"]) == ("2026-09-09T08:00:00", "2026-09-09T11:00:00")

    from core.services.workbench.dashboard.analysis_projection import project_dashboard_analysis

    # 2. 值班台压力分析同样按分段展开，4 个资源均无冲突且占用 2.0h。
    dash = WorkbenchDashboardService(case.conn)
    with dash.read_snapshot():
        sources = dash.load(NOW)
    pressure = project_dashboard_analysis(sources.facts, query=DashboardAnalysisQuery("pressure"))
    by_pressure = {(row["kind"], row["resource_ref"]): row for row in pressure["resources"]}
    assert set(by_pressure) == {(kind, ref) for (kind, _), ref in refs.items()}
    for key, ref in refs.items():
        wm = by_pressure[key[0], ref]["window_metrics"]
        assert wm["conflict"] is False, (key, wm)
        assert wm["overlap_hours"] == 0.0, (key, wm)
        assert wm["occupied_hours"] == 2.0, (key, wm)

    # 3. 历史实占一人看两机（v3 合法无重叠排程且保留全部活跃工序，现场实绩 B4/B3 并行，v4 形成 execution_seed + B2 新排）：
    # 正式计划占用与值班台压力均精确保留累计工时、并集占用且 0 排程冲突。
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M2')")
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B3','P1',5)")
    b3_op = _timed_op(case, "OP_B3", batch="B3", unit_us=2 * HOUR_US // 5)
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B4','P1',10)")
    b4_op = _timed_op(case, "OP_B4", batch="B4", unit_us=HOUR_US // 5)
    case.conn.commit()
    publish_official_plan(
        case.conn,
        3,
        [
            {
                "op_id": b4_op,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T10:00:00",
            },
            {
                "op_id": b3_op,
                "machine_id": "M2",
                "operator_id": "O1",
                "start_time": "2026-09-09T10:00:00",
                "end_time": "2026-09-09T12:00:00",
            },
            {
                "op_id": b2_op,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T12:00:00",
                "end_time": "2026-09-09T12:45:00",
            },
        ],
    )
    case.conn.commit()
    case.command(
        "create",
        case.task(3, b4_op),
        case.values(
            10,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T10:00:00",
            effective_processing_hours=2.0,
            actual_machine_ref=refs["machine", "M1"],
            actual_operator_ref=refs["operator", "O1"],
        ),
    )
    case.command(
        "create",
        case.task(3, b3_op),
        case.values(
            5,
            actual_start="2026-09-09T09:00:00",
            actual_end="2026-09-09T11:00:00",
            effective_processing_hours=2.0,
            actual_machine_ref=refs["machine", "M2"],
            actual_operator_ref=refs["operator", "O1"],
        ),
    )
    publish_official_plan(
        case.conn,
        4,
        [
            {
                "op_id": b4_op,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T10:00:00",
                "basis_kind": "execution_seed",
            },
            {
                "op_id": b3_op,
                "machine_id": "M2",
                "operator_id": "O1",
                "start_time": "2026-09-09T09:00:00",
                "end_time": "2026-09-09T11:00:00",
                "basis_kind": "execution_seed",
            },
            {
                "op_id": b2_op,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T11:00:00",
                "end_time": "2026-09-09T11:45:00",
            },
        ],
    )
    case.conn.commit()
    with plan_svc.read_snapshot() as context:
        loaded = plan_svc.capacity_projections(context, PlanReadScope(case.plan_ref(4)))
    cap4 = loaded.project()
    o1_row = next(
        row for row in cap4["occupancy"]["resources"]
        if row["kind"] == "operator" and row["resource_ref"] == refs["operator", "O1"]
    )
    assert o1_row["arranged_hours"] == pytest.approx(4.75)
    assert o1_row["occupied_hours"] == pytest.approx(3.75)
    assert o1_row["excess_arranged_hours"] == pytest.approx(1.0)
    assert o1_row["has_overlap"] is False
    assert o1_row["overlap_hours"] == 0.0
    assert o1_row["available_overlap_hours"] == 0.0
    assert o1_row["conflict_segments"] == []
    assert o1_row["operation_count"] == 3

    with dash.read_snapshot():
        sources4 = dash.load(NOW)
    pressure4 = project_dashboard_analysis(sources4.facts, query=DashboardAnalysisQuery("pressure"))
    o1_pressure = next(
        row["window_metrics"]
        for row in pressure4["resources"]
        if row["kind"] == "operator" and row["resource_ref"] == refs["operator", "O1"]
    )
    assert o1_pressure["summed_load_hours"] == pytest.approx(4.75)
    assert o1_pressure["occupied_hours"] == pytest.approx(3.75)
    assert o1_pressure["overlap_hours"] == 0.0
    assert o1_pressure["span_overlap_hours"] == 0.0
    assert o1_pressure["overlap_span_hours"] == 0.0
    assert o1_pressure["conflict"] is False


def test_utilization_and_downtime_catalog_reports_use_planned_basis_and_planned_rows(ledger_case):
    """目录报表基准收口：
    1. 利用率报表（metric_source='planned'）按计划基准统计，多段实绩执行种子与后续计划不产生假重叠；
    2. 停机影响报表只统计当前版本 basis_kind='planned' 的计划行，与值班台停机重叠口径一致。"""
    from datetime import date, datetime

    from core.services.common.plan_query import SchedulePlanQueryService
    from core.services.report.report_engine import ReportEngine, downtime_report, utilization_report
    from core.shared.local_datetime import datetime_to_us
    from data.repositories.schedule_plan_query_repo import SchedulePlanQueryRepository

    case = ledger_case
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','Mill')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')")
    case.conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O2','Operator 2')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M2')")
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B2','P1',5)")
    b2_op = _timed_op(case, "OP_B2", batch="B2", unit_us=HOUR_US // 5)
    case.conn.execute(
        "INSERT INTO WorkbenchCalendarDefaults(singleton,periods_json) VALUES (1,?)",
        ('[{"start":"08:00","end":"16:00","day_offset":0}]',),
    )
    case.conn.commit()

    # MAJOR 1: v1 B1 原排 M1/O1 08:00-10:00；实绩两段 08:00-09:00 M1/O1 + 09:00-11:00 M2/O2；
    # v2 含 B1 种子（包络 08:00-11:00 M1/O1）与 B2 计划（10:00-11:00 M1/O1）。
    v1_task = case.task(1, case.op_id)
    case.command(
        "create",
        v1_task,
        case.values(
            5,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T09:00:00",
            effective_processing_hours=1.0,
            actual_machine_ref=case.ref("machine", "M1"),
            actual_operator_ref=case.ref("operator", "O1"),
        ),
    )
    case.command(
        "create",
        v1_task,
        case.values(
            5,
            actual_start="2026-09-09T09:00:00",
            actual_end="2026-09-09T11:00:00",
            effective_processing_hours=2.0,
            actual_machine_ref=case.ref("machine", "M2"),
            actual_operator_ref=case.ref("operator", "O2"),
        ),
    )
    publish_official_plan(
        case.conn,
        2,
        [
            {
                "op_id": case.op_id,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T11:00:00",
                "basis_kind": "execution_seed",
            },
            {
                "op_id": b2_op,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T10:00:00",
                "end_time": "2026-09-09T11:00:00",
            },
        ],
    )
    case.conn.commit()
    engine = ReportEngine(case.conn)
    plan_repo = SchedulePlanQueryRepository(case.conn)
    res2 = SchedulePlanQueryService(plan_repo).resolve_existing_plan(plan_repo.get_history_row(2))
    util = utilization_report(engine.utilization_facts(res2, date(2026, 9, 9), date(2026, 9, 9)))
    assert util["metric_source"] == "planned"
    assert [row["machine_id"] for row in util["machines"]] == ["M1"]
    assert [row["operator_id"] for row in util["operators"]] == ["O1"]
    assert util["machines"][0]["hours"] == 3.0
    assert util["machines"][0]["overlap_hours"] == 0.0
    assert util["operators"][0]["hours"] == 3.0
    assert util["operators"][0]["overlap_hours"] == 0.0

    # MAJOR 2: 独立不与既有实绩重叠的真实链路——B3 原排 M1(13:00-15:00)、实际在 M2 完工、v3 保留种子在 M2 并补登 M2 停机 -> 停机报表 0 次 0 小时计划重叠。
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B3','P1',10)")
    b3_op = _timed_op(case, "OP_B3", batch="B3", unit_us=HOUR_US // 5)
    case.conn.commit()
    publish_official_plan(
        case.conn,
        3,
        [
            {
                "op_id": b2_op,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T10:00:00",
                "end_time": "2026-09-09T11:00:00",
            },
            {
                "op_id": b3_op,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T13:00:00",
                "end_time": "2026-09-09T15:00:00",
            },
        ],
    )
    case.conn.commit()
    case.command(
        "create",
        case.task(3, b3_op),
        case.values(
            10,
            actual_start="2026-09-09T13:00:00",
            actual_end="2026-09-09T15:00:00",
            effective_processing_hours=2.0,
            actual_machine_ref=case.ref("machine", "M2"),
            actual_operator_ref=case.ref("operator", "O1"),
        ),
    )
    publish_official_plan(
        case.conn,
        4,
        [
            {
                "op_id": b2_op,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T10:00:00",
                "end_time": "2026-09-09T11:00:00",
            },
            {
                "op_id": b3_op,
                "machine_id": "M2",
                "operator_id": "O1",
                "start_time": "2026-09-09T13:00:00",
                "end_time": "2026-09-09T15:00:00",
                "basis_kind": "execution_seed",
            },
        ],
    )
    case.conn.execute(
        "INSERT INTO MachineDowntimes(machine_id,start_time,end_time,start_us,end_us,reason_code,reason_detail,status) "
        "VALUES ('M2','2026-09-09 13:30:00','2026-09-09 14:30:00',?,?,'maintenance','Post-hoc M2 stop','active')",
        (datetime_to_us(datetime(2026, 9, 9, 13, 30)), datetime_to_us(datetime(2026, 9, 9, 14, 30))),
    )
    case.conn.commit()
    res4 = SchedulePlanQueryService(plan_repo).resolve_existing_plan(plan_repo.get_history_row(4))
    dt_rep = downtime_report(engine.downtime_facts(res4, date(2026, 9, 9), date(2026, 9, 9)))
    assert dt_rep["machines"] == [
        {
            "machine_id": "M2",
            "machine_name": "Mill",
            "downtime_hours": 1.0,
            "downtime_count": 1,
            "schedule_overlap_hours": 0.0,
            "schedule_overlap_count": 0,
        }
    ]


def test_unprovable_execution_seed_reports_unavailable_and_zero_duration_seed_occupies_zero(ledger_case, monkeypatch):
    """OD-5 + MINOR 8：种子报工超限或缺失时诚实报告 unavailable（不静默回退到物理包络）；合法零时长点工序完工种子占 0 小时。"""
    from core.models.workbench_dashboard import DashboardAnalysisQuery
    from core.models.workbench_plan_scope import PlanReadScope
    from core.services.workbench.dashboard.service import WorkbenchDashboardService
    from core.services.workbench.plan.queries import WorkbenchPlanQueryService
    from tests.workbench.execution_ledger_support import NOW

    case = ledger_case
    case.conn.execute(
        "INSERT INTO WorkbenchCalendarDefaults(singleton,periods_json) VALUES (1,?)",
        ('[{"start":"08:00","end":"16:00","day_offset":0}]',),
    )
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B_PT','P1',10)")
    pt_op = case.conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,setup_us,unit_us) "
        "VALUES ('OP_PT','B_PT',1,'T1','Turning','internal',0,0)"
    ).lastrowid
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B2','P1',5)")
    b2_op = _timed_op(case, "OP_B2", batch="B2", unit_us=HOUR_US // 5)
    case.conn.commit()
    publish_official_plan(
        case.conn,
        2,
        [
            {
                "op_id": pt_op,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T08:00:00",
            },
            {
                "op_id": b2_op,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T09:00:00",
                "end_time": "2026-09-09T10:00:00",
            },
        ],
    )
    case.conn.commit()

    # 1. 合法零时长点工序完工报工（setup=0, unit=0, actual_start == actual_end）：种子占 0 小时，不回退到物理包络。
    case.command(
        "create",
        case.task(2, pt_op),
        case.values(
            10,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T08:00:00",
            effective_processing_hours=0.0,
            actual_machine_ref=case.ref("machine", "M1"),
            actual_operator_ref=case.ref("operator", "O1"),
        ),
    )
    publish_official_plan(
        case.conn,
        3,
        [
            {
                "op_id": pt_op,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T08:00:00",
                "basis_kind": "execution_seed",
            },
            {
                "op_id": b2_op,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T09:00:00",
                "end_time": "2026-09-09T10:00:00",
            },
        ],
    )
    case.conn.commit()
    plan_svc = WorkbenchPlanQueryService(case.conn)
    with plan_svc.read_snapshot() as context:
        loaded = plan_svc.capacity_projections(context, PlanReadScope(case.plan_ref(3)))
    cap = loaded.project()
    assert cap["calendar"]["state"] == "available"
    assert cap["occupancy"]["state"] == "available"
    m1_row = next(row for row in cap["occupancy"]["resources"] if row["kind"] == "machine")
    assert m1_row["occupied_hours"] == 1.0
    assert m1_row["operation_count"] == 1

    # 2. 值班台压力与分析概览消费同一份版本冻结段，不依赖活表报工条数上限。
    dash = WorkbenchDashboardService(case.conn)
    with dash.read_snapshot():
        sources = dash.load(NOW)
    from core.services.workbench.dashboard.analysis_projection import project_dashboard_analysis

    assert sources.facts.pressure["calendar_state"] == "available"
    analysis = project_dashboard_analysis(sources.facts, query=DashboardAnalysisQuery("pressure"))
    assert analysis["pressure"]["state"] != "unavailable"


def test_cross_day_seed_default_utilization_window_and_midnight_boundaries(ledger_case):
    """MAJOR 6：
    1. 跨日报工种子（原计划 9/9、实绩 9/10）下，利用率默认窗口覆盖计划基准 9/9；
    2. 计划基准跨度精确处理午夜边界（正区间 00:00:00 归前一日，点事件归自身日）。"""
    from datetime import date

    from data.repositories.schedule_planned_basis_repo import SchedulePlannedBasisRepository

    case = ledger_case
    case.conn.execute(
        "INSERT INTO WorkbenchCalendarDefaults(singleton,periods_json) VALUES (1,?)",
        ('[{"start":"08:00","end":"16:00","day_offset":0}]',),
    )
    case.conn.commit()
    # B1 原计划 2026-09-09 08:00-10:00，实绩跨日到 2026-09-10 09:00-11:30；v2 物理跨度全在 2026-09-10。
    _rerun_with_execution_seed(case, "2026-09-10T09:00:00", "2026-09-10T11:30:00")
    client = _client(case)

    # MAJOR 6：利用率不填日期时按计划基准跨度 2026-09-09..2026-09-10，包含 B1 原计划的 M1 占用。
    util = read(client, "/api/workbench/v1/reports/utilization")["data"]
    assert util["scope"]["window_date_from"] == "2026-09-09"
    assert util["scope"]["window_date_to"] == "2026-09-10"
    m1_rows = [row for row in util["rows"] if row["resource_kind"] == "machine" and row["resource_label"] == "Lathe"]
    assert len(m1_rows) == 1 and m1_rows[0]["hours"] == 2.0

    # 午夜边界：正区间 2026-09-09 22:00 - 2026-09-10 00:00 归属 2026-09-09；点事件 2026-09-10 00:00 归属 2026-09-10。
    repo = SchedulePlannedBasisRepository(case.conn)
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B_MID','P1',2)")
    mid_op = _timed_op(case, "OP_MID", batch="B_MID", unit_us=HOUR_US)
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B_PT0','P1',1)")
    pt_op = case.conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,setup_us,unit_us) "
        "VALUES ('OP_PT0','B_PT0',1,'T1','Turning','internal',0,0)"
    ).lastrowid
    case.conn.commit()
    publish_official_plan(
        case.conn,
        3,
        [{"op_id": mid_op, "machine_id": "M1", "operator_id": "O1",
          "start_time": "2026-09-09T22:00:00", "end_time": "2026-09-10T00:00:00"}],
    )
    case.conn.commit()
    assert repo.get_date_span(3) == (date(2026, 9, 9), date(2026, 9, 9))

    publish_official_plan(
        case.conn,
        4,
        [
            {"op_id": mid_op, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T22:00:00", "end_time": "2026-09-10T00:00:00"},
            {"op_id": pt_op, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-10T00:00:00", "end_time": "2026-09-10T00:00:00"},
        ],
    )
    case.conn.commit()
    assert repo.get_date_span(4) == (date(2026, 9, 9), date(2026, 9, 10))


def test_plan_occupancy_conflict_segments_carry_exact_participating_task_refs(ledger_case):
    """契约 C：conflict_segments[*]['task_refs'] 仅包含真实参与该冲突时段的 48 位 task_ref，保序去重且不含无关包络工序。"""
    from core.models.workbench_plan_scope import PlanReadScope
    from core.services.workbench.plan.queries import WorkbenchPlanQueryService

    case = ledger_case
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','Mill')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')")
    case.conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O2','Operator 2')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2')")
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B2','P1',5)")
    b2_op = _timed_op(case, "OP_B2", batch="B2", unit_us=HOUR_US // 5)
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B3','P1',5)")
    b3_op = _timed_op(case, "OP_B3", batch="B3", unit_us=HOUR_US // 5)
    case.conn.execute(
        "INSERT INTO WorkbenchCalendarDefaults(singleton,periods_json) VALUES (1,?)",
        ('[{"start":"08:00","end":"16:00","day_offset":0}]',),
    )
    case.conn.commit()
    # B1 多段实绩：08:00-09:00 M1/O1 + 11:00-12:00 M2/O2（物理包络 08:00-12:00 M1/O1）。
    v1_task = case.task(1, case.op_id)
    case.command(
        "create",
        v1_task,
        case.values(
            5,
            actual_start="2026-09-09T08:00:00",
            actual_end="2026-09-09T09:00:00",
            effective_processing_hours=1.0,
            actual_machine_ref=case.ref("machine", "M1"),
            actual_operator_ref=case.ref("operator", "O1"),
        ),
    )
    case.command(
        "create",
        v1_task,
        case.values(
            5,
            actual_start="2026-09-09T11:00:00",
            actual_end="2026-09-09T12:00:00",
            effective_processing_hours=1.0,
            actual_machine_ref=case.ref("machine", "M2"),
            actual_operator_ref=case.ref("operator", "O2"),
        ),
    )
    # v2：B1 种子（包络 08:00-12:00）+ B2(09:30-10:30 M1/O1) + B3(10:00-11:00 M1/O1)。
    # 冲突段 10:00-10:30 仅由 B2 与 B3 造成，绝不含物理包络覆盖 10:00-10:30 的 B1！
    publish_official_plan(
        case.conn,
        2,
        [
            {
                "op_id": case.op_id,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T12:00:00",
                "basis_kind": "execution_seed",
            },
            {
                "op_id": b2_op,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T09:30:00",
                "end_time": "2026-09-09T10:30:00",
            },
            {
                "op_id": b3_op,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T10:00:00",
                "end_time": "2026-09-09T11:00:00",
            },
        ],
    )
    case.conn.commit()
    plan_svc = WorkbenchPlanQueryService(case.conn)
    with plan_svc.read_snapshot() as context:
        loaded = plan_svc.capacity_projections(context, PlanReadScope(case.plan_ref(2)))
    cap = loaded.project()
    m1 = next(
        row for row in cap["occupancy"]["resources"]
        if row["kind"] == "machine" and row["resource_ref"] == case.ref("machine", "M1")
    )
    assert m1["conflict_segments"] == [
        {
            "start": "2026-09-09T10:00:00",
            "end": "2026-09-09T10:30:00",
            "concurrent_operations": 2,
            "task_refs": [case.task(2, b2_op), case.task(2, b3_op)],
        }
    ]


def test_downtime_catalog_default_window_respects_midnight_half_open_and_point_end(ledger_case):
    """停机影响报表默认窗口遵循半开/点事件语义：
    1. 计划止于 2026-09-10T00:00:00 且无点事件（end_includes_point=0）时，默认止日为 2026-09-09，绝不纳入 9/10 窗外停机；
    2. 在 2026-09-10T00:00:00 存在点事件（end_includes_point=1）或跨过午夜至 00:00:01 时，默认止日包含 2026-09-10。"""
    from datetime import datetime

    from core.shared.local_datetime import datetime_to_us

    case = ledger_case
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B_MID','P1',2)")
    mid_op = _timed_op(case, "OP_MID", batch="B_MID", unit_us=HOUR_US)
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B_PT0','P1',1)")
    pt_op = case.conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,setup_us,unit_us) "
        "VALUES ('OP_PT0','B_PT0',1,'T1','Turning','internal',0,0)"
    ).lastrowid
    case.conn.execute(
        "INSERT INTO MachineDowntimes(machine_id,start_time,end_time,start_us,end_us,reason_code,reason_detail,status) "
        "VALUES ('M1','2026-09-10 08:00:00','2026-09-10 10:00:00',?,?,'maintenance','Next-day maintenance','active')",
        (datetime_to_us(datetime(2026, 9, 10, 8, 0)), datetime_to_us(datetime(2026, 9, 10, 10, 0))),
    )
    case.conn.commit()
    client = _client(case)

    # 1. 半开午夜结束（end_includes_point=0）：默认窗口 2026-09-09..2026-09-09，不纳入 9/10 停机。
    publish_official_plan(
        case.conn,
        2,
        [{"op_id": mid_op, "machine_id": "M1", "operator_id": "O1",
          "start_time": "2026-09-09T22:00:00", "end_time": "2026-09-10T00:00:00"}],
    )
    case.conn.commit()
    assert tuple(case.conn.execute(
        "SELECT plan_end_time, end_includes_point FROM ScheduleHistory WHERE version = 2"
    ).fetchone()) == ("2026-09-10T00:00:00", 0)
    half_open = read(client, "/api/workbench/v1/reports/downtime")["data"]
    assert (half_open["scope"]["window_date_from"], half_open["scope"]["window_date_to"]) == (
        "2026-09-09",
        "2026-09-09",
    )
    assert half_open["rows"] == []

    # 2a. 午夜存在零时长点事件（end_includes_point=1）：默认止日包含 2026-09-10，纳入 9/10 停机。
    publish_official_plan(
        case.conn,
        3,
        [
            {"op_id": mid_op, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-09T22:00:00", "end_time": "2026-09-10T00:00:00"},
            {"op_id": pt_op, "machine_id": "M1", "operator_id": "O1",
             "start_time": "2026-09-10T00:00:00", "end_time": "2026-09-10T00:00:00"},
        ],
    )
    case.conn.commit()
    assert tuple(case.conn.execute(
        "SELECT plan_end_time, end_includes_point FROM ScheduleHistory WHERE version = 3"
    ).fetchone()) == ("2026-09-10T00:00:00", 1)
    point_end = read(client, "/api/workbench/v1/reports/downtime")["data"]
    assert (point_end["scope"]["window_date_from"], point_end["scope"]["window_date_to"]) == (
        "2026-09-09",
        "2026-09-10",
    )
    assert len(point_end["rows"]) == 1
    assert point_end["rows"][0]["resource_label"] == "Lathe"
    assert point_end["rows"][0]["downtime_hours"] == 2.0
    assert point_end["rows"][0]["downtime_count"] == 1

    # 2b. 正时长任务跨过午夜至 00:00:01（end_includes_point=0）：默认止日同样包含 2026-09-10。
    publish_official_plan(
        case.conn,
        4,
        [{"op_id": mid_op, "machine_id": "M1", "operator_id": "O1",
          "start_time": "2026-09-09T22:00:00", "end_time": "2026-09-10T00:00:01"}],
    )
    case.conn.commit()
    assert tuple(case.conn.execute(
        "SELECT plan_end_time, end_includes_point FROM ScheduleHistory WHERE version = 4"
    ).fetchone()) == ("2026-09-10T00:00:01", 0)
    past_midnight = read(client, "/api/workbench/v1/reports/downtime")["data"]
    assert (past_midnight["scope"]["window_date_from"], past_midnight["scope"]["window_date_to"]) == (
        "2026-09-09",
        "2026-09-10",
    )
    assert len(past_midnight["rows"]) == 1
    assert past_midnight["rows"][0]["resource_label"] == "Lathe"
    assert past_midnight["rows"][0]["downtime_hours"] == 2.0
    assert past_midnight["rows"][0]["downtime_count"] == 1


def test_schedule_row_columns_exposes_basis_unit_us_and_basis_quantity_from_planned_basis(ledger_case):
    """契约 1：schedule_row_columns 显式投影计划基准冻结单件工时与目标数量；
    execution_seed 与原计划定额不同时，计划读取取自身行，计划基准读取取 v1 计划基准行冻结值。"""
    from data.repositories.schedule_plan_query_repo import SchedulePlanQueryRepository
    from data.repositories.schedule_planned_basis_repo import SchedulePlannedBasisRepository

    case = ledger_case
    # v1 计划基准冻结：unit_us=0.2h, quantity=10。重排 v2 前改大工序单件工时与批次数量。
    _complete_on_m2(case, case.task(1, case.op_id))
    case.conn.execute("UPDATE BatchOperations SET unit_us = ? WHERE id = ?", (HOUR_US // 2, case.op_id))
    case.conn.execute("UPDATE Batches SET quantity = 12 WHERE batch_id = 'B1'")
    case.conn.commit()
    publish_official_plan(
        case.conn,
        2,
        [{
            "op_id": case.op_id,
            "machine_id": "M2",
            "operator_id": "O1",
            "start_time": ACTUAL_START,
            "end_time": ACTUAL_END,
            "basis_kind": "execution_seed",
        }],
    )
    case.conn.commit()
    v2_task_ref = case.task(2, case.op_id)

    [self_row] = SchedulePlanQueryRepository(case.conn).list_schedule_rows(version=2)
    assert self_row["task_ref"] == v2_task_ref
    assert (self_row["unit_us"], self_row["quantity"]) == (HOUR_US // 2, 12)
    assert (self_row["basis_unit_us"], self_row["basis_quantity"]) == (HOUR_US // 2, 12)

    [basis_row] = SchedulePlannedBasisRepository(case.conn).list_rows(
        2, window=None, finish_bounds_us=None, batch_ids=(), task_ref=v2_task_ref
    )
    assert (basis_row["unit_us"], basis_row["quantity"]) == (HOUR_US // 2, 12)
    assert (basis_row["basis_unit_us"], basis_row["basis_quantity"]) == (HOUR_US // 5, 10)
