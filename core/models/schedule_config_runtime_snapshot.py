"""Runtime scheduling configuration: the 14 static delivery keys, strict coercion, and the 12-field run snapshot."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Literal, Mapping, Optional, Tuple

from core.errors import ValidationError
from core.models.enums import EFFICIENCY_BP_MAX, EFFICIENCY_BP_MIN, SortStrategy, YesNo
from core.models.objective import OBJECTIVE_SPECS
from core.shared.strict_parse import parse_required_float, parse_required_int

DispatchModeName = Literal["batch_order", "sgs"]
AlgoModeName = Literal["greedy", "improve"]
ObjectiveName = Literal["min_overdue", "min_tardiness", "min_weighted_tardiness", "min_changeover"]
GraphAnalysisModeName = Literal["off", "report", "on"]
SearchDepthTierName = Literal["fast", "standard", "deep"]

HOLIDAY_EFFICIENCY_KEY = "holiday_default_efficiency_bp"
HOLIDAY_DEFAULT_EFFICIENCY_BP = 8000
_YES_NO_CHOICES = (YesNo.YES.value, YesNo.NO.value)
_OBJECTIVE_CHOICES = tuple(OBJECTIVE_SPECS)
_WEIGHT_KEYS = ("priority_weight", "due_weight", "ready_weight")


@dataclass(frozen=True)
class ConfigFieldSpec:
    """One delivery configuration key's admitted value domain, default, and display metadata."""

    key: str
    field_type: str
    default: Any
    label: str
    min_value: Optional[float] = None
    max_value: Optional[int] = None
    choices: Tuple[str, ...] = field(default_factory=tuple)


_FIELD_SPECS: Tuple[ConfigFieldSpec, ...] = (
    ConfigFieldSpec(
        key="sort_strategy",
        field_type="enum",
        default=SortStrategy.PRIORITY_FIRST.value,
        label="排产排序规则",
        choices=tuple(item.value for item in SortStrategy),
    ),
    ConfigFieldSpec(
        key="priority_weight",
        field_type="float",
        default=0.4,
        label="优先级权重",
        min_value=0.0,
    ),
    ConfigFieldSpec(
        key="due_weight",
        field_type="float",
        default=0.5,
        label="交期权重",
        min_value=0.0,
    ),
    ConfigFieldSpec(
        key="ready_weight",
        field_type="float",
        default=0.1,
        label="齐套权重",
        min_value=0.0,
    ),
    ConfigFieldSpec(
        key=HOLIDAY_EFFICIENCY_KEY,
        field_type="int",
        default=HOLIDAY_DEFAULT_EFFICIENCY_BP,
        label="假期工作效率",
        min_value=EFFICIENCY_BP_MIN,
        max_value=EFFICIENCY_BP_MAX,
    ),
    ConfigFieldSpec(
        key="dispatch_mode",
        field_type="enum",
        default="batch_order",
        label="派工方式",
        choices=("batch_order", "sgs"),
    ),
    ConfigFieldSpec(
        key="dispatch_rule",
        field_type="enum",
        default="slack",
        label="智能派工规则",
        choices=("slack", "cr", "atc"),
    ),
    ConfigFieldSpec(
        key="auto_assign_enabled",
        field_type="yes_no",
        default=YesNo.NO.value,
        label="未指定设备或人员时，系统自动分配",
        choices=_YES_NO_CHOICES,
    ),
    ConfigFieldSpec(
        key="algo_mode",
        field_type="enum",
        default="improve",
        label="计算模式",
        choices=("greedy", "improve"),
    ),
    ConfigFieldSpec(
        key="search_depth_tier",
        field_type="enum",
        default="standard",
        label="搜索深度",
        choices=("fast", "standard", "deep"),
    ),
    ConfigFieldSpec(
        key="objective",
        field_type="enum",
        default="min_overdue",
        label="优化目标",
        choices=_OBJECTIVE_CHOICES,
    ),
    ConfigFieldSpec(
        key="freeze_window_enabled",
        field_type="yes_no",
        default=YesNo.NO.value,
        label="锁定近期排程",
        choices=_YES_NO_CHOICES,
    ),
    ConfigFieldSpec(
        key="freeze_window_days",
        field_type="int",
        default=0,
        label="锁定天数",
        min_value=0,
    ),
    ConfigFieldSpec(
        key="graph_analysis_mode",
        field_type="enum",
        default="on",
        label="工序关联优化",
        choices=("off", "report", "on"),
    ),
)
_FIELD_SPEC_BY_KEY: Dict[str, ConfigFieldSpec] = {spec.key: spec for spec in _FIELD_SPECS}


# 页面服务与算法共同使用的配置值对象：只放排产真用的 12 个字段，开关已是 bool。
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


def get_field_spec(key: str) -> ConfigFieldSpec:
    if key not in _FIELD_SPEC_BY_KEY:
        raise KeyError(f"Unknown schedule config key: {key!r}")
    return _FIELD_SPEC_BY_KEY[key]


def _required_text(spec: ConfigFieldSpec, raw_value: Any) -> str:
    text = "" if raw_value is None else str(raw_value).strip().lower()
    if text == "":
        raise ValidationError(f"“{spec.label}”不能为空", field=spec.key)
    return text


