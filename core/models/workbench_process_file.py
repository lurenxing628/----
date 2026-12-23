"""Process file transport only; no preview, database or group creation policy.

Rows are sparse canonical mappings. Missing keys / empty cells omit an update;
explicit nulls survive as None for the domain to validate. Assertion columns
are parsed, never resolved here. Row diagnostics do not authorize partial apply.
"""

from core.errors import ValidationError
from core.models.enums import SOURCE_TYPE_LABELS, SOURCE_TYPE_VALUES
from core.models.workbench_resource_file import IMPORT_ROW_LIMIT
from core.models.workbench_table_descriptor import (
    DEFAULT_IMPORT_BYTE_LIMIT,
    FILE_FORMATS,
    UPSERT_ONLY,
    carry_over_by_code,
    instructions_text,
)

COLUMNS = {
    "route": ("business_code", "label", "route_raw", "remark"),
    "hours": (
        "business_code",
        "sequence",
        "op_type_name",
        "source",
        "setup_hours",
        "unit_hours",
        "external_days",
        "group_start",
        "group_end",
        "group_total_days",
    ),
}
LABELS = {
    "business_code": "图号",
    "label": "名称",
    "route_raw": "工艺路线",
    "remark": "备注",
    "sequence": "工序",
    "op_type_name": "工种",
    "source": "归属",
    "setup_hours": "换型时间(h)",
    "unit_hours": "单件工时(h)",
    "external_days": "外协周期(天)",
    "group_start": "外协组起序",
    "group_end": "外协组止序",
    "group_total_days": "合并周期(天)",
}
REQUIRED = {"route": ("business_code",), "hours": ("business_code", "sequence")}
INTEGER_FIELDS = frozenset(("sequence", "group_start", "group_end"))
NUMBER_FIELDS = frozenset(("setup_hours", "unit_hours", "external_days", "group_total_days"))
SOURCE_LABELS = SOURCE_TYPE_LABELS
#: 导入入口认中文叫法，也认存储代号本身。
SOURCE_VALUES = {
    **{label: code for code, label in SOURCE_LABELS.items()},
    **{code: code for code in SOURCE_TYPE_VALUES},
}


