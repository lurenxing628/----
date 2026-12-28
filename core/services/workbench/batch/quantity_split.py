"""Quantity lots numbered by the company's card rule: read-only proposal followed by one guarded atomic command."""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, NamedTuple, Optional, Tuple

from core.errors import ValidationError
from core.models.batch import Batch
from core.models.exact_qty import ExactQty
from core.models.workbench_batch import normalize_batch_fields, number, object_fields, text
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_preflight import local_date
from core.services.material.stage_availability import MaterialReadiness, MaterialRelease
from core.services.scheduler.template_lineage import TemplateLineageWriter
from data.repositories.batch_material_repo import BatchMaterialRepository
from data.repositories.batch_material_stage_repo import BatchMaterialStageRepository

from .facts import index_relations, require_splittable, split_tier
from .materials import reduce_material_readiness
from .scope import BatchFactScope
from .service import BatchChange, WorkbenchBatchService, stored_batch_values


def normalize_split(payload):
    """``as_of_date``（按哪天以前的到料分配物料）与 ``quantity`` 都可留空：日期留空用本次读取的物料日，数量留空时有物料需求
    的批次取最多可拆数量，没有物料需求的批次必须填。"""
    object_fields(payload, ("as_of_date", "quantity"))
    count = payload.get("quantity")
    if count is not None:
        count = number(count, "quantity", integer=True, positive=True)
    day = payload.get("as_of_date")
    return {"as_of_date": None if day is None else local_date(day, "as_of_date").isoformat(), "quantity": count}


class ArrivalSlice(NamedTuple):
    """一条分批到料切片：保留稳定主键 ``id``、同源谱系 ``origin_id`` 与是否由本次子半首建谱系。"""

    id: Optional[int]
    arrival_date: str
    qty: ExactQty
    origin_id: Optional[int]
    split_origin_from_child: bool = False


Arrivals = Tuple[ArrivalSlice, ...]


class Portion(NamedTuple):
    """一批分到的一份物料：需求量、初始到料与逐笔分日到料，均为精确有理数 ExactQty。"""

    required: ExactQty
    initial: ExactQty
    arrivals: Arrivals


class MaterialShare(NamedTuple):
    """一条物料需求拆成的两份：``source`` 留原批，``child`` 归新卡，两份按精确有理数相加恒等于原值。拆批预检的显示、
    确认的写入与两边的齐套都用这一份。"""

    requirement: Mapping[str, Any]
    operation_id: Optional[int]
    original_arrivals: Arrivals
    source: Portion
    child: Portion


def _check_storable(qty: ExactQty) -> None:
    if not qty.is_storable():
        raise WorkbenchCommandRejected(
            "constraint_conflict", "连续拆分后的物料份额超出系统精确表示范围，请先人工核对实称后再拆分。"
        )


def share_requirement(requirement, operation_id, whole: Portion, count, original, day) -> MaterialShare:
    """按件数比例 ``count / original`` 精确拆一条物料需求 ``whole``：新卡需求量按 ``ExactQty.scale_ratio`` 精确分摊，
    原批留精确余量；新卡按需扣初始到料与 ``day`` 以前分批到料，首次切开的到料标记由子半自增主键首建同源谱系。"""
    child_required = whole.required.scale_ratio(count, original)
    source_required = whole.required - child_required
    child_initial = min(whole.initial, child_required)
    source_initial = whole.initial - child_initial
    remaining = child_required - child_initial
    child_arrivals: List[ArrivalSlice] = []
    source_arrivals: List[ArrivalSlice] = []
    for item in whole.arrivals:
        used = min(item.qty, remaining) if item.arrival_date <= day else ExactQty.ZERO
        if used.is_zero:
            source_arrivals.append(ArrivalSlice(item.id, item.arrival_date, item.qty, item.origin_id))
        elif used == item.qty:
            child_arrivals.append(ArrivalSlice(None, item.arrival_date, item.qty, item.origin_id))
        else:
            split_from_child = item.origin_id is None
            source_arrivals.append(
                ArrivalSlice(item.id, item.arrival_date, item.qty - used, item.origin_id, split_from_child)
            )
            child_arrivals.append(ArrivalSlice(None, item.arrival_date, used, item.origin_id, split_from_child))
        remaining = remaining - used
    for qty in (
        source_required,
        child_required,
        source_initial,
        child_initial,
        *(item.qty for item in source_arrivals),
        *(item.qty for item in child_arrivals),
    ):
        _check_storable(qty)
    return MaterialShare(
        requirement,
        operation_id,
        whole.arrivals,
        Portion(source_required, source_initial, tuple(source_arrivals)),
        Portion(child_required, child_initial, tuple(child_arrivals)),
    )


