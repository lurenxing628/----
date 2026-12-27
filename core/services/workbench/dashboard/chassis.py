"""Version-invariant shared dashboard plan chassis and decoupled lightweight board cache payloads."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, FrozenSet, List, Mapping, NamedTuple, Optional, Sequence, Set, Tuple

from core.infrastructure.connection_guards import query_only
from core.models.enums import DueState
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_dashboard import (
    CATEGORIES,
    DASHBOARD_DETAIL_PAGE_SIZE,
    DASHBOARD_ITEM_ANCHOR_COLUMNS,
    DashboardAnalysisQuery,
    dashboard_item_ref,
    detail_page_meta,
)
from core.services.workbench.execution.ledger import ExecutionLedgerService
from core.services.workbench.facts.resource_frames import UnreadCalendar
from core.services.workbench.facts.resource_pressure import pressure_summary
from core.services.workbench.facts.source_revisions import dashboard_analysis_source_keys
from core.services.workbench.plan.delivery import OfficialDeliveryCache
from core.shared.local_datetime import datetime_to_us
from data.repositories.schedule_plan_query_repo import SchedulePlanQueryRepository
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
from .downtime import is_downtime_assessed, scan_downtime_hits, stored_time
from .execution import evaluate_actual_operation
from .external import load_external_from_plan
from .external_handling import handling_counts
from .facts import DashboardFacts, DashboardMaterialFacts, capture_dashboard_material, material_category_summary
from .policy import read_stored
from .projection import (
    LiveDeliveryEvaluation,
    category,
    evaluate_live_delivery_batch,
    live_delivery_category_summary,
)

BASE_SOURCE_KEYS: Tuple[str, ...] = dashboard_analysis_source_keys("overview")
_CHASSIS_EPOCH = datetime(1970, 1, 1, 0, 0, 0)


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
    tasks_by_batch: Dict[str, Tuple[DashboardTask, ...]]
    tasks_by_resource: Dict[str, Tuple[DashboardTask, ...]]
    delivery_items: List[Dict[str, Any]]
    official_delivery_by_batch_ref: Dict[str, Dict[str, Any]]
    analysis_batch_refs: Dict[str, str]
    plan_batch_refs: FrozenSet[str]
    first_machine_task_index_by_batch_ref: Dict[str, int]
    machine_by_id: Dict[str, Dict[str, Any]]
    machine_downtimes: List[Dict[str, Any]]
    downtime_recorded_at: Dict[int, str]
    machine_downtime_revisions: Dict[str, str]
    downtime_hits: Optional[CompactDowntimeHits]
    downtime_overlap_indices: Tuple[int, ...]
    downtime_total: int
    analysis_machines: Dict[str, Tuple[str, str]]
    pending_batch_count: int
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
    return DashboardFacts(conn, _CHASSIS_EPOCH, delivery_cache=delivery_cache).load()


def _index_tasks(
    tasks: Tuple[DashboardTask, ...], analysis_batch_refs: Mapping[str, str]
) -> Tuple[Dict[str, Tuple[DashboardTask, ...]], Dict[str, Tuple[DashboardTask, ...]], Dict[str, int]]:
    first_machine_task: Dict[str, int] = {}
    batch_tasks: Dict[str, List[DashboardTask]] = defaultdict(list)
    resource_tasks: Dict[str, List[DashboardTask]] = defaultdict(list)
    for index, task in enumerate(tasks):
        batch_tasks[task.batch_id].append(task)
        if task.source != "internal":
            continue
        if task.machine_ref:
            batch_ref = analysis_batch_refs[task.batch_id]
            first_machine_task.setdefault(batch_ref, index)
        # 有分段时已含计划余段。同一资源的多段实占只挂一次任务，逐日读取时再展开。
        for assignment in task.occupied_segments or (task,):
            for ref in (assignment.machine_ref, assignment.operator_ref):
                if ref is None:
                    continue
                bucket = resource_tasks[ref]
                if not bucket or bucket[-1] is not task:
                    bucket.append(task)
    return (
        {batch_id: tuple(rows) for batch_id, rows in batch_tasks.items()},
        {ref: tuple(rows) for ref, rows in resource_tasks.items()},
        first_machine_task,
    )


def build_plan_chassis(facts: DashboardFacts, base_revisions: Dict[str, int]) -> DashboardPlanChassis:
    """Materialize delivery, pressure resources and downtime hits outside SQLite into a compact frozen chassis."""
    pending_batch_count = facts.pending_batch_count
    if facts.plan_state != "loaded":
        return DashboardPlanChassis(
            base_revisions=dict(base_revisions),
            plan_state=facts.plan_state,
            plan=None,
            item_plan_ref=None,
            plan_issues=tuple(facts.plan_issues),
            tasks=(),
            planned_tasks=(),
            tasks_by_batch={},
            tasks_by_resource={},
            delivery_items=[],
            official_delivery_by_batch_ref={},
            analysis_batch_refs={},
            plan_batch_refs=frozenset(),
            first_machine_task_index_by_batch_ref={},
            machine_by_id={},
            machine_downtimes=[],
            downtime_recorded_at={},
            machine_downtime_revisions={},
            downtime_hits=None,
            downtime_overlap_indices=(),
            downtime_total=0,
            analysis_machines={},
            pending_batch_count=pending_batch_count,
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
    plan_delivery = facts.plan_delivery
    assert plan_delivery is not None
    delivery_items = plan_delivery.items
    scope = facts.pressure["time_scope"]
    resources, resource_common, pressure = project_resources(facts, scope)
    metrics = facts.pressure_metrics
    compact_tasks, compact_planned = compact_tasks_and_planned(
        facts.tasks, facts.task_rows, facts.planned_tasks, facts.planned_task_rows, intern, intern_int
    )
    calendar_unread_reason = (
        metrics.calendar.issues[0]["code"] if isinstance(metrics.calendar, UnreadCalendar) else None
    )

    raw_hits = scan_downtime_hits(facts)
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
    tasks_by_batch, tasks_by_resource, first_machine_task = _index_tasks(compact_tasks, analysis_batch_refs)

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
        tasks_by_batch=tasks_by_batch,
        tasks_by_resource=tasks_by_resource,
        delivery_items=delivery_items,
        official_delivery_by_batch_ref={row["batch_ref"]: row for row in delivery_items},
        analysis_batch_refs=analysis_batch_refs,
        plan_batch_refs=frozenset(analysis_batch_refs.values()),
        first_machine_task_index_by_batch_ref=first_machine_task,
        machine_by_id={row["machine_id"]: row for row in facts.raw["Machines"]},
        machine_downtimes=machine_downtimes,
        downtime_recorded_at=downtime_recorded_at,
        machine_downtime_revisions=facts.raw["machine_downtime_revisions"],
        downtime_hits=compact_hits,
        downtime_overlap_indices=overlap_indices,
        downtime_total=facts.downtime_total,
        analysis_machines=facts.analysis_machines,
        pending_batch_count=pending_batch_count,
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
    plan_version: Optional[int]
    planned_eval_tasks: Sequence[Tuple[str, str, int]]
    analysis_batch_refs: Dict[str, str]
    external_planned_rows: List[Dict[str, Any]]


@dataclass(frozen=True)
class DashboardBoardCapture:
    """Raw facts captured inside Step 2's read snapshot (paired with a matching ``DashboardPlanChassis`` outside SQLite)."""

    revisions: Dict[str, int]
    as_of: datetime
    as_of_text: str
    candidates: Dict[str, Any]
    stored: Dict[str, Dict[str, Any]]
    live_delivery: Tuple[LiveDeliveryEvaluation, ...]
    execution_facts: Optional[Dict[str, Any]]
    material: DashboardMaterialFacts
    external_summary: Dict[str, Any]
    external_receipts: Dict[str, Dict[str, Any]]
    external_source_gaps: Tuple[Dict[str, Any], ...]
    external_due_items: Tuple[Dict[str, Any], ...]


