"""Atomic receipts, original-intent replay, correction history and dry-run batches."""

import re
import sqlite3
from datetime import datetime

import pytest

from core.models.workbench_command import WorkbenchCommandRejected
from core.services.execution.ledger_reader import project_loaded_operation
from data.repositories.workbench_execution_report_repo import WorkbenchExecutionReportRepository
from tests.workbench.execution_ledger_support import all_rows
from tests.workbench.execution_ledger_support import ledger_case as ledger_fixture  # noqa: F401
from tests.workbench.template_lineage_support import lineage_case as lineage_fixture  # noqa: F401


def test_correct_keeps_stable_number_and_every_original_value(ledger_case):
    case = ledger_case
    task = case.task(1, case.op_id)
    saved = case.command("create", task, case.values(4, remark="original"))["data"]["rows"][0]
    original = case.report_projection(saved["report_ref"])
    payload = {"completed_quantity": 6, "remark": "corrected", "original_revision_ref": original.revision_ref,
               "reason": "Checked counter", "declared_operator": "declared-foreman"}
    case.command("correct", original.report_ref, payload)
    result = case.report_projection(original.report_ref)
    assert result.report_no == original.report_no and result.report_ref == original.report_ref
    assert result.completed_quantity == 6
    history = case.report_history(original.report_ref)["correction_history"]
    assert history[0]["after"]["completed_quantity"] == 4
    assert history[1]["before"]["remark"] == "original"
    assert history[1]["reason"] == "Checked counter"
    assert result.local_operator == "local-os-user" and result.declared_operator == "declared-foreman"
    with pytest.raises(WorkbenchCommandRejected) as error:
        case.command("correct", original.report_ref, payload)
    assert error.value.code == "stale_write"


@pytest.mark.parametrize(("field", "value"), [("actual_start", "２０２６-09-09T08:00:00"),
                                              ("actual_end", "2026-09-09T10:0０:00")])
def test_full_width_digits_in_report_times_are_rejected_as_invalid_input(ledger_case, field, value):
    """全角年份或全角分钟在准入就按格式不对拒绝（422），不会存进去再在读取时炸成 500。"""
    case = ledger_case
    before = all_rows(case.conn)
    with pytest.raises(WorkbenchCommandRejected) as error:
        case.command("create", case.task(1, case.op_id), case.values(1, **{field: value}))
    assert (error.value.code, error.value.status, error.value.fields) == ("invalid_input", 422, (field,))
    assert all_rows(case.conn) == before


@pytest.mark.parametrize("payload", [{"remark": "只写了备注"},
                                     {"source": "excel", "report_no": "BG-NEW-0001", "remark": "只写了备注"}],
                         ids=["manual", "excel-new-number"])
def test_new_report_without_actual_data_is_rejected(ledger_case, payload):
    """只带备注的 Excel 行只能补到已有单号上；单号是新的就是真新增，和表单新增一样至少要有一项实际数据。"""
    case = ledger_case
    before = all_rows(case.conn)
    with pytest.raises(WorkbenchCommandRejected) as error:
        case.command("create", case.task(1, case.op_id), payload)
    assert (error.value.code, error.value.status, str(error.value)) == ("invalid_input", 422, "报工至少要填一项实际数据。")
    assert all_rows(case.conn) == before


def test_manual_new_report_with_only_an_actual_machine_is_accepted(ledger_case):
    """表单里的设备人员是现场明确选的，单填设备也算实际数据；只有 Excel 不认模板预填的设备人员。"""
    case = ledger_case
    machine = case.ref("machine", "M1")
    saved = case.command("create", case.task(1, case.op_id), {"actual_machine_ref": machine})["data"]["rows"][0]
    report = case.report_projection(saved["report_ref"])
    assert (report.actual_machine_ref, report.completed_quantity, report.actual_start) == (machine, None, None)


