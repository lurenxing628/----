"""Independent expectations for decision exports, read only from public API fields.

The field tables below are this oracle's own copy of the export contract; no product row writer is imported. Only the
shared vocabularies (the page's words, pinned to the page by the frontend term contract) come from the product.
"""

import json
from decimal import Decimal
from urllib.parse import urlencode

from core.models.objective import OBJECTIVE_SPECS
from core.models.workbench_run_artifact import UNIFIED_PROCESS_VERSION
from core.models.workbench_terms import (
    BASELINE_KIND_LABELS,
    CANDIDATE_STATUS_LABELS,
    COMPARISON_MODE_LABELS,
    DISPATCH_MODE_LABELS,
    DISPATCH_RULE_LABELS,
    OBJECTIVE_STATUS_LABELS,
    PROCESS_FLAG_LABELS,
    PROCESS_SCOPE_LABELS,
    PROCESS_STOP_REASON_LABELS,
    RESOURCE_VIEW_LABELS,
    SEARCH_DEPTH_TIER_LABELS,
    SEARCH_STAGE_LABELS,
    SORT_STRATEGY_LABELS,
)
from tests.workbench.run_candidate_support import BASE

PROCESS_EXPORT_COMMON = ("排产编号", "归档编号", "读取编号", "读取时间", "保存推荐候选编号", "当前查看候选编号", "比较模式",
    "查看基准编号", "查看基准类型", "范围起点（含）", "范围终点（不含）", "资源视角", "推荐版本")
PROCESS_EXPORT_DIRECTION_FIELDS = ("优化方向", "优化方向名称", "主指标key", "主指标", "主指标单位")
PROCESS_EXPORT_GOAL_FIELDS = (
    ("objective_status", "方向状态"),
    ("allotted_decodes", "方向分配排法计算次数"),
    ("consumed_decodes", "方向已用排法计算次数"),
)
PROCESS_EXPORT_STAGE_FIELDS = (
    ("phase", "阶段"),
    ("first_seq", "阶段首个序号"),
    ("last_seq", "阶段末个序号"),
    ("decodes", "阶段排法计算次数"),
    ("improvements", "阶段评分改善次数"),
)
PROCESS_EXPORT_SCORE_FIELDS = tuple("评分分量" + str(index) for index in range(6))
PROCESS_EXPORT_SCORE_UNITS = tuple("评分分量" + str(index) + "单位" for index in range(6))
PROCESS_EXPORT_SCORE_KEYS = tuple("评分分量" + str(index) + "指标key" for index in range(6))
PROCESS_EXPORT_TABLE_FIELDS = {
    "共同计算": ("record_kind", "过程版本", "共同总耗时（毫秒）", "停止原因", "主目标", "目标方向目录", "搜索深度",
              "排法计算预算次数", "已用排法计算次数", "复用排法计算次数", "首个完整解序号", "查看过程候选编号",
              "查看过程候选名称", "查看过程候选首次发现序号", "共同候选来源目录"),
    "目标预算": ("record_kind",) + PROCESS_EXPORT_DIRECTION_FIELDS + tuple(label for _, label in PROCESS_EXPORT_GOAL_FIELDS)
              + ("首次评分改善序号", "最后评分改善序号", "进展事件总数", "方向无赢家原因码", "方向无赢家原因"),
    "进步事件": ("record_kind",) + PROCESS_EXPORT_DIRECTION_FIELDS + (
        "排法计算序号", "实际搜索方向", "阶段", "评价范围编号", "进步标记", "业务主值")
        + PROCESS_EXPORT_SCORE_FIELDS + PROCESS_EXPORT_SCORE_UNITS + PROCESS_EXPORT_SCORE_KEYS,
    "搜索阶段": ("record_kind",) + PROCESS_EXPORT_DIRECTION_FIELDS + tuple(label for _, label in PROCESS_EXPORT_STAGE_FIELDS),
    "评价范围": ("record_kind", "评价范围编号", "目标评价范围", "评分分量已知", "本次工序已排齐", "已排工序成员数", "排齐批次成员数"),
    "范围成员": ("record_kind", "评价范围编号", "成员类型", "成员顺序", "成员永久编号"),
}
PROCESS_EXPORT_HEADERS = {title: PROCESS_EXPORT_COMMON + fields for title, fields in PROCESS_EXPORT_TABLE_FIELDS.items()}
# The kernel keeps every progress point of a direction up to this many and samples above it.
PROCESS_POINT_LIMIT = 200


