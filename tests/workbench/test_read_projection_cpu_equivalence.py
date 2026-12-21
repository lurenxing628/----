"""Same-snapshot read reuse keeps stored types, identity guards and local dates."""

import copy
from datetime import datetime

import pytest

from core.models.workbench_command import WorkbenchCommandRejected
from core.services.execution.ledger_reader import project_loaded_fact_map
from core.services.workbench.facts.arrangement_segments import arrangement_segments
from core.services.workbench.facts.candidate_archive import prove_adoption_scope, read_adoption_candidate
from core.services.workbench.facts.candidate_baseline import AdmissionBaseline
from core.services.workbench.facts.candidate_delivery import (
    captured_actual_operation_refs,
    closed_out_delivery,
    last_operations,
)
from core.services.workbench.facts.candidate_facts import GenerationFacts
from core.services.workbench.facts.candidate_read_source import read_candidate_source
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.candidate_tasks import (
    operation_labels,
    project_validated_tasks,
    validate_candidate_tasks,
)
from core.services.workbench.facts.decision_delivery import admit_decision_delivery
from core.services.workbench.facts.decision_read_models import expand_resource_tasks
from core.services.workbench.facts.delay_diagnosis import DelayDiagnosisRequest
from core.services.workbench.facts.delay_diagnosis_sources import (
    project_archived_calendar_delivery_and_diagnosis,
    register_run_candidate_delay,
    run_process_relations,
)
from core.services.workbench.facts.delivery_projection import DeliveryRequest
from core.services.workbench.facts.resource_intervals import resource_cohort
from core.services.workbench.run.candidate_baseline import _comparison_labels
from core.services.workbench.run.decision_source import DecisionSource
from core.shared.local_datetime import datetime_to_us
from data.repositories.workbench_execution_repo import WorkbenchExecutionRepository
from tests.workbench.batch_support import delete_batch, withdraw_batch
from tests.workbench.execution_ledger_support import all_rows
from tests.workbench.execution_ledger_support import ledger_case as ledger_fixture  # noqa: F401
from tests.workbench.run_candidate_support import candidate_case as candidate_fixture  # noqa: F401
from tests.workbench.run_candidate_support import compute


def _operation_ref(case):
    return case.conn.execute("SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=?",
                             (str(case.op_id),)).fetchone()[0]


def _task_reads(monkeypatch):
    calls = []
    original = WorkbenchExecutionRepository.in_use_task_rows

    def read(repo, operation_refs, plan_ref):
        calls.append(("in_use", plan_ref))
        return original(repo, operation_refs, plan_ref)

    monkeypatch.setattr(WorkbenchExecutionRepository, "in_use_task_rows", read)
    return calls


def test_same_plan_load_keeps_partial_report_and_binds_current_and_comparison_tasks(ledger_case, monkeypatch):
    case = ledger_case
    plan_ref = case.plan_ref(1)
    v1_task = case.task(1, case.op_id)
    case.command("create", v1_task, case.values(4))
    calls = _task_reads(monkeypatch)
    before = all_rows(case.conn)
    ref = _operation_ref(case)
    with case.ledger.read_snapshot() as scope:
        facts = case.ledger.load(scope, [ref], comparison_task_refs={ref: v1_task})
        assert calls == [("in_use", plan_ref)]
        assert {key: row["task_ref"] for key, row in facts["current_tasks"].items()} == facts["comparison_tasks"]
        row = project_loaded_fact_map(facts).by_ref[ref]
        assert row.current_task_ref == row.comparison_task_ref == v1_task
        assert (row.known_completed_quantity, row.remaining_quantity, row.execution_state) == (4, 6, "partial")
    assert all_rows(case.conn) == before


def _delete_batch(conn, batch_id):
    """未开工的批次先从当前正式版撤出，再连同工序一起删除：工序身份失效，已发布版本的排程行与版本批次头仍在。"""
    withdraw_batch(conn, batch_id)
    delete_batch(conn, batch_id)


@pytest.mark.parametrize("retire", [withdraw_batch, _delete_batch], ids=["withdrawn", "deleted"])
def test_retired_batch_keeps_its_comparison_task_but_has_no_current_task(ledger_case, retire):
    case = ledger_case
    ref, v1_task = _operation_ref(case), case.task(1, case.op_id)
    retire(case.conn, "B1")
    case.conn.commit()
    with case.ledger.read_snapshot() as scope:
        facts = case.ledger.load(scope, [ref], comparison_task_refs={ref: v1_task})
        row = project_loaded_fact_map(facts).by_ref[ref]
        # 回看 V1 仍对照调用方持有的发布任务；B1 已退出当前在用底盘，没有可登记的当前任务。
        assert (row.current_task_ref, row.comparison_task_ref) == (None, v1_task)
        assert case.ledger.current_task_map(scope, [ref]) == {}


