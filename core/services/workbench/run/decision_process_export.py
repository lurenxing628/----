"""Export tables from the same projection of one run's saved shared process.

Cells for people are written as each row is built: directions by the process page's names, stages, reasons, flags and
statuses in Chinese, yes/no as 是/否, and the saved collections as Chinese item lists that keep every item. Every
milestone is a decode sequence number; the run's total elapsed milliseconds are the only time observation. Record kinds,
objective and metric keys, scope numbers, member order, score components and versions stay as saved.
"""

from core.models.objective import OBJECTIVE_SPECS
from core.models.workbench_terms import (
    CANDIDATE_STATUS_LABELS,
    DISPATCH_MODE_LABELS,
    DISPATCH_RULE_LABELS,
    OBJECTIVE_STATUS_LABELS,
    PROCESS_FLAG_LABELS,
    PROCESS_SCOPE_LABELS,
    PROCESS_STOP_REASON_LABELS,
    SCOPE_MEMBER_KIND_LABELS,
    SEARCH_DEPTH_TIER_LABELS,
    SEARCH_STAGE_LABELS,
    SORT_STRATEGY_LABELS,
)
from core.services.workbench.facts.export_cells import boolean_text, detail_text
from core.services.workbench.facts.table_cells import number_text
from core.services.workbench.facts.unified_process import project_objective_process

from .decision_recommendation_export import COMMON_HEADERS, common_export_columns

_SCORE_FIELDS = tuple("评分分量" + str(index) for index in range(6))
_SCORE_UNITS = tuple("评分分量" + str(index) + "单位" for index in range(6))
_SCORE_KEYS = tuple("评分分量" + str(index) + "指标key" for index in range(6))


def _values(raw, fields, cells):
    """``raw``'s fields under their headers; a field named in ``cells`` is written by its cell writer."""
    return {label: cells[key](raw[key]) if key in cells else raw[key] for key, label in fields}


def _direction_name(name):
    return OBJECTIVE_SPECS[name].process_label


def _list_text(texts):
    """Saved names in their saved order; none at all is 无."""
    return "、".join(texts) or "无"


def _dispatch_rule(token):
    """As on the page: atc may carry its due-date horizon as ``atc:k=<value>``; batch-order dispatch records no rule."""
    if token is None:
        return "无"
    rule, _, horizon = token.partition(":k=")
    return DISPATCH_RULE_LABELS[rule] + ("（交期视野 " + horizon + "）" if horizon else "")


def _candidate_sources(candidates):
    """Every candidate of the run with its catalog card, the decode that first found it and its actual generation."""
    return detail_text(
        [
            [
                ("候选编号", candidate["candidate_ref"]),
                ("候选名称", candidate["label"]),
                ("状态", CANDIDATE_STATUS_LABELS[candidate["status"]]),
                ("代表方向", _list_text(_direction_name(name) for name in candidate["representative_objectives"])),
                ("首次发现序号", number_text(candidate["first_found_seq"])),
                ("来源方向", _direction_name(origin["search_objective"])),
                ("来源阶段", SEARCH_STAGE_LABELS[origin["phase"]]),
                ("生成策略", SORT_STRATEGY_LABELS[origin["strategy"]]),
                ("派工方式", DISPATCH_MODE_LABELS[origin["dispatch_mode"]]),
                ("派工规则", _dispatch_rule(origin["dispatch_rule"])),
            ]
            for candidate in candidates
            for origin in (candidate["origin"],)
        ]
    )


def process_export_tables(data, snapshot):
    common = common_export_columns(data, snapshot)
    records = _unified_records(data["export_process"])
    return {
        title: (COMMON_HEADERS + fields, [common + [row[field] for field in fields] for row in records[title]])
        for title, fields in _UNIFIED_TABLE_FIELDS
    }


def process_csv(data, snapshot):
    common = dict(zip(COMMON_HEADERS, common_export_columns(data, snapshot)))
    records = _unified_records(data["export_process"])
    return UNIFIED_PROCESS_CSV_HEADERS, [
        [merged.get(field) for field in UNIFIED_PROCESS_CSV_HEADERS]
        for rows in records.values()
        for row in rows
        for merged in ({**common, **row},)
    ]


