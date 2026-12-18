"""SELECT-only ledger snapshots with an explicitly supplied current-plan reader.

All judgement over WorkbenchExecutionRepository facts (missing schema, unknown refs,
row caps, ref syntax) lives here; the repository only reads what is stored.
"""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, FrozenSet, Mapping, Optional, Tuple

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_execution import ExecutionProjection, OperationOpenPause
from core.models.workbench_execution_input import MAX_FACT_ROWS, MAX_OPERATIONS, public_ref, reject
from core.services.common.plan_catalog import PlanCatalog
from data.repositories.operation_execution_progress_repo import OperationExecutionProgressRepository
from data.repositories.workbench_execution_repo import WorkbenchExecutionRepository

from .projection import active_report_dto, project_execution, report_dto, validate_history_chain


@dataclass(frozen=True)
class AdmittedExecutionProjections:
    """One ledger snapshot's execution projections indexed by ``operation_ref``, sharing ``plan_identity``."""

    by_ref: Dict[str, ExecutionProjection]
    plan_identity: Optional[Dict[str, Any]]

    def merged(self, other: "AdmittedExecutionProjections") -> "AdmittedExecutionProjections":
        """These projections and ``other``'s, projected from another load of the same ledger snapshot (so the same
        ``plan_identity``), in ref order."""
        by_ref = {**self.by_ref, **other.by_ref}
        return AdmittedExecutionProjections(
            by_ref={ref: by_ref[ref] for ref in sorted(by_ref)}, plan_identity=self.plan_identity
        )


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


def _project_loaded(facts, ref, work):
    """``ref``'s projection over its effective reports, measured against ``work`` (the operation mapping
    ``project_execution`` reads): net execution facts, no report history.

    ``current_task_ref`` is its in-use task in the load's current plan (``current_tasks``), ``comparison_task_ref``
    its task in the comparison plan (``comparison_tasks``, task refs by operation); None where that plan has no such
    task. A fully read operation's every stored chain, voided reports' included, is checked here, but no voided
    report is built; ``history_view`` adds histories to a detail's public form."""
    if ref in facts["active_loaded"]:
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
    current = facts["current_tasks"].get(ref)
    latest_pause = facts["latest_pauses"].get(ref)
    open_pause = (
        OperationOpenPause(
            pause_ref=latest_pause["pause_ref"],
            paused_at=latest_pause["paused_at"],
            reason=latest_pause["reason"],
        )
        if latest_pause is not None and latest_pause["closed_kind"] is None
        else None
    )
    finish_estimate_row = facts["finish_estimates"].get(ref)
    return project_execution(
        work,
        reports,
        current_task_ref=None if current is None else current["task_ref"],
        comparison_task_ref=facts["comparison_tasks"].get(ref),
        plan_identity=facts["plan"],
        open_pause=open_pause,
        finish_estimate=None if finish_estimate_row is None else finish_estimate_row["estimated_finish_at"],
        has_effective_pause=ref in facts["effective_paused"],
    )


def project_loaded_operation(facts, ref):
    """``ref``'s projection measured against its live operation: the source, piece and batch quantity the
    operation and its batch hold now (``_project_loaded``)."""
    return _project_loaded(facts, ref, facts["operations"][ref])


def project_archived_operation(facts, ref, task):
    """``ref``'s projection measured against the work its task row ``task`` froze in the comparison plan, the
    version being viewed (``_project_loaded``): the row's ``source``, ``piece_id`` and ``batch_quantity`` give the
    target quantity and its basis (``target_quantity``, the rule that wrote the row's ``quantity``) and the report
    fields required, so deleting or changing the batch or operation later leaves a review of that version as it was
    published. Whether the operation identity is still valid stays the live fact, so a deleted operation keeps its
    ``operation_retired`` gap.

    The work is a mapping of its own: the snapshot's shared operation rows, which write contexts check against,
    stay the live ones."""
    work = {
        "operation_ref": ref,
        "identity_active": facts["operations"][ref]["identity_active"],
        "source": task["source"],
        "piece_id": task["piece_id"],
        "batch_quantity": task["batch_quantity"],
    }
    return _project_loaded(facts, ref, work)


def project_loaded_fact_map(facts) -> AdmittedExecutionProjections:
    """The one projection map of preflight, run admission, the adoption check and trial: one load without history
    (``ExecutionLedgerReader.load``), read in its ledger snapshot and projected after it, effective reports only, in
    the load's ref order with its single ``plan_identity``."""
    return AdmittedExecutionProjections(
        by_ref={ref: project_loaded_operation(facts, ref) for ref in facts["operations"]},
        plan_identity=facts["plan"],
    )


