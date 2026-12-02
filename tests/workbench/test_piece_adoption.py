"""Shared candidate proof remains local to its read snapshot."""

import pytest

from core.models.workbench_piece_adoption import PieceAdoptionBlocked
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.run import input_execution, piece_adoption
from core.services.workbench.run.input import prepare_solver_input
from core.services.workbench.run.input_runtime import prepare_solver_resources
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.piece_adoption_support import lower_input, slot_payload, split
from tests.workbench.piece_chain_support import trial_case as trial_case  # noqa: F401
from tests.workbench.run_compute_support import admitted_dispositions, compute_admitted, prepare_run_input


def test_piece_candidates_reuse_proof_but_adoption_rechecks_current_quantities(trial_case, monkeypatch):
    case = trial_case
    split(case)
    quantity_checks = []
    original = input_execution.verify_piece_quantities

    def count_quantities(scope, refs, projections):
        quantity_checks.append(scope)
        return original(scope, refs, projections)

    monkeypatch.setattr(input_execution, "verify_piece_quantities", count_quantities)
    prepared = lower_input(case)
    payload = slot_payload(prepared)
    with candidate_read_snapshot(case.conn):
        calendar = prepare_solver_resources(prepared, prepare_solver_input(prepared)).calendar_engine
        context = piece_adoption.prepare_piece_validation_context(case.conn, prepared)
        for _ in range(2):
            piece_adoption.validate_piece_candidate(
                case.conn, prepared=prepared, calendar=calendar, payload=payload, context=context
            )
    assert quantity_checks == [prepared.piece_scope]

    publish_official_plan(
        case.conn,
        1,
        [
            {
                "op_id": row.op_id,
                "machine_id": row.machine_id,
                "operator_id": row.operator_id,
                "start_time": row.start_time.isoformat(),
                "end_time": row.end_time.isoformat(),
            }
            for row in payload
        ],
    )
    case.conn.commit()
    outcome = case.command("create", case.task(1, case.op_id), case.values(None))
    assert outcome["result"] == "committed", outcome
    with pytest.raises(PieceAdoptionBlocked) as caught:
        prepare_run_input(case.conn, case.settings("B1"), case.projections("B1"), include_efforts=False)
    assert caught.value.code == "piece_execution_quantity_unproven"
    assert quantity_checks == [prepared.piece_scope, prepared.piece_scope]


def test_reused_piece_scope_still_proves_disposition_identity(trial_case):
    case = trial_case
    ops = split(case)
    settings = case.settings("B1")
    dispositions = admitted_dispositions(case.conn, settings, case.projections("B1"))
    case.conn.execute("UPDATE BatchOperations SET seq=50 WHERE id=?", (ops[None, 40],))
    case.conn.commit()
    with pytest.raises(PieceAdoptionBlocked) as caught:
        compute_admitted(case.conn, settings, case.projections("B1"), dispositions)
    assert caught.value.code == "piece_identity_changed"
