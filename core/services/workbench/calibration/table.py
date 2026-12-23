"""Typed full-snapshot calibration filters and facets, never current-page filtering."""

from typing import Any, Dict, Mapping, Sequence

from core.models.enums import SOURCE_TYPE_LABELS
from core.models.workbench_calibration import TABLE_COLUMNS
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_terms import CALIBRATION_STATUS_FILTER_LABELS
from core.services.workbench.facts.table_cells import TableCell, count_cell, key_label, number_cell, text_cell
from core.services.workbench.facts.table_index import ResourceTableIndex

from .method import CalibrationSuggestion

#: 模板工序归属还没确认（存储为空）时，校准行的来源记作 unknown。
SOURCE_LABELS = {**SOURCE_TYPE_LABELS, "unknown": "未确认"}
#: 各列缺值时格子里写的字，页面表格、筛选框与下载共用；其余列的值总有，缺值词用不到，按造格函数的默认“未知”。
MISSING_LABELS = {
    "old_unit_hours": "未填写",
    "suggested_unit_hours": "暂无建议",
    "absolute_deviation_percent": "未计算",
}


def column_cell(row: CalibrationSuggestion, column: str) -> TableCell:
    """Build the typed ``TableCell`` for one requested calibration column on demand without touching unrelated columns."""
    if column == "part_no":
        return text_cell(row.part_no + " · " + row.part_name)
    if column == "operation_label":
        return text_cell(str(row.sequence) + " · " + row.operation_label + " · " + SOURCE_LABELS[row.source])
    if column == "old_unit_hours":
        return number_cell(row.old_unit_hours, missing=MISSING_LABELS["old_unit_hours"])
    if column == "suggested_unit_hours":
        return number_cell(row.suggested_unit_hours, missing=MISSING_LABELS["suggested_unit_hours"])
    if column == "sample_count":
        return count_cell(row.sample_count)
    if column == "absolute_deviation_percent":
        return number_cell(row.deviation_percent, "%", missing=MISSING_LABELS["absolute_deviation_percent"])
    if column == "status":
        return text_cell(CALIBRATION_STATUS_FILTER_LABELS[row.status])
    raise KeyError(column)


def filter_value_label(column: str, key: str) -> str:
    """列筛选里存的一个值（``column_cell`` 造的身份键）在页面筛选框里显示的字。"""
    return key_label(key, missing=MISSING_LABELS.get(column, "未知"))


def filter_rows(rows: Sequence[CalibrationSuggestion], rules: Mapping[str, Any]) -> Sequence[CalibrationSuggestion]:
    if not rules:
        return rows
    filters = [(column, rule["mode"] == "include", frozenset(rule["values"])) for column, rule in rules.items()]
    return [
        row
        for row in rows
        if all((column_cell(row, column).key in keys) == include for column, include, keys in filters)
    ]


def validate_facet(column, search, number, size):
    if column not in TABLE_COLUMNS or type(search) is not str or len(search) > 200 or "\x00" in search:
        raise WorkbenchCommandRejected("invalid_input", "筛选的列或搜索内容填写不对，列表没有变化。", 400)
    if type(number) is not int or not 1 <= number <= 1000000 or type(size) is not int or not 1 <= size <= 200:
        raise WorkbenchCommandRejected("invalid_input", "页码或每页数量填写不对，列表没有变化。", 400)


def facet_data(
    rows: Sequence[CalibrationSuggestion],
    column: str,
    search: str,
    number: int,
    size: int,
    *,
    selection: bool,
) -> Dict[str, Any]:
    """``rows`` already pass every other column's filter; facets count only the target column's cells."""
    indexed = {}
    column_cells = {}
    for row in rows:
        ref = row.template_operation_ref
        indexed[ref] = row
        column_cells[ref] = {column: column_cell(row, column)}
    index = ResourceTableIndex(indexed, column_cells)
    return index.facet_selection(column, search) if selection else index.facets(column, search, number, size)
