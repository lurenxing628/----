"""Paged preparation requirements and actual type events under one archive."""

from core.algorithm_contracts.changeover_events import CHANGEOVER_METRIC_VERSION
from core.models.content import read_stored_json
from core.models.workbench_run_candidate import reference, reject
from core.services.workbench.facts.decision_metrics import METRIC_VERSION
from core.services.workbench.facts.decision_read_models import us_bounds
from core.services.workbench.facts.preparation_projection import preparation_delta
from core.shared.pagination import page_dict

from .decision_impact import drill_target
from .decision_queries import saved_batch_options
from .decision_session import decision_read, decision_snapshot_scope
from .decision_source import AdmittedDecisionQuery

PREPARATION_SORTS = ("sequence", "batch_id", "after_setup_hours", "after_required_hours", "setup_delta_hours")
CHANGEOVER_SORTS = ("next_start", "machine_label", "next_batch_id")
ALLOCATIONS = ("all", "new_schedule", "unplanned", "deferred", "retained", "execution", "completed", "external", "unknown")
_PREP_HOURS = ("setup_standard_hours", "processing_standard_hours", "required_standard_hours")
_PREP_ARR_FIELDS = ("row_ref", "start", "end", "machine", "operator", "source", "occupied_segments")


def normalize_preparation_filters(section, *, batch_ref=None, machine_ref=None, allocation_state="all", work_scope="all", event_side="all", sort=None, order="asc"):
    if section not in ("preparation", "changeovers"):
        reject("invalid_input", "请选择准备需求或工种切换明细。", 422)
    sorts = PREPARATION_SORTS if section == "preparation" else CHANGEOVER_SORTS
    sort = sort or sorts[0]
    if sort not in sorts or order not in ("asc", "desc") or allocation_state not in ALLOCATIONS or work_scope not in ("all", "remaining") or event_side not in ("all", "selected", "reference"):
        reject("invalid_input", "准备与切换筛选或排序条件无效，请重新选择。", 422)
    if section == "preparation" and event_side != "all" or section == "changeovers" and (batch_ref is not None or allocation_state != "all" or work_scope != "all"):
        reject("invalid_input", "筛选条件不适用于当前准备与切换页签。", 422)
    for value in (batch_ref, machine_ref):
        if value is not None:
            reference(value)
    result = {"section": section, "machine_ref": machine_ref, "sort": sort, "order": order}
    result.update({"batch_ref": batch_ref, "allocation_state": allocation_state, "work_scope": work_scope} if section == "preparation" else {"event_side": event_side})
    return result


def preparation_options(source, section):
    # Requirements filter on every machine a saved requirement may name; changeover sequences run on every machine
    # an arrangement holds machine time on, each occupied segment's included, never one holding only point events.
    if section == "preparation":
        machines = source.archive_machines
        batches = saved_batch_options(source)
    else:
        machines = source.occupied_machines
        batches = []
    return {"machines": sorted(machines.values(), key=lambda row: (row["label"], row["ref"])), "batches": batches}


def _prep_side(prep, arr_obj, saved_machine, *, formal: bool):
    task = arr_obj["segment"] if arr_obj is not None else None
    if task is not None:
        machine = task["machine"]
        basis = "saved_arrangement"
    else:
        machine = None if formal else saved_machine
        basis = "admission_requirement" if machine is not None else None
    return {
        **prep,
        "machine": machine,
        "machine_basis": basis,
        "arrangement": {field: task[field] for field in _PREP_ARR_FIELDS} if task is not None else None,
    }


