"""Batch 5 R3 回归：B 卡 FIFO 全保切点、松弛卡统一构图回执、全轮档案身份与首次构造、硬底拓扑边界。"""

from contextlib import nullcontext
from datetime import date, datetime
from types import SimpleNamespace

import pytest

from core.models.enums import RunCandidateStrategyRole
from core.models.workbench_run_receipt import PersistedReceipt
from core.services.scheduler.run.optimizer.shared_archive import SharedArchiveIdentities, SharedScheduleArchive
from core.services.workbench.execution.production_report import WorkbenchProductionReportService
from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.production_capture import ProductionFactsCapture
from core.services.workbench.run.compute import prepare_baseline_fill_seeds, validate_baseline_fill_feasibility
from core.services.workbench.run.decision import read_run_decision
from core.services.workbench.run.decision_process import (
    normalize_process_filters,
    process_export_records,
    read_process_details,
    resolve_process_filters,
)
from core.services.workbench.run.decision_process_export import process_export_tables
from core.services.workbench.run.decision_session import decision_read
from core.services.workbench.run.decision_source import admit_decision_query
from core.services.workbench.run.input import prepare_business_input, select_scope
from core.services.workbench.run.preflight import PreflightService
from core.services.workbench.run.preflight_facts import PreflightFacts
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.shared.local_datetime import datetime_to_us
from data.repositories.machine_downtime_repo import MachineDowntimeRepository
from tests._support.shared_schedule_archive import BATCHES, _candidate, _result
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
    accepted = svc.accept(input_ref, preview["write_context"]["write_token"], f"b5r3-cards-run-{key}")
    result = WorkbenchRunWorker(case.conn, clock=lambda: evaluated_at).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    assert result is not None and result["state"] in ("complete", "partial"), result
    return accepted["run_ref"], result


def _adopt(case, key, candidate_ref):
    adopter = adoption_service(case.conn)
    checked = adopter.preview(candidate_ref)
    assert checked["validation"]["can_adopt"] is True, checked
    outcome = adopter.adopt(
        candidate_ref, checked["write_context"]["write_token"], f"b5r3-cards-adopt-{key}", INTENT
    )
    assert outcome["result"] == "committed", outcome
    return outcome["data"]["official_plan"]


def _decision_overview(case, run_ref):
    data, _ = read_run_decision(
        case.conn,
        run_ref,
        bind_snapshot=lambda scope, state: {"scope": scope, "state": state},
        admitted_query=admit_decision_query(),
    )
    return data


def _task_by_op_id(case, candidate_ref):
    return {row["op_id"]: row for row in CandidateStore(case.conn).tasks(candidate_ref)}


def _add_machine_operator(case, machine_id, operator_id, *, op_type_id="T1"):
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


def test_b_card_fifo_decodes_keep_all_with_priority_first_and_zero_old_shift(candidate_case):
    """R3 回归①：FIFO 下 A 卡未救急单时，B 卡仍先按 PRIORITY_FIRST 解码全保切点，老单 08:00-10:00 零顺延且急单按期。"""
    case = candidate_case
    case.conn.execute(
        "UPDATE Batches SET quantity=2, due_date='2026-09-12', priority='normal', created_at='2026-09-01 08:00:00' WHERE batch_id='B1'"
    )
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0, unit_hours=1.0 WHERE id=?", (case.op_id,))
    case.conn.commit()

    _, v1 = _execute_run(case, "fifo-v1", "B1", end_date="2026-09-12")
    _adopt(case, "fifo-v1", v1["candidates"][0]["candidate_ref"])

    # 普通新单 N1（6h，建单早）+ 当日特急 R1（4h，建单晚）；FIFO 下 A 先排 N1 挤爆当日，把 R1 推到次日超期
    case.batch("N1", quantity=6, due_date="2026-09-12", priority="normal", created_at="2026-09-02 08:00:00")
    case.operation("N1", setup_hours=0, unit_hours=1.0)
    case.batch("R1", quantity=4, due_date="2026-09-09", priority="critical", created_at="2026-09-03 08:00:00")
    op_r1 = case.operation("R1", setup_hours=0, unit_hours=1.0)
    case.config(sort_strategy="fifo")
    case.conn.commit()

    run_ref, _ = _execute_run(case, "fifo-v2", "N1", "R1", end_date="2026-09-12")
    overview = _decision_overview(case, run_ref)
    by_role = {c["strategy_role"]: c for c in overview["candidates"]}
    card_a = by_role[RunCandidateStrategyRole.INSERT_ONLY.value]
    card_b = by_role[RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value]
    b_info = overview["selection_basis"]["strategy_cards"]["rush_minimal_shift"]

    tasks_a = _task_by_op_id(case, card_a["candidate_ref"])
    assert tasks_a[op_r1]["end_time"] >= datetime(2026, 9, 10, 0, 0, 0)

    tasks_b = _task_by_op_id(case, card_b["candidate_ref"])
    assert tasks_b[case.op_id]["retention_reason"] == "baseline_fill"
    assert tasks_b[case.op_id]["start_time"] == datetime(2026, 9, 9, 8, 0, 0)
    assert tasks_b[case.op_id]["end_time"] == datetime(2026, 9, 9, 10, 0, 0)
    assert tasks_b[op_r1]["end_time"] < datetime(2026, 9, 10, 0, 0, 0)
    assert b_info["cut_status"] == "latest_feasible"
    assert b_info["unmet_rush_batch_ids"] == []
    assert b_info["reused_from_role"] is None


