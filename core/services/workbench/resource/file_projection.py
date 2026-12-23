"""Public flat fields separate from full private domain conflict evidence."""

from __future__ import annotations

from typing import TYPE_CHECKING

from core.models.duration import us_to_days
from core.models.enums import SKILL_LEVEL_LABELS, YES_NO_LABELS
from core.models.resource_capabilities import skills_are_declared
from core.models.workbench_resource_file import READONLY, file_columns
from core.models.workbench_resource_status import public_resource_status
from core.models.workbench_terms import INACTIVE_REASON_LABELS, RESOURCE_DETAIL_FIELD_LABELS
from core.services.workbench.facts.export_cells import boolean_text, detail_text
from core.services.workbench.messages import local_created_at

if TYPE_CHECKING:
    from .table_facts import ResourceTableFacts

# 数据库里的创建/更新时间按 UTC 存，给用户看和写进文件前统一换算过来。
_STORED_TIMES = ("created_at", "updated_at")
#: 原技能明细、原设备授权里按词表写中文的两项；其余项（编号、已换算的创建时间）照原值写。
_DETAIL_VALUE_LABELS = {"skill_level": SKILL_LEVEL_LABELS, "is_primary": YES_NO_LABELS}


def resource_export_state(facts: ResourceTableFacts, kind, code):
    """Use captured file fields without loading write-conflict dependencies."""
    raw = facts.raw_record(kind, code)
    if kind == "supplier":
        return _supplier_export_state(facts, code, raw)
    state = {"record": raw}
    if kind == "op_type":
        state["profile"] = facts.raw_lookup("policies", "op_type_id").get(code)
    elif kind == "machine":
        profile = facts.raw_lookup("groups", "machine_id").get(code)
        state["op_type_codes"] = facts.machine_types(code)
        state["group_code"] = profile["group_id"] if profile else None
    elif kind == "operator":
        profile = facts.raw_lookup("operator_profiles", "operator_id").get(code)
        state["profile"] = profile
        state["skills"] = facts.grouped("skills", "operator_id")[code]
        state["shift_profile_code"] = profile["shift_profile_id"] if profile else None
    return state


def _supplier_export_state(facts: ResourceTableFacts, code, raw):
    supplier = dict(
        raw,
        profile=facts.raw_lookup("supplier_profiles", "supplier_id").get(code),
        op_type_codes=facts.supplier_types(code),
    )
    return {"supplier": supplier}


def _authorization(row):
    return {
        "machine_code": row["machine_id"],
        "operator_code": row["operator_id"],
        "skill_level": row["skill_level"],
        "is_primary": row["is_primary"],
        "created_at": local_created_at(row["created_at"]),
    }


def flat_resource(kind, identity, state, authorizations):
    raw = state["supplier"] if kind == "supplier" else state["record"]
    result = {key: raw.get(key) for key in file_columns(kind)}
    result.update({key: local_created_at(result[key]) for key in _STORED_TIMES if key in result})
    result.update(business_code=identity.entity_key, label=raw["name"])
    if kind == "op_type":
        result["default_merge_mode"] = state["profile"]["default_merge_mode"] if state["profile"] else None
    else:
        profile = raw["profile"] if kind == "supplier" else state.get("profile")
        result["status"] = public_resource_status(kind, raw["status"], profile)
    if kind in ("machine", "operator"):
        result["team_code"] = raw["team_id"]
        result["machine_authorizations"] = [_authorization(row) for row in authorizations]
    if kind == "machine":
        result.update(group_code=state["group_code"], op_type_codes=state["op_type_codes"])
    if kind == "operator":
        result.update(_operator_fields(state))
    if kind == "supplier":
        result.update(_supplier_fields(raw))
    return result


def _operator_fields(state):
    return {
        "skill_codes": [row["op_type_id"] for row in state["skills"]],
        "shift_profile_code": state["shift_profile_code"],
        "skills_declared": skills_are_declared(
            state["profile"]["skills_declared"] if state["profile"] else None, bool(state["skills"])
        ),
        "inactive_reason": state["profile"]["inactive_reason"] if state["profile"] else None,
        "skill_details": [
            {
                "op_type_code": row["op_type_id"],
                "skill_level": row["skill_level"],
                "is_primary": row["is_primary"],
                "created_at": local_created_at(row["created_at"]),
            }
            for row in state["skills"]
        ],
    }


def _supplier_fields(raw):
    return {
        "default_days": us_to_days(raw["default_ext_us"]),
        "op_type_codes": raw["op_type_codes"],
        "inactive_reason": raw["profile"]["inactive_reason"] if raw["profile"] else None,
    }


def file_resource(kind, identity, state, authorizations):
    """导出文件里的一行：只读参考列写成导入预检页面同一格的写法，可写列保持代号与原值，由 ``write_resource_file``
    按回导编码写出。人员的“技能工种编号”按三态写出：未声明写空格子（None），明确无技能写“清除”（[]），有技能写编号列表。"""
    row = flat_resource(kind, identity, state, authorizations)
    if kind == "operator" and not row["skills_declared"]:
        row["skill_codes"] = None
    row.update((key, _reference_text(key, row[key])) for key in READONLY[kind])
    return row


def _reference_text(key, value):
    """明细逐条逐项写“项目：值”，一条也没有写“未选”；技能级别、是否主要、停用原因、是否写中文；没有值写“未填写”。
    与 ResourceMaterialPreview.jsx、ResourceFileContract.js 里同一格的写法一致。"""
    if key in RESOURCE_DETAIL_FIELD_LABELS:
        return detail_text(
            [
                [
                    (label, _DETAIL_VALUE_LABELS[field][item[field]] if field in _DETAIL_VALUE_LABELS else item[field])
                    for field, label in RESOURCE_DETAIL_FIELD_LABELS[key].items()
                ]
                for item in value
            ],
            empty="未选",
        )
    if key == "skills_declared":
        # 新导出已把未声明人员的“技能工种编号”写成空格；只读列继续写出“是 / 否”供核对，并兼容旧导出“清除 + 否”。
        return boolean_text(value)
    if value is None:
        return "未填写"
    return INACTIVE_REASON_LABELS[value] if key == "inactive_reason" else value


def reference_count(kind, state):
    """一条已有资源被引用的总条数：写状态里各类引用的条数之和，与删除阻断用的是同一份计数。"""
    counts = state["supplier"]["counts"] if kind == "supplier" else state["dependencies"]
    return sum(counts.values())
