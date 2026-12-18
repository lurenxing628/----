"""计算入口级业务场景的共用造数与读取。

小库（``candidate_case``）上先经公开服务链排一版并正式采用（底盘），再用公开写入口登记报工、暂停、预计完工、钉死与物料，
最后按 worker 同一条受理归档链调计算入口（``run_compute_support.compute_run`` → ``compute_candidate_run``，宿主是
``SHARED_SOLVE_HOST``）。断言只读计算入口交出的公开业务事实：候选（策略卡角色、来源、安排行、失败明细）、选择结果里的
策略卡说明、保存的共同优化过程，以及整轮被拒时的业务拒绝（``CandidateRunInputError`` 的码、文案与明细）。
"""

from contextlib import nullcontext
from datetime import date, datetime
from typing import Any, Dict, Optional, Set

import pytest

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_batch_material import normalize_material_changes
from core.models.workbench_run_compute import CandidateRunComputation, CandidateRunInputError, ComputedCandidate
from core.services.workbench.batch.facts import BatchFacts
from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
from core.services.workbench.batch.pinning import WorkbenchBatchPinService
from core.services.workbench.batch.scope import BatchFactScope
from core.services.workbench.execution.production_report import WorkbenchProductionReportService
from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
from core.services.workbench.run.preflight import PreflightService
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.shared.local_datetime import datetime_to_us
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.identity_metadata_support import insert_row
from tests.workbench.run_candidate_adoption_support import INTENT
from tests.workbench.run_candidate_adoption_support import service as adoption_service
from tests.workbench.run_compute_support import compute_run, selected_candidate
from tests.workbench.run_jobs_support import service as run_service
from web.routes.workbench.preflight import admit_preflight_input_token, issue_preflight_input_token

#: 小库默认的计算时刻：09-09 班前（班次 08:00～16:00）。
RUN_NOW = datetime(2026, 9, 9, 7)
INSERT_ONLY, RUSH, GLOBAL = "insert_only", "rush_minimal_shift", "global_reoptimize"


def add_machine_operator(case, machine_id: str, operator_id: str, *, op_type_id: str = "T1") -> None:
    """一台能做 ``op_type_id`` 的设备与一名主授权在它上面、会这个工种的人员。"""
    case.conn.execute("INSERT INTO Machines(machine_id,name,status) VALUES (?,?,'active')",
                      (machine_id, f"设备{machine_id}"))
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES (?,?)", (machine_id, op_type_id))
    case.conn.execute("INSERT INTO Operators(operator_id,name,status) VALUES (?,?,'active')",
                      (operator_id, f"人员{operator_id}"))
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id,is_primary,skill_level) "
                      "VALUES (?,?,'yes','normal')", (operator_id, machine_id))
    case.conn.execute("INSERT INTO WorkbenchOperatorProfiles(operator_id,skills_declared) VALUES (?,1)", (operator_id,))
    case.conn.execute("INSERT INTO OperatorSkill(operator_id,op_type_id,skill_level,is_primary) "
                      "VALUES (?,?,'normal','yes')", (operator_id, op_type_id))


def _preflight(case, batches, settings, evaluated_at: datetime):
    """排产检查放行的这次排产输入：有效范围（手选 ∪ 在用底盘批次）已写回 ``batch_refs``。"""
    prepared = PreflightService(case.conn).evaluate_input(
        case.settings(*batches, **settings), material_day=date.today().isoformat(), evaluated_at=evaluated_at)
    assert prepared.data["blockers"] == [], prepared.data["blockers"]
    return prepared


