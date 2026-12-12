"""Archived pressure and adoption use the same complete official operation set."""

from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from core.models.workbench_execution import ExecutionProjection
from core.models.workbench_piece_adoption import PieceAdoptionBlocked, PieceAdoptionScope, PieceOperationWork
from core.services.workbench.facts.official_scope_coverage import (
    OfficialScopeGaps,
    official_scope_coverage,
    official_scope_gaps,
)
from core.services.workbench.facts.production_capture import ProductionFactsCapture
from core.services.workbench.run.input_execution import verify_piece_quantities
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.piece_adoption_support import lower_input, split
from tests.workbench.run_candidate_adoption_support import INTENT, candidate, preview, service, snapshot
from tests.workbench.run_candidate_adoption_support import candidate_case as _case  # noqa: F401


def test_saved_permanent_coverage_agrees_with_real_adoption_gaps(candidate_case):
    """资源压力的覆盖与采用的缺口判定读同一份正式工序：只选 B1 时 B2 的工序没选进来；只选 B1、B1 又转待料时两类都说。"""
    case = candidate_case
    case.batch("B2")
    second = case.operation("B2")
    case.conn.commit()
    ref = candidate(case, case.settings("B1", "B2"))
    service(case.conn).adopt(ref, preview(case, ref), "coverage-full-official", INTENT)
    refs = {
        row["op_id"]: row["operation_ref"]
        for row in case.conn.execute(
            "SELECT operation_ref, op_id FROM WorkbenchRunCandidateTasks WHERE candidate_ref=?",
            (ref,),
        )
    }
    coverage = official_scope_coverage(refs.values(), [refs[case.op_id]])
    assert coverage == {"covers_official_scope": False, "official_operation_count": 2,
                        "covered_official_operation_count": 1, "missing_official_operations": [refs[second]]}
    official = frozenset(ProductionFactsCapture(case.conn).active_chassis_scope(1).plan_rows)
    unselected = official_scope_gaps(official, {case.op_id}, {})
    assert unselected == OfficialScopeGaps(deferred={}, unselected=frozenset({second}))
    assert unselected.wording() == ("上一版正式计划已排的 1 道工序所在的批次没有一起排产", "选全相关批次")
    both = official_scope_gaps(official, {case.op_id}, {case.op_id: "material_not_ready"})
    assert both == OfficialScopeGaps(deferred={case.op_id: "material_not_ready"}, unselected=frozenset({second}))
    assert both.wording() == (
        "上一版正式计划已排的 1 道工序本次因缺料暂未安排；上一版正式计划已排的 1 道工序所在的批次没有一起排产",
        "补齐物料，并选全相关批次")
    assert official_scope_gaps(official, {case.op_id, second}, {}).covered


def _mixed_piece_quantities():
    scope = PieceAdoptionScope((
        PieceOperationWork(1, "ORDINARY", None, 1, 3, ()),
        PieceOperationWork(2, "PIECES", None, 1, 3, ()),
        PieceOperationWork(3, "PIECES", "A", 2, 1, (2,)),
    ))
    refs = {work.op_id: f"{work.op_id:048x}" for work in scope.operations}
    projections = {
        refs[work.op_id]: ExecutionProjection(
            operation_ref=refs[work.op_id], current_task_ref=None, comparison_task_ref=None, plan_identity=None,
            target_quantity=work.target_quantity, target_basis="piece" if work.piece_id is not None else "batch",
            known_completed_quantity=0, quantity_complete=True, unknown_record_count=0, records_complete=True,
            first_actual_start=None, confirmed_finish=None, execution_state="unreported",
            completion_basis=None, data_quality="complete", remaining_quantity=work.target_quantity,
            open_pause=None, finish_estimate=None, has_effective_pause=False,
        ) for work in scope.operations
    }
    projections[refs[1]] = replace(
        projections[refs[1]], execution_state="complete", completion_basis="complete_reports",
        known_completed_quantity=3, quantity_complete=True, unknown_record_count=0, records_complete=True,
        data_quality="complete", remaining_quantity=0,
        first_actual_start="2026-09-09T08:00:00", confirmed_finish="2026-09-09T09:00:00",
    )
    return scope, refs, projections


def test_nonpiece_completion_can_share_a_run_with_strict_piece_quantities():
    scope, refs, projections = _mixed_piece_quantities()
    verify_piece_quantities(scope, refs, projections)


@pytest.mark.parametrize("operation", [("B2", None, 1), ("B1", None, 10), ("B1", "item-A", 20)])
def test_all_operations_require_known_completion_quantities(candidate_case, operation):
    case = candidate_case
    ids = split(case)
    case.batch("B2")
    ids["B2", None, 1] = case.operation("B2")
    case.conn.commit()
    cursor = datetime(2026, 9, 9, 8)
    plan_rows = []
    for key, op_id in ids.items():
        piece = key[1] if len(key) == 3 else key[0]
        target_qty = 1 if piece is not None else 3
        setup_hours, unit_hours = case.conn.execute(
            "SELECT setup_hours, unit_hours FROM BatchOperations WHERE id=?", (op_id,)
        ).fetchone()
        end = cursor + timedelta(hours=setup_hours + unit_hours * target_qty)
        plan_rows.append({
            "op_id": op_id,
            "machine_id": "M1",
            "operator_id": "O1",
            "start_time": cursor.isoformat(),
            "end_time": end.isoformat(),
        })
        cursor = end
    publish_official_plan(case.conn, 1, plan_rows)
    case.conn.commit()
    batch, piece, seq = operation
    op_id = ids[operation] if batch == "B2" else ids[piece, seq]
    # 报工数量不填就留空：这条报工是真实的缺数量记录，台账按“部分完成、数量不明”投影。
    outcome = case.command("create", case.task(1, op_id), case.values(None))
    assert outcome["result"] == "committed", outcome
    before = snapshot(case.conn)
    with pytest.raises(PieceAdoptionBlocked) as exc:
        lower_input(case, "B1", "B2")
    assert exc.value.code == "piece_execution_quantity_unproven"
    assert snapshot(case.conn) == before
