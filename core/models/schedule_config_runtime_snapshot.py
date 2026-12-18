from __future__ import annotations

from dataclasses import dataclass, fields
from typing import Any, Dict, Literal, Mapping

from core.models.enums import SortStrategy, YesNo

from .schedule_config_runtime_fields import get_field_spec

# The admitted choice values of the field specs (schedule_config_runtime_fields), for the type checker.
DispatchModeName = Literal["batch_order", "sgs"]
AlgoModeName = Literal["greedy", "improve"]
ObjectiveName = Literal["min_overdue", "min_tardiness", "min_weighted_tardiness", "min_changeover"]
GraphAnalysisModeName = Literal["off", "report", "on"]
SearchDepthTierName = Literal["fast", "standard", "deep"]

_YES_NO_FLAGS = {YesNo.YES.value: True, YesNo.NO.value: False}


# 页面服务与算法共同使用的配置值对象：只放排产真用的字段，开关已是 bool。
@dataclass(frozen=True)
class ScheduleConfigSnapshot:
    sort_strategy: SortStrategy
    priority_weight: float
    due_weight: float
    dispatch_mode: DispatchModeName
    dispatch_rule: str
    auto_assign_enabled: bool
    algo_mode: AlgoModeName
    search_depth_tier: SearchDepthTierName
    objective: ObjectiveName
    freeze_window_enabled: bool
    freeze_window_days: int
    graph_analysis_mode: GraphAnalysisModeName


_SNAPSHOT_FIELDS = tuple(item.name for item in fields(ScheduleConfigSnapshot))


def snapshot_from_values(values: Mapping[str, Any]) -> ScheduleConfigSnapshot:
    """The one typed projection of coerced field values: yes/no become bool, the strategy name becomes
    SortStrategy, other fields stay as admitted."""
    typed: Dict[str, Any] = {key: _typed_value(key, values[key]) for key in _SNAPSHOT_FIELDS}
    return ScheduleConfigSnapshot(**typed)


def _typed_value(key: str, value: Any) -> Any:
    if key == "sort_strategy":
        return SortStrategy(value)
    return _YES_NO_FLAGS[value] if get_field_spec(key).field_type == "yes_no" else value


__all__ = ["ScheduleConfigSnapshot", "snapshot_from_values"]
