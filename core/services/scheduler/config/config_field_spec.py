from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Tuple

from core.models.schedule_config_runtime_coercion import (
    coerce_config_field as coerce_runtime_value,
)
from core.models.schedule_config_runtime_fields import (
    RuntimeConfigFieldSpec,
)
from core.models.schedule_config_runtime_fields import (
    get_field_spec as runtime_field_spec,
)


@dataclass(frozen=True)
class ConfigFieldSpec:
    """Service labels decorate the common runtime field semantics."""

    key: str
    label: str
    description: str
    runtime: RuntimeConfigFieldSpec = field(init=False, repr=False)

    def __post_init__(self):
        object.__setattr__(self, "runtime", runtime_field_spec(self.key))

    @property
    def default(self):
        return self.runtime.default


_FIELD_SPECS: Tuple[ConfigFieldSpec, ...] = (
    ConfigFieldSpec(
        key="sort_strategy",
        label="排产策略",
        description="当前排序策略",
    ),
    ConfigFieldSpec(
        key="priority_weight",
        label="优先级权重",
        description="权重模式-优先级权重",
    ),
    ConfigFieldSpec(
        key="due_weight",
        label="交期权重",
        description="权重模式-交期权重",
    ),
    ConfigFieldSpec(
        key="ready_weight",
        label="齐套权重",
        description="权重模式-齐套权重",
    ),
    ConfigFieldSpec(
        key="holiday_default_efficiency_bp",
        label="假期工作效率",
        description="工作日历：假期工作效率，万分比 1..20000（8000 即 80%；假期安排工作且效率未填时使用）",
    ),
    ConfigFieldSpec(
        key="dispatch_mode",
        label="派工方式",
        description="派工方式：按批次顺序排 / 智能派工",
    ),
    ConfigFieldSpec(
        key="dispatch_rule",
        label="智能派工策略",
        description="智能派工策略：时间余量少的先做 / 交期更紧的先做 / 综合判断更紧急的先做",
    ),
    ConfigFieldSpec(
        key="auto_assign_enabled",
        label="未指定设备或人员时，系统自动分配",
        description="自制工序没有填写设备或人员时，是否由系统自动补上",
    ),
    ConfigFieldSpec(
        key="algo_mode",
        label="计算模式",
        description="计算模式：快速计算 / 精细计算",
    ),
    ConfigFieldSpec(
        key="search_depth_tier",
        label="搜索深度",
        description="一次共同优化找更好排法的深入程度：快速 / 常规 / 深入，默认常规",
    ),
    ConfigFieldSpec(
        key="objective",
        label="优化目标",
        description="优化目标：最少超期批次数 / 最少拖期小时 / 最少加权拖期小时 / 最少换型次数",
    ),
    ConfigFieldSpec(
        key="freeze_window_enabled",
        label="锁定近期排程",
        description="锁定近期排程：复用上一版本近期排程，减少波动",
    ),
    ConfigFieldSpec(
        key="freeze_window_days",
        label="锁定天数",
        description="锁定近期排程的天数；未开启锁定时不生效",
    ),
    ConfigFieldSpec(
        key="graph_analysis_mode",
        label="工序图分析",
        description="工序先后关系分析：关闭 / 关闭图搜索（不生成报告，与关闭等效） / 检查通过后参与排产",
    ),
)

_FIELD_SPEC_BY_KEY: Dict[str, ConfigFieldSpec] = {spec.key: spec for spec in _FIELD_SPECS}


def list_config_fields() -> Tuple[ConfigFieldSpec, ...]:
    return tuple(_FIELD_SPECS)


def get_field_spec(key: str) -> ConfigFieldSpec:
    if key not in _FIELD_SPEC_BY_KEY:
        raise KeyError(f"未定义调度配置字段：{key!r}")
    return _FIELD_SPEC_BY_KEY[key]


def coerce_config_field(key: str, value: Any, *, missing: bool = False) -> Any:
    """Strictly coerce a stored value; number errors use this page's field label."""
    return coerce_runtime_value(key, value, missing=missing, field_label=get_field_spec(key).label)
