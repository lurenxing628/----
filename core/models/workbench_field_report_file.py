"""报工记录文件的列目录：带任务编号、工序范围、单件编号与工序永久编号的 14 个可填列，以及末尾 2 个只读计划参考列。

和其余 11 张表一样，列目录放在 models 里，字节层只管读写。
"""

import hashlib
import re
import uuid

from core.models.workbench_table_descriptor import SOURCE_DATABASE_ONLY, UPSERT_ONLY

_TEMPLATE_REPORT_NO_RE = re.compile(r"^BG-T-([0-9a-f]{20})-([0-9a-f]{16})$", re.ASCII)


def _template_report_tag(operation_ref: str, nonce: str) -> str:
    return hashlib.blake2b(
        f"aps-field-report-v1:{operation_ref}:{nonce}".encode("ascii"),
        digest_size=8,
    ).hexdigest()


def allocate_template_report_no(operation_ref: str) -> str:
    """为分次报工模板的预留新行生成绑定到工序永久编号的无状态预配报工单号（42 字符）。"""
    nonce = uuid.uuid4().hex[:20]
    return f"BG-T-{nonce}-{_template_report_tag(operation_ref, nonce)}"


def is_valid_template_report_no(report_no: str, operation_ref: str) -> bool:
    """校验预配报工单号是否格式完整且绑定到当前行的工序永久编号。"""
    match = _TEMPLATE_REPORT_NO_RE.fullmatch(report_no)
    if match is None:
        return False
    nonce, tag = match.group(1), match.group(2)
    return tag == _template_report_tag(operation_ref, nonce)


