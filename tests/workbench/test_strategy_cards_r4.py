"""Batch 5 R4 策略卡与解码回归：A1 四配置解码与采用、A3 扰动计落排与纯换人、A4 缩窗采用与独立 C、A5/A9 部分解不可比、A10 同档首次时间；
B6 R15-A3 普通与分件混排的固定前后道时窗。"""

from __future__ import annotations

import json
from contextlib import nullcontext
from datetime import date, datetime, timedelta

import pytest

from core.algorithm_contracts.types import ScheduleResult
from core.models.enums import RunCandidateStrategyRole
from core.services.scheduler.run.baseline_retention_seeds import BaselineFillIndex
from core.services.scheduler.run.fixed_topology import RetentionTopology
from core.services.scheduler.run.optimizer.shared_archive import ScheduleScoreScope
from core.services.scheduler.run.schedule_strategy_card_decode import old_disruption
from core.services.scheduler.run.schedule_strategy_card_process import top_scope_tier
from core.services.workbench.execution.production_report import WorkbenchProductionReportService
from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.decision_selection_explanation import (
    objective_winner_reason_text,
    selection_explanation,
)
from core.services.workbench.run import input_runtime as run_input_runtime
from core.services.workbench.run.decision import read_run_decision
from core.services.workbench.run.decision_process import (
    normalize_process_filters,
    process_details,
    process_export_records,
    resolve_process_filters,
)
from core.services.workbench.run.decision_session import decision_read
from core.services.workbench.run.decision_source import admit_decision_query
from core.services.workbench.run.preflight import PreflightService
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.shared.local_datetime import datetime_to_us
from tests.workbench.identity_metadata_support import insert_row
from tests.workbench.run_candidate_adoption_support import INTENT
from tests.workbench.run_candidate_adoption_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_candidate_adoption_support import service as adoption_service
from tests.workbench.run_jobs_support import service as run_service
from web.routes.workbench.preflight import admit_preflight_input_token, issue_preflight_input_token

RUN_NOW = datetime(2026, 9, 9, 7, 0, 0)


def _set_shift(conn, start: str, end: str) -> None:
    conn.execute(
        "UPDATE WorkbenchCalendarDefaults SET periods_json=? WHERE singleton=1",
        (json.dumps([{"start": start, "end": end, "day_offset": 0}]),),
    )
    conn.commit()


def _add_machine_operator(case, machine_id: str, operator_id: str, *, op_type_id: str = "T1") -> None:
    case.conn.execute(
        "INSERT INTO Machines(machine_id,name,status) VALUES (?,?, 'active')", (machine_id, f"设备{machine_id}")
    )
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES (?,?)", (machine_id, op_type_id))
    case.conn.execute(
        "INSERT INTO Operators(operator_id,name,status) VALUES (?,?, 'active')", (operator_id, f"人员{operator_id}")
    )
    case.conn.execute(
        "INSERT INTO OperatorMachine(operator_id,machine_id,is_primary,skill_level) VALUES (?,?,'yes','normal')",
        (operator_id, machine_id),
    )
    case.conn.execute("INSERT INTO WorkbenchOperatorProfiles(operator_id,skills_declared) VALUES (?,1)", (operator_id,))
    case.conn.execute(
        "INSERT INTO OperatorSkill(operator_id,op_type_id,skill_level,is_primary) VALUES (?,?,'normal','yes')",
        (operator_id, op_type_id),
    )


def _execute_run(case, key: str, *batches: str, evaluated_at: datetime = RUN_NOW, **settings):
    raw = case.settings(*batches, **settings) if batches else dict(case.settings("B1", **settings), batch_refs=[])
    prepared = PreflightService(case.conn).evaluate_input(
        raw, material_day=date.today().isoformat(), evaluated_at=evaluated_at
    )
    assert prepared.data["blockers"] == [], prepared.data["blockers"]
    input_ref = issue_preflight_input_token(prepared)[0]
    svc = run_service(case.conn, clock=lambda: evaluated_at)
    preview = svc.preview(admit_preflight_input_token(input_ref), now=evaluated_at)
    assert preview["write_context"]["capabilities"]["scheduling.run"] is True, preview
    accepted = svc.accept(input_ref, preview["write_context"]["write_token"], f"b5r4-cards-run-{key}")
    result = WorkbenchRunWorker(case.conn, clock=lambda: evaluated_at).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    assert result is not None and result["state"] in ("complete", "partial"), result
    return accepted["run_ref"], result


def _adopt(case, key: str, candidate_ref: str, *, now: datetime = RUN_NOW):
    adopter = adoption_service(case.conn, clock=lambda: now)
    checked = adopter.preview(candidate_ref)
    assert checked["validation"]["can_adopt"] is True, checked
    outcome = adopter.adopt(
        candidate_ref, checked["write_context"]["write_token"], f"b5r4-cards-adopt-{key}", INTENT
    )
    assert outcome["result"] == "committed", outcome
    return outcome["data"]["official_plan"]


def _overview(case, run_ref: str):
    data, _ = read_run_decision(
        case.conn,
        run_ref,
        bind_snapshot=lambda scope, state: {"scope": scope, "state": state},
        admitted_query=admit_decision_query(),
    )
    return data


def _tasks_by_op(case, candidate_ref: str):
    return {row["op_id"]: row for row in CandidateStore(case.conn).tasks(candidate_ref)}


