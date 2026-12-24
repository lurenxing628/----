"""Trial projections read the same saved requirement and changeover facts."""

from dataclasses import replace
from itertools import chain
from typing import AbstractSet, Any, Callable, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple, Union

from core.models.enums import OperationRequirementRole
from core.models.workbench_changeover import (
    ARRANGEMENT_CONFLICT_CODE,
    CHANGEOVER_METRIC_VERSION,
    ChangeoverArrangement,
)
from core.models.workbench_run_effort import public_operation_effort
from core.services.workbench.facts.candidate_facts import operation_type_ref
from core.services.workbench.facts.changeover_scans import (
    ChangeoverInput,
    ChangeoverScan,
    changeover_input,
    scan_changeover_inputs,
)
from core.services.workbench.facts.changeovers import (
    internal_actual_occupancies,
    unarranged_actual_arrangements,
    valid_reported_operation_refs,
)
from core.services.workbench.facts.decision_metrics import METRIC_DEFINITIONS_BY_KEY, metric_delta
from core.services.workbench.facts.operation_effort_evidence import archived_standard_effort
from core.services.workbench.facts.plan_closeout import is_valid_completed_execution
from core.services.workbench.facts.preparation_projection import (
    PREPARATION_METRIC_VERSION,
    build_external_group_labels,
    operation_allocation,
    preparation_summary,
    project_operation_effort,
    public_preparation_metrics,
    public_preparation_roles,
    resolve_external_group_label,
)
from core.services.workbench.facts.trial_origin import BATCH_WITHDRAWN, IDENTITY_CHANGED, TrialSource
from core.services.workbench.facts.trial_policy import public_source_identity
from core.services.workbench.facts.trial_source_official import OfficialTrialSource
from core.services.workbench.plan.official_persistence import AdoptedResource
from core.services.workbench.run.schedule_row_constraints import COMPLETED_ACTUAL

from .arrangements import TrialLabels, held_type, is_new_slot
from .effort import member_execution
from .occupancy import UnarrangedActuals

_FROZEN_MESSAGES = {
    BATCH_WITHDRAWN: "所在批次已从正式计划撤出，此处仅保留建稿时的历史记录，不计入本次汇总。",
    IDENTITY_CHANGED: "这道工序已删除或被替换，此处仅保留建稿时的历史记录，不计入本次汇总。",
}


def _operation_label(op: Mapping[str, Any]) -> str:
    suffix = f"（分件 {op['piece_id']}）" if op["piece_id"] else ""
    return f"{op['batch_id']} · {op['seq']} {op['op_type_name']}{suffix}"


