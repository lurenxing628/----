"""One display graph over captured process relations and the complete schedule.

The critical chain comes from one aps-solver ``project`` gantt projection: tasks, their in-graph process predecessors
and every resource segment go in as integer microseconds and compact indexes, the chain's task indexes and edges come
back and are mapped to task refs here."""

from core.infrastructure.kernel_session import default_kernel_session
from core.infrastructure.wire_codec import (
    BIT_GANTT_GRAPH,
    GANTT_EDGE_MACHINE,
    GANTT_EDGE_OPERATOR,
    GANTT_EDGE_PROCESS,
    PROJECT_MODE_GANTT_CRITICAL_CHAIN,
    GanttPredecessorInputRow,
    GanttSegmentInputRow,
    GanttTaskInputRow,
    ProjectRequest,
)
from core.models.workbench_piece_adoption import PieceAdoptionBlocked
from core.shared.local_datetime import datetime_to_us, us_to_datetime

from .arrangement_segments import arrangement_segments, frozen_history_segments
from .calendar_inputs import static_operator_row
from .history_documents import frozen_segment_to_dict
from .piece_scope import build_piece_operation_work

_EDGE_TYPES = {GANTT_EDGE_PROCESS: "process", GANTT_EDGE_MACHINE: "machine", GANTT_EDGE_OPERATOR: "operator"}


def frozen_process_relations(operations, batches, refs):
    works = build_piece_operation_work(
        operations.values(),
        {key: row["quantity"] for key, row in batches.items()},
    )
    return {refs[row.op_id]: [refs[key] for key in row.predecessor_op_ids] for row in works}


def unavailable_graph(scope, reason):
    return {
        "state": "unavailable",
        "reason": reason,
        "scope": scope,
        "nodes": [],
        "critical_task_refs": [],
        "critical_edges": [],
    }


def _critical_edge_dto(tasks, edge):
    dto = {
        "from_task_ref": tasks[edge.from_task_idx]["task_ref"],
        "to_task_ref": tasks[edge.to_task_idx]["task_ref"],
        "edge_type": _EDGE_TYPES[edge.edge_kind],
    }
    if edge.has_from_segment:
        dto["from_segment"] = edge.from_segment
    if edge.has_to_segment:
        dto["to_segment"] = edge.to_segment
    return dto


def _node_dto(task, predecessor_refs):
    return {
        **{
            key: task[key]
            for key in (
                "task_ref",
                "operation_ref",
                "batch_id",
                "piece_id",
                "sequence",
                "process_label",
                "start",
                "end",
            )
        },
        "predecessor_operation_refs": predecessor_refs,
    }


def _resource_slot(indexes, resource):
    """A segment's resource as ``(present, compact index)``: ``None`` and ``""`` occupy nothing; any other value is
    one resource by exact equality (``" M1 "`` is not ``"M1"``), indexed in first-seen order."""
    if resource is None or resource == "":
        return False, 0
    return True, indexes.setdefault(resource, len(indexes))


def _critical_chain(tasks, relations, task_intervals, operators_by_key):
    """The kernel's critical chain over non-empty ``tasks``: chain task refs and edge DTOs. Every resource segment of a
    task goes in, in order (segment numbers and the multi-segment flag count them all); equal-time ties break by the
    permanent ``(operation_ref, task_ref)`` rank so adoption renaming task refs keeps the chain."""
    by_operation = {task["operation_ref"]: idx for idx, task in enumerate(tasks)}
    sort_ranks = [0] * len(tasks)
    ranked = sorted(range(len(tasks)), key=lambda idx: (tasks[idx]["operation_ref"], tasks[idx]["task_ref"]))
    for rank, idx in enumerate(ranked):
        sort_ranks[idx] = rank
    machines, operators = {}, {}
    gantt_tasks, predecessors, segments = [], [], []
    for idx, task in enumerate(tasks):
        start, end = task_intervals[task["task_ref"]]
        pred_offset = len(predecessors)
        predecessors.extend(
            GanttPredecessorInputRow(by_operation[parent])
            for parent in relations[task["operation_ref"]]
            if parent in by_operation
        )
        raw_segments = task["resource_segments"]
        gantt_tasks.append(
            GanttTaskInputRow(
                datetime_to_us(start),
                datetime_to_us(end),
                sort_ranks[idx],
                pred_offset,
                len(predecessors) - pred_offset,
                len(segments),
                len(raw_segments),
            )
        )
        for seg_start, seg_end, machine, operator in raw_segments:
            has_machine, machine_idx = _resource_slot(machines, machine)
            has_operator, operator_idx = _resource_slot(operators, operator)
            segments.append(
                GanttSegmentInputRow(
                    datetime_to_us(seg_start),
                    datetime_to_us(seg_end),
                    has_machine,
                    machine_idx,
                    has_operator,
                    operator_idx,
                )
            )
    cal_operators = [static_operator_row(operators_by_key.get(key)) for key in operators]
    response = default_kernel_session().project(
        ProjectRequest(
            output_mask=BIT_GANTT_GRAPH,
            mode=PROJECT_MODE_GANTT_CRITICAL_CHAIN,
            need_hit_details=False,
            max_intersections=0,
            machine_count=len(machines),
            operator_count=len(operators),
            window_start_us=0,
            window_end_excl_us=0,
            cal_operators=cal_operators,
            downtimes=[],
            tasks=[],
            gantt_tasks=gantt_tasks,
            gantt_predecessors=predecessors,
            gantt_segments=segments,
        )
    )
    return (
        [tasks[row.task_idx]["task_ref"] for row in response.gantt_critical_tasks],
        [_critical_edge_dto(tasks, edge) for edge in response.gantt_critical_edges],
    )