DISPLAY_NAMES = {"route": "零件工艺路线", "hours": "零件工序工时"}
SHEET_NAMES = {"route": "工艺路线", "hours": "工序工时"}
NULLABLE = frozenset(("remark", "external_days"))
ENUMS = {"source": tuple(SOURCE_LABELS.values())}
#: 图号和名称在两张表里含义不同：路线表能新建零件，工时表只改已有工序，所以两份提示不能共用。
_KIND_HINTS = {
    "route": {
        "business_code": (
            "零件图号，例如 P-001；已有零件按原值精确匹配，系统里没有这个图号就新增一个零件（新建图号不能有首尾空格）",
            "留空、填了小数或日期、新建图号有首尾空格、或同一份文件里出现了两次",
        ),
        "label": ("零件名称；新增零件时必须填，已有的留空保持原样", "新增零件时留空，或填了系统不接受的字符"),
    },
    "hours": {
        "business_code": (
            "已存在的零件图号，例如 P-001；按原值精确匹配已有零件，工时导入不会新增零件",
            "留空、填了小数或日期、或这个图号在系统里找不到",
        ),
    },
}
_VALUE_HINTS = {
    "business_code": "零件图号，例如 P-001",
    "label": "零件名称；留空保持原样",
    "route_raw": "一格填写整条路线，例如 10: 车削；20: 钻孔；30: 热处理；留空保持原样",
    "remark": "随便写；要清除请填 \\N（大写）",
    "sequence": "工序号，正整数，例如 10",
    "op_type_name": "工种名，只用来核对原记录，不改工种",
    "source": "自制 / 外协，只用来核对原记录",
    "setup_hours": "换型时间，单位小时，填非负数字；留空保持原样，不支持清除已填工时",
    "unit_hours": "单件工时，单位小时，填非负数字；留空保持原样，不支持清除已填工时",
    "external_days": "外协周期天数，填大于 0、不超过 36500（100 年）的数；留空保持原样；合并组优先使用合并周期",
    "group_start": "外协组的起始工序号，只用来核对原记录",
    "group_end": "外协组的结束工序号，只用来核对原记录",
    "group_total_days": "整个合并外协组共用的天数（大于 0、不超过 36500），只在第一道工序填一次，其余成员留空；"
    "同组没列出的工序也按它排产；不新增组或改范围",
}
_ERROR_HINTS = {
    "business_code": "留空、或这个图号在系统里找不到",
    "label": "填了系统不接受的字符",
    "route_raw": "缺少工序号、序号重复或路线分隔不明确；已有路线不能通过导入清除",
    "remark": "填了 \\N 以外的清除写法",
    "sequence": "不是正整数、填了 TRUE 或 FALSE、同一个图号里这个工序号出现了两次，或这道工序不存在、已停用",
    "op_type_name": "和原记录里的工种对不上",
    "source": "填了自制和外协以外的词，或者和原记录对不上",
    "setup_hours": "不是数字，或者填了 TRUE、FALSE",
    "unit_hours": "不是数字，或者填了 TRUE、FALSE",
    "external_days": "不是数字、不大于 0、超过 36500，或者这道工序不是外协",
    "group_start": "和原记录里的外协组起序对不上",
    "group_end": "和原记录里的外协组止序对不上",
    "group_total_days": "不是数字、不大于 0、超过 36500，或者这几道工序不在同一个外协组里",
}
_GENERAL_RULES = {
    "route": (
        "一次最多导入 " + str(IMPORT_ROW_LIMIT) + " 行。",
        "按图号增量更新：图号已有的改写，没有的新增一个零件；文件里没列出的零件完全不动，不会被删除。",
        "每个零件仍占一行，整条路线填写在一个格子里；例如 10: 车削；20: 热处理；30: 精磨。原来的紧凑路线也可继续导入。",
        "空格子表示保持原样。完全空白行会略过；已有路线不能在文件里清除，备注需要清除时可填 \\N（大写）。",
        "请核对预检中每道工序的名称和增删改，再确认导入。",
    ),
    "hours": (
        "一次最多导入 " + str(IMPORT_ROW_LIMIT) + " 行。",
        "按「图号 + 工序号」只改已有工序：图号或工序在系统里没有、或工序已停用，这一行会被拒绝，不会新增零件或工序。",
        "换型时间、单件工时和外协周期只改文件里列出的工序；没列出的工序这几项不变，也不会被删除。",
        "空格子表示保持原样，完全空白行会略过；已填的换型时间、单件工时和合并周期不能在文件里清除。",
        "工种、归属、外协组起止序只用来核对原记录，改不了它们。",
        "合并周期是整个外协组共用的周期，在每组第一道工序填一次，其余成员留空；改了以后，同组没列出的工序也按新周期排产。"
        "只改原组周期，不新增组，也不调整组范围。",
        "空白工时不会补零，周期也不会自动补一天。",
        "工序号和组起止序必须是正整数。",
    ),
}
#: 写入方式：路线表按图号增量更新，没有的图号新增零件；工时表只改已有工序。
_MODES = {"route": UPSERT_ONLY, "hours": ("只改已有工序，图号或工序找不到的行会被拒绝",)}
#: 换到新库时两张表各自的前置条件。路线文件只带路线文字：新库按自己的工种重新解析，归属按工种类别带出、供应商只在恰好
#: 一家可用时带出、外协组按默认规则合并（process/route_preview.py、process/group_defaults.py）；工时表只核对、不改这些。
_CARRY_OVER = {
    "route": carry_over_by_code(
        label_note="导完核对工种、归属与供应商",
        extra_rule="新库会按文字重新解析每条工艺路线，旧库里未解析的路线草稿也在这时解析，解析不通过的行要改好路线再预检。"
        "工序记的是建路线时的工种名：旧库后来改过名的工种，按新库当前的工种名匹配，对不上的按“工种还没登记”保存。"
        "路线文件不带归属和供应商，新库按工种类别带出归属（自制和外协都可的工种留空），只有一家可用供应商时才带出供应商；"
        "导完请核对每道工序的工种、归属与供应商。",
    ),
    "hours": carry_over_by_code(
        label_note="先导入工艺路线；对照旧库核对外协组及手工设过的归属、供应商",
        extra_rule="这张表只改已有工序，要先导入零件工艺路线、由路线在新库生成工序，但不能导完路线就原样直接导："
        "新库导入路线时会按默认规则自动合并外协组，导入工序工时前请先在新库工艺页面对照旧库核对外协组"
        "（包括旧库手工设过或改过工序归属、供应商、手工调整过外协组范围，或手工解除过默认合并改为单道计周期的，"
        "都要先在新库页面按原记录设好或解除自动合并），再导入工序工时。"
        "预检会逐行核对工种、归属和文件里填出的外协组起止，对不上的行不导入；归属没设齐的工序也改不了工时。",
    ),
}
_SAMPLE_ROWS = {
    "route": (
        ("P-001", "法兰盘", "10: 车削；20: 钻孔；30: 热处理", "常规件"),
        ("P-002", "轴套", "10: 车削；20: 磨削", ""),
    ),
    "hours": (
        ("P-001", "10", "车削", "自制", "0.5", "0.25", "", "", "", ""),
        ("P-001", "30", "热处理", "外协", "", "", "", "30", "40", "5"),
    ),
}


def table_descriptor(kind):
    """模板与填写说明生成器的唯一入口，12 张表统一形状。"""
    columns = []
    for field in file_columns(kind):
        value_hint, error_hint = _KIND_HINTS[kind].get(field, (_VALUE_HINTS[field], _ERROR_HINTS[field]))
        columns.append(
            {
                "key": field,
                "label": LABELS[field],
                "required": field in REQUIRED[kind],
                # 工艺文件没有只读参考列：核对用的列本身也要填，只是改不动原记录。
                "readonly": False,
                "value_hint": value_hint,
                "error_hint": error_hint,
                "enum": ENUMS.get(field),
                "nullable": field in NULLABLE,
            }
        )
    return {
        "table_id": kind,
        "display_name": DISPLAY_NAMES[kind],
        "sheet_name": SHEET_NAMES[kind],
        "file_stem": DISPLAY_NAMES[kind],
        "columns": columns,
        "general_rules": _GENERAL_RULES[kind],
        "carry_over": _CARRY_OVER[kind],
        "sample_rows": _SAMPLE_ROWS[kind],
        "row_limit": IMPORT_ROW_LIMIT,
        "byte_limit": DEFAULT_IMPORT_BYTE_LIMIT,
        "modes": _MODES[kind],
    }


def file_error(message, row=1, field="file"):
    return ValidationError(message, field=field, details={"row": row})


def file_columns(kind):
    if type(kind) is not str or kind not in COLUMNS:
        raise file_error("文件类型只能是工艺路线或工序工时。", field="kind")
    return COLUMNS[kind]


def check_format(file_format):
    if file_format not in FILE_FORMATS:
        raise file_error("工艺文件仅支持 CSV 和 XLSX。", field="format")


def public_columns(kind):
    return [{"key": field, "label": LABELS[field]} for field in file_columns(kind)]


#: 预检响应里的那段提示，和说明表的通用规则同一份来源。工艺路线与工序工时各一份。
INSTRUCTIONS = {kind: instructions_text(table_descriptor(kind)) for kind in COLUMNS}
