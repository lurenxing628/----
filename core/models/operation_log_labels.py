"""Shared operation-log display labels without changing stored audit codes."""

from typing import Dict

MODULE_LABELS = {
    "batch": "批次管理",
    "calendar": "日历管理",
    "equipment": "设备管理",
    "excel_demo": "Excel 演示",
    "material": "物料管理",
    "personnel": "人员管理",
    "process": "工艺管理",
    "resource": "基础资料",
    "scheduler": "排产管理",
    "scheduling": "排产设置",
    "system": "系统管理",
}

ACTION_LABELS = {
    "adopt_run_candidate": "采用候选方案为正式计划",
    "adopt_trial_scenario": "采用试调方案为正式计划",
    "backup": "备份",
    "backup_delete": "删除备份",
    "batch_material_add": "新增批次物料",
    "batch_material_delete": "删除批次物料",
    "batch_material_update": "更新批次物料",
    "cleanup": "清理",
    "create": "新增",
    "delete": "删除",
    "export": "导出",
    "import": "导入",
    "import_batch": "导入批次",
    "import_hours": "导入工时定额",
    "import_machine": "导入设备",
    "import_material": "导入物料",
    "import_op_type": "导入工种",
    "import_operator": "导入人员",
    "import_operator_calendar": "导入个人日历",
    "import_operator_machine": "导入可操作设备",
    "import_route": "导入工艺路线",
    "import_supplier": "导入外协供应商",
    "import_work_calendar": "导入工作日历",
    "logs_cleanup": "清理日志",
    "logs_delete": "删除日志",
    "restore": "恢复",
    "schedule": "排产",
    "simulate": "试调",
    "toggle": "切换状态",
    "update": "更新",
    "workbench_config_save": "保存维护设置",
    "workbench_create": "新增备份",
    "workbench_delete": "删除备份",
    "workbench_restore": "恢复备份",
    "workbench_scheduling_preferences_save": "保存排产偏好",
}


def operation_log_label(value: str, labels: Dict[str, str], fallback: str) -> str:
    key = value.strip()
    if not key:
        return "-"
    if key in labels:
        return labels[key]
    return f"{fallback}（{key}）"


def operation_log_summary(module: str, action: str) -> str:
    module_label = operation_log_label(module, MODULE_LABELS, "其他模块")
    action_label = operation_log_label(action, ACTION_LABELS, "其他操作")
    return f"{module_label} · {action_label}"
