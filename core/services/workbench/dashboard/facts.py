"""Current-official and unified execution adapters under one caller read snapshot."""

from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple, cast

from core.infrastructure.connection_guards import query_only
from core.models.content import content_text
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_dashboard import MAX_FACT_ROWS, bounded
from core.models.workbench_plan_scope import PlanReadScope
from core.services.material.stage_availability import MaterialReadiness, fold_batch_arrivals, row_reviewed
from core.services.workbench import messages
from core.services.workbench.execution.ledger import ExecutionLedgerService
from core.services.workbench.facts.delivery_projection import project_delivery_batch
from core.services.workbench.facts.source_revisions import DASHBOARD_SOURCE_KEYS, read_source_revisions
from core.services.workbench.plan.delivery import admit_plan_delivery, plan_delivery_batch, plan_delivery_view
from core.services.workbench.plan.occupancy import EMPTY_SEED_SEGMENTS, SeedSegmentsRead, read_execution_seed_segments
from core.services.workbench.plan.projection import project_plan, project_tasks
from core.services.workbench.plan.read_context import PlanReadContext
from data.repositories.schedule_planned_basis_repo import SchedulePlannedBasisRepository
from data.repositories.workbench_dashboard_source_repo import DashboardSourceRepository
from data.repositories.workbench_plan_delivery_repo import WorkbenchPlanDeliveryRepository

from .calendar_capture import ResourcePressureMetrics, capture_resource_pressure
from .catalogs import candidate_catalog
from .downtime import downtime, downtime_index
from .execution import actual, assessed_count
from .projection import project_material_batch_observation


def source_issue(code, message):
    return {"code": code, "message": message}


