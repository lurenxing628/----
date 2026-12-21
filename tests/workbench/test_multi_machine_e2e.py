"""一人多机（K=2 合法双机并行排产、采用、报表/负荷满载、K=3→2 降容重排关键边对照与钉死预检真链路）Python+Go 联合测试。"""

from __future__ import annotations

import json
from datetime import date, datetime
from typing import Optional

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
from data.repositories.schedule_plan_query_repo import SchedulePlanQueryRepository, plan_time_span
from tests.workbench.run_candidate_adoption_support import adopt_public
from tests.workbench.run_candidate_support import BASE as RUN_BASE
from tests.workbench.run_candidate_support import api as run_api
from tests.workbench.run_jobs_support import (
    job_case as job_case,  # noqa: F401
)
from tests.workbench.run_jobs_support import (
    run_public,
)
from tools.dynamic_site_e2e.invariants import plan_invariants


def _add_machine_for_o1(case, machine_id: str) -> None:
    case.conn.execute("INSERT INTO Machines(machine_id, name) VALUES (?, ?)", (machine_id, f"Lathe {machine_id}"))
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES (?, 'T1')", (machine_id,))
    case.conn.execute("INSERT INTO OperatorMachine(operator_id, machine_id) VALUES ('O1', ?)", (machine_id,))


def _set_operator_capacity(case, operator_id: str, capacity: int) -> None:
    case.conn.execute(
        "UPDATE Operators SET max_concurrent_machines = ? WHERE operator_id = ?",
        (capacity, operator_id),
    )


def _add_downtime(case, machine_id: str, start: datetime, end: datetime) -> None:
    case.conn.execute(
        "INSERT INTO MachineDowntimes(machine_id, scope_type, scope_value, start_time, end_time, "
        "start_us, end_us, reason_code, status) VALUES (?, 'machine', ?, ?, ?, ?, ?, 'maintenance', 'active')",
        (
            machine_id,
            machine_id,
            start.strftime("%Y-%m-%d %H:%M:%S"),
            end.strftime("%Y-%m-%d %H:%M:%S"),
            datetime_to_us(start),
            datetime_to_us(end),
        ),
    )


def _plan_document(conn, plan_ref: str, *, range_start: Optional[str] = None, range_end: Optional[str] = None):
    reader = WorkbenchPlanQueryService(conn)
    with reader.read_snapshot() as ctx:
        loaded = reader.workspace(ctx, PlanReadScope(plan_ref, range_start, range_end))
    return loaded.project()


