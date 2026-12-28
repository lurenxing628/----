"""Public batch facts, never guessed scheduling or execution state."""

from functools import cached_property
from typing import Any, Dict, List, Mapping, cast

from core.models.duration import us_to_days, us_to_hours
from core.models.external_context import group_from_context, merged_supplier_problem
from core.models.workbench_batch import FIELDS
from core.models.workbench_batch_material import material_row_key
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_template_lineage import operation_code
from core.services.material.stage_availability import MaterialReadiness, row_review_required
from core.services.workbench.facts.preflight_checks import ExternalContextVerdicts

from .execution import batch_progress, copied_execution, operation_execution_fields, operation_progress
from .facts import (
    BLOCKER_MESSAGES,
    UnsplitFacts,
    delete_blocker,
    index_relations,
    split_blocker,
    split_parent_id,
    split_tier,
    structure_blocker,
    unsplit_message,
    withdraw_blocker,
)
from .pinning import pin_action_eligibility
from .resource_choices import BatchResourceFacts


def issue(message, code="data_gap"):
    return {"code": code, "message": message}


def active_entity_refs(facts):
    return {(row["kind"], row["entity_key"]): row["ref"] for row in facts["WorkbenchEntityRefs"] if row["active"]}


def entity_ref(refs, kind, key):
    if key is None:
        return None
    value = refs.get((kind, str(key)))
    if value is None:
        raise WorkbenchCommandRejected("storage_failure", "有资料缺少系统编号，请联系维护人员核对资料。", 500)
    return value


def stored_batch_fields(row):
    """批次六项字段的展示/导出值：交期与齐套日期已由表约束定型为合法 ``YYYY-MM-DD`` 文本或 None。"""
    return {key: row[key] for key in FIELDS}


def batch_choices(facts, links):
    machine_refs = {row["machine_id"]: row["ref"] for row in facts["Machines"]}
    operator_refs = {row["operator_id"]: row["ref"] for row in facts["Operators"]}
    return {
        "parts": [
            {"ref": row["ref"], "business_code": row["part_no"], "label": row["part_name"]} for row in facts["Parts"]
        ],
        "machines": [
            {"ref": row["ref"], "business_code": row["machine_id"], "label": row["name"], "status": row["status"]}
            for row in facts["Machines"]
        ],
        "operators": [
            {"ref": row["ref"], "business_code": row["operator_id"], "label": row["name"], "status": row["status"]}
            for row in facts["Operators"]
        ],
        "suppliers": [
            {"ref": row["ref"], "business_code": row["supplier_id"], "label": row["name"], "status": row["status"]}
            for row in facts["Suppliers"]
        ],
        "authorizations": [
            {"machine_ref": machine_refs[mid], "operator_ref": operator_refs[oid]} for oid, mid in sorted(links)
        ],
    }


_ROW_ACTIONS = ("batch.update", "batch.materials_update", "batch.delete", "batch.operation_update", "batch.withdraw")
#: 从工艺更新工序要看零件工时章（详情的 ``template``）。
_TEMPLATE_ACTION = "batch.sync_confirm"
#: 只有详情判得出、因此只由详情发布的动作：拆批、撤销拆批要看“父批也是子批”（单批读取的点查），从工艺更新工序要看零件
#: 工时章；列表摘要不发布它们，也不发布它们的阻断原因。
_DETAIL_ACTIONS = _ROW_ACTIONS + ("batch.split_confirm", "batch.unsplit_confirm", _TEMPLATE_ACTION)
#: 结构门管住的已发布动作：删除、逐道改工序与从工艺更新工序。改数量也受结构门管，但它与改基础信息同一个动作，由命令拒绝。
_STRUCTURE_ACTIONS = ("batch.delete", "batch.operation_update", _TEMPLATE_ACTION)
#: 工时章未盖时这项动作的阻断原因：详情在它下方逐条列出 ``template.diagnostics``，这里只提示去补齐。
_TEMPLATE_INCOMPLETE = "工艺资料还有缺项，请先补齐下列内容。"


