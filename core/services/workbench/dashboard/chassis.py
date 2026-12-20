"""Version-invariant shared dashboard plan chassis and decoupled lightweight board cache payloads."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, FrozenSet, List, Mapping, NamedTuple, Optional, Sequence, Set, Tuple

from core.infrastructure.connection_guards import query_only
from core.models.enums import DueState
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_dashboard import CATEGORIES, MAX_FACT_ROWS, DashboardAnalysisQuery, bounded
from core.services.material.stage_availability import MaterialReadiness
from core.services.workbench.execution.ledger import ExecutionLedgerService
from core.services.workbench.facts.resource_pressure import pressure_summary
from core.services.workbench.facts.source_revisions import dashboard_analysis_source_keys
from core.shared.local_datetime import datetime_to_us
from data.repositories.workbench_dashboard_repo import WorkbenchDashboardRepository
from data.repositories.workbench_dashboard_source_repo import DashboardSourceRepository

from .analysis_projection import project_dashboard_analysis_from_chassis, project_resources
from .calendar_capture import DashboardResourceDays
from .catalogs import candidate_catalog
from .compact_rows import (
    CompactBoardExecution,
    CompactDowntimeHits,
    DashboardListEntry,
    DashboardTask,
    compact_downtime_response,
    compact_execution_facts,
    compact_tasks_and_planned,
    make_string_interner,
    task_actual_dicts,
    task_external_row,
)
from .downtime import is_downtime_assessed, stored_time
from .execution import evaluate_actual_operation
from .external import load_external_from_plan
from .external_handling import external_identities, handling_counts
from .facts import DashboardFacts, source_issue
from .policy import mapped_anchors, read_stored
from .projection import category, delivery_category_summary

BASE_SOURCE_KEYS: Tuple[str, ...] = dashboard_analysis_source_keys("overview")
_CHASSIS_EPOCH = datetime(1970, 1, 1, 0, 0, 0)
_ANCHOR_COLUMN_BY_CATEGORY = {
    "delivery": "batch_ref",
    "material": "batch_ref",
    "actual": "task_ref",
    "downtime": "task_ref",
    "external": "outsourcing_ref",
}


def stored_by_anchor_map(identities: Mapping[str, Dict[str, Any]]) -> Dict[Tuple[str, str], Dict[str, Any]]:
    return {
        (ident["category"], ident[_ANCHOR_COLUMN_BY_CATEGORY[ident["category"]]]): ident
        for ident in identities.values()
    }


@dataclass(frozen=True)
class DashboardPlanChassis:
    """Version-invariant official-plan chassis shared by dashboard list and all analysis sections.

    Retains only compact immutable task tuples, integer-index secondary maps, and ``DashboardResourceDays``
    (zero SQLite connections, locks, or mutable measurement caches)."""

    base_revisions: Dict[str, int]
    plan_state: str
    plan: Optional[Dict[str, Any]]
    item_plan_ref: Optional[str]
    plan_issues: Tuple[Dict[str, Any], ...]
    tasks: Tuple[DashboardTask, ...]
    planned_tasks: Tuple[DashboardTask, ...]
    planned_basis_count: int
    version_batches: Dict[str, Dict[str, Any]]
    schedule_rows_by_batch: Dict[str, Tuple[int, ...]]
    delivery_items: List[Dict[str, Any]]
    delivery: Optional[Dict[str, Any]]
    analysis_batch_refs: Dict[str, str]
    plan_batch_refs: FrozenSet[str]
    first_machine_task_index_by_batch_ref: Dict[str, int]
    machine_by_id: Dict[str, Dict[str, Any]]
    machine_downtimes: List[Dict[str, Any]]
    downtime_recorded_at: Dict[int, str]
    machine_downtime_revisions: Dict[str, str]
    downtime_hits: Optional[CompactDowntimeHits]
    downtime_overlap_indices: Tuple[int, ...]
    downtime_overlap_count: int
    downtime_total: int
    analysis_machines: Dict[str, Tuple[str, str]]
    batches: List[Dict[str, Any]]
    pending_batches: List[Dict[str, Any]]
    time_scope: Optional[Dict[str, Any]]
    pressure_issues: List[Dict[str, Any]]
    resources: List[Dict[str, Any]]
    resource_by_ref: Dict[str, Dict[str, Any]]
    resource_common: Optional[Dict[str, Any]]
    pressure: Dict[str, Any]
    resource_day_count: int
    resource_days_store: Optional[DashboardResourceDays]

    def resource_days(self, kind: str, ref: str, low: int, high: int) -> List[Dict[str, Any]]:
        assert self.resource_days_store is not None
        return self.resource_days_store.resource_days(kind, ref, low, high)

    def recorded_downtime_time(self, row: Mapping[str, Any]) -> str:
        cached = self.downtime_recorded_at.get(row["id"])
        if cached is not None:
            return cached
        return stored_time(row["created_at"])


def capture_plan_chassis_facts(conn) -> DashboardFacts:
    """Read time-independent plan chassis facts inside a caller-owned SQLite read snapshot."""
    return DashboardFacts(conn, _CHASSIS_EPOCH).load(
        include_candidates=False,
        include_execution=False,
        include_downtime_revisions=True,
        include_planned_basis=True,
    )


def build_plan_chassis(facts: DashboardFacts, base_revisions: Dict[str, int]) -> DashboardPlanChassis:
    """Materialize delivery, pressure resources and downtime hits outside SQLite into a compact frozen chassis."""
    batches = facts.raw["Batches"]
    pending_batches = facts.pending_batches()
    if facts.plan_state != "loaded":
        return DashboardPlanChassis(
            base_revisions=dict(base_revisions),
            plan_state=facts.plan_state,
            plan=None,
            item_plan_ref=None,
            plan_issues=tuple(facts.plan_issues),
            tasks=(),
            planned_tasks=(),
            planned_basis_count=0,
            version_batches={},
            schedule_rows_by_batch={},
            delivery_items=[],
            delivery=None,
            analysis_batch_refs={},
            plan_batch_refs=frozenset(),
            first_machine_task_index_by_batch_ref={},
            machine_by_id={},
            machine_downtimes=[],
            downtime_recorded_at={},
            machine_downtime_revisions={},
            downtime_hits=None,
            downtime_overlap_indices=(),
            downtime_overlap_count=0,
            downtime_total=0,
            analysis_machines={},
            batches=batches,
            pending_batches=pending_batches,
            time_scope=None,
            pressure_issues=[],
            resources=[],
            resource_by_ref={},
            resource_common=None,
            pressure=pressure_summary((), zero_capacity_resources=0, work_available=False),
            resource_day_count=0,
            resource_days_store=None,
        )

    intern = make_string_interner()
    delivery_view = facts.delivery
    delivery_items = facts.delivery_items
    scope = facts.pressure["time_scope"]
    resources, resource_common, pressure = project_resources(facts, scope)
    metrics = facts.pressure_metrics
    assert metrics is not None
    compact_tasks, compact_planned = compact_tasks_and_planned(
        facts.tasks, facts.task_rows, facts.planned_tasks, facts.planned_task_rows, intern
    )
    resource_days_store = metrics.to_resource_days(intern=intern)

    raw_hits = facts.downtime_hits()
    downtime_task_indices = tuple(
        idx for idx, raw in enumerate(facts.task_rows) if is_downtime_assessed(raw, facts.exited_tasks)
    )
    compact_hits = CompactDowntimeHits(
        task_indices=downtime_task_indices,
        response=compact_downtime_response(raw_hits.response),
    )
    overlap_indices = tuple(
        idx
        for idx, overlap in enumerate(compact_hits.response.task_overlaps)
        if overlap.union_overlap_us > 0
    )

    analysis_batch_refs = facts.raw["analysis_batch_refs"]
    first_machine_task: Dict[str, int] = {}
    batch_indices: Dict[str, List[int]] = defaultdict(list)
    for index, task in enumerate(compact_tasks):
        batch_indices[task.batch_id].append(index)
        if task.source == "internal" and task.machine_ref:
            batch_ref = analysis_batch_refs[task.batch_id]
            first_machine_task.setdefault(batch_ref, index)
    schedule_rows_by_batch = {batch_id: tuple(indices) for batch_id, indices in batch_indices.items()}

    machine_downtimes = facts.raw["MachineDowntimes"]
    downtime_recorded_at = {row["id"]: stored_time(row["created_at"]) for row in machine_downtimes}
    return DashboardPlanChassis(
        base_revisions=dict(base_revisions),
        plan_state="loaded",
        plan=facts.plan,
        item_plan_ref=facts.item_plan_ref,
        plan_issues=tuple(facts.plan_issues),
        tasks=compact_tasks,
        planned_tasks=compact_planned,
        planned_basis_count=len(compact_planned),
        version_batches=facts.raw["version_batches"],
        schedule_rows_by_batch=schedule_rows_by_batch,
        delivery_items=delivery_items,
        delivery=delivery_view,
        analysis_batch_refs=analysis_batch_refs,
        plan_batch_refs=frozenset(analysis_batch_refs.values()),
        first_machine_task_index_by_batch_ref=first_machine_task,
        machine_by_id={row["machine_id"]: row for row in facts.raw["Machines"]},
        machine_downtimes=machine_downtimes,
        downtime_recorded_at=downtime_recorded_at,
        machine_downtime_revisions=facts.raw["machine_downtime_revisions"],
        downtime_hits=compact_hits,
        downtime_overlap_indices=overlap_indices,
        downtime_overlap_count=compact_hits.response.overlapped_task_count,
        downtime_total=facts.downtime_total,
        analysis_machines=facts.analysis_machines,
        batches=batches,
        pending_batches=pending_batches,
        time_scope=scope,
        pressure_issues=facts.pressure["issues"],
        resources=resources,
        resource_by_ref={row["resource_ref"]: row for row in resources},
        resource_common=resource_common,
        pressure=pressure,
        resource_day_count=resource_days_store.day_count,
        resource_days_store=resource_days_store,
    )


class BoardCaptureInputs(NamedTuple):
    """Pure SQL-capture inputs decoupled from ``DashboardPlanChassis`` for cached and fallback paths."""

    plan_state: str
    planned_eval_tasks: Sequence[Tuple[str, str, int]]
    batches: List[Dict[str, Any]]
    analysis_batch_refs: Dict[str, str]
    external_planned_rows: List[Dict[str, Any]]
    delivery_anchor_refs: Sequence[str]
    downtime_anchor_refs: Sequence[str]


@dataclass(frozen=True)
class DashboardBoardCapture:
    """Raw facts captured inside Step 2's read snapshot (paired with a matching ``DashboardPlanChassis`` outside SQLite)."""

    revisions: Dict[str, int]
    as_of: datetime
    as_of_text: str
    candidates: Dict[str, Any]
    stored: Dict[str, Dict[str, Any]]
    identities: Dict[str, Dict[str, Any]]
    stored_by_anchor: Dict[Tuple[str, str], Dict[str, Any]]
    execution_facts: Optional[Dict[str, Any]]
    material_over_limit: bool
    material_selected: List[Tuple[Dict[str, Any], Dict[str, Any]]]
    material_availability: Optional[MaterialReadiness]
    material_by_id: Dict[str, Dict[str, Any]]
    material_unknown: int
    external_summary: Dict[str, Any]
    external_receipts: Dict[str, Dict[str, Any]]
    external_identities: Dict[str, Dict[str, Any]]
    extra_mappings: Dict[str, Dict[str, Dict[str, Any]]]


