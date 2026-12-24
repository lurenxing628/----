"""Stage C3: the current formal plan read four ways -- the Gantt critical chain frozen at adoption, the resource load
projected by ``CMD_PROJECT``, the history catalog and trend, the file exports -- each reconciled with the plan rows."""

import csv
import io
import math
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple
from urllib.parse import urlencode

import openpyxl

from core.models.content import read_stored_json
from core.models.enums import BATCH_PRIORITY_LABELS, MERGE_MODE_LABELS, SOURCE_TYPE_LABELS
from core.models.objective import OBJECTIVE_SPECS
from core.models.workbench_resource_file import DISPLAY_NAMES
from core.models.workbench_terms import (
    ACTUAL_DELIVERY_COMPLETION_LABELS,
    ACTUAL_DELIVERY_RISK_LABELS,
    ACTUAL_WORK_STATE_LABELS,
    ADMISSION_STATUS_LABELS,
    BASELINE_KIND_LABELS,
    CANDIDATE_STATUS_LABELS,
    CHANGEOVER_SIDE_LABELS,
    COMPARISON_MODE_LABELS,
    DECISION_ARRANGEMENT_STATE_LABELS,
    DECISION_CHANGE_KIND_LABELS,
    DECISION_DIRECTION_LABELS,
    DECISION_GRAIN_LABELS,
    DELAY_DIAGNOSIS_EXPORT_HEADERS,
    DELIVERY_COMPLETION_STATE_LABELS,
    DELIVERY_ISSUE_LABELS,
    DELIVERY_RISK_LABELS,
    DISPATCH_MODE_LABELS,
    DISPATCH_RULE_LABELS,
    DUE_ISSUE_LABELS,
    DUE_STATE_LABELS,
    EFFORT_BASIS_LABELS,
    EFFORT_EVIDENCE_SOURCE_LABELS,
    EFFORT_QUANTITY_BASIS_LABELS,
    EFFORT_ROLE_LABELS,
    EFFORT_STATE_LABELS,
    METRIC_GROUP_LABELS,
    METRIC_SCOPE_LABELS,
    METRIC_SOURCE_LABELS,
    OBJECTIVE_STATUS_LABELS,
    PLAN_IMPACT_ATTRIBUTION_LABELS,
    PLAN_IMPACT_COLOR_TIER_LABELS,
    PLAN_IMPACT_REASON_LABELS,
    PREPARATION_ALLOCATION_LABELS,
    PROCESS_FLAG_LABELS,
    PROCESS_SCOPE_LABELS,
    PROCESS_STOP_REASON_LABELS,
    RECOMMENDATION_CONCLUSION_STATE_LABELS,
    RECOMMENDATION_FIXED_SOURCE_LABELS,
    RECOMMENDATION_SELECTION_SCOPE_LABELS,
    RECOMMENDATION_SELECTION_STATE_LABELS,
    RECOMMENDATION_STATE_LABELS,
    RECOMMENDATION_TYPE_LABELS,
    RESOURCE_STATE_LABELS,
    RESOURCE_VIEW_LABELS,
    RETENTION_REASON_LABELS,
    SCOPE_MEMBER_KIND_LABELS,
    SEARCH_DEPTH_TIER_LABELS,
    SEARCH_STAGE_LABELS,
    SETUP_STATE_LABELS,
    SORT_STRATEGY_LABELS,
    STRATEGY_ROLE_LABELS,
    TRADEOFF_KIND_LABELS,
)
from data.repositories.workbench_run_repo import WorkbenchRunRepository
from web.bootstrap.sample_constraint_checks import require
from web.bootstrap.sample_exports import (
    boolean_str,
    csv_cell_str,
    local_time_str,
    number_str,
    occupied_resource_str,
    resource_display_str,
    same_xlsx_cell,
    verify_exports,
    xlsx_cell_value,
)
from web.bootstrap.sample_http import BASE, SampleClient

from .report import Summary
from .site import download_with_headers

