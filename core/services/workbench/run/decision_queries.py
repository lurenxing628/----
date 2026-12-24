"""Filtering and stable SQL pagination over the decision's complete frozen impacts."""

from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Dict, List, Mapping, Optional, Set

from core.models.content import read_stored_json
from core.models.enums import PlanImpactTargetKind
from core.models.scheduler_public_errors import failure_reasons_by_op_id
from core.models.workbench_run_candidate import reference, reject
from core.models.workbench_run_effort import public_operation_effort, public_standard_effort
from core.services.workbench.facts.arrangement_segments import arrangement_resource_refs
from core.services.workbench.facts.candidate_tasks import unplanned_reason
from core.services.workbench.facts.decision_metrics import METRIC_VERSION
from core.services.workbench.facts.decision_read_models import us_bounds
from core.services.workbench.facts.plan_impacts import projected_machine_change_count
from core.services.workbench.facts.preparation_projection import (
    resolve_external_group_label,
    with_external_group_label,
)
from core.shared.pagination import page_dict
from core.shared.strict_parse import JS_SAFE_INT_MAX, parse_bounded_positive_int
from data.repositories.workbench_plan_identity_repo import WorkbenchPlanIdentityRepository

from .decision import operation_change_metrics_from_sql
from .decision_impact import (
    BATCH_CHANGES,
    BATCH_SORTS,
    COLOR_TIER_FILTERS,
    DELIVERY_FILTERS,
    OPERATION_CHANGES,
    OPERATION_SORTS,
    drill_target,
    impact_public_hours,
)
from .decision_session import DecisionLoad, decision_snapshot_scope, decision_source, sealed_load
from .decision_source import AdmittedDecisionQuery


def snapshot_detail_filters(filters: Mapping[str, Any]) -> Dict[str, Any]:
    """The filter fields bound into a detail snapshot token: reading anchor ``selected_batch_ref`` is excluded
    so paging and export under the same list filters share one token."""
    return {key: value for key, value in filters.items() if key != "selected_batch_ref"}


def normalize_filters(
    section,
    *,
    batch_ref=None,
    resource_ref=None,
    change_kind="all",
    sort=None,
    order=None,
    delivery_filter="all",
    color_tier=None,
    selected_batch_ref=None,
):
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
    if color_tier is None or color_tier == "all":
        normalized_color = None
    elif section == "batches" and color_tier in COLOR_TIER_FILTERS:
        normalized_color = color_tier
    else:
        reject("invalid_input", "请选择有效的影响档位筛选。", 422)
    for ref in (batch_ref, resource_ref, selected_batch_ref):
        if ref is not None:
            reference(ref)
    return {
        "section": section,
        "batch_ref": batch_ref,
        "resource_ref": resource_ref,
        "change_kind": change_kind,
        "sort": sort,
        "order": order,
        "delivery_filter": delivery_filter,
        "color_tier": normalized_color,
        "selected_batch_ref": selected_batch_ref,
    }


def parse_page(value, *, size=False):
    parsed = parse_bounded_positive_int(value, max_value=JS_SAFE_INT_MAX)
    if parsed is None or (size and parsed not in (20, 50)):
        reject(
            "invalid_input",
            "页码需要为正整数，每页请选择20或50条。" if size else "分页页码和每页数量需要填写正整数。",
            422,
        )
    return parsed


def saved_batch_options(source):
    return [{"ref": batch_ref, "label": batch_label} for batch_ref, batch_label in source.batch_labels.items()]


@dataclass(frozen=True)
class AdmittedDetailFilters:
    """Detail filters verified once against the run archive, carrying any resolved resource anchor."""

    section: str
    filters: Mapping[str, Any]
    resource: Optional[Dict[str, Any]]
    arranged_resources: Optional[Dict[str, Dict[str, Any]]] = None


def admit_detail_filters(source, section, filters, *, preload_full_official: bool = False) -> AdmittedDetailFilters:
    """Validate detail filters against the run archive once and hand out the resolved resource anchor."""
    for batch in (filters["batch_ref"], filters["selected_batch_ref"]):
        if batch is not None and batch not in source.batch_refs:
            reject("entity_not_found", "所选批次不在这次排产的归档范围。", 404)
    resource_ref = filters["resource_ref"]
    arranged_resources: Optional[Dict[str, Dict[str, Any]]] = None
    if resource_ref is None:
        if preload_full_official:
            source.preload_official()
        resource = None
    else:
        if section != "operations":
            reject("entity_not_found", "所选资源不在这次排产的归档安排。", 404)
        if preload_full_official:
            if not source.preload_official_for_resource(
                "selected_batches", "arranged_resources", resource_ref, ("machine", "operator")
            ):
                reject("entity_not_found", "所选资源不在这次排产的归档安排。", 404)
        resources = source.arranged_resources("selected_batches", ("machine", "operator"))
        if resource_ref not in resources:
            reject("entity_not_found", "所选资源不在这次排产的归档安排。", 404)
        resource = resources[resource_ref]
        arranged_resources = resources
    return AdmittedDetailFilters(
        section=section,
        filters=MappingProxyType(dict(filters)),
        resource=resource,
        arranged_resources=arranged_resources,
    )


