"""Cell types and reversible resource-file escaping; never infer process facts."""

import math
import re

from core.models.workbench_process_file import (
    INTEGER_FIELDS,
    LABELS,
    NULLABLE,
    NUMBER_FIELDS,
    SOURCE_LABELS,
    SOURCE_VALUES,
    file_error,
)
from core.services.common.excel_templates import has_invalid_xlsx_text
from core.services.workbench.facts.file_codec import NUMBER, decode_clear_or_text
from core.services.workbench.facts.file_source import code_text
from core.services.workbench.facts.file_writer import encode_clear_or_text
from core.services.workbench.facts.table_cells import number_text
from core.shared.strict_parse import JS_SAFE_INT_MAX

_INTEGER = re.compile(r"[0-9]+\Z")


def _integer(value, field, number):
    if type(value) is str:
        if _INTEGER.fullmatch(value) is None:
            raise file_error(LABELS[field] + "必须填写正整数，不接受小数、科学记数法或单位。", number, field)
        digits = value.lstrip("0")
        if len(digits) > 16:
            raise file_error(LABELS[field] + "的数字太大，超出可用范围。请填小一些的整数。", number, field)
        value = int(digits or "0")
    elif type(value) not in (int, float) or type(value) is float and (not math.isfinite(value) or value != int(value)):
        raise file_error(LABELS[field] + "必须是正整数，不能填 TRUE 或 FALSE。", number, field)
    if value < 1:
        raise file_error(LABELS[field] + "必须填写大于等于 1 的正整数。", number, field)
    if value > JS_SAFE_INT_MAX:
        raise file_error(LABELS[field] + "超出了允许的最大整数范围，请填小一些的正整数。", number, field)
    return int(value)


def _number(value, field, number):
    """工时与周期格只核写法：纯十进制数字文本，或 XLSX 的数字格（不是 TRUE、FALSE）。原值不转浮点，交给工时准入
    按十进制精确换成微秒，有限与值域都由准入判。"""
    if type(value) is str:
        valid = NUMBER.fullmatch(value) is not None
    else:
        valid = type(value) in (int, float)
    if not valid:
        raise file_error(LABELS[field] + "必须是有限数字，不能填 TRUE、FALSE、单位或带千分位逗号。", number, field)
    return value


def typed_value(value, field, number, file_format):
    if field in INTEGER_FIELDS:
        return _integer(value, field, number)
    if field in NUMBER_FIELDS:
        return _number(value, field, number)
    if field == "business_code":
        value = code_text(value, field)
    elif type(value) is not str:
        raise file_error(
            LABELS[field] + "必须填文本，系统不猜你写的是数字还是日期。请把这个格子改成文本格式再填。", number, field
        )
    if file_format == "xlsx" and has_invalid_xlsx_text(value):
        raise file_error("这段文字含 XLSX 不支持的字符，或者超过单元格 32767 字上限。请缩短后重新导入。", number, field)
    if field == "source":
        if value not in SOURCE_VALUES:
            raise file_error("归属只能填写自制或外协。", number, field)
        return SOURCE_VALUES[value]
    return value


def decode_value(value, field, number, file_format):
    if type(value) is str:
        value = decode_clear_or_text(
            value,
            field,
            file_format,
            label=LABELS[field],
            clearable=field in NULLABLE,
            required=field in ("business_code", "sequence"),
            reject_whitespace=False,
            reject_message="已有工艺路线不能在文件里清除，请到工艺资料页面操作。" if field == "route_raw" else None,
        )
        if value == "" or value is None:
            return value
    return typed_value(value, field, number, file_format)


def export_value(value, field, number, file_format):
    if value is None:
        return encode_clear_or_text(None, clearable=field in NULLABLE)
    # Exported numbers are textual decimal values: openpyxl's numeric writer
    # rounds floats and large integers. Text preserves their exact stored value.
    if field in INTEGER_FIELDS:
        return str(value)
    if field in NUMBER_FIELDS:
        # 与页面、其它文件同一写法：7 不写成 7.0，0.0000001 不写成 1e-07，回导仍是同一个数。
        return number_text(value)
    text = SOURCE_LABELS[value] if field == "source" else value
    text = encode_clear_or_text(text, clearable=False)
    if file_format == "xlsx" and has_invalid_xlsx_text(text):
        raise file_error(
            "这段文字含 XLSX 不支持的字符，或超过单元格 32767 字上限。请修改零件资料后重新导出。", number, field
        )
    if file_format == "csv" and "\x00" in text:
        raise file_error("这段文字含 CSV 不支持的空字符。请修改零件资料后重新导出。", number, field)
    return text
