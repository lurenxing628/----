"""Version-invariant shared dashboard plan chassis and decoupled lightweight board cache payloads."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, FrozenSet, List, Mapping, NamedTuple, Optional, Sequence, Set, Tuple

from core.infrastructure.connection_guards import query_only
from core.models.enums import DueState
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_dashboard import CATEGORIES, DashboardAnalysisQuery, bounded
from core.services.workbench.execution.ledger import ExecutionLedgerService
from core.services.workbench.facts.resource_frames import UnreadCalendar
from core.services.workbench.facts.resource_pressure import pressure_summary
from core.services.workbench.facts.source_revisions import dashboard_analysis_source_keys
from core.services.workbench.plan.delivery import OfficialDeliveryCache
from core.shared.local_datetime import datetime_to_us
from data.repositories.workbench_dashboard_repo import WorkbenchDashboardRepository
from data.repositories.workbench_dashboard_source_repo import DashboardSourceRepository

from .analysis_projection import project_dashboard_analysis_from_chassis, project_resources
from .catalogs import candidate_catalog
from .compact_rows import (
    CompactDowntimeHits,
    DashboardListEntry,
    DashboardTask,
    compact_downtime_response,
    compact_tasks_and_planned,
    make_int_interner,
    make_string_interner,
    task_external_row,
)
from .downtime import is_downtime_assessed, stored_time
from .execution import ActualRiskAssessment, evaluate_actual_operation
from .external import load_external_from_plan
from .external_handling import external_identities, handling_counts
from .facts import DashboardFacts, DashboardMaterialFacts, capture_dashboard_material, material_category_summary
from .policy import mapped_anchors, read_stored
from .projection import MaterialBatchFact, category, delivery_category_summary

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

    Retains only compact immutable task tuples and direct task-reference secondary maps
    (zero SQLite connections, locks, resident resource-day stores, or mutable measurement caches)."""

    base_revisions: Dict[str, int]
    plan_state: str
    plan: Optional[Dict[str, Any]]
    item_plan_ref: Optional[str]
    plan_issues: Tuple[Dict[str, Any], ...]
    tasks: Tuple[DashboardTask, ...]
    planned_tasks: Tuple[DashboardTask, ...]
    planned_basis_count: int
    version_batches: Dict[str, Dict[str, Any]]
    tasks_by_batch: Dict[str, Tuple[DashboardTask, ...]]
    delivery_items: List[Dict[str, Any]]
    delivery_summary: Optional[Dict[str, Any]]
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
    calendar_window: Optional[Tuple[datetime, datetime]]
    calendar_unread_reason: Optional[str]

    def recorded_downtime_time(self, row: Mapping[str, Any]) -> str:
        cached = self.downtime_recorded_at.get(row["id"])
        if cached is not None:
            return cached
        return stored_time(row["created_at"])


