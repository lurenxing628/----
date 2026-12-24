"""Public entity fields are explicitly selected from private raw state."""

from typing import Any, Dict, List, Mapping, Tuple

from core.models.calendar_periods import shift_pattern_fields
from core.models.duration import us_to_days
from core.models.resource_capabilities import skills_are_declared
from core.models.workbench_resource_status import public_resource_status


def resource_state_referenced(kind: str, state: Mapping[str, Any]) -> bool:
    if kind in ("machine_group", "shift_profile"):
        return state["member_count"] > 0
    if kind == "supplier":
        return any(state["supplier"]["counts"].values())
    return any(state["dependencies"].values())


_REFERENCED_DELETE_MESSAGES = {
    "op_type": "这个工种还被工序、设备、人员或供应商用到，不能删除。请先解除相关关联后再删除。",
    "machine": "这台设备还被工序、权限、班表或历史报工用到，不能删除；如不再使用请改为「停用」。",
    "operator": "这位人员还被权限、班表或历史报工用到，不能删除；如不再使用请改为「停用」。",
    "supplier": "这家供应商还被工序或外协组用到，不能删除；如不再使用请改为「停用」。",
    "machine_group": "还有设备在用这个设备组，不能删除。请先把这些设备移出后再删除。",
    "shift_profile": "还有人员在用这个班次，不能删除。请先解除人员班次关联后再删除。",
}


def referenced_delete_message(kind: str) -> str:
    return _REFERENCED_DELETE_MESSAGES[kind]


def resource_action_policy(
    kind: str, state: Mapping[str, Any]
) -> Tuple[List[str], Dict[str, bool], List[Dict[str, str]]]:
    referenced = resource_state_referenced(kind, state)
    update_action = kind + ".update"
    delete_action = kind + ".delete"
    actions = [update_action] + ([] if referenced else [delete_action])
    capabilities = {update_action: True, delete_action: not referenced}
    blocked_reasons = (
        [
            {
                "action": delete_action,
                "code": "constraint_conflict",
                "message": referenced_delete_message(kind),
            }
        ]
        if referenced
        else []
    )
    return actions, capabilities, blocked_reasons


def permission_rows(state):
    machines = {item["identity"]["entity_key"]: item for item in state["authorized_machines"]}
    return [
        {
            "machine_ref": machines[row["machine_id"]]["identity"]["ref"],
            "business_code": row["machine_id"],
            "label": machines[row["machine_id"]]["record"]["name"],
            "skill_level": row["skill_level"],
            "is_primary": row["is_primary"],
        }
        for row in state["machine_authorizations"]
    ]


def _related(value):
    identity, record = value["identity"], value["record"]
    kind = identity["kind"]
    return {
        "ref": identity["ref"],
        "business_code": identity["entity_key"],
        "label": record["name"],
        "status": None if kind == "op_type" else public_resource_status(kind, record["status"], None),
        "fields": {"category": record["category"]} if kind == "op_type" else {},
    }


def project_resource(kind, identity, state, *, availability=None):
    raw = state["supplier"] if kind == "supplier" else state["record"]
    profile = raw["profile"] if kind == "supplier" else state.get("profile")
    entity = {
        "ref": identity.ref,
        "business_code": identity.entity_key,
        "label": raw["name"],
        "status": public_resource_status(kind, raw.get("status"), profile),
        "fields": {"remark": raw.get("remark")},
        "relationships": {},
    }
    if kind not in ("machine_group", "shift_profile"):
        entity["issues"] = []
    if kind == "supplier":
        return _supplier(entity, raw)
    {
        "op_type": _op_type,
        "machine": _machine,
        "operator": _operator,
        "machine_group": _machine_group,
        "shift_profile": _shift_profile,
    }[kind](entity, raw, state)
    if availability is not None:
        entity["availability"] = availability
    return entity


def _op_type(entity, raw, state):
    entity["fields"]["category"] = raw["category"]
    entity["fields"]["default_merge_mode"] = state["profile"]["default_merge_mode"] if state["profile"] else None
    entity["relationships"]["counts"] = state["dependencies"]


def _machine(entity, raw, state):
    entity["fields"]["category"] = raw["category"]
    relations = entity["relationships"]
    relations["counts"] = state["dependencies"]
    relations["group"] = None if state["group"] is None else _related(state["group"])
    relations["group_ref"] = None if state["group"] is None else relations["group"]["ref"]
    relations["op_types"] = [_related(item) for item in state["op_types"]]
    relations["op_type_refs"] = [item["ref"] for item in relations["op_types"]]


def _operator(entity, raw, state):
    entity["fields"]["max_concurrent_machines"] = raw["max_concurrent_machines"]
    relations = entity["relationships"]
    relations["counts"] = state["dependencies"]
    relations["skills"] = [_related(item) for item in state["skill_types"]]
    relations["skill_refs"] = [item["ref"] for item in relations["skills"]]
    relations["skills_declared"] = skills_are_declared(
        state["profile"]["skills_declared"] if state["profile"] else None, bool(state["skills"])
    )
    relations["shift_profile"] = None if state["shift"] is None else _related(state["shift"])
    relations["shift_profile_ref"] = None if state["shift"] is None else relations["shift_profile"]["ref"]
    relations["machine_authorization_count"] = len(state["machine_authorizations"])
    relations["machine_permissions"] = permission_rows(state)
    if relations["skills_declared"] and not relations["skill_refs"]:
        entity["issues"].append(
            {"code": "skills_empty", "message": "这个人的技能登记是空的，现在没有任何自制工种资格。"}
        )
    if not state["machine_authorizations"]:
        entity["issues"].append({"code": "machine_authorization_missing", "message": "请在人员详情中设置可操作设备。"})


def _machine_group(entity, raw, state):
    entity["relationships"]["machine_count"] = state["member_count"]


def _shift_profile(entity, raw, state):
    entity["fields"].update({key: raw[key] for key in ("anchor_date", "cycle_days")})
    entity["fields"]["pattern"] = [shift_pattern_fields(row) for row in state["pattern"]]
    entity["relationships"]["operator_count"] = state["member_count"]


def _supplier(entity, raw):
    entity["fields"]["default_days"] = us_to_days(raw["default_ext_us"])
    refs = [_related(item) for item in raw["op_types"]]
    entity["relationships"] = {"op_types": refs, "op_type_refs": [row["ref"] for row in refs], "counts": raw["counts"]}
    return entity
