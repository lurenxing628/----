"""Dashboard summaries cover complete facts while every detail stays reachable."""

import re
from datetime import datetime

import pytest

from tests.workbench.dashboard_support import api, source_rows
from tests.workbench.dashboard_support import dashboard_case as dashboard_fixture  # noqa: F401
from tests.workbench.plan_catalog_support import insert_schedule_row, update_schedule_rows
from tests.workbench.trial_support import trial_case as trial_case  # noqa: F401

BASE = "/api/workbench/v1/dashboard"


_SCHEDULE_SLOTS = {
    2: ("2026-09-09T10:00:00", "2026-09-09T12:00:00"),
    3: ("2026-09-09T13:00:00", "2026-09-09T15:00:00"),
}


def add_batch(case, number, *, scheduled=True):
    """``scheduled=False`` 的批次没有排入当前正式计划，留在值班台待排池里。"""
    batch = "DB" + str(number)
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,part_name,quantity,due_date,ready_status) "
                      "VALUES (?,'DP1','Part',2,'2026-09-08','no')", (batch,))
    op = case.conn.execute("INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,unit_us,setup_us) "
                           "VALUES (?,?,1,'DT1','Turning','internal',1800000000,0)", ("OP" + str(number), batch)).lastrowid
    if scheduled:
        start_time, end_time = _SCHEDULE_SLOTS[number]
        insert_schedule_row(case.conn, 1, op, start_time, end_time, machine_id="DM1", operator_id="DO1")


def test_overview_and_pages_preserve_complete_counts_and_stale_source_binding(dashboard_case, monkeypatch):
    from core.services.execution import ledger_reader

    case = dashboard_case
    add_batch(case, 2)
    add_batch(case, 3)
    for number in (4, 5, 6):
        add_batch(case, number, scheduled=False)
    case.conn.commit()
    before = source_rows(case.conn)
    # Exercise crossing an admitted ledger block without creating a second
    # large fixture for a cardinality boundary already checked by the reader.
    monkeypatch.setattr(ledger_reader, "MAX_OPERATIONS", 2)
    client = api(case)
    listing = client.get(BASE)
    assert listing.status_code == 200, listing.get_json()
    overview = listing.get_json()["data"]["analysis"]
    assert overview["pagination"]["section"] == "overview"
    assert overview["pagination"]["totals"]["tasks"] == overview["pagination"]["totals"]["execution"] == 3
    assert overview["pending"]["known_count"] == 3
    assert not any(overview[key] for key in ("tasks", "resources", "execution", "deliveries", "overlaps", "downtimes"))
    assert overview["pending"]["items"] == []
    fields = {"delivery": "deliveries", "timeline": "tasks", "actual": "execution", "material": "pending", "pressure": "resources"}
    tokens = {}
    for section, field in fields.items():
        found, snapshot = [], None
        for number in range(1, (2 if section == "pressure" else 3) + 1):
            query = {"section": section, "page": number, "size": 1}
            if snapshot:
                query["snapshot_ref"] = snapshot
            response = client.get(BASE + "/analysis", query_string=query)
            assert response.status_code == 200, response.get_json()
            body = response.get_json()
            if snapshot:
                assert body["meta"]["snapshot_ref"] == snapshot
            snapshot = body["meta"]["snapshot_ref"]
            data = body["data"]
            rows = data["pending"]["items"] if section == "material" else data[field]
            assert len(rows) == 1 and data["pagination"]["number"] == number
            found.extend(rows)
        identities = [row["source"]["task_ref"] if section == "actual" else row[
            "resource_ref" if section == "pressure" else "task_ref" if section == "timeline" else "batch_ref"] for row in found]
        assert len(found) == len(set(identities))
        tokens[section] = snapshot
    assert source_rows(case.conn) == before
    case.conn.execute("UPDATE Batches SET part_name='Changed source' WHERE batch_id='DB3'")
    case.conn.commit()
    stale = client.get(BASE + "/analysis", query_string={"section": "actual", "page": 1, "size": 1,
                                                        "snapshot_ref": tokens["actual"]})
    assert stale.status_code == 409 and stale.get_json()["error"]["code"] == "snapshot_stale"


