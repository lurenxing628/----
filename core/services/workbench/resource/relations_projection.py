"""Small read-only relation DTOs, with provenance distinct from eligibility."""

from core.models.duration import us_to_days
from core.models.resource_capabilities import has_work_type_qualification
from core.models.workbench_resource_status import public_resource_status

RELATION_KINDS = {"machines": "machine", "operators": "operator", "suppliers": "supplier"}
RELATION_BASIS = {
    "machines": {"code": "machine_op_type_binding", "message": "与此工种关联的全部设备，含停机和停用的设备。"},
    "operators": {
        "code": "recorded_skills_and_machine_authorizations",
        "message": "与此工种关联的技能人员及设备授权人员，包含停用和资格待核对的人员。",
    },
    "suppliers": {
        "code": "supplier_op_type_bindings",
        "message": "关联供应商按供应商计数（同一供应商只计一次），包含停用的供应商。",
    },
}
_PERSON_SOURCES = {
    "skill": "工种技能记录",
    "machine_authorization": "匹配设备的操作授权",
    "mixed": "工种技能记录及匹配设备授权",
}


def _base_entity(kind, row):
    profile = {"inactive_reason": row["inactive_reason"]} if kind in ("operator", "supplier") else None
    status = public_resource_status(kind, row["status"], profile)
    entity = {
        "kind": kind,
        "ref": row["ref"],
        "business_code": row["business_code"],
        "label": row["name"],
        "status": status,
        "fields": {"remark": row["remark"]},
        "issues": [],
        "write_context": None,
    }
    if kind == "machine":
        entity["fields"]["category"] = row["category"]
    if kind == "operator":
        entity["fields"]["max_concurrent_machines"] = row["max_concurrent_machines"]
    if kind == "supplier":
        entity["fields"]["default_days"] = us_to_days(row["default_ext_us"])
    return entity


def relation_entity(row, relation, parent_code, qualifications, authorizations):
    entity = _base_entity(RELATION_KINDS[relation], row)
    if relation == "operators":
        _person_fields(entity, row, parent_code, qualifications[row["business_code"]], authorizations)
    elif relation == "machines":
        entity["fields"].update({"relation_source": "op_type_binding", "relation_source_label": "设备实际工种绑定"})
    if entity["status"] != "active":
        entity["issues"].append(
            {"code": "resource_not_enabled", "message": "这个资源没有启用，关联关系照样保留，但不算当前可用。"}
        )
    return entity


def _person_fields(entity, row, parent_code, skills, authorizations):
    matching = [item for item in authorizations if item["supports_op_type"]]
    registered = row["skill_type"] is not None
    source = "mixed" if registered and matching else "skill" if registered else "machine_authorization"
    qualified = has_work_type_qualification(skills, parent_code)
    qualification = (
        "legacy_fallback"
        if skills is None
        else "explicit_match"
        if qualified
        else "explicit_empty"
        if not skills
        else "explicit_mismatch"
    )
    enabled = sum(item["machine_status"] == "active" for item in matching)
    fields = entity["fields"]
    fields.update(
        {
            "relation_source": source,
            "relation_source_label": _PERSON_SOURCES[source],
            "skill_registered": registered,
            "skills_declared": skills is not None,
            "explicit_declaration": row["skills_declared"] == 1,
            "skill_level": row["skill_level"],
            "skill_is_primary": row["skill_is_primary"],
            "machine_authorization_count": len(authorizations),
            "matching_machine_authorization_count": len(matching),
            "enabled_matching_machine_authorization_count": enabled,
            "qualification_basis": qualification,
            "qualification_matches": qualified,
        }
    )
    issues = entity["issues"]
    issues.append({"code": "qualification_scope", "message": "匹配授权数包含停机和停用的设备。"})
    if qualification in ("explicit_empty", "explicit_mismatch"):
        issues.append({"code": "operator_skill_not_qualified", "message": "请为该人员登记此工种的技能。"})
    if skills is None:
        issues.append(
            {
                "code": "legacy_authorization_fallback",
                "message": "还没单独登记技能，资格暂时按设备授权算；系统没有替你补技能记录。",
            }
        )
    if not matching:
        issues.append(
            {"code": "matching_machine_authorization_missing", "message": "请为该人员设置此工种设备的操作授权。"}
        )
    elif not enabled:
        issues.append(
            {"code": "enabled_matching_machine_missing", "message": "有授权的匹配设备都没有启用，不算当前可用。"}
        )
