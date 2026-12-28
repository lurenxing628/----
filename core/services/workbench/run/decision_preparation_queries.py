"""Paged preparation requirements and actual type events under one archive."""

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set, Tuple

from core.models.content import read_stored_json
from core.models.duration import HOUR_US
from core.models.workbench_changeover import CHANGEOVER_METRIC_VERSION
from core.models.workbench_run_candidate import reference, reject
from core.services.workbench.facts.arrangement_segments import arrangement_resource_refs
from core.services.workbench.facts.decision_metrics import METRIC_VERSION
from core.services.workbench.facts.decision_read_models import us_bounds
from core.services.workbench.facts.preparation_projection import preparation_delta, public_preparation_delta
from core.shared.pagination import page_dict

from .decision_impact import drill_target
from .decision_queries import public_decision_effort, saved_batch_options
from .decision_session import DecisionLoad, decision_source, sealed_load
from .decision_source import AdmittedDecisionQuery

PREPARATION_SORTS = ("sequence", "batch_id", "after_setup_hours", "after_required_hours", "setup_delta_hours")
CHANGEOVER_SORTS = ("next_start", "machine_label", "next_batch_id")
ALLOCATIONS = (
    "all",
    "new_schedule",
    "unplanned",
    "deferred",
    "retained",
    "execution",
    "completed",
    "external",
    "unknown",
)
#: 一侧工时账本行的三项标准工时：存储键 ``<名>_us``，公开键与差值键 ``<名>_hours``。
_PREP_HOURS = ("setup_standard", "processing_standard", "required_standard")
_PREP_ARR_FIELDS = ("row_ref", "start", "end", "machine", "operator", "source", "occupied_segments")


def normalize_preparation_filters(
    section,
    *,
    batch_ref=None,
    machine_ref=None,
    allocation_state="all",
    work_scope="all",
    event_side="all",
    sort=None,
    order="asc",
):
    if section not in ("preparation", "changeovers"):
        reject("invalid_input", "请选择准备需求或工种切换明细。", 422)
    sorts = PREPARATION_SORTS if section == "preparation" else CHANGEOVER_SORTS
    sort = sort or sorts[0]
    if (
        sort not in sorts
        or order not in ("asc", "desc")
        or allocation_state not in ALLOCATIONS
        or work_scope not in ("all", "remaining")
        or event_side not in ("all", "selected", "reference")
    ):
        reject("invalid_input", "准备与切换筛选或排序条件无效，请重新选择。", 422)
    if (
        section == "preparation"
        and event_side != "all"
        or section == "changeovers"
        and (batch_ref is not None or allocation_state != "all" or work_scope != "all")
    ):
        reject("invalid_input", "筛选条件不适用于当前准备与切换页签。", 422)
    for value in (batch_ref, machine_ref):
        if value is not None:
            reference(value)
    result = {"section": section, "machine_ref": machine_ref, "sort": sort, "order": order}
    result.update(
        {"batch_ref": batch_ref, "allocation_state": allocation_state, "work_scope": work_scope}
        if section == "preparation"
        else {"event_side": event_side}
    )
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


def _prep_side(source, cat, prep, arr_obj, *, formal: bool):
    task = arr_obj["segment"] if arr_obj is not None else None
    if task is not None:
        machine = task["machine"]
        basis = "saved_arrangement"
    else:
        machine = None if formal else cat["saved_machine"]
        basis = "admission_requirement" if machine is not None else None
    return {
        **public_decision_effort(source, cat, prep),
        "machine": machine,
        "machine_basis": basis,
        "arrangement": {field: task[field] for field in _PREP_ARR_FIELDS} if task is not None else None,
    }


def _materialize_prep_row(source, row, window_bounds, *, include_drill: bool):
    cat = read_stored_json(row["label_json"], dict)
    ref = cat["operation_ref"]
    b_arr = read_stored_json(row["b_arr_json"], dict) if row["b_arr_json"] is not None else None
    a_arr = read_stored_json(row["a_arr_json"], dict) if row["a_arr_json"] is not None else None
    before_prep, after_prep = read_stored_json(row["b_prep_json"], dict), read_stored_json(row["a_prep_json"], dict)
    previous = _prep_side(source, cat, before_prep, b_arr, formal=source.comparison_mode == "admission_official")
    selected = _prep_side(source, cat, after_prep, a_arr, formal=False)
    deltas = {
        name + "_hours": public_preparation_delta(
            preparation_delta(
                {"value": after_prep[name + "_us"], "total_count": 1, "covered_operation_refs": [ref]},
                {"value": before_prep[name + "_us"], "total_count": 1, "covered_operation_refs": [ref]},
            )
        )
        for name in _PREP_HOURS
    }
    result = {
        **{
            field: cat[field]
            for field in (
                "operation_ref",
                "batch_ref",
                "batch_label",
                "part_label",
                "sequence",
                "process_label",
            )
        },
        "batch_id": cat["batch_label"],
        "before": previous,
        "after": selected,
        "deltas": deltas,
        "data_gaps": cat["data_gaps"],
    }
    if include_drill:
        sel_drill = drill_target(
            source,
            batch_ref=cat["batch_ref"],
            operation_ref=ref,
            window_bounds=window_bounds,
            task_bounds=us_bounds(a_arr["bounds_us"]) if a_arr is not None else None,
        )
        ref_drill = drill_target(
            source,
            batch_ref=cat["batch_ref"],
            operation_ref=ref,
            before=True,
            window_bounds=window_bounds,
            task_bounds=us_bounds(b_arr["bounds_us"]) if b_arr is not None else None,
        )
        for drill in (sel_drill, ref_drill):
            if drill is not None:
                drill.update(resource_view=source.resource_view, comparison_tab="preparation")
        result["drill"] = {"selected": sel_drill, "reference": ref_drill}
    return result


