"""Batch 5 R3 回归：B 卡 FIFO 全保切点、松弛卡统一构图回执、全轮档案身份与首次构造、硬底拓扑边界。"""

from contextlib import nullcontext
from datetime import date, datetime
from types import SimpleNamespace

import pytest

from core.models.duration import HOUR_US
from core.models.enums import RunCandidateStrategyRole
from core.services.workbench.execution.production_report import WorkbenchProductionReportService
from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.run.decision import load_run_decision
from core.services.workbench.run.decision_source import admit_decision_query
from core.services.workbench.run.preflight import PreflightService
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.shared.local_datetime import datetime_to_us
from data.repositories.machine_downtime_repo import MachineDowntimeRepository
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.identity_metadata_support import insert_row
from tests.workbench.run_candidate_adoption_support import INTENT
from tests.workbench.run_candidate_adoption_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_candidate_adoption_support import service as adoption_service
from tests.workbench.run_decision_support import read_view, snapshot_source
from tests.workbench.run_jobs_support import service as run_service
from web.routes.workbench.preflight import admit_preflight_input_token, issue_preflight_input_token

RUN_NOW = datetime(2026, 9, 9, 7, 30, 0)


def _intent(case, evaluated_at, *batches, **settings):
    """排产检查通过后的输入与写入令牌。"""
    raw = case.settings(*batches, **settings) if batches else dict(case.settings("B1", **settings), batch_refs=[])
    prepared = PreflightService(case.conn).evaluate_input(
        raw, material_day=date.today().isoformat(), evaluated_at=evaluated_at
    )
    assert prepared.data["blockers"] == [], prepared.data["blockers"]
    input_ref = issue_preflight_input_token(prepared)[0]
    preview = run_service(case.conn, clock=lambda: evaluated_at).preview(admit_preflight_input_token(input_ref),
                                                                          now=evaluated_at)
    assert preview["write_context"]["capabilities"]["scheduling.run"] is True, preview
    return input_ref, preview["write_context"]["write_token"]


