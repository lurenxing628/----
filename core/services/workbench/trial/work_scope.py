"""How a trial's source work stands against live production, judged once per check for every reader of it.

A trial member's work is the batch and operation fields that decide it. Adoption rechecks every participating batch's
whole work contract (``BATCH_WORK_FIELDS``, ``OP_WORK_FIELDS``). The current side's delivery still vouches for a
batch's estimated finish while the fields that estimate reads are unchanged (``DELIVERY_BATCH_WORK_FIELDS``,
``OP_WORK_FIELDS``): lateness is judged by the head the batch shows (``TrialOrigin.delivery_batches``) on both
sides, and an operation's code and type name only show.
"""

from collections import Counter
from functools import cached_property
from typing import Dict, FrozenSet, NamedTuple

from core.services.workbench.facts.plan_closeout import is_valid_completed_execution
from core.services.workbench.facts.version_archive import withdrawn_batch_refs
from core.services.workbench.facts.work_freshness import (
    OP_WORK_FIELDS,
    batch_work_fields,
    delivery_batch_work_fields,
    execution_semantics,
    same_operation_entity_refs,
    same_work_fields,
)


def _same_slot_resources(current, live_refs) -> bool:
    """Whether a trial row's current slot still names the live machine and operator under their permanent refs. An
    arrangement's business key and ref come in pairs from its construction (the draft's base rows, an edit, an
    execution anchor); an external one holds neither."""
    return all(
        current[kind + "_id"] is None or live_refs.get((kind, current[kind + "_id"])) == current[kind + "_ref"]
        for kind in ("machine", "operator")
    )


def _report_periods(execution) -> Counter:
    """An execution's reports as their actual periods and resources, in any order."""
    return Counter(
        (report["actual_start"], report["actual_end"], report["actual_machine_ref"], report["actual_operator_ref"])
        for report in execution["reports"]
    )


def same_completion(baseline, current) -> bool:
    """Whether ``current`` is still the completion ``baseline`` recorded: both valid completed executions, their
    reports at the same actual periods on the same resources and as many times. One snapshot read on both sides (a row
    out of the trial's effective scope settled over its admission's frozen execution) is its own completion when it is
    valid."""
    if baseline is current:
        return is_valid_completed_execution(baseline)
    return (
        is_valid_completed_execution(baseline)
        and is_valid_completed_execution(current)
        and _report_periods(baseline) == _report_periods(current)
    )


def is_standing_completion(row, admission_execution, stage_execution) -> bool:
    """Whether ``row``'s draft fixed it at completed actuals (execution anchor basis ``completed_actuals``) that
    still are its stage's completion (``stage_execution`` still ``same_completion`` as ``admission_execution``)."""
    anchor = row["original"].get("execution_anchor")
    return (
        anchor is not None
        and anchor["basis"] == "completed_actuals"
        and same_completion(admission_execution[row["operation_ref"]], stage_execution)
    )


def standing_completions_of(rows, admission_execution, execution) -> FrozenSet[str]:
    """The operation refs of ``rows`` whose draft fixed them at completed actuals (execution anchor basis
    ``completed_actuals``) that still are their stage's completion: ``execution`` (by operation ref; the live one for a
    draft, the saved one for a scenario) still the completion the draft admission recorded (``admission_execution``,
    ``same_completion``). The protection and the current side's point witness read this one verdict."""
    return frozenset(
        row["operation_ref"]
        for row in rows
        if is_standing_completion(row, admission_execution, execution[row["operation_ref"]])
    )


def _progressed(admitted, current) -> bool:
    """Whether a member the current side estimates moved on since the draft's creation, judged by
    ``work_freshness.execution_semantics`` (ignoring remarks, actors and revisions while tracking periods, resources,
    quantities, pause state and finish estimate)."""
    return execution_semantics(admitted) != execution_semantics(current)


class CurrentDelivery(NamedTuple):
    """The current side's verdict on the source batches (``TrialLiveWork.current_delivery``), by batch id."""

    #: Batches whose current delivery this check no longer vouches for: that side shows them unknown.
    stale_batch_ids: FrozenSet[str]
    #: Batches the current side delivers wholly by completed actuals that still stand at their admitted finish.
    whole_actual_batch_ids: FrozenSet[str]


