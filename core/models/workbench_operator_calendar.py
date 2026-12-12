"""个人工作日历的私有输入契约。不是 HTTP DTO。

个人日历与全局日历一样以工作时段为准，工时与首尾包络时刻统一由领域层按工作时段派生，用户不直接填工时。
"""

from __future__ import annotations

from datetime import date
from typing import Any, Dict

from core.errors import ValidationError
from core.models.workbench_calendar import calendar_date, calendar_fields
from core.models.workbench_resource_input import resource_object

#: 一次范围设置或清除最多覆盖的天数，与日历文件的跨度上限一致。
MAX_OPERATOR_RANGE_DAYS = 1096
_INPUTS = {
    "upsert": frozenset(("date", "fields")),
    "delete": frozenset(("date",)),
    "range": frozenset(("start_date", "end_date", "scope", "operation", "fields")),
}
#: 「应用到」三档与全局日历同一套星期定义（``calendar_range_dates``）。
_RANGE_SCOPES = ("all", "weekday", "weekend")
#: 设为上班时必须一并给出的项：工作时段和两项排产许可，不沿用原来那天的许可。
_RANGE_WORK_FIELDS = (
    ("periods", "设为上班要填写工作时段。"),
    ("allowNormal", "请选择这些日期是否允许排普通件。"),
    ("allowUrgent", "请选择这些日期是否允许排急件。"),
)


def _day_fields(raw: Any, message: str) -> Dict[str, Any]:
    fields = calendar_fields(raw)
    if "type" not in fields:
        raise ValidationError(message, field="fields.type")
    return fields


def _range_input(payload: Dict[str, Any]) -> Dict[str, Any]:
    start = calendar_date(payload.get("start_date"), "start_date")
    end = calendar_date(payload.get("end_date"), "end_date")
    count = (date.fromisoformat(end) - date.fromisoformat(start)).days + 1
    if not 1 <= count <= MAX_OPERATOR_RANGE_DAYS:
        raise ValidationError(
            f"日期范围必须有序，且包含首尾不超过 {MAX_OPERATOR_RANGE_DAYS} 天。", field="end_date")
    scope, operation = payload.get("scope"), payload.get("operation")
    if type(scope) is not str or scope not in _RANGE_SCOPES:
        raise ValidationError("请选择应用到范围内每天、仅周一至周五还是仅周六、周日。", field="scope")
    if type(operation) is not str or operation not in ("upsert", "delete"):
        raise ValidationError("请选择是设置这些日期，还是清除单独设置。", field="operation")
    result: Dict[str, Any] = {"start_date": start, "end_date": end, "scope": scope, "operation": operation}
    if operation == "delete":
        if "fields" in payload:
            raise ValidationError("选择清除单独设置时不能再填其他项。", field="fields")
        return result
    fields = _day_fields(payload.get("fields", {}), "请选择这些日期是上班还是休息。")
    if fields["type"] == "work":
        for key, message in _RANGE_WORK_FIELDS:
            if key not in fields:
                raise ValidationError(message, field="fields." + key)
    result["fields"] = fields
    return result


def normalize_operator_calendar_input(action: str, payload: Any) -> Dict[str, Any]:
    """纯输入规范化：不读库、不看时钟、不取默认行。

    upsert: {date, fields:{type, periods?, eff, allowNormal, allowUrgent, note?}}。delete: {date}。
    range: {start_date, end_date, scope:all|weekday|weekend, operation:upsert|delete, fields?}，含首尾；
    upsert 的 fields 与单日保存同一份准入，没给的项逐日保持原样（备注同理），设为上班必须给工作时段和两项许可；
    delete 不带 fields。工时不在字段里：它由工作时段算出来，见模块说明。
    """
    if type(action) is not str or action not in _INPUTS:
        raise ValidationError("不支持的个人日历操作。", field="action")
    payload = resource_object(payload, _INPUTS[action], "input")
    if action == "range":
        return _range_input(payload)
    result: Dict[str, Any] = {"date": calendar_date(payload.get("date"))}
    if action == "upsert":
        result["fields"] = _day_fields(payload.get("fields", {}), "请选择这一天是上班还是休息。")
    return result


__all__ = [
    "MAX_OPERATOR_RANGE_DAYS",
    "normalize_operator_calendar_input",
]
