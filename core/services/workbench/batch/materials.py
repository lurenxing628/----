"""Maintain batch material requirements inside the guarded command transaction."""

from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any, Dict, List, cast

from core.errors import ValidationError
from core.models.enums import ReadyStatus
from core.models.exact_qty import ExactQty
from core.models.workbench_batch_material import ARRIVALS_LIMIT_MESSAGE, MAX_MATERIAL_ARRIVALS, material_row_key
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.services.material.stage_availability import (
    arrival_day,
    row_review_required,
    stage_target_problem,
)
from data.repositories.batch_material_repo import BatchMaterialRepository
from data.repositories.batch_material_stage_repo import BatchMaterialStageRepository
from data.repositories.batch_repo import BatchRepository

from .scope import BatchFactScope


def repeated_material_positions(positions):
    """同一物料在同一道用料工序只能有一条需求：``positions`` 是各条需求的 ``(物料, 用料位置)``（开工前用料的位置为空），
    返回出现不止一次的那些位置。物料保存与按工艺更新工序核对最终用料位置共用这一条规则。"""
    return {position for position, count in Counter(positions).items() if count > 1}


def reduce_material_readiness(rows, material_day):
    """按已准入的分批到料 ``arrival_entries`` 归约各需求与整批齐套状态（零二次日期解析），逐行写上 ``ready_status``。
    ``rows`` 是一批定型后的全部需求：同一物料同一道用料工序只有一条，由物料保存核对，拆批与撤销拆批的输出本来就成立。"""
    flags = []
    for row in rows:
        required: ExactQty = row["required"]
        available: ExactQty = row["available"]
        for day, amount in row["arrival_entries"]:
            if day <= material_day:
                available = available + amount
        row["ready_status"] = ReadyStatus.YES.value if available >= required else ReadyStatus.NO.value
        flags.append((row["ready_status"] == ReadyStatus.YES.value, not available.is_zero))
    if flags and all(flag[0] for flag in flags):
        return ReadyStatus.YES.value
    return ReadyStatus.PARTIAL.value if any(flag[1] for flag in flags) else ReadyStatus.NO.value


