"""Prototype batch fields; omission differs from an explicit empty value."""

import re
from datetime import date
from typing import Optional

from core.errors import ValidationError
from core.models.duration import admit_external_cycle_us, admit_work_us
from core.models.enums import BATCH_PRIORITY_VALUES, PYTHON38_ISSPACE_CODEPOINTS, READY_STATUS_VALUES
from core.models.workbench_command import SHAPE_REJECTED, WorkbenchCommandRejected
from core.shared.key_sets import keys_conform
from core.shared.refs import is_ref
from core.shared.strict_parse import JS_SAFE_INT_MAX, is_stored_number

FIELDS = ("quantity", "due_date", "priority", "ready_status", "ready_date", "remark")
SORTS = ("business_code", "plan_code", "part_no", "quantity", "due_date", "priority", "ready_status", "status")
BATCH_QUANTITY_MAX = JS_SAFE_INT_MAX

_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
PYTHON38_ISSPACE_CHARS = "".join(chr(cp) for cp in PYTHON38_ISSPACE_CODEPOINTS)


def object_fields(value, allowed, required=()):
    if not keys_conform(value, required, allowed):
        raise WorkbenchCommandRejected("invalid_input", SHAPE_REJECTED, 400)
    return value


def public_ref(value):
    if not is_ref(value):
        raise WorkbenchCommandRejected("invalid_input", "这条记录已失效，请刷新后重新选择。", 400)
    return value


def number(value, field, *, integer=False, positive=False):
    if not is_stored_number(value, positive=positive, integer=integer):
        raise ValidationError("请输入有效的" + ("正整数。" if integer and positive else "非负有限数字。"), field=field)
    return value


def date_value(value, field):
    if value is None:
        return None
    if not isinstance(value, str) or _DATE_RE.fullmatch(value) is None:
        raise ValidationError("日期请按 2026-09-13 这样填；不填就是清除。", field=field)
    try:
        date.fromisoformat(value)
    except ValueError as exc:
        raise ValidationError("日期不存在，请核对年月日。", field=field) from exc
    return value


def text(value, field, *, nullable=False, limit=2000):
    if value is None and nullable:
        return None
    if not isinstance(value, str) or "\x00" in value or len(value) > limit or (not nullable and not value.strip()):
        raise ValidationError("请输入有效文字。", field=field)
    return value.strip() or None


_CODE_LABELS = {"business_code": "批次号", "plan_code": "计划号"}
#: 只填了空格时怎么改：批次号留空才按“计划号-图号”生成，计划号留空就是不带计划号。
_BLANK_REMEDIES = {
    "business_code": "要按“计划号-图号”生成批次号就留空，否则请填写正式批号。",
    "plan_code": "不带计划号就留空，否则请填写计划号。",
}


def is_blank(value: str) -> bool:
    """文字里只有空白（Python 3.8 认的全部空白字符）；编号格只填了空格不算留空。"""
    return not value.strip(PYTHON38_ISSPACE_CHARS)


def entry_code(value: Optional[str], field: str, remedy: str) -> Optional[str]:
    """人工录入的批次号或计划号（``field``）的唯一准入，表单建批与三种导入方式的新增行共用：``None`` 是真正没输入
    （表单的 null、文件的真空格子），就是没填；其余必须是 200 字以内、不含 NUL 的文字，只填了空白或带首尾空白都点名
    拒绝。``remedy`` 接在首尾空白的提示后面说怎么改（表单“请重新输入。”，文件“请修正后重新导入。”）。"""
    if value is None:
        return None
    label = _CODE_LABELS[field]
    if not isinstance(value, str) or "\x00" in value or len(value) > 200:
        raise ValidationError(label + "要填 200 字以内的文字，不能含有不支持的字符。", field=field)
    stripped = value.strip(PYTHON38_ISSPACE_CHARS)
    if not stripped:
        raise ValidationError(label + "只填了空格。" + _BLANK_REMEDIES[field], field=field)
    if stripped != value:
        raise ValidationError(label + "不能有首尾空格，" + remedy, field=field)
    return value


def resolve_batch_code(business_code, plan_code, part_no):
    """新建批次的批号：手填的正式批号优先，留空时按“计划号-图号”生成（两者都已过 ``entry_code``，且至少填了一个）。
    生成值由已准入的计划号与图号拼成（文件里的图号随后按零件精确核对），不再过人工录入的长度上限。"""
    return business_code if business_code is not None else plan_code + "-" + part_no