@dataclass(frozen=True)
class DashboardBoard:
    """Cached lightweight dashboard board decoupled from ``DashboardPlanChassis``."""

    revisions: Dict[str, int]
    plan_source_revisions: Dict[str, int]
    as_of: datetime
    as_of_text: str
    categories: Dict[str, Dict[str, Any]]
    candidate_catalog: Dict[str, Any]
    entries: Tuple[DashboardListEntry, ...]
    analysis: Optional[Dict[str, Any]]
    analysis_error: Optional[str]
    analysis_error_5xx: bool
    execution_facts: Optional[CompactBoardExecution]
    material_selected: List[Tuple[Dict[str, Any], Dict[str, Any]]]
    material_availability: Optional[MaterialReadiness]
    material_by_id: Dict[str, Dict[str, Any]]
    external_receipts: Dict[str, Dict[str, Any]]


def _capture_board_materials(source_repo: DashboardSourceRepository, batches, handled_refs, day: str):
    over_limit = (
        source_repo.count_rows("BatchMaterials") > MAX_FACT_ROWS
        or source_repo.count_rows("BatchMaterialArrivals") > MAX_FACT_ROWS
    )
    if over_limit:
        return True, [], None, {}, 0
    req_rows = source_repo.table("BatchMaterials")
    arr_rows = source_repo.table("BatchMaterialArrivals")
    availability = MaterialReadiness(requirements=req_rows, arrivals=arr_rows)
    selected: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    unknown = 0
    for batch in batches:
        diagnosis = availability.readiness_diagnostics(batch, day)
        status = diagnosis["status"]
        if status is None:
            unknown += 1
        if status != "yes" or batch["ref"] in handled_refs:
            selected.append((batch, diagnosis))
    referenced_ids = [
        req["material_id"]
        for batch, _diag in selected
        for req in availability.requirements[batch["batch_id"]]
    ]
    mat_rows = source_repo.rows_in("Materials", "material_id", referenced_ids)
    return False, selected, availability, {row["material_id"]: row for row in mat_rows}, unknown