def _op_ref(conn, op_id: int) -> str:
    return conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(op_id),)
    ).fetchone()[0]


@pytest.mark.parametrize(
    ("graph_mode", "dispatch_mode"),
    [("off", "batch_order"), ("off", "sgs"), ("report", "sgs"), ("on", "sgs")],
)
def test_a1_four_decode_configs_place_free_predecessor_before_first_actual_start_and_adopt(
    candidate_case, graph_mode, dispatch_mode
):
    """A1：三道工序中段 08:30 首实开 + 10:00–14:00 续占尾段，前道自由待排、第 3 道 0.2h 接续，四配置均合法排入并采用。"""
    case = candidate_case
    _set_shift(case.conn, "07:00", "18:00")
    _add_machine_operator(case, "M2", "O2")
    # B0(2h, critical) 在 V1 占据 M1 07:00-09:00，迫使 B1 seq=1 排在 09:00-10:00、seq=2 排在 M2 10:00-14:00、seq=3 排在 14:00-14:12。
    case.batch("B0", quantity=2, due_date="2026-09-09", priority="critical")
    op_b0 = case.operation("B0", machine_id="M1", operator_id="O1", setup_hours=0, unit_hours=1.0)
    case.conn.execute("UPDATE Batches SET quantity=4, due_date='2026-09-12', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0, unit_hours=0.25 WHERE id=?", (case.op_id,))
    op2 = case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_hours=0, unit_hours=1.0)
    op3 = case.operation("B1", seq=3, machine_id="M1", operator_id="O1", setup_hours=0, unit_hours=0.05)
    case.conn.commit()

    t_v1 = datetime(2026, 9, 9, 6, 45)
    _, v1 = _execute_run(case, f"a1-v1-{graph_mode}-{dispatch_mode}", "B0", "B1", evaluated_at=t_v1, end_date="2026-09-12")
    _adopt(case, f"a1-v1-{graph_mode}-{dispatch_mode}", v1["candidates"][0]["candidate_ref"], now=t_v1)

    # 顺时钟推进：B0 于 07:00-07:30 提前完工；B1 seq=2 报 08:30-09:30(1/4) + 10:00 开放报工 + ETA 14:00。
    now = [datetime(2026, 9, 9, 7, 35)]
    clock = lambda: now[0]  # noqa: E731
    case.writer = WorkbenchProductionReportService(case.conn, clock=clock, actor_provider=lambda: "local-os-user")
    assert case.command(
        "create", case.task(1, op_b0),
        case.values(2, actual_start="2026-09-09T07:00:00", actual_end="2026-09-09T07:30:00", effective_processing_hours=0.5),
    )["result"] == "committed"
    now[0] = datetime(2026, 9, 9, 9, 35)
    assert case.command(
        "create", case.task(1, op2),
        case.values(1, actual_start="2026-09-09T08:30:00", actual_end="2026-09-09T09:30:00", effective_processing_hours=1.0,
                    actual_machine_ref=case.ref("machine", "M2"), actual_operator_ref=case.ref("operator", "O2")),
    )["result"] == "committed"
    now[0] = datetime(2026, 9, 9, 10, 5)
    assert case.command(
        "create", case.task(1, op2),
        {"actual_start": "2026-09-09T10:00:00", "actual_machine_ref": case.ref("machine", "M2"),
         "actual_operator_ref": case.ref("operator", "O2")},
    )["result"] == "committed"
    now[0] = datetime(2026, 9, 9, 10, 10)
    assert WorkbenchExecutionProgressService(case.conn, clock=clock).set_finish_estimate(
        _op_ref(case.conn, op2),
        {"estimated_finish_at": "2026-09-09T14:00:00", "declared_operator": "班长"},
        request_key=f"b5r4-a1-eta-{graph_mode}-{dispatch_mode}",
    )["result"] == "committed"

    case.config(graph_analysis_mode=graph_mode, dispatch_mode=dispatch_mode, algo_mode="improve", time_budget_seconds=1)
    case.conn.commit()
    now[0] = datetime(2026, 9, 9, 10, 15)
    run_ref, _ = _execute_run(
        case, f"a1-v2-{graph_mode}-{dispatch_mode}", "B1",
        evaluated_at=now[0], start_date="2026-09-09", end_date="2026-09-12",
    )
    cand_ref = _overview(case, run_ref)["selection_basis"]["selected_candidate_ref"]
    tasks = _tasks_by_op(case, cand_ref)
    assert (tasks[case.op_id]["start_time"], tasks[case.op_id]["end_time"]) == (
        datetime(2026, 9, 9, 7, 30), datetime(2026, 9, 9, 8, 30)
    )
    assert (tasks[op2]["start_time"], tasks[op2]["end_time"]) == (
        datetime(2026, 9, 9, 10, 0), datetime(2026, 9, 9, 14, 0)
    )
    assert (tasks[op3]["start_time"], tasks[op3]["end_time"]) == (
        datetime(2026, 9, 9, 14, 0), datetime(2026, 9, 9, 14, 12)
    )
    if (graph_mode, dispatch_mode) == ("on", "sgs"):
        with decision_read(case.conn, run_ref, admitted_query=admit_decision_query()) as source:
            filters = resolve_process_filters(source, normalize_process_filters())
            exported = process_export_records(source, filters, include_all_objectives=True)
            events = exported["process"]["events"]
            assert any(
                ev["event_type"] == "archive_observation" and str(ev.get("origin", "")).startswith("graph_ready")
                for ev in events
            )
            scopes = exported["projected"]["scopes"]
            assert scopes and all(
                scope["is_complete"] is True
                and scope["objective_scope"] == "all_batches"
                and scope["components_known"] is True
                and scope["scheduled_operation_count"] == 4
                and scope["complete_batch_count"] == 2
                for scope in scopes.values()
            )
            for target in exported["process"]["targets"].values():
                assert all(pt["score"][0] == 0 for pt in target["points"])

    adopted = _adopt(case, f"a1-v2-{graph_mode}-{dispatch_mode}", cand_ref, now=now[0])
    assert adopted["version"] == 2


