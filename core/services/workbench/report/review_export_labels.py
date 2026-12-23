"""Keep the existing official-review sheet contract, now labelled from the ledger."""

from core.services.report.plan_labels import NOT_APPLICABLE_LABEL
from core.services.workbench.facts.execution_values import minutes
from core.services.workbench.facts.export_cells import local_time_text


def deviation(planned, actual, action):
    """偏差按“晚<动作> N 分钟 / 提前<动作> N 分钟”写，和交期超期分开说。"""
    value = minutes(planned, actual)
    if value is None:
        return "尚不可比较"
    rounded = round(value)
    if rounded == 0:
        return "按计划" + action
    return ("晚" if rounded > 0 else "提前") + action + " " + str(abs(rounded)) + " 分钟"


def _actual_resource_label(operation):
    """外协工序不占本厂设备、人员：工序行的实际设备、人员都是“不适用”，合并的实际资源单列只写一个“不适用”。"""
    if operation["operation_source"] == "external":
        return NOT_APPLICABLE_LABEL
    return operation["actual_machine_label"] + " / " + operation["actual_operator_label"]


def export_labels(label, operation):
    """Add the ledger's execution labels to the shared plan labels: ``label`` is the dict ``planned_review_labels`` just
    built for this row and has no other holder, so it is completed in place and returned."""
    label.update(
        {
            "feedback_status_label": operation["execution_label"],
            "actual_start_time_label": local_time_text(operation["actual_start"]) or "暂无已确认实际开工",
            "actual_end_time_label": local_time_text(operation["confirmed_finish"]) or "未确认整道完工",
            "start_deviation_label": deviation(operation["planned_start"], operation["actual_start"], "开工"),
            "end_deviation_label": deviation(operation["planned_end"], operation["confirmed_finish"], "完成"),
            "actual_resource_label": _actual_resource_label(operation),
        }
    )
    return label
