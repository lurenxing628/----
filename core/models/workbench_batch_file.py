"""Nine fillable batch columns (code, plan code, part and six maintenance fields) and read-only export facts.

Files are read by column label, so a file without the plan-code column still imports."""

from typing import Dict

from core.models.enums import BATCH_PRIORITY_LABELS, BATCH_PRIORITY_VALUES, READY_STATUS_LABELS, READY_STATUS_VALUES
from core.models.workbench_table_descriptor import carry_over_by_code

HEADERS = ("批次号", "计划号", "图号", "数量", "交期", "优先级", "维护齐套标记", "齐套日期", "备注")
STATUS_HEADER = "状态"
EFFECTIVE_READY_HEADER = "当前有效齐套（只读）"
READONLY_HEADERS = (STATUS_HEADER, EFFECTIVE_READY_HEADER)
FILE_HEADERS = HEADERS + READONLY_HEADERS
COLUMNS = (
    "business_code",
    "plan_code",
    "part_no",
    "quantity",
    "due_date",
    "priority",
    "ready_status",
    "ready_date",
    "remark",
)
HEADER_FIELDS: Dict[str, str] = dict(zip(HEADERS, COLUMNS))
FIELD_LABELS: Dict[str, str] = dict(zip(COLUMNS, HEADERS))
#: 填编号的三列。读文件时先转成文字（facts/file_source.code_text），再按编号查库。
CODE_HEADERS = ("批次号", "计划号", "图号")
#: 支持填“清除”显式清空的三列（真空格子更新时保原值，新建走默认；字面量“清除”写 \清除）。
CLEARABLE_FIELDS = frozenset(("due_date", "ready_date", "remark"))
CLEARABLE_HEADERS = frozenset(FIELD_LABELS[field] for field in CLEARABLE_FIELDS)
MAX_ROWS = 5000
MAX_BYTES = 10 * 1024 * 1024
MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
ENUMS = {
    "priority": tuple(BATCH_PRIORITY_LABELS[value] for value in BATCH_PRIORITY_VALUES),
    "ready_status": tuple(READY_STATUS_LABELS[value] for value in READY_STATUS_VALUES),
}
_VALUE_HINTS = {
    "business_code": (
        "已下达的正式批号，例如 B001。表头必须有这一列，格子可以留空：留空且填了计划号和图号时按“计划号-图号”"
        "生成。已有批次按原值精确匹配；新增批次的批次号不能只填空格，也不能有首尾空格"
    ),
    "plan_code": "选填，留空就是不带计划号；同一计划号下，同一图号只能建一个主批；建批后不能修改，维护已有批次时留空沿用原计划号",
    "part_no": "已存在的零件图号，例如 A1234；新增或清除重导时必填，维护已有批次时可以留空，沿用原图号",
    "quantity": "数量，填正整数，不要带单位；新增或清除重导时必填，维护已有批次时可以留空，沿用原数量",
    "due_date": "交期，填成 2026-01-25 这样的年月日，不要带时分；更新时留空保留原值，填“清除”可清除",
    "priority": " / ".join(ENUMS["priority"]),
    "ready_status": " / ".join(ENUMS["ready_status"]) + "；保存的维护标记，可能与按当前日期和物料计算的有效齐套不同",
    "ready_date": "齐套日期，填成 2026-01-25 这样的年月日；更新时留空保留原值，填“清除”可清除",
    "remark": "选填备注；更新时留空保留原值，填“清除”可清除（字面就是“清除”时写 \\清除）",
}
_ERROR_HINTS = {
    "business_code": "留空却没有同时填计划号和图号、只填了空格、填了“清除”、填了小数或日期、新增批次的批次号有首尾空格、或同一份文件里出现了两次",
    "plan_code": "填了小数或日期、只填了空格、填了“清除”、新增批次的计划号有首尾空格、这个计划号下这个图号已经有主批、或者给已有批次填了不同的计划号",
    "part_no": "新增或清除重导时留空、只填了空格、填了“清除”、填了小数或日期、这个图号在系统里找不到，或者给已有批次填了别的图号",
    "quantity": "新增或清除重导时留空、只填了空格、填了“清除”、不是正整数，或者填了「是/否」",
    "due_date": "只填了空格、不是真实日期、或者带了时分",
    "priority": "只填了空格、填了“清除”，或者填了" + "、".join(ENUMS["priority"]) + "以外的词",
    "ready_status": "只填了空格、填了“清除”，或者填了" + "、".join(ENUMS["ready_status"]) + "以外的词",
    "ready_date": "只填了空格、不是真实日期、或者带了时分",
    "remark": "只填了空格（要清除请填“清除”），或者超长、含不支持字符",
}
_GENERAL_RULES = (
    "一次最多 " + str(MAX_ROWS) + " 行。",
    "批次号、计划号、图号填文字或整数；以 0 开头的编号请把格子设成文本，否则 Excel 会去掉前导零。日期只填年月日，不要带时分。",
    "全部可填写列只填空格都不算留空，会直接报错；要保持原值请真正留空。",
    "更新已有批次可只保留批次号和要修改的列；真正留空的格子不覆盖原值。交期、齐套日期、备注三列填“清除”可清除原值（文字本身就是“清除”时写 \\清除），其余列不能填“清除”。",
    "新增或清除重导须填写图号和数量；交期可稍后补充。",
    "零件工艺已齐的新批次导入后自动生成工序；工艺未齐的先建批次，工艺齐了再到批次列表点「批量生成工序」。",
    "只新增没有的批次时，已有批次照旧跳过，但文件里填了的图号、计划号要和系统里一致，不一致的行不导入。",
    "已有物料需求的批次调整数量后须重新核对需求和实到数量，不能仅修改齐套标记。",
    "维护齐套标记保留已保存原值；已有物料需求时不能靠手改标记替代到料记录。",
    "当前有效齐套（只读）按当前日期、到料和物料需求计算，与列表筛选的齐套状态一致。",
    "状态和当前有效齐套（只读）仅供核对，不导入；原样回导不会把有效齐套写成维护标记。",
)
_SAMPLE_ROWS = (
    ("B001", "", "A1234", "50", "2026-01-25", "急件", "齐套", "", "示例"),
    (
        "",
        "JH2026-02",
        "A1234",
        "120",
        "2026-02-10",
        "普通",
        "未齐套",
        "2026-02-05",
        "批次号按计划号生成为 JH2026-02-A1234",
    ),
)
#: 换到新库：文件是平面表，拆批关系不在列里。拆出的分卡、子卡沿用母批的计划号和图号，母批数量扣成拆剩的件数
#: （batch/quantity_split.py）；新建时同一计划号下同一图号只许一个主批（batch/service.PlanPartRegistry）。
_CARRY_OVER = carry_over_by_code(
    label_note="不带拆批关系；拆过批的先核对母批与分卡",
    extra_rule="批次文件是一张平面表，不带拆批的母批与分卡、子卡关系。旧库做过拆批、母批带计划号的，分卡、子卡和母批的计划号与图号相同，"
    "一起导入空库时预检会按“同一计划号下，同一图号只能建一个主批”拦下重复的行，整份文件不能导入；母批没有计划号的，"
    "分卡、子卡会各自按独立批次导入。导入前请先核对：要在新库保留拆批关系的，只导入母批，并把母批数量改回拆批前的合计，"
    "导完在批次页面重新拆批；不需要拆批关系的，去掉分卡、子卡的计划号，按独立批次导入。",
)