@pytest.mark.parametrize("graph_mode", ["report", "on"])
def test_relaxed_card_graph_receipt_reflects_two_machines_and_zero_unmatched(candidate_case, graph_mode):
    """R3 回归②：自动分配 + graph_analysis_mode=report/on 下松弛卡统一 CardBuildBundle，回执报告设备 2 台、匹配 2 道、未匹配 0 道。"""
    case = candidate_case
    _add_machine_operator(case, "M2", "O2")
    case.conn.execute("UPDATE Batches SET quantity=4, due_date='2026-09-09', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0, unit_hours=1.0 WHERE id=?", (case.op_id,))
    case.config(graph_analysis_mode=graph_mode)
    case.conn.commit()

    _, v1 = _execute_run(
        case, f"graph-v1-{graph_mode}", "B1", end_date="2026-09-12", missing_resource_policy="auto_assign"
    )
    _adopt(case, f"graph-v1-{graph_mode}", v1["candidates"][0]["candidate_ref"])

    case.batch("R1", quantity=6, due_date="2026-09-09", priority="critical")
    case.operation("R1", machine_id="M1", operator_id="O1", setup_hours=0, unit_hours=1.0)
    case.conn.commit()

    run_ref, run_result = _execute_run(
        case, f"graph-v2-{graph_mode}", "R1", end_date="2026-09-12", missing_resource_policy="auto_assign"
    )
    overview = _decision_overview(case, run_ref)
    card_b = next(
        c for c in overview["candidates"] if c["strategy_role"] == RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value
    )
    assert overview["selection_basis"]["selected_candidate_ref"] == card_b["candidate_ref"]
    tasks_b = _task_by_op_id(case, card_b["candidate_ref"])
    assert tasks_b[case.op_id]["machine_id"] == "M2"
    assert tasks_b[case.op_id]["operator_id"] == "O2"

    store = CandidateStore(case.conn)
    receipt = store.receipt(store.run(run_ref))
    assert isinstance(receipt, PersistedReceipt)
    graph_public = receipt.summary["algo"]["graph_analysis"]
    assert graph_public["mode"] == graph_mode
    matching = graph_public["resource_matching"]
    assert matching["machine_count"] == 2
    assert matching["matched_operation_count"] == 2
    assert matching["unmatched_operation_count"] == 0