@dataclass(frozen=True)
class DashboardBoard:
    """Cached lightweight dashboard board decoupled from ``DashboardPlanChassis``."""

    revisions: Dict[str, int]
    plan_source_revisions: Dict[str, int]
    as_of: datetime
    as_of_text: str
    categories: Dict[str, Dict[str, Any]]
    category_gaps: Dict[str, Tuple[Dict[str, Any], ...]]
    external_due_items: Tuple[Dict[str, Any], ...]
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
        stored = read_stored(dashboard_repo)
        candidates = candidate_catalog(conn)

        now_us = datetime_to_us(as_of)
        execution_facts: Optional[Dict[str, Any]] = None
        if inputs.plan_state == "loaded" and inputs.planned_eval_tasks:
            reported_ops = source_repo.active_reported_operation_refs()
            target_op_refs: List[str] = []
            for op_ref, task_ref, start_us in inputs.planned_eval_tasks:
                in_stored = dashboard_item_ref("actual", task_ref) in stored
                needs_eval = start_us <= now_us or op_ref in reported_ops
                if needs_eval or in_stored:
                    target_op_refs.append(op_ref)
            if target_op_refs:
                ledger = ExecutionLedgerService(conn, current_plan_provider=None)
                with ledger.read_snapshot() as scope:
                    execution_facts = ledger.load(scope, target_op_refs, include_history=False)

        handled_material_refs = {row["batch_ref"] for row in stored.values() if row["category"] == "material"}
        material = capture_dashboard_material(source_repo, handled_material_refs, as_of.date().isoformat())

        handled_external_refs = {row["outsourcing_ref"] for row in stored.values() if row["category"] == "external"}
        external_summary, external_receipts, external_source_gaps, external_due_items = load_external_from_plan(
            conn,
            as_of,
            plan_state=inputs.plan_state,
            analysis_batch_refs=inputs.analysis_batch_refs,
            planned_task_rows=inputs.external_planned_rows,
            handled_external_refs=handled_external_refs,
        )

        live_delivery: Tuple[LiveDeliveryEvaluation, ...] = ()
        if inputs.plan_state == "loaded" and inputs.plan_version is not None:
            raw_live_delivery = SchedulePlanQueryRepository(conn).list_active_chassis_delivery_facts(
                version=inputs.plan_version
            )
            live_delivery = tuple(evaluate_live_delivery_batch(fact, as_of=as_of) for fact in raw_live_delivery)

    return DashboardBoardCapture(
        revisions=dict(revisions),
        as_of=as_of,
        as_of_text=as_of.isoformat(timespec="seconds"),
        candidates=candidates,
        stored=stored,
        live_delivery=live_delivery,
        execution_facts=execution_facts,
        material=material,
        external_summary=external_summary,
        external_receipts=external_receipts,
        external_source_gaps=external_source_gaps,
        external_due_items=external_due_items,
    )