def check_overview_export_rows(data, rows, fmt):
    """Every overview export row equals the screen's candidate metric and delta for that row."""
    definitions = {item["label"]: item for item in data["metric_definitions"]}
    candidates = {item["candidate_ref"]: item for item in data["candidates"]}
    for row in rows:
        candidate = candidates[row["候选编号"]]
        definition = definitions[row["指标"]]
        key = definition["key"]
        metric, delta = candidate["metrics"][key], candidate["deltas"][key]
        # 缺项说明：指标与差值各自的原因（差值只在不适用、缺值或范围不同时带原因）按先后去重连写，都没有时为空。
        reasons = [reason["message"] for reason in (metric["reason"], delta.get("reason")) if reason is not None]
        expected = {"排产编号": data["run"]["run_ref"], "归档编号": data["capture_ref"],
                    "候选名称": candidate["label"], "查看基准名称": data["baseline"]["label"],
                    "查看基准编号": (data["baseline"]["candidate_ref"] if data["baseline"]["kind"] == "candidate"
                                     else data["baseline"]["baseline_ref"]),
                    "所选方案编号": data["scope"]["selected_candidate_ref"],
                    "推荐方案编号": data["recommendation"]["candidate_ref"], "单位": definition["unit"],
                    "缺项说明": "；".join(dict.fromkeys(reasons)) if reasons else None,
                    "范围起点（含）": data["scope"]["range_start"].replace("T", " "),
                    "范围终点（不含）": data["scope"]["range_end"].replace("T", " "),
                    "数值": metric["value"], "已知小计": metric["known_subtotal"],
                    "基准数值": delta["reference_value"], "差值（候选减基准）": delta["value"]}
        if definition["unit"] == "%":
            # 比例写成百分数：乘 100 后按十位小数取整、负零归 0，二进制浮点尾巴不进文件（4.4 / 8 写 55，不写 55.00000000000001）。
            for field in ("数值", "已知小计", "基准数值", "差值（候选减基准）"):
                if expected[field] is not None:
                    expected[field] = round(expected[field] * 100, 10) or 0.0
        for field, value in expected.items():
            actual = row[field]
            if fmt == "xlsx" and type(value) in (int, float) and type(actual) not in (int, float):
                raise RuntimeError("XLSX 数字字段被写成文本：{} / {} / {}".format(row["候选编号"], key, field))
            if value is None:
                equal = actual == ("" if fmt == "csv" else None)
            elif type(value) in (int, float):
                # openpyxl writes numeric cells with sixteen significant digits.
                expected_number = float(format(value, ".16g")) if fmt == "xlsx" else float(value)
                equal = actual not in (None, "") and float(actual) == expected_number
            else:
                equal = actual == value
            if not equal:
                raise RuntimeError("导出与屏幕字段不同：{} / {} / {}".format(row["候选编号"], key, field))


def _process_export_common(document):
    data, meta = document["data"], document["meta"]
    scope, baseline = data["scope"], data["baseline"]
    return dict(zip(PROCESS_EXPORT_COMMON, [data["run"]["run_ref"], data["capture_ref"], meta["snapshot_ref"],
        _local_time(meta["as_of"]), data["recommendation"]["candidate_ref"], scope["selected_candidate_ref"],
        COMPARISON_MODE_LABELS[scope["comparison_mode"]],
        baseline["candidate_ref"] if baseline["kind"] == "candidate" else baseline["baseline_ref"], BASELINE_KIND_LABELS[baseline["kind"]],
        _local_time(scope["range_start"]), _local_time(scope["range_end"]), RESOURCE_VIEW_LABELS[scope["resource_view"]],
        data["recommendation"]["recommendation_version"]]))


# The export's own writing, restated for the oracle: factory times with a space, yes/no as 是/否, numbers as their
# shortest decimal, name lists joined by “、” (none is 无), and details as “项目：值” joined by “ · ” within one entry
# and “；” between entries.
def _local_time(value):
    return None if value is None else value.replace("T", " ")


