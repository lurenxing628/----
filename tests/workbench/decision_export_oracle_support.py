"""Independent expectations for decision exports, read only from public API fields.

The field tables below are this oracle's own copy of the export contract; no product row writer is imported. Only the
shared vocabularies (the page's words, pinned to the page by the frontend term contract) come from the product.
"""

import json
from decimal import Decimal
from urllib.parse import urlencode

from core.models.objective import OBJECTIVE_SPECS
from core.models.workbench_terms import (
    BASELINE_KIND_LABELS,
    BRIDGE_REFERENCE_KIND_LABELS,
    CANDIDATE_STATUS_LABELS,
    COMPARISON_MODE_LABELS,
    DECODE_COST_KIND_LABELS,
    DISPATCH_MODE_LABELS,
    DISPATCH_RULE_LABELS,
    EXECUTION_KIND_LABELS,
    GRAPH_PROFILE_POLICY_LABELS,
    OBJECTIVE_STATUS_LABELS,
    PROCESS_FLAG_LABELS,
    PROCESS_REASON_LABELS,
    PROCESS_SCOPE_LABELS,
    RESOURCE_VIEW_LABELS,
    SEARCH_STAGE_LABELS,
    SORT_STRATEGY_LABELS,
)
from tests.workbench.run_candidate_support import BASE

UNIFIED_PROCESS_VERSION = "unified-optimization-process-v1"
PROCESS_EXPORT_COMMON = ("排产编号", "归档编号", "读取编号", "读取时间", "保存推荐候选编号", "当前查看候选编号", "比较模式",
    "查看基准编号", "查看基准类型", "范围起点（含）", "范围终点（不含）", "资源视角", "推荐版本")
