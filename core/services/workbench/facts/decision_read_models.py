"""Read immutable decision projections without loading their source archives."""

from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple, overload

from core.models.content import read_stored_json
from core.models.enums import RUN_RESULT_STATE_VALUES, RUN_TERMINAL_STATES
from core.models.workbench_run_baseline import resource_identity_token
from core.models.workbench_run_candidate import MAX_COLLECTION_BYTES, local_time, reference
from core.shared.local_datetime import datetime_to_us, us_to_datetime
from core.shared.local_datetime import parse_local_datetime as parse_dt

from .candidate_tasks import operation_labels
from .candidate_values import bounded_size, corrupt
from .decision_metrics import RESOURCE_METRICS, metric_value
from .operation_effort_evidence import archived_standard_effort
from .resource_intervals import KINDS, OccupancyKey, occupancy_key
from .resource_projection import RESOURCE_METRIC_VERSION
from .run_history_projection import failure_reason, job_clocks

OPERATION_MEMBERS = frozenset(("operation_refs", "admission_operation_refs", "expected_operation_refs",
    "scheduled_operation_refs", "deferred_operation_refs", "unplanned_operation_refs", "covered_operation_refs"))
BATCH_MEMBERS = frozenset(("batch_refs", "covered_batch_refs", "complete_batch_refs", "incomplete_batch_refs",
    "ordinary_incomplete_batch_refs", "deferred_batch_refs", "unknown_batch_refs", "closed_out_batch_refs"))
_PREPARATION_ALLOCATION_MEMBERS = frozenset(("new_schedule", "retained", "execution", "completed", "external",
                                          "unplanned", "deferred", "unknown"))
ARRANGEMENT_COLUMNS = (
    "row_ref", "operation_ref", "batch_ref", "batch_label", "process_label", "process_type_ref", "process_type_label",
    "start", "end", "machine_resource_index", "operator_resource_index", "supplier_resource_index", "source", "locked",
    "event_kind", "occupies_resources", "data_gaps",
)
_RESOURCE_FLAGS = {
    "high_pressure_count": "high_pressure",
    "zero_capacity_task_count": "zero_capacity_task",
    "conflict_resource_count": "conflict",
}
_DISPLAY_SEGMENT_FIELDS = (
    "row_ref", "start", "end", "machine", "operator", "supplier",
    "source", "locked", "data_gaps", "occupied_segments",
)
_IDENTITY_KINDS = ("machine", "operator", "supplier")


def resource_metric_known(row: Dict[str, Any], field: str) -> bool:
    if field in _RESOURCE_FLAGS:
        return row[_RESOURCE_FLAGS[field]] is not None
    if field == "unknown_day_resource_count":
        return row["unknown_days"] is not None
    if field == "used_resource_count":
        return row["operation_count"] is not None
    if field == "utilization_ratio":
        return row["available_hours"] is not None and row["occupied_hours"] is not None
    if field == "balance_cv":
        return row["available_hours"] is not None and (row["available_hours"] == 0 or row["occupied_hours"] is not None)
    return row[field] is not None