def test_a3_old_disruption_counts_dropped_operation_and_pure_operator_swap(candidate_case):
    """A3：原 FIFO 两急单场景让 B 真正进入 old_disruption 择优排名，并保留纯换人/落排单测。"""
    case = candidate_case
    case.config(sort_strategy="fifo")
    for bid, qty in (("OLD_A", 2), ("OLD_B", 2), ("OLD_C", 4)):
        case.batch(bid, quantity=qty, due_date="2026-09-12", priority="normal")
    op_a = case.operation("OLD_A", setup_hours=0, unit_hours=1.0)
    op_b = case.operation("OLD_B", setup_hours=0, unit_hours=1.0)
    op_c = case.operation("OLD_C", setup_hours=0, unit_hours=1.0)
    case.conn.commit()

    # 1. 公开三卡：两日 16h 窗口插两急单 FAST(6h, 09日交期) 与 NO_DUE(6h, 无交期)，B 必须按 old_disruption 选出保留 OLD_A。
    _, v1 = _execute_run(case, "a3-v1", "OLD_A", "OLD_B", "OLD_C", end_date="2026-09-12")
    _adopt(case, "a3-v1", v1["candidates"][0]["candidate_ref"])

    case.batch("FAST", quantity=6, due_date="2026-09-09", priority="critical")
    op_fast = case.operation("FAST", setup_hours=0, unit_hours=1.0)
    case.batch("NO_DUE", quantity=6, due_date="9999-12-31", priority="critical")
    op_no_due = case.operation("NO_DUE", setup_hours=0, unit_hours=1.0)
    case.conn.commit()
    run_ref, _ = _execute_run(case, "a3-v2", "FAST", "NO_DUE", start_date="2026-09-09", end_date="2026-09-10")
    ov = _overview(case, run_ref)
    card_b = next(c for c in ov["candidates"] if c["strategy_role"] == RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value)
    tasks_b = _tasks_by_op(case, card_b["candidate_ref"])
    assert (tasks_b[op_a]["machine_id"], tasks_b[op_a]["operator_id"]) == ("M1", "O1")
    assert (tasks_b[op_a]["start_time"], tasks_b[op_a]["end_time"]) == (
        datetime(2026, 9, 9, 8, 0), datetime(2026, 9, 9, 10, 0)
    )
    assert tasks_b[op_a]["retention_reason"] == "baseline_fill"
    assert (tasks_b[op_b]["start_time"], tasks_b[op_b]["end_time"]) == (
        datetime(2026, 9, 10, 14, 0), datetime(2026, 9, 10, 16, 0)
    )
    assert op_c not in tasks_b
    assert tasks_b[op_fast]["end_time"] <= datetime(2026, 9, 9, 16, 0)
    assert op_no_due in tasks_b

    # 2. 精确核对 old_disruption 对三道老工序：落排 +1、纯换人 +1、正推迟累加、忽略新急单。
    t0, t2, t4, t8 = (
        datetime(2026, 9, 9, 8, 0), datetime(2026, 9, 9, 10, 0),
        datetime(2026, 9, 9, 12, 0), datetime(2026, 9, 9, 16, 0),
    )
    fill_index = BaselineFillIndex(
        retainable_op_ids=frozenset({op_a, op_b, op_c}),
        start_by_op_id={op_a: t0, op_b: t2, op_c: t4},
        interval_by_op_id={op_a: (t0, t2), op_b: (t2, t4), op_c: (t4, t8)},
        machine_by_op_id={op_a: "M1", op_b: "M1", op_c: "M1"},
        operator_by_op_id={op_a: "O1", op_b: "O1", op_c: "O1"},
        batch_id_by_op_id={op_a: "OLD_A", op_b: "OLD_B", op_c: "OLD_C"},
        topology=RetentionTopology(  # 三个单工序批次，彼此没有工艺关系
            order=(op_a, op_b, op_c), predecessor_ids_by_op_id={op_a: (), op_b: (), op_c: ()},
            successor_ids_by_op_id={op_a: (), op_b: (), op_c: ()}, group_by_op_id={}, ops_by_group={},
        ),
    )
    rows = [
        # OLD_A 纯换人（起止与设备全不变，仅 O1 -> O2）-> moved +1, shift 0
        ScheduleResult(op_a, "OP1", "OLD_A", 1, "M1", "O2", t0, t2),
        # OLD_B 原样不动 -> moved +0
        ScheduleResult(op_b, "OP2", "OLD_B", 1, "M1", "O1", t2, t4),
        # OLD_C 落排（缺行）-> moved +1, shift 0；新急单 FAST 忽略
        ScheduleResult(op_fast, "OPR", "FAST", 1, "M1", "O1", t4, t8),
    ]
    assert old_disruption(rows, fill_index) == (2, timedelta())


