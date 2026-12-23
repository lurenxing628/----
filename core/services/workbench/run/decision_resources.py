"""Resource detail pages over the decision resource engine: filters, ordering and heatmap pages."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple, Union, cast

from core.models.workbench_plan_scope import request_window
from core.models.workbench_run_candidate import reference, reject
from core.services.workbench.facts.decision_metrics import METRIC_DEFINITIONS_BY_KEY, metric_delta
from core.services.workbench.facts.decision_read_models import DELTA_FIELDS, compared_resources
from core.services.workbench.facts.resource_calendar import resource_period_bounds
from core.services.workbench.facts.resource_pressure import DEFAULT_PRESSURE_THRESHOLD
from core.services.workbench.facts.resource_projection import RESOURCE_METRIC_VERSION
from core.services.workbench.facts.resource_values import PeriodBound, period_identity
from core.shared.local_datetime import LocalWindow
from core.shared.pagination import page_dict
from core.shared.strict_parse import finite_float

from .decision_queries import parse_page
from .decision_resource_engine import KINDS
from .decision_session import DecisionLoad, decision_snapshot_scope, decision_source, sealed_load
from .decision_source import AdmittedDecisionQuery

SORTS = (
    "after_utilization",
    "utilization_delta",
    "after_peak_utilization",
    "after_demand_hours",
    "after_available_hours",
    "label",
)
PRESSURE_FILTERS = (
    "all",
    "high_pressure",
    "demand_overload",
    "off_shift_actual_work",
    "zero_capacity_reservation",
    "conflicts",
    "unknown",
)
GRAINS = ("hour", "day", "shift", "week")
_PERIOD_MESSAGE = "资源时段需要完整且有效的起点和终点。"


@dataclass(frozen=True)
class AdmittedResourceFilters:
    filters: Dict[str, Any]
    display_window: Optional[LocalWindow]
    bucket_window: Optional[LocalWindow]


def admit_resource_filters(
    section,
    *,
    resource_kind="machine",
    resource_ref=None,
    pressure_filter="all",
    sort="after_peak_utilization",
    order="desc",
    grain="day",
    pressure_threshold: Union[float, str] = DEFAULT_PRESSURE_THRESHOLD,
    display_start=None,
    display_end=None,
    bucket_start=None,
    bucket_end=None,
) -> AdmittedResourceFilters:
    if section not in ("resources", "resource-days") or resource_kind not in KINDS:
        reject("invalid_input", "请选择设备或人员资源明细。", 422)
    if resource_ref is not None:
        reference(resource_ref)
    if grain not in GRAINS:
        reject("invalid_input", "资源粒度或高负荷阈值无效，请重新选择。", 422)
    threshold = finite_float(pressure_threshold)
    if threshold is None or not 0 < threshold <= 1:
        reject("invalid_input", "高负荷阈值请选择大于0且不超过100%的比例。", 422)
    display_window = request_window(
        display_start,
        display_end,
        status=422,
        missing_message=_PERIOD_MESSAGE,
        order_message=_PERIOD_MESSAGE,
        format_message=_PERIOD_MESSAGE,
        nonexistent_message=_PERIOD_MESSAGE,
    )
    bucket_window = request_window(
        bucket_start,
        bucket_end,
        status=422,
        missing_message=_PERIOD_MESSAGE,
        order_message=_PERIOD_MESSAGE,
        format_message=_PERIOD_MESSAGE,
        nonexistent_message=_PERIOD_MESSAGE,
    )
    if display_window is not None and grain != "hour" or bucket_window is not None and section != "resource-days":
        reject("invalid_input", "当前资源页签或粒度不支持该时段筛选。", 422)
    common = {
        "section": section,
        "resource_kind": resource_kind,
        "resource_ref": resource_ref,
        "grain": grain,
        "pressure_threshold": threshold,
        "display_start": None if display_window is None else display_start,
        "display_end": None if display_window is None else display_end,
        "bucket_start": None if bucket_window is None else bucket_start,
        "bucket_end": None if bucket_window is None else bucket_end,
    }
    if section == "resource-days":
        if resource_ref is None:
            reject("invalid_input", "请选择一个资源后查看逐日明细。", 422)
        return AdmittedResourceFilters(common, display_window, bucket_window)
    if pressure_filter not in PRESSURE_FILTERS or sort not in SORTS or order not in ("asc", "desc"):
        reject("invalid_input", "资源筛选或排序条件无效，请重新选择。", 422)
    return AdmittedResourceFilters(
        {**common, "pressure_filter": pressure_filter, "sort": sort, "order": order},
        display_window,
        bucket_window,
    )


def _matched_filter_sides(row, filters, *, reference_window=None) -> Optional[List[str]]:
    """返回资源命中当前压力快筛的比较侧（``["before"]`` / ``["after"]`` / 两者）；未命中返回 None，全量不筛返回空列表。"""
    pressure_filter = filters["pressure_filter"]
    if pressure_filter == "all":
        return []
    if pressure_filter == "zero_capacity_reservation":
        sides: List[str] = []
        if reference_window is not None and reference_window["zero_capacity_reservation"] is True:
            sides.append("before")
        if row["filter_summary"]["zero_capacity_reservation"] is True:
            sides.append("after")
        return sides or None
    field = {
        "high_pressure": "high_pressure",
        "demand_overload": "demand_overload",
        "off_shift_actual_work": "off_shift_actual_work",
        "conflicts": "conflict",
    }.get(pressure_filter)
    if field is not None:
        return ["after"] if row["filter_summary"][field] is True else None
    return ["after"] if row["filter_summary"]["state"] in ("partial", "unavailable") else None


def _sort_value(row, sort):
    if sort == "label":
        return row["label"]
    if sort == "utilization_delta":
        return row["deltas"]["utilization_ratio"]
    field = {
        "after_utilization": "utilization_ratio",
        "after_peak_utilization": "peak_utilization",
        "after_demand_hours": "summed_load_hours",
        "after_available_hours": "available_hours",
    }[sort]
    return row["after"][field]


def _ordered(rows, sort, order):
    rows = sorted(rows, key=lambda item: item["resource_ref"])
    known = [row for row in rows if _sort_value(row, sort) is not None]
    unknown = [row for row in rows if _sort_value(row, sort) is None]
    return sorted(known, key=lambda row: _sort_value(row, sort), reverse=order == "desc") + unknown


def _buckets_and_bounds(start: datetime, end: datetime, grain: str):
    bounds = tuple(resource_period_bounds(start, end, "day" if grain == "shift" else grain))
    buckets = [
        {
            "key": first.date().isoformat()
            if grain == "shift"
            else grain + ":" + first.isoformat() + "/" + last.isoformat(),
            "start": first.isoformat(),
            "end": last.isoformat(),
            "date": first.date().isoformat(),
            "label": first.strftime("%m-%d %H:%M") if grain == "hour" else first.strftime("%m-%d"),
        }
        for first, last in bounds
    ]
    return buckets, bounds


def _interval_scope(start, end, basis):
    return {"start": start, "end": end, "basis": basis}


def _continuations(period_bounds, buckets):
    """Link a later date to its original night period, without measuring it twice."""
    notes = []
    for first, last, group_date, placeholder in period_bounds:
        if placeholder is not None:
            continue
        start, end = first.isoformat(), last.isoformat()
        bucket_key = "shift:" + start + "/" + end
        for bucket in buckets:
            if group_date != bucket["key"] and start < bucket["end"] and end > bucket["start"]:
                notes.append(
                    {
                        "group_key": bucket["key"],
                        "bucket_key": bucket_key,
                        "date": group_date,
                        "start": start,
                        "end": end,
                        "continuation_start": max(start, bucket["start"]),
                        "continuation_end": min(end, bucket["end"]),
                        "basis": "continuation_of_archived_work_period",
                    }
                )
    return notes


def parse_heatmap_size(value: Union[int, str]) -> int:
    size = parse_page(value)
    if size not in (7, 14, 31):
        reject("invalid_input", "资源热力图每页请选择7、14或31个时段。", 422)
    return size


def check_resource_window_bounds(
    window_bounds: Tuple[datetime, datetime],
    admitted: AdmittedResourceFilters,
) -> Tuple[datetime, datetime]:
    """Validate that explicit display/bucket windows lie within ``window_bounds`` and return the focus window."""
    win_start, win_end = window_bounds
    if admitted.display_window is not None:
        focus_start, focus_end = admitted.display_window.start, admitted.display_window.end
        if focus_start < win_start or focus_end > win_end:
            reject("invalid_input", "资源显示或查看时段须位于完整比较窗口内。", 422)
    else:
        focus_start, focus_end = win_start, win_end
    if admitted.bucket_window is not None and (
        admitted.bucket_window.start < win_start or admitted.bucket_window.end > win_end
    ):
        reject("invalid_input", "资源显示或查看时段须位于完整比较窗口内。", 422)
    return focus_start, focus_end


def resource_view(
    filters: Dict[str, Any],
    focus_window: Tuple[datetime, datetime],
    *,
    heatmap_page: int = 1,
    heatmap_size: int = 14,
):
    """Resolve one resource view's displayed periods over its already-validated ``focus_window``.

    The returned filters bind the view's read snapshot (pure JSON primitives only); only an hour heatmap rewrites
    ``display_start`` / ``display_end`` in a fresh dict, while other views share the read-only ``filters`` reference.
    """
    if filters["section"] == "resource-days":
        return filters, None
    focus_start, focus_end = focus_window
    buckets, bounds = _buckets_and_bounds(focus_start, focus_end, filters["grain"])
    bucket_offset = (heatmap_page - 1) * heatmap_size
    shown_buckets = buckets[bucket_offset : bucket_offset + heatmap_size]
    if not shown_buckets:
        reject("invalid_input", "资源热力图页码超出当前时段范围，请重新选择。", 422)
    shown_bounds = (bounds[bucket_offset][0], bounds[bucket_offset + len(shown_buckets) - 1][1])
    raw_display_start, raw_display_end = filters["display_start"], filters["display_end"]
    if filters["grain"] == "hour":
        filters = {
            **filters,
            "display_start": shown_buckets[0]["start"],
            "display_end": shown_buckets[-1]["end"],
        }
    return filters, {
        "focus": (raw_display_start, raw_display_end) if raw_display_start is not None else None,
        "shown": shown_buckets,
        "shown_bounds": shown_bounds,
        "page": page_dict(
            heatmap_page, heatmap_size, len(buckets), has_more=bucket_offset + heatmap_size < len(buckets)
        ),
    }


def _identities(source, filters):
    """What every resource document repeats: the run, comparison scope, both sides and the filters measured."""
    return {
        "run_ref": source.run["run_ref"],
        "scope": source.scope,
        "baseline": source.baseline,
        "candidate": {"candidate_ref": source.selected_ref, "label": source.selected["label"]},
        "filters": filters,
    }


def admit_resource_target(
    source,
    admitted_filters: AdmittedResourceFilters,
    *,
    preload_full_official: bool,
) -> Optional[Dict[str, Any]]:
    """The requested resource of the run's common archived cohort (None when the filters name none); one outside it
    rejects (404) before the read binds.

    When ``preload_full_official`` is True and comparing against ``admission_official``, loads full ``official_json``
    at most once via conditional SQL (zero full decode on 404)."""
    filters = admitted_filters.filters
    ref = filters["resource_ref"]
    if ref is None:
        if preload_full_official:
            source.preload_official()
        return None
    kind = filters["resource_kind"]
    if preload_full_official:
        if not source.preload_official_for_resource(source.resource_view, "resources", ref, (kind,)):
            reject("entity_not_found", "该资源不在当前共同归档资源集合，请重新选择。", 404)
    return source.resources.resource(ref, kind)


def selected_bucket_bounds(engine, resource, grain: str, bucket_window: LocalWindow) -> Tuple[Any, ...]:
    """The one period of ``resource`` at ``grain`` that ``bucket_window`` names, measured on the run's archived
    calendar; a window that is not exactly one complete period rejects (422)."""
    bounds = engine.period_bounds(resource, grain=grain, start=bucket_window.start, end=bucket_window.end)
    if len(bounds) != 1 or (bounds[0][0], bounds[0][1]) != (bucket_window.start, bucket_window.end):
        reject("invalid_input", "请选择一个完整资源时段后查看安排。", 422)
    return bounds


def _pressure_rows(source, filters, resource, pressure_start, pressure_end):
    """``resource``, the one ``filters`` name (``admit_resource_target``), else every resource of its kind: both sides'
    windows and the filter summary over the pressure window, kept when the pressure filter holds and in the requested
    order."""
    engine, kind, grain = source.resources, filters["resource_kind"], filters["grain"]
    threshold = filters["pressure_threshold"]
    measured = [row for row in engine.resources if row["kind"] == kind] if resource is None else [resource]
    pressure = engine.pressure_filters(
        measured,
        threshold=threshold,
        grain=grain,
        start=pressure_start,
        end=pressure_end,
        reference_window=filters["pressure_filter"] == "zero_capacity_reservation",
    )
    rows = []
    for row, (reference_window, filter_summary) in zip(engine.rows(measured, threshold), pressure):
        row["filter_summary"] = filter_summary
        matched_sides = _matched_filter_sides(row, filters, reference_window=reference_window)
        if matched_sides is not None:
            row["filter_summary"]["matched_sides"] = matched_sides
            rows.append(row)
    return _ordered(rows, filters["sort"], filters["order"])


def _pressure_scope(start, end, grain):
    return _interval_scope(start, end, "displayed_hours" if grain == "hour" else "full_resource_window")


def _coded_resource_refs(source, filters, selected_resource) -> List[str]:
    """The resources whose business codes a resource detail lists: a period view's resource, else every resource of
    the filtered kind."""
    if filters["section"] == "resource-days":
        return [cast(Dict[str, Any], selected_resource)["ref"]]
    return [row["ref"] for row in source.resources.resources if row["kind"] == filters["resource_kind"]]


def materialize_resource_details(source, filters, selected_resource) -> None:
    """Read what ``resource_details`` measures beyond the saved summaries: both sides' resource windows, the admission
    arrangements a coverage lists missing official operations from, and the listed resources' business codes."""
    keys = ["reference", source.selected_ref]
    source.resources.materialize_windows(keys)
    source.resources.materialize_coverage_details(keys)
    source.resource_business_codes(_coded_resource_refs(source, filters, selected_resource))


