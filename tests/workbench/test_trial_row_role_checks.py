"""试调行按当前侧角色核对资源与时间：普通预约（含零工时点）照计划核释放未知，估时失败不连带跳过可开工日与停机，
不占本厂设备时长的安排采用预检不读停机；未证在制只报台账阻断，释放未知按续占尾段或实际所在的设备人员核对，
其他工序只受未完工工序仍持有的设备人员阻断。

用例从真实排产候选起步（先经公开候选采用成为正式计划，或直接从候选建稿），或从发布的正式计划起步，再经公开报工、
撤销或停机登记改现场。
"""

from contextlib import nullcontext
from datetime import datetime, timedelta

import pytest
from flask import Blueprint, Flask, g

from core.models.duration import DAY_US, HOUR_US
from core.models.enums import MACHINE_DOWNTIME_REASON_VALUES
from core.services.workbench.facts.production_capture import ProductionFactsCapture
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.services.workbench.trial.adoption import WorkbenchTrialSaveAndAdoptService
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.run_candidate_adoption_support import service as candidate_adoption
from tests.workbench.trial_adoption_support import (
    INTENT,
    clocked_trial_service,
    create_draft_with_clock,
    reopen_scenario_with_clock,
    save_scenario_with_clock,
    sync_clocks,
)
from tests.workbench.trial_adoption_support import service as trial_adoption
from tests.workbench.trial_support import (
    change_summary,
    connect,
    create,
    draft_view,
    read_draft,
    service,
    written_draft,
    written_scenario,
)
from tests.workbench.trial_support import trial_case as trial_case
from web.routes.workbench.downtimes import register_downtime_routes
from web.routes.workbench.write_context import admit_write_context, issue_write_context
from web.runtime_host import install_wall_clock

_RELEASE_UNKNOWN = "execution_resource_release_unknown"


def _candidate_ref(case, key, *batch_ids):
    """按所选批次真实排产一次，返回首个候选。"""
    accepted = case.accept(key="row-role-run-" + key, settings=case.settings(*batch_ids))
    run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert run["state"] == "complete", run
    return run["candidates"][0]["candidate_ref"]


def _adopted_version(case, key, *batch_ids):
    """真实排产并经公开候选采用成为新一版正式计划，返回版本号。"""
    ref = _candidate_ref(case, key, *batch_ids)
    checked = candidate_adoption(case.conn).preview(ref)
    assert checked["validation"]["can_adopt"], checked["validation"]
    outcome = candidate_adoption(case.conn).adopt(ref, checked["write_context"]["write_token"],
                                                  "row-role-adopt-" + key, INTENT)
    assert outcome["result"] == "committed", outcome
    return outcome["data"]["official_plan"]["version"]


def _scheduled(case, version, op_id):
    return case.conn.execute(
        "SELECT machine_id,operator_id,start_time,end_time FROM Schedule WHERE version=? AND op_id=?", (version, op_id)
    ).fetchone()


def _report(case, version, op_id, quantity, start, end, hours, *, machine="M1", operator="O1"):
    outcome = case.command("create", case.task(version, op_id), case.values(
        quantity, actual_start=start, actual_end=end, effective_processing_hours=hours,
        actual_machine_ref=case.ref("machine", machine), actual_operator_ref=case.ref("operator", operator)))
    assert outcome["result"] == "committed", outcome
    return outcome["data"]["rows"][-1]


def _task(data, batch_id):
    return next(task for task in data["tasks"] if task["batch_id"] == batch_id)


def _codes(data, task):
    return {item["code"] for item in data["validation"]["issues"] if item.get("task_ref") == task["task_ref"]}


def _register_downtime(case, machine, start, end):
    """经公开停机登记（machine.downtime_create）给设备登记一段有效停机。"""
    app = Flask("row-role-downtime")
    install_wall_clock(app, datetime.now)
    blueprint = Blueprint("row_role_downtime", __name__)
    register_downtime_routes(blueprint)
    app.register_blueprint(blueprint)

    @app.before_request
    def bind():
        g.db = case.conn

    client = app.test_client()
    path = "/api/workbench/v1/entities/machine/" + case.ref("machine", machine) + "/downtimes"
    listed = client.get(path)
    assert listed.status_code == 200, listed.get_json()
    created = client.post(path + "/create", json={
        "write_token": listed.get_json()["data"]["write_context"]["write_token"],
        "request_key": "row-role-downtime-000001",
        "input": {"start_time": start, "end_time": end, "reason_code": MACHINE_DOWNTIME_REASON_VALUES[0],
                  "reason_detail": "计划检修"},
    })
    assert created.status_code == 200, created.get_json()


