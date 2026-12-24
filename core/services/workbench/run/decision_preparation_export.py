"""Flat offline tables for saved requirements and exact type transition events."""

from core.models.enums import MERGE_MODE_LABELS, SOURCE_TYPE_LABELS
from core.models.workbench_terms import (
    CHANGEOVER_SIDE_LABELS,
    EFFORT_BASIS_LABELS,
    EFFORT_EVIDENCE_SOURCE_LABELS,
    EFFORT_QUANTITY_BASIS_LABELS,
    EFFORT_ROLE_LABELS,
    EFFORT_STATE_LABELS,
    PREPARATION_ALLOCATION_LABELS,
    RECOMMENDATION_STATE_LABELS,
    SETUP_STATE_LABELS,
)
from core.services.workbench.facts.export_cells import (
    boolean_text,
    detail_text,
    local_time_text,
    occupied_resource_display,
    resource_display,
)

from .decision_export_cells import STATE_LABELS, delta_direction_text, issue_text

EFFORT_FIELDS = (
    ("来源", "source"),
    ("需求数量依据", "quantity_basis"),
    ("需求目标量", "target_quantity"),
    ("执行数量依据", "execution_quantity_basis"),
    ("执行目标量", "execution_target_quantity"),
    ("执行剩余量", "remaining_quantity"),
    ("准备标准工时", "setup_standard_hours"),
    ("加工标准工时", "processing_standard_hours"),
    ("所需标准工时", "required_standard_hours"),
    ("准备状态", "setup_state"),
    ("安排类型", "requirement_role"),
    ("工序安排状态", "allocation_state"),
    ("外协周期天", "external_cycle_days"),
    ("外协组", "external_group_label"),
    ("外协合并模式", "external_merge_mode"),
    ("工时计算方式", "effort_basis"),
    ("工时资料状态", "state"),
    ("需求来源类型", "evidence_source.kind"),
    ("需求来源正式计划版本", "evidence_source.version"),
    ("归档标准准备工时", "standard.setup_standard_hours"),
    ("归档标准单件工时", "standard.unit_standard_hours"),
    ("归档标准目标量", "standard.target_quantity"),
    ("归档标准总工时", "standard.standard_total_hours"),
    ("归档标准状态", "standard.state"),
    ("归档标准缺项", "standard.reason"),
    ("需求分解缺项", "data_gaps"),
)
#: EFFORT_FIELDS 里各代号格的词表：同一个码在不同列说的是不同的事（安排类型与工序安排状态都有 new_schedule），各列用各列的表。
_EFFORT_LABELS = {
    "source": SOURCE_TYPE_LABELS,
    "quantity_basis": EFFORT_QUANTITY_BASIS_LABELS,
    "execution_quantity_basis": EFFORT_QUANTITY_BASIS_LABELS,
    "setup_state": SETUP_STATE_LABELS,
    "requirement_role": EFFORT_ROLE_LABELS,
    "allocation_state": PREPARATION_ALLOCATION_LABELS,
    "external_merge_mode": MERGE_MODE_LABELS,
    "effort_basis": EFFORT_BASIS_LABELS,
    "state": EFFORT_STATE_LABELS,
    "evidence_source.kind": EFFORT_EVIDENCE_SOURCE_LABELS,
    "standard.state": EFFORT_STATE_LABELS,
}
RUNTIME_OPERATION_HEADERS = tuple(
    side + "所需工时：" + label for side in ("对比基准", "所选") for label, _field in EFFORT_FIELDS
)
PREPARATION_HEADERS = (
    (
        "批次号",
        "零件名称",
        "工序号",
        "工序名称",
        "分件编号",
    )
    + tuple(side + label for side in ("对比基准", "所选") for label, _field in EFFORT_FIELDS)
    + (
        "对比基准设备",
        "所选设备",
        "对比基准安排记录",
        "所选安排记录",
        "准备工时变化",
        "准备工时变化状态",
        "准备工时变化方向",
        "加工工时变化",
        "加工工时变化状态",
        "加工工时变化方向",
        "所需标准工时变化",
        "所需标准工时变化状态",
        "所需标准工时变化方向",
        "缺少资料",
    )
)
CHANGEOVER_HEADERS = (
    "记录类型",
    "事件侧",
    "设备编码",
    "设备名称",
    "设备序列位置",
    "前序批次号",
    "前序工序名称",
    "前序工种名称",
    "前序开始",
    "前序结束",
    "后序批次号",
    "后序工序名称",
    "后序工种名称",
    "后序开始",
    "后序结束",
    "前序在统计时段之前",
    "前后安排重叠",
    "设备安排冲突",
    "事件状态",
    "事件缺项",
    "计算方式",
)
_CHANGEOVER_RECORD_KIND_LABELS = {
    "changeover": "工种切换",
    "arrangement_conflict": "安排重叠诊断",
}
_CHANGEOVER_CALCULATION_RULES = {
    "changeover": "同一设备上相邻两段占用的工种不同，后一段开始时间在所选范围内",
    "arrangement_conflict": "同一设备上不同工序的两段非零占用时间重叠，工种切换统计附冲突状态",
}
_OCCUPIED_SEGMENT_ROLE_PREFIX = {"planned": "计划段", "actual": "实占"}