def test_different_plan_load_keeps_both_historical_task_mappings(ledger_case, monkeypatch):
    case = ledger_case
    v1_task = case.task(1, case.op_id)
    case.plan(2, [case.op_id], start="2026-09-10T08:00:00", end="2026-09-10T10:00:00")
    current = case.plan_ref(2)
    calls = _task_reads(monkeypatch)
    before = all_rows(case.conn)
    op_ref = _operation_ref(case)
    with case.ledger.read_snapshot() as scope:
        facts = case.ledger.load(scope, [op_ref], comparison_task_refs={op_ref: v1_task})
        ref = next(iter(facts["operations"]))
        assert calls == [("in_use", current)]
        assert facts["current_tasks"][ref]["task_ref"] == case.task(2, case.op_id)
        assert facts["comparison_tasks"][ref] == v1_task
    assert all_rows(case.conn) == before


def test_ledger_snapshot_joins_an_open_transaction_instead_of_nesting_a_savepoint(ledger_case):
    from core.infrastructure.transaction import TransactionManager

    case = ledger_case
    statements = []
    with TransactionManager(case.conn).transaction():
        case.conn.set_trace_callback(statements.append)
        try:
            with case.ledger.read_snapshot() as scope:
                facts = case.ledger.load(scope, [_operation_ref(case)])
        finally:
            case.conn.set_trace_callback(None)
        assert case.conn.in_transaction
    assert facts["operations"] and not any("SAVEPOINT" in sql.upper() for sql in statements)


def test_cross_layer_schema_checks_share_leaf_contracts_in_one_snapshot(candidate_case, monkeypatch):
    from collections import Counter

    from core.infrastructure import schema_registry
    from core.infrastructure.schema_structure import SchemaStructure
    from core.infrastructure.transaction import TransactionManager
    from core.services.workbench.facts.production_capture import resolve_active_scope
    from core.services.workbench.run.preflight_facts import LivePreflightFacts
    from data.repositories.workbench_template_lineage_repo import WorkbenchTemplateLineageRepository

    # Every registered DDL module's leaf contract, counted by the module's DDL source.
    calls = Counter()
    wrapped = []
    for module in vars(schema_registry)["_MODULES"]:
        def checked(structure, _module=module):
            calls[_module.objects] += 1
            return _module.contract_issues(structure)

        wrapped.append(module._replace(contract_issues=checked))
    monkeypatch.setattr(schema_registry, "_MODULES", tuple(wrapped))

    conn = candidate_case.conn

    def contract_issues():
        return schema_registry.schema_contract_issues(SchemaStructure(conn))

    assert contract_issues() == []
    assert calls == {source: 1 for source in schema_registry.DDL_SOURCES}
    conn.execute("SAVEPOINT seq_autoincrement_probe")
    try:
        conn.execute("DROP TABLE ScheduleVersionSeq")
        conn.execute("CREATE TABLE ScheduleVersionSeq (version INTEGER PRIMARY KEY)")
        issues = contract_issues()
        assert "bad_core_schema: ScheduleVersionSeq" in issues
    finally:
        conn.execute("ROLLBACK TO SAVEPOINT seq_autoincrement_probe")
        conn.execute("RELEASE SAVEPOINT seq_autoincrement_probe")
    lineage_repo = WorkbenchTemplateLineageRepository(conn)
    with TransactionManager(conn).transaction():
        for _ in range(2):
            assert lineage_repo.origin_rows([]) == []
            with LivePreflightFacts.open(conn) as facts:
                facts.bind_scope(resolve_active_scope(conn))
                assert project_loaded_fact_map(facts.ledger.reader.load(facts.ledger, [], include_history=False)).by_ref == {}
        assert calls == {source: 2 for source in schema_registry.DDL_SOURCES}


def _admission(case):
    _, candidates = compute(case)
    saved, candidate = read_adoption_candidate(candidates[0], store=CandidateStore(case.conn))
    scope, _, _ = prove_adoption_scope(saved, candidate)
    assert scope is not None
    return scope, saved.capture, saved.run["accepted_at"]


