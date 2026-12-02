"""A work type can support two sources; each operation still chooses one."""

from typing import AbstractSet, Optional


def supports_source(category, source):
    return source in ("internal", "external") and category in (source, "both")


def skills_are_declared(profile_flag: Optional[int], has_skill_rows: bool) -> bool:
    """一个人的技能算不算已登记：登记过任何技能行，或档案明确声明过（哪怕声明的是空集）。``profile_flag`` 是
    档案的 ``skills_declared``，没有档案行时为 ``None``。未登记的人资格按设备授权算。"""
    return has_skill_rows or profile_flag == 1


def has_work_type_qualification(
    skills: Optional[AbstractSet[str]],
    op_type_id: Optional[str],
) -> bool:
    """``skills`` is an operator's projected skill set (``None`` when undeclared)."""
    return skills is None or op_type_id in skills


def authorization_applies(skills: Optional[AbstractSet[str]], work_types: AbstractSet[str]) -> bool:
    """这条既有授权是否算数：未声明技能（None）的人一律算；已声明的人要能做这台设备的某个工种。"""
    return skills is None or bool(work_types & skills)


def machine_type_index(machines, capabilities):
    """设备能做的工种只存在 MachineOpTypes：每台登记的设备都有键，能力集合可以为空。"""
    result = {row["machine_id"]: set() for row in machines}
    for row in capabilities:
        result[row["machine_id"]].add(row["op_type_id"])
    return result


def active_capability_pairs(suppliers, bindings):
    """The (supplier, work type) pairs of the bindings (WorkbenchSupplierOpTypes) whose supplier row among
    ``suppliers`` is active: a supplier's capability for source confirmations, default segments, supplier suggestions
    and batch operation checks. Both tables are read in one snapshot, where the bindings' foreign key keeps the supplier
    row each pair names."""
    active = {row["supplier_id"] for row in suppliers if row["status"] == "active"}
    return {(row["supplier_id"], row["op_type_id"]) for row in bindings if row["supplier_id"] in active}
