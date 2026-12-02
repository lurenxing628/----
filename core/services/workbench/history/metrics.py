"""History values from the saved sources and the existing decision projections."""

from typing import Optional, Union

from core.services.capacity.plan_calendar_intervals import hours
from core.services.workbench.facts.candidate_values import number
from core.services.workbench.facts.completion_scope import project_completion_summary
from core.services.workbench.facts.decision_metrics import (
    METRIC_DEFINITIONS_BY_KEY,
    READONLY_METRIC_DEFINITIONS,
    closed_out_delivery_batch_refs,
    delivery_metric_values,
    metric_value,
)
from core.services.workbench.facts.decision_read_models import Memberships, build_changeover_metrics, decode_model
from core.services.workbench.facts.delivery_projection import known_delivery_batch_refs
from core.services.workbench.facts.operation_effort_evidence import saved_operation_efforts
from core.services.workbench.facts.preparation_projection import (
    PREPARATION_METRICS,
    preparation_summary,
)
from core.services.workbench.facts.preparation_projection import (
    metric_summary as effort_metric,
)
from core.services.workbench.facts.resource_projection import resource_cohort
from core.services.workbench.facts.trial_origin import CandidateTrialSource, invalid_trial_snapshot
from core.services.workbench.history_entries.metric_window import resolve_history_window
from core.services.workbench.history_entries.packets import (
    HistoryPacket,
    LightRunPacket,
    RunPacket,
    TrialPacket,
)
from core.services.workbench.run.decision_resource_engine import ResourceWindowInput, ResourceWindowMetrics
from core.services.workbench.trial.arrangements import same_arrangement
from core.services.workbench.trial.capacity import capacity_tasks as trial_resource_tasks
from core.services.workbench.trial.constraints import build_archived_trial_intervals
from core.services.workbench.trial.preparation import (
    DraftLabels,
    after_preparation_rows,
    current_window_changeovers,
)
from core.shared.local_datetime import LocalWindow

from .metric_gate import COVERAGE_FIELDS, metric_reason

_VALUE_FIELDS = ("value", "state", "known_subtotal", "known_count", "unknown_count", "total_count",
                 "scope", "metric_version", "member_unit", "reason")
_RESOURCE_FIELDS = ("numerator_hours", "denominator_hours", "unknown_workload_count")


def _public_reason(value):
    return {key: value[key] for key in ("code", "message")} if value else None


def _source(packet: HistoryPacket, path):
    return {"kind": packet.kind, "ref": packet.ref, "path": path}


def _metric(item, definition, packet, path):
    value = {key: item[key] for key in _VALUE_FIELDS}
    value["reason"] = _public_reason(value["reason"])
    value.update(unit=definition["unit"], source=_source(packet, path))
    value.update({key: sorted(set(item[key])) if item.get(key) is not None else None for key in COVERAGE_FIELDS})
    value.update({key: item.get(key) for key in _RESOURCE_FIELDS})
    if "comparison_baseline" in item:
        value["comparison_baseline"] = item["comparison_baseline"]
    return value


def _missing(definition, packet, reason, *, path=None):
    item = metric_value(None, unknown=1, scope=definition["scope"], metric_version=definition["metric_version"],
                        reason=reason or metric_reason("history_metric_not_recorded", "保存来源未记录此指标。"),
                        member_unit="record")
    return _metric(item, definition, packet, path)


def _numeric(raw) -> Optional[Union[int, float]]:
    value = number(raw, "history_metric", [])
    return value if type(value) is int or type(value) is float else None


def _quantity(packet, refs, batches):
    definition = {"unit": "件"}
    if refs is None:
        item = metric_value(None, unknown=1, scope="selected_batches", member_unit="batch",
                            reason=metric_reason("batch_quantity_missing", "保存来源缺少所选批次的数量与真实成员。"))
    else:
        measured = {ref: _numeric(batches[ref]["quantity"]) for ref in refs}
        known = {ref: value for ref, value in measured.items() if value is not None}
        unknown = len(refs) - len(known)
        subtotal = sum(known.values()) if known or not refs else None
        item = metric_value(None if unknown else subtotal, total=len(refs), unknown=unknown, subtotal=subtotal,
                            scope="selected_batches", covered_refs=known, member_unit="batch",
                            reason=metric_reason("batch_quantity_missing", "部分所选批次未保存可确认的数量，显示已知小计。") if unknown else None)
    return _metric(item, definition, packet, "Batches.quantity")


