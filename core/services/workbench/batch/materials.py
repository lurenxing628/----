"""Maintain batch material requirements inside the guarded command transaction."""

from collections import Counter, defaultdict
from decimal import Decimal
from typing import Any, Dict, cast

from core.models.enums import ReadyStatus
from core.models.workbench_batch_material import material_row_key
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.services.material.stage_availability import (
    arrival_day,
    covers_quantity,
    row_review_required,
    stage_target_problem,
)
from data.repositories.batch_material_repo import BatchMaterialRepository
from data.repositories.batch_material_stage_repo import BatchMaterialStageRepository
from data.repositories.batch_repo import BatchRepository

from .scope import BatchFactScope


def reduce_material_readiness(rows, material_day):
    """按已准入的分批到料 ``arrival_entries`` 归约各需求与整批齐套状态（零二次日期解析）。"""
    codes, flags = set(), []
    for row in rows:
        if (row["material_id"], row["operation_id"]) in codes:
            raise WorkbenchCommandRejected("constraint_conflict", "同一物料在同一道用料工序只能保留一条需求，请合并后再保存。")
        codes.add((row["material_id"], row["operation_id"]))
        required = Decimal(str(row["required_qty"]))
        available = Decimal(str(row["available_qty"])) + sum(
            amount for day, amount in row["arrival_entries"] if day <= material_day
        )
        row["ready_status"] = ReadyStatus.YES.value if covers_quantity(available, required) else ReadyStatus.NO.value
        flags.append((row["ready_status"] == ReadyStatus.YES.value, available > 0))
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
        arrivals = defaultdict(list)
        for row in facts["BatchMaterialArrivals"]:
            if row["requirement_id"] in requirement_ids:
                arrivals[row["requirement_id"]].append({key: row[key] for key in ("arrival_date", "quantity")})
        old: Dict[str, Dict[str, Any]] = {
            material_row_key(ref, row["id"]): dict(row, operation_id=bindings.get(row["id"]), arrivals=arrivals[row["id"]])
            for row in sorted(requirements, key=lambda row: row["id"])
        }
        if set(payload["removed_keys"]) - set(old):
            raise WorkbenchCommandRejected("stale_write", "要移除的物料需求已变化，请刷新后重新核对。")
        final: Dict[str, Dict[str, Any]] = {key: dict(row) for key, row in old.items() if key not in payload["removed_keys"]}
        materials = {row["material_id"]: row for row in facts["Materials"]}
        operation_refs = facts["operation_refs"]
        ops_by_ref = {
            operation_refs[row["id"]]: row
            for row in facts["BatchOperations"]
        }
        for index, item in enumerate(payload["rows"]):
            key = item["row_key"]
            final[key or "new:" + str(index)] = self._material_row(scope, item, key, old, materials, batch, ops_by_ref)
        for row in final.values():
            if "arrival_entries" not in row:
                # 存量未覆盖的到料日期在此单次核对（含齐套日之后的）。
                row["arrival_entries"] = [
                    (arrival_day(entry["arrival_date"]), Decimal(str(entry["quantity"])))
                    for entry in row["arrivals"]
                ]
        return old, final

    def _material_row(self, scope: BatchFactScope, item, key, old, materials, batch, ops_by_ref):
        if key is not None and key not in old:
            raise WorkbenchCommandRejected("stale_write", "要修改的物料需求已变化，请刷新后重新核对。")
        identity = scope.resolve(item["material_ref"], "material")
        if key is not None and old[key]["material_id"] != identity.entity_key:
            raise WorkbenchCommandRejected("constraint_conflict", "已有需求不能直接更换物料，请明确移除后重新新增。")
        if key is None and materials[identity.entity_key]["status"] != "active":
            raise WorkbenchCommandRejected("constraint_conflict", "所选物料已停用，请选择启用的物料。")
        if "unit" in item and (item["unit"] or "") != (materials[identity.entity_key]["unit"] or "").strip():
            raise WorkbenchCommandRejected("stale_write", "物料计量单位已变化，请刷新后按最新单位重新核对数量。")
        operation = self._operation_id(item, old[key]["operation_id"] if key else None, batch["batch_id"], ops_by_ref)
        has_submitted_arrivals = "arrivals" in item
        arrivals = item["arrivals"] if has_submitted_arrivals else (old[key]["arrivals"] if key else [])
        result = {
            "id": old[key]["id"] if key else None,
            "operation_id": operation,
            "arrivals": arrivals,
            "batch_id": batch["batch_id"],
            "material_id": identity.entity_key,
            "required_qty": item["required_quantity"],
            "available_qty": item["available_quantity"],
        }
        if has_submitted_arrivals or not key:
            result["arrival_entries"] = [
                (entry["arrival_date"], Decimal(str(entry["quantity"]))) for entry in arrivals
            ]
        return result

    @staticmethod
    def _operation_id(item, previous, batch_id, ops_by_ref):
        if "operation_ref" not in item:
            return previous
        if item["operation_ref"] is None:
            return None
        target = ops_by_ref.get(item["operation_ref"])
        if stage_target_problem(batch_id, target) is not None:
            raise WorkbenchCommandRejected("constraint_conflict", "请选择本批次有效的整批用料工序。")
        return target["id"]

    def apply_normalized(self, scope: BatchFactScope, ref, payload):
        if not self.conn.in_transaction:
            raise RuntimeError("物料需求维护必须由工作台命令事务持有。")
        scope.include_extra_refs(item["material_ref"] for item in payload["rows"])
        facts = scope.load()
        batch = scope.batch(ref)
        old, final = self._proposed(scope, ref, payload, batch, facts)
        ready = reduce_material_readiness(final.values(), facts["material_day"])
        changed = bool(payload["removed_keys"])
        for key in payload["removed_keys"]:
            self.repo.delete(cast(int, old[key]["id"]))
        touched = {item["row_key"] for item in payload["rows"]}
        changed = self._save_requirements(batch, old, final, touched) or changed
        if any(key not in touched and key in old and row_review_required(old[key]) for key in final):
            ready = "no"
        if ready != batch["ready_status"]:
            self.batches.update(batch["batch_id"], {"ready_status": ready})
            changed = True
        return WorkbenchCommandOutcome("committed" if changed else "unchanged", {
            "entity_ref": ref, "business_code": batch["batch_id"], "material_count": len(final), "ready_status": ready})

    def _save_requirements(self, batch, old, final, touched):
        changed = False
        for key, row in final.items():
            previous = old.get(key)
            changed = self._save_row(batch, row, previous, reviewed=(key not in old or key in touched)) or changed
        return changed

    def _save_row(self, batch, row, previous, *, reviewed):
        fields = {name: row[name] for name in ("required_qty", "available_qty", "ready_status")}
        batch_qty = batch["quantity"]
        if row["id"] is None:
            row["id"] = self.repo.add(
                batch["batch_id"], row["material_id"], **fields, reviewed_batch_quantity=batch_qty
            )
            if row["operation_id"] is not None:
                self.stages.replace_operation(row["id"], row["operation_id"])
            if row["arrivals"]:
                self.stages.replace_arrivals(row["id"], row["arrivals"])
            return True
        changed = False
        needs_review_write = reviewed and (
            previous["reviewed_batch_quantity"] != batch_qty or previous["quantity_review_required"] != 0
        )
        if any(previous[name] != value for name, value in fields.items()):
            self.repo.update_qty(
                row["id"],
                **fields,
                reviewed_batch_quantity=batch_qty if reviewed else previous["reviewed_batch_quantity"],
                quantity_review_required=0 if reviewed else previous["quantity_review_required"],
            )
            changed = True
        elif needs_review_write:
            self.repo.mark_reviewed(row["id"], batch_qty)
            changed = True
        if previous["operation_id"] != row["operation_id"]:
            self.stages.replace_operation(row["id"], row["operation_id"])
            changed = True
        if Counter((item["arrival_date"], item["quantity"]) for item in previous["arrivals"]) != Counter(
            (item["arrival_date"], item["quantity"]) for item in row["arrivals"]
        ):
            self.stages.replace_arrivals(row["id"], row["arrivals"])
            changed = True
        return changed