def test_k2_parallel_schedule_adopt_report_and_invariants(job_case):
    """K=2 人员同时看两台设备：合法双机并行排产 → 正式采用 → 算法指标/决策版本/动态验收不变量/占用负荷 50% & 100% / 报表 v2。"""
    case = job_case
    _add_machine_for_o1(case, "M2")
    _set_operator_capacity(case, "O1", 2)
    case.conn.execute(
        "UPDATE BatchOperations SET setup_us = ?, unit_us = 0, machine_id = 'M1', operator_id = 'O1' WHERE id = ?",
        (4 * HOUR_US, case.op_id),
    )
    case.batch("B2")
    case.operation(batch="B2", setup_us=4 * HOUR_US, unit_us=0, machine_id="M2", operator_id="O1")
    case.conn.commit()

    now = datetime(2026, 9, 10, 7, 0)
    settings = case.settings("B1", "B2", start_date="2026-09-10", end_date="2026-09-15")
    run_ref, cand_ref = run_public(case, settings, now=now, run_key="multi-k2-run-000001")

    store = CandidateStore(case.conn)
    cand_tasks = store.tasks(cand_ref)
    assert len(cand_tasks) == 2
    assert {(t["machine_id"], t["operator_id"], t["start_time"], t["end_time"]) for t in cand_tasks} == {
        ("M1", "O1", datetime(2026, 9, 10, 8, 0), datetime(2026, 9, 10, 12, 0)),
        ("M2", "O1", datetime(2026, 9, 10, 8, 0), datetime(2026, 9, 10, 12, 0)),
    }

    # 算法指标：2 台设备各占 4h / (K=2 * 4h 跨度) = 1.0 满载。
    saved_metrics = store.candidate(cand_ref)["artifact"]["metrics"]
    assert saved_metrics["operator_used_count"] == 1
    assert saved_metrics["operator_busy_hours_total"] == 8.0
    assert saved_metrics["operator_util_avg"] == 1.0

    # 决策接口版本契约：operator_util_avg 独立使用 decision-operator-util-v1，资源指标使用 decision-resource-v6。
    client = run_api(case)
    decision_resp = client.get(
        f"{RUN_BASE}/runs/{run_ref}/decision",
        query_string={"selected_candidate_ref": cand_ref},
    )
    assert decision_resp.status_code == 200, decision_resp.get_json()
    decision_data = decision_resp.get_json()["data"]
    defs_by_key = {row["key"]: row for row in decision_data["metric_definitions"]}
    assert defs_by_key["operator_util_avg"]["metric_version"] == "decision-operator-util-v1"
    assert defs_by_key["operator_utilization_ratio"]["metric_version"] == "decision-resource-v6"
    assert defs_by_key["makespan_hours"]["metric_version"] == "decision-preparation-v4"
    cand_entry = next(item for item in decision_data["candidates"] if item["candidate_ref"] == cand_ref)
    assert cand_entry["metrics"]["operator_util_avg"]["metric_version"] == "decision-operator-util-v1"
    assert cand_entry["metrics"]["operator_util_avg"]["value"] == 1.0

    # 正式采用为 v1。
    adopted = adopt_public(case, cand_ref, now=now, adopt_key="multi-k2-adopt-0001")
    plan_ref = adopted["plan_ref"]
    version = adopted["version"]
    assert version == 1

    # 正式计划工作台占用 + 动态验收不变量正反对照（K=2 放行，K=1 精确报超容）：
    # 1) 全天 08:00-16:00 班表：O1 机位容量 16h，占用 8h，占用率 50%，零冲突。
    day_doc = _plan_document(
        case.conn, plan_ref, range_start="2026-09-10T00:00:00", range_end="2026-09-11T00:00:00"
    )
    o1_ref = case.ref("operator", "O1")
    verdict = plan_invariants(day_doc["tasks"], operator_capacities={o1_ref: 2})
    assert verdict["segments"] == 2
    assert verdict["peak_operator_concurrency"] == 2
    with pytest.raises(RuntimeError, match="并发占用超出容量 1"):
        plan_invariants(day_doc["tasks"], operator_capacities={o1_ref: 1})

    o1_day = next(r for r in day_doc["projections"]["occupancy"]["resources"] if r["resource_ref"] == o1_ref)
    assert o1_day["available_hours"] == 16.0
    assert o1_day["available_occupied_hours"] == 8.0
    assert o1_day["utilization"] == 0.5
    assert o1_day["available_overlap_hours"] == 0.0
    assert o1_day["has_overlap"] is False
    assert o1_day["metric_version"] == "decision-resource-v6"

    # 2) 08:00-12:00 窗：O1 机位容量 8h，占用 8h，占用率 100% 满载，零冲突。
    half_doc = _plan_document(
        case.conn, plan_ref, range_start="2026-09-10T08:00:00", range_end="2026-09-10T12:00:00"
    )
    o1_half = next(r for r in half_doc["projections"]["occupancy"]["resources"] if r["resource_ref"] == o1_ref)
    assert o1_half["available_hours"] == 8.0
    assert o1_half["available_occupied_hours"] == 8.0
    assert o1_half["utilization"] == 1.0
    assert o1_half["available_overlap_hours"] == 0.0
    assert o1_half["has_overlap"] is False

    # 利用率报表（available_occupancy_v2，走 BitCalendarDays | BitPlanOccupancy）：O1 全天 50% 满载、零超容。
    engine = ReportEngine(case.conn)
    history_row = SchedulePlanQueryRepository(case.conn).get_history_row(version)
    assert history_row is not None
    resolution = SchedulePlanResolution(version=version, is_current_official=True, time_span=plan_time_span(history_row))
    report_facts = engine.utilization_facts(resolution, date(2026, 9, 10), date(2026, 9, 10))
    report = utilization_report(report_facts)
    assert report["metric_version"] == "available_occupancy_v2"
    o1_report = next(item for item in report["operators"] if item["operator_id"] == "O1")
    assert o1_report["capacity_hours"] == 16.0
    assert o1_report["hours"] == 8.0
    assert o1_report["utilization"] == 0.5
    assert o1_report["utilization_percent"] == 50.0
    assert o1_report["overlap_hours"] == 0.0