def _scope(packet, batch_refs=None, operation_refs=None, *, batches=None, demand=None, reason=None):
    available = batch_refs is not None and operation_refs is not None
    return {"state": "complete" if available and reason is None else "partial" if available else "unavailable",
            "batch_refs": sorted(batch_refs) if batch_refs is not None else None,
            "operation_refs": sorted(operation_refs) if operation_refs is not None else None,
            "batch_count": len(batch_refs) if batch_refs is not None else None,
            "operation_count": len(operation_refs) if operation_refs is not None else None,
            "demand_hours": demand, "batch_quantity": _quantity(packet, batch_refs, batches),
            "reason": reason if reason else None if available else metric_reason(
                "history_scope_not_recorded", "保存来源缺少可核对的批次与工序成员。")}


def _saved_batches(facts):
    """The archive's batch rows by permanent ref: every batch ref an archive keeps has its row (``GenerationFacts.related``)."""
    return {ref: facts.related("Batches", key) for (kind, key), ref in facts.entity_refs.items() if kind == "batch"}


def _demand(rows):
    pending = [row for row in rows if row["source"] != "external"
               and row["allocation_state"] in ("new_schedule", "unplanned", "deferred", "unknown")]
    return effort_metric(pending, "required_standard_hours")["value"]


def _admission_count_values(operation_refs, expected_refs, deferred_refs):
    covered = sorted(operation_refs)
    total = len(covered)
    result = {}
    for key, value in (("expected_operation_count", len(expected_refs)), ("deferred_operation_count", len(deferred_refs))):
        item = metric_value(value, total=total, state="complete", member_unit="operation")
        item["covered_operation_refs"] = covered
        result[key] = item
    return result


def _run(reader, packet: Union[RunPacket, LightRunPacket], window, bounds: Optional[LocalWindow], *, metric_keys):
    wanted = set(metric_keys)
    # Only a full run packet names no candidate; a lightweight one names the candidate it was built for.
    if isinstance(packet, RunPacket) and packet.candidate is None:
        facts, settings = packet.facts, packet.capture["input"].settings
        raw_model = reader.run_repo.decision_read_model(packet.ref, ("context", "memberships"))
        model = decode_model(raw_model, ("context", "memberships"))
        members = Memberships(model["memberships"])
        context = model["context"]
        operation_refs = members.refs(context["admission_operation_refs"], "operation")
        batches = _saved_batches(facts)
        window.update(state="unavailable", reason=metric_reason("history_result_missing", "此事件尚未保存任务安排，资源集合与占用未知。"))
        if {"expected_operation_count", "deferred_operation_count"} & wanted:
            expected_refs = members.refs(context["expected_operation_refs"], "operation")
            deferred_refs = members.refs(context["deferred_operation_refs"], "operation")
            active_refs = set(expected_refs) | set(deferred_refs)
            values = _admission_count_values(active_refs, expected_refs, deferred_refs)
        else:
            values = {}
        return values, _scope(packet, settings["batch_refs"], operation_refs, batches=batches), "unavailable"
    ref = packet.candidate_ref
    source = reader.run_source(packet.ref, ref, window=bounds)
    data = reader.decision(packet.ref, bounds, candidate_ref=ref, metric_keys=metric_keys)
    # The decision read projects exactly the requested saved candidate (decision_history_candidate).
    [selected] = data["candidates"]
    values = {key: item for key, item in selected["metrics"].items() if key in wanted}
    definitions = [
        definition for definition in READONLY_METRIC_DEFINITIONS
        if definition["key"] in wanted and definition["key"] in values
    ]
    scheduled_refs = (
        sorted(source.scheduled_refs(ref))
        if any(definition["scope"] == "full_candidate" for definition in definitions)
        else None
    )
    if any(definition["scope"] == "saved_schedule_resources" for definition in definitions):
        cohort = source.full_candidate_resources(ref)
        covered_resources = {
            kind: [item["ref"] for item in cohort if item["kind"] == kind]
            for kind in ("machine", "operator")
        }
    else:
        covered_resources = {}
    active_operation_refs = sorted(source.active_operation_refs)
    for definition in definitions:
        key = definition["key"]
        # The rewrite point: ``values`` shares the request's decision read (architecture-invariants「可变容器所有权」).
        item = dict(values[key])
        if definition["scope"] == "full_admission" and definition["source"] not in (
                "archived_delivery", "runtime_operation_effort"):
            item["covered_operation_refs"] = active_operation_refs
        elif definition["scope"] == "full_candidate":
            item["covered_operation_refs"] = scheduled_refs
        elif definition["scope"] == "saved_schedule_resources":
            kind = "machine" if key.startswith("machine_") else "operator"
            item["covered_resource_refs"] = covered_resources[kind]
        if definition["scope"] == "fixed_resource_window" and key.endswith(("utilization_ratio", "balance_cv")):
            kind = key.split("_", 1)[0]
            summary = source.resources.summary(ref, kind)
            item.update(numerator_hours=summary["numerator_hours"], denominator_hours=summary["denominator_hours"])
        if key in ("changed_operation_count", "machine_change_count"):
            item["comparison_baseline"] = "candidate:" + source.reference_ref
        values[key] = item
    window["cohort"] = {kind + "_refs": data["resource_cohort"][kind + "_refs"] for kind in ("machine", "operator")}
    if any(source.resources.summary(ref, kind)["state"] in ("partial", "unavailable") for kind in ("machine", "operator")):
        window.update(state="partial", reason=metric_reason("resource_evidence_incomplete", "部分归档班表或安排资料缺项。"))
    batches = _saved_batches(packet.facts) if isinstance(packet, RunPacket) else packet.admitted_batches
    scope = _scope(packet, source.batch_refs, source.admitted_operation_refs, batches=batches,
                   demand=source.preparation.demand_hours(ref))
    return values, scope, "available"