def publish_first_candidate(case, key: str, *batches: str, evaluated_at: datetime = RUN_NOW, **settings) -> None:
    """经预检、受理、worker 计算排一版，并把它的第一个候选正式采用（之后的计算以它为底盘）。"""
    input_ref = issue_preflight_input_token(_preflight(case, batches, settings, evaluated_at))[0]
    runs = run_service(case.conn, clock=lambda: evaluated_at)
    preview = runs.preview(admit_preflight_input_token(input_ref), now=evaluated_at)
    accepted = runs.accept(input_ref, preview["write_context"]["write_token"], f"compute-business-run-{key}")
    result = WorkbenchRunWorker(case.conn, clock=lambda: evaluated_at, solve_host=SHARED_SOLVE_HOST).execute(
        accepted["run_ref"], admit_claim=nullcontext(True))
    assert result["state"] in ("complete", "partial"), result
    adopter = adoption_service(case.conn, clock=lambda: evaluated_at)
    candidate_ref = result["candidates"][0]["candidate_ref"]
    checked = adopter.preview(candidate_ref)
    assert checked["validation"]["can_adopt"] is True, checked
    outcome = adopter.adopt(candidate_ref, checked["write_context"]["write_token"],
                            f"compute-business-adopt-{key}", INTENT)
    assert outcome["result"] == "committed", outcome


def operation_ref(conn, op_id: int) -> str:
    return conn.execute("SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?",
                        (str(op_id),)).fetchone()[0]


def report(case, op_id: int, *, at: datetime, start: str, end, quantity: int = 1, machine: str = "M1",
           operator: str = "O1", hours: float = 0.5) -> None:
    """``at`` 时刻经现场报工登记一条报工（``end`` 为 None 是还开着的报工）。"""
    case.writer = WorkbenchProductionReportService(case.conn, clock=lambda: at, actor_provider=lambda: "local-os-user")
    outcome = case.command("create", case.task(1, op_id), case.values(
        quantity, actual_start=start, actual_end=end, effective_processing_hours=hours,
        actual_machine_ref=case.ref("machine", machine), actual_operator_ref=case.ref("operator", operator)))
    assert outcome["result"] == "committed", outcome


def pause(case, op_id: int, *, at: datetime, key: str) -> None:
    outcome = WorkbenchExecutionProgressService(case.conn, clock=lambda: at).register_pause(
        operation_ref(case.conn, op_id), {"reason": "等待检验", "declared_operator": "班长"}, request_key=f"compute-business-pause-{key}")
    assert outcome["result"] == "committed", outcome


def finish_estimate(case, op_id: int, *, at: datetime, finish: str, key: str) -> None:
    outcome = WorkbenchExecutionProgressService(case.conn, clock=lambda: at).set_finish_estimate(
        operation_ref(case.conn, op_id), {"estimated_finish_at": finish, "declared_operator": "班长"},
        request_key=f"compute-business-eta-{key}")
    assert outcome["result"] == "committed", outcome


def pin(case, batch: str, *, key: str) -> None:
    outcome = WorkbenchBatchPinService(case.conn).set_pin(case.ref("batch", batch), {"pinned": True},
                                                   request_key=f"compute-business-pin-{key}")
    assert outcome["result"] == "committed", outcome


def downtime(case, machine: str, start: datetime, end: datetime) -> None:
    insert_row(case.conn, "MachineDowntimes", dict(
        machine_id=machine, scope_type="machine", scope_value=machine, start_time=start.strftime("%Y-%m-%d %H:%M:%S"),
        end_time=end.strftime("%Y-%m-%d %H:%M:%S"), start_us=datetime_to_us(start), end_us=datetime_to_us(end),
        reason_code="maintenance", status="active"))


def material_requirement(case, batch: str, op_id: int, quantity: int, arrivals) -> None:
    """批次 ``batch`` 的工序 ``op_id`` 经公开物料维护登记一项需 ``quantity`` 件、现有量为 0 的钢材，``arrivals`` 是
    (到料日, 件数)；没有到料就是一直等料。"""
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('STEEL','钢材','件')")
    case.conn.commit()
    with TransactionManager(case.conn).transaction():
        batch_ref = case.ref("batch", batch)
        scope = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat()), command=True,
                               mode="single_instance", target_ref=batch_ref)
        WorkbenchBatchMaterialService(case.conn).apply_normalized(scope, batch_ref, normalize_material_changes({
            "removed_keys": [], "rows": [{
                "row_key": None, "material_ref": case.ref("material", "STEEL"), "required_quantity": quantity,
                "available_quantity": 0, "operation_ref": operation_ref(case.conn, op_id),
                "arrivals": [{"arrival_date": day, "quantity": count} for day, count in arrivals]}]}))


