"""SELECT-only ledger snapshots with an explicitly supplied current-plan reader.

All judgement over WorkbenchExecutionRepository facts (missing schema, unknown refs,
row caps, ref syntax) lives here; the repository only reads what is stored.
"""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, FrozenSet, Optional, Set, Tuple

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_execution import ExecutionProjection
from core.models.workbench_execution_input import MAX_FACT_ROWS, MAX_OPERATIONS, public_ref, reject
from core.services.common.plan_catalog import PlanCatalog
from data.repositories.execution_ledger_scope_repo import ExecutionLedgerScopeRepository
from data.repositories.workbench_execution_repo import WorkbenchExecutionRepository

from .projection import active_report_dto, project_execution, report_dto, validate_history_chain


@dataclass(frozen=True)
class AdmittedExecutionProjections:
    """One ledger snapshot's execution projections indexed by ``operation_ref``, sharing ``plan_identity``."""

    by_ref: Dict[str, ExecutionProjection]
    plan_identity: Optional[Dict[str, Any]]


def _bounded_read(read, refs, event_limit, used, fact_message):
    """One repository read ``read(refs, rows) -> (value, count)`` of a cohort chunk.

    Every row read is at least one event of ``event_limit``, so when the cohort's remaining event budget is the
    tighter bound the read stops just past it and is refused with that limit's message, before the chunk is merged
    or the next one read; otherwise the per-read fact cap applies with ``fact_message``."""
    if event_limit is not None and event_limit.limit - used <= MAX_FACT_ROWS:
        rows, message = event_limit.limit - used, event_limit.message
    else:
        rows, message = MAX_FACT_ROWS, fact_message
    value, count = read(refs, rows)
    if count > rows:
        reject(message, "query_too_large", 413)
    return value


def loaded_operation_task_refs(facts, ref) -> Tuple[Optional[str], Optional[str]]:
    """``ref``'s task ref in the load's current plan and in its comparison plan, None where that plan does not
    arrange it: the ``current_task_ref``/``comparison_task_ref`` of its projection, read without projecting reports."""
    current, comparison = facts["current_tasks"].get(ref), facts["comparison_tasks"].get(ref)
    return (current["task_ref"] if current else None, comparison["task_ref"] if comparison else None)


def project_loaded_operation_with_task_refs(
    facts, ref, current_task_ref: Optional[str], comparison_task_ref: Optional[str]
):
    """``ref``'s projection over its effective reports with pre-read ``(current_task_ref, comparison_task_ref)``:
    net execution facts, no report history.

    A fully read operation's every stored chain, voided reports' included, is checked here, but no voided report
    is built; ``history_view`` adds histories to a detail's public form."""
    active_loaded = facts.get("active_loaded")
    if active_loaded is not None and ref in active_loaded:
        reports = [active_report_dto(row) for row in facts["active_reports"].get(ref, ())]
    else:
        histories = facts["reports"].get(ref, {})
        voids = facts["voids"]
        reports = []
        for report_ref, rows in histories.items():
            if report_ref in voids:
                validate_history_chain(rows)
            else:
                reports.append(report_dto(rows))
        reports.sort(key=lambda row: (row.recorded_at, row.report_no))
    return project_execution(
        facts["operations"][ref],
        reports,
        current_task_ref=current_task_ref,
        comparison_task_ref=comparison_task_ref,
        plan_identity=facts["plan"],
    )


def project_loaded_operation(facts, ref):
    return project_loaded_operation_with_task_refs(facts, ref, *loaded_operation_task_refs(facts, ref))


def project_loaded_fact_map(facts) -> AdmittedExecutionProjections:
    return AdmittedExecutionProjections(
        by_ref={ref: project_loaded_operation(facts, ref) for ref in facts["operations"]},
        plan_identity=facts["plan"],
    )


@dataclass(frozen=True)
class ReportEventLimit:
    """Most report events one ledger load may hold. A cohort read in bounded chunks is charged chunk by chunk as it
    loads, so an oversized window is refused before its remaining chunks are read or anything is projected.

    With ``effective_reports`` each effective report counts once; only a load without history (the actual Gantt)
    counts this way. Otherwise every stored revision of fully read reports (voided reports' included) and every
    void fact counts, and an effective report read without its history counts its stored revisions."""

    limit: int
    message: str
    effective_reports: bool

    def charge(self, used: int, facts, *, include_history: bool) -> int:
        """``used`` plus the events of ``facts`` (one chunk's load); refused once the total passes the limit."""
        voids = facts["voids"]
        if self.effective_reports:
            events = (sum(report_ref not in voids for group in facts["reports"].values() for report_ref in group)
                      + sum(len(rows) for rows in facts["active_reports"].values()))
        else:
            events = sum(len(history) for group in facts["reports"].values() for history in group.values()) + len(voids)
            if not include_history:
                events += sum(row["revision_count"] for rows in facts["active_reports"].values() for row in rows)
        total = used + events
        if total > self.limit:
            reject(self.message, "query_too_large", 413)
        return total