def _saved_batch_summary(source):
    """The comparison summary's saved sides and operation changes, read inside the snapshot with what its common
    completed cohort projects from (``DecisionCompletion.materialize_common``); ``_batch_summary`` projects it after."""
    source.completion.materialize_common(source.selected_ref)
    summary = {
        "before": source.side_delivery_summary("reference"),
        "after": source.side_delivery_summary(source.selected_ref),
        "operation_changes": operation_change_metrics_from_sql(source, source.selected_ref),
    }
    return summary, saved_batch_options(source)


def _batch_summary(source, saved):
    """The comparison summary with its common completed cohort's delivery (``DecisionCompletion.common``)."""
    common_delivery = source.completion.common(source.selected_ref)["common_delivery"]
    return {
        "before": saved["before"],
        "after": saved["after"],
        "common_completed_batch_count": common_delivery["batch_count"],
        "common_delivery": common_delivery,
        "operation_changes": saved["operation_changes"],
    }


def _sides(source):
    """The compared sides' saved keys and whether the reference has an arrangement."""
    return source.side_key("reference"), source.selected_ref, source.arrangement_available("reference")


def _materialize_batch_row(source, impact, before_by_ref, after_by_ref, window_bounds, *, include_drill=True):
    batch_ref = impact["batch_ref"]
    details = impact["details"]
    previous, current = before_by_ref[batch_ref], after_by_ref[batch_ref]
    labels = {
        k: current[k]
        for k in (
            "batch_ref",
            "batch_id",
            "part_no",
            "part_label",
            "priority",
            "quantity",
            "due_date",
            "due_state",
            "due_issue",
        )
    }
    hours = impact_public_hours(impact)
    result = {
        **labels,
        "plan_code": impact["plan_code"],
        "before": previous,
        "after": current,
        "finish_delta_hours": hours["shift_hours"],
        "delay_delta_hours": hours["delay_delta_hours"],
        "delivery_comparable": details["comparable"],
        "change_kinds": details["change_kinds"],
        "attention_kinds": details["attention_kinds"],
        "operation_change_count": details["op_changed"],
        "operation_unknown_count": details["op_unknown"],
        "operation_changes_state": details["op_changes_state"],
        "color_tier": impact["color_tier"],
        "old_finish_at": impact["old_finish_at"],
        "new_finish_at": impact["new_finish_at"],
        "shift_hours": hours["shift_hours"],
        "slack_hours": hours["slack_hours"],
        "machine_change_count": projected_machine_change_count(impact),
        "is_pinned": bool(impact["is_pinned"]),
        "still_overdue": details["still_overdue"],
        "due_date_changed": details["due_date_changed"],
        "attribution_kind": impact["attribution_kind"],
        "reason_code": impact["reason_code"],
        "membership_state": details["membership_state"],
    }
    if include_drill:
        result["drill"] = {
            "selected": drill_target(
                source,
                batch_ref=batch_ref,
                window_bounds=window_bounds,
                task_bounds=us_bounds(details["target_task_bounds_us"]),
            ),
            "reference": drill_target(
                source,
                batch_ref=batch_ref,
                before=True,
                window_bounds=window_bounds,
                task_bounds=us_bounds(details["reference_task_bounds_us"]),
            ),
        }
    return result


_SIDE_REASONS = {
    "unavailable": {"code": "arrangement_source_unavailable", "message": "该来源没有产出可查看的任务安排。"},
    "closed_out": {"code": "closed_out_batch", "message": "整批已在排产起日前完工结案，采用后退出新正式计划。"},
}
# The comparison's ``*_chg`` columns in the order a row lists its changed fields.
_FIELD_CHANGES = (
    ("status", "status_chg"),
    ("start", "start_chg"),
    ("end", "end_chg"),
    ("machine", "m_chg"),
    ("operator", "o_chg"),
    ("supplier", "s_chg"),
    ("source", "src_chg"),
)
# Resource and source changes are compared between two arrangements only.
_PAIR_CHANGES = (
    ("machine_changed", "m_chg"),
    ("operator_changed", "o_chg"),
    ("supplier_changed", "s_chg"),
    ("source_changed", "src_chg"),
)


