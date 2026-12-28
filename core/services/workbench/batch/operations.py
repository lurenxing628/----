"""Template-lineage operation sync and guarded per-operation edits, without default hours."""

from dataclasses import dataclass
from typing import Dict, Iterable, Optional

from core.models.duration import total_internal_demand_us
from core.models.external_context import merged_supplier_problem
from core.models.resource_capabilities import supports_source
from core.models.workbench_batch import object_fields
from core.models.workbench_command import SHAPE_REJECTED, WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.services.personnel.operator_qualification import OperatorQualificationError
from core.services.process.workflow_state import project_part_workflow
from core.services.scheduler.template_lineage import TemplateCopyTarget, TemplateLineageWriter
from core.services.workbench.facts.preflight_checks import ExternalContextVerdicts
from data.repositories.batch_material_stage_repo import BatchMaterialStageRepository
from data.repositories.batch_operation_repo import BatchOperationRepository

from .facts import index_relations, require_structure_editable
from .projection import BatchProjection
from .resource_choices import BatchResourceFacts
from .scope import BatchFactScope
from .template_preview import sync_preview
from .template_sync import CHOICES, MANUAL_CONTENT, SyncStep, carried_assignment, plan_sync

_TEMPLATE_NOT_READY = "零件工艺还有缺项，请先到工艺详情补齐并保存，再更新工序。"


def require_internal_resources(resources, row):
    """自制工序指定的设备、人员核对：都还启用、设备能做这道工序的工种、人员获该设备授权并有本工种资格；不满足时拒绝。
    逐道改设备人员与按模板替换时带不带原指定共用这一套核对。"""
    for kind in ("machine", "operator"):
        key = row[kind + "_id"]
        if key is not None and resources.catalogs[kind][key]["status"] != "active":
            raise WorkbenchCommandRejected("constraint_conflict", "所选设备、人员或供应商当前不可用。")
    if row["machine_id"] is not None and row["op_type_id"] not in resources.machine_types[row["machine_id"]]:
        raise WorkbenchCommandRejected("constraint_conflict", "设备与工序工种不匹配。")
    resources.require_operator(row["operator_id"], row["op_type_id"], row["machine_id"])


def _carry_problem(resources, step) -> Optional[str]:
    row = step.existing
    if (
        row["source"] != "internal"
        or step.template.row["source"] != "internal"
        or (row["op_type_id"] != step.template.row["op_type_id"])
    ):
        return "这道工序的归属或工种变了。"
    try:
        # 新旧同为自制、同一工种：核对原指定能不能照样指定到新工序上。
        require_internal_resources(resources, row)
    except (WorkbenchCommandRejected, OperatorQualificationError) as exc:
        return str(exc)
    return None