def build_resource_metrics_from_summaries(summaries, window_rows_by_ref, resources, work_available: bool) -> Dict[str, Any]:
    result = {}
    for kind in ("machine", "operator"):
        summary = summaries[kind]
        total = summary["resource_count"]
        kind_resources = [row for row in resources if row["kind"] == kind]
        for field, _label, _unit, _precision, _improvement, _common in RESOURCE_METRICS:
            value = summary[field]
            missing_work = summary["unknown_workload_count"] > 0 or not work_available
            empty = (
                total == 0 and not missing_work
                or field == "balance_cv" and summary["balance_state"] == "not_applicable"
                or field == "utilization_ratio" and summary["available_hours"] == 0 and not missing_work
            )
            known_refs = [row["ref"] for row in kind_resources if resource_metric_known(window_rows_by_ref[row["ref"]], field)]
            unknown = total - len(known_refs)
            state = "not_applicable" if empty else "complete" if value is not None else "partial" if known_refs else "unavailable"
            if field == "balance_cv":
                state = summary["balance_state"]
            reason = (
                summary["balance_reason"] if field == "balance_cv" else
                {"code": "resource_evidence_incomplete", "message": "归档班表、任务时间或资源身份缺项，显示可核对的已知小计。"}
                if value is None and not empty else
                {"code": "zero_available_capacity", "message": "共同资源窗口内没有正容量，占用率不适用。"}
                if field == "utilization_ratio" and empty else None
            )
            if field == "zero_capacity_task_count" and value is None and any(
                window_rows_by_ref[row["ref"]]["zero_capacity_reason"] is not None for row in kind_resources
            ):
                reason = {"code": "actual_work_fragments_not_recorded", "message": "零容量时段的安排跨度未提供实际工作片段，工作证据未知。"}
            item = metric_value(value, total=total, unknown=unknown, subtotal=summary["known_" + field], state=state,
                                scope="fixed_resource_window", reason=reason, metric_version=RESOURCE_METRIC_VERSION, member_unit=kind)
            item.update(covered_resource_refs=known_refs, issues=summary["issues"],
                        unknown_workload_count=summary["unknown_workload_count"])
            if field == "utilization_ratio":
                item.update(numerator_hours=summary["numerator_hours"], denominator_hours=summary["denominator_hours"])
            result[kind + "_" + field] = item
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
    return [{"kind": kind, "ref": ref, "label": labels[kind, ref], "saved_id": saved_ids.get((kind, ref))}
            for kind, ref in sorted(labels)]


def build_changeover_metrics(projected) -> Dict[str, Any]:
    """Both changeover metrics of one side's projection (``project_changeover_events``), counted in its window's
    members (``covered_operation_refs``) and its unknown work; a side without saved arrangements is one unknown."""
    reason = (
        {"code": "changeover_sequence_incomplete", "message": "部分实际设备序列缺少工种身份、时间或存在重叠，切换统计保留已知小计。"}
        if projected["state"] != "complete" else None
    )
    covered = projected["covered_operation_refs"]
    unknown = projected["unknown_count"]
    values = {}
    for name, value, subtotal in (
        ("type_changeover_count", projected["count"], projected["known_count"]),
        ("changed_machine_count", projected["changed_machine_count"], projected["known_changed_machine_count"]),
    ):
        item = metric_value(value, total=max(len(covered), unknown), unknown=unknown, subtotal=subtotal,
                            state=projected["state"], scope="fixed_changeover_window", reason=reason,
                            metric_version=projected["metric_version"], member_unit="operation")
        item["covered_operation_refs"] = covered
        values[name] = item
    return values


def by_operation(tasks):
    """Each operation's one arranged task: candidate tasks hold ``UNIQUE(candidate_ref, operation_ref)`` and the
    official plan one Schedule row per operation (``idx_schedule_version_op_unique``)."""
    return {task["operation_ref"]: task for task in tasks}


def span_bounds(spans):
    """The half-open bounds covering ``spans``; a point at the latest end stays inside."""
    low, high = min(pair[0] for pair in spans), max(pair[1] for pair in spans)
    if any(pair[0] == pair[1] == high for pair in spans):
        high += timedelta(microseconds=1)
    return low, high


def task_bounds(tasks, intervals):
    return span_bounds([intervals[row["row_ref"]] for row in tasks])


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
    spans = [
        span
        for span in (intervals[occupancy_key(row)] for row in rows)
        if span[0] < high and span[1] > low
    ]
    return span_bounds(spans) if spans else None


def resource_drill_bounds(
    rows: Sequence[Dict[str, Any]],
    intervals: Mapping[OccupancyKey, Tuple[datetime, datetime]],
    *,
    window_bounds: Tuple[datetime, datetime],
) -> Dict[str, Tuple[datetime, datetime]]:
    result: Dict[str, Tuple[datetime, datetime]] = {}
    for ref, ref_rows in group_internal_resource_rows(rows).items():
        bounds = window_overlap_bounds(ref_rows, intervals, window_bounds)
        if bounds is not None:
            result[ref] = bounds
    return result