def test_non_execution_sections_count_execution_without_building_report_rows(dashboard_case, monkeypatch):
    """非执行明细分区的报工条数只数资格：与完整报工观察的行数相同，既不装配报工投影也不逐行构造报工观察；执行明细分区
    只装配一次投影并照常逐行构造。非物料分区共用 18 键基础修订集，物料分区额外绑定 3 个物料键且基础键修订一致。"""
    from core.models.workbench_dashboard import DashboardAnalysisQuery
    from core.services.workbench.dashboard import execution
    from core.services.workbench.dashboard import facts as facts_module
    from core.services.workbench.dashboard.analysis import read_dashboard_analysis
    from core.services.workbench.dashboard.service import WorkbenchDashboardService
    from core.services.workbench.facts.source_revisions import dashboard_analysis_source_keys
    from tests.workbench.dashboard_support import NOW

    case = dashboard_case
    add_batch(case, 2)
    add_batch(case, 3)
    case.conn.commit()
    case.report()
    reader = WorkbenchDashboardService(case.conn)
    with reader.read_snapshot():
        sources = reader.load(NOW)
    complete = len(execution.actual(sources.facts)[0])
    assert complete == 3
    projected, active_report_reads = [], []
    project_op = execution.project_loaded_operation
    from data.repositories.workbench_execution_repo import WorkbenchExecutionRepository

    orig_active = WorkbenchExecutionRepository.active_reports
    monkeypatch.setattr(
        execution,
        "project_loaded_operation",
        lambda ledger, ref: projected.append(ref) or project_op(ledger, ref),
    )
    monkeypatch.setattr(
        WorkbenchExecutionRepository,
        "active_reports",
        lambda self, refs, limit: active_report_reads.append(list(refs)) or orig_active(self, refs, limit),
    )
    with monkeypatch.context() as narrow_patch:
        narrow_patch.setattr(
            WorkbenchExecutionRepository,
            "operation_rows",
            lambda *args, **kwargs: pytest.fail("非报工分区直接由同快照 Schedule 行建立任务绑定，不查台账工序"),
        )
        narrow_patch.setattr(
            WorkbenchExecutionRepository,
            "in_use_task_rows",
            lambda *args, **kwargs: pytest.fail("非报工分区直接由同快照 Schedule 行建立任务绑定，不查台账任务"),
        )
        non_material_states = []
        material_state = None
        for section in ("overview", "delivery", "timeline", "material", "pressure", "downtime"):
            data, as_of_iso, revisions = read_dashboard_analysis(
                case.conn,
                query=DashboardAnalysisQuery(section),
                as_of=NOW,
            )
            if section == "material":
                material_state = (as_of_iso, revisions)
            else:
                non_material_states.append((as_of_iso, revisions))
            assert data["pagination"]["totals"]["execution"] == complete, section
            assert data["execution"] == [] and projected == [] and active_report_reads == [], section
    actual, as_of_iso, revisions = read_dashboard_analysis(
        case.conn,
        query=DashboardAnalysisQuery("actual"),
        as_of=NOW,
    )
    non_material_states.append((as_of_iso, revisions))
    assert actual["pagination"]["totals"]["execution"] == actual["pagination"]["total"] == complete
    assert len(projected) == complete and len(set(projected)) == complete
    assert len(active_report_reads) == 1
    base_keys = dashboard_analysis_source_keys("delivery")
    material_keys = dashboard_analysis_source_keys("material")
    assert len(base_keys) == 18 and len(material_keys) == 21
    first_as_of, first_revisions = non_material_states[0]
    assert len(non_material_states) == 6
    assert all(state == (first_as_of, first_revisions) for state in non_material_states)
    assert set(first_revisions) == set(base_keys)
    assert material_state is not None
    mat_as_of, mat_revisions = material_state
    assert mat_as_of == first_as_of
    assert set(mat_revisions) == set(material_keys)
    assert {key: mat_revisions[key] for key in base_keys} == first_revisions

    # 首屏整页读取已缓存 actual 观察时，内嵌概览直接复用观察行数，不再重扫资格生成器；有缺工时报工（unknown>0）时仍等于资格总行数。
    from core.services.workbench.execution.production_report import WorkbenchProductionReportService

    second_task = case.conn.execute("SELECT task_ref FROM Schedule WHERE version = 1 ORDER BY id ASC LIMIT 1 OFFSET 1").fetchone()[0]
    machine_ref = case.conn.execute("SELECT ref FROM WorkbenchEntityRefs WHERE kind='machine' AND active=1").fetchone()[0]
    operator_ref = case.conn.execute("SELECT ref FROM WorkbenchEntityRefs WHERE kind='operator' AND active=1").fetchone()[0]
    from types import SimpleNamespace

    noop = SimpleNamespace(confirm=lambda _snap: None, confirm_live=lambda: None)
    WorkbenchProductionReportService(case.conn, clock=lambda: NOW).execute(
        "create",
        second_task,
        {
            "actual_start": "2026-09-09T10:00:00",
            "actual_end": "2026-09-09T11:00:00",
            "completed_quantity": 1,
            "effective_processing_hours": None,
            "actual_machine_ref": machine_ref,
            "actual_operator_ref": operator_ref,
            "remark": "partial without hours",
        },
        request_key="dashboard-partial-report-01",
        admit_context=lambda *_: noop,
    )
    with reader.read_snapshot():
        cached_sources = reader.load(datetime(2026, 9, 9, 11, 30))
    reader.project(cached_sources)
    assert cached_sources.facts.observations("actual")[1]["unknown_count"] >= 1
    monkeypatch.setattr(
        facts_module,
        "assessed_count",
        lambda *_: pytest.fail("actual 观察已缓存时 execution_count 不重算 assessed_count"),
    )
    assert cached_sources.facts.execution_count() == complete


def test_pressure_headline_is_unknown_when_a_task_lacks_resource_identity(dashboard_case):
    """身份缺口按资源类型计入设备、人员分组摘要；头条由两组相加，缺口一侧总数未知时头条总数也未知，不算成 0。"""
    case = dashboard_case
    client = api(case)
    complete = client.get(BASE + "/analysis", query_string={"section": "pressure"}).get_json()["data"]
    machine, operator = (complete["resource_common"][kind] for kind in ("machine", "operator"))
    assert complete["pressure"]["count"] == machine["high_pressure_count"] + operator["high_pressure_count"]
    assert complete["pressure"]["state"] == "available"
    op = case.conn.execute("INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,unit_us,setup_us) "
                           "VALUES ('DOP1-2','DB1',2,'DT1','Turning','internal',1800000000,0)").lastrowid
    insert_schedule_row(case.conn, 1, op, "2026-09-09T10:00:00", "2026-09-09T11:00:00", machine_id="DM1", operator_id=None)
    case.conn.commit()
    for section in ("overview", "pressure"):
        data = client.get(BASE + "/analysis", query_string={"section": section}).get_json()["data"]
        machine, operator = (data["resource_common"][kind] for kind in ("machine", "operator"))
        assert "resource_identity_unknown" in {issue["code"] for issue in operator["issues"]}
        assert operator["high_pressure_count"] is None and machine["high_pressure_count"] is not None
        pressure = data["pressure"]
        assert pressure["count"] is None and pressure["state"] == "partial", section
        assert pressure["known_count"] == machine["known_high_pressure_count"] + operator["known_high_pressure_count"]
        assert pressure["resource_count"] == machine["resource_count"] + operator["resource_count"] == len(data["resource_common"]["cohort"])


def test_resource_day_pages_preserve_half_open_window_and_full_window_metrics(dashboard_case):
    case = dashboard_case
    update_schedule_rows(case.conn, 1, end_time="2026-09-12T00:00:00")
    case.conn.commit()
    client = api(case)
    response = client.get(BASE + "/analysis", query_string={"section": "pressure"})
    assert response.status_code == 200, response.get_json()
    pressure = response.get_json()["data"]
    resource = pressure["resources"][0]
    days_seen, snapshot = [], None
    for number in range(1, 4):
        query = {"section": "resource_days", "resource_ref": resource["resource_ref"], "page": number, "size": 1}
        if snapshot:
            query["snapshot_ref"] = snapshot
        response = client.get(BASE + "/analysis", query_string=query)
        assert response.status_code == 200, response.get_json()
        body = response.get_json()
        snapshot = body["meta"]["snapshot_ref"]
        detail = body["data"]["resources"][0]
        assert detail["window_metrics"] == resource["window_metrics"]
        assert body["data"]["pagination"]["total"] == body["data"]["pagination"]["totals"]["resource_days"] == 3
        days_seen.extend(detail["days"])
    assert [day["date"] for day in days_seen] == ["2026-09-09", "2026-09-10", "2026-09-11"]
    occupied_by_day = [day["occupied_hours"] for day in days_seen]
    assert all(hours is not None and hours > 0 for hours in occupied_by_day), occupied_by_day
    assert round(sum(occupied_by_day), 4) == round(resource["window_metrics"]["occupied_hours"], 4)
    invalid = client.get(BASE + "/analysis", query_string={"section": "resource_days", "resource_ref": resource["resource_ref"], "page": 4, "size": 1})
    assert invalid.status_code == 400


