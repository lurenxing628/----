"""Read immutable decision projections without loading their source archives."""

from collections import defaultdict
from datetime import datetime, timedelta
from typing import AbstractSet, Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple, overload

from core.models.content import read_stored_json
from core.models.duration import us_to_hours
from core.models.enums import RUN_RESULT_STATE_VALUES, RUN_TERMINAL_STATES
from core.models.workbench_changeover import ARRANGEMENTS_UNAVAILABLE_MESSAGE
from core.models.workbench_run_candidate import MAX_COLLECTION_BYTES, local_time, reference
from core.shared.local_datetime import us_to_datetime

from .arrangement_segments import (
    ArrangementSegment,
    HistorySegment,
    arrangement_segments,
    occupied_resource_refs,
    occupied_segment_dtos,
)
from .candidate_facts import OccupiedSegmentTuple
from .candidate_values import bounded_size, corrupt
from .decision_metrics import RESOURCE_METRICS, metric_value, ratio_difference
from .resource_intervals import KINDS, OccupancyKey, occupancy_key
from .resource_projection import RESOURCE_METRIC_VERSION
from .resource_summary import HOUR_FIELDS, resource_metric_known, us_key
from .run_history_projection import failure_reason, validate_job_clocks

OPERATION_MEMBERS = frozenset(
    (
        "operation_refs",
        "admission_operation_refs",
        "expected_operation_refs",
        "scheduled_operation_refs",
        "deferred_operation_refs",
        "unplanned_operation_refs",
        "covered_operation_refs",
    )
)
BATCH_MEMBERS = frozenset(
    (
        "batch_refs",
        "covered_batch_refs",
        "complete_batch_refs",
        "incomplete_batch_refs",
        "ordinary_incomplete_batch_refs",
        "deferred_batch_refs",
        "unknown_batch_refs",
        "closed_out_batch_refs",
    )
)
_PREPARATION_ALLOCATION_MEMBERS = frozenset(
    ("new_schedule", "retained", "execution", "completed", "external", "unplanned", "deferred", "unknown")
)
ARRANGEMENT_COLUMNS = (
    "row_ref",
    "operation_ref",
    "batch_ref",
    "batch_label",
    "process_label",
    "process_type_ref",
    "process_type_label",
    "start",
    "end",
    "machine_resource_index",
    "operator_resource_index",
    "supplier_resource_index",
    "source",
    "retention_reason",
    "event_kind",
    "occupies_resources",
    "data_gaps",
)
ZERO_AVAILABLE_CAPACITY_REASON = {
    "code": "zero_available_capacity",
    "message": "共同资源时段内没有正容量，占用率不适用。",
}
DELTA_FIELDS = (
    "available_hours",
    "occupied_hours",
    "summed_load_hours",
    "outside_calendar_hours",
    "overlap_hours",
    "utilization_ratio",
    "demand_ratio",
    "peak_utilization",
    "span_occupied_hours",
    "span_summed_hours",
    "span_overlap_hours",
    "overlap_span_hours",
)
_RATIO_NUMERATORS = {"utilization_ratio": "occupied_us", "demand_ratio": "summed_load_us"}


