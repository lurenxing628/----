"""Current-official and unified execution adapters under one caller read snapshot."""

from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple, cast

from core.infrastructure.connection_guards import query_only
from core.models.content import content_text
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_plan_scope import PlanReadScope
from core.services.material.stage_availability import MaterialReadiness, fold_batch_arrivals, row_reviewed
from core.services.workbench import messages
from core.services.workbench.execution.ledger import ExecutionLedgerService
from core.services.workbench.facts.source_revisions import DASHBOARD_SOURCE_KEYS, read_source_revisions
from core.services.workbench.plan.delivery import admit_plan_delivery, admit_plan_delivery_batch, plan_delivery_view
from core.services.workbench.plan.occupancy import EMPTY_VERSION_OCCUPANCY, VersionOccupancy
from core.services.workbench.plan.projection import project_plan, project_tasks
from core.services.workbench.plan.read_context import PlanReadContext
from data.repositories.schedule_lineage_sql import is_planned_basis_row
from data.repositories.schedule_planned_basis_repo import SchedulePlannedBasisRepository
from data.repositories.workbench_dashboard_source_repo import DashboardSourceRepository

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
        # 当前正式计划里已退出在用的任务（工序身份已失效或所在批次已登记撤出）到它有没有计划基准行：时间线与原计划
        # 占用照常展示这些归档行，现场催报、报工与停机评估及人员机台资格告警都不评估它们。
        self.exited_tasks: Dict[str, bool] = {}
        # The physical rows' frozen occupancy segments, read from this version's gantt graph.
        self.occupancy: VersionOccupancy = EMPTY_VERSION_OCCUPANCY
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
        # 待排池按这份集合剔除当前正式计划在用底盘的批次（含整批待料）或已有报工的批次。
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
        """待排批次：不在当前正式计划在用底盘（含整批待料）且尚无报工的活跃批次，单快照算一次复用。"""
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
        """解析物理任务行对应的计划基准行与独立投影：全是计划基准行时复用物理行，否则按当前版本读原计划。"""
        if all(is_planned_basis_row(row) for row in task_rows):
            return task_rows, tasks
        planned_rows = SchedulePlannedBasisRepository(self.conn).list_rows(
            version,
            window=None,
            finish_bounds_us=None,
            batch_ids=(),
            task_ref=task_ref,
        )
        # A planned-basis row is arranged as the original plan, so it occupies its own row, no report segments.
        return planned_rows, project_tasks(plan_ref, planned_rows, None)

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
        """非执行视图产出具备计划基准的任务条数：已读计划基准行直接计数，其余行按 SQL COUNT(*) 补齐。"""
        planned_count = sum(is_planned_basis_row(row) for row in task_rows)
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
        """装配在用任务的计划基准供报工评估，或只数它们供非执行视图计数；已退出在用的任务不评估。"""
        exited = self.exited_tasks
        if include_execution:
            planned_rows, planned_tasks = self._resolve_planned_basis(
                version, plan_ref, task_rows, tasks, task_ref=task_ref
            )
            if not exited:
                self.planned_task_rows = planned_rows
                self.planned_tasks = planned_tasks
                return
            in_use = [index for index, task in enumerate(planned_tasks) if task["task_ref"] not in exited]
            self.planned_task_rows = [planned_rows[index] for index in in_use]
            self.planned_tasks = [planned_tasks[index] for index in in_use]
            return
        self.planned_basis_count = self._count_planned_basis(version, task_rows) - sum(exited.values())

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
        # 交付、分析定位只读这一版自有的批次头与待料工序，批次删改或同号重建都不改变这版的回看。
        admission = admit_plan_delivery(context, entry, scope, scoped_rows=original_rows)
        self._set_delivery(admission)
        # 待排池按当下在用底盘剔除：已删除或登记撤出的批次不算排入，同号重建的新批次是另一个身份。
        self._plan_batch_ids = self.repo.active_chassis_batch_ids(version)
        self.exited_tasks = self.repo.exited_tasks(version)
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
        self._project_tasks(scope.plan_ref, entry.version, original_rows)
        if include_execution:
            self._load_execution()
        selected = context.calendar_selection(entry, scope)
        plan_machine_ids = [row["machine_id"] for row in original_rows if row["machine_id"] is not None]
        plan_machine_ids.extend(
            identity.entity_key
            for identity in self.occupancy.identities["machine"].values()
            if identity.active
        )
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
                analysis_machines.setdefault(raw["machine_id"], (task["machine_ref"], raw["machine_label"]))
        for key, identity in self.occupancy.identities["machine"].items():
            if identity.active:
                analysis_machines.setdefault(
                    identity.entity_key, (identity.ref, self.occupancy.labels["machine", key])
                )
        self.analysis_machines = analysis_machines
        self.downtime_total = self.repo.count_active_downtimes(tuple(self.analysis_machines))
        self._set_planned_basis(
            entry.version,
            scope.plan_ref,
            original_rows,
            self.tasks,
            include_execution=include_execution,
        )
        # 仅收录这一版的批次头（含整批待料批次），不混入 Batches 全表待排批次。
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
            occupancy=self.occupancy,
            exited_task_refs=self.exited_tasks.keys(),
        )
        self.delivery = plan_delivery_view(scope, self.delivery_items)

    def _project_tasks(self, plan_ref, version: int, rows):
        """The physical rows' tasks under this version's frozen history segments."""
        self.occupancy = self.context.version_occupancy(version, rows)
        self.tasks = project_tasks(plan_ref, rows, self.occupancy)

    def _load_execution(self):
        plan_ref = cast(str, self.item_plan_ref)
        exited = self.exited_tasks
        refs = (
            [row["operation_ref"] for row in self.task_rows if row["task_ref"] not in exited]
            if exited
            else [row["operation_ref"] for row in self.task_rows]
        )
        ledger = ExecutionLedgerService(self.conn)
        with ledger.read_snapshot(plan_catalog=self.context.catalog) as scope:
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
        # 已退出在用的任务不评估：它原有的处置按当前未评估列出。
        self.exited_tasks = self.repo.exited_tasks(version, task_ref=task_ref)
        if task_ref in self.exited_tasks:
            return
        rows = [raw_row]
        self.task_rows = rows
        if category_name == "actual":
            self._load_execution()
        # 单条处置只评估这道工序的报工或停机重叠，用不到实占段：任务按自己的安排行投影，不展开执行种子的报工分段，
        # 也不读那些分段的实际设备人员身份。
        self.tasks = project_tasks(cast(str, self.item_plan_ref), rows, None)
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

    def _set_delivery(self, admission):
        """这一版交付准入的逐批交付与各批的版本批次头（交付来源修订按它核对）。"""
        self.raw["version_batches"] = {item.batch["batch_id"]: item.batch for item in admission.batches}
        self.delivery_items = admission.items()

    def _load_delivery_item(self, context, entry, batch_ref):
        """One batch's delivery under the same per-batch rule as the list; nothing is read for a batch the plan
        neither arranges nor defers."""
        admission = admit_plan_delivery_batch(context, entry.version, batch_ref)
        if admission is None:
            return
        self.raw["Schedule"] = admission.rows
        self._set_delivery(admission)