def _coerce_number(spec: ConfigFieldSpec, value: Any) -> Any:
    try:
        if spec.field_type == "float":
            return parse_required_float(value, field=spec.label, min_value=spec.min_value)
        return parse_required_int(
            value,
            field=spec.label,
            min_value=(None if spec.min_value is None else int(spec.min_value)),
            max_value=spec.max_value,
        )
    except ValidationError as exc:
        raise ValidationError(exc.message, field=spec.key) from exc


def coerce_config_field(key: str, value: Any, *, missing: bool = False) -> Any:
    """Strictly admit one stored configuration value; missing, blank, or invalid values raise ValidationError."""
    spec = get_field_spec(key)
    if missing:
        raise ValidationError(f"缺少“{spec.label}”配置", field=spec.key)
    if spec.field_type == "enum":
        text = _required_text(spec, value)
        if text not in spec.choices:
            raise ValidationError(
                f"“{spec.label}”填写不正确：{value}（可填写：{' / '.join(spec.choices)}）",
                field=spec.key,
            )
        return text
    if spec.field_type == "yes_no":
        text = _required_text(spec, value)
        if text not in _YES_NO_CHOICES:
            raise ValidationError(f"“{spec.label}”填写不正确：{value}（请填写：是 / 否）", field=spec.key)
        return text
    if spec.field_type in ("float", "int"):
        return _coerce_number(spec, value)
    raise TypeError(f"Unsupported schedule config field type: {spec.field_type!r}")


def _validate_weights(values: Mapping[str, Any]) -> None:
    for key in _WEIGHT_KEYS:
        if values[key] > 1.0:
            raise ValidationError(f"“{_FIELD_SPEC_BY_KEY[key].label}”范围不合理（期望 0~1）", field=key)
    if abs(values["priority_weight"] + values["due_weight"] + values["ready_weight"] - 1.0) > 1e-6:
        raise ValidationError("权重总和应为 1", field="权重")


def build_schedule_config_snapshot(values: Mapping[str, Any]) -> ScheduleConfigSnapshot:
    """Admit a flat scheduling-config mapping (all 14 delivery keys) into an immutable ``ScheduleConfigSnapshot``."""
    coerced: Dict[str, Any] = {
        spec.key: coerce_config_field(spec.key, values.get(spec.key), missing=(spec.key not in values))
        for spec in _FIELD_SPECS
    }
    _validate_weights(coerced)
    return ScheduleConfigSnapshot(
        sort_strategy=SortStrategy(coerced["sort_strategy"]),
        priority_weight=coerced["priority_weight"],
        due_weight=coerced["due_weight"],
        dispatch_mode=coerced["dispatch_mode"],
        dispatch_rule=coerced["dispatch_rule"],
        auto_assign_enabled=(coerced["auto_assign_enabled"] == YesNo.YES.value),
        algo_mode=coerced["algo_mode"],
        search_depth_tier=coerced["search_depth_tier"],
        objective=coerced["objective"],
        freeze_window_enabled=(coerced["freeze_window_enabled"] == YesNo.YES.value),
        freeze_window_days=coerced["freeze_window_days"],
        graph_analysis_mode=coerced["graph_analysis_mode"],
    )


_DEFAULT_ARCHIVE_VALUES: Mapping[str, str] = {spec.key: str(spec.default) for spec in _FIELD_SPECS}
_DEFAULT_SNAPSHOT: ScheduleConfigSnapshot = build_schedule_config_snapshot(_DEFAULT_ARCHIVE_VALUES)


def default_schedule_config_snapshot() -> ScheduleConfigSnapshot:
    """Return the immutable static default ``ScheduleConfigSnapshot`` (no database read)."""
    return _DEFAULT_SNAPSHOT


def default_schedule_config_archive() -> Dict[str, str]:
    """Return a fresh copy of the 14 static default key-value strings (including ``ready_weight``) for archive freeze."""
    return dict(_DEFAULT_ARCHIVE_VALUES)


def is_valid_archived_schedule_config(value: Any) -> bool:
    """Storage boundary admission for an archive's frozen ``schedule_config`` mapping (exact 14 string keys)."""
    if type(value) is not dict or value.keys() != _FIELD_SPEC_BY_KEY.keys():
        return False
    if not all(type(item) is str for item in value.values()):
        return False
    try:
        build_schedule_config_snapshot(value)
    except ValidationError:
        return False
    return True


__all__ = [
    "AlgoModeName",
    "ConfigFieldSpec",
    "DispatchModeName",
    "GraphAnalysisModeName",
    "HOLIDAY_DEFAULT_EFFICIENCY_BP",
    "HOLIDAY_EFFICIENCY_KEY",
    "ObjectiveName",
    "ScheduleConfigSnapshot",
    "SearchDepthTierName",
    "build_schedule_config_snapshot",
    "coerce_config_field",
    "default_schedule_config_archive",
    "default_schedule_config_snapshot",
    "get_field_spec",
    "is_valid_archived_schedule_config",
]
