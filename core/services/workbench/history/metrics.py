"""History values from the saved sources and the existing decision projections."""

from typing import Any, Dict, Mapping, NamedTuple, Optional, Union

from core.models.duration import us_to_hours
from core.services.workbench.facts.decision_metrics import (
    METRIC_DEFINITIONS_BY_KEY,
    READONLY_METRIC_DEFINITIONS,
    closed_out_delivery_batch_refs,
    delivery_metric_values,
    metric_value,
)
from core.services.workbench.facts.decision_read_models import Memberships, build_changeover_metrics
from core.services.workbench.facts.delivery_projection import delivery_summary, known_delivery_batch_refs
from core.services.workbench.facts.operation_effort_evidence import saved_operation_efforts
from core.services.workbench.facts.preparation_projection import (
    PREPARATION_METRICS,
    preparation_demand,
    preparation_summary,
)
from core.services.workbench.facts.trial_origin import invalid_trial_snapshot
from core.services.workbench.history_entries.metric_window import resolve_history_window
from core.services.workbench.history_entries.packets import (
    HistoryPacket,
    LightRunPacket,
    RunPacket,
    TrialPacket,
)
from core.services.workbench.run.decision import materialize_enriched
from core.services.workbench.run.decision_resource_engine import ResourceWindowInput, ResourceWindowMetrics
from core.services.workbench.trial.capacity import resource_sides
from core.services.workbench.trial.impacts import trial_baseline_label
from core.services.workbench.trial.occupancy import closed_out_actuals
from core.services.workbench.trial.preparation import after_preparation_rows
from core.shared.local_datetime import LocalWindow, datetime_to_us

from .metric_gate import COVERAGE_FIELDS, metric_reason

_VALUE_FIELDS = (
    "value",
    "state",
    "known_subtotal",
    "known_count",
    "unknown_count",
    "total_count",
    "scope",
    "metric_version",
    "member_unit",
    "reason",
)
_RESOURCE_FIELDS = (
    "value_us",
    "numerator_hours",
    "denominator_hours",
    "numerator_us",
    "denominator_us",
    "unknown_workload_count",
)
#: A ratio's numerator and denominator, in hours and in exact microseconds.
_RATIO_FIELDS = ("numerator_hours", "denominator_hours", "numerator_us", "denominator_us")
_CHANGEOVER_KEYS = frozenset(("type_changeover_count", "changed_machine_count"))
#: The trial metrics read from its persisted plan impacts (``HistoryReader.trial_impacts``): its current side's
#: delivery and its operation changes.
_CURRENT_DELIVERY_KEYS = frozenset(("overdue_count", "total_tardiness_hours"))
_TRIAL_CHANGE_KEYS = frozenset(("changed_operation_count", "machine_change_count"))
_TRIAL_COUNT_KEYS = (
    frozenset(
        (
            "scheduled_operation_count",
            "expected_operation_count",
            "unplanned_operation_count",
            "deferred_operation_count",
        )
    )
    | _TRIAL_CHANGE_KEYS
)
_RESOURCE_KEYS = frozenset(
    definition["key"]
    for definition in METRIC_DEFINITIONS_BY_KEY.values()
    if definition["source"] == "archived_resource_calendar"
)
#: Where a saved scenario keeps each of its operation counts: its rows (``WorkbenchTrialScenarioRows``), its draft's
#: admission members or the plan impacts its save froze.
_TRIAL_COUNT_PATHS = {
    "scheduled_operation_count": "试调方案工序安排",
    "expected_operation_count": "head.admission",
    "unplanned_operation_count": "head.admission",
    "deferred_operation_count": "head.admission",
    "changed_operation_count": "plan_impacts",
    "machine_change_count": "plan_impacts",
}


class HistoryMetricEvidence(NamedTuple):
    """One metric value with the saved field the branch that took it read (``path``, None when no saved field holds
    the value): the detail, the trend and the entry files all show this one source."""

    value: Mapping[str, Any]
    path: Optional[str]


def _evidence(values, path) -> Dict[str, HistoryMetricEvidence]:
    return {key: HistoryMetricEvidence(item, path) for key, item in values.items()}


def _public_reason(value):
    return {key: value[key] for key in ("code", "message")} if value else None


def _source(packet: HistoryPacket, path):
    return {"kind": packet.kind, "ref": packet.ref, "path": path}


_BASELINE_LABELS = {
    ("run", "candidate"): "本次排产推荐方案",
    ("trial", "candidate"): "试调原方案",
    ("trial", "plan"): "试调原正式计划",
}


