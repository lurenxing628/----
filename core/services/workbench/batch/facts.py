"""Raw, SELECT-only facts used by batch projections and transaction guards."""

from contextlib import contextmanager
from typing import Any, Callable, Collection, Dict, Iterator, Mapping, NamedTuple, Optional, Tuple

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_batch import split_code_candidates
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.process.workflow_state import project_part_workflow
from core.services.workbench.facts.source_revisions import BATCH_SOURCE_KEYS, read_source_revisions
from data.repositories.workbench_batch_choice_repo import WorkbenchBatchChoiceRepository
from data.repositories.workbench_batch_closure_repo import WorkbenchBatchClosureRepository
from data.repositories.workbench_batch_entry_repo import WorkbenchBatchEntryRepository
from data.repositories.workbench_batch_list_repo import WorkbenchBatchListRepository
from data.repositories.workbench_batch_membership_repo import WorkbenchBatchMembershipRepository
from data.repositories.workbench_batch_single_repo import WorkbenchSingleBatchRepository
from data.repositories.workbench_identity_repo import WorkbenchIdentityRepository
from data.repositories.workbench_plan_identity_repo import WorkbenchPlanIdentityRepository
from data.repositories.workbench_template_lineage_repo import WorkbenchTemplateLineageRepository

from .execution import load_execution, project_execution_snapshot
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
        self.listing = WorkbenchBatchListRepository(conn, logger=logger)
        self.closures = WorkbenchBatchClosureRepository(conn, logger=logger)
        self.single = WorkbenchSingleBatchRepository(conn, logger=logger)
        self.entry = WorkbenchBatchEntryRepository(conn, logger=logger)
        self.choices = WorkbenchBatchChoiceRepository(conn, logger=logger)
        self.memberships = WorkbenchBatchMembershipRepository(conn, logger=logger)
        self.identities = WorkbenchIdentityRepository(conn, logger=logger)
        self.plan_refs = WorkbenchPlanIdentityRepository(conn, logger=logger)
        self.lineage = WorkbenchTemplateLineageRepository(conn, logger=logger)

    def read_revisions(self) -> Dict[str, Any]:
        with read_transaction(self.conn):
            return read_source_revisions(self.conn, BATCH_SOURCE_KEYS)

    def current_fingerprint(self) -> str:
        """轻量来源修订指纹：只读来源修订，不触碰业务表。"""
        return facts_fingerprint(self.read_revisions(), self.material_day)

    def load_choices(self):
        with read_transaction(self.conn):
            return self.choices.choice_tables()

    def _populate_bounded_operation_facts(
        self, tables: Dict[str, Any], *, member_ids: Collection[str] = ()
    ) -> Tuple[Dict[int, str], Mapping[str, Any]]:
        """``tables`` 里这些批次（连同 ``member_ids``，同一次读取）的当前计划状态（写回 ``tables``），连同这些批次工序的永久
        编号与台账输入。"""
        tables["plan_memberships"] = self.memberships.plan_memberships(
            [*(row["batch_id"] for row in tables["Batches"]), *member_ids]
        )
        op_ids = [row["id"] for row in tables["BatchOperations"]]
        operation_refs = self.plan_refs.operation_refs_by_ids(op_ids)
        execution = load_execution(self.conn, operation_refs.values())
        return operation_refs, execution

    def _stage_targets(
        self, bound: Collection[int], card_refs: Mapping[int, str], parent_refs: Mapping[int, str]
    ) -> Dict[int, Optional[int]]:
        """卡上有用料绑定的每道工序（``bound`` 是非空的工序编号集合，``card_refs`` 是卡的工序及永久编号）在父批对应的工序：
        模板工序永久编号相同的那一道，父批没有这一道为 None。同一批里一道模板工序只生出一道工序，所以配对是确定的。
        一次读这些卡工序与父批全部工序的出生血缘。"""
        origins = self.lineage.origin_rows([*(card_refs[op_id] for op_id in bound), *parent_refs.values()])
        template_of = {row["operation_ref"]: row["template_operation_ref"] for row in origins}
        parent_by_template = {template_of[ref]: op_id for op_id, ref in parent_refs.items()}
        return {op_id: parent_by_template.get(template_of[card_refs[op_id]]) for op_id in bound}

    def _populate_detail_facts(self, tables: Dict[str, Any]) -> Tuple[Dict[int, str], Mapping[str, Any]]:
        """详情读取（``single_template``）：本批的计划状态、工序永久编号与台账输入；本批若是拆出来的叶卡（没有还在的下级子卡）
        且自身通过结构门，再读撤销拆批门要的父批事实，主批、仍有下级子卡的分卡与自身被结构门拦下的卡不读（撤销门先报非拆批卡、
        先撤子卡或本批结构门）。``split_parent_gates`` 按父批号给出父批过结构门的三项，形状同 ``index_relations`` 的这三项：
        外协登记数、有效报工数（同一台账读取与投影）、当前计划状态（与本批同一次成员读取）；父批也过了结构门且卡上有用料绑定时
        再按 ``_stage_targets`` 配好卡上用料工序，记在 ``unsplit_stage_targets``（本卡或父批被结构门拦下时撤销门先报那一条，不读）。"""
        batch_id = tables["Batches"][0]["batch_id"]
        splits = tables["BatchQuantitySplits"]
        parent_id = None if has_split_children(batch_id, splits) else split_parent_id(batch_id, splits)
        operation_refs, execution = self._populate_bounded_operation_facts(
            tables, member_ids=() if parent_id is None else (parent_id,)
        )
        tables["split_parent_gates"], tables["unsplit_stage_targets"] = {}, {}
        if parent_id is None:
            return operation_refs, execution
        execution = project_execution_snapshot(execution)
        relations = index_relations({**tables, "operation_refs": operation_refs, "execution": execution})
        tables["relations"] = relations
        if structure_blocker(relations[batch_id]) is not None:
            return operation_refs, execution
        parent_ref = next(
            row["ref"]
            for row in tables["WorkbenchEntityRefs"]
            if row["kind"] == "batch" and row["active"] and row["entity_key"] == parent_id
        )
        parent = self.single.split_parent_gate_tables(parent_id, parent_ref)
        parent_refs = self.plan_refs.operation_refs_by_ids(parent["operation_ids"])
        projections = project_execution_snapshot(load_execution(self.conn, parent_refs.values()))["projections"]
        gate = {
            "outsourcing_reference_count": parent["outsourcing_receipt_counts"].get(parent_ref, 0),
            "report_count": sum(len(projections[ref].reports) for ref in parent_refs.values()),
            "plan_membership": plan_membership(tables["plan_memberships"], parent_id),
        }
        tables["split_parent_gates"] = {parent_id: gate}
        if structure_blocker(gate) is None:
            bound = {op["id"] for op in relations[batch_id]["stage_by_req"].values()}
            if bound:
                tables["unsplit_stage_targets"] = self._stage_targets(bound, operation_refs, parent_refs)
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
        tables = self.closures.closure_batch_tables(target_refs, readiness=readiness, inspected=inspected)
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
        if mode in ("single_template", "single_sync", "single_instance", "single_split"):
            # 详情 single_template 与按工艺更新工序 single_sync 都读零件现用模板；详情另读撤销拆批门的父批事实，
            # 同步另读本批工序的出生血缘。
            if scope.target_ref is None:
                raise ValueError(f"Single-batch mode {mode!r} requires target_ref")
            batch_identity, batch_row = scope.batch_with_identity(scope.target_ref)
            tables: Dict[str, Any] = self.single.single_batch_tables(
                batch_row,
                batch_identity,
                include_template=mode in ("single_template", "single_sync"),
                include_split_codes=(mode == "single_split"),
                extra_refs=scope.extra_refs,
            )
            if mode == "single_template":
                operation_refs, execution = self._populate_detail_facts(tables)
            else:
                operation_refs, execution = self._populate_bounded_operation_facts(tables)
            if mode == "single_sync":
                tables["WorkbenchTemplateLineageOrigins"] = self.lineage.origin_rows(operation_refs.values())
        elif mode == "single_unsplit":
            if scope.target_ref is None:
                raise ValueError("Mode 'single_unsplit' requires target_ref")
            batch_identity, batch_row = scope.batch_with_identity(scope.target_ref)
            tables = self.single.unsplit_tables(batch_row, batch_identity)
            operation_refs, execution = self._populate_bounded_operation_facts(tables)
            tables["unsplit_stage_targets"] = {}
            card_id = batch_row["batch_id"]
            splits = tables["BatchQuantitySplits"]
            parent_id = None if has_split_children(card_id, splits) else split_parent_id(card_id, splits)
            if parent_id is not None:
                card_refs = {
                    op["id"]: operation_refs[op["id"]] for op in tables["BatchOperations"] if op["batch_id"] == card_id
                }
                bound = {
                    row["operation_id"] for row in tables["BatchMaterialStages"] if row["operation_id"] in card_refs
                }
                if bound:
                    execution = project_execution_snapshot(execution)
                    relations = index_relations({**tables, "operation_refs": operation_refs, "execution": execution})
                    tables["relations"] = relations
                    if (
                        structure_blocker(relations[card_id]) is None
                        and structure_blocker(relations[parent_id]) is None
                    ):
                        parent_refs = {op["id"]: operation_refs[op["id"]] for op in relations[parent_id]["operations"]}
                        tables["unsplit_stage_targets"] = self._stage_targets(bound, card_refs, parent_refs)
        elif mode == "import_preview":
            if scope.query_filter is None:
                raise ValueError("Mode 'import_preview' requires query_filter")
            tables = self.entry.import_preview_tables(
                scope.query_filter["batch_codes"],
                scope.query_filter["part_nos"],
                admit_rows=scope.query_filter["admit_rows"],
            )
            operation_refs, execution = self._populate_bounded_operation_facts(tables)
        elif mode == "batch_refs":
            if scope.target_refs is None:
                raise ValueError("Mode 'batch_refs' requires target_refs")
            # 只给导出预检解析所选批次身份与签快照票，仅查 WorkbenchEntityRefs，不读 Batches/Parts。
            tables = self.listing.scoped_batch_refs(scope.target_refs)
            operation_refs = {}
            execution = None
        elif mode == "batch_export":
            if scope.target_refs is None:
                raise ValueError("Mode 'batch_export' requires target_refs")
            # 导出只读批次头、各批三态与物料齐套，交给只吃这些事实的 BatchExportProjection；不读零件、工序行与台账明细。
            tables = self.listing.export_tables(scope.target_refs)
            operation_refs = {}
            execution = None
        elif mode == "batch_generate":
            if scope.target_refs is None:
                raise ValueError("Mode 'batch_generate' requires target_refs")
            # 批量生成工序：所选批次的关联闭包，另读其中还没有工序、零件工艺已齐的批次（将生成一组）的零件现用模板（与
            # ``template_tables`` 同一读取）；预检按它核对总工时上限（确认由写票指纹守卫），确认按它生成。
            tables = self.closures.closure_batch_tables(scope.target_refs)
            with_operations = {row["batch_id"] for row in tables["BatchOperations"]}
            ready_parts = {part["part_no"] for part in tables["Parts"] if project_part_workflow(part)["ready"]}
            templates = self.entry.template_tables(
                {
                    row["part_no"]
                    for row in tables["Batches"]
                    if row["batch_id"] not in with_operations and row["part_no"] in ready_parts
                }
            )
            tables["PartOperations"] = templates["PartOperations"]
            tables["ExternalGroups"] = templates["ExternalGroups"]
            tables["WorkbenchEntityRefs"] = [*tables["WorkbenchEntityRefs"], *templates["WorkbenchEntityRefs"]]
            operation_refs, execution = self._populate_bounded_operation_facts(tables)
        elif scope.target_refs is not None:
            tables = self.closures.closure_batch_tables(scope.target_refs, include_batch_codes=(mode == "batch_copy"))
            operation_refs, execution = self._populate_bounded_operation_facts(tables)
        else:
            tables = self.closures.whole_tables()
            tables["plan_memberships"] = self.memberships.plan_memberships()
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
            facts["execution"] = (
                raw["execution"] if "projections" in raw["execution"] else project_execution_snapshot(raw["execution"])
            )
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
            operation = self.choices.operation_choice_row(batch_ref, operation_ref)
            if operation is None:
                raise WorkbenchCommandRejected(
                    "entity_not_found", "这道工序已失效或不属于当前批次，请刷新后重新选择。", 404
                )
            catalogs = self.choices.operation_choice_tables()
        return OperationChoiceFacts(operation, catalogs)


