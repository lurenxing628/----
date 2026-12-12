"""真实执行事实经当前 worker 与采用路径保持不变。"""

from contextlib import nullcontext
from datetime import date, datetime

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
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.field_workspace_support import FieldAPI
from tests.workbench.run_candidate_adoption_support import INTENT, preview, service
from tests.workbench.run_candidate_support import candidate_case as candidate_fixture  # noqa: F401
from tests.workbench.run_candidate_support import compute
from tests.workbench.run_compute_support import prepare_run_input
from tests.workbench.scheduler_execution_ledger_support import formal_rows, operation_rows, plan_rows, read_facts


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
    blockers = PreflightService(case.conn).evaluate_input(
        case.settings("B1", "B2"), material_day=date.today().isoformat(), evaluated_at=datetime(2026, 9, 10, 12)
    ).data["blockers"]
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
            "SELECT op_id, source, machine_id, operator_id, start_us, end_us, retention_reason "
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
    plan_row = plan_rows(case.conn, version)[case.op_id]
    operations = operation_rows(case.conn)
    with ledger_read_snapshot(case.conn) as ledger_scope:
        projected = ledger_scope.reader.project_operation_map(ledger_scope, [report["operation_ref"]])
        adapted = ExecutionFactProvider(ledger=ledger_scope).facts_by_op_id_for_plan_rows(
            {case.op_id: plan_row},
            operations=operations,
            execution_projections=projected,
            evaluated_at=datetime(2026, 9, 10, 12),
        )
    assert ":ledger:" not in adapted[case.op_id].state_revision
    expected_rev = operation_ledger_revision(projected.by_ref[report["operation_ref"]], adapted[case.op_id])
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


def test_lunch_gap_between_two_reports_seeds_both_segments_and_frees_the_gap(candidate_case):
    """自制工序午休前后分两段报完工：两段之间留空能沿用成重排种子，种子带两段实占，空隙里排得进别的单。"""
    case = candidate_case
    case.batch("B2")
    other = case.operation("B2")
    case.conn.commit()
    _, refs = compute(case, settings=case.settings("B1", "B2"))
    adopted = service(case.conn).adopt(refs[0], preview(case, refs[0]), "gap-first-adoption-001", INTENT)
    version = adopted["data"]["official_plan"]["version"]
    task = case.task(version, case.op_id)
    for quantity, start, end in ((1, "2026-09-09T08:00:00", "2026-09-09T10:00:00"),
                                 (2, "2026-09-09T13:00:00", "2026-09-09T14:00:00")):
        created = case.command("create", task, case.values(
            quantity, actual_start=start, actual_end=end, effective_processing_hours=1))
        assert created["result"] == "committed"
    assert read_facts(case.conn, version)[case.op_id].execution_protection_reasons == ()

    business = prepare_run_input(case.conn, case.settings("B1", "B2"), case.projections("B1", "B2"))
    seed = next(row for row in business.seeds.seed_results if row["op_id"] == case.op_id)
    assert seed["_resource_segments"] == (
        (datetime(2026, 9, 9, 8), datetime(2026, 9, 9, 10), "M1", "O1"),
        (datetime(2026, 9, 9, 13), datetime(2026, 9, 9, 14), "M1", "O1"),
    )
    accepted = case.accept(key="gap-replan-request-001", settings=case.settings("B1", "B2"))
    result = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert result["state"] == "complete" and result["candidates"]
    tasks = {
        row["op_id"]: (us_to_iso(row["start_us"]), us_to_iso(row["end_us"]))
        for row in case.conn.execute(
            "SELECT op_id, start_us, end_us FROM WorkbenchRunCandidateTasks WHERE candidate_ref=?",
            (result["candidates"][0]["candidate_ref"],),
        )
    }
    assert tasks[case.op_id] == ("2026-09-09T08:00:00", "2026-09-09T14:00:00")
    assert tasks[other] == ("2026-09-09T10:00:00", "2026-09-09T10:45:00")


def test_external_operation_reported_in_two_segments_with_a_gap_can_seed_a_replan(ledger_case):
    """外协工序分两次回厂报完工、只填起止与数量：两段之间留空，台账完工、资料完整，重排时能沿用成种子。"""
    case = ledger_case
    conn = case.conn
    conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('T_EXT','热处理','external')")
    conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','外协一厂')")
    ext_op_id = conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,supplier_id,ext_days) "
        "VALUES ('OP_EXT','B1',2,'T_EXT','热处理','external','S1',2)"
    ).lastrowid
    publish_official_plan(conn, 2, [{"op_id": ext_op_id, "machine_id": None, "operator_id": None,
                                     "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-11T08:00:00"}])
    conn.commit()
    task = case.task(2, ext_op_id)
    for quantity, start, end in ((4, "2026-09-09T08:00:00", "2026-09-09T10:00:00"),
                                 (6, "2026-09-09T13:00:00", "2026-09-09T14:00:00")):
        created = case.command("create", task, {"actual_start": start, "actual_end": end, "completed_quantity": quantity})
        assert created["result"] == "committed"
    fact = read_facts(conn, 2)[ext_op_id]
    assert (fact.ledger_execution_state, fact.execution_protection_reasons) == ("complete", ())


def test_point_work_reported_at_two_instants_still_cannot_seed_a_replan(ledger_case):
    """准备与单件工时都是 0 的工序，报工是点事件：分在两个时刻仍判时段不能表示，不能当成占满中间一段的种子；
    更正到同一时刻后放行。"""
    case = ledger_case
    task = case.task(1, case.op_id)
    for quantity, at in ((4, "2026-09-09T09:00:00"), (6, "2026-09-09T13:00:00")):
        created = case.command("create", task, case.values(
            quantity, actual_start=at, actual_end=at, effective_processing_hours=0))
    fact = read_facts(case.conn)[case.op_id]
    assert fact.ledger_execution_state == "complete"
    assert fact.execution_protection_reasons == ("execution_ledger_intervals_not_representable",)
    later = created["data"]["rows"][0]
    case.command("correct", later["report_ref"], {
        "original_revision_ref": later["revision_ref"], "reason": "按现场记录改到同一时刻",
        "actual_start": "2026-09-09T09:00:00", "actual_end": "2026-09-09T09:00:00"})
    assert read_facts(case.conn)[case.op_id].execution_protection_reasons == ()


def test_point_report_outside_the_timed_reports_of_point_work_cannot_seed_a_replan(ledger_case):
    """零工时工序既有占时段的报工、又有点报工：点报工落在报工时段之外时不能当成种子；更正到时段之内后放行。"""
    case = ledger_case
    task = case.task(1, case.op_id)
    case.command("create", task, case.values(4, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T09:00:00",
                                             effective_processing_hours=0))
    point = case.command("create", task, case.values(6, actual_start="2026-09-09T10:00:00",
                                                     actual_end="2026-09-09T10:00:00",
                                                     effective_processing_hours=0))["data"]["rows"][0]
    fact = read_facts(case.conn)[case.op_id]
    assert fact.ledger_execution_state == "complete"
    assert fact.execution_protection_reasons == ("execution_ledger_intervals_not_representable",)
    case.command("correct", point["report_ref"], {
        "original_revision_ref": point["revision_ref"], "reason": "按现场记录改到加工时段内",
        "actual_start": "2026-09-09T08:30:00", "actual_end": "2026-09-09T08:30:00"})
    assert read_facts(case.conn)[case.op_id].execution_protection_reasons == ()
