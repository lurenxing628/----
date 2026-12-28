"""Undo one quantity split: a card's quantity, material demand and dated arrivals return to the batch it was split
from, by a read-only proposal and one guarded atomic command computed the same way."""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Mapping, NamedTuple, Optional, Sequence, Tuple

from core.errors import ValidationError
from core.models.exact_qty import ExactQty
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


def _check_storable(qty: ExactQty) -> None:
    if not qty.is_storable():
        raise WorkbenchCommandRejected(
            "constraint_conflict", "归并后的物料数量超出系统精确表示范围，请先人工核对数量后再撤销拆分。"
        )


_ArrivalRecord = Tuple[int, str, ExactQty, Optional[int]]


def _merge_arrivals(
    parent_records: Sequence[_ArrivalRecord],
    child_records: Sequence[_ArrivalRecord],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """统一归约父子两批到料：同 ``(arrival_date, origin_id)``（非空）无论在母批内部还是跨父子一律归并，
    保留最小母行主键（避免排序后新退回的小量母行抢占原母行主键）；``origin_id is None`` 逐笔独立保留。"""
    old_parent_arrivals: List[Dict[str, Any]] = []
    merged: List[Dict[str, Any]] = []
    positions: Dict[Tuple[str, int], int] = {}
    for on_parent, records in ((True, parent_records), (False, child_records)):
        for aid, day, qty, origin in records:
            if on_parent:
                old_parent_arrivals.append({"id": aid, "arrival_date": day, "qty": qty, "origin_id": origin})
            key = None if origin is None else (day, origin)
            if key is not None and key in positions:
                idx = positions[key]
                prev = merged[idx]
                kept = min(prev["id"], aid) if on_parent else prev["id"]
                merged[idx] = {**prev, "id": kept, "qty": prev["qty"] + qty}
            else:
                item = {"id": aid if on_parent else None, "arrival_date": day, "qty": qty, "origin_id": origin}
                if key is not None:
                    positions[key] = len(merged)
                merged.append(item)
    merged.sort(key=lambda x: (x["arrival_date"], x["qty"], x["id"] is None, x["id"]))
    return old_parent_arrivals, merged


def _merged(group, readiness: MaterialReadiness, parent_quantity: int, card_quantity: int) -> Dict[str, Any]:
    """一组归并后的需求：需求量与初始到料量按 ExactQty 精确相加；分批到料按 ``(arrival_date, origin_id)`` 同源归并
    （``origin_id is None`` 不归并，多级撤拆保留子行原有 ``origin_id``）。只有父子两条都按各自批次当前数量核对过，合并行
    才按归回后的数量算已核对；只有一方的行都要重新核对。"""
    parent, child = group["parent"], group["child"]
    rows = [row for row in (parent, child) if row is not None]
    operation = group["operation"]
    required = ExactQty.ZERO
    available = ExactQty.ZERO
    for row in rows:
        required = required + readiness.amount(row, "required_")
        available = available + readiness.amount(row, "available_")
    parent_records = readiness.arrival_records(parent) if parent is not None else ()
    child_records = readiness.arrival_records(child) if child is not None else ()
    old_parent_arrivals, merged_arrivals = _merge_arrivals(parent_records, child_records)
    _check_storable(required)
    _check_storable(available)
    for item in merged_arrivals:
        _check_storable(item["qty"])
    return {
        **group,
        "operation_id": None if operation is None else operation["id"],
        "required": required,
        "available": available,
        "old_parent_arrivals": old_parent_arrivals,
        "arrivals": merged_arrivals,
        "arrival_entries": [(item["arrival_date"], item["qty"]) for item in merged_arrivals],
        "reviewed": parent is not None
        and child is not None
        and parent["reviewed_batch_quantity"] == parent_quantity
        and child["reviewed_batch_quantity"] == card_quantity,
    }


def _arrival_preview(items: Iterable[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    return [
        {
            "arrival_date": item["arrival_date"],
            "quantity": item["qty"].to_display_float(),
            "quantity_fraction": item["qty"].fraction_text(),
        }
        for item in items
    ]


def _side(row: Mapping[str, Any], readiness: MaterialReadiness) -> Dict[str, Any]:
    required = readiness.amount(row, "required_")
    available = readiness.amount(row, "available_")
    return {
        "required_quantity": required.to_display_float(),
        "required_quantity_fraction": required.fraction_text(),
        "available_quantity": available.to_display_float(),
        "available_quantity_fraction": available.fraction_text(),
        "arrivals": [
            {
                "arrival_date": arrival_date,
                "quantity": qty.to_display_float(),
                "quantity_fraction": qty.fraction_text(),
            }
            for _arr_id, arrival_date, qty, _origin_id in readiness.arrival_records(row)
        ],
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
                    "required_micro": row["required"].micro,
                    "required_rem": row["required"].rem,
                    "required_den": row["required"].den,
                    "available_micro": row["available"].micro,
                    "available_rem": row["available"].rem,
                    "available_den": row["available"].den,
                    "ready_status": row["ready_status"],
                    "reviewed_batch_quantity": result.quantity if row["reviewed"] else None,
                    "quantity_review_required": 0 if row["reviewed"] else 1,
                }
                for index, row in enumerate(merged)
            ],
            arrivals=[
                {
                    "id": arr_index,
                    "requirement_id": index,
                    "arrival_date": item["arrival_date"],
                    "qty_micro": item["qty"].micro,
                    "qty_rem": item["qty"].rem,
                    "qty_den": item["qty"].den,
                    "origin_id": item["origin_id"],
                }
                for index, row in enumerate(merged)
                for arr_index, item in enumerate(row["arrivals"], start=1)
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
                        "required_quantity": row["required"].to_display_float(),
                        "required_quantity_fraction": row["required"].fraction_text(),
                        "available_quantity": row["available"].to_display_float(),
                        "available_quantity_fraction": row["available"].fraction_text(),
                        "arrivals": _arrival_preview(row["arrivals"]),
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
            reviewed_qty = quantity if row["reviewed"] else None
            review_required = 0 if row["reviewed"] else 1
            if row["parent"] is None:
                requirement_id = repo.add(
                    parent_code,
                    row["material_id"],
                    required_qty=row["required"],
                    available_qty=row["available"],
                    ready_status=row["ready_status"],
                    reviewed_batch_quantity=reviewed_qty,
                    quantity_review_required=review_required,
                )
                if row["operation_id"] is not None:
                    stages.bind(requirement_id, row["operation_id"])
                if row["arrivals"]:
                    stages.insert_arrivals(requirement_id, row["arrivals"])
            else:
                requirement_id = row["parent"]["id"]
                repo.update_qty(
                    requirement_id,
                    required_qty=row["required"],
                    available_qty=row["available"],
                    ready_status=row["ready_status"],
                    reviewed_batch_quantity=reviewed_qty,
                    quantity_review_required=review_required,
                )
                stages.sync_arrivals(requirement_id, row["old_parent_arrivals"], row["arrivals"])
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
