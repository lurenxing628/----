"""Undo one quantity split: a card's quantity, material demand and dated arrivals return to the batch it was split
from, by a read-only proposal and one guarded atomic command computed the same way."""

from decimal import Decimal
from typing import Any, Dict, Iterable, List, Mapping, NamedTuple, Optional, Tuple

from core.errors import ValidationError
from core.models.workbench_batch import object_fields
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.services.material.stage_availability import MaterialReadiness
from data.repositories.batch_material_repo import BatchMaterialRepository
from data.repositories.batch_material_stage_repo import BatchMaterialStageRepository

from .facts import index_relations, require_unsplittable, split_parent_id, unsplit_facts
from .materials import reduce_material_readiness
from .scope import BatchFactScope
from .service import BatchChange, WorkbenchBatchService, require_quantity_demand


def normalize_unsplit(payload):
    """撤销拆批的预检输入是空对象：撤销哪张卡由路由里的批次编号给出。"""
    return object_fields(payload, ())


def _material_groups(own, source, stage_targets: Mapping[int, Optional[int]]) -> Iterable[Dict[str, Any]]:
    """按“物料 + 父批里的用料工序（开工前为空）”分组父子两批的全部需求；每批同一物料同一用料工序只有一条，所以每组父子
    各至多一条。卡上的用料工序归到撤销门配好的父批同一道模板工序（``stage_targets``，过了撤销门就都配得上）。"""
    parent_ops = {op["id"]: op for op in source["operations"]}
    groups: Dict[Tuple[str, Optional[int]], Dict[str, Any]] = {}
    for row in source["materials"]:
        operation = source["stage_by_req"].get(row["id"])
        key = (row["material_id"], None if operation is None else operation["id"])
        groups[key] = {"material_id": row["material_id"], "operation": operation, "parent": row, "child": None}
    for row in own["materials"]:
        used = own["stage_by_req"].get(row["id"])
        operation = None if used is None else parent_ops[stage_targets[used["id"]]]
        key = (row["material_id"], None if operation is None else operation["id"])
        groups.setdefault(
            key, {"material_id": row["material_id"], "operation": operation, "parent": None, "child": None}
        )["child"] = row
    return groups.values()


def _merged(group, readiness, parent_quantity, card_quantity) -> Dict[str, Any]:
    """一组归并后的需求：需求量与初始到料量按十进制相加；子批无退回到料时原样保留父批到料记录，有退回到料时将父子
    各笔按 (日期, 十进制数量) 升序排列（与 normalize_arrivals 同序，同日多笔分行保留不折叠合并）。只有父子两条都按各自
    批次当前数量核对过（表约束让核对数量非空与待复核互斥），合并行才按归回后的数量算已核对；只有一方的行都要重新核对。"""
    parent, child = group["parent"], group["child"]
    rows = [row for row in (parent, child) if row is not None]
    operation = group["operation"]
    arrivals_returned = child is not None and bool(readiness.arrivals[child["id"]])
    arrivals = [item for row in rows for item in readiness.arrivals[row["id"]]]
    arrival_entries = [entry for row in rows for entry in readiness.arrival_entries(row)]
    if arrivals_returned:
        arrivals.sort(key=lambda item: (item["arrival_date"], Decimal(str(item["quantity"]))))
    return {
        **group,
        "operation_id": None if operation is None else operation["id"],
        "required_qty": sum((readiness.amount(row, "required_qty") for row in rows), Decimal(0)),
        "available_qty": sum((readiness.amount(row, "available_qty") for row in rows), Decimal(0)),
        "arrivals": arrivals,
        "arrivals_returned": arrivals_returned,
        "arrival_entries": arrival_entries,
        "reviewed": parent is not None
        and child is not None
        and parent["reviewed_batch_quantity"] == parent_quantity
        and child["reviewed_batch_quantity"] == card_quantity,
    }


def _arrivals(items):
    return [{"arrival_date": item["arrival_date"], "quantity": item["quantity"]} for item in items]


def _side(row, readiness):
    return {
        "required_quantity": row["required_qty"],
        "available_quantity": row["available_qty"],
        "arrivals": _arrivals(readiness.arrivals[row["id"]]),
    }


def _stored(row, quantity) -> Dict[str, Any]:
    """归并后这一行要写的值：数量（十进制和写成 REAL）、齐套与核对状态——已核对 (归回后数量, 0)，否则待复核 (NULL, 1)。"""
    return {
        "required_qty": float(row["required_qty"]),
        "available_qty": float(row["available_qty"]),
        "ready_status": row["ready_status"],
        "reviewed_batch_quantity": quantity if row["reviewed"] else None,
        "quantity_review_required": 0 if row["reviewed"] else 1,
    }


class _Unsplit(NamedTuple):
    """一次撤销拆批的归并结果，预检据此出页面、确认据此写入。``materials`` 是 ``_merged`` 的各组（``reduce_material_readiness``
    已逐行写上齐套 ``ready_status``），``ready_status`` 是父批归回后要落库的齐套标记。"""

    facts: Dict[str, Any]
    card: Dict[str, Any]
    #: ``index_relations`` 给这张卡的关联。
    own: Dict[str, Any]
    parent: Dict[str, Any]
    parent_ref: str
    quantity: int
    materials: List[Dict[str, Any]]
    ready_status: str
    readiness: MaterialReadiness
    names: Mapping[str, str]


