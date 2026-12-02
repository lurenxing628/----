"""Raw, SELECT-only facts used by batch projections and transaction guards."""

from contextlib import contextmanager
from typing import Any, Callable, Dict, Iterator, Mapping, Optional, Tuple

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.material.stage_availability import classify_stage_target
from core.services.workbench.facts.source_revisions import BATCH_SOURCE_KEYS, read_source_revisions
from data.repositories.workbench_batch_facts_repo import BATCH_FACT_TABLES, WorkbenchBatchFactsRepository
from data.repositories.workbench_identity_repo import WorkbenchIdentityRepository
from data.repositories.workbench_plan_identity_repo import WorkbenchPlanIdentityRepository

from .execution import EMPTY_EXECUTION_SNAPSHOT, load_execution, project_execution_snapshot
from .resource_choices import OperationChoiceFacts
from .scope import BatchFactScope, facts_fingerprint


@contextmanager
def read_transaction(conn):
    if conn.in_transaction:
        yield
        return
    with TransactionManager(conn).transaction():
        yield


class BatchFacts:
    def __init__(self, conn, logger=None, *, material_day: str):
        """``material_day`` is the factory-local day this reader counts arrivals up to; every snapshot and
        command scope it opens shares it."""
        self.conn = conn
        self.material_day = material_day
        self.repo = WorkbenchBatchFactsRepository(conn, logger=logger)
        self.identities = WorkbenchIdentityRepository(conn, logger=logger)
        self.plan_refs = WorkbenchPlanIdentityRepository(conn, logger=logger)

    def read_revisions(self) -> Dict[str, Any]:
        with read_transaction(self.conn):
            return read_source_revisions(self.conn, BATCH_SOURCE_KEYS)

    def load_choices(self):
        with read_transaction(self.conn):
            return self.repo.choice_tables()

    def _populate_bounded_operation_facts(
        self, tables: Dict[str, Any]
    ) -> Tuple[Dict[int, str], Mapping[str, Any]]:
        """``tables`` 里这些工序的正式计划引用数（写回 ``tables``），连同它们的永久编号与台账输入。"""
        op_ids = [row["id"] for row in tables["BatchOperations"]]
        tables["plan_reference_counts"] = self.repo.plan_reference_counts(op_ids)
        operation_refs = self.plan_refs.operation_refs_by_ids(op_ids)
        execution = load_execution(self.conn, operation_refs.values())
        return operation_refs, execution

    def capture_closure(
        self,
        target_refs: Tuple[str, ...],
        *,
        revisions: Dict[str, Any],
        readiness: Optional[Mapping[str, Any]] = None,
        inspected: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Capture stage-2 bounded closure for <=100 page refs inside the caller's read transaction; ``readiness`` and
        ``inspected`` are the same transaction's material readiness tables and ``gap_check_tables`` covering these
        batches, sliced instead of re-read."""
        if not target_refs:
            return {
                "tables": {
                    **{table: [] for table in BATCH_FACT_TABLES},
                    "outsourcing_receipt_counts": {},
                    "plan_reference_counts": {},
                },
                "operation_refs": {},
                "execution": EMPTY_EXECUTION_SNAPSHOT,
                "revisions": revisions,
            }
        tables = self.repo.closure_batch_tables(target_refs, readiness=readiness, inspected=inspected)
        operation_refs, execution = self._populate_bounded_operation_facts(tables)
        return {
            "tables": tables,
            "operation_refs": operation_refs,
            "execution": execution,
            "revisions": revisions,
        }

    def _capture_in_transaction(self, scope: BatchFactScope) -> Dict[str, Any]:
        """The tables, operation refs and execution facts ``scope``'s mode reads, in the caller's read transaction;
        the caller adds the source revisions when it binds them."""
        mode = scope.mode
        if mode in ("single_template", "single_instance", "single_split"):
            if scope.target_ref is None:
                raise ValueError(f"Single-batch mode {mode!r} requires target_ref")
            batch_identity, batch_row = scope.batch_with_identity(scope.target_ref)
            tables: Dict[str, Any] = self.repo.single_batch_tables(
                batch_row,
                batch_identity,
                include_template=(mode == "single_template"),
                include_batch_codes=(mode == "single_split"),
                extra_refs=scope.extra_refs,
            )
            operation_refs, execution = self._populate_bounded_operation_facts(tables)
        elif mode == "import_preview":
            if scope.query_filter is None:
                raise ValueError("Mode 'import_preview' requires query_filter")
            tables = self.repo.import_preview_tables(
                scope.query_filter["batch_codes"],
                scope.query_filter["part_nos"],
                import_mode=scope.query_filter["import_mode"],
                quantity_values_by_code=scope.query_filter["quantity_values_by_code"],
                ready_values_by_code=scope.query_filter["ready_values_by_code"],
            )
            operation_refs, execution = self._populate_bounded_operation_facts(tables)
        elif mode == "batch_refs":
            if scope.target_refs is None:
                raise ValueError("Mode 'batch_refs' requires target_refs")
            # 只给导出预检解析所选批次身份与签快照票，仅查 WorkbenchEntityRefs，不读 Batches/Parts。
            tables = self.repo.scoped_batch_refs(scope.target_refs)
            operation_refs = {}
            execution = None
        elif mode == "batch_export":
            if scope.target_refs is None:
                raise ValueError("Mode 'batch_export' requires target_refs")
            # 导出只读批次头、各批三态与物料齐套，交给只吃这些事实的 BatchExportProjection；不读零件、工序行与台账明细。
            tables = self.repo.export_tables(scope.target_refs)
            operation_refs = {}
            execution = None
        elif scope.target_refs is not None:
            tables = self.repo.closure_batch_tables(
                scope.target_refs, include_batch_codes=(mode == "batch_copy")
            )
            operation_refs, execution = self._populate_bounded_operation_facts(tables)
        else:
            tables = self.repo.whole_tables()
            tables["plan_reference_counts"] = self.repo.plan_reference_counts()
            operation_refs = self.plan_refs.operation_refs_by_ids([row["id"] for row in tables["BatchOperations"]])
            execution = load_execution(self.conn, operation_refs.values())
        return {"tables": tables, "operation_refs": operation_refs, "execution": execution}

    @staticmethod
    def project_captured(raw: Dict[str, Any], *, material_day: str) -> Dict[str, Any]:
        facts: Dict[str, Any] = {
            **raw["tables"],
            "operation_refs": raw["operation_refs"],
            "revisions": raw["revisions"],
            "material_day": material_day,
        }
        if raw["execution"] is not None:
            facts["execution"] = project_execution_snapshot(raw["execution"])
        return facts

    def load_for_scope(self, scope: BatchFactScope) -> Dict[str, Any]:
        with read_transaction(self.conn):
            reused = (
                scope.revisions is not None
                and scope.command
                and scope.stamp is not None
                and self.conn.in_transaction
                and self.conn.total_changes == scope.stamp
            )
            revisions = scope.revisions if reused else read_source_revisions(self.conn, BATCH_SOURCE_KEYS)
            raw = {**self._capture_in_transaction(scope), "revisions": revisions}
        facts = self.project_captured(raw, material_day=scope.material_day)
        scope.facts = facts
        scope.revisions = facts["revisions"]
        if scope.command and self.conn.in_transaction:
            scope.stamp = self.conn.total_changes
        return facts

    @contextmanager
    def detached_read_snapshot(
        self,
        *,
        bind: Optional[Callable[[str], Any]],
        mode: str = "collection",
        target_ref: Optional[str] = None,
        target_refs: Optional[Tuple[str, ...]] = None,
        query_filter: Optional[Mapping[str, Any]] = None,
    ) -> Iterator[BatchFactScope]:
        """Keep one materialized snapshot while projection runs without a DB lock; when ``bind`` is supplied, it
        verifies/rebinds the fingerprint before the tables are read, and the scope keeps that same fingerprint.

        An existing caller transaction is never committed or released here.
        """
        day = self.material_day
        with read_transaction(self.conn):
            revisions = read_source_revisions(self.conn, BATCH_SOURCE_KEYS)
            fingerprint = facts_fingerprint(revisions, day)
            if bind is not None:
                bind(fingerprint)
            scope = BatchFactScope(
                self,
                fingerprint=fingerprint,
                mode=mode,
                target_ref=target_ref,
                target_refs=target_refs,
                query_filter=query_filter,
            )
            raw = {**self._capture_in_transaction(scope), "revisions": revisions}
        scope.facts = self.project_captured(raw, material_day=day)
        try:
            yield scope
        finally:
            scope.clear()

    def operation_choice_facts(self, batch_ref: str, operation_ref: str) -> OperationChoiceFacts:
        """Admit the operation as one of its active batch's by a single point lookup, then read the resource catalogs.

        A missing or retired batch, or an operation of another batch, is rejected before any catalog is read. Choices
        only fill a form and bind no read snapshot, so no source revision is read."""
        with read_transaction(self.conn):
            operation = self.repo.operation_choice_row(batch_ref, operation_ref)
            if operation is None:
                raise WorkbenchCommandRejected("entity_not_found", "这道工序已失效或不属于当前批次，请刷新后重新选择。", 404)
            catalogs = self.repo.operation_choice_tables()
        return OperationChoiceFacts(operation, catalogs)


_UNREFERENCED_MESSAGES = {
    "outsourcing": "这个批次已有外协发出或回厂登记，不能删除、重建工序、改数量或更换工序供应商，以免原登记无法继续核对回厂。",
    "protected": "这个批次已经进了正式计划或已有现场报工，不能删除、重建工序或改数量。",
}
#: 本批工序被其他批次物料需求反向绑定为使用工序时，删除与更新工艺都会撞上外键约束；命令与页面能力共用同一条阻断文案。
FOREIGN_MATERIAL_STAGE_DELETE_BLOCKED = "这个批次的工序还被其他批次的物料需求绑定为使用工序，请先到对应批次解除使用工序绑定，再删除批次。"
FOREIGN_MATERIAL_STAGE_SYNC_BLOCKED = "本批工序还被其他批次的物料需求绑定为使用工序，请先到对应批次解除使用工序绑定，再更新工艺。"
_DELETE_MESSAGES = {
    "quantity_splits": "这个批次有数量拆分记录，需保留原批与子批以核对数量，不能删除。",
    "materials": "这个批次还挂着物料需求，不能直接删除。",
    "foreign_material_stages": FOREIGN_MATERIAL_STAGE_DELETE_BLOCKED,
}
#: 从工艺更新工序要删掉本批全部工序再按模板重建，被物料需求绑定为使用工序的工序不能删；命令与页面能力都按这一条拒绝。
MATERIAL_STAGE_SYNC_BLOCKED = "物料需求已绑定本批使用工序，请先在物料需求中改为开工前用料，再更新工艺并重新选择使用工序。"


def unreferenced_blocker(*, has_outsourcing: bool, is_protected: bool) -> Optional[str]:
    if has_outsourcing:
        return "outsourcing"
    if is_protected:
        return "protected"
    return None


def delete_blocker(
    *, has_quantity_splits: bool, has_materials: bool, has_foreign_material_stages: bool
) -> Optional[str]:
    """删除在 unreferenced_blocker 之外多出的限制；调用方先过 unreferenced_blocker。"""
    if has_quantity_splits:
        return "quantity_splits"
    if has_materials:
        return "materials"
    if has_foreign_material_stages:
        return "foreign_material_stages"
    return None


def require_unreferenced(relations):
    """relations 是调用方已按同一份 facts 算好的这一批关联；逐批循环时先 index_relations 一次再传进来。"""
    blocker = unreferenced_blocker(
        has_outsourcing=bool(relations["outsourcing_reference_count"]),
        is_protected=relations["protected"],
    )
    if blocker is not None:
        raise WorkbenchCommandRejected("constraint_conflict", _UNREFERENCED_MESSAGES[blocker])


def require_delete_allowed(relations):
    """删除在 require_unreferenced 之外多出的限制；已过永久保护检查的调用方直接调本函数。"""
    blocker = delete_blocker(
        has_quantity_splits=bool(relations["quantity_splits"]),
        has_materials=bool(relations["materials"]),
        has_foreign_material_stages=relations["has_foreign_material_stages"],
    )
    if blocker is not None:
        raise WorkbenchCommandRejected("constraint_conflict", _DELETE_MESSAGES[blocker])


def require_deletable(relations):
    require_unreferenced(relations)
    require_delete_allowed(relations)


def _index_outsourcing_receipt_counts(facts, result):
    counts = facts["outsourcing_receipt_counts"]
    if not counts:
        return
    for row in facts["WorkbenchEntityRefs"]:
        if row["kind"] == "batch" and row["active"]:
            cnt = counts.get(row["ref"], 0)
            if cnt and row["entity_key"] in result:
                result[row["entity_key"]]["outsourcing_reference_count"] = cnt


def index_relations(facts):
    result = {
        row["batch_id"]: {
            "operations": [],
            "plan_reference_count": 0,
            "report_count": 0,
            "materials": [],
            "outsourcing_reference_count": 0,
            "quantity_splits": [],
            "stage_by_req": {},
            "invalid_stage_reqs": {},
            "has_own_stage_refs": False,
            "has_foreign_material_stages": False,
        }
        for row in facts["Batches"]
    }
    _index_outsourcing_receipt_counts(facts, result)
    for row in facts["BatchQuantitySplits"]:
        for owner in {row["source_batch_id"], row["child_batch_id"]}:
            if owner in result:
                result[owner]["quantity_splits"].append(row)
    projections = facts["execution"]["projections"]
    ops_by_id = {}
    for row in facts["BatchOperations"]:
        ops_by_id[row["id"]] = row
        group = result[row["batch_id"]]
        group["operations"].append(row)
        group["plan_reference_count"] += facts["plan_reference_counts"].get(row["id"], 0)
        ref = facts["operation_refs"][row["id"]]
        group["report_count"] += len(projections[ref].reports)
    req_owner = {}
    for row in facts["BatchMaterials"]:
        req_owner[row["id"]] = row["batch_id"]
        if row["batch_id"] in result:
            result[row["batch_id"]]["materials"].append(row)
    for stage in facts["BatchMaterialStages"]:
        req_id, op_id = stage["requirement_id"], stage["operation_id"]
        owner_batch = req_owner.get(req_id)
        target_op = ops_by_id.get(op_id)
        if owner_batch is None:
            if target_op is not None:
                result[target_op["batch_id"]]["has_foreign_material_stages"] = True
            continue
        belongs_to_batch, problem = classify_stage_target(owner_batch, target_op)
        if belongs_to_batch:
            owner_group = result[owner_batch]
            owner_group["has_own_stage_refs"] = True
            if problem is None:
                owner_group["stage_by_req"][req_id] = target_op
            else:
                owner_group["invalid_stage_reqs"][req_id] = problem
        else:
            if owner_batch in result:
                result[owner_batch]["invalid_stage_reqs"][req_id] = problem
            if target_op is not None:
                result[target_op["batch_id"]]["has_foreign_material_stages"] = True
    for group in result.values():
        # 排进过计划、有报工、有外协登记的批次都受保护。存活工序的台账只会因超报而无效，超报必先有报工。
        group["protected"] = bool(
            group["plan_reference_count"] or group["report_count"] or group["outsourcing_reference_count"]
        )
        group["has_valid_material_stages"] = bool(group["stage_by_req"])
    return result