class WorkbenchBatchMaterialService:
    def __init__(self, conn, logger=None):
        self.conn = conn
        self.repo = BatchMaterialRepository(conn, logger)
        self.batches = BatchRepository(conn, logger)
        self.stages = BatchMaterialStageRepository(conn, logger)

    def _proposed(self, scope: BatchFactScope, ref, payload, batch, facts):
        requirements = [row for row in facts["BatchMaterials"] if row["batch_id"] == batch["batch_id"]]
        requirement_ids = {row["id"] for row in requirements}
        bindings = {row["requirement_id"]: row["operation_id"] for row in facts["BatchMaterialStages"]}
        arrivals: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
        for row in facts["BatchMaterialArrivals"]:
            if row["requirement_id"] in requirement_ids:
                arrivals[row["requirement_id"]].append(
                    {
                        "id": row["id"],
                        "arrival_date": row["arrival_date"],
                        "qty": ExactQty.from_row(row, "qty_"),
                        "origin_id": row["origin_id"],
                    }
                )
        old: Dict[str, Dict[str, Any]] = {
            material_row_key(ref, row["id"]): {
                **row,
                "required": ExactQty.from_row(row, "required_"),
                "available": ExactQty.from_row(row, "available_"),
                "operation_id": bindings.get(row["id"]),
                "arrivals": arrivals[row["id"]],
                "arrivals_by_key": {material_row_key(ref, item["id"]): item for item in arrivals[row["id"]]},
            }
            for row in sorted(requirements, key=lambda row: row["id"])
        }
        if set(payload["removed_keys"]) - set(old):
            raise WorkbenchCommandRejected("stale_write", "要移除的物料需求已变化，请刷新后重新核对。")
        final: Dict[str, Dict[str, Any]] = {
            key: dict(row) for key, row in old.items() if key not in payload["removed_keys"]
        }
        materials = {row["material_id"]: row for row in facts["Materials"]}
        operation_refs = facts["operation_refs"]
        ops_by_ref = {operation_refs[row["id"]]: row for row in facts["BatchOperations"]}
        for index, item in enumerate(payload["rows"]):
            key = item["row_key"]
            final[key or "new:" + str(index)] = self._material_row(
                scope, index, item, key, old, materials, batch, ops_by_ref
            )
        for row in final.values():
            if "arrival_entries" not in row:
                # 存量未覆盖的到料日期在此单次核对（含齐套日之后的）。
                row["arrival_entries"] = [
                    (arrival_day(entry["arrival_date"]), entry["qty"]) for entry in row["arrivals"]
                ]
        return old, final

    def _material_row(self, scope: BatchFactScope, index, item, key, old, materials, batch, ops_by_ref):
        if key is not None and key not in old:
            raise WorkbenchCommandRejected("stale_write", "要修改的物料需求已变化，请刷新后重新核对。")
        prev_row = None if key is None else old[key]
        identity = scope.resolve(item["material_ref"], "material")
        if prev_row is not None and prev_row["material_id"] != identity.entity_key:
            raise WorkbenchCommandRejected("constraint_conflict", "已有需求不能直接更换物料，请明确移除后新增。")
        if prev_row is None and materials[identity.entity_key]["status"] != "active":
            raise WorkbenchCommandRejected("constraint_conflict", "所选物料已停用，请选择启用的物料。")
        if "unit" in item and (item["unit"] or "") != (materials[identity.entity_key]["unit"] or "").strip():
            raise WorkbenchCommandRejected("stale_write", "物料计量单位已变化，请刷新后按最新单位重新核对数量。")
        operation = self._operation_id(item, batch["batch_id"], ops_by_ref)
        if prev_row is None:
            required = ExactQty(cast(int, item["required_micro"]))
            available = ExactQty(cast(int, item["available_micro"]))
        else:
            required = prev_row["required"] if item["required_micro"] is None else ExactQty(item["required_micro"])
            available = prev_row["available"] if item["available_micro"] is None else ExactQty(item["available_micro"])
        has_submitted_arrivals = "arrivals" in item
        if has_submitted_arrivals and prev_row is not None:
            if len(item["arrivals"]) > max(MAX_MATERIAL_ARRIVALS, len(prev_row["arrivals"])):
                raise ValidationError(ARRIVALS_LIMIT_MESSAGE, field=f"rows.{index}.arrivals")
        if has_submitted_arrivals:
            old_arrivals_by_key = {} if prev_row is None else prev_row["arrivals_by_key"]
            arrivals: List[Dict[str, Any]] = []
            for entry in item["arrivals"]:
                arr_key = entry["arrival_key"]
                if arr_key is None:
                    arrivals.append(
                        {
                            "id": None,
                            "arrival_date": entry["arrival_date"],
                            "qty": ExactQty(cast(int, entry["qty_micro"])),
                            "origin_id": None,
                        }
                    )
                    continue
                old_entry = old_arrivals_by_key.get(arr_key)
                if old_entry is None:
                    raise WorkbenchCommandRejected("stale_write", "分批到料记录已变化，请刷新后重新核对。")
                new_micro = entry["qty_micro"]
                if new_micro is None:
                    qty = old_entry["qty"]
                    origin_id = old_entry["origin_id"]
                else:
                    qty = ExactQty(new_micro)
                    origin_id = old_entry["origin_id"] if qty == old_entry["qty"] else None
                arrivals.append(
                    {
                        "id": old_entry["id"],
                        "arrival_date": entry["arrival_date"],
                        "qty": qty,
                        "origin_id": origin_id,
                    }
                )
        else:
            arrivals = prev_row["arrivals"] if prev_row is not None else []
        result: Dict[str, Any] = {
            "id": prev_row["id"] if prev_row is not None else None,
            "operation_id": operation,
            "arrivals": arrivals,
            "batch_id": batch["batch_id"],
            "material_id": identity.entity_key,
            "required": required,
            "available": available,
        }
        if has_submitted_arrivals or prev_row is None:
            result["arrival_entries"] = [(entry["arrival_date"], entry["qty"]) for entry in arrivals]
        return result

    @staticmethod
    def _operation_id(item, batch_id, ops_by_ref):
        if item["operation_ref"] is None:
            return None
        target = ops_by_ref.get(item["operation_ref"])
        if stage_target_problem(batch_id, target) is not None:
            raise WorkbenchCommandRejected("constraint_conflict", "请选择本批次有效的整批用料工序。")
        return target["id"]

    def apply_normalized(self, scope: BatchFactScope, ref, payload):
        if not self.conn.in_transaction:
            raise RuntimeError("物料需求维护必须由工作台命令事务持有。")
        facts = scope.load()
        batch = scope.batch(ref)
        old, final = self._proposed(scope, ref, payload, batch, facts)
        if repeated_material_positions((row["material_id"], row["operation_id"]) for row in final.values()):
            raise WorkbenchCommandRejected(
                "constraint_conflict", "同一物料在同一道用料工序只能保留一条需求，请合并后再保存。"
            )
        changed = bool(payload["removed_keys"])
        for key in payload["removed_keys"]:
            self.repo.delete(cast(int, old[key]["id"]))
        touched = {item["row_key"] for item in payload["rows"]}
        if final:
            ready = reduce_material_readiness(final.values(), facts["material_day"])
            if any(key not in touched and key in old and row_review_required(old[key]) for key in final):
                ready = ReadyStatus.NO.value
        elif old:
            ready = ReadyStatus.NO.value
        else:
            ready = batch["ready_status"]
        changed = self._save_requirements(batch, old, final, touched) or changed
        if ready != batch["ready_status"]:
            self.batches.update(batch["batch_id"], {"ready_status": ready})
            changed = True
        return WorkbenchCommandOutcome(
            "committed" if changed else "unchanged",
            {
                "entity_ref": ref,
                "business_code": batch["batch_id"],
                "material_count": len(final),
                "ready_status": ready,
            },
        )

    def _save_requirements(self, batch, old, final, touched):
        changed = False
        for key, row in final.items():
            if key in old and key not in touched:
                continue
            previous = old.get(key)
            changed = self._save_row(batch, row, previous) or changed
        return changed

    def _save_row(self, batch, row, previous):
        batch_qty = batch["quantity"]
        if row["id"] is None:
            row["id"] = self.repo.add(
                batch["batch_id"],
                row["material_id"],
                required_qty=row["required"],
                available_qty=row["available"],
                ready_status=row["ready_status"],
                reviewed_batch_quantity=batch_qty,
                quantity_review_required=0,
            )
            if row["operation_id"] is not None:
                self.stages.bind(row["id"], row["operation_id"])
            if row["arrivals"]:
                self.stages.insert_arrivals(row["id"], row["arrivals"])
            return True
        changed = False
        needs_review_write = (
            previous["reviewed_batch_quantity"] != batch_qty or previous["quantity_review_required"] != 0
        )
        if (
            previous["required"] != row["required"]
            or previous["available"] != row["available"]
            or previous["ready_status"] != row["ready_status"]
        ):
            self.repo.update_qty(
                row["id"],
                required_qty=row["required"],
                available_qty=row["available"],
                ready_status=row["ready_status"],
                reviewed_batch_quantity=batch_qty,
                quantity_review_required=0,
            )
            changed = True
        elif needs_review_write:
            self.repo.mark_reviewed(row["id"], batch_qty)
            changed = True
        if previous["operation_id"] != row["operation_id"]:
            self.stages.replace_operation(row["id"], row["operation_id"])
            changed = True
        if row["arrivals"] is not previous["arrivals"]:
            changed = self.stages.sync_arrivals(row["id"], previous["arrivals"], row["arrivals"]) or changed
        return changed