PROCESS_EXPORT_DIRECTION_FIELDS = ("优化方向", "优化方向名称", "主指标key", "主指标", "主指标单位")
PROCESS_EXPORT_COUNT_FIELDS = (
    ("actual_decoder_calls", "共同实际排程调用数"),
    ("new_decisions", "共同新增决策数"),
    ("decision_reuses", "共同决策复用数"),
    ("skipped_requests", "共同跳过执行次数"),
    ("failed_decoder_calls", "共同排程失败数"),
    ("request_count", "共同不同决策请求数"),
)
PROCESS_EXPORT_GOAL_FIELDS = (
    ("objective_status", "方向状态"),
    ("weight", "方向预算权重"),
    ("elapsed_seconds", "方向实际耗时（秒）"),
    ("charged_seconds", "方向计入预算耗时（秒）"),
    ("preparation_seconds", "方向准备耗时（秒）"),
    ("action_count", "方向动作数"),
    ("new_decisions", "方向新增决策数"),
    ("reused_decisions", "方向复用决策数"),
    ("probe_decisions", "方向探测决策数"),
    ("minimum_opportunity", "方向已取得最小机会"),
    ("improvement_action_count", "方向改善动作数"),
    ("has_gain", "方向已有改善"),
    ("feedback_rate", "方向改善反馈率"),
    ("feedback_bonus", "方向预算反馈增量"),
    ("unavailable_reason", "方向无机会原因"),
    ("budget_reason", "方向预算原因"),
)
PROCESS_EXPORT_ACTION_FIELDS = (
    ("action_id", "动作编号"),
    ("phase", "阶段"),
    ("initial_construction", "共同首次构造"),
    ("started_elapsed_ms", "动作起点（毫秒）"),
    ("finished_elapsed_ms", "动作终点（毫秒）"),
    ("elapsed_ms", "动作实际耗时（毫秒）"),
    ("evaluation_count", "动作评估数"),
    ("verified_evaluation_count", "动作已验证评估数"),
    ("new_decisions", "动作新增决策数"),
    ("reused_decisions", "动作复用决策数"),
    ("skip_reason", "动作跳过原因"),
)
PROCESS_EXPORT_STAGE_FIELDS = (
    ("phase", "阶段"),
    ("start_elapsed_ms", "阶段动作起点（毫秒）"),
    ("end_elapsed_ms", "阶段动作终点（毫秒）"),
    ("elapsed_ms", "阶段预算累计耗时（毫秒）"),
    ("action_count", "阶段动作数"),
    ("evaluation_count", "阶段评估数"),
    ("verified_evaluation_count", "阶段已验证评估数"),
    ("new_decisions", "阶段新增决策数"),
    ("reused_decisions", "阶段复用决策数"),
)
PROCESS_EXPORT_BRIDGE_FIELDS = (
    ("search_objective", "实际搜索方向"),
    ("phase", "阶段"),
    ("before_entry_id", "桥接前条目编号"),
    ("after_entry_id", "桥接后条目编号"),
    ("source_event_id", "来源事件编号"),
    ("started_elapsed_ms", "桥接起点（毫秒）"),
    ("finished_elapsed_ms", "桥接终点（毫秒）"),
    ("elapsed_ms", "桥接实际耗时（毫秒）"),
    ("same_arrangement", "桥接安排相同"),
    ("decoder_executed", "桥接实际调用排程"),
    ("reference_kind", "桥接来源类型"),
)
PROCESS_EXPORT_SCORE_FIELDS = tuple("评分分量" + str(index) for index in range(6))
PROCESS_EXPORT_SCORE_UNITS = tuple("评分分量" + str(index) + "单位" for index in range(6))
PROCESS_EXPORT_SCORE_KEYS = tuple("评分分量" + str(index) + "指标key" for index in range(6))
PROCESS_EXPORT_TABLE_FIELDS = {
    "共同计算": ("record_kind", "过程版本", "共同计时来源", "共同总耗时（毫秒）", "首次完整解（毫秒）", "停止原因", "主目标",
              "目标方向目录", "查看过程候选编号", "查看过程候选名称", "查看过程来源事件编号", "共同候选来源目录",
              "共同执行类型计数", "共同预算") + tuple(label for _, label in PROCESS_EXPORT_COUNT_FIELDS),
    "目标预算": ("record_kind",) + PROCESS_EXPORT_DIRECTION_FIELDS + tuple(label for _, label in PROCESS_EXPORT_GOAL_FIELDS)
              + ("首次真实评分改善（毫秒）", "最后真实评分改善（毫秒）", "进步采样记录", "方向无赢家原因码", "方向无赢家原因"),
    "进步事件": ("record_kind",) + PROCESS_EXPORT_DIRECTION_FIELDS + (
        "累计共同耗时（毫秒）", "档案条目编号", "来源事件编号", "实际搜索方向", "实际来源",
        "阶段", "已验证", "评价范围编号", "连续段", "进步标记", "业务主值")
        + PROCESS_EXPORT_SCORE_FIELDS + PROCESS_EXPORT_SCORE_UNITS + PROCESS_EXPORT_SCORE_KEYS,
    "搜索动作": ("record_kind",) + PROCESS_EXPORT_DIRECTION_FIELDS + tuple(label for _, label in PROCESS_EXPORT_ACTION_FIELDS)
              + ("动作改善方向",),
    "搜索阶段": ("record_kind",) + PROCESS_EXPORT_DIRECTION_FIELDS + tuple(label for _, label in PROCESS_EXPORT_STAGE_FIELDS),
    "评价范围": ("record_kind", "评价范围编号", "目标评价范围", "评分分量已知", "本次工序已排齐", "已排工序成员数", "排齐批次成员数"),
    "范围成员": ("record_kind", "评价范围编号", "成员类型", "成员顺序", "成员永久编号"),
    "真实桥接": ("record_kind",) + tuple(label for _, label in PROCESS_EXPORT_BRIDGE_FIELDS),
}
PROCESS_EXPORT_HEADERS = {title: PROCESS_EXPORT_COMMON + fields for title, fields in PROCESS_EXPORT_TABLE_FIELDS.items()}
# The public process view's default sort for each record kind; the default order is ascending.
PROCESS_DEFAULT_SORTS = {"attempts": "rank", "progress": "elapsed_ms"}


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