def _materialize_prep_row(source, row, window_bounds, *, include_drill: bool):
    cat = read_stored_json(row["label_json"], dict)
    ref = cat["operation_ref"]
    b_arr = read_stored_json(row["b_arr_json"], dict) if row["b_arr_json"] is not None else None
    a_arr = read_stored_json(row["a_arr_json"], dict) if row["a_arr_json"] is not None else None
    previous = _prep_side(read_stored_json(row["b_prep_json"], dict), b_arr, cat["saved_machine"],
                          formal=source.comparison_mode == "admission_official")
    selected = _prep_side(read_stored_json(row["a_prep_json"], dict), a_arr, cat["saved_machine"], formal=False)
    deltas = {
        field: preparation_delta(
            {"value": selected[field], "total_count": 1, "covered_operation_refs": [ref]},
            {"value": previous[field], "total_count": 1, "covered_operation_refs": [ref]},
        )
        for field in _PREP_HOURS
    }
    result = {
        **{field: cat[field] for field in ("operation_ref", "batch_ref", "batch_label", "part_label", "sequence", "process_label", "piece_id")},
        "batch_id": cat["batch_label"], "before": previous, "after": selected, "deltas": deltas,
        "data_gaps": cat["data_gaps"],
    }
    if include_drill:
        sel_drill = drill_target(source, batch_ref=cat["batch_ref"], operation_ref=ref,
                                 window_bounds=window_bounds,
                                 task_bounds=us_bounds(a_arr["bounds_us"]) if a_arr is not None else None)
        ref_drill = drill_target(source, batch_ref=cat["batch_ref"], operation_ref=ref, before=True,
                                 window_bounds=window_bounds,
                                 task_bounds=us_bounds(b_arr["bounds_us"]) if b_arr is not None else None)
        for drill in (sel_drill, ref_drill):
            if drill is not None:
                drill.update(resource_view=source.resource_view, comparison_tab="preparation")
        result["drill"] = {"selected": sel_drill, "reference": ref_drill}
    return result


def _selected_machine(source, filters):
    """Reject a filter naming a batch outside the archive or a machine no saved arrangement or requirement names;
    returns that machine (None without a machine filter)."""
    if filters["section"] == "preparation" and filters["batch_ref"] is not None and filters["batch_ref"] not in source.batch_refs:
        reject("entity_not_found", "所选批次不在这次排产归档的受理范围。", 404)
    if filters["machine_ref"] is None:
        return None
    # A changeover filter may also name a catalog machine nothing ran on: it simply has no events.
    machine = source.archive_machines.get(filters["machine_ref"])
    if machine is None:
        reject("entity_not_found", "所选设备不在这次排产归档的安排与需求范围。", 404)
    return machine


def _prep_items(source, rows, *, include_drill: bool):
    return [_materialize_prep_row(source, row, source.window_bounds, include_drill=include_drill) for row in rows]


def preparation_details(source, filters, *, page: int = 1, size: int = 20):
    section = filters["section"]
    selected_machine = _selected_machine(source, filters)
    options = preparation_options(source, section)
    offset = (page - 1) * size
    if section == "preparation":
        projection = source.preparation
        rows, total = source.repo.page_preparation_operations(
            source.run["run_ref"], source.side_key("reference"), source.selected_ref,
            filters=filters, offset=offset, limit=size,
        )
        items = _prep_items(source, rows, include_drill=True)
    else:
        projection = source.changeovers
        items, total = projection.paged_impacts(filters, offset=offset, size=size)
    return {"run_ref": source.run["run_ref"], "scope": source.scope, "baseline": source.baseline,
            "candidate": {"candidate_ref": source.selected_ref, "label": source.selected["label"]},
            "filters": filters, "filter_options": options, "selected_machine": selected_machine, "items": items,
            "page": page_dict(page, size, total, has_more=offset + size < total),
            "summary": projection.public_summary(),
            "metric_version": METRIC_VERSION if section == "preparation" else CHANGEOVER_METRIC_VERSION}


def preparation_export_items(source, filters):
    """Every preparation requirement or type event in ``filters``, in their order, for CSV/XLSX export, and the
    machine the filter names (None without one): reads no count, page, summary, filter options or UI drill targets."""
    machine = _selected_machine(source, filters)
    if filters["section"] == "changeovers":
        return source.changeovers.impacts(filters), machine
    return _prep_items(source, source.repo.preparation_operation_rows(
        source.run["run_ref"], source.side_key("reference"), source.selected_ref, filters=filters), include_drill=False), machine


def read_preparation_details(
    conn,
    run_ref,
    *,
    bind_snapshot,
    filters,
    admitted_query: AdmittedDecisionQuery,
    page: int = 1,
    size: int = 20,
):
    with decision_read(conn, run_ref, admitted_query=admitted_query) as source:
        snapshot = bind_snapshot(decision_snapshot_scope(source, filters=filters), source.state())
        return preparation_details(source, filters, page=page, size=size), snapshot
