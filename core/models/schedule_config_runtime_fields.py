from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Tuple

from core.models.enums import EFFICIENCY_BP_MAX, EFFICIENCY_BP_MIN, SortStrategy
from core.models.objective import OBJECTIVE_SPECS


# 产品配置字段的共同语义；服务层只为这些字段补页面元数据。
@dataclass(frozen=True)
class RuntimeConfigFieldSpec:
    key: str
    field_type: str
    default: Any
    min_value: Optional[float] = None
    max_value: Optional[int] = None
    choices: Tuple[str, ...] = field(default_factory=tuple)


_YES_NO_CHOICES = ("yes", "no")
_OBJECTIVE_CHOICES = tuple(OBJECTIVE_SPECS)

_FIELD_SPECS: Tuple[RuntimeConfigFieldSpec, ...] = (
    RuntimeConfigFieldSpec(
        key="sort_strategy",
        field_type="enum",
        default=SortStrategy.PRIORITY_FIRST.value,
        choices=tuple(item.value for item in SortStrategy),
    ),
    RuntimeConfigFieldSpec(key="priority_weight", field_type="float", default=0.4, min_value=0.0),
    RuntimeConfigFieldSpec(key="due_weight", field_type="float", default=0.5, min_value=0.0),
    RuntimeConfigFieldSpec(key="ready_weight", field_type="float", default=0.1, min_value=0.0),
    RuntimeConfigFieldSpec(
        key="holiday_default_efficiency_bp",
        field_type="int",
        default=8000,
        min_value=EFFICIENCY_BP_MIN,
        max_value=EFFICIENCY_BP_MAX,
    ),
    RuntimeConfigFieldSpec(
        key="dispatch_mode",
        field_type="enum",
        default="batch_order",
        choices=("batch_order", "sgs"),
    ),
    RuntimeConfigFieldSpec(
        key="dispatch_rule",
        field_type="enum",
        default="slack",
        choices=("slack", "cr", "atc"),
    ),
    RuntimeConfigFieldSpec(
        key="auto_assign_enabled",
        field_type="yes_no",
        default="no",
        choices=_YES_NO_CHOICES,
    ),
    RuntimeConfigFieldSpec(
        key="algo_mode",
        field_type="enum",
        default="improve",
        choices=("greedy", "improve"),
    ),
    RuntimeConfigFieldSpec(
        key="search_depth_tier",
        field_type="enum",
        default="standard",
        choices=("fast", "standard", "deep"),
    ),
    RuntimeConfigFieldSpec(
        key="objective",
        field_type="enum",
        default="min_overdue",
        choices=_OBJECTIVE_CHOICES,
    ),
    RuntimeConfigFieldSpec(
        key="freeze_window_enabled",
        field_type="yes_no",
        default="no",
        choices=_YES_NO_CHOICES,
    ),
    RuntimeConfigFieldSpec(key="freeze_window_days", field_type="int", default=0, min_value=0),
    RuntimeConfigFieldSpec(
        key="graph_analysis_mode",
        field_type="enum",
        default="on",
        choices=("off", "report", "on"),
    ),
)
_FIELD_SPEC_BY_KEY: Dict[str, RuntimeConfigFieldSpec] = {spec.key: spec for spec in _FIELD_SPECS}


def get_field_spec(key: str) -> RuntimeConfigFieldSpec:
    if key not in _FIELD_SPEC_BY_KEY:
        raise KeyError(f"未定义运行期配置字段：{key!r}")
    return _FIELD_SPEC_BY_KEY[key]


__all__ = [
    "RuntimeConfigFieldSpec",
    "get_field_spec",
]
