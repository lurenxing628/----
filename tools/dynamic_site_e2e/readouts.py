"""Stage C3: reconcile the adopted formal plan four ways -- Gantt critical chain, 70-resource capacity, history/trend,
and the 18-sheet decision XLSX + overview CSV -- through public HTTP contracts only (no DB connection here)."""

import csv
import io
import math
from collections import Counter, defaultdict
from datetime import datetime
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple
from urllib.parse import urlencode

import openpyxl

from core.models.workbench_resource_file import DISPLAY_NAMES
from core.models.workbench_terms import (
    BASELINE_KIND_LABELS,
    CHANGEOVER_SIDE_LABELS,
    RECOMMENDATION_TYPE_LABELS,
    SEARCH_STAGE_LABELS,
)
from core.services.workbench.facts.decision_metrics import METRIC_DEFINITIONS_BY_KEY
from web.sample_suite.sample_constraint_checks import require
from web.sample_suite.sample_exports import (
    boolean_str,
    csv_cell_str,
    local_time_str,
    occupied_resource_str,
    same_xlsx_cell,
    verify_exports,
    xlsx_cell_value,
)
from web.sample_suite.sample_http import BASE, SampleClient

from .facts import FieldChanges
from .invariants import MergedGroupKey, Span, row_spans
from .report import Summary
from .site_targets import SiteIndex

SOURCE_KINDS = ["candidate_adoption", "trial_adoption", "candidate_adoption"]
#: 决策导出 section=all 的 XLSX 工作表、次序与预期列宽：16 张业务表 + 指标计算方式 + 比较范围键值表。
DECISION_SHEETS: Tuple[Tuple[str, int], ...] = (
    ("方案总览", 24),
    ("批次影响", 48),
    ("工序变化", 99),
    ("资源影响", 94),
    ("覆盖工序", 6),
    ("准备需求", 71),
    ("工种切换", 21),
    ("推荐说明", 28),
    ("工序安排", 31),
    ("剩余需求", 46),
    ("共同计算", 21),
    ("目标预算", 19),
    ("进步事件", 30),
    ("搜索阶段", 17),
    ("评价范围", 15),
    ("范围成员", 16),
    ("指标计算方式", 8),
    ("比较范围", 2),
)
DECISION_SHEET_WIDTHS: Dict[str, int] = dict(DECISION_SHEETS)
_SCOPE_KV_EXPECTED_ROWS = 40
_PAGE_SIZE = 50
_VALID_EDGE_TYPES = frozenset(("process", "machine", "operator"))


def _pct(value: Optional[float]) -> Optional[float]:
    return None if value is None else (round(value * 100, 10) or 0.0)


def norm_cell(value: Any) -> Tuple[str, Any]:
    if type(value) in (int, float):
        return ("num", float(format(value, ".16g")))
    if type(value) is bool:
        return ("bool", value)
    return (type(value).__name__, value)


def _same_value(actual: Any, expected: Any, *, fmt: str = "xlsx") -> bool:
    if fmt == "csv":
        return type(actual) is str and actual == csv_cell_str(expected)
    return same_xlsx_cell(actual, expected)


def _edge_segment(spans: Sequence[Span], edge: Mapping[str, Any], key: str) -> Span:
    """Resolve one endpoint's occupied segment under Go's segment-index contract:
    0 segments -> reject; 1 segment -> key must be absent; >=2 segments -> key must be int in ``[0, n)``."""
    count = len(spans)
    require(count >= 1, f"资源关键边端点没有正时长实占段：{key} {edge}")
    if count == 1:
        require(key not in edge, f"单段资源关键边不应带段号键 {key}：{edge}")
        return spans[0]
    require(key in edge, f"多段资源关键边缺少段号键 {key}：{edge}")
    idx = edge[key]
    require(type(idx) is int and 0 <= idx < count, f"多段资源关键边段号 {key}={idx!r} 非法（共 {count} 段）：{edge}")
    return spans[idx]


def _gantt(
    client: SampleClient,
    plan_ref: str,
    token: str,
    tasks: Sequence[Mapping[str, Any]],
    merged_external_groups: Mapping[MergedGroupKey, str],
) -> Dict[str, Any]:
    graph = client.get(BASE + "/plans/" + plan_ref + "/gantt-graph?" + urlencode({"snapshot_ref": token}))[
        "gantt_graph"
    ]
    task_by_ref = {row["task_ref"]: row for row in tasks}
    node_by_ref = {node["task_ref"]: node for node in graph["nodes"]}
    critical, edges = graph["critical_task_refs"], graph["critical_edges"]
    require(
        graph["state"] == "available"
        and graph["nodes_complete"] is True
        and graph["node_count"] == len(graph["nodes"]) == len(node_by_ref) == len(task_by_ref)
        and set(node_by_ref) == set(task_by_ref),
        f"甘特图节点与正式计划工序对不上：{graph['node_count']} / {len(task_by_ref)}",
    )
    critical_set = set(critical)
    require(
        bool(critical) and len(critical) == len(critical_set) and critical_set <= set(node_by_ref) and len(edges) >= 1,
        f"甘特关键链为空、有重复节点或缺少关键边：任务{len(critical)} 边{len(edges)}",
    )
    spans_by_task = {
        ref: [span for span in row_spans(row) if span.end > span.start] for ref, row in task_by_ref.items()
    }
    for edge in edges:
        from_ref, to_ref, etype = edge["from_task_ref"], edge["to_task_ref"], edge["edge_type"]
        require(
            from_ref in critical_set and to_ref in critical_set and etype in _VALID_EDGE_TYPES,
            f"关键边端点不在关键任务集或类型非法：{edge}",
        )
        from_node, to_node = node_by_ref[from_ref], node_by_ref[to_ref]
        if etype == "process":
            require("from_segment" not in edge and "to_segment" not in edge, f"工艺关键边不应带段号键：{edge}")
            require(
                from_node["operation_ref"] in to_node["predecessor_operation_refs"], f"工艺关键边不是真实前驱：{edge}"
            )
            g1 = merged_external_groups.get((from_node["batch_id"], from_node["piece_id"], from_node["operation_ref"]))
            g2 = merged_external_groups.get((to_node["batch_id"], to_node["piece_id"], to_node["operation_ref"]))
            if g1 is not None and g1 == g2:
                require(
                    (from_node["start"], from_node["end"]) == (to_node["start"], to_node["end"]),
                    f"同合并外协组工艺关键边起止不一致：{edge}",
                )
            else:
                require(
                    datetime.fromisoformat(to_node["start"]) >= datetime.fromisoformat(from_node["end"]),
                    f"工艺关键边时序倒挂：{edge}",
                )
        else:
            require(from_ref != to_ref, f"资源关键边两端指向同一任务：{edge}")
            from_seg = _edge_segment(spans_by_task[from_ref], edge, "from_segment")
            to_seg = _edge_segment(spans_by_task[to_ref], edge, "to_segment")
            from_res = from_seg.machine_ref if etype == "machine" else from_seg.operator_ref
            to_res = to_seg.machine_ref if etype == "machine" else to_seg.operator_ref
            require(
                from_res is not None and from_res == to_res and to_seg.start >= from_seg.end,
                f"资源关键边资源不匹配或释放时刻倒挂：{edge} ({from_res}->{to_res})",
            )
    return {"nodes": len(node_by_ref), "critical": len(critical), "edges": len(edges), "graph": graph}


