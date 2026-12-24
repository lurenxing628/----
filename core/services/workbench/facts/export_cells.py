"""导出文件给人看的单元格只按这里的写法：CSV 格、是否格、工厂本地时刻格、结构化明细格，以及一侧批次的交付三格。

行里的类型就是这一格的写法：``str`` 是文本，``int``/``float`` 是数，代号、是否、时刻在组行时已经写成中文与
``YYYY-MM-DD HH:MM:SS``。XLSX 里字符串是文本格、数是数值格，不经过 ``csv_cell``。
"""

import re
from typing import Any, Mapping, Optional

from core.models.resource_identity import resource_display_label
from core.models.workbench_run_baseline import occupied_resources
from core.models.workbench_terms import (
    ACTUAL_DELIVERY_COMPLETION_LABELS,
    ACTUAL_DELIVERY_RISK_LABELS,
    DECISION_ARRANGEMENT_STATE_LABELS,
    DELAY_DIAGNOSIS_EXPORT_HEADERS,
    DELIVERY_COMPLETION_STATE_LABELS,
    DELIVERY_RISK_LABELS,
)
from core.services.common.excel_templates import (
    configure_export_sheet,
    mark_xlsx_text_cell,
    sanitize_export_cell,
    validate_xlsx_cell,
)

from .table_cells import number_text

#: 数字样式的文本：整数、小数、科学计数，可带正负号。这种文本在 CSV 里不加撇，Excel 会当数读，
#: ``000001`` 丢前导零、``1234567890123456`` 变成科学计数、``1e5`` 变成 100000。
NUMERIC_TEXT = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")

#: 正式计划与候选方案 XLSX 独立批次超期核对工作表的统一名称与列头。
BATCH_DIAGNOSIS_SHEET_NAME = "批次超期核对"
BATCH_DIAGNOSIS_HEADERS = (
    "批次编号",
    "零件号",
    "零件名称",
    "交期",
    "交付风险",
    "预计完工",
    "工序安排",
    "超期小时",
) + DELAY_DIAGNOSIS_EXPORT_HEADERS


def csv_cell(value):
    """一个 CSV 格。空值写空串；数按能原样还原的最短十进制；文本凡是以单撇开头、数字样式或公式前缀（规则同
    ``sanitize_export_cell``）一律前置一撇，其余原样。

    排产历史这类原始证据行里的布尔原样交给 csv 模块写成 ``True``/``False``；分析类导出的是否已在行里写成“是 / 否”。
    """
    if value is None:
        return ""
    if type(value) in (int, float):
        return number_text(value)
    if type(value) is str and (value.startswith("'") or NUMERIC_TEXT.fullmatch(value)):
        return "'" + value
    return sanitize_export_cell(value)


def local_time_text(value):
    """工厂本地时刻的展示写法 ``YYYY-MM-DD HH:MM:SS``：把日期与时刻之间的 ``T`` 换成空格，秒与小数秒按已存原样保留；
    没有时刻的格子保持空。入参是已存的工厂本地时刻文本，不做时区换算（数据库 UTC 时间另走 ``local_created_at``）。"""
    return None if value is None else value.replace("T", " ")


def boolean_text(value):
    """是否格：写“是 / 否”；没有记录的保持空。"""
    return None if value is None else "是" if value else "否"


def detail_text(entries, *, empty="无"):
    """结构化明细格：``entries`` 是若干条明细，每条是若干（项目名，值文本）对，写成“项目：值”。同一条内各项用
    “ · ”连接，各条之间用“；”连接，与页面明细的写法一致；一条也没有时写 ``empty``（页面这一格另有叫法的由调用方传，
    例如“未选”）。值文本由调用方按本模块与 ``number_text`` 的写法先写好。"""
    return "；".join(" · ".join(label + "：" + text for label, text in entry) for entry in entries) or empty


def messages_text(messages):
    """消息列表格：``messages`` 是已经写成中文的若干条说明（缺项、来源限制等），用“；”连接；核过一条也没有时写“无”。
    这一侧没有记录、整格不存在的由调用方保持空，不传进来。"""
    return "；".join(messages) or "无"


def resource_display(resource: Optional[Mapping[str, Any]], codes: Mapping[str, str]) -> Optional[str]:
    """Readable resource text carrying business code + name to separate same-named resources."""
    if resource is None:
        return None
    return resource_display_label(codes.get(resource["ref"]), resource["label"]) or None