def test_run_wide_archive_identities_initial_construction_and_reuse_chain(candidate_case):
    """R3 回归③：全轮不同排法 entry_id 互异、仅第 1 个真实解码动作 initial_construction=True、C 复用 B 终点与父条目一致。"""
    case = candidate_case
    # 同机换人松弛：A(M1/O1)→B切点(M1/O1)→B松弛(M1/O2 0超期)→C复用B
    case.conn.execute("INSERT INTO Machines(machine_id,name,status) VALUES ('M2','设备M2','active')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')")
    case.conn.execute("INSERT INTO Operators(operator_id,name,status) VALUES ('O2','人员O2','active')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id,is_primary,skill_level) VALUES ('O1','M2','yes','normal')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id,is_primary,skill_level) VALUES ('O2','M1','no','normal')")
    case.conn.execute("INSERT INTO WorkbenchOperatorProfiles(operator_id,skills_declared) VALUES ('O2',1)")
    case.conn.execute("INSERT INTO OperatorSkill(operator_id,op_type_id,skill_level,is_primary) VALUES ('O2','T1','normal','yes')")
    case.conn.execute("UPDATE Batches SET quantity=4, due_date='2026-09-09', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0, unit_hours=1.0 WHERE id=?", (case.op_id,))
    case.config(objective="min_overdue")
    case.conn.commit()

    _, v1 = _execute_run(case, "id-v1", "B1", end_date="2026-09-12", missing_resource_policy="auto_assign")
    _adopt(case, "id-v1", v1["candidates"][0]["candidate_ref"])

    case.batch("R1", quantity=6, due_date="2026-09-09", priority="critical")
    case.operation("R1", machine_id="M2", operator_id="O1", setup_hours=0, unit_hours=1.0)
    case.conn.commit()

    run_ref, _ = _execute_run(case, "id-v2", "R1", end_date="2026-09-12", missing_resource_policy="auto_assign")
    overview = _decision_overview(case, run_ref)
    by_role = {c["strategy_role"]: c for c in overview["candidates"]}
    card_a = by_role[RunCandidateStrategyRole.INSERT_ONLY.value]
    card_b = by_role[RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value]
    card_c = by_role[RunCandidateStrategyRole.GLOBAL_REOPTIMIZE.value]
    assert overview["selection_basis"]["strategy_cards"]["global_reoptimize"]["reused_from_role"] == (
        RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value
    )

    with decision_read(case.conn, run_ref, admitted_query=admit_decision_query()) as source:
        saved = source.saved_process
        events_by_id = {ev["event_id"]: ev for ev in saved["events"]}
        a_ev_id = card_a["search_evidence_ref"]["source_event_id"]
        b_ev_id = card_b["search_evidence_ref"]["source_event_id"]
        c_ev_id = card_c["search_evidence_ref"]["source_event_id"]

        # 事件 2（A 卡）与事件 6（B 卡松弛解）排法不同，全轮 entry_id 必须严格不同且单调递增
        a_entry_id = events_by_id[a_ev_id]["entry_id"]
        b_entry_id = events_by_id[b_ev_id]["entry_id"]
        assert a_entry_id is not None and b_entry_id is not None
        assert b_entry_id > a_entry_id

        # C 复用 B：复用事件沿用 B 的 entry_id 与 parent_entry_id，指向 B 的真实观测事件
        c_reuse_ev = events_by_id[c_ev_id]
        assert c_reuse_ev["event_type"] == "local_reuse"
        assert c_reuse_ev["source_event_ref"] == b_ev_id
        assert c_reuse_ev["entry_id"] == b_entry_id
        assert c_reuse_ev["parent_entry_id"] == b_entry_id

        # 过程曲线终点与 best_entry_id 指向 B 的全轮 entry_id，导出表同步一致
        primary_target = saved["targets"]["min_overdue"]
        assert primary_target["best_entry_id"] == b_entry_id
        final_point = next(pt for pt in primary_target["points"] if "final" in pt["flags"])
        assert final_point["entry_id"] == b_entry_id
        assert final_point["source_event_id"] == b_ev_id

        # 动作流：只有第 1 个真实解码动作 initial_construction=True，后续（含 C 初始构造与复用）全为 False
        actions = saved["actions"]
        assert actions[0]["initial_construction"] is True
        assert all(action["initial_construction"] is False for action in actions[1:])

        filters = normalize_process_filters()
        proc_view, _ = read_process_details(
            case.conn, run_ref, bind_snapshot=lambda scope, state: state,
            filters=filters, admitted_query=admit_decision_query(),
        )
        view_points = proc_view["progress"]["points"]
        entry_by_event = {pt["source_event_id"]: pt["entry_id"] for pt in view_points}
        assert entry_by_event[a_ev_id] == a_entry_id
        assert entry_by_event[b_ev_id] == b_entry_id
        assert entry_by_event[a_ev_id] != entry_by_event[b_ev_id]

        resolved = resolve_process_filters(source, filters)
        export_data = {**overview, "export_process": process_export_records(source, resolved, include_all_objectives=True)}
        tables = process_export_tables(export_data, {"snapshot_ref": "snap", "as_of": "2026-09-09T07:30:00"})
        pt_rows = [
            row for row in (dict(zip(tables["进步事件"][0], r)) for r in tables["进步事件"][1])
            if row["优化方向"] == "min_overdue"
        ]
        exported_entries = {row["来源事件编号"]: row["档案条目编号"] for row in pt_rows}
        assert exported_entries[a_ev_id] == a_entry_id
        assert exported_entries[b_ev_id] == b_entry_id
        assert exported_entries[a_ev_id] != exported_entries[b_ev_id]


