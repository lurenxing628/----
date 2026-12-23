"""全局工作日历文件的列目录。文件只改列出的日期，不删除整行；清除某一天请用日历页的范围清除。"""

from datetime import date, timedelta
from typing import Any, Dict, Optional, Tuple

from core.models.calendar_period_columns import PERIOD_CLOCKS, PERIOD_COLUMNS, PERIOD_DAYS, period_column_label
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_table_descriptor import (
    DEFAULT_IMPORT_BYTE_LIMIT,
    UPSERT_ONLY,
    carry_over_by_code,
    instructions_text,
)

IMPORT_ROW_LIMIT = 2000
#: 导出与导入的日期跨度上限，与 roadmap 4.1 一致。
MAX_RANGE_DAYS = 1096
CALENDAR_KINDS = ("work_calendar", "operator_calendar")

WRITABLE: Dict[str, Tuple[str, ...]] = {
    "work_calendar": (
        "date",
        "day_type",
        "shift_start",
        "shift_end",
        "efficiency",
        "allow_normal",
        "allow_urgent",
        "remark",
    ),
    # 工作时段（班次起止 + 工作时段数）是唯一的时间事实，工时由系统算出来，所以工时是只读列，不在可写列里。
    "operator_calendar": (
        "operator_code",
        "date",
        "day_type",
        "shift_start",
        "shift_end",
        "efficiency",
        "allow_normal",
        "allow_urgent",
        "remark",
    ),
}
READONLY: Dict[str, Tuple[str, ...]] = {
    "work_calendar": ("shift_hours",),
    "operator_calendar": ("operator_label", "shift_hours"),
}
REQUIRED: Dict[str, Tuple[str, ...]] = {
    "work_calendar": ("date",),
    "operator_calendar": ("operator_code", "date"),
}
NUMERIC: Dict[str, Tuple[str, ...]] = {
    "work_calendar": ("efficiency",),
    "operator_calendar": ("efficiency",),
}
NULLABLE: Dict[str, Tuple[str, ...]] = {"work_calendar": ("remark",), "operator_calendar": ("remark",)}
DATE_FIELDS: Dict[str, Tuple[str, ...]] = {"work_calendar": ("date",), "operator_calendar": ("date",)}
CLOCK_FIELDS: Dict[str, Tuple[str, ...]] = {
    "work_calendar": ("shift_start", "shift_end"),
    "operator_calendar": ("shift_start", "shift_end"),
}
CODE_FIELDS: Dict[str, Tuple[str, ...]] = {"work_calendar": (), "operator_calendar": ("operator_code",)}

LABELS = {
    "date": "日期",
    "day_type": "类型",
    "shift_hours": "可排工时（小时）",
    "efficiency": "效率（%）",
    "allow_normal": "允许普通件",
    "allow_urgent": "允许急件",
    "remark": "备注",
    "operator_code": "工号",
    "operator_label": "人员姓名",
    "shift_start": "班次开始",
    "shift_end": "班次结束",
}
#: 文件里写中文，落库写英文。留空表示这一项不改。
ENUMS = {
    "day_type": {"工作日": "work", "假期": "rest"},
    "allow_normal": {"是": "yes", "否": "no"},
    "allow_urgent": {"是": "yes", "否": "no"},
}
#: 领域层字段名对应的界面字段名；两个日历服务的 proposed_row 收的都是各自的界面字段名。
UI_FIELDS = {
    "work_calendar": {
        "day_type": "type",
        "efficiency": "eff",
        "allow_normal": "allowNormal",
        "allow_urgent": "allowUrgent",
        "remark": "note",
    },
    "operator_calendar": {
        "day_type": "type",
        "efficiency": "eff",
        "allow_normal": "allowNormal",
        "allow_urgent": "allowUrgent",
        "remark": "note",
    },
}
SHEET_NAMES = {"work_calendar": "工作日历", "operator_calendar": "个人日历"}
DISPLAY_NAMES = {"work_calendar": "工作日历", "operator_calendar": "个人日历"}

