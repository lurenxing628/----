"""Sparse hours-file values; no inference, template confirmation or writes.

The file's four value columns are in hours (setup, unit) and natural days (external cycle, merged-group cycle); the
template stores them as integer microseconds. ``stored_hours`` reads the stored microseconds by column, ``hours_values``
admits a row's cells to microseconds, and ``public_hours`` is the one place a row's shown values turn back into hours
and days."""

from core.errors import ValidationError
from core.models.duration import admit_external_cycle_us, admit_work_us, us_to_days, us_to_hours

HOURS_FIELDS = ("setup_hours", "unit_hours", "external_days", "group_total_days")
#: 工时列的中文名（准入文案用）。
_HOURS_LABELS = {"setup_hours": "换型工时", "unit_hours": "单件工时"}
#: 工序自己的三列存成的 PartOperations 列；合并周期是外协组的 ``total_us``，由组写入。
OPERATION_COLUMNS = {"setup_hours": "setup_us", "unit_hours": "unit_us", "external_days": "ext_us"}


def stored_hours(operation, group):
    """``operation`` 在四个工时列上的存储值（整数微秒）；不适用于它的归属或外协组的列为 ``None``。"""
    internal = operation["source"] == "internal"
    return {
        "setup_hours": operation["setup_us"] if internal else None,
        "unit_hours": operation["unit_us"] if internal else None,
        "external_days": operation["ext_us"] if not internal else None,
        "group_total_days": group["total_us"] if group and group["merge_mode"] == "merged" else None,
    }


def public_hours(values):
    """四个工时列的整数微秒换成文件与页面上的小时、天。"""
    return {
        field: None if value is None else (us_to_hours if field in _HOURS_LABELS else us_to_days)(value)
        for field, value in values.items()
    }


def effective_op_type_name(operation, op_type_names):
    """Bound op type's current effective name; ``None`` when the operation is unbound."""
    op_type_id = operation["op_type_id"]
    return None if op_type_id is None else op_type_names[op_type_id]


def flat_hours(operation, group, stored, *, op_type_names):
    """``operation`` 在工时文件里的一整行（公开写法）；``stored`` 是它的 ``stored_hours``。"""
    shown = public_hours(stored)
    return {
        "business_code": operation["part_no"],
        "sequence": operation["seq"],
        "op_type_name": effective_op_type_name(operation, op_type_names),
        "source": operation["source"],
        "setup_hours": shown["setup_hours"],
        "unit_hours": shown["unit_hours"],
        "external_days": shown["external_days"],
        "group_start": group["start_seq"] if group else None,
        "group_end": group["end_seq"] if group else None,
        "group_total_days": shown["group_total_days"],
    }


_ASSERTION_FIELDS = ("source", "op_type_name", "group_start", "group_end")


def assertions(values, before):
    for field in _ASSERTION_FIELDS:
        if field not in values:
            continue
        if values[field] != before[field]:
            raise ValidationError("这一列只用来核对原记录，改不了归属、工种或外协组范围。", field=field)


def hours_values(values, operation, group):
    """The row's filled value cells that apply to ``operation``, admitted as integer microseconds by column."""
    applicable = {"setup_hours", "unit_hours"} if operation["source"] == "internal" else {"external_days"}
    merged = group is not None and group["merge_mode"] == "merged"
    if merged:
        applicable.add("group_total_days")
    result = {}
    for field in HOURS_FIELDS:
        if field not in values:
            continue
        value = values[field]
        if field not in applicable:
            raise ValidationError("这一列不适用于当前归属或现有合并外协组，请核对列值。", field=field)
        # 与工序确认同一规则：合并外协组成员按总周期排产，逐序旧周期不生效、原样保留，
        # 留空或填原值都不写入。
        member_cycle = field == "external_days" and merged
        # 文件格的原值（十进制文本或 XLSX 数字格）直接按工序确认同一准入换成微秒，拒绝指向这一列：工时在需求值域内、
        # 周期在外协周期值域内。这是文件唯一的取值范围诊断。
        if field in _HOURS_LABELS:
            number = admit_work_us(value, field=field, label=_HOURS_LABELS[field])
        else:
            number = admit_external_cycle_us(value, field=field)
        if member_cycle:
            if number != operation["ext_us"]:
                raise ValidationError(
                    "这道工序使用合并外协组总周期，请修改合并周期；不能单独改逐序外协周期。", field=field
                )
            continue
        result[field] = number
    return result