def test_timeline_batch_locator_resolves_original_page_and_keeps_snapshot_scope(dashboard_case):
    case = dashboard_case
    add_batch(case, 2)
    add_batch(case, 3)
    case.conn.commit()
    client = api(case)
    complete = client.get(BASE + "/analysis", query_string={"section": "timeline", "size": 100}).get_json()["data"]
    target = complete["tasks"][-1]
    initial = client.get(BASE + "/analysis", query_string={"section": "timeline", "size": 1}).get_json()
    token = initial["meta"]["snapshot_ref"]
    query = {"section": "timeline", "size": 1, "locate_batch_ref": target["batch_ref"], "snapshot_ref": token}
    located = client.get(BASE + "/analysis", query_string=query)
    assert located.status_code == 200, located.get_json()
    body = located.get_json()
    assert body["meta"]["snapshot_ref"] == token
    data = body["data"]
    assert data["located_batch"] is True
    assert data["pagination"]["number"] == 3
    assert data["tasks"] == [target]
    assert data["pagination"]["total"] == initial["data"]["pagination"]["total"] == 3
    assert data["pagination"]["totals"] == initial["data"]["pagination"]["totals"]
    for key in ("pending", "pressure", "resource_common", "time_scope", "as_of"):
        assert data[key] == initial["data"][key]
    assert {row["batch_ref"] for row in data["deliveries"]} == {target["batch_ref"]}
    manual = client.get(BASE + "/analysis", query_string={"section": "timeline", "page": 1, "size": 1, "snapshot_ref": token})
    assert manual.status_code == 200, manual.get_json()
    assert manual.get_json()["meta"]["snapshot_ref"] == token
    assert manual.get_json()["data"]["tasks"] == initial["data"]["tasks"]
    assert "located_batch" not in manual.get_json()["data"]
    assert manual.get_json()["data"]["tasks"][0]["batch_ref"] != target["batch_ref"]
    assert client.get(BASE + "/analysis", query_string={"section": "timeline", "locate_batch_ref": "f" * 48}).status_code == 404
    case.conn.execute("UPDATE Batches SET part_name='Changed locator source' WHERE batch_id=?", (target["batch_id"],))
    case.conn.commit()
    stale = client.get(BASE + "/analysis", query_string=query)
    assert stale.status_code == 409 and stale.get_json()["error"]["code"] == "snapshot_stale"


def test_timeline_locator_keeps_requested_page_for_whole_batch_deferred_batch(trial_case):
    """整批待料的批次在当前正式计划交付范围内、但没有设备工序：定位照常返回所请求的页，并说明没能定位。
    正式计划经公开排产受理、执行与候选正式采用发布（待料名单随采用写入），不直接写表。"""
    from tests.workbench.test_trial_whole_batch_deferred import _adopt_candidate, _candidate, _defer_b2_for_material

    case = trial_case
    case.batch("B3")
    case.operation(batch="B3")
    _defer_b2_for_material(case)
    _adopt_candidate(case, _candidate(case, "locator-deferred-run", "B1", "B2", "B3", material_strategy="stage"),
                     "locator-deferred-adopt")
    client = api(case)
    deliveries = client.get(BASE + "/analysis", query_string={"section": "delivery", "size": 100}).get_json()["data"]["deliveries"]
    waiting = next(row for row in deliveries if row["batch_id"] == "B2")
    assert waiting["deferred_operation_count"] == 1
    initial = client.get(BASE + "/analysis", query_string={"section": "timeline", "size": 1}).get_json()
    assert initial["data"]["pagination"]["total"] == 2
    assert waiting["batch_ref"] not in {task["batch_ref"] for task in client.get(
        BASE + "/analysis", query_string={"section": "timeline", "size": 100}).get_json()["data"]["tasks"]}
    located = client.get(BASE + "/analysis", query_string={"section": "timeline", "size": 1, "locate_batch_ref": waiting["batch_ref"],
                                                          "snapshot_ref": initial["meta"]["snapshot_ref"]})
    assert located.status_code == 200, located.get_json()
    data = located.get_json()["data"]
    assert data["located_batch"] is False
    assert data["pagination"]["number"] == 1
    assert data["tasks"] == initial["data"]["tasks"]
    assert data["deliveries"] == initial["data"]["deliveries"]


@pytest.mark.parametrize("query", [{"page": "0"}, {"size": "101"}, {"section": "all"},
                                  {"section": "resource_days"}, {"resource_ref": "a" * 48},
                                  {"locate_batch_ref": "a" * 48}, {"section": "timeline", "locate_batch_ref": "invalid"}])
def test_analysis_rejects_invalid_page_or_resource_scope(dashboard_case, query):
    assert api(dashboard_case).get(BASE + "/analysis", query_string=query).status_code in (400, 404)