def test_planned_point_reservation_keeps_release_unknown_after_its_operation_completes_elsewhere(trial_case):
    """B1 与 B2（真零工时，普通点预约）同排在 M1/O1。B1 部分报工后建稿，B2 的点预约报释放未知；之后 B2 在 M2/O2 报齐。
    B2 的试调安排、人机都没变，仍是普通预约，B1 仍在制：旧稿重读、保存返回与方案重开都照常报释放未知。"""
    case = trial_case
    case.batch("B2")
    point = case.operation("B2", setup_us=0, unit_us=0)
    case.conn.commit()
    v1 = _adopted_version(case, "release-v1", "B1", "B2")
    b1_machine, _b1_operator, b1_start, _b1_end = _scheduled(case, v1, case.op_id)
    point_machine, _point_operator, point_start, point_end = _scheduled(case, v1, point)
    assert b1_machine == point_machine == "M1"
    assert point_start == point_end
    _report(case, v1, case.op_id, 1, b1_start, (datetime.fromisoformat(b1_start) + timedelta(hours=1)).isoformat(), 1)

    draft = create(case, {"base": {"plan_ref": case.plan_ref(v1)}}, key="row-role-release-draft")
    assert _RELEASE_UNKNOWN in _codes(draft, _task(draft, "B2")), draft["validation"]
    _report(case, v1, point, 3, point_start, point_start, 0, machine="M2", operator="O2")

    reread = read_draft(case.conn, draft["draft_ref"])
    saved = written_scenario(service(case.conn), service(case.conn).save(reread["draft_ref"], {"name": "Point release"},
                                    reread["write_context"]["write_token"], "row-role-release-save"))
    for data in (reread, saved):
        task = _task(data, "B2")
        assert (task["start"], task["end"], task["machine_ref"]) == (
            point_start, point_end, case.ref("machine", "M1"))
        assert "execution_anchor" not in task
        assert _RELEASE_UNKNOWN in _codes(data, task), data["validation"]


def test_failed_estimate_still_checks_ready_day_and_downtime_of_the_reservation(trial_case):
    """B2（真零工时，可开工日 9 月 10 日）在 9 月 9 日 09:00–10:00 于 M2 实报完工，随后排产的候选按这次完工固定它，从候选
    建稿。之后报工被撤销，M2 同一小时登记停机：B2 退回普通预约，估时因零工时缺少点依据失败，可开工日与停机照常核对。"""
    case = trial_case
    case.batch("B2", ready_date="2026-09-10")
    point = case.operation("B2", setup_us=0, unit_us=0, machine_id="M2", operator_id="O2")
    case.conn.commit()
    v1 = _adopted_version(case, "ready-v1", "B1", "B2")
    done = _report(case, v1, point, 3, "2026-09-09T09:00:00", "2026-09-09T10:00:00", 1, machine="M2", operator="O2")
    ref = _candidate_ref(case, "ready-candidate", "B1", "B2")

    draft = create(case, {"base": {"candidate_ref": ref}}, key="row-role-ready-draft")
    task = _task(draft, "B2")
    assert (task["start"], task["end"], task["execution_anchor"]["basis"]) == (
        "2026-09-09T09:00:00", "2026-09-09T10:00:00", "completed_actuals")
    voided = case.command("report_void", done["report_ref"], {
        "original_revision_ref": done["revision_ref"], "reason": "撤销零工时工序的完工报工", "declared_operator": "班组长"})
    assert voided["result"] == "committed", voided
    _register_downtime(case, "M2", "2026-09-09T09:00:00", "2026-09-09T10:00:00")

    reread = read_draft(case.conn, draft["draft_ref"])
    saved = written_scenario(service(case.conn), service(case.conn).save(reread["draft_ref"], {"name": "Failed estimate"},
                                    reread["write_context"]["write_token"], "row-role-ready-save"))
    for data in (reread, saved):
        codes = _codes(data, _task(data, "B2"))
        assert {"zero_or_invalid_duration", "before_ready_date", "machine_downtime"} <= codes, data["validation"]
        assert "calendar_duration_conflict" not in codes, data["validation"]


def _point_operation(case):
    """B2 只有一道真零工时工序。"""
    case.batch("B2")
    case.operation("B2", setup_us=0, unit_us=0)


