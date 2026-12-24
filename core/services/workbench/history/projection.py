"""Event identities, factual range markers and service-owned trend connections.

Each projection has its read step beside it (``materialize_*``): the history read runs the read steps of the parts it
projects under its read snapshot, seals the reader and only then projects."""

from datetime import datetime
from typing import Optional

from core.services.workbench.history_entries.conditions import (
    analyze_prepared_history_conditions,
    compare_history_configurations,
    ensure_history_objective,
    materialize_history_conditions,
    objective_comparison_state,
)
from core.services.workbench.history_entries.packets import (
    EmptyComparisonPacket,
    LightRunPacket,
    RunPacket,
    TrialPacket,
)
from core.shared.local_datetime import LocalWindow

from .metric_gate import gate_history_metric
from .metrics import materialize_history_metrics, project_history_metrics

_WINDOW_FIELDS = ("mode", "start", "end", "days", "anchor", "time_basis", "boundary", "state", "cohort")


def reason(code, message):
    return {"code": code, "message": message}


def chronological_key(entry):
    value = entry["occurred_at"]
    return (
        value is None,
        datetime.fromisoformat(value.replace(" ", "T")) if value is not None else datetime.min,
        entry["entry_ref"],
    )


def _navigation(reader, descriptor):
    refs, kind = descriptor["source"], descriptor["source_kind"]
    packet = reader.metric_packet(descriptor)
    result = []

    def add(label, view, context, present):
        enabled = bool(present)
        result.append(
            {
                "label": label,
                "view": view,
                "context": context,
                "enabled": enabled,
                "reason": None if enabled else "该记录缺少可查看的关联资料。",
            }
        )

    if kind in ("run", "candidate_adoption"):
        # Runs are permanent; a run reference in a verified catalog entry always opens.
        add("查看原排产", "run", {"run_ref": refs["run_ref"]}, True)
        has_candidate = isinstance(packet, (RunPacket, LightRunPacket)) and packet.candidate_ref is not None
        add(
            "查看原候选分析",
            "analysis",
            {"run_ref": refs["run_ref"], "candidate_ref": refs["candidate_ref"]},
            refs["run_ref"] and refs["candidate_ref"] and has_candidate,
        )
    elif kind == "trial_adoption":
        add(
            "查看原试调",
            "trial",
            {"scenario_ref": refs["scenario_ref"]},
            refs["scenario_ref"] and isinstance(packet, TrialPacket),
        )
    if kind != "run":
        # Formal version identity comes from the saved binding, never the current plan.
        add("查看正式甘特", "gantt", {"plan_ref": refs["plan_ref"]}, refs["plan_ref"] is not None)
    return result


def _extract_range_facts(metrics):
    return {
        key: {
            field: metrics[key][field]
            for field in (
                "value",
                "known_subtotal",
                "state",
                "known_count",
                "unknown_count",
                "total_count",
                "covered_resource_refs",
            )
        }
        for key in _CAPACITY_KEYS
    }


_CAPACITY_KEYS = ("machine_available_hours", "operator_available_hours")


def _capacity_query(query):
    # Capacity changes remain visible on multi-point trend charts even when the chosen chart is a delivery metric.
    return {**query, "metric_keys": list(dict.fromkeys(query["metric_keys"] + list(_CAPACITY_KEYS)))}


def materialize_entry(reader, descriptor, query, *, with_range_facts):
    """Read what ``project_entry`` projects ``descriptor`` from (its navigation reads the same packet)."""
    materialize_history_metrics(reader, descriptor, _capacity_query(query) if with_range_facts else query)