def capture_dashboard_board(
    conn,
    chassis: DashboardPlanChassis,
    as_of: datetime,
    revisions: Dict[str, int],
) -> DashboardBoardCapture:
    """Read board-specific facts inside Step 2's SQLite read snapshot against a matched ``chassis``."""
    inputs = BoardCaptureInputs(
        plan_state=chassis.plan_state,
        plan_version=chassis.plan["version"] if chassis.plan is not None else None,
        planned_eval_tasks=[(task.operation_ref, task.task_ref, task.start_us) for task in chassis.planned_tasks],
        analysis_batch_refs=chassis.analysis_batch_refs,
        external_planned_rows=[task_external_row(task) for task in chassis.planned_tasks if task.source == "external"],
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
        plan_version=facts.plan["version"] if loaded and facts.plan is not None else None,
        planned_eval_tasks=(
            [
                (task["operation_ref"], task["task_ref"], raw["start_us"])
                for task, raw in zip(facts.planned_tasks, facts.planned_task_rows)
            ]
            if loaded
            else ()
        ),
        analysis_batch_refs=facts.raw["analysis_batch_refs"] if loaded else {},
        external_planned_rows=[raw for raw in facts.planned_task_rows if raw["source"] == "external"] if loaded else [],
    )
    return _capture_dashboard_board(conn, inputs, as_of, revisions)


def _finalize_category_summary(
    name: str,
    summary: Dict[str, Any],
    *,
    known_risk_count: int,
    gaps: List[Dict[str, Any]],
    handled_rows: List[Dict[str, Any]],
    category_gaps: Dict[str, Tuple[Dict[str, Any], ...]],
) -> Dict[str, Any]:
    out = dict(summary)
    out["known_risk_count"] = known_risk_count
    known = name != "candidate" and out["state"] in ("loaded", "no_data") and not out["unknown_count"]
    out["risk_count"] = known_risk_count if known else None
    out["evaluation_gaps"] = gaps[:DASHBOARD_DETAIL_PAGE_SIZE]
    out["evaluation_gap_page"] = detail_page_meta(1, DASHBOARD_DETAIL_PAGE_SIZE, len(gaps))
    out.update(handling_counts(handled_rows))
    category_gaps[name] = tuple(gaps)
    return out


