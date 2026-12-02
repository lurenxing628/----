"""Objective specification and projection for pure data consumers."""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Dict, List, Mapping, Tuple

# 评分分量的名称与单位：保存评分（``best_score_schema``）、计算过程曲线与推荐解释共用这一处。
_METRIC_LABELS: Dict[str, Tuple[str, str]] = {
    "failed_ops": ("未安排工序", "道"),
    "overdue_count": ("算法超期批次", "批次"),
    "total_tardiness_hours": ("算法总拖期", "小时"),
    "weighted_tardiness_hours": ("算法加权拖期", "小时"),
    "makespan_hours": ("已排跨度", "小时"),
    "changeover_count": ("算法工种切换", "次"),
}


@dataclass(frozen=True)
class ObjectiveSpec:
    """单个排产优化目标的唯一不可变规格：配置/过程/候选标签、评分指标序与共享探索方向。"""

    choice_label: str
    process_label: str
    candidate_label: str
    metric_keys: Tuple[str, ...]
    target_objectives: Tuple[str, ...]


OBJECTIVE_SPECS: Mapping[str, ObjectiveSpec] = MappingProxyType(
    {
        "min_overdue": ObjectiveSpec(
            choice_label="最少超期",
            process_label="最少超期",
            candidate_label="交期优先",
            metric_keys=(
                "overdue_count",
                "weighted_tardiness_hours",
                "total_tardiness_hours",
                "makespan_hours",
                "changeover_count",
            ),
            target_objectives=("min_overdue", "min_tardiness", "min_changeover"),
        ),
        "min_tardiness": ObjectiveSpec(
            choice_label="最少拖期小时",
            process_label="最少拖期小时",
            candidate_label="拖期更轻",
            metric_keys=(
                "total_tardiness_hours",
                "overdue_count",
                "weighted_tardiness_hours",
                "makespan_hours",
                "changeover_count",
            ),
            target_objectives=("min_tardiness", "min_overdue", "min_changeover"),
        ),
        "min_weighted_tardiness": ObjectiveSpec(
            choice_label="最少加权拖期小时",
            process_label="最少加权拖期小时",
            candidate_label="加权拖期更轻",
            metric_keys=(
                "weighted_tardiness_hours",
                "total_tardiness_hours",
                "makespan_hours",
                "changeover_count",
            ),
            target_objectives=("min_weighted_tardiness", "min_overdue", "min_changeover"),
        ),
        "min_changeover": ObjectiveSpec(
            choice_label="最少换型次数",
            process_label="最少算法工种切换次数",
            candidate_label="切换更少",
            metric_keys=(
                "changeover_count",
                "overdue_count",
                "total_tardiness_hours",
                "weighted_tardiness_hours",
                "makespan_hours",
            ),
            target_objectives=("min_changeover", "min_overdue", "min_tardiness"),
        ),
    }
)


def normalize_objective_name(objective: Any) -> str:
    if not isinstance(objective, str):
        raise ValueError(f"Unsupported objective: {objective!r}")
    text = objective.strip().lower()
    if text not in OBJECTIVE_SPECS:
        raise ValueError(f"Unsupported objective: {objective!r}")
    return text


def target_objectives_for(primary_objective: Any) -> Tuple[str, ...]:
    """Return the primary objective followed by its two search directions."""
    return OBJECTIVE_SPECS[normalize_objective_name(primary_objective)].target_objectives


def objective_metric_keys(objective: Any) -> Tuple[str, ...]:
    return OBJECTIVE_SPECS[normalize_objective_name(objective)].metric_keys


def comparison_metric_key(objective: Any) -> str:
    return objective_metric_keys(objective)[0]


def metric_label_for(metric_key: str) -> str:
    return _METRIC_LABELS[metric_key][0]


def metric_unit_for(metric_key: str) -> str:
    return _METRIC_LABELS[metric_key][1]


def best_score_schema_for_spec(spec: ObjectiveSpec) -> List[Dict[str, Any]]:
    parts = (("failed_ops", metric_label_for("failed_ops")),) + tuple(
        (key, metric_label_for(key)) for key in spec.metric_keys
    )
    return [{"index": int(idx), "key": key, "label": label} for idx, (key, label) in enumerate(parts)]


def best_score_schema(objective: Any) -> List[Dict[str, Any]]:
    return best_score_schema_for_spec(OBJECTIVE_SPECS[normalize_objective_name(objective)])


def objective_choice_labels() -> Dict[str, str]:
    return {key: spec.choice_label for key, spec in OBJECTIVE_SPECS.items()}


__all__ = [
    "OBJECTIVE_SPECS",
    "ObjectiveSpec",
    "best_score_schema",
    "best_score_schema_for_spec",
    "comparison_metric_key",
    "metric_label_for",
    "metric_unit_for",
    "normalize_objective_name",
    "objective_choice_labels",
    "objective_metric_keys",
    "target_objectives_for",
]
