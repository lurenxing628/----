"""Stage C3: the current formal plan read four ways -- the Gantt critical chain frozen at adoption, the resource load
projected by ``CMD_PROJECT``, the history catalog and trend, the file exports -- each reconciled with the plan rows."""

import csv
import io
import math
from collections import Counter
from typing import Any, Dict, List, Mapping, Sequence, Tuple
from urllib.parse import urlencode

import openpyxl

from web.bootstrap.sample_constraint_checks import require
from web.bootstrap.sample_exports import verify_exports
from web.bootstrap.sample_http import BASE, SampleClient

from .report import Summary
from .site import download

SOURCE_KINDS = ["candidate_adoption", "trial_adoption", "candidate_adoption"]
#: 决策导出 section=all 的 XLSX 工作表与次序：16 张业务表（core/services/workbench/run/decision_export.py
#: ``write_run_decision_export`` 按分区写入，含推荐与计算过程各表），末两张是指标计算方式与比较范围键值表。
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


def _overview(rows: Sequence[Sequence[Any]], run_ref: str, expected: Counter, label: str) -> int:
    """One overview table (header row first): every row of run ``run_ref``, one per candidate and metric."""
    header, body = list(rows[0]), rows[1:]
    require({"排产编号", "候选编号", "指标"} <= set(header), f"{label} 表头缺排产编号、候选编号或指标：{header}")
    run, candidate, metric = (header.index(name) for name in ("排产编号", "候选编号", "指标"))
    require(all(row[run] == run_ref for row in body), f"{label} 有不属于排产 {run_ref} 的行。")
    pairs = Counter((row[candidate], row[metric]) for row in body)
    require(
        pairs == expected, f"{label} 的候选 × 指标行与决策工作区不一致：{len(body)} 行 / 应 {sum(expected.values())} 行"
    )
    return len(body)


def _decision_sheets(xlsx: bytes) -> Dict[str, List[Tuple[Any, ...]]]:
    workbook = openpyxl.load_workbook(io.BytesIO(xlsx), read_only=True, data_only=True)
    try:
        require(workbook.sheetnames == DECISION_SHEETS, f"决策 XLSX 的工作表不是完整的 18 张：{workbook.sheetnames}")
        sheets = {}
        for title in workbook.sheetnames:
            sheet = workbook[title]
            # A write-only workbook records no sheet size, so a read-only row ends at its last written cell; every row
            # is read as wide as the first one (the header, or the comparison scope's first key and value).
            width = len(next(sheet.iter_rows(values_only=True)))
            sheets[title] = list(sheet.iter_rows(values_only=True, max_col=width))
        return sheets
    finally:
        workbook.close()


def _decision_tables(sheets: Mapping[str, List[Tuple[Any, ...]]], decision: Mapping[str, Any], run_ref: str) -> int:
    """The comparison scope names the run, the selected and the recommended candidate of the decision workspace, and
    every row of the business tables after the overview belongs to the run; returns those rows."""
    scope = {row[0]: row[1] for row in sheets["比较范围"]}
    data = decision["data"]
    require(
        (scope["排产编号"], scope["所选方案编号"], scope["推荐方案编号"])
        == (run_ref, data["scope"]["selected_candidate_ref"], data["recommendation"]["candidate_ref"]),
        "决策 XLSX 的比较范围与决策工作区不一致：{}".format(
            {key: scope[key] for key in ("排产编号", "所选方案编号", "推荐方案编号")}
        ),
    )
    checked = 0
    for title in DECISION_SHEETS[1:-2]:
        header, body = list(sheets[title][0]), sheets[title][1:]
        require("排产编号" in header, f"决策 XLSX 的“{title}”表头缺排产编号。")
        run = header.index("排产编号")
        require(all(row[run] == run_ref for row in body), f"决策 XLSX 的“{title}”有不属于排产 {run_ref} 的行。")
        checked += len(body)
    require(len(sheets["批次影响"]) > 1 and len(sheets["工序变化"]) > 1, "决策 XLSX 的批次影响或工序变化没有数据行。")
    return checked


def _exports(client: SampleClient, v3: Dict[str, Any], document: Dict[str, Any]) -> Dict[str, int]:
    official = verify_exports(client, document, BASE + "/plans/" + v3["plan"]["plan_ref"], None, "v3-official")
    decision = v3["candidate"]["decision"]
    run_ref = v3["run"]["run_ref"]
    path = BASE + "/scheduling/runs/" + run_ref + "/decision/export?"
    token = decision["meta"]["snapshot_ref"]
    xlsx = download(client, path + urlencode({"format": "xlsx", "section": "all", "snapshot_ref": token}))
    overview_csv = download(client, path + urlencode({"format": "csv", "section": "overview", "snapshot_ref": token}))
    expected = Counter(
        (candidate["candidate_ref"], metric["label"])
        for candidate in decision["data"]["candidates"]
        for metric in decision["data"]["metric_definitions"]
    )
    require(bool(expected), "决策工作区没有候选或指标，总览无从核对。")
    sheets = _decision_sheets(xlsx)
    overview = _overview(sheets["方案总览"], run_ref, expected, "决策 XLSX 方案总览")
    csv_rows = list(csv.reader(io.StringIO(overview_csv.decode("utf-8-sig"))))
    _overview(csv_rows, run_ref, expected, "决策 CSV 总览")
    return {
        "plan_csv_rows": official["csv"]["rows"],
        "plan_xlsx_rows": official["xlsx"]["rows"],
        "decision_sheets": len(sheets),
        "overview_rows": overview,
        "decision_rows": _decision_tables(sheets, decision, run_ref),
    }


def reconcile_readouts(client: SampleClient, summary: Summary, plans: Sequence[Dict[str, Any]]) -> None:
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
        files = _exports(client, v3, document)
        facts.append("计划CSV{plan_csv_rows}行 XLSX{plan_xlsx_rows}行".format(**files))
        facts.append(
            "决策XLSX {decision_sheets}表 总览{overview_rows}行 = CSV 其余业务表{decision_rows}行".format(**files)
        )
