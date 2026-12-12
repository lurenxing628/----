"""Batch 5 T3：A/B/C 三张策略卡端到端真实解码器回归（覆盖裁决单 T3 测试 1～8）。"""

from contextlib import nullcontext
from datetime import date, datetime, timedelta

import pytest

from core.models.enums import PlanImpactReferenceKind, PlanImpactTargetKind, RunCandidateStrategyRole
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.run.decision import read_run_decision, read_run_decision_summary
from core.services.workbench.run.decision_source import admit_decision_query
from core.services.workbench.run.preflight import PreflightService
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.shared.local_datetime import datetime_to_us
from data.repositories.machine_downtime_repo import MachineDowntimeRepository
from data.repositories.workbench_plan_impacts_repo import WorkbenchPlanImpactsRepository
from tests.workbench.identity_metadata_support import insert_row
from tests.workbench.run_candidate_adoption_support import INTENT
from tests.workbench.run_candidate_adoption_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_candidate_adoption_support import service as adoption_service
from tests.workbench.run_jobs_support import service as run_service
from web.routes.workbench.preflight import admit_preflight_input_token, issue_preflight_input_token

RUN_NOW = datetime(2026, 9, 9, 7, 30, 0)


def _execute_run(case, key, *batches, evaluated_at=RUN_NOW, **settings):
    raw = case.settings(*batches, **settings) if batches else dict(case.settings("B1", **settings), batch_refs=[])
    prepared = PreflightService(case.conn).evaluate_input(
        raw, material_day=date.today().isoformat(), evaluated_at=evaluated_at
    )
    assert prepared.data["blockers"] == [], prepared.data["blockers"]
    input_ref = issue_preflight_input_token(prepared)[0]
    svc = run_service(case.conn, clock=lambda: evaluated_at)
    preview = svc.preview(admit_preflight_input_token(input_ref), now=evaluated_at)
    assert preview["write_context"]["capabilities"]["scheduling.run"] is True, preview
    accepted = svc.accept(input_ref, preview["write_context"]["write_token"], f"strategy-cards-run-{key}")
    result = WorkbenchRunWorker(case.conn, clock=lambda: evaluated_at).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    assert result["state"] in ("complete", "partial"), result
    return accepted["run_ref"], result


def _adopt(case, key, candidate_ref):
    adopter = adoption_service(case.conn)
    checked = adopter.preview(candidate_ref)
    assert checked["validation"]["can_adopt"] is True, checked
    outcome = adopter.adopt(
        candidate_ref, checked["write_context"]["write_token"], f"strategy-cards-adopt-{key}", INTENT
    )
    assert outcome["result"] == "committed", outcome
    return outcome["data"]["official_plan"]


def _decision_overview(case, run_ref, **query_kwargs):
    data, _ = read_run_decision(
        case.conn,
        run_ref,
        bind_snapshot=lambda scope, state: {"scope": scope, "state": state},
        admitted_query=admit_decision_query(**query_kwargs),
    )
    return data


def _decision_summary(case, run_ref, **query_kwargs):
    data, _ = read_run_decision_summary(
        case.conn,
        run_ref,
        bind_snapshot=lambda scope, state: {"scope": scope, "state": state},
        admitted_query=admit_decision_query(**query_kwargs),
    )
    return data


def _add_machine_operator(case, machine_id, operator_id, *, op_type_id="T1"):
    case.conn.execute("INSERT INTO Machines(machine_id,name,status) VALUES (?,?, 'active')", (machine_id, f"设备{machine_id}"))
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES (?,?)", (machine_id, op_type_id))
    case.conn.execute("INSERT INTO Operators(operator_id,name,status) VALUES (?,?, 'active')", (operator_id, f"人员{operator_id}"))
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id,is_primary,skill_level) VALUES (?,?,'yes','normal')", (operator_id, machine_id))
    case.conn.execute("INSERT INTO WorkbenchOperatorProfiles(operator_id,skills_declared) VALUES (?,1)", (operator_id,))
    case.conn.execute("INSERT INTO OperatorSkill(operator_id,op_type_id,skill_level,is_primary) VALUES (?,?,'normal','yes')", (operator_id, op_type_id))


def _add_downtime(case, machine_id, start_dt: datetime, end_dt: datetime, *, reason="maintenance"):
    insert_row(case.conn, "MachineDowntimes", dict(
        machine_id=machine_id, scope_type="machine", scope_value=machine_id,
        start_time=start_dt.strftime("%Y-%m-%d %H:%M:%S"), end_time=end_dt.strftime("%Y-%m-%d %H:%M:%S"),
        start_us=datetime_to_us(start_dt), end_us=datetime_to_us(end_dt), reason_code=reason, status="active",
    ))


def _task_by_op_id(case, candidate_ref):
    store = CandidateStore(case.conn)
    return {row["op_id"]: row for row in store.tasks(candidate_ref)}


def test_first_run_without_baseline_keeps_business_cards_and_null_strategy_role(candidate_case):
    """T3 测试 1：首次无基线排产保持现行业务目标代表卡，strategy_role 为空。"""
    case = candidate_case
    run_ref, _ = _execute_run(case, "first", "B1")
    summary = _decision_summary(case, run_ref)
    assert summary["candidates"]
    assert all(cand["strategy_role"] is None for cand in summary["candidates"])
    assert summary["selection_basis"]["strategy_cards"] is None
    assert summary["scope"]["comparison_mode"] == "candidates"
    assert summary["scope"]["reference"]["candidate_ref"] == summary["scope"]["selected_candidate_ref"]