def capture_plan_chassis_facts(
    conn,
    *,
    delivery_cache: Optional[OfficialDeliveryCache] = None,
) -> DashboardFacts:
    """Read time-independent plan chassis facts inside a caller-owned SQLite read snapshot."""
    return DashboardFacts(conn, _CHASSIS_EPOCH, delivery_cache=delivery_cache).load(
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
            tasks_by_batch={},
            delivery_items=[],
            delivery_summary=None,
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
            calendar_window=None,
            calendar_unread_reason=None,
        )

    intern = make_string_interner()
    intern_int = make_int_interner()
    delivery_view = facts.delivery
    assert delivery_view is not None
    delivery_items = facts.delivery_items
    scope = facts.pressure["time_scope"]
    resources, resource_common, pressure = project_resources(facts, scope)
    metrics = facts.pressure_metrics
    assert metrics is not None
    compact_tasks, compact_planned = compact_tasks_and_planned(
        facts.tasks, facts.task_rows, facts.planned_tasks, facts.planned_task_rows, intern, intern_int
    )
    calendar_unread_reason = (
        metrics.calendar.issues[0]["code"] if isinstance(metrics.calendar, UnreadCalendar) else None
    )

    raw_hits = facts.downtime_hits()
    downtime_tasks = tuple(
        task for task, raw in zip(compact_tasks, facts.task_rows) if is_downtime_assessed(raw, facts.exited_tasks)
    )
    compact_hits = CompactDowntimeHits(
        tasks=downtime_tasks,
        response=compact_downtime_response(raw_hits.response),
    )
    overlap_indices = tuple(
        idx for idx, overlap in enumerate(compact_hits.response.task_overlaps) if overlap.union_overlap_us > 0
    )

    analysis_batch_refs = facts.raw["analysis_batch_refs"]
    first_machine_task: Dict[str, int] = {}
    batch_tasks: Dict[str, List[DashboardTask]] = defaultdict(list)
    for index, task in enumerate(compact_tasks):
        batch_tasks[task.batch_id].append(task)
        if task.source == "internal" and task.machine_ref:
            batch_ref = analysis_batch_refs[task.batch_id]
            first_machine_task.setdefault(batch_ref, index)
    tasks_by_batch = {batch_id: tuple(rows) for batch_id, rows in batch_tasks.items()}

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
        tasks_by_batch=tasks_by_batch,
        delivery_items=delivery_items,
        delivery_summary=delivery_view["summary"],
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
        resource_day_count=metrics.day_count,
        calendar_window=(metrics.start, metrics.end),
        calendar_unread_reason=calendar_unread_reason,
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
    material: DashboardMaterialFacts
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
    external_receipts: Dict[str, Dict[str, Any]]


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

        handled_material_refs = {ident["batch_ref"] for ident in identities.values() if ident["category"] == "material"}
        material = capture_dashboard_material(
            source_repo, inputs.batches, handled_material_refs, as_of.date().isoformat()
        )

        external_summary, external_receipts = load_external_from_plan(
            conn,
            as_of,
            plan_state=inputs.plan_state,
            analysis_batch_refs=inputs.analysis_batch_refs,
            planned_task_rows=inputs.external_planned_rows,
        )
        ext_identities = external_identities(dashboard_repo, external_receipts, stored_by_anchor)

        missing_delivery = [ref for ref in inputs.delivery_anchor_refs if ("delivery", ref) not in stored_by_anchor]
        missing_downtime = [ref for ref in inputs.downtime_anchor_refs if ("downtime", ref) not in stored_by_anchor]
        missing_material = [
            fact.batch_ref
            for fact in material.facts
            if fact.risk_active is True and ("material", fact.batch_ref) not in stored_by_anchor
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
        material=material,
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
        [chassis.downtime_hits.tasks[idx].task_ref for idx in chassis.downtime_overlap_indices]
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
            [
                (task["operation_ref"], task["task_ref"], raw["start_us"])
                for task, raw in zip(facts.planned_tasks, facts.planned_task_rows)
            ]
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
            gaps.append(
                {
                    "source_ref": row["batch_ref"],
                    "subject": subject,
                    "code": "delivery_unknown",
                    "message": "交期或排产数据不够，还判断不了。",
                }
            )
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
        delivery_category_summary(
            chassis.plan_state, chassis.plan_issues, chassis.delivery_items, chassis.delivery_summary
        ),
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
) -> Dict[str, Any]:
    known = unknown = 0
    gaps: List[Dict[str, Any]] = []
    unhandled: List[Tuple[int, str, str, ActualRiskAssessment]] = []
    now_us = datetime_to_us(capture.as_of)
    execution_facts = capture.execution_facts
    active_reports = execution_facts["active_reports"] if execution_facts is not None else {}
    assessed_total = len(chassis.planned_tasks) if chassis.plan_state == "loaded" else 0
    if chassis.plan_state == "loaded" and execution_facts is not None:
        for idx, task in enumerate(chassis.planned_tasks):
            op_ref = task.operation_ref
            saved_ident = capture.stored_by_anchor.get(("actual", task.task_ref))
            if not active_reports.get(op_ref) and saved_ident is None and task.start_us > now_us:
                continue
            assessment = evaluate_actual_operation(
                execution_facts,
                capture.as_of,
                operation_ref=op_ref,
                source=task.source,
                start_us=task.start_us,
                end_us=task.end_us,
                basis_unit_us=task.basis_unit_us,
                basis_quantity=task.basis_quantity,
            )
            active = assessment.active
            if active is True:
                known += 1
            elif active is None:
                unknown += 1
            subject = task.batch_id + " · " + task.process_label
            gap = assessment.evaluation_gap(task.task_ref, subject)
            if gap is not None:
                gaps.append(gap)
            if saved_ident is not None:
                ref = saved_ident["item_ref"]
                seen_stored.add(ref)
                saved = capture.stored[ref]
                entries.append(
                    DashboardListEntry(
                        ref, "actual", subject, saved["handling"], saved, task.task_ref, "current", (idx, assessment)
                    )
                )
            elif active is True:
                unhandled.append((idx, task.task_ref, subject, assessment))
    if unhandled:
        extra = mapped_anchors(capture.extra_mappings["actual"], [task_ref for _, task_ref, _, _ in unhandled])
        for idx, task_ref, subject, assessment in unhandled:
            ident = extra[task_ref]
            entries.append(
                DashboardListEntry(
                    ident["item_ref"], "actual", subject, None, None, task_ref, "current", (idx, assessment)
                )
            )
    base = (
        category(chassis.plan_state, issues=list(chassis.plan_issues))
        if chassis.plan_state != "loaded"
        else category("loaded" if assessed_total else "no_data", assessed=assessed_total - unknown, unknown=unknown)
    )
    return _finalize_category_summary("actual", base, known_risk_count=known, gaps=gaps, handled_rows=handled_rows)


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
        assessed_total = len(hits.tasks)
        machine_by_id = chassis.machine_by_id
        for idx, (task, overlap) in enumerate(zip(hits.tasks, hits.response.task_overlaps)):
            bad = task.machine_id not in machine_by_id
            has_overlap = overlap.union_overlap_us > 0
            unknown += bad
            if has_overlap:
                known += 1
            elif bad:
                gaps.append(
                    {
                        "source_ref": task.task_ref,
                        "subject": task.batch_id + " · " + task.process_label,
                        "code": "downtime_unknown",
                        "message": "停机记录或设备资料填得不对，还判断不了。",
                    }
                )
            saved_ident = capture.stored_by_anchor.get(("downtime", task.task_ref))
            if saved_ident is not None:
                ref = saved_ident["item_ref"]
                seen_stored.add(ref)
                saved = capture.stored[ref]
                subject = task.batch_id + " · " + task.process_label
                entries.append(
                    DashboardListEntry(
                        ref, "downtime", subject, saved["handling"], saved, task.task_ref, "current", idx
                    )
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
    capture: DashboardBoardCapture,
    entries: List[DashboardListEntry],
    seen_stored: Set[str],
    handled_rows: List[Dict[str, Any]],
) -> Dict[str, Any]:
    known, gaps = 0, []
    unhandled: List[MaterialBatchFact] = []
    for fact in capture.material.facts:
        active = fact.risk_active
        if active is None:
            gaps.append(
                {
                    "source_ref": fact.batch_ref,
                    "subject": fact.subject,
                    "code": "readiness_unknown",
                    "message": "齐套数据读不完整，算不出缺多少，也不能当作齐套。",
                }
            )
        elif active is True:
            known += 1
        saved_ident = capture.stored_by_anchor.get(("material", fact.batch_ref))
        if saved_ident is not None:
            ref = saved_ident["item_ref"]
            seen_stored.add(ref)
            saved = capture.stored[ref]
            entries.append(
                DashboardListEntry(
                    ref, "material", fact.subject, saved["handling"], saved, fact.batch_ref, "current", fact
                )
            )
        elif active is True:
            unhandled.append(fact)
    if unhandled:
        extra = mapped_anchors(capture.extra_mappings["material"], [fact.batch_ref for fact in unhandled])
        for fact in unhandled:
            ident = extra[fact.batch_ref]
            entries.append(
                DashboardListEntry(
                    ident["item_ref"], "material", fact.subject, None, None, fact.batch_ref, "current", fact
                )
            )
    return _finalize_category_summary(
        "material",
        material_category_summary(capture.material),
        known_risk_count=known,
        gaps=gaps,
        handled_rows=handled_rows,
    )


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
    categories["actual"] = _collect_actual(chassis, capture, entries, seen_stored, handled_by_category["actual"])
    categories["downtime"] = _collect_downtime(chassis, capture, entries, seen_stored, handled_by_category["downtime"])
    categories["material"] = _collect_material(capture, entries, seen_stored, handled_by_category["material"])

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
        external_receipts=capture.external_receipts,
    )