def test_shared_archive_identities_across_archives_and_local_restored_flag():
    """同一轮共享 identities 时：不同内容异号、相同内容同号且独立评分、未验证试算不占键、restored 仅本局部驱逐恢复为真。"""
    targets = ("min_tardiness", "min_overdue", "min_changeover")
    identities = SharedArchiveIdentities()
    archive_a = SharedScheduleArchive("min_tardiness", targets, {1, 2, 3}, set(BATCHES), identities=identities, retention_limit=1)
    archive_b = SharedScheduleArchive("min_tardiness", targets, {1, 2, 3}, set(BATCHES), identities=identities, retention_limit=1)

    cand_x = _candidate([_result(1, 0), _result(2, 2), _result(3, 4)])
    cand_y = _candidate([_result(1, 1), _result(2, 3), _result(3, 5)])
    cand_trial = _candidate([_result(1, 6), _result(2, 8), _result(3, 10)])

    obs_a_x = archive_a.register_decode(cand_x, verified=True, elapsed_ms=10)
    obs_b_y = archive_b.register_decode(cand_y, verified=True, elapsed_ms=20)
    assert obs_a_x.entry_id == 1 and obs_b_y.entry_id == 2
    assert not obs_a_x.restored and not obs_b_y.restored

    # 另一张卡独立解出与 A 相同的内容 X：认同一号 1，但 archive_b 从未驱逐过 1，故 restored=False
    obs_b_x = archive_b.register_decode(cand_x, verified=True, elapsed_ms=30)
    assert obs_b_x.entry_id == obs_a_x.entry_id == 1
    assert obs_b_x.restored is False
    assert obs_b_x.reused is False

    # cand_x 评分优于 cand_y，在 retention_limit=1 下驱逐了 archive_b 中的 2；再次解出 Y 触发局部 restored=True
    assert 2 not in archive_b
    obs_b_y_again = archive_b.register_decode(cand_y, verified=True, elapsed_ms=40)
    assert obs_b_y_again.entry_id == 2
    assert obs_b_y_again.restored is True

    # 未验证试算获得递增临时号，不抢占已验证内容映射
    trial_obs = archive_b.register_decode(cand_trial, verified=False, elapsed_ms=50)
    assert trial_obs.entry_id == 3 and trial_obs.entry_id not in archive_b
    assert identities.lookup(archive_a.entry(1).content_key) is not None
    verified_later = archive_b.register_decode(cand_trial, verified=True, elapsed_ms=60)
    assert verified_later.entry_id == 4