def resource_ratio_deltas(before: Mapping[str, Any], after: Mapping[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Each ratio's exact difference between two sides of one resource window, period or kind summary."""
    idle = all(
        side["state"] == "not_applicable" or side["state"] == "complete" and side["available_hours"] == 0
        for side in (before, after)
    )
    result = {}
    for field in ("utilization_ratio", "demand_ratio", "peak_utilization"):
        reference, selected = before[field], after[field]
        state = "not_applicable" if idle else "unavailable" if reference is None or selected is None else "comparable"
        num = _RATIO_NUMERATORS.get(field)
        value = (
            None
            if state != "comparable"
            else ratio_difference(after[num], after["available_us"], before[num], before["available_us"])
            if num is not None
            else selected - reference
        )
        result[field] = {
            "value": value,
            "state": state,
            "direction": "equal" if value == 0 else "neutral",
            "reference_value": reference,
            "selected_value": selected,
            "reason": ZERO_AVAILABLE_CAPACITY_REASON if idle else None,
        }
    return result


def compared_resources(
    before: Mapping[str, Any],
    after: Mapping[str, Any],
    fields: Sequence[str] = DELTA_FIELDS,
    *,
    extra_metric_deltas: Optional[Mapping[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Both sides of one resource window, period or kind summary, sharing one exact ratio-difference calculation."""
    metric_deltas = resource_ratio_deltas(before, after)
    deltas = {
        key: metric_deltas[key]["value"]
        if key in metric_deltas
        else None
        if before[key] is None or after[key] is None
        else us_to_hours(after[us_key(key)] - before[us_key(key)])
        if key in HOUR_FIELDS
        else after[key] - before[key]
        for key in fields
    }
    if extra_metric_deltas:
        metric_deltas.update(extra_metric_deltas)
        deltas.update({key: item["value"] for key, item in extra_metric_deltas.items()})
    return {"before": before, "after": after, "deltas": deltas, "metric_deltas": metric_deltas}


ALL_RESOURCE_METRIC_KEYS: FrozenSet[str] = frozenset(
    kind + "_" + field for kind in ("machine", "operator") for field, *_ in RESOURCE_METRICS
)


def build_resource_metrics_from_summaries(
    summaries, window_rows_by_ref, resources, work_available: bool, *, keys: AbstractSet[str]
) -> Dict[str, Any]:
    result = {}
    for kind in ("machine", "operator"):
        prefix = kind + "_"
        wanted_fields = [field for field, *_ in RESOURCE_METRICS if prefix + field in keys]
        if not wanted_fields:
            continue
        summary = summaries[kind]
        total = summary["resource_count"]
        kind_resources = [row for row in resources if row["kind"] == kind]
        for field in wanted_fields:
            value = summary[field]
            missing_work = summary["unknown_workload_count"] > 0 or not work_available
            empty = (
                total == 0
                and not missing_work
                or field == "balance_cv"
                and summary["balance_state"] == "not_applicable"
                or field == "utilization_ratio"
                and summary["available_hours"] == 0
                and not missing_work
            )
            known_refs = [
                row["ref"] for row in kind_resources if resource_metric_known(window_rows_by_ref[row["ref"]], field)
            ]
            unknown = total - len(known_refs)
            state = (
                "not_applicable"
                if empty
                else "complete"
                if value is not None
                else "partial"
                if known_refs
                else "unavailable"
            )
            if field == "balance_cv":
                state = summary["balance_state"]
            reason = (
                summary["balance_reason"]
                if field == "balance_cv"
                else {
                    "code": "resource_evidence_incomplete",
                    "message": "归档班表、任务时间或资源身份缺项，显示可核对的已知小计。",
                }
                if value is None and not empty
                else ZERO_AVAILABLE_CAPACITY_REASON
                if field == "utilization_ratio" and empty
                else None
            )
            item = metric_value(
                value,
                total=total,
                unknown=unknown,
                subtotal=summary["known_" + field],
                state=state,
                scope="fixed_resource_window",
                reason=reason,
                metric_version=RESOURCE_METRIC_VERSION,
                member_unit=kind,
            )
            item.update(
                covered_resource_refs=known_refs,
                issues=summary["issues"],
                unknown_workload_count=summary["unknown_workload_count"],
            )
            if field in HOUR_FIELDS:
                item["value_us"] = summary[us_key(field)]
            if field == "utilization_ratio":
                item.update(
                    {
                        name: summary[name]
                        for name in ("numerator_hours", "denominator_hours", "numerator_us", "denominator_us")
                    }
                )
            result[prefix + field] = item
    return result


def resource_catalog(pools, saved_resources) -> List[Dict[str, Any]]:
    """One comparison's common resource catalog: every resource of ``pools`` (each one side's resource view cohort,
    ``resource_cohort`` rows) once, in ``(kind, ref)`` order under the label of the first side holding it, with the
    archived id the admission saved for it in ``saved_resources`` (the decision context's ``resources``); a resource
    only an arrangement names has none. Admission precomputes its default resource cohorts from this catalog and a
    decision read rebuilds the same one for its own window."""
    saved_ids = {(item["kind"], item["ref"]): item["saved_id"] for item in saved_resources}
    labels: Dict[Tuple[str, str], str] = {}
    for pool in pools:
        for row in pool:
            identity = row["kind"], row["ref"]
            if identity not in labels:
                labels[identity] = row["label"]
    return [
        {"kind": kind, "ref": ref, "label": labels[kind, ref], "saved_id": saved_ids.get((kind, ref))}
        for kind, ref in sorted(labels)
    ]


def build_changeover_metrics(summary: Mapping[str, Any]) -> Dict[str, Any]:
    """Both changeover metrics of one side's counts (``ChangeoverScan.summary``), counted in its window's members
    (``covered_operation_refs``) and its unknown work; a side without saved arrangements (no known count) is one
    unknown with that reason, a known sequence with gaps or overlaps another."""
    reason = (
        None
        if summary["state"] == "complete"
        else {"code": "arrangements_unavailable", "message": ARRANGEMENTS_UNAVAILABLE_MESSAGE}
        if summary["known_count"] is None
        else {
            "code": "changeover_sequence_incomplete",
            "message": "部分实际设备序列缺少工种身份、时间或存在重叠，切换统计保留已知小计。",
        }
    )
    covered = summary["covered_operation_refs"]
    unknown = summary["unknown_count"]
    values = {}
    for name, value, subtotal in (
        ("type_changeover_count", summary["count"], summary["known_count"]),
        ("changed_machine_count", summary["changed_machine_count"], summary["known_changed_machine_count"]),
    ):
        item = metric_value(
            value,
            total=max(len(covered), unknown),
            unknown=unknown,
            subtotal=subtotal,
            state=summary["state"],
            scope="fixed_changeover_window",
            reason=reason,
            metric_version=summary["metric_version"],
            member_unit="operation",
        )
        item["covered_operation_refs"] = covered
        values[name] = item
    return values


def by_operation(tasks):
    """Each operation's one arranged task: candidate tasks hold ``UNIQUE(candidate_ref, operation_ref)`` and the
    official plan one Schedule row per operation (``idx_schedule_version_op_ref_unique``)."""
    return {task["operation_ref"]: task for task in tasks}


def span_bounds(spans):
    """The half-open bounds covering ``spans``; a point at the latest end stays inside."""
    low, high = min(pair[0] for pair in spans), max(pair[1] for pair in spans)
    if any(pair[0] == pair[1] == high for pair in spans):
        high += timedelta(microseconds=1)
    return low, high


def task_bounds(tasks, intervals):
    spans = [intervals[row["row_ref"]] for row in tasks]
    spans.extend(
        (datetime.fromisoformat(seg["start"]), datetime.fromisoformat(seg["end"]))
        for row in tasks
        for seg in row["occupied_segments"]
    )
    return span_bounds(spans)


def us_bounds(pair: Optional[Sequence[int]]) -> Optional[Tuple[datetime, datetime]]:
    return (us_to_datetime(pair[0]), us_to_datetime(pair[1])) if pair is not None else None


def group_internal_resource_rows(rows: Sequence[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    grouped: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for row in rows:
        if row["source"] == "external":
            continue
        for kind in KINDS:
            value = row[kind]
            if value is not None:
                grouped[value["ref"]].append(row)
    return grouped


def window_overlap_bounds(
    rows: Sequence[Dict[str, Any]],
    intervals: Mapping[OccupancyKey, Tuple[datetime, datetime]],
    window_bounds: Tuple[datetime, datetime],
) -> Optional[Tuple[datetime, datetime]]:
    low, high = window_bounds
    spans = [span for span in (intervals[occupancy_key(row)] for row in rows) if span[0] < high and span[1] > low]
    return span_bounds(spans) if spans else None


class Memberships:
    """Known operation/batch fields reference one ordered permanent directory."""

    def __init__(self, value):
        if type(value) is not dict or set(value) != {"operation_refs", "batch_refs", "operation_sets", "batch_sets"}:
            corrupt()
        self.value, self._resolved = value, {}
        for kind in ("operation", "batch"):
            refs, sets = value[kind + "_refs"], value[kind + "_sets"]
            if type(refs) is not list or type(sets) is not list:
                corrupt()
            for ref in refs:
                reference(ref, stored=True)
            if len(set(refs)) != len(refs):
                corrupt()
            for values in sets:
                if type(values) is not list or any(
                    type(index) is not int or not 0 <= index < len(refs) for index in values
                ):
                    corrupt()

    def refs(self, value, kind):
        if type(value) is list:
            return value
        if (
            type(value) is not dict
            or set(value) != {"membership_kind", "membership_index"}
            or value["membership_kind"] != kind
            or type(value["membership_index"]) is not int
        ):
            corrupt()
        index = value["membership_index"]
        sets = self.value[kind + "_sets"]
        if not 0 <= index < len(sets):
            corrupt()
        key = kind, index
        if key not in self._resolved:
            refs = self.value[kind + "_refs"]
            self._resolved[key] = [refs[position] for position in sets[index]]
        return self._resolved[key]

    @overload
    def expand(self, value: Dict[str, Any], *, allocation_coverage: bool = False) -> Dict[str, Any]: ...

    @overload
    def expand(self, value: List[Any], *, allocation_coverage: bool = False) -> List[Any]: ...

    @overload
    def expand(self, value: Any, *, allocation_coverage: bool = False) -> Any: ...

    def expand(self, value: Any, *, allocation_coverage: bool = False) -> Any:
        """Restore only the contract's named membership fields where consumed."""
        if type(value) is list:
            return [self.expand(item) for item in value]
        if type(value) is not dict:
            return value
        result = {}
        for field, item in value.items():
            if allocation_coverage and field in _PREPARATION_ALLOCATION_MEMBERS:
                result[field] = self.refs(item, "operation")
            elif field in OPERATION_MEMBERS and item is not None:
                result[field] = self.refs(item, "operation")
            elif field in BATCH_MEMBERS and item is not None:
                result[field] = self.refs(item, "batch")
            else:
                coverage = field == "coverage" and type(item) is dict and set(item) <= _PREPARATION_ALLOCATION_MEMBERS
                result[field] = self.expand(item, allocation_coverage=coverage)
        return result


def _resolve_resource(index: Any, kind: str, resources: List[Dict[str, Any]]) -> Dict[str, str]:
    if type(index) is not int or not 0 <= index < len(resources) or resources[index]["kind"] != kind:
        corrupt()
    item = resources[index]
    return {"ref": item["ref"], "label": item["label"]}


def _row_segments(
    row: Mapping[str, Any],
    interval: Tuple[datetime, datetime],
    actual: Optional[Tuple[OccupiedSegmentTuple, ...]],
) -> Tuple[ArrangementSegment, ...]:
    """One task row's ordered ``ArrangementSegment`` tuple over its ``interval`` and its ``actual`` occupancies."""
    history = () if not actual else tuple(HistorySegment(s, e, m, o) for s, e, m, o in actual)
    return arrangement_segments(
        source=row["source"],
        retention_reason=row["retention_reason"],
        interval=interval,
        machine=row["machine"],
        operator=row["operator"],
        history=history,
    )


def analysis_arrangements(value):
    """Restore compact analysis rows with their resource labels and occupied segments, and their intervals."""
    if (
        type(value) is not dict
        or set(value) != {"columns", "rows", "resource_values", "actual_occupancies"}
        or type(value["columns"]) is not list
        or type(value["rows"]) is not list
        or type(value["resource_values"]) is not list
        or type(value["actual_occupancies"]) is not dict
    ):
        corrupt()
    columns = value["columns"]
    if columns != list(ARRANGEMENT_COLUMNS):
        corrupt()
    result, intervals = [], {}
    resources = value["resource_values"]
    for item in resources:
        if (
            type(item) is not dict
            or set(item) != {"kind", "ref", "label"}
            or item["kind"] not in ("machine", "operator", "supplier")
            or type(item["label"]) is not str
        ):
            corrupt()
        reference(item["ref"], stored=True)
    rows_by_ref: Dict[str, Dict[str, Any]] = {}
    for values in value["rows"]:
        if type(values) is not list or len(values) != len(columns):
            corrupt()
        row = dict(zip(columns, values))
        for field in ("event_kind", "occupies_resources"):
            if row[field] is None:
                del row[field]
        for kind in ("machine", "operator", "supplier"):
            # A row assigning no resource of this kind saved none.
            index = row.pop(kind + "_resource_index")
            row[kind] = None if index is None else _resolve_resource(index, kind, resources)
        result.append(row)
        row_ref = row["row_ref"]
        rows_by_ref[row_ref] = row
        start_dt, end_dt = local_time(row["start"]), local_time(row["end"])
        intervals[row_ref] = (start_dt, end_dt)
        row["duration_seconds"] = (end_dt - start_dt).total_seconds()
    actual_occupancies: Dict[str, Tuple[OccupiedSegmentTuple, ...]] = {}
    for row_ref, raw_segments in value["actual_occupancies"].items():
        if row_ref not in rows_by_ref or type(raw_segments) is not list:
            corrupt()
        decoded = []
        for seg in raw_segments:
            if type(seg) is not list or len(seg) != 4:
                corrupt()
            raw_start, raw_end, m_idx, o_idx = seg
            if type(raw_start) is not str or type(raw_end) is not str:
                corrupt()
            try:
                seg_start, seg_end = local_time(raw_start), local_time(raw_end)
            except ValueError:
                corrupt()
            if seg_start >= seg_end:
                corrupt()
            # Every actual segment names the machine and operator its report ran on.
            machine = _resolve_resource(m_idx, "machine", resources)
            operator = _resolve_resource(o_idx, "operator", resources)
            decoded.append((seg_start, seg_end, machine, operator))
        actual_occupancies[row_ref] = tuple(decoded)
    for row in result:
        row_ref = row["row_ref"]
        segments = _row_segments(row, intervals[row_ref], actual_occupancies.get(row_ref))
        row["occupied_machine_refs"], row["occupied_operator_refs"] = occupied_resource_refs(segments)
        row["occupied_segments"] = occupied_segment_dtos(segments)
    return result, intervals


def expand_resource_tasks(
    tasks: Sequence[Dict[str, Any]],
    segments_by_row: Mapping[str, Sequence[ArrangementSegment]],
) -> Tuple[List[Dict[str, Any]], Dict[OccupancyKey, Tuple[datetime, datetime]], FrozenSet[OccupancyKey]]:
    """Expand arrangements into resource occupancy rows from pre-resolved ``ArrangementSegment`` tuples.

    ``segment_index`` preserves the load/event-ref occupancy key (0..N-1 for actual segments, None for planned
    segments). ``display_segment_index`` carries the chronological ``occupied_segments`` navigation index (0..N for
    segmented rows including planned tails with history; None for a single ordinary planned segment).
    """
    expanded: List[Dict[str, Any]] = []
    expanded_intervals: Dict[OccupancyKey, Tuple[datetime, datetime]] = {}
    actual_refs: Set[OccupancyKey] = set()
    for task in tasks:
        row_ref = task["row_ref"]
        segments = segments_by_row[row_ref]
        has_display_segments = not (len(segments) == 1 and segments[0].role == "planned")
        actual_idx = 0
        for seg in segments:
            if seg.role == "actual":
                seg_index: Optional[int] = actual_idx
                actual_refs.add((row_ref, actual_idx))
                actual_idx += 1
            else:
                seg_index = None
            expanded.append(
                {
                    **task,
                    "segment_index": seg_index,
                    "display_segment_index": seg.index if has_display_segments else None,
                    "start": seg.start.isoformat(),
                    "end": seg.end.isoformat(),
                    "machine": seg.machine,
                    "operator": seg.operator,
                }
            )
            expanded_intervals[row_ref, seg_index] = (seg.start, seg.end)
    return expanded, expanded_intervals, frozenset(actual_refs)


def read_model_json(row, column: str) -> Dict[str, Any]:
    """Decode a requested physical JSON column; an absent record or column value fails."""
    if row is None:
        corrupt()
    raw = row[column]
    if type(raw) is not str:
        corrupt()
    bounded_size(len(raw.encode("utf-8")), MAX_COLLECTION_BYTES)
    return read_stored_json(raw, dict)


def decode_model(row, fields) -> Dict[str, Any]:
    return {field: read_model_json(row, field + "_json") for field in fields}


def _head_candidates(head, admission, header):
    """Lifecycle and permanent manifest checks shared by both public shapes."""
    # 状态的值域及各状态下执行者与开始、结束时间是否齐全，由 WorkbenchRunJobs 的 CHECK 保证；
    # 这里只解析保存的时刻并核对先后。
    state = head["state"]
    validate_job_clocks(head)
    if type(admission) is not dict or type(admission.get("scope_summary")) is not dict:
        corrupt()
    if state in RUN_TERMINAL_STATES:
        if type(header) is not dict or header.get("state") != state or type(header.get("candidates")) is not list:
            corrupt()
        candidates = header["candidates"]
        if header.get("result_persisted") is not (state in RUN_RESULT_STATE_VALUES):
            corrupt()
    else:
        if header is not None:
            corrupt()
        candidates = []
    seen = set()
    for row in candidates:
        if type(row) is not dict:
            corrupt()
        reference(row.get("candidate_ref"), stored=True)
        count = row.get("task_count")
        if row["candidate_ref"] in seen or type(count) is not int or count < 0:
            corrupt()
        seen.add(row["candidate_ref"])
    return candidates


def public_run_head(head, admission, header):
    """The directory DTO from validated lifecycle and saved small claims."""
    candidates = _head_candidates(head, admission, header)
    state = head["state"]
    return {
        "run_ref": head["run_ref"],
        "state": state,
        "accepted_at": head["accepted_at"],
        "started_at": head["started_at"],
        "finished_at": head["finished_at"],
        "candidate_count": len(candidates),
        "task_count": sum(row["task_count"] for row in candidates),
        "task_count_basis": "persisted_rows_across_candidates",
        "counts_final": state in RUN_TERMINAL_STATES,
        "scope_summary": admission["scope_summary"],
        "error": failure_reason(head, header),
    }


def public_job_head(head, admission, header):
    """Keep the job status payload's exact shape from its saved small claims."""
    candidates = _head_candidates(head, admission, header)
    scope = {
        **admission["scope_summary"],
        **{field: admission[field] for field in ("batches", "operation_count", "objective_label")},
    }
    return {
        "run_ref": head["run_ref"],
        "job_ref": head["run_ref"],
        "state": head["state"],
        "candidates": [
            {field: candidate[field] for field in ("candidate_ref", "label", "task_count", "selected")}
            for candidate in candidates
        ],
        "result_persisted": bool(header and header["result_persisted"]),
        "scope_summary": scope,
        "accepted_at": head["accepted_at"],
        "started_at": head["started_at"],
        "finished_at": head["finished_at"],
        "receipt_ref": head["receipt_ref"],
        "error": failure_reason(head, header),
    }


def public_job_status(row):
    """Adapt one repository status row for jobs and worker return paths."""
    admission = read_model_json(row, "scope_json")
    header = read_model_json(row, "header_json") if row["header_json"] is not None else None
    return public_job_head(row, admission, header)