def _resource_text(resource, codes):
    return resource_display(resource, codes) or "未记录"


def _segment_entry(segment, codes):
    prefix = _OCCUPIED_SEGMENT_ROLE_PREFIX[segment["role"]]
    return (
        (prefix + "开始", local_time_text(segment["start"])),
        (prefix + "结束", local_time_text(segment["end"])),
        ("设备", _resource_text(segment["machine"], codes)),
        ("人员", _resource_text(segment["operator"], codes)),
    )


def _arrangement_text(arrangement, codes):
    """One side's saved arrangement as one entry, then one entry per occupied segment in order, distinguishing
    historical actual segments from planned reservation segments; none written “无”."""
    if arrangement is None:
        return detail_text(())
    entries = [
        (
            ("开始", local_time_text(arrangement["start"])),
            ("结束", local_time_text(arrangement["end"])),
            ("设备", _resource_text(arrangement["machine"], codes)),
            ("人员", _resource_text(arrangement["operator"], codes)),
            ("来源", SOURCE_TYPE_LABELS[arrangement["source"]]),
        ),
        *(_segment_entry(segment, codes) for segment in arrangement["occupied_segments"]),
    ]
    return detail_text(entries)


def _machine(side, codes):
    """Readable business code + name of the machine one side ran on."""
    if side["arrangement"] is not None:
        return occupied_resource_display(side["arrangement"], "machine", codes)
    return resource_display(side["machine"], codes)


def _effort_cell(value, field):
    group, _, key = field.partition(".")
    if group == "evidence_source":
        source = value["evidence_source"]
        if source is None:
            raw = None
        elif key == "kind":
            raw = source["kind"]
        else:
            raw = source["version"] if "plan_ref" in source else None
    else:
        raw = value[group][key] if key else value[group]
    if field in ("data_gaps", "standard.reason"):
        return issue_text(raw)
    # A code cell reads its own column's words; one recording nothing stays empty (an internal operation's merge rule,
    # the basis and source of a requirement never saved, the source of an operation its official plan never held).
    if field in _EFFORT_LABELS and raw is not None:
        return _EFFORT_LABELS[field][raw]
    return raw


def effort_values(value):
    return [_effort_cell(value, field) for _label, field in EFFORT_FIELDS]


def runtime_operation_values(row):
    return effort_values(row["runtime_effort"]["before"]) + effort_values(row["runtime_effort"]["after"])


def preparation_rows(items, *, resource_codes):
    codes = resource_codes
    for row in items:
        before, after = row["before"], row["after"]
        yield (
            [
                row[field]
                for field in (
                    "batch_label",
                    "part_label",
                    "sequence",
                    "process_label",
                    "piece_id",
                )
            ]
            + (
                effort_values(before)
                + effort_values(after)
                + [_machine(side, codes) for side in (before, after)]
                + [_arrangement_text(side["arrangement"], codes) for side in (before, after)]
                + [
                    cell
                    for delta in (
                        row["deltas"][field]
                        for field in ("setup_standard_hours", "processing_standard_hours", "required_standard_hours")
                    )
                    for cell in (
                        delta["value"],
                        RECOMMENDATION_STATE_LABELS[delta["state"]],
                        delta_direction_text(delta),
                    )
                ]
                + [issue_text(row["data_gaps"])]
            )
        )


def changeover_rows(items, *, resource_codes):
    codes = resource_codes
    for row in items:
        kind = row["record_kind"]
        identities = []
        for prefix in ("previous", "next"):
            item = row[prefix]
            identities += [
                item["batch_label"],
                item["process_label"],
                item["type_label"],
                local_time_text(row[prefix + "_start"]),
                local_time_text(row[prefix + "_end"]),
            ]
        yield (
            [
                _CHANGEOVER_RECORD_KIND_LABELS[kind],
                CHANGEOVER_SIDE_LABELS[row["event_side"]],
                codes.get(row["machine_ref"]),
                row["machine_label"],
                row["sequence"],
            ]
            + identities
            + [
                boolean_text(row["predecessor_outside_window"]),
                boolean_text(row["overlap"]),
                boolean_text(row["conflict"]),
                STATE_LABELS[row["state"]],
                issue_text(row["data_gaps"]),
                _CHANGEOVER_CALCULATION_RULES[kind],
            ]
        )
