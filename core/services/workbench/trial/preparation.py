"""Trial projections read the same saved requirement and changeover facts."""

from datetime import datetime

from core.algorithm_contracts.changeover_events import (
    CHANGEOVER_METRIC_VERSION,
    ChangeoverArrangement,
    project_changeover_events,
)
from core.services.workbench.facts.operation_effort_evidence import archived_standard_effort
from core.services.workbench.facts.preparation_projection import (
    PREPARATION_METRIC_VERSION,
    operation_allocation,
    preparation_delta,
    preparation_summary,
    project_operation_effort,
    public_preparation_metrics,
    public_preparation_roles,
)
from core.services.workbench.facts.trial_origin import invalid_trial_snapshot
from core.services.workbench.facts.trial_policy import public_source_identity

from .effort import retained_role


def _side_effort(name, ref, context, records, evidence, admission, *, standard=None):
    op, execution = context["operation"], context["execution"]
    standard = archived_standard_effort(op, execution) if standard is None else standard
    current_execution = admission["execution"][ref]
    runtime = records.get(ref)
    if runtime is not None and runtime["op_id"] != op["id"]:
        invalid_trial_snapshot()
    is_before = name == "before"
    deferred = context["source_deferred"] if is_before else context["deferred"]
    exec_for_project = execution if is_before else current_execution
    closed_out = False if is_before else context["closed_out"]
    unarranged_closed_out = not context["arranged"] and closed_out
    allocation_state = operation_allocation(
        runtime,
        arranged=context["arranged"],
        source=op["source"],
        deferred=deferred,
        available=True,
        closed_out=closed_out,
    )
    value = project_operation_effort(
        runtime,
        standard,
        allocation_state=allocation_state,
        source=op["source"],
        execution=exec_for_project,
        evidence_source=evidence,
    )
    if unarranged_closed_out and runtime is None and op["source"] != "external":
        value.update(
            state="complete",
            data_gaps=[],
            setup_standard_hours=0.0,
            processing_standard_hours=0.0,
            required_standard_hours=0.0,
        )
    elif not is_before and runtime is None and context["arranged"]:
        # 当前侧没有需求记录的已安排行都保留原安排（执行锚或未改动）：挪到新槽位的行都带着自己的需求（new_slot）。
        role = retained_role(current_execution["execution_state"])
        value.update(requirement_role=role, allocation_state="external" if op["source"] == "external" else role)
    return value


def after_preparation_rows(admission, after, *, current_evidence, contexts):
    """The current side's rows from ``after``, the current requirement ledger already admitted by operation."""
    return [dict(_side_effort("after", ref, context, after, current_evidence, admission),
                 operation_ref=ref, arranged=context["arranged"])
            for ref, context in contexts.items()]


def preparation_projection(admission, before, after, *, current_evidence, contexts):
    """The immutable source and the explicit current ledger remain distinct: ``before`` is the source's requirement
    ledger and ``after`` the current one, each already admitted by operation."""
    pairs, summary_rows = {}, {"before": [], "after": []}
    origin = public_source_identity(admission["source"])
    for ref, context in contexts.items():
        op, execution = context["operation"], context["execution"]
        standard = archived_standard_effort(op, execution)
        pair = {}
        for name, records, evidence in (("before", before, origin), ("after", after, current_evidence)):
            value = _side_effort(name, ref, context, records, evidence, admission, standard=standard)
            pair[name] = value
            summary_rows[name].append(dict(value, operation_ref=ref, arranged=context["arranged"]))
        pairs[ref] = pair
    summaries = {name: preparation_summary(values) for name, values in summary_rows.items()}
    return pairs, {"metric_version": PREPARATION_METRIC_VERSION, "scope": "full_admission",
        "before": public_preparation_metrics(summaries["before"]["metrics"]),
        "after": public_preparation_metrics(summaries["after"]["metrics"]),
        "deltas": {key: preparation_delta(summaries["after"]["metrics"][key], value)
                   for key, value in summaries["before"]["metrics"].items()},
        "role_totals": {name: public_preparation_roles(summary["role_totals"]) for name, summary in summaries.items()},
        "coverage": {name: summary["coverage"] for name, summary in summaries.items()}}


def new_slot(row):
    """Whether the trial moved this row to a new slot: only such a row carries that slot's own requirement
    (``TrialValidator.adjusted``), so its current arrangement holds the operation's own type."""
    return "operation_effort" in row["current"]