def project_entry(reader, descriptor, query, *, range_facts):
    if range_facts is not None:
        raw = project_history_metrics(reader, descriptor, _capacity_query(query))
        projected = {**raw, "metrics": {key: raw["metrics"][key] for key in query["metric_keys"]}}
        range_facts[descriptor["entry_ref"]] = _extract_range_facts(raw["metrics"])
    else:
        projected = project_history_metrics(reader, descriptor, query)
    refs = descriptor["source"]
    identity = {
        "run_ref": refs["run_ref"],
        "candidate_ref": refs["candidate_ref"],
        "scenario_ref": refs["scenario_ref"],
        "draft_ref": refs["draft_ref"],
        "plan_ref": refs["plan_ref"],
        "plan_version": refs["version"],
        "receipt_ref": refs["receipt_ref"],
        "request_key": refs["request_key"],
    }
    issues = [projected["source"]["reason"]] if projected["source"]["reason"] is not None else []
    return {
        "entry_ref": descriptor["entry_ref"],
        "timeline": descriptor["timeline"],
        "source_kind": descriptor["source_kind"],
        "label": descriptor["label"],
        "occurred_at": descriptor["occurred_at"],
        "time_basis": descriptor["time_basis"],
        "state": descriptor["state"],
        "identity": identity,
        "times": descriptor["times"],
        "baseline": descriptor["baseline"],
        **projected,
        "navigation": _navigation(reader, descriptor),
        "issues": issues,
    }


def window_comparable(before, after, definition):
    if definition["scope"] not in ("fixed_resource_window", "fixed_changeover_window"):
        return True
    previous, selected = (entry["reading_context"]["resource_window"] for entry in (before, after))
    return all(previous[key] == selected[key] for key in ("start", "end", "time_basis", "boundary", "cohort"))


def range_changed(before, after, capacity_before, capacity_after):
    # 范围恒完整（metrics._scope）：批次总量的状态、计数与覆盖都由批次成员决定，另会变的只有按保存数量求出的合计。
    previous, selected = before["scope"], after["scope"]
    if any(previous[key] != selected[key] for key in ("batch_refs", "operation_refs", "demand_us")):
        return True
    if previous["batch_quantity"]["value"] != selected["batch_quantity"]["value"]:
        return True
    left, right = (entry["reading_context"]["resource_window"] for entry in (before, after))
    if any(left[key] != right[key] for key in _WINDOW_FIELDS):
        return True
    return capacity_before != capacity_after


def _shared_window(query, *, descriptor, reader) -> Optional[LocalWindow]:
    if reader.common_window is not None:
        return reader.common_window
    if descriptor is None:
        return None
    return reader.window_bounds(
        reader.metric_packet(descriptor),
        query["resource_window_days"],
    )


def _comparison_packets(reader, before_descriptor, after_descriptor):
    before = (
        reader.read(before_descriptor)
        if before_descriptor is not None
        else EmptyComparisonPacket(reason("reference_required", "请先选择对比基准。"))
    )
    selected = (
        reader.read(after_descriptor)
        if after_descriptor is not None
        else EmptyComparisonPacket(reason("selection_required", "请先选择要查看的历史记录。"))
    )
    return before, selected


def materialize_comparison_packets(reader, before_descriptor, after_descriptor):
    """Read the pair's full packets ``configuration_pair`` and ``condition_pair`` compare."""
    _comparison_packets(reader, before_descriptor, after_descriptor)


def configuration_pair(reader, before_descriptor, after_descriptor):
    """The pair's algorithm configurations and objective comparison."""
    before, selected = _comparison_packets(reader, before_descriptor, after_descriptor)
    return compare_history_configurations(
        reader.prepared_condition_source(before),
        reader.prepared_condition_source(selected),
    )


def _materialize_analyzed_pair(reader, before_descriptor, after_descriptor, window: Optional[LocalWindow]):
    before, selected = _comparison_packets(reader, before_descriptor, after_descriptor)
    reader.materialize_condition_pair(before, selected, window)


def _analyzed_condition_pair(reader, before_descriptor, after_descriptor, window: Optional[LocalWindow], cache):
    """The pair's production conditions over the one window the detail compares (``_shared_window``)."""
    key = (
        before_descriptor["entry_ref"] if before_descriptor else None,
        after_descriptor["entry_ref"] if after_descriptor else None,
        window,
    )
    if key not in cache:
        before, selected = _comparison_packets(reader, before_descriptor, after_descriptor)
        cache[key] = analyze_prepared_history_conditions(*reader.condition_pair(before, selected, window))
    return cache[key]


def materialize_condition_pair(reader, before_descriptor, after_descriptor, query):
    """Read what ``condition_pair`` compares over the detail's window."""
    _materialize_analyzed_pair(
        reader, before_descriptor, after_descriptor, _shared_window(query, descriptor=after_descriptor, reader=reader)
    )