@pytest.mark.parametrize(
    "adopt_role",
    [RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value, RunCandidateStrategyRole.GLOBAL_REOPTIMIZE.value],
)
def test_a4_narrowed_window_b_and_reused_c_both_preview_and_adopt(candidate_case, adopt_role):
    """A4 ①：两道 6h 缩窗至首日跨日例中，B 与复用 B 的 C 分别从 V1 持票采用至 V2，均保留次日 12:00 尾段及 baseline_fill。"""
    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=6, due_date='2026-09-13', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0, unit_hours=1.0 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=6, due_date="2026-09-13", priority="normal")
    op_b2 = case.operation("B2", setup_hours=0, unit_hours=1.0)
    case.conn.commit()

    _, v1 = _execute_run(case, f"a4-narrow-v1-{adopt_role}", "B1", "B2", end_date="2026-09-12")
    _adopt(case, f"a4-narrow-v1-{adopt_role}", v1["candidates"][0]["candidate_ref"])

    run_ref, _ = _execute_run(case, f"a4-narrow-v2-{adopt_role}", end_date="2026-09-09")
    ov = _overview(case, run_ref)
    by_role = {c["strategy_role"]: c for c in ov["candidates"]}
    assert ov["selection_basis"]["strategy_cards"]["global_reoptimize"]["reused_from_role"] == (
        RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value
    )
    adopter = adoption_service(case.conn, clock=lambda: RUN_NOW)
    for role in (RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value, RunCandidateStrategyRole.GLOBAL_REOPTIMIZE.value):
        tasks = _tasks_by_op(case, by_role[role]["candidate_ref"])
        assert set(tasks) == {case.op_id, op_b2}
        assert {row["retention_reason"] for row in tasks.values()} == {"baseline_fill"}
        assert tasks[op_b2]["end_time"] == datetime(2026, 9, 10, 12, 0)
        assert adopter.preview(by_role[role]["candidate_ref"])["validation"]["can_adopt"] is True
    v2 = _adopt(case, f"a4-narrow-adopt-{adopt_role}", by_role[adopt_role]["candidate_ref"])
    rows = {
        op_id: (end_time, reason)
        for op_id, end_time, reason in case.conn.execute(
            "SELECT op_id, end_time, retention_reason FROM Schedule WHERE version=?", (v2["version"],)
        ).fetchall()
    }
    assert rows == {
        case.op_id: ("2026-09-09T14:00:00", "baseline_fill"),
        op_b2: ("2026-09-10T12:00:00", "baseline_fill"),
    }


