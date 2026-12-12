"""One read-only history snapshot with SQL pagination and on-demand pair reads."""

from core.models.workbench_decision_history import (
    HISTORY_VERSION,
    MAX_HISTORY_EXPORT_ROWS,
    admit_history_query,
    history_snapshot_scope,
    reject_history,
)
from core.services.workbench.facts.decision_metrics import METRIC_DEFINITIONS_BY_KEY, metric_definitions
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.history_entries.catalog import read_history_entries_page, read_history_snapshot_context
from core.shared.pagination import page_dict

from .metric_gate import COVERAGE_FIELDS, gate_history_metric
from .projection import (
    comparison_conclusion,
    condition_pair,
    configuration_pair,
    project_entry,
    reason,
    trend_projection,
    window_comparable,
)
from .reading import HistoryReader


def _anchor_descriptor(anchors, reference):
    if reference is None:
        return None
    value = anchors.get(reference)
    if value is None:
        reject_history("所选历史条目或基准运行已不存在，请刷新历史。", "entity_not_found", 404)
    return value


def _read(conn, values, *, all_rows, section=None, export_format=None, bind_snapshot):
    query, common_window = admit_history_query(values, strict_json=False)
    by_metric = METRIC_DEFINITIONS_BY_KEY
    if set(query["metric_keys"]) - set(by_metric):
        reject_history("指标列表含目录外项目，请从历史指标目录重新选择。")
    selected_ref = query["selected_entry_ref"]
    reference_ref = "run:" + query["reference_run_ref"] if query["reference_run_ref"] else None
    anchor_refs = list(dict.fromkeys(ref for ref in (selected_ref, reference_ref) if ref is not None))
    need_entries = section in (None, "entries")
    need_comparison = section in (None, "conditions", "configurations")
    with candidate_read_snapshot(conn):
        totals, state, anchors = read_history_snapshot_context(conn, query, anchor_refs)
        if all_rows and need_entries and totals["filtered"] > MAX_HISTORY_EXPORT_ROWS:
            reject_history("筛选出的历史超过 " + str(MAX_HISTORY_EXPORT_ROWS) + " 条，没有开始下载。请缩小日期或状态范围后再导出。",
                           "history_capacity_exceeded", 413)
        selected_descriptor = _anchor_descriptor(anchors, selected_ref)
        reference_descriptor = _anchor_descriptor(anchors, reference_ref)
        reader, projected, pairs = HistoryReader(conn, common_window=common_window), {}, {}
        anchor_descriptors = (
            (selected_descriptor,)
            if selected_descriptor is not None and reference_descriptor is selected_descriptor
            else tuple(descriptor for descriptor in (selected_descriptor, reference_descriptor) if descriptor is not None)
        )
        state["source_anchors"] = [reader.source_state(descriptor) for descriptor in anchor_descriptors]
        scope = history_snapshot_scope(query)
        snapshot = bind_snapshot(scope, state)

        page_rows = (
            read_history_entries_page(conn, query, all_rows=all_rows, decoded_by_ref=anchors)
            if need_entries
            else []
        )
        start = (query["page"] - 1) * query["size"]
        filtered_total = totals["filtered"]
        page = page_dict(
            query["page"],
            query["size"],
            filtered_total,
            has_more=False if all_rows else start + query["size"] < filtered_total,
        )
        descriptors = {**anchors, **{row["entry_ref"]: row for row in page_rows}}
        range_facts = {} if not all_rows and len(page_rows) > 1 else None

        def entry(descriptor, *, entry_range_facts):
            if descriptor is None:
                return None
            key = descriptor["entry_ref"]
            if key not in projected:
                projected[key] = project_entry(reader, descriptor, query, range_facts=entry_range_facts)
            return projected[key]

        entries = [entry(row, entry_range_facts=range_facts) for row in page_rows] if need_entries else []
        if section is None:
            selected = entry(selected_descriptor, entry_range_facts=None)
            reference = entry(reference_descriptor, entry_range_facts=None)
        else:
            selected = {"entry_ref": selected_descriptor["entry_ref"]} if selected_descriptor is not None else None
            reference = {"entry_ref": reference_descriptor["entry_ref"]} if reference_descriptor is not None else None
        if need_comparison:
            has_pair = selected is not None and reference is not None
            deltas = {}
            if section is None:
                conditions = condition_pair(reader, reference_descriptor, selected_descriptor, query, pairs, all_rows=all_rows)
                configurations, objective = configuration_pair(reader, reference_descriptor, selected_descriptor)
                for key in query["metric_keys"]:
                    if selected is not None and reference is not None:
                        deltas[key] = gate_history_metric(
                            by_metric[key],
                            reference["metrics"][key],
                            selected["metrics"][key],
                            production_state=conditions["state"],
                            objective_state=objective["state"],
                            window_comparable=window_comparable(reference, selected, by_metric[key]),
                        )
                    else:
                        deltas[key] = {
                            "value": None,
                            "state": "unavailable",
                            "direction": "neutral",
                            "reference_value": reference["metrics"][key]["value"] if reference else None,
                            "selected_value": selected["metrics"][key]["value"] if selected else None,
                            "reason": reason("history_pair_required", "比较指标需要实际历史条目和明确基准运行。"),
                        }
            elif section == "conditions":
                # A section export reads only its own partition; single-sided CSV outputs only an explanation row.
                conditions = (
                    None
                    if not has_pair and export_format == "csv"
                    else condition_pair(reader, reference_descriptor, selected_descriptor, query, pairs, all_rows=all_rows)
                )
                configurations = objective = None
            else:
                conditions = None
                if not has_pair and export_format == "csv":
                    configurations = objective = None
                else:
                    configurations, objective = configuration_pair(reader, reference_descriptor, selected_descriptor)
            pair = {"conditions": conditions, "configurations": configurations, "objective": objective}
            conclusion = (
                comparison_conclusion(query["comparison"], pair, deltas, has_pair)
                if section is None or not has_pair
                else None
            )
            comparison = {
                "mode": query["comparison"],
                "conditions": conditions,
                "configurations": configurations,
                "objective": objective,
                "metric_deltas": deltas,
                "conclusion": conclusion,
            }
        else:
            comparison = None
        trend = (
            {"point_scope": "current_page", "order": "asc", "points": []}
            if all_rows
            else trend_projection(
                reader,
                entries,
                descriptors,
                reference,
                reference_descriptor,
                query,
                by_metric,
                pairs,
                range_facts=range_facts,
            )
        )
        absolute = query["range_start"] is not None
        policy = {
            "mode": "absolute" if absolute else "fixed_days",
            "start": query["range_start"],
            "end": query["range_end"],
            "days": None if absolute else query["resource_window_days"],
            "anchor": "common_absolute_window" if absolute else "source_start",
            "time_basis": "factory_local",
            "boundary": "half_open",
        }
        data = {
            "history_version": HISTORY_VERSION,
            "filters": {key: value for key, value in query.items() if key != "snapshot_ref"},
            "entries": entries,
            "page": page,
            "totals": totals,
            "metric_definitions": metric_definitions(),
            "selection": {"entry": selected, "reference": reference},
            "comparison": comparison,
            "trend": trend,
            "resource_window": policy,
        }
        return data, snapshot