#: 两类日历文件的列说明、通用规则、预检提示和上传页共用下面这些事实，每件事只在这里写一次。
#: 工作时段是一整套一起保存的（PERIOD_SET_RULE）：时段各列不套用“留空保持原样”，
#: 留空、清除和改类型怎么处理都从这一条推出来；逐格保存的只有类型、效率、两项许可和备注。
PERIOD_SET_RULE = (
    "工作时段整套保存：时段各列（班次开始、班次结束、工作时段数，以及第 2～8 段的开始、结束和开始日期）"
    "只要有一格有内容，这一天就只按本行写出的时段保存，本行没写的段不会保留；"
    "只改其中一段时，其余要保留的段也要照原样写上"
)
ONE_PERIOD_RULE = "只填班次起止、不填工作时段数时，按一段导入"
PERIOD_COUNT_RULE = (
    "填了工作时段数就按段数导入：第 1 段用班次开始和班次结束列，第 2 段起填对应的第几段列，"
    "段数以外的段（包括开始日期）都要留空；填 0 表示没有工作时段；"
    "第 2～8 段有任何一格填了内容，就必须填工作时段数"
)
HOLIDAY_TO_WORKDAY_RULE = (
    "原来是假期的日子把类型改成工作日时，必须同时填班次起止或工作时段数，否则这一行不导入；"
    "工作时段数填 0 表示明确安排 0 工时的工作日"
)
EFFICIENCY_BLANK_RULE = (
    "效率留空时，已登记过的日期保持原效率；没登记过的日期类型填假期时取排产设置里的假期工作效率，其余按 100%"
)
GLOBAL_PERMISSION_BLANK_RULE = (
    "两项许可留空时，已登记过的日期保持原值；没登记过的日期按「是」保存，"
    "只有类型也留空的周末按「否」保存（见通用规则里尚未登记的周末那条）"
)
PERSONAL_PERMISSION_BLANK_RULE = (
    "两项许可留空时，已登记过的日期保持原值，没登记过的日期按「是」保存；这一天按假期保存时一律为否，填是不导入"
)
#: \N 只有备注能填；其余可填写的列填了，预检拒绝时说的也是这句。只读列导入时不看，填什么都不拒。
NULL_ONLY_FOR_REMARK = "\\N 只用来清除备注，其他可填写的列不能填"
#: 文件日期跨度的口径：最早到最晚两头都算，通用规则和预检拒绝共用。
FILE_SPAN_TEXT = "文件里从最早到最晚的日期（两头都算）"
#: 有工时却两项许可都是否时的补救；周末默认规则和预检提示共用。
PERMISSION_REMEDY = "要安排哪一类，就把对应许可填「是」。"
#: 没登记过的周末类型留空时怎么存、两项许可决定哪一类能排；只有这种周末的预检提示才附这一段。
WEEKEND_DEFAULT_RULE = (
    "全局工作日历中，尚未登记的周末把类型留空，默认按假期处理。填了工作时段后，普通件、急件哪一项填「是」，哪一类就能排。"
    "为这种周末新增设置时，两项都留空，可排工时为 0。" + PERMISSION_REMEDY
)