def admit_preparation_filters(source, filters, *, preload_full_official: bool = False) -> Optional[Dict[str, Any]]:
    """Reject a filter naming a batch outside the archive or a machine no saved arrangement or requirement names;
    returns that machine (None without a machine filter). When ``preload_full_official`` is True and comparing
    against ``admission_official``, loads full ``official_json`` at most once (zero full decode on 404)."""
    if (
        filters["section"] == "preparation"
        and filters["batch_ref"] is not None
        and filters["batch_ref"] not in source.batch_refs
    ):
        reject("entity_not_found", "所选批次不在这次排产的归档范围。", 404)
    machine_ref = filters["machine_ref"]
    if machine_ref is None:
        if preload_full_official:
            source.preload_official()
        return None
    if preload_full_official:
        if not source.preload_official_for_resource(
            "full_candidate",
            "arranged_resources",
            machine_ref,
            ("machine",),
            include_catalog_machines=True,
        ):
            reject("entity_not_found", "所选设备不在这次排产归档的安排与需求范围。", 404)
    # A changeover filter may also name a catalog machine nothing ran on: it simply has no events.
    machine = source.archive_machines.get(machine_ref)
    if machine is None:
        reject("entity_not_found", "所选设备不在这次排产归档的安排与需求范围。", 404)
    return machine


def _prep_items(source, rows, *, include_drill: bool):
    return [_materialize_prep_row(source, row, source.window_bounds, include_drill=include_drill) for row in rows]


def _option_resource_refs(options, selected_machine) -> Set[str]:
    refs = {row["ref"] for row in options["machines"]}
    if selected_machine is not None:
        refs.add(selected_machine["ref"])
    return refs


def _requirement_resource_refs(items) -> Set[str]:
    refs: Set[str] = set()
    for item in items:
        for side in (item["before"], item["after"]):
            arrangement = side["arrangement"]
            if arrangement is not None:
                refs.update(arrangement_resource_refs(arrangement))
            elif side["machine"] is not None:
                refs.add(side["machine"]["ref"])
    return refs


@dataclass(frozen=True)
class PreparationPage:
    """One preparation or changeover page read inside the snapshot: its filter options, prefetched resource business
    codes and, for requirements, the page's rows materialized from their saved comparison rows; changeover events are
    sliced after the snapshot from both sides' saved sequences the read step took out."""

    selected_machine: Optional[Dict[str, Any]]
    page: int
    size: int
    options: Dict[str, Any]
    #: The requirement page's rows and their filtered total; None on the changeover tab.
    requirements: Optional[Tuple[List[Dict[str, Any]], int]]
    resource_business_codes: Dict[str, str]


def read_preparation_page(
    source,
    filters,
    *,
    selected_machine: Optional[Dict[str, Any]],
    page: int = 1,
    size: int = 20,
) -> PreparationPage:
    section = filters["section"]
    options = preparation_options(source, section)
    refs = _option_resource_refs(options, selected_machine)
    requirements = None
    if section == "preparation":
        rows, total = source.repo.page_preparation_operations(
            source.run["run_ref"],
            source.side_key("reference"),
            source.selected_ref,
            filters=filters,
            offset=(page - 1) * size,
            limit=size,
        )
        items = _prep_items(source, rows, include_drill=True)
        requirements = items, total
        refs |= _requirement_resource_refs(items)
        for key in ("reference", source.selected_ref):
            source.materialize_projection(key, "preparation")
    else:
        # Every changeover event and arrangement conflict runs on a machine of the options (``occupied_machines``).
        for key in ("reference", source.selected_ref):
            source.materialize_changeovers(key)
    resource_business_codes = source.resource_business_codes(refs)
    return PreparationPage(selected_machine, page, size, options, requirements, resource_business_codes)


