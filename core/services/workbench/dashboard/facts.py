"""Current-official and unified execution adapters under one caller read snapshot.

``load`` and the single-item loads only read inside that snapshot; the delivery rows, the delivery view and the
resource pressure are projected from what they read on first use, after the snapshot closes."""

from collections import deque
from dataclasses import dataclass
from typing import AbstractSet, Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Tuple, cast

from core.infrastructure.connection_guards import query_only
from core.models.content import content_text
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_dashboard import MAX_FACT_ROWS
from core.models.workbench_plan_scope import PlanReadScope
from core.services.material.stage_availability import MaterialReadiness, fold_batch_arrivals, row_reviewed
from core.services.workbench import messages
from core.services.workbench.execution.ledger import ExecutionLedgerService
from core.services.workbench.facts.source_revisions import DASHBOARD_SOURCE_KEYS, read_source_revisions
from core.services.workbench.plan.delivery import (
    OfficialDeliveryCache,
    PlanDelivery,
    PlanDeliveryAdmission,
    admit_plan_delivery,
    admit_plan_delivery_batch,
    plan_delivery_view,
)
from core.services.workbench.plan.occupancy import EMPTY_VERSION_OCCUPANCY, VersionOccupancy
from core.services.workbench.plan.projection import project_plan, project_tasks
from core.services.workbench.plan.read_context import PlanReadContext
from data.repositories.workbench_dashboard_source_repo import DashboardSourceRepository

from .calendar_capture import (
    ResourceCalendarCapture,
    ResourcePressureMetrics,
    capture_resource_calendar,
    project_resource_pressure,
)
from .catalogs import candidate_catalog
from .downtime import DowntimeHits, count_downtime_overlaps, downtime, scan_downtime_hits, stored_time
from .execution import actual, assessed_count
from .planned_basis import count_planned_basis, resolve_planned_basis
from .projection import (
    MaterialBatchFact,
    category,
    extract_material_batch_fact,
    project_material_batch_fact,
)

_MATERIAL_FACT_BATCH_CHUNK = 100
_MATERIAL_FACT_LIMIT_MESSAGE = (
    "全库物料需求或到料记录超过值班台单次评估上限，未截断或改报零风险；"
    "请切到「影响分析」按页查看待排批次，或到「批次管理」筛选核对。"
)


def source_issue(code, message):
    return {"code": code, "message": message}


@dataclass(frozen=True)
class DashboardMaterialFacts:
    """Bounded material readiness facts captured inside one read snapshot for list and service reads."""

    over_limit: bool
    facts: Tuple[MaterialBatchFact, ...]
    unknown_count: int
    batch_count: int


def material_category_summary(material: DashboardMaterialFacts) -> Dict[str, Any]:
    """Base category summary shared by cached board and service projection."""
    if material.over_limit:
        return category(
            "unavailable",
            issues=[source_issue("material_fact_limit", _MATERIAL_FACT_LIMIT_MESSAGE)],
        )
    return category(
        "loaded" if material.batch_count else "no_data",
        assessed=material.batch_count - material.unknown_count,
        unknown=material.unknown_count,
    )


def _extract_material_chunk(
    repo: DashboardSourceRepository,
    chunk: Sequence[Mapping[str, Any]],
    req_rows: Sequence[Mapping[str, Any]],
    day: str,
) -> List[MaterialBatchFact]:
    req_ids = [row["id"] for row in req_rows]
    totals, arrival_revisions = fold_batch_arrivals(
        req_rows,
        repo.iter_arrivals(req_ids),
        day,
    )
    mat_rows = repo.rows_in("Materials", "material_id", [row["material_id"] for row in req_rows])
    by_material = {row["material_id"]: row for row in mat_rows}
    availability = MaterialReadiness(
        requirements=req_rows,
        day_arrival_totals=totals,
        arrival_revisions=arrival_revisions,
    )
    return [
        extract_material_batch_fact(batch, availability, availability.readiness_diagnostics(batch, day), by_material)
        for batch in chunk
    ]


