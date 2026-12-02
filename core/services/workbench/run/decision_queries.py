"""Filtering and stable SQL pagination over the decision's complete frozen impacts."""

from core.models.content import read_stored_json
from core.models.workbench_run_candidate import reference, reject
from core.services.workbench.facts.candidate_tasks import unplanned_reason
from core.services.workbench.facts.decision_metrics import METRIC_VERSION
from core.services.workbench.facts.decision_read_models import us_bounds
from core.services.workbench.facts.delivery_projection import delivery_summary
from core.shared.pagination import page_dict
from core.shared.strict_parse import JS_SAFE_INT_MAX, parse_bounded_positive_int

from .decision import operation_change_metrics_from_sql
from .decision_impact import (
    BATCH_CHANGES,
    BATCH_SORTS,
    DELIVERY_FILTERS,
    OPERATION_CHANGES,
    OPERATION_SORTS,
    drill_target,
)
from .decision_session import decision_read, decision_snapshot_scope
from .decision_source import AdmittedDecisionQuery


def normalize_filters(section, *, batch_ref=None, resource_ref=None, change_kind="all", sort=None, order=None,
                      delivery_filter="all", selected_batch_ref=None):
    if section not in ("batches", "operations"):
        reject("invalid_input", "请选择批次交付或工序变化明细。", 422)
    changes = BATCH_CHANGES if section == "batches" else OPERATION_CHANGES
    sorts = BATCH_SORTS if section == "batches" else OPERATION_SORTS
    sort = sort or ("worsened" if section == "batches" else "sequence")
    order = order or ("asc" if sort == "current_priority" else "desc" if section == "batches" else "asc")
    if change_kind not in changes or sort not in sorts or order not in ("asc", "desc"):
        reject("invalid_input", "明细的变化类型或排序条件无效，请重新选择。", 422)
    if delivery_filter not in DELIVERY_FILTERS:
        reject("invalid_input", "请选择需要查看的交付问题。", 422)
    for ref in (batch_ref, resource_ref, selected_batch_ref):
        if ref is not None:
            reference(ref)
    return {"section": section, "batch_ref": batch_ref, "resource_ref": resource_ref, "change_kind": change_kind,
            "sort": sort, "order": order, "delivery_filter": delivery_filter, "selected_batch_ref": selected_batch_ref}


def parse_page(value, *, size=False):
    parsed = parse_bounded_positive_int(value, max_value=JS_SAFE_INT_MAX)
    if parsed is None or (size and parsed not in (20, 50)):
        reject("invalid_input", "页码需要为正整数，每页请选择20或50条。" if size else "分页页码和每页数量需要填写正整数。", 422)
    return parsed


def saved_batch_options(source):
    return [{"ref": batch_ref, "label": batch_label} for batch_ref, batch_label in source.batch_labels.items()]


def _checked_filters(source, section, filters, *, need_resources=True):
    """Reject a detail filter naming a batch outside the archive or a resource no saved arrangement occupies; returns
    the arranged resources the operation filter chooses from (none for the batch section or unvalidated exports)."""
    for batch in (filters["batch_ref"], filters["selected_batch_ref"]):
        if batch is not None and batch not in source.batch_refs:
            reject("entity_not_found", "所选批次不在这次排产的归档范围。", 404)
    if section == "operations" and (need_resources or filters["resource_ref"] is not None):
        resources = source.arranged_resources("selected_batches", ("machine", "operator"))
    else:
        resources = {}
    if filters["resource_ref"] is not None and filters["resource_ref"] not in resources:
        reject("entity_not_found", "所选资源不在这次排产的归档安排。", 404)
    return resources


def _saved_batch_summary(source):
    before = source.completion.delivery("reference")
    after = source.completion.delivery(source.selected_ref)
    common = source.completion.common(source.selected_ref)
    changes = operation_change_metrics_from_sql(source, source.selected_ref)
    summary = {
        "before": delivery_summary(before),
        "after": delivery_summary(after),
        "common_completed_batch_count": len(common["common_completed_batch_refs"]),
        "common_delivery": common["common_delivery"],
        "operation_changes": changes,
    }
    batches = [{"ref": row["batch_ref"], "label": row["batch_id"]} for row in after]
    return summary, batches


def _sides(source):
    """The compared sides' saved keys and whether the reference has an arrangement."""
    return source.side_key("reference"), source.selected_ref, source.arrangement_available("reference")