def active_report_resource_refs(facts) -> FrozenSet[str]:
    """Every machine and operator the active report rows (``active_reports``) of one load without history record, read
    before anything is projected. In a ledger snapshot no load with history has read, those rows are all its effective
    reports."""
    return frozenset(
        ref
        for group in facts["active_reports"].values()
        for row in group
        for ref in (row["actual_machine_ref"], row["actual_operator_ref"])
        if ref is not None
    )


# 一次装载交出的按工序合并的事实：分块装载逐块并入，两种模式同形。
_MERGED_FACTS = ("operations", "active_loaded", "active_reports", "reports", "voids", "current_tasks",
                 "comparison_tasks", "latest_pauses", "finish_estimates", "effective_paused")


def _require_open(scope) -> None:
    if scope.sealed:
        raise RuntimeError(
            "Execution ledger facts are read only inside their ledger read snapshot: read these operations, tasks, "
            "resources or the current plan in the command's read transaction (Phase 1) before computing outside it"
        )


def _fill_tasks(scope, cache, read, refs, plan_ref):
    """Read with ``read(refs, plan_ref)`` the tasks of ``refs`` the plan's map in ``cache`` has not mapped yet; the
    request-local map is returned."""
    stored = cache.setdefault(plan_ref, {})
    missing = [ref for ref in refs if ref not in stored]
    if missing:
        _require_open(scope)
        result = {row["operation_ref"]: row for row in read(missing, plan_ref)}
        stored.update((ref, result.get(ref)) for ref in missing)
    return stored


def unvoided_report_count(facts) -> int:
    """Reports of one ledger load (``facts["reports"]``) that its void facts (``facts["voids"]``) have not voided."""
    voids = facts["voids"]
    return sum(report_ref not in voids for group in facts["reports"].values() for report_ref in group)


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

    def charge(self, used: int, facts) -> int:
        """``used`` plus the events of ``facts`` (one chunk's load); refused once the total passes the limit."""
        if self.effective_reports:
            events = unvoided_report_count(facts) + sum(len(rows) for rows in facts["active_reports"].values())
        else:
            events = (sum(len(history) for group in facts["reports"].values() for history in group.values())
                      + len(facts["voids"])
                      + sum(row["revision_count"] for rows in facts["active_reports"].values() for row in rows))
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
    # 两种任务映射各按计划缓存，工序在那一版没有这种任务时记 None：在用任务（工序身份有效、所在批次未在那一版登记撤出，
    # 当前任务、报工安排与执行范围只认它）和版本归档任务（那一版发布的排程行本身，按计划编号对照时只读它；已持有对照任务号
    # 的读者不读它）。
    in_use_tasks: Dict[str, Dict[str, Optional[Dict[str, Any]]]] = field(default_factory=dict)
    archived_tasks: Dict[str, Dict[str, Optional[Dict[str, Any]]]] = field(default_factory=dict)
    resources: Dict[str, Any] = field(default_factory=dict)
    #: 读快照结束即封存：之后只读已读进这份缓存的事实，缺的事实不再查库，按调用方没在读事务里预读拒绝。
    sealed: bool = False
    fact_changes: Dict[Tuple[str, str, Any, Any, Any, Any], Optional[Dict[str, Any]]] = field(default_factory=dict)
    facts: Dict[str, Any] = field(
        default_factory=lambda: {
            "loaded": set(),
            "active_loaded": set(),
            "active_reports": {},
            "reports": {},
            "voids": {},
            "progress_loaded": set(),
            "latest_pauses": {},
            "finish_estimates": {},
            "effective_paused": set(),
        }
    )

    @property
    def conn(self):
        return self.reader.conn

    def bind_current_plan(self, plan: Optional[dict]) -> None:
        """注入这份读快照的当前正式计划身份（没有正式计划时为 None）：同一读快照里已读出最新正式计划头行的调用方交出它，
        ``ExecutionLedgerReader.current_plan`` 不再另查。"""
        self.plan = plan
        self.plan_read = True