_NON_ORDINARY_UNPLANNED_STATUSES = ("arranged", "unavailable", "closed_out")


def _side_state(status, disposition=None, *, failure_reason=None):
    """``status`` is the comparison's side status (``WorkbenchRunRepository`` operation comparison)."""
    if status == "arranged":
        return {"status": status, "reason": None}
    if status in _SIDE_REASONS:
        return {"status": status, "reason": _SIDE_REASONS[status]}
    deferred = status == "deferred"
    reason = (
        unplanned_reason(disposition, failure_reason=failure_reason)
        if disposition is not None
        else {
            "code": "material_deferred" if deferred else "operation_unscheduled",
            "message": "排产时因缺料保留为待料未排。" if deferred else "这份归档没有给该工序安排时间。",
        }
    )
    return {"status": status, "reason": reason}


def _flag(value):
    return None if value is None else value == 1


def _materialize_operation_row(
    source,
    row,
    cat,
    window_bounds,
    *,
    before_failure: Optional[Dict[str, str]],
    after_failure: Optional[Dict[str, str]],
    group_labels: Mapping[Any, str],
    include_drill=True,
):
    b_arr = read_stored_json(row["b_arr_json"], dict) if row["b_arr_json"] is not None else None
    a_arr = read_stored_json(row["a_arr_json"], dict) if row["a_arr_json"] is not None else None
    before = b_arr["segment"] if b_arr is not None else None
    after = a_arr["segment"] if a_arr is not None else None
    before_prep = read_stored_json(row["b_prep_json"], dict)
    after_prep = read_stored_json(row["a_prep_json"], dict)
    disp = cat["disposition"]
    paired = row["b_arr"] == row["a_arr"] == 1
    delta = {
        "start_delta_hours": row["start_delta_hours"],
        "end_delta_hours": row["end_delta_hours"],
        **{key: _flag(row[column]) if paired else None for key, column in _PAIR_CHANGES},
        "status_changed": _flag(row["status_chg"]),
        "change_kinds": row["change_kinds_csv"].split(","),
        "changed_fields": [field for field, column in _FIELD_CHANGES if row[column] == 1],
    }
    constraints = {
        "protected_at_admission": disp["status"] == "protected",
        "selected_retention_reason": after["retention_reason"] if after else None,
        "reference_retention_reason": before["retention_reason"] if before else None,
        **cat["execution_constraints"],
        "reasons": disp["issues"],
    }
    result = {
        **{
            k: cat[k]
            for k in (
                "operation_ref",
                "batch_ref",
                "batch_label",
                "part_label",
                "sequence",
                "process_label",
                "piece_id",
                "quantity",
            )
        },
        "batch_id": cat["batch_label"],
        "before": before,
        "after": after,
        "before_state": _side_state(
            row["b_status"],
            disp if source.comparison_mode == "candidates" else None,
            failure_reason=before_failure,
        ),
        "after_state": _side_state(row["a_status"], disp, failure_reason=after_failure),
        **delta,
        "effort": public_standard_effort(cat["effort"]),
        "runtime_effort": {
            "before": with_external_group_label(
                public_operation_effort(before_prep),
                resolve_external_group_label(
                    group_labels,
                    batch_id=cat["batch_label"],
                    group_ref=before_prep["external_group_id"],
                    piece_id=cat["piece_id"],
                ),
            ),
            "after": with_external_group_label(
                public_operation_effort(after_prep),
                resolve_external_group_label(
                    group_labels,
                    batch_id=cat["batch_label"],
                    group_ref=after_prep["external_group_id"],
                    piece_id=cat["piece_id"],
                ),
            ),
        },
        "constraints": constraints,
        "data_gaps": cat["data_gaps"],
    }
    if include_drill:
        result["drill"] = {
            "selected": drill_target(
                source,
                batch_ref=cat["batch_ref"],
                operation_ref=cat["operation_ref"],
                window_bounds=window_bounds,
                task_bounds=us_bounds(a_arr["bounds_us"]) if a_arr is not None else None,
            ),
            "reference": drill_target(
                source,
                batch_ref=cat["batch_ref"],
                operation_ref=cat["operation_ref"],
                before=True,
                window_bounds=window_bounds,
                task_bounds=us_bounds(b_arr["bounds_us"]) if b_arr is not None else None,
            ),
        }
    return result