def test_validate_baseline_fill_feasibility_uses_first_actual_start_for_continuation_and_paused(candidate_case):
    """R3 回归④：硬底拓扑边界在续占（尾段 09:05 > 前道结束 09:00 但首实开 08:30 < 09:00）与未排暂停下均用首实开约束前道，且暂停不伪造后道冲突。"""
    case = candidate_case
    _add_machine_operator(case, "M2", "O2")
    case.conn.execute("UPDATE Batches SET quantity=2, due_date='2026-09-12', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_hours=0, unit_hours=0.5 WHERE id=?", (case.op_id,))
    op2 = case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_hours=0, unit_hours=0.5)
    op3 = case.operation("B1", seq=3, setup_hours=0, unit_hours=0.5)
    case.conn.commit()

    # v1 正式版排定 seq=1 (M1/O1 08:00-09:00), seq=2 (M2/O2 09:00-10:00), seq=3 (M1/O1 10:00-11:00)
    _, v1 = _execute_run(case, "topo-v1", "B1", end_date="2026-09-12")
    _adopt(case, "topo-v1", v1["candidates"][0]["candidate_ref"])

    # 公开报工：第 2 道在独立资源 M2/O2 于 08:30-09:00 报工 1 件（首实开 08:30 < 第 1 道原结束 09:00）
    op2_task_ref = case.conn.execute(
        "SELECT task_ref FROM Schedule WHERE version=1 AND op_id=?", (op2,)
    ).fetchone()[0]
    op2_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1", (str(op2),)
    ).fetchone()[0]
    noop = SimpleNamespace(confirm=lambda _snap: None, confirm_live=lambda: None)
    reporter = WorkbenchProductionReportService(
        case.conn, clock=lambda: datetime(2026, 9, 9, 9, 5, 0), actor_provider=lambda: "local-os-user",
    )
    rep_outcome = reporter.execute(
        "create",
        op2_task_ref,
        {
            "actual_start": "2026-09-09T08:30:00",
            "actual_end": "2026-09-09T09:00:00",
            "completed_quantity": 1,
            "effective_processing_hours": 0.5,
            "actual_machine_ref": case.ref("machine", "M2"),
            "actual_operator_ref": case.ref("operator", "O2"),
            "remark": "",
        },
        request_key="b5r3-topo-rep-op2",
        admit_context=lambda *_: noop,
    )
    assert rep_outcome["result"] == "committed", rep_outcome
    progress = WorkbenchExecutionProgressService(
        case.conn, clock=lambda: datetime(2026, 9, 9, 9, 5, 0), actor_provider=lambda: "local-os-user",
    )

    # (a) 设预计完工 11:00 → 续占尾段 09:00-11:00（尾段起点 09:00 刚好接上 seq=1 结束 09:00，但首实开 08:30 < 09:00！）
    eta_outcome = progress.set_finish_estimate(
        op2_ref,
        {"estimated_finish_at": "2026-09-09T11:00:00", "declared_operator": "班长"},
        request_key="b5r3-topo-eta-op2",
    )
    assert eta_outcome["result"] == "committed", eta_outcome

    eval_now = datetime(2026, 9, 9, 9, 5, 0)
    admitted_settings = case.settings("B1", start_date="2026-09-09", end_date="2026-09-12")
    prepared_cont = PreflightService(case.conn).evaluate_input(
        admitted_settings, material_day=date.today().isoformat(), evaluated_at=eval_now,
    )
    assert prepared_cont.data["blockers"] == [], prepared_cont.data["blockers"]
    admitted_cont = admit_preflight_input_token(issue_preflight_input_token(prepared_cont)[0]).run_input

    with PreflightFacts.open(case.conn, capture=ProductionFactsCapture(case.conn)) as facts:
        projections = facts.project_execution(set(facts.operation_refs.values()))
        facts.bind_execution_projections(projections)
        business = prepare_business_input(
            admitted_cont, projections, facts=facts,
            selection=select_scope(facts, admitted_cont.settings["batch_refs"]),
            evaluated_at=eval_now,
        )
        plan_rows = facts.active_chassis_scope(business.baseline_version).plan_rows
        op2_seed = next(seed for seed in business.seeds.seed_results if seed["op_id"] == op2)
        assert op2_seed["start_time"] == datetime(2026, 9, 9, 9, 0, 0)
        conflicts, infeasible = validate_baseline_fill_feasibility(
            business,
            baseline_fill_seeds=prepare_baseline_fill_seeds(business, frozenset({case.op_id, op3}), plan_rows=plan_rows),
        )
        assert case.op_id in infeasible
        assert op3 in infeasible  # seq=3 原 10:00 早于续占预计完工 11:00
        assert any(
            item["code"] == "locked_predecessor_finish_conflict" and item["operation_ref"] == facts.operation_refs[case.op_id]
            for item in conflicts
        )

    # (b) 登记暂停 → op2 退出 seed_results，仍以首实开 08:30 拦住 seq=1，且不把未知完工伪造成 seq=3 假冲突
    pause_outcome = progress.register_pause(
        op2_ref,
        {"reason": "等待检验", "declared_operator": "班长"},
        request_key="b5r3-topo-pause-op2",
    )
    assert pause_outcome["result"] == "committed", pause_outcome

    prepared_pf = PreflightService(case.conn).evaluate_input(
        admitted_settings, material_day=date.today().isoformat(), evaluated_at=eval_now,
    )
    assert prepared_pf.data["blockers"] == [], prepared_pf.data["blockers"]
    admitted = admit_preflight_input_token(issue_preflight_input_token(prepared_pf)[0]).run_input

    with PreflightFacts.open(case.conn, capture=ProductionFactsCapture(case.conn)) as facts:
        projections = facts.project_execution(set(facts.operation_refs.values()))
        facts.bind_execution_projections(projections)
        business = prepare_business_input(
            admitted, projections, facts=facts,
            selection=select_scope(facts, admitted.settings["batch_refs"]),
            evaluated_at=eval_now,
        )
        plan_rows = facts.active_chassis_scope(business.baseline_version).plan_rows
        assert op2 in business.execution_guard.execution_paused_op_ids
        assert all(seed["op_id"] != op2 for seed in business.seeds.seed_results)

        conflicts, infeasible = validate_baseline_fill_feasibility(
            business,
            baseline_fill_seeds=prepare_baseline_fill_seeds(business, frozenset({case.op_id, op3}), plan_rows=plan_rows),
        )
        assert case.op_id in infeasible
        assert op3 not in infeasible
        assert any(item["code"] == "locked_predecessor_finish_conflict" for item in conflicts)