#: 批次门禁原因码对应的唯一文案：结构门、删除门、撤出门、拆批门与撤销拆批门的命令拒绝和页面能力阻断原因都取这一张表。
BLOCKER_MESSAGES = {
    "outsourcing": "这个批次已有外协发出或回厂登记，不能删除、重建工序、改数量或更换工序供应商，以免原登记无法继续核对回厂。",
    "reports": "这个批次已有现场报工，不能删除、重建工序、拆批或改数量。",
    "in_plan": "这个批次在当前正式计划里，请先在批次详情点「从当前计划撤出」，再删除、改数量、拆批或更新工序。",
    "split_source": "它拆出的分卡或子卡还在，请先撤销拆批。",
    "split_child": "这是拆批产生的分卡或子卡，请用「撤销拆批」归回原批，不能直接删除。",
    "withdraw_outsourcing": "这个批次已有外协发出或回厂登记，不能从当前计划撤出。",
    "withdraw_reports": "这个批次已有现场报工，不能从当前计划撤出。",
    "not_in_plan": "这个批次不在当前正式计划里，不需要撤出。",
    "withdrawn": "这个批次已经从当前正式计划撤出。",
    "split_cards_full": "按制度一个批次最多同时有 3 张分卡，这个批次已经有 3 张。要再拆，请先把其中一张分卡撤销拆批。",
    "split_sub_card_taken": "按制度一张分卡只能再拆出 1 张子卡，这张分卡已经拆过。要再拆，请先把那张子卡撤销拆批。",
    "split_child_card": "这是分卡再拆出的子卡，按制度不能再拆分。",
    "no_operations": "这个批次还没有工序，请先生成工序再拆批。",
    "single_piece": "这个批次只有 1 件，不能再拆批。",
    "not_split_card": "这个批次不是拆批拆出的分卡或子卡，没有可撤销的拆批。",
    "card_has_sub_card": "这张卡还拆出了子卡，请先把子卡撤销拆批，再撤销这一张。",
}


