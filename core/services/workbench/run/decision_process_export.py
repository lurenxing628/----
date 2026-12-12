"""Export tables from the same projection of one run's saved shared process.

Cells for people are written as each row is built: directions by the process page's names, stages, kinds, reasons and
statuses in Chinese, yes/no as 是/否, and the saved collections as Chinese item lists that keep every item. Record kinds,
objective and metric keys, entry, event and scope numbers, member order, score components and versions stay as saved.
"""

from core.models.objective import OBJECTIVE_SPECS
from core.models.workbench_terms import (
    BRIDGE_REFERENCE_KIND_LABELS,
    CANDIDATE_STATUS_LABELS,
    DECODE_COST_KIND_LABELS,
    DISPATCH_MODE_LABELS,
    DISPATCH_RULE_LABELS,
    EXECUTION_KIND_LABELS,
    GRAPH_PROFILE_POLICY_LABELS,
    OBJECTIVE_STATUS_LABELS,
    PROCESS_CLOCK_LABELS,
    PROCESS_FLAG_LABELS,
    PROCESS_REASON_LABELS,
    PROCESS_SCOPE_LABELS,
    SCOPE_MEMBER_KIND_LABELS,
    SEARCH_STAGE_LABELS,
    SORT_STRATEGY_LABELS,
)
from core.services.workbench.facts.export_cells import boolean_text, detail_text
from core.services.workbench.facts.table_cells import number_text
from core.services.workbench.facts.unified_process import project_objective_process

from .decision_recommendation_export import COMMON_HEADERS, common_export_columns

_SCORE_FIELDS = tuple("评分分量" + str(index) for index in range(6))
_SCORE_UNITS = tuple("评分分量" + str(index) + "单位" for index in range(6))


def _values(raw, fields, cells):
    """``raw``'s fields under their headers; a field named in ``cells`` is written by its cell writer."""
    return {label: cells[key](raw[key]) if key in cells else raw[key] for key, label in fields}


def _direction_name(name):
    return OBJECTIVE_SPECS[name].process_label


def _list_text(texts):
    """Saved names in their saved order; none at all is 无."""
    return "、".join(texts) or "无"


def _optional_number(value):
    """A detail item's number that may not have been recorded; not recorded is 无."""
    return "无" if value is None else number_text(value)


def _reason(code):
    """A reason column: no reason recorded stays empty."""
    return None if code is None else PROCESS_REASON_LABELS[code]


def _by_kind(values, labels, write):
    return _list_text(labels[key] + " " + write(value) for key, value in values.items())


def _dispatch_rule(token):
    """As on the page: atc may carry its due-date horizon as ``atc:k=<value>``."""
    rule, _, horizon = token.partition(":k=")
    return DISPATCH_RULE_LABELS[rule] + ("（交期视野 " + horizon + "）" if horizon else "")


def _repair_text(decision):
    if decision is None:
        return "无"
    overrides = _list_text("工序 " + str(op_id) + " 设备 " + machine + " 人员 " + operator
                           for op_id, machine, operator in decision["resource_overrides"])
    return ("批次顺序 " + _list_text(decision["batch_order"]) + " / 工序顺序 "
            + _list_text(str(op_id) for op_id in decision["operation_order"]) + " / 资源改派 " + overrides)


def _profile_items(origin):
    """The public graph profile a candidate decoded with; a candidate without one records none."""
    if "graph_ready_profile" not in origin:
        return []
    profile = origin["graph_ready_profile"]
    return [("图档来源", SEARCH_STAGE_LABELS[profile["candidate_origin"]]), ("图档权重方案", profile["weight_profile_slug"]),
            ("图档生成方式", GRAPH_PROFILE_POLICY_LABELS[profile["candidate_policy"]]),
            ("图档格式版本", number_text(profile["schema_version"])), ("图档方案上限", number_text(profile["max_weight_profiles"]))]