class DashboardFacts:
    def __init__(self, conn, now):
        self.conn, self.now = conn, now
        self.repo: DashboardSourceRepository
        # The snapshot's plan context; its identity cache serves every dashboard identity lookup.
        self.context: PlanReadContext
        self.raw: Dict[str, Any] = {}
        self.plan, self.delivery, self.tasks = None, None, []
        self.item_plan_ref: Optional[str] = None
        self.delivery_items: List[Dict[str, Any]] = []
        self.plan_state, self.plan_issues = "no_official_plan", []
        self.task_rows, self.execution_facts = [], None
        # The physical rows' execution-seed segments, read under this snapshot with their tasks.
        self.seed_read = SeedSegmentsRead(EMPTY_SEED_SEGMENTS, None)
        self.planned_task_rows, self.planned_tasks = [], []
        self.planned_basis_count: int = 0
        self.pressure = {"issues": []}
        self.candidates = {"state": "unavailable", "run_count": None, "issues": []}
        self.pressure_metrics: Optional[ResourcePressureMetrics] = None
        self.downtime_total: int = 0
        self.downtime_page: List[Dict[str, Any]] = []
        self.analysis_machines: Dict[str, Tuple[str, str]] = {}
        self._observations = {}
        self._downtime_index: Optional[Dict[str, Any]] = None
        self._plan_batch_ids: Optional[FrozenSet[str]] = None
        self._pending_batches: Optional[List[Dict[str, Any]]] = None

    @staticmethod
    def precheck_binding(conn, scope, binding, *, source_keys=DASHBOARD_SOURCE_KEYS) -> Dict[str, int]:
        """This snapshot's source revisions; a token issued under another scope or other revisions is stale before
        anything loads.

        Every dashboard-scope token binds the revisions its read was admitted under (``ReadBinding.revisions``), and
        equal revisions mean equal source facts: a binding that passes here is rebound without comparing again."""
        revisions = read_source_revisions(conn, source_keys)
        if binding is not None and (binding.scope != content_text(scope) or binding.revisions != revisions):
            raise WorkbenchCommandRejected("snapshot_stale", messages.STALE)
        return revisions

    def load(
        self,
        *,
        include_candidates: bool = True,
        include_execution: bool = True,
        include_downtime_revisions: bool = True,
    ):
        """Read sources under the caller's snapshot; downstream projections work on them without SQLite."""
        with query_only(self.conn):
            self.repo = DashboardSourceRepository(self.conn)
            self.context = PlanReadContext(self.conn)
            return self._load_sources(
                include_candidates=include_candidates,
                include_execution=include_execution,
                include_downtime_revisions=include_downtime_revisions,
            )

    def _load_sources(self, *, include_candidates, include_execution, include_downtime_revisions):
        for table in ("SchemaVersion", "Batches"):
            self.raw[table] = self.repo.table(table)
        with self.context.read_scope():
            self._captured_plan(
                self.context,
                include_execution=include_execution,
                include_downtime_revisions=include_downtime_revisions,
            )
        # 待排池按这份集合剔除已排入当前正式计划（含待料）或已有报工的批次。
        if self._plan_batch_ids is not None:
            self.raw["scheduled_or_reported_batch_ids"] = (
                self._plan_batch_ids | self.repo.reported_active_batch_ids()
            )
        else:
            self.raw["scheduled_or_reported_batch_ids"] = frozenset()
        if include_candidates:
            self.candidates = candidate_catalog(self.conn)
        return self

    def pending_batches(self) -> List[Dict[str, Any]]:
        """待排批次：未排入当前正式计划（含待料）且尚无报工的活跃批次，单快照算一次复用。"""
        if self._pending_batches is None:
            scheduled_or_reported = self.raw["scheduled_or_reported_batch_ids"]
            self._pending_batches = [
                row for row in self.raw["Batches"] if row["batch_id"] not in scheduled_or_reported
            ]
        return self._pending_batches

    def load_pending_materials(self, batches: Sequence[Mapping[str, Any]]) -> None:
        """在同一读快照内仅读取当前待排页批次的物料需求、已复核需求当日到料归约及有效物料档案。"""
        day = self.now.date().isoformat()
        with query_only(self.conn):
            req_rows = self.repo.rows_in("BatchMaterials", "batch_id", [row["batch_id"] for row in batches])
            reviewed_ids = [row["id"] for row in req_rows if row_reviewed(row)]
            self.raw["BatchMaterials"] = req_rows
            self.raw["day_arrival_totals"] = self.repo.reviewed_arrival_totals(reviewed_ids, day)
            self.raw["Materials"] = self.repo.rows_in(
                "Materials", "material_id", [row["material_id"] for row in req_rows]
            )

    def load_downtime_page(self, *, number: int, size: int) -> None:
        offset = (number - 1) * size
        if offset >= self.downtime_total:
            self.downtime_page = []
            return
        with query_only(self.conn):
            self.downtime_page = self.repo.page_active_downtimes(
                tuple(self.analysis_machines), limit=size, offset=offset
            )

    def observations(self, category):
        """List and analysis share each full projection and summary; a caller that changes a summary copies it."""
        if category not in self._observations:
            self._observations[category] = {"actual": actual, "downtime": downtime}[category](self)
        return self._observations[category]

    def execution_count(self):
        """报工评估条数，与 ``observations("actual")`` 的行数同一资格口径：已缓存时直接复用行数，否则只数资格、不装配报工投影。"""
        if "actual" in self._observations:
            return len(self._observations["actual"][0])
        return assessed_count(self)

    def downtime_index(self):
        """One parse of the captured downtime rows, shared by the downtime list and overlap count."""
        if self._downtime_index is None:
            self._downtime_index = downtime_index(
                self.raw["MachineDowntimes"],
                self.raw["machine_downtime_revisions"],
            )
        return self._downtime_index

    def _resolve_planned_basis(
        self,
        version: int,
        plan_ref: str,
        task_rows: List[Dict[str, Any]],
        tasks: List[Dict[str, Any]],
        *,
        task_ref: Optional[str] = None,
    ):
        """解析物理任务行对应的计划基准行与独立投影：纯 planned 复用物理行，含非 planned 时按当前版本读原计划。"""
        if all(row["basis_kind"] == "planned" for row in task_rows):
            return task_rows, tasks
        planned_rows = SchedulePlannedBasisRepository(self.conn).list_rows(
            version,
            window=None,
            finish_bounds_us=None,
            batch_ids=(),
            task_ref=task_ref,
        )
        planned_identities = self.context.resource_identities(planned_rows)
        # A planned-basis row is arranged as the original plan, so it occupies its own row, no report segments.
        return planned_rows, project_tasks(plan_ref, planned_rows, planned_identities, None)

    def has_plan_batch_ref(self, batch_ref: str) -> bool:
        """``batch_ref`` 是否属于当前快照正式计划覆盖的批次（含已排程与整批待料批次）。"""
        return self.plan_state == "loaded" and any(
            ref == batch_ref for ref in self.raw["analysis_batch_refs"].values()
        )

    def _count_planned_basis(
        self,
        version: int,
        task_rows: List[Dict[str, Any]],
    ) -> int:
        """非执行视图产出具备计划基准的任务条数：已读 planned 行直接计数，含非 planned 时按 SQL COUNT(*) 补齐。"""
        planned_count = sum(row["basis_kind"] == "planned" for row in task_rows)
        if planned_count == len(task_rows):
            return planned_count
        return planned_count + SchedulePlannedBasisRepository(self.conn).count_non_planned_basis_rows(version)

    def _set_planned_basis(
        self,
        version: int,
        plan_ref: str,
        task_rows: List[Dict[str, Any]],
        tasks: List[Dict[str, Any]],
        *,
        include_execution: bool,
        task_ref: Optional[str] = None,
    ) -> None:
        """装配计划基准供报工评估或非执行计数使用。"""
        if include_execution:
            planned_rows, planned_tasks = self._resolve_planned_basis(
                version, plan_ref, task_rows, tasks, task_ref=task_ref
            )
            self.planned_task_rows = planned_rows
            self.planned_tasks = planned_tasks
            return
        self.planned_basis_count = self._count_planned_basis(version, task_rows)

    def _captured_plan(self, context, *, include_execution, include_downtime_revisions):
        history = context.repo.latest_history_row()
        if history is None:
            self.plan_issues = [source_issue("no_official_plan", "当前没有正式计划，未改读候选结果。")]
            return
        version = history["version"]
        ref = history["plan_ref"]
        original_rows = context.schedule_rows(version)
        self.raw["Schedule"] = original_rows
        entry, _ = context.selected(ref)
        plan = project_plan(entry, ref)

        self.item_plan_ref = ref
        scope = PlanReadScope(ref)
        admission = admit_plan_delivery(
            context,
            entry,
            scope,
            scoped_rows=original_rows,
            active_batches={row["batch_id"]: (row, row["ref"]) for row in self.raw["Batches"]},
        )
        # 交付准入已合并当前正式计划的排程批次与待料批次，待排池直接复用，不再重读 ScheduleHistory / BatchOperations。
        self._plan_batch_ids = (
            frozenset(item.batch["batch_id"] for item in admission.batches)
            | frozenset(admission.missing_batch_ids)
        )
        # 看板逐批只看本批闭包，全局原因不连坐（单条读取同口径）；兄弟批次读不出时其余批次照常评估。
        self.delivery_items = admission.items(scope_issues=())
        identities = self.context.resource_identities(original_rows)
        self._load_plan(
            context,
            entry,
            scope,
            plan,
            original_rows,
            admission,
            identities,
            include_execution=include_execution,
            include_downtime_revisions=include_downtime_revisions,
        )

    def _load_plan(
        self,
        context,
        entry,
        scope,
        plan,
        original_rows,
        admission,
        resources,
        *,
        include_execution,
        include_downtime_revisions,
    ):
        self.task_rows = original_rows
        # 完整执行视图先读整版有效报工供种子实占段与报工评估复用；非执行视图直接零台账查库。
        if include_execution:
            self._load_execution()
        self._project_tasks(
            scope.plan_ref,
            original_rows,
            resources,
            active_reports_by_op=self.execution_facts["active_reports"] if self.execution_facts is not None else None,
        )
        selected = context.calendar_selection(entry, scope)
        plan_machine_ids = [row["machine_id"] for row in original_rows if row["machine_id"] is not None]
        if self.seed_read.segments is not None:
            plan_machine_ids.extend(self.seed_read.segments.identities["machine"])
        win_start_us, win_end_us = selected.window.bounds_us
        self.raw["Machines"] = self.repo.rows_in("Machines", "machine_id", plan_machine_ids)
        self.raw["MachineDowntimes"] = self.repo.window_downtimes(
            plan_machine_ids, start_us=win_start_us, end_us=win_end_us
        )
        if include_downtime_revisions:
            planned_internal_machines = [
                r["machine_id"]
                for r in original_rows
                if r["source"] == "internal" and r["basis_kind"] == "planned" and r["machine_id"] is not None
            ]
            self.raw["machine_downtime_revisions"] = self.repo.machine_downtime_revisions(planned_internal_machines)
        else:
            self.raw["machine_downtime_revisions"] = {}
        analysis_machines: Dict[str, Tuple[str, str]] = {}
        for task, raw in zip(self.tasks, original_rows):
            if task["machine_ref"] is not None and raw["source"] == "internal":
                analysis_machines.setdefault(raw["machine_id"], (task["machine_ref"], raw["machine_name"]))
        if self.seed_read.segments is not None:
            for key, identity in self.seed_read.segments.identities["machine"].items():
                analysis_machines.setdefault(key, (identity.ref, self.seed_read.segments.labels["machine", key]))
        self.analysis_machines = analysis_machines
        self.downtime_total = self.repo.count_active_downtimes(tuple(self.analysis_machines))
        self._set_planned_basis(
            entry.version,
            scope.plan_ref,
            original_rows,
            self.tasks,
            include_execution=include_execution,
        )
        # 仅收录计划内任务与正式计划交付准入批次（不混入 Batches 全表待排批次）。
        self.raw["analysis_batch_refs"] = {
            item.batch["batch_id"]: item.batch_ref for item in admission.batches
        }
        self.plan = plan
        self.plan_state = "loaded"
        self.pressure, self.pressure_metrics = capture_resource_pressure(
            self.conn,
            selected=selected,
            scope=scope,
            resources=resources,
            machines=self.raw["Machines"],
            downtimes=self.raw["MachineDowntimes"],
            schema_version=self.raw["SchemaVersion"],
            plan_tasks=(self.tasks, self.task_rows),
            seed_read=self.seed_read,
        )
        # 分类汇总与分析交付沿用正式计划口径（全局原因让每批都不能宣称完成）；没有全局原因时两种口径相同。
        planned = admission.items(scope_issues=admission.scope_issues) if admission.scope_issues else self.delivery_items
        self.delivery = plan_delivery_view(scope, planned)

    def _project_tasks(self, plan_ref, rows, resources, *, active_reports_by_op):
        """The physical rows' tasks under their execution-seed segments, read from the loaded ledger's active reports
        when reports were loaded, or read directly for ``execution_seed`` rows otherwise."""
        self.seed_read = read_execution_seed_segments(self.conn, rows, active_reports_by_op=active_reports_by_op)
        self.tasks = project_tasks(plan_ref, rows, resources, self.seed_read.segments)

    def _load_execution(self):
        plan_ref = cast(str, self.item_plan_ref)
        ledger = ExecutionLedgerService(self.conn)
        with ledger.read_snapshot(plan_catalog=self.context.catalog) as scope:
            refs = [row["operation_ref"] for row in self.task_rows]
            self.execution_facts = ledger.load(
                scope, refs, comparison_plan_ref=plan_ref, include_history=False
            )

    def load_material_item(self, batch_ref):
        """Read only the single batch's readiness closure under the caller's snapshot."""
        day = self.now.date().isoformat()
        with query_only(self.conn):
            self.repo = DashboardSourceRepository(self.conn)
            batch_row = self.repo.active_batch_by_ref(batch_ref)
            if batch_row is None:
                return []
            batch_id = batch_row["batch_id"]
            req_rows = self.repo.child_rows("BatchMaterials", "batch_id", batch_id)
            req_ids = [row["id"] for row in req_rows]
            totals, arrival_revisions = fold_batch_arrivals(
                req_rows,
                self.repo.iter_arrivals(req_ids),
                day,
            )
            mat_rows = self.repo.rows_in(
                "Materials",
                "material_id",
                [row["material_id"] for row in req_rows],
            )
        availability = MaterialReadiness(
            requirements=req_rows,
            day_arrival_totals=totals,
            arrival_revisions=arrival_revisions,
        )
        return [project_material_batch_observation(batch_row, availability, mat_rows, day)]

    def load_plan_item(self, identity):
        """Read only the official plan header and the single item's source closure."""
        with query_only(self.conn):
            self.repo = DashboardSourceRepository(self.conn)
            self.context = PlanReadContext(self.conn)
            with self.context.read_scope():
                self._load_scoped_plan_item(self.context, identity)

    def _load_scoped_plan_item(self, context, identity):
        history = context.repo.latest_history_row()
        if history is None:
            self.plan_issues = [source_issue("no_official_plan", "当前没有正式计划，未改读候选结果。")]
            return
        ref = history["plan_ref"]
        entry, _ = context.selected(ref)
        self.item_plan_ref = ref
        category_name = identity["category"]
        if category_name == "delivery":
            self._load_delivery_item(context, entry, identity["batch_ref"])
        else:
            self._load_task_item(context, entry, category_name, identity["task_ref"])

    def _load_task_item(self, context, entry, category_name, task_ref):
        version = entry.version
        raw_row = context.repo.get_schedule_row_by_task_ref(version, task_ref)
        if raw_row is None or (
            category_name == "downtime"
            and (raw_row["source"] != "internal" or raw_row["basis_kind"] != "planned")
        ):
            return
        rows = [raw_row]
        identities = self.context.resource_identities(rows)
        self.task_rows = rows
        if category_name == "actual":
            self._load_execution()
        # 单条处置只评估这道工序的报工或停机重叠，用不到实占段：任务按自己的安排行投影，不展开执行种子的报工分段，
        # 也不读那些分段的实际设备人员身份。
        self.tasks = project_tasks(cast(str, self.item_plan_ref), rows, identities, None)
        if category_name == "actual":
            self._set_planned_basis(
                version,
                cast(str, self.item_plan_ref),
                rows,
                self.tasks,
                include_execution=True,
                task_ref=task_ref,
            )
            return
        machine_id = raw_row["machine_id"]
        if machine_id is not None:
            self.raw = {
                "Machines": self.repo.point_rows("Machines", "machine_id", machine_id),
                "MachineDowntimes": self.repo.window_downtimes(
                    [machine_id], start_us=raw_row["start_us"], end_us=raw_row["end_us"]
                ),
                "machine_downtime_revisions": self.repo.machine_downtime_revisions([machine_id]),
            }
        else:
            self.raw = {"Machines": [], "MachineDowntimes": [], "machine_downtime_revisions": {}}

    def _load_delivery_item(self, context, entry, batch_ref):
        """One batch's delivery under the same per-batch rule as the list; nothing is read for a batch the plan
        neither arranges nor defers."""
        version = entry.version
        deferred = context.history_documents(version).deferred_operation_ids
        batch_row = self.repo.active_batch_by_ref(batch_ref)
        if batch_row is None:
            return
        batch_id = batch_row["batch_id"]
        delivery_repo = WorkbenchPlanDeliveryRepository(self.conn)
        operations_by_batch, schedule_rows = delivery_repo.list_delivery_operations_and_tasks(
            version, [batch_id], schedule_limit=MAX_FACT_ROWS + 1
        )
        rows = bounded(schedule_rows, MAX_FACT_ROWS)
        operation_ids = frozenset(operations_by_batch[batch_id])
        if not rows and not (operation_ids & deferred):
            return
        self.raw["Batches"] = [batch_row]
        self.raw["Schedule"] = rows
        item = plan_delivery_batch(batch_row, batch_ref, rows, operation_ids)
        self.delivery_items = [project_delivery_batch(item, deferred_operation_ids=deferred, scope_issues=())]