def test_a4_independent_winning_c_uses_empty_hard_floor_and_adopts(candidate_case):
    """A4 ②：独立 C 严格胜出时使用空填充硬底（无 baseline_fill），预览与持票采用通过。"""
    case = candidate_case
    case.conn.executescript("""
        INSERT INTO OpTypes(op_type_id, name) VALUES ('T2', 'Milling');
        INSERT INTO MachineOpTypes(machine_id, op_type_id) VALUES ('M1', 'T2');
        INSERT INTO OperatorSkill(operator_id, op_type_id) VALUES ('O1', 'T1'), ('O1', 'T2');
    """)
    case.conn.execute("UPDATE Batches SET quantity=2, due_date='2026-09-15', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0, unit_hours=1.0 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=2, due_date="2026-09-15", priority="normal")
    case.operation("B2", op_type_id="T2", op_type_name="Milling", setup_hours=0, unit_hours=1.0)
    case.config(objective="min_changeover", algo_mode="improve", time_budget_seconds=5)
    case.conn.commit()
    _, v1 = _execute_run(case, "a4-ind-v1", "B1", "B2", end_date="2026-09-15")
    _adopt(case, "a4-ind-v1", v1["candidates"][0]["candidate_ref"])

    case.batch("R_T2", quantity=2, due_date="2026-09-09", priority="critical")
    case.operation("R_T2", op_type_id="T2", op_type_name="Milling", setup_hours=0, unit_hours=1.0)
    case.batch("B3", quantity=2, due_date="2026-09-15", priority="normal")
    case.operation("B3", op_type_id="T1", op_type_name="Turning", setup_hours=0, unit_hours=1.0)
    case.conn.commit()

    run_ind, _ = _execute_run(case, "a4-ind-v2", "R_T2", "B3", end_date="2026-09-15")
    ov_ind = _overview(case, run_ind)
    sc_ind = ov_ind["selection_basis"]["strategy_cards"]
    assert sc_ind["global_reoptimize"]["reused_from_role"] is None
    ind_c_ref = next(c["candidate_ref"] for c in ov_ind["candidates"] if c["strategy_role"] == RunCandidateStrategyRole.GLOBAL_REOPTIMIZE.value)
    assert all(task["retention_reason"] != "baseline_fill" for task in _tasks_by_op(case, ind_c_ref).values())
    v2 = _adopt(case, "a4-ind-adopt-c", ind_c_ref)
    reasons = [row[0] for row in case.conn.execute("SELECT retention_reason FROM Schedule WHERE version=?", (v2["version"],)).fetchall()]
    assert all(reason != "baseline_fill" for reason in reasons)


def test_a5_a9_partial_4h_old_vs_8h_rush_keeps_b_reuses_c_and_marks_incomparable(candidate_case):
    """A5/A9：4h 老批 vs 8h 急单单日部分解保留推荐 B、C 复用 B、三目标赢家为 None（partial_scopes_incomparable，无伪 final）。"""
    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=4, due_date='2026-09-09', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0, unit_hours=1.0 WHERE id=?", (case.op_id,))
    case.conn.commit()

    _, v1 = _execute_run(case, "a5-v1", "B1", start_date="2026-09-09", end_date="2026-09-09")
    _adopt(case, "a5-v1", v1["candidates"][0]["candidate_ref"])

    case.batch("R1", quantity=8, due_date="2026-09-09", priority="critical")
    case.operation("R1", setup_hours=0, unit_hours=1.0)
    case.conn.commit()

    run_ref, _ = _execute_run(case, "a5-v2", "R1", start_date="2026-09-09", end_date="2026-09-09")
    ov = _overview(case, run_ref)
    by_role = {c["strategy_role"]: c for c in ov["candidates"]}
    card_b = by_role[RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value]
    assert ov["selection_basis"]["selected_candidate_ref"] == card_b["candidate_ref"]
    assert ov["selection_basis"]["strategy_cards"]["global_reoptimize"]["reused_from_role"] == (
        RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value
    )
    winners = ov["selection_basis"]["objective_winners"]
    reasons = ov["selection_basis"]["objective_winner_reasons"]
    expected_objectives = {"min_overdue", "min_tardiness", "min_changeover"}
    assert set(winners) == set(reasons) == expected_objectives
    for obj in expected_objectives:
        assert winners[obj] is None and reasons[obj] == "partial_scopes_incomparable"
    assert ov["selection_basis"]["explanation"]["issues"] == []
    primary_entry = next(e for e in ov["selection_basis"]["explanation"]["entries"] if e["key"] == "primary_objective_winner")
    assert primary_entry["state"] == "unavailable"
    assert primary_entry["text"] == objective_winner_reason_text("partial_scopes_incomparable")

    unavailable_scope = ScheduleScoreScope(
        is_complete=False, scheduled_operation_ids=frozenset({case.op_id}), complete_batch_ids=frozenset(),
        objective_scope="unknown", components_known=False,
    )
    assert top_scope_tier({"b": unavailable_scope}).reason == "score_components_unavailable"
    unavailable_expl = selection_explanation(
        {
            **ov["selection_basis"],
            "scoring_scope": {**ov["selection_basis"]["scoring_scope"], "components_known": False},
            "objective_winner_reasons": {obj: "score_components_unavailable" for obj in expected_objectives},
        },
        {c["candidate_ref"]: c for c in ov["candidates"]},
    )
    assert [item["code"] for item in unavailable_expl["issues"]] == ["score_components_unavailable"]
    assert next(e for e in unavailable_expl["entries"] if e["key"] == "primary_objective_winner")["text"] == (
        objective_winner_reason_text("score_components_unavailable")
    )

    with decision_read(case.conn, run_ref, admitted_query=admit_decision_query()) as source:
        saved = source.saved_process
        for target_name in expected_objectives:
            target = saved["targets"][target_name]
            assert target["best_entry_id"] is None
            assert all("final" not in pt["flags"] for pt in target["points"])
            details = process_details(
                source, resolve_process_filters(source, normalize_process_filters(objective=target_name)), size=20
            )
            assert details["progress"]["winner_reason_code"] == "partial_scopes_incomparable"
            assert details["progress"]["winner_reason_text"] == objective_winner_reason_text("partial_scopes_incomparable")


def test_a10_same_entry_id_keeps_equal_first_found_elapsed_ms_across_cards(candidate_case, monkeypatch):
    """A10：可控单调时钟拉开各卡时刻后，同一 entry_id 在 A/B/C 的 first_found_elapsed_ms 完全相等，复用事件保留发生时刻。"""
    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=4, due_date='2026-09-11', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0, unit_hours=1.0 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=4, due_date="2026-09-11", priority="normal")
    case.operation("B2", setup_hours=0, unit_hours=1.0)
    case.conn.commit()

    _, v1 = _execute_run(case, "a10-v1", "B1", "B2", end_date="2026-09-12")
    _adopt(case, "a10-v1", v1["candidates"][0]["candidate_ref"])

    case.batch("R1", quantity=4, due_date="2026-09-09", priority="critical")
    case.operation("R1", setup_hours=0, unit_hours=1.0)
    case.conn.commit()

    tick = [100.0]

    def stepping_monotonic() -> float:
        tick[0] += 0.025
        return tick[0]

    monkeypatch.setattr(run_input_runtime, "monotonic", stepping_monotonic)
    run_ref, _ = _execute_run(case, "a10-v2", "R1", end_date="2026-09-12")
    ov = _overview(case, run_ref)
    by_role = {c["strategy_role"]: c for c in ov["candidates"]}
    card_b = by_role[RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value]
    card_c = by_role[RunCandidateStrategyRole.GLOBAL_REOPTIMIZE.value]

    with decision_read(case.conn, run_ref, admitted_query=admit_decision_query()) as source:
        events_by_id = {ev["event_id"]: ev for ev in source.saved_process["events"]}
        b_ev = events_by_id[card_b["search_evidence_ref"]["source_event_id"]]
        c_ev = events_by_id[card_c["search_evidence_ref"]["source_event_id"]]
        assert b_ev["entry_id"] == c_ev["entry_id"]
        assert c_ev["event_type"] == "local_reuse"
        assert c_ev["elapsed_ms"] > b_ev["elapsed_ms"]

    store = CandidateStore(case.conn)
    first_by_entry = {}
    for cand in ov["candidates"]:
        ev = events_by_id[cand["search_evidence_ref"]["source_event_id"]]
        eid = ev["entry_id"]
        found_ms = store.candidate(cand["candidate_ref"])["artifact"]["first_found_elapsed_ms"]
        if eid in first_by_entry:
            assert found_ms == first_by_entry[eid]
        else:
            first_by_entry[eid] = found_ms
    assert store.candidate(card_c["candidate_ref"])["artifact"]["first_found_elapsed_ms"] == (
        store.candidate(card_b["candidate_ref"])["artifact"]["first_found_elapsed_ms"]
    )