def _capture_dashboard_board(
    conn,
    inputs: BoardCaptureInputs,
    as_of: datetime,
    revisions: Dict[str, int],
) -> DashboardBoardCapture:
    dashboard_repo = WorkbenchDashboardRepository(conn)
    source_repo = DashboardSourceRepository(conn)
    with query_only(conn):
        stored, identities = read_stored(dashboard_repo)
        stored_by_anchor = stored_by_anchor_map(identities)
        candidates = candidate_catalog(conn)

        now_us = datetime_to_us(as_of)
        execution_facts: Optional[Dict[str, Any]] = None
        missing_actual: List[str] = []
        if inputs.plan_state == "loaded" and inputs.planned_eval_tasks:
            reported_ops = source_repo.active_reported_operation_refs()
            target_op_refs: List[str] = []
            for op_ref, task_ref, start_us in inputs.planned_eval_tasks:
                in_stored = ("actual", task_ref) in stored_by_anchor
                needs_eval = start_us <= now_us or op_ref in reported_ops
                if needs_eval or in_stored:
                    target_op_refs.append(op_ref)
                    if needs_eval and not in_stored:
                        missing_actual.append(task_ref)
            if target_op_refs:
                ledger = ExecutionLedgerService(conn, current_plan_provider=None)
                with ledger.read_snapshot() as scope:
                    execution_facts = ledger.load(scope, target_op_refs, include_history=False)

        handled_material_refs = {
            ident["batch_ref"] for ident in identities.values() if ident["category"] == "material"
        }
        (
            material_over_limit,
            material_selected,
            material_availability,
            material_by_id,
            material_unknown,
        ) = _capture_board_materials(source_repo, inputs.batches, handled_material_refs, as_of.date().isoformat())

        external_summary, external_receipts = load_external_from_plan(
            conn,
            as_of,
            plan_state=inputs.plan_state,
            analysis_batch_refs=inputs.analysis_batch_refs,
            planned_task_rows=inputs.external_planned_rows,
        )
        ext_identities = external_identities(dashboard_repo, external_receipts, stored_by_anchor)

        missing_delivery = [
            ref for ref in inputs.delivery_anchor_refs if ("delivery", ref) not in stored_by_anchor
        ]
        missing_downtime = [
            ref for ref in inputs.downtime_anchor_refs if ("downtime", ref) not in stored_by_anchor
        ]
        missing_material = [
            batch["ref"]
            for batch, diag in material_selected
            if diag["status"] != "yes" and ("material", batch["ref"]) not in stored_by_anchor
        ]
        extra_mappings = {
            cat_name: dashboard_repo.mappings(cat_name, refs)
            for cat_name, refs in (
                ("delivery", missing_delivery),
                ("downtime", missing_downtime),
                ("actual", missing_actual),
                ("material", missing_material),
            )
        }

    return DashboardBoardCapture(
        revisions=dict(revisions),
        as_of=as_of,
        as_of_text=as_of.isoformat(timespec="seconds"),
        candidates=candidates,
        stored=stored,
        identities=identities,
        stored_by_anchor=stored_by_anchor,
        execution_facts=execution_facts,
        material_over_limit=material_over_limit,
        material_selected=material_selected,
        material_availability=material_availability,
        material_by_id=material_by_id,
        material_unknown=material_unknown,
        external_summary=external_summary,
        external_receipts=external_receipts,
        external_identities=ext_identities,
        extra_mappings=extra_mappings,
    )