def _capacity(client: SampleClient, plan_ref: str, token: str, tasks: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    occupancy = client.get(BASE + "/plans/" + plan_ref + "/capacity?" + urlencode({"snapshot_ref": token}))["occupancy"]
    resources: List[Mapping[str, Any]] = occupancy["resources"]
    require(
        occupancy["state"] == "available" and bool(resources),
        f"资源负荷读取不完整：{occupancy['state']}",
    )
    expected_ops: Dict[Tuple[str, str], Set[str]] = defaultdict(set)
    expected_tasks: Dict[Tuple[str, str], Set[str]] = defaultdict(set)
    for row in tasks:
        for span in row_spans(row):
            for kind, ref in (("machine", span.machine_ref), ("operator", span.operator_ref)):
                if ref is not None:
                    expected_ops[kind, ref].add(row["operation_ref"])
                    expected_tasks[kind, ref].add(row["task_ref"])
    seen_keys: Set[Tuple[str, str]] = set()
    hour_keys = (
        "arranged_hours",
        "available_hours",
        "occupied_hours",
        "available_occupied_hours",
        "overlap_hours",
        "outside_available_hours",
    )
    for row in resources:
        key = (row["kind"], row["resource_ref"])
        require(key not in seen_keys and key in expected_ops, f"容量接口出现重复或多余资源键：{key}")
        seen_keys.add(key)
        require(
            row["operation_count"] == len(expected_ops[key])
            and len(row["task_refs"]) == len(set(row["task_refs"]))
            and set(row["task_refs"]) == expected_tasks[key],
            f"资源 {row['label']}({key}) 工序数或 task_refs 与正式计划实占段不一致",
        )
        hours = [row[field] for field in hour_keys]
        require(
            all(value >= 0 for value in hours)
            and row["available_occupied_hours"] <= row["available_hours"]
            and row["has_overlap"] is False
            and row["overlap_hours"] == 0,
            f"资源 {row['label']} 忙时/容量异常或存在重叠：{hours}",
        )
        if row["available_hours"] > 0:
            require(
                0 <= row["utilization"] <= 1
                and math.isclose(
                    row["utilization"], row["available_occupied_hours"] / row["available_hours"], rel_tol=1e-9
                ),
                f"资源 {row['label']} 利用率不等于班内占用 / 可用：{row['utilization']}",
            )
        else:
            require(row["utilization"] is None, f"资源 {row['label']} 可用时长为 0 却给出利用率。")
    require(seen_keys == set(expected_ops), f"容量资源集合不一致：{len(seen_keys)} / {len(expected_ops)}")
    busiest = max(resources, key=lambda row: row["utilization"] or 0)
    return {"resources": len(resources), "busiest": busiest["label"], "utilization": busiest["utilization"]}


def _history(client: SampleClient, plans: Sequence[Dict[str, Any]], v3_doc: Mapping[str, Any]) -> Dict[str, Any]:
    catalog = sorted(
        client.get(BASE + "/plans?" + urlencode({"collection": "history", "size": 50}))["plans"],
        key=lambda row: row["version"],
    )
    versions = [row["version"] for row in catalog]
    require(
        versions == [1, 2, 3]
        and [row["plan_ref"] for row in catalog] == [plan["plan"]["plan_ref"] for plan in plans]
        and [row["is_current_official"] for row in catalog] == [False, False, True],
        f"历史目录的正式版本序列或当前标志不对：{versions}",
    )
    # 保留 v1/v2 在 v3 发布后的跨版本回读验证，v3 直接复用已持有的完整工作区文档。
    kinds = [
        client.get(BASE + "/plans/" + plan["plan"]["plan_ref"] + "/workspace")["provenance"]["source_kind"]
        for plan in plans[:-1]
    ] + [v3_doc["data"]["provenance"]["source_kind"]]
    require(kinds == SOURCE_KINDS, f"三个正式版本的来源不对：{kinds}")
    trend = client.get(BASE + "/scheduling/decision-history?" + urlencode({"timeline": "official"}))
    entries, points = trend["entries"], trend["trend"]["points"]
    by_ref = {entry["entry_ref"]: entry for entry in entries}
    require(
        trend["page"]["total"] == len(entries) == len(points) == len(by_ref) == 3
        and {point["entry_ref"] for point in points} == set(by_ref),
        f"正式采用走势条目与走势点不一致：{trend['page']}",
    )
    trend_entries = [by_ref[point["entry_ref"]] for point in points]
    require([entry["identity"]["plan_version"] for entry in trend_entries] == [1, 2, 3], "走势点未按 v1→v2→v3 排列。")
    for entry, plan, kind in zip(trend_entries, plans, SOURCE_KINDS):
        ident = entry["identity"]
        recorded = (
            (ident["scenario_ref"], ident["draft_ref"])
            if kind == "trial_adoption"
            else (ident["run_ref"], ident["candidate_ref"])
        )
        adopted = (
            (plan["scenario_ref"], plan["draft_ref"])
            if kind == "trial_adoption"
            else (plan["run"]["run_ref"], plan["candidate"]["candidate_ref"])
        )
        require(
            (entry["source_kind"], ident["plan_ref"], recorded) == (kind, plan["plan"]["plan_ref"], adopted),
            f"走势条目来源不符：{ident}",
        )
    return {"versions": versions, "trend": len(entries)}


def _decision_sheets(xlsx: bytes) -> Dict[str, List[Tuple[Any, ...]]]:
    workbook = openpyxl.load_workbook(io.BytesIO(xlsx), read_only=True, data_only=False)
    try:
        expected_names = [title for title, _ in DECISION_SHEETS]
        require(workbook.sheetnames == expected_names, f"决策 XLSX 工作表不是完整 18 张：{workbook.sheetnames}")
        sheets: Dict[str, List[Tuple[Any, ...]]] = {}
        for title, width in DECISION_SHEETS:
            raw_rows = [
                tuple(xlsx_cell_value(cell) for cell in row) for row in workbook[title].iter_rows(values_only=False)
            ]
            if title == "比较范围":
                padded: List[Tuple[Any, ...]] = []
                for idx, row in enumerate(raw_rows, 1):
                    require(
                        1 <= len(row) <= width,
                        f"决策 XLSX “{title}”第 {idx} 行列数异常：{len(row)}（应为 1..{width}）",
                    )
                    padded.append(row + (None,) * (width - len(row)))
                sheets[title] = padded
            else:
                require(bool(raw_rows), f"决策 XLSX “{title}”缺少表头行。")
                raw_header = raw_rows[0]
                require(
                    len(raw_header) == width
                    and all(type(cell) is str and bool(cell) for cell in raw_header)
                    and len(set(raw_header)) == width,
                    f"决策 XLSX “{title}”原始表头宽度或名称异常：实际 {len(raw_header)} 列 / 应 {width} 列",
                )
                normalized: List[Tuple[Any, ...]] = [raw_header]
                for idx, row in enumerate(raw_rows[1:], 2):
                    require(
                        len(row) <= width,
                        f"决策 XLSX “{title}”第 {idx} 行列数超出预期：{len(row)} > {width}",
                    )
                    normalized.append(row + (None,) * (width - len(row)))
                sheets[title] = normalized
        return sheets
    finally:
        workbook.close()


def _sheet_table(
    rows: Sequence[Sequence[Any]], title: str, *, expected_width: Optional[int] = None
) -> Tuple[List[str], List[Dict[str, Any]]]:
    width = DECISION_SHEET_WIDTHS[title] if expected_width is None else expected_width
    require(bool(rows), f"决策导出“{title}”缺少表头行。")
    header = list(rows[0])
    require(
        len(header) == width and all(type(cell) is str and bool(cell) for cell in header) and len(set(header)) == width,
        f"“{title}”表头列数异常或重复：实际 {len(header)} / 应 {width}：{header}",
    )
    body: List[Dict[str, Any]] = []
    for index, row in enumerate(rows[1:], 2):
        require(len(row) == width, f"“{title}”第 {index} 行列数不符：{len(row)} != {width}")
        body.append(dict(zip(header, row)))
    return header, body


def _unique_expected(
    title: str,
    pairs: Iterable[Tuple[Tuple[Any, ...], Tuple[Any, ...]]],
    *,
    expected_count: int,
) -> Dict[Tuple[Any, ...], Tuple[Any, ...]]:
    result: Dict[Tuple[Any, ...], Tuple[Any, ...]] = {}
    raw_count = 0
    for key, value in pairs:
        raw_count += 1
        require(key not in result, f"预期数据“{title}”存在重复业务键：{key}")
        result[key] = value
    require(
        raw_count == len(result) == expected_count,
        f"预期数据“{title}”行数或唯一数不符：原始 {raw_count} 唯一 {len(result)} / 应 {expected_count}",
    )
    return result


def _check_keyed(
    title: str,
    rows_raw: Sequence[Sequence[Any]],
    *,
    key_cols: Tuple[str, ...],
    value_cols: Tuple[str, ...],
    expected: Mapping[Tuple[Any, ...], Tuple[Any, ...]],
    fmt: str = "xlsx",
    expected_width: Optional[int] = None,
) -> List[Dict[str, Any]]:
    header, rows = _sheet_table(rows_raw, title, expected_width=expected_width)
    missing = [col for col in key_cols + value_cols if col not in header]
    require(not missing, f"决策文件“{title}”缺少核对列：{missing}")
    seen: Dict[Tuple[Any, ...], Mapping[str, Any]] = {}
    for row in rows:
        key = tuple(row[c] for c in key_cols) if fmt == "csv" else tuple(norm_cell(row[c]) for c in key_cols)
        require(key not in seen, f"决策文件“{title}”存在重复业务键：{key}")
        seen[key] = row
    norm_exp: Dict[Tuple[Any, ...], Tuple[Any, ...]] = {}
    for k, v in expected.items():
        nk = tuple(csv_cell_str(p) for p in k) if fmt == "csv" else tuple(norm_cell(p) for p in k)
        require(nk not in norm_exp, f"决策文件“{title}”归一化预期键重复：{nk}")
        norm_exp[nk] = v
    require(seen.keys() == norm_exp.keys(), f"决策文件“{title}”业务键集合不一致：{len(seen)} / {len(norm_exp)}")
    for key, exp_vals in norm_exp.items():
        actual = seen[key]
        for col, exp in zip(value_cols, exp_vals):
            require(
                _same_value(actual[col], exp, fmt=fmt), f"“{title}”键 {key} 列“{col}”不一致：{actual[col]!r} != {exp!r}"
            )
    return rows


def _check_multiset(
    title: str,
    rows_raw: Sequence[Sequence[Any]],
    *,
    cols: Tuple[str, ...],
    expected: Iterable[Tuple[Any, ...]],
) -> int:
    header, rows = _sheet_table(rows_raw, title)
    missing = [col for col in cols if col not in header]
    require(not missing, f"决策文件“{title}”缺少核对列：{missing}")
    expected_list = list(expected)
    actual_c = Counter(tuple(norm_cell(row[c]) for c in cols) for row in rows)
    expected_c = Counter(tuple(norm_cell(v) for v in item) for item in expected_list)
    if actual_c != expected_c:
        require(
            False,
            f"决策 XLSX “{title}”行多重集不一致：实际 {len(rows)} / 应 {len(expected_list)}；"
            f"多余={list((actual_c - expected_c).elements())[:3]}；缺失={list((expected_c - actual_c).elements())[:3]}",
        )
    return len(rows)


def _fetch_paged(
    client: SampleClient, url_base: str, params: Mapping[str, Any]
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    base_params = {k: v for k, v in params.items() if v is not None}
    first_doc = client.document(url_base + "?" + urlencode({**base_params, "page": 1, "size": _PAGE_SIZE}))
    token = first_doc["meta"]["snapshot_ref"]
    first_data = dict(first_doc["data"])
    items = list(first_data["items"])
    merged_codes = dict(first_data["resource_business_codes"]) if "resource_business_codes" in first_data else None
    if merged_codes is not None:
        first_data["resource_business_codes"] = merged_codes
    page_info, page = first_data["page"], 1
    while page_info["has_more"]:
        page += 1
        next_doc = client.document(
            url_base + "?" + urlencode({**base_params, "page": page, "size": _PAGE_SIZE, "snapshot_ref": token})
        )
        require(next_doc["meta"]["snapshot_ref"] == token, f"分页续票 snapshot_ref 漂移：{url_base} 第 {page} 页")
        next_data = next_doc["data"]
        items.extend(next_data["items"])
        if merged_codes is not None and "resource_business_codes" in next_data:
            merged_codes.update(next_data["resource_business_codes"])
        page_info = next_data["page"]
    require(
        len(items) == page_info["total"], f"分页条数与 page.total 不符：{url_base} {len(items)} != {page_info['total']}"
    )
    return items, first_data


def _incomplete_batch_refs(batches: Sequence[Mapping[str, Any]], side_key: str) -> Set[str]:
    result: Set[str] = set()
    for row in batches:
        side = row[side_key]
        if (
            side["delivery_source"] not in ("completed_actual", "closed_out_actual")
            and side["completion_state"] != "complete"
        ):
            result.add(row["batch_ref"])
    return result


def _collect_decision_facts(client: SampleClient, run_ref: str, decision: Mapping[str, Any]) -> Dict[str, Any]:
    """Minimal HTTP detail reads for the 18-sheet decision workbook (zero redundant /completion-batches or /process paging)."""
    base = BASE + "/scheduling/runs/" + run_ref + "/decision"
    data = decision["data"]
    selected_ref = data["scope"]["selected_candidate_ref"]
    require(selected_ref is not None, "决策工作区缺少默认所选候选方案。")
    sel = {"selected_candidate_ref": selected_ref}

    batches, _ = _fetch_paged(client, base + "/batches", sel)
    operations, operations_head = _fetch_paged(client, base + "/operations", sel)
    machines, machines_head = _fetch_paged(client, base + "/resources", {**sel, "resource_kind": "machine"})
    operators, operators_head = _fetch_paged(client, base + "/resources", {**sel, "resource_kind": "operator"})
    require(machines_head["coverage"] == operators_head["coverage"], "设备与人员资源覆盖口径不一致。")
    preparation, _ = _fetch_paged(client, base + "/preparation", sel)
    changeovers, changeovers_head = _fetch_paged(client, base + "/changeovers", sel)

    batches_by_cand: Dict[str, List[Dict[str, Any]]] = {}
    remaining_by_cand: Dict[str, List[Dict[str, Any]]] = {}
    for cand in data["candidates"]:
        c_ref, c_label = cand["candidate_ref"], cand["label"]
        c_batches = (
            batches
            if c_ref == selected_ref
            else _fetch_paged(client, base + "/batches", {"selected_candidate_ref": c_ref})[0]
        )
        batches_by_cand[c_ref] = c_batches
        if _incomplete_batch_refs(c_batches, "after"):
            remaining_by_cand[c_label] = _fetch_paged(
                client, base + "/preparation", {"selected_candidate_ref": c_ref, "work_scope": "remaining"}
            )[0]
        else:
            remaining_by_cand[c_label] = []

    first_process = client.get(base + "/process")
    process_by_obj: Dict[str, Dict[str, Any]] = {first_process["selected_objective"]["name"]: first_process}
    for obj in first_process["objectives"]:
        if obj["name"] not in process_by_obj:
            process_by_obj[obj["name"]] = client.get(base + "/process?" + urlencode({"objective": obj["name"]}))

    return {
        "selected_ref": selected_ref,
        "batches": batches,
        "batches_by_candidate": batches_by_cand,
        "operations": operations,
        "operations_head": operations_head,
        "machines": machines,
        "operators": operators,
        "resources": machines + operators,
        "resources_heads": {"machine": machines_head, "operator": operators_head},
        "preparation": preparation,
        "changeovers": changeovers,
        "changeovers_head": changeovers_head,
        "remaining_by_candidate": remaining_by_cand,
        "process_head": first_process,
        "process_by_objective": process_by_obj,
    }


def _used_resource_keys(tasks: Sequence[Mapping[str, Any]]) -> Set[Tuple[str, str]]:
    keys: Set[Tuple[str, str]] = set()
    for row in tasks:
        for span in row_spans(row):
            if span.machine_ref is not None:
                keys.add(("machine", span.machine_ref))
            if span.operator_ref is not None:
                keys.add(("operator", span.operator_ref))
    return keys


def _verify_decision_completeness(
    v3: Mapping[str, Any],
    decision: Mapping[str, Any],
    facts: Mapping[str, Any],
    v2_tasks: Sequence[Mapping[str, Any]],
    v3_tasks: Sequence[Mapping[str, Any]],
    site_index: SiteIndex,
    changes: FieldChanges,
) -> None:
    """Verify independent full sets before exporting value reconciliation (A-01 & A-03)."""
    data = decision["data"]
    scope = data["scope"]

    # 1. 候选全集与排产运行结果一致
    run_cands = [(c["candidate_ref"], c["label"], c["task_count"]) for c in v3["run"]["candidates"]]
    dec_cands = [(c["candidate_ref"], c["label"], c["task_count"]) for c in data["candidates"]]
    require(
        len(run_cands) == len(dec_cands) == len({c[0] for c in dec_cands}) and set(dec_cands) == set(run_cands),
        f"决策候选身份/名称/工序数与运行结果不一致：{dec_cands} / {run_cands}",
    )

    # 2. 54 项指标目录与候选指标、推荐差异全集一致
    expected_metric_keys = set(METRIC_DEFINITIONS_BY_KEY)
    def_keys = [m["key"] for m in data["metric_definitions"]]
    require(
        len(def_keys) == len(expected_metric_keys) and set(def_keys) == expected_metric_keys,
        f"决策指标定义不是完整 {len(expected_metric_keys)} 项：{len(def_keys)}",
    )
    for cand in data["candidates"]:
        require(
            set(cand["metrics"]) == expected_metric_keys and set(cand["deltas"]) == expected_metric_keys,
            f"候选 {cand['label']} 指标或差值键与 {len(expected_metric_keys)} 项指标目录不一致。",
        )
    diff_keys = [e["metric_key"] for e in data["recommendation"]["current_comparison"]["all_differences"]]
    require(
        len(diff_keys) == len(expected_metric_keys) and set(diff_keys) == expected_metric_keys,
        f"推荐说明指标差异未覆盖全部 {len(expected_metric_keys)} 项指标：{len(diff_keys)}",
    )

    # 3. 94 批蓝图加急件全集（逐候选核批次号及永久引用）
    expected_batch_pairs = set(site_index.batch_refs.items()) | {
        (changes.urgent["business_code"], changes.urgent["batch_ref"])
    }
    require(
        scope["batch_count"] == len(expected_batch_pairs),
        f"决策比较范围批次数与蓝图加急件不符：{scope['batch_count']} / {len(expected_batch_pairs)}",
    )
    for cand in data["candidates"]:
        c_batches = facts["batches_by_candidate"][cand["candidate_ref"]]
        actual_pairs = {(r["batch_id"], r["batch_ref"]) for r in c_batches}
        require(
            len(c_batches) == len(expected_batch_pairs) and actual_pairs == expected_batch_pairs,
            f"候选 {cand['label']} /batches 缺失或重复批次：{len(c_batches)} / {len(expected_batch_pairs)}",
        )

    # 4. v3 工序全集（工序变化与准备需求）
    v3_op_refs = {row["operation_ref"] for row in v3_tasks}
    v2_op_refs = {row["operation_ref"] for row in v2_tasks}
    require(
        scope["operation_count"] == len(v3_op_refs),
        f"决策比较范围工序数与 v3 不符：{scope['operation_count']} / {len(v3_op_refs)}",
    )
    for name, rows in (("工序变化", facts["operations"]), ("准备需求", facts["preparation"])):
        op_refs = {r["operation_ref"] for r in rows}
        require(
            len(rows) == len(op_refs) == len(v3_op_refs) and op_refs == v3_op_refs,
            f"{name}明细未覆盖全部 v3 工序或存在重复：行 {len(rows)} 唯一 {len(op_refs)} / 应 {len(v3_op_refs)}",
        )

    # 5. 共同资源全集（scope.resource_refs 分设备、人员核唯一并集，含 v2/v3 在用资源）
    scope_machines = scope["resource_refs"]["machine"]
    scope_operators = scope["resource_refs"]["operator"]
    exp_machines = {("machine", ref) for ref in scope_machines}
    exp_operators = {("operator", ref) for ref in scope_operators}
    require(
        len(scope_machines) == len(exp_machines) and len(scope_operators) == len(exp_operators),
        "scope.resource_refs 存在重复资源引用。",
    )
    actual_machines = {(r["resource_kind"], r["resource_ref"]) for r in facts["machines"]}
    actual_operators = {(r["resource_kind"], r["resource_ref"]) for r in facts["operators"]}
    require(
        len(facts["machines"]) == len(exp_machines) and actual_machines == exp_machines,
        f"设备资源影响与 scope.resource_refs 不一致：{len(facts['machines'])} / {len(exp_machines)}",
    )
    require(
        len(facts["operators"]) == len(exp_operators) and actual_operators == exp_operators,
        f"人员资源影响与 scope.resource_refs 不一致：{len(facts['operators'])} / {len(exp_operators)}",
    )
    used_union = _used_resource_keys(v2_tasks) | _used_resource_keys(v3_tasks)
    scope_union = exp_machines | exp_operators
    site_union = {("machine", ref) for ref in site_index.machine_codes} | {
        ("operator", ref) for ref in site_index.operator_skills
    }
    require(
        used_union <= scope_union <= site_union,
        f"比较资源范围未涵盖 v2/v3 在用资源或越出蓝图目录：在用 {len(used_union)} 范围 {len(scope_union)} 蓝图 {len(site_union)}",
    )

    # 6. 覆盖与剩余按比较侧、来源与 v3-v2 差集独立核身份
    added_in_v3 = v3_op_refs - v2_op_refs
    require(
        added_in_v3 == set(changes.urgent["operation_refs"]),
        f"v3 相对 v2 新增工序不是急件工序集：{len(added_in_v3)} / {len(changes.urgent['operation_refs'])}",
    )
    baseline_available = data["baseline"]["state"] == "available"
    coverage = facts["resources_heads"]["machine"]["coverage"]
    if scope["comparison_mode"] == "admission_official" and baseline_available:
        before_missing = {r["operation_ref"] for r in facts["operations"] if r["before_state"]["status"] == "missing"}
        before_deferred = {r["operation_ref"] for r in facts["operations"] if r["before_state"]["status"] == "deferred"}
        require(
            before_missing == added_in_v3
            and before_deferred == set()
            and coverage["before"]["missing_formal_arrangements"] == [],
            f"对比基准覆盖工序与 v3-v2 差集不符：missing={len(before_missing)}/{len(added_in_v3)} deferred={len(before_deferred)}",
        )
        base_incomplete = _incomplete_batch_refs(facts["batches"], "before")
        require(
            base_incomplete == {changes.urgent["batch_ref"]},
            f"对比基准未排齐批次不是急件批次：{base_incomplete}",
        )
        base_remaining = {
            r["operation_ref"]
            for r in facts["preparation"]
            if r["batch_ref"] in base_incomplete
            and r["before"]["arrangement"] is None
            and r["before"]["allocation_state"] != "completed"
        }
        require(
            base_remaining == added_in_v3,
            f"对比基准剩余需求工序与急件工序集不符：{len(base_remaining)} / {len(added_in_v3)}",
        )
    after_missing = {r["operation_ref"] for r in facts["operations"] if r["after_state"]["status"] == "missing"}
    after_deferred = {r["operation_ref"] for r in facts["operations"] if r["after_state"]["status"] == "deferred"}
    require(
        after_missing == set() and after_deferred == set() and coverage["after"]["missing_formal_arrangements"] == [],
        f"完整所选方案不应有未排/缺料/缺失正式覆盖工序：missing={len(after_missing)} deferred={len(after_deferred)}",
    )
    for cand in data["candidates"]:
        incomplete = _incomplete_batch_refs(facts["batches_by_candidate"][cand["candidate_ref"]], "after")
        rem_rows = facts["remaining_by_candidate"][cand["label"]]
        if cand["completeness"] == "complete":
            require(
                not incomplete and not rem_rows,
                f"完整候选 {cand['label']} 不应有未排齐批次或剩余需求：{len(incomplete)} / {len(rem_rows)}",
            )
        else:
            rem_ops = [r["operation_ref"] for r in rem_rows]
            require(
                len(rem_ops) == len(set(rem_ops))
                and set(rem_ops) <= v3_op_refs
                and all(r["batch_ref"] in incomplete for r in rem_rows),
                f"部分候选 {cand['label']} 剩余需求身份越界或重复。",
            )

    # 7. 工种切换：reference 与 selected 两侧事件数分别等于对应 type_changeover_count.known_subtotal
    chg_summary = facts["changeovers_head"]["summary"]
    require(
        chg_summary["before"]["conflict_count"] == 0 and chg_summary["after"]["conflict_count"] == 0,
        f"工种切换存在预期外安排冲突：{chg_summary}",
    )
    side_counts = Counter(r["event_side"] for r in facts["changeovers"])
    require(set(side_counts) <= {"reference", "selected"}, f"工种切换存在未知事件侧：{dict(side_counts)}")
    expected_ref_chg = chg_summary["before"]["type_changeover_count"]["known_subtotal"]
    expected_sel_chg = chg_summary["after"]["type_changeover_count"]["known_subtotal"]
    sel_cand = next(c for c in data["candidates"] if c["candidate_ref"] == facts["selected_ref"])
    require(
        side_counts["reference"] == expected_ref_chg
        and side_counts["selected"] == expected_sel_chg
        and expected_sel_chg == sel_cand["metrics"]["type_changeover_count"]["known_subtotal"],
        "工种切换明细事件数与汇总 known_subtotal 不符："
        f"reference={side_counts['reference']}/{expected_ref_chg}, "
        f"selected={side_counts['selected']}/{expected_sel_chg}",
    )

    # 8. 搜索过程：方向全集、阶段尝试数守恒与采样保留点数上界（允许 >200 采样，不误判 == event_total_count）
    target_objectives = list(scope["run_options"]["target_objectives"])
    proc_objectives = [obj["name"] for obj in facts["process_head"]["objectives"]]
    require(
        len(target_objectives) == len(set(target_objectives))
        and proc_objectives == target_objectives
        and set(facts["process_by_objective"]) == set(target_objectives),
        f"过程优化方向与 scope.run_options.target_objectives 不一致：{proc_objectives} / {target_objectives}",
    )
    for name, head in facts["process_by_objective"].items():
        stage_decodes = sum(st["decodes"] for st in head["stages"])
        consumed = head["budget"]["objectives"][name]["consumed_decodes"]
        require(
            stage_decodes == consumed,
            f"方向 {name} 各阶段尝试次数之和不等于方向已尝试次数：{stage_decodes} != {consumed}",
        )
        points_count = len(head["progress"]["points"])
        event_total = head["progress"]["event_total_count"]
        require(
            points_count <= event_total and (event_total == 0) == (points_count == 0),
            f"方向 {name} 保留进步事件数与事件总数不自洽：{points_count} / {event_total}",
        )


def _candidate_label(decision: Mapping[str, Any], candidate_ref: Optional[str]) -> Optional[str]:
    if candidate_ref is None:
        return None
    return next(row["label"] for row in decision["data"]["candidates"] if row["candidate_ref"] == candidate_ref)


def _overview_expected(
    decision: Mapping[str, Any], *, selected_label: Optional[str], recommended_label: Optional[str]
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
    return _unique_expected(
        "方案总览",
        (
            (
                (cand["label"], mdef["label"]),
                (
                    *common,
                    mdef["unit"],
                    _pct(cand["metrics"][mdef["key"]]["value"])
                    if mdef["unit"] == "%"
                    else cand["metrics"][mdef["key"]]["value"],
                    _pct(cand["metrics"][mdef["key"]]["known_subtotal"])
                    if mdef["unit"] == "%"
                    else cand["metrics"][mdef["key"]]["known_subtotal"],
                    cand["metrics"][mdef["key"]]["known_count"],
                    cand["metrics"][mdef["key"]]["unknown_count"],
                    cand["metrics"][mdef["key"]]["total_count"],
                    _pct(cand["deltas"][mdef["key"]]["reference_value"])
                    if mdef["unit"] == "%"
                    else cand["deltas"][mdef["key"]]["reference_value"],
                    _pct(cand["deltas"][mdef["key"]]["value"])
                    if mdef["unit"] == "%"
                    else cand["deltas"][mdef["key"]]["value"],
                ),
            )
            for cand in data["candidates"]
            for mdef in data["metric_definitions"]
        ),
        expected_count=len(data["candidates"]) * len(data["metric_definitions"]),
    )


def _reconcile_impact_sheets(
    sheets: Mapping[str, List[Tuple[Any, ...]]],
    decision: Mapping[str, Any],
    facts: Mapping[str, Any],
    v3_tasks: Sequence[Mapping[str, Any]],
) -> int:
    """Verify sheets 2..6: 批次影响, 工序变化, 资源影响, 覆盖工序, 准备需求."""
    data = decision["data"]
    baseline_available = data["baseline"]["state"] == "available"
    checked = 0

    checked += len(
        _check_keyed(
            "批次影响",
            sheets["批次影响"],
            key_cols=("批次号",),
            value_cols=(
                "零件编号",
                "数量",
                "交期",
                "工序总数",
                "对比基准已排工序数",
                "所选已排工序数",
                "对比基准未排工序数",
                "所选未排工序数",
                "对比基准超期（小时）",
                "所选超期（小时）",
                "超期变化（小时）",
            ),
            expected=_unique_expected(
                "批次影响",
                (
                    (
                        (r["batch_id"],),
                        (
                            r["part_no"],
                            r["quantity"],
                            r["due_date"],
                            r["after"]["operation_count"],
                            r["before"]["scheduled_operation_count"],
                            r["after"]["scheduled_operation_count"],
                            r["before"]["unscheduled_operation_count"],
                            r["after"]["unscheduled_operation_count"],
                            r["before"]["delay_hours"],
                            r["after"]["delay_hours"],
                            r["delay_delta_hours"],
                        ),
                    )
                    for r in facts["batches"]
                ),
                expected_count=len(facts["batches"]),
            ),
        )
    )

    op_codes = facts["operations_head"]["resource_business_codes"]
    v3_by_op = {r["operation_ref"]: r for r in v3_tasks}
    op_pairs: List[Tuple[Tuple[Any, ...], Tuple[Any, ...]]] = []
    for r in facts["operations"]:
        b, a = r["before"], r["after"]
        if facts["selected_ref"] == data["recommendation"]["candidate_ref"] and a is not None:
            adopted = v3_by_op[r["operation_ref"]]
            require(
                (a["start"], a["end"]) == (adopted["start"], adopted["end"]),
                f"决策工序起止与 v3 采用不一致：{r['operation_ref']}",
            )
        op_pairs.append(
            (
                (r["batch_label"], r["sequence"], r["process_label"], r["piece_id"]),
                (
                    r["quantity"],
                    None if b is None else local_time_str(b["start"]),
                    None if a is None else local_time_str(a["start"]),
                    r["start_delta_hours"],
                    None if b is None else local_time_str(b["end"]),
                    None if a is None else local_time_str(a["end"]),
                    r["end_delta_hours"],
                    occupied_resource_str(b, "machine", op_codes),
                    occupied_resource_str(a, "machine", op_codes),
                    occupied_resource_str(b, "operator", op_codes),
                    occupied_resource_str(a, "operator", op_codes),
                    occupied_resource_str(b, "supplier", op_codes),
                    occupied_resource_str(a, "supplier", op_codes),
                ),
            )
        )
    checked += len(
        _check_keyed(
            "工序变化",
            sheets["工序变化"],
            key_cols=("批次号", "工序号", "工序名称", "分件编号"),
            value_cols=(
                "数量",
                "对比基准开始",
                "所选开始",
                "开始变化（小时）",
                "对比基准结束",
                "所选结束",
                "结束变化（小时）",
                "对比基准设备",
                "所选设备",
                "对比基准人员",
                "所选人员",
                "对比基准供方",
                "所选供方",
            ),
            expected=_unique_expected("工序变化", op_pairs, expected_count=len(facts["operations"])),
        )
    )

    res_codes = {
        **facts["resources_heads"]["machine"]["resource_business_codes"],
        **facts["resources_heads"]["operator"]["resource_business_codes"],
    }
    checked += len(
        _check_keyed(
            "资源影响",
            sheets["资源影响"],
            key_cols=("资源类型", "资源编码", "资源名称"),
            value_cols=(
                "对比基准可排总时长（小时）",
                "所选可排总时长（小时）",
                "变化可排总时长（小时）",
                "对比基准班表内已占时间（小时）",
                "所选班表内已占时间（小时）",
                "变化班表内已占时间（小时）",
                "对比基准安排工序数",
                "所选安排工序数",
                "对比基准班内冲突时长（小时）",
                "所选班内冲突时长（小时）",
            ),
            expected=_unique_expected(
                "资源影响",
                (
                    (
                        (DISPLAY_NAMES[r["resource_kind"]], res_codes[r["resource_ref"]], r["label"]),
                        (
                            r["before"]["available_hours"],
                            r["after"]["available_hours"],
                            r["deltas"]["available_hours"],
                            r["before"]["occupied_hours"],
                            r["after"]["occupied_hours"],
                            r["deltas"]["occupied_hours"],
                            r["before"]["operation_count"],
                            r["after"]["operation_count"],
                            r["before"]["overlap_hours"],
                            r["after"]["overlap_hours"],
                        ),
                    )
                    for r in facts["resources"]
                ),
                expected_count=len(facts["resources"]),
            ),
        )
    )

    coverage = facts["resources_heads"]["machine"]["coverage"]
    op_by_ref = {r["operation_ref"]: r for r in facts["operations"]}
    cov_expected: List[Tuple[Any, ...]] = []
    for side_key, side_label in (
        (("before", "对比基准"), ("after", "所选")) if baseline_available else (("after", "所选"),)
    ):
        side_cov = coverage[side_key]
        seen_missing: Set[str] = set()
        for arr in side_cov["missing_formal_arrangements"]:
            op_ref = arr["operation_ref"]
            if op_ref not in seen_missing:
                seen_missing.add(op_ref)
                info = op_by_ref[op_ref]
                cov_expected.append(
                    (
                        side_label,
                        "缺失正式",
                        info["batch_label"],
                        info["sequence"],
                        info["process_label"],
                        info["piece_id"],
                    )
                )
        require(
            len(seen_missing) == side_cov["missing_formal_operation_count"], f"覆盖工序缺失正式条数不符：{side_key}"
        )
        state_field = "before_state" if side_key == "before" else "after_state"
        unplanned, deferred = 0, 0
        for r in facts["operations"]:
            st = r[state_field]["status"]
            if st in ("missing", "deferred"):
                unplanned += st == "missing"
                deferred += st == "deferred"
                kind_lbl = "其他未安排" if st == "missing" else "缺料未安排"
                cov_expected.append(
                    (side_label, kind_lbl, r["batch_label"], r["sequence"], r["process_label"], r["piece_id"])
                )
        require(
            unplanned == side_cov["unplanned_operation_count"] and deferred == side_cov["deferred_operation_count"],
            f"覆盖工序未排/缺料计数与资源覆盖不符：{side_key}",
        )
    checked += _check_multiset(
        "覆盖工序",
        sheets["覆盖工序"],
        cols=("比较侧", "分类", "批次号", "工序号", "工序名称", "分件编号"),
        expected=cov_expected,
    )

    checked += len(
        _check_keyed(
            "准备需求",
            sheets["准备需求"],
            key_cols=("批次号", "工序号", "工序名称", "分件编号"),
            value_cols=(
                "所选需求目标量",
                "所选准备标准工时",
                "所选加工标准工时",
                "所选所需标准工时",
                "所选外协周期天",
                "对比基准所需标准工时",
                "所需标准工时变化",
            ),
            expected=_unique_expected(
                "准备需求",
                (
                    (
                        (r["batch_label"], r["sequence"], r["process_label"], r["piece_id"]),
                        (
                            r["after"]["target_quantity"],
                            r["after"]["setup_standard_hours"],
                            r["after"]["processing_standard_hours"],
                            r["after"]["required_standard_hours"],
                            r["after"]["external_cycle_days"],
                            r["before"]["required_standard_hours"],
                            r["deltas"]["required_standard_hours"]["value"],
                        ),
                    )
                    for r in facts["preparation"]
                ),
                expected_count=len(facts["preparation"]),
            ),
        )
    )
    return checked


def _reconcile_schedule_sheets(
    sheets: Mapping[str, List[Tuple[Any, ...]]],
    decision: Mapping[str, Any],
    facts: Mapping[str, Any],
) -> int:
    """Verify sheets 7..10: 工种切换, 推荐说明, 工序安排, 剩余需求."""
    data = decision["data"]
    baseline_available = data["baseline"]["state"] == "available"
    checked = 0

    chg_codes = facts["changeovers_head"]["resource_business_codes"]
    checked += _check_multiset(
        "工种切换",
        sheets["工种切换"],
        cols=(
            "事件侧",
            "设备编码",
            "设备序列位置",
            "前序批次号",
            "前序工序名称",
            "前序开始",
            "前序结束",
            "后序批次号",
            "后序工序名称",
            "后序开始",
            "后序结束",
        ),
        expected=[
            (
                CHANGEOVER_SIDE_LABELS[r["event_side"]],
                chg_codes[r["machine_ref"]],
                r["sequence"],
                r["previous"]["batch_label"],
                r["previous"]["process_label"],
                local_time_str(r["previous_start"]),
                local_time_str(r["previous_end"]),
                r["next"]["batch_label"],
                r["next"]["process_label"],
                local_time_str(r["next_start"]),
                local_time_str(r["next_end"]),
            )
            for r in facts["changeovers"]
        ],
    )

    rec, basis = data["recommendation"], data["selection_basis"]
    rec_type = rec["recommendation_type"]
    rec_expected: List[Tuple[Any, ...]] = [
        (
            "推荐结论",
            "推荐结论",
            None,
            None,
            None if rec_type is None else RECOMMENDATION_TYPE_LABELS[rec_type],
            None,
            None,
        )
    ]
    rec_expected.extend(
        ("选择依据", e["label"], e["unit"], None, e["selected_value"], None, None)
        for e in basis["explanation"]["entries"]
    )
    rec_expected.extend(
        ("依据缺项", "推荐依据缺少资料", None, None, None, None, None) for _ in basis["explanation"]["issues"]
    )
    for e in rec["current_comparison"]["all_differences"]:
        is_pct = e["unit"] == "%"
        rec_expected.append(
            (
                "指标差异",
                e["label"],
                e["unit"],
                _pct(e["reference_value"]) if is_pct else e["reference_value"],
                _pct(e["selected_value"]) if is_pct else e["selected_value"],
                _pct(e["value"]) if is_pct else e["value"],
                None,
            )
        )
        rec_expected.extend(("关联依据", e["label"], None, None, None, None, s["label"]) for s in e["supporting_refs"])
    checked += _check_multiset(
        "推荐说明",
        sheets["推荐说明"],
        cols=("记录类型", "名称", "单位", "对比基准值", "推荐方案值", "差值（推荐方案减对比基准）", "关联依据"),
        expected=rec_expected,
    )

    comp_pairs: List[Tuple[Tuple[Any, ...], Tuple[Any, ...]]] = []
    for cand in data["candidates"]:
        for r in facts["batches_by_candidate"][cand["candidate_ref"]]:
            a = r["after"]
            comp_pairs.append(
                (
                    (BASELINE_KIND_LABELS["candidate"], cand["label"], r["batch_id"]),
                    (
                        r["due_date"],
                        a["delay_hours"],
                        a["operation_count"],
                        a["scheduled_operation_count"],
                        a["ordinary_unscheduled_operation_count"],
                        a["deferred_operation_count"],
                    ),
                )
            )
    if data["scope"]["comparison_mode"] == "admission_official":
        base_label = data["baseline"]["label"]
        for r in facts["batches"]:
            b = r["before"]
            comp_pairs.append(
                (
                    (BASELINE_KIND_LABELS["admission_official"], base_label, r["batch_id"]),
                    (
                        r["due_date"],
                        b["delay_hours"],
                        b["operation_count"],
                        b["scheduled_operation_count"],
                        b["ordinary_unscheduled_operation_count"],
                        b["deferred_operation_count"],
                    ),
                )
            )
    checked += len(
        _check_keyed(
            "工序安排",
            sheets["工序安排"],
            key_cols=("安排来源类型", "候选名称", "批次号"),
            value_cols=("交期", "超期小时", "工序总数", "已排工序数", "其他未安排工序数", "缺料未安排工序数"),
            expected=_unique_expected("工序安排", comp_pairs, expected_count=len(comp_pairs)),
        )
    )

    rem_expected: List[Tuple[Any, ...]] = []
    for cand in data["candidates"]:
        incomplete = _incomplete_batch_refs(facts["batches_by_candidate"][cand["candidate_ref"]], "after")
        for r in facts["remaining_by_candidate"][cand["label"]]:
            a = r["after"]
            if r["batch_ref"] in incomplete and a["arrangement"] is None and a["allocation_state"] != "completed":
                rem_expected.append(
                    (
                        cand["label"],
                        r["batch_label"],
                        r["sequence"],
                        r["process_label"],
                        r["piece_id"],
                        a["target_quantity"],
                        a["setup_standard_hours"],
                        a["processing_standard_hours"],
                        a["required_standard_hours"],
                    )
                )
    if data["scope"]["comparison_mode"] == "admission_official" and baseline_available:
        base_label = data["baseline"]["label"]
        incomplete = _incomplete_batch_refs(facts["batches"], "before")
        for r in facts["preparation"]:
            b = r["before"]
            if r["batch_ref"] in incomplete and b["arrangement"] is None and b["allocation_state"] != "completed":
                rem_expected.append(
                    (
                        base_label,
                        r["batch_label"],
                        r["sequence"],
                        r["process_label"],
                        r["piece_id"],
                        b["target_quantity"],
                        b["setup_standard_hours"],
                        b["processing_standard_hours"],
                        b["required_standard_hours"],
                    )
                )
    checked += _check_multiset(
        "剩余需求",
        sheets["剩余需求"],
        cols=(
            "候选名称",
            "批次号",
            "工序号",
            "工序名称",
            "分件编号",
            "需求目标量",
            "准备标准工时",
            "加工标准工时",
            "所需标准工时",
        ),
        expected=rem_expected,
    )
    return checked


def _reconcile_process_and_meta_sheets(
    sheets: Mapping[str, List[Tuple[Any, ...]]],
    decision: Mapping[str, Any],
    facts: Mapping[str, Any],
    *,
    selected_label: Optional[str],
    recommended_label: Optional[str],
) -> Tuple[int, Dict[str, Any]]:
    """Verify sheets 11..18 (process, scopes, definitions, structured scope KV) and return process exports for DB."""
    data = decision["data"]
    p_head = facts["process_head"]
    p_budget, p_cand = p_head["budget"], p_head["candidate"]
    checked = 0

    checked += _check_multiset(
        "共同计算",
        sheets["共同计算"],
        cols=(
            "共同总耗时（毫秒）",
            "尝试方案上限",
            "已尝试方案次数",
            "已复用方案次数",
            "首个完整解序号",
            "查看过程候选名称",
            "查看过程候选首次发现序号",
        ),
        expected=[
            (
                p_head["summary"]["elapsed_ms"],
                p_budget["budget_decodes"],
                p_budget["consumed_decodes"],
                p_budget["reused_decodes"],
                p_head["summary"]["first_complete_seq"],
                p_cand["label"],
                p_cand["first_found_seq"],
            )
        ],
    )

    budget_cols = (
        "主指标",
        "主指标单位",
        "方向分配尝试次数",
        "方向已尝试次数",
        "首次评分改善序号",
        "最后评分改善序号",
        "进展事件总数",
    )
    budget_rows = _check_keyed(
        "目标预算",
        sheets["目标预算"],
        key_cols=("优化方向名称",),
        value_cols=budget_cols,
        expected=_unique_expected(
            "目标预算",
            (
                (
                    (head["selected_objective"]["label"],),
                    (
                        head["selected_objective"]["primary_metric_label"],
                        head["selected_objective"]["unit"],
                        head["budget"]["objectives"][name]["allotted_decodes"],
                        head["budget"]["objectives"][name]["consumed_decodes"],
                        head["summary"]["first_improvement_seq"],
                        head["summary"]["last_improvement_seq"],
                        head["progress"]["event_total_count"],
                    ),
                )
                for name, head in facts["process_by_objective"].items()
            ),
            expected_count=len(facts["process_by_objective"]),
        ),
    )
    checked += len(budget_rows)
    exported_budgets = {
        r["优化方向名称"]: (
            r["方向分配尝试次数"],
            r["方向已尝试次数"],
            r["首次评分改善序号"],
            r["最后评分改善序号"],
            r["进展事件总数"],
        )
        for r in budget_rows
    }

    # 13. 进步事件（按方向保序核对，含阶段标签，允许同 seq 多事件，禁止去重）
    ev_h, ev_rows = _sheet_table(sheets["进步事件"], "进步事件")
    ev_cols = ("优化方向名称", "方案尝试序号", "阶段", "评价范围编号", "业务主值") + tuple(
        f"评分分量{i}" for i in range(6)
    )
    require(all(c in ev_h for c in ev_cols), f"“进步事件”缺少列：{ev_h}")
    actual_by_obj: Dict[str, List[Tuple[Any, ...]]] = defaultdict(list)
    for row in ev_rows:
        actual_by_obj[row["优化方向名称"]].append(tuple(norm_cell(row[c]) for c in ev_cols))
    expected_by_obj = {
        head["selected_objective"]["label"]: [
            tuple(
                norm_cell(v)
                for v in (
                    head["selected_objective"]["label"],
                    pt["seq"],
                    SEARCH_STAGE_LABELS[pt["phase"]],
                    pt["scope_ref"],
                    pt["primary_value"],
                    *(pt["score"][i] if i < len(pt["score"]) else None for i in range(6)),
                )
            )
            for pt in head["progress"]["points"]
        ]
        for head in facts["process_by_objective"].values()
    }
    require(actual_by_obj == expected_by_obj, "决策 XLSX “进步事件”按方向保序对账（含阶段）不一致。")
    checked += len(ev_rows)

    stage_val_cols = ("阶段首个序号", "阶段末个序号", "阶段尝试次数", "阶段评分改善次数")
    stage_pairs = [
        (
            (head["selected_objective"]["label"], SEARCH_STAGE_LABELS[st["phase"]]),
            (st["first_seq"], st["last_seq"], st["decodes"], st["improvements"]),
        )
        for head in facts["process_by_objective"].values()
        for st in head["stages"]
    ]
    st_rows = _check_keyed(
        "搜索阶段",
        sheets["搜索阶段"],
        key_cols=("优化方向名称", "阶段"),
        value_cols=stage_val_cols,
        expected=_unique_expected("搜索阶段", stage_pairs, expected_count=len(stage_pairs)),
    )
    checked += len(st_rows)
    exported_stages = {(r["优化方向名称"], r["阶段"]): tuple(r[c] for c in stage_val_cols) for r in st_rows}

    sc_cols = ("评分明细完整", "本次工序已排齐", "已排工序成员数", "排齐批次成员数")
    sc_rows = _check_keyed(
        "评价范围",
        sheets["评价范围"],
        key_cols=("评价范围编号",),
        value_cols=sc_cols,
        expected=_unique_expected(
            "评价范围",
            (
                (
                    (ref,),
                    (
                        boolean_str(sc["components_known"]),
                        boolean_str(sc["is_complete"]),
                        sc["scheduled_operation_count"],
                        sc["complete_batch_count"],
                    ),
                )
                for ref, sc in p_head["scopes"].items()
            ),
            expected_count=len(p_head["scopes"]),
        ),
    )
    checked += len(sc_rows)
    exported_scopes = [tuple(r[c] for c in ("评价范围编号",) + sc_cols) for r in sc_rows]

    mem_h, mem_rows = _sheet_table(sheets["范围成员"], "范围成员")
    mem_cols = ("评价范围编号", "成员类型", "成员顺序", "批次号", "工序号", "工序名称", "分件编号")
    require(all(c in mem_h for c in mem_cols), f"“范围成员”缺少核心列：{mem_h}")
    expected_mem_total = sum(
        sc["scheduled_operation_count"] + sc["complete_batch_count"] for sc in p_head["scopes"].values()
    )
    require(
        len(mem_rows)
        == len({(r["评价范围编号"], r["成员类型"], r["成员顺序"]) for r in mem_rows})
        == expected_mem_total,
        f"“范围成员”行数或唯一键不符：{len(mem_rows)} / {expected_mem_total}",
    )
    checked += len(mem_rows)
    exported_members = [tuple(r[c] for c in mem_cols) for r in mem_rows]

    _check_keyed(
        "指标计算方式",
        sheets["指标计算方式"],
        key_cols=("指标",),
        value_cols=("单位", "精度", "常用指标"),
        expected=_unique_expected(
            "指标计算方式",
            (
                ((i["label"],), (i["unit"], i["precision"], boolean_str(i["common"])))
                for i in data["metric_definitions"]
            ),
            expected_count=len(METRIC_DEFINITIONS_BY_KEY),
        ),
    )

    scope_kv_rows = sheets["比较范围"]
    kv: Dict[str, Any] = {}
    for idx, raw in enumerate(scope_kv_rows, 1):
        require(
            len(raw) == 2 and type(raw[0]) is str and bool(raw[0]) and raw[0] not in kv,
            f"“比较范围”第 {idx} 行非法或重复：{raw!r}",
        )
        kv[raw[0]] = raw[1]
    require(
        len(scope_kv_rows) == len(kv) == _SCOPE_KV_EXPECTED_ROWS,
        f"决策 XLSX “比较范围”应为恰好 {_SCOPE_KV_EXPECTED_ROWS} 个唯一键：实际 {len(scope_kv_rows)} 行 / {len(kv)} 键",
    )
    scope, baseline = data["scope"], data["baseline"]
    expected_kv = {
        "读取时间": local_time_str(decision["meta"]["as_of"]),
        "对比基准": baseline["label"],
        "对比基准正式计划版本": baseline["version"],
        "所选方案": selected_label,
        "推荐方案": recommended_label,
        "范围开始": local_time_str(scope["range_start"]),
        "范围结束": local_time_str(scope["range_end"]),
        "批次数": scope["batch_count"],
        "工序数": scope["operation_count"],
        "共同设备数": len(scope["resource_refs"]["machine"]),
        "共同人员数": len(scope["resource_refs"]["operator"]),
    }
    for k, exp_v in expected_kv.items():
        require(k in kv and _same_value(kv[k], exp_v), f"“比较范围”键 {k!r} 不一致：{kv.get(k)!r} != {exp_v!r}")
    return checked, {
        "exported_budgets": exported_budgets,
        "exported_progress": dict(actual_by_obj),
        "exported_stages": exported_stages,
        "exported_scopes": exported_scopes,
        "exported_members": exported_members,
    }


def _check_download_headers(
    headers: Mapping[str, str], *, run_ref: str, snapshot_ref: str, expected_row_count: int, label: str
) -> None:
    require(
        headers.get("x-workbench-run-ref") == run_ref
        and headers.get("x-workbench-snapshot-ref") == snapshot_ref
        and headers.get("x-workbench-row-count") == str(expected_row_count),
        f"{label} 响应头不匹配：{headers.get('x-workbench-run-ref')}/{headers.get('x-workbench-snapshot-ref')}/{headers.get('x-workbench-row-count')}",
    )


def _exports(
    client: SampleClient,
    v2: Mapping[str, Any],
    v3: Dict[str, Any],
    document: Dict[str, Any],
    site_index: SiteIndex,
    changes: FieldChanges,
) -> Dict[str, Any]:
    official = verify_exports(client, document, BASE + "/plans/" + v3["plan"]["plan_ref"], None, "v3-official")
    decision = v3["candidate"]["decision"]
    run_ref, token = v3["run"]["run_ref"], decision["meta"]["snapshot_ref"]
    path = BASE + "/scheduling/runs/" + run_ref + "/decision/export?"
    xlsx, xlsx_headers = client.download(path + urlencode({"format": "xlsx", "section": "all", "snapshot_ref": token}))
    selected_label = _candidate_label(decision, decision["data"]["scope"]["selected_candidate_ref"])
    recommended_label = _candidate_label(decision, decision["data"]["recommendation"]["candidate_ref"])
    sheets = _decision_sheets(xlsx)
    facts = _collect_decision_facts(client, run_ref, decision)
    _verify_decision_completeness(
        v3, decision, facts, v2["document"]["data"]["tasks"], document["data"]["tasks"], site_index, changes
    )
    expected_overview = _overview_expected(decision, selected_label=selected_label, recommended_label=recommended_label)
    require(bool(expected_overview), "决策工作区没有候选或指标，总览无从核对。")
    overview_cols = (
        "对比基准",
        "所选方案",
        "推荐方案",
        "范围开始",
        "范围结束",
        "单位",
        "数值",
        "已知小计",
        "已知数量",
        "未知数量",
        "总数量",
        "对比基准数值",
        "差值（候选减对比基准）",
    )
    overview = len(
        _check_keyed(
            "方案总览",
            sheets["方案总览"],
            key_cols=("候选名称", "指标"),
            value_cols=overview_cols,
            expected=expected_overview,
            fmt="xlsx",
        )
    )
    decision_rows = _reconcile_impact_sheets(sheets, decision, facts, document["data"]["tasks"])
    decision_rows += _reconcile_schedule_sheets(sheets, decision, facts)
    proc_rows, exported_process = _reconcile_process_and_meta_sheets(
        sheets, decision, facts, selected_label=selected_label, recommended_label=recommended_label
    )
    decision_rows += proc_rows
    # 放到明细首读与续票之后下载 CSV，直接复用原总览 snapshot_ref 证明总览票仍有效（省去单独 /summary 复验）。
    overview_csv, csv_headers = client.download(
        path + urlencode({"format": "csv", "section": "overview", "snapshot_ref": token})
    )
    csv_rows = list(csv.reader(io.StringIO(overview_csv.decode("utf-8-sig"))))
    require(
        bool(csv_rows) and csv_rows[0] == list(sheets["方案总览"][0]),
        f"决策 CSV 总览表头与 XLSX 方案总览不一致：{csv_rows[0] if csv_rows else None}",
    )
    _check_keyed(
        "决策 CSV 总览",
        csv_rows,
        key_cols=("候选名称", "指标"),
        value_cols=overview_cols,
        expected=expected_overview,
        fmt="csv",
        expected_width=DECISION_SHEET_WIDTHS["方案总览"],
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
        expected_row_count=len(expected_overview),
        label="决策 CSV 总览",
    )
    return {
        "plan_csv_rows": official["csv"]["rows"],
        "plan_xlsx_rows": official["xlsx"]["rows"],
        "decision_sheets": len(sheets),
        "overview_rows": overview,
        "decision_rows": decision_rows,
        "selected_candidate_ref": facts["selected_ref"],
        **exported_process,
    }


def _whole_plan_document(client: SampleClient, v3: Mapping[str, Any]) -> Dict[str, Any]:
    """Reuse ``v3["document"]`` when it already carries a whole-plan snapshot and provenance; otherwise fetch once."""
    doc = v3["document"]
    if doc["meta"]["snapshot_ref"] is not None and "provenance" in doc["data"]:
        return doc
    return client.document(BASE + "/plans/" + v3["plan"]["plan_ref"] + "/workspace")


def reconcile_readouts(
    client: SampleClient,
    summary: Summary,
    plans: Sequence[Dict[str, Any]],
    merged_external_groups: Mapping[MergedGroupKey, str],
    site_index: SiteIndex,
    changes: FieldChanges,
) -> Dict[str, Any]:
    """Reconcile v3 Gantt critical chain, 70-resource capacity, history/trend, and 18-sheet exports via HTTP."""
    v2, v3 = plans[-2], plans[-1]
    plan_ref = v3["plan"]["plan_ref"]
    document = _whole_plan_document(client, v3)
    token = document["meta"]["snapshot_ref"]
    tasks = document["data"]["tasks"]
    with summary.step("C3", "正式甘特关键链（采用时冻结）") as facts:
        gantt = _gantt(client, plan_ref, token, tasks, merged_external_groups)
        facts.append("节点{nodes} 关键工序{critical} 关键边{edges}".format(**gantt))
    with summary.step("C3", "资源负荷 / 利用率 CMD_PROJECT") as facts:
        load = _capacity(client, plan_ref, token, tasks)
        facts.append("资源{} 最忙 {} {:.1%}".format(load["resources"], load["busiest"], load["utilization"]))
    with summary.step("C3", "历史目录与走势") as facts:
        history = _history(client, plans, document)
        facts.append("版本{} 来源 候选/试调/候选 走势{}条".format(history["versions"], history["trend"]))
    with summary.step("C3", "正式计划 / 决策导出（18 表结构+真值）") as facts:
        files = _exports(client, v2, v3, document, site_index, changes)
        facts.append("计划CSV{plan_csv_rows}行 XLSX{plan_xlsx_rows}行".format(**files))
        facts.append(
            "决策XLSX {decision_sheets}表 总览{overview_rows}行 = CSV 其余业务表{decision_rows}行".format(**files)
        )
    return {
        "gantt_graph": gantt["graph"],
        "selected_candidate_ref": files["selected_candidate_ref"],
        "exported_budgets": files["exported_budgets"],
        "exported_progress": files["exported_progress"],
        "exported_stages": files["exported_stages"],
        "exported_scopes": files["exported_scopes"],
        "exported_members": files["exported_members"],
    }
