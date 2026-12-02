"""Strict part creation and explicit selection contracts for process actions."""

from dataclasses import dataclass
from typing import Optional

from core.errors import ValidationError
from core.models.workbench_action_values import AtomicActionPreview
from core.models.workbench_process_route import utf8_route_size
from core.models.workbench_resource_input import (
    admit_decoded_business_code,
    admit_decoded_text,
    business_code_text,
    resource_object,
    resource_text,
)
from core.shared.refs import is_ref


def admit_decoded_part_header(business_code: str, raw_label: Optional[str], raw_remark: Optional[str]):
    return {
        "business_code": admit_decoded_business_code(business_code, label="图号"),
        "label": admit_decoded_text(raw_label, "label"),
        "remark": admit_decoded_text(raw_remark, "remark", nullable=True),
    }


def admit_part_header(raw_business_code, raw_label, raw_remark):
    business_code = business_code_text(raw_business_code, label="图号")
    label = resource_text(raw_label, "label")
    remark = resource_text(raw_remark, "remark", nullable=True)
    return {"business_code": business_code, "label": label, "remark": remark}


def normalize_process_part_create(input):
    resource_object(input, {"business_code", "label", "route_raw", "remark"}, "input")
    result = admit_part_header(input.get("business_code"), input.get("label"), input.get("remark"))
    _check_utf8(result["business_code"], "图号", "business_code")
    _check_utf8(result["label"], "名称", "label")
    if result["remark"] is not None:
        _check_utf8(result["remark"], "备注", "remark")
    route = input.get("route_raw")
    if route is not None:
        if type(route) is not str:
            raise ValidationError("路线文字必须是文字或留空。", field="route_raw")
        utf8_route_size(route)
    result["route_raw"] = route
    return result


def _check_utf8(value, label, field):
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValidationError(label + "包含无法保存的字符，请核对。", field=field) from exc


def process_part_refs(refs, *, allow_empty=False):
    if type(refs) is not list or (not refs and not allow_empty):
        raise ValidationError("请选择有效的零件记录，选择列表不能为空或重复。", field="refs")
    if any(not is_ref(ref) for ref in refs) or len(set(refs)) != len(refs):
        raise ValidationError("请选择有效的零件记录，选择列表不能为空或重复。", field="refs")
    return refs


@dataclass(frozen=True)
class PartDeletePreview(AtomicActionPreview):
    stale_message = "零件资料、删除选择或筛选条件已变化，请重新预检。"
    rejected_message = "有零件不能删除，本次未删除任何零件，请先核对预检结果。"
