"""Explicit raw template copies and guarded resource edits, without default hours."""

from dataclasses import dataclass

from core.models.resource_capabilities import supports_source
from core.models.workbench_batch import object_fields
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.services.scheduler.contracts.external_context import merged_supplier_problem
from core.services.scheduler.template_lineage import TemplateLineageWriter
from core.services.workbench.facts.preflight_checks import ExternalContextVerdicts
from data.repositories.batch_operation_repo import BatchOperationRepository

from .facts import (
    FOREIGN_MATERIAL_STAGE_SYNC_BLOCKED,
    MATERIAL_STAGE_SYNC_BLOCKED,
    index_relations,
    require_unreferenced,
)
from .projection import BatchProjection
from .resource_choices import BatchResourceFacts
from .scope import BatchFactScope
from .template_preview import before_preview_operations, template_after, template_changes
from .template_validation import inspect_template


@dataclass(frozen=True)
class LocatedBatchOperation:
    facts: dict
    batch: dict
    relations: dict
    row: dict


@dataclass
class BatchOperationChange:
    entity_ref: str
    business_code: str
    operation_ref: str
    operation_id: int
    fields: dict


class WorkbenchBatchOperationService:
    def __init__(self, conn):
        self.conn = conn

    @staticmethod
    def normalize_sync(payload):
        # Replacement always checks completeness, so the sync command takes no options.
        return object_fields(payload, ())

    def _prepare_sync(self, facts, *, relations, op_types):
        require_unreferenced(relations)
        if relations["has_foreign_material_stages"]:
            raise WorkbenchCommandRejected("constraint_conflict", FOREIGN_MATERIAL_STAGE_SYNC_BLOCKED)
        if relations["has_own_stage_refs"]:
            raise WorkbenchCommandRejected("constraint_conflict", MATERIAL_STAGE_SYNC_BLOCKED)
        status, rows, groups = inspect_template(facts, op_types)
        if status["diagnostics"]:
            raise WorkbenchCommandRejected("constraint_conflict", "\n".join(row["message"] for row in status["diagnostics"]))
        return rows, groups

    def sync_preview_normalized(self, scope: BatchFactScope, ref):
        facts = scope.load()
        batch = scope.batch(ref)
        projection = BatchProjection(facts)
        relations = projection.relations[batch["batch_id"]]
        rows, groups = self._prepare_sync(
            facts, relations=relations, op_types=projection.inspector.resources.catalogs["op_type"]
        )
        before_ops = before_preview_operations(relations["operations"], batch, projection)
        after_ops = template_after(rows, groups, projection)
        return {"entity_ref": ref, "business_code": batch["batch_id"], "operation": "batch.sync_confirm",
                "before": before_ops, "after": after_ops, **template_changes(before_ops, after_ops),
                "warnings": []}

    def sync_normalized(self, scope: BatchFactScope, ref):
        if not self.conn.in_transaction:
            raise RuntimeError("工序同步必须由工作台命令事务持有。")
        facts = scope.load()
        batch = scope.batch(ref)
        op_types = {row["op_type_id"]: row for row in facts["OpTypes"]}
        rows, groups = self._prepare_sync(
            facts, relations=index_relations(facts)[batch["batch_id"]], op_types=op_types
        )
        writer = TemplateLineageWriter(self.conn)
        prepared = writer.prepare_templates(rows, facts=facts, groups=groups)
        BatchOperationRepository(self.conn).delete_by_batch(batch["batch_id"])
        writer.copy_prepared_templates(batch["batch_id"], prepared)
        return WorkbenchCommandOutcome("committed", {"entity_ref": ref, "business_code": batch["batch_id"], "operation_count": len(rows)})

    def locate_update_target(self, scope: BatchFactScope, ref, operation_ref) -> LocatedBatchOperation:
        """Resolve the batch and target operation (404) and enforce permanent reference blocks before fact check."""
        if not self.conn.in_transaction:
            raise RuntimeError("工序编辑必须由工作台命令事务持有。")
        facts = scope.load()
        batch = scope.batch(ref)
        relations = index_relations(facts)[batch["batch_id"]]
        operation_refs = facts["operation_refs"]
        row = next(
            (row for row in relations["operations"] if operation_refs[row["id"]] == operation_ref),
            None,
        )
        if row is None:
            raise WorkbenchCommandRejected("entity_not_found", "工序已失效或不属于该批次，不能按序号猜测替换。", 404)
        require_unreferenced(relations)
        return LocatedBatchOperation(facts, batch, relations, row)

    def prepare_update(
        self, scope: BatchFactScope, ref, payload, located: LocatedBatchOperation
    ) -> BatchOperationChange:
        """The command's normalized input and located facts produce the actual field changes."""
        row = located.row
        internal = row["source"] == "internal"
        changes = self._changes(scope, payload["fields"], internal)
        actual_changes = {key: value for key, value in changes.items() if row[key] != value}
        desired = {**row, **actual_changes}
        self._validate(
            located.facts, located.batch, desired, internal, actual_changes, located.relations["operations"]
        )
        return BatchOperationChange(
            ref, located.batch["batch_id"], payload["operation_ref"], row["id"], actual_changes
        )

    def apply_update(self, change):
        if change.fields:
            BatchOperationRepository(self.conn).update(change.operation_id, change.fields)
        return WorkbenchCommandOutcome("committed" if change.fields else "unchanged", {"entity_ref": change.entity_ref,
                                       "business_code": change.business_code, "operation_ref": change.operation_ref})

    @staticmethod
    def _changes(scope: BatchFactScope, fields, internal):
        allowed = ("machine_ref", "operator_ref", "setup_hours", "unit_hours") if internal else ("supplier_ref", "external_days")
        if set(fields) - set(allowed):
            raise WorkbenchCommandRejected("invalid_input", "要改的项和这道工序的归属对不上：自制和外协能改的内容不一样。", 422)
        changes = {}
        for key, value in fields.items():
            if key.endswith("_ref"):
                kind = key[:-4]
                changes[kind + "_id"] = scope.resolve(value, kind).entity_key if value is not None else None
            else:
                changes["ext_days" if key == "external_days" else key] = value
        return changes

    def _validate(self, facts, batch, row, internal, changes, operations):
        resources = BatchResourceFacts(facts)
        op_type_id = row["op_type_id"]
        if op_type_id is None or not supports_source(resources.catalogs["op_type"][op_type_id]["category"], row["source"]):
            raise WorkbenchCommandRejected("constraint_conflict", "该工种不支持本序归属，请先核对工艺。")
        for kind in ("machine", "operator") if internal else ("supplier",):
            key = row[kind + "_id"]
            if key is not None and resources.catalogs[kind][key]["status"] != "active":
                raise WorkbenchCommandRejected("constraint_conflict", "所选设备、人员或供应商当前不可用。")
        if internal:
            self._validate_internal(resources, row)
        else:
            self._validate_external(resources, facts, batch, row, changes, operations)

    def _validate_internal(self, resources, row):
        if row["machine_id"] is not None and row["op_type_id"] not in resources.machine_types[row["machine_id"]]:
            raise WorkbenchCommandRejected("constraint_conflict", "设备与工序工种不匹配。")
        resources.require_operator(row["operator_id"], row["op_type_id"], row["machine_id"])

    def _validate_external(self, resources, facts, batch, row, changes, operations):
        verdicts = ExternalContextVerdicts(
            {item["operation_id"]: item for item in facts["BatchExternalContexts"]}
        )
        result = verdicts.verdict(row["id"], part_no=batch["part_no"], sequence=row["seq"])
        if result[1] is not None:
            raise WorkbenchCommandRejected("constraint_conflict", result[1])
        context = result[0]
        if context["merge_mode"] == "merged":
            if "ext_days" in changes:
                raise WorkbenchCommandRejected("constraint_conflict", "合并外协组不能逐道改周期；请保留整组周期规则。")
            if "supplier_id" in changes:
                raise WorkbenchCommandRejected("constraint_conflict", "合并外协段不能单独更换供应商。请在工艺资料中整段改派，再预检并更新本批次工序。")
            members = verdicts.merged_members(operations, {batch["batch_id"]: batch["part_no"]})
            problem = merged_supplier_problem(
                context,
                row["supplier_id"],
                members.get((row["batch_id"], context["group_ref"], row["piece_id"])),
            )
            if problem is not None:
                raise WorkbenchCommandRejected("constraint_conflict", problem)
        if row["supplier_id"]:
            if not resources.supplier_capable(row["supplier_id"], row["op_type_id"]):
                raise WorkbenchCommandRejected("constraint_conflict", "这家供应商没有登记这道外协工序的能力。")