_SEE_RULES = "留空、清除和改类型时怎么填，见通用规则"
_REMARK_HINT = "随便写；留空保持原样；要清除请填 \\N（大写），小写 \\n、“清除”这类写法会当成文字保存"
#: 日期列两类日历同一套读法：文字只认年月日；Excel 日期格子按格子里的实际值读，时间要是 0 点。
_DATE_HINT = "YYYY-MM-DD 或 YYYY/MM/DD，例如 2026-10-01；也接受 Excel 的日期格子"
_VALUE_HINTS = {
    "work_calendar": {
        "date": _DATE_HINT,
        "day_type": "工作日 / 假期；留空保持原样，这一天原来没配置过就按默认规则定（平日按工作日，周末按假期）",
        "shift_start": "24 小时制 HH:MM，和班次结束成对填写，是这一天的第 1 段；" + PERIOD_SET_RULE + "；" + _SEE_RULES,
        "shift_end": "24 小时制 HH:MM，和班次开始成对填写；不晚于开始表示次日",
        "efficiency": "大于 0 且不超过 200 的数字，按百分比填，最多两位小数；" + EFFICIENCY_BLANK_RULE,
        "allow_normal": "是 / 否；" + GLOBAL_PERMISSION_BLANK_RULE,
        "allow_urgent": "是 / 否；" + GLOBAL_PERMISSION_BLANK_RULE,
        "remark": _REMARK_HINT,
        "shift_hours": "导出时带出的可排工时：这一天能排产时由工作时段算出来，排不了产是 0；导入时不看这一列",
    },
    "operator_calendar": {
        "operator_code": "已存在的人员工号，例如 OP001",
        "date": _DATE_HINT,
        "day_type": "工作日 / 假期；留空保持原样，这一天原来没配置过就按工作日处理",
        "shift_start": "24 小时制的 HH:MM，例如 09:00，和班次结束成对填写，是这一天的第 1 段；"
        + PERIOD_SET_RULE
        + "；"
        + _SEE_RULES,
        "shift_end": "24 小时制的 HH:MM，和班次开始成对填写；不晚于开始表示次日",
        "efficiency": "大于 0 且不超过 200 的数字，按百分比填，最多两位小数；" + EFFICIENCY_BLANK_RULE,
        "allow_normal": "是 / 否；" + PERSONAL_PERMISSION_BLANK_RULE,
        "allow_urgent": "是 / 否；" + PERSONAL_PERMISSION_BLANK_RULE,
        "remark": _REMARK_HINT,
        "operator_label": "导出时带出的人员姓名，导入时不看这一列",
        "shift_hours": "导出时带出的可排工时：这一天能排产时由工作时段算出来，排不了产是 0；导入时不看这一列",
    },
}
#: 日期列的报错两类日历共用，只有“出现了多次”的主语不同。
_DATE_ERROR_HEAD = "留空、格式不对、不是真实日期，写成文字时带了时间（00:00 也算），Excel 日期格子里的时间不是 0 点，"
_DATE_ERROR_TAIL = "；" + FILE_SPAN_TEXT + "超过 " + str(MAX_RANGE_DAYS) + " 天时整份文件不导入"
_ERROR_HINTS = {
    "work_calendar": {
        "shift_start": "填了工作时段数（不是 0）却没填班次开始，只填了班次结束，原来是假期的日子改成工作日却没填工作时段，"
        "或者不是 08:00 这样的时刻",
        "shift_end": "只填了班次开始没填结束，或者不是 16:00 这样的时刻",
        "date": _DATE_ERROR_HEAD + "或同一个日期在文件里出现了多次" + _DATE_ERROR_TAIL,
        "day_type": "填了工作日和假期以外的词",
        "efficiency": "不是数字、不大于 0、大于 200 或超过两位小数",
        "allow_normal": "填了是和否以外的词",
        "allow_urgent": "填了是和否以外的词",
        "remark": "只填了空格",
        "shift_hours": "这一列不校验",
    },
    "operator_calendar": {
        "operator_code": "留空、填了小数或日期，或这个工号在系统里找不到",
        "date": _DATE_ERROR_HEAD + "或同一个人同一个日期在文件里出现了多次" + _DATE_ERROR_TAIL,
        "day_type": "填了工作日和假期以外的词",
        "shift_start": "这一天按假期保存却留着时段，新增上班或从假期改成上班的日子没填工作时段，"
        "填了工作时段数（不是 0）却没填班次开始，只填了班次结束，或者不是 09:00 这样的时刻",
        "shift_end": "只填了班次开始没填结束，或者不是 17:30 这样的时刻",
        "efficiency": "不是数字、不大于 0、大于 200 或超过两位小数",
        "allow_normal": "填了是和否以外的词，或这一天按假期保存却填了是",
        "allow_urgent": "填了是和否以外的词，或这一天按假期保存却填了是",
        "remark": "只填了空格",
        "operator_label": "这一列不校验",
        "shift_hours": "这一列不校验",
    },
}
_PERIOD_COUNT_ERROR = (
    "不是 0 至 8 的整数，第 2～8 段填了内容却没填段数，填了段数以外的段，或者各段重叠、倒序、跨越超过 24 小时"
)
_PERIOD_COUNT_ERRORS = {
    "work_calendar": _PERIOD_COUNT_ERROR,
    "operator_calendar": _PERIOD_COUNT_ERROR + "，或这一天按假期保存却留着时段",
}
_SPAN_EXAMPLE_START = date(2026, 1, 1)
_LIMIT_RULE = (
    "一次最多导入 "
    + str(IMPORT_ROW_LIMIT)
    + " 行；"
    + FILE_SPAN_TEXT
    + "不能超过 "
    + str(MAX_RANGE_DAYS)
    + " 天，例如最早是 "
    + _SPAN_EXAMPLE_START.isoformat()
    + "，最晚只能到 "
    + (_SPAN_EXAMPLE_START + timedelta(days=MAX_RANGE_DAYS - 1)).isoformat()
    + "。"
)
_HOURS_RULE = "工时不用填，由工作时段算出来；导出时带出这一天的可排工时供核对，排不了产的日子是 0。"
_PERIOD_FILL_RULE = "工作时段的填法：" + ONE_PERIOD_RULE + "；" + PERIOD_COUNT_RULE + "。"
_NULL_RULE = NULL_ONLY_FOR_REMARK + "，填了这一行不导入。"
_GENERAL_RULES = {
    "work_calendar": (
        _LIMIT_RULE,
        "文件不会把任何一天恢复成默认规则；要恢复请到日历页用范围清除。",
        _HOURS_RULE,
        PERIOD_SET_RULE + "。",
        _PERIOD_FILL_RULE,
        "时段各列全部留空时，已登记的日期保持原有时段（类型填假期，或把原来的假期改成工作日时除外）；"
        "没登记过的日期按工作日保存时，采用页面配置的默认工作时间。",
        HOLIDAY_TO_WORKDAY_RULE + "。",
        "这一天按假期保存（类型填假期；或类型留空，而这一天原来就是假期，或是没登记过的周末）又填了工作时段，表示这一天放假加班："
        "允许普通件或允许急件至少一项是「是」才能排产，日历页上这一天显示为可排产；"
        "两项都是「否」时这一天仍不排产，可排工时是 0。只想排其中一类，就把另一项填「否」。",
        "清除假期的时段：类型填假期，时段各列全部留空（或者只在工作时段数填 0）时，这一天原来的工作时段会被清除，可排工时是 0。"
        "从导出的文件清除，要把时段各列全部擦掉，只擦工作时段数或班次起止不够：剩下的时段会按放假加班保存，或者段数对不上这一行不导入。"
        "只想改备注等其他项、不动时段时，类型和时段各列都留空，或者照导出的原样留着。",
        GLOBAL_PERMISSION_BLANK_RULE + "。",
        EFFICIENCY_BLANK_RULE + "。",
        _NULL_RULE,
        "这一天原来没配置过、类型又留空时，按这个日期的默认规则定：平日按工作日保存。"
        + WEEKEND_DEFAULT_RULE
        + "只填了日期、其余各列都空的行什么都不改，也不会新增设置。",
    ),
    "operator_calendar": (
        _LIMIT_RULE,
        "只填这个人有特殊安排的日期，正常上班的日子不用填；按每人每天一行填满一整年，"
        + str(IMPORT_ROW_LIMIT // 365 + 1)
        + " 个人就会超过行数上限。",
        "某个人某一天填进来以后，这一天就整天按这里的安排排产，不再套用他的班次轮换，也不看全局工作日历。",
        _HOURS_RULE,
        PERIOD_SET_RULE + "。",
        _PERIOD_FILL_RULE,
        "时段各列全部留空时，已登记的日期保持原有时段（这一天改按假期保存，或把原来的假期改成工作日时除外）；"
        "新增上班的日期必须填写时段，否则这一行不导入。",
        HOLIDAY_TO_WORKDAY_RULE + "。",
        "按假期保存的日子：类型填假期，或类型留空而原来是假期时，这一天按假期保存，没有工作时段，普通件和急件都按否保存，工时按 0 算。"
        "这时时段各列要全部留空（或者只在工作时段数填 0），两项许可要留空或填否，否则这一行不导入；"
        "从导出的上班日改成假期，要把时段各列全部擦掉，并把许可里的「是」擦掉或改成「否」。"
        "只想改备注等其他项、不动时段时，类型和时段各列都留空，或者照导出的原样留着。",
        PERSONAL_PERMISSION_BLANK_RULE + "。",
        EFFICIENCY_BLANK_RULE + "。",
        _NULL_RULE,
        "文件不会取消任何一天的特殊安排；要取消请到人员详情的「编辑个人日历」里按日期范围清除。",
    ),
}
#: 换到新库：导出只受日期跨度限制，不限人数；全局日历一天一行，跨度上限内到不了导入行数上限，个人日历多人一起导出会超。
_CARRY_OVER = {
    "work_calendar": carry_over_by_code(),
    "operator_calendar": carry_over_by_code(
        extra_rule="多人一起导出时行数可能超过单次导入 "
        + str(IMPORT_ROW_LIMIT)
        + " 行的上限，超了请按人员或日期范围分几次导出、分批导入。"
    ),
}
_SAMPLE_ROWS: Dict[str, Tuple[Tuple[str, ...], ...]] = {
    "work_calendar": (
        ("2026-10-01", "假期", "", "", "", "否", "否", "国庆"),
        ("2026-10-11", "工作日", "08:00", "16:00", "100", "是", "是", "调休上班"),
        ("2026-12-31", "假期", "08:00", "12:00", "80", "是", "否", "放假加班半天"),
    ),
    "operator_calendar": (
        ("OP001", "2026-10-11", "工作日", "09:00", "17:30", "100", "是", "是", "调休上班"),
        ("OP001", "2026-10-12", "工作日", "22:00", "06:00", "90", "是", "否", "夜班"),
        ("OP002", "2026-10-11", "假期", "", "", "", "否", "否", "调休"),
    ),
}


# Existing start/end columns are the first period when a period count is supplied.
for _kind in CALENDAR_KINDS:
    WRITABLE[_kind] += PERIOD_COLUMNS
    CLOCK_FIELDS[_kind] += PERIOD_CLOCKS
    for _key in PERIOD_COLUMNS:
        LABELS[_key] = period_column_label(_key)
        _VALUE_HINTS[_kind][_key] = (
            "0 至 8；" + "；".join((PERIOD_COUNT_RULE, ONE_PERIOD_RULE, _SEE_RULES))
            if _key == "period_count"
            else "当天 / 次日；留空按当天；段数以外的段要留空"
            if _key in PERIOD_DAYS
            else "HH:MM；工作时段数包含这一段时必须填，段数以外的段要留空"
        )
        _ERROR_HINTS[_kind][_key] = (
            _PERIOD_COUNT_ERRORS[_kind]
            if _key == "period_count"
            else "填了当天和次日以外的词"
            if _key in PERIOD_DAYS
            else "工作时段数包含这一段却没填，或者不是 13:00 这样的时刻"
        )
    _SAMPLE_ROWS[_kind] = tuple(tuple(row) + ("",) * len(PERIOD_COLUMNS) for row in _SAMPLE_ROWS[_kind])
for _key in PERIOD_DAYS:
    ENUMS[_key] = {"当天": "当天", "次日": "次日"}


def calendar_kind(kind: str) -> str:
    if type(kind) is not str or kind not in CALENDAR_KINDS:
        raise WorkbenchCommandRejected("invalid_input", "不支持这类日历的文件操作，没有导入。请从日历页重新打开。", 400)
    return kind


def file_columns(kind: str) -> Tuple[str, ...]:
    return WRITABLE[calendar_kind(kind)] + READONLY[kind]


def public_columns(kind: str):
    result = []
    for key in file_columns(kind):
        label = LABELS[key]
        if key in READONLY[kind]:
            label += "（只读）"
        result.append({"key": key, "label": label})
    return result


def row_identity(kind: str, values: Dict[str, Any]) -> Optional[str]:
    """预检行对用户显示的标识：全局日历是日期，个人日历是"工号 / 日期"。"""
    day = values.get("date")
    if type(day) is not str:
        return None
    if kind == "work_calendar":
        return day
    code = values.get("operator_code")
    return code + " / " + day if type(code) is str else None


def import_request(kind: str, file_format: str, mode: str) -> Dict[str, Any]:
    return {"kind": kind, "mode": mode, "format": file_format, "scope": {}}


def table_descriptor(kind: str) -> Dict[str, Any]:
    """模板与填写说明生成器的唯一入口，12 张表统一形状。"""
    calendar_kind(kind)
    return {
        "table_id": kind,
        "display_name": DISPLAY_NAMES[kind],
        "sheet_name": SHEET_NAMES[kind],
        "file_stem": DISPLAY_NAMES[kind],
        # 标签就是文件里真正的表头，读取器按它认列，不能和 public_columns 不一致。
        "columns": [
            {
                "key": item["key"],
                "label": item["label"],
                "required": item["key"] in REQUIRED[kind],
                "readonly": item["key"] in READONLY[kind],
                "value_hint": _VALUE_HINTS[kind][item["key"]],
                "error_hint": _ERROR_HINTS[kind][item["key"]],
                "enum": tuple(ENUMS[item["key"]])
                if item["key"] in ENUMS and item["key"] not in READONLY[kind]
                else None,
                "nullable": item["key"] in NULLABLE[kind],
            }
            for item in public_columns(kind)
        ],
        "general_rules": _GENERAL_RULES[kind],
        "carry_over": _CARRY_OVER[kind],
        "sample_rows": _SAMPLE_ROWS[kind],
        "row_limit": IMPORT_ROW_LIMIT,
        "byte_limit": DEFAULT_IMPORT_BYTE_LIMIT,
        "modes": UPSERT_ONLY,
    }


#: 预检响应里的那段提示，和说明表的通用规则同一份来源。
INSTRUCTIONS = {kind: instructions_text(table_descriptor(kind)) for kind in CALENDAR_KINDS}