def test_r15_a3_mixed_piece_run_bounds_paused_successor_and_leaves_its_chain_unscheduled(candidate_case):
    """R15-A3：在用正式版 B1 第 2 道 08:30 首实开后登记暂停（不入种子），第 1 道因 M1 停机赶不到 08:30 前完工；同时
    勾选健康普通批 B0 与独立分件批 BP 混排时，固定后道时窗照样生效：B0、BP 正常出任务，B1 整链记未排，整轮为 partial。"""
    case = candidate_case
    _add_machine_operator(case, "M2", "O2")
    case.conn.execute("UPDATE Batches SET quantity=2, due_date='2026-09-12', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0, unit_hours=0.5 WHERE id=?", (case.op_id,))
    op2 = case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_hours=0, unit_hours=0.5)
    case.conn.commit()
    _, v1 = _execute_run(case, "r15-a3-v1", "B1", end_date="2026-09-12")
    _adopt(case, "r15-a3-v1", v1["candidates"][0]["candidate_ref"])

    clock = lambda: datetime(2026, 9, 9, 9, 5)  # noqa: E731
    case.writer = WorkbenchProductionReportService(case.conn, clock=clock, actor_provider=lambda: "local-os-user")
    assert case.command("create", case.task(1, op2), case.values(
        1, actual_start="2026-09-09T08:30:00", actual_end="2026-09-09T09:00:00", effective_processing_hours=0.5,
        actual_machine_ref=case.ref("machine", "M2"), actual_operator_ref=case.ref("operator", "O2"),
    ))["result"] == "committed"
    assert WorkbenchExecutionProgressService(case.conn, clock=clock).register_pause(
        _op_ref(case.conn, op2), {"reason": "等待检验", "declared_operator": "班长"}, request_key="r15-a3-pause-op2",
    )["result"] == "committed"
    insert_row(case.conn, "MachineDowntimes", dict(
        machine_id="M1", scope_type="machine", scope_value="M1", start_time="2026-09-09 08:00:00",
        end_time="2026-09-09 12:00:00", start_us=datetime_to_us(datetime(2026, 9, 9, 8)),
        end_us=datetime_to_us(datetime(2026, 9, 9, 12)), reason_code="maintenance", status="active",
    ))
    case.batch("B0", quantity=2, due_date="2026-09-12", priority="normal")
    op_b0 = case.operation("B0", setup_hours=0, unit_hours=0.5)
    case.batch("BP", quantity=2, due_date="2026-09-12", priority="normal")
    pieces = [case.operation("BP", seq=10, piece_id=piece, op_code=f"BP-{piece}-10", machine_id="M2", operator_id="O2",
                             setup_hours=0, unit_hours=0.5) for piece in ("A", "B")]
    case.conn.commit()

    run_ref, result = _execute_run(
        case, "r15-a3-mixed", "B0", "BP", evaluated_at=datetime(2026, 9, 9, 9, 10),
        start_date="2026-09-09", end_date="2026-09-12",
    )
    assert result["state"] == "partial", result
    tasks = _tasks_by_op(case, _overview(case, run_ref)["selection_basis"]["selected_candidate_ref"])
    assert {op_b0, *pieces} <= set(tasks) and not {case.op_id, op2} & set(tasks)


