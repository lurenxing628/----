"""Strict sparse report input; an omitted field never means zero or clearing."""

import re
from datetime import datetime
from typing import Dict, NoReturn, Optional, Sequence

from core.models.enums import REPORT_REVISION_ACTION_VALUES, REPORT_SOURCE_VALUES, ReportSource
from core.models.workbench_command import WorkbenchCommandRejected
from core.shared.key_sets import keys_conform
from core.shared.refs import is_ref
from core.shared.strict_parse import ILLEGAL_XML_CHARS_RE, is_stored_number

# 报工的实际数据：起止、数量、有效工时。外协不占本厂设备人员，只看这四项；Excel 的设备人员是模板预填，也只认这四项。
ACTUAL_DATA_FIELDS = ("actual_start", "actual_end", "completed_quantity", "effective_processing_hours")
REQUIRED_FIELDS = ACTUAL_DATA_FIELDS + ("actual_machine_ref", "actual_operator_ref")
REPORT_FIELDS = REQUIRED_FIELDS + ("remark",)
MAX_OPERATIONS = 10000
MAX_FACT_ROWS = 50000
MAX_REPORT_BYTES = 16 * 1024 * 1024
# 只认 ASCII 数字：Python 的 \d 和 strptime 都会放过全角数字，放进库里再按 ISO 读就会炸成 500。
_FACTORY_TIME_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}")


def required_report_fields(source: str):
    return ACTUAL_DATA_FIELDS if source == "external" else REQUIRED_FIELDS


def reject(message: str, code: str = "invalid_input", status: int = 422, *, fields: Sequence[str] = ()) -> NoReturn:
    raise WorkbenchCommandRejected(code, message, status, fields=fields)


def public_ref(value: object) -> str:
    if not is_ref(value):
        reject("这条记录已失效，请刷新后重新选择。", status=400)
    return value


def factory_time(value: object, path: str, *, parsed_times: Optional[Dict[str, datetime]] = None) -> datetime:
    if parsed_times is not None and type(value) is str and value in parsed_times:
        return parsed_times[value]
    if not isinstance(value, str) or _FACTORY_TIME_RE.fullmatch(value) is None:
        reject("实际时间格式不对，请按 2026-09-13 08:30:00 这样填写。", fields=(path,))
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        reject("实际时间不是有效日期。", fields=(path,))
    if parsed_times is not None:
        parsed_times[value] = parsed
    return parsed


def _validate_quantity(value):
    if not is_stored_number(value, integer=True):
        reject("完成数量请填 0 或正整数；不填就留空。", fields=("completed_quantity",))


def _validate_hours(value):
    if not is_stored_number(value):
        reject("有效加工小时请填 0 或正数；不填就留空。", fields=("effective_processing_hours",))


def _validate_field(key, value, *, parsed_times: Optional[Dict[str, datetime]] = None):
    if key in ("actual_start", "actual_end"):
        if value is not None:
            factory_time(value, key, parsed_times=parsed_times)
    elif key == "completed_quantity":
        if value is not None:
            _validate_quantity(value)
    elif key == "effective_processing_hours":
        if value is not None:
            _validate_hours(value)
    elif key.endswith("_ref"):
        if value is not None:
            public_ref(value)
    elif not isinstance(value, str) or ILLEGAL_XML_CHARS_RE.search(value) is not None or len(value) > (64 if key == "report_no" else 2000):
        reject("报工里的文字填写不对或太长。", fields=(key,))


def _validate_create(result):
    result.setdefault("source", ReportSource.MANUAL.value)
    if result["source"] not in REPORT_SOURCE_VALUES:
        reject("报工来源只能是手工或 Excel。", fields=("source",))
    if "report_no" in result and (not result["report_no"].strip() or result["report_no"] != result["report_no"].strip()):
        reject("报工单号不能为空或包含首尾空格。", fields=("report_no",))