def occupied_resource_display(side: Optional[Mapping[str, Any]], kind: str, codes: Mapping[str, str]) -> Optional[str]:
    """One export cell listing each occupied resource with its business code and name."""
    if side is None:
        return None
    resources = occupied_resources(side, kind)
    if not resources:
        return None
    return "、".join(resource_display(resource, codes) or "" for resource in resources)


# 一侧批次的三格（交付风险、预计完工、工序安排）：正式计划、批次影响、推荐三份导出同用，与页面同一格同词
# （WorkbenchTerms.delivery_risk_label、delivery_completion_label）。``side`` 是一侧的交付投影行；``source_available``
# 说这一侧有没有保存的安排，正式计划恒有。按实绩定交付的批次就是交付来源落在 ACTUAL_DELIVERY_COMPLETION_LABELS 里的。


def batch_risk_label(side, source_available):
    """交付风险：没有保存安排的一侧写“无对比方案”，同页面 BatchDelivery；按实绩定交付的批次在
    风险有实绩叫法时用实绩词，其余按交付风险词表。"""
    if not source_available:
        return DECISION_ARRANGEMENT_STATE_LABELS["unavailable"]
    risk = side["risk"]
    if side["delivery_source"] in ACTUAL_DELIVERY_COMPLETION_LABELS and risk in ACTUAL_DELIVERY_RISK_LABELS:
        return ACTUAL_DELIVERY_RISK_LABELS[risk]
    return DELIVERY_RISK_LABELS[risk]


def batch_finish_label(side):
    """预计完工：按实绩定交付的批次在完工时刻前标“报工确认完工：”，其余照写时刻；没有完工时刻的保持空。"""
    finish = local_time_text(side["planned_finish"])
    if finish and side["delivery_source"] in ACTUAL_DELIVERY_COMPLETION_LABELS:
        return "报工确认完工：" + finish
    return finish


def delay_diagnosis_cells(diagnosis):
    """一条批次超期核对的四格文本；按期或不适用时返回四个空串（防报表导出写成“未知”）。"""
    if diagnosis is None:
        return ("", "", "", "")
    return (
        diagnosis["summary"],
        diagnosis["explanation"],
        diagnosis["gap_text"],
        diagnosis["suggestion"],
    )


def batch_diagnosis_rows(delivery_items):
    """独立工作表「批次超期核对」行流：每批一行，涵盖无任务整批待料批次。"""
    for item in delivery_items:
        yield [
            item["batch_id"],
            item["part_no"],
            item["part_label"],
            item["due_date"],
            batch_risk_label(item, True),
            batch_finish_label(item),
            batch_arrangement(item, True)[0],
            item["delay_hours"],
            *delay_diagnosis_cells(item["delay_diagnosis"]),
        ]


def write_batch_diagnosis_sheet(ws_diag, delivery_items, *, cell_factory, header_font) -> None:
    """将独立工作表「批次超期核对」写入 ``write_only`` openpyxl 工作表。"""
    configure_export_sheet(ws_diag, [28] * len(BATCH_DIAGNOSIS_HEADERS))
    diag_headers = [mark_xlsx_text_cell(cell_factory(ws_diag, value=value), value) for value in BATCH_DIAGNOSIS_HEADERS]
    for cell in diag_headers:
        cell.font = header_font
    ws_diag.append(diag_headers)
    for row in batch_diagnosis_rows(delivery_items):
        ws_diag.append(
            [
                mark_xlsx_text_cell(cell_factory(ws_diag, value=cell_value), cell_value)
                for value in row
                for cell_value in (validate_xlsx_cell(value),)
            ]
        )


def batch_arrangement(row, source_available):
    """工序安排，以及它是否计为工序都已排齐：没有保存安排的一侧写“无对比方案”；按实绩定交付的批次按交付来源写
    （已报完工固定计为排齐，已结案退出单列一类）；其余按工序安排状态写，有安排而状态真正未知的仍写“工序安排待确认”。"""
    if not source_available:
        return DECISION_ARRANGEMENT_STATE_LABELS["unavailable"], False
    source = row["delivery_source"]
    if source in ACTUAL_DELIVERY_COMPLETION_LABELS:
        return ACTUAL_DELIVERY_COMPLETION_LABELS[source], source == "completed_actual"
    return DELIVERY_COMPLETION_STATE_LABELS[row["completion_state"]], row["completion_state"] == "complete"