def _row_reasons(relations) -> Dict[str, str]:
    reasons: Dict[str, str] = {}
    structure = structure_blocker(relations)
    if structure is not None:
        reasons.update((action, BLOCKER_MESSAGES[structure]) for action in _STRUCTURE_ACTIONS)
    else:
        removal = delete_blocker(relations)
        if removal is not None:
            reasons["batch.delete"] = BLOCKER_MESSAGES[removal]
    withdrawal = withdraw_blocker(relations)
    if withdrawal is not None:
        reasons["batch.withdraw"] = BLOCKER_MESSAGES[withdrawal]
    return reasons


def _published(actions, reasons) -> Dict[str, Any]:
    return {
        "capabilities": {action: action not in reasons for action in actions},
        "blocked_reasons": [{"action": action, "message": reasons[action]} for action in actions if action in reasons],
    }


def batch_action_policy(relations) -> Dict[str, Any]:
    """列表行的动作能力与阻断原因：``relations`` 是 ``index_relations`` 给这一批的关联。删除、逐道改工序先过结构门，删除
    再过删除门；撤出只过撤出门；改基础信息与物料不受门禁限制。原因文案与命令拒绝同取 ``BLOCKER_MESSAGES``。"""
    return _published(_ROW_ACTIONS, _row_reasons(relations))


def batch_detail_action_policy(
    batch, relations, template: Mapping[str, Any], parent_is_child: bool, unsplit: UnsplitFacts
) -> Dict[str, Any]:
    """详情的动作能力与阻断原因：列表行那几项之外，从工艺更新工序过结构门后再看 ``template`` 的零件工时章；拆批过拆批门
    （层级、结构门、已有工序、数量大于 1，``batch`` 是这一批的批次行，``parent_is_child`` 是单批读取点查的“父批也是子批”）；
    撤销拆批与撤销预检同过 ``unsplit_message``（卡的门、父批的结构门，再到卡上用料在父批的配对；``unsplit`` 取自详情读取的
    ``split_parent_gates`` 与 ``unsplit_stage_targets``）。"""
    reasons = _row_reasons(relations)
    if _TEMPLATE_ACTION not in reasons and not template["ready"]:
        reasons[_TEMPLATE_ACTION] = _TEMPLATE_INCOMPLETE
    split = split_blocker(batch, relations, parent_is_child)
    if split is not None:
        reasons["batch.split_confirm"] = BLOCKER_MESSAGES[split]
    message = unsplit_message(relations, unsplit)
    if message is not None:
        reasons["batch.unsplit_confirm"] = message
    return _published(_DETAIL_ACTIONS, reasons)


def operation_durations(setup_us, unit_us, ext_us):
    """一道工序展示的换型、单件工时（小时）与本序外协周期（天），未填为空；批次工序和模板替换后的行都由这里换算。"""
    return {
        "setup_hours": None if setup_us is None else us_to_hours(setup_us),
        "unit_hours": None if unit_us is None else us_to_hours(unit_us),
        "external_days": None if ext_us is None else us_to_days(ext_us),
    }


