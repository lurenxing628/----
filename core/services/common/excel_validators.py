from __future__ import annotations

import re
from datetime import date, datetime, time
from typing import Any, Callable, Mapping, Optional, Tuple

from core.errors import ValidationError
from core.models.enums import (
    BATCH_PRIORITY_LABELS,
    BATCH_PRIORITY_VALUES,
    READY_STATUS_LABELS,
    READY_STATUS_VALUES,
    BatchPriority,
    ReadyStatus,
)
from core.models.workbench_batch import BATCH_QUANTITY_MAX
from core.models.workbench_terms import MAINTENANCE_ENTRY_PATHS
from core.services.common.normalize import normalize_text
from core.shared.strict_parse import parse_required_int

# 导入只认导出和模板下拉写出的中文；空格子按默认值处理。
_PRIORITY_LABELS = {BATCH_PRIORITY_LABELS[value]: value for value in BATCH_PRIORITY_VALUES}
_READY_LABELS = {READY_STATUS_LABELS[value]: value for value in READY_STATUS_VALUES}
_SPREADSHEET_DATE_RE = re.compile(r"([0-9]{4})[/-]([0-9]{1,2})[/-]([0-9]{1,2})\Z", re.ASCII)


def _label_code(value: Any, labels: dict, default: str) -> Optional[str]:
    text = normalize_text(value)
    return default if text is None else labels.get(text)


def parse_spreadsheet_date_cell(value: Any) -> Tuple[Optional[date], Optional[str]]:
    """唯一表格日期单元格解析原语：接收午夜 datetime、date 与 ASCII YYYY[-/]M[-/]D 文本，拒收含时间或时刻格。"""
    if value is None:
        return None, None
    if isinstance(value, datetime):
        if value.time() != time(0, 0):
            return None, "has_time"
        return value.date(), None
    if isinstance(value, time):
        return None, "time_cell"
    if isinstance(value, date):
        return value, None
    if type(value) is not str:
        return None, "not_date"
    text = value.strip()
    if not text:
        return None, None
    if "T" in text or " " in text:
        return None, "has_time"
    match = _SPREADSHEET_DATE_RE.match(text)
    if match is None:
        return None, "bad_format"
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3))), None
    except ValueError:
        return None, "nonexistent_date"


def _normalize_batch_date_cell(value: Any, field_label: str) -> Tuple[Optional[str], Optional[str]]:
    parsed_date, error = parse_spreadsheet_date_cell(value)
    if error is None:
        return None if parsed_date is None else parsed_date.isoformat(), None
    if error in ("has_time", "time_cell"):
        current = (
            value.isoformat(sep=" ")
            if isinstance(value, datetime)
            else value.isoformat()
            if isinstance(value, time)
            else value.strip()
        )
        return (
            None,
            f"“{field_label}”不合法：日期字段不允许包含时间（当前值：{current}）。请仅填写日期：YYYY-MM-DD 或 YYYY/MM/DD（例：2026-01-25）。",
        )
    text = str(value).strip()
    if error == "nonexistent_date":
        return None, f"“{field_label}”不合法：日期值不存在（当前值：{text}）。期望：YYYY-MM-DD 或 YYYY/MM/DD。"
    return None, f"“{field_label}”不合法：期望格式 YYYY-MM-DD 或 YYYY/MM/DD（当前值：{text}）。"


def get_batch_row_validate_and_normalize(
    *,
    parts_cache: Mapping[str, Any],
) -> Callable[[dict], Optional[str]]:
    """使用已有零件缓存构建“批次信息”Excel 原地归一化校验器。"""

    def _validate_and_normalize(row: dict) -> Optional[str]:
        pn = row["图号"]
        if pn not in parts_cache:
            return f"图号“{pn}”不存在，请先在「{MAINTENANCE_ENTRY_PATHS['part']}」中维护零件。"

        qty = row.get("数量")
        if not (type(qty) is int and 1 <= qty <= BATCH_QUANTITY_MAX):
            try:
                row["数量"] = parse_required_int(qty, field="数量", min_value=1, max_value=BATCH_QUANTITY_MAX)
            except ValidationError as e:
                return e.message

        row["优先级"] = _label_code(row.get("优先级"), _PRIORITY_LABELS, BatchPriority.NORMAL.value)
        if row["优先级"] is None:
            return "“优先级”不合法，只能填写：" + " / ".join(_PRIORITY_LABELS) + "。"

        row["维护齐套标记"] = _label_code(row.get("维护齐套标记"), _READY_LABELS, ReadyStatus.YES.value)
        if row["维护齐套标记"] is None:
            return "“维护齐套标记”不合法，只能填写：" + " / ".join(_READY_LABELS) + "。"

        ready_value, error = _normalize_batch_date_cell(row.get("齐套日期"), field_label="齐套日期")
        if error:
            return error
        row["齐套日期"] = ready_value

        due_value, error = _normalize_batch_date_cell(row.get("交期"), field_label="交期")
        if error:
            return error
        row["交期"] = due_value
        return None

    return _validate_and_normalize