def capture_dashboard_board(
    conn,
    chassis: DashboardPlanChassis,
    as_of: datetime,
    revisions: Dict[str, int],
) -> DashboardBoardCapture:
    """Read board-specific facts inside Step 2's SQLite read snapshot against a matched ``chassis``."""
    downtime_refs = (
        [chassis.tasks[chassis.downtime_hits.task_indices[idx]].task_ref for idx in chassis.downtime_overlap_indices]
        if chassis.downtime_hits is not None
        else ()
    )
    inputs = BoardCaptureInputs(
        plan_state=chassis.plan_state,
        planned_eval_tasks=[(task.operation_ref, task.task_ref, task.start_us) for task in chassis.planned_tasks],
        batches=chassis.batches,
        analysis_batch_refs=chassis.analysis_batch_refs,
        external_planned_rows=[task_external_row(task) for task in chassis.planned_tasks if task.source == "external"],
        delivery_anchor_refs=[row["batch_ref"] for row in chassis.delivery_items if row["is_overdue"] is True],
        downtime_anchor_refs=downtime_refs,
    )
    return _capture_dashboard_board(conn, inputs, as_of, revisions)


def capture_dashboard_board_from_facts(
    conn,
    facts: DashboardFacts,
    as_of: datetime,
    revisions: Dict[str, int],
) -> DashboardBoardCapture:
    """Read board-specific facts inside the same SQLite snapshot as raw ``DashboardFacts`` without Go IPC."""
    loaded = facts.plan_state == "loaded"
    inputs = BoardCaptureInputs(
        plan_state=facts.plan_state,
        planned_eval_tasks=(
            [(task["operation_ref"], task["task_ref"], raw["start_us"]) for task, raw in zip(facts.planned_tasks, facts.planned_task_rows)]
            if loaded
            else ()
        ),
        batches=facts.raw["Batches"],
        analysis_batch_refs=facts.raw["analysis_batch_refs"] if loaded else {},
        external_planned_rows=[raw for raw in facts.planned_task_rows if raw["source"] == "external"] if loaded else [],
        delivery_anchor_refs=facts.delivery_batch_refs,
        downtime_anchor_refs=(
            [raw["task_ref"] for raw in facts.task_rows if is_downtime_assessed(raw, facts.exited_tasks)]
            if loaded
            else ()
        ),
    )
    return _capture_dashboard_board(conn, inputs, as_of, revisions)