def test_mandatory_fixed_successor_downtime_infeasible_reports_exact_attribution_not_missing_or_budget(candidate_case):
    """预检放行但班表/停机导致前道排不进固定续占后道首实开之前：三卡全败抛 StrategyCardsInfeasible→CandidateRunInputError，
    失败回执精确归因到批次、待排前道与固定后道时刻，不误报漏选前道或预算耗尽。"""
    from core.services.scheduler.run.optimizer.search_budget import SearchBudgetExhausted
    from data.repositories.workbench_run_repo import WorkbenchRunRepository

    case = candidate_case
    _add_machine_operator(case, "M2", "O2")
    case.conn.execute("UPDATE Batches SET quantity=2, due_date='2026-09-12', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0, unit_hours=0.5 WHERE id=?", (case.op_id,))
    op2 = case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_hours=0, unit_hours=0.5)
    case.conn.commit()
    _, v1 = _execute_run(case, "infeas-attr-v1", "B1", end_date="2026-09-12")
    _adopt(case, "infeas-attr-v1", v1["candidates"][0]["candidate_ref"])

    # 第 2 道在 08:30-09:00 报工并设续占 ETA 14:00（必出种子），M1 在 08:00-12:00 停机使第 1 道无法在 08:30 前完工。
    eval_now = datetime(2026, 9, 9, 9, 10)
    clock = lambda: eval_now  # noqa: E731
    case.writer = WorkbenchProductionReportService(case.conn, clock=clock, actor_provider=lambda: "local-os-user")
    assert case.command("create", case.task(1, op2), case.values(
        1, actual_start="2026-09-09T08:30:00", actual_end="2026-09-09T09:00:00", effective_processing_hours=0.5,
        actual_machine_ref=case.ref("machine", "M2"), actual_operator_ref=case.ref("operator", "O2"),
    ))["result"] == "committed"
    assert WorkbenchExecutionProgressService(case.conn, clock=clock).set_finish_estimate(
        _op_ref(case.conn, op2),
        {"estimated_finish_at": "2026-09-09T14:00:00", "declared_operator": "班长"},
        request_key="infeas-attr-eta-op2",
    )["result"] == "committed"
    insert_row(case.conn, "MachineDowntimes", dict(
        machine_id="M1", scope_type="machine", scope_value="M1", start_time="2026-09-09 08:00:00",
        end_time="2026-09-09 12:00:00", start_us=datetime_to_us(datetime(2026, 9, 9, 8)),
        end_us=datetime_to_us(datetime(2026, 9, 9, 12)), reason_code="maintenance", status="active",
    ))
    case.conn.commit()

    prepared = PreflightService(case.conn).evaluate_input(
        case.settings("B1", start_date="2026-09-09", end_date="2026-09-12"),
        material_day=date.today().isoformat(), evaluated_at=eval_now,
    )
    assert prepared.data["blockers"] == [], prepared.data["blockers"]
    input_ref = issue_preflight_input_token(prepared)[0]
    svc = run_service(case.conn, clock=clock)
    preview = svc.preview(admit_preflight_input_token(input_ref), now=eval_now)
    assert preview["write_context"]["capabilities"]["scheduling.run"] is True
    accepted = svc.accept(input_ref, preview["write_context"]["write_token"], "infeas-attr-run-v2")

    worker = WorkbenchRunWorker(case.conn, clock=clock)
    outcome = worker.execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert outcome["state"] == "failed"
    assert outcome["error"]["code"] == "candidate_predecessor_blocked_by_fixed_successor"
    assert "B1" in outcome["error"]["message"]
    assert "第 1 道" in outcome["error"]["message"]
    assert "第 2 道" in outcome["error"]["message"]
    assert "2026-09-09 08:30:00" in outcome["error"]["message"]
    assert "漏掉了前道" not in outcome["error"]["message"]

    row = WorkbenchRunRepository(case.conn).get(accepted["run_ref"])
    assert row is not None and row["state"] == "failed"
    receipt = CandidateStore(case.conn).receipt(row)
    assert receipt is not None and receipt.error is not None
    assert receipt.error["code"] == "candidate_predecessor_blocked_by_fixed_successor"
    assert "2026-09-09 08:30:00" in receipt.error["message"]

    # 真正的计算预算耗尽在共同求解出口定型为 FailedReceipt（candidate_time_budget_reached 与中文说明），不与硬约束不可行混淆。
    from core.services.workbench.run.worker import business_rejection_receipt

    budget_receipt = business_rejection_receipt(SearchBudgetExhausted("candidate_time_budget_reached"))
    assert budget_receipt is not None and budget_receipt.state == "failed"
    assert budget_receipt.error["code"] == "candidate_time_budget_reached"
    assert "计算时间" in budget_receipt.error["message"]