def _external_operation(case):
    """B2 只有一道外协 2 天的纯外协工序。"""
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name,status) VALUES ('S1','外协甲','active')")
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT1','热处理','external')")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT1')")
    case.conn.execute("INSERT INTO Parts(part_no,part_name) VALUES ('P_EXT','外协件')")
    case.conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_us,status) "
                      "VALUES ('P_EXT',1,'EXT1','热处理','external','S1',172800000000,'active')")
    case.batch("B2", part_no="P_EXT")
    case.operation("B2", op_type_id="EXT1", op_type_name="热处理", source="external", setup_us=None, unit_us=None,
                   machine_id=None, operator_id=None, supplier_id="S1", ext_us=2 * DAY_US)


@pytest.mark.parametrize(("only_operation", "positive"), [(_point_operation, False), (_external_operation, True)],
                         ids=["all_points", "all_external"])
def test_trial_adoption_previews_without_a_planned_machine_span_do_not_read_downtime(
    trial_case, monkeypatch, only_operation, positive
):
    """B2 只有一道不占本厂设备时长的工序（真零工时点，或正时长纯外协），经公开候选采用成为正式计划后建两份稿：一份存成
    方案，一份留作编辑稿；M3 另登记一段停机。已存方案采用预检与一步保存并采用预检照常允许，现场捕获没有物化停机表
    （读库或取自准入归档）：点只核班次，外协不占设备，都不读停机。"""
    case = trial_case
    only_operation(case)
    case.conn.commit()
    base = {"base": {"plan_ref": case.plan_ref(_adopted_version(case, "point-v1", "B2"))}}
    kept = create(case, base, key="row-role-point-saved")
    saved = written_scenario(service(case.conn), service(case.conn).save(kept["draft_ref"], {"name": "No machine span"}, kept["write_context"]["write_token"],
                                    "row-role-point-save"))
    task = _task(saved, "B2")
    assert (task["start"] < task["end"]) is positive, task
    editing = create(case, base, key="row-role-point-editing")
    _register_downtime(case, "M3", "2026-09-09T09:00:00", "2026-09-09T10:00:00")
    reads = []
    read_table = ProductionFactsCapture._read_table

    def materialized(capture, name):
        if name == "MachineDowntimes":
            reads.append("capture")
        return read_table(capture, name)

    monkeypatch.setattr(ProductionFactsCapture, "_read_table", materialized)
    conn = connect(case.path)
    try:
        scenario = trial_adoption(conn).preview(saved["scenario_ref"])
        one_step = WorkbenchTrialSaveAndAdoptService(
            conn, integration_enabled=True, context_factory=issue_write_context, context_admitter=admit_write_context,
            clock=datetime.now).preview_save_and_adopt(editing["draft_ref"], expected_revision=editing["revision"])
    finally:
        conn.close()
    for checked in (scenario, one_step):
        assert checked["validation"]["can_adopt"] is True, checked["validation"]
    assert reads == []


def _read_draft_at(conn, draft_ref, *, clock):
    """草稿路由同一读法（``read_draft``），核对墙钟取 ``clock``。"""
    return draft_view(clocked_trial_service(conn, clock=clock), draft_ref)


def _all_codes(data):
    return {item["code"] for item in data["validation"]["issues"]}