class BatchOperationInspector:
    """工序记录缺项的唯一检查器。``facts`` 只需按实际引用收窄的静态资源目录、``BatchOperations``
    与 ``BatchExternalContexts``，即列表“工序缺项”筛选读的 ``gap_check_tables``；``batch_part_nos`` 给出这些工序所属批次的
    ``part_no``；批次投影组合同一个检查器。"""

    def __init__(self, facts, batch_part_nos):
        self.resources = BatchResourceFacts(facts)
        self.catalogs = self.resources.catalogs
        self.context_verdicts = ExternalContextVerdicts(
            {row["operation_id"]: row for row in facts["BatchExternalContexts"]}
        )
        self.external_members = self.context_verdicts.merged_members(facts["BatchOperations"], batch_part_nos)

    def internal_issues(self, row, issues):
        for key, label in (("setup_us", "换型工时"), ("unit_us", "单件工时")):
            if row[key] is None:
                issues.append(issue(label + "未填写。"))
        machine = self.catalogs["machine"].get(row["machine_id"])
        operator = self.catalogs["operator"].get(row["operator_id"])
        if machine is None or machine["status"] != "active":
            issues.append(issue("设备未补齐或不可用。"))
        if operator is None or operator["status"] != "active":
            issues.append(issue("人员未补齐或不在岗。"))
        if machine and row["op_type_id"] not in self.resources.machine_types[row["machine_id"]]:
            issues.append(issue("设备与工序工种不匹配。"))
        issues.extend(self.resources.operator_issues(row["operator_id"], row["op_type_id"], row["machine_id"]))

    def _inspect_operation(self, batch, row):
        issues = []
        context = None
        merged = False
        problem = None
        if row["source"] == "internal":
            self.internal_issues(row, issues)
        else:
            supplier = self.catalogs["supplier"].get(row["supplier_id"])
            if supplier is None or supplier["status"] != "active":
                issues.append(issue("供应商未补齐或已停用。"))
            elif not self.resources.supplier_capable(row["supplier_id"], row["op_type_id"]):
                issues.append(issue("这家供应商没有登记这道外协工序的能力。"))
            context, problem = self.context_verdicts.verdict(row["id"], part_no=batch["part_no"], sequence=row["seq"])
            if context is not None:
                merged = context["merge_mode"] == "merged"
                problem = merged_supplier_problem(
                    context,
                    row["supplier_id"],
                    self.external_members.get((row["batch_id"], context["group_ref"])),
                )
            if not merged and row["ext_us"] is None:
                # 外协周期的值域由表约束保证，只剩没填一种情况。
                issues.append(issue("外协周期未填写。"))
        if row["op_type_id"] not in self.catalogs["op_type"]:
            issues.append(issue("工序工种未登记。"))
        if problem:
            issues.append(issue(problem, "external_context_invalid"))
        return context, merged, problem, issues

    def operation_record_issues(self, batch, row) -> List[Dict[str, str]]:
        """列表“工序缺项”筛选与批次摘要只取缺项列表，不构造详情才用的外协组与工时字典。"""
        return self._inspect_operation(batch, row)[3]

    def operation_record_details(self, batch, row):
        """一道工序在执行台账之外的缺项（资源、工时、外协周期与合并组），连同详情展示用的合并组与工时（小时、天）。"""
        context, merged, problem, issues = self._inspect_operation(batch, row)
        group = None if context is None else group_from_context(context)
        # 合并组按整段周期排产（成员旧逐序周期不生效），上下文不完整时同样不展示逐序周期。
        ext_us = None if (merged or problem) else row["ext_us"]
        return group, operation_durations(row["setup_us"], row["unit_us"], ext_us), issues


class _MaterialProjectionBase:
    """共享一份事实快照下的物料齐套索引构造，供批次投影与批次清单导出共用。"""

    def __init__(self, facts):
        self.facts = facts
        self.material_day = facts["material_day"]

    @cached_property
    def material_availability(self):
        return MaterialReadiness.from_tables(self.facts)


class BatchExportProjection(_MaterialProjectionBase):
    """批次清单导出：``facts`` 是 ``batch_export`` 读取范围（``export_tables``）读出的事实，三态进度直接取工序台账读模型
    按批次归约的 ``batch_statuses``，不读 ``Parts``，也不建关联索引、工序缺项检查器与台账投影。"""

    def export_entity(self, row):
        """批次清单导出的一行：``file_values`` 读的批次号、计划号、图号与六项字段，加三态进度与有效齐套。
        与列表摘要共用同一 ``stored_batch_fields`` 与有效齐套状态；导出不写零件名、工序缺项与关联计数，这里就不读不判。"""
        fields = stored_batch_fields(row)
        display_ready = self.material_availability.batch_status(row, self.material_day)
        return {
            "business_code": row["batch_id"],
            "plan_code": row["plan_code"],
            "relationships": {"part_no": row["part_no"]},
            "fields": fields,
            "status": self.facts["batch_statuses"][row["batch_id"]],
            "display_ready_status": display_ready,
        }