def preparation_details(source, filters, prepared: PreparationPage):
    section, page, size = filters["section"], prepared.page, prepared.size
    options, selected_machine = prepared.options, prepared.selected_machine
    offset = (page - 1) * size
    if prepared.requirements is None:
        projection = source.changeovers
        items, total = projection.paged_impacts(filters, offset=offset, size=size)
    else:
        projection = source.preparation
        items, total = prepared.requirements
    summary = projection.public_summary()
    return {
        "run_ref": source.run["run_ref"],
        "scope": source.scope,
        "baseline": source.baseline,
        "candidate": {"candidate_ref": source.selected_ref, "label": source.selected["label"]},
        "filters": filters,
        "filter_options": options,
        "selected_machine": selected_machine,
        "items": items,
        "page": page_dict(page, size, total, has_more=offset + size < total),
        "summary": summary,
        "metric_version": METRIC_VERSION if section == "preparation" else CHANGEOVER_METRIC_VERSION,
        "resource_business_codes": prepared.resource_business_codes,
    }


def _hours_to_exact_us(hours: Optional[float]) -> Optional[int]:
    return None if hours is None else round(hours * HOUR_US)


def preparation_export_items_from_operations(source, op_items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Derive preparation export rows directly from already-decoded ``export_operations`` items when both sheets cover
    the exact same operation set in identical order, avoiding a second SQL query and 5x JSON decode per operation."""
    formal = source.comparison_mode == "admission_official"
    unarranged_refs = [
        row["operation_ref"] for row in op_items if row["after"] is None or (not formal and row["before"] is None)
    ]
    labels_by_ref = source.operation_labels(unarranged_refs) if unarranged_refs else {}
    result = []
    for row in op_items:
        ref = row["operation_ref"]
        before_seg, after_seg = row["before"], row["after"]
        before_effort, after_effort = row["runtime_effort"]["before"], row["runtime_effort"]["after"]
        saved_machine = labels_by_ref[ref]["saved_machine"] if ref in labels_by_ref else None
        if before_seg is not None:
            before_machine, before_basis = before_seg["machine"], "saved_arrangement"
            before_arr = {field: before_seg[field] for field in _PREP_ARR_FIELDS}
        else:
            before_machine = None if formal else saved_machine
            before_basis = "admission_requirement" if before_machine is not None else None
            before_arr = None
        if after_seg is not None:
            after_machine, after_basis = after_seg["machine"], "saved_arrangement"
            after_arr = {field: after_seg[field] for field in _PREP_ARR_FIELDS}
        else:
            after_machine = saved_machine
            after_basis = "admission_requirement" if after_machine is not None else None
            after_arr = None
        deltas = {
            name + "_hours": public_preparation_delta(
                preparation_delta(
                    {
                        "value": _hours_to_exact_us(after_effort[name + "_hours"]),
                        "total_count": 1,
                        "covered_operation_refs": [ref],
                    },
                    {
                        "value": _hours_to_exact_us(before_effort[name + "_hours"]),
                        "total_count": 1,
                        "covered_operation_refs": [ref],
                    },
                )
            )
            for name in _PREP_HOURS
        }
        result.append(
            {
                **{
                    field: row[field]
                    for field in (
                        "operation_ref",
                        "batch_ref",
                        "batch_label",
                        "part_label",
                        "sequence",
                        "process_label",
                    )
                },
                "batch_id": row["batch_label"],
                "before": {
                    **before_effort,
                    "machine": before_machine,
                    "machine_basis": before_basis,
                    "arrangement": before_arr,
                },
                "after": {
                    **after_effort,
                    "machine": after_machine,
                    "machine_basis": after_basis,
                    "arrangement": after_arr,
                },
                "deltas": deltas,
                "data_gaps": row["data_gaps"],
            }
        )
    return result


def preparation_export_items(source, filters):
    """Every preparation requirement or type event (plus overlap diagnostics) in already-admitted ``filters``, in
    their order, for CSV/XLSX export: reads no count, page, summary, filter options or UI drill targets."""
    if filters["section"] == "changeovers":
        return source.changeovers.export_items(filters)
    return _prep_items(
        source,
        source.repo.preparation_operation_rows(
            source.run["run_ref"], source.side_key("reference"), source.selected_ref, filters=filters
        ),
        include_drill=False,
    )


def load_preparation_details(
    conn,
    run_ref,
    *,
    filters,
    admitted_query: AdmittedDecisionQuery,
    page: int = 1,
    size: int = 20,
) -> DecisionLoad:
    source = decision_source(conn, run_ref, admitted_query=admitted_query)
    selected_machine = admit_preparation_filters(
        source, filters, preload_full_official=filters["section"] == "preparation"
    )
    prepared = read_preparation_page(source, filters, selected_machine=selected_machine, page=page, size=size)
    return sealed_load(source, source.scope, preparation_details, filters, prepared)