def _yes_no(value):
    return None if value is None else "是" if value else "否"


def _number(value):
    return str(value) if type(value) is int else format(Decimal(repr(value)).normalize(), "f")


def _names(texts):
    return "、".join(texts) or "无"


def _detail(entries):
    return "；".join(" · ".join(label + "：" + text for label, text in entry) for entry in entries) or "无"


def _direction(name):
    return OBJECTIVE_SPECS[name].process_label


def _dispatch_rule(token):
    if token is None:
        return "无"
    rule, _, horizon = token.partition(":k=")
    return DISPATCH_RULE_LABELS[rule] + ("（交期视野 " + horizon + "）" if horizon else "")


def _candidate_sources(candidates):
    return _detail([[
        ("候选编号", candidate["candidate_ref"]), ("候选名称", candidate["label"]),
        ("状态", CANDIDATE_STATUS_LABELS[candidate["status"]]),
        ("代表方向", _names(_direction(name) for name in candidate["representative_objectives"])),
        ("首次发现序号", _number(candidate["first_found_seq"])),
        ("来源方向", _direction(origin["search_objective"])), ("来源阶段", SEARCH_STAGE_LABELS[origin["phase"]]),
        ("生成策略", SORT_STRATEGY_LABELS[origin["strategy"]]), ("派工方式", DISPATCH_MODE_LABELS[origin["dispatch_mode"]]),
        ("派工规则", _dispatch_rule(origin["dispatch_rule"])),
    ] for candidate in candidates for origin in (candidate["origin"],)])


# How the export writes each saved field that people read; the other fields keep their saved value.
_GOAL_CELLS = {"objective_status": OBJECTIVE_STATUS_LABELS.__getitem__}
_STAGE_CELLS = {"phase": SEARCH_STAGE_LABELS.__getitem__}


def _cells(raw, fields, writers):
    return {label: writers[key](raw[key]) if key in writers else raw[key] for key, label in fields}


def _process_public_pages(client, path, query):
    """One direction's progress points read at page sizes 20 and 50; both complete row unions must match on one snapshot."""
    bound = dict(query)
    combined, heads, first = {}, {}, None
    for size in (20, 50):
        items, number = [], 1
        while True:
            public = client.get(path + "/process?" + urlencode(dict(bound, page=number, size=size))).get_json()
            data, meta = public["data"], public["meta"]
            if first is None:
                first = public
                bound["snapshot_ref"] = meta["snapshot_ref"]
            if number == 1:
                heads[size] = data
            if (meta["snapshot_ref"] != first["meta"]["snapshot_ref"] or meta["as_of"] != first["meta"]["as_of"]
                    or data["page"]["number"] != number or data["page"]["size"] != size
                    or data["page"]["total"] != first["data"]["page"]["total"]):
                raise RuntimeError("计算过程分页的快照、读取时间或页码不同。")
            if data["filters"] != first["data"]["filters"] or data["candidate"] != first["data"]["candidate"]:
                raise RuntimeError("计算过程翻页改变了锚点或筛选条件。")
            items.extend(data["items"])
            expected_more = number * size < data["page"]["total"]
            if len(data["items"]) != min(size, max(0, data["page"]["total"] - (number - 1) * size)) or data["page"]["has_more"] is not expected_more:
                raise RuntimeError("计算过程分页条数或下一页状态与完整总数不同。")
            if not data["page"]["has_more"]:
                break
            number += 1
        combined[size] = items
    if combined[20] != combined[50] or len(combined[20]) != first["data"]["page"]["total"]:
        raise RuntimeError("计算过程20/50全页原始对象或顺序不同。")
    raw_points = first["data"]["progress"]["points"]
    if sorted(combined[20], key=lambda row: json.dumps(row, sort_keys=True)) != sorted(raw_points, key=lambda row: json.dumps(row, sort_keys=True)):
        raise RuntimeError("计算过程分页遗漏或增加了公开完整进步事件。")
    return dict(heads[50], items=combined[50])


