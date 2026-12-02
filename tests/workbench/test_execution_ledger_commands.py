"""Atomic receipts, original-intent replay, correction history and dry-run batches."""

import re
import sqlite3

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


def test_correction_finishing_after_downstream_planned_start_is_rejected_with_its_arrangement(ledger_case):
    """更正后的完工晚于后道正式安排的开工就拦下，与开工同一时刻不算冲突；比较和公开安排都按已保存的起止时刻。"""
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
    touching = case.command("correct", saved["report_ref"], {
        "original_revision_ref": saved["revision_ref"], "actual_end": "2026-09-09T11:00:00", "reason": "核对完工"})
    assert touching["result"] == "committed"
    with pytest.raises(WorkbenchCommandRejected) as error:
        case.command("correct", saved["report_ref"], {
            "original_revision_ref": touching["data"]["rows"][0]["revision_ref"],
            "actual_end": "2026-09-09T11:30:00", "reason": "核对完工"})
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
            [{"action": "create", "ref": task, "payload": case.values(1)}],
            task_operation_refs={task: task_op_ref},
            preloaded_by_number={},
            supplement_targets=[None],
            generated_report_nos=frozenset(),
            parsed_times={},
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
    case.command("create", task, case.values(1))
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
        )

    assert len(preparation.appended) == 2 and len(plans) == 1
    assert len(reads[0]) == 2
    assert [len(group) for group in reads[1:]] == [MAX_OPERATIONS, 12000 - MAX_OPERATIONS]
    assert len(set.union(*reads)) == sum(map(len, reads)) == 12002
    assert case.conn.execute("SELECT count(*) FROM WorkbenchProductionReports").fetchone()[0] == 0


def test_execution_adapter_consumes_one_ledger_plan_task_and_resource_scope(ledger_case, monkeypatch):
    from core.models.operation_execution_scope import OperationExecutionScope
    from core.services.scheduler.execution.execution_fact_provider import ExecutionFactProvider
    from data.repositories.execution_ledger_scope_repo import ExecutionLedgerScopeRepository
    from data.repositories.workbench_execution_repo import WorkbenchExecutionRepository

    case = ledger_case
    saved = case.command('create', case.task(1, case.op_id), case.values(1))['data']['rows'][0]
    schedule_id = case.conn.execute('SELECT id FROM Schedule WHERE version=1 AND op_id=?', (case.op_id,)).fetchone()[0]
    scope = OperationExecutionScope.from_values(schedule_version=1, schedule_id=schedule_id, op_id=case.op_id, batch_id='B1')
    calls = {'plan': 0, 'tasks': 0, 'scope': 0, 'resources': 0}
    original_plan = case.ledger.current_plan_provider

    def plan(conn):
        calls['plan'] += 1
        return original_plan(conn)

    monkeypatch.setattr(case.ledger, 'current_plan_provider', plan)
    for cls, name, counter in [(WorkbenchExecutionRepository, 'task_rows', 'tasks'),
            (WorkbenchExecutionRepository, 'resources', 'resources'),
            (ExecutionLedgerScopeRepository, 'scope_task_rows', 'scope')]:
        original = getattr(cls, name)

        def captured(self, *args, original=original, counter=counter, **kwargs):
            calls[counter] += 1
            return original(self, *args, **kwargs)

        monkeypatch.setattr(cls, name, captured)
    with case.ledger.read_snapshot() as ledger_scope:
        projected = case.ledger.project_operation_map(ledger_scope, [saved['operation_ref']])
        provider = ExecutionFactProvider(ledger=ledger_scope)
        first = provider.facts_by_scope([scope], execution_projections=projected)
        second = provider.facts_by_scope([scope], execution_projections=projected)
        assert first == second and first[scope].target_quantity == 10
    assert calls == {'plan': 1, 'tasks': 1, 'scope': 0, 'resources': 1}


@pytest.mark.parametrize("method", ["scope_task_rows", "resources"])
def test_execution_adapter_translates_ledger_read_rejection(ledger_case, monkeypatch, method):
    from core.errors import AppError
    from core.models.operation_execution_scope import OperationExecutionScope
    from core.services.execution.ledger_reader import ExecutionLedgerReader
    from core.services.scheduler.execution.execution_fact_provider import ExecutionFactProvider
    from core.services.scheduler.execution.execution_ledger_adapter import ledger_read_snapshot
    from data.repositories.workbench_plan_identity_repo import WorkbenchPlanIdentityRepository

    case = ledger_case
    schedule_id = case.conn.execute("SELECT id FROM Schedule WHERE op_id=?", (case.op_id,)).fetchone()[0]
    scope = OperationExecutionScope.from_values(schedule_version=1, schedule_id=schedule_id, op_id=case.op_id, batch_id="B1")
    operation_ref = WorkbenchPlanIdentityRepository(case.conn).operation_refs_by_ids([case.op_id])[case.op_id]
    with case.ledger.read_snapshot() as initial_scope:
        projected = case.ledger.project_operation_map(initial_scope, [operation_ref])

    def deny(*_args, **_kwargs):
        raise WorkbenchCommandRejected("ledger_read_rejected", "injected ledger read rejection", 409)

    # Both are rejected while adapting facts against the supplied projections: the snapshot opens without reads.
    monkeypatch.setattr(ExecutionLedgerReader, method, deny)
    with pytest.raises(AppError) as error:
        with ledger_read_snapshot(case.conn) as ledger_scope:
            ExecutionFactProvider(ledger=ledger_scope).facts_by_scope(
                [scope], execution_projections=projected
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
    case.command("create", task, case.values(2, effective_processing_hours=0.2, remark="second"))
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

    field = WorkbenchFieldQueryRepository(case.conn).field_summary(2, {}, finish_bounds_us=None, range_bounds_us=None)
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