def _materialize_operation_rows(source, rows, window_bounds, *, include_drill: bool) -> List[Dict[str, Any]]:
    """解码比较行并一次归集需补查未排主因的唯一候选 ref 与工序 ref：自比读 1 次、全已排 0 次，分页与导出共用。"""
    candidates_mode = source.comparison_mode == "candidates" and source.reference_ref is not None
    decoded = []
    needed_op_refs: Set[str] = set()
    needed_candidate_refs: Set[str] = set()
    for row in rows:
        cat = read_stored_json(row["label_json"], dict)
        not_skipped = cat["disposition"]["status"] != "skipped"
        need_before = not_skipped and candidates_mode and row["b_status"] not in _NON_ORDINARY_UNPLANNED_STATUSES
        need_after = not_skipped and row["a_status"] not in _NON_ORDINARY_UNPLANNED_STATUSES
        if need_before or need_after:
            needed_op_refs.add(cat["operation_ref"])
            if need_before:
                needed_candidate_refs.add(source.reference_ref)
            if need_after:
                needed_candidate_refs.add(source.selected_ref)
        decoded.append((row, cat, need_before, need_after))
    if needed_op_refs:
        op_id_by_ref = WorkbenchPlanIdentityRepository(source.store.conn).operation_ids_by_refs(sorted(needed_op_refs))
        raw_by_cand = source.repo.candidate_failure_details_json(source.run["run_ref"], sorted(needed_candidate_refs))
        reasons_by_cand = {
            cand_ref: failure_reasons_by_op_id(read_stored_json(raw_details, list))
            for cand_ref, raw_details in raw_by_cand.items()
        }
    else:
        op_id_by_ref, reasons_by_cand = {}, {}
    group_labels = source.external_group_labels
    return [
        _materialize_operation_row(
            source,
            row,
            cat,
            window_bounds,
            before_failure=(
                reasons_by_cand[source.reference_ref].get(op_id_by_ref[cat["operation_ref"]])
                if need_before and cat["operation_ref"] in op_id_by_ref
                else None
            ),
            after_failure=(
                reasons_by_cand[source.selected_ref].get(op_id_by_ref[cat["operation_ref"]])
                if need_after and cat["operation_ref"] in op_id_by_ref
                else None
            ),
            group_labels=group_labels,
            include_drill=include_drill,
        )
        for row, cat, need_before, need_after in decoded
    ]


@dataclass(frozen=True)
class DetailPage:
    """One batch or operation comparison page read inside the snapshot: its saved summary sides (``_saved_batch_summary``)
    and filter options, the
    page's rows materialized from their comparison rows with the deliveries and failure reasons they join, and the
    business codes of the resources they name."""

    admitted: AdmittedDetailFilters
    page: int
    size: int
    summary: Dict[str, Any]
    options: Dict[str, Any]
    items: List[Dict[str, Any]]
    total: int
    selected_batch: Optional[Dict[str, Any]]
    impact_summary: Optional[Dict[str, Any]]
    resource_business_codes: Dict[str, str]