def _candidate_sources(candidates):
    """Every candidate of the run with its catalog card, actual generation and dispatch, and search evidence."""
    return detail_text([[
        ("候选编号", candidate["candidate_ref"]), ("候选名称", candidate["label"]),
        ("状态", CANDIDATE_STATUS_LABELS[candidate["status"]]),
        ("代表方向", _list_text(_direction_name(name) for name in candidate["representative_objectives"])),
        ("首次发现（毫秒）", number_text(candidate["first_found_elapsed_ms"])),
        ("来源方向", _direction_name(origin["search_objective"])), ("来源阶段", SEARCH_STAGE_LABELS[origin["phase"]]),
        ("来源类型", SEARCH_STAGE_LABELS[origin["origin"]]), ("生成策略", SORT_STRATEGY_LABELS[origin["strategy"]]),
        ("派工方式", DISPATCH_MODE_LABELS[origin["dispatch_mode"]]), ("派工规则", _dispatch_rule(origin["dispatch_rule"])),
        ("修补决定", _repair_text(origin["repair_decision"])), ("计算请求编号", number_text(origin["request_id"])),
        ("计算事件编号", number_text(origin["source_event_ref"])), ("执行方式", EXECUTION_KIND_LABELS[origin["execution_kind"]]),
        *_profile_items(origin),
        ("证据排产编号", candidate["search_evidence_ref"]["run_ref"]),
        ("证据来源事件编号", _optional_number(candidate["search_evidence_ref"]["source_event_id"])),
    ] for candidate in candidates for origin in (candidate["origin"],)])


def _execution_counts(counts):
    return detail_text([[(EXECUTION_KIND_LABELS[kind], number_text(count)) for kind, count in counts.items()]])


# 动作与进步事件各自按什么记改善：动作只看完整方案、只给发起方向计；进步事件按评分改善的方向、在同一评价范围内比较。
_IMPROVEMENT_NOTE = ("搜索动作列出完整方案评分改善的方向。一个动作只给发起方向计一次改善。"
                     "进步事件按评分改善的方向记录，同一部分安排范围内的改善也计入。")


def _budget(budget):
    """The run's shared budget summary, item by item, then once how actions and progress events count an improvement;
    the per-direction ledger is the 目标预算 table."""
    return detail_text([[
        ("预算规则", budget["policy"]), ("计时来源", PROCESS_CLOCK_LABELS[budget["clock"]]),
        ("总计算预算（秒）", number_text(budget["configured_seconds"])), ("实际用时（秒）", number_text(budget["elapsed_seconds"])),
        ("剩余预算（秒）", number_text(budget["remaining_seconds"])),
        ("超出预算（秒）", number_text(budget["deadline_overrun_seconds"])),
        ("真实排法计算次数", number_text(budget["actual_decoder_count"])),
        ("排法计算用时（秒）", number_text(budget["actual_decode_seconds"])),
        ("各类计算次数", _by_kind(budget["decode_counts_by_kind"], DECODE_COST_KIND_LABELS, number_text)),
        ("各类计算用时样本（秒）", _by_kind(budget["cost_samples"], DECODE_COST_KIND_LABELS,
                                       lambda samples: "，".join(number_text(value) for value in samples) or "无")),
        ("各类计算预估用时（秒）", _by_kind(budget["cost_estimates"], DECODE_COST_KIND_LABELS, number_text)),
        ("因预算未执行次数", _by_kind(budget["admission_skips"], PROCESS_REASON_LABELS, number_text)),
        ("动作数", number_text(budget["action_count"])), ("新排法决策", number_text(budget["new_decisions"])),
        ("复用已核验决策", number_text(budget["reused_decisions"])),
        ("各阶段用时（秒）", _by_kind(budget["phase_elapsed_seconds"], SEARCH_STAGE_LABELS, number_text)),
        ("首个完整解（秒）", _optional_number(budget["first_complete_elapsed_seconds"])),
        ("最后进展（秒）", number_text(budget["last_improvement_elapsed_seconds"])),
        ("无进展新决策数", number_text(budget["stalled_new_decisions"])),
        ("无进展决策上限", number_text(budget["stall_decision_limit"])),
        ("无进展时长上限（秒）", number_text(budget["stall_seconds"])),
        ("辅助方向试探上限", number_text(budget["auxiliary_probe_limit"])),
        ("停止判断", "无" if budget["stop_reason"] is None else PROCESS_REASON_LABELS[budget["stop_reason"]]),
    ]]) + "；" + _IMPROVEMENT_NOTE


