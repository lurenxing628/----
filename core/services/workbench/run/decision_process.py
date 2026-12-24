"""Selectors over one run's saved shared optimization process."""

from core.models.workbench_run_candidate import reference, reject
from core.services.workbench.facts.unified_process import (
    PROCESS_CANDIDATE_FIELDS,
    prepare_unified_process,
    project_unified_process,
)
from core.shared.pagination import page_dict

from .decision_session import DecisionLoad, decision_snapshot_scope, decision_source, sealed_load
from .decision_source import AdmittedDecisionQuery


def normalize_process_filters(*, process_candidate_ref=None, objective=None, sort="seq", order="asc"):
    """The process view lists one direction's saved progress points, by decode sequence or by primary value."""
    if sort not in ("seq", "primary_value") or order not in ("asc", "desc"):
        reject("invalid_input", "过程排序条件无效，请重新选择。", 422)
    if process_candidate_ref is not None:
        reference(process_candidate_ref)
    return {
        "section": "process",
        "process_candidate_ref": process_candidate_ref,
        "objective": objective,
        "sort": sort,
        "order": order,
    }


def _shared_projection(source, process, anchor, objective, *, shared):
    candidates = [
        source.saved_candidate_catalog(row["candidate_ref"], fields=PROCESS_CANDIDATE_FIELDS) for row in source.rows
    ]
    candidate = next(row for row in candidates if row["candidate_ref"] == anchor)
    return project_unified_process(
        process, objective=objective, candidate=candidate, candidates=candidates, shared=shared
    )


def _ordered_points(points, filters):
    """One direction's saved points by the chosen key. They are saved in ascending decode sequence order (the solver's
    process contract), so the default ascending ``seq`` view is the saved list itself; a run scores every point of one
    direction alike, so their primary values are all known or all unknown, and all unknown keep the saved order. The
    sort is stable: the events one decode sequence number carries (such as the first valid result and the final record
    of one decode) keep their saved order in either direction."""
    key, descending = filters["sort"], filters["order"] == "desc"
    if key == "seq" and not descending:
        return points
    if key == "primary_value" and all(point["primary_value"] is None for point in points):
        return points
    return sorted(points, key=lambda point: point[key], reverse=descending)


def resolve_process_filters(source, filters):
    """只根据候选头和本次运行的 run_options 确定 anchor 与目标方向，不读取存档；快照绑定在读取与投影之前。"""
    explicit = filters["process_candidate_ref"]
    source._candidate_reference(explicit)
    anchor = explicit or source.selected_ref
    if anchor is None:
        reject("entity_not_found", "这次排产还没有保存候选计算记录。", 404)
    options = source.context["run_options"]
    objective = options["primary_objective"] if filters["objective"] is None else filters["objective"]
    if objective not in options["target_objectives"]:
        reject("invalid_input", "请选择本次排产的优化方向。", 422)
    return {**filters, "process_candidate_ref": anchor, "objective": objective}


def process_details(source, filters, *, page: int = 1, size: int = 20):
    """One page of the resolved view's records projected from the saved process."""
    offset = (page - 1) * size
    process = source.saved_process
    saved = _shared_projection(
        source, process, filters["process_candidate_ref"], filters["objective"], shared=prepare_unified_process(process)
    )
    rows = _ordered_points(saved["progress"]["points"], filters)
    return {
        "run_ref": source.run["run_ref"],
        "capture_ref": source.run["run_ref"],
        "scope": source.scope,
        "baseline": source.baseline,
        **saved,
        "items": rows[offset : offset + size],
        "page": page_dict(page, size, len(rows), has_more=offset + size < len(rows)),
        "filters": filters,
    }


def process_export_records(source, filters, *, include_all_objectives):
    """The same selector supplies all retained rows, independent of screen page.

    filters are the exported process view's resolved filters.
    """
    process = source.saved_process
    shared = prepare_unified_process(process)
    saved = _shared_projection(source, process, filters["process_candidate_ref"], filters["objective"], shared=shared)
    selected = {
        **saved,
        "progress": {**saved["progress"], "points": _ordered_points(saved["progress"]["points"], filters)},
    }
    scope_op_refs = {ref for scope in process["scopes"].values() for ref in scope["scheduled_operation_refs"]}
    return {
        "process": process,
        "shared": shared,
        "export_objectives": process["target_objectives"] if include_all_objectives else [filters["objective"]],
        "projected": selected,
        "operation_labels": source.operation_labels(scope_op_refs),
        "batch_labels": source.batch_labels,
    }


def load_process_details(
    conn,
    run_ref,
    *,
    bind_snapshot,
    filters,
    admitted_query: AdmittedDecisionQuery,
    page: int = 1,
    size: int = 20,
) -> DecisionLoad:
    source = decision_source(conn, run_ref, admitted_query=admitted_query)
    filters = resolve_process_filters(source, filters)
    snapshot = bind_snapshot(decision_snapshot_scope(source, filters=filters), source.state())
    _ = source.saved_process
    return sealed_load(source, snapshot, process_details, filters, page=page, size=size)
