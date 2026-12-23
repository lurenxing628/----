"""Quantity lots numbered by the company's card rule: read-only proposal followed by one guarded atomic command."""

from decimal import Decimal
from typing import Any, Dict, List, Mapping, NamedTuple, Optional, Tuple

from core.errors import ValidationError
from core.models.batch import Batch
from core.models.workbench_batch import normalize_batch_fields, number, object_fields, text
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_preflight import local_date
from core.services.material.stage_availability import MaterialReadiness, MaterialRelease, covers_quantity
from core.services.scheduler.template_lineage import TemplateLineageWriter
from data.repositories.batch_material_repo import BatchMaterialRepository
from data.repositories.batch_material_stage_repo import BatchMaterialStageRepository

from .facts import index_relations, require_splittable, split_tier
from .materials import reduce_material_readiness
from .scope import BatchFactScope
from .service import BatchChange, WorkbenchBatchService, stored_batch_values

#: 拆批物料份额的计量单位至少精确到 6 位小数。
_MIN_SHARE_PLACES = 6


def normalize_split(payload):
    """``as_of_date``（按哪天以前的到料分配物料）与 ``quantity`` 都可留空：日期留空用本次读取的物料日，数量留空时有物料需求
    的批次取最多可拆数量，没有物料需求的批次必须填。"""
    object_fields(payload, ("as_of_date", "quantity"))
    count = payload.get("quantity")
    if count is not None:
        count = number(count, "quantity", integer=True, positive=True)
    day = payload.get("as_of_date")
    return {"as_of_date": None if day is None else local_date(day, "as_of_date").isoformat(), "quantity": count}


Arrivals = Tuple[Tuple[str, Decimal], ...]


class Portion(NamedTuple):
    """一批分到的一份物料：需求量、初始到料与逐笔分日到料 ``(到料日, 数量)``，都是十进制数。"""

    required: Decimal
    initial: Decimal
    arrivals: Arrivals


class MaterialShare(NamedTuple):
    """一条物料需求拆成的两份：``source`` 留原批，``child`` 归新卡，两份的各量都是同一计量单位的整数倍。拆批预检的显示、
    确认的写入与两边的齐套都用这一份。"""

    requirement: Mapping[str, Any]
    operation_id: Optional[int]
    source: Portion
    child: Portion


def share_requirement(requirement, operation_id, whole: Portion, count, original, day) -> MaterialShare:
    """按件数比例 ``count / original`` 拆一条物料需求 ``whole``。计量单位取 10^-k，k = max(6, 这条需求的需求量、初始到料与
    各笔分日到料现有的小数位数)：新卡的需求量是原需求量按比例向下取到整单位，原批留余数（十进制相减）；新卡的需求量就是它
    分到料的预算，先扣初始到料，再按到料日先后逐笔扣 ``day`` 以前到的，其余都留原批。所有份额都是这个单位的整数倍，父子
    两份以及此后任意一组卡按十进制相加都正好是原值，所以撤销拆批直接相加就守恒。

    物料数量在唯一录入边界已定型为最多 6 位小数且单笔小于 10 亿（不超过 10^15 个最小单位，远低于双精度精确整数上限），
    落库 SQLite REAL 回读后按最短文本取十进制（``Decimal(str(x))``）天然原样还原全部份额与部分和。新卡分到的需求量
    向下取整后为 0 时，拒绝并指向拆出数量字段。"""
    amounts = (whole.required, whole.initial, *(amount for _day, amount in whole.arrivals))
    places = max(_MIN_SHARE_PLACES, *(-int(amount.as_tuple().exponent) for amount in amounts))
    child_required = Decimal(int(whole.required.scaleb(places)) * count // original).scaleb(-places)
    if not child_required:
        raise ValidationError("拆出数量过少，按比例分到的物料需求量为 0，请增加拆出数量。", field="quantity")
    child_initial = min(whole.initial, child_required)
    remaining = child_required - child_initial
    child_arrivals: List[Tuple[str, Decimal]] = []
    source_arrivals: List[Tuple[str, Decimal]] = []
    for arrival_date, amount in whole.arrivals:
        used = min(amount, remaining) if arrival_date <= day else Decimal(0)
        if used:
            child_arrivals.append((arrival_date, used))
        if amount > used:
            source_arrivals.append((arrival_date, amount - used))
        remaining -= used
    if remaining and not covers_quantity(child_required - remaining, child_required):
        raise WorkbenchCommandRejected("material_not_ready", "可用物料不足，请重新预检可开工数量。")
    return MaterialShare(
        requirement,
        operation_id,
        Portion(whole.required - child_required, whole.initial - child_initial, tuple(source_arrivals)),
        Portion(child_required, child_initial, tuple(child_arrivals)),
    )


def _arrival_rows(entries: Arrivals) -> List[Dict[str, Any]]:
    return [{"arrival_date": arrival_date, "quantity": float(amount)} for arrival_date, amount in entries]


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
                    "source_required": float(share.source.required),
                    "child_required": float(share.child.required),
                    "child_available": float(share.child.initial),
                    "source_available": float(share.source.initial),
                    "child_arrivals": _arrival_rows(share.child.arrivals),
                    "source_arrivals": _arrival_rows(share.source.arrivals),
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
        if any(op["piece_id"] is not None for op in relations["operations"]):
            raise WorkbenchCommandRejected("constraint_conflict", "仅支持已有整批工序、尚未排产和开工的批次拆分数量。")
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
                        readiness.amount(row, "required_qty"),
                        readiness.amount(row, "available_qty"),
                        readiness.arrival_entries(row),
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
                        "required_qty": share.source.required,
                        "available_qty": share.source.initial,
                        "arrival_entries": share.source.arrivals,
                    }
                )
                child_rows.append(
                    {
                        "required_qty": share.child.required,
                        "available_qty": share.child.initial,
                        "arrival_entries": share.child.arrivals,
                    }
                )
            source_ready = reduce_material_readiness(source_rows, split.facts["material_day"])
            child_ready = reduce_material_readiness(child_rows, split.facts["material_day"])
            ready_date = max(filter(None, (inherited_fields["ready_date"], split.day)))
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
        copied_ids = writer.copy_prepared_instances(code, prepared)
        mapping = {op["id"]: op_id for op, op_id in zip(split.operations, copied_ids)}
        repo, stages = BatchMaterialRepository(self.conn), BatchMaterialStageRepository(self.conn)
        for share, source_row, child_row in zip(split.shares, source_rows, child_rows):
            created_id = repo.add(
                code,
                share.requirement["material_id"],
                required_qty=float(share.child.required),
                available_qty=float(share.child.initial),
                ready_status=child_row["ready_status"],
                reviewed_batch_quantity=count,
                quantity_review_required=0,
            )
            if share.operation_id is not None:
                stages.bind(created_id, mapping[share.operation_id])
            if share.child.arrivals:
                stages.replace_arrivals(created_id, _arrival_rows(share.child.arrivals))
            requirement_id = share.requirement["id"]
            repo.update_qty(
                requirement_id,
                required_qty=float(share.source.required),
                available_qty=float(share.source.initial),
                ready_status=source_row["ready_status"],
                reviewed_batch_quantity=remaining,
                quantity_review_required=0,
            )
            if share.child.arrivals:
                stages.replace_arrivals(requirement_id, _arrival_rows(share.source.arrivals))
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