def structure_blocker(relations) -> Optional[str]:
    """删除、改数量、逐道改工序、按工艺更新工序、拆批与撤销拆批的结构门：外协登记、有效报工、在当前正式计划里，先成立的那一条。"""
    if relations["outsourcing_reference_count"]:
        return "outsourcing"
    if relations["report_count"]:
        return "reports"
    return "in_plan" if relations["plan_membership"]["state"] == "in_plan" else None


def delete_blocker(relations) -> Optional[str]:
    """删除在结构门之外多出的限制：有拆批关系，先看是不是拆出过分卡或子卡，再看自己是不是拆出来的；调用方先过结构门。"""
    splits = relations["quantity_splits"]
    if has_split_children(relations["batch_id"], splits):
        return "split_source"
    if splits:
        return "split_child"
    return None


def withdraw_blocker(relations) -> Optional[str]:
    """从当前计划撤出的门：外协登记、有效报工、不在当前正式计划、已撤出，先成立的那一条；后两条的原因码就是计划状态本身。"""
    if relations["outsourcing_reference_count"]:
        return "withdraw_outsourcing"
    if relations["report_count"]:
        return "withdraw_reports"
    state = relations["plan_membership"]["state"]
    return None if state == "in_plan" else state


def split_parent_id(batch_id, splits) -> Optional[str]:
    """``batch_id`` 是从哪一批拆出来的（``splits`` 是含它的拆批关系行）；不是拆出来的为 None。"""
    return next((row["source_batch_id"] for row in splits if row["child_batch_id"] == batch_id), None)


