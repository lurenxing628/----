"""一人多机在求解、正式采用、资源负荷、报表和降容重排中的口径。"""

import json
from datetime import datetime, timedelta
from fractions import Fraction

import pytest

from core.models.duration import HOUR_US
from core.models.schedule_plan_resolution import SchedulePlanResolution
from core.models.workbench_plan_scope import PlanReadScope
from core.models.workbench_report import ReportPage
from core.models.workbench_report_catalog import ReportCatalogScope
from core.services.report.report_engine import ReportEngine, downtime_report, utilization_report
from core.services.workbench.batch.pinning import WorkbenchBatchPinService
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.plan.queries import WorkbenchPlanQueryService
from core.services.workbench.report.catalog import (
    CATALOG_COLUMNS,
    CATALOG_SOURCE_KEYS,
    catalog_export_cohort,
    catalog_facts,
    catalog_workspace,
    project_catalog_facts,
)
from core.services.workbench.report.facts import WorkbenchReportFacts
from core.services.workbench.run.preflight import PreflightService
from core.shared.local_datetime import datetime_to_us
from core.shared.refs import new_ref
from data.repositories.schedule_plan_query_repo import SchedulePlanQueryRepository, plan_time_span
from tests.workbench.wb_run_support import (
    CANDIDATE_ADOPT_INTENT,
    RUN_NOW,
    SCHEDULING_BASE,
    candidate_adopt_preview,
    candidate_adopt_service,
    candidate_api,
    candidate_connect,
    compute,
    make_isolated_app,
    mount_route_client,
)
from tests.workbench.wb_run_support import (
    job_case as job_case,
)
from tools.dynamic_site_e2e.invariants import plan_invariants
from web.routes.workbench.dashboard import register_dashboard_routes

DAY = datetime(2026, 9, 10)
START = DAY.replace(hour=8)
NOON = DAY.replace(hour=12)
END = DAY.replace(hour=16)


def _setup(case, hours, *, downtime=None):
    """每批单独指定一台机器，共用 O1。第一批和 M1 已由 job_case 建好。"""
    conn = case.conn
    conn.execute("UPDATE Operators SET max_concurrent_machines=? WHERE operator_id='O1'", (len(hours),))
    conn.execute("UPDATE BatchOperations SET setup_us=?, unit_us=0 WHERE id=?", (hours[0] * HOUR_US, case.op_id))
    batches = ["B1"]
    for i, duration in enumerate(hours[1:], 2):
        machine, batch = f"M{i}", f"B{i}"
        conn.execute("INSERT INTO Machines(machine_id,name) VALUES (?,?)", (machine, f"Lathe {machine}"))
        conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES (?,'T1')", (machine,))
        conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O1',?)", (machine,))
        case.batch(batch)
        case.operation(batch, setup_us=duration * HOUR_US, unit_us=0, machine_id=machine)
        batches.append(batch)
    if downtime:
        machine, until = downtime
        conn.execute(
            "INSERT INTO MachineDowntimes(downtime_ref,machine_id,start_time,end_time,"
            "start_us,end_us,reason_code,status) VALUES (?,?,?,?,?,?,'maintenance','active')",
            (
                new_ref(),
                machine,
                START.isoformat(" "),
                until.isoformat(" "),
                datetime_to_us(START),
                datetime_to_us(until),
            ),
        )
    conn.commit()
    return case.settings(*batches, start_date=DAY.date().isoformat(), end_date="2026-09-15")


def _adopt(case, ref, version=1):
    candidate_adopt_preview(case, ref)
    result = candidate_adopt_service(case.conn).adopt(ref, f"multi-machine-adopt-{version}", CANDIDATE_ADOPT_INTENT)
    assert result["result"] == "committed", result
    plan = result["data"]["official_plan"]
    assert plan["version"] == version
    return plan["plan_ref"]


def _check_load(case, plan_ref, *, capacity, occupied, ratio, start=DAY, end=DAY + timedelta(days=1)):
    reader = WorkbenchPlanQueryService(case.conn)
    with reader.read_snapshot() as ctx:
        loaded = reader.workspace(ctx, PlanReadScope(plan_ref, start.isoformat(), end.isoformat()))
    doc = loaded.project()
    operator = case.ref("operator", "O1")
    row = next(r for r in doc["projections"]["occupancy"]["resources"] if r["resource_ref"] == operator)
    assert (row["available_hours"], row["available_occupied_hours"], row["utilization"]) == (capacity, occupied, ratio)
    assert row["available_overlap_hours"] == 0 and row["has_overlap"] is False
    assert row["metric_version"] == "decision-resource-v6"
    return doc["tasks"]