def test_strategy_cards_a_b_c_rush_minimal_shift_and_default_b_minus_a(candidate_case):
    """T3 测试 2：有底盘 + 特急新单争用唯一设备，A 令急单超期、B 最小顺延使急单按期、C 不劣于 B、默认 B−A 且账单归因准确。"""
    case = candidate_case
    # B1 4h (08:00-12:00), B2 4h (13:00-17:00) on sole machine M1/O1, both due 09-11
    case.conn.execute("UPDATE Batches SET quantity=4, due_date='2026-09-11', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0, unit_hours=1.0 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=4, due_date="2026-09-11", priority="normal")
    op_b2 = case.operation("B2", setup_hours=0, unit_hours=1.0)
    case.conn.commit()

    _, v1 = _execute_run(case, "v1", "B1", "B2", end_date="2026-09-12")
    _adopt(case, "v1", v1["candidates"][0]["candidate_ref"])

    # 插入特急新单 R1（4h，交期 09-09 → 须在 09-10 00:00 前完工）
    case.batch("R1", quantity=4, due_date="2026-09-09", priority="critical")
    op_r1 = case.operation("R1", setup_hours=0, unit_hours=1.0)
    case.conn.commit()

    run_ref, _ = _execute_run(case, "v2", "R1", end_date="2026-09-12")
    overview = _decision_overview(case, run_ref)
    by_role = {cand["strategy_role"]: cand for cand in overview["candidates"]}
    assert set(by_role) == {
        RunCandidateStrategyRole.INSERT_ONLY.value,
        RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value,
        RunCandidateStrategyRole.GLOBAL_REOPTIMIZE.value,
    }
    card_a = by_role[RunCandidateStrategyRole.INSERT_ONLY.value]
    card_b = by_role[RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value]
    card_c = by_role[RunCandidateStrategyRole.GLOBAL_REOPTIMIZE.value]

    assert card_a["label"] == "A 原计划不动·见缝插针"
    assert card_b["label"] == "B 急单按期·最小顺延（推荐）"
    assert card_c["label"] == "C 全厂重新统筹"

    # 默认推荐 B，首屏默认对照 B−A
    assert overview["selection_basis"]["selected_candidate_ref"] == card_b["candidate_ref"]
    assert overview["scope"]["selected_candidate_ref"] == card_b["candidate_ref"]
    assert overview["scope"]["comparison_mode"] == "candidates"
    assert overview["scope"]["reference"]["candidate_ref"] == card_a["candidate_ref"]

    # A 保留 B1 与 B2 原安排，急单 R1 被挤到 09-10 超期
    tasks_a = _task_by_op_id(case, card_a["candidate_ref"])
    assert tasks_a[case.op_id]["retention_reason"] == "baseline_fill"
    assert tasks_a[op_b2]["retention_reason"] == "baseline_fill"
    assert tasks_a[op_r1]["end_time"] >= datetime(2026, 9, 10, 0, 0, 0)

    # B 保留 B1（08-12），仅顺延 B2，让 R1 在 09-09 按期完工
    tasks_b = _task_by_op_id(case, card_b["candidate_ref"])
    assert tasks_b[case.op_id]["retention_reason"] == "baseline_fill"
    assert tasks_b[op_b2]["retention_reason"] == "none"
    assert tasks_b[op_r1]["end_time"] < datetime(2026, 9, 10, 0, 0, 0)

    sc = overview["selection_basis"]["strategy_cards"]
    assert sc["insert_only"]["available"] is True
    assert sc["rush_minimal_shift"]["cut_status"] == "latest_feasible"
    assert sc["rush_minimal_shift"]["unmet_rush_batch_ids"] == []
    assert sc["default_comparison"] == {
        "comparison_mode": "candidates",
        "reference_candidate_ref": card_a["candidate_ref"],
    }

    # C←B 完整继承 B1 的 baseline_fill，来源事件为复用事件且指向 B
    tasks_c = _task_by_op_id(case, card_c["candidate_ref"])
    assert sc["global_reoptimize"]["reused_from_role"] == RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value
    assert (tasks_c[case.op_id]["retention_reason"], tasks_c[op_b2]["retention_reason"]) == ("baseline_fill", "none")
    c_ev = {ev["event_id"]: ev for ev in _saved_process(case, run_ref)["events"]}[card_c["search_evidence_ref"]["source_event_id"]]
    assert (c_ev["event_type"], c_ev["source_event_ref"]) == ("local_reuse", card_b["search_evidence_ref"]["source_event_id"])
    primary = overview["selection_basis"]["primary_objective"]
    assert tuple(card_c["evaluations"][primary]["score"]) <= tuple(card_b["evaluations"][primary]["score"])

    # 影响账单：A 对正式版为 site_deviation，B 对 A 为 plan_difference
    impacts_repo = WorkbenchPlanImpactsRepository(case.conn)
    plan_ref = case.conn.execute("SELECT plan_ref FROM ScheduleHistory WHERE version=1").fetchone()[0]
    a_off = impacts_repo.list_impacts(
        target_kind=PlanImpactTargetKind.RUN_CANDIDATE.value,
        target_ref=card_a["candidate_ref"],
        reference_kind=PlanImpactReferenceKind.OFFICIAL_PLAN.value,
        reference_ref=plan_ref,
    )
    assert a_off and all(row["attribution_kind"] == "site_deviation" for row in a_off)
    b_vs_a = impacts_repo.list_impacts(
        target_kind=PlanImpactTargetKind.RUN_CANDIDATE.value,
        target_ref=card_b["candidate_ref"],
        reference_kind=PlanImpactReferenceKind.RUN_CANDIDATE.value,
        reference_ref=card_a["candidate_ref"],
    )
    assert b_vs_a and all(row["attribution_kind"] == "plan_difference" for row in b_vs_a)


def test_b_card_non_monotonic_cutpoint_finds_middle_on_time_solution(candidate_case):
    """T3 测试 3：非单调场景（保 2→超期，保 1→按期，保 0→超期），B 从晚向早扫描命中中间按期切点。"""
    case = candidate_case
    _add_machine_operator(case, "M2", "O2")
    # B1 (2h on M1, 08:00-10:00) + B2 (6h on M2, 10:00-17:00); M2 has 08:00-09:00 downtime on 09-09
    case.conn.execute("UPDATE Batches SET quantity=2, due_date='2026-09-12', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0, unit_hours=1.0 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=6, due_date="2026-09-12", priority="normal")
    op_b2 = case.operation("B2", machine_id="M2", operator_id="O2", setup_hours=0, unit_hours=1.0)
    _add_downtime(case, "M2", datetime(2026, 9, 9, 8, 0), datetime(2026, 9, 9, 9, 0))
    case.conn.commit()

    _, v1 = _execute_run(case, "nm-v1", "B1", "B2", end_date="2026-09-12")
    _adopt(case, "nm-v1", v1["candidates"][0]["candidate_ref"])
    # 确认 v1 中 B2 在 M2 的 09:00-16:00（晚于 B1 的 08:00-10:00）
    b2_start = case.conn.execute("SELECT start_us FROM Schedule WHERE version=1 AND op_id=?", (op_b2,)).fetchone()[0]
    b1_start = case.conn.execute("SELECT start_us FROM Schedule WHERE version=1 AND op_id=?", (case.op_id,)).fetchone()[0]
    assert b2_start > b1_start

    # 插入两张急单：R_CRIT (critical, 3h, 自动分配 OT1, due 09-09) 与 R_URG (urgent, 6h, 指定 M1/O1, due 09-09)
    # 保 2（B1+B2）：M1 10:00 空、M2 16:00 空 → R_CRIT 走 M1 10-14 → R_URG 跨天超期
    # 保 1（仅保 B1，放 B2）：M2 09:00 空、M1 10:00 空 → R_CRIT 走 M2 09-12，R_URG 走 M1 10-17 → 双按期！
    # 保 0（全放）：M1 08:00 空、M2 09:00 空 → R_CRIT 抢 M1 08-11 → R_URG 从 11:00 排 6h 跨天超期
    case.batch("R_CRIT", quantity=3, due_date="2026-09-09", priority="critical")
    op_rc = case.operation("R_CRIT", machine_id=None, operator_id=None, setup_hours=0, unit_hours=1.0)
    case.batch("R_URG", quantity=6, due_date="2026-09-09", priority="urgent")
    op_ru = case.operation("R_URG", machine_id="M1", operator_id="O1", setup_hours=0, unit_hours=1.0)
    case.conn.commit()

    run_ref, _ = _execute_run(case, "nm-v2", "R_CRIT", "R_URG", end_date="2026-09-12")
    overview = _decision_overview(case, run_ref)
    by_role = {cand["strategy_role"]: cand for cand in overview["candidates"]}
    card_a = by_role[RunCandidateStrategyRole.INSERT_ONLY.value]
    card_b = by_role[RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value]

    tasks_a = _task_by_op_id(case, card_a["candidate_ref"])
    assert tasks_a[op_ru]["end_time"] >= datetime(2026, 9, 10, 0, 0, 0)

    tasks_b = _task_by_op_id(case, card_b["candidate_ref"])
    assert tasks_b[case.op_id]["retention_reason"] == "baseline_fill"
    assert tasks_b[op_b2]["retention_reason"] == "none"
    assert tasks_b[op_rc]["end_time"] < datetime(2026, 9, 10, 0, 0, 0)
    assert tasks_b[op_ru]["end_time"] < datetime(2026, 9, 10, 0, 0, 0)
    assert overview["selection_basis"]["strategy_cards"]["rush_minimal_shift"]["cut_status"] == "latest_feasible"


def test_b_card_all_released_still_unmet_ranks_by_rush_and_reports_unmet(candidate_case):
    """T3 测试 4：全让仍救不全全部急单，B 按按期急单数→总拖期→老工序变动择优，并列出未达标急单与状态。"""
    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=2, due_date='2026-09-12', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0, unit_hours=1.0 WHERE id=?", (case.op_id,))
    case.conn.commit()

    _, v1 = _execute_run(case, "unmet-v1", "B1", end_date="2026-09-12")
    _adopt(case, "unmet-v1", v1["candidates"][0]["candidate_ref"])

    # R1(3h) + R2(7h) = 10h > 单日 8h 产能，全让也只能保住 R1，R2 必然超期
    case.batch("R1", quantity=3, due_date="2026-09-09", priority="critical")
    op_r1 = case.operation("R1", setup_hours=0, unit_hours=1.0)
    case.batch("R2", quantity=7, due_date="2026-09-09", priority="urgent")
    op_r2 = case.operation("R2", setup_hours=0, unit_hours=1.0)
    case.conn.commit()

    run_ref, _ = _execute_run(case, "unmet-v2", "R1", "R2", end_date="2026-09-12")
    overview = _decision_overview(case, run_ref)
    b_info = overview["selection_basis"]["strategy_cards"]["rush_minimal_shift"]
    assert b_info["cut_status"] == "all_released_unmet"
    assert b_info["unmet_rush_batch_ids"] == ["R2"]
    card_b = next(c for c in overview["candidates"] if c["strategy_role"] == RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value)
    tasks_b = _task_by_op_id(case, card_b["candidate_ref"])
    assert tasks_b[op_r1]["end_time"] < datetime(2026, 9, 10, 0, 0, 0)
    assert tasks_b[op_r2]["end_time"] >= datetime(2026, 9, 10, 0, 0, 0)


@pytest.mark.parametrize("auto_assign_enabled", [True, False])
def test_b_card_secondary_machine_relaxation_respects_auto_assign_toggle(candidate_case, auto_assign_enabled):
    """T3 测试 5：老批被挤超期且存在合格副机台 M2/O2，开自动分配时 B 改派使老批按期并计改机数=1；关时不改派。"""
    case = candidate_case
    _add_machine_operator(case, "M2", "O2")
    policy = "auto_assign" if auto_assign_enabled else "exclude"
    # 老批 B1（4h，指定 M1/O1，交期 09-09）在 v1 按期完工（08:00-12:00）
    case.conn.execute("UPDATE Batches SET quantity=4, due_date='2026-09-09', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0, unit_hours=1.0 WHERE id=?", (case.op_id,))
    case.conn.commit()

    _, v1 = _execute_run(
        case, f"relax-v1-{auto_assign_enabled}", "B1", end_date="2026-09-12", missing_resource_policy=policy
    )
    _adopt(case, f"relax-v1-{auto_assign_enabled}", v1["candidates"][0]["candidate_ref"])

    # 插入特急新单 R1（6h，固定 M1/O1，交期 09-09）把 B1 挤到 09-10 超期
    case.batch("R1", quantity=6, due_date="2026-09-09", priority="critical")
    op_r1 = case.operation("R1", machine_id="M1", operator_id="O1", setup_hours=0, unit_hours=1.0)
    case.conn.commit()

    run_ref, _ = _execute_run(
        case, f"relax-v2-{auto_assign_enabled}", "R1", end_date="2026-09-12", missing_resource_policy=policy
    )
    overview = _decision_overview(case, run_ref)
    card_b = next(c for c in overview["candidates"] if c["strategy_role"] == RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value)
    tasks_b = _task_by_op_id(case, card_b["candidate_ref"])
    b_info = overview["selection_basis"]["strategy_cards"]["rush_minimal_shift"]

    assert tasks_b[op_r1]["end_time"] < datetime(2026, 9, 10, 0, 0, 0)
    if auto_assign_enabled:
        assert tasks_b[case.op_id]["machine_id"] == "M2"
        assert tasks_b[case.op_id]["operator_id"] == "O2"
        assert tasks_b[case.op_id]["end_time"] < datetime(2026, 9, 10, 0, 0, 0)
        assert b_info["machine_change_count"] == 1
    else:
        assert tasks_b[case.op_id]["machine_id"] == "M1"
        assert tasks_b[case.op_id]["end_time"] >= datetime(2026, 9, 10, 0, 0, 0)
        assert b_info["machine_change_count"] == 0


@pytest.mark.parametrize("auto_assign_enabled", [True, False])
def test_b_card_same_machine_operator_swap_relaxation_and_full_round_process_winner(candidate_case, auto_assign_enabled):
    """R2 回归：同机换人松弛（M1/O1->M1/O2，换机=0、cut_status=relaxed_feasible）与全轮过程曲线/导出 final 指向 B 松弛赢家。"""
    from core.services.workbench.run.decision_process import (
        normalize_process_filters,
        process_export_records,
        read_process_details,
        resolve_process_filters,
    )
    from core.services.workbench.run.decision_process_export import process_export_tables
    from core.services.workbench.run.decision_session import decision_read

    case = candidate_case
    # M2 与 O1 绑定（急单用 M2/O1），O2 仅获 M1 授权与 T1 技能（无副机台、仅同机换人可行）
    case.conn.execute("INSERT INTO Machines(machine_id,name,status) VALUES ('M2','设备M2','active')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')")
    case.conn.execute("INSERT INTO Operators(operator_id,name,status) VALUES ('O2','人员O2','active')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id,is_primary,skill_level) VALUES ('O1','M2','yes','normal')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id,is_primary,skill_level) VALUES ('O2','M1','no','normal')")
    case.conn.execute("INSERT INTO WorkbenchOperatorProfiles(operator_id,skills_declared) VALUES ('O2',1)")
    case.conn.execute("INSERT INTO OperatorSkill(operator_id,op_type_id,skill_level,is_primary) VALUES ('O2','T1','normal','yes')")
    policy = "auto_assign" if auto_assign_enabled else "exclude"
    case.conn.execute("UPDATE Batches SET quantity=4, due_date='2026-09-09', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0, unit_hours=1.0 WHERE id=?", (case.op_id,))
    case.conn.commit()

    _, v1 = _execute_run(
        case, f"swap-v1-{auto_assign_enabled}", "B1", end_date="2026-09-12", missing_resource_policy=policy
    )
    _adopt(case, f"swap-v1-{auto_assign_enabled}", v1["candidates"][0]["candidate_ref"])

    case.batch("R1", quantity=6, due_date="2026-09-09", priority="critical")
    op_r1 = case.operation("R1", machine_id="M2", operator_id="O1", setup_hours=0, unit_hours=1.0)
    case.config(objective="min_overdue")
    case.conn.commit()

    run_ref, _ = _execute_run(
        case, f"swap-v2-{auto_assign_enabled}", "R1", end_date="2026-09-12",
        missing_resource_policy=policy,
    )
    overview = _decision_overview(case, run_ref)
    by_role = {c["strategy_role"]: c for c in overview["candidates"]}
    card_b = by_role[RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value]
    tasks_b = _task_by_op_id(case, card_b["candidate_ref"])
    b_info = overview["selection_basis"]["strategy_cards"]["rush_minimal_shift"]
    c_info = overview["selection_basis"]["strategy_cards"]["global_reoptimize"]

    assert tasks_b[op_r1]["end_time"] < datetime(2026, 9, 10, 0, 0, 0)
    assert b_info["machine_change_count"] == 0
    assert b_info["unmet_rush_batch_ids"] == []
    assert b_info["unknown_rush_batch_ids"] == []
    if not auto_assign_enabled:
        assert tasks_b[case.op_id]["machine_id"] == "M1"
        assert tasks_b[case.op_id]["operator_id"] == "O1"
        assert tasks_b[case.op_id]["end_time"] >= datetime(2026, 9, 10, 0, 0, 0)
        assert b_info["cut_status"] == "latest_feasible"
        return

    assert tasks_b[case.op_id]["machine_id"] == "M1"
    assert tasks_b[case.op_id]["operator_id"] == "O2"
    assert tasks_b[case.op_id]["end_time"] < datetime(2026, 9, 10, 0, 0, 0)
    assert b_info["cut_status"] == "relaxed_feasible"
    # C 自算受限固定人机得到 1 超期后复用 B（0 超期）
    assert c_info["reused_from_role"] == RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value

    b_ev_id = card_b["search_evidence_ref"]["source_event_id"]
    filters = normalize_process_filters()
    proc_view, _ = read_process_details(
        case.conn, run_ref, bind_snapshot=lambda scope, state: state,
        filters=filters, admitted_query=admit_decision_query(),
    )
    points = proc_view["progress"]["points"]
    assert proc_view["summary"]["first_improvement_elapsed_ms"] is not None
    assert any("strict_improvement" in pt["flags"] and pt["primary_value"] == 0 and pt["source_event_id"] == b_ev_id for pt in points)
    final_pt = next(pt for pt in points if "final" in pt["flags"])
    assert final_pt["primary_value"] == 0
    assert final_pt["source_event_id"] == b_ev_id

    with decision_read(case.conn, run_ref, admitted_query=admit_decision_query()) as source:
        resolved = resolve_process_filters(source, filters)
        export_data = {**overview, "export_process": process_export_records(source, resolved, include_all_objectives=True)}
        tables = process_export_tables(export_data, {"snapshot_ref": "snap", "as_of": "2026-09-09T07:30:00"})
        pt_rows = [
            row for row in (dict(zip(tables["进步事件"][0], r)) for r in tables["进步事件"][1])
            if row["优化方向"] == "min_overdue"
        ]
        assert any(r["进步标记"] == "评分改善" and r["业务主值"] == 0 and r["来源事件编号"] == b_ev_id for r in pt_rows)
        assert any(r["进步标记"] == "最终记录" and r["业务主值"] == 0 and r["来源事件编号"] == b_ev_id for r in pt_rows)
        act_rows = [
            row for row in (dict(zip(tables["搜索动作"][0], r)) for r in tables["搜索动作"][1])
            if row["优化方向"] == "min_overdue"
        ]
        assert any("最少超期" in r["动作改善方向"] for r in act_rows)


def test_a_infeasible_downtime_omits_a_defaults_b_minus_official_and_marks_impact_reason(candidate_case):
    """T3 测试 6：普通老工序撞新停机令 A 不可行，A 不出卡、整轮不失败、B/C 照出，默认对照切正式版，账单标 original_infeasible。"""
    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=4, due_date='2026-09-11', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0, unit_hours=1.0 WHERE id=?", (case.op_id,))
    case.conn.commit()

    _, v1 = _execute_run(case, "infeas-v1", "B1", end_date="2026-09-12")
    _adopt(case, "infeas-v1", v1["candidates"][0]["candidate_ref"])

    # 在 B1 原安排 08:00-12:00 内加入 M1 停机 09:00-10:00
    _add_downtime(case, "M1", datetime(2026, 9, 9, 9, 0), datetime(2026, 9, 9, 10, 0), reason="breakdown")
    case.conn.commit()

    run_ref, _ = _execute_run(case, "infeas-v2", end_date="2026-09-12")
    overview = _decision_overview(case, run_ref)
    roles = [c["strategy_role"] for c in overview["candidates"]]
    assert RunCandidateStrategyRole.INSERT_ONLY.value not in roles
    assert RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value in roles
    assert RunCandidateStrategyRole.GLOBAL_REOPTIMIZE.value in roles

    sc = overview["selection_basis"]["strategy_cards"]
    assert sc["insert_only"]["available"] is False
    assert sc["insert_only"]["reason"]
    b1_conflict = next(item for item in sc["insert_only"]["conflicts"] if item["batch_id"] == "B1")
    assert b1_conflict["code"] == "locked_downtime_conflict"
    assert "排出的方案都不能采用" not in b1_conflict["message"]
    assert "A 方案无法沿用这个原安排，其他方案可重新排这道工序" in b1_conflict["message"]
    assert sc["rush_minimal_shift"]["cut_status"] == "no_rush_recomputed"
    assert sc["rush_minimal_shift"]["reused_from_role"] is None
    assert sc["default_comparison"] == {"comparison_mode": "admission_official", "reference_candidate_ref": None}
    assert overview["scope"]["comparison_mode"] == "admission_official"

    card_b = next(c for c in overview["candidates"] if c["strategy_role"] == RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value)
    plan_ref = case.conn.execute("SELECT plan_ref FROM ScheduleHistory WHERE version=1").fetchone()[0]
    impacts = WorkbenchPlanImpactsRepository(case.conn).list_impacts(
        target_kind=PlanImpactTargetKind.RUN_CANDIDATE.value,
        target_ref=card_b["candidate_ref"],
        reference_kind=PlanImpactReferenceKind.OFFICIAL_PLAN.value,
        reference_ref=plan_ref,
    )
    b1_impact = next(row for row in impacts if row["batch_ref"] == case.ref("batch", "B1"))
    assert b1_impact["reason_code"] == "original_infeasible"
    _adopt(case, "infeas-v2-b", card_b["candidate_ref"])


def test_b_card_cutpoint_keeps_merged_external_group_atomic(candidate_case):
    """T3 测试 7：合并外协组跨切点释放时整组同进同出，不裂组、不出先后顺序冲突。"""
    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=4, due_date='2026-09-15', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0, unit_hours=1.0 WHERE id=?", (case.op_id,))
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','热处理','external')")
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','外协厂')")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT')")
    insert_row(
        case.conn,
        "ExternalGroups",
        dict(group_id="EG", part_no="P1", start_seq=2, end_seq=3, merge_mode="merged", total_days=1.0, supplier_id="S1"),
    )
    ext_ops = []
    for seq in (2, 3):
        insert_row(case.conn, "PartOperations", dict(
            part_no="P1", seq=seq, op_type_id="EXT", op_type_name="热处理", source="external",
            supplier_id="S1", ext_group_id="EG", setup_hours=None, unit_hours=None, status="active",
        ))
        ext_ops.append(case.operation(
            "B1", seq=seq, op_type_id="EXT", source="external", supplier_id="S1",
            machine_id=None, operator_id=None, setup_hours=None, unit_hours=None, ext_days=None,
        ))
    case.conn.commit()

    _, v1 = _execute_run(case, "mg-v1", "B1", end_date="2026-09-15")
    _adopt(case, "mg-v1", v1["candidates"][0]["candidate_ref"])

    # 插入特急新单 R1（6h，交期 09-09），逼迫释放 B1 的 seq=1（原 08-12），其同批后道合并外协组 (seq=2,3) 须整组释放
    case.batch("R1", quantity=6, due_date="2026-09-09", priority="critical")
    op_r1 = case.operation("R1", setup_hours=0, unit_hours=1.0)
    case.conn.commit()

    run_ref, _ = _execute_run(case, "mg-v2", "R1", end_date="2026-09-15")
    overview = _decision_overview(case, run_ref)
    card_b = next(c for c in overview["candidates"] if c["strategy_role"] == RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value)
    tasks_b = _task_by_op_id(case, card_b["candidate_ref"])
    assert tasks_b[op_r1]["end_time"] < datetime(2026, 9, 10, 0, 0, 0)
    assert tasks_b[ext_ops[0]]["start_time"] == tasks_b[ext_ops[1]]["start_time"]
    assert tasks_b[ext_ops[0]]["end_time"] == tasks_b[ext_ops[1]]["end_time"]
    assert tasks_b[ext_ops[0]]["start_time"] >= tasks_b[case.op_id]["end_time"]
    assert tasks_b[ext_ops[0]]["retention_reason"] == "none"
    assert tasks_b[ext_ops[1]]["retention_reason"] == "none"


def test_strategy_cards_adoption_verifies_reconstructed_retention(candidate_case):
    """T3 测试 8：A/B/C 各自采用重建保留集合与工时账一致，正式采用落库逐行一致。"""
    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=4, due_date='2026-09-11', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0, unit_hours=1.0 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=4, due_date="2026-09-11", priority="normal")
    op_b2 = case.operation("B2", setup_hours=0, unit_hours=1.0)
    case.conn.commit()

    _, v1 = _execute_run(case, "ad-v1", "B1", "B2", end_date="2026-09-12")
    _adopt(case, "ad-v1", v1["candidates"][0]["candidate_ref"])

    case.batch("R1", quantity=4, due_date="2026-09-09", priority="critical")
    case.operation("R1", setup_hours=0, unit_hours=1.0)
    case.conn.commit()

    run_ref, _ = _execute_run(case, "ad-v2", "R1", end_date="2026-09-12")
    overview = _decision_overview(case, run_ref)
    by_role = {c["strategy_role"]: c["candidate_ref"] for c in overview["candidates"]}

    adopter = adoption_service(case.conn)
    from core.services.workbench.run.candidate_adoption_validation import (
        adoption_provenance_and_snapshots,
        validate_adoption,
    )

    for role in (
        RunCandidateStrategyRole.INSERT_ONLY.value,
        RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value,
        RunCandidateStrategyRole.GLOBAL_REOPTIMIZE.value,
    ):
        checked = adopter.preview(by_role[role])
        assert checked["validation"]["can_adopt"] is True, (role, checked)
        provenance, _ = adoption_provenance_and_snapshots(
            validate_adoption(case.conn, by_role[role], evaluated_at=adopter.clock())
        )
        efforts_by_op = {item["op_id"]: item for item in provenance["operation_effort"]["items"]}
        if role == RunCandidateStrategyRole.INSERT_ONLY.value:
            assert (efforts_by_op[case.op_id]["requirement_role"], efforts_by_op[op_b2]["requirement_role"]) == ("retained", "retained")
        else:
            if role == RunCandidateStrategyRole.GLOBAL_REOPTIMIZE.value:
                assert overview["selection_basis"]["strategy_cards"]["global_reoptimize"]["reused_from_role"] == (
                    RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value
                )
            assert (efforts_by_op[case.op_id]["requirement_role"], efforts_by_op[op_b2]["requirement_role"]) == ("retained", "new_schedule")

    # 正式采用 B 卡，核对落库 Schedule.retention_reason 与 ScheduleHistory.operation_effort_json 与 B 卡逐行一致
    b_ref = by_role[RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value]
    plan = _adopt(case, "ad-v2-b", b_ref)
    reasons = dict(
        case.conn.execute(
            "SELECT op_id, retention_reason FROM Schedule WHERE version=?",
            (plan["version"],),
        ).fetchall()
    )
    assert reasons[case.op_id] == "baseline_fill"
    assert reasons[op_b2] == "none"
    import json

    effort_raw = case.conn.execute(
        "SELECT operation_effort_json FROM ScheduleHistory WHERE version=?",
        (plan["version"],),
    ).fetchone()[0]
    persisted_efforts = {item["op_id"]: item for item in json.loads(effort_raw)["items"]}
    assert persisted_efforts[case.op_id]["requirement_role"] == "retained"
    assert persisted_efforts[op_b2]["requirement_role"] == "new_schedule"