def compute_critical_chain(tasks, relations, *, task_intervals, operators):
    """计算排程任务的关键链任务编号与关键边；空排程返回空列表且不发内核帧。"""
    if not tasks:
        return [], []
    return _critical_chain(tasks, relations, task_intervals, operators)


def build_gantt_graph(tasks, relations, *, scope, task_intervals, operators):
    """The available graph over ``tasks``; an empty schedule has no chain and sends no kernel frame.
    ``operators`` maps each segment operator key to its static operator record (status + max_concurrent_machines)."""
    critical_task_refs, critical_edges = compute_critical_chain(
        tasks, relations, task_intervals=task_intervals, operators=operators
    )
    return {
        "state": "available",
        "reason": None,
        "scope": scope,
        "nodes": [_node_dto(task, relations[task["operation_ref"]]) for task in tasks],
        "critical_task_refs": critical_task_refs,
        "critical_edges": critical_edges,
    }


def gantt_graph_summary(scope, node_count, *, nodes_complete):
    return {
        "state": "available",
        "reason": None,
        "scope": scope,
        "nodes": [],
        "node_count": node_count,
        "nodes_complete": nodes_complete,
        "critical_task_refs": [],
        "critical_edges": [],
    }


def project_official_gantt_graph(
    rows,
    *,
    relations,
    frozen_segments,
    critical_task_refs,
    critical_edges,
    include_reservations=False,
):
    """从正式版 ``Schedule`` 节点列、冻结分段、冻结工艺前驱与关键链投影公开甘特关系图（计划甘特与现场实际甘特共用）。"""
    nodes = []
    for row in rows:
        op_ref = row["operation_ref"]
        node = {
            "task_ref": row["task_ref"],
            "operation_ref": op_ref,
            "batch_id": row["batch_id"],
            "piece_id": row["piece_id"],
            "sequence": row["seq"],
            "process_label": row["op_type_name"],
            "start": us_to_datetime(row["start_us"]).isoformat(),
            "end": us_to_datetime(row["end_us"]).isoformat(),
            "predecessor_operation_refs": list(relations[op_ref]),
            "basis_kind": row["basis_kind"],
        }
        if row["entry_report_ref"] is not None:
            node["entry_report_ref"] = row["entry_report_ref"]
        if row["exit_report_ref"] is not None:
            node["exit_report_ref"] = row["exit_report_ref"]
        if row["pause_ref"] is not None:
            node["pause_ref"] = row["pause_ref"]
        if row["first_actual_start_us"] is not None:
            node["first_actual_start"] = us_to_datetime(row["first_actual_start_us"]).isoformat()
        segs = frozen_segments.get(op_ref)
        if segs:
            node["segments"] = [frozen_segment_to_dict(seg) for seg in segs]
        if include_reservations and row["basis_kind"] == "planned" and row["is_point_event"] == 0:
            node["reservation"] = {
                "start": row["start_time"],
                "end": row["end_time"],
                "machine_ref": row["machine_ref"],
                "operator_ref": row["operator_ref"],
                "retention_reason": row["retention_reason"],
            }
        nodes.append(node)
    return {
        "state": "available",
        "reason": None,
        "scope": "full_plan",
        "nodes": nodes,
        "critical_task_refs": list(critical_task_refs),
        "critical_edges": [dict(edge) for edge in critical_edges],
    }


def _graph_node(task, batch_id, piece_id, resource_segments):
    return {
        "task_ref": task["row_ref"],
        "operation_ref": task["operation_ref"],
        "batch_id": batch_id,
        "piece_id": piece_id,
        "sequence": task["sequence"],
        "process_label": task["process_label"],
        "start": task["start"],
        "end": task["end"],
        "resource_segments": resource_segments,
    }


