"""Planned labels of one report row (``WorkbenchReportFactsRepository.plan_rows``) for screen and exports.

Rows come from the version's own ``Schedule`` rows (``data/repositories/schedule_detail_query.py``): ``op_code``,
``batch_id`` and ``op_type_name`` are its frozen columns, recorded when the version was published (preserving stored
text such as ``" A "``), so a version reads the same after its batches change.
Planned machine and operator are nullable. An external operation (the ``source`` its row froze) is arranged on its
outsourcing supplier, under the name the row froze (nullable), and occupies no plant machine or operator.
"""

from typing import Any, Dict, Mapping, Optional, Protocol

from core.models.resource_identity import resource_display_label
from core.services.workbench.facts.export_cells import local_time_text
from core.shared.local_datetime import us_to_iso


class PlannedReviewRow(Protocol):
    @property
    def batch_id(self) -> str: ...
    @property
    def op_code(self) -> str: ...
    @property
    def op_type_name(self) -> str: ...
    @property
    def source(self) -> str: ...
    @property
    def supplier_label(self) -> Optional[str]: ...
    @property
    def start_us(self) -> int: ...
    @property
    def end_us(self) -> int: ...
    @property
    def machine_id(self) -> Optional[str]: ...
    @property
    def operator_id(self) -> Optional[str]: ...
    @property
    def machine_name(self) -> Optional[str]: ...
    @property
    def operator_name(self) -> Optional[str]: ...


#: 外协工序不占本厂设备、人员：这类列写“不适用”。
NOT_APPLICABLE_LABEL = "不适用"
#: 外协工序的排程行没记外协供应商。
UNSPECIFIED_SUPPLIER_LABEL = "未指定外协供应商"


def operation_label(row: Any) -> str:
    if isinstance(row, Mapping):
        return f"{row['op_code']} / {row['op_type_name']}"
    return f"{row.op_code} / {row.op_type_name}"


def resource_pair_label(machine_display: str, operator_display: str, *, empty_label: str) -> str:
    if machine_display and operator_display:
        return f"{machine_display} / {operator_display}"
    if machine_display:
        return f"{machine_display} / 未安排人员"
    if operator_display:
        return f"未安排设备 / {operator_display}"
    return empty_label


def _planned_resource_label(row: PlannedReviewRow) -> str:
    if row.source == "external":
        return UNSPECIFIED_SUPPLIER_LABEL if row.supplier_label is None else "外协供应商：" + row.supplier_label
    machine = resource_display_label(row.machine_id, row.machine_name)
    operator = resource_display_label(row.operator_id, row.operator_name)
    return resource_pair_label(machine, operator, empty_label="未安排计划资源")


def planned_review_labels(row: PlannedReviewRow) -> Dict[str, Any]:
    """Render only planned facts; actual labels come from the relevant ledger."""
    return {
        "batch_id_label": row.batch_id,
        "operation_label": operation_label(row),
        # Schedule.start_us/end_us 是 NOT NULL 的工厂本地微秒时刻，复盘导出统一按 us_to_iso 写成空格分隔的展示写法。
        "planned_start_time_label": local_time_text(us_to_iso(row.start_us)),
        "planned_end_time_label": local_time_text(us_to_iso(row.end_us)),
        "planned_resource_label": _planned_resource_label(row),
    }