def _sampling(sampling):
    return detail_text([[
        ("保存方式", sampling["policy"]), ("最多保留点数", number_text(sampling["point_budget"])),
        ("原进展事件数", number_text(sampling["event_total_count"])), ("保留点数", number_text(sampling["retained_point_count"])),
        ("分段数", number_text(sampling["bucket_count"])), ("分段宽度（毫秒）", number_text(sampling["bucket_width_ms"])),
        ("必留记录", _list_text(PROCESS_FLAG_LABELS[flag] for flag in sampling["mandatory"])),
    ]])


def process_export_tables(data, snapshot):
    common = common_export_columns(data, snapshot)
    records = _unified_records(data["export_process"])
    return {title: (COMMON_HEADERS + fields, [common + [row[field] for field in fields] for row in records[title]])
            for title, fields in _UNIFIED_TABLE_FIELDS}


def process_csv(data, snapshot):
    common = dict(zip(COMMON_HEADERS, common_export_columns(data, snapshot)))
    records = _unified_records(data["export_process"])
    return UNIFIED_PROCESS_CSV_HEADERS, [[merged.get(field) for field in UNIFIED_PROCESS_CSV_HEADERS]
        for rows in records.values() for row in rows for merged in ({**common, **row},)]


_UNIFIED_DIRECTION_FIELDS = ("优化方向", "优化方向名称", "主指标key", "主指标", "主指标单位")
_UNIFIED_COUNT_FIELDS = (("actual_decoder_calls", "共同实际排程调用数"), ("new_decisions", "共同新增决策数"),
    ("decision_reuses", "共同决策复用数"), ("skipped_requests", "共同跳过执行次数"),
    ("failed_decoder_calls", "共同排程失败数"), ("request_count", "共同不同决策请求数"))
_UNIFIED_GOAL_FIELDS = (("objective_status", "方向状态"), ("weight", "方向预算权重"),
    ("elapsed_seconds", "方向实际耗时（秒）"), ("charged_seconds", "方向计入预算耗时（秒）"),
    ("preparation_seconds", "方向准备耗时（秒）"), ("action_count", "方向动作数"),
    ("new_decisions", "方向新增决策数"), ("reused_decisions", "方向复用决策数"),
    ("probe_decisions", "方向探测决策数"), ("minimum_opportunity", "方向已取得最小机会"),
    ("improvement_action_count", "方向改善动作数"), ("has_gain", "方向已有改善"),
    ("feedback_rate", "方向改善反馈率"), ("feedback_bonus", "方向预算反馈增量"),
    ("unavailable_reason", "方向无机会原因"), ("budget_reason", "方向预算原因"))
_UNIFIED_ACTION_FIELDS = (("action_id", "动作编号"), ("phase", "阶段"), ("initial_construction", "共同首次构造"),
    ("started_elapsed_ms", "动作起点（毫秒）"), ("finished_elapsed_ms", "动作终点（毫秒）"),
    ("elapsed_ms", "动作实际耗时（毫秒）"), ("evaluation_count", "动作评估数"),
    ("verified_evaluation_count", "动作已验证评估数"), ("new_decisions", "动作新增决策数"),
    ("reused_decisions", "动作复用决策数"), ("skip_reason", "动作跳过原因"))
_UNIFIED_STAGE_FIELDS = (("phase", "阶段"), ("start_elapsed_ms", "阶段动作起点（毫秒）"),
    ("end_elapsed_ms", "阶段动作终点（毫秒）"), ("elapsed_ms", "阶段预算累计耗时（毫秒）"),
    ("action_count", "阶段动作数"), ("evaluation_count", "阶段评估数"),
    ("verified_evaluation_count", "阶段已验证评估数"), ("new_decisions", "阶段新增决策数"),
    ("reused_decisions", "阶段复用决策数"))
_UNIFIED_BRIDGE_FIELDS = (("search_objective", "实际搜索方向"), ("phase", "阶段"),
    ("before_entry_id", "桥接前条目编号"), ("after_entry_id", "桥接后条目编号"),
    ("source_event_id", "来源事件编号"), ("started_elapsed_ms", "桥接起点（毫秒）"),
    ("finished_elapsed_ms", "桥接终点（毫秒）"), ("elapsed_ms", "桥接实际耗时（毫秒）"),
    ("same_arrangement", "桥接安排相同"), ("decoder_executed", "桥接实际调用排程"), ("reference_kind", "桥接来源类型"))