class DraftLabels:
    """The labels a draft's arrangements show, all from its source: the type each side holds (a new slot holds its
    operation's own type, ``TrialSource.slot_operation_types``; every other arrangement the type the source recorded)
    and the source's machine names keyed by permanent machine ref. The origin's tables hold active refs only: the
    bound live capture while the draft is created, its scoped archive afterwards."""

    def __init__(self, origin):
        source = origin.source
        self._recorded = source.document["operation_types"]
        self._slot_types = source.slot_operation_types
        machine_refs = {
            row["entity_key"]: row["ref"]
            for row in origin.tables["WorkbenchEntityRefs"]
            if row["kind"] == "machine"
        }
        self._machines = {
            machine_refs[item["machine_id"]]: item["name"]
            for item in origin.tables["Machines"]
        }

    def operation_type(self, row, *, current):
        """The ``(ref, label)`` of the type one side of ``row`` holds."""
        if current and new_slot(row):
            kind = self._slot_types[row["operation_ref"]]
            return kind["ref"], self._slot_type_label(kind)
        kind = self._recorded[row["operation_ref"]]
        return kind["ref"], kind["label"]

    def machine_label(self, row, machine_ref, *, current):
        """The name of the machine one side of ``row`` occupies; None without a machine or a name."""
        if machine_ref is None:
            return None
        if current and new_slot(row):
            return self._slot_machine_label(machine_ref)
        return self._machines.get(machine_ref)

    def _slot_type_label(self, kind):
        return kind["label"]

    def _slot_machine_label(self, machine_ref):
        return self._machines.get(machine_ref)


class ScenarioLabels(DraftLabels):
    """A saved scenario's labels: a new slot shows the labels saved with the scenario (``scenario_resources_snapshot``),
    and none for a machine or type that snapshot does not hold; every other arrangement shows its draft's."""

    def __init__(self, origin, resources):
        super().__init__(origin)
        self._saved_machines = {item["ref"]: item["label"] for item in resources["machines"]}
        self._saved_types = {item["ref"]: item["name"] for item in resources["op_types"]}

    def _slot_type_label(self, kind):
        return self._saved_types.get(kind["ref"])

    def _slot_machine_label(self, machine_ref):
        return self._saved_machines.get(machine_ref)


def _side_changeover_arrangements(rows, labels: DraftLabels, *, current: bool, occupancy_by_row, actual_rows):
    arrangements = []
    for row in rows:
        source = row["original"]["operation"]["source"]
        if source == "external":
            continue
        row_ref = row["row_ref"]
        segments = occupancy_by_row[row_ref]
        if not segments:
            continue
        type_ref, type_label = labels.operation_type(row, current=current)
        base_row_ref = row_ref if current else row["source_row_ref"]
        is_actual = row_ref in actual_rows
        for idx, (seg_start, seg_end, seg_machine_ref, _operator_ref) in enumerate(segments):
            segment_index = idx if is_actual else None
            arrangements.append(
                ChangeoverArrangement(
                    machine_ref=seg_machine_ref,
                    machine_label=labels.machine_label(row, seg_machine_ref, current=current),
                    operation_ref=row["operation_ref"],
                    row_ref=base_row_ref,
                    segment_index=segment_index,
                    type_ref=type_ref,
                    type_label=type_label,
                    start=seg_start,
                    end=seg_end,
                    source=source,
                    sort_key=(row["operation_ref"], base_row_ref, idx if is_actual else -1),
                )
            )
    return arrangements


def current_window_changeovers(
    active_rows,
    labels: DraftLabels,
    *,
    start: datetime,
    end: datetime,
    next_operation_refs,
    trial_intervals,
):
    """The current side's changeover events in ``[start, end)`` for history window metrics."""
    arrangements = _side_changeover_arrangements(
        active_rows,
        labels,
        current=True,
        occupancy_by_row=trial_intervals["current_occupancy_by_row"],
        actual_rows=trial_intervals["current_actual_rows"],
    )
    return project_changeover_events(
        arrangements,
        start=start,
        end=end,
        next_operation_refs=next_operation_refs,
    )


def trial_changeovers(rows, labels: DraftLabels, *, trial_intervals, active_rows):
    """The original side counts every row of ``rows``; the current side only ``active_rows`` (the rows the same
    check left live), so a row whose operation was deleted or replaced since never claims a machine there."""
    before = project_changeover_events(
        _side_changeover_arrangements(
            rows,
            labels,
            current=False,
            occupancy_by_row=trial_intervals["original_occupancy_by_row"],
            actual_rows=trial_intervals["original_actual_rows"],
        )
    )
    after = project_changeover_events(
        _side_changeover_arrangements(
            active_rows,
            labels,
            current=True,
            occupancy_by_row=trial_intervals["current_occupancy_by_row"],
            actual_rows=trial_intervals["current_actual_rows"],
        )
    )
    return {
        "scope": "complete_trial",
        "metric_version": CHANGEOVER_METRIC_VERSION,
        "before": before,
        "after": after,
    }


def apply_preparation(tasks, unplanned, pairs):
    for task in tasks + unplanned:
        task["operation_effort"] = pairs[task["operation_ref"]]


def apply_changeovers(comparison, common):
    comparison["changeover_common"] = common
    comparison["changeovers"] = common["after"]["count"]
    comparison["changeover_reason"] = "；".join(item["message"] for item in common["after"]["issues"]) or None