_INTERNAL_METRIC_FIELDS = COVERAGE_FIELDS


def _public_metric(item):
    return {key: value for key, value in item.items() if key not in _INTERNAL_METRIC_FIELDS}


def _public_scope(scope):
    return {
        **{key: value for key, value in scope.items() if key not in ("batch_refs", "operation_refs")},
        "batch_quantity": _public_metric(scope["batch_quantity"]),
    }


def _public_resource_window(window):
    cohort = window["cohort"]
    return {
        **window,
        "cohort": {
            "machine_count": len(cohort["machine_refs"]) if cohort["machine_refs"] is not None else None,
            "operator_count": len(cohort["operator_refs"]) if cohort["operator_refs"] is not None else None,
        },
    }


def _public_entry(item):
    if item is None:
        return None
    return {
        **item,
        "metrics": {key: _public_metric(value) for key, value in item["metrics"].items()},
        "scope": _public_scope(item["scope"]),
        "reading_context": {
            **item["reading_context"],
            "resource_window": _public_resource_window(item["reading_context"]["resource_window"]),
        },
    }


def _public_trend_point(point):
    return {
        **point,
        "metrics": {key: _public_metric(value) for key, value in point["metrics"].items()},
        "scope": _public_scope(point["scope"]),
        "resource_window": _public_resource_window(point["resource_window"]),
    }


def read_decision_history(conn, query, *, bind_snapshot):
    data, snapshot = _read(conn, query, all_rows=False, bind_snapshot=bind_snapshot)
    data = {
        **data,
        "entries": [_public_entry(row) for row in data["entries"]],
        "selection": {
            "entry": _public_entry(data["selection"]["entry"]),
            "reference": _public_entry(data["selection"]["reference"]),
        },
        "trend": {
            **data["trend"],
            "points": [_public_trend_point(point) for point in data["trend"]["points"]],
        },
    }
    return data, snapshot


def read_history_all(conn, query, *, section=None, export_format=None, bind_snapshot):
    return _read(conn, query, all_rows=True, section=section, export_format=export_format, bind_snapshot=bind_snapshot)