def test_independent_pieces_keep_own_baseline_fill_under_downtime_and_late_finish(candidate_case):
    """R13 A1：同批 A、B 两件各用独立机人。只给 A 件设备登记停机，B 卡仍按原槽保留 B 件第 20、30 道；取消停机后按原计划
    报完第 20 道（A 件 12:00、B 件 09:00 完工），A 件晚完工不是 B 件第 30 道（原槽 09:00-10:00）的前序，A 卡照出并可采用。"""
    case = candidate_case
    _add_machine_operator(case, "M2", "O2")
    case.conn.execute("UPDATE Batches SET quantity=2, due_date='2026-09-12', priority='normal' WHERE batch_id='B1'")
    case.conn.execute(
        "UPDATE BatchOperations SET seq=20, piece_id='A', setup_hours=0, unit_hours=4 WHERE id=?", (case.op_id,)
    )
    a20 = case.op_id
    a30 = case.operation(seq=30, piece_id="A", op_code="B1-A-30", setup_hours=0, unit_hours=1)
    b20, b30 = (case.operation(seq=seq, piece_id="B", op_code=f"B1-B-{seq}", machine_id="M2", operator_id="O2",
                               setup_hours=0, unit_hours=1) for seq in (20, 30))
    case.conn.commit()
    _, v1 = _execute_run(case, "piece-v1", "B1", end_date="2026-09-12")
    tasks_v1 = _task_by_op_id(case, v1["candidates"][0]["candidate_ref"])
    assert [(tasks_v1[op]["start_time"].hour, tasks_v1[op]["end_time"].hour) for op in (a20, a30, b20, b30)] == [
        (8, 12), (12, 13), (8, 9), (9, 10)]
    _adopt(case, "piece-v1", v1["candidates"][0]["candidate_ref"])

    insert_row(case.conn, "MachineDowntimes", dict(
        machine_id="M1", scope_type="machine", scope_value="M1", start_time="2026-09-09 08:00:00",
        end_time="2026-09-09 09:00:00", start_us=datetime_to_us(datetime(2026, 9, 9, 8)),
        end_us=datetime_to_us(datetime(2026, 9, 9, 9)), reason_code="maintenance", status="active",
    ))
    case.conn.commit()
    run_down, _ = _execute_run(case, "piece-down", end_date="2026-09-12")
    by_role = {c["strategy_role"]: c["candidate_ref"] for c in _decision_overview(case, run_down)["candidates"]}
    assert RunCandidateStrategyRole.INSERT_ONLY.value not in by_role
    tasks_b = _task_by_op_id(case, by_role[RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value])
    assert {op: tasks_b[op]["retention_reason"] for op in (a20, a30, b20, b30)} == {
        a20: "none", a30: "none", b20: "baseline_fill", b30: "baseline_fill"}

    MachineDowntimeRepository(case.conn).cancel(case.conn.execute("SELECT id FROM MachineDowntimes").fetchone()[0])
    case.conn.commit()
    case.writer = WorkbenchProductionReportService(
        case.conn, clock=lambda: datetime(2026, 9, 9, 12, 5), actor_provider=lambda: "local-os-user"
    )
    for op, end, hours, machine, operator in ((a20, "12:00", 4.0, "M1", "O1"), (b20, "09:00", 1.0, "M2", "O2")):
        assert case.command("create", case.task(1, op), case.values(
            1, actual_start="2026-09-09T08:00:00", actual_end=f"2026-09-09T{end}:00", effective_processing_hours=hours,
            actual_machine_ref=case.ref("machine", machine), actual_operator_ref=case.ref("operator", operator),
        ))["result"] == "committed"
    late = datetime(2026, 9, 9, 12, 10)
    run_late, _ = _execute_run(case, "piece-late", evaluated_at=late, end_date="2026-09-12")
    card_a = next(c for c in _decision_overview(case, run_late)["candidates"]
                  if c["strategy_role"] == RunCandidateStrategyRole.INSERT_ONLY.value)
    tasks_a = _task_by_op_id(case, card_a["candidate_ref"])
    assert [(tasks_a[op]["start_time"].hour, tasks_a[op]["retention_reason"]) for op in (a30, b30)] == [
        (12, "baseline_fill"), (9, "baseline_fill")]
    assert adoption_service(case.conn, clock=lambda: late).preview(card_a["candidate_ref"])["validation"]["can_adopt"]