_UNIFIED_DIRECTION_FIELDS = ("优化方向", "优化方向名称", "主指标key", "主指标", "主指标单位")
_UNIFIED_GOAL_FIELDS = (
    ("objective_status", "方向状态"),
    ("allotted_decodes", "方向分配排法计算次数"),
    ("consumed_decodes", "方向已用排法计算次数"),
)
_UNIFIED_STAGE_FIELDS = (
    ("phase", "阶段"),
    ("first_seq", "阶段首个序号"),
    ("last_seq", "阶段末个序号"),
    ("decodes", "阶段排法计算次数"),
    ("improvements", "阶段评分改善次数"),
)
_UNIFIED_TABLE_FIELDS = (
    (
        "共同计算",
        (
            "record_kind",
            "过程版本",
            "共同总耗时（毫秒）",
            "停止原因",
            "主目标",
            "目标方向目录",
            "搜索深度",
            "排法计算预算次数",
            "已用排法计算次数",
            "复用排法计算次数",
            "首个完整解序号",
            "查看过程候选编号",
            "查看过程候选名称",
            "查看过程候选首次发现序号",
            "共同候选来源目录",
        ),
    ),
    (
        "目标预算",
        ("record_kind",)
        + _UNIFIED_DIRECTION_FIELDS
        + tuple(label for _, label in _UNIFIED_GOAL_FIELDS)
        + ("首次评分改善序号", "最后评分改善序号", "进展事件总数", "方向无赢家原因码", "方向无赢家原因"),
    ),
    (
        "进步事件",
        ("record_kind",)
        + _UNIFIED_DIRECTION_FIELDS
        + ("排法计算序号", "实际搜索方向", "阶段", "评价范围编号", "进步标记", "业务主值")
        + _SCORE_FIELDS
        + _SCORE_UNITS
        + _SCORE_KEYS,
    ),
    ("搜索阶段", ("record_kind",) + _UNIFIED_DIRECTION_FIELDS + tuple(label for _, label in _UNIFIED_STAGE_FIELDS)),
    (
        "评价范围",
        (
            "record_kind",
            "评价范围编号",
            "目标评价范围",
            "评分分量已知",
            "本次工序已排齐",
            "已排工序成员数",
            "排齐批次成员数",
        ),
    ),
    ("范围成员", ("record_kind", "评价范围编号", "成员类型", "成员顺序", "成员永久编号")),
)
UNIFIED_PROCESS_CSV_HEADERS = COMMON_HEADERS + tuple(
    dict.fromkeys(field for _, fields in _UNIFIED_TABLE_FIELDS for field in fields)
)


_GOAL_CELLS = {"objective_status": OBJECTIVE_STATUS_LABELS.__getitem__}
_STAGE_CELLS = {"phase": SEARCH_STAGE_LABELS.__getitem__}


def _direction(objective):
    """优化方向 keeps the objective key beside its name, as 主指标key does beside 主指标."""
    return {
        "优化方向": objective["name"],
        "优化方向名称": objective["label"],
        "主指标key": objective["primary_metric_key"],
        "主指标": objective["primary_metric_label"],
        "主指标单位": objective["unit"],
    }


def _unified_point(point, direction, score_fields):
    """A point's saved score in the direction's field order; a score saving only the unscheduled count leaves the rest
    empty, while every component's key and unit stay written."""
    score = point["score"]
    return {
        "record_kind": "progress_point",
        **direction,
        "排法计算序号": point["seq"],
        "实际搜索方向": _direction_name(point["search_objective"]),
        "阶段": SEARCH_STAGE_LABELS[point["phase"]],
        "评价范围编号": point["scope_ref"],
        "进步标记": _list_text(PROCESS_FLAG_LABELS[flag] for flag in point["flags"]),
        "业务主值": point["primary_value"],
        **{label: score[index] if index < len(score) else None for index, label in enumerate(_SCORE_FIELDS)},
        **{
            label: score_fields[index]["key"] if index < len(score_fields) else None
            for index, label in enumerate(_SCORE_KEYS)
        },
        **{
            label: score_fields[index]["unit"] if index < len(score_fields) else None
            for index, label in enumerate(_SCORE_UNITS)
        },
    }