def _finalize_category_summary(
    name: str,
    summary: Dict[str, Any],
    *,
    known_risk_count: int,
    gaps: List[Dict[str, Any]],
    handled_rows: List[Dict[str, Any]],
) -> Dict[str, Any]:
    out = dict(summary)
    out["known_risk_count"] = known_risk_count
    known = name != "candidate" and out["state"] in ("loaded", "no_data") and not out["unknown_count"]
    out["risk_count"] = known_risk_count if known else None
    out["evaluation_gaps"] = gaps
    out.update(handling_counts(handled_rows))
    return out


def _collect_delivery(
    chassis: DashboardPlanChassis,
    capture: DashboardBoardCapture,
    entries: List[DashboardListEntry],
    seen_stored: Set[str],
    handled_rows: List[Dict[str, Any]],
) -> Dict[str, Any]:
    known, gaps = 0, []
    unhandled: List[Tuple[int, str, str]] = []
    for idx, row in enumerate(chassis.delivery_items):
        active = row["is_overdue"]
        unspecified = row["due_state"] == DueState.UNSPECIFIED.value
        subject = row["batch_id"] + " · " + (row["part_label"] or "未填写名称")
        if active is True:
            known += 1
        elif active is None and not unspecified:
            gaps.append({
                "source_ref": row["batch_ref"],
                "subject": subject,
                "code": "delivery_unknown",
                "message": "交期或排产数据不够，还判断不了。",
            })
        saved_ident = capture.stored_by_anchor.get(("delivery", row["batch_ref"]))
        if saved_ident is not None:
            ref = saved_ident["item_ref"]
            seen_stored.add(ref)
            saved = capture.stored[ref]
            entries.append(
                DashboardListEntry(ref, "delivery", subject, saved["handling"], saved, row["batch_ref"], "current", idx)
            )
        elif active is True:
            unhandled.append((idx, row["batch_ref"], subject))
    if unhandled:
        extra = mapped_anchors(capture.extra_mappings["delivery"], [ref for _, ref, _ in unhandled])
        for idx, batch_ref, subject in unhandled:
            ident = extra[batch_ref]
            entries.append(
                DashboardListEntry(ident["item_ref"], "delivery", subject, None, None, batch_ref, "current", idx)
            )
    return _finalize_category_summary(
        "delivery",
        delivery_category_summary(chassis.plan_state, chassis.plan_issues, chassis.delivery_items, chassis.delivery),
        known_risk_count=known,
        gaps=gaps,
        handled_rows=handled_rows,
    )