class WorkbenchQuantityUnsplitService:
    def __init__(self, conn, logger=None):
        self.conn = conn
        self.domain = WorkbenchBatchService(conn, logger)

    def _compute(self, scope: BatchFactScope, ref) -> _Unsplit:
        facts = scope.load()
        card = scope.batch(ref)
        relations = index_relations(facts)
        own = relations[card["batch_id"]]
        # 撤销读取带着两批的完整关联：父批的结构门事实就在同一份 relations 里，与详情能力同过 unsplit_message。
        unsplit = unsplit_facts(facts, relations)
        require_unsplittable(own, unsplit)
        parent_code = split_parent_id(card["batch_id"], own["quantity_splits"])
        parent = next(row for row in facts["Batches"] if row["batch_id"] == parent_code)
        quantity = parent["quantity"] + card["quantity"]
        try:
            require_quantity_demand(relations[parent_code]["operations"], quantity)
        except ValidationError as exc:
            raise WorkbenchCommandRejected(
                "constraint_conflict", f"撤销拆批后原批“{parent_code}”是 {quantity} 件，{exc.message}"
            ) from exc
        readiness = MaterialReadiness.from_tables(facts)
        merged = [
            _merged(group, readiness, parent["quantity"], card["quantity"])
            for group in _material_groups(own, relations[parent_code], unsplit.stage_targets)
        ]
        if merged:
            # 有物料需求时整批齐套按归并后的需求重算，任何一行待复核整批就算未齐（与保存物料需求同一规则）。
            ready = reduce_material_readiness(merged, facts["material_day"])
            ready_status = ready if all(row["reviewed"] for row in merged) else "no"
        else:
            ready_status = parent["ready_status"]
        parent_ref = next(
            row["ref"]
            for row in facts["WorkbenchEntityRefs"]
            if row["kind"] == "batch" and row["active"] and row["entity_key"] == parent_code
        )
        return _Unsplit(facts, card, own, parent, parent_ref, quantity, merged, ready_status, readiness, unsplit.names)

    def plan(self, scope: BatchFactScope, ref):
        """撤销预检：归回的数量、父批归回后落库的齐套标记 ``parent_ready_status`` 与详情、列表届时显示的有效齐套
        ``parent_display_ready_status``（与它们同一个计算：按归回后的需求、核对状态与到料），以及逐组物料的父、子、归回后
        三份对照和是否待复核。"""
        result = self._compute(scope, ref)
        card, parent, merged = result.card, result.parent, result.materials
        day = result.facts["material_day"]
        after = MaterialReadiness(
            requirements=[
                {
                    "id": index,
                    "batch_id": parent["batch_id"],
                    "material_id": row["material_id"],
                    **_stored(row, result.quantity),
                }
                for index, row in enumerate(merged)
            ],
            arrivals=[
                {"requirement_id": index, "arrival_date": item["arrival_date"], "quantity": item["quantity"]}
                for index, row in enumerate(merged)
                for item in row["arrivals"]
            ],
        )
        display = after.batch_status({**parent, "quantity": result.quantity, "ready_status": result.ready_status}, day)
        return {
            "entity_ref": ref,
            "operation": "batch.unsplit_confirm",
            "child_code": card["batch_id"],
            "parent_ref": result.parent_ref,
            "parent_code": parent["batch_id"],
            "returned_quantity": card["quantity"],
            "parent_quantity_before": parent["quantity"],
            "parent_quantity": result.quantity,
            "parent_ready_status": result.ready_status,
            "parent_display_ready_status": display,
            "deleted_operation_count": len(result.own["operations"]),
            "materials": [
                {
                    "business_code": row["material_id"],
                    "label": result.names[row["material_id"]],
                    "sequence": None if row["operation"] is None else row["operation"]["seq"],
                    "parent": None if row["parent"] is None else _side(row["parent"], result.readiness),
                    "child": None if row["child"] is None else _side(row["child"], result.readiness),
                    "after": {
                        "required_quantity": float(row["required_qty"]),
                        "available_quantity": float(row["available_qty"]),
                        "arrivals": _arrivals(row["arrivals"]),
                    },
                    "review_required": not row["reviewed"],
                }
                for row in merged
            ],
            "warnings": [],
            "can_confirm": True,
        }

    def apply(self, scope: BatchFactScope, ref):
        """写序：父批归并结果（改或新增需求、用料工序、到料）→ 父批数量与齐套 → 拆批关系 → 子卡（经删批同一条路，先清物料
        需求再删批次）。父批改量会把它的工序血缘记为“实例已改”，这是改量的既定含义。"""
        if not self.conn.in_transaction:
            raise RuntimeError("Undoing a quantity split requires the workbench command transaction.")
        result = self._compute(scope, ref)
        parent_code, card_code, quantity = result.parent["batch_id"], result.card["batch_id"], result.quantity
        repo, stages = BatchMaterialRepository(self.conn), BatchMaterialStageRepository(self.conn)
        for row in result.materials:
            fields = _stored(row, quantity)
            if row["parent"] is None:
                requirement_id = repo.add(parent_code, row["material_id"], **fields)
                if row["operation_id"] is not None:
                    stages.bind(requirement_id, row["operation_id"])
            else:
                requirement_id = row["parent"]["id"]
                repo.update_qty(requirement_id, **fields)
            if row["arrivals_returned"]:
                stages.replace_arrivals(requirement_id, row["arrivals"])
        self.domain.repo.update(parent_code, {"quantity": quantity, "ready_status": result.ready_status})
        stages.delete_split(card_code)
        self.domain.apply_prepared(BatchChange("delete", card_code, ref, {}))
        return WorkbenchCommandOutcome(
            "committed",
            {
                "entity_ref": ref,
                "parent_ref": result.parent_ref,
                "business_code": parent_code,
                "parent_quantity": quantity,
                "deleted_refs": [ref],
            },
        )