def resource_details(
    source,
    filters,
    view,
    *,
    selected_resource: Optional[Dict[str, Any]],
    bucket_window: Optional[LocalWindow] = None,
    page: int = 1,
    size: int = 20,
):
    """Measure one resolved resource view's page; filters and view come from ``resource_view``. A period view's
    ``bucket_window`` (``AdmittedResourceFilters.bucket_window``) is checked to be one complete period first."""
    section, kind = filters["section"], filters["resource_kind"]
    engine = source.resources
    grain = filters["grain"]
    selected_bounds = (
        None if bucket_window is None else selected_bucket_bounds(engine, selected_resource, grain, bucket_window)
    )
    threshold = filters["pressure_threshold"]
    offset = (page - 1) * size
    start, end = source.scope["range_start"], source.scope["range_end"]
    window_bounds = source.window_bounds
    win_start, win_end = window_bounds
    common = {
        **_identities(source, filters),
        "coverage": {
            "before": engine.coverage("reference", details=True),
            "after": engine.coverage(source.selected_ref, details=True),
        },
        "metric_version": RESOURCE_METRIC_VERSION,
    }
    if section == "resource-days":
        resource = cast(Dict[str, Any], selected_resource)
        if selected_bounds is not None:
            # 单桶详情的摘要就是这一桶自己的两侧数值，不另算全窗。
            (items,) = engine.periods([(resource, selected_bounds)], threshold=threshold, grain=grain, details=True)
            summary = {key: items[0][key] for key in ("before", "after", "deltas", "metric_deltas")}
            total = 1
        else:
            summary = engine.pair(resource, threshold)
            all_bounds = engine.period_bounds(resource, grain=grain)
            total = len(all_bounds)
            (items,) = engine.periods(
                [(resource, all_bounds[offset : offset + size])], threshold=threshold, grain=grain, details=True
            )
        return {
            **common,
            "resource": {key: resource[key] for key in ("ref", "label", "kind")},
            "items": items,
            "summary": summary,
            "window_scope": _interval_scope(start, end, "full_resource_window"),
            "display_scope": _interval_scope(items[0]["start"], items[-1]["end"], "selected_resource_periods")
            if items
            else None,
            "page": page_dict(page, size, total, has_more=offset + size < total),
            "resource_business_codes": source.resource_business_codes(
                _coded_resource_refs(source, filters, selected_resource)
            ),
        }
    focus_start, focus_end = view["focus"] or (start, end)
    shown_buckets = view["shown"]
    shown_start_dt, shown_end_dt = view["shown_bounds"]
    display_start, display_end = shown_buckets[0]["start"], shown_buckets[-1]["end"]
    pressure_start, pressure_end = (display_start, display_end) if grain == "hour" else (start, end)
    pressure_start_dt, pressure_end_dt = (shown_start_dt, shown_end_dt) if grain == "hour" else (win_start, win_end)
    rows = _pressure_rows(source, filters, selected_resource, pressure_start_dt, pressure_end_dt)
    visible = rows[offset : offset + size]
    # Without a reference arrangement every utilization delta is unknown, so there is no increase ranking.
    rankings = {
        "top_pressure": _ordered(rows, "after_peak_utilization", "desc")[:10],
        "top_increase": _ordered(rows, "utilization_delta", "desc")[:10]
        if source.arrangement_available("reference")
        else [],
        "limit": 10,
        "total": len(rows),
    }
    output_refs = {row["resource_ref"] for row in visible + rankings["top_pressure"] + rankings["top_increase"]}
    for row in rows:
        if row["resource_ref"] in output_refs:
            resource = engine.resource(row["resource_ref"], kind)
            row["drill"] = {
                "selected": engine.resource_drill(source.selected_ref, resource, window_bounds=window_bounds),
                "reference": engine.resource_drill("reference", resource, window_bounds=window_bounds),
            }
    shown_keys = {bucket["key"] for bucket in shown_buckets}
    visible_resources = [engine.resource(row["resource_ref"], kind) for row in visible]
    engine.prepare_bounds(visible_resources, grain=grain, start=pressure_start_dt, end=pressure_end_dt)
    period_bounds: List[List[PeriodBound]] = [
        engine.period_bounds(resource, grain=grain, start=pressure_start_dt, end=pressure_end_dt)
        for resource in visible_resources
    ]
    shown_bounds = [
        [bound for bound in bounds if period_identity(*bound, grain)["group_key"] in shown_keys]
        for bounds in period_bounds
    ]
    cells = engine.periods(list(zip(visible_resources, shown_bounds)), threshold=threshold, grain=grain)
    heatmap_rows = [
        {
            "resource_ref": row["resource_ref"],
            "resource_kind": kind,
            "label": row["label"],
            "cells": row_cells,
            "continuations": _continuations(bounds, shown_buckets) if grain == "shift" else [],
        }
        for row, row_cells, bounds in zip(visible, cells, period_bounds)
    ]
    previous, selected = (
        engine.summary("reference", kind, threshold),
        engine.summary(source.selected_ref, kind, threshold),
    )
    summary_fields = DELTA_FIELDS + (
        "high_pressure_count",
        "off_shift_actual_work_count",
        "zero_capacity_reservation_count",
        "conflict_resource_count",
        "unknown_day_resource_count",
        "used_resource_count",
    )
    # 比例与占用分布差异带状态比较（两侧不适用、缺值、可比较）；占用分布差异与决策总览同一份差值。
    cv_key = kind + "_balance_cv"
    cv_keys = frozenset((cv_key,))
    cv_delta = metric_delta(
        METRIC_DEFINITIONS_BY_KEY[cv_key],
        engine.metrics(source.selected_ref, keys=cv_keys, threshold=threshold)[cv_key],
        engine.metrics("reference", keys=cv_keys, threshold=threshold)[cv_key],
    )
    filter_resources = [
        {key: row[key] for key in ("ref", "label", "kind")} for row in engine.resources if row["kind"] == kind
    ]
    return {
        **common,
        "items": visible,
        "page": page_dict(page, size, len(rows), has_more=offset + size < len(rows)),
        "filter_options": {"resources": filter_resources},
        "summary": compared_resources(previous, selected, summary_fields, extra_metric_deltas={"balance_cv": cv_delta}),
        "rankings": rankings,
        "pressure_scope": _pressure_scope(pressure_start, pressure_end, grain),
        "heatmap": {
            "grain": grain,
            "buckets": shown_buckets,
            "window_scope": _interval_scope(start, end, "full_resource_window"),
            "focus_scope": _interval_scope(
                focus_start, focus_end, "hour_focus" if grain == "hour" else "full_resource_window"
            ),
            "display_scope": _interval_scope(display_start, display_end, "displayed_periods"),
            "page": view["page"],
            "items": heatmap_rows,
        },
        "resource_business_codes": source.resource_business_codes(
            _coded_resource_refs(source, filters, selected_resource)
        ),
    }