def _collect_actual(
    chassis: DashboardPlanChassis,
    capture: DashboardBoardCapture,
    entries: List[DashboardListEntry],
    seen_stored: Set[str],
    handled_rows: List[Dict[str, Any]],
) -> Tuple[Dict[str, Any], Set[str]]:
    known = unknown = 0
    gaps: List[Dict[str, Any]] = []
    listed_ops: Set[str] = set()
    unhandled: List[Tuple[int, str, str, str]] = []
    now_us = datetime_to_us(capture.as_of)
    execution_facts = capture.execution_facts
    active_reports = execution_facts["active_reports"] if execution_facts is not None else {}
    assessed_total = len(chassis.planned_tasks) if chassis.plan_state == "loaded" else 0
    if chassis.plan_state == "loaded" and execution_facts is not None:
        plan_ref = chassis.item_plan_ref
        for idx, task in enumerate(chassis.planned_tasks):
            op_ref = task.operation_ref
            if active_reports.get(op_ref):
                ev = evaluate_actual_operation(
                    execution_facts, capture.as_of, *task_actual_dicts(task, plan_ref)
                )
                active, gap = ev.active, ev.gap
                if active is True:
                    known += 1
                elif active is None:
                    unknown += 1
                if gap is not None:
                    gaps.append(gap)
            else:
                active = task.start_us <= now_us
                if active:
                    known += 1
            saved_ident = capture.stored_by_anchor.get(("actual", task.task_ref))
            if saved_ident is not None:
                ref = saved_ident["item_ref"]
                seen_stored.add(ref)
                saved = capture.stored[ref]
                subject = task.batch_id + " · " + task.process_label
                listed_ops.add(op_ref)
                entries.append(
                    DashboardListEntry(ref, "actual", subject, saved["handling"], saved, task.task_ref, "current", idx)
                )
            elif active is True:
                subject = task.batch_id + " · " + task.process_label
                listed_ops.add(op_ref)
                unhandled.append((idx, task.task_ref, op_ref, subject))
    if unhandled:
        extra = mapped_anchors(capture.extra_mappings["actual"], [task_ref for _, task_ref, _, _ in unhandled])
        for idx, task_ref, _op_ref, subject in unhandled:
            ident = extra[task_ref]
            entries.append(
                DashboardListEntry(ident["item_ref"], "actual", subject, None, None, task_ref, "current", idx)
            )
    base = (
        category(chassis.plan_state, issues=list(chassis.plan_issues))
        if chassis.plan_state != "loaded"
        else category("loaded" if assessed_total else "no_data", assessed=assessed_total - unknown, unknown=unknown)
    )
    return _finalize_category_summary("actual", base, known_risk_count=known, gaps=gaps, handled_rows=handled_rows), listed_ops


