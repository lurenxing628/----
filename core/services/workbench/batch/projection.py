"""Public batch facts, never guessed scheduling or execution state."""

from functools import cached_property
from typing import Any, Dict, List, Mapping, Tuple

from core.models.workbench_batch import FIELDS
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_template_lineage import operation_code
from core.services.material.stage_availability import MaterialReadiness, row_review_required
from core.services.scheduler.contracts.external_context import group_from_context, merged_supplier_problem
from core.services.workbench.facts.preflight_checks import ExternalContextVerdicts
from core.shared.stored_dates import stored_date

from .execution import batch_progress, copied_execution, operation_execution_fields, operation_progress
from .facts import (
    FOREIGN_MATERIAL_STAGE_DELETE_BLOCKED,
    FOREIGN_MATERIAL_STAGE_SYNC_BLOCKED,
    MATERIAL_STAGE_SYNC_BLOCKED,
    delete_blocker,
    index_relations,
    unreferenced_blocker,
)
from .resource_choices import BatchResourceFacts


def issue(message, code="data_gap"):
    return {"code": code, "message": message}


def _normalize_date(value):
    if value is None:
        return None, True
    normalized = stored_date(value)
    if normalized is not None:
        return normalized, True
    return str(value), False


def stored_or_raw_date(value):
    """已存日期合法时返回标准日期文本，空值返回 None，非法原值保真转文本。"""
    return _normalize_date(value)[0]


def date_text(value, issues, label):
    text, valid = _normalize_date(value)
    if not valid:
        issues.append(issue(label + "原值不合法，请核对。"))
    return text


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
    """批次六项字段的展示/导出值：日期合法时标准化，非法原值保真转文本。"""
    fields = {key: row[key] for key in FIELDS}
    for key in ("due_date", "ready_date"):
        fields[key] = stored_or_raw_date(row[key])
    return fields


def batch_choices(facts, links):
    machine_refs = {row["machine_id"]: row["ref"] for row in facts["Machines"]}
    operator_refs = {row["operator_id"]: row["ref"] for row in facts["Operators"]}
    return {
        "parts": [
            {"ref": row["ref"], "business_code": row["part_no"], "label": row["part_name"]}
            for row in facts["Parts"]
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
            {"machine_ref": machine_refs[mid], "operator_ref": operator_refs[oid]}
            for oid, mid in sorted(links)
        ],
    }


_POLICY_UNREFERENCED_MESSAGES = {
    "outsourcing": "已有外协发出或回厂登记，不能删除、重建或编辑工序，以免原登记无法继续核对回厂。",
    "protected": "已有排产或报工记录，暂不能删除、替换或编辑工序。",
}
_POLICY_DELETE_MESSAGES = {
    "quantity_splits": "这个批次有数量拆分记录，需保留原批与子批以核对数量，不能删除。",
    "materials": "批次还挂着物料需求，不能删除。请先清除这个批次的物料需求，再删除批次。",
    "foreign_material_stages": FOREIGN_MATERIAL_STAGE_DELETE_BLOCKED,
}


_ROW_ACTIONS = ("batch.update", "batch.materials_update", "batch.delete", "batch.operation_update")
#: 从工艺更新工序要看工艺模板是否齐全，只有带 ``template`` 的详情判得出；列表摘要不发布这项能力，也不发布它的阻断原因。
_TEMPLATE_ACTION = "batch.sync_confirm"
#: 模板缺项时这项动作的阻断原因：详情在它下方逐条列出 ``template.diagnostics``，这里只提示去补齐。
_TEMPLATE_INCOMPLETE = "工艺资料还有缺项，请先补齐下列内容。"


