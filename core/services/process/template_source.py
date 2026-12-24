"""Source diagnostics shared by confirmations, reads and batch replacement, and the one choice an operation still
waits for (``SupplierAvailability.pending``)."""

from collections import defaultdict
from functools import cached_property
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from core.models.resource_capabilities import supports_source

SOURCE_MESSAGES = {
    "source_missing": "尚未明确自制或外协归属。",
    "type_missing": "缺少明确工种。",
    "type_source_mismatch": "的工种不支持当前归属，请先核对工艺。",
    "supplier_missing": "的供应商未填写。",
    "supplier_invalid": "的供应商不存在、已停用或暂不可用，或不能承接该工种。",
    "group_members_invalid": "所属外协组包含非外协工序或超出范围的工序，请先核对成员。",
    "group_supplier_mismatch": "所属合并外协组的成员与组头供应商不一致，请整段核对供应商。",
    "group_supplier_invalid": "所属合并外协组的供应商不存在、已停用或暂不可用，或不能承接该工种。",
    "internal_external_binding": "是自制工序，不能保留外协供应商或外协组。",
}


#: The choices an active operation can still wait for, in the order a part's counts list them.
PENDING_CODES = ("op_type_required", "source_choice_required", "supplier_choice_required", "no_supplier_available")


def supplier_available(status, inactive_reason):
    """A supplier can take work when it is active with no inactive reason."""
    return status == "active" and inactive_reason is None


def valid_supplier(fact):
    return fact["capable"] and supplier_available(fact["status"], fact["inactive_reason"])


def group_suppliers_consistent(group, supplier_ids):
    """Only a merged shipment requires all members to use the same supplier."""
    return group["merge_mode"] != "merged" or len(set(supplier_ids)) <= 1


def external_group_issues(group, members):
    """Diagnose the stored group once; its merge mode and ordered sequence range are held by the table's CHECKs."""
    issues = []
    if any(op["source"] != "external" or not group["start_seq"] <= op["seq"] <= group["end_seq"] for op in members):
        issues.append("group_members_invalid")
    if group["merge_mode"] == "merged" and any(op["supplier_id"] != group["supplier_id"] for op in members):
        issues.append("group_supplier_mismatch")
    return issues


def operation_source_issues(op, *, type_name, category) -> List[str]:
    """The source issues ``op``'s own row and its op type (``type_name`` and ``category``, ``None`` for an operation
    bound to none) decide, which read no supplier catalog: a missing source, a missing or mismatched op type, and an
    in-house operation keeping an outsourcing binding."""
    source, issues = op["source"], []
    if source is None:
        issues.append("source_missing")
    if type_name is None:
        issues.append("type_missing")
    elif source is not None and not supports_source(category, source):
        issues.append("type_source_mismatch")
    if source == "internal" and (op["supplier_id"] is not None or op["ext_group_id"] is not None):
        issues.append("internal_external_binding")
    return issues


class TemplateSourceFacts:
    """A captured catalog owns the supplier and external-group source rules of a template's active operations."""

    def __init__(self, active_operations, groups, suppliers, capabilities, profiles):
        """``active_operations`` are the template's active operations, which their caller selects once; ``groups`` are
        every external group of their parts."""
        self.groups = {row["group_id"]: row for row in groups}
        self.suppliers = {row["supplier_id"]: row for row in suppliers}
        self.profiles = {row["supplier_id"]: row for row in profiles}
        # Every capability row and every supplier an operation or group names has its supplier among ``suppliers``:
        # their foreign keys keep that row in the same snapshot.
        self.capabilities = {row["supplier_id"]: set() for row in suppliers}
        for row in capabilities:
            self.capabilities[row["supplier_id"]].add(row["op_type_id"])
        members = {}
        for op in active_operations:
            if op["ext_group_id"] is not None:
                members.setdefault(op["ext_group_id"], []).append(op)
        self.group_issues = {
            key: external_group_issues(group, members.get(key, [])) for key, group in self.groups.items()
        }
        self._supplier_facts = {}

    def group_of(self, op):
        """The external group ``op`` names among ``groups``, ``None`` when it names none. A stored operation's group is
        kept there by the composite foreign key on ``(part_no, ext_group_id)``, a planned one's by the plan that attaches
        it."""
        return None if op["ext_group_id"] is None else self.groups[op["ext_group_id"]]

    def supplier_fact(self, supplier_id, op_type_id):
        """The source facts of supplier ``supplier_id``, which an operation or group names, for op type
        ``op_type_id`` (``None`` for an operation bound to no op type): its status, its profile's inactive reason
        (``None`` without a profile) and whether it serves that op type."""
        key = (supplier_id, op_type_id)
        cached = self._supplier_facts.get(key)
        if cached is not None:
            return cached
        supplier = self.suppliers[supplier_id]
        profile = self.profiles.get(supplier_id)
        fact = {
            "status": supplier["status"],
            "inactive_reason": profile["inactive_reason"] if profile else None,
            "capable": op_type_id is not None and op_type_id in self.capabilities[supplier_id],
        }
        self._supplier_facts[key] = fact
        return fact

    def issues(self, op, *, type_name, category, group):
        """The source issues of ``op``, judged with ``group``, its ``group_of`` the caller already holds: those of its
        own row and op type (``operation_source_issues``), then an outsourced one's supplier and group issues."""
        issues = operation_source_issues(op, type_name=type_name, category=category)
        if op["source"] == "external":
            op_supplier_valid = None
            if op["supplier_id"] is None:
                issues.append("supplier_missing")
            else:
                op_supplier_valid = valid_supplier(self.supplier_fact(op["supplier_id"], op["op_type_id"]))
                if not op_supplier_valid:
                    issues.append("supplier_invalid")
            if group is not None:
                issues.extend(self.group_issues[group["group_id"]])
                if group["merge_mode"] == "merged":
                    group_supplier_valid = (
                        op_supplier_valid
                        if op_supplier_valid is not None and group["supplier_id"] == op["supplier_id"]
                        else valid_supplier(self.supplier_fact(group["supplier_id"], op["op_type_id"]))
                    )
                    if not group_supplier_valid:
                        issues.append("group_supplier_invalid")
        return issues