def test_correction_allows_late_finish_without_downstream_actuals_and_rejects_after_downstream_actual_start(ledger_case):
    """本版后建报工在后道零实际报工时更正晚于后道旧计划起点正常放行；后道录有实际开工后，与实际开工相等交接放行、晚于则 409 拦下并附带正式安排。"""
    from tests.workbench.execution_ledger_support import END, START, publish_official_plan

    case = ledger_case
    downstream = case.op("OP2", seq=2)
    publish_official_plan(case.conn, 2, [
        {"op_id": case.op_id, "machine_id": "M1", "operator_id": "O1", "start_time": START, "end_time": END},
        {"op_id": downstream, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T11:00:00", "end_time": "2026-09-09T12:00:00"},
    ])
    case.conn.commit()
    saved = case.command("create", case.task(2, case.op_id), case.values(10))["data"]["rows"][0]
    late_without_actuals = case.command("correct", saved["report_ref"], {
        "original_revision_ref": saved["revision_ref"], "actual_end": "2026-09-09T11:30:00", "reason": "无后道实绩放行"})
    assert late_without_actuals["result"] == "committed"

    restored = case.command("correct", saved["report_ref"], {
        "original_revision_ref": late_without_actuals["data"]["rows"][0]["revision_ref"],
        "actual_end": END, "reason": "恢复原完工时刻"})
    assert restored["result"] == "committed"
    case.command("create", case.task(2, downstream), case.values(
        5, actual_start="2026-09-09T11:30:00", actual_end="2026-09-09T12:00:00", effective_processing_hours=0.5))

    touching = case.command("correct", saved["report_ref"], {
        "original_revision_ref": restored["data"]["rows"][0]["revision_ref"],
        "actual_end": "2026-09-09T11:30:00", "reason": "与后道实际开工平接"})
    assert touching["result"] == "committed"
    with pytest.raises(WorkbenchCommandRejected) as error:
        case.command("correct", saved["report_ref"], {
            "original_revision_ref": touching["data"]["rows"][0]["revision_ref"],
            "actual_end": "2026-09-09T11:45:00", "reason": "晚于后道实际开工"})
    assert error.value.code == "constraint_conflict"
    (conflict,) = error.value.conflicts
    assert (conflict["code"], conflict["operation_code"]) == ("downstream_time_conflict", "OP2")
    assert conflict["plan"] == {"plan_ref": case.plan_ref(2), "task_ref": case.task(2, downstream), "version": 2,
                                "start": "2026-09-09T11:00:00", "end": "2026-09-09T12:00:00"}


def test_mid_mutation_exception_rolls_back_report_revision_clock_and_receipt(ledger_case, monkeypatch):
    case = ledger_case
    before = all_rows(case.conn)
    original = WorkbenchExecutionReportRepository.append_many

    def fail(self, rows, *, request_key):
        original(self, rows, request_key=request_key)
        raise RuntimeError("injected after append")

    monkeypatch.setattr(WorkbenchExecutionReportRepository, "append_many", fail)
    with pytest.raises(WorkbenchCommandRejected) as not_saved:
        case.command("create", case.task(1, case.op_id), case.values(1), key="ledger-rollback-000001")
    assert not_saved.value.code == "storage_failure"
    assert all_rows(case.conn) == before
    assert case.writer.commands.repo.get("ledger-rollback-000001") is None


def test_report_preparation_batches_relatives_and_shares_unchanged_facts(ledger_case, monkeypatch):
    from data.repositories.workbench_execution_repo import WorkbenchExecutionRepository

    case = ledger_case
    middle, last = case.op("OP2", seq=2), case.op("OP3", seq=3)
    case.plan(2, [case.op_id, middle, last])
    task = case.task(2, middle)
    case.command("create", task, case.values(1))
    read_groups, plans = [], []
    original_read = WorkbenchExecutionRepository.reports
    original_plan = case.writer.ledger.current_plan_provider

    def reports(repo, refs, limit):
        read_groups.append(set(refs))
        return original_read(repo, refs, limit)

    def plan(conn):
        plans.append(True)
        return original_plan(conn)

    monkeypatch.setattr(WorkbenchExecutionRepository, "reports", reports)
    monkeypatch.setattr(case.writer.ledger, "current_plan_provider", plan)
    task_op_ref = case.conn.execute("SELECT operation_ref FROM Schedule WHERE task_ref=?", (task,)).fetchone()[0]
    with case.writer.ledger.read_snapshot() as ledger_scope:
        before = case.writer.ledger.load(ledger_scope, [task_op_ref])["reports"][task_op_ref]
        preparation = case.writer.prepare_batch_in_scope(
            ledger_scope,
            [{"action": "create", "ref": task, "payload": case.values(
                1, actual_start="2026-09-09T10:00:00", actual_end="2026-09-09T11:00:00", effective_processing_hours=1)}],
            task_operation_refs={task: task_op_ref},
            preloaded_by_number={},
            supplement_targets=[None],
            generated_report_nos=frozenset(),
            parsed_times={},
            before_projections={},
        )
        operation_ref = preparation.operation_refs[0]
        # 批前事实就是读快照里装载的那一份，本批追加的报工不写回它。
        reloaded = case.writer.ledger.load(ledger_scope, [operation_ref])["reports"][operation_ref]
        assert reloaded is before
    assert len(plans) == 1 and len(read_groups) == 2
    assert len(read_groups[0]) == 1 and len(read_groups[1]) == 2 and not read_groups[0] & read_groups[1]
    assert preparation.appended[0]["report_ref"] not in before
    assert [len(chain) for chain in before.values()] == [1]
    # A direct command enters the same scope and reads fresh current facts.
    read_groups.clear()
    case.command("create", task, case.values(
        1, actual_start="2026-09-09T11:00:00", actual_end="2026-09-09T12:00:00", effective_processing_hours=1))
    assert len(plans) == 2 and len(read_groups) == 2


def test_ledger_snapshot_reuses_loaded_facts_and_next_snapshot_refreshes(ledger_case, monkeypatch):
    from data.repositories.workbench_execution_repo import WorkbenchExecutionRepository

    case = ledger_case
    saved = case.command("create", case.task(1, case.op_id), case.values(1))["data"]["rows"][0]
    reads, original = [], WorkbenchExecutionRepository.reports

    def reports(repo, refs, limit):
        reads.append(list(refs))
        return original(repo, refs, limit)

    monkeypatch.setattr(WorkbenchExecutionRepository, "reports", reports)
    with case.ledger.read_snapshot() as scope:
        first = case.ledger.load(scope, [saved["operation_ref"]], comparison_plan_ref=case.plan_ref(1))
        second = case.ledger.load(scope, [saved["operation_ref"]], comparison_plan_ref=case.plan_ref(1))
        assert first["plan"] is second["plan"]
        assert first["reports"][saved["operation_ref"]] is second["reports"][saved["operation_ref"]]
        assert len(reads) == 1
    with case.ledger.read_snapshot() as scope:
        case.ledger.load(scope, [saved["operation_ref"]], comparison_plan_ref=case.plan_ref(1))
    assert len(reads) == 2


def test_report_preparation_chunks_dependencies_across_valid_batch_routes(ledger_case, monkeypatch):
    from core.models.workbench_execution_input import MAX_OPERATIONS
    from data.repositories.workbench_execution_repo import WorkbenchExecutionRepository

    case = ledger_case
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B2','P1',10)")
    second = case.op("B2-OP1", batch="B2")
    case.conn.executemany("""INSERT INTO BatchOperations
        (op_code,batch_id,seq,op_type_id,op_type_name,source,setup_hours,unit_hours)
        VALUES (?,?,?,'T1','Turning','internal',0,0)""",
        [(f"{batch}-OP{seq}", batch, seq) for batch in ("B1", "B2") for seq in range(2, 6002)])
    case.plan(2, [case.op_id, second])
    reads, plans = [], []
    original_read = WorkbenchExecutionRepository.reports
    original_plan = case.writer.ledger.current_plan_provider

    def reports(repo, refs, limit):
        reads.append(set(refs))
        return original_read(repo, refs, limit)

    def plan(conn):
        plans.append(True)
        return original_plan(conn)

    monkeypatch.setattr(WorkbenchExecutionRepository, "reports", reports)
    monkeypatch.setattr(case.writer.ledger, "current_plan_provider", plan)
    task_op_refs = {
        row[0]: row[1]
        for row in case.conn.execute("SELECT task_ref, operation_ref FROM Schedule WHERE version=2").fetchall()
    }
    with case.writer.ledger.read_snapshot() as ledger_scope:
        preparation = case.writer.prepare_batch_in_scope(
            ledger_scope,
            [
                {"action": "create", "ref": case.task(2, op_id), "payload": case.values(1)}
                for op_id in (case.op_id, second)
            ],
            task_operation_refs=task_op_refs,
            preloaded_by_number={},
            supplement_targets=[None, None],
            generated_report_nos=frozenset(),
            parsed_times={},
            before_projections={},
        )

    assert len(preparation.appended) == 2 and len(plans) == 1
    assert len(reads[0]) == 2
    assert [len(group) for group in reads[1:]] == [MAX_OPERATIONS, 12000 - MAX_OPERATIONS]
    assert len(set.union(*reads)) == sum(map(len, reads)) == 12002
    assert case.conn.execute("SELECT count(*) FROM WorkbenchProductionReports").fetchone()[0] == 0


def test_execution_adapter_consumes_one_ledger_plan_task_and_resource_scope(ledger_case, monkeypatch):
    from core.services.scheduler.execution.execution_fact_provider import ExecutionFactProvider
    from data.repositories.workbench_execution_repo import WorkbenchExecutionRepository
    from tests.workbench.scheduler_execution_ledger_support import operation_rows, plan_rows

    case = ledger_case
    saved = case.command('create', case.task(1, case.op_id), case.values(1))['data']['rows'][0]
    rows = plan_rows(case.conn, 1)
    operations = operation_rows(case.conn)
    calls = {'plan': 0, 'tasks': 0, 'archived': 0, 'resources': 0}
    original_plan = case.ledger.current_plan_provider

    def plan(conn):
        calls['plan'] += 1
        return original_plan(conn)

    monkeypatch.setattr(case.ledger, 'current_plan_provider', plan)
    for cls, name, counter in [(WorkbenchExecutionRepository, 'in_use_task_rows', 'tasks'),
            (WorkbenchExecutionRepository, 'archived_task_rows', 'archived'),
            (WorkbenchExecutionRepository, 'resources', 'resources')]:
        original = getattr(cls, name)

        def captured(self, *args, original=original, counter=counter, **kwargs):
            calls[counter] += 1
            return original(self, *args, **kwargs)

        monkeypatch.setattr(cls, name, captured)
    with case.ledger.read_snapshot() as ledger_scope:
        projected = case.ledger.project_operation_map(ledger_scope, [saved['operation_ref']])
        provider = ExecutionFactProvider(ledger=ledger_scope)
        first = provider.facts_by_op_id_for_plan_rows(
            rows, operations=operations, execution_projections=projected, evaluated_at=datetime(2026, 9, 10, 12)
        )
        second = provider.facts_by_op_id_for_plan_rows(
            rows, operations=operations, execution_projections=projected, evaluated_at=datetime(2026, 9, 10, 12)
        )
        assert first == second and first[case.op_id].target_quantity == 10
    assert calls == {'plan': 1, 'tasks': 1, 'archived': 0, 'resources': 1}


def test_execution_adapter_translates_ledger_read_rejection(ledger_case, monkeypatch):
    from core.errors import AppError
    from core.services.execution.ledger_reader import ExecutionLedgerReader
    from core.services.scheduler.execution.execution_fact_provider import ExecutionFactProvider
    from core.services.scheduler.execution.execution_ledger_adapter import ledger_read_snapshot
    from data.repositories.workbench_plan_identity_repo import WorkbenchPlanIdentityRepository
    from tests.workbench.scheduler_execution_ledger_support import operation_rows, plan_rows

    case = ledger_case
    rows = plan_rows(case.conn, 1)
    operations = operation_rows(case.conn)
    operation_ref = WorkbenchPlanIdentityRepository(case.conn).operation_refs_by_ids([case.op_id])[case.op_id]
    with case.ledger.read_snapshot() as initial_scope:
        projected = case.ledger.project_operation_map(initial_scope, [operation_ref])

    def deny(*_args, **_kwargs):
        raise WorkbenchCommandRejected("ledger_read_rejected", "injected ledger read rejection", 409)

    monkeypatch.setattr(ExecutionLedgerReader, "resources", deny)
    with pytest.raises(AppError) as error:
        with ledger_read_snapshot(case.conn) as ledger_scope:
            ExecutionFactProvider(ledger=ledger_scope).facts_by_op_id_for_plan_rows(
                rows, operations=operations, execution_projections=projected, evaluated_at=datetime(2026, 9, 10, 12)
            )
    assert error.value.details == {"reason": "ledger_read_rejected"}


def test_correct_remark_preserves_actual_operator_after_skills_stop_covering_the_work_type(ledger_case):
    case = ledger_case
    task = case.task(1, case.op_id)
    saved = case.command("create", task, case.values(4, remark="original"))["data"]["rows"][0]
    original = case.report_projection(saved["report_ref"])
    # 报工后人员改登记为只会铣削，当前资格已不覆盖车削；只改备注仍原样保留当时的实际人员。
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('T2','Milling','internal')")
    case.conn.execute("INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O1','T2')")
    case.conn.commit()
    payload = {"remark": "remark only", "original_revision_ref": original.revision_ref, "reason": "Add note"}
    outcome = case.command("correct", original.report_ref, payload)
    assert outcome["result"] == "committed"
    assert case.report_projection(original.report_ref).remark == "remark only"


def test_lightweight_execution_projection_skips_history_and_caches_parsed_period(ledger_case, monkeypatch):
    import sqlite3

    from core.services.execution import projection as exec_projection
    from data.repositories import workbench_execution_repo

    case = ledger_case
    task = case.task(1, case.op_id)
    saved = case.command("create", task, case.values(4, effective_processing_hours=0.1, remark="initial"))["data"]["rows"][0]
    case.command(
        "correct",
        saved["report_ref"],
        {
            "original_revision_ref": saved["revision_ref"],
            "effective_processing_hours": 0.1,
            "remark": "revised",
            "reason": "Update note",
        },
    )
    case.command("create", task, case.values(2, effective_processing_hours=0.2, remark="second",
                                             actual_start="2026-09-09T10:00:00", actual_end="2026-09-09T11:00:00"))
    op_ref = saved["operation_ref"]

    state_row = case.conn.execute(
        "SELECT * FROM OperationExecutionStates WHERE operation_ref = ?", (op_ref,)
    ).fetchone()
    assert state_row is not None
    assert state_row["active_report_count"] == 2
    assert state_row["known_completed_quantity"] == 6
    assert state_row["known_effective_hours_text"] == "0.3"
    assert state_row["unknown_hour_count"] == 0

    with pytest.raises(sqlite3.IntegrityError, match="execution report identity is immutable"):
        case.conn.execute(
            "UPDATE WorkbenchProductionReports SET report_no = 'MUTATED' WHERE report_ref = ?",
            (saved["report_ref"],),
        )

    history_calls = []
    orig_history = exec_projection.validated_correction_history
    monkeypatch.setattr(
        exec_projection,
        "validated_correction_history",
        lambda *args, **kwargs: (history_calls.append(True), orig_history(*args, **kwargs))[1],
    )

    with case.ledger.read_snapshot() as scope:
        with monkeypatch.context() as light_ctx:
            light_ctx.setattr(
                workbench_execution_repo,
                "read_stored_json",
                lambda *_: pytest.fail("include_history=False must not parse values_json"),
            )
            light_facts = case.ledger.load(scope, [op_ref], include_history=False)
            light = project_loaded_operation(light_facts, op_ref)
        assert len(light.reports) == 2
        assert [r.revision_count for r in light.reports] == [2, 1]

        # Calling include_history=True on the SAME scope afterwards must still load full revision history.
        full_facts = case.ledger.load(scope, [op_ref], include_history=True)
        full = project_loaded_operation(full_facts, op_ref)
        # Projecting only checks the chains; a detail's public form builds the histories.
        assert history_calls == []
        view = exec_projection.correction_view(full, full_facts["reports"][op_ref])
    assert len(history_calls) == 2
    assert [len(r["correction_history"]) for r in view["reports"]] == [2, 1]
    assert [r.revision_count for r in full.reports] == [2, 1]
    assert [r.to_dict() for r in full.reports] == [r.to_dict() for r in light.reports]

    # Verify actual_period and actual_period_basis cache on ExecutionProjection.
    first_period = exec_projection.actual_period(light)
    first_basis = exec_projection.actual_period_basis(light)
    assert "actual_period" in light.__dict__["_cache"]
    assert "actual_period_basis" in light.__dict__["_cache"]

    assert exec_projection.actual_period(light) is first_period
    assert exec_projection.actual_period_basis(light) is first_basis


def test_ledger_counts_and_quantities_are_typed_by_their_table_checks(ledger_case):
    """报工条数、修订次数与序号、完成数量是单条计数（整数，下限 0 或 1，至多 2**53-1）；已知完成数量是按条累加的合计，
    只要求非负整数。原来的 ``>= 0`` / ``> 0`` 放行文本与小数（数字 < 文本），现在列上的 CHECK 拦住。"""
    case = ledger_case
    case.plan(2, [case.op_id])
    saved = case.command("create", case.task(2, case.op_id), case.values(2))["data"]["rows"][0]
    report, op_ref = saved["report_ref"], saved["operation_ref"]

    def rejected(sql, *params):
        with pytest.raises(sqlite3.IntegrityError, match="CHECK constraint failed"):
            case.conn.execute(sql, params)

    for column in ("active_report_count", "unknown_quantity_count", "unknown_hour_count"):
        for value in (-1, 1.5, "x", 2**53):
            rejected("UPDATE OperationExecutionStates SET " + column + "=? WHERE operation_ref=?", value, op_ref)
        case.conn.execute("UPDATE OperationExecutionStates SET " + column + "=? WHERE operation_ref=?", (2**53 - 1, op_ref))
    for value in (-1, 1.5, "x"):
        rejected("UPDATE OperationExecutionStates SET known_completed_quantity=? WHERE operation_ref=?", value, op_ref)
    case.conn.execute("UPDATE OperationExecutionStates SET known_completed_quantity=? WHERE operation_ref=?", (2**53, op_ref))
    for value in (0, 1.5, "x", 2**53):
        rejected("UPDATE WorkbenchProductionReports SET revision_count=? WHERE report_ref=?", value, report)
    for value in (-1, 1.5, "x", 2**53):
        rejected("UPDATE WorkbenchProductionReports SET completed_quantity=? WHERE report_ref=?", value, report)
    for value in (None, 0, 2**53 - 1):
        case.conn.execute("UPDATE WorkbenchProductionReports SET completed_quantity=? WHERE report_ref=?", (value, report))
    for value in (0, 1.5, "bad-seq"):
        rejected("INSERT INTO WorkbenchProductionReportRevisions(revision_ref, report_ref, sequence, previous_revision_ref, "
                 "action, values_json, reason, local_operator, declared_operator, recorded_at, request_key) "
                 "VALUES (?, ?, ?, ?, 'correct', '{}', 'r', 'op', 'op', '2026-09-09T11:00:00', 'k')",
                 "b" * 48, report, value, saved["revision_ref"])
    case.conn.rollback()


def test_bounded_report_and_void_reads_skip_sql_sort_and_preserve_sql_order(ledger_case, monkeypatch):
    from data.repositories import workbench_execution_repo

    case = ledger_case
    second = case.op("OP2", seq=2)
    case.plan(2, [case.op_id, second])
    first_saved = case.command("create", case.task(2, case.op_id), case.values(2))["data"]["rows"][0]
    case.command(
        "correct",
        first_saved["report_ref"],
        {"original_revision_ref": first_saved["revision_ref"], "completed_quantity": 3, "reason": "Recount"},
    )
    second_saved = case.command("create", case.task(2, second), case.values(1))["data"]["rows"][0]
    case.command(
        "report_void",
        second_saved["report_ref"],
        {"original_revision_ref": second_saved["revision_ref"], "reason": "Voided", "declared_operator": "Foreman"},
    )
    op_refs = [first_saved["operation_ref"], second_saved["operation_ref"]]

    plans = []
    original_fetchall = case.ledger.repo.fetchall

    def explain_fetchall(sql, params=()):
        details = [row[-1] for row in case.conn.execute("EXPLAIN QUERY PLAN " + sql, params)]
        plans.append(details)
        return original_fetchall(sql, params)

    monkeypatch.setattr(case.ledger.repo, "fetchall", explain_fetchall)
    case.ledger.repo.reports(op_refs, 10)
    case.ledger.repo.report_voids(op_refs, 10)
    assert len(plans) == 2
    assert all("USE TEMP B-TREE FOR ORDER BY" not in detail for details in plans for detail in details)

    with monkeypatch.context() as cap_ctx:
        cap_ctx.setattr(
            workbench_execution_repo,
            "read_stored_json",
            lambda *_: pytest.fail("Must not parse values_json when report cap is exceeded"),
        )
        plans.clear()
        capped_reports, capped_count = case.ledger.repo.reports(op_refs, 1)
        assert capped_reports == {} and capped_count == 2
        assert len(plans) == 1

        plans.clear()
        capped_voids, capped_void_count = case.ledger.repo.report_voids(
            [second_saved["operation_ref"], first_saved["operation_ref"]], 0
        )
        assert capped_voids == {} and capped_void_count == 1
        assert len(plans) == 1


def test_closed_out_operation_refs_look_up_the_given_operations_by_identity_primary_key(ledger_case, monkeypatch):
    from data.repositories.workbench_execution_repo import WorkbenchExecutionRepository
    from tests.workbench.schedule_batch_support import capture_statements

    case = ledger_case
    task = case.task(1, case.op_id)
    saved = case.command("create", task, case.values(10))["data"]["rows"][0]
    case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('B2','P1',10)")
    case.plan(2, [case.op("OP2", batch="B2")], start="2026-09-10T08:00:00", end="2026-09-10T10:00:00")
    repo = WorkbenchExecutionRepository(case.conn)
    statements = capture_statements(monkeypatch, repo)
    closed = repo.closed_out_operation_refs([saved["operation_ref"]], 2)
    assert closed == frozenset({saved["operation_ref"]})
    (sql, params), = statements
    assert "ScheduleHistory" not in sql
    steps = [row[3] for row in case.conn.execute("EXPLAIN QUERY PLAN " + sql, params)]
    # 给定的工序逐个按 ref 主键点查身份，不按 kind 把部分索引里的全部有效工序扫一遍。
    identity_steps = [step for step in steps if re.search(r"WorkbenchPlanSourceRefs AS r\b|^(SEARCH|SCAN) r\b", step)]
    assert identity_steps, steps
    assert all("sqlite_autoindex_WorkbenchPlanSourceRefs_1 (ref=?)" in step for step in identity_steps), steps
    assert any("idx_schedule_operation_ref_version" in step for step in steps), steps


_HOUR_PERIODS = (("2026-09-09T08:00:00", "2026-09-09T09:00:00"), ("2026-09-09T09:00:00", "2026-09-09T10:00:00"))


@pytest.mark.parametrize(
    ("reports", "total", "known", "unknown", "hour_reason"),
    [
        (((4, 0.1), (6, 0.2)), 0.3, 0.3, 0, None),
        ((), None, None, 0, "production_reports_missing"),
        (((4, 0.1), (6, None)), None, 0.1, 1, "processing_hours_unknown"),
        (((4, None), (6, None)), None, None, 2, "processing_hours_unknown"),
    ],
    ids=["complete", "empty", "partly_unknown", "all_unknown"],
)
def test_field_report_calibration_and_dashboard_hours_share_exact_totals(
    lineage_case, reports, total, known, unknown, hour_reason
):
    """同一道工序的报工经四个出口：0.1+0.2 精确为 0.3；空集与未知工时都不当 0，合计只在全部已知时给出。"""
    from flask import Blueprint

    from core.services.workbench.dashboard.execution import actual
    from core.services.workbench.dashboard.service import WorkbenchDashboardService
    from data.repositories.workbench_field_query_repo import WorkbenchFieldQueryRepository
    from tests.workbench.execution_ledger_support import NOW
    from tests.workbench.field_workspace_support import FieldAPI, success
    from tests.workbench.template_lineage_support import calibration, create
    from web.routes.workbench.reports import register_report_routes

    case = lineage_case
    op_id = create(case, "HOURS-001")
    case.plan(2, [op_id])
    task = case.task(2, op_id)
    for (quantity, hours), (start, end) in zip(reports, _HOUR_PERIODS):
        created = case.command(
            "create", task, case.values(quantity, effective_processing_hours=hours, actual_start=start, actual_end=end)
        )
        assert created["result"] == "committed"
    operation_ref = case.conn.execute("SELECT operation_ref FROM Schedule WHERE task_ref = ?", (task,)).fetchone()[0]

    field = WorkbenchFieldQueryRepository(case.conn).field_summary(
        2, {}, finish_bounds_us=None, range_bounds_us=None, archived=False)
    assert (
        field["effective_processing_hours"], field["known_effective_processing_hours"], field["unknown_hour_reports"]
    ) == (total, known, unknown)

    api = FieldAPI(case)
    report_routes = Blueprint("hour_exit_reports", __name__)
    register_report_routes(report_routes)
    api.app.register_blueprint(report_routes)
    report = success(api.client.get("/api/workbench/v1/analytics", query_string={"topic": "records"}))["data"]["summary"]
    assert (
        report["effective_processing_hours"], report["known_effective_processing_hours"], report["unknown_hour_events"]
    ) == (total, known, unknown)

    sample = calibration(case)["samples_by_ref"][operation_ref]
    assert sample["effective_processing_hours"] == total
    reasons = {row["code"] for row in sample["exclusion_reasons"]}
    assert reasons & {"production_reports_missing", "processing_hours_unknown"} == ({hour_reason} if hour_reason else set())

    dashboard = WorkbenchDashboardService(case.conn)
    with dashboard.read_snapshot():
        sources = dashboard.load(NOW)
    item = next(row for row in actual(sources.facts)[0] if row["source"]["operation_ref"] == operation_ref)
    assert item["source"]["hours"]["effective_processing_hours"] == total


def test_external_reports_without_hours_complete_the_operation_and_count_no_pending_hours_on_any_exit(lineage_case):
    """外协完整只看起止与数量：两次回厂各报一条、不填有效工时，数量达标即完工，台账汇总与读侧四态一致；
    现场汇总、复盘、校准与值班台都只按自制工序算工时，外协不算待补。"""
    from flask import Blueprint

    from core.infrastructure.transaction import TransactionManager
    from core.services.workbench.dashboard.execution import actual
    from core.services.workbench.dashboard.service import WorkbenchDashboardService
    from data.repositories.workbench_field_query_repo import WorkbenchFieldQueryRepository
    from tests.workbench.execution_ledger_support import NOW, publish_official_plan
    from tests.workbench.field_workspace_support import FieldAPI, success
    from tests.workbench.template_lineage_support import calibration, create, instance_for
    from web.routes.workbench.reports import register_report_routes

    case = lineage_case
    conn = case.conn
    with TransactionManager(conn).transaction():
        conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','Heat treatment','external')")
        conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier')")
        conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT')")
        conn.execute("INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_days,supplier_id) "
                     "VALUES ('EG1','P1',2,2,'separate',NULL,'S1')")
        conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_group_id,ext_days) "
                     "VALUES ('P1',2,'EXT','Heat treatment','external','S1','EG1',2)")
    internal_id = create(case, "HOURS-EXT-001")
    external_id = conn.execute("SELECT id FROM BatchOperations WHERE batch_id='HOURS-EXT-001' AND seq=2").fetchone()[0]
    publish_official_plan(conn, 2, [
        {"op_id": internal_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T10:00:00"},
        {"op_id": external_id, "machine_id": None, "operator_id": None, "supplier_id": "S1",
         "start_time": "2026-09-09T10:00:00", "end_time": "2026-09-11T10:00:00"},
    ])
    conn.commit()
    case.command("create", case.task(2, internal_id), case.values(10, effective_processing_hours=1.5))
    for quantity, start, end in ((4, "2026-09-09T10:00:00", "2026-09-09T12:00:00"),
                                 (6, "2026-09-09T13:00:00", "2026-09-09T14:00:00")):
        created = case.command("create", case.task(2, external_id),
                               {"actual_start": start, "actual_end": end, "completed_quantity": quantity})
        assert created["result"] == "committed"
    external_ref = instance_for(case, external_id)["operation_ref"]

    state = conn.execute("SELECT * FROM OperationExecutionStates WHERE operation_ref=?", (external_ref,)).fetchone()
    assert (state["external_complete_flag"], state["internal_complete_flag"], state["unknown_hour_count"]) == (1, 0, 2)
    projection = case.task_projection(case.task(2, external_id))
    assert (projection.execution_state, projection.records_complete, projection.data_quality) == (
        "complete", True, "complete")
    field = WorkbenchFieldQueryRepository(conn).field_summary(
        2, {}, finish_bounds_us=None, range_bounds_us=None, archived=False)
    assert (field["state_counts"]["complete"], field["reports"]) == (2, 3)
    assert (
        field["effective_processing_hours"], field["known_effective_processing_hours"], field["unknown_hour_reports"]
    ) == (1.5, 1.5, 0)

    api = FieldAPI(case)
    report_routes = Blueprint("external_hour_exit_reports", __name__)
    register_report_routes(report_routes)
    api.app.register_blueprint(report_routes)
    report = success(api.client.get("/api/workbench/v1/analytics", query_string={"topic": "records"}))["data"]["summary"]
    assert (report["production_reports"], report["effective_processing_hours"], report["unknown_hour_events"]) == (3, 1.5, 0)
    delivery = success(api.client.get("/api/workbench/v1/analytics"))["data"]
    (external_row,) = [row for row in delivery["rows"] if row["operation_ref"] == external_ref]
    assert (external_row["effective_processing_hours"], external_row["unknown_hour_events"]) == (None, 0)

    sample = calibration(case)["samples_by_ref"][external_ref]
    assert "processing_hours_unknown" not in {row["code"] for row in sample["exclusion_reasons"]}

    dashboard = WorkbenchDashboardService(conn)
    with dashboard.read_snapshot():
        sources = dashboard.load(NOW)
    item = next(row for row in actual(sources.facts)[0] if row["source"]["operation_ref"] == external_ref)
    assert item["source"]["hours"]["effective_processing_hours"] is None


def test_json_excel_create_with_voided_report_no_rejects_report_voided(ledger_case):
    """M3：JSON create(source='excel') 携带撤销前真实签发写票及同工序已撤销单号时，先于核票稳定返回 409 report_voided。"""
    from flask import Flask

    from core.models.workbench_command import WorkbenchCommandRejected
    from web.routes.workbench.write_context import admit_write_context, issue_write_context

    case = ledger_case
    task = case.task(1, case.op_id)
    base_values = case.values(1, source="excel", report_no="BG-VOID-JSON-01", remark="初始备注")
    created = case.command("create", task, base_values)
    assert created["result"] == "committed"
    row = created["data"]["rows"][0]

    # 撤销前按真实执行事实快照签发有效写票；撤销后事实快照已变，若顺序颠倒会先报 stale_write 而非 report_voided。
    app = Flask("exec-void-real-ticket")
    app.config["SECRET_KEY"] = "exec-void-real-ticket-secret"
    with app.app_context():
        with case.ledger.read_snapshot() as scope:
            before_facts = case.ledger.load(scope, [row["operation_ref"]])
            before_void_snapshot = case.ledger.fact_snapshot(before_facts, row["operation_ref"])
        real_token = issue_write_context(task, ["create"], before_void_snapshot)["write_token"]

        voided = case.command(
            "report_void",
            row["report_ref"],
            {"original_revision_ref": row["revision_ref"], "reason": "误录撤销", "declared_operator": "张三"},
        )
        assert voided["result"] == "committed"

        for idx, payload in enumerate((base_values, {**base_values, "remark": "改备注重提"}), 1):
            with pytest.raises(WorkbenchCommandRejected) as rejected:
                case.writer.execute(
                    "create",
                    task,
                    payload,
                    request_key=f"m3-voided-real-ticket-{idx:02d}",
                    admit_context=lambda subject, operation: admit_write_context(real_token, subject, operation),
                )
            assert (rejected.value.code, rejected.value.status) == ("report_voided", 409)

        # 对照：同一张撤销前真实写票改用新单号提交时，确由真实快照核票拦截为 stale_write。
        with pytest.raises(WorkbenchCommandRejected) as stale:
            case.writer.execute(
                "create",
                task,
                {**base_values, "report_no": "BG-NEW-AFTER-VOID-01"},
                request_key="m3-voided-real-ticket-stale",
                admit_context=lambda subject, operation: admit_write_context(real_token, subject, operation),
            )
        assert (stale.value.code, stale.value.status) == ("stale_write", 409)


def test_field_summary_hours_follow_selected_state_and_report_applicability_on_current_and_archived_plans(lineage_case):
    """hrs-1 & hrs-2：现场汇总工时指标、已知小计、待补条数与工时适用性同所选状态范围一致（当前版与归档版共用），
    状态按钮计数保持全范围；严格区分空范围、有自制未报工与纯外协；列表与详情任务/有效报工/已撤销报工均交出适用性。"""
    from core.infrastructure.transaction import TransactionManager
    from tests.workbench.execution_ledger_support import publish_official_plan
    from tests.workbench.field_workspace_support import FieldAPI, success
    from tests.workbench.template_lineage_support import create

    case = lineage_case
    conn = case.conn
    with TransactionManager(conn).transaction():
        conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','Heat treatment','external')")
        conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier')")
        conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT')")
        conn.execute("INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_days,supplier_id) "
                     "VALUES ('EG1','P1',2,2,'separate',NULL,'S1')")
        conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_group_id,ext_days) "
                     "VALUES ('P1',2,'EXT','Heat treatment','external','S1','EG1',2)")
    b1_internal = create(case, "HRS-SCOPE-01")
    b1_external = conn.execute("SELECT id FROM BatchOperations WHERE batch_id='HRS-SCOPE-01' AND seq=2").fetchone()[0]
    b2_internal = create(case, "HRS-SCOPE-02")
    b2_external = conn.execute("SELECT id FROM BatchOperations WHERE batch_id='HRS-SCOPE-02' AND seq=2").fetchone()[0]
    publish_official_plan(conn, 2, [
        {"op_id": b1_internal, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T10:00:00"},
        {"op_id": b1_external, "machine_id": None, "operator_id": None, "supplier_id": "S1",
         "start_time": "2026-09-09T10:00:00", "end_time": "2026-09-10T10:00:00"},
        {"op_id": b2_internal, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T10:00:00", "end_time": "2026-09-09T12:00:00"},
        {"op_id": b2_external, "machine_id": None, "operator_id": None, "supplier_id": "S1",
         "start_time": "2026-09-09T12:00:00", "end_time": "2026-09-10T12:00:00"},
    ])
    # 再发布 v3 作为当前正式计划，使 v2 成为历史归档版，验证两套范围共用同一口径。
    publish_official_plan(conn, 3, [
        {"op_id": b1_internal, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T10:00:00"},
        {"op_id": b1_external, "machine_id": None, "operator_id": None, "supplier_id": "S1",
         "start_time": "2026-09-09T10:00:00", "end_time": "2026-09-10T10:00:00"},
        {"op_id": b2_internal, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T10:00:00", "end_time": "2026-09-09T12:00:00"},
        {"op_id": b2_external, "machine_id": None, "operator_id": None, "supplier_id": "S1",
         "start_time": "2026-09-09T12:00:00", "end_time": "2026-09-10T12:00:00"},
    ])
    conn.commit()
    # b1_internal：自制已完工 10 件、1.5h；b2_internal：自制部分完成 4 件、工时未填；
    # b1_external：外协已完工 10 件（另有一笔撤销记录）；b2_external：外协待报工。
    assert case.command("create", case.task(3, b1_internal), case.values(10, effective_processing_hours=1.5))["result"] == "committed"
    assert case.command(
        "create", case.task(3, b2_internal),
        case.values(4, effective_processing_hours=None, actual_start="2026-09-09T10:00:00", actual_end="2026-09-09T11:00:00"),
    )["result"] == "committed"
    ext_void_target = case.command(
        "create", case.task(3, b1_external),
        {"actual_start": "2026-09-09T10:00:00", "actual_end": "2026-09-09T11:00:00", "completed_quantity": 2},
    )["data"]["rows"][0]
    assert case.command(
        "report_void", ext_void_target["report_ref"],
        {"original_revision_ref": ext_void_target["revision_ref"], "reason": "重录外协", "declared_operator": "张三"},
    )["result"] == "committed"
    assert case.command(
        "create", case.task(3, b1_external),
        {"actual_start": "2026-09-09T10:00:00", "actual_end": "2026-09-09T12:00:00", "completed_quantity": 10},
    )["result"] == "committed"

    api = FieldAPI(case)
    v2_ref = conn.execute("SELECT plan_ref FROM ScheduleHistory WHERE version=2").fetchone()[0]
    v3_ref = conn.execute("SELECT plan_ref FROM ScheduleHistory WHERE version=3").fetchone()[0]

    for plan_ref in (v3_ref, v2_ref):
        # 全范围：1 自制完工 1.5h + 1 外协完工 + 1 自制部分缺工时 + 1 外协待报工
        all_resp = success(api.client.post("/api/workbench/v1/execution/tasks", json={"plan_ref": plan_ref}))
        s_all = all_resp["data"]["summary"]
        assert s_all["state_counts"] == {"unreported": 1, "started": 0, "partial": 1, "complete": 2}
        assert s_all["state_scope_tasks"] == 4
        assert (s_all["tasks"], s_all["effective_processing_hours"], s_all["known_effective_processing_hours"],
                s_all["unknown_hour_reports"], s_all["processing_hours_applicable"]) == (4, None, 1.5, 1, True)

        # 筛“已完工”：仅含自制 1.5h + 外协，待补变为 0、累计 1.5h；状态按钮保持全范围
        s_complete = success(api.client.post(
            "/api/workbench/v1/execution/tasks", json={"plan_ref": plan_ref, "state": "complete"}
        ))["data"]["summary"]
        assert s_complete["state_counts"] == {"unreported": 1, "started": 0, "partial": 1, "complete": 2}
        assert s_complete["state_scope_tasks"] == 4
        assert (s_complete["tasks"], s_complete["effective_processing_hours"], s_complete["known_effective_processing_hours"],
                s_complete["unknown_hour_reports"], s_complete["processing_hours_applicable"]) == (2, 1.5, 1.5, 0, True)

        # 筛“部分完成”：仅含自制缺工时，已知小计变为 None，不再串入已完工的 1.5h
        s_partial = success(api.client.post(
            "/api/workbench/v1/execution/tasks", json={"plan_ref": plan_ref, "state": "partial"}
        ))["data"]["summary"]
        assert (s_partial["tasks"], s_partial["effective_processing_hours"], s_partial["known_effective_processing_hours"],
                s_partial["unknown_hour_reports"], s_partial["processing_hours_applicable"]) == (1, None, None, 1, True)

        # 筛“待报工”：仅含外协工序，纯外协范围 -> processing_hours_applicable=False
        s_unreported = success(api.client.post(
            "/api/workbench/v1/execution/tasks", json={"plan_ref": plan_ref, "state": "unreported"}
        ))["data"]["summary"]
        assert (s_unreported["tasks"], s_unreported["effective_processing_hours"], s_unreported["known_effective_processing_hours"],
                s_unreported["unknown_hour_reports"], s_unreported["processing_hours_applicable"]) == (1, None, None, 0, False)

        # 筛“已开工”：0 工序空范围 -> processing_hours_applicable=None（不翻成不适用）
        s_empty = success(api.client.post(
            "/api/workbench/v1/execution/tasks", json={"plan_ref": plan_ref, "state": "started"}
        ))["data"]["summary"]
        assert (s_empty["tasks"], s_empty["effective_processing_hours"], s_empty["known_effective_processing_hours"],
                s_empty["unknown_hour_reports"], s_empty["processing_hours_applicable"]) == (0, None, None, 0, None)

        # 仅搜外协工序：纯外协非空范围（含外协报工）-> processing_hours_applicable=False
        s_ext_only = success(api.client.post(
            "/api/workbench/v1/execution/tasks", json={"plan_ref": plan_ref, "query": "Heat treatment"}
        ))["data"]["summary"]
        assert (s_ext_only["tasks"], s_ext_only["reports"], s_ext_only["effective_processing_hours"],
                s_ext_only["unknown_hour_reports"], s_ext_only["processing_hours_applicable"]) == (2, 1, None, 0, False)

    # 列表与详情里任务、有效报工、已撤销报工均带 processing_hours_applicable
    listing = success(api.client.post("/api/workbench/v1/execution/tasks", json={"plan_ref": v3_ref}))
    snap = listing["meta"]["snapshot_ref"]
    tasks_by_ref = {row["task_ref"]: row for row in listing["data"]["tasks"]}
    ext_task_ref = case.task(3, b1_external)
    int_task_ref = case.task(3, b1_internal)
    assert tasks_by_ref[int_task_ref]["processing_hours_applicable"] is True
    assert all(r["processing_hours_applicable"] is True for r in tasks_by_ref[int_task_ref]["execution"]["reports"])
    assert tasks_by_ref[ext_task_ref]["processing_hours_applicable"] is False
    assert all(r["processing_hours_applicable"] is False for r in tasks_by_ref[ext_task_ref]["execution"]["reports"])

    ext_detail = success(api.client.post(
        f"/api/workbench/v1/execution/tasks/{ext_task_ref}", json={"plan_ref": v3_ref, "snapshot_ref": snap}
    ))["data"]["task"]
    assert ext_detail["processing_hours_applicable"] is False
    assert len(ext_detail["execution"]["reports"]) == 1
    assert ext_detail["execution"]["reports"][0]["processing_hours_applicable"] is False
    assert len(ext_detail["execution"]["voided_reports"]) == 1
    assert ext_detail["execution"]["voided_reports"][0]["report"]["processing_hours_applicable"] is False


def test_report_analytics_and_exports_mark_external_hours_not_applicable_and_distinguish_empty_and_unreported_internal(lineage_case):
    """hrs-2（复盘）：投影与导出统一按工序来源交出工时适用性；区分空范围、有自制未报工与纯外协；
    交付与逐次报工两专题的 CSV/XLSX（含摘要与完整更正历史）外协工时均写“不适用”。"""
    import csv
    from io import BytesIO, StringIO

    import openpyxl
    from flask import Blueprint

    from core.infrastructure.transaction import TransactionManager
    from tests.workbench.execution_ledger_support import publish_official_plan
    from tests.workbench.field_workspace_support import FieldAPI, success
    from tests.workbench.template_lineage_support import create, instance_for
    from web.routes.workbench.reports import register_report_routes

    case = lineage_case
    conn = case.conn
    with TransactionManager(conn).transaction():
        conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','Plating','external')")
        conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier')")
        conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT')")
        conn.execute("INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_days,supplier_id) "
                     "VALUES ('EG1','P1',2,2,'separate',NULL,'S1')")
        conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_group_id,ext_days) "
                     "VALUES ('P1',2,'EXT','Plating','external','S1','EG1',2)")
    internal_id = create(case, "HRS-REP-01")
    external_id = conn.execute("SELECT id FROM BatchOperations WHERE batch_id='HRS-REP-01' AND seq=2").fetchone()[0]
    publish_official_plan(conn, 2, [
        {"op_id": internal_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T10:00:00"},
        {"op_id": external_id, "machine_id": None, "operator_id": None, "supplier_id": "S1",
         "start_time": "2026-09-09T10:00:00", "end_time": "2026-09-10T10:00:00"},
    ])
    conn.commit()
    # 自制未报工；外协报满 10 件后做一次更正（改备注），产生完整更正历史。
    created = case.command(
        "create", case.task(2, external_id),
        {"actual_start": "2026-09-09T10:00:00", "actual_end": "2026-09-09T12:00:00", "completed_quantity": 10, "remark": "初录"},
    )["data"]["rows"][0]
    assert case.command(
        "correct", created["report_ref"],
        {"original_revision_ref": created["revision_ref"], "remark": "核对后备注", "reason": "补写回厂单号", "declared_operator": "张三"},
    )["result"] == "committed"

    external_ref = instance_for(case, external_id)["operation_ref"]
    api = FieldAPI(case)
    bp = Blueprint("hrs_report_test", __name__)
    register_report_routes(bp)
    api.app.register_blueprint(bp)
    url = "/api/workbench/v1/analytics"

    # 1. 混合范围（自制未报工 + 外协已报工）：有自制工序 -> processing_hours_applicable=True（不误判为不适用）
    mixed = success(api.client.get(url))["data"]
    assert mixed["summary"]["processing_hours_applicable"] is True
    assert (mixed["summary"]["effective_processing_hours"], mixed["summary"]["unknown_hour_events"]) == (None, 0)
    by_ref = {row["operation_ref"]: row for row in mixed["rows"]}
    assert by_ref[external_ref]["processing_hours_applicable"] is False
    internal_ref = next(ref for ref in by_ref if ref != external_ref)
    assert by_ref[internal_ref]["processing_hours_applicable"] is True

    # 2. 仅筛自制未报工：processing_hours_applicable=True
    unreported = success(api.client.get(url, query_string={"focus": "unreported"}))["data"]
    assert unreported["summary"]["operations"] == 1
    assert unreported["summary"]["processing_hours_applicable"] is True

    # 3. 空范围（搜索无命中）：processing_hours_applicable=None
    empty = success(api.client.get(url, query_string={"query": "NO-SUCH-OP-XYZ"}))["data"]
    assert empty["summary"]["operations"] == 0
    assert empty["summary"]["processing_hours_applicable"] is None

    # 4. 纯外协筛选（query="Plating"）：summary 与明细、详情均 processing_hours_applicable=False
    ext_delivery_resp = success(api.client.get(url, query_string={"topic": "delivery", "query": "Plating"}))
    assert ext_delivery_resp["data"]["summary"]["processing_hours_applicable"] is False
    assert ext_delivery_resp["data"]["rows"][0]["processing_hours_applicable"] is False
    ext_records_resp = success(api.client.get(url, query_string={"topic": "records", "query": "Plating"}))
    assert ext_records_resp["data"]["summary"]["processing_hours_applicable"] is False
    assert ext_records_resp["data"]["rows"][0]["processing_hours_applicable"] is False
    detail_resp = success(api.client.get(
        f"{url}/operations/{external_ref}",
        query_string={"topic": "delivery", "query": "Plating", "snapshot_ref": ext_delivery_resp["meta"]["snapshot_ref"]},
    ))["data"]["detail"]
    assert detail_resp["operation"]["processing_hours_applicable"] is False
    assert detail_resp["records"][0]["processing_hours_applicable"] is False

    # 5. 导出“交付”“逐次报工”两专题 × CSV/XLSX
    def download(topic, fmt, snap, **extra):
        resp = api.client.get(url + "/export", query_string={"topic": topic, "format": fmt, "snapshot_ref": snap, **extra})
        assert resp.status_code == 200, resp.get_json()
        return resp.data

    deliv_csv = list(csv.DictReader(StringIO(
        download("delivery", "csv", ext_delivery_resp["meta"]["snapshot_ref"], query="Plating").decode("utf-8-sig")
    )))
    assert len(deliv_csv) == 1
    assert (deliv_csv[0]["有效加工工时（小时）"], deliv_csv[0]["已知加工工时小计（小时）"], deliv_csv[0]["工时未知记录"]) == ("不适用", "不适用", "0")

    deliv_wb = openpyxl.load_workbook(BytesIO(
        download("delivery", "xlsx", ext_delivery_resp["meta"]["snapshot_ref"], query="Plating")
    ))
    summary_map = {row[0]: row[1] for row in deliv_wb["范围与计算方式"].iter_rows(values_only=True) if row[0]}
    assert summary_map["有效加工工时（小时）"] == "不适用"
    assert summary_map["已知加工工时小计（小时）"] == "不适用"
    assert summary_map["工时未知记录（条）"] == 0
    deliv_headers = [cell.value for cell in deliv_wb["范围全部结果"][1]]
    deliv_row = dict(zip(deliv_headers, [cell.value for cell in deliv_wb["范围全部结果"][2]]))
    assert (deliv_row["有效加工工时（小时）"], deliv_row["已知加工工时小计（小时）"], deliv_row["工时未知记录"]) == ("不适用", "不适用", 0)

    rec_csv = list(csv.DictReader(StringIO(
        download("records", "csv", ext_records_resp["meta"]["snapshot_ref"], query="Plating").decode("utf-8-sig")
    )))
    assert len(rec_csv) == 1
    assert rec_csv[0]["有效加工工时（小时）"] == "不适用"
    assert "有效加工工时（小时）：不适用" in rec_csv[0]["完整更正记录"]
    assert "有效加工工时（小时）：不适用 → 不适用" in rec_csv[0]["完整更正记录"]
    assert "有效加工工时（小时）：未知" not in rec_csv[0]["完整更正记录"]

    rec_wb = openpyxl.load_workbook(BytesIO(
        download("records", "xlsx", ext_records_resp["meta"]["snapshot_ref"], query="Plating")
    ))
    rec_headers = [cell.value for cell in rec_wb["范围全部结果"][1]]
    rec_row = dict(zip(rec_headers, [cell.value for cell in rec_wb["范围全部结果"][2]]))
    assert rec_row["有效加工工时（小时）"] == "不适用"
    assert "有效加工工时（小时）：不适用" in rec_row["完整更正记录"]
    assert "有效加工工时（小时）：不适用 → 不适用" in rec_row["完整更正记录"]
    assert "有效加工工时（小时）：未知" not in rec_row["完整更正记录"]


def test_calibration_detail_and_dashboard_execution_expose_external_hours_applicability(lineage_case):
    """hrs-2（校准 & 值班台）：校准样本按实例真实来源交出 processing_hours_applicable（不从模板倒推未关联样本），
    其下每条报工同步带出；值班台外协晚完工 2 小时保留晚完工偏差并以 basis=not_currently_evaluated 表达工时不评估。"""
    from flask import Blueprint

    from core.infrastructure.transaction import TransactionManager
    from core.services.workbench.dashboard.execution import actual
    from core.services.workbench.dashboard.service import WorkbenchDashboardService
    from tests.workbench.execution_ledger_support import NOW, publish_official_plan
    from tests.workbench.field_workspace_support import FieldAPI, success
    from tests.workbench.template_lineage_support import create, instance_for
    from web.routes.workbench.calibration import register_calibration_routes

    case = lineage_case
    conn = case.conn
    with TransactionManager(conn).transaction():
        conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','Anodize','external')")
        conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier')")
        conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT')")
        conn.execute("INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_days,supplier_id) "
                     "VALUES ('EG1','P1',2,2,'separate',NULL,'S1')")
        conn.execute("INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_group_id,ext_days) "
                     "VALUES ('P1',2,'EXT','Anodize','external','S1','EG1',2)")
    internal_id = create(case, "HRS-CAL-01")
    external_id = conn.execute("SELECT id FROM BatchOperations WHERE batch_id='HRS-CAL-01' AND seq=2").fetchone()[0]
    # 另建一批带未关联（无模板溯源）外协工序的同零件批次，核对不从自制模板倒推适用性。
    with TransactionManager(conn).transaction():
        conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES ('HRS-CAL-UNBOUND','P1',10)")
        unbound_external_id = conn.execute(
            "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,supplier_id,ext_days) "
            "VALUES ('HRS-CAL-UNBOUND_02','HRS-CAL-UNBOUND',2,'EXT','Anodize','external','S1',2)"
        ).lastrowid
    publish_official_plan(conn, 2, [
        {"op_id": internal_id, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T10:00:00"},
        {"op_id": external_id, "machine_id": None, "operator_id": None, "supplier_id": "S1",
         "start_time": "2026-09-09T10:00:00", "end_time": "2026-09-09T12:00:00"},
        {"op_id": unbound_external_id, "machine_id": None, "operator_id": None, "supplier_id": "S1",
         "start_time": "2026-09-09T14:00:00", "end_time": "2026-09-09T16:00:00"},
    ])
    conn.commit()
    # 自制完工 1.5h；外协晚完工 2 小时（计划 12:00，实际 14:00）；未关联外协也报完工。
    assert case.command("create", case.task(2, internal_id), case.values(10, effective_processing_hours=1.5))["result"] == "committed"
    assert case.command(
        "create", case.task(2, external_id),
        {"actual_start": "2026-09-09T10:00:00", "actual_end": "2026-09-09T14:00:00", "completed_quantity": 10},
    )["result"] == "committed"
    assert case.command(
        "create", case.task(2, unbound_external_id),
        {"actual_start": "2026-09-09T14:00:00", "actual_end": "2026-09-09T15:00:00", "completed_quantity": 10},
    )["result"] == "committed"

    internal_ref = instance_for(case, internal_id)["operation_ref"]
    external_ref = instance_for(case, external_id)["operation_ref"]
    unbound_external_ref = instance_for(case, unbound_external_id)["operation_ref"]

    api = FieldAPI(case)
    bp = Blueprint("hrs_calib_test", __name__)
    register_calibration_routes(bp)
    api.app.register_blueprint(bp)
    cal_list = success(api.client.get("/api/workbench/v1/calibration"))
    cal_snap = cal_list["meta"]["snapshot_ref"]
    int_tpl = next(row for row in cal_list["data"]["items"] if row["source"] == "internal")
    ext_tpl = next(row for row in cal_list["data"]["items"] if row["source"] == "external")

    # 自制模板详情：含自制样本（适用）+ 同零件未关联外协样本（不适用，证明不从模板倒推！）
    int_detail = success(api.client.get(
        f"/api/workbench/v1/calibration/{int_tpl['suggestion_ref']}", query_string={"snapshot_ref": cal_snap}
    ))["data"]["samples"]
    by_sample = {s["sample_ref"]: s for s in int_detail}
    assert by_sample[internal_ref]["processing_hours_applicable"] is True
    assert by_sample[internal_ref]["reports"][0]["processing_hours_applicable"] is True
    assert by_sample[unbound_external_ref]["template_operation_ref"] is None
    assert by_sample[unbound_external_ref]["processing_hours_applicable"] is False
    assert by_sample[unbound_external_ref]["reports"][0]["processing_hours_applicable"] is False

    # 外协模板详情：已关联但剔除的外协样本及报工均 processing_hours_applicable=False
    ext_detail = success(api.client.get(
        f"/api/workbench/v1/calibration/{ext_tpl['suggestion_ref']}", query_string={"snapshot_ref": cal_snap}
    ))["data"]["samples"]
    ext_sample = next(s for s in ext_detail if s["sample_ref"] == external_ref)
    assert ext_sample["processing_hours_applicable"] is False
    assert ext_sample["reports"][0]["processing_hours_applicable"] is False

    # 值班台执行偏差：外协晚完工 2 小时保留 finish_late 与 120 分钟偏差，hours.basis 为 not_currently_evaluated
    dashboard = WorkbenchDashboardService(conn)
    with dashboard.read_snapshot():
        sources = dashboard.load(NOW)
    ext_item = next(row for row in actual(sources.facts)[0] if row["source"]["operation_ref"] == external_ref)
    assert ext_item["source"]["risk_codes"] == ["finish_late"]
    assert ext_item["source"]["finish_deviation_minutes"] == 120.0
    assert ext_item["source"]["hours"]["basis"] == "not_currently_evaluated"
    assert ext_item["source"]["hours"]["effective_processing_hours"] is None
    assert ext_item["source"]["hours"]["overrun"] is None


def test_dashboard_external_risk_summary_distinguishes_partial_incomplete_late_and_missing(ledger_case):
    """值班台执行风险以有效报工集合为唯一“有无报工”事实源：
    只填完成数量未填起止时间的报工归入数据缺口（绝不误报 feedback_pending/暂无报工记录），
    未到计划开工时间且零报工单列说明，外协正常部分报工/缺口/真零报工/按时/晚完工与自制对照分别准确。"""
    from core.infrastructure.transaction import TransactionManager
    from core.services.workbench.dashboard.execution import actual
    from core.services.workbench.dashboard.service import WorkbenchDashboardService
    from tests.workbench.execution_ledger_support import NOW, publish_official_plan

    case = ledger_case
    conn = case.conn
    with TransactionManager(conn).transaction():
        conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','Anodize','external')")
        conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Vendor 1')")
        for bid, qty in (
            ("EXT-PARTIAL", 10),
            ("EXT-INCOMPLETE", 10),
            ("EXT-MISSING", 10),
            ("EXT-UPCOMING", 10),
            ("EXT-ONTIME", 10),
            ("EXT-LATE", 10),
            ("INT-PARTIAL", 10),
            ("INT-INCOMPLETE", 10),
        ):
            conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES (?,'P1',?)", (bid, qty))
        ext_ops = {}
        for bid in ("EXT-PARTIAL", "EXT-INCOMPLETE", "EXT-MISSING", "EXT-UPCOMING", "EXT-ONTIME", "EXT-LATE"):
            ext_ops[bid] = conn.execute(
                "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,supplier_id,ext_days) "
                "VALUES (?, ?, 1, 'EXT', 'Anodize', 'external', 'S1', 2)",
                (bid + "_01", bid),
            ).lastrowid
        int_partial_op = case.op("INT-PARTIAL_01", batch="INT-PARTIAL")
        int_incomplete_op = case.op("INT-INCOMPLETE_01", batch="INT-INCOMPLETE")
        conn.execute("UPDATE BatchOperations SET unit_hours = 1.0 WHERE id IN (?, ?)", (int_partial_op, int_incomplete_op))

    publish_official_plan(conn, 2, [
        {"op_id": ext_ops["EXT-PARTIAL"], "machine_id": None, "operator_id": None, "supplier_id": "S1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-10T18:00:00"},
        {"op_id": ext_ops["EXT-INCOMPLETE"], "machine_id": None, "operator_id": None, "supplier_id": "S1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-10T18:00:00"},
        {"op_id": ext_ops["EXT-MISSING"], "machine_id": None, "operator_id": None, "supplier_id": "S1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T12:00:00"},
        {"op_id": ext_ops["EXT-UPCOMING"], "machine_id": None, "operator_id": None, "supplier_id": "S1",
         "start_time": "2026-09-11T08:00:00", "end_time": "2026-09-11T12:00:00"},
        {"op_id": ext_ops["EXT-ONTIME"], "machine_id": None, "operator_id": None, "supplier_id": "S1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T12:00:00"},
        {"op_id": ext_ops["EXT-LATE"], "machine_id": None, "operator_id": None, "supplier_id": "S1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T12:00:00"},
        {"op_id": int_partial_op, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-10T18:00:00"},
        {"op_id": int_incomplete_op, "machine_id": "M1", "operator_id": "O1",
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-10T18:00:00"},
    ])
    conn.commit()

    # 正常部分报工 4/10 件
    assert case.command("create", case.task(2, ext_ops["EXT-PARTIAL"]), {
        "actual_start": "2026-09-09T08:00:00", "actual_end": "2026-09-09T10:00:00", "completed_quantity": 4,
    })["result"] == "committed"
    # 外协只填完成数量、不填起止时间 -> 有有效报工且 data_quality='incomplete'，绝不误报 feedback_pending
    assert case.command("create", case.task(2, ext_ops["EXT-INCOMPLETE"]), {
        "completed_quantity": 6,
    })["result"] == "committed"
    # 外协按时完工 10/10 件
    assert case.command("create", case.task(2, ext_ops["EXT-ONTIME"]), {
        "actual_start": "2026-09-09T08:00:00", "actual_end": "2026-09-09T12:00:00", "completed_quantity": 10,
    })["result"] == "committed"
    # 外协晚完工 2 小时
    assert case.command("create", case.task(2, ext_ops["EXT-LATE"]), {
        "actual_start": "2026-09-09T08:00:00", "actual_end": "2026-09-09T14:00:00", "completed_quantity": 10,
    })["result"] == "committed"
    # 对照：自制正常部分报工 4/10 件（工时未超定额）；自制只填完成数量不填起止时间
    assert case.command("create", case.task(2, int_partial_op), case.values(4, effective_processing_hours=0.5))["result"] == "committed"
    assert case.command("create", case.task(2, int_incomplete_op), {
        "completed_quantity": 4,
    })["result"] == "committed"

    dashboard = WorkbenchDashboardService(conn)
    with dashboard.read_snapshot():
        sources = dashboard.load(NOW)
    by_batch = {row["source"]["batch_id"]: row for row in actual(sources.facts)[0]}

    partial = by_batch["EXT-PARTIAL"]
    assert partial["risk"] == {
        "active": False,
        "code": "no_deviation",
        "message": "在制报工正常，目前未发现偏差。",
    }
    assert partial["source"]["data_quality"] == "complete"
    assert partial["source"]["hours"]["basis"] == "not_currently_evaluated"

    incomplete = by_batch["EXT-INCOMPLETE"]
    assert len(incomplete["source"]["report_refs"]) == 1
    assert incomplete["source"]["execution_state"] == "partial"
    assert incomplete["source"]["data_quality"] == "incomplete"
    assert incomplete["source"]["risk_codes"] == []
    assert incomplete["source"]["hours"]["basis"] == "not_currently_evaluated"
    assert incomplete["risk"] == {
        "active": None,
        "code": "execution_report_incomplete",
        "message": "存在未填齐的报工记录，部分偏差暂时无法完整核算。",
    }

    int_incomplete = by_batch["INT-INCOMPLETE"]
    assert len(int_incomplete["source"]["report_refs"]) == 1
    assert int_incomplete["source"]["execution_state"] == "partial"
    assert int_incomplete["source"]["data_quality"] == "incomplete"
    assert int_incomplete["source"]["risk_codes"] == []
    assert int_incomplete["risk"] == {
        "active": None,
        "code": "execution_report_incomplete",
        "message": "存在未填齐的报工记录，部分偏差暂时无法完整核算。",
    }

    missing = by_batch["EXT-MISSING"]
    assert missing["source"]["report_refs"] == []
    assert missing["source"]["risk_codes"] == ["feedback_pending"]
    assert missing["risk"] == {
        "active": True,
        "code": "feedback_pending",
        "message": "暂无报工记录。",
    }

    upcoming = by_batch["EXT-UPCOMING"]
    assert upcoming["source"]["report_refs"] == []
    assert upcoming["source"]["risk_codes"] == []
    assert upcoming["risk"] == {
        "active": False,
        "code": "no_deviation",
        "message": "尚未到计划开工时间，暂无报工记录。",
    }

    ontime = by_batch["EXT-ONTIME"]
    assert ontime["risk"] == {
        "active": False,
        "code": "no_deviation",
        "message": "已读取报工记录，这次检查没发现偏差。",
    }

    late = by_batch["EXT-LATE"]
    assert late["risk"] == {
        "active": True,
        "code": "finish_late",
        "message": "已确认完工，晚于计划完工时间超过 10 分钟。",
    }

    int_partial = by_batch["INT-PARTIAL"]
    assert int_partial["risk"] == {
        "active": False,
        "code": "no_deviation",
        "message": "在制报工正常，目前未发现偏差。",
    }