def _metric(item, definition, packet, path):
    value = {key: item[key] for key in _VALUE_FIELDS}
    value["reason"] = _public_reason(value["reason"])
    value.update(unit=definition["unit"], source=_source(packet, path))
    value.update({key: sorted(set(item[key])) if item.get(key) is not None else None for key in COVERAGE_FIELDS})
    value.update({key: item.get(key) for key in _RESOURCE_FIELDS})
    if "comparison_baseline" in item:
        baseline = item["comparison_baseline"]
        value["comparison_baseline"] = baseline
        value["comparison_baseline_label"] = (
            item["comparison_baseline_label"]
            if "comparison_baseline_label" in item
            else _BASELINE_LABELS[(packet.kind, baseline.partition(":")[0])]
        )
    else:
        value["comparison_baseline_label"] = None
    return value


def _missing(definition, packet, reason):
    item = metric_value(
        None,
        unknown=1,
        scope=definition["scope"],
        metric_version=definition["metric_version"],
        reason=reason or metric_reason("history_metric_not_recorded", "这条记录当时未保存该指标。"),
        member_unit="record",
    )
    return _metric(item, definition, packet, None)


def _quantity(packet, refs, batches):
    """The recorded batches' quantity: every saved batch row keeps its positive whole quantity, so the sum is exact."""
    subtotal = sum(batches[ref]["quantity"] for ref in refs)
    item = metric_value(subtotal, total=len(refs), scope="selected_batches", covered_refs=refs, member_unit="batch")
    return _metric(item, {"unit": "件"}, packet, "批次数量")


def _scope(packet, batch_refs, operation_refs, *, batches, demand_us=None):
    """The event's recorded members: every saved source keeps its batch and operation members, so the scope is
    complete; only the demand (whole microseconds, ``preparation_demand``) can be unknown (a run event without saved
    arrangements has none). The history read publishes it as ``demand_hours`` (``queries``)."""
    return {
        "state": "complete",
        "batch_refs": sorted(batch_refs),
        "operation_refs": sorted(operation_refs),
        "batch_count": len(batch_refs),
        "operation_count": len(operation_refs),
        "demand_us": demand_us,
        "batch_quantity": _quantity(packet, batch_refs, batches),
        "reason": None,
    }


def _saved_batches(facts):
    """The archive's batch rows by permanent ref: every batch ref an archive keeps has its row (``GenerationFacts.related``)."""
    return {ref: facts.related("Batches", key) for (kind, key), ref in facts.entity_refs.items() if kind == "batch"}


def _admission_count_values(operation_refs, expected_refs, deferred_refs):
    covered = sorted(operation_refs)
    total = len(covered)
    result = {}
    for key, value in (
        ("expected_operation_count", len(expected_refs)),
        ("deferred_operation_count", len(deferred_refs)),
    ):
        item = metric_value(value, total=total, state="complete", member_unit="operation")
        item["covered_operation_refs"] = covered
        result[key] = item
    return result


def _unscheduled_run(reader, packet: RunPacket, window, wanted):
    """A run event without saved arrangements: its admission's expected and pending counts from its decision read
    model's context; its resource set and occupancy are unknown."""
    facts, settings = packet.facts, packet.capture["input"].settings
    model = reader.admission_model(packet.ref)
    members = Memberships(model["memberships"])
    context = model["context"]
    operation_refs = members.refs(context["admission_operation_refs"], "operation")
    window.update(
        state="unavailable",
        reason=metric_reason("history_result_missing", "这次排产还没有生成安排结果，无法统计设备与人员占用。"),
    )
    values = {}
    if {"expected_operation_count", "deferred_operation_count"} & wanted:
        expected_refs = members.refs(context["expected_operation_refs"], "operation")
        deferred_refs = members.refs(context["deferred_operation_refs"], "operation")
        active_refs = set(expected_refs) | set(deferred_refs)
        values = _evidence(
            _admission_count_values(active_refs, expected_refs, deferred_refs), "decision_read_model.context"
        )
    return values, _scope(packet, settings["batch_refs"], operation_refs, batches=_saved_batches(facts)), "unavailable"


def _covers_admission(definition) -> bool:
    """A full-admission metric covering the admission's active operations; delivery and runtime effort cover their
    own members."""
    return definition["scope"] == "full_admission" and definition["source"] not in (
        "archived_delivery",
        "runtime_operation_effort",
    )