def test_run_strategy_cards_raises_infeasible_not_budget_when_all_cards_fail_validation(candidate_case):
    """三卡均正常解码但全被发布复核拒绝（无卡因预算跳过）时，抛 StrategyCardsInfeasible 而非 SearchBudgetExhausted。"""
    from dataclasses import replace as dc_replace

    from core.services.scheduler.run.baseline_retention_seeds import build_baseline_fill_index
    from core.services.scheduler.run.schedule_strategy_cards import (
        CardBuildBundle,
        StrategyCardsInfeasible,
        run_strategy_cards,
    )
    from core.services.workbench.run.compute import derive_card_business_input, derive_relaxed_card
    from core.services.workbench.run.input import prepare_business_input, prepare_solver_input, select_scope
    from core.services.workbench.run.input_runtime import prepare_solver_resources

    case = candidate_case
    _, v1 = _execute_run(case, "infeas-direct-v1", "B1", end_date="2026-09-12")
    _adopt(case, "infeas-direct-v1", v1["candidates"][0]["candidate_ref"])

    admitted_settings = case.settings("B1", start_date="2026-09-09", end_date="2026-09-12")
    prepared = PreflightService(case.conn).evaluate_input(
        admitted_settings, material_day=date.today().isoformat(), evaluated_at=RUN_NOW,
    )
    admitted = admit_preflight_input_token(issue_preflight_input_token(prepared)[0]).run_input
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
        base_res = prepare_solver_resources(business, solver_in)
        hard_bundle = CardBuildBundle(business=business, solver_input=solver_in, resources=dc_replace(base_res, clock=lambda: 0.0))
        fill_index = build_baseline_fill_index(releasable, plan_rows=plan_rows, topology=business.topology)
        all_bf_seeds = {
            seed["op_id"]: seed
            for seed in prepare_baseline_fill_seeds(
                business, releasable, plan_rows=plan_rows, intervals_by_op_id=fill_index.interval_by_op_id
            )
        }

        def _derive(bf_ids):
            cb = derive_card_business_input(business, baseline_fill_seeds=[all_bf_seeds[oid] for oid in bf_ids])
            si = prepare_solver_input(cb, base_solver_input=solver_in)
            sr = dc_replace(prepare_solver_resources(cb, si), clock=lambda: 0.0)
            return CardBuildBundle(business=cb, solver_input=si, resources=sr)

        with pytest.raises(StrategyCardsInfeasible) as caught:
            run_strategy_cards(
                hard_floor_bundle=hard_bundle, derive_card=_derive, derive_relaxed_card=derive_relaxed_card,
                validate_card=lambda *_args: (None, "固定后道时间上限不可行"),
                plan_rows=plan_rows, load_baseline_batch_finishes=dict,
                active_chassis_batches=chassis.batch_ids, fill_index=fill_index,
                infeasible_conflicts=[], a_retained_op_ids=releasable, b_retained_op_ids=releasable,
            )
        assert "固定后道时间上限不可行" in str(caught.value)
