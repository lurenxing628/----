"""真实执行事实经当前 worker 与采用路径保持不变。"""

from contextlib import nullcontext
from datetime import date, datetime

from core.models.operation_execution_scope import OperationExecutionScope
from core.services.scheduler.execution.execution_fact_provider import ExecutionFactProvider
from core.services.scheduler.execution.execution_ledger_adapter import (
    ledger_read_snapshot,
    operation_ledger_revision,
)
from core.services.scheduler.execution.execution_ledger_guard import ensure_ledger_execution_schedulable
from core.services.workbench.run.input import prepare_solver_input
from core.services.workbench.run.preflight import PreflightService
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.shared.local_datetime import us_to_iso
from tests.workbench.execution_ledger_support import ledger_case as ledger_fixture  # noqa: F401
from tests.workbench.field_workspace_support import FieldAPI
from tests.workbench.run_candidate_adoption_support import INTENT, preview, service
from tests.workbench.run_candidate_support import candidate_case as candidate_fixture  # noqa: F401
from tests.workbench.run_candidate_support import compute
from tests.workbench.run_compute_support import prepare_run_input
from tests.workbench.scheduler_execution_ledger_support import formal_rows, read_facts


def test_incomplete_report_can_be_supplemented_and_used_by_real_replan(candidate_case):
    case = candidate_case
    _, refs = compute(case)
    adopted = service(case.conn).adopt(refs[0], preview(case, refs[0]), "first-adoption-001", INTENT)
    version = adopted["data"]["official_plan"]["version"]
    api = FieldAPI(case)
    api.create({"actual_start": "2026-09-09T08:00:00", "actual_end": "2026-09-09T10:00:00",
                "actual_machine_ref": case.ref("machine", "M1"),
                "actual_operator_ref": case.ref("operator", "O1")}, api.task())
    case.batch("B2")
    case.operation("B2")
    case.conn.commit()
    blockers = PreflightService(case.conn).evaluate_input(case.settings("B1", "B2"), material_day=date.today().isoformat()).data["blockers"]
    assert [row["code"] for row in blockers] == ["execution_review_required"]
    original = formal_rows(case.conn)["Schedule"]
    record = api.task()["execution"]["reports"][0]
    case.command("supplement", record["report_ref"], {
        "original_revision_ref": record["revision_ref"],
        "reason": "保留原实际，补齐完工数量与有效工时",
        "completed_quantity": 3,
        "effective_processing_hours": 1.5,
    })
    assert api.task()["execution"]["data_quality"] == "complete"
    ensure_ledger_execution_schedulable(read_facts(case.conn, version))
    accepted = case.accept(key="supplement-replan-001", settings=case.settings("B1", "B2"))
    result = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert result["state"] == "complete" and result["candidates"]
    tasks = [
        dict(row)
        for row in case.conn.execute(
            "SELECT op_id, source, machine_id, operator_id, start_us, end_us, locked "
            "FROM WorkbenchRunCandidateTasks WHERE candidate_ref=?",
            (result["candidates"][0]["candidate_ref"],),
        )
    ]
    actual = next(row for row in tasks if row["op_id"] == case.op_id)
    assert (us_to_iso(actual["start_us"]), us_to_iso(actual["end_us"])) == ("2026-09-09T08:00:00", "2026-09-09T10:00:00")
    assert formal_rows(case.conn)["Schedule"] == original


def test_ledger_state_revision_depends_only_on_operation_own_reports(candidate_case):
    """实绩种子 state_revision 推迟至 prepare_solver_input 按需生成，且仅由本工序有效报工与归约事实决定。"""
    case = candidate_case
    case.operation("B1", seq=2)
    case.batch("B2")
    other_op = case.operation("B2")
    case.conn.commit()
    _, refs = compute(case, settings=case.settings("B1", "B2"))
    adopted = service(case.conn).adopt(refs[0], preview(case, refs[0]), "rev-first-adoption-001", INTENT)
    version = adopted["data"]["official_plan"]["version"]
    created = case.command(
        "create",
        case.task(version, case.op_id),
        {
            "actual_start": "2026-09-09T08:00:00",
            "actual_end": "2026-09-09T10:00:00",
            "completed_quantity": 3,
            "effective_processing_hours": 1.5,
            "actual_machine_ref": case.ref("machine", "M1"),
            "actual_operator_ref": case.ref("operator", "O1"),
        },
    )
    report = created["data"]["rows"][0]

    # 适配器不再提前给未进入求解的工序计算 SHA-256。
    schedule_id = case.conn.execute(
        "SELECT id FROM Schedule WHERE version=? AND op_id=?", (version, case.op_id)
    ).fetchone()[0]
    scope = OperationExecutionScope.from_values(
        schedule_version=version, schedule_id=schedule_id, op_id=case.op_id, batch_id="B1"
    )
    with ledger_read_snapshot(case.conn) as ledger_scope:
        projected = ledger_scope.reader.project_operation_map(ledger_scope, [report["operation_ref"]])
        adapted = ExecutionFactProvider(ledger=ledger_scope).facts_by_scope([scope], execution_projections=projected)
    assert ":ledger:" not in adapted[scope].state_revision
    expected_rev = operation_ledger_revision(projected.by_ref[report["operation_ref"]], adapted[scope])
    assert ":ledger:" in expected_rev

    def solver_seed_revision() -> str:
        settings = case.settings("B1", "B2")
        business = prepare_run_input(case.conn, settings, case.projections("B1", "B2"))
        # 业务准备阶段尚未给实绩种子算哈希，真正进入求解输入时按需生成一次。
        raw_seed = next(row for row in business.seeds.seed_results if row["op_id"] == case.op_id)
        assert ":ledger:" not in raw_seed["state_revision"]
        solver_input = prepare_solver_input(business)
        stamped = next(row for row in solver_input.seeds.seed_results if row["op_id"] == case.op_id)
        return stamped["state_revision"]

    first_rev = solver_seed_revision()
    assert first_rev == expected_rev

    # 其他批次真实报工推进全局发号时钟时，不改变本工序求解种子的 state_revision。
    clock_before = case.conn.execute(
        "SELECT next_report_no FROM WorkbenchExecutionLedgerClock WHERE singleton=1"
    ).fetchone()[0]
    case.command(
        "create",
        case.task(version, other_op),
        {
            "actual_start": "2026-09-09T10:30:00",
            "actual_end": "2026-09-09T11:30:00",
            "completed_quantity": 3,
            "effective_processing_hours": 1.0,
            "actual_machine_ref": case.ref("machine", "M1"),
            "actual_operator_ref": case.ref("operator", "O1"),
        },
    )
    clock_after = case.conn.execute(
        "SELECT next_report_no FROM WorkbenchExecutionLedgerClock WHERE singleton=1"
    ).fetchone()[0]
    assert clock_after == clock_before + 1
    assert solver_seed_revision() == first_rev

    # 更正本工序自身报工后，本工序求解种子的 state_revision 随之更新。
    case.command(
        "correct",
        report["report_ref"],
        {
            "original_revision_ref": report["revision_ref"],
            "reason": "更新本工序实绩工时",
            "effective_processing_hours": 2.0,
        },
    )
    assert solver_seed_revision() != first_rev