def _candidate_coverage(source, ref, definitions):
    """Each requested candidate metric's covered members, each member set read once and only when a metric asks:
    the admission's active operations, the candidate's scheduled operations, or its saved schedule's resources."""
    scopes = {definition["scope"] for definition in definitions}
    active = sorted(source.active_operation_refs) if any(_covers_admission(item) for item in definitions) else None
    scheduled = sorted(source.scheduled_refs(ref)) if "full_candidate" in scopes else None
    cohort = source.full_candidate_resources(ref) if "saved_schedule_resources" in scopes else ()
    resources = {kind: [item["ref"] for item in cohort if item["kind"] == kind] for kind in ("machine", "operator")}
    coverage = {}
    for definition in definitions:
        key = definition["key"]
        if _covers_admission(definition):
            coverage[key] = {"covered_operation_refs": active}
        elif definition["scope"] == "full_candidate":
            coverage[key] = {"covered_operation_refs": scheduled}
        elif definition["scope"] == "saved_schedule_resources":
            coverage[key] = {
                "covered_resource_refs": resources["machine" if key.startswith("machine_") else "operator"]
            }
        else:
            coverage[key] = {}
    return coverage


def _candidate_window(source, ref, data, window):
    """The candidate's resource window: its cohort, partial while a kind's archived evidence is."""
    window["cohort"] = {kind + "_refs": data["resource_cohort"][kind + "_refs"] for kind in ("machine", "operator")}
    if any(
        source.resources.summary(ref, kind)["state"] in ("partial", "unavailable") for kind in ("machine", "operator")
    ):
        window.update(
            state="partial", reason=metric_reason("resource_evidence_incomplete", "部分班表或排产安排资料不全。")
        )


def _run(reader, packet: Union[RunPacket, LightRunPacket], window, bounds: LocalWindow, *, metric_keys):
    wanted = set(metric_keys)
    # Only a full run packet names no candidate; a lightweight one names the candidate it was built for.
    if isinstance(packet, RunPacket) and packet.candidate is None:
        return _unscheduled_run(reader, packet, window, wanted)
    ref = packet.candidate_ref
    source = reader.run_source(packet.ref, ref, window=bounds)
    data = reader.decision(packet.ref, bounds, candidate_ref=ref, metric_keys=metric_keys)
    # The decision read projects exactly the requested saved candidate (decision_history_candidate).
    [selected] = data["candidates"]
    values = {key: item for key, item in selected["metrics"].items() if key in wanted}
    definitions = [definition for definition in READONLY_METRIC_DEFINITIONS if definition["key"] in values]
    coverage = _candidate_coverage(source, ref, definitions)
    evidence = {}
    for definition in definitions:
        key = definition["key"]
        # The rewrite point: ``values`` shares the request's decision read (architecture-invariants「可变容器所有权」).
        item = dict(values[key], **coverage[key])
        if definition["scope"] == "fixed_resource_window" and key.endswith("balance_cv"):
            summary = source.resources.summary(ref, key.split("_", 1)[0])
            item.update({name: summary[name] for name in _RATIO_FIELDS})
        if key in ("changed_operation_count", "machine_change_count"):
            item["comparison_baseline"] = "candidate:" + source.reference_ref
            item["comparison_baseline_label"] = (
                _BASELINE_LABELS[("run", "candidate")]
                if source.reference_ref == source.basis["selected_candidate_ref"]
                else source.baseline["label"]
            )
        evidence[key] = HistoryMetricEvidence(item, _candidate_path(source, definition))
    _candidate_window(source, ref, data, window)
    batches = _saved_batches(packet.facts) if isinstance(packet, RunPacket) else packet.admitted_batches
    scope = _scope(
        packet,
        source.batch_refs,
        source.admitted_operation_refs,
        batches=batches,
        demand_us=source.preparation.demand_us(ref),
    )
    return evidence, scope, "available"