def read_detail_page(source, admitted: AdmittedDetailFilters, *, page: int = 1, size: int = 20) -> DetailPage:
    section, filters = admitted.section, admitted.filters
    resources = (
        admitted.arranged_resources
        if admitted.arranged_resources is not None
        else source.arranged_resources("selected_batches", ("machine", "operator"))
        if section == "operations"
        else {}
    )
    offset = (page - 1) * size
    run_ref, window_bounds = source.run["run_ref"], source.window_bounds
    summary, batches = _saved_batch_summary(source)
    options = {
        "batches": batches,
        "resources": sorted(resources.values(), key=lambda item: (item["kind"], item["label"], item["ref"])),
    }
    referenced_resources: Set[str] = set()
    if section == "batches":
        ref_kind, ref_ref = source.impact_reference()
        rows, total, impact_summary = source.impacts_repo.page_impacts(
            target_kind=PlanImpactTargetKind.RUN_CANDIDATE.value,
            target_ref=source.selected_ref,
            reference_kind=ref_kind,
            reference_ref=ref_ref,
            filters=filters,
            offset=offset,
            limit=size,
            exclude_reference_only=True,
        )
        page_refs = [row["batch_ref"] for row in rows]
        anchor_ref = filters["selected_batch_ref"]
        anchor_impact = None
        needed_refs = list(page_refs)
        if anchor_ref is not None and anchor_ref not in page_refs:
            anchor_impact = source.impacts_repo.get_impact(
                target_kind=PlanImpactTargetKind.RUN_CANDIDATE.value,
                target_ref=source.selected_ref,
                reference_kind=ref_kind,
                reference_ref=ref_ref,
                batch_ref=anchor_ref,
            )
            if anchor_impact is not None:
                needed_refs.append(anchor_ref)
        before_by_ref = source.side_deliveries("reference", needed_refs)
        after_by_ref = source.side_deliveries(source.selected_ref, needed_refs)
        items = [_materialize_batch_row(source, row, before_by_ref, after_by_ref, window_bounds) for row in rows]
        if anchor_ref is None:
            selected_batch = None
        else:
            selected_batch = next((item for item in items if item["batch_ref"] == anchor_ref), None)
            if selected_batch is None and anchor_impact is not None:
                selected_batch = _materialize_batch_row(
                    source, anchor_impact, before_by_ref, after_by_ref, window_bounds
                )
    else:
        ref_side, sel_side, ref_avail = _sides(source)
        rows, total = source.repo.page_side_operations(
            run_ref, ref_side, sel_side, ref_avail=ref_avail, filters=filters, offset=offset, limit=size
        )
        items = _materialize_operation_rows(source, rows, window_bounds, include_drill=True)
        for row in options["resources"]:
            referenced_resources.add(row["ref"])
        for item in items:
            for side in (item["before"], item["after"]):
                if side is not None:
                    referenced_resources.update(arrangement_resource_refs(side))
                    if side["supplier"] is not None:
                        referenced_resources.add(side["supplier"]["ref"])
        selected_batch, impact_summary = None, None
    return DetailPage(
        admitted,
        page,
        size,
        summary,
        options,
        items,
        total,
        selected_batch,
        impact_summary,
        source.resource_business_codes(referenced_resources),
    )


def decision_details(source, detail: DetailPage) -> Dict[str, Any]:
    page, size, total = detail.page, detail.size, detail.total
    result = {
        "run_ref": source.run["run_ref"],
        "scope": source.scope,
        "baseline": source.baseline,
        "candidate": {"candidate_ref": source.selected_ref, "label": source.selected["label"]},
        "filters": dict(detail.admitted.filters),
        "filter_options": detail.options,
        "items": detail.items,
        "page": page_dict(page, size, total, has_more=(page - 1) * size + size < total),
        "summary": {**_batch_summary(source, detail.summary), "scope": "full_admission"},
        "metric_version": METRIC_VERSION,
        "resource_business_codes": detail.resource_business_codes,
    }
    if detail.admitted.section == "batches":
        result["selected_batch"] = detail.selected_batch
        result["impact_summary"] = detail.impact_summary
    return result


def decision_export_items(source, admitted: AdmittedDetailFilters) -> List[Dict[str, Any]]:
    """Every ``admitted.section`` comparison row in ``admitted.filters``, in their order, for CSV/XLSX export: reads no
    count, page, summary, filter options or UI drill targets, and relies on ``admit_detail_filters``."""
    section, filters = admitted.section, admitted.filters
    run_ref, window_bounds = source.run["run_ref"], source.window_bounds
    if section == "batches":
        ref_kind, ref_ref = source.impact_reference()
        rows = source.impacts_repo.list_impacts(
            target_kind=PlanImpactTargetKind.RUN_CANDIDATE.value,
            target_ref=source.selected_ref,
            reference_kind=ref_kind,
            reference_ref=ref_ref,
            filters=filters,
            exclude_reference_only=True,
        )
        matched_refs = [row["batch_ref"] for row in rows]
        before_by_ref = source.side_deliveries("reference", matched_refs)
        after_by_ref = source.side_deliveries(source.selected_ref, matched_refs)
        return [
            _materialize_batch_row(source, row, before_by_ref, after_by_ref, window_bounds, include_drill=False)
            for row in rows
        ]
    ref_side, sel_side, ref_avail = _sides(source)
    rows = source.repo.side_operation_rows(run_ref, ref_side, sel_side, ref_avail=ref_avail, filters=filters)
    return _materialize_operation_rows(source, rows, window_bounds, include_drill=False)


def load_decision_details(
    conn,
    run_ref,
    section,
    *,
    bind_snapshot,
    filters,
    admitted_query: AdmittedDecisionQuery,
    page: int = 1,
    size: int = 20,
) -> DecisionLoad:
    source = decision_source(conn, run_ref, admitted_query=admitted_query)
    admitted = admit_detail_filters(source, section, filters)
    snapshot = bind_snapshot(
        decision_snapshot_scope(source, filters=snapshot_detail_filters(admitted.filters)), source.state()
    )
    return sealed_load(source, snapshot, decision_details, read_detail_page(source, admitted, page=page, size=size))