def _trial_preparation(saved, head, *, contexts):
    return after_preparation_rows(head["admission"],
        saved_operation_efforts(saved["operation_effort"], on_corrupt=invalid_trial_snapshot),
        current_evidence={"kind": "scenario", "scenario_ref": saved["scenario_ref"]}, contexts=contexts)


def _trial_resources(packet: TrialPacket, projected, window, bounds: LocalWindow, calendar, *, trial_intervals):
    original, original_intervals, original_actual_refs = trial_resource_tasks(
        projected, "original", intervals_by_row=trial_intervals["original_by_row"],
        occupancy_by_row=trial_intervals["original_occupancy_by_row"],
        actual_rows=trial_intervals["original_actual_rows"])
    tasks, current_intervals, current_actual_refs = trial_resource_tasks(
        projected, "current", intervals_by_row=trial_intervals["current_by_row"],
        occupancy_by_row=trial_intervals["current_occupancy_by_row"],
        actual_rows=trial_intervals["current_actual_rows"])
    intervals = {"reference": original_intervals, packet.ref: current_intervals}
    actual_refs = {"reference": original_actual_refs, packet.ref: current_actual_refs}
    cohort = resource_cohort([original, tasks], task_intervals=[intervals["reference"], intervals[packet.ref]])
    engine = ResourceWindowMetrics(ResourceWindowInput(
        bounds.start, bounds.end, calendar,
        [{**item, "saved_id": calendar.bindings.get((item["kind"], item["ref"]))} for item in cohort],
        reference_available=True,
        side_tasks=lambda key: original if key == "reference" else tasks,
        task_intervals=intervals.__getitem__,
        actual_occupancy_refs=actual_refs.__getitem__,
        computation_key=lambda key: key))
    values = engine.metrics(packet.ref)
    summaries = {kind: engine.summary(packet.ref, kind) for kind in ("machine", "operator")}
    for kind, summary in summaries.items():
        for field in ("utilization_ratio", "balance_cv"):
            values[kind + "_" + field].update(numerator_hours=summary["numerator_hours"], denominator_hours=summary["denominator_hours"])
    window["cohort"] = {kind + "_refs": sorted(row["ref"] for row in cohort if row["kind"] == kind) for kind in ("machine", "operator")}
    if any(summary["state"] in ("partial", "unavailable") for summary in summaries.values()):
        window.update(state="partial", reason=metric_reason("resource_evidence_incomplete", "部分归档班表或安排资料缺项。"))
    return values