def _arrival_preview_rows(entries: Arrivals) -> List[Dict[str, Any]]:
    return [
        {
            "arrival_date": item.arrival_date,
            "quantity": item.qty.to_display_float(),
            "quantity_fraction": item.qty.fraction_text(),
        }
        for item in entries
    ]


def _arrival_storage_rows(entries: Arrivals) -> List[Dict[str, Any]]:
    return [
        {"id": item.id, "arrival_date": item.arrival_date, "qty": item.qty, "origin_id": item.origin_id}
        for item in entries
    ]


def _card_code(tier, relations, facts):
    """按公司制度给这次拆出的卡取号（层级上能不能再拆已由拆批门判过）：主批取 -1、-2、-3 里第一个不是它现存分卡的号，
    分卡取子卡号 -A。该用的号已被别的批次占用时拒绝，不跳号。"""
    candidates = facts["split_code_candidates"]
    if tier == "main":
        cards = {
            row["child_batch_id"]
            for row in relations["quantity_splits"]
            if row["source_batch_id"] == relations["batch_id"]
        }
        code = next(code for code in candidates["card_codes"] if code not in cards)
    else:
        code = candidates["sub_card_code"]
    if code in candidates["occupied_codes"]:
        raise WorkbenchCommandRejected(
            "constraint_conflict",
            f"按制度这次应编为“{code}”，但这个批次号已被别的批次占用，没有拆分。请先处理那个批次的编号。",
        )
    return code


class _Split(NamedTuple):
    """一次拆批的计算，预检据此出页面、确认据此写入：``startable`` 是截至 ``day`` 全部用料够做几件（没有物料需求时为 None），
    ``maximum`` 是原批至少留一件后最多可拆几件，``count`` 是这次拆出的件数；``shares`` 每条物料需求一份。"""

    facts: Dict[str, Any]
    batch: Dict[str, Any]
    operations: List[Dict[str, Any]]
    code: str
    tier: str
    day: str
    startable: Optional[int]
    maximum: int
    count: int
    shares: Tuple[MaterialShare, ...]
    inherited_fields: Dict[str, Any]
    part_name: Optional[str]