def _collect_delivery(
    chassis: DashboardPlanChassis,
    capture: DashboardBoardCapture,
    entries: List[DashboardListEntry],
    seen_stored: Set[str],
    handled_rows: List[Dict[str, Any]],
    category_gaps: Dict[str, Tuple[Dict[str, Any], ...]],
) -> Dict[str, Any]:
    known, gaps = 0, []
    for ev in capture.live_delivery:
        active = ev.active
        unspecified = ev.evaluation["due_state"] == DueState.UNSPECIFIED.value
        if active is True:
            known += 1
        elif active is None and not unspecified:
            gaps.append(
                {
                    "source_ref": ev.batch_ref,
                    "subject": ev.subject,
                    "code": "delivery_unknown",
                    "message": "交期或排产数据不够，还判断不了。",
                }
            )
        ref = dashboard_item_ref("delivery", ev.batch_ref)
        saved = capture.stored.get(ref)
        if saved is not None:
            seen_stored.add(ref)
            entries.append(
                DashboardListEntry(ref, "delivery", ev.subject, saved["handling"], saved, ev.batch_ref, "current", ev)
            )
        elif active is True:
            entries.append(DashboardListEntry(ref, "delivery", ev.subject, None, None, ev.batch_ref, "current", ev))
    return _finalize_category_summary(
        "delivery",
        live_delivery_category_summary(chassis.plan_state, chassis.plan_issues, capture.live_delivery),
        known_risk_count=known,
        gaps=gaps,
        handled_rows=handled_rows,
        category_gaps=category_gaps,
    )


def _collect_actual(
    chassis: DashboardPlanChassis,
    capture: DashboardBoardCapture,
    entries: List[DashboardListEntry],
    seen_stored: Set[str],
    handled_rows: List[Dict[str, Any]],
    category_gaps: Dict[str, Tuple[Dict[str, Any], ...]],
) -> Dict[str, Any]:
    known = unknown = 0
    gaps: List[Dict[str, Any]] = []
    now_us = datetime_to_us(capture.as_of)
    execution_facts = capture.execution_facts
    active_reports = execution_facts["active_reports"] if execution_facts is not None else {}
    assessed_total = len(chassis.planned_tasks) if chassis.plan_state == "loaded" else 0
    if chassis.plan_state == "loaded" and execution_facts is not None:
        for idx, task in enumerate(chassis.planned_tasks):
            op_ref = task.operation_ref
            ref = dashboard_item_ref("actual", task.task_ref)
            saved = capture.stored.get(ref)
            if not active_reports.get(op_ref) and saved is None and task.start_us > now_us:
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
            if saved is not None:
                seen_stored.add(ref)
                entries.append(
                    DashboardListEntry(
                        ref, "actual", subject, saved["handling"], saved, task.task_ref, "current", (idx, assessment)
                    )
                )
            elif active is True:
                entries.append(
                    DashboardListEntry(ref, "actual", subject, None, None, task.task_ref, "current", (idx, assessment))
                )
    base = (
        category(chassis.plan_state, issues=list(chassis.plan_issues))
        if chassis.plan_state != "loaded"
        else category("loaded" if assessed_total else "no_data", assessed=assessed_total - unknown, unknown=unknown)
    )
    return _finalize_category_summary(
        "actual",
        base,
        known_risk_count=known,
        gaps=gaps,
        handled_rows=handled_rows,
        category_gaps=category_gaps,
    )


def _collect_downtime(
    chassis: DashboardPlanChassis,
    capture: DashboardBoardCapture,
    entries: List[DashboardListEntry],
    seen_stored: Set[str],
    handled_rows: List[Dict[str, Any]],
    category_gaps: Dict[str, Tuple[Dict[str, Any], ...]],
) -> Dict[str, Any]:
    known = unknown = assessed_total = 0
    gaps: List[Dict[str, Any]] = []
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
            ref = dashboard_item_ref("downtime", task.task_ref)
            saved = capture.stored.get(ref)
            if saved is not None:
                seen_stored.add(ref)
                subject = task.batch_id + " · " + task.process_label
                entries.append(
                    DashboardListEntry(
                        ref, "downtime", subject, saved["handling"], saved, task.task_ref, "current", idx
                    )
                )
            elif has_overlap:
                subject = task.batch_id + " · " + task.process_label
                entries.append(DashboardListEntry(ref, "downtime", subject, None, None, task.task_ref, "current", idx))
    base = (
        category(chassis.plan_state, issues=list(chassis.plan_issues))
        if chassis.plan_state != "loaded"
        else category("loaded" if assessed_total else "no_data", assessed=assessed_total - unknown, unknown=unknown)
    )
    return _finalize_category_summary(
        "downtime",
        base,
        known_risk_count=known,
        gaps=gaps,
        handled_rows=handled_rows,
        category_gaps=category_gaps,
    )


