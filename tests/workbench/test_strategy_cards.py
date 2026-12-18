"""Batch 5 T3：A/B/C 三张策略卡端到端真实解码器回归（覆盖裁决单 T3 测试 1～8）。"""

import csv
import io
from contextlib import nullcontext
from datetime import date, datetime

import pytest
from openpyxl import load_workbook

from core.infrastructure.transaction import TransactionManager
from core.models.duration import DAY_US, HOUR_US
from core.models.enums import PlanImpactReferenceKind, PlanImpactTargetKind, RunCandidateStrategyRole
from core.models.objective import OBJECTIVE_SPECS
from core.models.workbench_batch_material import normalize_material_changes
from core.models.workbench_terms import STRATEGY_ROLE_LABELS
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.decision_selection_explanation import objective_winner_reason_text
from core.services.workbench.run.decision import load_run_decision, load_run_decision_summary
from core.services.workbench.run.decision_source import admit_decision_query
from core.services.workbench.run.preflight import PreflightService
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.shared.local_datetime import datetime_to_us
from data.repositories.machine_downtime_repo import MachineDowntimeRepository
from data.repositories.workbench_plan_impacts_repo import WorkbenchPlanImpactsRepository
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.identity_metadata_support import insert_row
from tests.workbench.run_candidate_adoption_support import INTENT
from tests.workbench.run_candidate_adoption_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_candidate_adoption_support import service as adoption_service
from tests.workbench.run_candidate_support import BASE, api
from tests.workbench.run_decision_support import read_view, snapshot_source
from tests.workbench.run_jobs_support import service as run_service
from tests.workbench.test_run_decision_api import decision_summary
from web.routes.workbench.preflight import admit_preflight_input_token, issue_preflight_input_token