def test_non_execution_sections_use_narrow_planned_basis_for_seeds(
    trial_case, monkeypatch
):
    """含真实完工种子、在制续占与暂停余段的混合计划：非 actual 分区走覆盖索引窄查得出与 actual 相同的
    报工计数、跳过宽读与 DTO 构造；timeline 保留冻结 occupied_segments，actual 计划基准已清空且顺序一致。"""
    from datetime import datetime

    from core.models.duration import HOUR_US
    from core.models.workbench_dashboard import DashboardAnalysisQuery
    from core.services.workbench.dashboard import facts as facts_module
    from core.services.workbench.dashboard import planned_basis as planned_basis_module
    from core.services.workbench.dashboard.analysis import read_dashboard_analysis
    from core.services.workbench.dashboard.service import WorkbenchDashboardService
    from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
    from core.services.workbench.facts.source_revisions import dashboard_analysis_source_keys
    from data.repositories.schedule_planned_basis_repo import SchedulePlannedBasisRepository
    from tests.workbench.dashboard_support import NOW, api
    from tests.workbench.test_plan_adoption_baseline_api import _adopt, _run
    from tests.workbench.trial_adoption_support import op_ref
    from tests.workbench.trial_support import report_internal

    case = trial_case
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1','M2')")
    case.batch("B2")
    seed = case.operation("B2", machine_id="M2", operator_id="O2", unit_us=HOUR_US)
    wip = case.operation("B2", seq=2, machine_id="M3", operator_id="O3", unit_us=HOUR_US)
    case.conn.commit()
    v1_at = datetime(2026, 9, 10, 7)
    v1 = _adopt(case, _run(case, "dash-mixed-v1", v1_at), "dash-mixed-v1", v1_at)["version"]
    for op_id, quantity, start, end, machine, operator in (
        (case.op_id, 1, "08", "09", "M1", "O1"),
        (seed, 3, "08", "09", "M2", "O2"),
        (wip, 1, "09", "10", "M3", "O3"),
    ):
        report_internal(
            case, v1, op_id, quantity,
            start=f"2026-09-10T{start}:00:00", end=f"2026-09-10T{end}:00:00",
            hours=1.0, machine=machine, operator=operator,
        )
    paused_ref, seed_ref, wip_ref = (op_ref(case.conn, op_id) for op_id in (case.op_id, seed, wip))
    progress = WorkbenchExecutionProgressService(case.conn, clock=lambda: datetime(2026, 9, 10, 10))
    assert progress.register_pause(
        paused_ref, {"reason": "让机转产", "declared_operator": "班长"}, request_key="dash-mixed-pause-01"
    )["result"] == "committed"
    assert WorkbenchExecutionProgressService(case.conn, clock=lambda: NOW).set_finish_estimate(
        wip_ref, {"estimated_finish_at": "2026-09-10T15:00:00", "declared_operator": "班长"},
        request_key="dash-mixed-est-01",
    )["result"] == "committed"
    v2 = _adopt(case, _run(case, "dash-mixed-v2", NOW), "dash-mixed-v2", NOW)["version"]
    basis_by_op = {
        row["op_id"]: row["basis_kind"]
        for row in case.conn.execute(
            "SELECT op_id, basis_kind FROM Schedule WHERE version = ?", (v2,)
        ).fetchall()
    }
    assert basis_by_op == {case.op_id: "planned", seed: "execution_seed", wip: "planned"}

    # 窄查通过关联 EXISTS 点查部分索引 idx_schedule_planned_op_ver 统计可比较安排，不回表重验历史资源身份。
    captured_sql = []
    orig_fetchone = SchedulePlannedBasisRepository.fetchone

    def capture_sql(self, sql, params=()):
        captured_sql.append((sql, params))
        return orig_fetchone(self, sql, params)

    with monkeypatch.context() as trace_patch:
        trace_patch.setattr(SchedulePlannedBasisRepository, "fetchone", capture_sql)
        narrow_count = SchedulePlannedBasisRepository(case.conn).count_non_planned_basis_rows(v2)
    assert narrow_count == 2 and len(captured_sql) == 1
    narrow_sql, narrow_params = captured_sql[0]
    plan_steps = [
        row["detail"]
        for row in case.conn.execute("EXPLAIN QUERY PLAN " + narrow_sql, narrow_params).fetchall()
    ]
    assert any("idx_schedule_planned_op_ver (operation_ref=? AND version<?)" in step for step in plan_steps), plan_steps
    assert not any("LIST SUBQUERY" in step for step in plan_steps), plan_steps

    wide_calls, incremental_calls, narrow_calls, dto_calls = [], [], [], []
    orig_list_rows = SchedulePlannedBasisRepository.list_rows
    orig_incremental = SchedulePlannedBasisRepository.list_rows_for_task_refs
    orig_narrow = SchedulePlannedBasisRepository.count_non_planned_basis_rows
    orig_project_tasks = facts_module.project_tasks

    monkeypatch.setattr(
        SchedulePlannedBasisRepository,
        "list_rows",
        lambda self, *args, **kwargs: wide_calls.append(args[0]) or orig_list_rows(self, *args, **kwargs),
    )
    monkeypatch.setattr(
        SchedulePlannedBasisRepository,
        "list_rows_for_task_refs",
        lambda self, *args, **kwargs: incremental_calls.append((args[0], tuple(args[1])))
        or orig_incremental(self, *args, **kwargs),
    )
    monkeypatch.setattr(
        SchedulePlannedBasisRepository,
        "count_non_planned_basis_rows",
        lambda self, *args, **kwargs: narrow_calls.append(args[0]) or orig_narrow(self, *args, **kwargs),
    )
    # 物理任务投影一次，混合计划仅对非计划基准行增量点查并投影补查出的行。
    for module in (facts_module, planned_basis_module):
        monkeypatch.setattr(
            module,
            "project_tasks",
            lambda *args, **kwargs: dto_calls.append(len(args[1])) or orig_project_tasks(*args, **kwargs),
        )

    non_material_states = []
    material_state = None
    actual, as_of_iso, revisions = read_dashboard_analysis(
        case.conn,
        query=DashboardAnalysisQuery("actual"),
        as_of=NOW,
    )
    non_material_states.append((as_of_iso, revisions))
    assert actual["state"] == "available"
    expected_count = actual["pagination"]["totals"]["execution"]
    assert expected_count == 3
    assert wide_calls == [] and len(incremental_calls) == 1 and len(incremental_calls[0][1]) == 2
    assert narrow_calls == [] and dto_calls == [3, 2]

    # 完整执行视图（include_execution=True）先证物理任务含真实冻结分段，再证 timeline 原样保留而 actual 已清空且顺序一致。
    reader = WorkbenchDashboardService(case.conn)
    with reader.read_snapshot():
        full_sources = reader.load(NOW)
    assert full_sources.facts.planned_basis_count == 0
    physical_segs_by_op = {t["operation_ref"]: t["occupied_segments"] for t in full_sources.facts.tasks}
    assert physical_segs_by_op[paused_ref], "暂停余段物理任务必须携带冻结实占与计划分段"
    assert physical_segs_by_op[wip_ref], "在制续占物理任务必须携带冻结实占与计划分段"
    assert physical_segs_by_op[seed_ref], "完工种子物理任务必须携带冻结实占分段"
    planned_ops = [t["operation_ref"] for t in full_sources.facts.planned_tasks]
    assert len(planned_ops) == 3 and set(planned_ops) == {paused_ref, seed_ref, wip_ref}
    assert all(task["occupied_segments"] == [] for task in full_sources.facts.planned_tasks)
    assert [t["operation_ref"] for t in actual["tasks"]] == planned_ops
    assert all(task["occupied_segments"] == [] for task in actual["tasks"])
    reader.project(full_sources)
    assert full_sources.facts.execution_count() == expected_count

    wide_calls.clear()
    incremental_calls.clear()
    narrow_calls.clear()
    dto_calls.clear()
    timeline_data = None
    for section in ("overview", "delivery", "timeline", "material", "pressure", "downtime"):
        data, as_of_iso, revisions = read_dashboard_analysis(
            case.conn,
            query=DashboardAnalysisQuery(section),
            as_of=NOW,
        )
        if section == "material":
            material_state = (as_of_iso, revisions)
        else:
            non_material_states.append((as_of_iso, revisions))
        if section == "timeline":
            timeline_data = data
        assert data["state"] == "available", section
        assert data["pagination"]["totals"]["execution"] == expected_count, section
    assert timeline_data is not None
    assert {t["operation_ref"]: t["occupied_segments"] for t in timeline_data["tasks"]} == physical_segs_by_op
    # 非 actual 分区不调宽查询、只走窄查，且每次只投影一次物理任务 DTO（不另建计划基准 DTO）。
    assert wide_calls == [] and incremental_calls == []
    assert narrow_calls == [v2] * 6
    assert len(dto_calls) == 6
    # HTTP 共享底盘路径同口径验证：timeline 原样保留冻结分段，actual 计划基准已清空且顺序一致。
    http_client = api(case)
    http_timeline = http_client.get(BASE + "/analysis", query_string={"section": "timeline"}).get_json()["data"]
    http_actual = http_client.get(BASE + "/analysis", query_string={"section": "actual"}).get_json()["data"]
    assert {t["operation_ref"]: t["occupied_segments"] for t in http_timeline["tasks"]} == physical_segs_by_op
    assert [t["operation_ref"] for t in http_actual["tasks"]] == planned_ops
    assert all(t["occupied_segments"] == [] for t in http_actual["tasks"])
    base_keys = dashboard_analysis_source_keys("delivery")
    material_keys = dashboard_analysis_source_keys("material")
    assert len(base_keys) == 18 and len(material_keys) == 21
    first_as_of, first_revisions = non_material_states[0]
    assert len(non_material_states) == 6
    assert all(state == (first_as_of, first_revisions) for state in non_material_states)
    assert set(first_revisions) == set(base_keys)
    assert material_state is not None
    mat_as_of, mat_revisions = material_state
    assert mat_as_of == first_as_of
    assert set(mat_revisions) == set(material_keys)
    assert {key: mat_revisions[key] for key in base_keys} == first_revisions