def load_material_batch_facts(
    repo: DashboardSourceRepository,
    batches: Sequence[Mapping[str, Any]],
    day: str,
) -> List[MaterialBatchFact]:
    """Read and extract ``MaterialBatchFact`` for a targeted set of active batches in bounded whole-batch chunks.

    Zero material SQL when ``batches`` is empty; streams arrivals via ``fold_batch_arrivals`` and releases each
    chunk's raw rows immediately before advancing to the next chunk."""
    if not batches:
        return []
    pending_chunks = deque(
        batches[offset : offset + _MATERIAL_FACT_BATCH_CHUNK]
        for offset in range(0, len(batches), _MATERIAL_FACT_BATCH_CHUNK)
    )
    facts: List[MaterialBatchFact] = []
    while pending_chunks:
        chunk = pending_chunks.popleft()
        if len(chunk) == 1:
            req_rows = repo.child_rows("BatchMaterials", "batch_id", chunk[0]["batch_id"])
        else:
            try:
                req_rows = repo.rows_in("BatchMaterials", "batch_id", [row["batch_id"] for row in chunk])
            except WorkbenchCommandRejected as exc:
                if exc.code != "query_too_large":
                    raise
                mid = len(chunk) // 2
                pending_chunks.appendleft(chunk[mid:])
                pending_chunks.appendleft(chunk[:mid])
                continue
        facts.extend(_extract_material_chunk(repo, chunk, req_rows, day))
    return facts


def capture_dashboard_material(
    repo: DashboardSourceRepository,
    batches: Sequence[Mapping[str, Any]],
    handled_refs: AbstractSet[str],
    day: str,
) -> DashboardMaterialFacts:
    """Capture material readiness facts under the caller's read snapshot.

    When full-table ``BatchMaterials`` or ``BatchMaterialArrivals`` exceeds ``MAX_FACT_ROWS``, skip the full scan
    (marking the category unavailable) while still evaluating active handled batches through the same
    ``load_material_batch_facts`` primitive used by detail and command reads."""
    over_limit = (
        repo.count_rows("BatchMaterials") > MAX_FACT_ROWS
        or repo.count_rows("BatchMaterialArrivals") > MAX_FACT_ROWS
    )
    if over_limit:
        handled_batches = [batch for batch in batches if batch["ref"] in handled_refs]
        return DashboardMaterialFacts(
            over_limit=True,
            facts=tuple(load_material_batch_facts(repo, handled_batches, day)),
            unknown_count=0,
            batch_count=len(batches),
        )
    req_rows = repo.table("BatchMaterials")
    arr_rows = repo.table("BatchMaterialArrivals")
    availability = MaterialReadiness(requirements=req_rows, arrivals=arr_rows)
    selected: List[Tuple[Mapping[str, Any], Dict[str, Any]]] = []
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
    mat_rows = repo.rows_in("Materials", "material_id", referenced_ids)
    by_material = {row["material_id"]: row for row in mat_rows}
    facts = tuple(
        extract_material_batch_fact(batch, availability, diagnosis, by_material)
        for batch, diagnosis in selected
    )
    return DashboardMaterialFacts(
        over_limit=False,
        facts=facts,
        unknown_count=unknown,
        batch_count=len(batches),
    )