SOURCE_KINDS = ["candidate_adoption", "trial_adoption", "candidate_adoption"]
#: 决策导出 section=all 的 XLSX 工作表与次序：16 张业务表 + 指标计算方式 + 比较范围键值表。
DECISION_SHEETS = [
    "方案总览",
    "批次影响",
    "工序变化",
    "资源影响",
    "覆盖工序",
    "准备需求",
    "工种切换",
    "推荐说明",
    "工序安排",
    "剩余需求",
    "共同计算",
    "目标预算",
    "进步事件",
    "搜索阶段",
    "评价范围",
    "范围成员",
    "指标计算方式",
    "比较范围",
]
_COMMON_HEADERS = (
    "读取时间",
    "推荐方案",
    "所选方案",
    "比较模式",
    "对比基准",
    "对比基准类型",
    "范围开始",
    "范围结束",
    "资源视角",
)
_OVERVIEW_IDENTITY_HEADERS = ("对比基准", "所选方案", "推荐方案", "范围开始", "范围结束")
_OVERVIEW_KEY_HEADERS = ("候选名称", "指标")
_OVERVIEW_VALUE_HEADERS = _OVERVIEW_IDENTITY_HEADERS + (
    "搜索状态",
    "应排范围状态",
    "交付覆盖状态",
    "单位",
    "指标范围",
    "指标计算方式",
    "覆盖状态",
    "数值",
    "已知小计",
    "已知数量",
    "未知数量",
    "总数量",
    "对比基准数值",
    "差值（候选减对比基准）",
    "差值状态",
    "变化方向",
    "缺项说明",
)
_STATE_LABELS = {
    "complete": "完整",
    "partial": "部分",
    "unavailable": "缺少资料",
    "not_applicable": "本范围不适用",
}
_BASELINE_STATE_LABELS = {
    "available": "已保存",
    "absent": "排产时无正式计划",
    "selection_required": "需要选择对比基准",
}
_ATTENTION_LABELS = {"overdue": "预计超期", "deferred": "因缺料暂未安排", "unplanned": "其他未安排"}
_ARRANGEMENT_STATE_LABELS = {"arranged": "已安排", **DECISION_ARRANGEMENT_STATE_LABELS}
_EXECUTION_STATE_LABELS = {
    "unreported": "待报工",
    "started": "已开工",
    "partial": "部分完成",
    "complete": "已完工",
}
_CHANGED_FIELD_LABELS = {
    "start": "开工",
    "end": "完工",
    "machine": "设备",
    "operator": "人员",
    "supplier": "供方",
    "source": "来源",
    "status": "排产状态",
}
_EFFORT_FIELDS = (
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
    ("外协组", "external_group_id"),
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
_EFFORT_LABEL_MAPS = {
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
_RESOURCE_MEASURES = (
    ("available_hours", "可排总时长（小时）", False),
    ("occupied_hours", "班表内已占时间（小时）", False),
    ("summed_load_hours", "班内工序总工时（小时）", False),
    ("outside_calendar_hours", "非工作时段时长（小时）", False),
    ("overlap_hours", "班内冲突时长（小时）", False),
    ("utilization_ratio", "班表内占用比例（%）", True),
    ("demand_ratio", "工序合计占用比例（%）", True),
    ("peak_utilization", "单日最高占用率（%）", True),
    ("span_occupied_hours", "全部已占时间（小时）", False),
    ("span_summed_hours", "工序总工时（小时）", False),
    ("span_overlap_hours", "总冲突时长（小时）", False),
    ("overlap_span_hours", "排程冲突覆盖时长（小时）", False),
)
_CHANGEOVER_RECORD_KIND_LABELS = {
    "changeover": "工种切换",
    "arrangement_conflict": "安排重叠诊断",
}
_CHANGEOVER_CALCULATION_RULES = {
    "changeover": "同一设备上相邻两段占用的工种不同，后一段开始时间在所选范围内",
    "arrangement_conflict": "同一设备上不同工序的两段非零占用时间重叠，工种切换统计附冲突状态",
}
_SUPPORT_KIND_LABELS = {
    "batch": "批次",
    "operation": "工序",
    "resource": "资源",
    "changeover": "工种切换",
    "preparation": "准备需求",
    "collection": "明细分区",
}
_SUPPORT_TAB_LABELS = {
    "batches": "批次影响",
    "operations": "工序变化",
    "resources": "资源影响",
    "resource-days": "资源时段",
    "preparation": "准备需求",
    "changeovers": "工种切换",
    "process": "计算过程",
    "gantt": "排程甘特",
}
_SUPPORT_SIDE_LABELS = {"selected": "推荐方案", "reference": "对比基准"}
_PAGE_SIZE = 50


def _gantt(client: SampleClient, plan_ref: str, token: str, task_refs: Sequence[str]) -> Dict[str, int]:
    graph = client.get(BASE + "/plans/" + plan_ref + "/gantt-graph?" + urlencode({"snapshot_ref": token}))[
        "gantt_graph"
    ]
    nodes = {node["task_ref"] for node in graph["nodes"]}
    critical = graph["critical_task_refs"]
    require(
        graph["state"] == "available"
        and graph["nodes_complete"] is True
        and graph["node_count"] == len(graph["nodes"]) == len(nodes) == len(task_refs)
        and nodes == set(task_refs),
        "甘特图节点与正式计划工序对不上：{} / {}".format(graph["node_count"], len(task_refs)),
    )
    require(
        bool(critical)
        and set(critical) <= nodes
        and all({edge["from_task_ref"], edge["to_task_ref"]} <= nodes for edge in graph["critical_edges"]),
        "甘特关键链为空或引用了不存在的节点。",
    )
    return {"nodes": len(nodes), "critical": len(critical), "edges": len(graph["critical_edges"])}


def _capacity(client: SampleClient, plan_ref: str, token: str) -> Dict[str, Any]:
    occupancy = client.get(BASE + "/plans/" + plan_ref + "/capacity?" + urlencode({"snapshot_ref": token}))["occupancy"]
    resources: List[Mapping[str, Any]] = occupancy["resources"]
    require(
        occupancy["state"] == "available" and occupancy["segments_complete"] is True and bool(resources),
        "资源负荷读取不完整：{}".format(occupancy["state"]),
    )
    for row in resources:
        hours = [
            row[key]
            for key in (
                "arranged_hours",
                "available_hours",
                "occupied_hours",
                "available_occupied_hours",
                "overlap_hours",
                "outside_available_hours",
            )
        ]
        require(
            all(value >= 0 for value in hours) and row["available_occupied_hours"] <= row["available_hours"],
            "资源 {} 的忙时或容量为负、或占用超出可用：{}".format(row["label"], hours),
        )
        require(row["has_overlap"] is False and row["overlap_hours"] == 0, "资源 {} 有重叠负荷。".format(row["label"]))
        if row["available_hours"] > 0:
            require(
                0 <= row["utilization"] <= 1
                and math.isclose(
                    row["utilization"], row["available_occupied_hours"] / row["available_hours"], rel_tol=1e-9
                ),
                "资源 {} 的利用率不等于班内占用 / 可用：{}".format(row["label"], row["utilization"]),
            )
        else:
            require(row["utilization"] is None, "资源 {} 可用时长为 0 却给出利用率。".format(row["label"]))
    busiest = max(resources, key=lambda row: row["utilization"] or 0)
    return {"resources": len(resources), "busiest": busiest["label"], "utilization": busiest["utilization"]}


def _history(client: SampleClient, plans: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    catalog = sorted(
        client.get(BASE + "/plans?" + urlencode({"collection": "history", "size": 50}))["plans"],
        key=lambda row: row["version"],
    )
    versions = [row["version"] for row in catalog]
    require(
        versions == [1, 2, 3] and [row["plan_ref"] for row in catalog] == [plan["plan"]["plan_ref"] for plan in plans],
        f"历史目录的正式版本序列不是 [1, 2, 3]：{versions}",
    )
    require([row["is_current_official"] for row in catalog] == [False, False, True], "历史目录里当前正式计划不是 v3。")
    kinds = [
        client.get(BASE + "/plans/" + plan["plan"]["plan_ref"] + "/workspace")["provenance"]["source_kind"]
        for plan in plans
    ]
    require(kinds == SOURCE_KINDS, f"三个正式版本的来源不对：{kinds}")
    trend = client.get(BASE + "/scheduling/decision-history?" + urlencode({"timeline": "official"}))
    entries, points = trend["entries"], trend["trend"]["points"]
    by_ref = {entry["entry_ref"]: entry for entry in entries}
    require(
        trend["page"]["total"] == len(entries) == len(points) == len(by_ref) == 3
        and {point["entry_ref"] for point in points} == set(by_ref),
        "正式采用走势的条目与走势点不是同样的 3 条：{} / {} / {}".format(trend["page"], len(entries), len(points)),
    )
    trend_entries = [by_ref[point["entry_ref"]] for point in points]
    trend_versions = [entry["identity"]["plan_version"] for entry in trend_entries]
    require(trend_versions == [1, 2, 3], f"走势点没有按正式版本 1→2→3 的时间先后排列：{trend_versions}")
    for entry, plan, kind in zip(trend_entries, plans, SOURCE_KINDS):
        identity = entry["identity"]
        if kind == "trial_adoption":
            recorded = identity["scenario_ref"], identity["draft_ref"]
            adopted = plan["scenario_ref"], plan["draft_ref"]
        else:
            recorded = identity["run_ref"], identity["candidate_ref"]
            adopted = plan["run"]["run_ref"], plan["candidate"]["candidate_ref"]
        require(
            (entry["source_kind"], identity["plan_ref"], recorded) == (kind, plan["plan"]["plan_ref"], adopted),
            "走势条目 v{} 的来源身份与采用不符：{} {}".format(identity["plan_version"], entry["source_kind"], identity),
        )
    return {"versions": versions, "kinds": kinds, "trend": len(entries)}


def _candidate_identity(
    decision: Mapping[str, Any], candidate_ref: Optional[str]
) -> Tuple[Optional[str], Optional[str]]:
    if candidate_ref is None:
        return None, None
    for row in decision["data"]["candidates"]:
        if row["candidate_ref"] == candidate_ref:
            role = row["strategy_role"]
            return row["label"], None if role is None else STRATEGY_ROLE_LABELS[role]
    raise AssertionError(f"决策工作区找不到候选方案：{candidate_ref}")


def _pct(value: Optional[float]) -> Optional[float]:
    return None if value is None else (round(value * 100, 10) or 0.0)


def _norm_cell(value: Any) -> Tuple[str, Any]:
    if type(value) in (int, float):
        return ("num", float(format(value, ".16g")))
    if type(value) is bool:
        return ("bool", value)
    return (type(value).__name__, value)


def _same_value(actual: Any, expected: Any, *, fmt: str = "xlsx") -> bool:
    if fmt == "csv":
        return type(actual) is str and actual == csv_cell_str(expected)
    return same_xlsx_cell(actual, expected)


def _sheet_rows_as_dicts(rows: Sequence[Sequence[Any]], title: str) -> Tuple[List[str], List[Dict[str, Any]]]:
    require(bool(rows), f"决策 XLSX 的“{title}”缺少表头行。")
    raw_header = rows[0]
    require(
        all(type(cell) is str and bool(cell) for cell in raw_header),
        f"决策 XLSX 的“{title}”表头含非法或空列名：{list(raw_header)}",
    )
    header = list(raw_header)
    require(len(set(header)) == len(header), f"决策 XLSX 的“{title}”表头存在重复列：{header}")
    body: List[Dict[str, Any]] = []
    for index, row in enumerate(rows[1:], 2):
        require(
            len(row) == len(header),
            f"决策 XLSX 的“{title}”第 {index} 行列数与表头不符：{len(row)} != {len(header)}",
        )
        body.append(dict(zip(header, row)))
    return header, body


def _check_keyed_table(
    title: str,
    header: Sequence[str],
    actual_rows: Sequence[Mapping[str, Any]],
    *,
    key_columns: Tuple[str, ...],
    value_columns: Tuple[str, ...],
    expected_by_key: Mapping[Tuple[Any, ...], Tuple[Any, ...]],
    fmt: str = "xlsx",
) -> int:
    required = key_columns + value_columns
    require(len(set(required)) == len(required), f"核对器声明重复列：{title}")
    missing = [col for col in required if col not in header]
    extra = [col for col in header if col not in required]
    require(
        not missing and not extra,
        f"决策文件“{title}”表头与声明核对列不完全一致：缺少={missing} 多余={extra}",
    )
    seen: Dict[Tuple[Any, ...], Mapping[str, Any]] = {}
    for row in actual_rows:
        key = (
            tuple(row[col] for col in key_columns)
            if fmt == "csv"
            else tuple(_norm_cell(row[col]) for col in key_columns)
        )
        require(key not in seen, f"决策文件“{title}”存在重复业务键：{key}")
        seen[key] = row
    norm_expected = {}
    for key, vals in expected_by_key.items():
        require(
            len(key) == len(key_columns) and len(vals) == len(value_columns),
            f"决策文件“{title}”期望元组长度与声明列数不符：键 {len(key)}/{len(key_columns)} 值 {len(vals)}/{len(value_columns)}",
        )
        norm_key = (
            tuple(csv_cell_str(part) for part in key) if fmt == "csv" else tuple(_norm_cell(part) for part in key)
        )
        norm_expected[norm_key] = vals
    require(
        seen.keys() == norm_expected.keys(),
        f"决策文件“{title}”业务键集合与独立事实不一致：实际 {len(seen)} 条 / 应 {len(norm_expected)} 条",
    )
    for key, exp_vals in norm_expected.items():
        actual = seen[key]
        for col, exp in zip(value_columns, exp_vals):
            got = actual[col]
            require(
                _same_value(got, exp, fmt=fmt),
                f"决策文件“{title}”在键 {key} 的“{col}”不一致：{got!r} != {exp!r}",
            )
    return len(actual_rows)


def _check_multiset_table(
    title: str,
    header: Sequence[str],
    actual_rows: Sequence[Mapping[str, Any]],
    *,
    columns: Tuple[str, ...],
    expected_tuples: Iterable[Tuple[Any, ...]],
) -> int:
    require(len(set(columns)) == len(columns), f"核对器声明重复列：{title}")
    missing = [col for col in columns if col not in header]
    extra = [col for col in header if col not in columns]
    require(
        not missing and not extra,
        f"决策 XLSX 的“{title}”表头与声明核对列不完全一致：缺少={missing} 多余={extra}",
    )
    expected_list = list(expected_tuples)
    for item in expected_list:
        require(
            len(item) == len(columns),
            f"决策 XLSX 的“{title}”期望元组长度与声明列数不符：{len(item)} != {len(columns)}",
        )
    actual_counter = Counter(tuple(_norm_cell(row[col]) for col in columns) for row in actual_rows)
    expected_counter = Counter(tuple(_norm_cell(val) for val in item) for item in expected_list)
    if actual_counter != expected_counter:
        extra_rows = list((actual_counter - expected_counter).elements())[:3]
        lacking_rows = list((expected_counter - actual_counter).elements())[:3]
        require(
            False,
            f"决策 XLSX 的“{title}”行多重集与独立事实不一致：实际 {len(actual_rows)} 行 / 应 {len(expected_list)} 行；多余样例={extra_rows}；缺失样例={lacking_rows}",
        )
    return len(actual_rows)


def _messages_text(messages: Sequence[str]) -> str:
    return "；".join(messages) or "无"


def _issue_text(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, dict):
        return value["message"]
    return _messages_text([item["message"] for item in value])


def _code_issue_text(codes: Sequence[str], labels: Mapping[str, str]) -> str:
    return _messages_text([labels[code] for code in codes])


def _detail_text(entries: Sequence[Sequence[Tuple[str, str]]], *, empty: str = "无") -> str:
    return "；".join(" · ".join(f"{label}：{text}" for label, text in entry) for entry in entries) or empty


def _diagnosis_cells(diagnosis: Optional[Mapping[str, Any]]) -> Tuple[str, str, str, str]:
    if diagnosis is None:
        return ("", "", "", "")
    return (
        diagnosis["summary"],
        diagnosis["explanation"],
        diagnosis["gap_text"],
        diagnosis["suggestion"],
    )


def _independent_external_group_labels(
    entries: Iterable[Tuple[str, Optional[str], Optional[str], int]],
) -> Dict[Tuple[str, str, Optional[str]], str]:
    """Independently compute readable merged-external group labels from raw ``external_group_id`` tuples."""
    first_seq: Dict[Tuple[str, str, Optional[str]], int] = {}
    for batch_id, group_ref, piece_id, seq in entries:
        if group_ref is None:
            continue
        key = (batch_id, group_ref, piece_id)
        if key not in first_seq or seq < first_seq[key]:
            first_seq[key] = seq
    by_scope: Dict[Tuple[str, Optional[str]], List[Tuple[int, str]]] = defaultdict(list)
    for (batch_id, group_ref, piece_id), seq in first_seq.items():
        by_scope[(batch_id, piece_id)].append((seq, group_ref))
    labels: Dict[Tuple[str, str, Optional[str]], str] = {}
    for (batch_id, piece_id), members in by_scope.items():
        members.sort()
        prefix = f"{batch_id} · 分件 {piece_id}" if piece_id is not None and piece_id != "" else batch_id
        for index, (_seq, group_ref) in enumerate(members, 1):
            labels[(batch_id, group_ref, piece_id)] = f"{prefix} · 外协组 {index}"
    return labels


def _effort_cells(
    side: Mapping[str, Any],
    *,
    batch_id: str,
    piece_id: Optional[str],
    group_labels: Mapping[Tuple[str, str, Optional[str]], str],
    formal: bool,
) -> List[Any]:
    expected_group = (
        None if side["external_group_id"] is None else group_labels[(batch_id, side["external_group_id"], piece_id)]
    )
    require(
        "external_group_label" in side and side["external_group_label"] == expected_group,
        f"HTTP 工时 DTO 的 external_group_label 与独立外协组编号不一致：{side.get('external_group_label')!r} != {expected_group!r}",
    )
    cells: List[Any] = []
    for _label, field in _EFFORT_FIELDS:
        group, _, key = field.partition(".")
        if group == "evidence_source":
            source = side["evidence_source"]
            if source is None:
                raw = None
            elif key == "kind":
                raw = source["kind"]
            else:
                raw = source["version"] if formal else None
        else:
            raw = side[group][key] if key else side[group]
        if field in ("data_gaps", "standard.reason"):
            cells.append(_issue_text(raw))
        elif field == "external_group_id":
            cells.append(expected_group)
        elif field in _EFFORT_LABEL_MAPS and raw is not None:
            cells.append(_EFFORT_LABEL_MAPS[field][raw])
        else:
            cells.append(raw)
    return cells


_OCCUPIED_SEGMENT_ROLE_TITLES = {
    "planned": ("计划段开始", "计划段结束"),
    "actual": ("实占开始", "实占结束"),
}


def _arrangement_text(arrangement: Optional[Mapping[str, Any]], codes: Mapping[str, str]) -> str:
    if arrangement is None:
        return "无"
    entries: List[Sequence[Tuple[str, str]]] = [
        (
            ("开始", local_time_str(arrangement["start"]) or ""),
            ("结束", local_time_str(arrangement["end"]) or ""),
            ("设备", resource_display_str(arrangement["machine"], codes) or "未记录"),
            ("人员", resource_display_str(arrangement["operator"], codes) or "未记录"),
            ("来源", SOURCE_TYPE_LABELS[arrangement["source"]]),
        )
    ]
    for segment in arrangement["occupied_segments"]:
        start_title, end_title = _OCCUPIED_SEGMENT_ROLE_TITLES[segment["role"]]
        entries.append(
            (
                (start_title, local_time_str(segment["start"]) or ""),
                (end_title, local_time_str(segment["end"]) or ""),
                ("设备", resource_display_str(segment["machine"], codes) or "未记录"),
                ("人员", resource_display_str(segment["operator"], codes) or "未记录"),
            )
        )
    return _detail_text(entries)


def _overview_expected(
    decision: Mapping[str, Any],
    *,
    selected_label: Optional[str],
    recommended_label: Optional[str],
) -> Dict[Tuple[Any, ...], Tuple[Any, ...]]:
    data = decision["data"]
    scope, baseline = data["scope"], data["baseline"]
    common = (
        baseline["label"],
        selected_label,
        recommended_label,
        local_time_str(scope["range_start"]),
        local_time_str(scope["range_end"]),
    )
    expected: Dict[Tuple[Any, ...], Tuple[Any, ...]] = {}
    for candidate in data["candidates"]:
        cov = candidate["coverage"]
        cand_meta = (
            CANDIDATE_STATUS_LABELS[candidate["status"]],
            _STATE_LABELS[cov["schedulable"]["state"]],
            _STATE_LABELS[cov["delivery"]["state"]],
        )
        for metric_def in data["metric_definitions"]:
            key = metric_def["key"]
            is_pct = metric_def["unit"] == "%"
            metric = candidate["metrics"][key]
            delta = candidate["deltas"][key]
            reasons = dict.fromkeys(
                reason["message"] for reason in (metric["reason"], delta.get("reason")) if reason is not None
            )
            expected[(candidate["label"], metric_def["label"])] = (
                *common,
                *cand_meta,
                metric_def["unit"],
                METRIC_SCOPE_LABELS[metric["scope"]],
                METRIC_SOURCE_LABELS[metric_def["source"]],
                _STATE_LABELS[metric["state"]],
                _pct(metric["value"]) if is_pct else metric["value"],
                _pct(metric["known_subtotal"]) if is_pct else metric["known_subtotal"],
                metric["known_count"],
                metric["unknown_count"],
                metric["total_count"],
                _pct(delta["reference_value"]) if is_pct else delta["reference_value"],
                _pct(delta["value"]) if is_pct else delta["value"],
                RECOMMENDATION_STATE_LABELS[delta["state"]],
                _delta_direction_text(delta),
                "；".join(reasons) if reasons else None,
            )
    return expected


def _overview(
    rows: Sequence[Sequence[Any]],
    *,
    expected: Mapping[Tuple[Any, ...], Tuple[Any, ...]],
    label: str,
    fmt: str,
) -> int:
    header, body = _sheet_rows_as_dicts(rows, label)
    return _check_keyed_table(
        label,
        header,
        body,
        key_columns=_OVERVIEW_KEY_HEADERS,
        value_columns=_OVERVIEW_VALUE_HEADERS,
        expected_by_key=expected,
        fmt=fmt,
    )


def _decision_sheets(xlsx: bytes) -> Dict[str, List[Tuple[Any, ...]]]:
    workbook = openpyxl.load_workbook(io.BytesIO(xlsx), read_only=True, data_only=False)
    try:
        require(workbook.sheetnames == DECISION_SHEETS, f"决策 XLSX 的工作表不是完整的 18 张：{workbook.sheetnames}")
        sheets = {}
        for title in workbook.sheetnames:
            sheet = workbook[title]
            raw_rows = [tuple(xlsx_cell_value(cell) for cell in row) for row in sheet.iter_rows(values_only=False)]
            if title == "比较范围":
                sheets[title] = [row + (None,) if len(row) == 1 else row for row in raw_rows]
            elif raw_rows:
                width = len(raw_rows[0])
                sheets[title] = [row + (None,) * (width - len(row)) if len(row) < width else row for row in raw_rows]
            else:
                sheets[title] = raw_rows
        return sheets
    finally:
        workbook.close()


def _fetch_paged(
    client: SampleClient,
    url_base: str,
    params: Mapping[str, Any],
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Independent first read on page 1 (no snapshot_ref), then same-filter continuation pages bound to page 1's token."""
    base_params = {key: value for key, value in params.items() if value is not None}
    first_doc = client.document(url_base + "?" + urlencode({**base_params, "page": 1, "size": _PAGE_SIZE}))
    page_token = first_doc["meta"]["snapshot_ref"]
    first_data = dict(first_doc["data"])
    items = list(first_data["items"])
    if "resource_business_codes" in first_data:
        merged_codes = dict(first_data["resource_business_codes"])
        first_data["resource_business_codes"] = merged_codes
    else:
        merged_codes = None
    page_info = first_data["page"]
    page = 1
    while page_info["has_more"]:
        page += 1
        next_doc = client.document(
            url_base + "?" + urlencode({**base_params, "page": page, "size": _PAGE_SIZE, "snapshot_ref": page_token})
        )
        require(
            next_doc["meta"]["snapshot_ref"] == page_token,
            f"分页续票响应返回了不同的 snapshot_ref：{url_base} 第 {page} 页",
        )
        next_data = next_doc["data"]
        items.extend(next_data["items"])
        if merged_codes is not None and "resource_business_codes" in next_data:
            merged_codes.update(next_data["resource_business_codes"])
        page_info = next_data["page"]
    require(
        len(items) == page_info["total"],
        f"分页汇总条数与 page.total 不符：{url_base} 实际 {len(items)} != {page_info['total']}",
    )
    return items, first_data


def _delivery_completion(side: Mapping[str, Any], available: bool) -> Tuple[str, bool]:
    if not available:
        return DECISION_ARRANGEMENT_STATE_LABELS["unavailable"], False
    source = side["delivery_source"]
    if source in ACTUAL_DELIVERY_COMPLETION_LABELS:
        return ACTUAL_DELIVERY_COMPLETION_LABELS[source], source == "completed_actual"
    return DELIVERY_COMPLETION_STATE_LABELS[side["completion_state"]], side["completion_state"] == "complete"


def _delivery_risk_text(side: Mapping[str, Any], available: bool) -> str:
    if not available:
        return DECISION_ARRANGEMENT_STATE_LABELS["unavailable"]
    risk = side["risk"]
    if side["delivery_source"] in ACTUAL_DELIVERY_COMPLETION_LABELS and risk in ACTUAL_DELIVERY_RISK_LABELS:
        return ACTUAL_DELIVERY_RISK_LABELS[risk]
    return DELIVERY_RISK_LABELS[risk]


def _delivery_finish_text(side: Mapping[str, Any]) -> Optional[str]:
    finish = local_time_str(side["planned_finish"])
    if finish and side["delivery_source"] in ACTUAL_DELIVERY_COMPLETION_LABELS:
        return "报工确认完工：" + finish
    return finish


def _direction_name(name: str) -> str:
    return OBJECTIVE_SPECS[name].process_label


def _delta_direction_text(delta: Mapping[str, Any]) -> str:
    if delta["state"] == "not_applicable":
        return RECOMMENDATION_STATE_LABELS["not_applicable"]
    if delta["value"] is None:
        return "完整差值待确认"
    return DECISION_DIRECTION_LABELS[delta["direction"]]


def _dispatch_rule_text(token: Optional[str]) -> str:
    if token is None:
        return "无"
    rule, _, horizon = token.partition(":k=")
    return DISPATCH_RULE_LABELS[rule] + (f"（交期视野 {horizon}）" if horizon else "")


def _candidate_sources_text(candidates: Sequence[Mapping[str, Any]]) -> str:
    entries: List[List[Tuple[str, str]]] = []
    for cand in candidates:
        origin = cand["origin"]
        rep_names = "、".join(_direction_name(name) for name in cand["representative_objectives"]) or "无"
        entries.append(
            [
                ("候选名称", cand["label"]),
                ("状态", CANDIDATE_STATUS_LABELS[cand["status"]]),
                ("代表方向", rep_names),
                ("首次发现序号", number_str(cand["first_found_seq"])),
                ("来源方向", _direction_name(origin["search_objective"])),
                ("来源阶段", SEARCH_STAGE_LABELS[origin["phase"]]),
                ("生成规则", SORT_STRATEGY_LABELS[origin["strategy"]]),
                ("派工方式", DISPATCH_MODE_LABELS[origin["dispatch_mode"]]),
                ("派工规则", _dispatch_rule_text(origin["dispatch_rule"])),
            ]
        )
    return _detail_text(entries)


def _read_db_process_and_op_labels(
    database: Path,
    run_ref: str,
    selected_candidate_ref: str,
    extra_op_refs: Set[str],
) -> Tuple[List[Tuple[Any, ...]], List[Tuple[Any, ...]], Dict[str, Dict[str, Any]]]:
    """Independently read saved process scopes and operation catalog labels from the out-of-repo DB (mode=ro)."""
    uri = f"file:{database}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        repo = WorkbenchRunRepository(conn)
        model = repo.decision_read_model(run_ref, ("process",))
        require(model is not None and model["process_json"] is not None, f"只读库缺少决策过程模型：{run_ref}")
        assert model is not None
        process = read_stored_json(model["process_json"], dict)
        scopes = process["scopes"]
        scope_op_refs = {ref for scope in scopes.values() for ref in scope["scheduled_operation_refs"]}
        wanted_refs = scope_op_refs | extra_op_refs
        op_labels = repo.operation_catalog_labels(run_ref, wanted_refs) if wanted_refs else {}
        require(
            set(op_labels.keys()) == wanted_refs,
            f"只读库工序目录缺少成员标签：{len(op_labels)} / {len(wanted_refs)}",
        )
        batch_labels = repo.side_batch_labels(run_ref, selected_candidate_ref)

    scope_rows: List[Tuple[Any, ...]] = []
    member_rows: List[Tuple[Any, ...]] = []
    for scope_ref, scope in scopes.items():
        scope_rows.append(
            (
                scope_ref,
                PROCESS_SCOPE_LABELS[scope["objective_scope"]],
                boolean_str(scope["components_known"]),
                boolean_str(scope["is_complete"]),
                len(scope["scheduled_operation_refs"]),
                len(scope["complete_batch_refs"]),
            )
        )
        for index, member in enumerate(scope["scheduled_operation_refs"], 1):
            label = op_labels[member]
            member_rows.append(
                (
                    scope_ref,
                    SCOPE_MEMBER_KIND_LABELS["scheduled_operation"],
                    index,
                    label["batch_label"],
                    label["sequence"],
                    label["process_label"],
                    label["piece_id"],
                )
            )
        for index, member in enumerate(scope["complete_batch_refs"], 1):
            member_rows.append(
                (
                    scope_ref,
                    SCOPE_MEMBER_KIND_LABELS["complete_batch"],
                    index,
                    batch_labels[member],
                    None,
                    None,
                    None,
                )
            )
    extra_labels = {ref: op_labels[ref] for ref in extra_op_refs}
    return scope_rows, member_rows, extra_labels


def _collect_decision_facts(
    client: SampleClient,
    run_ref: str,
    decision: Mapping[str, Any],
    database: Path,
    preflight_tasks: Sequence[Mapping[str, Any]],
) -> Dict[str, Any]:
    """Gather independent facts via per-tab HTTP independent first reads + continuation pages and read-only DB."""
    base = BASE + "/scheduling/runs/" + run_ref + "/decision"
    data = decision["data"]
    selected_ref = data["scope"]["selected_candidate_ref"]
    require(selected_ref is not None, "决策工作区缺少默认所选候选方案。")
    selected_params = {"selected_candidate_ref": selected_ref}

    batches, batches_head = _fetch_paged(client, base + "/batches", selected_params)
    operations, operations_head = _fetch_paged(client, base + "/operations", selected_params)
    machines, machines_head = _fetch_paged(client, base + "/resources", {**selected_params, "resource_kind": "machine"})
    operators, operators_head = _fetch_paged(
        client, base + "/resources", {**selected_params, "resource_kind": "operator"}
    )
    require(
        machines_head["coverage"] == operators_head["coverage"],
        "设备与人员资源接口返回的覆盖口径不一致。",
    )
    preparation, preparation_head = _fetch_paged(client, base + "/preparation", selected_params)
    changeovers, changeovers_head = _fetch_paged(client, base + "/changeovers", selected_params)

    batches_by_candidate: Dict[str, List[Dict[str, Any]]] = {}
    completion_by_candidate: Dict[str, List[Dict[str, Any]]] = {}
    remaining_by_candidate: Dict[str, List[Dict[str, Any]]] = {}
    for cand in data["candidates"]:
        cand_ref = cand["candidate_ref"]
        cand_label = cand["label"]
        if cand_ref == selected_ref:
            batches_by_candidate[cand_ref] = batches
        else:
            cand_batches, _ = _fetch_paged(client, base + "/batches", {"selected_candidate_ref": cand_ref})
            batches_by_candidate[cand_ref] = cand_batches
        comp_items, _ = _fetch_paged(client, base + "/completion-batches", {"selected_candidate_ref": cand_ref})
        completion_by_candidate[cand_label] = comp_items
        rem_items, _ = _fetch_paged(
            client,
            base + "/preparation",
            {"selected_candidate_ref": cand_ref, "work_scope": "remaining"},
        )
        remaining_by_candidate[cand_label] = rem_items

    first_process_events, first_process_head = _fetch_paged(client, base + "/process", {})
    process_by_objective: Dict[str, Tuple[List[Dict[str, Any]], Dict[str, Any]]] = {}
    first_obj = first_process_head["selected_objective"]["name"]
    process_by_objective[first_obj] = (first_process_events, first_process_head)
    for obj in first_process_head["objectives"]:
        obj_name = obj["name"]
        if obj_name not in process_by_objective:
            process_by_objective[obj_name] = _fetch_paged(client, base + "/process", {"objective": obj_name})

    op_refs_present = {row["operation_ref"] for row in operations}
    missing_formal_refs = {
        arr["operation_ref"]
        for side_key in ("before", "after")
        for arr in machines_head["coverage"][side_key]["missing_formal_arrangements"]
        if arr["operation_ref"] not in op_refs_present
    }
    scope_rows, member_rows, extra_op_labels = _read_db_process_and_op_labels(
        database, run_ref, selected_ref, missing_formal_refs
    )
    return {
        "batches": batches,
        "batches_head": batches_head,
        "batches_by_candidate": batches_by_candidate,
        "operations": operations,
        "operations_head": operations_head,
        "resources": machines + operators,
        "resources_heads": {"machine": machines_head, "operator": operators_head},
        "preparation": preparation,
        "preparation_head": preparation_head,
        "changeovers": changeovers,
        "changeovers_head": changeovers_head,
        "completion_by_candidate": completion_by_candidate,
        "remaining_by_candidate": remaining_by_candidate,
        "process_head": first_process_head,
        "process_by_objective": process_by_objective,
        "db_scopes": scope_rows,
        "db_scope_members": member_rows,
        "extra_op_labels": extra_op_labels,
        "preflight_tasks": list(preflight_tasks),
    }


def _common_identity_values(
    decision: Mapping[str, Any],
    *,
    selected_label: Optional[str],
    recommended_label: Optional[str],
) -> Tuple[Any, ...]:
    data = decision["data"]
    scope, baseline = data["scope"], data["baseline"]
    return (
        local_time_str(decision["meta"]["as_of"]),
        recommended_label,
        selected_label,
        COMPARISON_MODE_LABELS[scope["comparison_mode"]],
        baseline["label"],
        BASELINE_KIND_LABELS[baseline["kind"]],
        local_time_str(scope["range_start"]),
        local_time_str(scope["range_end"]),
        RESOURCE_VIEW_LABELS[scope["resource_view"]],
    )


def _compute_completion_groups(
    candidates: Sequence[Mapping[str, Any]],
    batches_by_candidate: Mapping[str, Sequence[Mapping[str, Any]]],
) -> Dict[str, int]:
    groups: Dict[Tuple[str, ...], List[str]] = {}
    for cand in candidates:
        cand_ref = cand["candidate_ref"]
        complete_refs = tuple(
            sorted(
                row["batch_ref"]
                for row in batches_by_candidate[cand_ref]
                if _delivery_completion(row["after"], True)[1]
            )
        )
        groups.setdefault(complete_refs, []).append(cand_ref)
    ordered = sorted((list(refs), sorted(cands)) for refs, cands in groups.items())
    return {cand_ref: index for index, (_refs, cands) in enumerate(ordered, 1) for cand_ref in cands}


def _verify_batches_sheet(
    sheets: Mapping[str, List[Tuple[Any, ...]]],
    facts: Mapping[str, Any],
    *,
    baseline_available: bool,
) -> int:
    header, rows = _sheet_rows_as_dicts(sheets["批次影响"], "批次影响")
    expected: Dict[Tuple[Any, ...], Tuple[Any, ...]] = {}
    for row in facts["batches"]:
        before, after = row["before"], row["after"]
        due_issue = row["due_issue"]
        expected[(row["batch_id"],)] = (
            row["part_no"],
            row["part_label"],
            row["quantity"],
            BATCH_PRIORITY_LABELS[row["priority"]],
            row["due_date"],
            DUE_STATE_LABELS[row["due_state"]],
            "无" if due_issue is None else DUE_ISSUE_LABELS[due_issue],
            _delivery_completion(before, baseline_available)[0],
            _delivery_completion(after, True)[0],
            _delivery_risk_text(before, baseline_available),
            _delivery_risk_text(after, True),
            _delivery_finish_text(before),
            _delivery_finish_text(after),
            local_time_str(before["partial_planned_finish"]),
            local_time_str(after["partial_planned_finish"]),
            row["finish_delta_hours"],
            before["delay_hours"],
            after["delay_hours"],
            row["delay_delta_hours"],
            "、".join(DECISION_CHANGE_KIND_LABELS[kind] for kind in row["change_kinds"]),
            after["operation_count"],
            before["scheduled_operation_count"],
            after["scheduled_operation_count"],
            before["unscheduled_operation_count"],
            after["unscheduled_operation_count"],
            before["deferred_operation_count"],
            after["deferred_operation_count"],
            before["ordinary_unscheduled_operation_count"],
            after["ordinary_unscheduled_operation_count"],
            _code_issue_text(before["issues"], DELIVERY_ISSUE_LABELS),
            _code_issue_text(after["issues"], DELIVERY_ISSUE_LABELS),
            "、".join(_ATTENTION_LABELS[kind] for kind in row["attention_kinds"]) or None,
            row["operation_change_count"],
            row["operation_unknown_count"],
            _STATE_LABELS[row["operation_changes_state"]],
            PLAN_IMPACT_COLOR_TIER_LABELS[row["color_tier"]],
            row["slack_hours"],
            row["machine_change_count"],
            boolean_str(row["is_pinned"]),
            boolean_str(row["still_overdue"]),
            boolean_str(row["due_date_changed"]),
            "" if row["attribution_kind"] is None else PLAN_IMPACT_ATTRIBUTION_LABELS[row["attribution_kind"]],
            None if row["reason_code"] is None else PLAN_IMPACT_REASON_LABELS[row["reason_code"]],
            *_diagnosis_cells(after["delay_diagnosis"]),
        )
    value_columns = (
        "零件编号",
        "零件名称",
        "数量",
        "优先级",
        "交期",
        "交期状态",
        "交期缺项",
        "对比基准工序安排",
        "所选工序安排",
        "对比基准交付状态",
        "所选交付状态",
        "对比基准预计完工",
        "所选预计完工",
        "对比基准已排部分预计结束",
        "所选已排部分预计结束",
        "结束变化（小时）",
        "对比基准超期（小时）",
        "所选超期（小时）",
        "超期变化（小时）",
        "变化类型",
        "工序总数",
        "对比基准已排工序数",
        "所选已排工序数",
        "对比基准未排工序数",
        "所选未排工序数",
        "对比基准缺料未安排工序数",
        "所选缺料未安排工序数",
        "对比基准其他未安排工序数",
        "所选其他未安排工序数",
        "对比基准缺项",
        "所选缺项",
        "当前待处理类别",
        "已确认变化工序数",
        "变化待确认工序数",
        "工序变化覆盖状态",
        "影响档位",
        "距交期余量（小时）",
        "换设备工序数",
        "是否钉死",
        "仍超期",
        "交期已改",
        "差值归因",
        "调整原因",
    ) + DELAY_DIAGNOSIS_EXPORT_HEADERS
    return _check_keyed_table(
        "批次影响",
        header,
        rows,
        key_columns=("批次号",),
        value_columns=value_columns,
        expected_by_key=expected,
    )


def _segment_cells(
    segment: Optional[Mapping[str, Any]],
) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str]]:
    if segment is None:
        return None, None, None, None
    return (
        local_time_str(segment["start"]),
        local_time_str(segment["end"]),
        SOURCE_TYPE_LABELS[segment["source"]],
        _issue_text(segment["data_gaps"]),
    )


def _retention_text(reason: Optional[str]) -> Optional[str]:
    return None if reason is None else RETENTION_REASON_LABELS[reason]


def _verify_operations_sheet(
    sheets: Mapping[str, List[Tuple[Any, ...]]],
    facts: Mapping[str, Any],
    group_labels: Mapping[Tuple[str, str, Optional[str]], str],
    *,
    official_before: bool,
) -> int:
    header, rows = _sheet_rows_as_dicts(sheets["工序变化"], "工序变化")
    codes = facts["operations_head"]["resource_business_codes"]
    runtime_headers = tuple(
        f"{side}所需工时：{label}" for side in ("对比基准", "所选") for label, _field in _EFFORT_FIELDS
    )
    expected: Dict[Tuple[Any, ...], Tuple[Any, ...]] = {}
    for row in facts["operations"]:
        b_start, b_end, b_source, b_gaps = _segment_cells(row["before"])
        a_start, a_end, a_source, a_gaps = _segment_cells(row["after"])
        effort, constraints = row["effort"], row["constraints"]
        batch_id, piece_id = row["batch_label"], row["piece_id"]
        expected[(batch_id, row["sequence"], row["process_label"], piece_id)] = (
            row["part_label"],
            row["quantity"],
            b_start,
            a_start,
            row["start_delta_hours"],
            b_end,
            a_end,
            row["end_delta_hours"],
            occupied_resource_str(row["before"], "machine", codes),
            occupied_resource_str(row["after"], "machine", codes),
            boolean_str(row["machine_changed"]),
            occupied_resource_str(row["before"], "operator", codes),
            occupied_resource_str(row["after"], "operator", codes),
            boolean_str(row["operator_changed"]),
            b_source,
            a_source,
            boolean_str(row["source_changed"]),
            "、".join(DECISION_CHANGE_KIND_LABELS[kind] for kind in row["change_kinds"]),
            effort["setup_standard_hours"],
            effort["unit_standard_hours"],
            effort["target_quantity"],
            effort["remaining_quantity"],
            effort["standard_total_hours"],
            "归档工序标准×归档执行目标量",
            EFFORT_STATE_LABELS[effort["state"]],
            boolean_str(constraints["protected_at_admission"]),
            _retention_text(constraints["reference_retention_reason"]),
            _retention_text(constraints["selected_retention_reason"]),
            _EXECUTION_STATE_LABELS[constraints["execution_state"]],
            constraints["known_completed_quantity"],
            local_time_str(constraints["first_actual_start"]),
            local_time_str(constraints["confirmed_finish"]),
            b_gaps,
            a_gaps,
            *_effort_cells(
                row["runtime_effort"]["before"],
                batch_id=batch_id,
                piece_id=piece_id,
                group_labels=group_labels,
                formal=official_before,
            ),
            *_effort_cells(
                row["runtime_effort"]["after"],
                batch_id=batch_id,
                piece_id=piece_id,
                group_labels=group_labels,
                formal=False,
            ),
            _ARRANGEMENT_STATE_LABELS[row["before_state"]["status"]],
            _ARRANGEMENT_STATE_LABELS[row["after_state"]["status"]],
            boolean_str(row["status_changed"]),
            _issue_text(row["before_state"]["reason"]),
            _issue_text(row["after_state"]["reason"]),
            "、".join(_CHANGED_FIELD_LABELS[field] for field in row["changed_fields"]) or None,
            occupied_resource_str(row["before"], "supplier", codes),
            occupied_resource_str(row["after"], "supplier", codes),
            boolean_str(row["supplier_changed"]),
        )
    value_columns = (
        (
            "零件名称",
            "数量",
            "对比基准开始",
            "所选开始",
            "开始变化（小时）",
            "对比基准结束",
            "所选结束",
            "结束变化（小时）",
            "对比基准设备",
            "所选设备",
            "设备变化",
            "对比基准人员",
            "所选人员",
            "人员变化",
            "对比基准来源",
            "所选来源",
            "来源变化",
            "变化类型",
            "标准准备工时",
            "标准单件工时",
            "执行目标量",
            "剩余数量",
            "标准总工时",
            "工时计算方式",
            "工时状态",
            "排产时保护",
            "对比基准保留原因",
            "所选保留原因",
            "排产时执行状态",
            "排产时已完数量",
            "排产时首次实开",
            "排产时确认完工",
            "对比基准缺项",
            "所选缺项",
        )
        + runtime_headers
        + (
            "对比基准排产状态",
            "所选排产状态",
            "排产状态变化",
            "对比基准未排说明",
            "所选未排说明",
            "已确认变化项",
            "对比基准供方",
            "所选供方",
            "供方变化",
        )
    )
    return _check_keyed_table(
        "工序变化",
        header,
        rows,
        key_columns=("批次号", "工序号", "工序名称", "分件编号"),
        value_columns=value_columns,
        expected_by_key=expected,
    )


def _verify_resources_sheet(
    sheets: Mapping[str, List[Tuple[Any, ...]]],
    facts: Mapping[str, Any],
) -> int:
    header, rows = _sheet_rows_as_dicts(sheets["资源影响"], "资源影响")
    res_codes = {
        **facts["resources_heads"]["machine"]["resource_business_codes"],
        **facts["resources_heads"]["operator"]["resource_business_codes"],
    }
    measure_headers = tuple(
        prefix + label for _field, label, _ratio in _RESOURCE_MEASURES for prefix in ("对比基准", "所选", "变化")
    )
    expected: Dict[Tuple[Any, ...], Tuple[Any, ...]] = {}
    for row in facts["resources"]:
        kind = row["resource_kind"]
        head = facts["resources_heads"][kind]
        scope, filters, pressure_scope = head["scope"], head["filters"], head["pressure_scope"]
        cov = head["coverage"]["after"]
        before, after, delta = row["before"], row["after"], row["deltas"]
        filtered = row["filter_summary"]
        code = res_codes[row["resource_ref"]]
        require(bool(code), f"资源影响缺少业务编码：{row}")
        measure_vals: List[Any] = []
        for field, _label, is_ratio in _RESOURCE_MEASURES:
            for val in (before[field], after[field], delta[field]):
                measure_vals.append(_pct(val) if is_ratio and val is not None else val)
        formal_vals = (
            (None, None, "不适用", None)
            if cov["formal_state"] == "absent"
            else (
                cov["formal_operation_count"],
                cov["covered_formal_operation_count"],
                boolean_str(cov["formal_coverage_complete"]),
                cov["missing_formal_operation_count"],
            )
        )
        high_periods = (
            "；".join(
                f"{local_time_str(period['start'])} / {local_time_str(period['end'])}"
                for period in filtered["high_pressure_periods"]
            )
            or None
        )
        expected[(DISPLAY_NAMES[kind], code, row["label"])] = (
            RESOURCE_VIEW_LABELS[scope["resource_view"]],
            local_time_str(scope["range_start"]),
            local_time_str(scope["range_end"]),
            DECISION_GRAIN_LABELS[filters["grain"]],
            _pct(filters["pressure_threshold"]),
            local_time_str(pressure_scope["start"]),
            local_time_str(pressure_scope["end"]),
            *measure_vals,
            RESOURCE_STATE_LABELS[before["state"]],
            RESOURCE_STATE_LABELS[after["state"]],
            boolean_str(before["high_pressure"]),
            boolean_str(after["high_pressure"]),
            boolean_str(before["off_shift_actual_work"]),
            boolean_str(after["off_shift_actual_work"]),
            boolean_str(before["zero_capacity_reservation"]),
            boolean_str(after["zero_capacity_reservation"]),
            boolean_str(before["conflict"]),
            boolean_str(after["conflict"]),
            before["unknown_days"],
            after["unknown_days"],
            before["zero_capacity_days"],
            after["zero_capacity_days"],
            before["task_count"],
            after["task_count"],
            before["operation_count"],
            after["operation_count"],
            before["known_available_hours"],
            after["known_available_hours"],
            before["known_occupied_hours"],
            after["known_occupied_hours"],
            before["known_summed_load_hours"],
            after["known_summed_load_hours"],
            _issue_text(before["issues"]),
            _issue_text(after["issues"]),
            before["high_pressure_period_count"],
            after["high_pressure_period_count"],
            before["demand_overload_period_count"],
            after["demand_overload_period_count"],
            _STATE_LABELS[before["calendar_state"]],
            _STATE_LABELS[after["calendar_state"]],
            ACTUAL_WORK_STATE_LABELS[before["actual_work_state"]],
            ACTUAL_WORK_STATE_LABELS[after["actual_work_state"]],
            "安排与非工作时段的交集（含计划保留与已保存班外报工）",
            "归档可排时段内超出资源同时看机上限的计划工序冲突（不含纯历史并行）",
            *formal_vals,
            cov["unplanned_operation_count"],
            cov["deferred_operation_count"],
            _pct(filtered["period_peak_utilization"]),
            _pct(filtered["daily_peak_utilization"]),
            filtered["high_pressure_period_count"],
            filtered["demand_overload_period_count"],
            filtered["conflict_period_count"],
            high_periods,
        )
    value_columns = (
        (
            "资源视角",
            "范围开始",
            "范围结束",
            "资源粒度",
            "高负荷阈值（%）",
            "筛选时段开始",
            "筛选时段结束",
        )
        + measure_headers
        + (
            "对比基准覆盖状态",
            "所选覆盖状态",
            "对比基准高负荷",
            "所选高负荷",
            "对比基准非工作时段报工",
            "所选非工作时段报工",
            "对比基准排在非工作时段",
            "所选排在非工作时段",
            "对比基准存在冲突",
            "所选存在冲突",
            "对比基准班表待确认天数",
            "所选班表待确认天数",
            "对比基准零容量天数",
            "所选零容量天数",
            "对比基准安排段数",
            "所选安排段数",
            "对比基准安排工序数",
            "所选安排工序数",
            "对比基准已知可排时长（小时）",
            "所选已知可排时长（小时）",
            "对比基准已知班内占用（小时）",
            "所选已知班内占用（小时）",
            "对比基准已知班内工序总工时（小时）",
            "所选已知班内工序总工时（小时）",
            "对比基准缺项",
            "所选缺项",
            "对比基准高负荷时段数",
            "所选高负荷时段数",
            "对比基准需求超载时段数",
            "所选需求超载时段数",
            "对比基准班表完整状态",
            "所选班表完整状态",
            "对比基准现场报工状态",
            "所选现场报工状态",
            "非工作时段计算方式",
            "冲突计算方式",
            "正式归档工序数",
            "所选覆盖正式工序数",
            "所选完整覆盖正式范围",
            "所选缺失正式工序数",
            "所选其他未安排工序数",
            "所选缺料未安排工序数",
            "筛选时段峰占用比例（%）",
            "筛选时段单日最高占用率（%）",
            "筛选时段高负荷数",
            "筛选时段需求超载数",
            "筛选时段班表内冲突数",
            "筛选时段高负荷区间",
        )
    )
    return _check_keyed_table(
        "资源影响",
        header,
        rows,
        key_columns=("资源类型", "资源编码", "资源名称"),
        value_columns=value_columns,
        expected_by_key=expected,
    )


def _verify_coverage_sheet(
    sheets: Mapping[str, List[Tuple[Any, ...]]],
    facts: Mapping[str, Any],
    *,
    baseline_available: bool,
) -> int:
    header, rows = _sheet_rows_as_dicts(sheets["覆盖工序"], "覆盖工序")
    coverage = facts["resources_heads"]["machine"]["coverage"]
    op_by_ref: Dict[str, Mapping[str, Any]] = {row["operation_ref"]: row for row in facts["operations"]}
    extra_labels: Mapping[str, Mapping[str, Any]] = facts["extra_op_labels"]
    sides = (("before", "对比基准"), ("after", "所选")) if baseline_available else (("after", "所选"),)
    cov_expected: List[Tuple[Any, ...]] = []
    for side_key, side_label in sides:
        side_cov = coverage[side_key]
        missing_refs_seen: Set[str] = set()
        for arr in side_cov["missing_formal_arrangements"]:
            op_ref = arr["operation_ref"]
            if op_ref in missing_refs_seen:
                continue
            missing_refs_seen.add(op_ref)
            label = op_by_ref[op_ref] if op_ref in op_by_ref else extra_labels[op_ref]
            require(
                label["batch_label"] == arr["batch_label"] and label["process_label"] == arr["process_label"],
                f"覆盖工序缺失正式标签不一致：{op_ref} {label} != {arr}",
            )
            cov_expected.append(
                (
                    side_label,
                    "缺失正式",
                    label["batch_label"],
                    label["sequence"],
                    label["process_label"],
                    label["piece_id"],
                )
            )
        require(
            len(missing_refs_seen) == side_cov["missing_formal_operation_count"],
            f"覆盖工序缺失正式条数与资源覆盖计数不符：{side_key} {len(missing_refs_seen)} != {side_cov['missing_formal_operation_count']}",
        )
        state_field = "before_state" if side_key == "before" else "after_state"
        unplanned_count = 0
        deferred_count = 0
        for row in facts["operations"]:
            status = row[state_field]["status"]
            if status == "missing":
                unplanned_count += 1
                cov_expected.append(
                    (
                        side_label,
                        "其他未安排",
                        row["batch_label"],
                        row["sequence"],
                        row["process_label"],
                        row["piece_id"],
                    )
                )
            elif status == "deferred":
                deferred_count += 1
                cov_expected.append(
                    (
                        side_label,
                        "缺料未安排",
                        row["batch_label"],
                        row["sequence"],
                        row["process_label"],
                        row["piece_id"],
                    )
                )
        require(
            unplanned_count == side_cov["unplanned_operation_count"]
            and deferred_count == side_cov["deferred_operation_count"],
            f"覆盖工序未排计数与资源覆盖计数不符：{side_key} ({unplanned_count}, {deferred_count}) != ({side_cov['unplanned_operation_count']}, {side_cov['deferred_operation_count']})",
        )
    return _check_multiset_table(
        "覆盖工序",
        header,
        rows,
        columns=("比较侧", "分类", "批次号", "工序号", "工序名称", "分件编号"),
        expected_tuples=cov_expected,
    )


def _verify_preparation_sheet(
    sheets: Mapping[str, List[Tuple[Any, ...]]],
    facts: Mapping[str, Any],
    group_labels: Mapping[Tuple[str, str, Optional[str]], str],
    *,
    official_before: bool,
) -> int:
    header, rows = _sheet_rows_as_dicts(sheets["准备需求"], "准备需求")
    codes = facts["preparation_head"]["resource_business_codes"]
    effort_headers = tuple(side + label for side in ("对比基准", "所选") for label, _field in _EFFORT_FIELDS)
    expected: Dict[Tuple[Any, ...], Tuple[Any, ...]] = {}
    for row in facts["preparation"]:
        before, after = row["before"], row["after"]
        batch_id, piece_id = row["batch_label"], row["piece_id"]
        b_machine = (
            occupied_resource_str(before["arrangement"], "machine", codes)
            if before["arrangement"] is not None
            else resource_display_str(before["machine"], codes)
        )
        a_machine = (
            occupied_resource_str(after["arrangement"], "machine", codes)
            if after["arrangement"] is not None
            else resource_display_str(after["machine"], codes)
        )
        delta_cells: List[Any] = []
        for field in ("setup_standard_hours", "processing_standard_hours", "required_standard_hours"):
            delta = row["deltas"][field]
            delta_cells.extend(
                (delta["value"], RECOMMENDATION_STATE_LABELS[delta["state"]], _delta_direction_text(delta))
            )
        expected[(batch_id, row["sequence"], row["process_label"], piece_id)] = (
            row["part_label"],
            *_effort_cells(
                before, batch_id=batch_id, piece_id=piece_id, group_labels=group_labels, formal=official_before
            ),
            *_effort_cells(after, batch_id=batch_id, piece_id=piece_id, group_labels=group_labels, formal=False),
            b_machine,
            a_machine,
            _arrangement_text(before["arrangement"], codes),
            _arrangement_text(after["arrangement"], codes),
            *delta_cells,
            _issue_text(row["data_gaps"]),
        )
    value_columns = (
        ("零件名称",)
        + effort_headers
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
    return _check_keyed_table(
        "准备需求",
        header,
        rows,
        key_columns=("批次号", "工序号", "工序名称", "分件编号"),
        value_columns=value_columns,
        expected_by_key=expected,
    )


def _verify_changeovers_sheet(
    sheets: Mapping[str, List[Tuple[Any, ...]]],
    facts: Mapping[str, Any],
) -> int:
    header, rows = _sheet_rows_as_dicts(sheets["工种切换"], "工种切换")
    chg_codes = facts["changeovers_head"]["resource_business_codes"]
    chg_summary = facts["changeovers_head"]["summary"]
    require(
        chg_summary["before"]["conflict_count"] == 0 and chg_summary["after"]["conflict_count"] == 0,
        f"决策工种切换存在预期外安排冲突：{chg_summary['before']['conflict_count']} / {chg_summary['after']['conflict_count']}",
    )
    expected: List[Tuple[Any, ...]] = []
    for row in facts["changeovers"]:
        code = chg_codes[row["machine_ref"]]
        require(bool(code), f"工种切换设备缺少业务编码：{row}")
        expected.append(
            (
                _CHANGEOVER_RECORD_KIND_LABELS["changeover"],
                CHANGEOVER_SIDE_LABELS[row["event_side"]],
                code,
                row["machine_label"],
                row["sequence"],
                row["previous"]["batch_label"],
                row["previous"]["process_label"],
                row["previous"]["type_label"],
                local_time_str(row["previous_start"]),
                local_time_str(row["previous_end"]),
                row["next"]["batch_label"],
                row["next"]["process_label"],
                row["next"]["type_label"],
                local_time_str(row["next_start"]),
                local_time_str(row["next_end"]),
                boolean_str(row["predecessor_outside_window"]),
                boolean_str(row["overlap"]),
                boolean_str(row["conflict"]),
                _STATE_LABELS[row["state"]],
                _issue_text(row["data_gaps"]),
                _CHANGEOVER_CALCULATION_RULES["changeover"],
            )
        )
    return _check_multiset_table(
        "工种切换",
        header,
        rows,
        columns=(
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
        ),
        expected_tuples=expected,
    )


def _expected_recommendation_rows(
    decision: Mapping[str, Any],
    common_values: Tuple[Any, ...],
) -> List[Tuple[Any, ...]]:
    data = decision["data"]
    recommendation, basis = data["recommendation"], data["selection_basis"]
    conclusion = recommendation["recommendation_type"]
    rows: List[Tuple[Any, ...]] = [
        (
            *common_values,
            "推荐结论",
            "推荐结论",
            METRIC_SCOPE_LABELS["full_admission"],
            None,
            RECOMMENDATION_CONCLUSION_STATE_LABELS[recommendation["state"]],
            None,
            None,
            None,
            None if conclusion is None else RECOMMENDATION_TYPE_LABELS[conclusion],
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            recommendation["headline"],
        )
    ]
    for entry in basis["explanation"]["entries"]:
        rows.append(
            (
                *common_values,
                "选择依据",
                entry["label"],
                RECOMMENDATION_SELECTION_SCOPE_LABELS[entry["scope"]],
                RECOMMENDATION_FIXED_SOURCE_LABELS[entry["source"]],
                RECOMMENDATION_SELECTION_STATE_LABELS[entry["state"]],
                None,
                entry["unit"],
                None,
                entry["selected_value"],
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                entry["text"],
            )
        )
    for issue in basis["explanation"]["issues"]:
        rows.append(
            (
                *common_values,
                "依据缺项",
                "推荐依据缺少资料",
                None,
                None,
                RECOMMENDATION_STATE_LABELS["unavailable"],
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                issue["message"],
            )
        )
    main = {
        row["metric_key"]: (kind, index + 1)
        for kind in ("benefits", "costs")
        for index, row in enumerate(recommendation["current_comparison"][kind])
    }
    for entry in recommendation["current_comparison"]["all_differences"]:
        category, order = main.get(entry["metric_key"], (None, None))
        is_pct = entry["unit"] == "%"
        reason, text = entry["reason"], entry["text"]
        note = (
            text
            if reason is None or text == entry["label"] + "：" + reason["message"]
            else text + "（" + reason["message"] + "）"
        )
        rows.append(
            (
                *common_values,
                "指标差异",
                entry["label"],
                METRIC_SCOPE_LABELS[entry["scope"]],
                METRIC_SOURCE_LABELS[entry["source"]],
                RECOMMENDATION_STATE_LABELS[entry["state"]],
                _delta_direction_text(entry),
                entry["unit"],
                _pct(entry["reference_value"]) if is_pct else entry["reference_value"],
                _pct(entry["selected_value"]) if is_pct else entry["selected_value"],
                _pct(entry["value"]) if is_pct else entry["value"],
                None if category is None else TRADEOFF_KIND_LABELS[category],
                order,
                None,
                None,
                None,
                None,
                None,
                None,
                note,
            )
        )
        for support in entry["supporting_refs"]:
            drill = support["drill"]
            detail_query = drill.get("detail_query") or {}
            side = detail_query.get("event_side") or support["side"]
            rows.append(
                (
                    *common_values,
                    "关联依据",
                    entry["label"],
                    METRIC_SCOPE_LABELS[entry["scope"]],
                    METRIC_SOURCE_LABELS[entry["source"]],
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    _SUPPORT_KIND_LABELS[support["kind"]],
                    _SUPPORT_TAB_LABELS[drill.get("comparison_tab", "gantt")],
                    local_time_str(drill["range_start"]),
                    local_time_str(drill["range_end"]),
                    _SUPPORT_SIDE_LABELS[side],
                    support["label"],
                    None,
                )
            )
    return rows


def _verify_recommendation_sheet(
    sheets: Mapping[str, List[Tuple[Any, ...]]],
    decision: Mapping[str, Any],
    common_values: Tuple[Any, ...],
) -> int:
    header, rows = _sheet_rows_as_dicts(sheets["推荐说明"], "推荐说明")
    columns = _COMMON_HEADERS + (
        "记录类型",
        "名称",
        "范围",
        "来源",
        "状态",
        "变化方向",
        "单位",
        "对比基准值",
        "推荐方案值",
        "差值（推荐方案减对比基准）",
        "主项类别",
        "主项顺序",
        "相关明细类型",
        "相关明细页签",
        "相关明细比较起点",
        "相关明细比较终点",
        "相关明细侧别",
        "关联依据",
        "说明",
    )
    return _check_multiset_table(
        "推荐说明",
        header,
        rows,
        columns=columns,
        expected_tuples=_expected_recommendation_rows(decision, common_values),
    )


def _verify_completion_sheet(
    sheets: Mapping[str, List[Tuple[Any, ...]]],
    decision: Mapping[str, Any],
    facts: Mapping[str, Any],
    common_values: Tuple[Any, ...],
    group_by_candidate: Mapping[str, int],
    *,
    baseline_available: bool,
) -> int:
    header, rows = _sheet_rows_as_dicts(sheets["工序安排"], "工序安排")
    data = decision["data"]
    fixed_ref = data["recommendation"]["candidate_ref"]
    if baseline_available and fixed_ref is not None:
        ref_complete = {row["batch_ref"] for row in facts["batches"] if _delivery_completion(row["before"], True)[1]}
        fixed_complete = {
            row["batch_ref"]
            for row in facts["batches_by_candidate"][fixed_ref]
            if _delivery_completion(row["after"], True)[1]
        }
        common_refs = ref_complete & fixed_complete
    else:
        common_refs = set()

    comp_expected: Dict[Tuple[Any, ...], Tuple[Any, ...]] = {}
    for cand in data["candidates"]:
        cand_ref, cand_label = cand["candidate_ref"], cand["label"]
        comp_items = {item["batch_label"]: item for item in facts["completion_by_candidate"][cand_label]}
        cand_batches = facts["batches_by_candidate"][cand_ref]
        require(
            set(comp_items.keys()) == {row["batch_id"] for row in cand_batches},
            f"候选 {cand_label} 的 /completion-batches 与 /batches 批次集合不一致。",
        )
        for row in cand_batches:
            after = row["after"]
            category, complete = _delivery_completion(after, True)
            comp_item = comp_items[row["batch_id"]]
            require(
                (
                    comp_item["scheduled_operation_count"],
                    comp_item["unplanned_operation_count"],
                    comp_item["deferred_operation_count"],
                )
                == (
                    after["scheduled_operation_count"],
                    after["ordinary_unscheduled_operation_count"],
                    after["deferred_operation_count"],
                ),
                f"候选 {cand_label} 批次 {row['batch_id']} 的 /completion-batches 与 /batches 计数不一致。",
            )
            comp_expected[(BASELINE_KIND_LABELS["candidate"], cand_label, row["batch_id"])] = (
                *common_values,
                group_by_candidate[cand_ref],
                "是",
                boolean_str(row["batch_ref"] in common_refs and complete),
                category,
                _delivery_risk_text(after, True),
                DUE_STATE_LABELS[row["due_state"]],
                row["due_date"],
                _delivery_finish_text(after),
                local_time_str(after["partial_planned_finish"]),
                after["delay_hours"],
                after["operation_count"],
                after["scheduled_operation_count"],
                after["ordinary_unscheduled_operation_count"],
                after["deferred_operation_count"],
                _code_issue_text(after["issues"], DELIVERY_ISSUE_LABELS),
                *_diagnosis_cells(after["delay_diagnosis"]),
            )

    if data["scope"]["comparison_mode"] == "admission_official":
        base_label = data["baseline"]["label"]
        for row in facts["batches"]:
            before = row["before"]
            category, complete = _delivery_completion(before, baseline_available)
            comp_expected[(BASELINE_KIND_LABELS["admission_official"], base_label, row["batch_id"])] = (
                *common_values,
                None,
                boolean_str(baseline_available),
                boolean_str(row["batch_ref"] in common_refs and complete),
                category,
                _delivery_risk_text(before, baseline_available),
                DUE_STATE_LABELS[row["due_state"]],
                row["due_date"],
                _delivery_finish_text(before),
                local_time_str(before["partial_planned_finish"]),
                before["delay_hours"],
                before["operation_count"],
                before["scheduled_operation_count"],
                before["ordinary_unscheduled_operation_count"],
                before["deferred_operation_count"],
                _code_issue_text(before["issues"], DELIVERY_ISSUE_LABELS),
                *_diagnosis_cells(before["delay_diagnosis"]),
            )

    value_columns = (
        _COMMON_HEADERS
        + (
            "安排组号",
            "来源可用",
            "双方工序都已排齐",
            "批次工序安排状态",
            "交付状态",
            "交期状态",
            "交期",
            "预计完工",
            "已排部分预计结束",
            "超期小时",
            "工序总数",
            "已排工序数",
            "其他未安排工序数",
            "缺料未安排工序数",
            "安排缺少资料",
        )
        + DELAY_DIAGNOSIS_EXPORT_HEADERS
    )
    return _check_keyed_table(
        "工序安排",
        header,
        rows,
        key_columns=("安排来源类型", "候选名称", "批次号"),
        value_columns=value_columns,
        expected_by_key=comp_expected,
    )


def _incomplete_batch_refs(batches: Sequence[Mapping[str, Any]], side_key: str, *, available: bool) -> Set[str]:
    result: Set[str] = set()
    for row in batches:
        side = row[side_key]
        if not available:
            result.add(row["batch_ref"])
            continue
        is_closed_out = side["delivery_source"] == "closed_out_actual"
        _cat, is_complete = _delivery_completion(side, True)
        if not is_complete and not is_closed_out:
            result.add(row["batch_ref"])
    return result


def _verify_remaining_sheet(
    sheets: Mapping[str, List[Tuple[Any, ...]]],
    decision: Mapping[str, Any],
    facts: Mapping[str, Any],
    common_values: Tuple[Any, ...],
    group_by_candidate: Mapping[str, int],
    group_labels: Mapping[Tuple[str, str, Optional[str]], str],
    *,
    baseline_available: bool,
) -> int:
    header, rows = _sheet_rows_as_dicts(sheets["剩余需求"], "剩余需求")
    data = decision["data"]
    preflight_by_op = {task["operation_ref"]: task for task in facts["preflight_tasks"]}
    rem_expected: List[Tuple[Any, ...]] = []
    for cand in data["candidates"]:
        cand_ref, cand_label = cand["candidate_ref"], cand["label"]
        incomplete = _incomplete_batch_refs(facts["batches_by_candidate"][cand_ref], "after", available=True)
        for row in facts["remaining_by_candidate"][cand_label]:
            after = row["after"]
            if (
                row["batch_ref"] not in incomplete
                or after["arrangement"] is not None
                or after["allocation_state"] == "completed"
            ):
                continue
            pf = preflight_by_op[row["operation_ref"]]
            rem_expected.append(
                (
                    *common_values,
                    group_by_candidate[cand_ref],
                    BASELINE_KIND_LABELS["candidate"],
                    cand_label,
                    "是",
                    row["batch_label"],
                    row["part_label"],
                    row["sequence"],
                    row["process_label"],
                    row["piece_id"],
                    ADMISSION_STATUS_LABELS[pf["status"]],
                    _issue_text(pf["issues"]),
                    *_effort_cells(
                        after,
                        batch_id=row["batch_label"],
                        piece_id=row["piece_id"],
                        group_labels=group_labels,
                        formal=False,
                    ),
                )
            )
    if data["scope"]["comparison_mode"] == "admission_official":
        base_label = data["baseline"]["label"]
        if baseline_available:
            incomplete = _incomplete_batch_refs(facts["batches"], "before", available=True)
            for row in facts["preparation"]:
                before = row["before"]
                if (
                    row["batch_ref"] not in incomplete
                    or before["arrangement"] is not None
                    or before["allocation_state"] == "completed"
                ):
                    continue
                pf = preflight_by_op[row["operation_ref"]]
                rem_expected.append(
                    (
                        *common_values,
                        None,
                        BASELINE_KIND_LABELS["admission_official"],
                        base_label,
                        "是",
                        row["batch_label"],
                        row["part_label"],
                        row["sequence"],
                        row["process_label"],
                        row["piece_id"],
                        ADMISSION_STATUS_LABELS[pf["status"]],
                        _issue_text(pf["issues"]),
                        *_effort_cells(
                            before,
                            batch_id=row["batch_label"],
                            piece_id=row["piece_id"],
                            group_labels=group_labels,
                            formal=True,
                        ),
                    )
                )
        else:
            rem_expected.append(
                (
                    *common_values,
                    None,
                    BASELINE_KIND_LABELS["admission_official"],
                    base_label,
                    "否",
                    None,
                    None,
                    None,
                    None,
                    None,
                    None,
                    "这份方案未保存完整安排，无法确认未安排工序及其所需工时。",
                    *([None] * len(_EFFORT_FIELDS)),
                )
            )
    columns = (
        _COMMON_HEADERS
        + (
            "安排组号",
            "安排来源类型",
            "候选名称",
            "来源可用",
            "批次号",
            "零件名称",
            "工序号",
            "工序名称",
            "分件编号",
            "排产时安排状态",
            "排产时说明",
        )
        + tuple(label for label, _field in _EFFORT_FIELDS)
    )
    return _check_multiset_table(
        "剩余需求",
        header,
        rows,
        columns=columns,
        expected_tuples=rem_expected,
    )


def _verify_process_sheets(
    sheets: Mapping[str, List[Tuple[Any, ...]]],
    decision: Mapping[str, Any],
    facts: Mapping[str, Any],
    common_values: Tuple[Any, ...],
) -> int:
    checked = 0
    data = decision["data"]
    p_head = facts["process_head"]
    p_budget = p_head["budget"]
    p_cand = p_head["candidate"]
    obj_names = [item["name"] for item in p_head["objectives"]]
    primary_obj = data["selection_basis"]["primary_objective"]

    # 11. 共同计算
    h, rows = _sheet_rows_as_dicts(sheets["共同计算"], "共同计算")
    checked += _check_multiset_table(
        "共同计算",
        h,
        rows,
        columns=_COMMON_HEADERS
        + (
            "共同总耗时（毫秒）",
            "停止原因",
            "主目标",
            "目标方向列表",
            "搜索深度",
            "尝试方案上限",
            "已尝试方案次数",
            "已复用方案次数",
            "首个完整解序号",
            "查看过程候选名称",
            "查看过程候选首次发现序号",
            "共同候选来源列表",
        ),
        expected_tuples=[
            (
                *common_values,
                p_head["summary"]["elapsed_ms"],
                PROCESS_STOP_REASON_LABELS[p_head["stop_reason"]],
                _direction_name(primary_obj),
                "、".join(_direction_name(name) for name in obj_names) or "无",
                SEARCH_DEPTH_TIER_LABELS[p_budget["search_depth_tier"]],
                p_budget["budget_decodes"],
                p_budget["consumed_decodes"],
                p_budget["reused_decodes"],
                p_head["summary"]["first_complete_seq"],
                p_cand["label"],
                p_cand["first_found_seq"],
                _candidate_sources_text(p_head["candidates"]),
            )
        ],
    )

    # 12. 目标预算
    h, rows = _sheet_rows_as_dicts(sheets["目标预算"], "目标预算")
    budget_expected: Dict[Tuple[Any, ...], Tuple[Any, ...]] = {}
    for obj_name, (_events, head) in facts["process_by_objective"].items():
        obj = head["selected_objective"]
        goal = head["budget"]["objectives"][obj_name]
        budget_expected[(obj["label"],)] = (
            *common_values,
            obj["primary_metric_label"],
            obj["unit"],
            OBJECTIVE_STATUS_LABELS[goal["objective_status"]],
            goal["allotted_decodes"],
            goal["consumed_decodes"],
            head["summary"]["first_improvement_seq"],
            head["summary"]["last_improvement_seq"],
            head["progress"]["event_total_count"],
            head["progress"]["winner_reason_text"],
        )
    checked += _check_keyed_table(
        "目标预算",
        h,
        rows,
        key_columns=("优化方向名称",),
        value_columns=_COMMON_HEADERS
        + (
            "主指标",
            "主指标单位",
            "方向状态",
            "方向分配尝试次数",
            "方向已尝试次数",
            "首次评分改善序号",
            "最后评分改善序号",
            "进展事件总数",
            "方向无赢家原因",
        ),
        expected_by_key=budget_expected,
    )

    # 13. 进步事件
    h, rows = _sheet_rows_as_dicts(sheets["进步事件"], "进步事件")
    events_expected: List[Tuple[Any, ...]] = []
    for _obj_name, (events, head) in facts["process_by_objective"].items():
        obj = head["selected_objective"]
        score_fields = obj["score_fields"]
        for pt in events:
            score = pt["score"]
            events_expected.append(
                (
                    *common_values,
                    obj["label"],
                    obj["primary_metric_label"],
                    obj["unit"],
                    pt["seq"],
                    _direction_name(pt["search_objective"]),
                    SEARCH_STAGE_LABELS[pt["phase"]],
                    pt["scope_ref"],
                    "、".join(PROCESS_FLAG_LABELS[flag] for flag in pt["flags"]) or "无",
                    pt["primary_value"],
                    *(score[i] if i < len(score) else None for i in range(6)),
                    *(score_fields[i]["unit"] if i < len(score_fields) else None for i in range(6)),
                )
            )
    checked += _check_multiset_table(
        "进步事件",
        h,
        rows,
        columns=_COMMON_HEADERS
        + (
            "优化方向名称",
            "主指标",
            "主指标单位",
            "方案尝试序号",
            "实际搜索方向",
            "阶段",
            "评价范围编号",
            "进步标记",
            "业务主值",
            "评分分量0",
            "评分分量1",
            "评分分量2",
            "评分分量3",
            "评分分量4",
            "评分分量5",
            "评分分量0单位",
            "评分分量1单位",
            "评分分量2单位",
            "评分分量3单位",
            "评分分量4单位",
            "评分分量5单位",
        ),
        expected_tuples=events_expected,
    )

    # 14. 搜索阶段
    h, rows = _sheet_rows_as_dicts(sheets["搜索阶段"], "搜索阶段")
    stages_expected: Dict[Tuple[Any, ...], Tuple[Any, ...]] = {}
    for _obj_name, (_events, head) in facts["process_by_objective"].items():
        obj = head["selected_objective"]
        for stage in head["stages"]:
            stages_expected[(obj["label"], SEARCH_STAGE_LABELS[stage["phase"]])] = (
                *common_values,
                obj["primary_metric_label"],
                obj["unit"],
                stage["first_seq"],
                stage["last_seq"],
                stage["decodes"],
                stage["improvements"],
            )
    checked += _check_keyed_table(
        "搜索阶段",
        h,
        rows,
        key_columns=("优化方向名称", "阶段"),
        value_columns=_COMMON_HEADERS
        + ("主指标", "主指标单位", "阶段首个序号", "阶段末个序号", "阶段尝试次数", "阶段评分改善次数"),
        expected_by_key=stages_expected,
    )

    # 15. 评价范围
    h, rows = _sheet_rows_as_dicts(sheets["评价范围"], "评价范围")
    http_scopes = {
        (scope_ref,): (
            PROCESS_SCOPE_LABELS[scope["objective_scope"]],
            boolean_str(scope["components_known"]),
            boolean_str(scope["is_complete"]),
            scope["scheduled_operation_count"],
            scope["complete_batch_count"],
        )
        for scope_ref, scope in p_head["scopes"].items()
    }
    db_scopes = {(r[0],): r[1:] for r in facts["db_scopes"]}
    require(http_scopes == db_scopes, "评价范围的 HTTP 投影与只读库 process 模型不一致。")
    scopes_expected = {key: (*common_values, *vals) for key, vals in http_scopes.items()}
    checked += _check_keyed_table(
        "评价范围",
        h,
        rows,
        key_columns=("评价范围编号",),
        value_columns=_COMMON_HEADERS
        + ("目标评价范围", "评分明细完整", "本次工序已排齐", "已排工序成员数", "排齐批次成员数"),
        expected_by_key=scopes_expected,
    )

    # 16. 范围成员
    h, rows = _sheet_rows_as_dicts(sheets["范围成员"], "范围成员")
    member_expected = {(r[0], r[1], r[2]): (*common_values, *r[3:]) for r in facts["db_scope_members"]}
    checked += _check_keyed_table(
        "范围成员",
        h,
        rows,
        key_columns=("评价范围编号", "成员类型", "成员顺序"),
        value_columns=_COMMON_HEADERS + ("批次号", "工序号", "工序名称", "分件编号"),
        expected_by_key=member_expected,
    )
    return checked


def _verify_definitions_sheet(
    sheets: Mapping[str, List[Tuple[Any, ...]]],
    decision: Mapping[str, Any],
) -> None:
    def_h, def_rows = _sheet_rows_as_dicts(sheets["指标计算方式"], "指标计算方式")
    improvement_labels = {"lower": "越低越好", "higher": "越高越好", "neutral": "按实际需求判断"}
    def_expected = {
        (item["label"],): (
            METRIC_GROUP_LABELS[item["group"]],
            item["unit"],
            item["precision"],
            improvement_labels[item["improvement"]],
            METRIC_SCOPE_LABELS[item["scope"]],
            METRIC_SOURCE_LABELS[item["source"]],
            boolean_str(item["common"]),
        )
        for item in decision["data"]["metric_definitions"]
    }
    _check_keyed_table(
        "指标计算方式",
        def_h,
        def_rows,
        key_columns=("指标",),
        value_columns=("分组", "单位", "精度", "改善方向", "范围", "来源", "常用指标"),
        expected_by_key=def_expected,
    )


def _verify_scope_sheet(
    sheets: Mapping[str, List[Tuple[Any, ...]]],
    decision: Mapping[str, Any],
    facts: Mapping[str, Any],
    *,
    selected_label: Optional[str],
    selected_role: Optional[str],
    recommended_label: Optional[str],
    recommended_role: Optional[str],
) -> None:
    data = decision["data"]
    scope, baseline = data["scope"], data["baseline"]
    obj_names = [item["name"] for item in facts["process_head"]["objectives"]]
    objectives_text = "、".join(_direction_name(name) for name in obj_names)
    expected_entries: List[Tuple[str, Any]] = [
        ("读取时间", local_time_str(decision["meta"]["as_of"])),
        ("比较模式", COMPARISON_MODE_LABELS[scope["comparison_mode"]]),
        ("对比基准", baseline["label"]),
        ("对比基准状态", _BASELINE_STATE_LABELS[baseline["state"]]),
        ("对比基准正式计划版本", baseline["version"]),
        ("所选方案", selected_label),
        ("所选方案分类", selected_role),
        ("推荐方案", recommended_label),
        ("推荐方案分类", recommended_role),
        ("范围开始", local_time_str(scope["range_start"])),
        ("范围结束", local_time_str(scope["range_end"])),
        ("批次数", scope["batch_count"]),
        ("工序数", scope["operation_count"]),
        ("差值方向", "候选减对比基准"),
        ("资源视角", RESOURCE_VIEW_LABELS[scope["resource_view"]]),
        ("共同设备数", len(scope["resource_refs"]["machine"])),
        ("共同人员数", len(scope["resource_refs"]["operator"])),
        (
            "资源占用计算方式",
            "保存安排时间与归档班表的交集；非工作时段时长（含计划保留与已保存班外报工）单列",
        ),
        ("资源冲突计算方式", "归档班表内同时占用同一资源的不同工序"),
        (
            "非工作时段报工",
            "仅核对已保存的现场报工段：已知班表内有报工落在非工作时段记为是；无安排来源或落入未知班表日留空；正常跨午休、跨夜、跨周末的计划安排记为否",
        ),
        (
            "排在非工作时段",
            "针对正时长自制计划安排，按整道安排核对归档班表：完全落在已知班表内且与可排时段无交集记为是；无安排来源或存在未知班表日留空；与可排时段有交集记为否",
        ),
        ("周占用比例计算方式", "所选周内班表内占用工时之和除以可排工时之和；日峰值和高负荷日保留"),
        ("小时筛选范围", "当前显示的小时段；完整比较时段单列"),
        ("筛选页签", None),
        ("筛选条件", "完整比较范围"),
        ("明细范围", "筛选结果全部页"),
        ("标准工时计算方式", "保存的工时定额乘以其对应的加工目标数量"),
        ("所需工时计算方式", "计算时保存的准备和加工所需标准工时；原加工目标与本次报工目标数量分别保留"),
        ("工种切换计算方式", "同一设备上相邻两段非零占用的工种不同，后一段开始时间在所选范围内"),
        ("不计工种切换的工序", "外协工序，以及保存记录中明确的零工时工序"),
        (
            "准备工时统计范围",
            "本次所选批次；新安排、其他未安排、缺料未安排分别汇总；原安排、已开工和已完工工序分别列出",
        ),
        ("准备差值方向", "候选减对比基准，中性展示实际需求与安排覆盖变化"),
        ("推荐方案比较范围", "计算时推荐的方案与当前对比基准比较；交期差值只比较双方工序都已排齐的批次"),
        ("推荐工序安排范围", "本次所选批次的工序安排及未安排工序，包含所选时间范围之外及明细其他页的工序"),
        (
            "推荐依据来源",
            "计算时保存的主目标、目标方向、本轮推荐方案、各方向代表方案与缺项原因、各方向评分指标顺序、"
            "主目标保存评分和选择原因",
        ),
        ("过程范围", "本轮共同计算；本次导出的优化方向：" + objectives_text),
        (
            "过程工序统计范围",
            "已排工序数、排齐批次数和首次排齐标记按评价范围统计；业务未安排工序见“整份对照：推荐与全部方案明细”导出里的“工序安排”“剩余需求”两张表。",
        ),
        ("过程计数方式", "进度、首次发现、评分改善与阶段起止都按方案尝试序号记录；共同总耗时按毫秒记录"),
        ("进步事件", "进步事件记录方案尝试序号、阶段、评价范围、业务主值和评分。"),
        ("方案尝试次数", "尝试方案上限按本次搜索深度给出；已尝试次数与已复用次数分别统计"),
    ]
    actual_rows = sheets["比较范围"]
    require(
        len(actual_rows) == len(expected_entries) == 40,
        f"决策 XLSX 的“比较范围”行数不符：实际 {len(actual_rows)} != 应 {len(expected_entries)}",
    )
    seen_keys: Set[Any] = set()
    for index, (actual_row, (exp_key, exp_val)) in enumerate(zip(actual_rows, expected_entries), 1):
        require(len(actual_row) == 2, f"决策 XLSX 的“比较范围”第 {index} 行不是 2 列：{actual_row!r}")
        key, value = actual_row
        require(key not in seen_keys, f"决策 XLSX 的“比较范围”存在重复键：{key!r}")
        seen_keys.add(key)
        require(
            key == exp_key and _same_value(value, exp_val),
            f"决策 XLSX 的“比较范围”第 {index} 行“{exp_key}”不一致：实际 ({key!r}, {value!r}) != 应 ({exp_key!r}, {exp_val!r})",
        )


def verify_decision_workbook(
    sheets: Mapping[str, List[Tuple[Any, ...]]],
    decision: Mapping[str, Any],
    facts: Mapping[str, Any],
    *,
    selected_label: Optional[str],
    selected_role: Optional[str],
    recommended_label: Optional[str],
    recommended_role: Optional[str],
) -> int:
    """Independently reconcile all 17 non-overview sheets of the 18-sheet decision XLSX workbook."""
    data = decision["data"]
    baseline_available = data["baseline"]["state"] == "available"
    official_before = data["scope"]["comparison_mode"] == "admission_official"
    common_values = _common_identity_values(
        decision,
        selected_label=selected_label,
        recommended_label=recommended_label,
    )
    group_labels = _independent_external_group_labels(
        [
            (row["batch_label"], side["external_group_id"], row["piece_id"], row["sequence"])
            for row in facts["operations"]
            for side in (row["runtime_effort"]["before"], row["runtime_effort"]["after"])
        ]
        + [
            (row["batch_label"], side["external_group_id"], row["piece_id"], row["sequence"])
            for row in facts["preparation"]
            for side in (row["before"], row["after"])
        ]
        + [
            (row["batch_label"], row["after"]["external_group_id"], row["piece_id"], row["sequence"])
            for items in facts["remaining_by_candidate"].values()
            for row in items
        ]
    )
    group_by_candidate = _compute_completion_groups(data["candidates"], facts["batches_by_candidate"])

    checked = 0
    checked += _verify_batches_sheet(sheets, facts, baseline_available=baseline_available)
    checked += _verify_operations_sheet(sheets, facts, group_labels, official_before=official_before)
    checked += _verify_resources_sheet(sheets, facts)
    checked += _verify_coverage_sheet(sheets, facts, baseline_available=baseline_available)
    checked += _verify_preparation_sheet(sheets, facts, group_labels, official_before=official_before)
    checked += _verify_changeovers_sheet(sheets, facts)
    checked += _verify_recommendation_sheet(sheets, decision, common_values)
    checked += _verify_completion_sheet(
        sheets,
        decision,
        facts,
        common_values,
        group_by_candidate,
        baseline_available=baseline_available,
    )
    checked += _verify_remaining_sheet(
        sheets,
        decision,
        facts,
        common_values,
        group_by_candidate,
        group_labels,
        baseline_available=baseline_available,
    )
    checked += _verify_process_sheets(sheets, decision, facts, common_values)
    _verify_definitions_sheet(sheets, decision)
    _verify_scope_sheet(
        sheets,
        decision,
        facts,
        selected_label=selected_label,
        selected_role=selected_role,
        recommended_label=recommended_label,
        recommended_role=recommended_role,
    )
    return checked


def _check_download_headers(
    headers: Mapping[str, str],
    *,
    run_ref: str,
    snapshot_ref: str,
    expected_row_count: int,
    label: str,
) -> None:
    require(
        headers.get("x-workbench-run-ref") == run_ref,
        f"{label} 响应头 X-Workbench-Run-Ref 不匹配：{headers.get('x-workbench-run-ref')} != {run_ref}",
    )
    require(
        headers.get("x-workbench-snapshot-ref") == snapshot_ref,
        f"{label} 响应头 X-Workbench-Snapshot-Ref 不匹配：{headers.get('x-workbench-snapshot-ref')} != {snapshot_ref}",
    )
    require(
        headers.get("x-workbench-row-count") == str(expected_row_count),
        f"{label} 响应头 X-Workbench-Row-Count 不匹配：{headers.get('x-workbench-row-count')} != {expected_row_count}",
    )


def _exports(
    client: SampleClient,
    v3: Dict[str, Any],
    document: Dict[str, Any],
    database: Path,
) -> Dict[str, int]:
    official = verify_exports(client, document, BASE + "/plans/" + v3["plan"]["plan_ref"], None, "v3-official")
    decision = v3["candidate"]["decision"]
    run_ref = v3["run"]["run_ref"]
    base = BASE + "/scheduling/runs/" + run_ref + "/decision"
    path = base + "/export?"
    token = decision["meta"]["snapshot_ref"]
    xlsx, xlsx_headers = download_with_headers(
        client, path + urlencode({"format": "xlsx", "section": "all", "snapshot_ref": token})
    )
    overview_csv, csv_headers = download_with_headers(
        client, path + urlencode({"format": "csv", "section": "overview", "snapshot_ref": token})
    )
    selected_label, selected_role = _candidate_identity(decision, decision["data"]["scope"]["selected_candidate_ref"])
    recommended_label, recommended_role = _candidate_identity(
        decision, decision["data"]["recommendation"]["candidate_ref"]
    )
    expected = _overview_expected(
        decision,
        selected_label=selected_label,
        recommended_label=recommended_label,
    )
    require(bool(expected), "决策工作区没有候选或指标，总览无从核对。")
    sheets = _decision_sheets(xlsx)
    overview = _overview(
        sheets["方案总览"],
        expected=expected,
        label="决策 XLSX 方案总览",
        fmt="xlsx",
    )
    csv_rows = list(csv.reader(io.StringIO(overview_csv.decode("utf-8-sig"))))
    _overview(
        csv_rows,
        expected=expected,
        label="决策 CSV 总览",
        fmt="csv",
    )
    facts = _collect_decision_facts(client, run_ref, decision, database, v3["preflight"]["tasks"])
    decision_rows = verify_decision_workbook(
        sheets,
        decision,
        facts,
        selected_label=selected_label,
        selected_role=selected_role,
        recommended_label=recommended_label,
        recommended_role=recommended_role,
    )
    # 末尾复核原总览票仍有效（各明细独立首读与续票不影响总览票）
    summary_recheck = client.document(base + "/summary?" + urlencode({"snapshot_ref": token}))
    require(
        summary_recheck["meta"]["snapshot_ref"] == token,
        f"明细独立首读后原总览票失效或漂移：{summary_recheck['meta']['snapshot_ref']} != {token}",
    )
    _check_download_headers(
        xlsx_headers,
        run_ref=run_ref,
        snapshot_ref=token,
        expected_row_count=overview + decision_rows,
        label="决策 XLSX",
    )
    _check_download_headers(
        csv_headers,
        run_ref=run_ref,
        snapshot_ref=token,
        expected_row_count=len(expected),
        label="决策 CSV 总览",
    )
    return {
        "plan_csv_rows": official["csv"]["rows"],
        "plan_xlsx_rows": official["xlsx"]["rows"],
        "decision_sheets": len(sheets),
        "overview_rows": overview,
        "decision_rows": decision_rows,
    }


def reconcile_readouts(
    client: SampleClient,
    summary: Summary,
    plans: Sequence[Dict[str, Any]],
    database: Path,
) -> None:
    v3 = plans[-1]
    plan_ref = v3["plan"]["plan_ref"]
    document = client.document(BASE + "/plans/" + plan_ref + "/workspace")
    token = document["meta"]["snapshot_ref"]
    task_refs = [row["task_ref"] for row in document["data"]["tasks"]]
    with summary.step("C3", "正式甘特关键链（采用时冻结）") as facts:
        gantt = _gantt(client, plan_ref, token, task_refs)
        facts.append("节点{nodes} 关键工序{critical} 关键边{edges}".format(**gantt))
    with summary.step("C3", "资源负荷 / 利用率 CMD_PROJECT") as facts:
        load = _capacity(client, plan_ref, token)
        facts.append("资源{} 最忙 {} {:.1%}".format(load["resources"], load["busiest"], load["utilization"]))
    with summary.step("C3", "历史目录与走势") as facts:
        history = _history(client, plans)
        facts.append("版本{} 来源 候选/试调/候选 走势{}条".format(history["versions"], history["trend"]))
    with summary.step("C3", "正式计划 / 决策导出") as facts:
        files = _exports(client, v3, document, database)
        facts.append("计划CSV{plan_csv_rows}行 XLSX{plan_xlsx_rows}行".format(**files))
        facts.append(
            "决策XLSX {decision_sheets}表 总览{overview_rows}行 = CSV 其余业务表{decision_rows}行".format(**files)
        )