def test_material_page_loads_only_sliced_pending_batches_and_analysis_avoids_orphan_tokens(dashboard_case, monkeypatch):
    """R4-MIN-5 + R4-MIN-6 + R4-OD-10a + R4-OD-10d：待排齐套分页只按当页批次读物料（不被其他待排批 >50,000 行卡死）；
    首读 404/413 零签票、旧票续读先返 409；处置一次后单条处置历史共 1 条。"""
    from tests.workbench.dashboard_support import api, follow
    from web.public_token_registry import _EXTENSION_KEY
    from web.routes.workbench import dashboard_analysis as analysis_route

    case = dashboard_case
    client = api(case)
    # 先对既有活跃齐套风险项登记处置，同时新建一个临时批次登记处置后再删除，随后扩增全库待排物料需求超 50,000 行：
    # 验证活跃已登记处置仍按真实齐套诊断产出且与详情/写命令同源一致，仅已删除退活跃的历史处置项落入 not_currently_evaluated。
    case.conn.execute(
        "INSERT INTO Batches(batch_id,part_no,part_name,quantity,due_date,ready_status) "
        "VALUES ('GONE-MAT','DP1','Gone Part',1,'2026-09-14','no')"
    )
    case.conn.execute(
        "INSERT INTO BatchMaterials(batch_id,material_id,required_qty,available_qty,ready_status) "
        "VALUES ('GONE-MAT','DMAT',5,0,'no')"
    )
    case.conn.commit()

    initial_mat = client.get(BASE, query_string={"category": "material"})
    assert initial_mat.status_code == 200, initial_mat.get_json()
    initial_mat_items = initial_mat.get_json()["data"]["items"]
    handled_mat_item = next(row for row in initial_mat_items if row["source"]["batch_id"] == "DB1")
    gone_mat_item = next(row for row in initial_mat_items if row["source"]["batch_id"] == "GONE-MAT")
    for req_key, target_item in (
        ("r5-maj-1-mat-keep", handled_mat_item),
        ("a2-02-mat-gone-01", gone_mat_item),
    ):
        mat_tran = client.post(
            f"{BASE}/items/{target_item['item_ref']}/transition",
            json={
                "request_key": req_key,
                "write_token": target_item["write_context"]["write_token"],
                "input": follow(),
            },
        )
        assert mat_tran.status_code == 200, mat_tran.get_json()
    case.conn.execute("DELETE FROM BatchMaterials WHERE batch_id = 'GONE-MAT'")
    case.conn.execute("DELETE FROM Batches WHERE batch_id = 'GONE-MAT'")
    case.conn.commit()

    # 符合单批上限的真实生产规模：1 个零需求待排批 + 101 个待排批 × 每批 501 条需求 = 50,601 条 BatchMaterials。
    # 首块 100 批（50,100 行）真实触发 query_too_large 二分拆块（100 -> 50 -> 50 -> 1）。
    case.conn.execute(
        "INSERT INTO Batches(batch_id,part_no,part_name,quantity,due_date,ready_status) "
        "VALUES ('PEND-FIRST','DP1','Part',1,'2026-09-15','yes')"
    )
    case.conn.executemany(
        "INSERT INTO Batches(batch_id,part_no,part_name,quantity,due_date,ready_status) "
        "VALUES (?,'DP1','Part',1,'2026-09-16','no')",
        [(f"PEND-B{b_idx:03d}",) for b_idx in range(101)],
    )
    case.conn.executemany(
        "INSERT INTO Materials(material_id,name,unit,stock_qty) VALUES (?, 'BulkMat', 'kg', 1)",
        [(f"BM-{m_idx:03d}",) for m_idx in range(501)],
    )
    case.conn.executemany(
        "INSERT INTO BatchMaterials(batch_id,material_id,required_qty,available_qty,ready_status) "
        "VALUES (?, ?, 2, 0, 'no')",
        [(f"PEND-B{b_idx:03d}", f"BM-{m_idx:03d}") for b_idx in range(101) for m_idx in range(501)],
    )
    case.conn.commit()

    # 未删任何物料数据下：首屏整页、交期分类与独立分析物料分页全部返回 200；物料分类保持 unavailable、risk_count 为 None，
    # 而活跃已登记处置项按真实齐套事实产出（source_state == "current"），列表/详情/写命令三入口 100% 同源一致。
    full_dash = client.get(BASE)
    assert full_dash.status_code == 200, full_dash.get_json()
    full_payload = full_dash.get_json()
    full_data = full_payload["data"]
    assert full_data["categories"]["material"]["state"] == "unavailable"
    assert full_data["categories"]["material"]["risk_count"] is None
    assert full_data["categories"]["material"]["known_risk_count"] == 1
    assert [issue["code"] for issue in full_data["categories"]["material"]["issues"]] == ["material_fact_limit"]
    kept_mat = next(row for row in full_data["items"] if row["item_ref"] == handled_mat_item["item_ref"])
    assert kept_mat["source_state"] == "current" and kept_mat["risk"]["active"] is True
    gone_mat = next(row for row in full_data["items"] if row["item_ref"] == gone_mat_item["item_ref"])
    assert gone_mat["source_state"] == "not_currently_evaluated" and gone_mat["risk"]["active"] is None

    kept_detail = client.get(
        f"{BASE}/items/{kept_mat['item_ref']}",
        query_string={"snapshot_ref": full_payload["meta"]["snapshot_ref"]},
    )
    assert kept_detail.status_code == 200, kept_detail.get_json()
    kept_detail_item = kept_detail.get_json()["data"]["item"]
    assert kept_detail_item["source_state"] == "current"
    assert kept_detail_item["source"] == kept_mat["source"]
    assert kept_detail_item["risk"] == kept_mat["risk"]

    over_limit_tran = client.post(
        f"{BASE}/items/{kept_mat['item_ref']}/transition",
        json={
            "request_key": "a2-02-over-limit-list-token-ok",
            "write_token": kept_mat["write_context"]["write_token"],
            "input": follow(remark="over-limit transition via list write token"),
        },
    )
    assert over_limit_tran.status_code == 200, over_limit_tran.get_json()
    assert over_limit_tran.get_json()["result"] == "committed"

    # 重取超限列表拿最新写票，再修改该批次物料名称推进物料修订，验证旧列表写票被写命令拦截为 409 stale_write。
    refreshed_over = client.get(BASE)
    assert refreshed_over.status_code == 200, refreshed_over.get_json()
    refreshed_mat = next(
        row for row in refreshed_over.get_json()["data"]["items"] if row["item_ref"] == handled_mat_item["item_ref"]
    )
    target_material_id = refreshed_mat["source"]["requirements"][0]["business_code"]
    case.conn.execute(
        "UPDATE Materials SET name = 'Steel-Renamed-OverLimit' WHERE material_id = ?",
        (target_material_id,),
    )
    case.conn.commit()
    stale_over_tran = client.post(
        f"{BASE}/items/{refreshed_mat['item_ref']}/transition",
        json={
            "request_key": "a2-02-over-limit-stale-token",
            "write_token": refreshed_mat["write_context"]["write_token"],
            "input": follow(remark="stale after material rename"),
        },
    )
    assert stale_over_tran.status_code == 409, stale_over_tran.get_json()
    assert stale_over_tran.get_json()["error"]["code"] == "stale_write"

    # 验证共用分块提取原语：空集合 0 SQL；101 批（50,601 行需求）触发 query_too_large 超限拆块且非逐批 N+1。
    from core.services.workbench.dashboard.facts import load_material_batch_facts
    from data.repositories.workbench_dashboard_source_repo import DashboardSourceRepository

    chunk_sql_log = []
    case.conn.set_trace_callback(chunk_sql_log.append)
    try:
        source_repo = DashboardSourceRepository(case.conn)
        assert load_material_batch_facts(source_repo, (), "2026-09-10") == []
        assert chunk_sql_log == []
        bulk_batches = [b for b in source_repo.table("Batches") if b["batch_id"].startswith("PEND-B")]
        assert len(bulk_batches) == 101
        chunk_sql_log.clear()
        bulk_facts = load_material_batch_facts(source_repo, bulk_batches, "2026-09-10")
        assert len(bulk_facts) == 101
        bm_selects = sum(1 for sql in chunk_sql_log if "BatchMaterials" in sql)
        assert 1 < bm_selects < 10, bm_selects
    finally:
        case.conn.set_trace_callback(None)

    expected_bulk_reqs = [
        (row[0], row[1], row[2])
        for row in case.conn.execute(
            "SELECT batch_id, id, material_id FROM BatchMaterials WHERE batch_id LIKE 'PEND-B%' ORDER BY batch_id, id"
        ).fetchall()
    ]
    actual_bulk_reqs = [(f.batch_id, r.req_id, r.material_id) for f in bulk_facts for r in f.requirements]
    assert len(expected_bulk_reqs) == 50601
    assert actual_bulk_reqs == expected_bulk_reqs

    listed = client.get(BASE, query_string={"category": "delivery"})
    assert listed.status_code == 200, listed.get_json()
    assert listed.get_json()["data"]["categories"]["material"]["state"] == "unavailable"
    assert listed.get_json()["data"]["categories"]["material"]["risk_count"] is None

    mat_page1 = client.get(BASE + "/analysis", query_string={"section": "material", "page": 1, "size": 1})
    assert mat_page1.status_code == 200, mat_page1.get_json()
    mat_body = mat_page1.get_json()["data"]
    assert mat_body["pagination"]["total"] == 102
    assert [row["batch_id"] for row in mat_body["pending"]["items"]] == ["PEND-FIRST"]
    mat_token = mat_page1.get_json()["meta"]["snapshot_ref"]
    mat_page2 = client.get(
        BASE + "/analysis",
        query_string={"section": "material", "page": 2, "size": 1, "snapshot_ref": mat_token},
    )
    assert mat_page2.status_code == 200, mat_page2.get_json()
    assert [row["batch_id"] for row in mat_page2.get_json()["data"]["pending"]["items"]] == ["PEND-B000"]
    assert len(mat_page2.get_json()["data"]["pending"]["items"][0]["requirements"]) == 501

    # 首读 404（resource_days 未知资源、timeline locate_batch_ref 未知批次）与 413 均零签发孤儿票。
    read_tokens = client.application.extensions[_EXTENSION_KEY]["workbench-read-v1"]["tokens"]
    before_tokens = set(read_tokens)
    missing_res = client.get(
        BASE + "/analysis", query_string={"section": "resource_days", "resource_ref": "f" * 48}
    )
    assert missing_res.status_code == 404
    missing_batch = client.get(
        BASE + "/analysis", query_string={"section": "timeline", "locate_batch_ref": "e" * 48}
    )
    assert missing_batch.status_code == 404
    with monkeypatch.context() as cap_mp:
        cap_mp.setattr(analysis_route, "MAX_BYTES", 64)
        too_large = client.get(BASE + "/analysis", query_string={"section": "overview"})
    assert too_large.status_code == 413
    assert set(read_tokens) == before_tokens

    # 推进源版本后，旧票续读立即返回 409 snapshot_stale。
    valid_days = client.get(
        BASE + "/analysis",
        query_string={
            "section": "resource_days",
            "resource_ref": client.get(BASE + "/analysis", query_string={"section": "pressure"})
            .get_json()["data"]["resources"][0]["resource_ref"],
        },
    )
    assert valid_days.status_code == 200
    days_token = valid_days.get_json()["meta"]["snapshot_ref"]
    case.conn.execute("UPDATE Machines SET name='Lathe-Renamed' WHERE machine_id='DM1'")
    case.conn.commit()
    stale_days = client.get(
        BASE + "/analysis",
        query_string={
            "section": "resource_days",
            "resource_ref": valid_days.get_json()["data"]["resources"][0]["resource_ref"],
            "snapshot_ref": days_token,
        },
    )
    assert stale_days.status_code == 409 and stale_days.get_json()["error"]["code"] == "snapshot_stale"
    assert mat_token != days_token

    # 处置一条交期项后，按新快照读这一条的处置历史。
    # Machines 已改名推进修订，重读当前交期列表拿最新快照与写票。
    listed = client.get(BASE, query_string={"category": "delivery"})
    assert listed.status_code == 200, listed.get_json()
    list_snap = listed.get_json()["meta"]["snapshot_ref"]
    delivery_item = listed.get_json()["data"]["items"][0]
    tran_resp = client.post(
        f"{BASE}/items/{delivery_item['item_ref']}/transition",
        json={
            "request_key": "r4-od-10d-hist-1",
            "write_token": delivery_item["write_context"]["write_token"],
            "input": follow(),
        },
    )
    assert tran_resp.status_code == 200, tran_resp.get_json()
    refreshed = client.get(BASE, query_string={"category": "delivery"})
    refreshed_snap = refreshed.get_json()["meta"]["snapshot_ref"]
    hist_resp = client.get(
        f"{BASE}/items/{delivery_item['item_ref']}/history",
        query_string={"category": "delivery", "snapshot_ref": refreshed_snap},
    )
    assert hist_resp.status_code == 200, hist_resp.get_json()
    assert hist_resp.get_json()["data"]["history"]["page"]["total"] == 1
    assert list_snap != refreshed_snap

    # 全库未引用的 Materials 超过 50,000 行但 BatchMaterials 未超限时，值班台按需拉取关联物料，绝不误伤。
    case.conn.execute("DELETE FROM BatchMaterials WHERE batch_id LIKE 'PEND-B%'")
    case.conn.execute("DELETE FROM Batches WHERE batch_id LIKE 'PEND-B%'")
    case.conn.executemany(
        "INSERT INTO Materials(material_id,name,unit,stock_qty) VALUES (?, 'UnrefMat', 'kg', 1)",
        [(f"UNREF-{idx:05d}",) for idx in range(50005)],
    )
    case.conn.commit()
    recovered = client.get(BASE)
    assert recovered.status_code == 200, recovered.get_json()
    assert recovered.get_json()["data"]["categories"]["material"]["state"] == "loaded"
    assert recovered.get_json()["data"]["categories"]["material"]["risk_count"] is not None