class WorkbenchQuantitySplitService:
    def __init__(self, conn, logger=None):
        self.conn = conn
        self.domain = WorkbenchBatchService(conn, logger)

    def plan_normalized(self, scope: BatchFactScope, ref, payload):
        """拆批预检：可开工数量与最多可拆数量、新卡的编号与层级，以及每条物料需求拆成的两份（确认写入的就是这一份）。"""
        split = self._compute_split(scope, ref, payload)
        batch = split.batch
        names = {row["material_id"]: row["name"] for row in split.facts["Materials"]}
        ops_by_id = {op["id"]: op for op in split.operations}
        return {
            "entity_ref": ref,
            "operation": "batch.split_confirm",
            "source_code": batch["batch_id"],
            "child_code": split.code,
            "child_tier": "sub" if split.tier == "main" else "child",
            "has_materials": bool(split.shares),
            "original_quantity": batch["quantity"],
            "quantity": split.count,
            "remaining_quantity": batch["quantity"] - split.count,
            "startable_quantity": split.startable,
            "maximum_quantity": split.maximum,
            "as_of_date": split.day,
            "materials": [
                {
                    "business_code": share.requirement["material_id"],
                    "label": names[share.requirement["material_id"]],
                    "sequence": None if share.operation_id is None else ops_by_id[share.operation_id]["seq"],
                    "source_required": share.source.required.to_display_float(),
                    "source_required_fraction": share.source.required.fraction_text(),
                    "child_required": share.child.required.to_display_float(),
                    "child_required_fraction": share.child.required.fraction_text(),
                    "child_available": share.child.initial.to_display_float(),
                    "child_available_fraction": share.child.initial.fraction_text(),
                    "source_available": share.source.initial.to_display_float(),
                    "source_available_fraction": share.source.initial.fraction_text(),
                    "child_arrivals": _arrival_preview_rows(share.child.arrivals),
                    "source_arrivals": _arrival_preview_rows(share.source.arrivals),
                }
                for share in split.shares
            ],
            "warnings": [],
            "can_confirm": True,
        }

    def _compute_split(self, scope: BatchFactScope, ref, payload) -> _Split:
        facts = scope.load()
        batch = scope.batch(ref)
        relations = index_relations(facts)[batch["batch_id"]]
        parent_is_child = facts["split_parent_is_child"]
        require_splittable(batch, relations, parent_is_child)
        tier = split_tier(relations, parent_is_child)
        code = _card_code(tier, relations, facts)
        original = batch["quantity"]
        day = facts["material_day"] if payload["as_of_date"] is None else payload["as_of_date"]
        shares: Tuple[MaterialShare, ...] = ()
        if relations["materials"]:
            readiness = MaterialReadiness.from_tables(facts)
            release = MaterialRelease.from_tables(readiness, facts)
            startable: Optional[int] = release.splittable_quantity(batch, day)
            maximum = min(startable, original - 1)
            count = maximum if payload["quantity"] is None else payload["quantity"]
            if not 0 < count <= maximum:
                raise WorkbenchCommandRejected(
                    "constraint_conflict",
                    f"按 {day} 前的到料可开工 {startable} 件；原批 {original} 件要至少留 1 件，最多可拆 {maximum} 件。",
                )
            shares = tuple(
                share_requirement(
                    row,
                    release.stages.get(row["id"]),
                    Portion(
                        readiness.amount(row, "required_"),
                        readiness.amount(row, "available_"),
                        tuple(
                            ArrivalSlice(arr_id, arrival_date, qty, origin_id)
                            for arr_id, arrival_date, qty, origin_id in readiness.arrival_records(row)
                        ),
                    ),
                    count,
                    original,
                    day,
                )
                for row in readiness.requirements[batch["batch_id"]]
            )
        else:
            # 没有物料需求就没有可开工数量：拆出数量必须填，小于原批即可。
            startable = None
            maximum = original - 1
            count = payload["quantity"]
            if count is None:
                raise ValidationError("这个批次没有物料需求，请填写要拆出的数量。", field="quantity")
            if count > maximum:
                raise ValidationError(f"拆出的数量要小于原批的 {original} 件。", field="quantity")
        with stored_batch_values(ref, batch, "拆分"):
            inherited_fields = normalize_batch_fields(
                {
                    "due_date": batch["due_date"],
                    "ready_date": batch["ready_date"],
                    "remark": batch["remark"],
                }
            )
            part_name = text(batch["part_name"], "part_name")
        return _Split(
            facts,
            batch,
            relations["operations"],
            code,
            tier,
            day,
            startable,
            maximum,
            count,
            shares,
            inherited_fields,
            part_name,
        )

    def apply_normalized(self, scope: BatchFactScope, ref, payload):
        if not self.conn.in_transaction:
            raise RuntimeError("Quantity split requires the workbench command transaction.")
        split = self._compute_split(scope, ref, payload)
        batch, code, count, inherited_fields = split.batch, split.code, split.count, split.inherited_fields
        remaining = batch["quantity"] - count
        source_rows: List[Dict[str, Any]] = []
        child_rows: List[Dict[str, Any]] = []
        if split.shares:
            for share in split.shares:
                source_rows.append(
                    {
                        "required": share.source.required,
                        "available": share.source.initial,
                        "arrival_entries": [(item.arrival_date, item.qty) for item in share.source.arrivals],
                    }
                )
                child_rows.append(
                    {
                        "required": share.child.required,
                        "available": share.child.initial,
                        "arrival_entries": [(item.arrival_date, item.qty) for item in share.child.arrivals],
                    }
                )
            source_ready = reduce_material_readiness(source_rows, split.facts["material_day"])
            child_ready = reduce_material_readiness(child_rows, split.facts["material_day"])
        else:
            # 没有物料需求时齐套是手工维护的：原批与新卡都沿用原批的齐套标记与齐套日期。
            source_ready = child_ready = batch["ready_status"]
        ready_date = inherited_fields["ready_date"]
        created_batch = Batch(
            batch_id=code,
            part_no=batch["part_no"],
            part_name=split.part_name,
            quantity=count,
            due_date=inherited_fields["due_date"],
            priority=batch["priority"],
            ready_status=child_ready,
            ready_date=ready_date,
            remark=inherited_fields["remark"],
            plan_code=batch["plan_code"],
        )
        writer = TemplateLineageWriter(self.conn)
        prepared = writer.prepare_instances(split.operations, facts=split.facts)
        batch_outcome = self.domain.apply_prepared(BatchChange("create", code, None, {}, created_batch))
        copied_ids = writer.copy_prepared_instances_many(((code, prepared),))[code]
        mapping = {op["id"]: op_id for op, op_id in zip(split.operations, copied_ids)}
        repo, stages = BatchMaterialRepository(self.conn), BatchMaterialStageRepository(self.conn)
        for share, source_row, child_row in zip(split.shares, source_rows, child_rows):
            created_id = repo.add(
                code,
                share.requirement["material_id"],
                required_qty=share.child.required,
                available_qty=share.child.initial,
                ready_status=child_row["ready_status"],
                reviewed_batch_quantity=count,
                quantity_review_required=0,
            )
            if share.operation_id is not None:
                stages.bind(created_id, mapping[share.operation_id])
            eff_origin: Optional[int] = None
            if share.child.arrivals:
                child_ids = stages.insert_arrivals(created_id, _arrival_storage_rows(share.child.arrivals))
                for idx, item in enumerate(share.child.arrivals):
                    if item.split_origin_from_child:
                        eff_origin = child_ids[idx]
                        stages.set_arrival_origin(eff_origin, eff_origin)
            requirement_id = share.requirement["id"]
            repo.update_qty(
                requirement_id,
                required_qty=share.source.required,
                available_qty=share.source.initial,
                ready_status=source_row["ready_status"],
                reviewed_batch_quantity=remaining,
                quantity_review_required=0,
            )
            if share.child.arrivals:
                new_source_rows = [
                    {
                        "id": item.id,
                        "arrival_date": item.arrival_date,
                        "qty": item.qty,
                        "origin_id": eff_origin if item.split_origin_from_child else item.origin_id,
                    }
                    for item in share.source.arrivals
                ]
                stages.sync_arrivals(requirement_id, _arrival_storage_rows(share.original_arrivals), new_source_rows)
        self.domain.repo.update(batch["batch_id"], {"quantity": remaining, "ready_status": source_ready})
        stages.record_split(batch["batch_id"], code, batch["quantity"], count, split.day)
        return WorkbenchCommandOutcome(
            "committed",
            {
                "entity_ref": ref,
                "child_ref": batch_outcome.data["entity_ref"],
                "business_code": code,
                "quantity": count,
                "remaining_quantity": remaining,
            },
        )
