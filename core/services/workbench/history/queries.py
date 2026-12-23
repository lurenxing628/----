"""One read-only history snapshot with SQL pagination and on-demand pair reads."""

from core.models.workbench_decision_history import (
    HISTORY_VERSION,
    MAX_HISTORY_EXPORT_ROWS,
    admit_history_query,
    history_snapshot_scope,
    reject_history,
)
from core.models.workbench_run_effort import hours_or_none
from core.services.workbench.facts.decision_metrics import METRIC_DEFINITIONS_BY_KEY, metric_definitions
from core.services.workbench.facts.preparation_projection import (
    PREPARATION_METRICS,
    preparation_metric_hours,
    public_preparation_delta,
)
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.history_entries.catalog import read_history_entries_page, read_history_snapshot_context
from core.shared.pagination import page_dict

from .metric_gate import COVERAGE_FIELDS, gate_history_metric
from .projection import (
    comparison_conclusion,
    condition_pair,
    configuration_pair,
    materialize_comparison_packets,
    materialize_condition_pair,
    materialize_entry,
    materialize_trend_gate,
    project_entry,
    reason,
    trend_projection,
    window_comparable,
)
from .reading import HistoryReader

#: 准备工时指标：读取与比较时都是整数微秒，公开投影（``_HistoryView.project`` 的出口）换一次小时。
_PREPARATION_KEYS = frozenset(key for key, *_rest in PREPARATION_METRICS)


def _metric_hours(key, item):
    return preparation_metric_hours(item) if key in _PREPARATION_KEYS else item


def _scope_hours(scope):
    """The scope as published: its demand's whole microseconds (``metrics._scope``) become ``demand_hours`` in place."""
    return {
        ("demand_hours" if key == "demand_us" else key): (hours_or_none(value) if key == "demand_us" else value)
        for key, value in scope.items()
    }


def _entry_hours(item):
    """One projected entry or trend point as published: its preparation metrics and its scope's demand in hours."""
    return {
        **item,
        "metrics": {key: _metric_hours(key, value) for key, value in item["metrics"].items()},
        "scope": _scope_hours(item["scope"]),
    }


def _deltas_hours(deltas):
    return {
        key: public_preparation_delta(delta) if key in _PREPARATION_KEYS else delta for key, delta in deltas.items()
    }


def _anchor_descriptor(anchors, reference):
    if reference is None:
        return None
    value = anchors.get(reference)
    if value is None:
        reject_history("所选历史条目或基准运行已不存在，请刷新历史。", "entity_not_found", 404)
    return value