def has_split_children(batch_id, splits) -> bool:
    """``batch_id`` 还有拆出的下级分卡或子卡（``splits`` 是含它的拆批关系行）。"""
    return any(row["source_batch_id"] == batch_id for row in splits)


def split_tier(relations, parent_is_child: bool) -> str:
    """本批在拆批关系里的层级，只看拆批关系、不解析批号：不是拆出来的为主批 ``main``；父批是主批的为分卡 ``sub``；
    父批本身也是拆出来的为子卡 ``child``。``parent_is_child`` 是单批读取点查的“父批也是子批”。"""
    if split_parent_id(relations["batch_id"], relations["quantity_splits"]) is None:
        return "main"
    return "child" if parent_is_child else "sub"


def split_blocker(batch, relations, parent_is_child: bool) -> Optional[str]:
    """拆批的门，先按公司制度看层级：主批同时最多有制度给的几张分卡（``split_code_candidates`` 的分卡号个数），分卡只能
    再拆一张子卡，子卡不再拆；再过结构门，最后要已有工序、数量大于 1。``parent_is_child`` 同 ``split_tier``。该用的编号
    有没有被别的批次占用要点查候选号，只由拆批预检判。"""
    batch_id = relations["batch_id"]
    cards = sum(1 for row in relations["quantity_splits"] if row["source_batch_id"] == batch_id)
    tier = split_tier(relations, parent_is_child)
    if tier == "child":
        return "split_child_card"
    if tier == "sub" and cards:
        return "split_sub_card_taken"
    if tier == "main" and cards >= len(split_code_candidates(batch_id)[0]):
        return "split_cards_full"
    blocker = structure_blocker(relations)
    if blocker is not None:
        return blocker
    if not relations["operations"]:
        return "no_operations"
    return "single_piece" if batch["quantity"] <= 1 else None


class UnsplitFacts(NamedTuple):
    """撤销拆批门在本批关联之外要看的事实：``gates`` 按批号给出父批过结构门的三项（外协登记数、有效报工数、当前计划状态；
    撤销读取里是两批的完整关联，详情读取里是 ``split_parent_gates``），``stage_targets`` 是卡上有用料绑定的每道工序在父批
    对应的工序（``BatchFacts._stage_targets``），``names`` 是物料名。"""

    gates: Mapping[str, Mapping[str, Any]]
    stage_targets: Mapping[int, Optional[int]]
    names: Mapping[str, str]


