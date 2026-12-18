"""Batch 5 R4 策略卡与解码回归：A1 四配置解码与采用、A3 两急单下 B 卡的保留与落排、A4 缩窗采用与独立 C、A5/A9 部分解不可比；
B6 R15-A3 普通与分件混排的固定前后道时窗。"""

from __future__ import annotations

import json
from contextlib import nullcontext
from datetime import date, datetime

import pytest

from core.models.duration import HOUR_US
from core.models.enums import RunCandidateStrategyRole
from core.services.workbench.execution.production_report import WorkbenchProductionReportService
from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.decision_selection_explanation import objective_winner_reason_text
from core.services.workbench.run.candidate_payload_checks import fixed_successor_desc
from core.services.workbench.run.decision import load_run_decision
from core.services.workbench.run.decision_process import (
    normalize_process_filters,
    process_details,
    resolve_process_filters,
)
from core.services.workbench.run.decision_source import admit_decision_query
from core.services.workbench.run.preflight import PreflightService
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.shared.local_datetime import datetime_to_us
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.identity_metadata_support import insert_row
from tests.workbench.run_candidate_adoption_support import INTENT
from tests.workbench.run_candidate_adoption_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_candidate_adoption_support import service as adoption_service
from tests.workbench.run_candidate_support import api
from tests.workbench.run_decision_support import read_view, snapshot_source
from tests.workbench.run_jobs_support import service as run_service
from tests.workbench.test_strategy_cards import primary_winner_entry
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
    result = WorkbenchRunWorker(case.conn, clock=lambda: evaluated_at, solve_host=SHARED_SOLVE_HOST).execute(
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
    data, _ = read_view(load_run_decision,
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
    op_b0 = case.operation("B0", machine_id="M1", operator_id="O1", setup_us=0, unit_us=HOUR_US)
    case.conn.execute("UPDATE Batches SET quantity=4, due_date='2026-09-12', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=900000000 WHERE id=?", (case.op_id,))
    op2 = case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    op3 = case.operation("B1", seq=3, machine_id="M1", operator_id="O1", setup_us=0, unit_us=HOUR_US // 20)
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

    case.config(graph_analysis_mode=graph_mode, dispatch_mode=dispatch_mode, algo_mode="improve", search_depth_tier="fast")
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
        with snapshot_source(case.conn, run_ref, admitted_query=admit_decision_query()) as source:
            saved = source.saved_process
        assert sum(stage["decodes"] for target in saved["targets"].values() for stage in target["stages"]
                   if stage["phase"] == "graph_ready") > 0
        assert saved["scopes"] and all(
            scope["is_complete"] is True
            and scope["objective_scope"] == "all_batches"
            and scope["components_known"] is True
            and len(scope["scheduled_operation_refs"]) == 4
            and len(scope["complete_batch_refs"]) == 2
            for scope in saved["scopes"].values()
        )
        for target in saved["targets"].values():
            assert target["points"] and all(pt["score"][0] == 0 for pt in target["points"])

    adopted = _adopt(case, f"a1-v2-{graph_mode}-{dispatch_mode}", cand_ref, now=now[0])
    assert adopted["version"] == 2


def test_a3_rush_card_keeps_old_a_shifts_old_b_and_drops_old_c_for_two_rushes(candidate_case):
    """A3：FIFO 下两日 16h 窗口插两急单，B 卡按原计划扰动最小保留 OLD_A 原安排、OLD_B 后移、OLD_C 落排，两急单都排入。"""
    case = candidate_case
    case.config(sort_strategy="fifo")
    for bid, qty in (("OLD_A", 2), ("OLD_B", 2), ("OLD_C", 4)):
        case.batch(bid, quantity=qty, due_date="2026-09-12", priority="normal")
    op_a = case.operation("OLD_A", setup_us=0, unit_us=HOUR_US)
    op_b = case.operation("OLD_B", setup_us=0, unit_us=HOUR_US)
    op_c = case.operation("OLD_C", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()

    # 两日 16h 窗口插两急单 FAST(6h, 09日交期) 与 NO_DUE(6h, 无交期)。
    _, v1 = _execute_run(case, "a3-v1", "OLD_A", "OLD_B", "OLD_C", end_date="2026-09-12")
    _adopt(case, "a3-v1", v1["candidates"][0]["candidate_ref"])

    case.batch("FAST", quantity=6, due_date="2026-09-09", priority="critical")
    op_fast = case.operation("FAST", setup_us=0, unit_us=HOUR_US)
    case.batch("NO_DUE", quantity=6, due_date="9999-12-31", priority="critical")
    op_no_due = case.operation("NO_DUE", setup_us=0, unit_us=HOUR_US)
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


@pytest.mark.parametrize(
    "adopt_role",
    [RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value, RunCandidateStrategyRole.GLOBAL_REOPTIMIZE.value],
)
def test_a4_narrowed_window_b_and_reused_c_both_preview_and_adopt(candidate_case, adopt_role):
    """A4 ①：两道 6h 缩窗至首日跨日例中，B 与复用 B 的 C 分别从 V1 持票采用至 V2，均保留次日 12:00 尾段及 baseline_fill。"""
    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=6, due_date='2026-09-13', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=3600000000 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=6, due_date="2026-09-13", priority="normal")
    op_b2 = case.operation("B2", setup_us=0, unit_us=HOUR_US)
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
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=3600000000 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=2, due_date="2026-09-15", priority="normal")
    case.operation("B2", op_type_id="T2", op_type_name="Milling", setup_us=0, unit_us=HOUR_US)
    case.config(objective="min_changeover", algo_mode="improve", search_depth_tier="fast")
    case.conn.commit()
    _, v1 = _execute_run(case, "a4-ind-v1", "B1", "B2", end_date="2026-09-15")
    _adopt(case, "a4-ind-v1", v1["candidates"][0]["candidate_ref"])

    case.batch("R_T2", quantity=2, due_date="2026-09-09", priority="critical")
    case.operation("R_T2", op_type_id="T2", op_type_name="Milling", setup_us=0, unit_us=HOUR_US)
    case.batch("B3", quantity=2, due_date="2026-09-15", priority="normal")
    case.operation("B3", op_type_id="T1", op_type_name="Turning", setup_us=0, unit_us=HOUR_US)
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
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=3600000000 WHERE id=?", (case.op_id,))
    case.conn.commit()

    _, v1 = _execute_run(case, "a5-v1", "B1", start_date="2026-09-09", end_date="2026-09-09")
    _adopt(case, "a5-v1", v1["candidates"][0]["candidate_ref"])

    case.batch("R1", quantity=8, due_date="2026-09-09", priority="critical")
    case.operation("R1", setup_us=0, unit_us=HOUR_US)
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
    assert ov["selection_basis"]["strategy_cards"]["primary_winner_relation"] == "unavailable"
    assert ov["selection_basis"]["explanation"]["issues"] == []
    client = api(case)
    _, primary_entry = primary_winner_entry(client, run_ref)
    assert primary_entry["state"] == "unavailable"
    assert primary_entry["text"] == objective_winner_reason_text("partial_scopes_incomparable")

    with snapshot_source(case.conn, run_ref, admitted_query=admit_decision_query()) as source:
        saved = source.saved_process
        assert set(saved["targets"]) == expected_objectives
        for target_name in expected_objectives:
            target = saved["targets"][target_name]
            assert target["winner_reason_code"] == "partial_scopes_incomparable"
            assert target["points"] and all("final" not in pt["flags"] for pt in target["points"])
            details = process_details(
                source, resolve_process_filters(source, normalize_process_filters(objective=target_name)), size=20
            )
            assert details["progress"]["winner_reason_code"] == "partial_scopes_incomparable"
            assert details["progress"]["winner_reason_text"] == objective_winner_reason_text("partial_scopes_incomparable")


def test_r15_a3_mixed_piece_run_bounds_paused_successor_and_leaves_its_chain_unscheduled(candidate_case):
    """R15-A3：在用正式版 B1 第 2 道 08:30 首实开后登记暂停（不入种子），第 1 道因 M1 停机赶不到 08:30 前完工；同时
    勾选健康普通批 B0 与独立分件批 BP 混排时，固定后道时窗照样生效：B0、BP 正常出任务，B1 整链记未排，整轮为 partial。"""
    case = candidate_case
    _add_machine_operator(case, "M2", "O2")
    case.conn.execute("UPDATE Batches SET quantity=2, due_date='2026-09-12', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=1800000000 WHERE id=?", (case.op_id,))
    op2 = case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US // 2)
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
    op_b0 = case.operation("B0", setup_us=0, unit_us=HOUR_US // 2)
    case.batch("BP", quantity=2, due_date="2026-09-12", priority="normal")
    pieces = [case.operation("BP", seq=10, piece_id=piece, op_code=f"BP-{piece}-10", machine_id="M2", operator_id="O2",
                             setup_us=0, unit_us=HOUR_US // 2) for piece in ("A", "B")]
    case.conn.commit()

    run_ref, result = _execute_run(
        case, "r15-a3-mixed", "B0", "BP", evaluated_at=datetime(2026, 9, 9, 9, 10),
        start_date="2026-09-09", end_date="2026-09-12",
    )
    assert result["state"] == "partial", result
    tasks = _tasks_by_op(case, _overview(case, run_ref)["selection_basis"]["selected_candidate_ref"])
    assert {op_b0, *pieces} <= set(tasks) and not {case.op_id, op2} & set(tasks)


def test_mandatory_fixed_successor_downtime_infeasible_reports_exact_attribution_not_missing_or_budget(candidate_case):
    """预检放行但班表/停机导致前道排不进固定续占后道首实开之前：三卡全被拒，整轮按拒绝行定型为业务拒绝，
    失败回执精确归因到批次、待排前道与固定后道时刻，不误报漏选前道。"""
    from data.repositories.workbench_run_repo import WorkbenchRunRepository

    case = candidate_case
    _add_machine_operator(case, "M2", "O2")
    case.conn.execute("UPDATE Batches SET quantity=2, due_date='2026-09-12', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=1800000000 WHERE id=?", (case.op_id,))
    op2 = case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US // 2)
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

    worker = WorkbenchRunWorker(case.conn, clock=clock, solve_host=SHARED_SOLVE_HOST)
    outcome = worker.execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert outcome["state"] == "failed"
    assert outcome["error"]["code"] == "candidate_predecessor_blocked_by_fixed_successor"
    assert "B1" in outcome["error"]["message"]
    assert "第 1 道" in outcome["error"]["message"]
    assert "第 2 道" in outcome["error"]["message"]
    assert "2026-09-09 08:30:00" in outcome["error"]["message"]
    assert "漏掉了前道" not in outcome["error"]["message"]

    row = WorkbenchRunRepository(case.conn).head(accepted["run_ref"])
    assert row is not None and row["state"] == "failed"
    receipt = CandidateStore(case.conn).receipt(row)
    assert receipt is not None and receipt.error is not None
    assert receipt.error["code"] == "candidate_predecessor_blocked_by_fixed_successor"
    assert "2026-09-09 08:30:00" in receipt.error["message"]


def test_fixed_successor_description_names_freeze_window_and_merged_execution_group():
    """固定后道说明按后继依据的真实取值（不重排时段、合并外协组）给出中文说法。"""
    start = datetime(2026, 9, 9, 8, 30)
    assert fixed_successor_desc("freeze_window", start) == "因不重排时段保持从 2026-09-09 08:30:00 开工"
    assert fixed_successor_desc("merged_execution_group", start) == "合并外协组已固定从 2026-09-09 08:30:00 开始"