def test_b_card_generated_under_inspection_still_adopts_after_inspection_cancelled(candidate_case):
    """R13 A2：M1 08:00-09:00 例检下 B 卡保留 B2 原槽、合法顺延 B1；取消例检后同一候选预检仍通过，持原票提交成功。"""
    case = candidate_case
    _add_machine_operator(case, "M2", "O2")
    case.conn.execute("UPDATE Batches SET quantity=4, due_date='2026-09-12', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0, unit_hours=0.25 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=4, due_date="2026-09-12", priority="normal")
    op_b2 = case.operation("B2", machine_id="M2", operator_id="O2", setup_hours=0, unit_hours=0.25)
    case.conn.commit()
    _, v1 = _execute_run(case, "insp-v1", "B1", "B2", end_date="2026-09-12")
    _adopt(case, "insp-v1", v1["candidates"][0]["candidate_ref"])
    _add_downtime(case, "M1", datetime(2026, 9, 9, 8, 0), datetime(2026, 9, 9, 9, 0))
    case.conn.commit()
    run_ref, _ = _execute_run(case, "insp-v2", end_date="2026-09-12")
    b_ref = next(c["candidate_ref"] for c in _decision_overview(case, run_ref)["candidates"]
                 if c["strategy_role"] == RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value)
    # 被迫释放的 B1 原槽 08:00 不晚于保留的 B2 原槽：取消例检后任何切点都闭合不出这份集合，按生成时切点认定。
    tasks_b = _task_by_op_id(case, b_ref)
    assert [(tasks_b[op]["start_time"].hour, tasks_b[op]["retention_reason"]) for op in (op_b2, case.op_id)] == [
        (8, "baseline_fill"), (9, "none")]
    adopter = adoption_service(case.conn)
    held = adopter.preview(b_ref)
    assert held["validation"]["can_adopt"] is True, held
    MachineDowntimeRepository(case.conn).cancel(case.conn.execute("SELECT id FROM MachineDowntimes").fetchone()[0])
    case.conn.commit()
    assert adopter.preview(b_ref)["validation"]["can_adopt"] is True
    outcome = adopter.adopt(b_ref, held["write_context"]["write_token"], "strategy-cards-adopt-insp", INTENT)
    assert outcome["result"] == "committed", outcome
    adopted = case.conn.execute(
        "SELECT op_id, retention_reason FROM Schedule WHERE version=?", (outcome["data"]["official_plan"]["version"],))
    assert dict(adopted.fetchall()) == {op_b2: "baseline_fill", case.op_id: "none"}


def _saved_process(case, run_ref):
    from core.services.workbench.run.decision_session import decision_read

    with decision_read(case.conn, run_ref, admitted_query=admit_decision_query()) as source:
        return source.saved_process


def test_b_card_partial_deferred_rush_not_counted_on_time(candidate_case):
    """回归①：特急 2 道工序第 2 道待料（只排 1/2）时 B 卡不误判按期复用 A，列入 unmet_rush_batch_ids。"""
    from core.infrastructure.transaction import TransactionManager
    from core.models.workbench_batch_material import normalize_material_changes
    from core.services.workbench.batch.facts import BatchFacts
    from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
    from core.services.workbench.batch.scope import BatchFactScope

    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=4, due_date='2026-09-11', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0, unit_hours=1.0 WHERE id=?", (case.op_id,))
    case.conn.commit()

    _, v1 = _execute_run(case, "def-v1", "B1", end_date="2026-09-12")
    _adopt(case, "def-v1", v1["candidates"][0]["candidate_ref"])

    # R1 有 2 道工序，第 2 道挂缺料，真实解码为 partial（仅排 1/2）
    case.batch("R1", quantity=2, due_date="2026-09-09", priority="critical")
    op_r1_1 = case.operation("R1", seq=1, setup_hours=0, unit_hours=1.0)
    op_r1_2 = case.operation("R1", seq=2, setup_hours=0, unit_hours=1.0)
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    op2_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1", (str(op_r1_2),)
    ).fetchone()[0]
    with TransactionManager(case.conn).transaction():
        r1_ref = case.ref("batch", "R1")
        scope = BatchFactScope(
            BatchFacts(case.conn, material_day=date.today().isoformat()),
            command=True, mode="single_instance", target_ref=r1_ref,
        )
        WorkbenchBatchMaterialService(case.conn).apply_normalized(
            scope, r1_ref,
            normalize_material_changes({
                "removed_keys": [],
                "rows": [{
                    "row_key": None, "material_ref": case.ref("material", "STEEL"),
                    "required_quantity": 2, "available_quantity": 0,
                    "operation_ref": op2_ref, "arrivals": [],
                }],
            }),
        )

    run_ref, run_result = _execute_run(case, "def-v2", "R1", end_date="2026-09-12", material_strategy="stage")
    assert run_result["state"] == "partial"
    overview = _decision_overview(case, run_ref)
    b_info = overview["selection_basis"]["strategy_cards"]["rush_minimal_shift"]
    assert b_info["unmet_rush_batch_ids"] == ["R1"]
    assert b_info["cut_status"] == "all_released_unmet"
    assert b_info["reused_from_role"] == RunCandidateStrategyRole.INSERT_ONLY.value

    by_role = {c["strategy_role"]: c for c in overview["candidates"]}
    tasks_b = _task_by_op_id(case, by_role[RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value]["candidate_ref"])
    assert op_r1_1 in tasks_b and op_r1_2 not in tasks_b

    # B 在未全达标排序中重新选中 A：复用事件记 0 次解码并指向 A 的真实来源事件
    saved_process = _saved_process(case, run_ref)
    events_by_id = {ev["event_id"]: ev for ev in saved_process["events"]}
    a_ev_id = by_role[RunCandidateStrategyRole.INSERT_ONLY.value]["search_evidence_ref"]["source_event_id"]
    b_ev_id = by_role[RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value]["search_evidence_ref"]["source_event_id"]
    assert events_by_id[b_ev_id]["event_type"] == "local_reuse"
    assert events_by_id[b_ev_id]["actual_decoder_calls"] == 0
    assert events_by_id[b_ev_id]["source_event_ref"] == a_ev_id


