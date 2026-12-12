"""One display graph over captured process relations and the complete schedule."""

from core.models.workbench_piece_adoption import PieceAdoptionBlocked
from core.services.scheduler.gantt.critical_chain import compute_critical_chain_from_dependencies

from .arrangement_segments import arrangement_segments, frozen_history_segments
from .piece_scope import build_piece_operation_work


def frozen_process_relations(operations, batches, refs):
    works = build_piece_operation_work(
        operations.values(),
        {key: row["quantity"] for key, row in batches.items()},
    )
    return {refs[row.op_id]: [refs[key] for key in row.predecessor_op_ids] for row in works}


def unavailable_graph(scope, reason):
    return {"state": "unavailable", "reason": reason, "scope": scope, "nodes": [],
            "critical_task_refs": [], "critical_edges": []}


def _critical_edge_dto(edge):
    dto = {"from_task_ref": edge["from"], "to_task_ref": edge["to"], "edge_type": edge["edge_type"]}
    if "from_segment" in edge:
        dto["from_segment"] = edge["from_segment"]
    if "to_segment" in edge:
        dto["to_segment"] = edge["to_segment"]
    return dto


def _node_dto(task, predecessor_refs):
    node = {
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
    for key in ("basis_kind", "entry_report_ref", "exit_report_ref", "pause_ref", "segments"):
        if key in task:
            node[key] = task[key]
    return node


def build_gantt_graph(tasks, relations, *, scope, task_intervals):
    by_operation = {task["operation_ref"]: task["task_ref"] for task in tasks}
    previous = {task["task_ref"]: [by_operation[parent] for parent in relations[task["operation_ref"]]
                                 if parent in by_operation] for task in tasks}
    critical = compute_critical_chain_from_dependencies(tasks, previous, task_intervals=task_intervals)
    return {"state": "available", "reason": None, "scope": scope,
            "nodes": [_node_dto(task, relations[task["operation_ref"]]) for task in tasks],
            "critical_task_refs": critical["ids"],
            "critical_edges": [_critical_edge_dto(edge) for edge in critical["edges"]]}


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


def project_scoped_gantt_graph(full_graph, scoped_batch_ids):
    """An official plan's stored graph (``build_gantt_graph`` output, always available) scoped to
    ``scoped_batch_ids`` plus the critical chain's batches; None keeps the full plan."""
    batches = None
    if scoped_batch_ids is not None:
        critical_refs = set(full_graph["critical_task_refs"])
        batches = set(scoped_batch_ids) | {
            node["batch_id"] for node in full_graph["nodes"] if node["task_ref"] in critical_refs
        }
    scoped = [node for node in full_graph["nodes"] if batches is None or node["batch_id"] in batches]
    return {
        "state": "available",
        "reason": None,
        "scope": full_graph["scope"],
        "nodes": scoped,
        "critical_task_refs": full_graph["critical_task_refs"],
        "critical_edges": full_graph["critical_edges"],
    }


def project_actual_gantt_graph(full_graph, scoped_batch_ids, *, reservations_by_task_ref):
    """Official plan graph for the actual Gantt: scoped identically to ``project_scoped_gantt_graph``,
    with each node carrying this version's own positive-duration reservation (start/end, permanent
    machine/operator refs and retention reason) when present; seeds, zero-duration points and merged
    external derived nodes receive no fabricated reservation."""
    scoped = project_scoped_gantt_graph(full_graph, scoped_batch_ids)
    if not reservations_by_task_ref:
        return scoped
    nodes = [
        {**node, "reservation": reservations_by_task_ref[node["task_ref"]]}
        if node["task_ref"] in reservations_by_task_ref
        else node
        for node in scoped["nodes"]
    ]
    return {**scoped, "nodes": nodes}


def _graph_node(task, batch_id, piece_id, resource_segments):
    return {"task_ref": task["row_ref"], "operation_ref": task["operation_ref"],
            "batch_id": batch_id, "piece_id": piece_id,
            "sequence": task["sequence"], "process_label": task["process_label"],
            "start": task["start"], "end": task["end"],
            "resource_segments": resource_segments}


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
    return build_gantt_graph(nodes, relations, scope=scope, task_intervals=task_intervals)


def _resource_ref(resource):
    return None if resource is None else resource["ref"]


def official_gantt_graph(tasks, facts, *, task_intervals):
    """The admission's official plan as a graph over its arranged tasks (``read_decision_baseline``), all read from the
    baseline version's own archive: each task's batch and piece as published and the process relations that version
    froze in its gantt graph (``GenerationFacts.baseline_relations``), so an operation deleted or replaced since still
    joins its chain. Internal tasks expand through ``arrangement_segments`` by permanent ref."""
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
                (seg.start, seg.end, _resource_ref(seg.machine), _resource_ref(seg.operator))
                for seg in expanded
            )
        else:
            resource_segments = (
                ()
                if start_dt == end_dt
                else ((start_dt, end_dt, _resource_ref(task["machine"]), _resource_ref(task["operator"])),)
            )
        nodes.append(_graph_node(task, task["batch_label"], task["piece_id"], resource_segments))
    return build_gantt_graph(nodes, facts.baseline_relations, scope="admission_official", task_intervals=task_intervals)
