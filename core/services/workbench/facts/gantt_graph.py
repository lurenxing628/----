"""One display graph over captured process relations and the complete schedule."""

from core.models.workbench_piece_adoption import PieceAdoptionBlocked
from core.services.scheduler.gantt.critical_chain import compute_critical_chain_from_dependencies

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
    for key in ("basis_kind", "entry_report_ref", "exit_report_ref", "segments"):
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


def candidate_gantt_graph(tasks, facts, resource_keys, *, scope, unavailable_reason, task_intervals):
    """A candidate's graph over its archived operations; missing permanent operation refs or a piece structure
    the frozen relations cannot order leaves the graph unavailable."""
    task_operations = {task["row_ref"]: facts.operation(task["operation_ref"]) for task in tasks}
    batch_ids = {operation["batch_id"] for operation in task_operations.values()}
    operations = {key: row for key, row in facts.tables["BatchOperations"].items() if row["batch_id"] in batch_ids}
    batches = {key: facts.related("Batches", key) for key in batch_ids}
    try:
        relations = frozen_process_relations(operations, batches, facts.operation_refs)
    except PieceAdoptionBlocked:
        return unavailable_graph(scope, unavailable_reason)
    use_entity_keys = scope != "admission_official"
    entity_keys = None
    nodes = []
    for task in tasks:
        row_ref = task["row_ref"]
        operation_ref = task["operation_ref"]
        operation = task_operations[row_ref]
        start_dt, end_dt = task_intervals[row_ref]
        if start_dt == end_dt:
            resource_segments = ()
        else:
            use_execution = task["source"] == "internal" and (
                use_entity_keys or task["basis_kind"] == "execution_seed"
            )
            segs = facts.execution_occupied_tuples(operation_ref) if use_execution else None
            if segs is not None:
                if use_entity_keys:
                    if entity_keys is None:
                        entity_keys = {(kind, ref): key for (kind, key), ref in facts.entity_refs.items()}
                    resource_segments = tuple(
                        (
                            seg_start,
                            seg_end,
                            entity_keys["machine", machine["ref"]],
                            entity_keys["operator", operator["ref"]],
                        )
                        for seg_start, seg_end, machine, operator in segs
                    )
                else:
                    resource_segments = tuple(
                        (
                            seg_start,
                            seg_end,
                            machine["ref"],
                            operator["ref"],
                        )
                        for seg_start, seg_end, machine, operator in segs
                    )
            else:
                machine_ref, operator_ref = resource_keys[row_ref]
                resource_segments = ((start_dt, end_dt, machine_ref, operator_ref),)
        # Resource dependencies use captured assignments even when their display directory is missing.
        nodes.append({"task_ref": row_ref, "operation_ref": operation_ref,
                      "batch_id": operation["batch_id"], "piece_id": operation["piece_id"],
                      "sequence": task["sequence"], "process_label": task["process_label"],
                      "start": task["start"], "end": task["end"],
                      "resource_segments": resource_segments})
    return build_gantt_graph(nodes, relations, scope=scope, task_intervals=task_intervals)