def collect_process_export_sources(client, run_ref, query, overview, *, scope_members):
    """Every retained progress point of the default process view for all target objectives, read from public pages.

    ``query`` is the comparison view. The default process view anchors on its selected candidate and lists points in
    ascending decode sequence. ``scope_members`` are the archived scope member refs, which the public view only counts.
    """
    ref = overview["data"]["scope"]["selected_candidate_ref"]
    basis = overview["data"]["selection_basis"]
    path = BASE + "/runs/" + run_ref + "/decision"
    first, by_objective = None, {}
    for name in basis["target_objectives"]:
        progress = _process_public_pages(client, path, dict(
            query, process_candidate_ref=ref, objective=name, sort="seq", order="asc"))
        if first is None:
            first = progress
            if (progress["candidate"]["candidate_ref"] != ref or progress["run_ref"] != run_ref
                    or progress["scope"] != overview["data"]["scope"]
                    or any(value != overview["data"]["baseline"][key] for key, value in progress["baseline"].items())):
                raise RuntimeError("计算过程的锚点、查看方案、基准或共同窗口不同。")
            if progress["process_version"] != UNIFIED_PROCESS_VERSION:
                raise RuntimeError("计算过程公共版本与本轮验收契约不同。")
            if [row["name"] for row in progress["objectives"]] != basis["target_objectives"]:
                raise RuntimeError("计算过程目标方向目录与推荐依据不一致。")
        else:
            for key in ("process_version", "budget", "stop_reason", "objectives", "scopes", "candidate", "candidates",
                        "scope", "baseline"):
                if progress[key] != first[key]:
                    raise RuntimeError("不同优化方向的共同计算过程事实不同：" + key)
            for key in ("elapsed_ms", "first_complete_seq"):
                if progress["summary"][key] != first["summary"][key]:
                    raise RuntimeError("不同优化方向的共同计算摘要不同：" + key)
        retained, total = len(progress["items"]), progress["progress"]["event_total_count"]
        if retained > PROCESS_POINT_LIMIT or (total <= PROCESS_POINT_LIMIT and retained != total):
            raise RuntimeError("计算过程保留点数与进展事件总数不同。")
        by_objective[name] = {
            "selected_objective": progress["selected_objective"],
            "summary": progress["summary"],
            "budget": progress["budget"]["objectives"][name],
            "stages": progress["stages"],
            "progress": dict(progress["progress"], points=progress["items"]),
        }
    return {
        "process_version": first["process_version"],
        "primary_objective": basis["primary_objective"],
        "target_objectives": basis["target_objectives"],
        "summary": first["summary"],
        "budget": first["budget"],
        "stop_reason": first["stop_reason"],
        "scopes": first["scopes"],
        "scope_members": scope_members,
        "candidate": first["candidate"],
        "candidates": first["candidates"],
        "objectives": by_objective,
    }


