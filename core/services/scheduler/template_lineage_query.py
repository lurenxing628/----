"""Shared template lineage exclusion diagnostics."""

from core.models.workbench_calibration import issue


def lineage_problems(*, source_eligible, operation_active, instance_modified):
    reasons = []
    if not source_eligible:
        reasons.append(
            issue(
                "template_copy_source_unqualified",
                "复制来源那道工序的模板来源已失效或已撤回，复制过来的这道工序也不能当作可用的完工记录。",
            )
        )
    if not operation_active:
        reasons.append(
            issue(
                "template_instance_retired",
                "原来那道工序已删除或被替换，不会改指同号的新工序，不再用于校准。",
            )
        )
    if instance_modified:
        reasons.append(
            issue(
                "template_instance_modified",
                "这道工序的工艺资料或所属批次改过，即使改回原值也不能当作可用的完工记录。",
            )
        )
    return reasons