class DashboardFacts:
    def __init__(self, conn, now, *, delivery_cache: Optional[OfficialDeliveryCache] = None):
        self.conn, self.now = conn, now
        self.delivery_cache = delivery_cache
        self.repo: DashboardSourceRepository
        # The snapshot's plan context; its identity cache serves every dashboard identity lookup.
        self.context: PlanReadContext
        self.raw: Dict[str, Any] = {}
        self.plan, self.tasks = None, []
        self.item_plan_ref: Optional[str] = None
        # 读快照里读出的交付准入与计划范围；逐批交付、汇总与交付视图在首次使用时由它们一次投影。
        self._delivery_admission: Optional[PlanDeliveryAdmission] = None
        self._delivery_scope: Optional[PlanReadScope] = None
        self._plan_delivery: Optional[PlanDelivery] = None
        self._delivery: Optional[Dict[str, Any]] = None
        self.plan_state, self.plan_issues = "no_official_plan", []
        self.task_rows, self.execution_facts = [], None
        # 当前正式计划里已退出在用的任务（工序身份已失效或所在批次已登记撤出）到它有没有计划基准行：时间线与原计划
        # 占用照常展示这些归档行，现场催报、报工与停机评估及人员机台资格告警都不评估它们。
        self.exited_tasks: Dict[str, bool] = {}
        # The physical rows' frozen occupancy segments, read from this version's ScheduleFrozenSegments.
        self.occupancy: VersionOccupancy = EMPTY_VERSION_OCCUPANCY
        self.planned_task_rows, self.planned_tasks = [], []
        self.planned_basis_count: int = 0
        self.candidates = {"state": "unavailable", "run_count": None, "issues": []}
        # 读快照里读出的计划窗口日历来源；资源压力在首次使用时由它投影。
        self._calendar_capture: Optional[ResourceCalendarCapture] = None
        self._pressure: Optional[Tuple[Dict[str, Any], Optional[ResourcePressureMetrics]]] = None
        self.downtime_total: int = 0
        self.downtime_page: List[Dict[str, Any]] = []
        self.analysis_machines: Dict[str, Tuple[str, str]] = {}
        self._observations = {}
        self._downtime_recorded_at: Dict[int, str] = {}
        self._downtime_hits: Optional[DowntimeHits] = None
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
        include_planned_basis: bool = False,
    ):
        """Read sources under the caller's snapshot; downstream projections work on them without SQLite."""
        with query_only(self.conn):
            self.repo = DashboardSourceRepository(self.conn)
            self.context = PlanReadContext(self.conn)
            return self._load_sources(
                include_candidates=include_candidates,
                include_execution=include_execution,
                include_downtime_revisions=include_downtime_revisions,
                include_planned_basis=include_planned_basis,
            )

    def _load_sources(
        self,
        *,
        include_candidates,
        include_execution,
        include_downtime_revisions,
        include_planned_basis=False,
    ):
        for table in ("SchemaVersion", "Batches"):
            self.raw[table] = self.repo.table(table)
        with self.context.read_scope():
            self._captured_plan(
                self.context,
                include_execution=include_execution,
                include_downtime_revisions=include_downtime_revisions,
                include_planned_basis=include_planned_basis,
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

    @property
    def delivery_items(self) -> List[Dict[str, Any]]:
        """这一版逐批交付；没有准入时为空。"""
        return [] if self._delivery_admission is None else self._projected_delivery().items

    def _projected_delivery(self) -> PlanDelivery:
        """交付准入的逐批交付与汇总，在读快照外投影一次。"""
        if self._plan_delivery is None:
            self._plan_delivery = cast(PlanDeliveryAdmission, self._delivery_admission).project(carrier="dashboard")
        return self._plan_delivery

    @property
    def delivery_batch_refs(self) -> List[str]:
        """交付准入的逐批永久编号（与 ``delivery_items`` 同序）：读快照里定位来源映射只要它，不投影交付。"""
        if self._delivery_admission is None:
            return []
        return [head["batch_ref"] for head in self.raw["version_batches"].values()]

    @property
    def delivery(self) -> Optional[Dict[str, Any]]:
        """整份看板的当前正式计划交付视图；单条读取与没有正式计划时为 None。"""
        if self._delivery is None and self._delivery_scope is not None:
            self._delivery = plan_delivery_view(self._delivery_scope, self._projected_delivery())
        return self._delivery

    @property
    def pressure(self) -> Dict[str, Any]:
        return self._pressure_projection()[0]

    @property
    def pressure_metrics(self) -> Optional[ResourcePressureMetrics]:
        return self._pressure_projection()[1]

    def _pressure_projection(self) -> Tuple[Dict[str, Any], Optional[ResourcePressureMetrics]]:
        """计划窗口的资源压力，由日历来源投影一次；没有正式计划时只有空问题清单。"""
        if self._pressure is None:
            capture = self._calendar_capture
            self._pressure = ({"issues": []}, None) if capture is None else project_resource_pressure(capture)
        return self._pressure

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

    def downtime_hits(self) -> DowntimeHits:
        """在用本厂计划任务与有效停机的逐条重叠及命中明细：单快照只让内核扫一次，停机列表、单条处置与重叠计数共用。"""
        if self._downtime_hits is None:
            self._downtime_hits = scan_downtime_hits(self)
        return self._downtime_hits

    def downtime_overlap_count(self) -> int:
        """与停机有重叠的在用本厂计划任务条数：本快照已有明细扫描时复用它的计数，否则只让内核按计数模式数。"""
        if self._downtime_hits is not None:
            return self._downtime_hits.response.overlapped_task_count
        return count_downtime_overlaps(self)

    def recorded_downtime_time(self, row) -> str:
        """停机记录登记时刻的界面文本；同一快照里每条记录（按 id）最多换算一次。"""
        key = row["id"]
        if key not in self._downtime_recorded_at:
            self._downtime_recorded_at[key] = stored_time(row["created_at"])
        return self._downtime_recorded_at[key]

    def _set_planned_basis(
        self,
        version: int,
        plan_ref: str,
        task_rows: List[Dict[str, Any]],
        tasks: List[Dict[str, Any]],
        *,
        include_execution: bool,
        include_planned_basis: bool = False,
    ) -> None:
        """装配在用任务的计划基准供报工评估，或只数它们供非执行视图计数；已退出在用的任务不评估。"""
        exited = self.exited_tasks
        if include_execution or include_planned_basis:
            planned_rows, planned_tasks = resolve_planned_basis(
                self.conn, version, plan_ref, task_rows, tasks
            )
            if not exited:
                self.planned_task_rows = planned_rows
                self.planned_tasks = planned_tasks
                return
            in_use = [index for index, task in enumerate(planned_tasks) if task["task_ref"] not in exited]
            self.planned_task_rows = [planned_rows[index] for index in in_use]
            self.planned_tasks = [planned_tasks[index] for index in in_use]
            return
        self.planned_basis_count = count_planned_basis(self.conn, version, task_rows) - sum(exited.values())

    def _captured_plan(self, context, *, include_execution, include_downtime_revisions, include_planned_basis=False):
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
        admission = admit_plan_delivery(
            context,
            entry,
            scope,
            scoped_rows=original_rows,
            delivery_cache=self.delivery_cache,
        )
        self._set_delivery(admission, version_batches=context.version_batches(version))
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
            identities,
            include_execution=include_execution,
            include_downtime_revisions=include_downtime_revisions,
            include_planned_basis=include_planned_basis,
        )

    def _load_plan(
        self,
        context,
        entry,
        scope,
        plan,
        original_rows,
        resources,
        *,
        include_execution,
        include_downtime_revisions,
        include_planned_basis=False,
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
            include_planned_basis=include_planned_basis,
        )
        # 仅收录这一版的批次头（含整批待料批次），不混入 Batches 全表待排批次。
        self.raw["analysis_batch_refs"] = {
            batch_id: head["batch_ref"] for batch_id, head in self.raw["version_batches"].items()
        }
        self.plan = plan
        self.plan_state = "loaded"
        self._calendar_capture = capture_resource_calendar(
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
        self._delivery_scope = scope

    def _project_tasks(self, plan_ref, version: int, rows):
        """The physical rows' tasks under this version's frozen history segments."""
        self.occupancy = self.context.version_occupancy(version, rows)
        self.tasks = project_tasks(plan_ref, rows, self.occupancy)

    def _load_execution(self):
        exited = self.exited_tasks
        refs = (
            [row["operation_ref"] for row in self.task_rows if row["task_ref"] not in exited]
            if exited
            else [row["operation_ref"] for row in self.task_rows]
        )
        ledger = ExecutionLedgerService(self.conn, current_plan_provider=None)
        with ledger.read_snapshot(plan_catalog=self.context.catalog) as scope:
            self.execution_facts = ledger.load(scope, refs, include_history=False)

    def load_material_item(self, batch_ref):
        """Read only the single batch's readiness closure under the caller's snapshot."""
        day = self.now.date().isoformat()
        with query_only(self.conn):
            self.repo = DashboardSourceRepository(self.conn)
            batch_row = self.repo.active_batch_by_ref(batch_ref)
            if batch_row is None:
                return []
            facts = load_material_batch_facts(self.repo, (batch_row,), day)
        return [project_material_batch_fact(facts[0])]

    def load_plan_item(self, identity, *, include_diagnosis: bool = True):
        """Read only the official plan header and the single item's source closure."""
        with query_only(self.conn):
            self.repo = DashboardSourceRepository(self.conn)
            self.context = PlanReadContext(self.conn)
            with self.context.read_scope():
                self._load_scoped_plan_item(self.context, identity, include_diagnosis=include_diagnosis)

    def _load_scoped_plan_item(self, context, identity, *, include_diagnosis: bool = True):
        history = context.repo.latest_history_row()
        if history is None:
            self.plan_issues = [source_issue("no_official_plan", "当前没有正式计划，未改读候选结果。")]
            return
        ref = history["plan_ref"]
        entry, _ = context.selected(ref)
        self.item_plan_ref = ref
        category_name = identity["category"]
        if category_name == "delivery":
            self._load_delivery_item(context, entry, identity["batch_ref"], include_diagnosis=include_diagnosis)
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

    def _set_delivery(self, admission, *, version_batches=None):
        """这一版交付准入（逐批交付由它投影）与各批的版本批次头（交付来源修订按它核对）。"""
        if version_batches is not None:
            self.raw["version_batches"] = version_batches
        else:
            self.raw["version_batches"] = {item.batch["batch_id"]: item.batch for item in admission.batches}
        self._delivery_admission = admission

    def _load_delivery_item(self, context, entry, batch_ref, *, include_diagnosis: bool = True):
        """One batch's delivery under the same per-batch rule as the list; nothing is read for a batch the plan
        neither arranges nor defers."""
        admission = admit_plan_delivery_batch(context, entry.version, batch_ref, include_diagnosis=include_diagnosis)
        if admission is None:
            return
        self.raw["Schedule"] = admission.rows
        self._set_delivery(admission)