def _materialize_batch_row(source, row, window_bounds, sides, *, include_drill=True):
    ref_side, sel_side, ref_avail = sides
    b_det = source.batch_detail(ref_side, row["batch_ref"], row["b_detail_json"])
    a_det = source.batch_detail(sel_side, row["batch_ref"], row["a_detail_json"])
    previous, current = b_det["delivery"], a_det["delivery"]
    labels = {k: current[k] for k in ("batch_ref", "batch_id", "part_no", "part_label",
                                      "priority", "quantity", "due_date", "due_state", "due_issue")}
    attention = (["overdue"] if current["is_overdue"] is True else []) + (
        ["deferred"] if (current["deferred_operation_count"] or 0) > 0 else []) + (
        ["unplanned"] if (current["ordinary_unscheduled_operation_count"] or 0) > 0 else [])
    op_total, op_changed = row["op_total"], row["op_changed"]
    op_unknown = 0 if ref_avail else op_total
    closed_out_batch = (
        current["delivery_source"] == "closed_out_actual"
        or previous["delivery_source"] == "closed_out_actual"
    )
    if not ref_avail or (op_total == 0 and not closed_out_batch):
        op_state = "unavailable"
    else:
        op_state = "complete"
    result = {
        **labels, "before": previous, "after": current,
        "finish_delta_hours": row["finish_delta_hours"], "delay_delta_hours": row["delay_delta_hours"],
        "change_kinds": row["change_kinds_csv"].split(","), "attention_kinds": attention,
        "operation_change_count": op_changed, "operation_unknown_count": op_unknown,
        "operation_changes_state": op_state,
    }
    if include_drill:
        result["drill"] = {
            "selected": drill_target(source, batch_ref=row["batch_ref"], window_bounds=window_bounds,
                                     task_bounds=us_bounds(a_det["task_bounds_us"])),
            "reference": drill_target(source, batch_ref=row["batch_ref"], before=True,
                                      window_bounds=window_bounds,
                                      task_bounds=us_bounds(b_det["task_bounds_us"])),
        }
    return result


_SIDE_REASONS = {
    "unavailable": {"code": "arrangement_source_unavailable", "message": "该来源没有产出可查看的任务安排。"},
    "closed_out": {"code": "closed_out_batch", "message": "整批已在排产起日前完工结案，采用后退出新正式计划。"},
}
# The comparison's ``*_chg`` columns in the order a row lists its changed fields.
_FIELD_CHANGES = (("status", "status_chg"), ("start", "start_chg"), ("end", "end_chg"), ("machine", "m_chg"),
                  ("operator", "o_chg"), ("supplier", "s_chg"), ("source", "src_chg"))
# Resource and source changes are compared between two arrangements only.
_PAIR_CHANGES = (("machine_changed", "m_chg"), ("operator_changed", "o_chg"), ("supplier_changed", "s_chg"),
                 ("source_changed", "src_chg"))


def _side_state(status, disposition=None):
    """``status`` is the comparison's side status (``WorkbenchRunRepository`` operation comparison)."""
    if status == "arranged":
        return {"status": status, "reason": None}
    if status in _SIDE_REASONS:
        return {"status": status, "reason": _SIDE_REASONS[status]}
    deferred = status == "deferred"
    reason = unplanned_reason(disposition) if disposition is not None else {
        "code": "material_deferred" if deferred else "operation_unscheduled",
        "message": "排产时因缺料保留为待料未排。" if deferred else "这份归档没有给该工序安排时间。",
    }
    return {"status": status, "reason": reason}


def _flag(value):
    return None if value is None else value == 1


def _materialize_operation_row(source, row, window_bounds, *, include_drill=True):
    cat = read_stored_json(row["label_json"], dict)
    b_arr = read_stored_json(row["b_arr_json"], dict) if row["b_arr_json"] is not None else None
    a_arr = read_stored_json(row["a_arr_json"], dict) if row["a_arr_json"] is not None else None
    before = b_arr["segment"] if b_arr is not None else None
    after = a_arr["segment"] if a_arr is not None else None
    disp = cat["disposition"]
    paired = row["b_arr"] == row["a_arr"] == 1
    delta = {
        "start_delta_hours": row["start_delta_hours"], "end_delta_hours": row["end_delta_hours"],
        **{key: _flag(row[column]) if paired else None for key, column in _PAIR_CHANGES},
        "status_changed": _flag(row["status_chg"]), "change_kinds": row["change_kinds_csv"].split(","),
        "changed_fields": [field for field, column in _FIELD_CHANGES if row[column] == 1],
    }
    constraints = {
        "protected_at_admission": disp["status"] == "protected",
        "selected_locked": after["locked"] if after else None,
        "reference_locked": before["locked"] if before else None,
        "lock_basis": "saved_arrangement_marker",
        "protection_basis": "admission_execution_and_dispositions",
        **cat["execution_constraints"],
        "reasons": disp["issues"],
    }
    result = {
        **{k: cat[k] for k in ("operation_ref", "batch_ref", "batch_label", "part_label",
                               "sequence", "process_label", "piece_id", "quantity")},
        "batch_id": cat["batch_label"], "before": before, "after": after,
        "before_state": _side_state(row["b_status"], disp if source.comparison_mode == "candidates" else None),
        "after_state": _side_state(row["a_status"], disp), **delta,
        "effort": cat["effort"],
        "runtime_effort": {"before": read_stored_json(row["b_prep_json"], dict), "after": read_stored_json(row["a_prep_json"], dict)},
        "constraints": constraints, "data_gaps": cat["data_gaps"],
    }
    if include_drill:
        result["drill"] = {
            "selected": drill_target(source, batch_ref=cat["batch_ref"], operation_ref=cat["operation_ref"],
                                     window_bounds=window_bounds,
                                     task_bounds=us_bounds(a_arr["bounds_us"]) if a_arr is not None else None),
            "reference": drill_target(source, batch_ref=cat["batch_ref"], operation_ref=cat["operation_ref"],
                                      before=True, window_bounds=window_bounds,
                                      task_bounds=us_bounds(b_arr["bounds_us"]) if b_arr is not None else None),
        }
    return result