_UNIFIED_SCORE_KEYS = tuple("评分分量" + str(index) + "指标key" for index in range(6))
_UNIFIED_TABLE_FIELDS = (
    ("共同计算", ("record_kind", "过程版本", "共同计时来源", "共同总耗时（毫秒）", "首次完整解（毫秒）", "停止原因", "主目标",
        "目标方向目录", "查看过程候选编号", "查看过程候选名称", "查看过程来源事件编号", "共同候选来源目录", "共同执行类型计数", "共同预算")
        + tuple(label for _, label in _UNIFIED_COUNT_FIELDS)),
    ("目标预算", ("record_kind",) + _UNIFIED_DIRECTION_FIELDS + tuple(label for _, label in _UNIFIED_GOAL_FIELDS)
        + ("首次真实评分改善（毫秒）", "最后真实评分改善（毫秒）", "进步采样记录", "方向无赢家原因码", "方向无赢家原因")),
    ("进步事件", ("record_kind",) + _UNIFIED_DIRECTION_FIELDS + ("累计共同耗时（毫秒）", "档案条目编号", "来源事件编号", "实际搜索方向", "实际来源",
        "阶段", "已验证", "评价范围编号", "连续段", "进步标记", "业务主值") + _SCORE_FIELDS + _SCORE_UNITS + _UNIFIED_SCORE_KEYS),
    ("搜索动作", ("record_kind",) + _UNIFIED_DIRECTION_FIELDS + tuple(label for _, label in _UNIFIED_ACTION_FIELDS) + ("动作改善方向",)),
    ("搜索阶段", ("record_kind",) + _UNIFIED_DIRECTION_FIELDS + tuple(label for _, label in _UNIFIED_STAGE_FIELDS)),
    ("评价范围", ("record_kind", "评价范围编号", "目标评价范围", "评分分量已知", "本次工序已排齐", "已排工序成员数", "排齐批次成员数")),
    ("范围成员", ("record_kind", "评价范围编号", "成员类型", "成员顺序", "成员永久编号")),
    ("真实桥接", ("record_kind",) + tuple(label for _, label in _UNIFIED_BRIDGE_FIELDS)),
)
UNIFIED_PROCESS_CSV_HEADERS = COMMON_HEADERS + tuple(dict.fromkeys(field for _, fields in _UNIFIED_TABLE_FIELDS for field in fields))


_GOAL_CELLS = {"objective_status": OBJECTIVE_STATUS_LABELS.__getitem__, "minimum_opportunity": boolean_text,
               "has_gain": boolean_text, "unavailable_reason": _reason, "budget_reason": _reason}
_ACTION_CELLS = {"phase": SEARCH_STAGE_LABELS.__getitem__, "initial_construction": boolean_text, "skip_reason": _reason}
_STAGE_CELLS = {"phase": SEARCH_STAGE_LABELS.__getitem__}
_BRIDGE_CELLS = {"search_objective": _direction_name, "phase": SEARCH_STAGE_LABELS.__getitem__,
                 "same_arrangement": boolean_text, "decoder_executed": boolean_text,
                 "reference_kind": BRIDGE_REFERENCE_KIND_LABELS.__getitem__}


def _direction(objective):
    """优化方向 keeps the objective key beside its name, as 主指标key does beside 主指标."""
    return {"优化方向": objective["name"], "优化方向名称": objective["label"], "主指标key": objective["primary_metric_key"],
            "主指标": objective["primary_metric_label"], "主指标单位": objective["unit"]}


def _unified_point(point, direction, score_fields):
    return {"record_kind": "progress_point", **direction, "累计共同耗时（毫秒）": point["elapsed_ms"],
        "档案条目编号": point["entry_id"], "来源事件编号": point["source_event_id"],
        "实际搜索方向": _direction_name(point["search_objective"]), "实际来源": SEARCH_STAGE_LABELS[point["origin"]],
        "阶段": SEARCH_STAGE_LABELS[point["phase"]], "已验证": boolean_text(point["verified"]), "评价范围编号": point["scope_ref"],
        "连续段": point["segment"], "进步标记": _list_text(PROCESS_FLAG_LABELS[flag] for flag in point["flags"]),
        "业务主值": point["primary_value"],
        **{label: point["score"][index] if index < len(point["score"]) else None for index, label in enumerate(_SCORE_FIELDS)},
        **{label: point["field_order"][index] if index < len(point["field_order"]) else None for index, label in enumerate(_UNIFIED_SCORE_KEYS)},
        **{label: score_fields[point["field_order"][index]]["unit"] if index < len(point["field_order"]) else None
           for index, label in enumerate(_SCORE_UNITS)}}