def _candidate_path(source, definition):
    """Where a saved candidate's metric (``decision_history_candidate``) reads its value.

    For ``candidate_comparison`` metrics, the public path ``"WorkbenchRunSideOperations"`` identifies the
    underlying per-operation arrangement archive fact table from which candidate stability metrics are
    generated (history reads the aggregate counts archived from it in ``WorkbenchPlanImpacts``)."""
    key, origin = definition["key"], definition["source"]
    if origin == "saved_algorithm":
        # 计算用时属于本轮共同优化，单张候选没有自己的值（not_applicable）。
        return None if key == "elapsed_seconds" else "candidate.artifact.metrics." + key
    if origin in ("admission", "candidate_tasks", "archived_delivery"):
        return "summary_json.metrics." + key
    if origin == "archived_changeover_events":
        # 每个窗口都切同一份保存的换型序列（含这次运行候选没有排程行的有效历史实绩）。
        return "occupancy_json"
    if origin == "archived_resource_calendar":
        return "summary_json.default_resource_cohorts" if source.is_default_window else "decision_read_model.calendar"
    return {
        "candidate_comparison": "候选方案工序对比",
        "runtime_operation_effort": "receipt.operation_effort.by_candidate",
    }[origin]


def _trial_preparation(saved, *, current_execution, contexts, effective_refs):
    return after_preparation_rows(
        saved_operation_efforts(
            saved["operation_effort"],
            identities={ref: context["operation"]["id"] for ref, context in contexts.items()},
            on_corrupt=invalid_trial_snapshot,
        ),
        current_execution=current_execution,
        current_evidence={"kind": "scenario", "scenario_ref": saved["scenario_ref"]},
        contexts=contexts,
        effective_refs=effective_refs,
    )


def _trial_resources(
    packet: TrialPacket,
    active_rows,
    window,
    bounds: LocalWindow,
    calendar,
    *,
    trial_intervals,
    closed_out,
    wanted,
    budget,
):
    """The trial's resource metrics (``trial.capacity.resource_sides``, the scenario read's same split): the resource
    cohort is what the reference side over every row or the trial's side occupies; the metrics are the trial's side,
    over ``active_rows``, the rows still effective when the scenario was saved, and the completed actuals of the
    closed-out members without a trial row (``closed_out``). The window's resource cohort and both kinds' summaries
    settle the public reading context (``window``) whichever metrics are asked for; the metrics themselves are built
    only when ``wanted`` asks for one. Its index keeps its cells in the request's ``budget``."""
    occupancy = resource_sides(trial_intervals, active_rows=active_rows, closed_out=closed_out)
    cohort = occupancy.cohort
    # 历史只读试调这一侧（``packet.ref``）的资源指标，窗口里没有别的一侧要建索引。
    engine = ResourceWindowMetrics(
        ResourceWindowInput(
            bounds.start,
            bounds.end,
            lambda: calendar,
            [{**item, "saved_id": calendar.bindings.get((item["kind"], item["ref"]))} for item in cohort],
            reference_available=True,
            side_tasks=lambda _key: occupancy.tasks,
            task_intervals=lambda _key: occupancy.intervals,
            actual_occupancy_refs=lambda _key: occupancy.actual_refs,
            computation_key=lambda key: key,
            budget=budget,
        )
    )
    # 设备与人员一并测：一次日历投影、同批占用测量，两类摘要再各自折出。
    engine.prepare_keys([packet.ref])
    summaries = {kind: engine.summary(packet.ref, kind) for kind in ("machine", "operator")}
    # 名单已按 ``(kind, ref)`` 排好，按种类筛出的编号保持这个顺序。
    window["cohort"] = {
        kind + "_refs": [row["ref"] for row in cohort if row["kind"] == kind] for kind in ("machine", "operator")
    }
    if any(summary["state"] in ("partial", "unavailable") for summary in summaries.values()):
        window.update(
            state="partial", reason=metric_reason("resource_evidence_incomplete", "部分班表或排产安排资料不全。")
        )
    requested = _RESOURCE_KEYS & wanted
    if not requested:
        return {}
    values = engine.metrics(packet.ref, keys=requested)
    # 占用率的分子分母公共生成器已按同一份摘要写好（``build_resource_metrics_from_summaries``），只给本次请求的均衡度补上。
    for kind, summary in summaries.items():
        cv_key = kind + "_balance_cv"
        if cv_key in values:
            values[cv_key].update({name: summary[name] for name in _RATIO_FIELDS})
    return values


def _trial_changeovers(packet: TrialPacket, bounds: LocalWindow, *, reader, wanted):
    """The trial's changeover metrics in the resource window, from its current side's one actual scan
    (``HistoryReader.changeover_scan``), as a decision side's (``build_changeover_metrics``), with where they read:
    the draft admission's execution once the scan consulted valid historical work the current rows hold no row of
    (completed, WIP, or paused truncated positive segments), whatever else it read; else the scenario rows' saved
    execution once it consulted a row's report segment; otherwise the scenario rows' current arrangements."""
    scan = reader.changeover_scan(packet, bounds)
    values = {key: item for key, item in build_changeover_metrics(scan.summary()).items() if key in wanted}
    if scan.consulted_background:
        return _evidence(values, "head.admission.execution")
    if scan.consulted_row_actuals:
        return _evidence(values, "试调方案报工记录")
    return _evidence(values, "试调方案当前安排")