def _task_bounds_us(tasks, intervals):
    low, high = task_bounds(tasks, intervals)
    return [datetime_to_us(low), datetime_to_us(high)]


def build_operation_catalog_rows(facts, refs, disposition) -> List[Dict[str, Any]]:
    rows = []
    for ref in sorted(refs):
        labels, operation = operation_labels(facts, ref)
        saved_id = operation["machine_id"]
        saved_ref = facts.entity_ref("machine", saved_id) if saved_id is not None else None
        saved_machine = (
            {"ref": saved_ref, "label": facts.related("Machines", saved_id)["name"]}
            if saved_id is not None else None
        )
        execution = facts.execution[ref]
        disp = disposition[ref]
        label_dict = {
            "operation_ref": ref,
            "batch_ref": labels["batch_ref"],
            "batch_label": labels["batch_label"],
            "part_label": labels["part_label"],
            "sequence": labels["sequence"],
            "process_label": labels["process_label"],
            "piece_id": labels["piece_id"],
            "quantity": labels["quantity"],
            "data_gaps": labels["data_gaps"],
            "saved_machine": saved_machine,
            "effort": archived_standard_effort(operation, execution),
            "disposition": {"status": disp["status"], "issues": disp["issues"]},
            "execution_constraints": {
                key: execution[key]
                for key in ("execution_state", "known_completed_quantity", "remaining_quantity",
                            "data_quality", "first_actual_start", "confirmed_finish")
            },
        }
        rows.append({
            "operation_ref": ref,
            "batch_ref": labels["batch_ref"],
            "batch_label": labels["batch_label"],
            "sequence": labels["sequence"],
            "saved_machine_ref": saved_ref,
            "label": label_dict,
        })
    return rows


def build_side_batch_rows(side_key: str, batch_refs, scope_op_refs, delivery_items, tasks, intervals) -> List[Dict[str, Any]]:
    delivery_by_ref = {row["batch_ref"]: row for row in delivery_items}
    tasks_by_batch = defaultdict(list)
    for task in tasks:
        if task["operation_ref"] in scope_op_refs:
            tasks_by_batch[task["batch_ref"]].append(task)
    rows = []
    for ref in batch_refs:
        item = delivery_by_ref[ref]
        batch_tasks = tasks_by_batch[ref]
        finish_time = item["planned_finish"]
        finish_dt = parse_dt(finish_time) if finish_time is not None else None
        finish_us = datetime_to_us(finish_dt) if finish_dt is not None else None
        is_overdue = None if item["is_overdue"] is None else (1 if item["is_overdue"] else 0)
        rows.append({
            "side_key": side_key,
            "batch_ref": ref,
            "batch_label": item["batch_id"],
            "is_overdue": is_overdue,
            "delay_hours": item["delay_hours"],
            "finish_us": finish_us,
            "status": item["completion_state"],
            "deferred_count": item["deferred_operation_count"] or 0,
            "unplanned_count": item["ordinary_unscheduled_operation_count"] or 0,
            "detail": {
                "delivery": item,
                "task_bounds_us": _task_bounds_us(batch_tasks, intervals) if batch_tasks else None,
            },
        })
    return rows