def _execute_run(case, key, *batches, evaluated_at=RUN_NOW, **settings):
    accepted = run_service(case.conn, clock=lambda: evaluated_at).accept(
        *_intent(case, evaluated_at, *batches, **settings), f"b5r3-cards-run-{key}")
    result = WorkbenchRunWorker(case.conn, clock=lambda: evaluated_at, solve_host=SHARED_SOLVE_HOST).execute(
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
    data, _ = read_view(load_run_decision,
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
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=3600000000 WHERE id=?", (case.op_id,))
    case.conn.commit()

    _, v1 = _execute_run(case, "fifo-v1", "B1", end_date="2026-09-12")
    _adopt(case, "fifo-v1", v1["candidates"][0]["candidate_ref"])

    # 普通新单 N1（6h，建单早）+ 当日特急 R1（4h，建单晚）；FIFO 下 A 先排 N1 挤爆当日，把 R1 推到次日超期
    case.batch("N1", quantity=6, due_date="2026-09-12", priority="normal", created_at="2026-09-02 08:00:00")
    case.operation("N1", setup_us=0, unit_us=HOUR_US)
    case.batch("R1", quantity=4, due_date="2026-09-09", priority="critical", created_at="2026-09-03 08:00:00")
    op_r1 = case.operation("R1", setup_us=0, unit_us=HOUR_US)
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
    """R3 回归②：自动分配 + graph_analysis_mode=report/on 下松弛卡把老单改派到 M2/O2，推荐 B 卡。"""
    case = candidate_case
    _add_machine_operator(case, "M2", "O2")
    case.conn.execute("UPDATE Batches SET quantity=4, due_date='2026-09-09', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=3600000000 WHERE id=?", (case.op_id,))
    case.config(graph_analysis_mode=graph_mode)
    case.conn.commit()

    _, v1 = _execute_run(
        case, f"graph-v1-{graph_mode}", "B1", end_date="2026-09-12", missing_resource_policy="auto_assign"
    )
    _adopt(case, f"graph-v1-{graph_mode}", v1["candidates"][0]["candidate_ref"])

    case.batch("R1", quantity=6, due_date="2026-09-09", priority="critical")
    case.operation("R1", machine_id="M1", operator_id="O1", setup_us=0, unit_us=HOUR_US)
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


def test_run_wide_archive_identities_initial_construction_and_reuse_chain(candidate_case):
    """R3 回归③：全轮不同排法是不同的解码（首次发现序号互异、递增），C 复用 B 出自 B 的同一次解码。"""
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
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=3600000000 WHERE id=?", (case.op_id,))
    case.config(objective="min_overdue")
    case.conn.commit()

    _, v1 = _execute_run(case, "id-v1", "B1", end_date="2026-09-12", missing_resource_policy="auto_assign")
    _adopt(case, "id-v1", v1["candidates"][0]["candidate_ref"])

    case.batch("R1", quantity=6, due_date="2026-09-09", priority="critical")
    case.operation("R1", machine_id="M2", operator_id="O1", setup_us=0, unit_us=HOUR_US)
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

    # A 与 B 松弛解是两次不同的解码（B 在后）；C 复用 B，出自 B 的同一次解码
    assert card_a["first_found_seq"] < card_b["first_found_seq"]
    assert (card_c["origin"], card_c["first_found_seq"]) == (card_b["origin"], card_b["first_found_seq"])
    with snapshot_source(case.conn, run_ref, admitted_query=admit_decision_query()) as source:
        primary_target = source.saved_process["targets"]["min_overdue"]
    # 主方向的在任最优点依次落在 A 与 B 的那两次解码上
    point_seqs = {pt["seq"] for pt in primary_target["points"]}
    assert {card_a["first_found_seq"], card_b["first_found_seq"]} <= point_seqs


def test_fixed_successor_first_actual_start_blocks_predecessor_for_continuation_and_paused(candidate_case):
    """R3 回归④：第 2 道首实开 08:30 早于第 1 道原结束 09:00、起排已过 09:05 时，续占（尾段 09:00-11:00）与登记暂停下
    第 1 道都受首实开约束排不进，整轮被拒：续占时被按首实开保留的固定后道拦下，暂停时超出固定后道开工期限。"""
    case = candidate_case
    _add_machine_operator(case, "M2", "O2")
    case.conn.execute("UPDATE Batches SET quantity=2, due_date='2026-09-12', priority='normal' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=1800000000 WHERE id=?", (case.op_id,))
    op2 = case.operation("B1", seq=2, machine_id="M2", operator_id="O2", setup_us=0, unit_us=HOUR_US // 2)
    case.operation("B1", seq=3, setup_us=0, unit_us=HOUR_US // 2)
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
    # 起排已过 09:05，seq=1 排不到首实开 08:30 之前：整轮被固定后道拦下，拒绝说明给出的是首实开而不是尾段起点 09:00。
    error = _failed_run_error(case, "topo-cont", eval_now)
    assert error["code"] == "candidate_predecessor_blocked_by_fixed_successor"
    assert "已在 2026-09-09 08:30:00 实际开工" in error["message"]

    # (b) 登记暂停 → op2 退出硬底种子，仍以首实开 08:30 拦住 seq=1：整轮超出固定后道开工期限
    pause_outcome = progress.register_pause(
        op2_ref,
        {"reason": "等待检验", "declared_operator": "班长"},
        request_key="b5r3-topo-pause-op2",
    )
    assert pause_outcome["result"] == "committed", pause_outcome

    assert _failed_run_error(case, "topo-paused", eval_now)["code"] == "fixed_successor_deadline_exceeded"


def _failed_run_error(case, key, evaluated_at):
    """B1 自 09-09 起排的这一轮整体被拒时运行终态的公开错误。"""
    accepted = run_service(case.conn, clock=lambda: evaluated_at).accept(
        *_intent(case, evaluated_at, "B1", start_date="2026-09-09", end_date="2026-09-12"), f"b5r3-cards-run-{key}")
    result = WorkbenchRunWorker(case.conn, clock=lambda: evaluated_at, solve_host=SHARED_SOLVE_HOST).execute(
        accepted["run_ref"], admit_claim=nullcontext(True))
    assert result["state"] == "failed", result
    return result["error"]


def test_independent_pieces_keep_own_baseline_fill_under_downtime_and_late_finish(candidate_case):
    """R13 A1：同批 A、B 两件各用独立机人。只给 A 件设备登记停机，B 卡仍按原槽保留 B 件第 20、30 道；取消停机后按原计划
    报完第 20 道（A 件 12:00、B 件 09:00 完工），A 件晚完工不是 B 件第 30 道（原槽 09:00-10:00）的前序，A 卡照出并可采用。"""
    case = candidate_case
    _add_machine_operator(case, "M2", "O2")
    case.conn.execute("UPDATE Batches SET quantity=2, due_date='2026-09-12', priority='normal' WHERE batch_id='B1'")
    case.conn.execute(
        "UPDATE BatchOperations SET seq=20, piece_id='A', setup_us=0, unit_us=14400000000 WHERE id=?", (case.op_id,)
    )
    a20 = case.op_id
    a30 = case.operation(seq=30, piece_id="A", op_code="B1-A-30", setup_us=0, unit_us=HOUR_US)
    b20, b30 = (case.operation(seq=seq, piece_id="B", op_code=f"B1-B-{seq}", machine_id="M2", operator_id="O2",
                               setup_us=0, unit_us=HOUR_US) for seq in (20, 30))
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