def _collect_downtime(
    chassis: DashboardPlanChassis,
    capture: DashboardBoardCapture,
    entries: List[DashboardListEntry],
    seen_stored: Set[str],
    handled_rows: List[Dict[str, Any]],
) -> Dict[str, Any]:
    known = unknown = assessed_total = 0
    gaps: List[Dict[str, Any]] = []
    unhandled: List[Tuple[int, str, str]] = []
    if chassis.plan_state == "loaded" and chassis.downtime_hits is not None:
        hits = chassis.downtime_hits
        assessed_total = len(hits.task_indices)
        machine_by_id = chassis.machine_by_id
        for idx, (task_idx, overlap) in enumerate(zip(hits.task_indices, hits.response.task_overlaps)):
            task = chassis.tasks[task_idx]
            bad = task.machine_id not in machine_by_id
            has_overlap = overlap.union_overlap_us > 0
            unknown += bad
            if has_overlap:
                known += 1
            elif bad:
                gaps.append({
                    "source_ref": task.task_ref,
                    "subject": task.batch_id + " · " + task.process_label,
                    "code": "downtime_unknown",
                    "message": "停机记录或设备资料填得不对，还判断不了。",
                })
            saved_ident = capture.stored_by_anchor.get(("downtime", task.task_ref))
            if saved_ident is not None:
                ref = saved_ident["item_ref"]
                seen_stored.add(ref)
                saved = capture.stored[ref]
                subject = task.batch_id + " · " + task.process_label
                entries.append(
                    DashboardListEntry(ref, "downtime", subject, saved["handling"], saved, task.task_ref, "current", idx)
                )
            elif has_overlap:
                unhandled.append((idx, task.task_ref, task.batch_id + " · " + task.process_label))
    if unhandled:
        extra = mapped_anchors(capture.extra_mappings["downtime"], [task_ref for _, task_ref, _ in unhandled])
        for idx, task_ref, subject in unhandled:
            ident = extra[task_ref]
            entries.append(
                DashboardListEntry(ident["item_ref"], "downtime", subject, None, None, task_ref, "current", idx)
            )
    base = (
        category(chassis.plan_state, issues=list(chassis.plan_issues))
        if chassis.plan_state != "loaded"
        else category("loaded" if assessed_total else "no_data", assessed=assessed_total - unknown, unknown=unknown)
    )
    return _finalize_category_summary("downtime", base, known_risk_count=known, gaps=gaps, handled_rows=handled_rows)


def _collect_material(
    chassis: DashboardPlanChassis,
    capture: DashboardBoardCapture,
    entries: List[DashboardListEntry],
    seen_stored: Set[str],
    handled_rows: List[Dict[str, Any]],
) -> Dict[str, Any]:
    known, gaps = 0, []
    unhandled: List[Tuple[int, str, str]] = []
    if capture.material_over_limit:
        base = category(
            "unavailable",
            issues=[
                source_issue(
                    "material_fact_limit",
                    "全库物料需求或到料记录超过值班台单次评估上限，未截断或改报零风险；请切到「影响分析」按页查看待排批次，或到「批次管理」筛选核对。",
                )
            ],
        )
    else:
        availability = capture.material_availability
        assert availability is not None
        for idx, (batch, diagnosis) in enumerate(capture.material_selected):
            status = diagnosis["status"]
            label = batch["part_name"] if type(batch["part_name"]) is str else "未填写名称"
            subject = batch["batch_id"] + " · " + label
            if status is None:
                active = None
                gaps.append({
                    "source_ref": batch["ref"],
                    "subject": subject,
                    "code": "readiness_unknown",
                    "message": "齐套数据读不完整，算不出缺多少，也不能当作齐套。",
                })
            else:
                active = bool(availability.reasons_from_diagnostics(batch, diagnosis))
                if active:
                    known += 1
            saved_ident = capture.stored_by_anchor.get(("material", batch["ref"]))
            if saved_ident is not None:
                ref = saved_ident["item_ref"]
                seen_stored.add(ref)
                saved = capture.stored[ref]
                entries.append(
                    DashboardListEntry(ref, "material", subject, saved["handling"], saved, batch["ref"], "current", idx)
                )
            elif active is True:
                unhandled.append((idx, batch["ref"], subject))
        if unhandled:
            extra = mapped_anchors(capture.extra_mappings["material"], [ref for _, ref, _ in unhandled])
            for idx, batch_ref, subject in unhandled:
                ident = extra[batch_ref]
                entries.append(
                    DashboardListEntry(ident["item_ref"], "material", subject, None, None, batch_ref, "current", idx)
                )
        base = category(
            "loaded" if chassis.batches else "no_data",
            assessed=len(chassis.batches) - capture.material_unknown,
            unknown=capture.material_unknown,
        )
    return _finalize_category_summary("material", base, known_risk_count=known, gaps=gaps, handled_rows=handled_rows)


