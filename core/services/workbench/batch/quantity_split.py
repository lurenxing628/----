"""Quantity lots: read-only proposal followed by one guarded atomic command."""

from decimal import Decimal

from core.models.batch import Batch
from core.models.workbench_batch import normalize_batch_fields, number, object_fields, text
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_preflight import local_date
from core.services.material.stage_availability import MaterialReadiness, MaterialRelease, covers_quantity
from core.services.scheduler.template_lineage import TemplateLineageWriter
from data.repositories.batch_material_repo import BatchMaterialRepository
from data.repositories.batch_material_stage_repo import BatchMaterialStageRepository

from .bulk import WorkbenchBatchBulkService
from .facts import index_relations, require_unreferenced
from .materials import reduce_material_readiness
from .scope import BatchFactScope
from .service import BatchChange, WorkbenchBatchService, stored_batch_values


def normalize_split(payload):
    object_fields(payload, ("as_of_date", "quantity"), ("as_of_date",))
    count = payload.get("quantity")
    if count is not None:
        count = number(count, "quantity", integer=True, positive=True)
    return {"as_of_date": local_date(payload["as_of_date"], "as_of_date").isoformat(), "quantity": count}


def allocate(initial, arrivals, needed, day):
    """Take undated stock first, then dated arrivals; preserve every remainder."""
    take = min(initial, needed)
    remaining = needed - take
    child, source, child_entries, source_entries = [], [], [], []
    for arrival_date, amount in arrivals:
        used = min(amount, remaining) if arrival_date <= day else Decimal(0)
        if used:
            child_qty = float(used)
            child.append({"arrival_date": arrival_date, "quantity": child_qty})
            child_entries.append((arrival_date, Decimal(str(child_qty))))
        if amount > used:
            source_qty = float(amount - used)
            source.append({"arrival_date": arrival_date, "quantity": source_qty})
            source_entries.append((arrival_date, Decimal(str(source_qty))))
        remaining -= used
    if remaining and not covers_quantity(needed - remaining, needed):
        raise WorkbenchCommandRejected("material_not_ready", "可用物料不足，请重新预检可开工数量。")
    return float(take), float(initial - take), child, source, child_entries, source_entries


def _require_splittable_batch(batch, operations):
    if not operations or any(op["piece_id"] is not None for op in operations):
        raise WorkbenchCommandRejected("constraint_conflict", "仅支持已有整批工序、尚未排产和开工的批次拆分数量。")
    if batch["quantity"] <= 1:
        raise WorkbenchCommandRejected("constraint_conflict", "批次数量必须是大于 1 的整数。")