def _trial(packet: TrialPacket, window, bounds: LocalWindow, *, reader, metric_keys):
    # Drafts and saved scenarios are permanent, so a trial source always carries both.
    wanted = set(metric_keys)
    saved = packet.saved
    condition = reader.condition_source(packet)
    origin = condition.origin
    # 保存时仍有效的行与成员（与方案读取 trial.service.scenario 同一份恢复）：交付、准备工时、资源与换型的当前侧只算
    # 它们，整批结案的按实绩照常算；退出试调的批次在持久账单中 details.after 为 None，不计入当前侧交付。
    side = reader.trial_side(packet)
    values = {}
    if _CURRENT_DELIVERY_KEYS & wanted:
        after_batches = [
            row["details"]["after"] for row in reader.trial_impacts(packet) if row["details"]["after"] is not None
        ]
        values.update(
            _evidence(
                delivery_metric_values(
                    delivery_summary(after_batches),
                    covered_refs=known_delivery_batch_refs(after_batches),
                    closed_out_refs=closed_out_delivery_batch_refs(after_batches),
                ),
                "plan_impacts",
            )
        )
    efforts = _trial_preparation(
        saved, current_execution=side.execution, contexts=condition.trial_contexts, effective_refs=side.effective_refs
    )
    if any(key in wanted for key, *_ in PREPARATION_METRICS):
        prep = preparation_summary(efforts)
        values.update(_evidence(prep["metrics"], "saved.operation_effort"))
        demand = prep["demand"]["value"]
    else:
        demand = preparation_demand(efforts)["value"]
    if _TRIAL_COUNT_KEYS & wanted:
        values.update(
            (key, HistoryMetricEvidence(item, _TRIAL_COUNT_PATHS[key]))
            for key, item in _trial_counts(packet, origin, side.effective_refs, reader=reader, wanted=wanted).items()
        )
    if "makespan_hours" in wanted:
        values["makespan_hours"] = HistoryMetricEvidence(
            _trial_makespan(side.active_rows, origin, side.intervals.rows), "试调方案当前安排"
        )
    if _CHANGEOVER_KEYS & wanted:
        values.update(_trial_changeovers(packet, bounds, reader=reader, wanted=wanted))
    values.update(
        _evidence(
            _trial_resources(
                packet,
                side.active_rows,
                window,
                bounds,
                condition.calendar,
                trial_intervals=side.intervals,
                closed_out=closed_out_actuals(origin),
                wanted=wanted,
                budget=reader.occupancy_budget,
            ),
            "head.admission.facts",
        )
    )
    # 范围是这次试调的工作：建稿时没退出的成员（参与的与整批结案的）与它们的批次，批次量读来源的原工作。
    scope = _scope(packet, origin.work_batch_refs, origin.work_refs, batches=condition.batches, demand_us=demand)
    return values, scope, "available"


def _trial_counts(packet: TrialPacket, origin, effective_refs, *, reader, wanted):
    """The trial's 6 operation counts asked for (``_TRIAL_COUNT_KEYS``), as a candidate's (``_run`` /
    ``decision_metrics``): each over the operations taking part in the trial, its denominator and covered set; the
    members closed out whole, withdrawn or deleted when the draft was created (outside ``TrialOrigin.participating_refs``)
    never count. The completion counts split the unarranged effective members that did not close out (every effective
    unarranged member belongs to a worked batch of the trial's current delivery): the ones waiting for material are
    deferred, the rest unplanned; the change counts are the sums of the plan impacts its save froze
    (``HistoryReader.trial_impacts``), the ones its scenario's comparison shows (``projection.comparison_from_impacts``)."""
    participating = origin.participating_refs
    counts, baselines = {}, {}
    if "scheduled_operation_count" in wanted:
        counts["scheduled_operation_count"] = len({row["operation_ref"] for row in packet.rows} & participating)
    if {"expected_operation_count", "unplanned_operation_count", "deferred_operation_count"} & wanted:
        pending = {
            ref: member
            for ref, member in origin.unarranged.items()
            if ref in effective_refs and not member["closed_out"]
        }
        deferred = {ref for ref, member in pending.items() if member["source_deferred"]}
        counts.update(
            expected_operation_count=len(participating - deferred),
            unplanned_operation_count=len(pending) - len(deferred),
            deferred_operation_count=len(deferred),
        )
    if _TRIAL_CHANGE_KEYS & wanted:
        impacts = reader.trial_impacts(packet)
        counts.update(
            changed_operation_count=sum(row["details"]["op_changed"] for row in impacts),
            machine_change_count=sum(row["machine_change_count"] for row in impacts),
        )
        # 两种改动计数对照同一基准，只在请求其一时生成一次。
        baselines = dict.fromkeys(_TRIAL_CHANGE_KEYS, trial_baseline_label(origin.admission))
    covered = sorted(participating)
    values = {}
    for key, value in counts.items():
        if key not in wanted:
            continue
        item = metric_value(
            value, total=len(participating), state="complete", scope="full_admission", member_unit="operation"
        )
        item["covered_operation_refs"] = covered
        if key in baselines:
            item["comparison_baseline"] = baselines[key]
        values[key] = item
    return values


