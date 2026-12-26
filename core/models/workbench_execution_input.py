"""Strict sparse report input; an omitted field never means zero or clearing."""

import re
from datetime import datetime
from typing import Dict, NoReturn, Optional, Sequence

from core.models.enums import REPORT_REVISION_ACTION_VALUES, ReportSource
from core.models.workbench_command import WorkbenchCommandRejected
from core.shared.key_sets import keys_conform
from core.shared.refs import is_ref
from core.shared.strict_parse import ILLEGAL_XML_CHARS_RE, is_stored_number

# 外协报工完整只看起止与数量：外协不占本厂设备人员，也不填有效工时。
EXTERNAL_REQUIRED_FIELDS = ("actual_start", "actual_end", "completed_quantity")
# 报工的实际数据：起止、数量、有效工时。当前模板为 14 列核心字段 + 末尾 2 列只读计划设备/人员参考列
# （新行实际资源默认留空），判断 Excel 新行填没填实际数据只认这四项。
ACTUAL_DATA_FIELDS = EXTERNAL_REQUIRED_FIELDS + ("effective_processing_hours",)
REQUIRED_FIELDS = ACTUAL_DATA_FIELDS + ("actual_machine_ref", "actual_operator_ref")
# 外协报工不填的项：只有自制工序的报工才有的有效工时与实际设备人员。
EXTERNAL_EXCLUDED_FIELDS = tuple(key for key in REQUIRED_FIELDS if key not in EXTERNAL_REQUIRED_FIELDS)
REPORT_FIELDS = REQUIRED_FIELDS + ("remark",)
MAX_OPERATIONS = 10000
MAX_FACT_ROWS = 50000
MAX_REPORT_BYTES = 16 * 1024 * 1024
# 只认 ASCII 数字：Python 的 \d 和 strptime 都会放过全角数字，放进库里再按 ISO 读就会炸成 500。
_FACTORY_TIME_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}")


def required_report_fields(source: str):
    return EXTERNAL_REQUIRED_FIELDS if source == "external" else REQUIRED_FIELDS


def processing_hours_apply(source: str) -> bool:
    """这类工序的报工计不计有效工时：外协工序不填也不计。SQL 侧按 ``source != 'external'`` 写同一口径。"""
    return source != "external"


def reject(message: str, code: str = "invalid_input", status: int = 422, *, fields: Sequence[str] = ()) -> NoReturn:
    raise WorkbenchCommandRejected(code, message, status, fields=fields)


def public_ref(value: object) -> str:
    if not is_ref(value):
        reject("这条记录已失效，请刷新后重新选择。", status=400)
    return value


def factory_time(
    value: object,
    path: str,
    *,
    label: str = "实际时间",
    parsed_times: Optional[Dict[str, datetime]] = None,
) -> datetime:
    if parsed_times is not None and type(value) is str and value in parsed_times:
        return parsed_times[value]
    if type(value) is not str or _FACTORY_TIME_RE.fullmatch(value) is None:
        reject(f"{label}格式不对，请按 2026-09-13 08:30:00 这样填写。", fields=(path,))
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        reject(f"{label}不是有效日期。", fields=(path,))
    if parsed_times is not None:
        parsed_times[value] = parsed
    return parsed


def _validate_quantity(value):
    if not is_stored_number(value, integer=True):
        reject("完成数量请填 0 或正整数；不填就留空。", fields=("completed_quantity",))


def _validate_hours(value):
    if not is_stored_number(value):
        reject("有效工时请填 0 或正数；不填就留空。", fields=("effective_processing_hours",))


# 现场报工表单在人员缺这台设备授权时的二选一：仅本次临时顶班（记在这条修订上），或永久加入授权并提交（与报工同一事务写授权）。
REPORT_CHOICE_FIELDS = ("temporary_cover", "grant_machine_permission")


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
    elif key in REPORT_CHOICE_FIELDS:
        if type(value) is not bool:
            reject("临时顶班或永久加入授权的选择无效，请刷新页面后重试。", fields=(key,))
    elif key.endswith("_ref"):
        if value is not None:
            public_ref(value)
    elif (
        not isinstance(value, str)
        or ILLEGAL_XML_CHARS_RE.search(value) is not None
        or len(value) > (64 if key == "report_no" else 2000)
    ):
        reject("报工里的文字填写不对或太长。", fields=(key,))


def _validate_create(result, *, from_file: bool):
    if from_file:
        if not result["report_no"].strip() or result["report_no"] != result["report_no"].strip():
            reject("报工单号不能为空或包含首尾空格。", fields=("report_no",))
        result["source"] = ReportSource.EXCEL.value
    else:
        result["source"] = ReportSource.MANUAL.value