def _optional_number(value):
    return "无" if value is None else _number(value)


def _names(texts):
    return "、".join(texts) or "无"


def _detail(entries):
    return "；".join(" · ".join(label + "：" + text for label, text in entry) for entry in entries) or "无"


def _direction(name):
    return OBJECTIVE_SPECS[name].process_label


def _reason(code):
    return None if code is None else PROCESS_REASON_LABELS[code]


def _by_kind(values, labels, write):
    return _names(labels[key] + " " + write(value) for key, value in values.items())


def _dispatch_rule(token):
    rule, _, horizon = token.partition(":k=")
    return DISPATCH_RULE_LABELS[rule] + ("（交期视野 " + horizon + "）" if horizon else "")


def _candidate_sources(candidates):
    entries = []
    for candidate in candidates:
        origin, evidence, repair = candidate["origin"], candidate["search_evidence_ref"], candidate["origin"]["repair_decision"]
        entry = [("候选编号", candidate["candidate_ref"]), ("候选名称", candidate["label"]),
                 ("状态", CANDIDATE_STATUS_LABELS[candidate["status"]]),
                 ("代表方向", _names(_direction(name) for name in candidate["representative_objectives"])),
                 ("首次发现（毫秒）", _number(candidate["first_found_elapsed_ms"])),
                 ("来源方向", _direction(origin["search_objective"])), ("来源阶段", SEARCH_STAGE_LABELS[origin["phase"]]),
                 ("来源类型", SEARCH_STAGE_LABELS[origin["origin"]]), ("生成策略", SORT_STRATEGY_LABELS[origin["strategy"]]),
                 ("派工方式", DISPATCH_MODE_LABELS[origin["dispatch_mode"]]), ("派工规则", _dispatch_rule(origin["dispatch_rule"])),
                 ("修补决定", "无" if repair is None else "批次顺序 " + _names(repair["batch_order"]) + " / 工序顺序 "
                  + _names(str(op_id) for op_id in repair["operation_order"]) + " / 资源改派 "
                  + _names("工序 " + str(op_id) + " 设备 " + machine + " 人员 " + operator
                           for op_id, machine, operator in repair["resource_overrides"])),
                 ("计算请求编号", _number(origin["request_id"])), ("计算事件编号", _number(origin["source_event_ref"])),
                 ("执行方式", EXECUTION_KIND_LABELS[origin["execution_kind"]])]
        if "graph_ready_profile" in origin:
            profile = origin["graph_ready_profile"]
            entry += [("图档来源", SEARCH_STAGE_LABELS[profile["candidate_origin"]]), ("图档权重方案", profile["weight_profile_slug"]),
                      ("图档生成方式", GRAPH_PROFILE_POLICY_LABELS[profile["candidate_policy"]]),
                      ("图档格式版本", _number(profile["schema_version"])), ("图档方案上限", _number(profile["max_weight_profiles"]))]
        entries.append(entry + [("证据排产编号", evidence["run_ref"]), ("证据来源事件编号", _optional_number(evidence["source_event_id"]))])
    return _detail(entries)


