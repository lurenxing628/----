"""暂停转机后算法资源账与决策页资源账源头统一回归测试。"""

from __future__ import annotations

import csv
import io
from contextlib import nullcontext
from datetime import datetime

from openpyxl import load_workbook

from core.algorithm_contracts.resource_occupancy import ResourceOccupancy
from core.algorithm_contracts.types import OpForScheduleAlgo, ScheduleResult
from core.algorithms.evaluation import compute_metrics
from core.algorithms.evaluation_completion import prepare_evaluation_context
from core.models.batch import Batch
from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.decision_metrics import metric_definitions
from core.services.workbench.facts.resource_projection import ResourceTaskIndex
from core.services.workbench.run.candidate_adoption import WorkbenchRunCandidateAdoptionService
from core.services.workbench.run.decision_source import DecisionSource
from core.services.workbench.run.preflight import PreflightService
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests._support.gantt_current_js import run_current_js
from tests.workbench.run_candidate_adoption_support import INTENT as CANDIDATE_INTENT
from tests.workbench.run_candidate_support import BASE as RUN_BASE
from tests.workbench.run_candidate_support import api as run_api
from tests.workbench.run_jobs_support import service as run_service
from tests.workbench.trial_support import (
    batch_command,
    change,
    changed,
    create,
    read_draft,
    report_internal,
    run_and_adopt,
    save_scenario,
    written_draft,
)
from tests.workbench.trial_support import trial_case as trial_case  # noqa: F401
from web.read_cache import get_read_cache
from web.routes.workbench.preflight import admit_preflight_input_token, issue_preflight_input_token
from web.routes.workbench.write_context import admit_write_context, issue_write_context