def build_side_operation_rows(side_key: str, refs, arrangements, intervals, prep_rows,
                              deferred_refs, remaining_refs) -> List[Dict[str, Any]]:
    """``arrangements`` maps each operation to its one arranged task (``by_operation``). An arranged row keeps its
    comparison keys as columns (``resource_identity_token`` and the source) and every machine and operator it
    occupies, the row's own and its occupied segments'."""
    prep_by_ref = {row["operation_ref"]: row for row in prep_rows}
    rows = []
    for ref in sorted(refs):
        task = arrangements.get(ref)
        prep = prep_by_ref[ref]
        if task is not None:
            seg = {**{k: task[k] for k in _DISPLAY_SEGMENT_FIELDS},
                   **{k: task[k] for k in ("event_kind", "occupies_resources") if k in task}}
            span = intervals[seg["row_ref"]]
            start_us, end_us = datetime_to_us(span[0]), datetime_to_us(span[1])
            comparison = {**{kind + "_identity": resource_identity_token(seg, kind) for kind in _IDENTITY_KINDS},
                          "source": seg["source"]}
            res_refs = sorted({seg[kind]["ref"] for kind in ("machine", "operator") if seg[kind] is not None}
                              | {segment[kind]["ref"] for segment in seg["occupied_segments"] for kind in ("machine", "operator")})
            arrangement = {"segment": seg, "bounds_us": [start_us, end_us + (1 if start_us == end_us else 0)]}
        else:
            start_us = end_us = arrangement = None
            comparison = dict.fromkeys([kind + "_identity" for kind in _IDENTITY_KINDS] + ["source"])
            res_refs = []
        rows.append({
            "side_key": side_key,
            "operation_ref": ref,
            "arranged": 1 if task is not None else 0,
            "deferred": 1 if ref in deferred_refs else 0,
            "allocation_state": prep["allocation_state"],
            "is_remaining": 1 if ref in remaining_refs else 0,
            "start_us": start_us,
            "end_us": end_us,
            **comparison,
            "resource_refs": res_refs,
            "setup_hours": prep["setup_standard_hours"],
            "required_hours": prep["required_standard_hours"],
            "arrangement": arrangement,
            "preparation": {k: v for k, v in prep.items() if k not in ("operation_ref", "arranged")},
        })
    return rows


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
                if type(values) is not list or any(type(index) is not int or not 0 <= index < len(refs) for index in values):
                    corrupt()

    def refs(self, value, kind):
        if type(value) is list:
            return value
        if (type(value) is not dict or set(value) != {"membership_kind", "membership_index"} or
                value["membership_kind"] != kind or type(value["membership_index"]) is not int):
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