def _edge_types(conn, version):
    (edges,) = conn.execute(
        "SELECT critical_edges_json FROM ScheduleCriticalChain WHERE version=?", (version,)
    ).fetchone()
    return {e["edge_type"] for e in json.loads(edges)}


def test_k2_parallel_schedule_adopt_report_and_invariants(job_case):
    case = job_case
    run_ref, refs = compute(case, _setup(case, (4, 4)))
    ref = refs[0]
    store = CandidateStore(case.conn)
    assert sorted((t["machine_id"], t["operator_id"], t["start_time"], t["end_time"]) for t in store.tasks(ref)) == [
        ("M1", "O1", START, NOON),
        ("M2", "O1", START, NOON),
    ]
    metrics = store.candidate(ref)["artifact"]["metrics"]
    assert (metrics["operator_used_count"], metrics["operator_busy_hours_total"], metrics["operator_util_avg"]) == (
        1,
        8,
        1,
    )

    response = candidate_api(case).get(
        f"{SCHEDULING_BASE}/runs/{run_ref}/decision", query_string={"selected_candidate_ref": ref}
    )
    assert response.status_code == 200, response.get_json()
    data = response.get_json()["data"]
    versions = {d["key"]: d["metric_version"] for d in data["metric_definitions"]}
    assert versions["operator_util_avg"] == "decision-operator-util-v1"
    assert versions["operator_utilization_ratio"] == "decision-resource-v6"
    assert versions["makespan_hours"] == "decision-preparation-v4"
    candidate = next(c for c in data["candidates"] if c["candidate_ref"] == ref)
    util = candidate["metrics"]["operator_util_avg"]
    assert util["metric_version"] == versions["operator_util_avg"] and util["value"] == 1

    plan = _adopt(case, ref)
    tasks = _check_load(case, plan, capacity=16, occupied=8, ratio=0.5)
    _check_load(case, plan, capacity=8, occupied=8, ratio=1, start=START, end=NOON)
    operator = case.ref("operator", "O1")
    verdict = plan_invariants(tasks, operator_capacities={operator: 2})
    assert verdict["segments"] == 2 and verdict["peak_operator_concurrency"] == 2
    with pytest.raises(RuntimeError, match="并发占用超出容量 1"):
        plan_invariants(tasks, operator_capacities={operator: 1})

    client = mount_route_client(
        make_isolated_app(__name__), "dashboard", register_dashboard_routes, lambda: candidate_connect(case.path)
    )
    response = client.get(
        "/api/workbench/v1/dashboard/analysis", query_string={"section": "resource_days", "resource_ref": operator}
    )
    assert response.status_code == 200, response.get_json()
    (day,) = response.get_json()["data"]["resources"][0]["days"]
    assert (day["operation_count"], day["available_hours"], day["occupied_hours"], day["overlap_hours"]) == (2, 8, 8, 0)

    history = SchedulePlanQueryRepository(case.conn).get_history_row(1)
    resolution = SchedulePlanResolution(version=1, is_current_official=True, time_span=plan_time_span(history))
    facts = ReportEngine(case.conn).utilization_facts(resolution, DAY.date(), DAY.date())
    report = utilization_report(facts)
    assert report["metric_version"] == "available_occupancy_v2"
    row = next(r for r in report["operators"] if r["operator_id"] == "O1")
    assert (row["capacity_hours"], row["hours"], row["overlap_hours"]) == (16, 8, 0)
    assert row["utilization"] == 0.5
    assert row["utilization_percent"] == 50


def test_k2_unsaturated_sequential_gantt_emits_no_operator_edge(job_case):
    case = job_case
    _, refs = compute(case, _setup(case, (4, 4), downtime=("M2", NOON)))
    tasks = CandidateStore(case.conn).tasks(refs[0])
    assert sorted((t["machine_id"], t["start_time"], t["end_time"]) for t in tasks) == [
        ("M1", START, NOON),
        ("M2", NOON, END),
    ]
    _adopt(case, refs[0])
    assert "operator" not in _edge_types(case.conn, 1)