def test_b_card_cleared_due_date_rush_not_counted_on_time(candidate_case):
    """回归②：清除急单交期（due_date=None）一律进入 unknown/unmet，不计入按期也不误判复用 A。"""
    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=4, due_date='2026-09-11', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0, unit_hours=1.0 WHERE id=?", (case.op_id,))
    case.conn.commit()

    _, v1 = _execute_run(case, "nodue-v1", "B1", end_date="2026-09-12")
    _adopt(case, "nodue-v1", v1["candidates"][0]["candidate_ref"])

    # R1 无交期（due_date=None）
    case.batch("R1", quantity=2, due_date=None, priority="critical")
    case.operation("R1", setup_hours=0, unit_hours=1.0)
    case.conn.commit()

    run_ref, _ = _execute_run(case, "nodue-v2", "R1", end_date="2026-09-12")
    overview = _decision_overview(case, run_ref)
    b_info = overview["selection_basis"]["strategy_cards"]["rush_minimal_shift"]
    assert b_info["unmet_rush_batch_ids"] == ["R1"]
    assert b_info["unknown_rush_batch_ids"] == ["R1"]
    assert b_info["cut_status"] == "all_released_unmet"
    assert b_info["cut_status"] != "reused_insert_only"

    # 同时有明确紧交期急单 R2（可救）与必超期急单 R3（9h>8h）：R1 留 unknown，R3 仅在 unmet（与 unknown 严格分离）
    case.batch("R2", quantity=5, due_date="2026-09-09", priority="urgent")
    op_r2 = case.operation("R2", setup_hours=0, unit_hours=1.0)
    case.batch("R3", quantity=9, due_date="2026-09-09", priority="urgent")
    case.operation("R3", setup_hours=0, unit_hours=1.0)
    case.conn.commit()

    run_ref2, _ = _execute_run(case, "nodue-v3", "R1", "R2", "R3", end_date="2026-09-14")
    overview2 = _decision_overview(case, run_ref2)
    b_info2 = overview2["selection_basis"]["strategy_cards"]["rush_minimal_shift"]
    assert b_info2["unmet_rush_batch_ids"] == ["R1", "R3"]
    assert b_info2["unknown_rush_batch_ids"] == ["R1"]
    assert b_info2["cut_status"] == "all_released_unmet"
    assert b_info2["reused_from_role"] is None
    card_b2 = next(c for c in overview2["candidates"] if c["strategy_role"] == RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value)
    tasks_b2 = _task_by_op_id(case, card_b2["candidate_ref"])
    assert tasks_b2[op_r2]["end_time"] < datetime(2026, 9, 10, 0, 0, 0)