def compute(case, *batches: str, evaluated_at: datetime = RUN_NOW, **settings) -> CandidateRunComputation:
    """排产检查放行后，按 worker 的受理归档链对所选批次算一次候选（排产窗口与策略按 ``settings`` 覆盖小库默认值）。"""
    prepared = _preflight(case, batches, settings, evaluated_at)
    return compute_run(case.conn, prepared.run_input.settings, prepared.execution_projections,
                       evaluated_at=evaluated_at)


def rejected(case, *batches: str, evaluated_at: datetime = RUN_NOW, **settings) -> CandidateRunInputError:
    """整轮没有可发布候选时计算入口交出的业务拒绝。"""
    with pytest.raises(CandidateRunInputError) as caught:
        compute(case, *batches, evaluated_at=evaluated_at, **settings)
    return caught.value


def cards_by_role(result: CandidateRunComputation) -> Dict[str, ComputedCandidate]:
    """有底盘时发布的策略卡候选（角色 → 候选）；被拒或不可用的卡不在其中。"""
    cards = {candidate.strategy_role: candidate for candidate in result.candidates}
    assert None not in cards, "无底盘的业务代表候选没有策略卡角色"
    return cards


def strategy_cards(result: CandidateRunComputation) -> Dict[str, Any]:
    return result.selection["strategy_cards"]


def placed(candidate: ComputedCandidate) -> Dict[int, Any]:
    """候选的安排行（工序编号 → 行）：含保留与新排。"""
    return {row.op_id: row for row in candidate.payload.schedule_rows}


def seed_sources(candidate: ComputedCandidate) -> Dict[int, Optional[str]]:
    """候选各安排行的保留来源（工序编号 → 来源；本卡新排的行为 None）。"""
    return {row["op_id"]: row["seed_source"] for row in candidate.artifact["results"]}


def retained_fills(candidate: ComputedCandidate) -> Set[int]:
    """候选沿用的底盘原安排工序。"""
    return {op_id for op_id, source in seed_sources(candidate).items() if source == "baseline_fill"}


def recommended(result: CandidateRunComputation) -> ComputedCandidate:
    return selected_candidate(result)


def failures(candidate: ComputedCandidate) -> Dict[int, Dict[str, Any]]:
    """候选失败明细（含求解前隔离）：工序编号 → 明细。"""
    return {detail["op_id"]: detail for detail in candidate.artifact["summary"]["failure_details"]}


def inactive_shift_operator(case, operator_id: str, *, machine_id: str = "M1", profile_id: str) -> None:
    """一名授权在 ``machine_id`` 上、关联已停用轮班档且没有个人日历的人员（视界内没有工作班段）。"""
    case.conn.execute("INSERT INTO Operators(operator_id,name,status) VALUES (?,?,'active')", (operator_id, operator_id))
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES (?,?)", (operator_id, machine_id))
    case.conn.execute("INSERT INTO WorkbenchShiftProfiles(profile_id,name,anchor_date,cycle_days,status) "
                      "VALUES (?,?,'2026-09-07',1,'inactive')", (profile_id, f"已停用班次{profile_id}"))
    case.conn.execute("INSERT INTO WorkbenchShiftPatternDays(profile_id,day_offset,is_rest,periods_json) "
                      "VALUES (?,0,0,'[{\"start\":\"08:00\",\"end\":\"16:00\",\"day_offset\":0}]')",
                      (profile_id,))
    case.conn.execute("INSERT INTO WorkbenchOperatorProfiles(operator_id,shift_profile_id,skills_declared) "
                      "VALUES (?,?,0)", (operator_id, profile_id))
