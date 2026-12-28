"""Write-side builders for decision pagination tables and default resource cohorts."""

from collections import defaultdict
from datetime import datetime
from typing import Any, Dict, List, Mapping, Optional

from core.models.enums import RUN_RESOURCE_VIEW_VALUES
from core.models.workbench_run_baseline import resource_identity_token
from core.shared.local_datetime import datetime_to_us

from .archived_calendar import ArchivedCalendar
from .candidate_delivery import last_operations
from .candidate_tasks import operation_labels
from .decision_read_models import (
    ALL_RESOURCE_METRIC_KEYS,
    build_resource_metrics_from_summaries,
    resource_catalog,
    task_bounds,
)
from .resource_calendar import ResourceCalendar
from .resource_intervals import occupying_tasks
from .resource_projection import OccupancyBudget, ResourceTaskIndex
from .resource_streaming import measure_streamed
from .resource_summary import resource_summary

_DISPLAY_SEGMENT_FIELDS = (
    "row_ref",
    "start",
    "end",
    "machine",
    "operator",
    "supplier",
    "source",
    "retention_reason",
    "data_gaps",
    "occupied_segments",
)
_IDENTITY_KINDS = ("machine", "operator", "supplier")


def _task_bounds_us(tasks, intervals):
    low, high = task_bounds(tasks, intervals)
    return [datetime_to_us(low), datetime_to_us(high)]


def build_operation_catalog_rows(facts, refs, disposition, *, standard_efforts) -> List[Dict[str, Any]]:
    """Each admitted operation's catalog row, labelled with its archived work standard (``standard_efforts``:
    ``admission_standard_efforts`` of ``refs``)."""
    rows = []
    for ref in sorted(refs):
        labels, operation = operation_labels(facts, ref)
        saved_id = operation["machine_id"]
        saved_ref = facts.entity_ref("machine", saved_id) if saved_id is not None else None
        saved_machine = (
            {"ref": saved_ref, "label": facts.related("Machines", saved_id)["name"]} if saved_id is not None else None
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
            "quantity": labels["quantity"],
            "data_gaps": labels["data_gaps"],
            "saved_machine": saved_machine,
            "effort": standard_efforts[ref],
            "disposition": {"status": disp["status"], "issues": disp["issues"]},
            "execution_constraints": {
                key: execution[key]
                for key in (
                    "execution_state",
                    "known_completed_quantity",
                    "remaining_quantity",
                    "data_quality",
                    "first_actual_start",
                    "confirmed_finish",
                )
            },
        }
        rows.append(
            {
                "operation_ref": ref,
                "batch_ref": labels["batch_ref"],
                "batch_label": labels["batch_label"],
                "sequence": labels["sequence"],
                "saved_machine_ref": saved_ref,
                "label": label_dict,
            }
        )
    return rows


def build_side_batch_rows(side_key: str, batch_refs, delivery_items, selected_tasks, intervals) -> List[Dict[str, Any]]:
    """Each admitted batch's saved detail on one side (``side_key``, ``batch_ref``, ``batch_label``, ``detail``): its
    delivery row and the bounds of its tasks among ``selected_tasks`` (the side's task views of the admitted
    operations, in the order the side saved them). A candidate's row also saves, beside the delivery, the tied last
    operations among them (``last_operations``) its comparison and analysis read; the official side's are read by
    nobody. A candidate's admitted operations hold every operation of an admitted batch, so its group is the batch's
    whole arrangement in task ordinal order."""
    delivery_by_ref = {row["batch_ref"]: row for row in delivery_items}
    tasks_by_batch = defaultdict(list)
    for task in selected_tasks:
        tasks_by_batch[task["batch_ref"]].append(task)
    rows = []
    for ref in batch_refs:
        item = delivery_by_ref[ref]
        batch_tasks = tasks_by_batch[ref]
        detail = {"delivery": item, "task_bounds_us": _task_bounds_us(batch_tasks, intervals) if batch_tasks else None}
        if side_key != "official":
            detail["last_operations"] = last_operations(item, batch_tasks)
        rows.append(
            {
                "side_key": side_key,
                "batch_ref": ref,
                "batch_label": item["batch_id"],
                "detail": detail,
            }
        )
    return rows