class ExecutionLedgerReader:
    def __init__(self, conn, *, current_plan_provider: Optional[Callable[[PlanCatalog], Optional[dict]]]):
        self.conn = conn
        self.current_plan_provider = current_plan_provider
        self.repo = WorkbenchExecutionRepository(conn)
        self.progress_repo = OperationExecutionProgressRepository(conn)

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
        if missing:
            _require_open(scope)
        for start in range(0, len(missing), MAX_OPERATIONS):
            stored.update(self.repo.operation_rows(missing[start:start + MAX_OPERATIONS]))
        result = {ref: stored[ref] for ref in values if ref in stored}
        if len(result) != len(values):
            reject("工序关联资料缺失，请刷新重选；仍无法打开时请联系维护人员。", "entity_not_found", 404)
        return result

    def current_task_map(self, scope: ExecutionLedgerReadScope, operation_refs):
        """``operation_refs`` 在当前正式计划里仍在用的任务，按工序编号；没有在用任务的工序不在里面，没有当前正式计划时为空。"""
        plan = self.current_plan(scope)
        if plan is None:
            return {}
        refs = list(operation_refs)
        stored = _fill_tasks(scope, scope.in_use_tasks, self.repo.in_use_task_rows, refs, plan["plan_ref"])
        return {ref: stored[ref] for ref in refs if stored[ref] is not None}

    def _archived_task_map(self, scope: ExecutionLedgerReadScope, refs, plan_ref):
        """``refs`` 在 ``plan_ref`` 这一版发布时的任务；没有对照计划时为空。"""
        if plan_ref is None:
            return {}
        stored = _fill_tasks(scope, scope.archived_tasks, self.repo.archived_task_rows, refs, plan_ref)
        return {ref: row for ref in refs if (row := stored[ref]) is not None}

    def resources(self, scope: ExecutionLedgerReadScope, refs):
        refs = sorted(set(refs))
        stored = scope.resources
        missing = [ref for ref in refs if ref not in stored]
        if missing:
            _require_open(scope)
            found = {row["ref"]: row for row in self.repo.resources(missing)}
            stored.update((ref, found.get(ref)) for ref in missing)
        return [stored[ref] for ref in refs if stored[ref] is not None]

    def closed_out_operation_refs(self, scope: ExecutionLedgerReadScope, facts) -> FrozenSet[str]:
        """``facts``（``scope`` 这份读快照的一次装载）里已结案退出当前正式计划的工序编号集合。

        结案退出：工序有效、在当前正式计划里没有在用安排，所属批次整批台账完工且不在当前正式计划的在用底盘里，并曾排入
        此前的正式计划。这类工序的原报工只能补齐或更正有效工时和备注。工序都在当前正式计划里或没有当前正式计划时不读库。"""
        plan = facts["plan"]
        outside = [ref for ref in facts["operations"] if ref not in facts["current_tasks"]]
        if plan is None or not outside:
            return frozenset()
        _require_open(scope)
        return self.repo.closed_out_operation_refs(outside, plan["version"])

    # ---- snapshots and projections ----

    @contextmanager
    def read_snapshot(self, *, plan_catalog: Optional[PlanCatalog] = None):
        """One cached ledger view per read transaction; a caller's open transaction is joined, never nested.
        Opening it reads nothing: every fact is read on first use inside the transaction. Leaving it seals the view:
        what it read stays readable, a fact it has not read is refused (``_require_open``) instead of being read later
        from a newer database state."""
        with ExitStack() as owned:
            if not self.conn.in_transaction:
                owned.enter_context(TransactionManager(self.conn).transaction())
            scope = ExecutionLedgerReadScope(reader=self, plan_catalog=plan_catalog)
            try:
                yield scope
            finally:
                scope.sealed = True

    @contextmanager
    def resumed(self, scope: ExecutionLedgerReadScope):
        """Read into the sealed ``scope`` again for the length of a read transaction its caller proved still sees the
        database state ``scope`` was read at (``command_prefetch.read_at_stamp``); leaving it seals ``scope`` again."""
        scope.sealed = False
        try:
            yield scope
        finally:
            scope.sealed = True

    def _plan_catalog(self, scope: ExecutionLedgerReadScope) -> PlanCatalog:
        if scope.plan_catalog is None:
            scope.plan_catalog = PlanCatalog(self.conn)
        return scope.plan_catalog

    def current_plan(self, scope: ExecutionLedgerReadScope):
        if not scope.plan_read:
            _require_open(scope)
            scope.plan = (
                None
                if self.current_plan_provider is None
                else self.current_plan_provider(self._plan_catalog(scope))
            )
            scope.plan_read = True
        return scope.plan

    def _bind_plan_tasks(self, scope: ExecutionLedgerReadScope, operations, *, comparison_plan_ref,
                         comparison_task_refs):
        """The chunk's in-use tasks in the current plan, its comparison task refs by operation and the current plan.

        Known ``comparison_task_refs`` are taken as given; otherwise the comparison plan's archived tasks are read
        (none without a comparison plan)."""
        plan = self.current_plan(scope)
        current = self.current_task_map(scope, operations)
        if comparison_task_refs is not None:
            comparison = {ref: comparison_task_refs[ref] for ref in operations}
        else:
            if comparison_plan_ref is not None and (plan is None or comparison_plan_ref != plan["plan_ref"]):
                # 对照计划按快照的计划目录准入一次：目录按计划编号缓存解析结果，分块装载再来时不再查库。
                self._plan_catalog(scope).bindings.resolve_plan(comparison_plan_ref)
            archived = self._archived_task_map(scope, list(operations), comparison_plan_ref)
            comparison = {ref: row["task_ref"] for ref, row in archived.items()}
        return current, comparison, plan

    def load(
        self,
        scope: ExecutionLedgerReadScope,
        operation_refs,
        *,
        comparison_plan_ref=None,
        comparison_task_refs: Optional[Mapping[str, str]] = None,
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

        The comparison side is given at most one way, never both: ``comparison_plan_ref`` names the plan whose
        archived task of each operation is read, ``comparison_task_refs`` gives each operation's comparison task ref a
        reader already holds (the task rows it loads the operations for), and nothing is read for it. Without either
        there is no comparison task. The known refs never enter the in-use task cache: an operation withdrawn from
        the plan keeps ``current_task_ref`` None and its known ``comparison_task_ref``.
        """
        refs = list(dict.fromkeys(public_ref(ref) for ref in operation_refs))
        if len(refs) > MAX_OPERATIONS:
            # Fill the current plan's in-use and the comparison plan's archived request-local task maps once for the
            # whole cohort, so the chunked loads below reuse them instead of querying the plans again per chunk;
            # operation and report facts still use their bounded loads.
            plan = self.current_plan(scope)
            if plan is not None:
                _fill_tasks(scope, scope.in_use_tasks, self.repo.in_use_task_rows, refs, plan["plan_ref"])
            if comparison_plan_ref is not None:
                _fill_tasks(scope, scope.archived_tasks, self.repo.archived_task_rows, refs, comparison_plan_ref)
        result = self._load(scope, refs[:MAX_OPERATIONS], comparison_plan_ref=comparison_plan_ref,
                            comparison_task_refs=comparison_task_refs, include_history=include_history,
                            event_limit=event_limit, used=0)
        used = 0 if event_limit is None else event_limit.charge(0, result)
        for start in range(MAX_OPERATIONS, len(refs), MAX_OPERATIONS):
            batch = self._load(scope, refs[start:start + MAX_OPERATIONS], comparison_plan_ref=comparison_plan_ref,
                               comparison_task_refs=comparison_task_refs, include_history=include_history,
                               event_limit=event_limit, used=used)
            if event_limit is not None:
                used = event_limit.charge(used, batch)
            for key in _MERGED_FACTS:
                result[key].update(batch[key])
        return result

    def _load(self, scope: ExecutionLedgerReadScope, refs, *, comparison_plan_ref, comparison_task_refs,
              include_history: bool, event_limit: Optional[ReportEventLimit], used: int):
        """One bounded chunk of admitted ``refs``; its repository reads stop at the cohort's remaining
        ``event_limit`` budget after ``used`` events, and the caller charges the chunk.

        Both modes return the same facts (``_MERGED_FACTS`` and ``plan``): a load with history reads every
        operation fully, so its ``active_loaded`` is empty and its ``active_reports`` too."""
        operations = self._operation_rows(scope, refs)
        current_tasks, comparison_tasks, plan = self._bind_plan_tasks(
            scope, operations, comparison_plan_ref=comparison_plan_ref, comparison_task_refs=comparison_task_refs
        )
        stored = scope.facts
        missing_progress = [ref for ref in operations if ref not in stored["progress_loaded"]]
        if missing_progress:
            _require_open(scope)
            progress = self.progress_repo.execution_progress(missing_progress)
            stored["latest_pauses"].update(progress.latest_pauses)
            stored["finish_estimates"].update(progress.finish_estimates)
            stored["effective_paused"].update(progress.effective_paused)
            stored["progress_loaded"].update(missing_progress)
        latest_pauses = {ref: stored["latest_pauses"][ref] for ref in operations if ref in stored["latest_pauses"]}
        finish_estimates = {ref: stored["finish_estimates"][ref] for ref in operations if ref in stored["finish_estimates"]}
        effective_paused = {ref for ref in operations if ref in stored["effective_paused"]}
        if not include_history:
            missing_active = [
                ref for ref in operations if ref not in stored["active_loaded"] and ref not in stored["loaded"]
            ]
            if missing_active:
                _require_open(scope)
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
                "latest_pauses": latest_pauses,
                "finish_estimates": finish_estimates,
                "effective_paused": effective_paused,
                "plan": plan,
            }
        missing = {ref: row for ref, row in operations.items() if ref not in stored["loaded"]}
        if missing:
            _require_open(scope)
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
        return {"operations": operations, "active_loaded": set(), "active_reports": {}, "reports": reports,
                "voids": voids, "current_tasks": current_tasks, "comparison_tasks": comparison_tasks,
                "latest_pauses": latest_pauses, "finish_estimates": finish_estimates,
                "effective_paused": effective_paused, "plan": plan}