def _op_ref(conn, op_id: int) -> str:
    row = conn.execute("SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(op_id),)).fetchone()
    assert row is not None
    return str(row["ref"])


def _run_public(case, settings, *, now: datetime, run_key: str, allow_partial: bool = False):
    prepared = PreflightService(case.conn).evaluate_input(settings, material_day=now.date().isoformat(), evaluated_at=now)
    assert prepared.data["blockers"] == [], prepared.data["blockers"]
    input_ref = issue_preflight_input_token(prepared)[0]
    svc = run_service(case.conn, clock=lambda: now)
    prev = svc.preview(admit_preflight_input_token(input_ref), now=now)
    assert prev["write_context"]["capabilities"]["scheduling.run"] is True, prev["write_context"]
    accepted = svc.accept(input_ref, prev["write_context"]["write_token"], run_key)
    result = WorkbenchRunWorker(case.conn, clock=lambda: now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    allowed = ("complete", "partial") if allow_partial else ("complete",)
    assert result is not None and result["state"] in allowed and result["candidates"], result
    return accepted["run_ref"], result["candidates"][0]["candidate_ref"]


def _adopt_public(case, cand_ref: str, *, now: datetime, adopt_key: str):
    adopter = WorkbenchRunCandidateAdoptionService(
        case.conn, integration_enabled=True, context_factory=issue_write_context,
        context_admitter=admit_write_context, clock=lambda: now,
    )
    preview = adopter.preview(cand_ref)
    assert preview["validation"]["can_adopt"], preview["validation"]
    adopted = adopter.adopt(cand_ref, preview["write_context"]["write_token"], adopt_key, CANDIDATE_INTENT)
    assert adopted["result"] == "committed", adopted
    return adopted["data"]["official_plan"]


def _report_public(case, version: int, op_id: int, qty: int, start: str, end: str, hours: float, machine: str, operator: str):
    res = case.command(
        "create", case.task(version, op_id),
        case.values(qty, actual_start=start, actual_end=end, effective_processing_hours=hours,
                    actual_machine_ref=case.ref("machine", machine), actual_operator_ref=case.ref("operator", operator)),
    )
    assert res["result"] == "committed", res


def _decision_data(case, run_ref: str, cand_ref: str):
    client, _ = run_api(case)
    resp = client.get(f"{RUN_BASE}/runs/{run_ref}/decision", query_string={"selected_candidate_ref": cand_ref})
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()["data"]
    cand = next(item for item in data["candidates"] if item["candidate_ref"] == cand_ref)
    return data, cand


def test_paused_remainder_machine_switch_aligns_algorithm_and_decision_resource_metrics(trial_case):
    """正式版采用 -> 公开报工在 M2/O2 做 2h -> 公开登记暂停 -> 重排在 M1/O1 排余下 4h：
    算法指标与同卡决策页资源账一致给出两机两人、设备与人员忙时各 6h。"""
    case = trial_case
    batch_command(case, "B1", quantity=6)
    t_adopt, t_pause = datetime(2026, 9, 10, 7, 0), datetime(2026, 9, 10, 10, 0)
    settings = case.settings("B1", start_date="2026-09-10", end_date="2026-09-20")

    _, v1_cand = _run_public(case, settings, now=t_adopt, run_key="paused-metrics-v1-run-0001")
    v1 = _adopt_public(case, v1_cand, now=t_adopt, adopt_key="paused-metrics-v1-adopt-0001")
    _report_public(case, v1["version"], case.op_id, 2, "2026-09-10T08:00:00", "2026-09-10T10:00:00", 2.0, "M2", "O2")

    paused = WorkbenchExecutionProgressService(case.conn, clock=lambda: t_pause).register_pause(
        _op_ref(case.conn, case.op_id),
        {"reason": "让机转产", "declared_operator": "班长"},
        request_key="paused-metrics-pause-00001",
    )
    assert paused["result"] == "committed", paused

    run_ref, cand_ref = _run_public(case, settings, now=t_pause, run_key="paused-metrics-v2-run-0001")
    store = CandidateStore(case.conn)
    assert [(t["machine_id"], t["operator_id"], t["start_time"], t["end_time"]) for t in store.tasks(cand_ref)] == [
        ("M1", "O1", datetime(2026, 9, 10, 10, 0), datetime(2026, 9, 10, 14, 0)),
    ]

    saved_metrics = store.candidate(cand_ref)["artifact"]["metrics"]
    for key, expected in (
        ("machine_used_count", 2),
        ("operator_used_count", 2),
        ("machine_busy_hours_total", 6.0),
        ("operator_busy_hours_total", 6.0),
        ("makespan_internal_hours", 6.0),
        ("machine_util_avg", 0.5),
        ("operator_util_avg", 0.5),
    ):
        assert saved_metrics[key] == expected, (key, saved_metrics[key])

    data, cand = _decision_data(case, run_ref, cand_ref)
    for key, expected in (
        ("machine_used_count", 2),
        ("operator_used_count", 2),
        ("machine_busy_hours_total", 6.0),
        ("operator_busy_hours_total", 6.0),
        ("machine_used_resource_count", 2),
        ("operator_used_resource_count", 2),
        ("machine_occupied_hours", 6.0),
        ("operator_occupied_hours", 6.0),
        ("machine_summed_load_hours", 6.0),
        ("operator_summed_load_hours", 6.0),
    ):
        assert cand["metrics"][key]["value"] == expected, (key, cand["metrics"][key])
    assert set(data["resource_cohort"]["machine_refs"]) == {case.ref("machine", "M1"), case.ref("machine", "M2")}
    assert set(data["resource_cohort"]["operator_refs"]) == {case.ref("operator", "O1"), case.ref("operator", "O2")}


def test_trial_task_occupancy_carries_its_paused_history_segment_on_another_machine(trial_case):
    """R11-A6：正式版采用 -> 公开报工在 M2/O2 做 08–10 两件 -> 公开登记暂停 -> 重排把余下 4h 排在 M1/O1 10–14，从这份候选
    建试调。整道选定安排在 M1，任务的 ``occupancy`` 按开始顺序交出当前侧两段：M2 上的历史实占段与 M1 上的余段预约，格式同
    任务起止；保存、重开同形。用真实投影渲染试调甘特：「原显示范围」按 M2 筛、或时间窗只覆盖历史段，都只显示这道工序；按没有
    占用的 M3 筛则不显示。R12-A3：建稿后 M2/O2 改名，再把余段改排到 M2/O2：占用两段都在 M2，卡片槽位是草稿现场名、保存锁定名，
    重开同形；原安排侧是候选归档名，并带原侧安排号。"""
    case = trial_case
    batch_command(case, "B1", quantity=6)
    t_adopt, t_pause = datetime(2026, 9, 10, 7, 0), datetime(2026, 9, 10, 10, 0)
    settings = case.settings("B1", start_date="2026-09-10", end_date="2026-09-20")
    _, v1_cand = _run_public(case, settings, now=t_adopt, run_key="a6-occupancy-v1-run-0001")
    v1 = _adopt_public(case, v1_cand, now=t_adopt, adopt_key="a6-occupancy-v1-adopt-0001")
    _report_public(case, v1["version"], case.op_id, 2, "2026-09-10T08:00:00", "2026-09-10T10:00:00", 2.0, "M2", "O2")
    paused = WorkbenchExecutionProgressService(case.conn, clock=lambda: t_pause).register_pause(
        _op_ref(case.conn, case.op_id), {"reason": "让机转产", "declared_operator": "班长"},
        request_key="a6-occupancy-pause-00001",
    )
    assert paused["result"] == "committed", paused
    _, cand_ref = _run_public(case, settings, now=t_pause, run_key="a6-occupancy-v2-run-0001")
    draft = create(case, {"base": {"candidate_ref": cand_ref}}, key="a6-occupancy-create-0001")
    saved = save_scenario(case.conn, draft, "A6 occupancy", "a6-occupancy-save-000001")
    m1, m2, m3 = (case.ref("machine", code) for code in ("M1", "M2", "M3"))
    o1, o2 = case.ref("operator", "O1"), case.ref("operator", "O2")
    for data in (draft, saved):
        task, = data["tasks"]
        assert (task["machine_ref"], task["start"], task["end"]) == (m1, "2026-09-10T10:00:00", "2026-09-10T14:00:00")
        assert task["occupancy"] == [
            {"start": "2026-09-10T08:00:00", "end": "2026-09-10T10:00:00", "machine_ref": m2, "operator_ref": o2},
            {"start": "2026-09-10T10:00:00", "end": "2026-09-10T14:00:00", "machine_ref": m1, "operator_ref": o1},
        ], task
    case.conn.execute("UPDATE Machines SET name='Lathe 2 改' WHERE machine_id='M2'")
    case.conn.execute("UPDATE Operators SET name='Operator 2 改' WHERE operator_id='O2'")
    case.conn.commit()
    moved = changed(case, read_draft(case.conn, draft["draft_ref"]), start="2026-09-10T10:00:00", machine="M2",
                    operator="O2", key="a3-occupancy-move-000001")
    moved_saved = save_scenario(case.conn, moved, "A3 names", "a3-occupancy-save-000001")
    for data in (moved, moved_saved):
        task, = data["tasks"]
        assert [(seg["machine_ref"], seg["operator_ref"]) for seg in task["occupancy"]] == [(m2, o2)] * 2, task["occupancy"]
        assert (task["machine_label"], task["operator_label"]) == ("Lathe 2 改", "Operator 2 改")
        original = task["original"]
        assert (original["row_ref"], original["machine_label"], original["operator_label"]) == (
            draft["tasks"][0]["source_row_ref"], "Lathe 1", "Operator 1")
    scopes = [{"resource_type": "machine", "resource_ref": m2},
              {"range_start": "2026-09-10T08:00:00", "range_end": "2026-09-10T09:00:00"},
              {"resource_type": "machine", "resource_ref": m3}]
    shown = run_current_js(r"""
const TrialGantt = h.module('TrialGantt.jsx').default;
h.runtime.history = {state: null};
const shown = scope => [...new Set(h.walk(h.render(TrialGantt, {data: {...sourceData.data, scope}, selected: null, onSelect() {},
  detailsOpen: false, onToggleDetails() {}})).filter(node => node.type === 'div' && node.props['data-trial-task'] !== undefined)
  .map(node => node.props['data-trial-task']))];
return sourceData.scopes.map(shown);
""", {"data": draft, "scopes": scopes})["result"]
    assert shown == [[draft["tasks"][0]["task_ref"]]] * 2 + [[]]


def test_trial_reservation_and_its_later_report_sharing_one_occupancy_are_one_conflict(trial_case):
    """R12-A5：真实排产采用后 B1 在 M1 08–11、B2 在 M1 11–14；建试调把 B1 改到 M1 10–13，之后 B2 在 M1 11–14 真实报完工。
    B2 当前侧的普通预约与这条报工是同一次物理占用：草稿、保存回包、重开都只与 B1 冲突一次，冲突明细也只有 1 条。"""
    case = trial_case
    case.batch("B2")
    held = case.operation("B2", setup_hours=0, unit_hours=1)
    case.conn.commit()
    _, v1 = run_and_adopt(case, "a5-witness", "B1", "B2", start_date="2026-09-09", evaluated_at=datetime(2026, 9, 9, 7))
    draft = create(case, {"base": {"plan_ref": v1["plan_ref"]}}, key="a5-witness-create-0001")
    assert [(task["batch_id"], task["start"], task["end"]) for task in draft["tasks"]] == [
        ("B1", "2026-09-09T08:00:00", "2026-09-09T11:00:00"), ("B2", "2026-09-09T11:00:00", "2026-09-09T14:00:00")]
    change(case, draft, start="2026-09-09T10:00:00", machine="M1", operator="O1", key="a5-witness-move-00001")
    report_internal(case, v1["version"], held, 3, start="2026-09-09T11:00:00", end="2026-09-09T14:00:00", hours=3.0,
                    machine="M1", operator="O1")
    reread = read_draft(case.conn, draft["draft_ref"])
    saved = save_scenario(case.conn, reread, "A5 witness", "a5-witness-save-00001")
    for data in (reread, saved):
        moved, held_task = data["tasks"]
        assert (moved["start"], moved["end"]) == ("2026-09-09T10:00:00", "2026-09-09T13:00:00")
        assert [(seg["start"], seg["end"]) for seg in held_task["occupancy"]] == [
            ("2026-09-09T11:00:00", "2026-09-09T14:00:00")] * 2, held_task["occupancy"]
        after = data["comparison"]["changeover_common"]["after"]
        conflicts = [item for item in after["issues"] if item["code"] == "arrangement_conflict"]
        assert after["conflict"] is True and after["conflict_count"] == len(conflicts) == 1, after
        assert (conflicts[0]["previous_operation_ref"], conflicts[0]["next_operation_ref"]) == (
            moved["operation_ref"], held_task["operation_ref"])


def test_outside_closed_out_history_gives_changeover_context_without_inflating_busy_hours(trial_case):
    """对照①：范围外已结案背景历史段仍只提供换型前序，不混入本候选设备数、人员数与忙时。"""
    case = trial_case
    case.conn.executescript("""
        INSERT INTO OpTypes(op_type_id, name) VALUES ('T2', 'Milling');
        INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('M1', 'T2');
        INSERT INTO OperatorSkill(operator_id, op_type_id) VALUES ('O1', 'T1'), ('O1', 'T2'), ('O3', 'T1');
    """)
    case.batch("B2", quantity=3)
    case.batch("B3", quantity=2)
    case.operation("B2", op_type_id="T2", op_type_name="Milling", machine_id="M1", operator_id="O1", unit_hours=1)
    b3 = case.operation("B3", op_type_id="T1", op_type_name="Turning", machine_id="M3", operator_id="O3", unit_hours=1)
    case.conn.commit()
    t0, t1 = datetime(2026, 9, 10, 7, 0), datetime(2026, 9, 10, 10, 0)

    _, v1_cand = _run_public(case, case.settings("B1", "B2", "B3", start_date="2026-09-10", end_date="2026-09-20"), now=t0, run_key="outside-hist-v1-run-0001")
    v1 = _adopt_public(case, v1_cand, now=t0, adopt_key="outside-hist-v1-adopt-0001")
    _report_public(case, v1["version"], case.op_id, 3, "2026-09-10T08:00:00", "2026-09-10T10:00:00", 2.0, "M1", "O1")
    _report_public(case, v1["version"], b3, 2, "2026-09-10T08:00:00", "2026-09-10T10:00:00", 2.0, "M3", "O3")

    _, v2_cand = _run_public(case, case.settings("B2", start_date="2026-09-11", end_date="2026-09-20"), now=t1, run_key="outside-hist-v2-run-0001")
    _adopt_public(case, v2_cand, now=t1, adopt_key="outside-hist-v2-adopt-0001")

    _, v3_cand = _run_public(case, case.settings("B2", start_date="2026-09-10", end_date="2026-09-20"), now=t1, run_key="outside-hist-v3-run-0001")
    metrics = CandidateStore(case.conn).candidate(v3_cand)["artifact"]["metrics"]
    assert metrics["changeover_count"] == 1
    assert (metrics["machine_used_count"], metrics["operator_used_count"]) == (1, 1)
    assert (metrics["machine_busy_hours_total"], metrics["operator_busy_hours_total"]) == (3.0, 3.0)


def test_partial_result_omitting_paused_remainder_excludes_its_historical_busy_hours():
    """对照②：部分解未排出暂停工序余段时，其历史段不计入该部分解的设备数、人员数与忙时。"""
    batches = {"B1": Batch(batch_id="B1", part_no="P1", quantity=6), "B2": Batch(batch_id="B2", part_no="P1", quantity=2)}
    op1 = OpForScheduleAlgo(101, "OP1", "B1", None, 1, "T1", "Turning", "internal", "M1", "O1", None, 0.0, 1.0, None, None, None, None)
    op2 = OpForScheduleAlgo(102, "OP2", "B2", None, 1, "T2", "Milling", "internal", "M1", "O1", None, 0.0, 1.0, None, None, None, None)
    prepared = prepare_evaluation_context(batches=batches, expected_operations=[op1, op2], seed_results=[])
    paused_history = (
        ResourceOccupancy(101, "T1", "Turning", datetime(2026, 9, 10, 8), datetime(2026, 9, 10, 10), "M2", "O2"),
    )
    b2_row = ScheduleResult(102, "OP2", "B2", 1, "M1", "O1", datetime(2026, 9, 10, 10), datetime(2026, 9, 10, 12), op_type_id="T2", op_type_name="Milling")

    partial = compute_metrics(
        [b2_row],
        prepared=prepared,
        failure_details=[{"op_id": 101, "batch_id": "B1", "reason": "unscheduled"}],
        seed_occupancies_by_op_id={},
        historical_occupancies=paused_history,
    )
    assert (partial.machine_used_count, partial.operator_used_count) == (1, 1)
    assert (partial.machine_busy_hours_total, partial.operator_busy_hours_total) == (2.0, 2.0)
    assert partial.makespan_internal_hours == 2.0

    b1_rem = ScheduleResult(101, "OP1", "B1", 1, "M1", "O1", datetime(2026, 9, 10, 12), datetime(2026, 9, 10, 16), op_type_id="T1", op_type_name="Turning")
    complete = compute_metrics(
        [b2_row, b1_rem],
        prepared=prepared,
        failure_details=[],
        seed_occupancies_by_op_id={},
        historical_occupancies=paused_history,
    )
    assert (complete.machine_used_count, complete.operator_used_count) == (2, 2)
    assert (complete.machine_busy_hours_total, complete.operator_busy_hours_total) == (8.0, 8.0)
    assert complete.makespan_internal_hours == 8.0


def test_continuation_and_completed_seeds_count_historical_segments_exactly_once(trial_case):
    """对照③：在制续占种子与完工执行种子的历史段走原有 seed_occupancies_by_op_id，每段恰计一次不双计。"""
    case = trial_case
    batch_command(case, "B1", quantity=6)
    case.batch("B2", quantity=2)
    case.batch("B3", quantity=2)
    b2 = case.operation("B2", machine_id="M3", operator_id="O3", unit_hours=1)
    case.operation("B3", machine_id="M1", operator_id="O1", unit_hours=1)
    case.conn.commit()
    t0, t_eval = datetime(2026, 9, 10, 7, 0), datetime(2026, 9, 10, 11, 0)
    settings = case.settings("B1", "B2", "B3", start_date="2026-09-10", end_date="2026-09-20")

    _, v1_cand = _run_public(case, settings, now=t0, run_key="seed-once-v1-run-0001")
    v1 = _adopt_public(case, v1_cand, now=t0, adopt_key="seed-once-v1-adopt-0001")
    _report_public(case, v1["version"], case.op_id, 2, "2026-09-10T08:00:00", "2026-09-10T10:00:00", 2.0, "M2", "O2")
    _report_public(case, v1["version"], b2, 2, "2026-09-10T08:00:00", "2026-09-10T10:00:00", 2.0, "M3", "O3")

    eta = WorkbenchExecutionProgressService(case.conn, clock=lambda: t_eval).set_finish_estimate(
        _op_ref(case.conn, case.op_id),
        {"estimated_finish_at": "2026-09-10T14:00:00", "declared_operator": "班长"},
        request_key="seed-once-eta-0000001",
    )
    assert eta["result"] == "committed", eta

    run_ref, cand_ref = _run_public(case, settings, now=t_eval, run_key="seed-once-v2-run-0001")
    metrics = CandidateStore(case.conn).candidate(cand_ref)["artifact"]["metrics"]
    assert (metrics["machine_used_count"], metrics["operator_used_count"]) == (3, 3)
    assert (metrics["machine_busy_hours_total"], metrics["operator_busy_hours_total"]) == (10.0, 10.0)

    _, cand = _decision_data(case, run_ref, cand_ref)
    for key, expected in (
        ("machine_used_resource_count", 3),
        ("operator_used_resource_count", 3),
        ("machine_occupied_hours", 10.0),
        ("operator_occupied_hours", 10.0),
    ):
        assert cand["metrics"][key]["value"] == expected, (key, cand["metrics"][key])


def _setup_t2_on_m1(case) -> None:
    case.conn.executescript("""
        INSERT INTO OpTypes(op_type_id, name) VALUES ('T2', 'Milling');
        INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('M1', 'T2');
        INSERT INTO OperatorSkill(operator_id, op_type_id) VALUES ('O1', 'T1'), ('O1', 'T2');
    """)


def _decision_and_changeovers(case, run_ref: str, cand_ref: str):
    client, _ = run_api(case)
    resp = client.get(f"{RUN_BASE}/runs/{run_ref}/decision", query_string={"selected_candidate_ref": cand_ref})
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()["data"]
    cand = next(item for item in data["candidates"] if item["candidate_ref"] == cand_ref)
    ev_resp = client.get(
        f"{RUN_BASE}/runs/{run_ref}/decision/changeovers",
        query_string={"selected_candidate_ref": cand_ref, "event_side": "selected"},
    )
    assert ev_resp.status_code == 200, ev_resp.get_json()
    return cand, ev_resp.get_json()["data"]["items"]


def test_a6_cut_out_to_outside_closed_out_counts_zero(trial_case):
    """A6 ①a：已排暂停余段的历史段切出到范围外已结案工序（无切回），算法与决策页一致计 0。"""
    case = trial_case
    _setup_t2_on_m1(case)
    batch_command(case, "B1", quantity=4)
    case.conn.execute("UPDATE BatchOperations SET machine_id='M2', operator_id='O2' WHERE id=?", (case.op_id,))
    case.batch("B_OUT", quantity=2)
    op_out = case.operation("B_OUT", op_type_id="T2", op_type_name="Milling", machine_id="M1", operator_id="O1", unit_hours=1)
    case.conn.commit()
    t0, t_pause, t_run = datetime(2026, 9, 10, 7, 0), datetime(2026, 9, 10, 10, 0), datetime(2026, 9, 10, 12, 0)

    _, v1_cand = _run_public(case, case.settings("B1", "B_OUT", start_date="2026-09-10", end_date="2026-09-20"), now=t0, run_key="a6-cut0-v1-run-001")
    v1 = _adopt_public(case, v1_cand, now=t0, adopt_key="a6-cut0-v1-adopt-001")
    _report_public(case, v1["version"], case.op_id, 2, "2026-09-10T08:00:00", "2026-09-10T10:00:00", 2.0, "M1", "O1")
    assert WorkbenchExecutionProgressService(case.conn, clock=lambda: t_pause).register_pause(
        _op_ref(case.conn, case.op_id), {"reason": "转机让位", "declared_operator": "班长"}, request_key="a6-cut0-pause-0001"
    )["result"] == "committed"
    _report_public(case, v1["version"], op_out, 2, "2026-09-10T10:00:00", "2026-09-10T12:00:00", 2.0, "M1", "O1")

    # V2 仅含 B1，B_OUT 已结案退出活跃底盘成为范围外背景。
    _, v2_cand = _run_public(case, case.settings("B1", start_date="2026-09-11", end_date="2026-09-20"), now=t_run, run_key="a6-cut0-v2-run-001")
    _adopt_public(case, v2_cand, now=t_run, adopt_key="a6-cut0-v2-adopt-001")

    # V3 在 09-10 排 B1 余段回 M2：M1 上仅有 B1(T1 历史) -> B_OUT(T2 范围外结案) 切出，归属为 0。
    run_ref, cand_ref = _run_public(case, case.settings("B1", start_date="2026-09-10", end_date="2026-09-20"), now=t_run, run_key="a6-cut0-v3-run-001")
    assert CandidateStore(case.conn).candidate(cand_ref)["artifact"]["metrics"]["changeover_count"] == 0
    dec, events = _decision_and_changeovers(case, run_ref, cand_ref)
    assert dec["metrics"]["changeover_count"]["value"] == 0
    assert events == []


def test_a6_sandwiched_outside_background_counts_cut_back_only(trial_case):
    """A6 ①b：范围外背景夹在两道本卡工序（历史段与余段）之间，切出计 0、仅计切回 1。"""
    case = trial_case
    _setup_t2_on_m1(case)
    batch_command(case, "B1", quantity=4)
    case.batch("B_OUT", quantity=2)
    op_out = case.operation("B_OUT", op_type_id="T2", op_type_name="Milling", machine_id="M1", operator_id="O1", unit_hours=1)
    case.conn.commit()
    t0, t_pause, t_run = datetime(2026, 9, 10, 7, 0), datetime(2026, 9, 10, 10, 0), datetime(2026, 9, 10, 12, 0)

    _, v1_cand = _run_public(case, case.settings("B1", "B_OUT", start_date="2026-09-10", end_date="2026-09-20"), now=t0, run_key="a6-sand-v1-run-001")
    v1 = _adopt_public(case, v1_cand, now=t0, adopt_key="a6-sand-v1-adopt-001")
    _report_public(case, v1["version"], case.op_id, 2, "2026-09-10T08:00:00", "2026-09-10T10:00:00", 2.0, "M1", "O1")
    assert WorkbenchExecutionProgressService(case.conn, clock=lambda: t_pause).register_pause(
        _op_ref(case.conn, case.op_id), {"reason": "中途让机", "declared_operator": "班长"}, request_key="a6-sand-pause-0001"
    )["result"] == "committed"
    _report_public(case, v1["version"], op_out, 2, "2026-09-10T10:00:00", "2026-09-10T12:00:00", 2.0, "M1", "O1")

    _, v2_cand = _run_public(case, case.settings("B1", start_date="2026-09-11", end_date="2026-09-20"), now=t_run, run_key="a6-sand-v2-run-001")
    _adopt_public(case, v2_cand, now=t_run, adopt_key="a6-sand-v2-adopt-001")

    # M1 序列 T1(B1史 08-10) -> T2(B_OUT范围外 10-12) -> T1(B1余段 12-14)：仅计切回 1。
    run_ref, cand_ref = _run_public(case, case.settings("B1", start_date="2026-09-10", end_date="2026-09-20"), now=t_run, run_key="a6-sand-v3-run-001")
    assert CandidateStore(case.conn).candidate(cand_ref)["artifact"]["metrics"]["changeover_count"] == 1
    dec, events = _decision_and_changeovers(case, run_ref, cand_ref)
    assert dec["metrics"]["changeover_count"]["value"] == 1
    assert len(events) == 1
    assert events[0]["previous"]["operation_ref"] == _op_ref(case.conn, op_out)
    assert events[0]["next"]["operation_ref"] == _op_ref(case.conn, case.op_id)
    assert events[0]["drill"]["previous"] is None


def test_a6_deferred_unscheduled_paused_remainder_history_cuts_into_card_op(trial_case):
    """A6 ②：待料未排的暂停余段已做历史段切入本卡另一工种，算法与决策页（含候选试调双侧）一致计 1 且前序无甘特钻取。"""
    from core.infrastructure.transaction import TransactionManager
    from core.models.workbench_batch_material import normalize_material_changes
    from core.services.workbench.batch.facts import BatchFacts
    from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
    from core.services.workbench.batch.scope import BatchFactScope
    from core.services.workbench.trial.service import WorkbenchTrialService

    case = trial_case
    _setup_t2_on_m1(case)
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('MAT_SHORT','短缺料','件')")
    batch_command(case, "B1", quantity=4)
    case.batch("B2", quantity=2)
    op_b2 = case.operation("B2", op_type_id="T2", op_type_name="Milling", machine_id="M1", operator_id="O1", unit_hours=1)
    case.conn.commit()
    t0, t_pause = datetime(2026, 9, 10, 7, 0), datetime(2026, 9, 10, 10, 0)

    _, v1_cand = _run_public(case, case.settings("B1", "B2", start_date="2026-09-10", end_date="2026-09-20"), now=t0, run_key="a6-def-v1-run-0001")
    v1 = _adopt_public(case, v1_cand, now=t0, adopt_key="a6-def-v1-adopt-0001")
    _report_public(case, v1["version"], case.op_id, 2, "2026-09-10T08:00:00", "2026-09-10T10:00:00", 2.0, "M1", "O1")
    assert WorkbenchExecutionProgressService(case.conn, clock=lambda: t_pause).register_pause(
        _op_ref(case.conn, case.op_id), {"reason": "等料暂停", "declared_operator": "班长"}, request_key="a6-def-pause-b1-01"
    )["result"] == "committed"

    # 经公开物料写入给 B1 挂缺料，使重排在 stage 模式下将 B1 暂停余段待料未排，但保留其 08:00-10:00 已做历史段作前序。
    b1_ref = case.ref("batch", "B1")
    op_b1_ref = _op_ref(case.conn, case.op_id)
    with TransactionManager(case.conn).transaction():
        scope = BatchFactScope(BatchFacts(case.conn, material_day="2026-09-10"), command=True, mode="single_instance", target_ref=b1_ref)
        WorkbenchBatchMaterialService(case.conn).apply_normalized(scope, b1_ref, normalize_material_changes({
            "removed_keys": [],
            "rows": [{
                "row_key": None,
                "material_ref": case.ref("material", "MAT_SHORT"),
                "required_quantity": 4,
                "available_quantity": 0,
                "operation_ref": op_b1_ref,
                "arrivals": [],
            }],
        }))

    settings = case.settings("B1", "B2", start_date="2026-09-10", end_date="2026-09-20", material_strategy="stage")
    run_ref, cand_ref = _run_public(case, settings, now=t_pause, run_key="a6-def-v2-run-0001", allow_partial=True)
    tasks = CandidateStore(case.conn).tasks(cand_ref)
    assert [t["op_id"] for t in tasks] == [op_b2]
    assert CandidateStore(case.conn).candidate(cand_ref)["artifact"]["metrics"]["changeover_count"] == 1

    dec, events = _decision_and_changeovers(case, run_ref, cand_ref)
    assert dec["metrics"]["changeover_count"]["value"] == 1
    assert len(events) == 1
    assert events[0]["previous"]["operation_ref"] == op_b1_ref
    assert events[0]["next"]["operation_ref"] == _op_ref(case.conn, op_b2)
    assert events[0]["drill"]["previous"] is None

    # 候选来源试调双侧同源一致计 1
    trial_svc = WorkbenchTrialService(
        case.conn, context_factory=issue_write_context, context_admitter=admit_write_context,
        clock=lambda: t_pause, actor_provider=lambda: "trial-local-user",
    )
    t_prev = trial_svc.preview_create({"base": {"candidate_ref": cand_ref}})
    draft = written_draft(trial_svc, trial_svc.create({"base": {"candidate_ref": cand_ref}}, t_prev["write_context"]["write_token"], "a6-def-trial-create1"))
    assert draft["comparison"]["changeover_common"]["before"]["count"] == 1
    assert draft["comparison"]["changeover_common"]["after"]["count"] == 1


def test_saved_report_off_the_work_windows_is_confirmed_zero_capacity_work_on_every_resource_surface(trial_case, monkeypatch):
    """R18-A3：正式版采用 -> 公开报工 B1 在 M1/O1 班内 08–11 做完、B2 在 M1/O1 班外 20:00–21:00 做完 -> 重排。重排候选在 M1 上的
    这段班外已保存实绩是确认的零容量工作：09-09 的 8 小时工作日格（班内占用 4 小时、50%）、20:00–21:00 小时格、所在周格与整窗都为真、
    原因为空、实际工作片段为已保存，资源汇总与决策指标计 1 台；对照的正式版只有计划安排，为否、未记录。逐日与单格明细把它单列为班外
    已保存实绩段并可定位工序，不说成跨非工作时段保留；热力图有容量格用状态行写明告警；资源 CSV/XLSX 同值。默认窗口读取（汇总取
    排产完成时预计算的资源口径）与同窗实时计算逐项一致。"""
    case = trial_case
    case.batch("B2", quantity=1)
    op_b2 = case.operation("B2", unit_hours=1)
    case.batch("B3", quantity=1)
    case.operation("B3", unit_hours=1)
    case.conn.commit()
    t_adopt, t_run = datetime(2026, 9, 9, 7, 0), datetime(2026, 9, 9, 22, 0)
    settings = case.settings("B1", "B2", "B3", start_date="2026-09-09", end_date="2026-09-20")
    _, v1_cand = _run_public(case, settings, now=t_adopt, run_key="outside-report-v1-run-01")
    v1 = _adopt_public(case, v1_cand, now=t_adopt, adopt_key="outside-report-v1-adopt-1")
    _report_public(case, v1["version"], case.op_id, 3, "2026-09-09T08:00:00", "2026-09-09T11:00:00", 3.0, "M1", "O1")
    _report_public(case, v1["version"], op_b2, 1, "2026-09-09T20:00:00", "2026-09-09T21:00:00", 1.0, "M1", "O1")
    run_ref, cand_ref = _run_public(case, settings, now=t_run, run_key="outside-report-v2-run-01")
    client, _ = run_api(case)
    m1 = case.ref("machine", "M1")
    query = {"selected_candidate_ref": cand_ref, "comparison_mode": "admission_official", "resource_kind": "machine"}

    def read(section="resources", **values):
        response = client.get(f"{RUN_BASE}/runs/{run_ref}/decision/{section}", query_string={**query, **values})
        assert response.status_code == 200, response.get_json()
        return response.get_json()

    confirmed = {"off_shift_actual_work": True, "zero_capacity_reservation": False, "actual_work_state": "recorded"}
    planned = {"off_shift_actual_work": False, "zero_capacity_reservation": False, "actual_work_state": "not_recorded"}

    def evidence(value):
        return {field: value[field] for field in confirmed}

    live_windows, original_window = [], ResourceTaskIndex.window
    monkeypatch.setattr(ResourceTaskIndex, "window", lambda index, *args, **values: live_windows.append(args[0]["ref"])
                        or original_window(index, *args, **values))
    default = read()
    window = next(row for row in default["data"]["items"] if row["resource_ref"] == m1)
    assert evidence(window["after"]) == confirmed and evidence(window["before"]) == planned
    assert window["after"]["outside_calendar_hours"] == 1 and window["after"]["occupied_hours"] == 4
    assert window["filter_summary"]["off_shift_actual_work"] is True
    assert window["filter_summary"]["zero_capacity_reservation"] is False
    assert default["data"]["summary"]["after"]["off_shift_actual_work_count"] == 1
    assert default["data"]["summary"]["after"]["zero_capacity_reservation_count"] == 0
    assert default["data"]["summary"]["before"]["off_shift_actual_work_count"] == 0
    assert default["data"]["summary"]["before"]["zero_capacity_reservation_count"] == 0
    overview = client.get(f"{RUN_BASE}/runs/{run_ref}/decision",
                          query_string={key: query[key] for key in ("selected_candidate_ref", "comparison_mode")}).get_json()
    metric = next(row for row in overview["data"]["candidates"] if row["candidate_ref"] == cand_ref)["metrics"]["machine_off_shift_actual_work_count"]
    assert (metric["value"], metric["state"], metric["reason"]) == (1, "complete", None)
    heatmap = next(row for row in default["data"]["heatmap"]["items"] if row["resource_ref"] == m1)
    day_cell = next(cell for cell in heatmap["cells"] if cell["date"] == "2026-09-09")
    assert evidence(day_cell["after"]) == confirmed and evidence(day_cell["before"]) == planned
    assert (day_cell["after"]["available_hours"], day_cell["after"]["occupied_hours"], day_cell["after"]["utilization_ratio"]) == (8, 4, 0.5)
    week = read(grain="week")["data"]
    week_cell = next(row for row in week["heatmap"]["items"] if row["resource_ref"] == m1)["cells"][0]
    assert evidence(week_cell["after"]) == confirmed and evidence(week_cell["before"]) == planned
    day = read("resource-days", resource_ref=m1, bucket_start="2026-09-09T00:00:00", bucket_end="2026-09-10T00:00:00")
    hour = read("resource-days", resource_ref=m1, grain="hour", bucket_start="2026-09-09T20:00:00", bucket_end="2026-09-09T21:00:00")
    hour_after = hour["data"]["items"][0]["after"]
    assert evidence(hour_after) == confirmed and evidence(hour["data"]["items"][0]["before"]) == planned
    assert hour_after["available_hours"] == hour_after["occupied_hours"] == 0 and hour_after["tasks"] == []
    outside, = hour_after["reservations"]
    assert (outside["batch_label"], outside["is_actual"], outside["span_hours"], outside["occupied_hours"]) == ("B2", True, 1, 0)
    assert outside["drill"]["operation_ref"] == _op_ref(case.conn, op_b2) and outside["drill"]["selected_segment_index"] == 0
    day_after = day["data"]["items"][0]["after"]
    assert [(row["batch_label"], row["is_actual"], row["occupied_hours"]) for row in day_after["reservations"]] == [
        ("B1", True, 3), ("B3", False, 1), ("B2", True, 0)]
    assert [row["batch_label"] for row in day_after["tasks"]] == ["B1", "B3"]
    assert day_after["reservations"][-1]["drill"] == {**outside["drill"], "range_start": "2026-09-09T00:00:00",
                                                     "range_end": "2026-09-10T00:00:00"}

    shown = run_current_js(r"""
const R = h.module('RunDecisionResources.jsx'), heatmap = h.module('RunDecisionResourceHeatmap.jsx');
const flat = node => h.text(node).replace(/\s/g, '');
const facts = result => {
  const drills = [], tree = h.render(R.SelectedWindow, { result, live: result, query: sourceData.query, definitions: sourceData.definitions,
    revealToken: null, onRevealed() {}, onQuery() {}, onClose() {}, onWhole() {}, onDrill: value => drills.push(value) });
  const details = h.walk(tree).find(node => node.type === 'details' && node.props.className === 'rres-day-facts'
    && flat(node.children.find(child => child.type === 'summary')).startsWith('当前方案：'));
  const rows = h.walk(details.children).filter(node => node.type === 'div').map(flat);
  for (const button of h.walk(details.children).filter(node => node.type === 'button' && flat(node) === '定位工序')) button.props.onClick({ currentTarget: button });
  const basis = h.walk(tree).find(node => node.type === 'details' && node.props.className === 'rres-basis'
    && flat(node.children.find(child => child.type === 'summary')) === '占用详情');
  return { summary: flat(details.children.find(child => child.type === 'summary')), rows, drills,
    basis: flat(basis.children.find(child => child.type === 'p')) };
};
const cell = value => { const shown = heatmap.cellPresentation({ label: 'M1' }, value, 'after', '高负荷设备', 'available', {});
  return { text: shown.text, status: shown.status, zero: shown.zeroCapacity, name: shown.name.includes('非工作时段实绩') }; };
return { hour: facts(sourceData.hour), day: facts(sourceData.day), dayCell: cell(sourceData.dayCell), hourCell: cell(sourceData.hourCell) };
""", {"hour": hour, "day": day, "query": {**query, "resource_ref": m1}, "definitions": metric_definitions(),
      "dayCell": day_cell, "hourCell": hour["data"]["items"][0]})["result"]
    outside_row = "B2·Turning09-0920:00至21:00本时段已报实绩1小时·非工作时段（班内占用0小时）定位工序"
    assert shown["hour"]["summary"] == "当前方案：1段安排记录（非工作时段已报实绩，班内占用0小时）"
    assert shown["hour"]["rows"] == [outside_row] and shown["hour"]["drills"] == [outside["drill"]]
    assert shown["day"]["summary"] == "当前方案：3段安排记录"
    assert [row for row in shown["day"]["rows"] if "本时段已报实绩" in row] == [outside_row]
    assert not any("保留跨度" in row for row in shown["day"]["rows"] + shown["hour"]["rows"])
    # 单格弹窗「占用详情」底部说明同一个量：班外已保存实绩也计在安排跨度跨非工作时段里，不说成保留跨度。
    assert "安排跨度跨非工作时段1小时" in shown["hour"]["basis"] and "保留跨度" not in shown["hour"]["basis"]
    assert shown["dayCell"] == {"text": "50.0%", "status": "非工作时段实绩", "zero": True, "name": True}
    assert shown["hourCell"] == {"text": "非工作时段实绩", "status": None, "zero": True, "name": True}

    export_path = f"{RUN_BASE}/runs/{run_ref}/decision/export"
    response = client.get(export_path, query_string={**query, "snapshot_ref": default["meta"]["snapshot_ref"], "section": "resources", "format": "csv"})
    assert response.status_code == 200, response.get_json()
    exported = next(row for row in csv.DictReader(io.StringIO(response.data.decode("utf-8-sig"))) if row["资源永久编号"] == m1)
    days = read("resource-days", resource_ref=m1)
    response = client.get(export_path, query_string={**query, "resource_ref": m1, "snapshot_ref": days["meta"]["snapshot_ref"],
                                                     "section": "resource-days", "format": "xlsx"})
    assert response.status_code == 200, response.get_json()
    book = load_workbook(io.BytesIO(response.data), read_only=True)
    try:
        sheet = book["资源逐日"].iter_rows(values_only=True)
        headers = next(sheet)
        exported_day = next(dict(zip(headers, row)) for row in sheet if row[headers.index("日期")] == "2026-09-09")
        scope = {row[0]: row[1] for row in book["比较范围"].iter_rows(values_only=True)}
    finally:
        book.close()
    for row in (exported, exported_day):
        assert (row["所选非工作时段实绩"], row["所选零容量时段预约"], row["所选实际工作片段状态"]) == ("是", "否", "已保存现场工作片段")
        assert (row["基准非工作时段实绩"], row["基准零容量时段预约"], row["基准实际工作片段状态"]) == ("否", "否", "未记录实际工作片段")
    # 「比较范围」附页的双信号说明与上面的是 / 否 / 留空三态一致。
    assert "仅核对已保存的现场报工实绩段" in scope["非工作时段实绩"]
    assert "针对非实绩的正时长自制计划预约" in scope["零容量时段预约"]

    # R20-A2：有班段自然日的 shift 热格只覆盖 08:00–16:00，不含 20:00–21:00 班外实绩；
    # 筛选直接消费目标窗口的 off_shift_actual_work，班次粒度在设备/人员/resource-workspace/CSV/XLSX 均命中，
    # 而小时粒度显示窗限定为 08:00–16:00 时不命中（包含 20:00–21:00 的小时窗才命中）。
    o1 = case.ref("operator", "O1")
    for kind, ref in (("machine", m1), ("operator", o1)):
        shift_q = {**query, "resource_kind": kind, "grain": "shift", "pressure_filter": "off_shift_actual_work"}
        shift_res = read("resources", resource_kind=kind, grain="shift", pressure_filter="off_shift_actual_work")
        assert [row["resource_ref"] for row in shift_res["data"]["items"]] == [ref]
        assert shift_res["data"]["items"][0]["filter_summary"]["off_shift_actual_work"] is True
        ws_resp = client.get(f"{RUN_BASE}/runs/{run_ref}/decision/resource-workspace", query_string=shift_q)
        assert ws_resp.status_code == 200, ws_resp.get_json()
        ws_items = ws_resp.get_json()["data"]["resource_result"]["data"]["items"]
        assert [row["resource_ref"] for row in ws_items] == [ref]
        assert ws_items[0]["filter_summary"]["off_shift_actual_work"] is True
        csv_resp = client.get(
            export_path,
            query_string={**shift_q, "snapshot_ref": shift_res["meta"]["snapshot_ref"], "section": "resources", "format": "csv"},
        )
        assert csv_resp.status_code == 200, csv_resp.get_json()
        csv_rows = list(csv.DictReader(io.StringIO(csv_resp.data.decode("utf-8-sig"))))
        assert [row["资源永久编号"] for row in csv_rows] == [ref]
        assert csv_rows[0]["所选非工作时段实绩"] == "是"
        xlsx_resp = client.get(
            export_path,
            query_string={**shift_q, "snapshot_ref": shift_res["meta"]["snapshot_ref"], "section": "resources", "format": "xlsx"},
        )
        assert xlsx_resp.status_code == 200, xlsx_resp.get_json()
        shift_book = load_workbook(io.BytesIO(xlsx_resp.data), read_only=True)
        try:
            res_sheet = shift_book["资源影响"].iter_rows(values_only=True)
            res_headers = next(res_sheet)
            res_rows = [dict(zip(res_headers, row)) for row in res_sheet]
        finally:
            shift_book.close()
        assert [row["资源永久编号"] for row in res_rows] == [ref]
        assert res_rows[0]["所选非工作时段实绩"] == "是"
        in_shift_hour = read(
            "resources",
            resource_kind=kind,
            grain="hour",
            pressure_filter="off_shift_actual_work",
            display_start="2026-09-09T08:00:00",
            display_end="2026-09-09T16:00:00",
        )
        assert in_shift_hour["data"]["items"] == []
        off_shift_hour = read(
            "resources",
            resource_kind=kind,
            grain="hour",
            pressure_filter="off_shift_actual_work",
            display_start="2026-09-09T16:00:00",
            display_end="2026-09-09T22:00:00",
        )
        assert [row["resource_ref"] for row in off_shift_hour["data"]["items"]] == [ref]
        assert off_shift_hour["data"]["items"][0]["filter_summary"]["off_shift_actual_work"] is True

    # 清空应用读缓存，这次同窗读取才真正走实时计算入口，不命中前面任何一次读取存下的结果。
    get_read_cache(client.application).clear()
    live_windows.clear()
    with monkeypatch.context() as live:
        live.setattr(DecisionSource, "is_default_window", property(lambda _source: False))
        computed = read()
    assert m1 in live_windows
    assert computed["data"]["items"] == default["data"]["items"]
    assert computed["data"]["summary"] == default["data"]["summary"]
    assert computed["data"]["heatmap"] == default["data"]["heatmap"]