RUN_NOW = datetime(2026, 9, 9, 7, 30, 0)
INSERT_ONLY = RunCandidateStrategyRole.INSERT_ONLY.value
RUSH = RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value
GLOBAL = RunCandidateStrategyRole.GLOBAL_REOPTIMIZE.value
#: 主方向赢家与默认推荐的关系在推荐说明“主目标方向代表”一条里的原文（页面与导出同一句）。
WINNER_TEXTS = {
    "same_candidate": "与默认推荐方案一致。",
    "broader_coverage": "另有候选方案排齐范围更完整（已排工序或完整批次更多），可按需切换查看。",
    "tied": "与默认推荐方案主目标评分并列（按策略顺序记为该方向代表），可按需切换查看。",
    "strictly_better": "另有候选方案在主目标评分上更优，可按需切换查看。",
}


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
    result = WorkbenchRunWorker(case.conn, clock=lambda: evaluated_at, solve_host=SHARED_SOLVE_HOST).execute(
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
    data, _ = read_view(load_run_decision,
        case.conn,
        run_ref,
        bind_snapshot=lambda scope, state: {"scope": scope, "state": state},
        admitted_query=admit_decision_query(**query_kwargs),
    )
    return data


def _decision_summary(case, run_ref, **query_kwargs):
    data, _ = read_view(load_run_decision_summary,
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


def primary_winner_entry(client, run_ref):
    """运行 ``run_ref`` 默认视图的选择依据与推荐说明里“主目标方向代表”一条：决策摘要页面给出的这一条，推荐导出的 CSV 与
    XLSX「推荐说明」各写一行同名同句。"""
    summary = decision_summary(client, run_ref)
    basis = summary["data"]["selection_basis"]
    (entry,) = [item for item in basis["explanation"]["entries"] if item["key"] == "primary_objective_winner"]
    assert entry["label"] == "主目标（" + OBJECTIVE_SPECS[basis["primary_objective"]].choice_label + "）方向代表"
    path = BASE + "/runs/" + run_ref + "/decision/export"
    query = {"snapshot_ref": summary["meta"]["snapshot_ref"], "section": "recommendation"}
    response = client.get(path, query_string=dict(query, format="csv"))
    assert response.status_code == 200, response.get_json()
    csv_rows = list(csv.DictReader(io.StringIO(response.data.decode("utf-8-sig"))))
    response = client.get(path, query_string=dict(query, format="xlsx"))
    assert response.status_code == 200, response.get_json()
    book = load_workbook(io.BytesIO(response.data), read_only=True, data_only=True)
    try:
        sheet = book["推荐说明"]
        headers = next(sheet.iter_rows(max_row=1, values_only=True))
        xlsx_rows = [dict(zip(headers, row)) for row in sheet.iter_rows(min_row=2, max_col=len(headers), values_only=True)]
    finally:
        book.close()
    for rows in (csv_rows, xlsx_rows):
        exported = [(row["名称"], row["说明"]) for row in rows
                    if row["record_kind"] == "selection_explanation" and row["指标标识"] == "primary_objective_winner"]
        assert exported == [(entry["label"], entry["text"])]
    return basis, entry


def _primary_evaluations(case, run_ref):
    """各策略卡候选在主方向上的保存评价（评分与评分范围）与选择依据。"""
    overview = _decision_overview(case, run_ref)
    basis = overview["selection_basis"]
    return {row["strategy_role"]: row for row in overview["candidates"]}, basis, basis["primary_objective"]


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
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=3600000000 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=4, due_date="2026-09-11", priority="normal")
    op_b2 = case.operation("B2", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()

    _, v1 = _execute_run(case, "v1", "B1", "B2", end_date="2026-09-12")
    _adopt(case, "v1", v1["candidates"][0]["candidate_ref"])

    # 插入特急新单 R1（4h，交期 09-09 → 须在 09-10 00:00 前完工）
    case.batch("R1", quantity=4, due_date="2026-09-09", priority="critical")
    op_r1 = case.operation("R1", setup_us=0, unit_us=HOUR_US)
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
    # 主方向赢家是 B（C 复用 B 同分，内核按卡序取 B），就是默认推荐：关系是同一候选。
    basis = overview["selection_basis"]
    assert (basis["objective_winners"][basis["primary_objective"]], sc["primary_winner_relation"]) == (
        card_b["candidate_ref"], "same_candidate")
    client = api(case)
    _, entry = primary_winner_entry(client, run_ref)
    assert (entry["state"], entry["text"]) == ("complete", WINNER_TEXTS["same_candidate"])

    # C←B 完整继承 B1 的 baseline_fill，沿用的是 B 的同一次解码（同来源、同首次发现序号）
    tasks_c = _task_by_op_id(case, card_c["candidate_ref"])
    assert sc["global_reoptimize"]["reused_from_role"] == RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value
    assert (tasks_c[case.op_id]["retention_reason"], tasks_c[op_b2]["retention_reason"]) == ("baseline_fill", "none")
    assert _same_decode(card_c, card_b)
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
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=3600000000 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=6, due_date="2026-09-12", priority="normal")
    op_b2 = case.operation("B2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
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
    op_rc = case.operation("R_CRIT", machine_id=None, operator_id=None, setup_us=0, unit_us=HOUR_US)
    case.batch("R_URG", quantity=6, due_date="2026-09-09", priority="urgent")
    op_ru = case.operation("R_URG", machine_id="M1", operator_id="O1", setup_us=0, unit_us=HOUR_US)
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
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=3600000000 WHERE id=?", (case.op_id,))
    case.conn.commit()

    _, v1 = _execute_run(case, "unmet-v1", "B1", end_date="2026-09-12")
    _adopt(case, "unmet-v1", v1["candidates"][0]["candidate_ref"])

    # R1(3h) + R2(7h) = 10h > 单日 8h 产能，全让也只能保住 R1，R2 必然超期
    case.batch("R1", quantity=3, due_date="2026-09-09", priority="critical")
    op_r1 = case.operation("R1", setup_us=0, unit_us=HOUR_US)
    case.batch("R2", quantity=7, due_date="2026-09-09", priority="urgent")
    op_r2 = case.operation("R2", setup_us=0, unit_us=HOUR_US)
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
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=3600000000 WHERE id=?", (case.op_id,))
    case.conn.commit()

    _, v1 = _execute_run(
        case, f"relax-v1-{auto_assign_enabled}", "B1", end_date="2026-09-12", missing_resource_policy=policy
    )
    _adopt(case, f"relax-v1-{auto_assign_enabled}", v1["candidates"][0]["candidate_ref"])

    # 插入特急新单 R1（6h，固定 M1/O1，交期 09-09）把 B1 挤到 09-10 超期
    case.batch("R1", quantity=6, due_date="2026-09-09", priority="critical")
    op_r1 = case.operation("R1", machine_id="M1", operator_id="O1", setup_us=0, unit_us=HOUR_US)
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
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=3600000000 WHERE id=?", (case.op_id,))
    case.conn.commit()

    _, v1 = _execute_run(
        case, f"swap-v1-{auto_assign_enabled}", "B1", end_date="2026-09-12", missing_resource_policy=policy
    )
    _adopt(case, f"swap-v1-{auto_assign_enabled}", v1["candidates"][0]["candidate_ref"])

    case.batch("R1", quantity=6, due_date="2026-09-09", priority="critical")
    op_r1 = case.operation("R1", machine_id="M2", operator_id="O1", setup_us=0, unit_us=HOUR_US)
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

    # 保存的过程（v2）：主方向严格改善到 0 超期的那个在任最优点就是 B 松弛赢家那次解码，最终记录也是 0 超期
    target = _saved_process(case, run_ref)["targets"]["min_overdue"]
    overdue = target["field_order"].index("overdue_count")
    points = target["points"]
    assert target["first_improvement_seq"] is not None
    assert any("strict_improvement" in pt["flags"] and pt["score"][overdue] == 0 and pt["seq"] == card_b["first_found_seq"]
               for pt in points)
    final_pt = next(pt for pt in points if "final" in pt["flags"])
    assert final_pt["score"][overdue] == 0


def test_a_infeasible_downtime_omits_a_defaults_b_minus_official_and_marks_impact_reason(candidate_case):
    """T3 测试 6：普通老工序撞新停机令 A 不可行，A 不出卡、整轮不失败、B/C 照出，默认对照切正式版，账单标 original_infeasible。"""
    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=4, due_date='2026-09-11', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=3600000000 WHERE id=?", (case.op_id,))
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
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=3600000000 WHERE id=?", (case.op_id,))
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','热处理','external')")
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','外协厂')")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT')")
    insert_row(
        case.conn,
        "ExternalGroups",
        dict(group_id="EG", part_no="P1", start_seq=2, end_seq=3, merge_mode="merged", total_us=DAY_US, supplier_id="S1"),
    )
    ext_ops = []
    for seq in (2, 3):
        insert_row(case.conn, "PartOperations", dict(
            part_no="P1", seq=seq, op_type_id="EXT", op_type_name="热处理", source="external",
            supplier_id="S1", ext_group_id="EG", setup_us=None, unit_us=None, status="active",
        ))
        ext_ops.append(case.operation(
            "B1", seq=seq, op_type_id="EXT", source="external", supplier_id="S1",
            machine_id=None, operator_id=None, setup_us=None, unit_us=None, ext_us=None,
        ))
    case.conn.commit()

    _, v1 = _execute_run(case, "mg-v1", "B1", end_date="2026-09-15")
    _adopt(case, "mg-v1", v1["candidates"][0]["candidate_ref"])

    # 插入特急新单 R1（6h，交期 09-09），逼迫释放 B1 的 seq=1（原 08-12），其同批后道合并外协组 (seq=2,3) 须整组释放
    case.batch("R1", quantity=6, due_date="2026-09-09", priority="critical")
    op_r1 = case.operation("R1", setup_us=0, unit_us=HOUR_US)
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
    """T3 测试 8：A/B/C 各张卡保存的工时账，与按这张卡采用复核重建的保留集合独立构造的工时账逐项全字段一致；B 卡正式
    采用后落库的需求账也与之全字段一致。"""
    from core.models.workbench_run_effort import RUNTIME_EFFORT_ITEM_KEYS
    from core.services.workbench.run.candidate_adoption_validation import (
        adoption_provenance_and_snapshots,
        validate_adoption,
    )
    from core.services.workbench.run.input_effort import prepare_result_efforts

    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=4, due_date='2026-09-11', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=3600000000 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=4, due_date="2026-09-11", priority="normal")
    op_b2 = case.operation("B2", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()

    _, v1 = _execute_run(case, "ad-v1", "B1", "B2", end_date="2026-09-12")
    _adopt(case, "ad-v1", v1["candidates"][0]["candidate_ref"])

    case.batch("R1", quantity=4, due_date="2026-09-09", priority="critical")
    op_r1 = case.operation("R1", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()

    run_ref, _ = _execute_run(case, "ad-v2", "R1", end_date="2026-09-12")
    overview = _decision_overview(case, run_ref)
    by_role = {c["strategy_role"]: c["candidate_ref"] for c in overview["candidates"]}
    assert set(by_role) == {INSERT_ONLY, RUSH, GLOBAL}, by_role
    assert overview["selection_basis"]["strategy_cards"]["global_reoptimize"]["reused_from_role"] == RUSH

    adopter = adoption_service(case.conn)
    expected_by_role = {}
    for role in (INSERT_ONLY, RUSH, GLOBAL):
        checked = adopter.preview(by_role[role])
        assert checked["validation"]["can_adopt"] is True, (role, checked)
        evidence = validate_adoption(case.conn, by_role[role], clock=adopter.clock)
        refs = evidence.prepared.facts.operation_refs
        # 采用复核按这张卡已存的底盘保留重建种子（底盘工序成了保留种子），在它上面独立构造这张卡的整份工时账。
        expected = {
            refs[effort.op_id]: {**effort.to_dict(), "operation_ref": refs[effort.op_id]}
            for effort in prepare_result_efforts(evidence.prepared, fill_sets=()).base
        }
        provenance, _ = adoption_provenance_and_snapshots(evidence)
        saved = {item["operation_ref"]: item for item in provenance["operation_effort"]["items"]}
        assert {item["op_id"] for item in expected.values()} == {case.op_id, op_b2, op_r1}, (role, expected)
        assert saved.keys() == expected.keys(), (role, saved, expected)
        for ref, item in expected.items():
            assert item.keys() == saved[ref].keys() == RUNTIME_EFFORT_ITEM_KEYS, (role, ref)
            assert saved[ref] == item, (role, ref, saved[ref], item)
        roles = {item["op_id"]: item["requirement_role"] for item in expected.values()}
        assert (roles[case.op_id], roles[op_b2]) == (
            ("retained", "retained") if role == INSERT_ONLY else ("retained", "new_schedule")
        ), (role, roles)
        expected_by_role[role] = expected

    # 正式采用 B 卡，核对落库 Schedule.retention_reason 与 ScheduleHistory.operation_effort_json 与 B 卡逐项一致
    plan = _adopt(case, "ad-v2-b", by_role[RUSH])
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
    persisted = {item["operation_ref"]: item for item in json.loads(effort_raw)["items"]}
    assert persisted == expected_by_role[RUSH]


def test_b_card_generated_under_inspection_still_adopts_after_inspection_cancelled(candidate_case):
    """R13 A2：M1 08:00-09:00 例检下 B 卡保留 B2 原槽、合法顺延 B1；取消例检后同一候选预检仍通过，持原票提交成功。"""
    case = candidate_case
    _add_machine_operator(case, "M2", "O2")
    case.conn.execute("UPDATE Batches SET quantity=4, due_date='2026-09-12', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=900000000 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=4, due_date="2026-09-12", priority="normal")
    op_b2 = case.operation("B2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US // 4)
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
    with snapshot_source(case.conn, run_ref, admitted_query=admit_decision_query()) as source:
        return source.saved_process


def _same_decode(card, source):
    """``card`` 沿用 ``source`` 的安排：两张卡出自同一次解码（同来源、同首次发现序号）。"""
    return (card["origin"], card["first_found_seq"]) == (source["origin"], source["first_found_seq"])


def _stage_decodes(process, phase):
    """保存过程里 ``phase`` 阶段在各方向上的解码数之和。"""
    return sum(stage["decodes"] for target in process["targets"].values() for stage in target["stages"]
               if stage["phase"] == phase)


def test_b_card_partial_deferred_rush_not_counted_on_time(candidate_case):
    """回归①：特急 2 道工序第 2 道待料（只排 1/2）时 B 卡不误判按期复用 A，列入 unmet_rush_batch_ids。"""
    from core.infrastructure.transaction import TransactionManager
    from core.models.workbench_batch_material import normalize_material_changes
    from core.services.workbench.batch.facts import BatchFacts
    from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
    from core.services.workbench.batch.scope import BatchFactScope

    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=4, due_date='2026-09-11', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=3600000000 WHERE id=?", (case.op_id,))
    case.conn.commit()

    _, v1 = _execute_run(case, "def-v1", "B1", end_date="2026-09-12")
    _adopt(case, "def-v1", v1["candidates"][0]["candidate_ref"])

    # R1 有 2 道工序，第 2 道挂缺料，真实解码为 partial（仅排 1/2）
    case.batch("R1", quantity=2, due_date="2026-09-09", priority="critical")
    op_r1_1 = case.operation("R1", seq=1, setup_us=0, unit_us=HOUR_US)
    op_r1_2 = case.operation("R1", seq=2, setup_us=0, unit_us=HOUR_US)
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

    # B 在未全达标排序中重新选中 A：沿用的是 A 的同一次解码（同来源、同首次发现序号）
    assert _same_decode(by_role[RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value],
                        by_role[RunCandidateStrategyRole.INSERT_ONLY.value])


def test_b_card_cleared_due_date_rush_not_counted_on_time(candidate_case):
    """回归②：清除急单交期（due_date=None）一律进入 unknown/unmet，不计入按期也不误判复用 A。"""
    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=4, due_date='2026-09-11', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=3600000000 WHERE id=?", (case.op_id,))
    case.conn.commit()

    _, v1 = _execute_run(case, "nodue-v1", "B1", end_date="2026-09-12")
    _adopt(case, "nodue-v1", v1["candidates"][0]["candidate_ref"])

    # R1 无交期（due_date=None）
    case.batch("R1", quantity=2, due_date=None, priority="critical")
    case.operation("R1", setup_us=0, unit_us=HOUR_US)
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
    op_r2 = case.operation("R2", setup_us=0, unit_us=HOUR_US)
    case.batch("R3", quantity=9, due_date="2026-09-09", priority="urgent")
    case.operation("R3", setup_us=0, unit_us=HOUR_US)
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
    """回归③：四级择优排序与副机台松弛不牺牲已按期急单身份集合。"""
    # 1) 真实解码四级排序：两急单只能保 1 张，全让相对保 1 令已知总拖期更小（12h < 14h），选全让
    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=2, due_date='2026-09-12', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=3600000000 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=2, due_date="2026-09-12", priority="normal")
    op_b2 = case.operation("B2", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()

    _, v1 = _execute_run(case, "rank-v1", "B1", "B2", end_date="2026-09-12")
    _adopt(case, "rank-v1", v1["candidates"][0]["candidate_ref"])

    case.batch("R1", quantity=5, due_date="2026-09-09", priority="critical")
    op_r1 = case.operation("R1", setup_us=0, unit_us=HOUR_US)
    case.batch("R2", quantity=6, due_date="2026-09-09", priority="urgent")
    op_r2 = case.operation("R2", setup_us=0, unit_us=HOUR_US)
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

    # 2) 真实解码副机台松弛验收：松弛若牺牲原已按期急单 R_KEEP 换来 R_SWAP（同为 2 张按期、总拖期更小且改善老批超期），必须拒绝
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
    op_rb = case.operation("R_BLOCK", machine_id="M1", operator_id="O1", setup_us=0, unit_us=HOUR_US)
    case.batch("R_KEEP", quantity=18, due_date="2026-09-11", priority="urgent")
    op_rk = case.operation("R_KEEP", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.batch("R_SWAP", quantity=18, due_date="2026-09-11", priority="urgent")
    op_rs = case.operation("R_SWAP", machine_id="M1", operator_id="O1", setup_us=0, unit_us=HOUR_US)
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


def test_b_card_exact_timedelta_tie_breaks_by_old_disruption_without_float_drift(candidate_case):
    """R20-A1 回归：精确 timedelta 聚合消除 41.199999999999996 vs 41.2 浮点尾差，策略 B 按 old_disruption 保留原计划。"""

    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=1, due_date='2026-09-07', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=1440000000 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=1, due_date="2026-09-08", priority="normal")
    op_b2 = case.operation("B2", setup_us=0, unit_us=2 * HOUR_US // 5)
    case.conn.commit()

    _, v1 = _execute_run(case, "exact-td-v1", "B1", "B2", end_date="2026-09-12")
    _adopt(case, "exact-td-v1", v1["candidates"][0]["candidate_ref"])

    t0 = datetime(2026, 9, 9, 8, 0)
    t1 = datetime(2026, 9, 9, 8, 24)
    t2 = datetime(2026, 9, 9, 8, 48)
    # 原安排 B1(t0-t1)、B2(t1-t2) 与互换后的已知总拖期同为 41h12m：B 卡只能靠 old_disruption 分出先后。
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
    # B 确实试算过切点（切点阶段有解码），排序后才回到 A 的安排
    assert _stage_decodes(_saved_process(case, run_ref), "cutpoints") > 0


def test_b_card_secondary_machine_relaxation_preserves_scheduled_operation_coverage(candidate_case):
    """R21-A1 回归：副机松弛把 B1 改派到 M2 挤落占满 M2 两天的 Q（3/3→2/3、已知超期 1→0）时拒绝替换并保住完整可采用 B 卡。"""
    case = candidate_case
    _add_machine_operator(case, "M2", "O2")
    # 两天排窗（09-09~09-10，每机共 16h）：B1(6h, due 09-09, 原 M1/O1) 与 Q(16h, due 09-10, 占满 M2/O2 两天)
    case.conn.execute("UPDATE Batches SET quantity=6, due_date='2026-09-09', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=3600000000 WHERE id=?", (case.op_id,))
    case.batch("Q", quantity=16, due_date="2026-09-10", priority="normal")
    op_q = case.operation("Q", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()

    _, v1 = _execute_run(
        case, "cov-v1", "B1", "Q", end_date="2026-09-10", missing_resource_policy="auto_assign"
    )
    _adopt(case, "cov-v1", v1["candidates"][0]["candidate_ref"])

    # 插入新急单 RUSH(6h, due 09-09, M1/O1)：card_b 初选让出后 RUSH 按期、B1 在 M1 超期、Q 仍在 M2 排满两天（3/3 完整）
    # 副机松弛若放开 B1 抢占 M2，会把 Q 挤出两天排窗落排（2/3）且老批已知超期 1→0，覆盖守卫必须拒绝该残缺松弛解
    case.batch("RUSH", quantity=6, due_date="2026-09-09", priority="critical")
    op_rush = case.operation("RUSH", machine_id="M1", operator_id="O1", setup_us=0, unit_us=HOUR_US)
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

    # 确认真实试算了松弛（松弛阶段有解码），并非跳过松弛
    assert _stage_decodes(_saved_process(case, run_ref), "relax") > 0

    assert set(tasks_b) == {case.op_id, op_q, op_rush}
    assert tasks_b[op_q]["machine_id"] == "M2"
    assert tasks_b[op_q]["operator_id"] == "O2"
    assert tasks_b[case.op_id]["machine_id"] == "M1"
    assert tasks_b[op_rush]["end_time"] < datetime(2026, 9, 10, 0, 0, 0)
    assert b_info["cut_status"] == "latest_feasible"
    assert b_info["machine_change_count"] == 0
    assert b_info["unmet_rush_batch_ids"] == []
    _adopt(case, "cov-v2-b", card_b["candidate_ref"])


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
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=3600000000 WHERE id=?", (case.op_id,))
    op2 = case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US // 2)
    op3 = case.operation("B1", seq=3, machine_id="M3", operator_id="O3", setup_us=0, unit_us=HOUR_US // 2)
    case.batch("B2", quantity=1, due_date="2026-09-12", priority="normal")
    op_b2 = case.operation("B2", machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US)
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
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=900000000 WHERE id=?", (case.op_id,))
    op2 = case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US // 4)
    op3 = case.operation("B1", seq=3, machine_id="M3", operator_id="O3", setup_us=0, unit_us=HOUR_US // 4)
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
    op_rush = case.operation("RUSH", machine_id="M3", operator_id="O3", setup_us=0, unit_us=HOUR_US)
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
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=1800000000 WHERE id=?", (case.op_id,))
    op2 = case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US // 2)
    case.batch("B2", quantity=2, due_date="2026-09-12", priority="normal")
    op_b2 = case.operation("B2", machine_id="M1", operator_id="O1", setup_us=0, unit_us=HOUR_US)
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
    assert sc["global_reoptimize"] == {"reused_from_role": None, "reused_label": None}
    # 只有 C 卡有效：它是推荐，也是主方向赢家；推荐说明写 B 卡未通过、回退推荐 C 卡。
    card_c_ref = overview["candidates"][0]["candidate_ref"]
    basis = overview["selection_basis"]
    assert (basis["selected_candidate_ref"], basis["objective_winners"][basis["primary_objective"]],
            sc["primary_winner_relation"]) == (card_c_ref, card_c_ref, "same_candidate")
    assert overview["selection_basis"]["explanation"]["headline"] == (
        "急单最小顺延方案未通过，已回退推荐“" + STRATEGY_ROLE_LABELS[GLOBAL] + "”。")
    _adopt(case, "b-unavail-v2-c", card_c_ref)


# ---------------------------------------------------------------------------------------------------------------------
# 主方向赢家与默认推荐的关系（primary_winner_relation）


def _publish_b1(case, key, *, quantity, due_date, **settings):
    """正式计划：B1 一道工序 ``quantity`` 小时，交期 ``due_date``，在 M1/O1 上排出后正式采用。"""
    case.conn.execute("UPDATE Batches SET quantity=?, due_date=?, priority='normal' WHERE batch_id='B1'",
                      (quantity, due_date))
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=? WHERE id=?", (HOUR_US, case.op_id))
    case.conn.commit()
    _, v1 = _execute_run(case, key + "-v1", "B1", **settings)
    _adopt(case, key + "-v1", v1["candidates"][0]["candidate_ref"])


def test_primary_winner_ties_the_recommendation_when_three_cards_score_alike(candidate_case):
    """三卡同分：新普通单 N 排在 B1 之后也按期，没有急单，B 复用 A，C 在硬底上没有严格更优而复用 B。三卡覆盖层与主方向评分
    都相同，内核按卡序把 A 记为主方向代表、默认推荐 B：关系是并列，页面与导出都不说另有方案更优。"""
    case = candidate_case
    _publish_b1(case, "tied", quantity=4, due_date="2026-09-11", end_date="2026-09-12")
    case.batch("N", quantity=2, due_date="2026-09-12", priority="normal")
    case.operation("N", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()
    run_ref, _ = _execute_run(case, "tied-v2", "N", end_date="2026-09-12")

    by_role, basis, primary = _primary_evaluations(case, run_ref)
    cards = basis["strategy_cards"]
    assert (cards[RUSH]["reused_from_role"], cards[GLOBAL]["reused_from_role"]) == (INSERT_ONLY, RUSH)
    assert set(by_role) == {INSERT_ONLY, RUSH, GLOBAL}
    assert by_role[INSERT_ONLY]["evaluations"][primary] == by_role[RUSH]["evaluations"][primary] == (
        by_role[GLOBAL]["evaluations"][primary])
    assert basis["selected_candidate_ref"] == by_role[RUSH]["candidate_ref"]
    assert basis["objective_winners"][primary] == by_role[INSERT_ONLY]["candidate_ref"]
    assert cards["primary_winner_relation"] == "tied"
    client = api(case)
    saved, entry = primary_winner_entry(client, run_ref)
    assert saved["strategy_cards"]["primary_winner_relation"] == "tied"
    assert (entry["state"], entry["text"]) == ("complete", WINNER_TEXTS["tied"])


def test_primary_winner_strictly_better_when_c_beats_b_that_reuses_a(candidate_case):
    """B 复用 A 但 C 严格更优：B1 占满 09-09 一班，新普通单 N 交期 09-09。没有急单，B 复用 A（N 排在 B1 后超期）；C 在硬底上
    让 N 先做、主方向评分严格更小而独立出卡，赢下主方向。A 与 B 同分不改变结论：关系是严格更优，不是并列。"""
    case = candidate_case
    _publish_b1(case, "strict", quantity=8, due_date="2026-09-12", end_date="2026-09-12")
    case.batch("N", quantity=2, due_date="2026-09-09", priority="normal")
    case.operation("N", setup_us=0, unit_us=HOUR_US)
    case.conn.commit()
    run_ref, _ = _execute_run(case, "strict-v2", "N", end_date="2026-09-12")

    by_role, basis, primary = _primary_evaluations(case, run_ref)
    cards = basis["strategy_cards"]
    assert (cards[RUSH]["reused_from_role"], cards[GLOBAL]["reused_from_role"]) == (INSERT_ONLY, None)
    evaluations = {role: row["evaluations"][primary] for role, row in by_role.items()}
    assert evaluations[INSERT_ONLY] == evaluations[RUSH]
    assert evaluations[GLOBAL]["scoring_scope"] == evaluations[RUSH]["scoring_scope"]
    assert evaluations[GLOBAL]["score"] < evaluations[RUSH]["score"]
    assert basis["selected_candidate_ref"] == by_role[RUSH]["candidate_ref"]
    assert basis["objective_winners"][primary] == by_role[GLOBAL]["candidate_ref"]
    assert cards["primary_winner_relation"] == "strictly_better"
    client = api(case)
    _, entry = primary_winner_entry(client, run_ref)
    assert (entry["state"], entry["text"]) == ("complete", WINNER_TEXTS["strictly_better"])


def test_primary_winner_broader_coverage_when_a_completes_more_batches_at_the_same_score(candidate_case):
    """覆盖层更高：单日窗口里 B1（4 小时）、O2、O3（各 2 小时）排满一班，新特急单 R1 两道共 4 小时、当日交期。A 保留全部
    老批、R1 两道排不进；B 放出 O2、O3 让急单按期，O2、O3 排不进；C 复用 B。三卡主方向评分相同、已排工序数相同，A 排齐的
    批次更多，内核只在覆盖层最高的 A 里比评分：A 是主方向代表，默认推荐 B，关系是排齐范围更完整，不是并列。"""
    case = candidate_case
    for code in ("O2", "O3"):
        case.batch(code, quantity=2, due_date="2026-09-12", priority="normal")
        case.operation(code, setup_us=0, unit_us=HOUR_US)
    case.conn.execute("UPDATE Batches SET quantity=4, due_date='2026-09-12', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=? WHERE id=?", (HOUR_US, case.op_id))
    case.conn.commit()
    _, v1 = _execute_run(case, "coverage-v1", "B1", "O2", "O3", start_date="2026-09-09", end_date="2026-09-09")
    _adopt(case, "coverage-v1", v1["candidates"][0]["candidate_ref"])
    case.batch("R1", quantity=2, due_date="2026-09-09", priority="critical")
    case.operation("R1", seq=1, setup_us=0, unit_us=HOUR_US)
    case.operation("R1", seq=2, setup_us=0, unit_us=HOUR_US)
    case.conn.commit()
    run_ref, _ = _execute_run(case, "coverage-v2", "R1", start_date="2026-09-09", end_date="2026-09-09")

    by_role, basis, primary = _primary_evaluations(case, run_ref)
    cards = basis["strategy_cards"]
    assert (cards[RUSH]["cut_status"], cards[RUSH]["unmet_rush_batch_ids"]) == ("latest_feasible", [])
    assert cards[GLOBAL]["reused_from_role"] == RUSH
    evaluations = {role: row["evaluations"][primary] for role, row in by_role.items()}
    assert set(evaluations) == {INSERT_ONLY, RUSH, GLOBAL}
    assert evaluations[INSERT_ONLY]["score"] == evaluations[RUSH]["score"] == evaluations[GLOBAL]["score"]
    a_scope, b_scope = evaluations[INSERT_ONLY]["scoring_scope"], evaluations[RUSH]["scoring_scope"]
    assert (a_scope["is_complete"], a_scope["scheduled_operation_count"]) == (b_scope["is_complete"],
                                                                              b_scope["scheduled_operation_count"])
    assert a_scope["complete_batch_count"] > b_scope["complete_batch_count"]
    assert basis["selected_candidate_ref"] == by_role[RUSH]["candidate_ref"]
    assert basis["objective_winners"][primary] == by_role[INSERT_ONLY]["candidate_ref"]
    assert cards["primary_winner_relation"] == "broader_coverage"
    client = api(case)
    _, entry = primary_winner_entry(client, run_ref)
    assert (entry["state"], entry["text"]) == ("complete", WINNER_TEXTS["broader_coverage"])


def test_primary_winner_unavailable_when_material_waits_leave_scores_unknown(candidate_case):
    """缺料评分未知：B2 唯一工序等钢材、按工序齐套暂缓，三卡都留着说不清的未排批次，评分分量未知；主方向没有赢家，关系是
    无从比较，推荐说明给出缺少完整评分依据的原因，并记缺项。"""
    case = candidate_case
    _publish_b1(case, "material", quantity=4, due_date="2026-09-12", end_date="2026-09-12")
    case.batch("B2", quantity=3, due_date="2026-09-12")
    op_b2 = case.operation("B2", seq=1, setup_us=0, unit_us=HOUR_US)
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    op_b2_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1", (str(op_b2),)).fetchone()[0]
    with TransactionManager(case.conn).transaction():
        b2_ref = case.ref("batch", "B2")
        scope = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat()), command=True,
                               mode="single_instance", target_ref=b2_ref)
        WorkbenchBatchMaterialService(case.conn).apply_normalized(scope, b2_ref, normalize_material_changes({
            "removed_keys": [],
            "rows": [{"row_key": None, "material_ref": case.ref("material", "STEEL"), "required_quantity": 3,
                      "available_quantity": 0, "operation_ref": op_b2_ref, "arrivals": []}],
        }))
    run_ref, _ = _execute_run(case, "material-v2", "B1", "B2", end_date="2026-09-12", material_strategy="stage")

    by_role, basis, primary = _primary_evaluations(case, run_ref)
    assert set(by_role) == {INSERT_ONLY, RUSH, GLOBAL}
    assert all(row["evaluations"][primary]["scoring_scope"]["components_known"] is False for row in by_role.values())
    cards = basis["strategy_cards"]
    assert basis["objective_winner_reasons"][primary] == "score_components_unavailable"
    assert (basis["objective_winners"][primary], cards["primary_winner_relation"]) == (None, "unavailable")
    client = api(case)
    saved, entry = primary_winner_entry(client, run_ref)
    assert (entry["state"], entry["text"]) == ("unavailable", objective_winner_reason_text("score_components_unavailable"))
    assert [item["code"] for item in saved["explanation"]["issues"]] == ["score_components_unavailable"]