def condition_pair(
    reader,
    before_descriptor,
    after_descriptor,
    query,
    cache,
    *,
    all_rows,
):
    before_side, after_side, cond_analysis = _analyzed_condition_pair(
        reader,
        before_descriptor,
        after_descriptor,
        _shared_window(query, descriptor=after_descriptor, reader=reader),
        cache,
    )
    return materialize_history_conditions(
        before_side,
        after_side,
        cond_analysis,
        condition_page=query["condition_page"],
        condition_size=query["condition_size"],
        all_rows=all_rows,
    )


def _same_comparison_baseline(before, after):
    if "comparison_baseline" not in before and "comparison_baseline" not in after:
        return True
    if "comparison_baseline" not in before or "comparison_baseline" not in after:
        return False
    return before["comparison_baseline"] is not None and before["comparison_baseline"] == after["comparison_baseline"]


def _observed_connection(before, after):
    return (
        before["value"] is not None
        and after["value"] is not None
        and before["state"] in ("complete", "partial", "not_applicable")
        and after["state"] in ("complete", "partial", "not_applicable")
        and all(before[key] is not None and before[key] == after[key] for key in ("unit", "metric_version", "scope"))
        and _same_comparison_baseline(before, after)
    )


def _digest_condition_states(reader, reference_descriptor, after_descriptor, query, window):
    """A trend point's condition and objective states when the saved digests decide them, else None: two saved
    window-independent digests that differ decide it; equal ones with the two default-window digests (each entry's own
    default window's conditions) decide it when both default windows are the one the detail compares (``window``). An
    entry saves that digest only while its outside facts are its protecting ones whatever the scans consult
    (``extract_entry_condition_digests``), so with both saved the union the detail reads adds nothing on either side;
    otherwise that window projects in full."""
    pair = (reference_descriptor, after_descriptor)
    statics = [descriptor["static_condition_digest"] for descriptor in pair]
    windowed = [descriptor["default_7d_calendar_digest"] for descriptor in pair]
    default_windows = (
        reader.common_window is None
        and query["resource_window_days"] == 7
        and all(reader.window_bounds(reader.metric_packet(descriptor), 7) == window for descriptor in pair)
    )
    if None not in statics and (statics[0] != statics[1] or default_windows and None not in windowed):
        state = "equal" if statics[0] == statics[1] and windowed[0] == windowed[1] else "different"
        return state, objective_comparison_state(reference_descriptor["objective"], after_descriptor["objective"])
    return None


def materialize_trend_gate(reader, reference_descriptor, after_descriptor, query):
    """Read what ``_trend_condition_gate`` compares a trend point over when the saved digests leave it open."""
    if reference_descriptor is None:
        return
    window = _shared_window(query, descriptor=after_descriptor, reader=reader)
    if _digest_condition_states(reader, reference_descriptor, after_descriptor, query, window) is None:
        _materialize_analyzed_pair(reader, reference_descriptor, after_descriptor, window)


def _trend_condition_gate(reader, reference_descriptor, after_descriptor, query, cache):
    """A trend point's condition state, the detail's for the same window (``_analyzed_condition_pair``) unless the
    saved digests decide it (``_digest_condition_states``)."""
    if reference_descriptor is None:
        return "unknown", "unknown"
    window = _shared_window(query, descriptor=after_descriptor, reader=reader)
    decided = _digest_condition_states(reader, reference_descriptor, after_descriptor, query, window)
    if decided is not None:
        return decided
    before_side, after_side, cond_analysis = _analyzed_condition_pair(
        reader, reference_descriptor, after_descriptor, window, cache
    )
    objective_state = objective_comparison_state(
        ensure_history_objective(before_side["prepared"]),
        ensure_history_objective(after_side["prepared"]),
    )
    return cond_analysis["state"], objective_state


