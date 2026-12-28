"""Objective specification and projection for pure data consumers."""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Dict, List, Mapping, Sequence, Tuple, Union

from .duration import HOUR_US
from .wire_objectives_gen import SOLVE_OBJECTIVE_METRICS, SOLVE_OBJECTIVE_TARGETS

# 评分分量的名称与单位：保存评分（``best_score_schema_for_spec``）、计算过程曲线与推荐解释共用这一处。
_METRIC_LABELS: Dict[str, Tuple[str, str]] = {
    "failed_ops": ("未安排工序", "道"),
    "overdue_count": ("算法超期批次", "批次"),
    "total_tardiness_hours": ("算法总拖期", "小时"),
    "weighted_tardiness_hours": ("算法加权拖期", "小时"),
    "makespan_hours": ("安排总时长", "小时"),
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


_OBJECTIVE_LABELS: Dict[str, Tuple[str, str, str]] = {
    "min_overdue": ("最少超期", "最少超期", "交期优先"),
    "min_tardiness": ("最少总拖期小时", "最少总拖期小时", "超期更轻"),
    "min_weighted_tardiness": ("最少加权拖期小时", "最少加权拖期小时", "加权拖期更轻"),
    "min_changeover": ("最少换型次数", "最少算法工种切换次数", "切换更少"),
}

OBJECTIVE_SPECS: Mapping[str, ObjectiveSpec] = MappingProxyType(
    {
        name: ObjectiveSpec(
            choice_label=choice_label,
            process_label=process_label,
            candidate_label=candidate_label,
            metric_keys=SOLVE_OBJECTIVE_METRICS[name],
            target_objectives=SOLVE_OBJECTIVE_TARGETS[name],
        )
        for name, (choice_label, process_label, candidate_label) in _OBJECTIVE_LABELS.items()
    }
)


def metric_label_for(metric_key: str) -> str:
    return _METRIC_LABELS[metric_key][0]


def metric_unit_for(metric_key: str) -> str:
    return _METRIC_LABELS[metric_key][1]


def score_display_values(field_order: Sequence[str], exact: Sequence[int]) -> List[Union[int, float]]:
    """评分精确分量（按 ``field_order`` 对位，分量未知时只有未安排工序数）换成展示数：单位是小时的分量是整数微秒除以
    ``HOUR_US``（一次真除），计数原样。候选各方向评分与保存过程的过程点评分都用这一个换算。"""
    return [value / HOUR_US if metric_unit_for(key) == "小时" else value for key, value in zip(field_order, exact)]


def best_score_schema_for_spec(spec: ObjectiveSpec) -> List[Dict[str, Any]]:
    parts = (("failed_ops", metric_label_for("failed_ops")),) + tuple(
        (key, metric_label_for(key)) for key in spec.metric_keys
    )
    return [{"index": int(idx), "key": key, "label": label} for idx, (key, label) in enumerate(parts)]


__all__ = [
    "OBJECTIVE_SPECS",
    "ObjectiveSpec",
    "best_score_schema_for_spec",
    "metric_label_for",
    "metric_unit_for",
    "score_display_values",
]
