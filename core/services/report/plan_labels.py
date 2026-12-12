"""Planned labels of one report row (``WorkbenchReportFactsRepository.plan_rows``) for screen and exports.

Rows come from the version's own ``Schedule`` rows (``data/repositories/schedule_detail_query.py``): ``op_code``,
``batch_id`` and ``op_type_name`` are its frozen columns, recorded when the version was published (preserving stored
text such as ``" A "``), so a version reads the same after its batches change.
Planned machine and operator are nullable. An external operation (the ``source`` its row froze) is arranged on its
outsourcing supplier, under the name the row froze (nullable), and occupies no plant machine or operator.
"""

from typing import Any, Dict

from core.models.resource_identity import resource_display_label
from core.services.workbench.facts.export_cells import local_time_text

#: 外协工序不占本厂设备、人员：这类列写“不适用”。
NOT_APPLICABLE_LABEL = "不适用"
#: 外协工序的排程行没记外协供应商。
UNSPECIFIED_SUPPLIER_LABEL = "未指定外协供应商"


def operation_label(row: Dict[str, Any]) -> str:
    return f"{row['op_code']} / {row['op_type_name']}"


def resource_pair_label(machine_display: str, operator_display: str, *, empty_label: str) -> str:
    if machine_display and operator_display:
        return f"{machine_display} / {operator_display}"
    if machine_display:
        return f"{machine_display} / 未安排人员"
    if operator_display:
        return f"未安排设备 / {operator_display}"
    return empty_label


def _planned_resource_label(row: Dict[str, Any]) -> str:
    if row["source"] == "external":
        supplier = row["supplier_label"]
        return UNSPECIFIED_SUPPLIER_LABEL if supplier is None else "外协供应商：" + supplier
    machine = resource_display_label(row["machine_id"], row["machine_name"])
    operator = resource_display_label(row["operator_id"], row["operator_name"])
    return resource_pair_label(machine, operator, empty_label="未安排计划资源")


def planned_review_labels(row: Dict[str, Any]) -> Dict[str, Any]:
    """Render only planned facts; actual labels come from the relevant ledger."""
    return {
        "batch_id_label": row["batch_id"],
        "operation_label": operation_label(row),
        # Schedule.start_time/end_time 是 NOT NULL 的工厂本地 ISO 文本，复盘导出写成空格分隔的展示写法。
        "planned_start_time_label": local_time_text(row["start_time"]),
        "planned_end_time_label": local_time_text(row["end_time"]),
        "planned_resource_label": _planned_resource_label(row),
    }