def _collect_material(
    capture: DashboardBoardCapture,
    entries: List[DashboardListEntry],
    seen_stored: Set[str],
    handled_rows: List[Dict[str, Any]],
    category_gaps: Dict[str, Tuple[Dict[str, Any], ...]],
) -> Dict[str, Any]:
    known, gaps = 0, []
    for fact in capture.material.facts:
        active = fact.risk_active
        if active is None:
            gaps.append(
                {
                    "source_ref": fact.batch_ref,
                    "subject": fact.subject,
                    "code": "readiness_unknown",
                    "message": "齐套数据不完整，暂无法判断是否齐套。",
                }
            )
        elif active is True:
            known += 1
        ref = dashboard_item_ref("material", fact.batch_ref)
        saved = capture.stored.get(ref)
        if saved is not None:
            seen_stored.add(ref)
            entries.append(
                DashboardListEntry(
                    ref, "material", fact.subject, saved["handling"], saved, fact.batch_ref, "current", fact
                )
            )
        elif active is True:
            entries.append(
                DashboardListEntry(ref, "material", fact.subject, None, None, fact.batch_ref, "current", fact)
            )
    return _finalize_category_summary(
        "material",
        material_category_summary(capture.material),
        known_risk_count=known,
        gaps=gaps,
        handled_rows=handled_rows,
        category_gaps=category_gaps,
    )


def _collect_external(
    capture: DashboardBoardCapture,
    entries: List[DashboardListEntry],
    handled_rows: List[Dict[str, Any]],
) -> Dict[str, Any]:
    external_entries: List[DashboardListEntry] = []
    for outsourcing_ref, receipt_entry in capture.external_receipts.items():
        ref = dashboard_item_ref("external", outsourcing_ref)
        saved = capture.stored.get(ref)
        gap_row = receipt_entry["source_gap"]
        header = receipt_entry["header"]
        label = header["origin"]["batch"]["business_code"]
        operations = " / ".join(row["business_code"] for row in header["origin"]["operations"])
        subject = label + " · " + operations
        handling = saved["handling"] if saved is not None else None
        source_state = "not_currently_evaluated" if gap_row is not None else "current"
        external_entries.append(
            DashboardListEntry(
                ref,
                "external",
                subject,
                handling,
                saved,
                outsourcing_ref,
                source_state,
                outsourcing_ref,
            )
        )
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
    category_gaps: Dict[str, Tuple[Dict[str, Any], ...]] = {
        "external:receipt_source_gap": capture.external_source_gaps,
    }
    categories["delivery"] = _collect_delivery(
        chassis, capture, entries, seen_stored, handled_by_category["delivery"], category_gaps
    )
    categories["actual"] = _collect_actual(
        chassis, capture, entries, seen_stored, handled_by_category["actual"], category_gaps
    )
    categories["downtime"] = _collect_downtime(
        chassis, capture, entries, seen_stored, handled_by_category["downtime"], category_gaps
    )
    categories["material"] = _collect_material(
        capture, entries, seen_stored, handled_by_category["material"], category_gaps
    )

    for ref, saved in capture.stored.items():
        if ref in seen_stored or saved["category"] == "external":
            continue
        anchor = saved[DASHBOARD_ITEM_ANCHOR_COLUMNS[saved["category"]]]
        entries.append(
            DashboardListEntry(
                ref,
                saved["category"],
                saved["origin_subject"],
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
        category_gaps=category_gaps,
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
        category_gaps=category_gaps,
        external_due_items=capture.external_due_items,
        candidate_catalog=capture.candidates,
        entries=tuple(entries),
        analysis=analysis,
        analysis_error=analysis_error,
        analysis_error_5xx=analysis_error_5xx,
        external_receipts=capture.external_receipts,
    )