@pytest.mark.parametrize("report_first", [True, False], ids=["report_then_draft", "draft_then_report"])
def test_expired_wip_reports_eta_not_duration_across_draft_lifecycle(trial_case, monkeypatch, report_first):
    """B1 正式安排 08:00–11:00（M1/O1，3 件各 1 小时），08:00–09:00 报 1 件、没有登记暂停；09:10 建稿（先报工后建稿，
    或先建稿后报工）。11:15 预计完工（正式安排的完工 11:00）已过：查看草稿、保存、方案重开、按方案重建草稿、方案采用预检
    与一步保存并采用预检都报 wip_eta_expired；B1 是未证在制，不按标准工时与剩余件数重算，不误报 calendar_duration_conflict。"""
    case = trial_case
    publish_official_plan(case.conn, 1, [{"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
                                          "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T11:00:00"}])
    case.conn.commit()
    now = [datetime(2026, 9, 9, 9, 10)]
    clock, _field_api = sync_clocks(case, monkeypatch, now)
    if report_first:
        _report(case, 1, case.op_id, 1, "2026-09-09T08:00:00", "2026-09-09T09:00:00", 1)
    draft = create_draft_with_clock(case.conn, {"base": {"plan_ref": case.plan_ref(1)}}, clock=clock,
                                    key="row-role-expired-draft")
    if not report_first:
        _report(case, 1, case.op_id, 1, "2026-09-09T08:00:00", "2026-09-09T09:00:00", 1)

    now[0] = datetime(2026, 9, 9, 11, 15)
    viewed = _read_draft_at(case.conn, draft["draft_ref"], clock=clock)
    saved = save_scenario_with_clock(case.conn, viewed, clock=clock, name="Expired WIP", key="row-role-expired-save")
    reopened = reopen_scenario_with_clock(case.conn, saved["scenario_ref"], clock=clock)
    rebuilt = create_draft_with_clock(case.conn, {"base": {"scenario_ref": saved["scenario_ref"]}}, clock=clock,
                                      key="row-role-expired-rebuild")
    adoption = trial_adoption(case.conn, clock=clock).preview(saved["scenario_ref"])
    one_step = WorkbenchTrialSaveAndAdoptService(
        case.conn, integration_enabled=True, context_factory=issue_write_context, context_admitter=admit_write_context,
        clock=clock).preview_save_and_adopt(rebuilt["draft_ref"], expected_revision=rebuilt["revision"])
    for data in (viewed, saved, reopened, rebuilt, adoption, one_step):
        codes = _all_codes(data)
        assert "wip_eta_expired" in codes, data["validation"]
        assert "calendar_duration_conflict" not in codes, data["validation"]
    assert adoption["validation"]["can_adopt"] is False and one_step["validation"]["can_adopt"] is False


@pytest.mark.parametrize("b1_holds_tail", [True, False], ids=["b1_continuation", "b1_expired"])
@pytest.mark.parametrize(("b2_machine", "b2_operator", "b1_blocked"), [("M1", "O1", False), ("M2", "O2", True)],
                         ids=["b2_on_planned_resources", "b2_on_actual_resources"])