def _trial_changeovers(projected, condition, bounds: LocalWindow, trial_intervals, *, trial_ops, wanted):
    """The trial's changeover metrics in the resource window, from the saved current arrangements, as a decision
    side's (``build_changeover_metrics``)."""
    after = current_window_changeovers(
        projected,
        DraftLabels(condition.origin),
        start=bounds.start,
        end=bounds.end,
        next_operation_refs=trial_ops,
        trial_intervals=trial_intervals,
    )
    return {key: item for key, item in build_changeover_metrics(after).items() if key in wanted}


def _trial(packet: TrialPacket, window, bounds: Optional[LocalWindow], *, reader, metric_keys):
    # Drafts and saved scenarios are permanent, so a trial source always carries both.
    wanted = set(metric_keys)
    saved, head, projected = packet.saved, packet.head, packet.rows
    comparison = saved["comparison"]
    condition = reader.condition_source(packet)
    after_batches = [row["after"] for row in comparison["batches"]]
    values = (
        delivery_metric_values(
            comparison["delivery_summary"],
            covered_refs=known_delivery_batch_refs(after_batches),
            closed_out_refs=closed_out_delivery_batch_refs(after_batches),
        )
        if {"overdue_count", "total_tardiness_hours"} & wanted
        else {}
    )
    efforts = _trial_preparation(saved, head, contexts=condition.trial_contexts)
    if any(key in wanted for key, *_ in PREPARATION_METRICS):
        values.update(preparation_summary(efforts)["metrics"])
    scheduled = {row["operation_ref"] for row in projected}
    trial_ops = scheduled | set(condition.origin.unarranged)
    batches = set(condition.batches)
    closed_out_refs = {condition.origin.refs_by_op_id[op_id] for op_id in condition.origin.closed_out_op_ids}
    active_trial_ops = trial_ops - closed_out_refs
    # 6 项工序计数指标与候选排产（_run / decision_metrics）同口径：均以活跃试调工序（排除整批结案退出）为分母和覆盖集合。
    active_covered = sorted(active_trial_ops)
    counts = {"scheduled_operation_count": len(scheduled - closed_out_refs)}
    if {"expected_operation_count", "unplanned_operation_count", "deferred_operation_count"} & wanted:
        effort_by_ref = {row["operation_ref"]: row for row in efforts}
        missing = [
            {
                **effort_by_ref[ref],
                "operation_ref": ref,
                "sequence": member["operation"]["seq"],
                "batch_ref": member["batch_ref"],
                "arranged": False,
                "source": member["operation"]["source"],
                "allocation_state": "completed" if ref in closed_out_refs else ("deferred" if member["deferred"] else "unplanned"),
            }
            for ref, member in sorted(condition.origin.unarranged.items())
        ]
        completion = project_completion_summary(after_batches, missing)
        deferred = set(completion["deferred_operation_refs"])
        expected = active_trial_ops - deferred
        counts.update(
            expected_operation_count=len(expected),
            unplanned_operation_count=len(completion["unplanned_operation_refs"]),
            deferred_operation_count=len(deferred),
        )
    trial_baseline = (
        "candidate:" + condition.origin.source.document["candidate_ref"]
        if isinstance(condition.origin.source, CandidateTrialSource)
        else "plan:" + condition.origin.source.document["identity"]["plan_ref"]
    )
    if {"changed_operation_count", "machine_change_count"} & wanted:
        active_rows = [row for row in projected if row["operation_ref"] in active_trial_ops]
        counts.update(
            changed_operation_count=sum(not same_arrangement(row["current"], row["original"]["arrangement"]) for row in active_rows),
            machine_change_count=sum(row["current"]["machine_ref"] != row["original"]["arrangement"]["machine_ref"] for row in active_rows),
        )
    for key, value in counts.items():
        if key not in wanted:
            continue
        item = metric_value(value, total=len(active_trial_ops), state="complete", scope="full_admission", member_unit="operation")
        item["covered_operation_refs"] = active_covered
        if key in ("changed_operation_count", "machine_change_count"):
            item["comparison_baseline"] = trial_baseline
        values[key] = item
    need_makespan = "makespan_hours" in wanted
    # 换型与资源都只在有资源窗口时算：没有窗口也不要跨度时不读归档区间。
    if bounds is None:
        window.update(state="unavailable", reason=metric_reason("history_resource_archive_missing", "资源窗口缺项，归档容量未知。"))
    if need_makespan or bounds is not None:
        trial_intervals = build_archived_trial_intervals(
            projected,
            execution={row["operation_ref"]: task["execution"] for task, row in zip(saved["tasks"], projected)},
        )
        if need_makespan:
            makespan = hours([trial_intervals["current_bounds"]])
            values["makespan_hours"] = metric_value(makespan, total=len(projected), scope="full_candidate", member_unit="record")
            values["makespan_hours"]["covered_operation_refs"] = sorted({row["operation_ref"] for row in projected})
        if bounds is not None:
            if {"type_changeover_count", "changed_machine_count"} & wanted:
                values.update(_trial_changeovers(projected, condition, bounds, trial_intervals, trial_ops=trial_ops,
                                                 wanted=wanted))
            resource_values = _trial_resources(packet, projected, window, bounds, condition.calendar, trial_intervals=trial_intervals)
            values.update({key: item for key, item in resource_values.items() if key in wanted})
    scope = _scope(packet, batches, trial_ops, batches=condition.batches, demand=_demand(efforts))
    return values, scope, "available"