def _budget(budget):
    return _detail([[
        ("预算规则", budget["policy"]), ("计时来源", "共同计算计时"),
        *((label, _number(budget[key])) for key, label in (
            ("configured_seconds", "总计算预算（秒）"), ("elapsed_seconds", "实际用时（秒）"), ("remaining_seconds", "剩余预算（秒）"),
            ("deadline_overrun_seconds", "超出预算（秒）"), ("actual_decoder_count", "真实排法计算次数"),
            ("actual_decode_seconds", "排法计算用时（秒）"))),
        ("各类计算次数", _by_kind(budget["decode_counts_by_kind"], DECODE_COST_KIND_LABELS, _number)),
        ("各类计算用时样本（秒）", _by_kind(budget["cost_samples"], DECODE_COST_KIND_LABELS,
                                       lambda samples: "，".join(_number(value) for value in samples) or "无")),
        ("各类计算预估用时（秒）", _by_kind(budget["cost_estimates"], DECODE_COST_KIND_LABELS, _number)),
        ("因预算未执行次数", _by_kind(budget["admission_skips"], PROCESS_REASON_LABELS, _number)),
        *((label, _number(budget[key])) for key, label in (
            ("action_count", "动作数"), ("new_decisions", "新排法决策"), ("reused_decisions", "复用已核验决策"))),
        ("各阶段用时（秒）", _by_kind(budget["phase_elapsed_seconds"], SEARCH_STAGE_LABELS, _number)),
        ("首个完整解（秒）", _optional_number(budget["first_complete_elapsed_seconds"])),
        *((label, _number(budget[key])) for key, label in (
            ("last_improvement_elapsed_seconds", "最后进展（秒）"), ("stalled_new_decisions", "无进展新决策数"),
            ("stall_decision_limit", "无进展决策上限"), ("stall_seconds", "无进展时长上限（秒）"),
            ("auxiliary_probe_limit", "辅助方向试探上限"))),
        ("停止判断", "无" if budget["stop_reason"] is None else PROCESS_REASON_LABELS[budget["stop_reason"]]),
    ]]) + ("；搜索动作列出完整方案评分改善的方向。一个动作只给发起方向计一次改善。"
           "进步事件按评分改善的方向记录，同一部分安排范围内的改善也计入。")


def _sampling(sampling):
    return _detail([[
        ("保存方式", sampling["policy"]), ("最多保留点数", _number(sampling["point_budget"])),
        ("原进展事件数", _number(sampling["event_total_count"])), ("保留点数", _number(sampling["retained_point_count"])),
        ("分段数", _number(sampling["bucket_count"])), ("分段宽度（毫秒）", _number(sampling["bucket_width_ms"])),
        ("必留记录", _names(PROCESS_FLAG_LABELS[flag] for flag in sampling["mandatory"])),
    ]])


# How the export writes each saved field that people read; the other fields keep their saved value.
_GOAL_CELLS = {"objective_status": OBJECTIVE_STATUS_LABELS.__getitem__, "minimum_opportunity": _yes_no, "has_gain": _yes_no,
               "unavailable_reason": _reason, "budget_reason": _reason}
_ACTION_CELLS = {"phase": SEARCH_STAGE_LABELS.__getitem__, "initial_construction": _yes_no, "skip_reason": _reason}
_STAGE_CELLS = {"phase": SEARCH_STAGE_LABELS.__getitem__}
_BRIDGE_CELLS = {"search_objective": _direction, "phase": SEARCH_STAGE_LABELS.__getitem__, "same_arrangement": _yes_no,
                 "decoder_executed": _yes_no, "reference_kind": BRIDGE_REFERENCE_KIND_LABELS.__getitem__}


def _cells(raw, fields, writers):
    return {label: writers[key](raw[key]) if key in writers else raw[key] for key, label in fields}


def _process_public_pages(client, path, query):
    """One record kind read at page sizes 20 and 50; both complete row unions must match on one snapshot."""
    kind, bound = query["record_kind"], dict(query)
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
    if "actions" in first["data"]:
        raise RuntimeError("计算过程分页响应不应包含未分页完整搜索动作数组。")
    raw_points = first["data"]["progress"]["points"]
    if kind == "progress" and sorted(combined[20], key=lambda row: json.dumps(row, sort_keys=True)) != sorted(raw_points, key=lambda row: json.dumps(row, sort_keys=True)):
        raise RuntimeError("计算过程分页遗漏或增加了公开完整进步事件。")
    selected_objective = first["data"]["selected_objective"]["name"]
    action_count = first["data"]["budget"]["objectives"][selected_objective]["action_count"]
    if kind == "attempts" and (
        len(combined[20]) != action_count
        or len({row["action_id"] for row in combined[20]}) != len(combined[20])
        or any(row["search_objective"] != selected_objective for row in combined[20])
    ):
        raise RuntimeError("计算过程分页遗漏或增加了公开完整搜索动作。")
    return dict(heads[50], items=combined[50])


