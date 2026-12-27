"""一人多机在求解、正式采用、资源负荷、报表和降容重排中的口径。"""

import json
from datetime import datetime, timedelta

import pytest

from core.models.duration import HOUR_US
from core.models.schedule_plan_resolution import SchedulePlanResolution
from core.models.workbench_plan_scope import PlanReadScope
from core.services.report.report_engine import ReportEngine, utilization_report
from core.services.workbench.batch.pinning import WorkbenchBatchPinService
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.plan.queries import WorkbenchPlanQueryService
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
    token = candidate_adopt_preview(case, ref)
    result = candidate_adopt_service(case.conn).adopt(
        ref, token, f"multi-machine-adopt-{version}", CANDIDATE_ADOPT_INTENT
    )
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