def test_wip_release_unknown_checks_the_resources_it_actually_runs_on(
    trial_case, monkeypatch, b1_holds_tail, b2_machine, b2_operator, b1_blocked
):
    """07:50 建稿时 B1 正式安排在 M1/O1（09:00–12:00），B2 正式安排 08:00–09:00，两者不重叠；建稿后 B1 改在 M2/O2 开工：
    09:30 起开放报工、10:30 核对时持有效续占尾段，或 09:30–10:30 报 1 件、12:15 核对时已超时。B2 08:00–08:20 报 1 件后
    超时未释放。B1 的释放未知按它的续占尾段或实际所在的 M2/O2 核对，不再误读建稿时的 M1/O1：B2 压在 M1/O1 时草稿、保存
    与方案重开都不报 B1；压在 M2/O2 时都报 B1 的 execution_resource_release_unknown。"""
    case = trial_case
    case.batch("B2")
    b2 = case.operation("B2", setup_us=0, unit_us=HOUR_US // 3, machine_id=b2_machine, operator_id=b2_operator)
    publish_official_plan(case.conn, 1, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T09:00:00", "end_time": "2026-09-09T12:00:00"},
        {"op_id": b2, "machine_id": b2_machine, "operator_id": b2_operator,
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T09:00:00"},
    ])
    case.conn.commit()
    now = [datetime(2026, 9, 9, 7, 50)]
    clock, _field_api = sync_clocks(case, monkeypatch, now)
    draft = create_draft_with_clock(case.conn, {"base": {"plan_ref": case.plan_ref(1)}}, clock=clock,
                                    key="row-role-actual-release-draft")
    b1_task = _task(draft, "B1")
    assert b1_task["machine_ref"] == case.ref("machine", "M1") and "execution_anchor" not in b1_task
    _report(case, 1, b2, 1, "2026-09-09T08:00:00", "2026-09-09T08:20:00", 1 / 3, machine=b2_machine, operator=b2_operator)
    if b1_holds_tail:
        _report(case, 1, case.op_id, 1, "2026-09-09T09:30:00", None, None, machine="M2", operator="O2")
        now[0] = datetime(2026, 9, 9, 10, 30)
    else:
        _report(case, 1, case.op_id, 1, "2026-09-09T09:30:00", "2026-09-09T10:30:00", 1, machine="M2", operator="O2")
        now[0] = datetime(2026, 9, 9, 12, 15)

    viewed = _read_draft_at(case.conn, draft["draft_ref"], clock=clock)
    saved = save_scenario_with_clock(case.conn, viewed, clock=clock, name="Actual release", key="row-role-actual-save")
    reopened = reopen_scenario_with_clock(case.conn, saved["scenario_ref"], clock=clock)
    for data in (viewed, saved, reopened):
        task = _task(data, "B1")
        assert ("wip_eta_expired" in _codes(data, task)) is not b1_holds_tail, data["validation"]
        assert (_RELEASE_UNKNOWN in _codes(data, task)) is b1_blocked, data["validation"]


@pytest.mark.parametrize("b2_in_trial", [True, False], ids=["b2_in_trial", "b2_outside"])
@pytest.mark.parametrize(("b1_machine", "b1_operator", "b1_blocked"), [("M1", "O1", False), ("M2", "O2", True)],
                         ids=["b1_on_left_resources", "b1_on_running_resources"])
def test_unproven_wip_release_unknown_holds_only_the_resources_it_still_runs_on(
    trial_case, monkeypatch, b2_in_trial, b1_machine, b1_operator, b1_blocked
):
    """在用底盘的 B2（在试调里，或只在当前正式计划里的范围外）正式安排在 M1/O1 08:00–12:00：08:00–09:00 在 M1/O1 报 1 件，
    10:00 换到 M2/O2 开工未报完工，预计完工即正式完工 12:00。B1 正式安排在 M1/O1 或 M2/O2 的 13:00–16:00。11:00 先存一份
    方案；12:15 预计完工已过，B2 成了未证在制，释放未知只记它仍在跑的 M2/O2，已闭合换走的 M1/O1 只留历史段：草稿读取、
    保存、从方案另起草稿、方案采用预检与一步保存并采用预检里，B1 在 M1/O1 时不报 execution_resource_release_unknown，在
    M2/O2 时都报；B1 拖到 M1/O1 08:00 仍与 B2 的历史实占段报重叠。11:00 存的方案重开仍是保存时的快照。B2 的设备序列
    在 ETA 前后都是 M1→M2：试调里的 B2 一直计实绩变化、换设备 1。"""
    case = trial_case
    case.batch("B2")
    b2 = case.operation("B2", setup_us=0, unit_us=4 * HOUR_US // 3)
    b1_row = {"op_id": case.op_id, "machine_id": b1_machine, "operator_id": b1_operator,
              "start_time": "2026-09-09T13:00:00", "end_time": "2026-09-09T16:00:00"}
    b2_row = {"op_id": b2, "machine_id": "M1", "operator_id": "O1",
              "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T12:00:00"}
    if b2_in_trial:
        publish_official_plan(case.conn, 1, [b2_row, b1_row])
    else:
        # 范围外：试调从只排了 B1 的上一版发起，当前正式计划还排着 B2。
        publish_official_plan(case.conn, 1, [b1_row])
        publish_official_plan(case.conn, 2, [b2_row, b1_row])
    version = 1 if b2_in_trial else 2
    case.conn.commit()
    now = [datetime(2026, 9, 9, 10, 30)]
    clock, _field_api = sync_clocks(case, monkeypatch, now)
    _report(case, version, b2, 1, "2026-09-09T08:00:00", "2026-09-09T09:00:00", 1)
    _report(case, version, b2, 1, "2026-09-09T10:00:00", None, None, machine="M2", operator="O2")
    base = {"base": {"plan_ref": case.plan_ref(1)}}
    draft = create_draft_with_clock(case.conn, base, clock=clock, key="row-role-held-draft")
    early_draft = create_draft_with_clock(case.conn, base, clock=clock, key="row-role-held-early-draft")

    now[0] = datetime(2026, 9, 9, 11, 0)
    before_eta = _read_draft_at(case.conn, early_draft["draft_ref"], clock=clock)
    early = save_scenario_with_clock(case.conn, before_eta, clock=clock, name="Before ETA", key="row-role-held-early-save")
    assert not {"wip_eta_expired", _RELEASE_UNKNOWN} & _all_codes(early), early["validation"]

    now[0] = datetime(2026, 9, 9, 12, 15)
    viewed = _read_draft_at(case.conn, draft["draft_ref"], clock=clock)
    saved = save_scenario_with_clock(case.conn, viewed, clock=clock, name="After ETA", key="row-role-held-save")
    rebuilt = create_draft_with_clock(case.conn, {"base": {"scenario_ref": saved["scenario_ref"]}}, clock=clock,
                                      key="row-role-held-rebuild")
    adoption = trial_adoption(case.conn, clock=clock).preview(saved["scenario_ref"])
    one_step = WorkbenchTrialSaveAndAdoptService(
        case.conn, integration_enabled=True, context_factory=issue_write_context, context_admitter=admit_write_context,
        clock=clock).preview_save_and_adopt(rebuilt["draft_ref"], expected_revision=rebuilt["revision"])
    for data in (viewed, saved, rebuilt, adoption, one_step):
        assert (_RELEASE_UNKNOWN in _all_codes(data)) is b1_blocked, data["validation"]

    b1_task = _task(rebuilt, "B1")
    moved = written_draft(clocked_trial_service(case.conn, clock=clock), clocked_trial_service(case.conn, clock=clock).change(rebuilt["draft_ref"], {
        "task_ref": b1_task["task_ref"], "machine_ref": case.ref("machine", "M1"),
        "operator_ref": case.ref("operator", "O1"), "start": "2026-09-09T08:00:00", "cascade_downstream": False,
    }, rebuilt["write_context"]["write_token"], "row-role-held-move"))
    assert {"machine_overlap", "operator_overlap", "execution_resource_overlap"} <= _codes(moved, _task(moved, "B1")), (
        moved["validation"])

    reopened = reopen_scenario_with_clock(case.conn, early["scenario_ref"], clock=clock)
    assert reopened["validation"] == early["validation"]
    # 试调里的 B2：原侧 M1，当前侧 M1→M2（ETA 前接续占尾段、ETA 后接未证在制的实际设备），时段未变。
    same = (False, "unchanged", False)
    expected = (({"B2": (True, "execution_change", False), "B1": same}, {"B2": (1, 1), "B1": (0, 0)}, (1, 1))
                if b2_in_trial else ({"B1": same}, {"B1": (0, 0)}, (0, 0)))
    for data in (draft, before_eta, early, viewed, saved, rebuilt, reopened):
        assert change_summary(data) == expected


def test_early_open_report_stays_one_execution_change_across_its_eta(trial_case, monkeypatch):
    """B1 正式安排在 M1/O1 的 10:00–13:00（3 件各 1 小时），08:30 从还没报工的 v1 建稿，判未变。现场 09:00 在同一 M1/O1
    提前开工、开放报工未填完工，没有闭合的历史段，提前开工只体现在首开时刻：12:00 核对时它持续占尾段到预计完工（正式完工
    13:00）；13:15 预计完工已过，成了未证在制，报 wip_eta_expired。ETA 前后的草稿读取、保存与 12:00 存的方案重开都计实绩
    变化 1 道、换设备 0，不因未证在制只剩安排区间而退回未变。"""
    case = trial_case
    publish_official_plan(case.conn, 1, [{"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1",
                                          "start_time": "2026-09-09T10:00:00", "end_time": "2026-09-09T13:00:00"}])
    case.conn.commit()
    now = [datetime(2026, 9, 9, 8, 30)]
    clock, _field_api = sync_clocks(case, monkeypatch, now)
    draft = create_draft_with_clock(case.conn, {"base": {"plan_ref": case.plan_ref(1)}}, clock=clock,
                                    key="row-role-early-open-draft")
    same = (False, "unchanged", False)
    assert change_summary(draft) == ({"B1": same}, {"B1": (0, 0)}, (0, 0))
    _report(case, 1, case.op_id, 1, "2026-09-09T09:00:00", None, None)

    now[0] = datetime(2026, 9, 9, 12, 0)
    before_eta = _read_draft_at(case.conn, draft["draft_ref"], clock=clock)
    early = save_scenario_with_clock(case.conn, before_eta, clock=clock, name="Before ETA",
                                     key="row-role-early-open-save-1")
    for data in (before_eta, early):
        assert "wip_eta_expired" not in _all_codes(data), data["validation"]

    now[0] = datetime(2026, 9, 9, 13, 15)
    viewed = _read_draft_at(case.conn, draft["draft_ref"], clock=clock)
    saved = save_scenario_with_clock(case.conn, viewed, clock=clock, name="After ETA", key="row-role-early-open-save-2")
    reopened = reopen_scenario_with_clock(case.conn, early["scenario_ref"], clock=clock)
    for data in (viewed, saved):
        assert "wip_eta_expired" in _codes(data, _task(data, "B1")), data["validation"]
    for data in (before_eta, early, viewed, saved, reopened):
        assert change_summary(data) == ({"B1": (True, "execution_change", False)}, {"B1": (1, 0)}, (1, 0))