def batch_action_policy(entity: Mapping[str, Any]) -> Tuple[List[str], Dict[str, bool], List[Dict[str, str]]]:
    """``entity`` 是 ``_entity`` 产出的批次摘要或详情；只有详情带 ``template``。阻断先后：外协登记、受保护，
    再到删除的拆分、物料与外批反向使用工序绑定、更新工序的外批反向引用、本批物料使用工序绑定与模板缺项。"""
    detail = "template" in entity
    published = (_ROW_ACTIONS + (_TEMPLATE_ACTION,)) if detail else _ROW_ACTIONS
    actions = ["batch.update", "batch.materials_update"]
    blocked: List[Dict[str, str]] = []
    relationships = entity["relationships"]
    ref_blocker = unreferenced_blocker(
        has_outsourcing=bool(relationships["outsourcing_reference_count"]), is_protected=entity["protected"]
    )
    if ref_blocker is None:
        actions.append("batch.operation_update")
        del_blocker = delete_blocker(
            has_quantity_splits=bool(relationships["quantity_split_reference_count"]),
            has_materials=bool(relationships["material_requirement_count"]),
            has_foreign_material_stages=relationships["foreign_material_stage_bound"],
        )
        if del_blocker is None:
            actions.append("batch.delete")
        else:
            blocked.append({"action": "batch.delete", "message": _POLICY_DELETE_MESSAGES[del_blocker]})
        if detail:
            template = entity["template"]
            if relationships["foreign_material_stage_bound"]:
                blocked.append({"action": _TEMPLATE_ACTION, "message": FOREIGN_MATERIAL_STAGE_SYNC_BLOCKED})
            elif relationships["material_stage_bound"]:
                blocked.append({"action": _TEMPLATE_ACTION, "message": MATERIAL_STAGE_SYNC_BLOCKED})
            elif not template["complete"]:
                blocked.append({"action": _TEMPLATE_ACTION, "message": _TEMPLATE_INCOMPLETE})
            else:
                actions.append(_TEMPLATE_ACTION)
    else:
        # 外协登记或受保护时，基础信息与物料之外的每项已发布动作都按同一条原因关闭。
        reason = _POLICY_UNREFERENCED_MESSAGES[ref_blocker]
        blocked.extend({"action": action, "message": reason} for action in published if action not in actions)
    capabilities = {action: action in actions for action in published}
    return actions, capabilities, blocked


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
        self.external_members = self.context_verdicts.merged_members(
            facts["BatchOperations"], batch_part_nos
        )

    def internal_issues(self, row, issues):
        for key, label in (("setup_hours", "换型工时"), ("unit_hours", "单件工时")):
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
            context, problem = self.context_verdicts.verdict(
                row["id"], part_no=batch["part_no"], sequence=row["seq"]
            )
            if context is not None:
                merged = context["merge_mode"] == "merged"
                problem = merged_supplier_problem(
                    context,
                    row["supplier_id"],
                    self.external_members.get((row["batch_id"], context["group_ref"], row["piece_id"])),
                )
            if not merged and row["ext_days"] is None:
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
        """一道工序在执行台账之外的缺项（资源、工时、外协周期与合并组），连同详情展示用的合并组与工时。"""
        context, merged, problem, issues = self._inspect_operation(batch, row)
        group = None if context is None else group_from_context(context)
        # 合并组按整段周期排产（成员旧逐序周期不生效），上下文不完整时同样不展示逐序周期。
        ext_days = None if (merged or problem) else row["ext_days"]
        numbers = {"setup_hours": row["setup_hours"], "unit_hours": row["unit_hours"], "ext_days": ext_days}
        return group, numbers, issues