def test_pending_material_arrivals_stream_above_50k_rows_and_lightweight_batch_status(dashboard_case, monkeypatch):
    """R6-MAJ-1 + R6-OD-4：20 批×100 需求×26 周=52,000 到料下默认 size=20 未复核返 200、已复核流式 Decimal 归约返 200；
    单条流式到料修订与整页一致；齐套诊断每批仅算 1 次，批次分面轻量 batch_status 不造展示字典。"""
    from datetime import date, timedelta

    from core.models.workbench_batch_query import batch_scope
    from core.services.material.stage_availability import MaterialReadiness
    from core.services.workbench.batch.queries import WorkbenchBatchQueryService
    from data.repositories.workbench_dashboard_source_repo import DashboardSourceRepository
    from tests.workbench.dashboard_support import NOW, connect, follow

    case = dashboard_case
    client = api(case)

    assert DashboardSourceRepository(case.conn).reviewed_arrival_totals((), "2026-09-10") == {}
    db1_req_id = case.conn.execute("SELECT id FROM BatchMaterials WHERE batch_id='DB1'").fetchone()[0]
    case.conn.execute(
        "UPDATE BatchMaterials SET reviewed_batch_quantity=2, quantity_review_required=0 WHERE id=?",
        (db1_req_id,),
    )
    case.conn.executemany(
        "INSERT INTO BatchMaterialArrivals(requirement_id, arrival_date, quantity) VALUES (?, ?, ?)",
        [(db1_req_id, "2026-09-09", 1.25), (db1_req_id, "2026-09-12", 5.0)],
    )
    case.conn.commit()

    diag_calls = []
    orig_diag = MaterialReadiness.readiness_diagnostics

    def spy_diag(self, batch, day):
        diag_calls.append(batch["batch_id"])
        return orig_diag(self, batch, day)

    with monkeypatch.context() as mp_diag:
        mp_diag.setattr(MaterialReadiness, "readiness_diagnostics", spy_diag)
        mat_list = client.get(BASE, query_string={"category": "material"})
    assert mat_list.status_code == 200, mat_list.get_json()
    assert diag_calls == ["DB1"]
    mat_snap = mat_list.get_json()["meta"]["snapshot_ref"]
    mat_item = mat_list.get_json()["data"]["items"][0]
    mat_detail = client.get(
        f"{BASE}/items/{mat_item['item_ref']}",
        query_string={"category": "material", "snapshot_ref": mat_snap},
    )
    assert mat_detail.status_code == 200, mat_detail.get_json()
    mat_tran = client.post(
        f"{BASE}/items/{mat_item['item_ref']}/transition",
        json={
            "request_key": "r6-maj-1-db1-stream-guard",
            "write_token": mat_item["write_context"]["write_token"],
            "input": follow(),
        },
    )
    assert mat_tran.status_code == 200, mat_tran.get_json()

    # 批次分面（retain_stage2=False）走轻量 batch_status，不构造逐行展示字典。
    batch_status_calls = []
    orig_batch_status = MaterialReadiness.batch_status
    with monkeypatch.context() as mp_batch:
        mp_batch.setattr(
            MaterialReadiness,
            "readiness_diagnostics",
            lambda *_a, **_kw: pytest.fail("retain_stage2=False 不应调用 readiness_diagnostics"),
        )
        mp_batch.setattr(
            MaterialReadiness,
            "batch_status",
            lambda self, batch, day: (batch_status_calls.append(batch["batch_id"]), orig_batch_status(self, batch, day))[1],
        )
        facets, _ = WorkbenchBatchQueryService(case.conn, as_of=NOW).read_facets(batch_scope({}), "ready_status")
    assert facets["values"] == ["partial"]
    assert batch_status_calls == ["DB1"]

    # 2. 20 个待排批 × 100 条需求 × 26 次按周到料 = 52,000 条到料（超过 MAX_FACT_ROWS=50,000）。
    weekly_dates = [(date(2026, 6, 18) + timedelta(days=7 * wk)).isoformat() for wk in range(26)]
    assert sum(1 for d in weekly_dates if d <= "2026-09-10") == 13
    case.conn.executemany(
        "INSERT INTO Materials(material_id,name,unit,stock_qty) VALUES (?, 'WeekMat', 'kg', 100)",
        [(f"WM-{m_idx:03d}",) for m_idx in range(100)],
    )
    case.conn.executemany(
        "INSERT INTO Batches(batch_id,part_no,part_name,quantity,due_date,ready_status) "
        "VALUES (?,'DP1','Part',2,'2026-09-20','no')",
        [(f"PEND-W{b_idx:02d}",) for b_idx in range(20)],
    )
    case.conn.executemany(
        "INSERT INTO BatchMaterials(batch_id,material_id,required_qty,available_qty,ready_status) "
        "VALUES (?, ?, 20, 1, 'no')",
        [(f"PEND-W{b_idx:02d}", f"WM-{m_idx:03d}") for b_idx in range(20) for m_idx in range(100)],
    )
    pending_req_ids = [
        row[0]
        for row in case.conn.execute(
            "SELECT id FROM BatchMaterials WHERE batch_id LIKE 'PEND-W%' ORDER BY id ASC"
        ).fetchall()
    ]
    assert len(pending_req_ids) == 2000
    case.conn.executemany(
        "INSERT INTO BatchMaterialArrivals(requirement_id, arrival_date, quantity) VALUES (?, ?, 0.5)",
        [(req_id, wk_date) for req_id in pending_req_ids for wk_date in weekly_dates],
    )
    case.conn.commit()

    # 阶段 A：需求未复核时，默认 size=20 返回 200；首屏看板分类标记 unavailable 返回 200。
    unreviewed_page = client.get(BASE + "/analysis", query_string={"section": "material", "size": 20})
    assert unreviewed_page.status_code == 200, unreviewed_page.get_json()
    unreviewed_items = unreviewed_page.get_json()["data"]["pending"]["items"]
    assert len(unreviewed_items) == 20
    assert unreviewed_items[0]["requirements"][0]["ready_status"] == "no"
    assert unreviewed_items[0]["requirements"][0]["available_quantity"] == 1.0

    dash_over = client.get(BASE)
    assert dash_over.status_code == 200, dash_over.get_json()
    assert dash_over.get_json()["data"]["categories"]["material"]["state"] == "unavailable"

    # 阶段 B：先复核 2 批共 200 条需求，再复核全部 20 批共 2,000 条需求，默认 size=20 流式归约到料都返回 200，累计可用量精确为
    # 1 + 13 * 0.5 = 7.5；两档请求在真实请求连接上读到料表的 SELECT 条数相同，到料按整页需求集合归约，不逐条需求查询。
    sql_log = []

    def traced_connect(path):
        conn = connect(path)
        conn.set_trace_callback(sql_log.append)
        return conn

    traced_client = api(case, connect_factory=traced_connect)

    def reviewed_page(batch_pattern):
        case.conn.execute(
            "UPDATE BatchMaterials SET reviewed_batch_quantity=2, quantity_review_required=0 WHERE batch_id GLOB ?",
            (batch_pattern,),
        )
        case.conn.commit()
        sql_log.clear()
        page = traced_client.get(BASE + "/analysis", query_string={"section": "material", "size": 20})
        assert page.status_code == 200, page.get_json()
        items = page.get_json()["data"]["pending"]["items"]
        reviewed = [req for item in items for req in item["requirements"] if req["available_quantity"] == 7.5]
        arrival_selects = sum(1 for sql in sql_log if sql.lstrip().upper().startswith(("SELECT", "WITH"))
                              and re.search(r"\bBatchMaterialArrivals\b", sql, re.IGNORECASE))
        return items, len(reviewed), arrival_selects

    _, small_reviewed, small_selects = reviewed_page("PEND-W0[01]")
    reviewed_items, large_reviewed, large_selects = reviewed_page("PEND-W*")
    assert (small_reviewed, large_reviewed) == (200, 2000)
    assert small_selects > 0 and large_selects == small_selects, (small_selects, large_selects)
    assert len(reviewed_items) == 20
    first_req = reviewed_items[0]["requirements"][0]
    assert first_req["ready_status"] == "no" and first_req["available_quantity"] == 7.5