def test_k2_unsaturated_sequential_gantt_emits_no_operator_edge(job_case):
    """K=2 仅 1 台 [08:00,12:00) 接异机 [12:00,16:00)（M2 停机致顺延、O1 未达饱和 1 < 2）：甘特不产出虚假 operator 边。"""
    case = job_case
    _add_machine_for_o1(case, "M2")
    _set_operator_capacity(case, "O1", 2)
    _add_downtime(case, "M2", datetime(2026, 9, 10, 8, 0), datetime(2026, 9, 10, 12, 0))
    case.conn.execute(
        "UPDATE BatchOperations SET setup_us = ?, unit_us = 0, machine_id = 'M1', operator_id = 'O1' WHERE id = ?",
        (4 * HOUR_US, case.op_id),
    )
    case.batch("B2")
    case.operation(batch="B2", setup_us=4 * HOUR_US, unit_us=0, machine_id="M2", operator_id="O1")
    case.conn.commit()

    now = datetime(2026, 9, 10, 7, 0)
    settings = case.settings("B1", "B2", start_date="2026-09-10", end_date="2026-09-15")
    _, cand_ref = run_public(case, settings, now=now, run_key="multi-k2-unsat-0001")
    tasks = CandidateStore(case.conn).tasks(cand_ref)
    assert {(t["machine_id"], t["start_time"], t["end_time"]) for t in tasks} == {
        ("M1", datetime(2026, 9, 10, 8, 0), datetime(2026, 9, 10, 12, 0)),
        ("M2", datetime(2026, 9, 10, 12, 0), datetime(2026, 9, 10, 16, 0)),
    }
    adopted = adopt_public(case, cand_ref, now=now, adopt_key="multi-k2-unsat-ado1")
    edges_row = case.conn.execute(
        "SELECT critical_edges_json FROM ScheduleCriticalChain WHERE version = ?", (adopted["version"],)
    ).fetchone()
    critical_edges = json.loads(edges_row[0])
    assert not any(edge["edge_type"] == "operator" for edge in critical_edges), critical_edges


def test_k3_to_k2_downgrade_replan_s5_and_safe_adoption(job_case):
    """K=3 正式采用 3 机并行底盘 → 现场降容至 K=2 重排：A 卡报 locked_capacity_exceeded，B 卡两道 [08:00,12:00) 满载接第三道
    [12:00,16:00) 安全正式采用并在甘特真实产出 operator 饱和解除关键边。"""
    case = job_case
    _add_machine_for_o1(case, "M2")
    _add_machine_for_o1(case, "M3")
    _set_operator_capacity(case, "O1", 3)
    case.conn.execute(
        "UPDATE BatchOperations SET setup_us = ?, unit_us = 0, machine_id = 'M1', operator_id = 'O1' WHERE id = ?",
        (4 * HOUR_US, case.op_id),
    )
    case.batch("B2")
    case.operation(batch="B2", setup_us=4 * HOUR_US, unit_us=0, machine_id="M2", operator_id="O1")
    case.batch("B3")
    case.operation(batch="B3", setup_us=4 * HOUR_US, unit_us=0, machine_id="M3", operator_id="O1")
    case.conn.commit()

    now = datetime(2026, 9, 10, 7, 0)
    settings = case.settings("B1", "B2", "B3", start_date="2026-09-10", end_date="2026-09-15")
    _, v1_cand = run_public(case, settings, now=now, run_key="multi-k3-v1-run-001")
    store = CandidateStore(case.conn)
    v1_tasks = store.tasks(v1_cand)
    assert len(v1_tasks) == 3
    assert all(
        (t["start_time"], t["end_time"]) == (datetime(2026, 9, 10, 8, 0), datetime(2026, 9, 10, 12, 0))
        for t in v1_tasks
    )
    v1 = adopt_public(case, v1_cand, now=now, adopt_key="multi-k3-v1-adopt-1")
    assert v1["version"] == 1

    # 降容 K: 3 -> 2 后发起带底盘重排。
    _set_operator_capacity(case, "O1", 2)
    case.conn.commit()

    replan_run_ref, _ = run_public(case, settings, now=now, run_key="multi-k3-to-k2-run1")

    # 策略卡 A（原计划不动）因 S5 集合超容不可用，并给出 locked_capacity_exceeded 与看机上限 2 台提示。
    receipt = store.receipt(store.run(replan_run_ref))
    assert receipt is not None
    selection = receipt.selection
    card_a = selection["strategy_cards"]["insert_only"]
    assert card_a["available"] is False, card_a
    assert [c["code"] for c in card_a["conflicts"]] == ["locked_capacity_exceeded"], card_a["conflicts"]
    assert "人员 O1" in card_a["conflicts"][0]["message"]
    assert "同时看管 2 台设备" in card_a["conflicts"][0]["message"]

    # 推荐候选（B 卡）2 机并行 08:00-12:00 + 第 3 道 12:00-16:00，正式采用顺利通过 adoptOverlap。
    selected_cand_ref = next(
        c["candidate_ref"]
        for c in store.candidate_manifest(replan_run_ref)
        if c["strategy_role"] == "rush_minimal_shift"
    )
    replan_tasks = store.tasks(selected_cand_ref)
    assert sorted((t["start_time"], t["end_time"]) for t in replan_tasks) == [
        (datetime(2026, 9, 10, 8, 0), datetime(2026, 9, 10, 12, 0)),
        (datetime(2026, 9, 10, 8, 0), datetime(2026, 9, 10, 12, 0)),
        (datetime(2026, 9, 10, 12, 0), datetime(2026, 9, 10, 16, 0)),
    ]
    v2 = adopt_public(case, selected_cand_ref, now=now, adopt_key="multi-k3-to-k2-ado1")
    assert v2["version"] == 2

    # 甘特关键链：两道 [08:00,12:00) 满载接第三道 [12:00,16:00) 时真实产出 operator 饱和解除关键边。
    edges_row = case.conn.execute(
        "SELECT critical_edges_json FROM ScheduleCriticalChain WHERE version = ?", (v2["version"],)
    ).fetchone()
    critical_edges = json.loads(edges_row[0])
    op_edges = [edge for edge in critical_edges if edge["edge_type"] == "operator"]
    assert op_edges, critical_edges

    # 采用后正式计划全天零冲突：O1 机位容量 16h，占用 12h，占用率 75%。
    v2_doc = _plan_document(
        case.conn, v2["plan_ref"], range_start="2026-09-10T00:00:00", range_end="2026-09-11T00:00:00"
    )
    o1_v2 = next(r for r in v2_doc["projections"]["occupancy"]["resources"] if r["resource_ref"] == case.ref("operator", "O1"))
    assert o1_v2["available_hours"] == 16.0
    assert o1_v2["available_occupied_hours"] == 12.0
    assert o1_v2["utilization"] == 0.75
    assert o1_v2["has_overlap"] is False