def require_actual_data(payload):
    """真新增的报工至少要有一项实际数据。Excel 按已有单号导入的行是补齐，只带备注也行，所以这条只在
    定下真实动作之后核对（``prepare_report_batch``）。

    当前模板为 14 列核心字段加末尾 2 列只读计划设备/人员参考列（新行实际设备、人员留空），
    仅留着实际设备、人员不说明现场报了工，所以 Excel 新增只认数量、起止和工时；表单里的设备人员是现场明确选的，单填它们也算。"""
    fields = ACTUAL_DATA_FIELDS if payload["source"] == ReportSource.EXCEL.value else REQUIRED_FIELDS
    if not any(key in payload and payload[key] is not None for key in fields):
        reject("报工至少要填一项实际数据。")


def _validate_revision(action, result):
    """补齐只填原来空着的项，原因可以不写（实际形成修订时由修订生成处补缺省说明）；更正改的是已有事实，必须写原因。"""
    if "original_revision_ref" not in result or result["original_revision_ref"] is None:
        reject("这条记录已失效，请刷新后重新选择。", status=400)
    result.setdefault("reason", "")
    if action == "correct" and not result["reason"].strip():
        reject("更正报工必须填写原因。", fields=("reason",))
    if not any(key in result for key in REPORT_FIELDS + ("temporary_cover",)):
        reject("没有填写要补齐或更正的内容。")


def normalize_report_input(
    action,
    payload,
    *,
    parsed_times: Optional[Dict[str, datetime]] = None,
    from_file: bool = False,
):
    """``temporary_cover`` 缺省时新报工为否、补齐与更正沿用原记录（``production_report_prepare`` 定这一条修订的取值），
    所以准入不补它；``grant_machine_permission`` 缺省为否。两个选择只由现场报工表单发出，Excel 导入的行不带。
    公开表单与外协同步（``from_file=False``）禁止自传 ``source`` 或 ``report_no``；仅内部文件导入（``from_file=True``）
    要求携带预配号或既有单号 ``report_no`` 并由服务端固定写入 ``source="excel"``。"""
    if action not in REPORT_REVISION_ACTION_VALUES or type(payload) is not dict:
        reject("报工动作或输入结构无效。", status=400)
    if action == "create":
        if from_file:
            required = ("report_no",)
            allowed = set(REPORT_FIELDS) | {"report_no"}
        else:
            required = ()
            allowed = set(REPORT_FIELDS) | {"declared_operator", *REPORT_CHOICE_FIELDS}
    else:
        required = ()
        allowed = set(REPORT_FIELDS) | {"declared_operator", *REPORT_CHOICE_FIELDS, "original_revision_ref", "reason"}
    if not keys_conform(payload, required, allowed):
        reject("报工内容含有不支持的项，请刷新页面后重试。", status=400)
    result = dict(payload)
    for key, value in result.items():
        _validate_field(key, value, parsed_times=parsed_times)
    result.setdefault("grant_machine_permission", False)
    if result["grant_machine_permission"] and result.get("temporary_cover", False):
        reject("「仅本次临时顶班」和「永久加入授权」只能选一个。", fields=REPORT_CHOICE_FIELDS)
    if action == "create":
        _validate_create(result, from_file=from_file)
    else:
        _validate_revision(action, result)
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
    if not result["declared_operator"]:
        reject("请填写经办人。", fields=("declared_operator",))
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
            reject("本次完工不能早于实际开工。", fields=("actual_end",))
        hours = values["effective_processing_hours"]
        if hours is not None and hours > span:
            reject("有效工时不能超过实际起止时间的时长。", fields=("effective_processing_hours",))


def closed_write_context():
    return {
        "write_token": None,
        "expires_at": None,
        "capabilities": [],
        "blocked_reasons": [{"code": "context_not_bound", "message": "本页数据已过期，请刷新后核对正式计划再录入。"}],
    }


# 已结案退出当前正式计划的工序：原报工仅可补齐空备注，自制修改有效工时或备注走更正，外协不填有效工时；不能新增、不能撤销。
# 写上下文的阻断原因与表单写入闸门的拒绝用同一句话。
CLOSED_OUT_MESSAGES = {
    "create": "这批已完工结案，不能新增报工。已结案原单仅可补齐空备注；自制工序可点「更正」修改有效工时或备注，外协工序仅可维护备注。",
    "report_void": "这批已完工结案，不能撤销报工。已结案原单仅可补齐空备注；自制工序可点「更正」修改有效工时或备注，外协工序仅可维护备注。",
}
# 补齐、更正时必须保持原值的报工字段：只剩有效工时和备注可改；临时顶班标志同样保持原值，也不能借此加设备授权。
CLOSED_OUT_LOCKED_FIELDS = (
    "completed_quantity",
    "actual_start",
    "actual_end",
    "actual_machine_ref",
    "actual_operator_ref",
)


def closed_out_reason(action):
    return {"code": "batch_closed_out", "message": CLOSED_OUT_MESSAGES[action]}