def saved_scenario_execution(saved: Mapping[str, Any], rows: Sequence[Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Reconstruct save-time execution map from arranged ``saved["tasks"]`` plus ``saved["unplanned_execution"]``."""
    result = {row["operation_ref"]: task["execution"] for task, row in zip(saved["tasks"], rows)}
    result.update(saved["unplanned_execution"])
    return result


def effective_closed_out_unarranged_refs(
    contexts: Mapping[str, Mapping[str, Any]],
    effective_refs: AbstractSet[str],
    current_execution: Mapping[str, Mapping[str, Any]],
) -> FrozenSet[str]:
    """Effective closed-out unarranged members whose execution at this timepoint is still a valid completion."""
    return frozenset(
        ref
        for ref, context in contexts.items()
        if not context["arranged"]
        and context["closed_out"]
        and ref in effective_refs
        and is_valid_completed_execution(current_execution[ref])
    )


def _side_effort(
    name,
    context,
    runtime,
    evidence,
    *,
    exec_for_project: Mapping[str, Any],
    external_group_label: Optional[str],
    standard=None,
):
    op, execution = context["operation"], context["execution"]
    standard = archived_standard_effort(op, execution) if standard is None else standard
    is_before = name == "before"
    after_completed = not is_before and exec_for_project["execution_state"] == "complete"
    allocation_state = operation_allocation(
        runtime,
        arranged=context["arranged"],
        source=op["source"],
        deferred=context["source_deferred"],
        available=True,
        closed_out=after_completed,
    )
    value = project_operation_effort(
        runtime,
        standard,
        allocation_state=allocation_state,
        source=op["source"],
        execution=exec_for_project,
        evidence_source=evidence,
        external_group_label=external_group_label,
    )
    if not context["arranged"] and after_completed and runtime is None and op["source"] != "external":
        value.update(
            state="complete",
            data_gaps=[],
            setup_standard_us=0,
            processing_standard_us=0,
            required_standard_us=0,
        )
    elif not is_before and runtime is None and context["arranged"]:
        # 当前需求账本没有这道已排工序的记录（续占与暂停余段已由 operation_effort_ledger 建账，不走这里）：需求角色取自当前执行态。
        state_name = exec_for_project["execution_state"]
        role = (
            OperationRequirementRole.COMPLETED.value
            if state_name == "complete"
            else OperationRequirementRole.RETAINED.value
            if state_name == "unreported"
            else OperationRequirementRole.EXECUTION.value
        )
        value.update(requirement_role=role, allocation_state="external" if op["source"] == "external" else role)
    return value


def after_preparation_rows(
    after,
    *,
    current_execution: Mapping[str, Mapping[str, Any]],
    current_evidence,
    contexts,
    effective_refs,
) -> List[Dict[str, Any]]:
    """The current side's rows from ``after``, the current requirement ledger already admitted by operation, for the
    members still effective (``effective_refs``, ``TrialOrigin.effective_refs``)."""
    rows = []
    for ref, context in contexts.items():
        if ref not in effective_refs:
            continue
        row = _side_effort(
            "after",
            context,
            after.get(ref),
            current_evidence,
            exec_for_project=current_execution[ref],
            external_group_label=None,
        )
        row["operation_ref"] = ref
        row["arranged"] = context["arranged"]
        rows.append(row)
    return rows


def preparation_projection(
    admission,
    before,
    after,
    *,
    current_execution: Mapping[str, Mapping[str, Any]],
    current_evidence,
    contexts,
    effective_refs,
    exit_reasons: Mapping[str, str],
    closed_out_unarranged_refs: AbstractSet[str],
    trial_rows,
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Any]]:
    """The immutable source and the explicit current ledger remain distinct: ``before`` is the source's requirement
    ledger and ``after`` the current one, each already admitted with member ``op_id`` checks. Every member has both
    sides (published in hours, ``public_operation_effort``) plus ``counted_in_after`` / ``frozen_reason``; the source total counts all members while the current total
    counts only ``effective_refs``. A row's current side reads the execution its check settled it over
    (``TrialRowFacts.execution`` in ``trial_rows``), a member without a row its own (``member_execution``). Effective
    closed-out unarranged members still complete at this timepoint (omitted from both ``tasks`` and
    ``unplanned_operations``) are returned under ``closed_out_operations``. Both sides' summaries add the rows' whole
    microseconds and publish hours once (``public_preparation_metrics``); the summary's ``deltas`` are the decision
    overview's preparation differences (``metric_delta``), each keeping the reason of the side missing its value."""
    pairs, summary_rows, closed_out_operations = {}, {"before": [], "after": []}, []
    origin = public_source_identity(admission["source"])
    group_labels = build_external_group_labels(
        (
            context["operation"]["batch_id"],
            records[ref]["external_group_id"],
            context["operation"]["piece_id"],
            context["operation"]["seq"],
        )
        for ref, context in contexts.items()
        for records in (before, after)
        if ref in records
    )
    for ref, context in contexts.items():
        op, execution = context["operation"], context["execution"]
        standard = archived_standard_effort(op, execution)
        is_effective = ref in effective_refs
        after_execution = (
            trial_rows[ref].execution
            if context["arranged"]
            else member_execution(
                ref,
                effective_refs=effective_refs,
                live_execution=current_execution,
                admission_execution=admission["execution"],
            )
        )
        if is_effective:
            frozen_reason = None
        else:
            exit_code = exit_reasons.get(ref, IDENTITY_CHANGED)
            frozen_reason = {"code": exit_code, "message": _FROZEN_MESSAGES[exit_code]}
        pair: Dict[str, Any] = {"counted_in_after": is_effective, "frozen_reason": frozen_reason}
        for name, records, evidence, exec_for_project in (
            ("before", before, origin, execution),
            ("after", after, current_evidence, after_execution),
        ):
            runtime = records.get(ref)
            group_label = resolve_external_group_label(
                group_labels,
                batch_id=op["batch_id"],
                group_ref=None if runtime is None else runtime["external_group_id"],
                piece_id=op["piece_id"],
            )
            value = _side_effort(
                name,
                context,
                runtime,
                evidence,
                exec_for_project=exec_for_project,
                external_group_label=group_label,
                standard=standard,
            )
            pair[name] = public_operation_effort(value)
            if name == "before" or is_effective:
                value.update(operation_ref=ref, arranged=context["arranged"])
                summary_rows[name].append(value)
        pairs[ref] = pair
        if ref in closed_out_unarranged_refs:
            closed_out_operations.append(
                {
                    "operation_ref": ref,
                    "batch_ref": context["batch_ref"],
                    "piece_id": op["piece_id"],
                    "sequence": op["seq"],
                    "batch_id": context["batch"]["batch_id"],
                    "process_label": op["op_type_name"],
                    "operation_effort": pair,
                }
            )
    summaries = {name: preparation_summary(values) for name, values in summary_rows.items()}
    return pairs, {
        "metric_version": PREPARATION_METRIC_VERSION,
        "scope": "full_admission",
        "before": public_preparation_metrics(summaries["before"]["metrics"]),
        "after": public_preparation_metrics(summaries["after"]["metrics"]),
        "deltas": {
            key: metric_delta(METRIC_DEFINITIONS_BY_KEY[key], summaries["after"]["metrics"][key], value)
            for key, value in summaries["before"]["metrics"].items()
        },
        "role_totals": {name: public_preparation_roles(summary["role_totals"]) for name, summary in summaries.items()},
        "coverage": {name: summary["coverage"] for name, summary in summaries.items()},
        "closed_out_operations": closed_out_operations,
    }


class _TypeIdentities:
    """A current-side reading that names nothing and builds no name index: each arrangement's type and resource
    identity alone. History window metrics count changeovers by type and machine identity
    (``current_changeover_input``)."""

    def __init__(self, origin):
        self.origin = origin

    def slot_type(self, row, *, new_slot):
        return held_type(self.origin.source, row, new_slot=new_slot)["ref"], None

    def admission_work_type(self, operation):
        return operation_type_ref(self.origin.admission_entity_refs, operation["op_type_id"]), None

    def current_resource(self, _kind, ref, *, new_slot):
        return AdoptedResource(ref, None)


#: A reading's names (``TrialLabels``), or on the current side its identities alone (``_TypeIdentities``).
_Labels = Union[TrialLabels, _TypeIdentities]
#: A segment's machine name by ``(row, machine_ref, actual_index, new_slot)``, as its side names it.
_MachineName = Callable[[Mapping[str, Any], Optional[str], Optional[int], bool], Optional[str]]


def _current_machine(labels: _Labels) -> _MachineName:
    """The current side names a segment's machine by who holds the segment (``TrialLabels.current_resource``)."""
    return lambda _row, machine_ref, _actual_index, new_slot: (
        labels.current_resource("machine", machine_ref, new_slot=new_slot).label
    )


def _original_machine(labels: TrialLabels) -> _MachineName:
    """The original side names a segment's machine as its source published it (``TrialLabels.original_resource``)."""
    return lambda row, machine_ref, actual_index, _new_slot: (
        labels.original_resource(row, "machine", machine_ref, actual_index=actual_index).label
    )


def _side_changeover_arrangements(rows, labels: _Labels, machine_name: _MachineName, *, current: bool, trial_intervals):
    """One side's arrangements of ``rows``: each internal row's historical segments (``TrialSide.history_segments``)
    plus its settled occupancy (``TrialSide.segments``), one per report segment of a completed actual or WIP history
    segment and its reservation/tail otherwise, typed by ``labels`` and each machine named by its side's rule
    (``machine_name``). On the current side only a new slot's reservation or tail is named by the reading's resources;
    its history and every other segment by the admission."""
    arrangements = []
    for row in rows:
        source = row["original"]["operation"]["source"]
        if source == "external":
            continue
        side = trial_intervals.rows[row["operation_ref"]].side(current)
        if not side.segments and not side.history_segments:
            continue
        slot = current and is_new_slot(row["current"])
        type_ref, type_label = labels.slot_type(row, new_slot=slot)
        base_row_ref = row["row_ref"] if current else row["source_row_ref"]
        is_actual = side.role == COMPLETED_ACTUAL
        new_slot = slot and not is_actual
        op_label = _operation_label(row["original"]["operation"])
        for idx, (seg_start, seg_end, seg_machine_ref, _operator_ref) in enumerate(side.history_segments):
            arrangements.append(
                ChangeoverArrangement(
                    machine_ref=seg_machine_ref,
                    machine_label=machine_name(row, seg_machine_ref, idx, False),
                    operation_ref=row["operation_ref"],
                    row_ref=base_row_ref,
                    segment_index=idx,
                    type_ref=type_ref,
                    type_label=type_label,
                    start=seg_start,
                    end=seg_end,
                    sort_key=(row["operation_ref"], base_row_ref, idx),
                    operation_label=op_label,
                )
            )
        for idx, (seg_start, seg_end, seg_machine_ref, _operator_ref) in enumerate(side.segments):
            segment_index = idx if is_actual else None
            arrangements.append(
                ChangeoverArrangement(
                    machine_ref=seg_machine_ref,
                    machine_label=machine_name(row, seg_machine_ref, segment_index, new_slot),
                    operation_ref=row["operation_ref"],
                    row_ref=base_row_ref,
                    segment_index=segment_index,
                    type_ref=type_ref,
                    type_label=type_label,
                    start=seg_start,
                    end=seg_end,
                    sort_key=(row["operation_ref"], base_row_ref, idx if is_actual else -1),
                    operation_label=op_label,
                )
            )
    return arrangements


def _unarranged_changeover_arrangements(actuals: Tuple[UnarrangedActuals, ...], labels: _Labels):
    """The current side's background arrangements of valid historical work it holds no row of (``actuals``,
    ``occupancy.admission_actuals``): each positive historical segment (completed, WIP, or paused truncated) on its
    own machine. No saved row holds them, so each names none (``row_ref`` None) and sorts by its operation and
    segment; each is typed and its machine named as the admission holds them (``TrialLabels.admission_work_type`` /
    ``current_resource``)."""
    arrangements = []
    for actual in actuals:
        type_ref, type_label = labels.admission_work_type(actual.operation)
        op_label = _operation_label(actual.operation)
        for idx, (seg_start, seg_end, seg_machine_ref, _operator_ref) in enumerate(actual.segments):
            arrangements.append(
                ChangeoverArrangement(
                    machine_ref=seg_machine_ref,
                    machine_label=labels.current_resource("machine", seg_machine_ref, new_slot=False).label,
                    operation_ref=actual.operation_ref,
                    row_ref=None,
                    segment_index=idx,
                    type_ref=type_ref,
                    type_label=type_label,
                    start=seg_start,
                    end=seg_end,
                    sort_key=(actual.operation_ref, "", idx),
                    operation_label=op_label,
                )
            )
    return arrangements


def _source_unarranged_arrangements(source: TrialSource, arranged_refs: AbstractSet[str]):
    """The original side's arrangements of valid historical work its rows (``arranged_refs``) do not hold, as the
    decision page counts each side (the run's saved valid historical work, ``DecisionSource.changeover_scan``): a
    candidate source's every valid reported internal actual of its run archive (``unarranged_actual_arrangements``,
    including paused truncated segments), typed and named as the archive holds them; an official plan answers for its
    own arrangement alone."""
    if isinstance(source, OfficialTrialSource):
        return []
    facts = source.facts
    arrangements = unarranged_actual_arrangements(
        facts, internal_actual_occupancies(facts, valid_reported_operation_refs(facts) - arranged_refs)
    )
    return [
        replace(item, operation_label=_operation_label(facts.operation(item.operation_ref))) for item in arrangements
    ]


def _current_changeover_arrangements(active_rows, labels: _Labels, *, trial_intervals, actuals):
    """The current side's arrangements: every arrangement of ``active_rows`` (the rows the same check left live) and
    the valid historical work (completed, WIP, or paused truncated positive segments) it holds no row of (``actuals``,
    ``occupancy.admission_actuals`` of the same rows)."""
    return chain(
        _side_changeover_arrangements(
            active_rows, labels, _current_machine(labels), current=True, trial_intervals=trial_intervals
        ),
        _unarranged_changeover_arrangements(actuals, labels),
    )


def current_changeover_input(
    active_rows,
    origin,
    *,
    trial_intervals,
    actuals: Tuple[UnarrangedActuals, ...],
) -> ChangeoverInput:
    """The current side's arrangements a history window's changeover scan reads (its members are the operations of
    ``active_rows``): the valid historical work (completed, WIP, or paused truncated positive segments) they hold no
    row of (``actuals``) only precedes. The metrics only count, so the arrangements carry their type and machine
    identities and no name (``_TypeIdentities``)."""
    return changeover_input(
        list(
            _current_changeover_arrangements(
                active_rows, _TypeIdentities(origin), trial_intervals=trial_intervals, actuals=actuals
            )
        )
    )


def trial_changeovers(
    rows,
    labels: TrialLabels,
    *,
    arranged_refs: AbstractSet[str],
    trial_intervals,
    active_rows,
    active_refs: AbstractSet[str],
    actuals: Tuple[UnarrangedActuals, ...],
) -> Tuple[ChangeoverScan, ChangeoverScan]:
    """Each side's changeover scan over its whole sequence, its members the operations of its rows: the original side counts
    every row of ``rows`` (their operation refs ``arranged_refs``, ``TrialOrigin.arranged_refs``) after the valid
    historical work its source holds no row of (``_source_unarranged_arrangements``); the current side only
    ``active_rows`` (the rows the same check left live, their operation refs ``active_refs``), so a row whose
    operation was deleted or replaced since never claims a machine there, after the valid historical work (completed,
    WIP, or paused truncated positive segments) they hold no row of (``actuals``, ``occupancy.admission_actuals``). A
    switch between two works no row holds never counts."""
    original = _side_changeover_arrangements(
        rows, labels, _original_machine(labels), current=False, trial_intervals=trial_intervals
    ) + _source_unarranged_arrangements(labels.source, arranged_refs)
    current = list(
        _current_changeover_arrangements(active_rows, labels, trial_intervals=trial_intervals, actuals=actuals)
    )
    before, after = scan_changeover_inputs(
        [(changeover_input(original), arranged_refs), (changeover_input(current), active_refs)]
    )
    return before, after


def apply_preparation(tasks, unplanned, pairs):
    for task in chain(tasks, unplanned):
        task["operation_effort"] = pairs[task["operation_ref"]]


def _with_machine_codes(details: Dict[str, Any], resource_codes: Mapping[str, str]) -> Dict[str, Any]:
    for event in details["events"]:
        machine_ref = event["machine_ref"]
        if machine_ref is not None:
            event["machine_code"] = resource_codes[machine_ref]
    for issue in details["issues"]:
        if issue["code"] == ARRANGEMENT_CONFLICT_CODE and issue["machine_ref"] is not None:
            issue["machine_code"] = resource_codes[issue["machine_ref"]]
    return details


def apply_changeovers(comparison, scans: Tuple[ChangeoverScan, ChangeoverScan], *, resource_codes: Mapping[str, str]):
    """Both sides' changeover details (``trial_changeovers``) and the current count with its unknown reason."""
    before, after = scans
    comparison["changeover_common"] = {
        "scope": "complete_trial",
        "metric_version": CHANGEOVER_METRIC_VERSION,
        "before": _with_machine_codes(before.details(), resource_codes),
        "after": _with_machine_codes(after.details(), resource_codes),
    }
    comparison["changeovers"] = after.count
    comparison["changeover_reason"] = after.reason