def resource_export_document(
    source,
    filters: Dict[str, Any],
    *,
    selected_resource: Optional[Dict[str, Any]] = None,
    selected_bounds=None,
    display_window: Optional[LocalWindow] = None,
):
    """Every resource (``resources``) or resource period (``resource-days``) in ``filters`` as the detail pages
    measure them, with what each exported row repeats, the resource the filter names (``resource``, None without one)
    and the period they were filtered to (``filter_scope``). An export writes them all, so it measures no page,
    heatmap, ranking, drill or summary; a resource row carries the selected candidate's coverage."""
    engine, grain = source.resources, filters["grain"]
    start, end = source.scope["range_start"], source.scope["range_end"]
    win_start, win_end = source.window_bounds
    # A daily read always names its resource (``admit_resource_filters``).
    resource = selected_resource
    common = {
        **_identities(source, filters),
        "metric_version": RESOURCE_METRIC_VERSION,
        "resource": None if resource is None else {key: resource[key] for key in ("ref", "label", "kind")},
    }
    if filters["section"] == "resource-days":
        (items,) = engine.periods(
            [
                (
                    resource,
                    selected_bounds if selected_bounds is not None else engine.period_bounds(resource, grain=grain),
                )
            ],
            threshold=filters["pressure_threshold"],
            grain=grain,
            details=True,
            include_drill=False,
        )
        bounds = (items[0]["start"], items[-1]["end"]) if items else (start, end)
        return {**common, "items": items, "filter_scope": {"start": bounds[0], "end": bounds[1]}}
    # The hour view's pressure window is the displayed hours, here all of them: the focus window in stored form.
    pressure_start, pressure_end = (
        (filters["display_start"], filters["display_end"])
        if grain == "hour" and display_window is not None
        else (start, end)
    )
    pressure_start_dt, pressure_end_dt = (
        (display_window.start, display_window.end)
        if grain == "hour" and display_window is not None
        else (win_start, win_end)
    )
    return {
        **common,
        "items": _pressure_rows(source, filters, resource, pressure_start_dt, pressure_end_dt),
        "coverage": engine.coverage(source.selected_ref),
        "filter_scope": {"start": pressure_start, "end": pressure_end},
    }


def load_resource_details(
    conn,
    run_ref,
    *,
    bind_snapshot,
    admitted_filters: AdmittedResourceFilters,
    admitted_query: AdmittedDecisionQuery,
    focus_window: Optional[Tuple[datetime, datetime]],
    page: int = 1,
    size: int = 20,
    heatmap_page: int = 1,
    heatmap_size: int = 14,
) -> DecisionLoad:
    source = decision_source(conn, run_ref, admitted_query=admitted_query)
    resolved_focus = (
        focus_window
        if focus_window is not None
        else check_resource_window_bounds(source.window_bounds, admitted_filters)
    )
    filters, view = resource_view(
        admitted_filters.filters, resolved_focus, heatmap_page=heatmap_page, heatmap_size=heatmap_size
    )
    selected_resource = admit_resource_target(source, admitted_filters, preload_full_official=True)
    snapshot = bind_snapshot(decision_snapshot_scope(source, filters=filters), source.state())
    materialize_resource_details(source, filters, selected_resource)
    return sealed_load(
        source,
        snapshot,
        resource_details,
        filters,
        view,
        selected_resource=selected_resource,
        bucket_window=admitted_filters.bucket_window,
        page=page,
        size=size,
    )
