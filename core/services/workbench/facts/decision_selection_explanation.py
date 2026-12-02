"""Describe the recorded business-objective selection without rerunning it."""

from core.models.objective import metric_label_for, metric_unit_for, objective_choice_labels


def _entry(key, label, text, *, state="complete", unit=None, selected=None,
           source="saved_selection", scope="fixed_algorithm_selection"):
    return {"key": key, "label": label, "text": text, "state": state, "unit": unit,
            "selected_value": selected, "source": source, "scope": scope}


def selection_explanation(basis):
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