def _unified_records(saved):
    """Export one run's saved shared process."""
    records = {title: [] for title, _ in _UNIFIED_TABLE_FIELDS}
    current = saved["projected"]
    process = saved["process"]
    candidate, budget = current["candidate"], current["budget"]
    records["共同计算"].append(
        {
            "record_kind": "run_process_summary",
            "过程版本": current["process_version"],
            "共同总耗时（毫秒）": current["summary"]["elapsed_ms"],
            "停止原因": PROCESS_STOP_REASON_LABELS[current["stop_reason"]],
            "主目标": _direction_name(process["primary_objective"]),
            "目标方向目录": _list_text(_direction_name(name) for name in process["target_objectives"]),
            "搜索深度": SEARCH_DEPTH_TIER_LABELS[budget["search_depth_tier"]],
            "排法计算预算次数": budget["budget_decodes"],
            "已用排法计算次数": budget["consumed_decodes"],
            "复用排法计算次数": budget["reused_decodes"],
            "首个完整解序号": current["summary"]["first_complete_seq"],
            "查看过程候选编号": candidate["candidate_ref"],
            "查看过程候选名称": candidate["label"],
            "查看过程候选首次发现序号": candidate["first_found_seq"],
            "共同候选来源目录": _candidate_sources(current["candidates"]),
        }
    )
    selected_name = current["selected_objective"]["name"]
    shared = saved["shared"]
    for name in saved["export_objectives"]:
        projected = (
            current if name == selected_name else project_objective_process(process, objective=name, shared=shared)
        )
        objective = projected["selected_objective"]
        direction = _direction(objective)
        records["目标预算"].append(
            {
                "record_kind": "objective_budget",
                **direction,
                **_values(projected["budget"]["objectives"][name], _UNIFIED_GOAL_FIELDS, _GOAL_CELLS),
                "首次评分改善序号": projected["summary"]["first_improvement_seq"],
                "最后评分改善序号": projected["summary"]["last_improvement_seq"],
                "进展事件总数": projected["progress"]["event_total_count"],
                "方向无赢家原因码": projected["progress"]["winner_reason_code"],
                "方向无赢家原因": projected["progress"]["winner_reason_text"],
            }
        )
        records["进步事件"].extend(
            _unified_point(point, direction, objective["score_fields"]) for point in projected["progress"]["points"]
        )
        records["搜索阶段"].extend(
            {"record_kind": "stage", **direction, **_values(stage, _UNIFIED_STAGE_FIELDS, _STAGE_CELLS)}
            for stage in projected["stages"]
        )
    for scope_ref, scope in process["scopes"].items():
        records["评价范围"].append(
            {
                "record_kind": "score_scope",
                "评价范围编号": scope_ref,
                "目标评价范围": PROCESS_SCOPE_LABELS[scope["objective_scope"]],
                "评分分量已知": boolean_text(scope["components_known"]),
                "本次工序已排齐": boolean_text(scope["is_complete"]),
                "已排工序成员数": len(scope["scheduled_operation_refs"]),
                "排齐批次成员数": len(scope["complete_batch_refs"]),
            }
        )
        for kind, members in (
            ("scheduled_operation", scope["scheduled_operation_refs"]),
            ("complete_batch", scope["complete_batch_refs"]),
        ):
            records["范围成员"].extend(
                {
                    "record_kind": "scope_member",
                    "评价范围编号": scope_ref,
                    "成员类型": SCOPE_MEMBER_KIND_LABELS[kind],
                    "成员顺序": index,
                    "成员永久编号": member,
                }
                for index, member in enumerate(members, 1)
            )
    return records