def test_preflight_pinned_staggered_k3_to_k2_downgrade_blocker_contract(job_case):
    """真 SQLite + 真 Go 预检：O1 K=3 错时采用三批（M3 含 08:00-10:00 停机）→ 钉死三批 → 降容 K=2 →
    预检真实报出 locked_execution_resource_overlap、disposition_target 缺失且文案精确命中多机上限模板。"""
    case = job_case
    _add_machine_for_o1(case, "M2")
    _add_machine_for_o1(case, "M3")
    _set_operator_capacity(case, "O1", 3)
    _add_downtime(case, "M3", datetime(2026, 9, 10, 8, 0), datetime(2026, 9, 10, 10, 0))
    case.conn.execute(
        "UPDATE BatchOperations SET setup_us = ?, unit_us = 0, machine_id = 'M1', operator_id = 'O1' WHERE id = ?",
        (3 * HOUR_US, case.op_id),
    )
    case.batch("B2")
    case.operation(batch="B2", setup_us=4 * HOUR_US, unit_us=0, machine_id="M2", operator_id="O1")
    case.batch("B3")
    case.operation(batch="B3", setup_us=4 * HOUR_US, unit_us=0, machine_id="M3", operator_id="O1")
    case.conn.commit()

    now = datetime(2026, 9, 10, 7, 0)
    settings = case.settings("B1", "B2", "B3", start_date="2026-09-10", end_date="2026-09-15")
    _, v1_cand = run_public(case, settings, now=now, run_key="multi-pf-stagger-r1")
    v1_tasks = CandidateStore(case.conn).tasks(v1_cand)
    assert {(t["machine_id"], t["start_time"], t["end_time"]) for t in v1_tasks} == {
        ("M1", datetime(2026, 9, 10, 8, 0), datetime(2026, 9, 10, 11, 0)),
        ("M2", datetime(2026, 9, 10, 8, 0), datetime(2026, 9, 10, 12, 0)),
        ("M3", datetime(2026, 9, 10, 10, 0), datetime(2026, 9, 10, 14, 0)),
    }
    adopted = adopt_public(case, v1_cand, now=now, adopt_key="multi-pf-stagger-a1")
    assert adopted["version"] == 1

    # 钉死三批后将 O1 从 K=3 降容至 K=2。
    pin_svc = WorkbenchBatchPinService(case.conn)
    for idx, batch_code in enumerate(("B1", "B2", "B3"), 1):
        pinned = pin_svc.set_pin(
            case.ref("batch", batch_code),
            {"pinned": True},
            request_key=f"multi-pf-stagger-p{idx}",
        )
        assert pinned["result"] == "committed", pinned
    _set_operator_capacity(case, "O1", 2)
    case.conn.commit()

    prepared = PreflightService(case.conn).evaluate_input(
        settings, material_day=now.date().isoformat(), evaluated_at=now
    )
    overlaps = [item for item in prepared.blockers if item["code"] == "locked_execution_resource_overlap"]
    assert len(overlaps) == 1, prepared.blockers
    blocker = overlaps[0]
    assert "disposition_target" not in blocker, blocker
    assert "人员 O1已超过同时看管 2 台设备的上限。" in blocker["message"]
    assert "参与超限的占用中，有一段是其他保留安排（2026-09-10 08:00:00 至 2026-09-10 11:00:00）。" in blocker["message"]
    assert "在制续占" not in blocker["message"]