def test_b_card_four_level_ranking_and_relaxation_preserves_on_time_identities(candidate_case):
    """回归③：四级择优排序（含次日零点超期边界）与副机台松弛不牺牲已按期急单身份集合。"""
    from core.algorithm_contracts.types import ScheduleResult
    from core.models.batch import parse_stored_due_date, rush_stats

    # 1) 精确核对 RushStats：恰在交期次日 00:00 属超期（不进 on_time_ids），未排齐/无交期进 unknown_ids
    due_map = {
        "R_BOUNDARY": parse_stored_due_date("2026-09-09"),
        "R_NODUE": parse_stored_due_date(None),
        "R_UNSPEC": parse_stored_due_date("9999-12-31"),
        "R_ON": parse_stored_due_date("2026-09-09"),
    }
    expected_map = {"R_BOUNDARY": frozenset({1}), "R_NODUE": frozenset({2}), "R_UNSPEC": frozenset({3}), "R_ON": frozenset({4})}
    rows = [
        ScheduleResult(1, "OP1", "R_BOUNDARY", 1, "M1", "O1", datetime(2026, 9, 9, 22, 0), datetime(2026, 9, 10, 0, 0)),
        ScheduleResult(2, "OP2", "R_NODUE", 1, "M1", "O1", datetime(2026, 9, 9, 8, 0), datetime(2026, 9, 9, 9, 0)),
        ScheduleResult(3, "OP3", "R_UNSPEC", 1, "M1", "O1", datetime(2026, 9, 9, 9, 0), datetime(2026, 9, 9, 10, 0)),
        ScheduleResult(4, "OP4", "R_ON", 1, "M1", "O1", datetime(2026, 9, 9, 10, 0), datetime(2026, 9, 9, 12, 0)),
    ]
    st = rush_stats(
        rows, rush_batch_ids=frozenset(due_map),
        expected_ops_by_batch=expected_map, closed_out_ops_by_batch={}, due_by_batch=due_map,
    )
    assert st.on_time_ids == frozenset({"R_ON"})
    assert st.unknown_ids == frozenset({"R_NODUE", "R_UNSPEC"})
    assert st.unmet_ids == ("R_BOUNDARY", "R_NODUE", "R_UNSPEC")
    assert st.known_tardiness == timedelta()

    # 2) 真实解码四级排序：两急单只能保 1 张，全让相对保 1 令已知总拖期更小（12h < 14h），选全让
    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=2, due_date='2026-09-12', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0, unit_hours=1.0 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=2, due_date="2026-09-12", priority="normal")
    op_b2 = case.operation("B2", setup_hours=0, unit_hours=1.0)
    case.conn.commit()

    _, v1 = _execute_run(case, "rank-v1", "B1", "B2", end_date="2026-09-12")
    _adopt(case, "rank-v1", v1["candidates"][0]["candidate_ref"])

    case.batch("R1", quantity=5, due_date="2026-09-09", priority="critical")
    op_r1 = case.operation("R1", setup_hours=0, unit_hours=1.0)
    case.batch("R2", quantity=6, due_date="2026-09-09", priority="urgent")
    op_r2 = case.operation("R2", setup_hours=0, unit_hours=1.0)
    case.conn.commit()

    run_ref, _ = _execute_run(case, "rank-v2", "R1", "R2", end_date="2026-09-12")
    overview = _decision_overview(case, run_ref)
    b_info = overview["selection_basis"]["strategy_cards"]["rush_minimal_shift"]
    assert b_info["cut_status"] == "all_released_unmet"
    assert b_info["unmet_rush_batch_ids"] == ["R2"]
    card_b = next(c for c in overview["candidates"] if c["strategy_role"] == RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value)
    tasks_b = _task_by_op_id(case, card_b["candidate_ref"])
    assert tasks_b[case.op_id]["retention_reason"] == "none"
    assert tasks_b[op_b2]["retention_reason"] == "none"
    assert tasks_b[op_r1]["end_time"] < datetime(2026, 9, 10, 0, 0, 0)
    assert tasks_b[op_r2]["end_time"] == datetime(2026, 9, 10, 11, 0, 0)

    # 3) 真实解码副机台松弛验收：松弛若牺牲原已按期急单 R_KEEP 换来 R_SWAP（同为 2 张按期、总拖期更小且改善老批超期），必须拒绝
    _add_machine_operator(case, "M2", "O2")
    case.conn.execute("UPDATE Batches SET quantity=7, due_date='2026-09-09', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("DELETE FROM BatchOperations WHERE batch_id IN ('B2', 'R1', 'R2')")
    case.conn.execute("DELETE FROM Batches WHERE batch_id IN ('B2', 'R1', 'R2')")
    case.conn.commit()

    _, v2 = _execute_run(case, "relaxid-v1", "B1", end_date="2026-09-12", missing_resource_policy="auto_assign")
    _adopt(case, "relaxid-v1", v2["candidates"][0]["candidate_ref"])

    # sgs+slack 下（每日 8h，09-09~09-11 共 24h）：
    # 松弛前：M1 排 R_BLOCK(6h, due 09-09, 按期)→B1(7h, due 09-09, slack=1h 跨天超期)→R_SWAP(18h, due 09-11 超期)；
    #        M2 排 R_KEEP(18h, due 09-11 按期) => orig on_time={R_BLOCK, R_KEEP} (2张)，B1 被挤超期
    # 松弛放开 B1(slack=1h < R_KEEP 加权 slack)到 M2：B1 抢 M2(08-15 按期，老批超期 1→0) 令 M2 总需 25h>24h 挤掉 R_KEEP 超期，
    # 同时让出 M1 令 R_BLOCK+R_SWAP=24h<=24h 按期 => new on_time={R_BLOCK, R_SWAP} (同为 2 张且总拖期更小)，
    # 唯独破坏了 orig_stats.on_time_ids 子集不变量，松弛必须拒绝并保住 R_KEEP！
    case.batch("R_BLOCK", quantity=6, due_date="2026-09-09", priority="critical")
    op_rb = case.operation("R_BLOCK", machine_id="M1", operator_id="O1", setup_hours=0, unit_hours=1.0)
    case.batch("R_KEEP", quantity=18, due_date="2026-09-11", priority="urgent")
    op_rk = case.operation("R_KEEP", machine_id="M2", operator_id="O2", setup_hours=0, unit_hours=1.0)
    case.batch("R_SWAP", quantity=18, due_date="2026-09-11", priority="urgent")
    op_rs = case.operation("R_SWAP", machine_id="M1", operator_id="O1", setup_hours=0, unit_hours=1.0)
    case.config(dispatch_mode="sgs", dispatch_rule="slack")
    case.conn.commit()

    run_ref3, _ = _execute_run(
        case, "relaxid-v2", "R_BLOCK", "R_KEEP", "R_SWAP", end_date="2026-09-16",
        missing_resource_policy="auto_assign",
    )
    overview3 = _decision_overview(case, run_ref3)
    card_b3 = next(c for c in overview3["candidates"] if c["strategy_role"] == RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value)
    b_info3 = overview3["selection_basis"]["strategy_cards"]["rush_minimal_shift"]
    tasks_b3 = _task_by_op_id(case, card_b3["candidate_ref"])
    assert tasks_b3[op_rb]["end_time"] < datetime(2026, 9, 10, 0, 0, 0)
    assert tasks_b3[op_rk]["end_time"] < datetime(2026, 9, 12, 0, 0, 0)
    assert tasks_b3[op_rs]["end_time"] >= datetime(2026, 9, 12, 0, 0, 0)
    assert tasks_b3[case.op_id]["machine_id"] == "M1"
    assert b_info3["machine_change_count"] == 0
    assert b_info3["unmet_rush_batch_ids"] == ["R_SWAP"]


def test_strategy_cards_real_decoder_count_matches_process_and_budget_and_reuse_refs(candidate_case, monkeypatch):
    """回归④：旁观真实解码器调用次数与过程页事件数、预算记录、导出表及 reused 来源事件完全一致。"""
    from core.algorithms.greedy.scheduler import GreedyScheduler
    from core.services.workbench.run.decision_process import (
        normalize_process_filters,
        process_export_records,
        read_process_details,
    )
    from core.services.workbench.run.decision_process_export import process_export_tables
    from core.services.workbench.run.decision_session import decision_read

    case = candidate_case
    # 3 老批 + 2 急单争用唯一设备 M1/O1
    case.conn.execute("UPDATE Batches SET quantity=2, due_date='2026-09-12', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0, unit_hours=1.0 WHERE id=?", (case.op_id,))
    for bid in ("B2", "B3"):
        case.batch(bid, quantity=2, due_date="2026-09-12", priority="normal")
        case.operation(bid, setup_hours=0, unit_hours=1.0)
    case.conn.commit()

    _, v1 = _execute_run(case, "cnt-v1", "B1", "B2", "B3", end_date="2026-09-14")
    _adopt(case, "cnt-v1", v1["candidates"][0]["candidate_ref"])

    case.batch("R1", quantity=3, due_date="2026-09-09", priority="critical")
    case.operation("R1", setup_hours=0, unit_hours=1.0)
    case.batch("R2", quantity=3, due_date="2026-09-09", priority="urgent")
    case.operation("R2", setup_hours=0, unit_hours=1.0)
    case.conn.commit()

    orig_schedule_prepared = GreedyScheduler.schedule_prepared
    spy_calls = []

    def _spy(self, *args, **kwargs):
        spy_calls.append(1)
        return orig_schedule_prepared(self, *args, **kwargs)

    monkeypatch.setattr(GreedyScheduler, "schedule_prepared", _spy)
    run_ref, _ = _execute_run(case, "cnt-v2", "R1", "R2", end_date="2026-09-14")

    saved_process = _saved_process(case, run_ref)
    real_count = len(spy_calls)
    assert real_count >= 4
    assert saved_process["counts"]["actual_decoder_calls"] == real_count
    assert saved_process["budget"]["actual_decoder_count"] == real_count
    assert sum(1 for ev in saved_process["events"] if ev.get("actual_decoder_calls") == 1) == real_count

    # 过程页读取与导出均能无错消费同一真实过程账
    overview = _decision_overview(case, run_ref)
    filters = normalize_process_filters()
    proc_view, _ = read_process_details(
        case.conn, run_ref, bind_snapshot=lambda scope, state: state,
        filters=filters, admitted_query=admit_decision_query(),
    )
    assert proc_view["counts"]["actual_decoder_calls"] == real_count
    assert proc_view["budget"]["actual_decoder_count"] == real_count

    with decision_read(case.conn, run_ref, admitted_query=admit_decision_query()) as source:
        from core.services.workbench.run.decision_process import resolve_process_filters

        resolved = resolve_process_filters(source, filters)
        export_data = {
            **overview,
            "export_process": process_export_records(source, resolved, include_all_objectives=True),
        }
        tables = process_export_tables(export_data, {"snapshot_ref": "snap", "as_of": "2026-09-09T07:30:00"})
        headers, rows = tables["共同计算"]
        row_map = dict(zip(headers, rows[0]))
        assert row_map["共同实际排程调用数"] == real_count

    # 核对 C 沿用 B 时：复用事件记 0 次解码并指向 B 的真实来源事件 ID
    by_role = {c["strategy_role"]: c for c in overview["candidates"]}
    events_by_id = {ev["event_id"]: ev for ev in saved_process["events"]}
    c_info = overview["selection_basis"]["strategy_cards"]["global_reoptimize"]
    if c_info["reused_from_role"] == RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value:
        b_ev_id = by_role[RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value]["search_evidence_ref"]["source_event_id"]
        c_ev_id = by_role[RunCandidateStrategyRole.GLOBAL_REOPTIMIZE.value]["search_evidence_ref"]["source_event_id"]
        assert c_ev_id != b_ev_id
        assert events_by_id[c_ev_id]["event_type"] == "local_reuse"
        assert events_by_id[c_ev_id]["actual_decoder_calls"] == 0
        assert events_by_id[c_ev_id]["source_event_ref"] == b_ev_id
        assert by_role[RunCandidateStrategyRole.GLOBAL_REOPTIMIZE.value]["origin"]["source_event_ref"] == b_ev_id

    # 无急单直接复用路径：B 直接复用 A，记 0 次额外解码并准确指向 A 的来源事件
    spy_calls.clear()
    case.batch("N1", quantity=2, due_date="2026-09-14", priority="normal")
    case.operation("N1", setup_hours=0, unit_hours=1.0)
    case.conn.commit()
    run_ref_reuse, _ = _execute_run(case, "cnt-v3", "N1", end_date="2026-09-14")
    proc_reuse = _saved_process(case, run_ref_reuse)
    ov_reuse = _decision_overview(case, run_ref_reuse)
    by_role_r = {c["strategy_role"]: c for c in ov_reuse["candidates"]}
    ev_r = {ev["event_id"]: ev for ev in proc_reuse["events"]}
    a_ev_r = by_role_r[RunCandidateStrategyRole.INSERT_ONLY.value]["search_evidence_ref"]["source_event_id"]
    b_ev_r = by_role_r[RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value]["search_evidence_ref"]["source_event_id"]
    assert proc_reuse["counts"]["actual_decoder_calls"] == len(spy_calls)
    assert proc_reuse["budget"]["actual_decoder_count"] == len(spy_calls)
    assert ev_r[b_ev_r]["event_type"] == "local_reuse"
    assert ev_r[b_ev_r]["actual_decoder_calls"] == 0
    assert ev_r[b_ev_r]["source_event_ref"] == a_ev_r
    assert by_role_r[RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value]["origin"]["source_event_ref"] == a_ev_r


def test_cutpoint_index_500_ops_bounded_and_budget_cutoff_before_decode(candidate_case, monkeypatch):
    """回归⑤：500 道工序（125 批 × 4 道）切点索引 O(N) 读取与 <=16 样点，及每次开新解码前预算截止生效。"""
    import time
    from collections.abc import Mapping as AbcMapping
    from datetime import timedelta

    from core.algorithm_contracts.resource_pool import DISABLED_RESOURCE_POOL
    from core.algorithm_contracts.types import OpForScheduleAlgo
    from core.algorithms.greedy.scheduler import GreedyScheduler
    from core.services.scheduler.run import schedule_strategy_card_decode as decode_mod
    from core.services.scheduler.run.baseline_retention_seeds import (
        build_baseline_fill_index,
        closed_fill_set,
    )
    from core.services.scheduler.run.fixed_topology import build_retention_topology
    from core.services.scheduler.run.optimizer.search_budget import SearchBudgetExhausted
    from core.services.scheduler.run.schedule_strategy_card_decode import (
        CardBuildBundle,
        competing_cutpoint_specs,
        resolve_cutpoint_retained,
    )
    from core.services.scheduler.run.schedule_strategy_cards import run_strategy_cards

    class _CountingMapping(AbcMapping):
        def __init__(self, data):
            self._data = data
            self.reads = 0

        def __getitem__(self, key):
            self.reads += 1
            return self._data[key]

        def __iter__(self):
            return iter(self._data)

        def __len__(self):
            return len(self._data)

    # 1) 125 批 × 4 道 = 500 道工序切点索引与有界样点实测；每批是一条受理的普通工序链
    base_dt = datetime(2026, 9, 9, 8, 0, 0)
    raw_plan_rows = {}
    dispositions = []
    oid = 1
    for b_idx in range(125):
        bid = f"OLD_{b_idx:03d}"
        for seq in range(1, 5):
            st = base_dt + timedelta(minutes=15 * oid)
            et = st + timedelta(minutes=15)
            raw_plan_rows[oid] = {
                "op_id": oid, "batch_id": bid, "machine_id": "M1", "operator_id": "O1",
                "start_us": datetime_to_us(st), "end_us": datetime_to_us(et),
            }
            dispositions.append({
                "op_id": oid, "operation_ref": f"ref-{oid}", "batch_id": bid, "sequence": seq,
                "predecessor_refs": [f"ref-{oid - 1}"] if seq > 1 else [],
            })
            oid += 1
    rush_op = OpForScheduleAlgo(
        id=9999, op_code="RUSH1", batch_id="RUSH", piece_id=None, seq=1,
        op_type_id="T1", op_type_name="车削", source="internal",
        machine_id="M1", operator_id="O1", supplier_id=None, setup_hours=0.0, unit_hours=1.0,
        ext_days=None, ext_group_id=None, ext_merge_mode=None, ext_group_total_days=None,
    )

    counting_rows = _CountingMapping(raw_plan_rows)
    retainable = frozenset(raw_plan_rows)
    t0 = time.perf_counter()
    fill_index = build_baseline_fill_index(
        retainable, plan_rows=counting_rows, topology=build_retention_topology(dispositions, groups={}),
    )

    specs = competing_cutpoint_specs(
        algo_ops=[rush_op],
        resource_pool=DISABLED_RESOURCE_POOL,
        fill_index=fill_index,
        retained_op_ids=retainable,
        rush_batch_ids=frozenset({"RUSH"}),
    )
    cutpoints = [
        resolve_cutpoint_retained(kind, cutoff, fill_index=fill_index, retained_op_ids=retainable)
        for kind, cutoff in specs
    ]
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert counting_rows.reads == 500
    assert 2 <= len(specs) <= 16
    assert cutpoints[0] == retainable
    assert cutpoints[-1] == frozenset()
    assert elapsed_ms < 500.0

    # 1b) 释放沿真实后继传播并支持执行硬锚截断：第 2 道释放带走同批第 3、4 道；第 3 道为硬锚（不在可让集合中）时
    #     仅释放第 2 道并保留第 4 道；全部原开工不早于切点时整体让出。
    assert closed_fill_set(
        fill_index, retained_op_ids=retainable, release_roots=frozenset({2}), stop_op_ids=frozenset(),
    ) == retainable - {2, 3, 4}
    retainable_with_anchor = retainable - {3}
    assert closed_fill_set(
        fill_index, retained_op_ids=retainable_with_anchor, release_roots=frozenset({2}), stop_op_ids=frozenset({3}),
    ) == retainable_with_anchor - {2}
    assert closed_fill_set(
        fill_index,
        retained_op_ids=retainable,
        release_roots={oid for oid in retainable if fill_index.start_by_op_id[oid] >= base_dt},
        stop_op_ids=frozenset(),
    ) == frozenset()

    # 2) 真实解码器预算截止：A 不可用 + 首个切点复核失败后超预算，立即停止，不再开启后续切点与闭包计算
    from core.services.workbench.facts.production_capture import ProductionFactsCapture
    from core.services.workbench.run.compute import (
        derive_card_business_input,
        derive_relaxed_card,
        prepare_baseline_fill_seeds,
    )
    from core.services.workbench.run.input import prepare_business_input, prepare_solver_input, select_scope
    from core.services.workbench.run.input_runtime import prepare_solver_resources
    from core.services.workbench.run.preflight_facts import PreflightFacts

    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=2, due_date='2026-09-12', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0, unit_hours=1.0 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=2, due_date="2026-09-12", priority="normal")
    case.operation("B2", setup_hours=0, unit_hours=1.0)
    case.conn.commit()
    _, v1 = _execute_run(case, "bud-v1", "B1", "B2", end_date="2026-09-12")
    _adopt(case, "bud-v1", v1["candidates"][0]["candidate_ref"])

    case.batch("R1", quantity=4, due_date="2026-09-09", priority="critical")
    case.operation("R1", setup_hours=0, unit_hours=1.0)
    case.conn.commit()

    prepared_pf = PreflightService(case.conn).evaluate_input(
        case.settings("R1", end_date="2026-09-12"), material_day=date.today().isoformat(), evaluated_at=RUN_NOW
    )
    admitted = admit_preflight_input_token(issue_preflight_input_token(prepared_pf)[0]).run_input
    decode_calls = []
    orig_decode = GreedyScheduler.schedule_prepared

    def _counting_decode(self, *args, **kwargs):
        decode_calls.append(1)
        return orig_decode(self, *args, **kwargs)

    monkeypatch.setattr(GreedyScheduler, "schedule_prepared", _counting_decode)

    with PreflightFacts.open(case.conn, capture=ProductionFactsCapture(case.conn)) as facts:
        projections = facts.project_execution(set(facts.operation_refs.values()))
        facts.bind_execution_projections(projections)
        business = prepare_business_input(
            admitted, projections, facts=facts,
            selection=select_scope(facts, admitted.settings["batch_refs"]),
            evaluated_at=RUN_NOW,
        )
        chassis = facts.active_chassis_scope(business.baseline_version)
        plan_rows = chassis.plan_rows
        releasable = frozenset(op.id for op in business.seeds.to_schedule if op.id in plan_rows)
        solver_in = prepare_solver_input(business)
        now = [0.0]
        base_res = prepare_solver_resources(business, solver_in)
        from dataclasses import replace as dc_replace

        hard_res = dc_replace(base_res, clock=lambda: now[0])
        hard_bundle = CardBuildBundle(business=business, solver_input=solver_in, resources=hard_res)
        bud_fill_index = build_baseline_fill_index(releasable, plan_rows=plan_rows, topology=business.topology)
        all_bf_seeds = {
            seed["op_id"]: seed
            for seed in prepare_baseline_fill_seeds(
                business, releasable, plan_rows=plan_rows, intervals_by_op_id=bud_fill_index.interval_by_op_id
            )
        }

        def _derive(bf_ids):
            cb = derive_card_business_input(business, baseline_fill_seeds=[all_bf_seeds[oid] for oid in bf_ids])
            si = prepare_solver_input(cb, base_solver_input=solver_in)
            sr = dc_replace(prepare_solver_resources(cb, si), clock=lambda: now[0])
            return CardBuildBundle(business=cb, solver_input=si, resources=sr)

        # (a) 连续复核失败后时钟越过 deadline：只执行 1 次真实解码即停，且后续切点不触发闭包计算或归档加载
        closure_calls = []
        orig_closed_fill = decode_mod.closed_fill_set

        def _counting_closed_fill(*args, **kwargs):
            closure_calls.append(1)
            return orig_closed_fill(*args, **kwargs)

        monkeypatch.setattr(decode_mod, "closed_fill_set", _counting_closed_fill)
        archive_loads = []

        def _forbid_archive_load():
            archive_loads.append(1)
            return {}

        def _fail_and_expire(_cb, _cal, _res, _fd):
            now[0] = float(solver_in.config.time_budget_seconds) + 1.0
            return None, "模拟发布复核失败"

        with pytest.raises(SearchBudgetExhausted):
            run_strategy_cards(
                hard_floor_bundle=hard_bundle, derive_card=_derive, derive_relaxed_card=derive_relaxed_card,
                validate_card=_fail_and_expire, plan_rows=plan_rows,
                load_baseline_batch_finishes=_forbid_archive_load,
                active_chassis_batches=chassis.batch_ids, fill_index=bud_fill_index,
                infeasible_conflicts=[{"batch_ref": case.ref("batch", "B1")}],
                a_retained_op_ids=releasable, b_retained_op_ids=releasable,
            )
        assert len(decode_calls) == 1
        assert len(closure_calls) == 0
        assert len(archive_loads) == 0

        # (b) 无急单且 A 不可用、开解前已超预算：0 次解码即停
        decode_calls.clear()
        no_rush_batches = {bid: b for bid, b in solver_in.batches.items() if bid != "R1"}
        no_rush_in = dc_replace(
            solver_in, batches=no_rush_batches,
            algo_ops=[op for op in solver_in.algo_ops if op.batch_id != "R1"],
            to_schedule=[op for op in solver_in.to_schedule if op.batch_id != "R1"],
        )
        now[0] = 0.0

        def _already_expired_clock():
            # 第 1 次读取 started_at=0.0，之后立即超过 deadline
            val = now[0]
            now[0] = float(solver_in.config.time_budget_seconds) + 1.0
            return val

        expired_bundle = CardBuildBundle(
            business=business, solver_input=no_rush_in,
            resources=dc_replace(base_res, clock=_already_expired_clock),
        )
        with pytest.raises(SearchBudgetExhausted):
            run_strategy_cards(
                hard_floor_bundle=expired_bundle, derive_card=_derive, derive_relaxed_card=derive_relaxed_card,
                validate_card=_fail_and_expire, plan_rows=plan_rows,
                load_baseline_batch_finishes=_forbid_archive_load,
                active_chassis_batches=chassis.batch_ids, fill_index=bud_fill_index,
                infeasible_conflicts=[{"batch_ref": case.ref("batch", "B1")}],
                a_retained_op_ids=releasable, b_retained_op_ids=releasable,
            )
        assert len(decode_calls) == 0
        assert len(archive_loads) == 0