def collect_process_export_sources(client, run_ref, query, overview, *, scope_members):
    """Every retained process record of the default process view for all target objectives, read from public pages.

    ``query`` is the comparison view. The default process view anchors on its selected candidate and reads each record
    kind in its default ascending sort. ``scope_members`` are the archived scope member refs, which the public view only counts.
    """
    ref = overview["data"]["scope"]["selected_candidate_ref"]
    basis = overview["data"]["selection_basis"]
    path = BASE + "/runs/" + run_ref + "/decision"
    shared_keys = ("process_version", "summary", "counts", "budget", "stop_reason", "bridges",
                   "objectives", "selected_objective", "scopes", "stages", "candidate", "candidates",
                   "source_event", "scope", "baseline")
    first, by_objective = None, {}
    for name in basis["target_objectives"]:
        attempts, progress = (_process_public_pages(client, path, dict(
            query, process_candidate_ref=ref, objective=name, record_kind=kind, sort=sort, order="asc"))
            for kind, sort in PROCESS_DEFAULT_SORTS.items())
        for key in shared_keys:
            if attempts[key] != progress[key]:
                raise RuntimeError("进步事件与搜索动作的保存过程来源不同：" + key)
        if first is None:
            first = attempts
            if (attempts["candidate"]["candidate_ref"] != ref or attempts["run_ref"] != run_ref
                    or attempts["scope"] != overview["data"]["scope"]
                    or any(value != overview["data"]["baseline"][key] for key, value in attempts["baseline"].items())):
                raise RuntimeError("计算过程的锚点、查看方案、基准或共同窗口不同。")
            if attempts["process_version"] != UNIFIED_PROCESS_VERSION:
                raise RuntimeError("计算过程公共版本与本轮验收契约不同。")
            if [row["name"] for row in attempts["objectives"]] != basis["target_objectives"]:
                raise RuntimeError("计算过程目标方向目录与推荐依据不一致。")
        else:
            for key in ("process_version", "counts", "budget", "stop_reason", "bridges", "objectives",
                        "scopes", "candidate", "candidates", "source_event", "scope", "baseline"):
                if attempts[key] != first[key]:
                    raise RuntimeError("不同优化方向的共同计算过程事实不同：" + key)
        if (len(attempts["items"]) != attempts["budget"]["objectives"][name]["action_count"]
                or len(progress["items"]) != progress["progress"]["sampling"]["retained_point_count"]):
            raise RuntimeError("计算过程全部保存条数与采样记录不同。")
        if len(progress["items"]) > 200:
            raise RuntimeError("计算过程超过本轮保留上限。")
        by_objective[name] = {
            "selected_objective": attempts["selected_objective"],
            "summary": attempts["summary"],
            "budget": attempts["budget"]["objectives"][name],
            "stages": attempts["stages"],
            "actions": attempts["items"],
            "progress": dict(progress["progress"], points=progress["items"]),
        }
    return {
        "process_version": first["process_version"],
        "primary_objective": basis["primary_objective"],
        "target_objectives": basis["target_objectives"],
        "summary": first["summary"],
        "counts": first["counts"],
        "budget": first["budget"],
        "stop_reason": first["stop_reason"],
        "bridges": first["bridges"],
        "scopes": first["scopes"],
        "scope_members": scope_members,
        "candidate": first["candidate"],
        "candidates": first["candidates"],
        "source_event": first["source_event"],
        "objectives": by_objective,
    }