def _selected_batch(source, items, batch_ref, window_bounds, sides):
    """The batch the batch page keeps in view: its row on this page when there is one, else that batch's row read alone."""
    if batch_ref is None:
        return None
    for item in items:
        if item["batch_ref"] == batch_ref:
            return item
    ref_side, sel_side, ref_avail = sides
    row = source.repo.side_batch_comparison(source.run["run_ref"], ref_side, sel_side, ref_avail=ref_avail, batch_ref=batch_ref)
    return _materialize_batch_row(source, row, window_bounds, sides)


def decision_details(source, section, filters, *, page: int = 1, size: int = 20):
    resources = _checked_filters(source, section, filters)
    offset = (page - 1) * size
    run_ref, sides, window_bounds = source.run["run_ref"], _sides(source), source.window_bounds
    ref_side, sel_side, ref_avail = sides
    summary, batches = _saved_batch_summary(source)
    options = {"batches": batches,
               "resources": sorted(resources.values(), key=lambda item: (item["kind"], item["label"], item["ref"]))}
    if section == "batches":
        rows, total = source.repo.page_side_batches(run_ref, ref_side, sel_side, ref_avail=ref_avail, filters=filters,
                                                    offset=offset, limit=size)
        items = [_materialize_batch_row(source, row, window_bounds, sides) for row in rows]
    else:
        rows, total = source.repo.page_side_operations(run_ref, ref_side, sel_side, ref_avail=ref_avail, filters=filters,
                                                       offset=offset, limit=size)
        items = [_materialize_operation_row(source, row, window_bounds) for row in rows]
    result = {"run_ref": run_ref, "scope": source.scope, "baseline": source.baseline,
              "candidate": {"candidate_ref": source.selected_ref, "label": source.selected["label"]},
              "filters": filters, "filter_options": options, "items": items,
              "page": page_dict(page, size, total, has_more=offset + size < total),
              "summary": {**summary, "scope": "full_admission"}, "metric_version": METRIC_VERSION}
    if section == "batches":
        result["selected_batch"] = _selected_batch(source, items, filters["selected_batch_ref"], window_bounds, sides)
    return result


def decision_export_items(source, section, filters):
    """Every ``section`` comparison row in ``filters``, in their order, for CSV/XLSX export, and the arranged resource
    the operation filter names (None without one): reads no count, page, summary, filter options or UI drill targets."""
    resources = _checked_filters(source, section, filters, need_resources=False)
    resource = None if filters["resource_ref"] is None else resources[filters["resource_ref"]]
    run_ref, sides, window_bounds = source.run["run_ref"], _sides(source), source.window_bounds
    ref_side, sel_side, ref_avail = sides
    if section == "batches":
        rows = source.repo.side_batch_rows(run_ref, ref_side, sel_side, ref_avail=ref_avail, filters=filters)
        return [_materialize_batch_row(source, row, window_bounds, sides, include_drill=False) for row in rows], resource
    rows = source.repo.side_operation_rows(run_ref, ref_side, sel_side, ref_avail=ref_avail, filters=filters)
    return [_materialize_operation_row(source, row, window_bounds, include_drill=False) for row in rows], resource


def read_decision_details(
    conn,
    run_ref,
    section,
    *,
    bind_snapshot,
    filters,
    admitted_query: AdmittedDecisionQuery,
    page: int = 1,
    size: int = 20,
):
    with decision_read(conn, run_ref, admitted_query=admitted_query) as source:
        snapshot = bind_snapshot(decision_snapshot_scope(source, filters=filters), source.state())
        return decision_details(source, section, filters, page=page, size=size), snapshot