def unsplit_facts(facts, gates) -> UnsplitFacts:
    return UnsplitFacts(
        gates, facts["unsplit_stage_targets"], {row["material_id"]: row["name"] for row in facts["Materials"]}
    )


def unsplit_message(relations, unsplit: UnsplitFacts) -> Optional[str]:
    """撤销拆批的门，撤销预检与详情能力共用，返回拒绝文案：本批是拆批拆出的卡、没有还在的下级子卡、过结构门，父批过
    结构门（文案前加“原批“父批号”：”），最后卡上每条用料都在父批找得到同一道模板工序（按需求先后点名第一条配不上的）。"""
    batch_id = relations["batch_id"]
    parent_id = split_parent_id(batch_id, relations["quantity_splits"])
    if parent_id is None:
        return BLOCKER_MESSAGES["not_split_card"]
    if has_split_children(batch_id, relations["quantity_splits"]):
        return BLOCKER_MESSAGES["card_has_sub_card"]
    blocker = structure_blocker(relations)
    if blocker is not None:
        return BLOCKER_MESSAGES[blocker]
    blocker = structure_blocker(unsplit.gates[parent_id])
    if blocker is not None:
        return f"原批“{parent_id}”：{BLOCKER_MESSAGES[blocker]}"
    for row in sorted(relations["materials"], key=lambda row: row["id"]):
        used = relations["stage_by_req"].get(row["id"])
        if used is not None and unsplit.stage_targets[used["id"]] is None:
            return (
                f"子批“{batch_id}”的物料“{unsplit.names[row['material_id']]}”用在第 {used['seq']} 道，原批里已没有对应工序。"
                "请先在子批物料需求里把它改到开工前或其他工序，再撤销拆批。"
            )
    return None


def _reject(blocker: Optional[str]) -> None:
    if blocker is not None:
        raise WorkbenchCommandRejected("constraint_conflict", BLOCKER_MESSAGES[blocker])


def require_structure_editable(relations):
    """relations 是调用方已按同一份 facts 算好的这一批关联；逐批循环时先 index_relations 一次再传进来。"""
    _reject(structure_blocker(relations))


def require_deletable(relations):
    _reject(structure_blocker(relations) or delete_blocker(relations))


def require_withdrawable(relations):
    _reject(withdraw_blocker(relations))


def require_splittable(batch, relations, parent_is_child: bool):
    _reject(split_blocker(batch, relations, parent_is_child))


def require_unsplittable(relations, unsplit: UnsplitFacts):
    message = unsplit_message(relations, unsplit)
    if message is not None:
        raise WorkbenchCommandRejected("constraint_conflict", message)


def _index_outsourcing_receipt_counts(facts, result):
    counts = facts["outsourcing_receipt_counts"]
    if not counts:
        return
    for row in facts["WorkbenchEntityRefs"]:
        if row["kind"] == "batch" and row["active"]:
            cnt = counts.get(row["ref"], 0)
            if cnt and row["entity_key"] in result:
                result[row["entity_key"]]["outsourcing_reference_count"] = cnt


def plan_membership(memberships, batch_id) -> Dict[str, Any]:
    """``batch_id`` 在当前正式计划里的状态与这一版的版本号（``PlanMemberships`` 不列的批次都不在计划里）。"""
    return {"state": memberships.states.get(batch_id, "not_in_plan"), "version": memberships.version}


def index_relations(facts):
    if "relations" in facts:
        return facts["relations"]
    memberships = facts["plan_memberships"]
    result = {
        row["batch_id"]: {
            "batch_id": row["batch_id"],
            "operations": [],
            "report_count": 0,
            "materials": [],
            "outsourcing_reference_count": 0,
            "quantity_splits": [],
            "stage_by_req": {},
            "plan_membership": plan_membership(memberships, row["batch_id"]),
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
        ref = facts["operation_refs"][row["id"]]
        group["report_count"] += len(projections[ref].reports)
    for row in facts["BatchMaterials"]:
        if row["batch_id"] in result:
            result[row["batch_id"]]["materials"].append(row)
    # 用料绑定只由物料保存、复制与拆批写入，三处都只绑本批整批工序：按使用工序归到它的批次。
    for stage in facts["BatchMaterialStages"]:
        operation = ops_by_id[stage["operation_id"]]
        result[operation["batch_id"]]["stage_by_req"][stage["requirement_id"]] = operation
    return result