class WorkbenchQuantitySplitService:
    def __init__(self, conn, logger=None):
        self.conn = conn
        self.domain = WorkbenchBatchService(conn, logger)

    def plan_normalized(self, scope: BatchFactScope, ref, payload):
        return self._compute_split(scope, ref, payload)[0]

    def _compute_split(self, scope: BatchFactScope, ref, payload):
        facts = scope.load()
        batch = scope.batch(ref)
        relations = index_relations(facts)[batch["batch_id"]]
        require_unreferenced(relations)
        _require_splittable_batch(batch, relations["operations"])
        original = batch["quantity"]
        readiness = MaterialReadiness.from_tables(facts)
        release = MaterialRelease.from_tables(readiness, facts)
        maximum = release.splittable_quantity(batch, payload["as_of_date"])
        count = payload["quantity"] if payload["quantity"] is not None else maximum
        if not 0 < count < original or count > maximum:
            raise WorkbenchCommandRejected("constraint_conflict", f"当前可开工 {maximum} 件，原批 {original} 件；拆分数量须大于 0、小于原批且不超过可开工数量。")
        code = WorkbenchBatchBulkService._copy_code(batch["batch_id"], facts["batch_codes"], {})
        materials = []
        allocated_entries = []
        names = {row["material_id"]: row["name"] for row in facts["Materials"]}
        for row in readiness.requirements[batch["batch_id"]]:
            required = readiness.amount(row, "required_qty")
            needed = required * Decimal(count) / Decimal(original)
            initial, remainder, child_arrivals, source_arrivals, child_entries, source_entries = allocate(
                readiness.amount(row, "available_qty"),
                readiness.arrival_entries(row),
                needed,
                payload["as_of_date"],
            )
            operation_id = release.stages.get(row["id"])
            source_required = number(float(required - needed), "required_quantity", positive=True)
            child_required = number(float(needed), "required_quantity", positive=True)
            materials.append({"requirement_id": row["id"], "material_id": row["material_id"], "label": names[row["material_id"]],
                "operation_id": operation_id, "source_required": source_required,
                "child_required": child_required, "child_available": initial, "source_available": remainder,
                "child_arrivals": child_arrivals, "source_arrivals": source_arrivals})
            allocated_entries.append((source_entries, child_entries))
        with stored_batch_values(ref, batch, "拆分"):
            inherited_fields = normalize_batch_fields({
                "due_date": batch["due_date"],
                "ready_date": batch["ready_date"],
                "remark": batch["remark"],
            })
            part_name = text(batch["part_name"], "part_name")
        plan = {
            "entity_ref": ref,
            "operation": "batch.split_confirm",
            "source_code": batch["batch_id"],
            "child_code": code,
            "original_quantity": original,
            "quantity": count,
            "remaining_quantity": original - count,
            "maximum_quantity": maximum,
            "as_of_date": payload["as_of_date"],
            "materials": materials,
            "warnings": [],
        }
        return plan, batch, relations["operations"], inherited_fields, part_name, facts, allocated_entries

    def apply_normalized(self, scope: BatchFactScope, ref, payload):
        if not self.conn.in_transaction:
            raise RuntimeError("Quantity split requires the workbench command transaction.")
        plan, batch, source_operations, inherited_fields, part_name, facts, allocated_entries = self._compute_split(
            scope, ref, payload
        )
        source_rows = [
            {
                "material_id": row["material_id"],
                "operation_id": row["operation_id"],
                "required_qty": row["source_required"],
                "available_qty": row["source_available"],
                "arrival_entries": source_entries,
            }
            for row, (source_entries, _child_entries) in zip(plan["materials"], allocated_entries)
        ]
        child_rows = [
            {
                "material_id": row["material_id"],
                "operation_id": row["operation_id"],
                "required_qty": row["child_required"],
                "available_qty": row["child_available"],
                "arrival_entries": child_entries,
            }
            for row, (_source_entries, child_entries) in zip(plan["materials"], allocated_entries)
        ]
        source_ready = reduce_material_readiness(source_rows, facts["material_day"])
        child_ready = reduce_material_readiness(child_rows, facts["material_day"])
        code = plan["child_code"]
        created_batch = Batch(
            batch_id=code,
            part_no=batch["part_no"],
            part_name=part_name,
            quantity=plan["quantity"],
            due_date=inherited_fields["due_date"],
            priority=batch["priority"],
            ready_status=child_ready,
            ready_date=max(filter(None, (inherited_fields["ready_date"], payload["as_of_date"]))),
            remark=inherited_fields["remark"],
        )
        writer = TemplateLineageWriter(self.conn)
        prepared = writer.prepare_instances(source_operations, facts=facts)
        batch_outcome = self.domain.apply_prepared(BatchChange("create", code, None, {}, created_batch))
        copied_ids = writer.copy_prepared_instances(code, prepared)
        mapping = {op["id"]: op_id for op, op_id in zip(source_operations, copied_ids)}
        repo, stages = BatchMaterialRepository(self.conn), BatchMaterialStageRepository(self.conn)
        for index, row in enumerate(plan["materials"]):
            created_id = repo.add(code, row["material_id"], required_qty=row["child_required"], available_qty=row["child_available"],
                                  ready_status=child_rows[index]["ready_status"], reviewed_batch_quantity=plan["quantity"])
            operation_id = row["operation_id"]
            if operation_id is not None:
                stages.replace_operation(created_id, mapping[operation_id])
            if row["child_arrivals"]:
                stages.replace_arrivals(created_id, row["child_arrivals"])
            repo.update_qty(row["requirement_id"], required_qty=row["source_required"], available_qty=row["source_available"],
                            ready_status=source_rows[index]["ready_status"], reviewed_batch_quantity=plan["remaining_quantity"],
                            quantity_review_required=0)
            stages.replace_arrivals(row["requirement_id"], row["source_arrivals"])
        self.domain.repo.update(batch["batch_id"], {"quantity": plan["remaining_quantity"], "ready_status": source_ready})
        stages.record_split(batch["batch_id"], code, plan["original_quantity"], plan["quantity"], plan["as_of_date"])
        return WorkbenchCommandOutcome("committed", {"entity_ref": ref, "child_ref": batch_outcome.data["entity_ref"], "business_code": code,
            "quantity": plan["quantity"], "remaining_quantity": plan["remaining_quantity"]})