def test_k3_to_k2_downgrade_replan_s5_and_safe_adoption(job_case):
    case = job_case
    settings = _setup(case, (4, 4, 4))
    _, refs = compute(case, settings)
    store = CandidateStore(case.conn)
    assert [(t["start_time"], t["end_time"]) for t in store.tasks(refs[0])] == [(START, NOON)] * 3
    _adopt(case, refs[0])

    case.conn.execute("UPDATE Operators SET max_concurrent_machines=2 WHERE operator_id='O1'")
    case.conn.commit()
    run_ref, _ = compute(case, settings, key="multi-machine-replan-1")
    receipt = store.receipt(store.run(run_ref))
    card = receipt.selection["strategy_cards"]["insert_only"]
    assert card["available"] is False
    (conflict,) = card["conflicts"]
    assert conflict["code"] == "locked_capacity_exceeded"
    assert "人员 O1" in conflict["message"] and "同时看管 2 台设备" in conflict["message"]

    ref = next(
        c["candidate_ref"] for c in store.candidate_manifest(run_ref) if c["strategy_role"] == "rush_minimal_shift"
    )
    assert sorted((t["start_time"], t["end_time"]) for t in store.tasks(ref)) == [
        (START, NOON),
        (START, NOON),
        (NOON, END),
    ]
    plan = _adopt(case, ref, version=2)
    assert "operator" in _edge_types(case.conn, 2)
    _check_load(case, plan, capacity=16, occupied=12, ratio=0.75)


def test_preflight_pinned_staggered_k3_to_k2_downgrade_blocker_contract(job_case):
    case = job_case
    settings = _setup(case, (3, 4, 4), downtime=("M3", DAY.replace(hour=10)))
    _, refs = compute(case, settings)
    tasks = CandidateStore(case.conn).tasks(refs[0])
    assert sorted((t["machine_id"], t["start_time"], t["end_time"]) for t in tasks) == [
        ("M1", START, DAY.replace(hour=11)),
        ("M2", START, NOON),
        ("M3", DAY.replace(hour=10), DAY.replace(hour=14)),
    ]
    _adopt(case, refs[0])

    pin = WorkbenchBatchPinService(case.conn)
    for code in ("B1", "B2", "B3"):
        result = pin.set_pin(case.ref("batch", code), {"pinned": True}, request_key=f"multi-machine-pin-{code}")
        assert result["result"] == "committed"
    case.conn.execute("UPDATE Operators SET max_concurrent_machines=2 WHERE operator_id='O1'")
    case.conn.commit()

    prepared = PreflightService(case.conn).evaluate_input(
        settings, material_day=DAY.date().isoformat(), evaluated_at=RUN_NOW
    )
    (blocker,) = [b for b in prepared.blockers if b["code"] == "locked_execution_resource_overlap"]
    assert "disposition_target" not in blocker
    assert "人员 O1已超过同时看管 2 台设备的上限。" in blocker["message"]
    assert "其他保留安排（2026-09-10 08:00:00 至 2026-09-10 11:00:00）" in blocker["message"]
    assert "在加工继续占机" not in blocker["message"]


