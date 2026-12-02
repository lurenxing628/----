"""Initial-plan comparison directly over self-contained ScheduleHistory and Schedule.

The workspace summary counts the compared operations in SQL over the requested window (or whole versions) and
registers only out-of-scope current live entries plus baseline-only frozen entries; the on-demand detail paginates
``operation_ref ASC`` in SQL and rejoins both versions by ``(operation_ref, version)`` without window clipping,
projecting only the requested page. Both sides of positive-duration internal ``execution_seed`` rows read their
own version's frozen ``gantt_graph_json`` segments while merging adjacent identical resources.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple, cast

from core.models.schedule_plan_resolution import SchedulePlanResolution
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_plan_scope import PlanReadScope
from core.shared.local_datetime import LocalWindow
from core.shared.pagination import page_count

from .projection import (
    build_plan_provenance,
    project_frozen_tasks,
    project_plan,
    project_tasks,
    resource_ref,
    row_frozen_resource_entries,
    row_resource_entries,
)
from .read_context import PlanReadContext, overlaps_us

_CHANGE_FIELDS = ("start", "end", "machine_ref", "operator_ref")


@dataclass(frozen=True)
class PlanBaselineFacts:
    """Off-wire evidence of one baseline read: the plan's provenance and the incremental directory entries
    not already registered by the workspace (out-of-scope current live entries plus baseline-only frozen
    entries; empty when the comparison is unavailable)."""

    provenance: Dict[str, Any]
    resource_entries: List[Dict[str, Any]]


def _unavailable() -> Dict[str, Any]:
    return {
        "state": "unavailable",
        "reason_code": "no_adoption_baseline",
        "reason": "这是首版正式计划，没有上一版可供对比。",
        "baseline_plan": None,
        "items": [],
        "item_count": 0,
        "items_complete": False,
    }


def _in_scope(row: Optional[Dict[str, Any]], window: Optional[LocalWindow]) -> bool:
    if row is None:
        return False
    return window is None or overlaps_us(row, window.bounds_us)


@dataclass(frozen=True)
class _Pair:
    """One compared operation: its baseline and current rows (None on the side without it) and whether each
    side overlaps the selected range."""

    operation_ref: str
    before: Optional[Dict[str, Any]]
    after: Optional[Dict[str, Any]]
    before_in_scope: bool
    after_in_scope: bool


@dataclass(frozen=True)
class _FrozenOccupiedSegments:
    by_operation: Dict[str, List[Dict[str, Any]]]

    def task_segments(self, operation_ref: str) -> List[Dict[str, Any]]:
        return self.by_operation.get(operation_ref, [])


def _is_frozen_seed_row(row: Mapping[str, Any]) -> bool:
    return row["source"] == "internal" and row["basis_kind"] == "execution_seed" and not row["is_point_event"]


def _has_frozen_seed_rows(rows: Sequence[Mapping[str, Any]]) -> bool:
    return any(_is_frozen_seed_row(row) for row in rows)


def _frozen_segments_by_operation(graph: Mapping[str, Any]) -> Dict[str, List[Dict[str, Any]]]:
    return {
        node["operation_ref"]: node["segments"]
        for node in graph["nodes"]
        if "segments" in node and node["segments"]
    }


def _ordered_resources(
    row: Optional[Mapping[str, Any]],
    *,
    segments_by_op: Mapping[str, Sequence[Mapping[str, Any]]],
    live_resources: Any,
) -> Dict[str, List[Dict[str, Optional[str]]]]:
    """Ordered resource sequence of one arrangement side: adjacent identical segment resources merged.

    Positive-duration internal ``execution_seed`` rows on both ``before`` and ``after`` consume their own
    version's frozen ``segments`` (``machine_label`` / ``operator_label``) from ``gantt_graph_json`` while
    merging adjacent identical resources. External rows, point events and planned/derived rows use the row's
    own resource.
    """
    if row is None:
        return {"machine": [], "operator": []}
    if _is_frozen_seed_row(row):
        segments = segments_by_op[row["operation_ref"]]
        ordered: Dict[str, List[Dict[str, Optional[str]]]] = {}
        for kind in ("machine", "operator"):
            key = kind + "_ref"
            label_key = kind + "_label"
            seq: List[Dict[str, Optional[str]]] = []
            for segment in segments:
                ref = segment[key]
                if not seq or seq[-1]["ref"] != ref:
                    seq.append({"ref": ref, "label": segment[label_key]})
            ordered[kind] = seq
        return ordered
    ordered = {}
    for kind in ("machine", "operator"):
        if live_resources is None:
            ref = row[kind + "_ref"]
            label = row[kind + "_label"]
        else:
            ref = resource_ref(row, kind, live_resources)
            label = row[kind + "_name"]
        ordered[kind] = [] if ref is None else [{"ref": ref, "label": label}]
    return ordered


def _changed_fields(
    old: Dict[str, Any],
    new: Dict[str, Any],
    *,
    before_resources: Mapping[str, Sequence[Mapping[str, Optional[str]]]],
    after_resources: Mapping[str, Sequence[Mapping[str, Optional[str]]]],
) -> List[str]:
    """The compared fields that differ: times as stored microseconds, resources as each version's ordered
    occupied-segment resource sequence (or the row's own resource when unsegmented)."""
    before = {
        "start": old["start_us"],
        "end": old["end_us"],
        "machine_ref": tuple(item["ref"] for item in before_resources["machine"]),
        "operator_ref": tuple(item["ref"] for item in before_resources["operator"]),
    }
    after = {
        "start": new["start_us"],
        "end": new["end_us"],
        "machine_ref": tuple(item["ref"] for item in after_resources["machine"]),
        "operator_ref": tuple(item["ref"] for item in after_resources["operator"]),
    }
    return [key for key in _CHANGE_FIELDS if before[key] != after[key]]


@dataclass(frozen=True)
class PlanBaselineResolution:
    """One resolution of a plan's adoption baseline inside a read scope."""

    history: Dict[str, Any]
    resolved: Optional[Tuple[int, str, SchedulePlanResolution]]


def _resolve_baseline(
    history: Dict[str, Any], context: PlanReadContext
) -> Optional[Tuple[int, str, SchedulePlanResolution]]:
    base_version = history["baseline_version"]
    if base_version is None:
        return None
    base_history = cast(Dict[str, Any], context.history(base_version))
    base_entry = context.plan_query.resolve_existing_plan(base_history)
    return base_version, history["baseline_ref"], base_entry


def resolve_plan_baseline(entry: SchedulePlanResolution, context: PlanReadContext) -> PlanBaselineResolution:
    """一次核定所选计划头行与原安排基准准入，返回可供下游复用的解析结果，不读明细。"""
    history = cast(Dict[str, Any], context.history(entry.version))
    return PlanBaselineResolution(history, _resolve_baseline(history, context))


def _available_envelope(
    scope: PlanReadScope,
    history: Dict[str, Any],
    base_entry: SchedulePlanResolution,
    base_ref: str,
    total: int,
) -> Dict[str, Any]:
    return {
        "state": "available",
        "reason_code": None,
        "reason": None,
        "basis": history["source_kind"],
        "baseline_plan": project_plan(base_entry, base_ref),
        "comparison_scope": {
            "scope": scope.scope(),
            "selection": "either_side_overlap",
            "boundary": "half_open",
            "alignment": "operation_ref",
            "time_basis": "factory_local",
            "task_times": "unclipped",
        },
        "compared_fields": list(_CHANGE_FIELDS),
        "items": [],
        "item_count": total,
        "items_complete": total == 0,
    }


def _frozen_occupied(
    rows: Sequence[Mapping[str, Any]],
    segments_by_op: Mapping[str, Sequence[Mapping[str, Any]]],
) -> _FrozenOccupiedSegments:
    by_op: Dict[str, List[Dict[str, Any]]] = {}
    for row in rows:
        if not _is_frozen_seed_row(row):
            continue
        raw = segments_by_op[row["operation_ref"]]
        by_op[row["operation_ref"]] = [
            {
                "start": seg["start"],
                "end": seg["end"],
                "machine": {
                    "ref": seg["machine_ref"],
                    "label": seg["machine_label"],
                },
                "operator": {
                    "ref": seg["operator_ref"],
                    "label": seg["operator_label"],
                },
            }
            for seg in raw
        ]
    return _FrozenOccupiedSegments(by_op)


def _items(
    context: PlanReadContext,
    scope,
    page: List[_Pair],
    *,
    base_version: int,
    selected_version: int,
    base_ref: str,
    after_resources,
) -> List[Dict[str, Any]]:
    """The page's compared operations with their display tasks: only this page's rows are projected, and each
    version's execution-seed segments come from its own frozen gantt_graph."""
    before_rows = [pair.before for pair in page if pair.before is not None]
    after_rows = [pair.after for pair in page if pair.after is not None]
    out_of_scope_rows = [pair.after for pair in page if pair.after is not None and not pair.after_in_scope]
    before_segments = (
        _frozen_segments_by_operation(context.gantt_graph(base_version))
        if _has_frozen_seed_rows(before_rows)
        else {}
    )
    after_segments = (
        _frozen_segments_by_operation(context.gantt_graph(selected_version))
        if _has_frozen_seed_rows(after_rows)
        else {}
    )
    before_occupied = _frozen_occupied(before_rows, before_segments)
    after_occupied = _frozen_occupied(out_of_scope_rows, after_segments)
    before_tasks = {task["task_ref"]: task for task in project_frozen_tasks(base_ref, before_rows, before_occupied)}
    out_of_scope_tasks = {
        task["task_ref"]: task
        for task in project_tasks(scope.plan_ref, out_of_scope_rows, after_resources, after_occupied)
    }
    items = []
    for pair in page:
        old, new = pair.before, pair.after
        before_res = _ordered_resources(old, segments_by_op=before_segments, live_resources=None)
        after_res = _ordered_resources(
            new, segments_by_op=after_segments, live_resources=after_resources
        )
        changed = (
            _changed_fields(old, new, before_resources=before_res, after_resources=after_res)
            if old is not None and new is not None
            else []
        )
        change = "added" if old is None else "removed" if new is None else "changed" if changed else "unchanged"
        items.append(
            {
                "operation_ref": pair.operation_ref,
                "change": change,
                "changed_fields": changed,
                "before": None if old is None else before_tasks[old["task_ref"]],
                "after": (
                    None
                    if new is None
                    else {"task_ref": new["task_ref"]}
                    if pair.after_in_scope
                    else out_of_scope_tasks[new["task_ref"]]
                ),
                "before_resources": before_res,
                "after_resources": after_res,
                "before_in_scope": pair.before_in_scope,
                "after_in_scope": pair.after_in_scope,
            }
        )
    return items


def build_plan_baseline_summary(
    *,
    entry: SchedulePlanResolution,
    scope: PlanReadScope,
    context: PlanReadContext,
    resolution: PlanBaselineResolution,
    registered_resource_keys: Set[Tuple[str, str]],
) -> Tuple[Dict[str, Any], PlanBaselineFacts]:
    """The workspace's comparison summary: the compared count from SQL over the requested window, with the plan's
    provenance and the incremental directory entries not yet registered by the workspace.

    ``registered_resource_keys`` is the workspace's newly built exclusive set; out-of-scope live keys are added
    in place before filtering baseline frozen entries.
    """
    algorithm = context.history_documents(entry.version).algorithm
    provenance = build_plan_provenance(resolution.history, algorithm=algorithm)
    if resolution.resolved is None:
        return _unavailable(), PlanBaselineFacts(provenance, [])
    base_version, base_ref, base_entry = resolution.resolved
    total, out_of_scope_after_rows, before_rows = context.repo.read_baseline_summary(
        base_version=base_version,
        selected_version=entry.version,
        window=scope.window,
    )
    data = _available_envelope(scope, resolution.history, base_entry, base_ref, total)
    out_of_scope_entries = (
        row_resource_entries(out_of_scope_after_rows, context.resource_identities(out_of_scope_after_rows))
        if out_of_scope_after_rows
        else []
    )
    registered_resource_keys.update((item["kind"], item["ref"]) for item in out_of_scope_entries)
    frozen_entries = row_frozen_resource_entries(before_rows, registered_resource_keys)
    return data, PlanBaselineFacts(provenance, out_of_scope_entries + frozen_entries)


def _page(total: int, page: int, size: int) -> Dict[str, Any]:
    """The detail page of ``total`` compared operations; a page beyond them is rejected."""
    pages = page_count(total, size)
    if page > pages:
        raise WorkbenchCommandRejected("invalid_input", "原安排对比页码超出范围，请刷新后重试。", 400)
    return {"number": page, "size": size, "total": total, "pages": pages, "has_more": page < pages}


def build_plan_baseline_page(
    *, entry: SchedulePlanResolution, scope: PlanReadScope, context: PlanReadContext, page: int, size: int,
) -> Dict[str, Any]:
    """One detail page of the comparison: ``operation_ref ASC`` pagination is pushed into SQLite and only the
    requested page's rows are rejoined and projected."""
    resolution = resolve_plan_baseline(entry, context)
    if resolution.resolved is None:
        return dict(_unavailable(), page=_page(0, page, size))
    base_version, base_ref, base_entry = resolution.resolved
    total, paged_refs, before_by_op, after_by_op = context.repo.page_baseline_pairs(
        base_version=base_version,
        selected_version=entry.version,
        window=scope.window,
        offset=(page - 1) * size,
        limit=size,
    )
    page_dto = _page(total, page, size)
    data = _available_envelope(scope, resolution.history, base_entry, base_ref, total)
    if not paged_refs:
        return dict(data, page=page_dto)
    pairs = [
        _Pair(
            op_ref,
            old,
            new,
            _in_scope(old, scope.window),
            _in_scope(new, scope.window),
        )
        for op_ref in paged_refs
        for old, new in ((before_by_op.get(op_ref), after_by_op.get(op_ref)),)
    ]
    after_resources = context.resource_identities(list(after_by_op.values()))
    items = _items(
        context,
        scope,
        pairs,
        base_version=base_version,
        selected_version=entry.version,
        base_ref=base_ref,
        after_resources=after_resources,
    )
    return dict(data, items=items, items_complete=len(items) == total, page=page_dto)
