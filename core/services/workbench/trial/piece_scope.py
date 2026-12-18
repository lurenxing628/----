"""Preserve exact common/split predecessors in original and saved trial work."""

from __future__ import annotations

from dataclasses import dataclass
from itertools import chain
from typing import TYPE_CHECKING, Any, Callable, Dict, FrozenSet, Iterable, List, Mapping, Optional, Sequence, Tuple

from core.models.workbench_piece_adoption import PieceAdoptionBlocked, PieceAdoptionScope, PieceOperationWork
from core.models.workbench_trial import issue
from core.services.workbench.facts.piece_scope import batch_piece_work, piece_adoption_scope
from core.services.workbench.facts.preflight_dependencies import material_deferred_ids

if TYPE_CHECKING:
    from core.services.workbench.facts.preflight_checks import PreflightChecks
    from core.services.workbench.run.preflight_facts import LivePreflightFacts


def split_batch_work(
    batches: Mapping[str, Tuple[Sequence[Mapping[str, Any]], Any]],
) -> Tuple[Dict[str, List[PieceOperationWork]], List[Dict[str, Any]]]:
    """Each split batch's piece work (``batch_piece_work``) by batch id, from ``batches`` (batch id ->
    ``(its whole operation list, its quantity)``), or the issue naming each batch whose split structure breaks. Every
    batch is checked on its own, in batch order, so one broken batch neither hides nor blocks another."""
    works: Dict[str, List[PieceOperationWork]] = {}
    issues: List[Dict[str, Any]] = []
    for batch_id, (operations, quantity) in sorted(batches.items()):
        try:
            works[batch_id] = batch_piece_work(batch_id, operations, quantity)
        except PieceAdoptionBlocked as exc:
            issues.append(dict(issue(exc.code, str(exc)), batch_id=batch_id))
    return works, issues


def predecessor_refs(work: Iterable[PieceOperationWork], operation_refs: Mapping[int, str]) -> Dict[int, List[str]]:
    """Each operation's predecessors in ``work``, by op id, as permanent operation refs."""
    return {item.op_id: [operation_refs[key] for key in item.predecessor_op_ids] for item in work}


@dataclass(frozen=True)
class TrialPieceWork:
    """The split work one check proved for the batches still taking part (``evaluate_trial_piece_scope``): the split
    batches' checked work (``split``) and the plain batches selected with them (``plain``: batch id -> ``(its live
    operations, its quantity)``). Only the adoption reads the whole selection's split scope, so only it builds the
    plain batches' work and orders the scope (``scope``)."""

    split: Tuple[PieceOperationWork, ...]
    plain: Mapping[str, Tuple[Sequence[Mapping[str, Any]], Any]]

    def scope(self) -> PieceAdoptionScope:
        """The selection's split scope (``SelectedScope.piece_scope``): the split work with each plain batch's
        (``batch_piece_work``), in batch order."""
        plain_work = chain.from_iterable(
            batch_piece_work(batch_id, operations, quantity)
            for batch_id, (operations, quantity) in sorted(self.plain.items())
        )
        return piece_adoption_scope([*self.split, *plain_work])


def evaluate_trial_piece_scope(
    rows, effective_refs, live, settings, readiness_end_for: Callable[[str], str]
) -> Tuple[Optional[TrialPieceWork], List[Dict[str, Any]]]:
    """The split scope of the batches still taking part in the trial at one check, or the issues that break it, each
    naming its batch or task so only that batch's delivery is blocked.

    Those batches are the participating ones (``TrialOrigin.participating_batch_refs``) with a member taking part still
    effective (``effective_refs``) that are still the live batch under their permanent ref, a whole batch deferred
    without a trial row included; each counts its live quantity and its whole live operation list (its group of the
    closeout ``project_live`` judged, ``live["closeout_by_batch"]``), so a batch arranged only up to its common work
    still has its split stages checked. Only a split batch (one with a piece operation) is checked, each on its own:
    its structure, then the work its rows (``rows``, the participating rows at that check) leave out that a stage plan
    does not still leave waiting for material on the day ``readiness_end_for`` judges it by
    (``trial.materials.trial_readiness_end``), then its rows' predecessors. Without a split batch there is no split
    work; without an issue the work is the split batches' with the plain batches selected with them, whose scope the
    adoption builds (``TrialPieceWork.scope``)."""
    origin = live["origin"]
    facts: LivePreflightFacts = live["preflight_facts"]
    batches = live["capture"].index("Batches", "batch_id")
    operations = live["capture"].index("BatchOperations", "id")
    closeout_by_batch = live["closeout_by_batch"]
    taking_part = effective_refs & origin.participating_refs
    selected: Dict[str, Tuple[List[Mapping[str, Any]], Any]] = {}
    for batch_ref, batch in origin.batches.items():
        batch_id = batch["batch_id"]
        if facts.refs.get(("batch", batch_id)) == batch_ref and any(
            origin.refs_by_op_id[op["id"]] in taking_part for op in origin.operations[batch_id]
        ):
            # 仍有效的参与成员就是这一批的现场工序，所以结案闭包里必有这一批的分组。
            selected[batch_id] = (
                [operations[op_id] for op_id in closeout_by_batch[batch_id]], batches[batch_id]["quantity"]
            )
    split = {batch_id: item for batch_id, item in selected.items() if any(op["piece_id"] is not None for op in item[0])}
    if not split:
        return None, []
    works, issues = split_batch_work(split)
    split_rows = [row for row in rows if row["original"]["batch"]["batch_id"] in works]
    expected = predecessor_refs(chain.from_iterable(works.values()), facts.operation_refs)
    incomplete = _incomplete_batches(split_rows, expected, live, operations, settings, readiness_end_for)
    issues.extend(
        dict(
            issue("piece_scope_incomplete", "试调要包含全部共同工序和分件工序，现在有缺漏。请点「刷新当前试调」重新试调。"),
            batch_id=batch_id,
        )
        for batch_id in sorted(incomplete)
    )
    # 有缺漏的批次已整批报出，前后关系只核其余分件批次的行。
    issues.extend(
        issue(
            "piece_dependency_mismatch",
            "原共同工序或分件工序的前后关系和完整范围对不上。请点「刷新当前试调」重新试调。",
            row["task_ref"],
        )
        for row in split_rows
        if row["original"]["batch"]["batch_id"] not in incomplete
        and row["original"]["predecessor_operation_refs"] != expected[row["original"]["operation"]["id"]]
    )
    if issues:
        return None, issues
    plain = {batch_id: item for batch_id, item in selected.items() if batch_id not in split}
    return TrialPieceWork(tuple(chain.from_iterable(works.values())), plain), []


def _incomplete_batches(rows, expected, live, operations, settings, readiness_end_for) -> FrozenSet[str]:
    """The batches with scope work (``expected``) that ``rows`` leave out and that is not work a stage plan
    still leaves waiting for material."""
    missing = expected.keys() - {row["original"]["operation"]["id"] for row in rows}
    if missing and settings["material_strategy"] == "stage":
        facts: LivePreflightFacts = live["preflight_facts"]
        checks: PreflightChecks = facts.checks()
        batches = live["capture"].index("Batches", "batch_id")
        deferred = []
        for op_id in missing:
            op = operations[op_id]
            judged = {**settings, "end_date": readiness_end_for(facts.operation_refs[op_id])}
            problems, _day = checks.operation_readiness(batches[op["batch_id"]], op, judged)
            deferred.append({"op_id": op_id, "status": "skipped", "issues": problems})
        missing -= material_deferred_ids(deferred, settings)
    return frozenset(operations[op_id]["batch_id"] for op_id in missing)