def trend_projection(
    reader, entries, descriptors, reference, reference_descriptor, query, definitions, cache, *, range_facts
):
    points, previous, previous_allowed = [], None, {}
    for entry in sorted(entries, key=chronological_key):
        state, allowed = "not_compared", {}
        if query["comparison"] == "same_conditions":
            state, objective_state = _trend_condition_gate(
                reader,
                reference_descriptor,
                descriptors[entry["entry_ref"]],
                query,
                cache,
            )
            for key in query["metric_keys"]:
                allowed[key] = (
                    reference is not None
                    and gate_history_metric(
                        definitions[key],
                        reference["metrics"][key],
                        entry["metrics"][key],
                        production_state=state,
                        objective_state=objective_state,
                        window_comparable=window_comparable(reference, entry, definitions[key]),
                    )["state"]
                    == "comparable"
                )
        else:
            allowed = {key: True for key in query["metric_keys"]}
        connections = {
            key: bool(
                previous is not None
                and previous["occurred_at"] is not None
                and entry["occurred_at"] is not None
                and previous_allowed.get(key)
                and allowed[key]
                and _observed_connection(previous["metrics"][key], entry["metrics"][key])
            )
            for key in query["metric_keys"]
        }
        points.append(
            {
                key: entry[key]
                for key in ("entry_ref", "occurred_at", "time_basis", "label", "state", "metrics", "scope")
            }
        )
        points[-1].update(
            resource_window=entry["reading_context"]["resource_window"],
            range_changed=previous is not None
            and range_changed(
                previous,
                entry,
                range_facts[previous["entry_ref"]],
                range_facts[entry["entry_ref"]],
            ),
            condition_state=state,
            connections=connections,
        )
        previous, previous_allowed = entry, allowed
    return {"point_scope": "current_page", "order": "asc", "points": points}


def comparison_conclusion(mode, pair, deltas, has_pair):
    improved = [key for key, item in deltas.items() if item["state"] == "comparable" and item["direction"] == "better"]
    worsened = [key for key, item in deltas.items() if item["state"] == "comparable" and item["direction"] == "worse"]
    state, message, cause = "observed", "以下为历次排产记录的实际指标走势。", None
    if mode == "same_conditions":
        if not has_pair:
            state, message, cause = (
                "unavailable",
                "请先选定当前记录和对比基准后再查看同条件对比。",
                reason("history_pair_required", "同条件对比需要先选定当前记录和对比基准。"),
            )
        elif pair["conditions"]["state"] == "different":
            state, message, cause = (
                "different_conditions",
                "两次排产的生产条件不同，不能直接比好坏，请在下方查看具体差异。",
                reason("history_production_conditions_different", "两次排产的生产条件不同。"),
            )
        elif pair["conditions"]["state"] == "unknown":
            state, message, cause = (
                "unavailable",
                "生产条件资料不全，无法判断条件是否一致，请分别查看结果。",
                reason("history_production_conditions_unknown", "两次排产的生产条件资料不全。"),
            )
        elif pair["objective"]["state"] != "equal":
            different = pair["objective"]["state"] == "different"
            state = "different_objective" if different else "unavailable"
            message = (
                "两次排产的优化目标不同，不能直接比好坏，请分别查看结果。"
                if different
                else "未记录优化目标，无法判断是否一致。"
            )
            cause = reason("history_objective_" + pair["objective"]["state"], message)
        elif not deltas or any(item["state"] != "comparable" for item in deltas.values()):
            state, message = "unavailable", "部分指标的统计范围或计算方式不同，不能直接对比。"
            cause = next(
                (item["reason"] for item in deltas.values() if item["state"] != "comparable"),
                reason("history_metric_unavailable", message),
            )
        elif improved and worsened:
            state, message = "comparable", "同条件下部分指标改善、部分指标变差，请结合业务目标取舍。"
        elif worsened:
            state, message = "worse", "所选指标在同条件下变差。"
        elif improved:
            state, message = "improved", "所选指标在同条件下改善。"
        elif all(item["direction"] == "equal" for item in deltas.values()):
            state, message = "equal", "所选指标在同条件下相同。"
        else:
            state, message = "comparable", "生产条件和优化目标一致，以下指标可直接对比。"
    return {
        "state": state,
        "message": message,
        "reason": cause,
        "improved_metric_keys": improved if mode == "same_conditions" else [],
        "worsened_metric_keys": worsened if mode == "same_conditions" else [],
    }