def _unified_records(saved):
    """Export one run's saved shared process."""
    records = {title: [] for title, _ in _UNIFIED_TABLE_FIELDS}
    current = saved["projected"]
    process = saved["process"]
    source_event, candidate = current["source_event"], current["candidate"]
    records["共同计算"].append({"record_kind": "run_process_summary", "过程版本": current["process_version"],
        "共同计时来源": PROCESS_CLOCK_LABELS[process["clock"]], "共同总耗时（毫秒）": current["summary"]["elapsed_ms"],
        "首次完整解（毫秒）": current["summary"]["first_complete_elapsed_ms"],
        "停止原因": PROCESS_REASON_LABELS[current["stop_reason"]], "主目标": _direction_name(process["primary_objective"]),
        "目标方向目录": _list_text(_direction_name(name) for name in process["target_objectives"]),
        "查看过程候选编号": candidate["candidate_ref"],
        "查看过程候选名称": candidate["label"],
        "查看过程来源事件编号": source_event["event_id"] if source_event is not None else None,
        "共同候选来源目录": _candidate_sources(current["candidates"]),
        "共同执行类型计数": _execution_counts(current["counts"]["execution_counts"]),
        "共同预算": _budget(current["budget"]),
        **{label: current["counts"][key] for key, label in _UNIFIED_COUNT_FIELDS}})
    selected_name = current["selected_objective"]["name"]
    shared = saved["shared"]
    for name in saved["export_objectives"]:
        projected = (
            current
            if name == selected_name
            else project_objective_process(process, objective=name, shared=shared)
        )
        objective = projected["selected_objective"]
        direction = _direction(objective)
        score_fields = {field["key"]: field for field in objective["score_fields"]}
        records["目标预算"].append({"record_kind": "objective_budget", **direction,
            **_values(projected["budget"]["objectives"][name], _UNIFIED_GOAL_FIELDS, _GOAL_CELLS),
            "首次真实评分改善（毫秒）": projected["summary"]["first_improvement_elapsed_ms"],
            "最后真实评分改善（毫秒）": projected["summary"]["last_improvement_elapsed_ms"],
            "进步采样记录": _sampling(projected["progress"]["sampling"]),
            "方向无赢家原因码": projected["progress"]["winner_reason_code"],
            "方向无赢家原因": projected["progress"]["winner_reason_text"]})
        records["进步事件"].extend(_unified_point(point, direction, score_fields) for point in projected["progress"]["points"])
        records["搜索动作"].extend({"record_kind": "search_action", **direction, **_values(action, _UNIFIED_ACTION_FIELDS, _ACTION_CELLS),
            "动作改善方向": _list_text(_direction_name(target) for target in action["improved_objectives"])}
            for action in projected["actions"])
        records["搜索阶段"].extend({"record_kind": "stage", **direction, **_values(stage, _UNIFIED_STAGE_FIELDS, _STAGE_CELLS)}
                                 for stage in projected["stages"])
    for scope_ref, scope in process["scopes"].items():
        records["评价范围"].append({"record_kind": "score_scope", "评价范围编号": scope_ref,
            "目标评价范围": PROCESS_SCOPE_LABELS[scope["objective_scope"]], "评分分量已知": boolean_text(scope["components_known"]),
            "本次工序已排齐": boolean_text(scope["is_complete"]),
            "已排工序成员数": len(scope["scheduled_operation_refs"]), "排齐批次成员数": len(scope["complete_batch_refs"])})
        for kind, members in (("scheduled_operation", scope["scheduled_operation_refs"]), ("complete_batch", scope["complete_batch_refs"])):
            records["范围成员"].extend({"record_kind": "scope_member", "评价范围编号": scope_ref, "成员类型": SCOPE_MEMBER_KIND_LABELS[kind],
                "成员顺序": index, "成员永久编号": member} for index, member in enumerate(members, 1))
    records["真实桥接"].extend({"record_kind": "bridge", **_values(bridge, _UNIFIED_BRIDGE_FIELDS, _BRIDGE_CELLS)}
                             for bridge in current["bridges"])
    return records