def carried_assignments(resources, steps: Iterable[SyncStep]) -> Dict[str, Optional[str]]:
    """按模板工序永久编号给出 ``steps`` 里原来指定了设备或人员的工序若按模板插入还带不带得上：带得上为空，带不上为原因。"""
    return {step.template_ref: _carry_problem(resources, step) for step in steps}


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
        """同步预检的选择，在路由准入一次：``choices`` 按批次工序永久编号给待人选工序选 ``use_template``（用新工艺）或
        ``keep_batch``（保留批次现状）；``materials`` 按物料需求行键给要改绑的用料选去处（预检给出的位置键，开工前为空）。
        两项都可省略，省略就是还没选；选得齐不齐、在不在候选里由预检列为问题。"""
        object_fields(payload, ("choices", "materials"))
        choices, materials = payload.get("choices", {}), payload.get("materials", {})
        if (
            type(choices) is not dict
            or any(value not in CHOICES for value in choices.values())
            or type(materials) is not dict
            or any(value is not None and type(value) is not str for value in materials.values())
        ):
            raise WorkbenchCommandRejected("invalid_input", SHAPE_REJECTED, 400)
        return {"choices": choices, "materials": materials}

    def _prepare_sync(self, facts, ref, batch, relations, payload, *, collect_problems: bool = True):
        """从工艺更新工序的前提（结构门、零件工时章）与按这份选择算出的同步规划；预检与确认共用。"""
        require_structure_editable(relations)
        [part] = facts["Parts"]
        if not project_part_workflow(part)["ready"]:
            raise WorkbenchCommandRejected("constraint_conflict", _TEMPLATE_NOT_READY)
        writer = TemplateLineageWriter(self.conn)
        groups = {row["group_id"]: row for row in facts["ExternalGroups"]}
        prepared = writer.prepare_templates(facts["PartOperations"], facts=facts, groups=groups)
        return writer, plan_sync(
            facts, relations, ref, prepared, payload, quantity=batch["quantity"], collect_problems=collect_problems
        )

    def sync_preview_normalized(self, scope: BatchFactScope, ref, payload):
        facts = scope.load()
        batch = scope.batch(ref)
        projection = BatchProjection(facts)
        _writer, plan = self._prepare_sync(facts, ref, batch, projection.relations[batch["batch_id"]], payload)
        steps = [step for step in plan.steps if step.disposition in ("replaced", "pending") and step.has_assignment]
        carried = carried_assignments(projection.inspector.resources, steps) if steps else {}
        return {
            "entity_ref": ref,
            "business_code": batch["batch_id"],
            "operation": "batch.sync_confirm",
            **sync_preview(plan, batch, projection, carried),
            "problems": plan.problems,
            "warnings": [],
            "can_confirm": not plan.problems,
        }

    def sync_normalized(self, scope: BatchFactScope, ref, payload):
        """用预检票绑定的同一份选择在写事务里重算规划并写入：解除受影响用料的旧绑定 → 按编号删除被替换与删除的工序 →
        一次插入按模板新增的工序（带上还能用的原指定）→ 绑定用料的新去处。全部保留时不写业务表。"""
        if not self.conn.in_transaction:
            raise RuntimeError("工序同步必须由工作台命令事务持有。")
        facts = scope.load()
        batch = scope.batch(ref)
        batch_id = batch["batch_id"]
        writer, plan = self._prepare_sync(
            facts, ref, batch, index_relations(facts)[batch_id], payload, collect_problems=False
        )
        data = {
            "entity_ref": ref,
            "business_code": batch_id,
            "operation_count": sum(step.template is not None for step in plan.steps),
        }
        if not plan.changed:
            return WorkbenchCommandOutcome("unchanged", data)
        inserted_steps = [step for step in plan.steps if step.uses_template]
        steps = [step for step in inserted_steps if step.has_assignment]
        carried = carried_assignments(BatchResourceFacts(facts), steps) if steps else {}
        assignments = {step.template_ref: carried_assignment(step, carried) for step in steps}
        stages = BatchMaterialStageRepository(self.conn)
        stages.unbind([move.requirement["id"] for move in plan.moves])
        BatchOperationRepository(self.conn).delete_by_ids(plan.deleted_ids)
        inserted = (
            writer.copy_prepared_templates(
                [TemplateCopyTarget(batch_id, [step.template for step in inserted_steps], assignments)]
            )[batch_id]
            if inserted_steps
            else {}
        )
        for move in plan.moves:
            target = move.target
            if target is not None:
                stages.bind(
                    move.requirement["id"],
                    target.existing["id"] if target.keeps_batch else inserted[target.template_ref],
                )
        return WorkbenchCommandOutcome("committed", data)

    def locate_update_target(self, scope: BatchFactScope, ref, operation_ref) -> LocatedBatchOperation:
        """Resolve the batch and target operation (404) and enforce the structure gate before fact check."""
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
        require_structure_editable(relations)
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
        self._validate(located.facts, located.batch, desired, internal, actual_changes, located.relations["operations"])
        return BatchOperationChange(ref, located.batch["batch_id"], payload["operation_ref"], row["id"], actual_changes)

    def apply_update(self, change):
        if change.fields:
            BatchOperationRepository(self.conn).update(change.operation_id, change.fields)
        return WorkbenchCommandOutcome(
            "committed" if change.fields else "unchanged",
            {
                "entity_ref": change.entity_ref,
                "business_code": change.business_code,
                "operation_ref": change.operation_ref,
            },
        )

    @staticmethod
    def _changes(scope: BatchFactScope, fields, internal):
        columns = {key: key[:-4] + "_id" if key.endswith("_ref") else key for key in fields}
        # 自制工序还能指定设备、人员；其余能改的只有批次能单独改的内容列。
        allowed = ("machine_id", "operator_id") + MANUAL_CONTENT["internal"] if internal else MANUAL_CONTENT["external"]
        if set(columns.values()) - set(allowed):
            raise WorkbenchCommandRejected(
                "invalid_input", "要改的项和这道工序的归属对不上：自制和外协能改的内容不一样。", 422
            )
        changes = {}
        for key, value in fields.items():
            if key.endswith("_ref"):
                changes[columns[key]] = scope.resolve(value, key[:-4]).entity_key if value is not None else None
            else:
                changes[columns[key]] = value
        return changes

    def _validate(self, facts, batch, row, internal, changes, operations):
        resources = BatchResourceFacts(facts)
        op_type_id = row["op_type_id"]
        if op_type_id is None or not supports_source(
            resources.catalogs["op_type"][op_type_id]["category"], row["source"]
        ):
            raise WorkbenchCommandRejected("constraint_conflict", "该工种不支持本序归属，请先核对工艺。")
        if internal:
            if (
                ("setup_us" in changes or "unit_us" in changes)
                and row["setup_us"] is not None
                and row["unit_us"] is not None
            ):
                total_internal_demand_us(
                    row["setup_us"],
                    row["unit_us"],
                    batch["quantity"],
                    field="fields.unit_hours" if "unit_us" in changes else "fields.setup_hours",
                    subject="这道工序",
                )
            require_internal_resources(resources, row)
        else:
            self._validate_external(resources, facts, batch, row, changes, operations)

    def _validate_external(self, resources, facts, batch, row, changes, operations):
        supplier = row["supplier_id"]
        if supplier is not None and resources.catalogs["supplier"][supplier]["status"] != "active":
            raise WorkbenchCommandRejected("constraint_conflict", "所选设备、人员或供应商当前不可用。")
        verdicts = ExternalContextVerdicts({item["operation_id"]: item for item in facts["BatchExternalContexts"]})
        result = verdicts.verdict(row["id"], part_no=batch["part_no"], sequence=row["seq"])
        if result[1] is not None:
            raise WorkbenchCommandRejected("constraint_conflict", result[1])
        context = result[0]
        if context["merge_mode"] == "merged":
            if "ext_us" in changes:
                raise WorkbenchCommandRejected("constraint_conflict", "合并外协组不能逐道改周期；请保留整组周期规则。")
            if "supplier_id" in changes:
                raise WorkbenchCommandRejected(
                    "constraint_conflict",
                    "合并外协组不能单独更换供应商。请在工艺资料中整组改派，再预检并更新本批次工序。",
                )
            members = verdicts.merged_members(operations, {batch["batch_id"]: batch["part_no"]})
            problem = merged_supplier_problem(
                context,
                row["supplier_id"],
                members.get((row["batch_id"], context["group_ref"])),
            )
            if problem is not None:
                raise WorkbenchCommandRejected("constraint_conflict", problem)
        if row["supplier_id"]:
            if not resources.supplier_capable(row["supplier_id"], row["op_type_id"]):
                raise WorkbenchCommandRejected("constraint_conflict", "这家供应商没有登记这道外协工序的能力。")