def table_descriptor():
    """模板与填写说明生成器的唯一入口，12 张表统一形状。批次只有一张表，不分 kind。

    ``required`` 与另外 11 张表同义：这一列的格子每行都必须填。批次没有这样的列：批次号表头必须有、格子可以留空（读文件
    时表头匹配器按必需表头把关），图号和数量只在新增或清除重导时必填，这些条件写在各列的填写提示里。"""
    columns = [
        {
            "key": key,
            "label": label,
            "required": False,
            "readonly": False,
            "value_hint": _VALUE_HINTS[key],
            "error_hint": _ERROR_HINTS[key],
            "enum": ENUMS.get(key),
            "nullable": key in CLEARABLE_FIELDS,
        }
        for key, label in zip(COLUMNS, HEADERS)
    ]
    columns.extend(
        [
            {
                "key": key,
                "label": label,
                "required": False,
                "readonly": True,
                "value_hint": hint,
                "error_hint": "只读参考，不参与导入",
                "enum": None,
                "nullable": False,
            }
            for key, label, hint in (
                ("status", STATUS_HEADER, "按报工记录得出的批次状态（未开工 / 加工中 / 已完成）；仅导出时填值，不导入"),
                (
                    "display_ready_status",
                    EFFECTIVE_READY_HEADER,
                    "与当前列表相同的有效齐套状态，按当前日期和物料记录计算",
                ),
            )
        ]
    )
    return {
        "table_id": "batch",
        "display_name": "批次信息",
        "sheet_name": "批次信息",
        "file_stem": "批次信息",
        "columns": columns,
        "general_rules": _GENERAL_RULES,
        "carry_over": _CARRY_OVER,
        "sample_rows": _SAMPLE_ROWS,
        "row_limit": MAX_ROWS,
        "byte_limit": MAX_BYTES,
        "modes": ("已有批次就更新，没有的就新增", "只新增没有的批次（已有的跳过）", "先清除全部批次，再按表格重导"),
    }
