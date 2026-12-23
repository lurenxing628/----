"""Initial-plan comparison directly over self-contained ScheduleHistory and Schedule.

The workspace summary counts the compared operations in SQL over the requested window (or whole versions) and
registers only out-of-scope current live entries plus baseline-only frozen entries; the on-demand detail paginates
``operation_ref ASC`` in SQL and rejoins both versions by ``(operation_ref, version)`` without window clipping,
projecting only the requested page. Both sides of positive-duration internal ``execution_seed`` rows read their
own version's frozen ``ScheduleFrozenSegments`` while merging adjacent identical resources.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Collection, Dict, List, Mapping, Optional, Sequence, Set, Tuple, cast

from core.models.schedule_plan_resolution import SchedulePlanResolution
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_plan_scope import PlanReadScope
from core.services.workbench.facts.history_documents import HistoryDocuments
from core.shared.local_datetime import LocalWindow
from core.shared.pagination import page_count

from .occupancy import EMPTY_VERSION_OCCUPANCY, VersionOccupancy
from .projection import (
    build_plan_provenance,
    project_plan,
    project_tasks,
    row_frozen_resource_entries,
    row_resource_entries,
)
from .read_context import PlanReadContext, overlaps_us, paused_efforts

_CHANGE_FIELDS = ("start", "end", "machine_ref", "operator_ref", "supplier_ref")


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


def _in_scope(
    row: Optional[Dict[str, Any]],
    window: Optional[LocalWindow],
    extra_ops: Collection[str],
) -> bool:
    if row is None:
        return False
    return window is None or overlaps_us(row, window.bounds_us) or row["operation_ref"] in extra_ops


@dataclass(frozen=True)
class _Pair:
    """One compared operation: its baseline and current rows (None on the side without it) and whether each
    side overlaps the selected range."""

    operation_ref: str
    before: Optional[Dict[str, Any]]
    after: Optional[Dict[str, Any]]
    before_in_scope: bool
    after_in_scope: bool


def _append_resource(
    seq: List[Dict[str, Optional[str]]],
    ref: Optional[str],
    label: Optional[str],
) -> None:
    if ref is not None and (not seq or seq[-1]["ref"] != ref):
        seq.append({"ref": ref, "label": label})


def _ordered_resources(
    row: Optional[Mapping[str, Any]],
    *,
    occupancy: VersionOccupancy,
) -> Dict[str, List[Dict[str, Optional[str]]]]:
    """Ordered resource sequence of one arrangement side: adjacent identical segment resources merged.

    Both ``before`` and ``after`` consume their own version's frozen segments (``machine_label`` /
    ``operator_label``) from ``ScheduleFrozenSegments`` via ``VersionOccupancy`` and the version's own frozen
    row labels (``machine_ref``/``machine_label``, ``operator_ref``/``operator_label``).
    """
    if row is None:
        return {"machine": [], "operator": []}
    actual = occupancy.actual_segments(row)
    ordered: Dict[str, List[Dict[str, Optional[str]]]] = {"machine": [], "operator": []}
    for segment in actual:
        _append_resource(ordered["machine"], segment.machine_ref, segment.machine_label)
        _append_resource(ordered["operator"], segment.operator_ref, segment.operator_label)
    if row["basis_kind"] != "execution_seed" or not actual:
        for kind in ("machine", "operator"):
            _append_resource(ordered[kind], row[kind + "_ref"], row[kind + "_label"])
    return ordered


def _changed_fields(
    old: Dict[str, Any],
    new: Dict[str, Any],
    *,
    before_resources: Mapping[str, Sequence[Mapping[str, Optional[str]]]],
    after_resources: Mapping[str, Sequence[Mapping[str, Optional[str]]]],
) -> List[str]:
    """The compared fields that differ: times as stored microseconds, machines and operators as each version's
    ordered occupied-segment resource sequence (or the row's own resource when unsegmented), the outsourcing
    supplier as the permanent ref each version's row froze."""
    before = {
        "start": old["start_us"],
        "end": old["end_us"],
        "machine_ref": tuple(item["ref"] for item in before_resources["machine"]),
        "operator_ref": tuple(item["ref"] for item in before_resources["operator"]),
        "supplier_ref": old["supplier_ref"],
    }
    after = {
        "start": new["start_us"],
        "end": new["end_us"],
        "machine_ref": tuple(item["ref"] for item in after_resources["machine"]),
        "operator_ref": tuple(item["ref"] for item in after_resources["operator"]),
        "supplier_ref": new["supplier_ref"],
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


def _items(scope, loaded: PlanBaselinePageLoad, base_ref: str) -> List[Dict[str, Any]]:
    """The page's compared operations with their display tasks: only this page's rows are projected, and each
    version's occupancy segments come from its own ``ScheduleFrozenSegments``."""
    page = loaded.pairs
    before_rows = [pair.before for pair in page if pair.before is not None]
    out_of_scope_rows = [pair.after for pair in page if pair.after is not None and not pair.after_in_scope]
    before_occupancy, after_occupancy = loaded.before_occupancy, loaded.after_occupancy
    before_tasks = {
        task["task_ref"]: task
        for task in project_tasks(
            base_ref, before_rows, before_occupancy, efforts=paused_efforts(loaded.before_efforts)
        )
    }
    out_of_scope_tasks = {
        task["task_ref"]: task
        for task in project_tasks(
            scope.plan_ref, out_of_scope_rows, after_occupancy, efforts=paused_efforts(loaded.after_efforts)
        )
    }
    items = []
    for pair in page:
        old, new = pair.before, pair.after
        before_res = _ordered_resources(old, occupancy=before_occupancy)
        after_res = _ordered_resources(new, occupancy=after_occupancy)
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


@dataclass(frozen=True)
class PlanBaselineSummaryRead:
    """The workspace comparison summary's snapshot reads: the plan's provenance inputs and, when a baseline is
    readable, the SQL-counted comparison over the requested window with its out-of-scope live rows and baseline rows."""

    history: Dict[str, Any]
    algorithm: Optional[Dict[str, Any]]
    resolved: Optional[Tuple[int, str, SchedulePlanResolution]]
    total: int
    out_of_scope_after_rows: List[Dict[str, Any]]
    before_rows: List[Dict[str, Any]]


def read_plan_baseline_summary(
    *,
    entry: SchedulePlanResolution,
    scope: PlanReadScope,
    context: PlanReadContext,
    resolution: PlanBaselineResolution,
) -> PlanBaselineSummaryRead:
    """The comparison summary's reads: counted in SQL over the requested window (or whole versions)."""
    algorithm = context.history_documents(entry.version).algorithm
    if resolution.resolved is None:
        return PlanBaselineSummaryRead(resolution.history, algorithm, None, 0, [], [])
    base_version, _, _ = resolution.resolved
    total, out_of_scope_after_rows, before_rows = context.repo.read_baseline_summary(
        base_version=base_version,
        selected_version=entry.version,
        window=scope.window,
        base_extra_ops=context.frozen_window_ops(base_version, scope.window),
        selected_extra_ops=context.frozen_window_ops(entry.version, scope.window),
    )
    return PlanBaselineSummaryRead(
        resolution.history, algorithm, resolution.resolved, total, out_of_scope_after_rows, before_rows
    )


def project_plan_baseline_summary(
    read: PlanBaselineSummaryRead,
    *,
    scope: PlanReadScope,
    registered_resource_keys: Set[Tuple[str, str]],
) -> Tuple[Dict[str, Any], PlanBaselineFacts]:
    """The workspace's comparison summary with the plan's provenance and the incremental directory entries not yet
    registered by the workspace.

    ``registered_resource_keys`` is the workspace's newly built exclusive set; out-of-scope live keys are added
    in place before filtering baseline frozen entries.
    """
    provenance = build_plan_provenance(read.history, algorithm=read.algorithm)
    if read.resolved is None:
        return _unavailable(), PlanBaselineFacts(provenance, [])
    _, base_ref, base_entry = read.resolved
    data = _available_envelope(scope, read.history, base_entry, base_ref, read.total)
    out_of_scope_entries = row_resource_entries(read.out_of_scope_after_rows) if read.out_of_scope_after_rows else []
    registered_resource_keys.update((item["kind"], item["ref"]) for item in out_of_scope_entries)
    frozen_entries = row_frozen_resource_entries(read.before_rows, registered_resource_keys)
    return data, PlanBaselineFacts(provenance, out_of_scope_entries + frozen_entries)


def _page(total: int, page: int, size: int) -> Dict[str, Any]:
    """The detail page of ``total`` compared operations; a page beyond them is rejected."""
    pages = page_count(total, size)
    if page > pages:
        raise WorkbenchCommandRejected("invalid_input", "原安排对比页码超出范围，请刷新后重试。", 400)
    return {"number": page, "size": size, "total": total, "pages": pages, "has_more": page < pages}


@dataclass(frozen=True)
class PlanBaselinePageLoad:
    """One detail page of the comparison read inside the snapshot: the page's rejoined pairs and each version's
    occupancy and paused-remainder efforts of those rows; ``project`` builds the page without SQL."""

    scope: PlanReadScope
    history: Dict[str, Any]
    resolved: Optional[Tuple[int, str, SchedulePlanResolution]]
    page_dto: Dict[str, Any]
    total: int
    pairs: List[_Pair]
    before_occupancy: VersionOccupancy
    after_occupancy: VersionOccupancy
    before_efforts: Optional[HistoryDocuments]
    after_efforts: Optional[HistoryDocuments]

    def project(self) -> Dict[str, Any]:
        if self.resolved is None:
            return dict(_unavailable(), page=self.page_dto)
        _, base_ref, base_entry = self.resolved
        data = _available_envelope(self.scope, self.history, base_entry, base_ref, self.total)
        if not self.pairs:
            return dict(data, page=self.page_dto)
        items = _items(self.scope, self, base_ref)
        return dict(data, items=items, items_complete=len(items) == self.total, page=self.page_dto)


def load_plan_baseline_page(
    *,
    entry: SchedulePlanResolution,
    scope: PlanReadScope,
    context: PlanReadContext,
    page: int,
    size: int,
) -> PlanBaselinePageLoad:
    """``operation_ref ASC`` pagination is pushed into SQLite and only the requested page's rows are rejoined, their
    occupancy and efforts read for the projection."""
    resolution = resolve_plan_baseline(entry, context)
    if resolution.resolved is None:
        return PlanBaselinePageLoad(
            scope,
            resolution.history,
            None,
            _page(0, page, size),
            0,
            [],
            EMPTY_VERSION_OCCUPANCY,
            EMPTY_VERSION_OCCUPANCY,
            None,
            None,
        )
    base_version = resolution.resolved[0]
    base_extra_ops = context.frozen_window_ops(base_version, scope.window)
    selected_extra_ops = context.frozen_window_ops(entry.version, scope.window)
    total, paged_refs, before_by_op, after_by_op = context.repo.page_baseline_pairs(
        base_version=base_version,
        selected_version=entry.version,
        window=scope.window,
        offset=(page - 1) * size,
        limit=size,
        base_extra_ops=base_extra_ops,
        selected_extra_ops=selected_extra_ops,
    )
    page_dto = _page(total, page, size)
    pairs = [
        _Pair(
            op_ref,
            old,
            new,
            _in_scope(old, scope.window, base_extra_ops),
            _in_scope(new, scope.window, selected_extra_ops),
        )
        for op_ref in paged_refs
        for old, new in ((before_by_op.get(op_ref), after_by_op.get(op_ref)),)
    ]
    before_rows = [pair.before for pair in pairs if pair.before is not None]
    after_rows = [pair.after for pair in pairs if pair.after is not None]
    out_of_scope_rows = [pair.after for pair in pairs if pair.after is not None and not pair.after_in_scope]
    before_occupancy = context.version_occupancy(base_version, before_rows)
    after_occupancy = context.version_occupancy(entry.version, after_rows)
    return PlanBaselinePageLoad(
        scope,
        resolution.history,
        resolution.resolved,
        page_dto,
        total,
        pairs,
        before_occupancy,
        after_occupancy,
        context.paused_remainder_efforts(base_version, before_rows),
        context.paused_remainder_efforts(entry.version, out_of_scope_rows),
    )
