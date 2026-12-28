"""One canonical business-cell representation for facets, equality and ordering."""

import json
from dataclasses import dataclass, replace
from decimal import Decimal

from core.models.enums import RESOURCE_STATUS_RANKS
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_resource_status import table_status_label
from core.models.workbench_terms import EMPTY_RELATION_LABEL
from core.shared.strict_json import canonical_json
from core.shared.strict_parse import is_exact_finite_number
from core.shared.text_keys import text_key


@dataclass(frozen=True)
class TableCell:
    key: str
    label: str
    order: tuple


def _text_label(value: str) -> str:
    return value or "（空白）"


def _number_label(number: str, unit: str) -> str:
    return number + (" " + unit if unit else "")


def text_cell(value, *, missing="未知"):
    if value is None:
        return TableCell(canonical_json({"type": "text", "value": None}), missing, (0, ""))
    value = text_key(value)
    return TableCell(canonical_json({"type": "text", "value": value}), _text_label(value), (1, value))


def number_text(value):
    """页面和导出文件共用的数字写法：能原样还原的最短十进制，7 不写成 7.0，也不用 1e-07 这种科学计数法。"""
    if type(value) is int:
        return str(value)
    return format(Decimal(repr(value)).normalize(), "f")


def percent_number(ratio) -> float:
    """比率换成百分数（分析类导出格里的数）：乘 100 后按十位小数取整，十位是下载精度。
    依据一：比率相减留下的误差是绝对量，不随差值变小而变小，按有效数字取整取不掉。8 小时班 7.8 → 7.9 小时的比率差
    乘百是 ``1.2500000000000067``，十位取整写 ``1.25``；4.4 / 8 的比率写 ``55.0``，不是 ``55.00000000000001``。
    依据二：两台设备互挪一道工序、总占用不变时，比率差乘百是 ``-5.55e-15`` 这类负尾巴，取整后是负零，CSV 会写成
    ``-0``；末尾的 ``or 0.0`` 把负零归成 ``0.0``。
    返回仍是数：CSV 经 ``number_text`` 写成 ``55``、``1.25``、``0``，XLSX 是数值格。没有比率的格由调用方照原样留空。"""
    return round(ratio * 100, 10) or 0.0


def _formatted_number_cell(value, number: str, unit: str) -> TableCell:
    unit = text_key(unit) if unit else ""
    return TableCell(
        canonical_json({"type": "number", "value": number, "unit": unit}),
        _number_label(number, unit),
        (1, value),
    )


def number_cell(value, unit="", *, missing="未知"):
    if value is None:
        return TableCell(canonical_json({"type": "number", "value": None}), missing, (0, 0))
    if not is_exact_finite_number(value):
        raise WorkbenchCommandRejected(
            "storage_failure", "这个格子里存的数字不合法，没有显示成 0。请到资料总览核对后重试。", 500
        )
    return _formatted_number_cell(value, number_text(value), unit)


def count_cell(value: int, unit: str = "") -> TableCell:
    return _formatted_number_cell(value, str(value), unit)


def key_label(key: str, *, missing: str) -> str:
    """把 ``text_cell`` / ``number_cell`` / ``count_cell`` 造的身份键读回页面显示的字，与造格时的 ``label`` 相同：
    文本原样、空串写“（空白）”，数带单位；缺值写 ``missing``，由调用方按列给造格时同一个缺值词。
    列筛选只存这些键，导出写所选条件时按它读回。"""
    cell = json.loads(key)
    if cell["value"] is None:
        return missing
    if cell["type"] == "text":
        return _text_label(cell["value"])
    return _number_label(cell["value"], cell["unit"])


def relation_cell(labels, *, missing=EMPTY_RELATION_LABEL, empty_state=None):
    values = sorted(text_key(label) for label in labels)
    payload = {"type": "relations", "value": values}
    if not values and empty_state is not None:
        payload["state"] = empty_state
        return TableCell(canonical_json(payload), missing, (0, (empty_state,)))
    return TableCell(canonical_json(payload), "、".join(values) or missing, (1, tuple(values)))


def status_cell(kind, status):
    """Same text key and label as the status word; ordered by the shared business rank, like the SQL pages."""
    return replace(text_cell(table_status_label(kind, status)), order=(1, RESOURCE_STATUS_RANKS[status]))