def test_b_card_exact_timedelta_tie_breaks_by_old_disruption_without_float_drift(candidate_case):
    """R20-A1 回归：精确 timedelta 聚合消除 41.199999999999996 vs 41.2 浮点尾差，策略 B 按 old_disruption 保留原计划。"""
    from core.algorithm_contracts.types import ScheduleResult
    from core.models.batch import parse_stored_due_date, rush_stats

    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=1, due_date='2026-09-07', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0, unit_hours=0.4 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=1, due_date="2026-09-08", priority="normal")
    op_b2 = case.operation("B2", setup_hours=0, unit_hours=0.4)
    case.conn.commit()

    _, v1 = _execute_run(case, "exact-td-v1", "B1", "B2", end_date="2026-09-12")
    _adopt(case, "exact-td-v1", v1["candidates"][0]["candidate_ref"])

    t0 = datetime(2026, 9, 9, 8, 0)
    t1 = datetime(2026, 9, 9, 8, 24)
    t2 = datetime(2026, 9, 9, 8, 48)
    due_map = {"B1": parse_stored_due_date("2026-09-07"), "B2": parse_stored_due_date("2026-09-08")}
    expected_map = {"B1": frozenset({case.op_id}), "B2": frozenset({op_b2})}
    keep_rows = [
        ScheduleResult(case.op_id, "OP1", "B1", 1, "M1", "O1", t0, t1),
        ScheduleResult(op_b2, "OP2", "B2", 1, "M1", "O1", t1, t2),
    ]
    swap_rows = [
        ScheduleResult(op_b2, "OP2", "B2", 1, "M1", "O1", t0, t1),
        ScheduleResult(case.op_id, "OP1", "B1", 1, "M1", "O1", t1, t2),
    ]
    keep_stats = rush_stats(
        keep_rows, rush_batch_ids=frozenset({"B1", "B2"}),
        expected_ops_by_batch=expected_map, closed_out_ops_by_batch={}, due_by_batch=due_map,
    )
    swap_stats = rush_stats(
        swap_rows, rush_batch_ids=frozenset({"B1", "B2"}),
        expected_ops_by_batch=expected_map, closed_out_ops_by_batch={}, due_by_batch=due_map,
    )
    assert keep_stats.known_tardiness == timedelta(hours=41, minutes=12)
    assert swap_stats.known_tardiness == timedelta(hours=41, minutes=12)

    case.conn.execute("UPDATE Batches SET priority='urgent' WHERE batch_id='B1'")
    case.conn.execute("UPDATE Batches SET priority='critical' WHERE batch_id='B2'")
    case.conn.commit()

    run_ref, _ = _execute_run(case, "exact-td-v2", end_date="2026-09-12")
    overview = _decision_overview(case, run_ref)
    b_info = overview["selection_basis"]["strategy_cards"]["rush_minimal_shift"]
    assert b_info["reused_from_role"] == RunCandidateStrategyRole.INSERT_ONLY.value
    assert b_info["cut_status"] == "all_released_unmet"
    card_b = next(
        c for c in overview["candidates"]
        if c["strategy_role"] == RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value
    )
    tasks_b = _task_by_op_id(case, card_b["candidate_ref"])
    assert (tasks_b[case.op_id]["start_time"], tasks_b[case.op_id]["end_time"]) == (t0, t1)
    assert (tasks_b[op_b2]["start_time"], tasks_b[op_b2]["end_time"]) == (t1, t2)
    assert tasks_b[case.op_id]["retention_reason"] == "baseline_fill"
    assert tasks_b[op_b2]["retention_reason"] == "baseline_fill"
    assert any(
        ev["event_type"] == "archive_observation"
        and ev.get("strategy_role") == RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value
        for ev in _saved_process(case, run_ref)["events"]
    )