class _HistoryView:
    """One history read's parts, decided once from its admitted query: the page entries, the selected pair and the
    comparison partitions it projects, and the trend. ``materialize`` reads their sources under the read snapshot
    (each projection's read step), ``project`` builds them once the sealed reader serves those sources alone."""

    def __init__(self, query, *, section, export_format, all_rows, anchors, page_rows, selected, reference):
        self.query, self.section, self.all_rows = query, section, all_rows
        self.page_rows, self.selected, self.reference = page_rows, selected, reference
        self.descriptors = {**anchors, **{row["entry_ref"]: row for row in page_rows}}
        self.has_pair = selected is not None and reference is not None
        self.need_entries = section in (None, "entries")
        self.need_comparison = section in (None, "conditions", "configurations")
        # A section export reads only its own partition; single-sided CSV outputs only an explanation row.
        partition = self.has_pair or export_format != "csv"
        self.conditions = section is None or section == "conditions" and partition
        self.configurations = section is None or section == "configurations" and partition
        self.range_facts = not all_rows and len(page_rows) > 1
        self.same_conditions_trend = not all_rows and query["comparison"] == "same_conditions"

    def materialize(self, reader) -> None:
        query = self.query
        for row in self.page_rows:
            materialize_entry(reader, row, query, with_range_facts=self.range_facts)
        if self.section is None:
            for descriptor in (self.selected, self.reference):
                if descriptor is not None:
                    materialize_entry(reader, descriptor, query, with_range_facts=False)
        if self.conditions:
            materialize_condition_pair(reader, self.reference, self.selected, query)
        if self.configurations:
            materialize_comparison_packets(reader, self.reference, self.selected)
        if self.same_conditions_trend:
            for row in self.page_rows:
                materialize_trend_gate(reader, self.reference, row, query)

    def project(self, reader, totals):
        query, by_metric = self.query, METRIC_DEFINITIONS_BY_KEY
        selected_descriptor, reference_descriptor = self.selected, self.reference
        projected, pairs = {}, {}
        start = (query["page"] - 1) * query["size"]
        filtered_total = totals["filtered"]
        page = page_dict(
            query["page"],
            query["size"],
            filtered_total,
            has_more=False if self.all_rows else start + query["size"] < filtered_total,
        )
        range_facts = {} if self.range_facts else None

        def entry(descriptor, *, entry_range_facts):
            if descriptor is None:
                return None
            key = descriptor["entry_ref"]
            if key not in projected:
                projected[key] = project_entry(reader, descriptor, query, range_facts=entry_range_facts)
            return projected[key]

        entries = [entry(row, entry_range_facts=range_facts) for row in self.page_rows] if self.need_entries else []
        if self.section is None:
            selected = entry(selected_descriptor, entry_range_facts=None)
            reference = entry(reference_descriptor, entry_range_facts=None)
        else:
            selected = {"entry_ref": selected_descriptor["entry_ref"]} if selected_descriptor is not None else None
            reference = {"entry_ref": reference_descriptor["entry_ref"]} if reference_descriptor is not None else None
        comparison = self._comparison(reader, selected, reference, pairs) if self.need_comparison else None
        trend = (
            {"point_scope": "current_page", "order": "asc", "points": []}
            if self.all_rows
            else trend_projection(
                reader,
                entries,
                self.descriptors,
                reference,
                reference_descriptor,
                query,
                by_metric,
                pairs,
                range_facts=range_facts,
            )
        )
        # 比较与趋势已按整数微秒判完；从这里起是 HTTP 与导出文件共用的公开投影，准备工时与需求各换一次小时。
        if self.section is None:
            selected, reference = (None if row is None else _entry_hours(row) for row in (selected, reference))
        if comparison is not None:
            comparison = {**comparison, "metric_deltas": _deltas_hours(comparison["metric_deltas"])}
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
        return {
            "history_version": HISTORY_VERSION,
            "filters": {key: value for key, value in query.items() if key != "snapshot_ref"},
            "entries": [_entry_hours(row) for row in entries],
            "page": page,
            "totals": totals,
            "metric_definitions": metric_definitions(),
            "selection": {"entry": selected, "reference": reference},
            "comparison": comparison,
            "trend": {**trend, "points": [_entry_hours(point) for point in trend["points"]]},
            "resource_window": policy,
        }

    def _comparison(self, reader, selected, reference, pairs):
        query, by_metric, all_rows = self.query, METRIC_DEFINITIONS_BY_KEY, self.all_rows
        selected_descriptor, reference_descriptor, has_pair = self.selected, self.reference, self.has_pair
        deltas = {}
        if self.section is None:
            conditions = condition_pair(
                reader, reference_descriptor, selected_descriptor, query, pairs, all_rows=all_rows
            )
            configurations, objective = configuration_pair(reader, reference_descriptor, selected_descriptor)
            for key in query["metric_keys"]:
                if has_pair:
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
        else:
            conditions = (
                condition_pair(reader, reference_descriptor, selected_descriptor, query, pairs, all_rows=all_rows)
                if self.conditions
                else None
            )
            configurations, objective = (
                configuration_pair(reader, reference_descriptor, selected_descriptor)
                if self.configurations
                else (None, None)
            )
        pair = {"conditions": conditions, "configurations": configurations, "objective": objective}
        conclusion = (
            comparison_conclusion(query["comparison"], pair, deltas, has_pair)
            if self.section is None or not has_pair
            else None
        )
        return {
            "mode": query["comparison"],
            "conditions": conditions,
            "configurations": configurations,
            "objective": objective,
            "metric_deltas": deltas,
            "conclusion": conclusion,
        }


def _read(conn, values, *, all_rows, section=None, export_format=None, bind_snapshot):
    """Read the history sources under one read snapshot (its bounded catalog queries, then each projected part's read
    step), seal the reader and project after the snapshot closes, with no SQLite transaction open."""
    query, common_window = admit_history_query(values, strict_json=False)
    if set(query["metric_keys"]) - set(METRIC_DEFINITIONS_BY_KEY):
        reject_history("指标列表含目录外项目，请从历史指标目录重新选择。")
    selected_ref = query["selected_entry_ref"]
    reference_ref = "run:" + query["reference_run_ref"] if query["reference_run_ref"] else None
    anchor_refs = list(dict.fromkeys(ref for ref in (selected_ref, reference_ref) if ref is not None))
    need_entries = section in (None, "entries")
    with candidate_read_snapshot(conn):
        totals, state, anchors = read_history_snapshot_context(conn, query, anchor_refs)
        if all_rows and need_entries and totals["filtered"] > MAX_HISTORY_EXPORT_ROWS:
            reject_history(
                "筛选出的历史超过 "
                + str(MAX_HISTORY_EXPORT_ROWS)
                + " 条，没有开始下载。请缩小日期或状态范围后再导出。",
                "history_capacity_exceeded",
                413,
            )
        selected_descriptor = _anchor_descriptor(anchors, selected_ref)
        reference_descriptor = _anchor_descriptor(anchors, reference_ref)
        reader = HistoryReader(conn, common_window=common_window)
        anchor_descriptors = (
            (selected_descriptor,)
            if selected_descriptor is not None and reference_descriptor is selected_descriptor
            else tuple(
                descriptor for descriptor in (selected_descriptor, reference_descriptor) if descriptor is not None
            )
        )
        state["source_anchors"] = [reader.source_state(descriptor) for descriptor in anchor_descriptors]
        snapshot = bind_snapshot(history_snapshot_scope(query), state)
        page_rows = (
            read_history_entries_page(conn, query, all_rows=all_rows, decoded_by_ref=anchors) if need_entries else []
        )
        view = _HistoryView(
            query,
            section=section,
            export_format=export_format,
            all_rows=all_rows,
            anchors=anchors,
            page_rows=page_rows,
            selected=selected_descriptor,
            reference=reference_descriptor,
        )
        view.materialize(reader)
        reader.seal()
    return view.project(reader, totals), snapshot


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