def test_admission_decodes_saved_execution_once_without_replaying_disposition_or_history(candidate_case, monkeypatch):
    from collections import Counter

    from core.services.workbench.facts import archived_capture, production_capture

    scope, capture, accepted_at = _admission(candidate_case)
    ref = capture["execution"][0]["operation_ref"]
    scope[ref]["execution"]["data_gaps"] = [{"earlier_disposition_copy": True}]
    calls = Counter()
    decode = production_capture.table_rows

    def table(archive, name):
        calls[name] += 1
        return decode(archive, name)

    monkeypatch.setattr(production_capture, "table_rows", table)
    monkeypatch.setattr(archived_capture, "table_rows", table)
    facts = GenerationFacts(capture)
    first = AdmissionBaseline(capture, facts, scope)
    second = AdmissionBaseline(capture, facts, scope)
    assert facts.table("Machines") is facts.table("Machines")
    assert first.selected == second.selected == set(scope)
    assert first.facts.execution[ref] is capture["execution"][0]
    assert calls and max(calls.values()) == 1
    assert not set(calls) & {"WorkbenchProductionReports", "WorkbenchProductionReportRevisions"}


def test_archived_labels_and_arrangements_keep_saved_work_without_formula_replay(candidate_case, monkeypatch):
    from core.services.workbench.facts import candidate_archive, candidate_projection, candidate_tasks

    case = candidate_case
    scope, capture, _accepted_at = _admission(case)
    original = GenerationFacts(capture)
    ref = capture["execution"][0]["operation_ref"]
    first, archived_op = operation_labels(original, ref, original.operations[ref])
    second, _ = operation_labels(original, ref)
    base_labels = original.base_operation_labels(ref, archived_op)
    base_snapshot = copy.deepcopy(base_labels)
    assert first is second is base_labels
    compared_labels = _comparison_labels(AdmissionBaseline(capture, original, scope), ref)
    assert compared_labels is not base_labels
    assert compared_labels["execution_at_generation"] is not base_labels["execution_at_generation"]
    with pytest.raises(WorkbenchCommandRejected) as binding:
        operation_labels(original, ref, original.operations[ref] + 1)
    assert binding.value.code == "candidate_artifact_invalid"
    store = CandidateStore(case.conn)
    run_ref = case.conn.execute("SELECT run_ref FROM WorkbenchRunJobs").fetchone()[0]
    candidate = store.candidate(store.candidate_manifest(run_ref)[0]["candidate_ref"])
    rows = store.tasks(candidate["candidate_ref"])
    operation_calls, saved_operation = [], GenerationFacts.operation

    def read_operation(*args, **kwargs):
        operation_calls.append(args[1])
        return saved_operation(*args, **kwargs)

    with monkeypatch.context() as task_probe:
        task_probe.setattr(GenerationFacts, "operation", read_operation)
        validated = validate_candidate_tasks(store, candidate, original)
        intervals = validated.task_intervals
        projected = project_validated_tasks(validated.raw_tasks, original, intervals,
                                            prepared_tasks=validated.prepared_tasks)
    assert operation_calls == [row["operation_ref"] for row in rows]
    assert original.base_operation_labels(ref, archived_op) == base_snapshot
    repeated = project_validated_tasks(validated.raw_tasks, original, intervals,
                                       prepared_tasks=validated.prepared_tasks)
    assert projected == repeated
    again = validate_candidate_tasks(store, candidate, original)
    saved_intervals = again.task_intervals
    assert again.scheduled_op_ids == validated.scheduled_op_ids
    assert validated.raw_tasks is rows and saved_intervals == intervals
    batch_refs = capture["input"].settings["batch_refs"]
    actual_refs = captured_actual_operation_refs(original)
    closed_out = closed_out_delivery(original, frozenset())
    segments_by_row = {
        row["row_ref"]: arrangement_segments(
            source=row["source"],
            retention_reason=row["retention_reason"],
            interval=saved_intervals[row["row_ref"]],
            machine=row["machine"],
            operator=row["operator"],
            history=(),
        )
        for row in repeated
    }
    request = DeliveryRequest()
    indices = admit_decision_delivery(
        request, original, repeated, batch_refs, deferred_refs=frozenset(),
        incomplete_batch_ids=frozenset(candidate["artifact"]["metrics"]["completion"]["incomplete_batch_ids"]),
        intervals=saved_intervals, closed_out=closed_out, actual_refs=actual_refs,
    )
    diag_request = DelayDiagnosisRequest()
    register_run_candidate_delay(
        diag_request,
        facts=original,
        settings=capture["input"].settings,
        anchor_us=datetime_to_us(capture["input"].dates.start),
        tasks=repeated,
        intervals=saved_intervals,
        segments_by_row=segments_by_row,
        batch_indices=dict(zip(batch_refs, indices)),
        disposition=scope,
        deferred_refs=frozenset(),
        actual_refs=actual_refs,
        closed_out_refs=frozenset(),
        closed_out_actuals_by_batch={},
        occupied_by_op={},
        efforts_by_op={},
        relations_cache=run_process_relations(original),
        key_by_ref=original.archived_capture.entity_keys_by_ref,
        defer_reason_by_op_id={},
    )
    projected_dlv, projected_diag = project_archived_calendar_delivery_and_diagnosis(
        request, diag_request, facts=original, source_ref=run_ref
    )
    delivery = [{**projected_dlv.row(idx), "delay_diagnosis": projected_diag.stored(idx)} for idx in indices]
    source = DecisionSource(store, run_ref)
    occupancy, occupancy_intervals, _ = expand_resource_tasks(repeated, segments_by_row)
    assert source.resource_cohort["resources"] == resource_cohort([occupancy], task_intervals=[occupancy_intervals])
    assert source.delivery(candidate["candidate_ref"]) == delivery
    scheduled_reads, read_scheduled = [], candidate_projection.scheduled_ids

    def read_ids(row):
        scheduled_reads.append(row["candidate_ref"])
        return read_scheduled(row)

    with monkeypatch.context() as task_probe:
        # Both readers of a candidate's validated operations: the saved task check and adoption archive check.
        task_probe.setattr(candidate_tasks, "scheduled_ids", read_ids)
        task_probe.setattr(candidate_archive, "scheduled_ids", read_ids)
        ready_source = read_candidate_source(store, candidate["candidate_ref"])
        rich = ready_source.tasks
        summary = candidate_projection.candidate_summary(
            candidate,
            scope,
            scheduled_op_ids=ready_source.scheduled_op_ids,
            closed_out_ids=ready_source.closed_out_op_ids,
            unplanned_summary=candidate_projection.unplanned_reason_summary(
                candidate["artifact"],
                scope,
                missing_resource_policy=capture["input"].settings["missing_resource_policy"],
                scheduled_op_ids=ready_source.scheduled_op_ids,
                closed_out_op_ids=ready_source.closed_out_op_ids,
                hard_reason_by_op={},
                group_by_op_id={},
            ),
        )
        assert summary["completeness"] == "complete"
        assert summary == source.saved_candidate_catalog(candidate["candidate_ref"])
        assert scheduled_reads == [candidate["candidate_ref"]]
        assert ready_source.task_intervals == source.task_intervals(candidate["candidate_ref"]) == intervals
    assert rich == repeated
    assert ready_source.tasks is rich
    # 候选比较用的交付明细读逐批详情保存的那一行：交付行旁是从这侧已排任务按任务序号取出的并列末道工序，只覆盖受理批次。
    detail = source.delivery_detail(candidate["candidate_ref"])
    assert detail == [{**row, "last_operations": last_operations(
        row, [task for task in repeated if task["batch_ref"] == row["batch_ref"]])} for row in delivery]
    assert source._archive is None
    saved_rows = {row["batch_ref"]: row for row in delivery}
    assert {row["batch_ref"] for row in detail} == set(saved_rows) == set(capture["input"].settings["batch_refs"])
    assert all({key: value for key, value in row.items() if key != "last_operations"} == saved_rows[row["batch_ref"]]
               for row in detail)
    assert source.delivery(candidate["candidate_ref"]) == delivery
    assert intervals == {row["row_ref"]: (datetime.fromisoformat(row["start"]), datetime.fromisoformat(row["end"])) for row in projected}
    assert all("intervals" not in row and "task_intervals" not in row for row in projected)
    assert repeated[0]["process_type_ref"] is not None
    quantity = capture["execution"][0]["target_quantity"] + 1
    capture["execution"][0]["target_quantity"] = quantity
    scope[ref]["execution"]["target_quantity"] = quantity
    # Historical interpretation retains the saved value; generation owns the
    # formula and adoption validates against its current facts.
    saved = GenerationFacts(capture)
    AdmissionBaseline(capture, saved, scope)
    assert saved.execution[ref]["target_quantity"] == quantity