class TrialLiveWork:
    """One check's comparison of the trial's source work (``TrialOrigin``, the rows' original anchors) with this
    transaction's live production (``trial.facts.project_live``), built once by ``TrialValidator`` and read by the
    protection, the current side's delivery (``TrialEvaluation.live_work``) and the adoption.

    Each part is judged by permanent refs against the source's own batches (``TrialOrigin.batches``, never the heads
    the batches show) and computed when first read: a draft's reads never pay for the adoption's work check."""

    def __init__(self, origin, rows, live):
        self._origin, self._rows, self._live = origin, rows, live
        self._operation_refs = live["preflight_facts"].operation_refs
        self._identities: Dict[str, bool] = {}

    def live_identity(self, op_id, operation_ref) -> bool:
        """Whether the source operation's permanent ref is still the live one (not deleted or replaced since)."""
        return self._operation_refs.get(op_id) == operation_ref

    @cached_property
    def standing_completions(self) -> FrozenSet[str]:
        """The rows whose draft completed anchor is still the live completion (``standing_completions_of``)."""
        return standing_completions_of(self._rows, self._origin.admission["execution"], self._live["execution"])

    def _same_identities(self, batch_ref, batch_id) -> bool:
        """Whether the source batch is still the live batch under its permanent ref holding exactly its source
        operations under theirs: an operation added, deleted, replaced or rebuilt under its number since breaks it.
        Judged once per source batch on this check, a broken batch included: the current side's delivery and the
        adoption ask the same question.

        A source batch still under its permanent ref is one of the trial's batches whose closeout ``project_live``
        judged, so its live operations are its group of that closeout (``live["closeout_by_batch"]``); a live batch
        whose operations were all deleted has no group there."""
        if batch_ref not in self._identities:
            origin, refs = self._origin, self._operation_refs
            self._identities[batch_ref] = self._live["preflight_facts"].refs.get(("batch", batch_id)) == batch_ref and {
                op_id: refs[op_id] for op_id in self._live["closeout_by_batch"].get(batch_id, ())
            } == {op["id"]: origin.refs_by_op_id[op["id"]] for op in origin.operations[batch_id]}
        return self._identities[batch_ref]

    @cached_property
    def identity_changed_batch_refs(self) -> FrozenSet[str]:
        """The batches taking part in the trial (``TrialOrigin.participating_batch_refs``) that no longer name the live
        entities their work and slots named: a member taking part (``participating_refs``, arranged or deferred for
        material without a row alike) whose operation names a machine, operator, supplier or type that by its business
        key no longer is the permanent entity the trial's work named (``same_operation_entity_refs`` over
        ``TrialOrigin.work_entity_refs``), or a row taking part whose current slot no longer names the live machine or
        operator under its permanent ref (``_same_slot_resources``): deleted, or deleted and rebuilt under the same code
        since. The adoption and the current side's delivery read this one verdict once the check's rows are settled."""
        origin = self._origin
        live_refs = self._live["preflight_facts"].refs
        work_refs = origin.work_entity_refs
        changed = {
            batch_ref
            for batch_ref in origin.participating_batch_refs
            if not all(
                same_operation_entity_refs(op, work_refs, live_refs)
                for op in origin.operations[origin.batches[batch_ref]["batch_id"]]
                if origin.refs_by_op_id[op["id"]] in origin.participating_refs
            )
        }
        changed.update(
            row["original"]["batch_ref"]
            for row in self._rows
            if row["operation_ref"] in origin.participating_refs and not _same_slot_resources(row["current"], live_refs)
        )
        return frozenset(changed)

    @cached_property
    def current_delivery(self) -> CurrentDelivery:
        """The source batches whose current (``after``) delivery this check no longer vouches for, and those it
        delivers wholly by actuals that still stand.

        The completed actuals that side counts (closed-out members and ``completed_actuals`` anchors, at the
        admission's confirmed finish) must still be the live valid completions at that finish, and a closed-out batch
        still the trial's batch closed out. A participating batch (``TrialOrigin.participating_batch_refs``) must also
        not have been withdrawn from the current official plan since, must still be the live batch with exactly its
        source operations (``_same_identities``) and, unless its whole work is such actuals (their finish is history,
        not an estimate), every member the side estimates must not have moved on since the admission (``_progressed``),
        the fields the estimate reads must be unchanged (``DELIVERY_BATCH_WORK_FIELDS``, ``OP_WORK_FIELDS``) and its
        work and slots must still name the live entities (``identity_changed_batch_refs``)."""
        origin, live = self._origin, self._live
        live_execution, admission_execution = live["execution"], origin.admission["execution"]
        actual_ids = set(origin.closed_out_op_ids)
        for row in self._rows:
            anchor = row["original"].get("execution_anchor")
            if anchor is not None and anchor["basis"] == "completed_actuals":
                actual_ids.add(row["original"]["operation"]["id"])
        closed_out = live["closed_out_trial_batch_ids"]
        withdrawn = withdrawn_batch_refs(live["capture"].table("ScheduleBatchWithdrawals"), live["baseline"]["version"])
        live_batches = live["capture"].index("Batches", "batch_id")
        live_operations = live["capture"].index("BatchOperations", "id")
        delivery_batch_fields = delivery_batch_work_fields(
            ready_check=origin.source.settings["ready_check"]
        )
        stale, whole_actual = set(), set()
        for batch_ref, batch in origin.batches.items():
            batch_id = batch["batch_id"]
            members = origin.operations[batch_id]
            actual = [origin.refs_by_op_id[op["id"]] for op in members if op["id"] in actual_ids]
            if any(
                not is_valid_completed_execution(live_execution[ref])
                or live_execution[ref]["confirmed_finish"] != admission_execution[ref]["confirmed_finish"]
                for ref in actual
            ) or (any(op["id"] in origin.closed_out_op_ids for op in members) and batch_id not in closed_out):
                stale.add(batch_id)
                continue
            whole = len(actual) == len(members)
            if batch_ref in origin.participating_batch_refs:
                if batch_ref in withdrawn or not self._same_identities(batch_ref, batch_id):
                    stale.add(batch_id)
                    continue
                if not whole and (
                    any(
                        _progressed(admission_execution[ref], live_execution[ref])
                        for ref in (origin.refs_by_op_id[op["id"]] for op in members if op["id"] not in actual_ids)
                    )
                    or not same_work_fields(batch, live_batches[batch_id], delivery_batch_fields)
                    or any(not same_work_fields(op, live_operations[op["id"]], OP_WORK_FIELDS) for op in members)
                    or batch_ref in self.identity_changed_batch_refs
                ):
                    stale.add(batch_id)
                    continue
            if whole:
                whole_actual.add(batch_id)
        return CurrentDelivery(frozenset(stale), frozenset(whole_actual))

    @cached_property
    def adoption_work_valid(self) -> bool:
        """Whether every batch taking part in the trial is still the live one with exactly its source operations
        (``_same_identities``) and its work fields (``BATCH_WORK_FIELDS``), and every member taking part
        (``TrialOrigin.participating_refs``) still holds its operation work (``OP_WORK_FIELDS``): a member out of the
        trial since the draft was created is not the scenario's to answer for."""
        origin = self._origin
        live_batches = self._live["capture"].index("Batches", "batch_id")
        live_operations = self._live["capture"].index("BatchOperations", "id")
        adoption_batch_fields = batch_work_fields(
            ready_check=origin.source.settings["ready_check"]
        )
        for batch_ref in origin.participating_batch_refs:
            batch = origin.batches[batch_ref]
            batch_id = batch["batch_id"]
            if not self._same_identities(batch_ref, batch_id) or not same_work_fields(
                batch, live_batches[batch_id], adoption_batch_fields
            ):
                return False
            if any(
                not same_work_fields(op, live_operations[op["id"]], OP_WORK_FIELDS)
                for op in origin.operations[batch_id]
                if origin.refs_by_op_id[op["id"]] in origin.participating_refs
            ):
                return False
        return True