def test_report_catalog_exact_sorting_across_overdue_utilization_and_downtime(job_case):
    """P02/F12: 报表中心超期/利用率/停机目录在公开显示小数位相同下仍按精确微秒/Fraction 排序，且分页与导出升降序一致。"""
    case = job_case
    conn = case.conn
    # 求解前设合法工时（B1=3600s、B2=3601s）与前一日交期（2026-09-09），经真实求解并采用为正式计划：
    # - 利用率：M1 占 3600s (12.500000%)，M2 占 3601s (12.503472%)，容量同为 8h，公开 utilization_percent 同显 12.5%
    # - 超期：两批同交期 2026-09-09（截止 09-10 00:00:00），B1 09:00:00 完工（9h0s），B2 09:00:01 完工（9h1s），公开 delay_hours 同显 9.0
    settings = _setup(case, (1, 1))
    conn.execute("UPDATE BatchOperations SET setup_us=?, unit_us=0 WHERE batch_id='B1'", (3600 * 1_000_000,))
    conn.execute("UPDATE BatchOperations SET setup_us=?, unit_us=0 WHERE batch_id='B2'", (3601 * 1_000_000,))
    conn.execute("UPDATE Batches SET due_date='2026-09-09' WHERE batch_id IN ('B1', 'B2')")
    conn.commit()

    _, refs = compute(case, settings)
    plan_ref = _adopt(case, refs[0], version=1)

    history = SchedulePlanQueryRepository(conn).get_history_row(1)
    resolution = SchedulePlanResolution(version=1, is_current_official=True, time_span=plan_time_span(history))
    util_raw = ReportEngine(conn).utilization_facts(resolution, DAY.date(), DAY.date())
    util_rep = utilization_report(util_raw)
    for row in util_rep["machines"] + util_rep["operators"]:
        assert not any(isinstance(v, Fraction) for v in row.values()), row

    reader = WorkbenchReportFacts(conn)
    as_of = datetime(2026, 9, 12, 12, 0, 0)

    def _run_catalog(kind, sort_field, direction):
        scope = ReportCatalogScope(
            kind=kind,
            plan_ref=plan_ref,
            window_date_from=DAY.date().isoformat() if kind != "overdue" else None,
            window_date_to=DAY.date().isoformat() if kind != "overdue" else None,
        )
        with reader.read_snapshot(CATALOG_SOURCE_KEYS[kind]) as snap:
            loaded = catalog_facts(
                reader,
                snap.plan_context,
                scope,
                revisions=snap.revisions,
            )
        projected = project_catalog_facts(loaded)
        page = ReportPage(
            number=1,
            size=50,
            sort=sort_field,
            direction=direction,
            allowed=tuple(k for k, _ in CATALOG_COLUMNS[kind]),
        )
        ws = catalog_workspace(projected, page, as_of=as_of)
        _meta, ordered, _cnt = catalog_export_cohort(projected, page, as_of=as_of)
        return ws["rows"], ordered

    # 1) 利用率报表（核完利用率后再录停机，确保 M1/M2 可用工时同为 8h）：升降序在页面与导出均按精确 Fraction 排序
    for direction, expected in (("desc", ["M2", "M1"]), ("asc", ["M1", "M2"])):
        util_rows, util_export = _run_catalog("utilization", "utilization_percent", direction)
        util_machines = [r for r in util_rows if r["resource_kind"] == "machine"]
        util_export_machines = [r for r in util_export if r["resource_kind"] == "machine"]
        assert [r["resource_label"].split()[0] for r in util_machines] == expected
        assert [r["resource_label"].split()[0] for r in util_export_machines] == expected
        assert util_machines[0]["utilization_percent"] == util_machines[1]["utilization_percent"] == 12.5

    # 2) 超期报表（沿用真实求解并采用的同一正式计划）：升降序在页面与导出均按精确微秒延迟排序
    for direction, expected in (("desc", ["B2", "B1"]), ("asc", ["B1", "B2"])):
        ov_rows, ov_export = _run_catalog("overdue", "delay_hours", direction)
        assert [r["batch_label"] for r in ov_rows] == expected
        assert [r["batch_label"] for r in ov_export] == expected
        assert ov_rows[0]["delay_hours"] == ov_rows[1]["delay_hours"] == 9.0

    # 3) 停机报表：M1 停机 3601s (->1.00h)，M2 停机 3615s (->1.00h)，公开行不含 Fraction，升降序在页面与导出均按精确微秒排序
    for machine, sec in (("M1", 3601), ("M2", 3615)):
        dt_end = START + timedelta(seconds=sec)
        conn.execute(
            "INSERT INTO MachineDowntimes(downtime_ref,machine_id,start_time,end_time,"
            "start_us,end_us,reason_code,status) VALUES (?,?,?,?,?,?,'maintenance','active')",
            (
                new_ref(),
                machine,
                START.isoformat(" "),
                dt_end.isoformat(" "),
                datetime_to_us(START),
                datetime_to_us(dt_end),
            ),
        )
    conn.commit()
    dt_raw = ReportEngine(conn).downtime_facts(resolution, DAY.date(), DAY.date())
    dt_rep = downtime_report(dt_raw)
    for row in dt_rep["machines"]:
        assert not any(isinstance(v, Fraction) for v in row.values()), row

    for direction, expected in (("desc", ["M2", "M1"]), ("asc", ["M1", "M2"])):
        dt_rows, dt_export = _run_catalog("downtime", "downtime_hours", direction)
        assert [r["resource_label"].split()[0] for r in dt_rows] == expected
        assert [r["resource_label"].split()[0] for r in dt_export] == expected
        assert dt_rows[0]["downtime_hours"] == dt_rows[1]["downtime_hours"] == 1.0