def test_budget_exhausted_preserved_across_subprocess_and_after_card_a_validation_error(candidate_case, monkeypatch):
    """预算耗尽保真回归：
    1. 共同求解出口把 SearchBudgetExhausted 定型为可跨子进程传输的 RejectedRunResult，父进程精确落盘 candidate_time_budget_reached；
    2. 多卡编排中 A 卡被发布复核拒绝后，B/C 卡因预算耗尽触发 SearchBudgetExhausted 时不被 A 卡校验错覆盖；
    3. compute_validation._fixed_successor_desc 对齐 freeze_window / merged_execution_group。"""
    import pickle

    from core.models.workbench_run_compute import CandidateRunInputError, RejectedRunResult
    from core.services.scheduler.run.optimizer.search_budget import SearchBudgetExhausted
    from core.services.workbench.run import compute as run_compute
    from core.services.workbench.run import compute_validation
    from core.services.workbench.run.worker import business_rejection_receipt
    from data.repositories.workbench_run_repo import WorkbenchRunRepository

    # 1. 预算耗尽在共同出口定型为 FailedReceipt / RejectedRunResult，可直接跨 spawn 子进程 pickle 传输。
    receipt = business_rejection_receipt(SearchBudgetExhausted("急单按期方案在预算内未能完成计算。"))
    assert receipt is not None
    rejected = RejectedRunResult(result_body=receipt, entry_digests=({}, None, None))
    assert isinstance(rejected, RejectedRunResult)
    assert rejected.result_body.state == "failed" and rejected.result_body.error["code"] == "candidate_time_budget_reached"
    restored = pickle.loads(pickle.dumps(rejected))
    assert restored == rejected
    assert restored.result_body.error["code"] == "candidate_time_budget_reached"
    assert restored.result_body.diagnostic is not None
    assert "急单按期方案在预算内未能完成计算。" in restored.result_body.diagnostic["message"]

    # 2. _fixed_successor_desc 来源键对齐 fixed_topology.earliest_fixed_successor_by_op 真实 seed_source 值。
    assert "不重排时段" in compute_validation._fixed_successor_desc("freeze_window", "2026-09-09 08:30:00")
    assert "合并外协组" in compute_validation._fixed_successor_desc("merged_execution_group", "2026-09-09 08:30:00")

    # 3. 经真实 run_strategy_cards 编排 + 可控时钟覆盖两类预算耗尽场景：
    #    (a) B 卡完成（全切点发布复核失败）而 C 卡因预算耗尽跳过；
    #    (b) B 卡首切点发布复核失败、后续切点因预算耗尽跳过且 C 卡跳过。
    #    两种场景下 Worker 均精确落盘 candidate_time_budget_reached 与统一预算指引，诊断保留原始细节。
    from dataclasses import replace as dc_replace

    raw_err = CandidateRunInputError(
        "candidate_predecessor_blocked_by_fixed_successor",
        "批次 B1 第 1 道受固定后道约束无法排入。",
        issues=[{"code": "candidate_predecessor_blocked_by_fixed_successor", "message": "批次 B1 第 1 道受固定后道约束无法排入。"}],
    )

    expected_budget_msg = "在当前计算时间内未能生成可用排产方案，这次排产没有完成。请适当增加计算时间或缩小排产范围后重试。"
    case = candidate_case
    case.operation("B1", seq=2, op_code="B1-20", machine_id="M1", operator_id="O1", unit_hours=0.5)
    case.conn.commit()
    _, v1 = _execute_run(case, "budget-preserve-v1", "B1", end_date="2026-09-12")
    _adopt(case, "budget-preserve-v1", v1["candidates"][0]["candidate_ref"])

    real_prepare_resources = run_compute.prepare_solver_resources

    def _run_with_budget_trigger(*batch_ids: str, key: str, expire_on_call: int):
        fake_clock = [0.0]
        validate_calls = [0]

        def _clocked_resources(*args, **kwargs):
            return dc_replace(real_prepare_resources(*args, **kwargs), clock=lambda: fake_clock[0])

        def _rejecting_validate(*_args, **_kwargs):
            validate_calls[0] += 1
            if validate_calls[0] == expire_on_call:
                fake_clock[0] = 1000.0
            raise raw_err

        prepared = PreflightService(case.conn).evaluate_input(
            case.settings(*batch_ids, start_date="2026-09-09", end_date="2026-09-12"),
            material_day=date.today().isoformat(), evaluated_at=RUN_NOW,
        )
        input_ref = issue_preflight_input_token(prepared)[0]
        svc = run_service(case.conn, clock=lambda: RUN_NOW)
        preview = svc.preview(admit_preflight_input_token(input_ref), now=RUN_NOW)
        accepted = svc.accept(input_ref, preview["write_context"]["write_token"], key)
        with monkeypatch.context() as patch:
            patch.setattr(run_compute, "prepare_solver_resources", _clocked_resources)
            patch.setattr(run_compute, "_validate_publication_candidate", _rejecting_validate)
            worker = WorkbenchRunWorker(case.conn, clock=lambda: RUN_NOW)
            outcome = worker.execute(accepted["run_ref"], admit_claim=nullcontext(True))
            assert outcome["state"] == "failed"
            assert outcome["error"]["code"] == "candidate_time_budget_reached"
        row = WorkbenchRunRepository(case.conn).get(accepted["run_ref"])
        assert row is not None and row["state"] == "failed"
        receipt = CandidateStore(case.conn).receipt(row)
        assert receipt is not None and receipt.error is not None and receipt.diagnostic is not None
        return receipt, validate_calls[0]

    # (a) 无急单：A 卡（第 1 次）与 B 卡（第 2 次，正常跑完）均被发布复核拒绝，随后时钟超预算导致 C 卡跳过。
    receipt_c_skip, calls_c_skip = _run_with_budget_trigger("B1", key="budget-preserve-c-skip", expire_on_call=2)
    assert calls_c_skip == 2
    assert receipt_c_skip.error == {"code": "candidate_time_budget_reached", "message": expected_budget_msg}
    assert "固定后道约束" not in receipt_c_skip.error["message"]
    assert receipt_c_skip.diagnostic["exception_type"] == "SearchBudgetExhausted"
    assert "固定后道约束" in receipt_c_skip.diagnostic["message"]
    assert "全厂重新统筹在预算内未找到新解" in receipt_c_skip.diagnostic["message"]

    # (b) 加急单产生多切点：A 卡（第 1 次）与 B 卡首切点（第 2 次）发布复核失败，B 卡后续切点与 C 卡因预算耗尽跳过。
    case.batch("R1", priority="urgent", due_date="2026-09-10")
    case.operation("R1", seq=1, op_code="R1-10", machine_id="M1", operator_id="O1", unit_hours=0.5)
    case.conn.commit()
    receipt_b_mid, calls_b_mid = _run_with_budget_trigger("B1", "R1", key="budget-preserve-b-mid", expire_on_call=2)
    assert calls_b_mid == 2
    assert receipt_b_mid.error == {"code": "candidate_time_budget_reached", "message": expected_budget_msg}
    assert "固定后道约束" not in receipt_b_mid.error["message"]
    assert receipt_b_mid.diagnostic["exception_type"] == "SearchBudgetExhausted"
    assert "急单按期方案在预算内未能完成计算" in receipt_b_mid.diagnostic["message"]