def _trial_makespan(active_rows, origin, trial_rows):
    """The trial's makespan as a candidate's (``full_candidate``, exact microsecond span published in hours): from
    the earliest start to the latest end of the saved arrangements of the members taking part
    (``TrialOrigin.participating_refs``) among the rows still effective when the scenario was saved; execution seeds,
    external work and point events of those batches count, closed-out ones do not. None arranged, or one instant,
    spans 0."""
    rows = [row for row in active_rows if row["operation_ref"] in origin.participating_refs]
    spans = [trial_rows[row["operation_ref"]].current.span for row in rows]
    span_us = (
        datetime_to_us(max(end for _, end in spans)) - datetime_to_us(min(start for start, _ in spans)) if spans else 0
    )
    item = metric_value(us_to_hours(span_us), total=1, scope="full_candidate", member_unit="record")
    item["value_us"] = span_us
    item["covered_operation_refs"] = sorted(row["operation_ref"] for row in rows)
    return item


def materialize_history_metrics(reader, descriptor, query) -> None:
    """Read what ``project_history_metrics`` projects ``descriptor`` from, under the request's read snapshot: its
    packet and, by kind, a saved candidate's decision archives over its window (``_run``), an unscheduled run's
    admission context (``_unscheduled_run``) or a trial's persisted impacts and changeover scan (``_trial``)."""
    packet = reader.metric_packet(descriptor)
    keys = query["metric_keys"]
    if isinstance(packet, TrialPacket):
        if (_CURRENT_DELIVERY_KEYS | _TRIAL_CHANGE_KEYS) & set(keys):
            reader.trial_impacts(packet)
        if _CHANGEOVER_KEYS & set(keys):
            reader.materialize_changeover_scan(packet, reader.window_bounds(packet, query["resource_window_days"]))
    elif isinstance(packet, RunPacket) and packet.candidate is None:
        reader.admission_model(packet.ref)
    else:
        ref = packet.candidate_ref
        source = reader.run_source(packet.ref, ref, window=reader.window_bounds(packet, query["resource_window_days"]))
        materialize_enriched(source, [ref], metric_keys=keys)
        # 读取上下文与范围不论请求哪些指标都要：两类资源摘要与准备工时需求。
        source.resources.materialize([ref])
        source.materialize_projection(ref, "preparation")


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
    cache_key = (packet.kind, packet.ref, candidate_ref, bounds, window["days"], tuple(keys))
    if cache_key not in reader.history_metrics_cache:
        values, scope, state = (
            _trial(packet, window, bounds, reader=reader, metric_keys=keys)
            if isinstance(packet, TrialPacket)
            else _run(reader, packet, window, bounds, metric_keys=keys)
        )
        source_reason = (
            metric_reason("history_result_missing", "这次排产没有可查看的排产结果。")
            if state == "unavailable"
            else None
        )
        metrics = {
            key: (
                _metric(values[key].value, definitions[key], packet, values[key].path)
                if key in values
                else _missing(definitions[key], packet, source_reason)
            )
            for key in keys
        }
        reader.history_metrics_cache[cache_key] = {
            "metrics": metrics,
            "scope": scope,
            "source": {"kind": packet.kind, "ref": packet.ref, "state": state, "reason": source_reason},
            "reading_context": {"resource_window": window, "metric_basis": "archived_shared_projection"},
        }
    return reader.history_metrics_cache[cache_key]