def test_b_card_secondary_machine_relaxation_preserves_scheduled_operation_coverage(candidate_case):
    """R21-A1 回归：副机松弛把 B1 改派到 M2 挤落占满 M2 两天的 Q（3/3→2/3、已知超期 1→0）时拒绝替换并保住完整可采用 B 卡。"""
    case = candidate_case
    _add_machine_operator(case, "M2", "O2")
    # 两天排窗（09-09~09-10，每机共 16h）：B1(6h, due 09-09, 原 M1/O1) 与 Q(16h, due 09-10, 占满 M2/O2 两天)
    case.conn.execute("UPDATE Batches SET quantity=6, due_date='2026-09-09', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0, unit_hours=1.0 WHERE id=?", (case.op_id,))
    case.batch("Q", quantity=16, due_date="2026-09-10", priority="normal")
    op_q = case.operation("Q", machine_id="M2", operator_id="O2", setup_hours=0, unit_hours=1.0)
    case.conn.commit()

    _, v1 = _execute_run(
        case, "cov-v1", "B1", "Q", end_date="2026-09-10", missing_resource_policy="auto_assign"
    )
    _adopt(case, "cov-v1", v1["candidates"][0]["candidate_ref"])

    # 插入新急单 RUSH(6h, due 09-09, M1/O1)：card_b 初选让出后 RUSH 按期、B1 在 M1 超期、Q 仍在 M2 排满两天（3/3 完整）
    # 副机松弛若放开 B1 抢占 M2，会把 Q 挤出两天排窗落排（2/3）且老批已知超期 1→0，覆盖守卫必须拒绝该残缺松弛解
    case.batch("RUSH", quantity=6, due_date="2026-09-09", priority="critical")
    op_rush = case.operation("RUSH", machine_id="M1", operator_id="O1", setup_hours=0, unit_hours=1.0)
    case.conn.commit()

    run_ref, _ = _execute_run(
        case, "cov-v2", "RUSH", end_date="2026-09-10", missing_resource_policy="auto_assign"
    )
    overview = _decision_overview(case, run_ref)
    card_b = next(
        c for c in overview["candidates"]
        if c["strategy_role"] == RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value
    )
    b_info = overview["selection_basis"]["strategy_cards"]["rush_minimal_shift"]
    tasks_b = _task_by_op_id(case, card_b["candidate_ref"])

    # 确认真实触发了残缺松弛解码（仅排 2/3、挤落 Q），并非跳过松弛
    saved_process = _saved_process(case, run_ref)
    scopes = saved_process["scopes"]
    relaxed_partial_events = [
        ev for ev in saved_process["events"]
        if ev["event_type"] == "archive_observation"
        and ev.get("strategy_role") == RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value
        and ev.get("verified") is True
        and scopes[ev["scope_ref"]]["is_complete"] is False
        and set(scopes[ev["scope_ref"]]["complete_batch_refs"]) == {case.ref("batch", "B1"), case.ref("batch", "RUSH")}
    ]
    assert relaxed_partial_events

    assert set(tasks_b) == {case.op_id, op_q, op_rush}
    assert tasks_b[op_q]["machine_id"] == "M2"
    assert tasks_b[op_q]["operator_id"] == "O2"
    assert tasks_b[case.op_id]["machine_id"] == "M1"
    assert tasks_b[op_rush]["end_time"] < datetime(2026, 9, 10, 0, 0, 0)
    assert b_info["cut_status"] == "latest_feasible"
    assert b_info["machine_change_count"] == 0
    assert b_info["unmet_rush_batch_ids"] == []
    _adopt(case, "cov-v2-b", card_b["candidate_ref"])


def test_p1_closed_fill_set_truncates_merged_external_anchor_group_and_expands_free_group():
    """P1 闭包契约：已锚定合并外协整组（全部成员均在硬锚中、不在可让底盘中）截断暂停释放且保住下游原槽；
    自由合并外协组整组展开一次并带走全组后道。"""
    from core.services.scheduler.run.baseline_retention_seeds import (
        build_baseline_fill_index,
        closed_fill_set,
    )
    from core.services.scheduler.run.fixed_topology import build_retention_topology

    base_dt = datetime(2026, 9, 9, 8, 0, 0)
    # 链 1: 1(暂停起点) -> 2(普通可让) -> 3(合并外协组 G1, 硬锚) -> 5(可让后道); 同组 4(G1 硬锚) -> 6(可让后道)
    # 链 2: 7(暂停起点) -> 8(合并外协组 G2, 自由可让) -> 10(可让后道); 同组 9(G2 自由可让) -> 11(可让后道)
    dispositions = [
        {"op_id": 1, "operation_ref": "r1", "batch_id": "B1", "sequence": 1, "predecessor_refs": []},
        {"op_id": 2, "operation_ref": "r2", "batch_id": "B1", "sequence": 2, "predecessor_refs": ["r1"]},
        {"op_id": 3, "operation_ref": "r3", "batch_id": "B1", "sequence": 3, "predecessor_refs": ["r2"]},
        {"op_id": 4, "operation_ref": "r4", "batch_id": "B1", "sequence": 4, "predecessor_refs": []},
        {"op_id": 5, "operation_ref": "r5", "batch_id": "B1", "sequence": 5, "predecessor_refs": ["r3"]},
        {"op_id": 6, "operation_ref": "r6", "batch_id": "B1", "sequence": 6, "predecessor_refs": ["r4"]},
        {"op_id": 7, "operation_ref": "r7", "batch_id": "B2", "sequence": 1, "predecessor_refs": []},
        {"op_id": 8, "operation_ref": "r8", "batch_id": "B2", "sequence": 2, "predecessor_refs": ["r7"]},
        {"op_id": 9, "operation_ref": "r9", "batch_id": "B2", "sequence": 3, "predecessor_refs": []},
        {"op_id": 10, "operation_ref": "r10", "batch_id": "B2", "sequence": 4, "predecessor_refs": ["r8"]},
        {"op_id": 11, "operation_ref": "r11", "batch_id": "B2", "sequence": 5, "predecessor_refs": ["r9"]},
    ]
    groups = {3: ("B1", "G1", None), 4: ("B1", "G1", None), 8: ("B2", "G2", None), 9: ("B2", "G2", None)}
    topology = build_retention_topology(dispositions, groups=groups)
    # 真实约束下暂停根(1,7)与已锚定外协整组(3,4)均不在可让底盘集合 retainable 中。
    retainable = frozenset({2, 5, 6, 8, 9, 10, 11})
    plan_rows = {
        oid: {
            "op_id": oid, "batch_id": "B1" if oid <= 6 else "B2",
            "machine_id": "M1", "operator_id": "O1",
            "start_us": datetime_to_us(base_dt + timedelta(hours=oid)),
            "end_us": datetime_to_us(base_dt + timedelta(hours=oid + 1)),
        }
        for oid in retainable
    }
    fill_index = build_baseline_fill_index(retainable, plan_rows=plan_rows, topology=topology)

    # 链 1 中 G1({3,4}) 整组为执行硬锚 → 截断 3->5、4->6，仅释放 2，保住 5、6；
    # 链 2 中 G2({8,9}) 无硬锚 → 经 8 整组展开一次带走 8,9,10,11。
    a_retained = closed_fill_set(
        fill_index, retained_op_ids=retainable, release_roots=frozenset({1, 7}), stop_op_ids=frozenset({3, 4}),
    )
    assert a_retained == frozenset({5, 6})