def _collect_external(
    capture: DashboardBoardCapture,
    entries: List[DashboardListEntry],
    handled_rows: List[Dict[str, Any]],
) -> Dict[str, Any]:
    external_entries: List[DashboardListEntry] = []
    for outsourcing_ref, receipt_entry in capture.external_receipts.items():
        mapped = capture.external_identities.get(outsourcing_ref)
        if mapped is None:
            continue
        saved = capture.stored.get(mapped["item_ref"])
        gap_row = receipt_entry["source_gap"]
        header = receipt_entry["header"]
        label = header["origin"]["batch"]["business_code"]
        operations = " / ".join(row["business_code"] for row in header["origin"]["operations"])
        subject = label + " · " + operations
        handling = saved["handling"] if saved is not None else None
        source_state = "not_currently_evaluated" if gap_row is not None else "current"
        external_entries.append(
            DashboardListEntry(
                mapped["item_ref"],
                "external",
                subject,
                handling,
                saved,
                outsourcing_ref,
                source_state,
                outsourcing_ref,
            )
        )
    bounded(external_entries)
    entries.extend(external_entries)
    return {**capture.external_summary, **handling_counts(handled_rows)}


def build_dashboard_board(
    capture: DashboardBoardCapture,
    chassis: DashboardPlanChassis,
) -> DashboardBoard:
    """Project lightweight category summaries, candidate entries and overview analysis outside SQLite."""
    handled_by_category: Dict[str, List[Dict[str, Any]]] = {name: [] for name in CATEGORIES}
    for row in capture.stored.values():
        if row["category"] in handled_by_category:
            handled_by_category[row["category"]].append(row)

    entries: List[DashboardListEntry] = []
    seen_stored: Set[str] = set()
    categories: Dict[str, Dict[str, Any]] = {}
    categories["delivery"] = _collect_delivery(chassis, capture, entries, seen_stored, handled_by_category["delivery"])
    categories["actual"], listed_actual_ops = _collect_actual(
        chassis, capture, entries, seen_stored, handled_by_category["actual"]
    )
    categories["downtime"] = _collect_downtime(chassis, capture, entries, seen_stored, handled_by_category["downtime"])
    categories["material"] = _collect_material(chassis, capture, entries, seen_stored, handled_by_category["material"])

    for ref, saved in capture.stored.items():
        if ref in seen_stored or saved["category"] == "external":
            continue
        ident = capture.identities[ref]
        anchor = ident[_ANCHOR_COLUMN_BY_CATEGORY[saved["category"]]]
        entries.append(
            DashboardListEntry(
                ref,
                saved["category"],
                saved["origin"]["subject"],
                saved["handling"],
                saved,
                anchor,
                "not_currently_evaluated",
                None,
            )
        )

    categories["external"] = _collect_external(capture, entries, handled_by_category["external"])
    candidate_summary = category(capture.candidates["state"], issues=capture.candidates["issues"])
    candidate_summary.update(
        kind="directory_not_risk",
        run_count=capture.candidates["run_count"],
        entry={"view": "analysis", "target": "/api/workbench/v1/scheduling/runs", "enabled": True},
    )
    categories["candidate"] = _finalize_category_summary(
        "candidate",
        candidate_summary,
        known_risk_count=0,
        gaps=[],
        handled_rows=handled_by_category["candidate"],
    )

    analysis: Optional[Dict[str, Any]] = None
    analysis_error: Optional[str] = None
    analysis_error_5xx = False
    try:
        analysis = project_dashboard_analysis_from_chassis(
            chassis, query=DashboardAnalysisQuery("overview"), as_of=capture.as_of
        )
    except WorkbenchCommandRejected as exc:
        analysis_error = str(exc)
        analysis_error_5xx = exc.status >= 500

    return DashboardBoard(
        revisions=capture.revisions,
        plan_source_revisions=dict(chassis.base_revisions),
        as_of=capture.as_of,
        as_of_text=capture.as_of_text,
        categories={name: categories[name] for name in CATEGORIES},
        candidate_catalog=capture.candidates,
        entries=tuple(entries),
        analysis=analysis,
        analysis_error=analysis_error,
        analysis_error_5xx=analysis_error_5xx,
        execution_facts=compact_execution_facts(capture.execution_facts, frozenset(listed_actual_ops)),
        material_selected=capture.material_selected,
        material_availability=capture.material_availability if capture.material_selected else None,
        material_by_id=capture.material_by_id,
        external_receipts=capture.external_receipts,
    )