def _path(packet: HistoryPacket, definition):
    key, origin = definition["key"], definition["source"]
    if packet.kind == "trial":
        if key == "scheduled_operation_count" or origin == "archived_changeover_events":
            return "saved.tasks"
        if key in ("expected_operation_count", "deferred_operation_count", "unplanned_operation_count"):
            return "head.admission"
        if key in ("makespan_hours", "changed_operation_count", "machine_change_count"):
            return "draft_rows.current"
        if origin == "archived_resource_calendar":
            return "head.admission.facts"
        if origin == "runtime_operation_effort":
            return "saved.operation_effort"
        return "saved.comparison"
    if isinstance(packet, RunPacket) and packet.candidate is None and key in (
        "expected_operation_count",
        "deferred_operation_count",
    ):
        return "decision_read_model.context"
    if origin == "saved_algorithm":
        return "candidate.artifact." + ("elapsed_seconds" if key == "elapsed_seconds" else "metrics." + key)
    return {"runtime_operation_effort": "receipt.operation_effort", "admission": "capture.input",
            "archived_resource_calendar": "capture.facts", "archived_delivery": "capture.facts"}.get(origin, "raw_tasks")


def project_history_metrics(reader, descriptor, query):
    """One immutable result identity is projected once per request and window."""
    packet = reader.metric_packet(descriptor)
    days = query["resource_window_days"]
    bounds = reader.window_bounds(packet, days)
    window = resolve_history_window(
        bounds,
        common_window=reader.common_window,
        resource_window_days=days,
    )
    definitions = METRIC_DEFINITIONS_BY_KEY
    keys = query["metric_keys"]
    candidate_ref = None if isinstance(packet, TrialPacket) else packet.candidate_ref
    cache_key = (packet.kind, packet.ref, candidate_ref,
                 bounds, window["days"], tuple(keys))
    if cache_key not in reader.history_metrics_cache:
        values, scope, state = (
            _trial(packet, window, bounds, reader=reader, metric_keys=keys)
            if isinstance(packet, TrialPacket)
            else _run(reader, packet, window, bounds, metric_keys=keys)
        )
        source_reason = metric_reason("history_result_missing", "此事件未保存可用的结果来源。") if state == "unavailable" else None
        metrics = {key: _metric(values[key], definitions[key], packet, _path(packet, definitions[key])) if key in values
                   else _missing(definitions[key], packet, source_reason, path=_path(packet, definitions[key])) for key in keys}
        reader.history_metrics_cache[cache_key] = {"metrics": metrics, "scope": scope,
            "source": {"kind": packet.kind, "ref": packet.ref, "state": state, "reason": source_reason},
            "reading_context": {"resource_window": window, "metric_basis": "archived_shared_projection"}}
    return reader.history_metrics_cache[cache_key]
