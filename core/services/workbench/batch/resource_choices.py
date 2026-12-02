"""Batch resource facts shared by display, choices and operation changes."""

from collections import defaultdict
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping

from core.models.resource_capabilities import (
    active_capability_pairs,
    has_work_type_qualification,
    machine_type_index,
)
from core.services.personnel.operator_qualification import (
    OperatorQualificationService,
    has_machine_authorization,
    require_machine_authorization,
    require_work_type_qualification,
)


def operator_machine_links(facts):
    return {(row["operator_id"], row["machine_id"]) for row in facts["OperatorMachine"]}


@dataclass(frozen=True)
class OperationChoiceFacts:
    """One operation already admitted as belonging to its active batch, and the catalogs its choices are judged
    against. ``operation`` holds the operation's ``source`` and ``op_type_id``; choices bind no read snapshot, so
    neither source revisions nor a material day travel with them."""

    operation: Mapping[str, Any]
    catalogs: Mapping[str, List[Dict[str, Any]]]


class OperationChoiceResources:
    """机器、人员、供应商及其能力与操作资格目录（不依赖 OpTypes 表，供单工序候选资源直接复用）。"""

    def __init__(self, facts):
        self.catalogs = {
            kind: {row[key]: row for row in facts[table]}
            for kind, table, key in (
                ("machine", "Machines", "machine_id"),
                ("operator", "Operators", "operator_id"),
                ("supplier", "Suppliers", "supplier_id"),
            )
        }
        self.machine_types = machine_type_index(facts["Machines"], facts["MachineOpTypes"])
        self.links = operator_machine_links(facts)
        self.supplier_pairs = active_capability_pairs(facts["Suppliers"], facts["WorkbenchSupplierOpTypes"])
        self.profiles = {row["operator_id"]: row["skills_declared"] for row in facts["WorkbenchOperatorProfiles"]}
        self.skills = defaultdict(list)
        for row in facts["OperatorSkill"]:
            self.skills[row["operator_id"]].append(row)
        self.qualifications = {}

    def qualification(self, code):
        if code not in self.qualifications:
            profiles = [{"operator_id": code, "skills_declared": self.profiles.get(code)}]
            self.qualifications[code] = OperatorQualificationService.project_facts(profiles, self.skills[code])[code]
        return self.qualifications[code]

    def operator_qualification_issues(self, operator_id, op_type_id):
        if operator_id not in self.catalogs["operator"]:
            return []
        if not has_work_type_qualification(self.qualification(operator_id), op_type_id):
            return [{"code": "data_gap", "message": "所选人员未登记本工种资格。"}]
        return []

    def operator_issues(self, operator_id, op_type_id, machine_id):
        issues = []
        if operator_id is not None and not has_machine_authorization(self.links, operator_id, machine_id):
            issues.append({"code": "data_gap", "message": "所选人员未获设备操作授权。"})
        return issues + self.operator_qualification_issues(operator_id, op_type_id)

    def require_operator(self, operator_id, op_type_id, machine_id):
        if operator_id is None:
            return
        require_machine_authorization(self.links, operator_id, machine_id)
        self.qualification(operator_id)
        require_work_type_qualification(self.qualifications, operator_id, op_type_id)

    def supplier_capable(self, supplier_id, op_type_id):
        return (supplier_id, op_type_id) in self.supplier_pairs

    def choice_reason(self, kind, row, op):
        code = row["business_code"]
        if row["status"] != "active":
            return "当前不可用"
        if (kind == "supplier") != (op["source"] == "external"):
            return "不适用于此工序归属"
        if kind == "operator":
            issues = self.operator_qualification_issues(code, op["op_type_id"])
            return issues[0]["message"] if issues else ""
        if kind == "machine":
            return "" if op["op_type_id"] in self.machine_types[code] else "未具备该工序工种能力"
        return "" if self.supplier_capable(code, op["op_type_id"]) else "未具备该工序工种能力"


class BatchResourceFacts(OperationChoiceResources):
    def __init__(self, facts):
        super().__init__(facts)
        self.catalogs["op_type"] = {row["op_type_id"]: row for row in facts["OpTypes"]}


def operation_choices(operation, choices, resources):
    """Mark every machine, operator and supplier choice eligible or not for the admitted ``operation``."""
    for kind, name in (("machine", "machines"), ("operator", "operators"), ("supplier", "suppliers")):
        for row in choices[name]:
            reason = resources.choice_reason(kind, row, operation)
            row["eligible"] = not reason
            row["unavailable_reason"] = reason
    return choices
