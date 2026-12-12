"""Stored JSON and DTO snapshots retain their exact rejection boundaries."""

from contextlib import nullcontext
from datetime import datetime

from core.models.content import content_text
from core.models.workbench_execution import ExecutionProjection
from core.models.workbench_execution_input import MAX_OPERATIONS
from core.services.workbench.facts import candidate_facts, run_input_codec
from core.services.workbench.facts.run_input_codec import prepare_execution_projections, restore_execution_projections
from core.services.workbench.run import worker as worker_mod
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests.workbench.execution_ledger_support import ledger_case as ledger_fixture  # noqa: F401
from tests.workbench.run_jobs_support import job_case as job_fixture  # noqa: F401


def test_prepared_execution_retains_all_fields_without_materializing_public_dtos(ledger_case, monkeypatch):
    case = ledger_case
    task_ref = case.task(1, case.op_id)
    created = case.command("create", task_ref, case.values(2))["data"]["rows"][0]
    case.command("correct", created["report_ref"], {"original_revision_ref": created["revision_ref"],
                 "completed_quantity": 3, "reason": "保留原修订链"})
    original = case.task_projection(task_ref).to_dict()
    before = content_text(original)
    calls = []
    for dto in (run_input_codec.ExecutionProjection, run_input_codec.ProductionReport):
        original_init = dto.__init__

        def observed(self, *args, _init=original_init, **kwargs):
            calls.append(type(self).__name__)
            _init(self, *args, **kwargs)

        monkeypatch.setattr(dto, "__init__", observed)
    original_reports = original["reports"]
    original_first_report = original_reports[0]
    prepared = prepare_execution_projections([original])
    assert calls == []
    row = prepared.by_ref[original["operation_ref"]]
    assert row is original
    assert prepared.plan_identity is original["plan_identity"]
    assert original["reports"] is original_reports and original["reports"][0] is original_first_report
    assert type(original["reports"][0]) is dict
    values = dict(row, reports=[dict(report) for report in row["reports"]])
    assert content_text(values) == before
    restored = restore_execution_projections(prepared)
    assert calls == ["ProductionReport", "ExecutionProjection"]
    assert original["reports"] is original_reports and original["reports"][0] is original_first_report
    assert type(original["reports"][0]) is dict
    assert restored.plan_identity is original["plan_identity"]
    assert content_text(restored.by_ref[original["operation_ref"]].to_dict()) == before
    assert content_text(original) == before


def _unreported_snapshot():
    return ExecutionProjection(
        operation_ref="1" * 48, current_task_ref=None, comparison_task_ref=None, plan_identity=None,
        target_quantity=3, target_basis="batch", known_completed_quantity=0, quantity_complete=True,
        unknown_record_count=0, records_complete=True, first_actual_start=None, confirmed_finish=None,
        execution_state="unreported", completion_basis=None, data_quality="complete", remaining_quantity=3,
        open_pause=None, finish_estimate=None, has_effective_pause=False,
    ).to_dict()


def test_worker_snapshot_restore_prepares_full_archived_scope_once_without_losing_rows(job_case, monkeypatch):
    original = _unreported_snapshot()
    payload = [dict(original, operation_ref=f"{index:048x}") for index in range(MAX_OPERATIONS + 1)]
    prepared_scope = prepare_execution_projections(payload)
    restored = restore_execution_projections(prepared_scope)
    assert len(restored.by_ref) == MAX_OPERATIONS + 1
    assert list(restored.by_ref) == [row["operation_ref"] for row in payload]
    assert [row.operation_ref for row in restored.by_ref.values()] == [row["operation_ref"] for row in payload]
    assert all(type(row) is ExecutionProjection and row.remaining_quantity == 3 for row in restored.by_ref.values())
    assert payload[0] == dict(original, operation_ref="0" * 48)

    accepted = job_case.accept()
    prepare = run_input_codec.prepare_execution_projections
    preparations = []

    def prepare_once(rows):
        preparations.append(len(rows))
        return prepare(rows)

    monkeypatch.setattr(run_input_codec, "prepare_execution_projections", prepare_once)
    monkeypatch.setattr(worker_mod, "prepare_execution_projections", prepare_once)
    monkeypatch.setattr(candidate_facts, "prepare_execution_projections", prepare_once)
    result = WorkbenchRunWorker(job_case.conn, clock=datetime.now).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    assert result is not None and result["state"] == "complete"
    assert preparations == [1]