def candidate_gantt_graph(tasks, facts, resource_keys, *, task_intervals):
    """A candidate's graph over its archived operations; a piece structure the frozen relations cannot order leaves
    the graph unavailable. Resource dependencies use captured assignments by business key even when their display
    directory is missing; actual work runs on its reported machines and operators."""
    scope = "full_candidate"
    task_operations = {task["row_ref"]: facts.operation(task["operation_ref"]) for task in tasks}
    batch_ids = {operation["batch_id"] for operation in task_operations.values()}
    operations = {key: row for key, row in facts.tables["BatchOperations"].items() if row["batch_id"] in batch_ids}
    batches = {key: facts.related("Batches", key) for key in batch_ids}
    try:
        relations = frozen_process_relations(operations, batches, facts.operation_refs)
    except PieceAdoptionBlocked:
        return unavailable_graph(scope, "此候选方案未保存完整的工艺前后关系，暂时无法显示关联线和关键链。")
    entity_keys = None
    nodes = []
    for task in tasks:
        row_ref = task["row_ref"]
        operation = task_operations[row_ref]
        start_dt, end_dt = task_intervals[row_ref]
        if task["source"] == "internal":
            history = facts.execution_history_segments(task["operation_ref"])
            machine_key, operator_key = resource_keys[row_ref]
            expanded = arrangement_segments(
                source=task["source"],
                retention_reason=task["retention_reason"],
                interval=(start_dt, end_dt),
                machine=machine_key,
                operator=operator_key,
                history=history,
            )
            if history:
                if entity_keys is None:
                    entity_keys = {(kind, ref): key for (kind, key), ref in facts.entity_refs.items()}
                keys = entity_keys
                resource_segments = tuple(
                    (
                        seg.start,
                        seg.end,
                        keys["machine", seg.machine["ref"]],
                        keys["operator", seg.operator["ref"]],
                    )
                    if seg.role == "actual"
                    else (seg.start, seg.end, seg.machine, seg.operator)
                    for seg in expanded
                )
            else:
                resource_segments = tuple((seg.start, seg.end, seg.machine, seg.operator) for seg in expanded)
        else:
            resource_segments = () if start_dt == end_dt else ((start_dt, end_dt, *resource_keys[row_ref]),)
        nodes.append(_graph_node(task, operation["batch_id"], operation["piece_id"], resource_segments))
    return build_gantt_graph(
        nodes, relations, scope=scope, task_intervals=task_intervals, operators=facts.tables["Operators"]
    )


def _resource_ref(resource):
    return None if resource is None else resource["ref"]


def official_gantt_graph(tasks, facts, *, task_intervals):
    """The admission's official plan as a graph over its arranged tasks (``read_decision_baseline``), all read from the
    baseline version's own archive: each task's batch and piece as published, its frozen history segments
    (``ScheduleFrozenSegments``) and the frozen process relations from ``ScheduleVersionRelations``
    (``GenerationFacts.baseline_archive.relations``), computing the critical chain (matching ``ScheduleCriticalChain``), so
    an operation deleted or replaced since still joins its chain. Internal tasks expand through
    ``arrangement_segments`` by permanent ref."""
    frozen_by_op = facts.baseline["frozen_segments"]
    nodes = []
    for task in tasks:
        start_dt, end_dt = task_intervals[task["row_ref"]]
        if task["source"] == "internal":
            expanded = arrangement_segments(
                source=task["source"],
                retention_reason=task["retention_reason"],
                interval=(start_dt, end_dt),
                machine=task["machine"],
                operator=task["operator"],
                history=frozen_history_segments(frozen_by_op.get(task["operation_ref"])),
            )
            resource_segments = tuple(
                (seg.start, seg.end, _resource_ref(seg.machine), _resource_ref(seg.operator)) for seg in expanded
            )
        else:
            resource_segments = (
                ()
                if start_dt == end_dt
                else ((start_dt, end_dt, _resource_ref(task["machine"]), _resource_ref(task["operator"])),)
            )
        nodes.append(_graph_node(task, task["batch_label"], task["piece_id"], resource_segments))
    operators_by_ref = {
        ref: facts.tables["Operators"][key]
        for (kind, key), ref in facts.entity_refs.items()
        if kind == "operator" and key in facts.tables["Operators"]
    }
    return build_gantt_graph(
        nodes,
        facts.baseline_archive.relations,
        scope="admission_official",
        task_intervals=task_intervals,
        operators=operators_by_ref,
    )