def _pending(code, message, candidate_count) -> Dict[str, Any]:
    return {"code": code, "message": message, "candidate_count": candidate_count}


class SupplierAvailability:
    """Which suppliers can take each op type in one snapshot, and so the one choice an operation still waits for.

    An op type's candidates are the suppliers available to take work (``supplier_available``) whose capability rows bind
    it. ``read`` returns the snapshot's Suppliers, WorkbenchSupplierProfiles and WorkbenchSupplierOpTypes rows by table;
    it is called the first time the candidates are needed, so judging operations that wait for no supplier reads no
    supplier catalog."""

    def __init__(self, read: Callable[[], Mapping[str, Sequence[Mapping[str, Any]]]]):
        self._read = read

    @cached_property
    def candidates(self) -> Dict[str, List[str]]:
        """Each op type some available supplier serves, mapped to those suppliers' ids in capability-row order; an op
        type none serves has no key. A supplier without a profile has no inactive reason."""
        catalogs = self._read()
        reasons = {row["supplier_id"]: row["inactive_reason"] for row in catalogs["WorkbenchSupplierProfiles"]}
        available = {
            row["supplier_id"]
            for row in catalogs["Suppliers"]
            if supplier_available(row["status"], reasons.get(row["supplier_id"]))
        }
        candidates: Dict[str, List[str]] = defaultdict(list)
        for row in catalogs["WorkbenchSupplierOpTypes"]:
            if row["supplier_id"] in available:
                candidates[row["op_type_id"]].append(row["supplier_id"])
        return dict(candidates)

    def candidates_of(self, op_type_id) -> List[str]:
        """The available suppliers of op type ``op_type_id``; none for an op type no available supplier serves."""
        return self.candidates.get(op_type_id, [])

    def pending(self, op) -> Optional[Dict[str, Any]]:
        """The one choice active operation ``op`` still waits for, judged on its final facts — its op type, source and
        supplier — or ``None`` when it waits for none: first an op type, then a two-way op type's source, then an
        outsourced operation's supplier, with how many candidates it can choose from. An operation that has a supplier
        waits for none here even when that supplier can no longer take it: that is a source issue
        (``TemplateSourceFacts.issues``)."""
        if op["op_type_id"] is None:
            return _pending("op_type_required", "还没选定工种：请到归属页选定工种；工种还没登记的，先新增工种。", None)
        if op["source"] is None:
            return _pending(
                "source_choice_required", "待选自制或外协：这个工种自制、外协都可以，请到归属页选择。", None
            )
        if op["source"] != "external" or op["supplier_id"] is not None:
            return None
        count = len(self.candidates_of(op["op_type_id"]))
        if count == 0:
            return _pending(
                "no_supplier_available", "暂无可用供应商承接：请先登记能承接这个工种的供应商，或改用其他工种。", 0
            )
        return _pending("supplier_choice_required", f"待选供应商：有 {count} 家可选，请到归属页选择。", count)