class BatchProjection(_MaterialProjectionBase):
    def __init__(self, facts, relations=None, *, inspector=None, record_issues=None):
        """relations 是同一份 facts 已建好的 index_relations 结果；inspector 与 record_issues 是同一读事务里
        列表“工序缺项”筛选已建好的检查器与工序记录问题映射，调用方已有就传进来，不再建或算第二遍。"""
        super().__init__(facts)
        self.parts = {row["part_no"]: row for row in facts["Parts"]}
        self.refs = active_entity_refs(facts)
        self.revisions = {
            (row["kind"], row["entity_key"]): row["revision"] for row in facts["WorkbenchEntityRefs"] if row["active"]
        }
        self.relations = index_relations(facts) if relations is None else relations
        self._record_issues = record_issues
        if inspector is not None:
            self.inspector = inspector

    def batch_header(self, row, *, readiness=None):
        part = self.parts[row["part_no"]]
        fields = stored_batch_fields(row)
        display_ready, material_issues = (
            self.material_availability.readiness_state(row, self.material_day) if readiness is None else readiness
        )
        return part, fields, display_ready, list(material_issues)

    def _ledger(self, row):
        ref = self.facts["operation_refs"][row["id"]]
        return ref, self.facts["execution"]["projections"][ref]

    @cached_property
    def inspector(self):
        """工序缺项检查器连同它的资源目录，第一次要判工序缺项或展示资源时才建。"""
        batch_part_nos = {row["batch_id"]: row["part_no"] for row in self.facts["Batches"]}
        return BatchOperationInspector(self.facts, batch_part_nos)

    def ref(self, kind, key):
        return entity_ref(self.refs, kind, key)

    def resource(self, kind, key):
        if key is None:
            return None
        row = self.inspector.catalogs[kind].get(key)
        if row is None:
            return None
        return {
            "ref": self.ref(kind, key),
            "business_code": key,
            "label": row["name"],
            "status": None if kind == "op_type" else row["status"],
        }

    def operation_summary(self, batch, row):
        """列表摘要只要进度两项与缺项，不造详情才用的台账投影和数据质量。"""
        projection = self._ledger(row)[1]
        cached = None if self._record_issues is None else self._record_issues.get(row["id"])
        record_issues = self.inspector.operation_record_issues(batch, row) if cached is None else cached
        return {**operation_progress(projection), "issues": [*record_issues, *projection.data_gaps]}

    def operation(self, batch, row):
        ref, projection = self._ledger(row)
        return self._operation(batch, row, ref, projection)

    def copied_operation(self, created, row):
        """复制出的工序：保留原工序的 id/batch_id 去核对随之复制的外协周期和合并组；执行情况是新批次里一道还没报工的新工序。"""
        copied = {**row, "op_code": operation_code(created["batch_id"], row["seq"])}
        ref = self.facts["operation_refs"][row["id"]]
        plan_identity = self.facts["execution"]["projections"][ref].plan_identity
        execution = copied_execution(copied, created["quantity"], plan_identity)
        return self._operation(created, copied, None, execution)

    def operation_resources(self, *, machine, operator, supplier, op_type):
        """一道工序的四类资源与比较用的 *_ref。批次工序和模板替换后的行都由这里生成，两边同形。"""
        resources = {
            kind: self.resource(kind, key)
            for kind, key in (
                ("machine", machine),
                ("operator", operator),
                ("supplier", supplier),
                ("op_type", op_type),
            )
        }
        return {
            **{kind + "_ref": item["ref"] if item else None for kind, item in resources.items()},
            "resources": resources,
        }

    def _operation(self, batch, row, ref, projection):
        group, numbers, issues = self.inspector.operation_record_details(batch, row)
        issues.extend(projection.data_gaps)
        execution = operation_execution_fields(projection)
        return {
            "ref": ref,
            "operation_ref": ref,
            "business_code": row["op_code"],
            "sequence": row["seq"],
            "label": row["op_type_name"],
            "source": row["source"],
            **execution,
            **numbers,
            **self.operation_resources(
                machine=row["machine_id"],
                operator=row["operator_id"],
                supplier=row["supplier_id"],
                op_type=row["op_type_id"],
            ),
            "external_group": group,
            "issues": issues,
        }

    def entity(self, row):
        return self._entity(row, include_operations=True, ref=self.ref("batch", row["batch_id"]))

    def summary(self, row, *, readiness=None):
        return self._entity(row, include_operations=False, ref=self.ref("batch", row["batch_id"]), readiness=readiness)

    def updated_entity(self, row, before):
        """只改批次自身字段（优先级、交期、备注）的预览：工序投影只看零件号和工序行，直接沿用 before 的工序。"""
        return self._entity(row, include_operations=True, ref=before["ref"], operations=before["operations"])

    def copied_entity(self, source, created):
        """复制预览：新批次按提交后详情的同一套投影算出，原批次的关联和执行记录都不带过去。

        新批次的关联和齐套结果在这里单独算好显式传给 _entity，不写进本投影或共享的物料齐套索引。
        """
        source_facts = self.relations[source["batch_id"]]
        operations = [
            self.copied_operation(created, op)
            for op in sorted(source_facts["operations"], key=lambda op: (op["seq"], op["id"]))
        ]
        materials = source_facts["materials"]
        # 复制按原样带走本批需求与使用工序的绑定（BatchMaterialRepository.copy_requirements）；新批次不在当前正式计划里。
        relations = {
            "operations": (),
            "materials": materials,
            "report_count": 0,
            "outsourcing_reference_count": 0,
            "quantity_splits": (),
            "plan_membership": {"state": "not_in_plan", "version": source_facts["plan_membership"]["version"]},
        }
        # 复制出的需求行与提交后同口径：继承源行核对与待复核状态；到料量从 0 开始，不复制分日到料。
        copied = MaterialReadiness(
            requirements=[
                {
                    "id": index,
                    "batch_id": created["batch_id"],
                    "material_id": row["material_id"],
                    "required_micro": row["required_micro"],
                    "required_rem": row["required_rem"],
                    "required_den": row["required_den"],
                    "available_micro": 0,
                    "available_rem": 0,
                    "available_den": 1,
                    "ready_status": "no",
                    "reviewed_batch_quantity": row["reviewed_batch_quantity"],
                    "quantity_review_required": row["quantity_review_required"],
                }
                for index, row in enumerate(materials)
            ],
            arrivals=(),
        )
        return self._entity(
            created,
            include_operations=True,
            ref=None,
            operations=operations,
            relations=relations,
            readiness=copied.readiness_state(created, self.material_day),
        )

    def _entity(self, row, *, include_operations, ref, operations=None, relations=None, readiness=None):
        facts = self.relations[row["batch_id"]] if relations is None else relations
        part, fields, display_ready, issues = self.batch_header(row, readiness=readiness)
        if operations is not None:
            ops = operations
        elif include_operations:
            ops = [self.operation(row, op) for op in sorted(facts["operations"], key=lambda op: (op["seq"], op["id"]))]
        else:
            # 摘要只取件数和完工统计，不需要工序顺序。
            ops = [self.operation_summary(row, op) for op in facts["operations"]]
        done, all_complete, status = batch_progress(ops)
        pinned = bool(row["pinned"])
        has_open_pause = any(self._ledger(op)[1].open_pause is not None for op in facts["operations"])
        entity = {
            "ref": ref,
            "revision": None if ref is None else self.revisions[("batch", row["batch_id"])],
            "business_code": row["batch_id"],
            "plan_code": row["plan_code"],
            "label": part["part_name"],
            "status": status,
            "fields": fields,
            "display_ready_status": display_ready,
            "relationships": {
                "part_ref": self.ref("part", row["part_no"]),
                "part_no": row["part_no"],
                "part_name": part["part_name"],
                "operation_count": len(ops),
                "completed_count": done,
                "gap_count": sum(bool(op["issues"]) for op in ops),
                "outsourcing_reference_count": facts["outsourcing_reference_count"],
                "execution_reference_count": facts["report_count"],
                "material_requirement_count": len(facts["materials"]),
            },
            "plan_membership": facts["plan_membership"],
            "pinned": pinned,
            "pin_action": pin_action_eligibility(pinned, facts["plan_membership"]["state"], has_open_pause),
            "all_operations_complete": all_complete,
            "issues": issues,
        }
        if include_operations:
            entity["operations"] = ops
        return entity

    def split_lineage(self, batch):
        """详情的拆批关系：本批层级（主批 ``main``、分卡 ``sub``、子卡 ``child``）、父批与本批拆出的卡；卡的数量是拆出时的
        件数（拆批关系里记的 ``split_quantity``），不是卡现在的数量。``facts`` 是带“父批也是子批”点查的单批读取。"""
        relations = self.relations[batch["batch_id"]]
        parent = split_parent_id(batch["batch_id"], relations["quantity_splits"])
        return {
            "tier": split_tier(relations, self.facts["split_parent_is_child"]),
            "parent": None if parent is None else {"ref": self.ref("batch", parent), "business_code": parent},
            "children": [
                {
                    "ref": self.ref("batch", row["child_batch_id"]),
                    "business_code": row["child_batch_id"],
                    "quantity": row["split_quantity"],
                }
                for row in relations["quantity_splits"]
                if row["source_batch_id"] == batch["batch_id"]
            ],
        }

    def materials(self, batch):
        availability = self.material_availability
        materials = {row["material_id"]: row for row in self.facts["Materials"]}
        batch_relations = self.relations[batch["batch_id"]]
        stage_by_req = batch_relations["stage_by_req"]
        rows = []
        batch_ref = cast(str, self.ref("batch", batch["batch_id"]))
        for row in sorted(batch_relations["materials"], key=lambda row: row["id"]):
            material = materials[row["material_id"]]
            issues = []
            stage_op = stage_by_req.get(row["id"])
            op_ref = None if stage_op is None else self.facts["operation_refs"][stage_op["id"]]
            required = availability.amount(row, "required_")
            available = availability.amount(row, "available_")
            snap = availability.arrival_snapshot(row)
            arrivals_dto = []
            for aid, day, qty, _origin in snap.records:
                if aid in snap.invalid_ids:
                    issues.append(issue("到料日期原值不合法，请核对。"))
                arrivals_dto.append(
                    {
                        "arrival_key": material_row_key(batch_ref, aid),
                        "arrival_date": str(day),
                        "quantity": qty.to_display_float(),
                        "quantity_fraction": qty.fraction_text(),
                    }
                )
            rows.append(
                {
                    "row_key": material_row_key(batch_ref, row["id"]),
                    "material_ref": self.ref("material", row["material_id"]),
                    "business_code": row["material_id"],
                    "label": material["name"],
                    "unit": material["unit"],
                    "required_quantity": required.to_display_float(),
                    "required_quantity_fraction": required.fraction_text(),
                    "available_quantity": available.to_display_float(),
                    "available_quantity_fraction": available.fraction_text(),
                    "ready_status": row["ready_status"],
                    "review_required": row_review_required(row),
                    "issues": issues,
                    "operation_ref": op_ref,
                    "arrivals": arrivals_dto,
                }
            )
        return {
            "basis": "batch_material_requirements_not_stock",
            "requirements": rows,
            "count": len(rows),
            "display_status": availability.readiness_diagnostics(batch, self.material_day)["status"],
            "display_date": batch["ready_date"],
        }