def require_actual_data(payload):
    """真新增的报工至少要有一项实际数据。Excel 按已有单号导入的行是补齐，只带备注也行，所以这条只在
    定下真实动作之后核对（``prepare_report_batch``）。

    Excel 行的实际设备、人员是模板按计划预填的，原样留着不说明现场报了工，所以 Excel 新增只认数量、
    起止和工时；表单里的设备人员是现场明确选的，单填它们也算。"""
    fields = ACTUAL_DATA_FIELDS if payload["source"] == ReportSource.EXCEL.value else REQUIRED_FIELDS
    if not any(key in payload and payload[key] is not None for key in fields):
        reject("报工至少要填一项实际数据。")


def _validate_revision(result):
    if "original_revision_ref" not in result or result["original_revision_ref"] is None:
        reject("这条记录已失效，请刷新后重新选择。", status=400)
    if not result.get("reason", "").strip():
        reject("补齐或更正必须填写原因，并选好要改的那条记录。", fields=("reason",))
    if not any(key in result for key in REPORT_FIELDS):
        reject("没有填写要补齐或更正的内容。")


def normalize_report_input(action, payload, *, parsed_times: Optional[Dict[str, datetime]] = None):
    if action not in REPORT_REVISION_ACTION_VALUES or type(payload) is not dict:
        reject("报工动作或输入结构无效。", status=400)
    extra = {"declared_operator"}
    extra |= {"source", "report_no"} if action == "create" else {"original_revision_ref", "reason"}
    if not keys_conform(payload, (), set(REPORT_FIELDS) | extra):
        reject("报工内容含有不支持的项，这次没有保存。请刷新页面后重试。", status=400)
    result = dict(payload)
    for key, value in result.items():
        _validate_field(key, value, parsed_times=parsed_times)
    if action == "create":
        _validate_create(result)
    else:
        _validate_revision(result)
    result.setdefault("declared_operator", "")
    return result


def normalize_report_void_input(report_ref, payload):
    public_ref(report_ref)
    fields = {"original_revision_ref", "reason", "declared_operator"}
    if not keys_conform(payload, (), fields):
        reject("撤销报工的输入格式不正确。", status=400)
    public_ref(payload.get("original_revision_ref"))
    result = dict(payload, report_ref=report_ref)
    for key in ("reason", "declared_operator"):
        value = result.get(key, "")
        _validate_field(key, value)
        result[key] = value.strip()
    if not result["reason"]:
        reject("请填写撤销原因，原报工和更正记录会保留。", fields=("reason",))
    return result


def validate_actual_values(values, now, *, parsed_times: Optional[Dict[str, datetime]] = None):
    if not isinstance(now, datetime) or now.tzinfo is not None:
        raise ValueError("Ledger clock must return naive factory-local datetime.")
    times = {
        key: factory_time(values[key], key, parsed_times=parsed_times)
        for key in ("actual_start", "actual_end")
        if values[key] is not None
    }
    late = tuple(key for key, value in times.items() if value > now)
    if late:
        reject("实际时间不能晚于当前时间。", fields=late)
    if len(times) == 2:
        span = (times["actual_end"] - times["actual_start"]).total_seconds() / 3600
        if span < 0:
            reject("实际结束不能早于实际开始。", fields=("actual_end",))
        hours = values["effective_processing_hours"]
        if hours is not None and hours > span:
            reject("有效加工小时不能超过实际起止时间的时长。", fields=("effective_processing_hours",))


def closed_write_context():
    return {"write_token": None, "expires_at": None, "capabilities": [],
            "blocked_reasons": [{"code": "context_not_bound", "message": "本页数据已过期，请刷新后核对正式计划再录入。"}]}


# 已结案退出当前正式计划的工序：原报工只能补齐或更正有效工时和备注，不能新增、不能撤销。
# 写上下文的阻断原因与写入闸门的拒绝用同一句话。
CLOSED_OUT_MESSAGES = {
    "create": "这批已完工结案，不能新增报工；如需维护工时或备注，请在原报工记录上点「补齐」或「更正」。",
    "report_void": "这批已完工结案，不能撤销报工；仅可补齐或更正有效工时与备注。",
}
# 补齐、更正时必须保持原值的报工字段：只剩有效工时和备注可改。
CLOSED_OUT_LOCKED_FIELDS = ("completed_quantity", "actual_start", "actual_end", "actual_machine_ref", "actual_operator_ref")


def closed_out_reason(action):
    return {"code": "batch_closed_out", "message": CLOSED_OUT_MESSAGES[action]}
