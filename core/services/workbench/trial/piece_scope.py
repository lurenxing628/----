"""Preserve exact common/split predecessors in original and saved trial work."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional, Tuple

from core.models.workbench_piece_adoption import PieceAdoptionBlocked, PieceAdoptionScope
from core.models.workbench_trial import issue
from core.services.workbench.facts.piece_scope import build_piece_adoption_scope
from core.services.workbench.facts.preflight_dependencies import material_deferred_ids

if TYPE_CHECKING:
    from core.services.workbench.facts.preflight_checks import PreflightChecks
    from core.services.workbench.run.preflight_facts import PreflightFacts


def trial_piece_scope(
    rows, all_ops, operation_refs
) -> Tuple[PieceAdoptionScope, Dict[int, List[str]]]:
    quantities = {row["original"]["batch"]["batch_id"]: row["original"]["batch"]["quantity"] for row in rows}
    operations = [op for op in all_ops.values() if op["batch_id"] in quantities]
    scope = build_piece_adoption_scope(operations, quantities)
    by_id: Dict[int, List[str]] = {
        work.op_id: [operation_refs[key] for key in work.predecessor_op_ids]
        for work in scope.operations
    }
    return scope, by_id


def evaluate_trial_piece_scope(
    rows, live, settings, readiness_end_for: Callable[[str], str]
) -> Tuple[Optional[PieceAdoptionScope], List[Dict[str, Any]]]:
    """The split scope of ``rows``' batches, or the issue that breaks it. A stage plan may leave out only work still
    waiting for material on the day ``readiness_end_for`` judges it by (``trial.materials.trial_readiness_end``)."""
    if not any(row["original"]["operation"]["piece_id"] is not None for row in rows):
        return None, []
    operations = live["capture"].index("BatchOperations", "id")
    try:
        scope, expected = trial_piece_scope(
            rows, operations, live["preflight_facts"].operation_refs
        )
    except PieceAdoptionBlocked as exc:
        return None, [issue(exc.code, str(exc))]
    if not _complete_or_deferred_scope(rows, expected, live, operations, settings, readiness_end_for):
        return None, [
            issue("piece_scope_incomplete", "试调要包含全部共同工序和分件工序，现在有缺漏。请点「刷新当前试调」重新试调。")
        ]
    issues = []
    for row in rows:
        original = row["original"]
        if original["predecessor_operation_refs"] != expected[original["operation"]["id"]]:
            issues.append(
                issue(
                    "piece_dependency_mismatch",
                    "原共同工序或分件工序的前后关系和完整范围对不上。请点「刷新当前试调」重新试调。",
                    row["task_ref"],
                )
            )
    if issues:
        return None, issues
    return scope, []


def _complete_or_deferred_scope(rows, expected, live, operations, settings, readiness_end_for):
    present = {row["original"]["operation"]["id"] for row in rows}
    if len(rows) != len(present) or present - set(expected):
        return False
    missing = set(expected) - present
    if not missing:
        return True
    if settings["material_strategy"] != "stage":
        return False
    facts: PreflightFacts = live["preflight_facts"]
    checks: PreflightChecks = facts.checks()
    batches = live["capture"].index("Batches", "batch_id")
    deferred = []
    for op_id in missing:
        op = operations[op_id]
        judged = {**settings, "end_date": readiness_end_for(facts.operation_refs[op_id])}
        problems, _day = checks.operation_readiness(batches[op["batch_id"]], op, judged)
        deferred.append({"op_id": op_id, "status": "skipped", "issues": problems})
    return missing == material_deferred_ids(deferred, settings)
