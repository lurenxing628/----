"""Supplier input normalization."""

from __future__ import annotations

from typing import Any, Dict

from core.errors import ValidationError
from core.models.duration import admit_external_cycle_us
from core.models.workbench_resource_input import business_code_text, resource_object, resource_text
from core.models.workbench_resource_status import PUBLIC_STATUS_VALUES
from core.shared.refs import is_ref

_TOP_LEVEL = {
    "create": frozenset(("business_code", "label", "fields", "relationships")),
    "update": frozenset(("label", "fields", "relationships")),
    "delete": frozenset(),
}
_FIELDS = frozenset(("default_days", "status", "remark"))


def _default_ext_us(value):
    """表单里的供应商默认周期（天）：JSON 只收数字，准入成 ``Suppliers.default_ext_us`` 的整数微秒。"""
    if type(value) not in (int, float):
        raise ValidationError("默认周期必须填数字。", field="fields.default_days")
    return admit_external_cycle_us(value, field="fields.default_days", label="默认周期")


def _form_fields(value) -> Dict[str, Any]:
    """表单的 ``fields`` 换成 ``normalize_supplier_body`` 收的字段：默认周期 ``default_days`` 在这里一次准入成整数微秒
    ``default_ext_us``，状态与备注原样交下去。"""
    fields = dict(resource_object(value, _FIELDS, "fields"))
    if "default_days" in fields:
        fields["default_ext_us"] = _default_ext_us(fields.pop("default_days"))
    return fields


def _relationships(value):
    relation = resource_object(value, {"op_type_refs"}, "relationships")
    refs = relation.get("op_type_refs")
    if type(refs) is not list or any(not is_ref(ref) for ref in refs):
        raise ValidationError("请从列表里选工种，而且要一次提交完整的工种列表。", field="relationships.op_type_refs")
    if len(set(refs)) != len(refs):
        raise ValidationError("工种不能重复选。", field="relationships.op_type_refs")
    return {"op_type_refs": sorted(refs)}


def normalize_supplier_body(action: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """表单与文件导入共用的供应商规范化。``payload["fields"]`` 的默认周期是入口已准入的整数微秒 ``default_ext_us``
    （表单经 ``_form_fields``，文件在文件准入边界），这里不再准入；状态与备注在这里准入。"""
    result: Dict[str, Any] = {}
    if action == "create" or "label" in payload:
        result["label"] = resource_text(payload.get("label"), "label")
    normalized = {}
    for key, value in payload["fields"].items():
        if key == "default_ext_us":
            normalized[key] = value
        elif key == "remark":
            normalized[key] = resource_text(value, "fields.remark", nullable=True)
        else:
            if type(value) is not str or value not in PUBLIC_STATUS_VALUES["supplier"]:
                raise ValidationError("状态只能选启用、待复核或停用。", field="fields.status")
            normalized[key] = value
    if action == "create" and "default_ext_us" not in normalized:
        raise ValidationError("新增供应商必须明确填写有效默认周期。", field="fields.default_days")
    result["fields"] = normalized
    if "relationships" in payload:
        result["relationships"] = _relationships(payload["relationships"])
    return result


def normalize_supplier_input(action: str, payload: Any) -> Dict[str, Any]:
    if type(action) is not str or action not in _TOP_LEVEL:
        raise ValidationError("不支持的供应商操作。", field="action")
    payload = resource_object(payload, _TOP_LEVEL[action], "input")
    if action == "delete":
        return {}
    result: Dict[str, Any] = {}
    if action == "create":
        result["business_code"] = business_code_text(
            payload.get("business_code"), label="供应商编号"
        )
    result.update(normalize_supplier_body(action, {**payload, "fields": _form_fields(payload.get("fields", {}))}))
    return result