def process_export_expected(document, saved):
    """The process export tables expected for ``document``'s read binding and the public sources ``saved``."""
    common = _process_export_common(document)
    groups = {title: [] for title in PROCESS_EXPORT_HEADERS}
    candidate, budget = saved["candidate"], saved["budget"]
    groups["共同计算"].append({
        "record_kind": "run_process_summary",
        "过程版本": saved["process_version"],
        "共同总耗时（毫秒）": saved["summary"]["elapsed_ms"],
        "停止原因": PROCESS_STOP_REASON_LABELS[saved["stop_reason"]],
        "主目标": _direction(saved["primary_objective"]),
        "目标方向目录": _names(_direction(name) for name in saved["target_objectives"]),
        "搜索深度": SEARCH_DEPTH_TIER_LABELS[budget["search_depth_tier"]],
        "排法计算预算次数": budget["budget_decodes"],
        "已用排法计算次数": budget["consumed_decodes"],
        "复用排法计算次数": budget["reused_decodes"],
        "首个完整解序号": saved["summary"]["first_complete_seq"],
        "查看过程候选编号": candidate["candidate_ref"],
        "查看过程候选名称": candidate["label"],
        "查看过程候选首次发现序号": candidate["first_found_seq"],
        "共同候选来源目录": _candidate_sources(saved["candidates"]),
    })
    for name in saved["target_objectives"]:
        projected = saved["objectives"][name]
        objective = projected["selected_objective"]
        direction = {
            "优化方向": objective["name"],
            "优化方向名称": objective["label"],
            "主指标key": objective["primary_metric_key"],
            "主指标": objective["primary_metric_label"],
            "主指标单位": objective["unit"],
        }
        groups["目标预算"].append({
            "record_kind": "objective_budget",
            **direction,
            **_cells(projected["budget"], PROCESS_EXPORT_GOAL_FIELDS, _GOAL_CELLS),
            "首次评分改善序号": projected["summary"]["first_improvement_seq"],
            "最后评分改善序号": projected["summary"]["last_improvement_seq"],
            "进展事件总数": projected["progress"]["event_total_count"],
            "方向无赢家原因码": projected["progress"]["winner_reason_code"],
            "方向无赢家原因": projected["progress"]["winner_reason_text"],
        })
        fields = objective["score_fields"]
        for point in projected["progress"]["points"]:
            groups["进步事件"].append({
                "record_kind": "progress_point",
                **direction,
                "排法计算序号": point["seq"],
                "实际搜索方向": _direction(point["search_objective"]),
                "阶段": SEARCH_STAGE_LABELS[point["phase"]],
                "评价范围编号": point["scope_ref"],
                "进步标记": _names(PROCESS_FLAG_LABELS[flag] for flag in point["flags"]),
                "业务主值": point["primary_value"],
                **{label: point["score"][index] if index < len(point["score"]) else None
                   for index, label in enumerate(PROCESS_EXPORT_SCORE_FIELDS)},
                **{label: fields[index]["key"] for index, label in enumerate(PROCESS_EXPORT_SCORE_KEYS)},
                **{label: fields[index]["unit"] for index, label in enumerate(PROCESS_EXPORT_SCORE_UNITS)},
            })
        for stage in projected["stages"]:
            groups["搜索阶段"].append({
                "record_kind": "stage",
                **direction,
                **_cells(stage, PROCESS_EXPORT_STAGE_FIELDS, _STAGE_CELLS),
            })
    scope_members = saved["scope_members"]
    for scope_ref, scope in saved["scopes"].items():
        groups["评价范围"].append({
            "record_kind": "score_scope",
            "评价范围编号": scope_ref,
            "目标评价范围": PROCESS_SCOPE_LABELS[scope["objective_scope"]],
            "评分分量已知": _yes_no(scope["components_known"]),
            "本次工序已排齐": _yes_no(scope["is_complete"]),
            "已排工序成员数": scope["scheduled_operation_count"],
            "排齐批次成员数": scope["complete_batch_count"],
        })
        raw_scope = scope_members[scope_ref]
        for kind, members in (("已安排工序", raw_scope["scheduled_operation_refs"]),
                              ("已排齐批次", raw_scope["complete_batch_refs"])):
            for index, member in enumerate(members, 1):
                groups["范围成员"].append({
                    "record_kind": "scope_member",
                    "评价范围编号": scope_ref,
                    "成员类型": kind,
                    "成员顺序": index,
                    "成员永久编号": member,
                })
    return {title: [{**dict.fromkeys(PROCESS_EXPORT_HEADERS[title]), **common, **values} for values in rows]
            for title, rows in groups.items()}

def check_process_export_sheet(sheet, expected, title):
    """One process export worksheet equals ``expected``: header order, row count, and each cell's value and native type.

    Yes/no cells are text (是 / 否), so a text cell is expected wherever the expected value is text."""
    headers = PROCESS_EXPORT_HEADERS[title]
    # Read-only rows stop at their last filled cell; max_col pads the rest with empty cells.
    rows = list(sheet.iter_rows(min_row=2, max_col=len(headers)))
    if next(sheet.iter_rows(max_row=1, values_only=True)) != headers or len(rows) != len(expected):
        raise RuntimeError("计算过程导出列或完整事实行数不同：" + title)
    for index, (cells, values) in enumerate(zip(rows, expected), 1):
        for header, cell in zip(headers, cells):
            value = values[header]
            if value is None:
                equal = cell.value is None
            elif type(value) in (int, float):
                # openpyxl writes numeric cells with sixteen significant digits.
                equal = (type(cell.value) in (int, float) and cell.data_type == "n"
                         and float(cell.value) == float(format(value, ".16g")))
            else:
                equal = cell.value == value and cell.data_type == "s"
            if not equal:
                raise RuntimeError(f"计算过程导出字段、单位或原生类型不同：{title} / 行{index} / {header} / 实际 {cell.value!r} / 期待 {value!r}")