def build_side_operation_rows(
    side_key: str, refs, arrangements, intervals, prep_rows, deferred_refs, remaining_refs
) -> List[Dict[str, Any]]:
    """``arrangements`` maps each operation to its one arranged task (``by_operation``). An arranged row keeps its
    comparison keys as columns (``resource_identity_token`` and the source) and every machine and operator it
    occupies, the row's own and its occupied segments'."""
    prep_by_ref = {row["operation_ref"]: row for row in prep_rows}
    rows = []
    for ref in sorted(refs):
        task = arrangements.get(ref)
        prep = prep_by_ref[ref]
        if task is not None:
            seg = {
                **{k: task[k] for k in _DISPLAY_SEGMENT_FIELDS},
                **{k: task[k] for k in ("event_kind", "occupies_resources") if k in task},
            }
            span = intervals[seg["row_ref"]]
            start_us, end_us = datetime_to_us(span[0]), datetime_to_us(span[1])
            seg["duration_seconds"] = (end_us - start_us) / 1_000_000.0
            comparison = {
                **{kind + "_identity": resource_identity_token(seg, kind) for kind in _IDENTITY_KINDS},
                "source": seg["source"],
            }
            res_refs = sorted(
                {seg[kind]["ref"] for kind in ("machine", "operator") if seg[kind] is not None}
                | {
                    segment[kind]["ref"]
                    for segment in seg["occupied_segments"]
                    for kind in ("machine", "operator")
                    if segment[kind] is not None
                }
            )
            arrangement = {"segment": seg, "bounds_us": _task_bounds_us((seg,), intervals)}
        else:
            start_us = end_us = arrangement = None
            comparison = dict.fromkeys([kind + "_identity" for kind in _IDENTITY_KINDS] + ["source"])
            res_refs = []
        rows.append(
            {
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
                "setup_us": prep["setup_standard_us"],
                "required_us": prep["required_standard_us"],
                "arrangement": arrangement,
                "preparation": {k: v for k, v in prep.items() if k not in ("operation_ref", "arranged")},
            }
        )
    return rows


def _view_signature(tasks, start: datetime, end: datetime, intervals):
    """Ordered occupying-task identity sequence inside ``[start, end)`` for same-side view index reuse."""
    return tuple(
        (
            task["row_ref"],
            task["segment_index"],
            task["operation_ref"],
            None if task["machine"] is None else task["machine"]["ref"],
            None if task["operator"] is None else task["operator"]["ref"],
        )
        for task, _interval in occupying_tasks(tasks, start, end, task_intervals=intervals)
    )


def _side_indexes(
    archived_cal,
    tasks_by_view,
    intervals,
    actual_refs,
    available: bool,
    start: datetime,
    end: datetime,
    budget: OccupancyBudget,
) -> Dict[str, ResourceTaskIndex]:
    """Deduplicated ``ResourceTaskIndex`` per view on one side: views with identical in-window occupying rows share one
    index and one measured window fold."""
    by_sig: Dict[Any, ResourceTaskIndex] = {}
    view_index: Dict[str, ResourceTaskIndex] = {}
    for view in RUN_RESOURCE_VIEW_VALUES:
        tasks = tasks_by_view[view]
        sig = _view_signature(tasks, start, end, intervals)
        idx = by_sig.get(sig)
        if idx is None:
            idx = ResourceTaskIndex(
                tasks,
                start,
                end,
                calendar=archived_cal,
                cross_window=True,
                work_available=available,
                task_intervals=intervals,
                actual_occupancy_refs=actual_refs,
                budget=budget,
            )
            by_sig[sig] = idx
        view_index[view] = idx
    return view_index