def batch_quantity(value, field):
    if type(value) is not int or not 0 < value <= BATCH_QUANTITY_MAX:
        raise ValidationError("请输入有效的正整数。", field=field)
    return value


def normalize_batch_fields(fields):
    normalized = {}
    for key, value in fields.items():
        path = "fields." + key
        if key == "quantity":
            value = batch_quantity(value, path)
        elif key in ("due_date", "ready_date"):
            value = date_value(value, path)
        elif key == "remark":
            value = text(value, path, nullable=True)
        elif value not in (BATCH_PRIORITY_VALUES if key == "priority" else READY_STATUS_VALUES) or not isinstance(
            value, str
        ):
            raise ValidationError("请选择有效选项。", field=path)
        normalized[key] = value
    return normalized


def normalize_batch_input(action, payload):
    """新建可带批次号与计划号（都可不填，但不能都不填），建好后计划号不在任何修改入口里；修改只收维护字段。"""
    if action not in ("create", "update"):
        raise WorkbenchCommandRejected("invalid_input", "不支持的批次操作。", 400)
    if action == "create":
        object_fields(payload, ("business_code", "plan_code", "part_ref", "fields"), ("part_ref", "fields"))
    else:
        object_fields(payload, ("fields",), ("fields",))
    fields = object_fields(payload["fields"], FIELDS, FIELDS if action == "create" else ())
    if not fields:
        raise ValidationError("至少填写一项要修改的内容。", field="fields")
    normalized_fields = normalize_batch_fields(fields)
    if action == "update":
        return {"fields": normalized_fields}
    # 两项都可以省略或给 null（没填）；给了就过同一道编号准入。
    business_code = entry_code(payload.get("business_code"), "business_code", "请重新输入。")
    plan_code = entry_code(payload.get("plan_code"), "plan_code", "请重新输入。")
    if business_code is None and plan_code is None:
        raise ValidationError("请填写批次号，或填写计划号由系统按“计划号-图号”生成批次号。", field="business_code")
    return {
        "fields": normalized_fields,
        "business_code": business_code,
        "plan_code": plan_code,
        "part_ref": public_ref(payload["part_ref"]),
    }


#: 逐道改工序能改的时长项（公开键）准入后写入的 BatchOperations 整数微秒列。
_OPERATION_DURATIONS = {"setup_hours": "setup_us", "unit_hours": "unit_us", "external_days": "ext_us"}


def normalize_operation_input(payload):
    """逐道改工序的输入：引用照收；工时（小时）与本序外协周期（天）准入成整数微秒，按写入的列交出；``None`` 是清空。"""
    object_fields(payload, ("operation_ref", "fields"), ("operation_ref", "fields"))
    fields = object_fields(
        payload["fields"], ("machine_ref", "operator_ref", "supplier_ref", "setup_hours", "unit_hours", "external_days")
    )
    if not fields:
        raise ValidationError("至少修改一项工序资料。", field="fields")
    normalized = {}
    for key, value in fields.items():
        path = "fields." + key
        if key.endswith("_ref"):
            normalized[key] = None if value is None else public_ref(value)
            continue
        column = _OPERATION_DURATIONS[key]
        if value is None:
            normalized[column] = None
        elif key == "external_days":
            if type(value) not in (int, float):
                raise ValidationError("外协周期必须填数字。", field=path)
            normalized[column] = admit_external_cycle_us(value, field=path)
        else:
            if type(value) not in (int, float):
                raise ValidationError("请输入有效的非负有限数字。", field=path)
            normalized[column] = admit_work_us(
                value, field=path, label="换型工时" if key == "setup_hours" else "单件工时"
            )
    return {"operation_ref": public_ref(payload["operation_ref"]), "fields": normalized}


def split_code_candidates(batch_id):
    """公司制度给 ``batch_id`` 拆出的卡编号：主批的三张分卡 ``{批号}-1``、``-2``、``-3``（依次）与分卡的子卡
    ``{批号}-A``，返回 ``(三个分卡号, 子卡号)``。"""
    return tuple(batch_id + "-" + str(number) for number in (1, 2, 3)), batch_id + "-A"
