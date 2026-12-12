"""Describe the recorded business-objective selection without rerunning it."""

from core.models.objective import metric_label_for, metric_unit_for, objective_choice_labels
from core.models.workbench_terms import STRATEGY_ROLE_LABELS


def _entry(key, label, text, *, state="complete", unit=None, selected=None,
           source="saved_selection", scope="fixed_algorithm_selection"):
    return {"key": key, "label": label, "text": text, "state": state, "unit": unit,
            "selected_value": selected, "source": source, "scope": scope}


_WINNER_UNAVAILABLE_TEXT = {
    "partial_scopes_incomparable": "该方向候选方案完成的工序或批次集合不同，无法直接比较，未单独指定最优方案。",
    "score_components_unavailable": "该方向所选范围缺少完整评分依据，未单独指定最优方案。",
}


def objective_winner_reason_text(reason_code):
    """Map one saved objective-winner unavailable reason code to plain Chinese, or None when available."""
    return None if reason_code is None else _WINNER_UNAVAILABLE_TEXT[reason_code]


def _strategy_card_explanation(basis, candidates_by_ref):
    cards = basis["strategy_cards"]
    primary = basis["primary_objective"]
    primary_label = objective_choice_labels()[primary]
    scope = basis["scoring_scope"]
    known = scope["components_known"]
    count_label = {1: "一套", 2: "两套", 3: "三套"}[len(candidates_by_ref)]
    selected_row = candidates_by_ref[basis["selected_candidate_ref"]]
    selected_role = selected_row["strategy_role"]
    selected_label = STRATEGY_ROLE_LABELS[selected_role]
    if selected_role == "rush_minimal_shift":
        headline = f"按{count_label}方案默认推荐“{selected_label}”，优先保障急单按期并尽量减少老计划顺延。"
    elif selected_role == "global_reoptimize":
        headline = f"急单最小顺延方案未通过，已回退推荐“{selected_label}”。"
    else:
        headline = f"其余候选方案未通过，已回退推荐“{selected_label}”。"
    winner_ref = cards["objective_winner_candidate_ref"]
    if winner_ref is None:
        winner_reason = basis["objective_winner_reasons"][primary]
        winner_text = objective_winner_reason_text(winner_reason)
    elif winner_ref == basis["selected_candidate_ref"]:
        winner_reason = None
        winner_text = "与默认推荐方案一致。"
    else:
        winner_reason = None
        winner_text = "另有候选方案在主目标评分上更优，可按需切换查看。"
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
            f"主目标（{primary_label}）最优",
            winner_text,
            state="complete" if winner_ref is not None else "unavailable",
            source="saved_selection",
            scope="shared_search",
        ),
    ]
    fields = basis["objective_field_order"][primary]
    for field, value in zip(fields, basis["selected_score"]):
        entries.append(_entry("score_" + field, metric_label_for(field), "按计算时保存的完整指标顺序记录。",
            state="complete" if value is not None else "unavailable", unit=metric_unit_for(field), selected=value,
            scope="saved_scoring_scope"))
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
    headline = ("按“" + objective_choice_labels()[primary] + "”推荐本次找到的最佳完整方案。" if scope["is_complete"] else
                "在本次已安排工序和完整批次范围内，按“" + objective_choice_labels()[primary] + "”推荐最佳方案。" if known else
                "已保存算法选中的部分安排；所选范围缺少完整评分依据。")
    entries = [_entry("shared_objectives", "共同优化", "多个业务方向共用一次求解和一份安排档案。",
                      state="complete", source="saved_selection", scope="shared_search")]
    fields = basis["objective_field_order"][primary]
    for field, value in zip(fields, basis["selected_score"]):
        entries.append(_entry("score_" + field, metric_label_for(field), "按计算时保存的完整指标顺序选择。",
            state="complete" if value is not None else "unavailable", unit=metric_unit_for(field), selected=value,
            scope="saved_scoring_scope"))
    issues = ([] if known else [{"code": "score_components_unavailable", "message": "所选范围缺少完整评分分量。"}])
    return {"headline": headline, "entries": entries, "issues": issues}


def unselected_explanation():
    """A run that saved no selection yet names what is not recorded."""
    return {"headline": "本次排产尚未保存推荐方案。",
            "entries": [_entry("selection_policy", "选择方式", "这条记录尚未保存选择依据。", state="unavailable"),
                        _entry("objective", "实际目标", "这条记录尚未保存主目标。", state="unavailable"),
                        _entry("selected_identity", "计算时推荐", "这条记录尚未保存推荐候选。", state="unavailable")],
            "issues": []}