def _assemble_side_cohorts(
    view_index: Dict[str, ResourceTaskIndex], available: bool, modes, off_res, cand_res, rows_by_pair
):
    """One side's default-window cohorts (``{mode}:{view}``) assembled from the shared cohort window rows."""
    cohorts = {}
    for view in RUN_RESOURCE_VIEW_VALUES:
        idx = view_index[view]
        idx_id = id(idx)
        w_rows = {res["ref"]: rows_by_pair[idx_id, res["kind"], res["ref"]] for res in off_res[view]}
        for mode in modes:
            cohort_res = off_res[view] if mode == "admission_official" else cand_res[view]
            summaries = {
                kind: resource_summary(
                    [w_rows[r["ref"]] for r in cohort_res if r["kind"] == kind],
                    kind=kind,
                    identity_issues=idx.identity_issues,
                    work_available=available,
                )
                for kind in ("machine", "operator")
            }
            cohorts[f"{mode}:{view}"] = {
                "summaries": summaries,
                "metrics": build_resource_metrics_from_summaries(
                    summaries, w_rows, cohort_res, available, keys=ALL_RESOURCE_METRIC_KEYS
                ),
            }
    return cohorts


def precompute_default_resource_cohorts(
    archived_cal: ArchivedCalendar,
    context_resources,
    start: datetime,
    end: datetime,
    official_pack,
    candidate_packs,
    *,
    canonical_by_side: Optional[Mapping[str, str]] = None,
):
    """The official side's and each candidate's default-window cohorts on the admitted calendar ``archived_cal``;
    deduplicated across same-side identical views and shared canonical candidate arrangements, then streamed through
    one shared ``measure_streamed`` pass."""
    canonical = canonical_by_side or {}
    canonical_packs = [
        pack
        for pack in candidate_packs
        if pack["candidate_ref"] == canonical.get(pack["candidate_ref"], pack["candidate_ref"])
    ]
    cand_res, off_res = {}, {}
    for view in RUN_RESOURCE_VIEW_VALUES:
        # 与读取侧 DecisionSource.resource_catalog 同一份目录：同次候选比较只含各候选，正式计划比较再加正式侧。
        pools = [pack["resource_views"][view]["resources"] for pack in canonical_packs]
        cand_res[view] = resource_catalog(pools, context_resources)
        off_res[view] = resource_catalog(
            pools + [official_pack["resource_views"][view]["resources"]], context_resources
        )
    all_res = {r["ref"]: r for v in RUN_RESOURCE_VIEW_VALUES for r in off_res[v]}
    budget = OccupancyBudget()
    norm_cals = {
        resource["ref"]: ResourceCalendar(calendar["days"])
        for resource, calendar in archived_cal.project(list(all_res.values()), start, end, need_pieces=False).resources
    }
    official_indexes = _side_indexes(
        archived_cal,
        official_pack["tasks_by_view"],
        official_pack["intervals"],
        official_pack["actual_refs"],
        official_pack["available"],
        start,
        end,
        budget,
    )
    candidate_indexes = [
        (
            pack["candidate_ref"],
            _side_indexes(
                archived_cal,
                pack["tasks_by_view"],
                pack["intervals"],
                pack["actual_refs"],
                True,
                start,
                end,
                budget,
            ),
        )
        for pack in canonical_packs
    ]
    requests = []
    request_keys = []
    seen_pairs = set()
    for view_index in [official_indexes, *(indexes for _ref, indexes in candidate_indexes)]:
        for view in RUN_RESOURCE_VIEW_VALUES:
            idx = view_index[view]
            idx_id = id(idx)
            for res in off_res[view]:
                pair = (idx_id, res["kind"], res["ref"])
                if pair not in seen_pairs:
                    seen_pairs.add(pair)
                    cal = norm_cals[res["ref"]]
                    requests.append((idx, res, idx.window_needs(cal), cal))
                    request_keys.append(pair)
    windows = measure_streamed(requests, ResourceTaskIndex.cohort_window)
    rows_by_pair = dict(zip(request_keys, windows))
    out_official = _assemble_side_cohorts(
        official_indexes, official_pack["available"], ("admission_official",), off_res, cand_res, rows_by_pair
    )
    canonical_cohorts = {
        cand_ref: _assemble_side_cohorts(
            indexes, True, ("admission_official", "candidates"), off_res, cand_res, rows_by_pair
        )
        for cand_ref, indexes in candidate_indexes
    }
    out_candidates = {
        pack["candidate_ref"]: canonical_cohorts[canonical.get(pack["candidate_ref"], pack["candidate_ref"])]
        for pack in candidate_packs
    }
    return out_official, out_candidates