def _resolve_resource(index: Any, kind: str, resources: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if index is None:
        return None
    if type(index) is not int or not 0 <= index < len(resources) or resources[index]["kind"] != kind:
        corrupt()
    item = resources[index]
    return {"ref": item["ref"], "label": item["label"]}


def analysis_arrangements(value, *, known_intervals=None):
    """Restore the fixed compact analysis rows, their saved resource labels, each row's interval and actual occupancies.

    The rows are a projection of admitted tasks (candidate store rows or the admission's Schedule copy), so
    their saved instants convert directly, once per read. Each row gets its ``occupied_segments`` as the task it
    projects carries them (``candidate_tasks.occupied_resource_details``).
    """
    if (type(value) is not dict or set(value) != {"columns", "rows", "resource_values", "actual_occupancies"} or
            type(value["columns"]) is not list or type(value["rows"]) is not list or
            type(value["resource_values"]) is not list or type(value["actual_occupancies"]) is not dict):
        corrupt()
    columns = value["columns"]
    if columns != list(ARRANGEMENT_COLUMNS):
        corrupt()
    result, intervals = [], {}
    resources = value["resource_values"]
    for item in resources:
        if (type(item) is not dict or set(item) != {"kind", "ref", "label"} or
                item["kind"] not in ("machine", "operator", "supplier") or type(item["label"]) is not str):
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
            row[kind] = _resolve_resource(row.pop(kind + "_resource_index"), kind, resources)
        row["occupied_segments"] = []
        result.append(row)
        row_ref = row["row_ref"]
        rows_by_ref[row_ref] = row
        intervals[row_ref] = (
            known_intervals[row_ref]
            if known_intervals is not None and row_ref in known_intervals
            else (local_time(row["start"]), local_time(row["end"]))
        )
    actual_occupancies: Dict[
        str, Tuple[Tuple[datetime, datetime, Optional[Dict[str, Any]], Optional[Dict[str, Any]]], ...]
    ] = {}
    for row_ref, raw_segments in value["actual_occupancies"].items():
        if row_ref not in rows_by_ref or type(raw_segments) is not list:
            corrupt()
        decoded = []
        occupied = rows_by_ref[row_ref]["occupied_segments"]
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
            machine = _resolve_resource(m_idx, "machine", resources)
            operator = _resolve_resource(o_idx, "operator", resources)
            decoded.append((seg_start, seg_end, machine, operator))
            # A capacity placeholder (no actual resource) only counts capacity; the row's segments are real reports.
            if machine is not None or operator is not None:
                occupied.append({"start": raw_start, "end": raw_end, "machine": machine, "operator": operator})
        actual_occupancies[row_ref] = tuple(decoded)
    return result, intervals, actual_occupancies


def expand_resource_tasks(
    tasks: Sequence[Dict[str, Any]],
    intervals: Mapping[str, Tuple[datetime, datetime]],
    actual_occupancies: Mapping[
        str, Tuple[Tuple[datetime, datetime, Optional[Dict[str, Any]], Optional[Dict[str, Any]]], ...]
    ],
) -> Tuple[List[Dict[str, Any]], Dict[OccupancyKey, Tuple[datetime, datetime]], FrozenSet[OccupancyKey]]:
    """The arrangements' resource occupancy rows (``resource_intervals``), their intervals and the rows carrying
    actual occupancy.

    An actual execution-seed task with real positive-duration report segments yields one row per segment
    (0-based ``segment_index``); an unattributed capacity placeholder (no actual resource) and every planned
    reservation occupy as a whole (``segment_index`` None).
    """
    expanded: List[Dict[str, Any]] = []
    expanded_intervals: Dict[OccupancyKey, Tuple[datetime, datetime]] = {}
    actual_refs: Set[OccupancyKey] = set()
    for task in tasks:
        row_ref = task["row_ref"]
        if row_ref not in actual_occupancies:
            expanded.append({**task, "segment_index": None})
            expanded_intervals[row_ref, None] = intervals[row_ref]
            continue
        segs = actual_occupancies[row_ref]
        if not segs:
            continue
        if len(segs) == 1 and segs[0][2] is None and segs[0][3] is None:
            seg_start, seg_end, machine, operator = segs[0]
            expanded.append({
                **task,
                "segment_index": None,
                "start": seg_start.isoformat(),
                "end": seg_end.isoformat(),
                "machine": machine,
                "operator": operator,
            })
            expanded_intervals[row_ref, None] = (seg_start, seg_end)
            actual_refs.add((row_ref, None))
            continue
        for idx, (seg_start, seg_end, machine, operator) in enumerate(segs):
            expanded.append({
                **task,
                "segment_index": idx,
                "start": seg_start.isoformat(),
                "end": seg_end.isoformat(),
                "machine": machine,
                "operator": operator,
            })
            expanded_intervals[row_ref, idx] = (seg_start, seg_end)
            actual_refs.add((row_ref, idx))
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
    job_clocks(head)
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
    return {"run_ref": head["run_ref"], "state": state,
        "accepted_at": head["accepted_at"], "started_at": head["started_at"], "finished_at": head["finished_at"],
        "candidate_count": len(candidates), "task_count": sum(row["task_count"] for row in candidates),
        "task_count_basis": "persisted_rows_across_candidates", "counts_final": state in RUN_TERMINAL_STATES,
        "scope_summary": admission["scope_summary"],
        "error": failure_reason(head, header)}


def public_job_head(head, admission, header):
    """Keep the job status payload's exact shape from its saved small claims."""
    candidates = _head_candidates(head, admission, header)
    scope = {**admission["scope_summary"],
        **{field: admission[field] for field in ("batches", "operation_count", "objective_label")}}
    return {"run_ref": head["run_ref"], "job_ref": head["run_ref"], "state": head["state"],
        "candidates": [{field: candidate[field] for field in ("candidate_ref", "label", "task_count", "selected")}
                       for candidate in candidates],
        "result_persisted": bool(header and header["result_persisted"]), "scope_summary": scope,
        "accepted_at": head["accepted_at"], "started_at": head["started_at"], "finished_at": head["finished_at"],
        "receipt_ref": head["receipt_ref"], "error": failure_reason(head, header)}


def public_job_status(row):
    """Adapt one repository status row for jobs and worker return paths."""
    admission = read_model_json(row, "scope_json")
    header = read_model_json(row, "header_json") if row["header_json"] is not None else None
    return public_job_head(row, admission, header)
