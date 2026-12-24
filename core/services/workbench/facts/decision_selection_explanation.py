"""Describe the recorded business-objective selection without rerunning it."""

from core.models.objective import OBJECTIVE_SPECS, metric_label_for, metric_unit_for
from core.models.workbench_terms import STRATEGY_ROLE_LABELS


def _entry(
    key,
    label,
    text,
    *,
    state="complete",
    unit=None,
    selected=None,
    source="saved_selection",
    scope="fixed_algorithm_selection",
):
    return {
        "key": key,
        "label": label,
        "text": text,
        "state": state,
        "unit": unit,
        "selected_value": selected,
        "source": source,
        "scope": scope,
    }


_WINNER_UNAVAILABLE_TEXT = {
    "partial_scopes_incomparable": "该方向候选方案完成的工序或批次集合不同，无法直接比较，未单独指定最优方案。",
    "score_components_unavailable": "该方向所选范围缺少完整评分依据，未单独指定最优方案。",
}


def objective_winner_reason_text(reason_code):
    """Map one saved objective-winner unavailable reason code to plain Chinese, or None when available."""
    return None if reason_code is None else _WINNER_UNAVAILABLE_TEXT[reason_code]


#: 有主方向赢家时，按它和默认推荐方案的关系（``primary_winner_relation``）说明。
_WINNER_RELATION_TEXT = {
    "same_candidate": "与默认推荐方案一致。",
    "broader_coverage": "另有候选方案排齐范围更完整（已排工序或完整批次更多），可按需切换查看。",
    "tied": "与默认推荐方案主目标评分并列（按预设顺序记为该方向代表），可按需切换查看。",
    "strictly_better": "另有候选方案在主目标评分上更优，可按需切换查看。",
}
#: 默认推荐的策略卡：内核先推荐 B 卡，B 卡未通过时推荐 C 卡。
_STRATEGY_HEADLINES = {
    "rush_minimal_shift": "按{count}方案默认推荐“{label}”，优先保障急单按期并尽量减少老计划顺延。",
    "global_reoptimize": "急单最小顺延方案未通过，已回退推荐“{label}”。",
}


def _strategy_card_explanation(basis, candidates_by_ref):
    cards = basis["strategy_cards"]
    primary = basis["primary_objective"]
    primary_label = OBJECTIVE_SPECS[primary].choice_label
    scope = basis["scoring_scope"]
    known = scope["components_known"]
    count_label = {1: "一套", 2: "两套", 3: "三套"}[len(candidates_by_ref)]
    selected_role = candidates_by_ref[basis["selected_candidate_ref"]]["strategy_role"]
    selected_label = STRATEGY_ROLE_LABELS[selected_role]
    headline = _STRATEGY_HEADLINES[selected_role].format(count=count_label, label=selected_label)
    relation = cards["primary_winner_relation"]
    if relation == "unavailable":
        winner_reason = basis["objective_winner_reasons"][primary]
        winner_text = objective_winner_reason_text(winner_reason)
    else:
        winner_reason, winner_text = None, _WINNER_RELATION_TEXT[relation]
    entries = [
        _entry(
            "strategy_card_selection",
            "默认方案推荐",
            f"存在在用正式计划，本轮生成{count_label}候选方案并默认推荐“{selected_label}”。",
            state="complete",
            source="saved_selection",
            scope="fixed_algorithm_selection",
        ),
        _entry(
            "primary_objective_winner",
            f"主目标（{primary_label}）方向代表",
            winner_text,
            state="unavailable" if relation == "unavailable" else "complete",
            source="saved_selection",
            scope="shared_search",
        ),
    ]
    fields = basis["objective_field_order"][primary]
    for field, value in zip(fields, basis["selected_score"]):
        entries.append(
            _entry(
                "score_" + field,
                metric_label_for(field),
                "按计算时保存的完整指标顺序记录。",
                state="complete" if value is not None else "unavailable",
                unit=metric_unit_for(field),
                selected=value,
                scope="saved_scoring_scope",
            )
        )
    issues = (
        []
        if known and winner_reason != "score_components_unavailable"
        else [{"code": "score_components_unavailable", "message": "所选范围缺少完整评分分量。"}]
    )
    return {"headline": headline, "entries": entries, "issues": issues}


def selection_explanation(basis, candidates_by_ref):
    if basis["strategy_cards"] is not None:
        return _strategy_card_explanation(basis, candidates_by_ref)
    primary = basis["primary_objective"]
    scope = basis["scoring_scope"]
    known = scope["components_known"]
    label = OBJECTIVE_SPECS[primary].choice_label
    headline = (
        "按“" + label + "”推荐本次找到的最佳完整方案。"
        if scope["is_complete"]
        else "在本次已安排工序和完整批次范围内，按“" + label + "”推荐最佳方案。"
        if known
        else "已保存算法选中的部分安排；所选范围缺少完整评分依据。"
    )
    entries = [
        _entry(
            "shared_objectives",
            "共同优化",
            "多个业务方向共用一次求解和一份安排档案。",
            state="complete",
            source="saved_selection",
            scope="shared_search",
        )
    ]
    fields = basis["objective_field_order"][primary]
    for field, value in zip(fields, basis["selected_score"]):
        entries.append(
            _entry(
                "score_" + field,
                metric_label_for(field),
                "按计算时保存的完整指标顺序选择。",
                state="complete" if value is not None else "unavailable",
                unit=metric_unit_for(field),
                selected=value,
                scope="saved_scoring_scope",
            )
        )
    issues = [] if known else [{"code": "score_components_unavailable", "message": "所选范围缺少完整评分分量。"}]
    return {"headline": headline, "entries": entries, "issues": issues}


def unselected_explanation():
    """A run that saved no selection yet names what is not recorded."""
    return {
        "headline": "本次排产尚未保存推荐方案。",
        "entries": [
            _entry("selection_policy", "选择方式", "这条记录尚未保存选择依据。", state="unavailable"),
            _entry("objective", "实际目标", "这条记录尚未保存主目标。", state="unavailable"),
            _entry("selected_identity", "计算时推荐", "这条记录尚未保存推荐候选。", state="unavailable"),
        ],
        "issues": [],
    }