HEADERS = (
    "报工单号",
    "批次号",
    "工序",
    "本次完成数量",
    "实际开工",
    "本次完工",
    "有效加工工时（小时）",
    "实际设备",
    "实际人员",
    "备注",
    "任务编号",
    "工序范围",
    "单件编号",
    "工序永久编号",
)
FIELDS = (
    "report_no",
    "batch_id",
    "operation_label",
    "completed_quantity",
    "actual_start",
    "actual_end",
    "effective_processing_hours",
    "machine_label",
    "operator_label",
    "remark",
    "task_ref",
    "operation_scope",
    "piece_id",
    "operation_ref",
)
READONLY_HEADERS = ("计划设备（只读）", "计划人员（只读）")
READONLY_FIELDS = ("planned_machine_label", "planned_operator_label")
EXPORT_HEADERS = HEADERS + READONLY_HEADERS
EXPORT_FIELDS = FIELDS + READONLY_FIELDS
ROW_LIMIT = 5000
#: 报工文件的上传上限。定在这里而不是读取器里：说明书的规格表从表描述取，
#: 读取器和路由也从这里取，一个数只有一处定义。
BYTE_LIMIT = 8 * 1024 * 1024
_VALUE_HINTS = {
    "report_no": "系统预填的报工单号（模板预留新行已无状态绑定本工序，已有报工带原单号），请原样保留，不要清除、手填或复制到别行",
    "batch_id": "批次号，例如 B001",
    "operation_label": "工序，例如 10 车削",
    "completed_quantity": "本次完成数量，填数字；确实是零就填 0，没做就留空",
    "actual_start": "实际开工时刻，填成 2026-09-13 08:30",
    "actual_end": "本次完工时刻，填成 2026-09-13 16:30",
    "effective_processing_hours": "自制工序的有效工时，单位小时，填数字；外协工序请留空",
    "machine_label": "实际设备编号，例如 M001；也可填唯一名称，重名时必须填编号",
    "operator_label": "实际人员编号，例如 OP001；也可填唯一姓名，重名时必须填编号",
    "remark": "选填，可写异常说明或交接备注",
    "task_ref": "系统预填的任务编号，请原样保留，不用手抄",
    "operation_scope": "系统预填的工序范围，请原样保留",
    "piece_id": "工序范围是单件时必须和预填值一致；共同工序必须留空",
    "operation_ref": "系统预填的工序永久编号，请原样保留，不用手抄",
}
_READONLY_VALUE_HINTS = {
    "planned_machine_label": "模板和导出按正式计划带出的计划设备编号，仅供核对参考，导入时不看这一列",
    "planned_operator_label": "模板和导出按正式计划带出的计划人员编号，仅供核对参考，导入时不看这一列",
}
_ERROR_HINTS = {
    "report_no": "留空、手工编造、改写了预填单号、带了多余空格、填成日期格式，或同一份文件里出现重复单号",
    "batch_id": "留空，或者这个批次号在系统里找不到",
    "operation_label": "留空，或者这道工序在这个批次里找不到；重名分不清也会被拒绝",
    "completed_quantity": "不是数字、填了「是/否」，或者公式没有保存计算结果",
    "actual_start": "不是时刻，或者只填了日期没填时分",
    "actual_end": "不是时刻，或者早于实际开工",
    "effective_processing_hours": "不是数字，或者填了「是/否」",
    "machine_label": "设备编号找不到，或者名称重名分不清",
    "operator_label": "人员编号找不到，或者姓名重名分不清",
    "remark": "是 Excel 的错误值，或者公式没有保存计算结果",
    "task_ref": "改动了预填的任务编号，或者它不是这一行工序的任务",
    "operation_scope": "改动了预填的工序范围",
    "piece_id": "单件工序留空，或者共同工序填了值，又或者和预填值对不上",
    "operation_ref": "改动了预填的工序永久编号",
}
_GENERAL_RULES = (
    "一次最多导入 " + str(ROW_LIMIT) + " 行；预检只看不保存。",
    "未入库的模板预留新行里，本次完成数量、实际开工、本次完工、有效工时和备注都没填的算空白行，不导入；确实是零请填 0，"
    "不要留空。模板会为每道未完工工序先带出待补齐原报工，再附带所选数量的预留新报工行，并在末尾「计划设备（只读）」"
    "「计划人员（只读）」列列出计划安排供参考；预留新行的「实际设备」「实际人员」默认留空，请按现场实际核对填写；"
    "带已有报工单号的行带出已保存的实际设备、实际人员，可补齐空缺项。",
    "只填备注的行要保留原报工单号，备注补到那条原报工上；新的报工至少要填本次完成数量、实际开工、本次完工或有效工时中的一项。",
    "报工单号、任务编号、工序范围、单件编号和工序永久编号均由系统预填，必须原样保留，不要清除、改动或复制到别行；"
    "同一份文件里同一报工单号只能出现一次。预留新行的报工单号无状态绑定本道工序，一次要为同一道工序填多条新报工时，"
    "请在下载模板时调大「每道未完工工序预留新行数」（1 到 20 行）。",
    "导入按工序永久编号找这道工序在当前正式计划里的安排，不受页面筛选影响：历史正式计划下不能新下载模板，"
    "但重新排产后，用旧计划时下载的有效模板照样能导回，新报工记到当前正式计划。",
    "工序已不在当前正式计划里（批次撤出、工序删除或整批结案）时不能新增报工；已结案工序的原报工在 Excel 里只能按原报工单号补齐空备注——自制工序修改有效工时请到「现场记录」打开原单点「更正」，外协工序不填有效工时。",
    "工序范围是单件时，单件编号必须和预填值一致；共同工序的单件编号必须留空。",
    "实际设备和人员要按现场核对后填，不能拿计划里的当实际。",
    "实际设备和人员导出时使用编号；导入先按编号查找，也接受唯一名称，重名时请填编号。",
    "重复导入只补空着的项；要改已经填过的内容请到「现场记录」打开原单点「更正」并写明原因。",
    "时间填成 2026-09-13 08:30 这样的年月日加时分。",
    "实际甘特里的应做数量按报工统计；计划应做数量和批次数量另外列出，未知时留空。",
)
_SAMPLE_ROWS = (
    (
        "BG-00000001",
        "B001",
        "10 车削",
        "1",
        "2026-09-13 08:30",
        "2026-09-13 12:00",
        "3.5",
        "M001",
        "OP001",
        "",
        "T-0001",
        "单件",
        "P-0001",
        "G-0001",
    ),
    (
        "BG-T-00000000000000000001-" + _template_report_tag("G-0002", "00000000000000000001"),
        "B001",
        "20 钻孔",
        "0",
        "",
        "",
        "",
        "",
        "",
        "当天未开工",
        "T-0002",
        "共同工序",
        "",
        "G-0002",
    ),
)


def table_descriptor():
    """模板与填写说明生成器的唯一入口，12 张表统一形状。"""
    columns = [
        {
            "key": field,
            "label": HEADERS[index],
            "required": field == "report_no",
            "readonly": False,
            "value_hint": _VALUE_HINTS[field],
            "error_hint": _ERROR_HINTS[field],
            "enum": None,
            "nullable": False,
        }
        for index, field in enumerate(FIELDS)
    ] + [
        {
            "key": field,
            "label": READONLY_HEADERS[index],
            "required": False,
            "readonly": True,
            "value_hint": _READONLY_VALUE_HINTS[field],
            "error_hint": "这一列不校验",
            "enum": None,
            "nullable": False,
        }
        for index, field in enumerate(READONLY_FIELDS)
    ]
    return {
        "table_id": "field_report",
        "display_name": "报工记录",
        "sheet_name": "报工记录",
        "file_stem": "报工记录",
        "columns": columns,
        "general_rules": _GENERAL_RULES,
        "carry_over": SOURCE_DATABASE_ONLY,
        "sample_rows": _SAMPLE_ROWS,
        "row_limit": ROW_LIMIT,
        "byte_limit": BYTE_LIMIT,
        "modes": UPSERT_ONLY,
    }
