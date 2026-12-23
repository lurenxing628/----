"""Flat offline tables for saved requirements and exact type transition events."""

from core.models.enums import MERGE_MODE_LABELS, SOURCE_TYPE_LABELS
from core.models.workbench_changeover import CHANGEOVER_METRIC_VERSION
from core.models.workbench_run_baseline import occupied_resource_text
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
from core.services.workbench.facts.export_cells import boolean_text, detail_text, local_time_text

from .decision_export_cells import STATE_LABELS, baseline_ref, delta_direction_text, issue_text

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
    ("外协组编号", "external_group_id"),
    ("外协合并模式", "external_merge_mode"),
    ("工时计算方式", "effort_basis"),
    ("工时资料状态", "state"),
    ("需求来源类型", "evidence_source.kind"),
    ("需求来源排产编号", "evidence_source.run_ref"),
    ("需求来源候选编号", "evidence_source.candidate_ref"),
    ("需求来源试调编号", "evidence_source.scenario_ref"),
    ("需求来源计划编号", "evidence_source.plan_ref"),
    ("需求来源正式版本", "evidence_source.version"),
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
    side + "所需工时：" + label for side in ("基准", "所选") for label, _field in EFFORT_FIELDS
)
PREPARATION_HEADERS = (
    (
        "排产编号",
        "查看基准永久编号",
        "所选方案编号",
        "批次永久编号",
        "批次编号",
        "工序永久编号",
        "零件名称",
        "工序号",
        "工序名称",
        "单件编号",
    )
    + tuple(side + label for side in ("基准", "所选") for label, _field in EFFORT_FIELDS)
    + (
        "基准设备编号",
        "基准设备",
        "所选设备编号",
        "所选设备",
        "基准安排记录",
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
    "排产编号",
    "查看基准永久编号",
    "所选方案编号",
    "记录类型",
    "事件编号",
    "事件侧",
    "设备永久编号",
    "设备名称",
    "设备序列位置",
    "前序工序永久编号",
    "前序安排永久编号",
    "前序批次永久编号",
    "前序批次编号",
    "前序工序名称",
    "前序工种永久编号",
    "前序工种名称",
    "前序开始",
    "前序结束",
    "后序工序永久编号",
    "后序安排永久编号",
    "后序批次永久编号",
    "后序批次编号",
    "后序工序名称",
    "后序工种永久编号",
    "后序工种名称",
    "后序开始",
    "后序结束",
    "前序位于窗口之前",
    "前后安排重叠",
    "设备安排冲突",
    "事件状态",
    "事件缺项",
    "计算方式",
    "事件指标版本",
)
_CHANGEOVER_RECORD_KIND_LABELS = {
    "changeover": "工种切换",
    "arrangement_conflict": "安排重叠诊断",
}
_CHANGEOVER_CALCULATION_RULES = {
    "changeover": "同一设备上相邻两段实占的工种不同，后一段实占开始时间在所选范围内（含开始、不含结束）",
    "arrangement_conflict": "同一设备上不同工序的两段非零实占时间重叠，工种切换统计附冲突状态",
}


def _resource_text(resource):
    """One machine or operator of an arrangement record: its name with its permanent number, “名称（编号：永久编号）”,
    so two resources sharing a name stay apart; the resource without a record reads “未记录”, as the page's
    arrangement cell does."""
    return "未记录" if resource is None else f"{resource['label']}（编号：{resource['ref']}）"


def _arrangement_text(arrangement):
    """One side's saved arrangement as one entry, then one entry per occupied segment in order, distinguishing
    historical actual segments from planned reservation segments; none written “无”."""
    if arrangement is None:
        return detail_text(())
    entries = [
        (
            ("安排永久编号", arrangement["row_ref"]),
            ("开始", local_time_text(arrangement["start"])),
            ("结束", local_time_text(arrangement["end"])),
            ("设备", _resource_text(arrangement["machine"])),
            ("人员", _resource_text(arrangement["operator"])),
            ("来源", SOURCE_TYPE_LABELS[arrangement["source"]]),
        )
    ]
    entries += [
        (
            ("计划段开始" if segment.get("role") == "planned" else "实占开始", local_time_text(segment["start"])),
            ("计划段结束" if segment.get("role") == "planned" else "实占结束", local_time_text(segment["end"])),
            ("设备", _resource_text(segment["machine"])),
            ("人员", _resource_text(segment["operator"])),
        )
        for segment in arrangement["occupied_segments"]
    ]
    return detail_text(entries)


def _machine(side, field):
    """``field`` of the machine one side ran on: every machine its arrangement occupied, in order; without an
    arrangement, the machine its admission requirement saved."""
    if side["arrangement"] is not None:
        return occupied_resource_text(side["arrangement"], "machine", field)
    return side["machine"][field] if side["machine"] is not None else None


def _effort_cell(value, field):
    group, _, key = field.partition(".")
    if group == "evidence_source":
        # The requirement source is the one part that may be missing: an official operation its plan saved no
        # requirement for has none, and each source carries its own keys (this run: kind, run_ref; an official
        # candidate adds candidate_ref, plan_ref, version; an official trial: kind, scenario_ref, plan_ref, version).
        source = value["evidence_source"]
        raw = None if source is None else source.get(key)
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


def preparation_rows(data):
    common = [data["run_ref"], baseline_ref(data["baseline"]), data["candidate"]["candidate_ref"]]
    for row in data["items"]:
        before, after = row["before"], row["after"]
        yield (
            common
            + [
                row[field]
                for field in (
                    "batch_ref",
                    "batch_label",
                    "operation_ref",
                    "part_label",
                    "sequence",
                    "process_label",
                    "piece_id",
                )
            ]
            + (
                effort_values(before)
                + effort_values(after)
                + [_machine(side, field) for side in (before, after) for field in ("ref", "label")]
                + [_arrangement_text(side["arrangement"]) for side in (before, after)]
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


def changeover_rows(data):
    common = [data["run_ref"], baseline_ref(data["baseline"]), data["candidate"]["candidate_ref"]]
    for row in data["items"]:
        kind = row["record_kind"]
        identities = []
        for prefix in ("previous", "next"):
            item = row[prefix]
            identities += [
                row[prefix + "_operation_ref"],
                row[prefix + "_row_ref"],
                item["batch_ref"],
                item["batch_label"],
                item["process_label"],
                item["type_ref"],
                item["type_label"],
                local_time_text(row[prefix + "_start"]),
                local_time_text(row[prefix + "_end"]),
            ]
        yield (
            common
            + [
                _CHANGEOVER_RECORD_KIND_LABELS[kind],
                row["event_ref"],
                CHANGEOVER_SIDE_LABELS[row["event_side"]],
                row["machine_ref"],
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
                CHANGEOVER_METRIC_VERSION,
            ]
        )