@dataclass
class ExecutionLedgerReadScope:
    reader: "ExecutionLedgerReader"
    plan_catalog: Optional[PlanCatalog] = None
    plan: Optional[dict] = None
    plan_read: bool = False
    operations: Dict[str, Any] = field(default_factory=dict)
    task_maps: Dict[Any, Dict[str, Any]] = field(default_factory=dict)
    resources: Dict[str, Any] = field(default_factory=dict)
    comparison_plans: Set[str] = field(default_factory=set)
    fact_changes: Dict[Tuple[str, str, Any, Any], Optional[Dict[str, Any]]] = field(default_factory=dict)
    facts: Dict[str, Any] = field(
        default_factory=lambda: {
            "loaded": set(),
            "active_loaded": set(),
            "active_reports": {},
            "reports": {},
            "voids": {},
            "scope_tasks": {},
        }
    )

    @property
    def conn(self):
        return self.reader.conn


class ExecutionLedgerReader:
    def __init__(self, conn, *, current_plan_provider: Optional[Callable[[PlanCatalog], Optional[dict]]]):
        self.conn = conn
        self.current_plan_provider = current_plan_provider
        self.repo = WorkbenchExecutionRepository(conn)

    # ---- judgement over repository facts ----

    def seed_operations(self, scope: ExecutionLedgerReadScope, rows):
        scope.operations.update((row["operation_ref"], row) for row in rows)

    def operation_rows(self, scope: ExecutionLedgerReadScope, refs):
        values = list(dict.fromkeys(public_ref(ref) for ref in refs))
        return self._operation_rows(scope, values)

    def _operation_rows(self, scope: ExecutionLedgerReadScope, values):
        """``values``' identity rows from the snapshot cache; refs it has not read yet are read in
        ``MAX_OPERATIONS`` chunks, the same per-read cap ``load`` uses."""
        stored = scope.operations
        missing = [ref for ref in values if ref not in stored]
        for start in range(0, len(missing), MAX_OPERATIONS):
            stored.update(self.repo.operation_rows(missing[start:start + MAX_OPERATIONS]))
        result = {ref: stored[ref] for ref in values if ref in stored}
        if len(result) != len(values):
            reject("工序关联资料缺失，请刷新重选；仍无法打开时请联系维护人员。", "entity_not_found", 404)
        return result

    def task_map(self, scope: ExecutionLedgerReadScope, operation_refs, plan_ref):
        if plan_ref is None:
            return {}
        refs = list(operation_refs)
        stored = self._fill_task_map(scope, refs, plan_ref)
        return {ref: stored[ref] for ref in refs if stored[ref] is not None}

    def _fill_task_map(self, scope: ExecutionLedgerReadScope, refs, plan_ref):
        """Read the plan's tasks of ``refs`` this snapshot has not mapped yet; the request-local map is returned."""
        stored = scope.task_maps.setdefault(plan_ref, {})
        missing = [ref for ref in refs if ref not in stored]
        if missing:
            result = {row["operation_ref"]: row for row in self.repo.task_rows(missing, plan_ref)}
            stored.update((ref, result.get(ref)) for ref in missing)
        return stored

    def resources(self, scope: ExecutionLedgerReadScope, refs):
        refs = sorted(set(refs))
        stored = scope.resources
        missing = [ref for ref in refs if ref not in stored]
        if missing:
            found = {row["ref"]: row for row in self.repo.resources(missing)}
            stored.update((ref, found.get(ref)) for ref in missing)
        return [stored[ref] for ref in refs if stored[ref] is not None]

    def scope_task_rows(self, scope: ExecutionLedgerReadScope, schedule_ids):
        """Permanent scope bindings, reusing admitted official task mappings."""
        stored = scope.facts["scope_tasks"]
        wanted = set(schedule_ids)
        pending = wanted.difference(stored)
        if pending:
            bindings = scope.comparison_plans
            operations = scope.operations
            current_ref = scope.plan["plan_ref"] if scope.plan else None
            for plan_ref, tasks in scope.task_maps.items():
                if plan_ref != current_ref and plan_ref not in bindings:
                    continue
                for operation_ref, task in tasks.items():
                    if task is None or task["schedule_id"] not in pending or task["schedule_id"] in stored:
                        continue
                    schedule_id = task["schedule_id"]
                    stored[schedule_id] = []
                    operation = operations.get(operation_ref)
                    if (
                        operation is not None
                        and operation["identity_active"] == 1
                        and operation["id"] == task["op_id"]
                    ):
                        stored[schedule_id].append((
                            schedule_id, task["version"], task["op_id"], operation["batch_id"],
                            operation_ref, task["task_ref"], plan_ref, operation["source"],
                            task["start_time"], task["end_time"], task["machine_id"], task["operator_id"], task["lock_status"],
                            operation["setup_hours"], operation["unit_hours"], task["start_us"], task["end_us"],
                        ))
        missing = sorted(wanted.difference(stored))
        if missing:
            found = {key: [] for key in missing}
            for row in ExecutionLedgerScopeRepository(self.conn).scope_task_rows(missing):
                found[row[0]].append(row)
            stored.update(found)
            for rows in found.values():
                for row in rows:
                    tasks = scope.task_maps.setdefault(row[6], {})
                    task = {
                        "task_ref": row[5],
                        "plan_ref": row[6],
                        "operation_ref": row[4],
                        "op_id": row[2],
                        "version": row[1],
                        "schedule_id": row[0],
                        **dict(zip(("start_time", "end_time", "machine_id", "operator_id", "lock_status"), row[8:13])),
                        "start_us": row[15],
                        "end_us": row[16],
                    }
                    tasks[row[4]] = task
        return [row for schedule_id in sorted(wanted) for row in stored[schedule_id]]

    def closed_out_operation_refs(self, facts) -> FrozenSet[str]:
        """``facts`` 里已结案退出当前正式计划的工序编号集合。

        结案退出：工序有效、不在当前正式计划里，所属批次整批台账完工且当前正式计划里没有这批的工序，并曾排入此前的
        正式计划。这类工序的原报工只能补齐或更正有效工时和备注。工序都在当前正式计划里或没有当前正式计划时不读库。"""
        plan = facts["plan"]
        outside = [ref for ref in facts["operations"] if ref not in facts["current_tasks"]]
        if plan is None or not outside:
            return frozenset()
        return self.repo.closed_out_operation_refs(outside, plan["version"])

    # ---- snapshots and projections ----

    @contextmanager
    def read_snapshot(self, *, plan_catalog: Optional[PlanCatalog] = None):
        """One cached ledger view per read transaction; a caller's open transaction is joined, never nested.
        Opening it reads nothing: every fact is read on first use inside the transaction."""
        with ExitStack() as owned:
            if not self.conn.in_transaction:
                owned.enter_context(TransactionManager(self.conn).transaction())
            yield ExecutionLedgerReadScope(reader=self, plan_catalog=plan_catalog)

    def _plan_catalog(self, scope: ExecutionLedgerReadScope) -> PlanCatalog:
        if scope.plan_catalog is None:
            scope.plan_catalog = PlanCatalog(self.conn)
        return scope.plan_catalog

    def current_plan(self, scope: ExecutionLedgerReadScope):
        if not scope.plan_read:
            scope.plan = (
                None
                if self.current_plan_provider is None
                else self.current_plan_provider(self._plan_catalog(scope))
            )
            scope.plan_read = True
        return scope.plan

    def _bind_plan_tasks(self, scope: ExecutionLedgerReadScope, operations, *, comparison_plan_ref):
        plan = self.current_plan(scope)
        if comparison_plan_ref is not None and (plan is None or comparison_plan_ref != plan["plan_ref"]):
            admitted = scope.comparison_plans
            if comparison_plan_ref not in admitted:
                self._plan_catalog(scope).bindings.resolve_plan(comparison_plan_ref)
                admitted.add(comparison_plan_ref)
        current_plan_ref = plan["plan_ref"] if plan else None
        current_tasks = self.task_map(scope, operations, current_plan_ref)
        comparison_tasks = (
            current_tasks
            if comparison_plan_ref is not None and comparison_plan_ref == current_plan_ref
            else self.task_map(scope, operations, comparison_plan_ref)
        )
        return current_tasks, comparison_tasks, plan

    def load(
        self,
        scope: ExecutionLedgerReadScope,
        operation_refs,
        *,
        comparison_plan_ref=None,
        include_history: bool = True,
        event_limit: Optional[ReportEventLimit] = None,
    ):
        """Read a complete cohort in bounded batches under one ledger snapshot.

        The operation/fact limits apply to each repository read, not to a
        paginated consumer's complete cohort. Merge facts before projection so
        reports, revisions, voids and task bindings keep the same semantics as
        one admitted load. ``event_limit`` covers the whole cohort: each batch's
        reads stop at the budget the earlier batches left, and the batch is
        charged as soon as it loads, so an oversized cohort stops before the next
        batch is read.
        """
        refs = list(dict.fromkeys(public_ref(ref) for ref in operation_refs))
        if len(refs) > MAX_OPERATIONS:
            # Fill each plan's request-local task map once for the whole cohort, so the
            # chunked loads below reuse it instead of querying the plan again per chunk;
            # operation and report facts still use their bounded loads.
            plan = self.current_plan(scope)
            current_ref = plan["plan_ref"] if plan else None
            for plan_ref in dict.fromkeys(ref for ref in (current_ref, comparison_plan_ref) if ref is not None):
                self._fill_task_map(scope, refs, plan_ref)
        result = self._load(scope, refs[:MAX_OPERATIONS], comparison_plan_ref=comparison_plan_ref,
                            include_history=include_history, event_limit=event_limit, used=0)
        used = 0 if event_limit is None else event_limit.charge(0, result, include_history=include_history)
        for start in range(MAX_OPERATIONS, len(refs), MAX_OPERATIONS):
            batch = self._load(scope, refs[start:start + MAX_OPERATIONS], comparison_plan_ref=comparison_plan_ref,
                               include_history=include_history, event_limit=event_limit, used=used)
            if event_limit is not None:
                used = event_limit.charge(used, batch, include_history=include_history)
            for key in ("operations", "reports", "voids", "current_tasks", "comparison_tasks"):
                result[key].update(batch[key])
            if not include_history:
                result["active_loaded"].update(batch["active_loaded"])
                result["active_reports"].update(batch["active_reports"])
        return result

    def _load(self, scope: ExecutionLedgerReadScope, refs, *, comparison_plan_ref, include_history: bool,
              event_limit: Optional[ReportEventLimit], used: int):
        """One bounded chunk of admitted ``refs``; its repository reads stop at the cohort's remaining
        ``event_limit`` budget after ``used`` events, and the caller charges the chunk."""
        operations = self._operation_rows(scope, refs)
        current_tasks, comparison_tasks, plan = self._bind_plan_tasks(
            scope, operations, comparison_plan_ref=comparison_plan_ref
        )
        stored = scope.facts
        if not include_history:
            missing_active = [
                ref for ref in operations if ref not in stored["active_loaded"] and ref not in stored["loaded"]
            ]
            if missing_active:
                active = _bounded_read(self.repo.active_reports, missing_active, event_limit, used,
                                       "报工及更正历史超过读取上限，请缩小范围。")
                stored["active_reports"].update(active)
                stored["active_loaded"].update(missing_active)
            active_loaded = {ref for ref in operations if ref in stored["active_loaded"] and ref not in stored["loaded"]}
            active_reports = {ref: stored["active_reports"][ref] for ref in active_loaded if ref in stored["active_reports"]}
            full_refs = [ref for ref in operations if ref not in active_loaded]
            reports = {ref: stored["reports"][ref] for ref in full_refs if ref in stored["reports"]}
            report_refs = {report_ref for group in reports.values() for report_ref in group}
            voids = {ref: stored["voids"][ref] for ref in report_refs if ref in stored["voids"]}
            active_total = sum(len(rows) for rows in active_reports.values())
            history_total = sum(len(rows) for group in reports.values() for rows in group.values())
            if active_total + history_total > MAX_FACT_ROWS or len(voids) > MAX_FACT_ROWS:
                reject("报工及历史记录超过读取上限，请缩小范围。", "query_too_large", 413)
            return {
                "operations": operations,
                "active_loaded": active_loaded,
                "active_reports": active_reports,
                "reports": reports,
                "voids": voids,
                "current_tasks": current_tasks,
                "comparison_tasks": comparison_tasks,
                "plan": plan,
            }
        missing = {ref: row for ref, row in operations.items() if ref not in stored["loaded"]}
        if missing:
            reports = _bounded_read(self.repo.reports, missing, event_limit, used,
                                    "报工及更正历史超过读取上限，请缩小范围。")
            voids = _bounded_read(self.repo.report_voids, missing, event_limit, used,
                                  "报工撤销历史超过读取上限，请缩小范围。")
            stored["reports"].update(reports)
            stored["voids"].update(voids)
            stored["loaded"].update(missing)
        reports = {ref: stored["reports"][ref] for ref in operations if ref in stored["reports"]}
        report_refs = {report_ref for group in reports.values() for report_ref in group}
        voids = {ref: stored["voids"][ref] for ref in report_refs if ref in stored["voids"]}
        if (sum(len(rows) for group in reports.values() for rows in group.values()) > MAX_FACT_ROWS
                or len(voids) > MAX_FACT_ROWS):
            reject("报工及历史记录超过读取上限，请缩小范围。", "query_too_large", 413)
        return {"operations": operations, "reports": reports, "voids": voids,
                "current_tasks": current_tasks, "comparison_tasks": comparison_tasks, "plan": plan}

    def project_operation_map(
        self, scope: ExecutionLedgerReadScope, operation_refs
    ) -> AdmittedExecutionProjections:
        """The one projection map of preflight, run admission and the adoption check: effective reports only,
        indexed by ``operation_ref`` with the snapshot's single ``plan_identity``."""
        return project_loaded_fact_map(self.load(scope, operation_refs, include_history=False))