def test_p1_card_a_releases_paused_downstream_while_keeping_unrelated_and_anchored_slots(candidate_case):
    """P1 端到端回归：A 卡遇到暂停让机工序时释放同批无硬锚后道，使 A 卡可用且其余批次原槽保持不动；
    同批后道前若存在已完工执行硬锚，硬锚之后的保留槽不被误释放。"""
    from core.services.workbench.execution.production_report import WorkbenchProductionReportService
    from core.services.workbench.execution.progress import WorkbenchExecutionProgressService

    case = candidate_case
    _add_machine_operator(case, "M2", "O2")
    _add_machine_operator(case, "M3", "O3")
    # B1: op1(M1, 2h) -> op2(M2, 1h) -> op3(M3, 1h)；B2: op_b2(M2, 1h) 独立批次
    case.conn.execute("UPDATE Batches SET quantity=2, due_date='2026-09-12', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0, unit_hours=1.0 WHERE id=?", (case.op_id,))
    op2 = case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_hours=0, unit_hours=0.5)
    op3 = case.operation("B1", seq=3, machine_id="M3", operator_id="O3", setup_hours=0, unit_hours=0.5)
    case.batch("B2", quantity=1, due_date="2026-09-12", priority="normal")
    op_b2 = case.operation("B2", machine_id="M2", operator_id="O2", setup_hours=0, unit_hours=1.0)
    case.conn.commit()

    _, v1 = _execute_run(case, "p1-pause-v1", "B1", "B2", end_date="2026-09-12")
    _adopt(case, "p1-pause-v1", v1["candidates"][0]["candidate_ref"])
    v1_tasks = _task_by_op_id(case, v1["candidates"][0]["candidate_ref"])

    # 在 10:30 对 B1 op1 报工 1 件（08:00-09:00）并登记暂停让机（op1 余量释放时刻 >= 10:30，晚于 op2 原开工 10:00）
    pause_clock = lambda: datetime(2026, 9, 9, 10, 30)  # noqa: E731
    case.writer = WorkbenchProductionReportService(case.conn, clock=pause_clock, actor_provider=lambda: "local-os-user")
    assert case.command("create", case.task(1, case.op_id), case.values(
        1, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T09:00:00", effective_processing_hours=1.0,
        actual_machine_ref=case.ref("machine", "M1"), actual_operator_ref=case.ref("operator", "O1"),
    ))["result"] == "committed"
    op1_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(case.op_id),)
    ).fetchone()[0]
    assert WorkbenchExecutionProgressService(case.conn, clock=pause_clock).register_pause(
        op1_ref, {"reason": "待检让机", "declared_operator": "班长"}, request_key="p1-pause-op1-0001",
    )["result"] == "committed"

    run_ref, _ = _execute_run(case, "p1-pause-v2", evaluated_at=datetime(2026, 9, 9, 10, 30), end_date="2026-09-12")
    overview = _decision_overview(case, run_ref)
    a_info = overview["selection_basis"]["strategy_cards"]["insert_only"]
    assert a_info["available"] is True, a_info
    card_a = next(
        c for c in overview["candidates"]
        if c["strategy_role"] == RunCandidateStrategyRole.INSERT_ONLY.value
    )
    tasks_a = _task_by_op_id(case, card_a["candidate_ref"])
    assert set(tasks_a) == {case.op_id, op2, op3, op_b2}
    # B1 暂停余量与同批后道 op2/op3 随释放顺排，先后顺序严格成立；无关联批次 B2 原槽保持不动
    assert tasks_a[case.op_id]["start_time"] >= datetime(2026, 9, 9, 10, 30)
    assert tasks_a[op2]["start_time"] >= tasks_a[case.op_id]["end_time"]
    assert tasks_a[op3]["start_time"] >= tasks_a[op2]["end_time"]
    assert tasks_a[op_b2]["start_time"] == v1_tasks[op_b2]["start_time"]
    assert tasks_a[op_b2]["end_time"] == v1_tasks[op_b2]["end_time"]
    _adopt(case, "p1-pause-v2-adopt", card_a["candidate_ref"])


def test_p1_card_a_truncates_pause_release_at_completed_execution_anchor(candidate_case):
    """P1 端到端回归：op1 暂停且 op2 已完工（执行硬锚）时，A 卡不释放硬锚之后的 op3 原槽（插单急单无法抢走 op3 原槽）。"""
    from core.services.workbench.execution.production_report import WorkbenchProductionReportService
    from core.services.workbench.execution.progress import WorkbenchExecutionProgressService

    case = candidate_case
    _add_machine_operator(case, "M2", "O2")
    _add_machine_operator(case, "M3", "O3")
    # B1: op1(M1, 2件×0.25h=0.5h) -> op2(M2, 0.5h) -> op3(M3, 0.5h)
    case.conn.execute("UPDATE Batches SET quantity=2, due_date='2026-09-12', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0, unit_hours=0.25 WHERE id=?", (case.op_id,))
    op2 = case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_hours=0, unit_hours=0.25)
    op3 = case.operation("B1", seq=3, machine_id="M3", operator_id="O3", setup_hours=0, unit_hours=0.25)
    case.conn.commit()

    _, v1 = _execute_run(case, "p1-anchor-v1", "B1", end_date="2026-09-12")
    _adopt(case, "p1-anchor-v1", v1["candidates"][0]["candidate_ref"])
    v1_tasks = _task_by_op_id(case, v1["candidates"][0]["candidate_ref"])
    assert v1_tasks[op3]["start_time"] == datetime(2026, 9, 9, 9, 0)
    assert v1_tasks[op3]["end_time"] == datetime(2026, 9, 9, 9, 30)

    # op1 08:00-08:15 报工 1 件并于 08:15 暂停（余量 0.25h 可在 08:15-08:30 排完），op2 在 08:30-09:00 已完工（硬锚）
    pause_clock = lambda: datetime(2026, 9, 9, 8, 15)  # noqa: E731
    report_clock = lambda: datetime(2026, 9, 9, 9, 0)  # noqa: E731
    case.writer = WorkbenchProductionReportService(case.conn, clock=pause_clock, actor_provider=lambda: "local-os-user")
    assert case.command("create", case.task(1, case.op_id), case.values(
        1, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T08:15:00", effective_processing_hours=0.25,
        actual_machine_ref=case.ref("machine", "M1"), actual_operator_ref=case.ref("operator", "O1"),
    ))["result"] == "committed"
    op1_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(case.op_id),)
    ).fetchone()[0]
    assert WorkbenchExecutionProgressService(case.conn, clock=pause_clock).register_pause(
        op1_ref, {"reason": "换刀暂停", "declared_operator": "班长"}, request_key="p1-anchor-pause-op1",
    )["result"] == "committed"
    case.writer = WorkbenchProductionReportService(case.conn, clock=report_clock, actor_provider=lambda: "local-os-user")
    assert case.command("create", case.task(1, op2), case.values(
        2, actual_start="2026-09-09T08:30:00", actual_end="2026-09-09T09:00:00", effective_processing_hours=0.5,
        actual_machine_ref=case.ref("machine", "M2"), actual_operator_ref=case.ref("operator", "O2"),
    ))["result"] == "committed"

    # 插入急单 RUSH 抢占 M3（2h）：因 op2 是执行硬锚，A 卡截断暂停释放、保留 op3 原槽 09:00-09:30 不动
    case.batch("RUSH", quantity=2, due_date="2026-09-09", priority="critical")
    op_rush = case.operation("RUSH", machine_id="M3", operator_id="O3", setup_hours=0, unit_hours=1.0)
    case.conn.commit()

    run_ref, _ = _execute_run(case, "p1-anchor-v2", "RUSH", evaluated_at=datetime(2026, 9, 9, 9, 0), end_date="2026-09-12")
    overview = _decision_overview(case, run_ref)
    assert overview["selection_basis"]["strategy_cards"]["insert_only"]["available"] is True
    card_a = next(
        c for c in overview["candidates"]
        if c["strategy_role"] == RunCandidateStrategyRole.INSERT_ONLY.value
    )
    tasks_a = _task_by_op_id(case, card_a["candidate_ref"])
    assert set(tasks_a) == {case.op_id, op2, op3, op_rush}
    assert tasks_a[op3]["start_time"] == v1_tasks[op3]["start_time"]
    assert tasks_a[op3]["end_time"] == v1_tasks[op3]["end_time"]
    assert tasks_a[op_rush]["start_time"] >= tasks_a[op3]["end_time"]


def test_b_card_unavailable_without_rush_reports_unavailable_status_and_real_failure_reason(candidate_case):
    """终轮 A 档回归：无急单、A 停机不可行且 B 保留另一批次原槽致前道无法赶在固定后道前排入、仅 C 产出时，
    B 状态码为 unavailable 且 failure_reason 带出真实发布复核失败原因。"""
    from core.services.workbench.execution.production_report import WorkbenchProductionReportService
    from core.services.workbench.execution.progress import WorkbenchExecutionProgressService

    case = candidate_case
    _add_machine_operator(case, "M2", "O2")
    # B1: op1(M1/O1, 1h) -> op2(M2/O2, 1h), due 09-11; B2: op_b2(M1/O1, 2h), due 09-12（均普通批次、无急单）
    case.conn.execute("UPDATE Batches SET quantity=2, due_date='2026-09-11', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0, unit_hours=0.5 WHERE id=?", (case.op_id,))
    op2 = case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_hours=0, unit_hours=0.5)
    case.batch("B2", quantity=2, due_date="2026-09-12", priority="normal")
    op_b2 = case.operation("B2", machine_id="M1", operator_id="O1", setup_hours=0, unit_hours=1.0)
    case.conn.commit()

    _, v1 = _execute_run(case, "b-unavail-v1", "B1", "B2", end_date="2026-09-12")
    _adopt(case, "b-unavail-v1", v1["candidates"][0]["candidate_ref"])
    v1_tasks = _task_by_op_id(case, v1["candidates"][0]["candidate_ref"])
    assert (v1_tasks[case.op_id]["start_time"], v1_tasks[case.op_id]["end_time"]) == (
        datetime(2026, 9, 9, 8, 0), datetime(2026, 9, 9, 9, 0)
    )
    assert (v1_tasks[op_b2]["start_time"], v1_tasks[op_b2]["end_time"]) == (
        datetime(2026, 9, 9, 9, 0), datetime(2026, 9, 9, 11, 0)
    )

    # op2 在 11:00-11:30 报工并设续占 ETA 14:00（固定后道首实开 11:00），M1 08:00-09:00 停机击中 B1 op1 原槽：
    # A 停机不可行；B 保留 B2 原槽 09:00-11:00 令 B1 op1 无法在 11:00 前完工；仅 C 释放 B2 后可合法排出。
    eval_now = datetime(2026, 9, 9, 11, 30)
    clock = lambda: eval_now  # noqa: E731
    case.writer = WorkbenchProductionReportService(case.conn, clock=clock, actor_provider=lambda: "local-os-user")
    assert case.command("create", case.task(1, op2), case.values(
        1, actual_start="2026-09-09T11:00:00", actual_end="2026-09-09T11:30:00", effective_processing_hours=0.5,
        actual_machine_ref=case.ref("machine", "M2"), actual_operator_ref=case.ref("operator", "O2"),
    ))["result"] == "committed"
    op2_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?", (str(op2),)
    ).fetchone()[0]
    assert WorkbenchExecutionProgressService(case.conn, clock=clock).set_finish_estimate(
        op2_ref, {"estimated_finish_at": "2026-09-09T14:00:00", "declared_operator": "班长"},
        request_key="b-unavail-eta-op2",
    )["result"] == "committed"
    _add_downtime(case, "M1", datetime(2026, 9, 9, 8, 0), datetime(2026, 9, 9, 9, 0), reason="maintenance")
    case.conn.commit()

    run_ref, _ = _execute_run(case, "b-unavail-v2", evaluated_at=eval_now, start_date="2026-09-09", end_date="2026-09-12")
    overview = _decision_overview(case, run_ref)
    assert [c["strategy_role"] for c in overview["candidates"]] == [RunCandidateStrategyRole.GLOBAL_REOPTIMIZE.value]

    sc = overview["selection_basis"]["strategy_cards"]
    assert sc["insert_only"]["available"] is False
    card_b = sc["rush_minimal_shift"]
    assert card_b["available"] is False
    assert card_b["cut_status"] == "unavailable"
    assert card_b["failure_reason"] and "B1" in card_b["failure_reason"]
    assert "2026-09-09 11:00:00" in card_b["failure_reason"]
    assert sc["global_reoptimize"]["available"] is True
    _adopt(case, "b-unavail-v2-c", overview["candidates"][0]["candidate_ref"])