def _batch_fields(row, issues):
    fields = {key: row[key] for key in FIELDS}
    for key in ("due_date", "ready_date"):
        fields[key] = date_text(row[key], issues, "交期" if key == "due_date" else "齐套日期")
    return fields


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
        """批次清单导出的一行：``file_values`` 读的批次号、图号与六项字段，加三态进度与有效齐套。
        与列表摘要共用同一 ``stored_or_raw_date`` 日期格式与有效齐套状态；导出不写零件名、工序缺项与关联计数，这里就不读不判。"""
        fields = stored_batch_fields(row)
        display_ready = self.material_availability.batch_status(row, self.material_day)
        return {
            "business_code": row["batch_id"],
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
        self.relations = index_relations(facts) if relations is None else relations
        self._record_issues = record_issues
        if inspector is not None:
            self.inspector = inspector

    def batch_header(self, row, *, readiness=None):
        part = self.parts[row["part_no"]]
        issues = []
        fields = _batch_fields(row, issues)
        display_ready, material_issues = (
            self.material_availability.readiness_state(row, self.material_day)
            if readiness is None
            else readiness
        )
        issues.extend(material_issues)
        return part, fields, display_ready, issues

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
        record_issues = (
            self.inspector.operation_record_issues(batch, row)
            if cached is None
            else cached
        )
        return {**operation_progress(projection), "issues": [*record_issues, *projection.data_gaps]}

    def operation(self, batch, row, protected):
        ref, projection = self._ledger(row)
        return self._operation(batch, row, not protected, ref, projection)

    def copied_operation(self, created, row):
        """复制出的工序：保留原工序的 id/batch_id 去核对随之复制的外协周期和合并组；执行情况是新批次里一道还没报工的新工序。"""
        copied = {**row, "op_code": operation_code(created["batch_id"], row["seq"], row["piece_id"])}
        ref = self.facts["operation_refs"][row["id"]]
        plan_identity = self.facts["execution"]["projections"][ref].plan_identity
        execution = copied_execution(copied, created["quantity"], plan_identity)
        return self._operation(created, copied, True, None, execution)

    def operation_resources(self, *, machine, operator, supplier, op_type):
        """一道工序的四类资源与比较用的 *_ref。批次工序和模板替换后的行都由这里生成，两边同形。"""
        resources = {kind: self.resource(kind, key) for kind, key in
                     (("machine", machine), ("operator", operator), ("supplier", supplier), ("op_type", op_type))}
        return {**{kind + "_ref": item["ref"] if item else None for kind, item in resources.items()}, "resources": resources}

    def _operation(self, batch, row, editable, ref, projection):
        group, numbers, issues = self.inspector.operation_record_details(batch, row)
        issues.extend(projection.data_gaps)
        execution = operation_execution_fields(projection)
        return {"ref": ref, "operation_ref": ref, "business_code": row["op_code"], "sequence": row["seq"],
                "piece_id": row["piece_id"], "label": row["op_type_name"], "source": row["source"], **execution,
                "setup_hours": numbers["setup_hours"], "unit_hours": numbers["unit_hours"], "external_days": numbers["ext_days"],
                **self.operation_resources(machine=row["machine_id"], operator=row["operator_id"],
                                           supplier=row["supplier_id"], op_type=row["op_type_id"]),
                "external_group": group, "issues": issues, "editable": editable}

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
        # 复制按原样带走本批合法整批需求与使用工序的绑定（BatchMaterialRepository.copy_requirements），不继承外批反向引用。
        relations = {"operations": (), "materials": materials, "report_count": 0, "outsourcing_reference_count": 0,
                     "quantity_splits": (), "plan_reference_count": 0, "protected": False,
                     "has_own_stage_refs": source_facts["has_valid_material_stages"],
                     "has_foreign_material_stages": False,
                     "invalid_stage_reqs": {}}
        # 复制出的需求行与提交后同口径：沿用需求量，到料量从 0 开始，未核对 (NULL, 0)。
        copied = MaterialReadiness(requirements=[
            {"id": index, "batch_id": created["batch_id"], "material_id": row["material_id"],
             "required_qty": row["required_qty"], "available_qty": 0, "ready_status": "no",
             "reviewed_batch_quantity": None, "quantity_review_required": 0}
            for index, row in enumerate(materials)], arrivals=())
        return self._entity(created, include_operations=True, ref=None, operations=operations, relations=relations,
                            readiness=copied.readiness_state(created, self.material_day))

    def _entity(self, row, *, include_operations, ref, operations=None, relations=None, readiness=None):
        facts = self.relations[row["batch_id"]] if relations is None else relations
        part, fields, display_ready, issues = self.batch_header(row, readiness=readiness)
        for problem in facts["invalid_stage_reqs"].values():
            issues.append(problem.issue(field="operation_id"))
        if operations is not None:
            ops = operations
        elif include_operations:
            ops = [
                self.operation(row, op, facts["protected"])
                for op in sorted(facts["operations"], key=lambda op: (op["seq"], op["id"]))
            ]
        else:
            # 摘要只取件数和完工统计，不需要工序顺序。
            ops = [self.operation_summary(row, op) for op in facts["operations"]]
        done, all_complete, status = batch_progress(ops)
        entity = {"ref": ref, "business_code": row["batch_id"], "label": part["part_name"], "status": status,
                "fields": fields, "display_ready_status": display_ready, "relationships": {"part_ref": self.ref("part", row["part_no"]),
                    "part_no": row["part_no"], "part_name": part["part_name"], "operation_count": len(ops), "completed_count": done,
                    "gap_count": sum(bool(op["issues"]) for op in ops), "plan_reference_count": facts["plan_reference_count"],
                    "outsourcing_reference_count": facts["outsourcing_reference_count"],
                    "quantity_split_reference_count": len(facts["quantity_splits"]),
                    "execution_reference_count": facts["report_count"],
                    "material_requirement_count": len(facts["materials"]),
                    "material_stage_bound": facts["has_own_stage_refs"],
                    "foreign_material_stage_bound": facts["has_foreign_material_stages"]},
                "all_operations_complete": all_complete, "issues": issues,
                "write_context": None, "protected": facts["protected"]}
        if include_operations:
            entity["operations"] = ops
        return entity

    def materials(self, batch):
        from core.models.workbench_batch_material import material_row_key
        availability = self.material_availability
        materials = {row["material_id"]: row for row in self.facts["Materials"]}
        batch_relations = self.relations[batch["batch_id"]]
        stage_by_req = batch_relations["stage_by_req"]
        invalid_stage_reqs = batch_relations["invalid_stage_reqs"]
        rows = []
        batch_ref = self.ref("batch", batch["batch_id"])
        for row in sorted(batch_relations["materials"], key=lambda row: row["id"]):
            material = materials[row["material_id"]]
            issues = []
            op_ref = None
            stage_operation_label = None
            invalid_problem = invalid_stage_reqs.get(row["id"])
            if invalid_problem is not None:
                stage_operation_label = invalid_problem.label
                issues.append(invalid_problem.issue())
            else:
                stage_op = stage_by_req.get(row["id"])
                if stage_op is not None:
                    op_ref = self.facts["operation_refs"][stage_op["id"]]
            rows.append({"row_key": material_row_key(batch_ref, row["id"]),
                         "material_ref": self.ref("material", row["material_id"]), "business_code": row["material_id"],
                         "label": material["name"], "unit": material["unit"],
                         "required_quantity": row["required_qty"],
                         "available_quantity": row["available_qty"],
                         "ready_status": row["ready_status"], "review_required": row_review_required(row), "issues": issues,
                         "operation_ref": op_ref, "stage_operation_label": stage_operation_label,
                         "arrivals": [{"arrival_date": date_text(item["arrival_date"], issues, "到料日期"),
                                       "quantity": item["quantity"]}
                                      for item in availability.arrivals[row["id"]]]})
        return {"basis": "batch_material_requirements_not_stock", "requirements": rows, "count": len(rows),
                "display_status": availability.readiness_diagnostics(batch, self.material_day)["status"],
                "display_date": stored_or_raw_date(batch["ready_date"])}
