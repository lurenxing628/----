"""Source diagnostics shared by confirmations, reads and batch replacement."""

from core.models.resource_capabilities import supports_source

SOURCE_MESSAGES = {
    "source_missing": "尚未明确自制或外协归属。",
    "type_missing": "缺少明确工种。",
    "type_source_mismatch": "的工种不支持本序归属，请先核对工艺。",
    "supplier_missing": "的供应商未填写。",
    "supplier_invalid": "的供应商不存在、已停用或有停用原因，或未登记本序能力。",
    "group_members_invalid": "的外协组包含非外协工序或超出范围的工序，请先核对成员。",
    "group_supplier_mismatch": "的合并外协组成员与组头供应商不一致，请整段核对供应商。",
    "group_supplier_invalid": "的合并外协组供应商不存在、已停用或未登记本序能力。",
    "internal_external_binding": "是自制工序，不能保留外协供应商或外协组关系。",
}


def valid_supplier(fact):
    return fact["status"] == "active" and fact["capable"] and fact["inactive_reason"] is None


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
        self.group_issues = {key: external_group_issues(group, members.get(key, []))
                             for key, group in self.groups.items()}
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
        fact = {"status": supplier["status"],
                "inactive_reason": profile["inactive_reason"] if profile else None,
                "capable": op_type_id is not None and op_type_id in self.capabilities[supplier_id]}
        self._supplier_facts[key] = fact
        return fact

    def issues(self, op, *, type_name, category, group):
        """The source issues of ``op``, judged with ``group``, its ``group_of`` the caller already holds."""
        source, issues = op["source"], []
        if source is None:
            issues.append("source_missing")
        if type_name is None:
            issues.append("type_missing")
        elif source is not None and not supports_source(category, source):
            issues.append("type_source_mismatch")
        if source == "internal" and (op["supplier_id"] is not None or op["ext_group_id"] is not None):
            issues.append("internal_external_binding")
        elif source == "external":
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