def process_export_expected(document, saved):
    """The process export tables expected for ``document``'s read binding and the public sources ``saved``."""
    common = _process_export_common(document)
    groups = {title: [] for title in PROCESS_EXPORT_HEADERS}
    source_event, candidate = saved["source_event"], saved["candidate"]
    groups["共同计算"].append({
        "record_kind": "run_process_summary",
        "过程版本": saved["process_version"],
        "共同计时来源": "共同计算计时",
        "共同总耗时（毫秒）": saved["summary"]["elapsed_ms"],
        "首次完整解（毫秒）": saved["summary"]["first_complete_elapsed_ms"],
        "停止原因": PROCESS_REASON_LABELS[saved["stop_reason"]],
        "主目标": _direction(saved["primary_objective"]),
        "目标方向目录": _names(_direction(name) for name in saved["target_objectives"]),
        "查看过程候选编号": candidate["candidate_ref"],
        "查看过程候选名称": candidate["label"],
        "查看过程来源事件编号": source_event["event_id"] if source_event is not None else None,
        "共同候选来源目录": _candidate_sources(saved["candidates"]),
        "共同执行类型计数": _detail([[(EXECUTION_KIND_LABELS[kind], _number(count))
                                    for kind, count in saved["counts"]["execution_counts"].items()]]),
        "共同预算": _budget(saved["budget"]),
        **{label: saved["counts"][key] for key, label in PROCESS_EXPORT_COUNT_FIELDS},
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
            "首次真实评分改善（毫秒）": projected["summary"]["first_improvement_elapsed_ms"],
            "最后真实评分改善（毫秒）": projected["summary"]["last_improvement_elapsed_ms"],
            "进步采样记录": _sampling(projected["progress"]["sampling"]),
            "方向无赢家原因码": projected["progress"]["winner_reason_code"],
            "方向无赢家原因": projected["progress"]["winner_reason_text"],
        })
        score_units = {field["key"]: field["unit"] for field in objective["score_fields"]}
        for point in projected["progress"]["points"]:
            groups["进步事件"].append({
                "record_kind": "progress_point",
                **direction,
                "累计共同耗时（毫秒）": point["elapsed_ms"],
                "档案条目编号": point["entry_id"],
                "来源事件编号": point["source_event_id"],
                "实际搜索方向": _direction(point["search_objective"]),
                "实际来源": SEARCH_STAGE_LABELS[point["origin"]],
                "阶段": SEARCH_STAGE_LABELS[point["phase"]],
                "已验证": _yes_no(point["verified"]),
                "评价范围编号": point["scope_ref"],
                "连续段": point["segment"],
                "进步标记": _names(PROCESS_FLAG_LABELS[flag] for flag in point["flags"]),
                "业务主值": point["primary_value"],
                **{label: point["score"][index] if index < len(point["score"]) else None
                   for index, label in enumerate(PROCESS_EXPORT_SCORE_FIELDS)},
                **{label: point["field_order"][index] if index < len(point["field_order"]) else None
                   for index, label in enumerate(PROCESS_EXPORT_SCORE_KEYS)},
                **{label: score_units[point["field_order"][index]] if index < len(point["field_order"]) else None
                   for index, label in enumerate(PROCESS_EXPORT_SCORE_UNITS)},
            })
        for action in projected["actions"]:
            groups["搜索动作"].append({
                "record_kind": "search_action",
                **direction,
                **_cells(action, PROCESS_EXPORT_ACTION_FIELDS, _ACTION_CELLS),
                "动作改善方向": _names(_direction(name) for name in action["improved_objectives"]),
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
    for bridge in saved["bridges"]:
        groups["真实桥接"].append({
            "record_kind": "bridge",
            **_cells(bridge, PROCESS_EXPORT_BRIDGE_FIELDS, _BRIDGE_CELLS),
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
