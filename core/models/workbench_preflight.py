"""One-run input and the remembered scheduling preferences. No ScheduleConfig mutation or business-code selection."""

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Dict, NoReturn, Optional, Sequence, Tuple

from core.models.schedule_config_runtime_fields import get_field_spec
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_load_limits import MAX_WINDOW_BATCHES, too_many_batches
from core.models.workbench_plan_scope import parse_local_time
from core.shared.key_sets import keys_conform
from core.shared.refs import is_ref

SCHEDULING_PREFERENCES_KEY = "workbench_scheduling_preferences"
SCHEDULING_PREFERENCES_ACTION = "scheduling.preferences.save"
SCHEDULING_PREFERENCES_SUBJECT = "scheduling-preferences"
DEFAULT_PREFLIGHT_WINDOW_DAYS = 7


def default_preflight_date_window(today_date: Optional[date] = None) -> Tuple[str, str]:
    """默认初始排产日期范围唯一工厂：起始日（默认今日）至其后 6 天（共 7 个自然日）。"""
    start = date.today() if today_date is None else today_date
    return start.isoformat(), (start + timedelta(days=DEFAULT_PREFLIGHT_WINDOW_DAYS - 1)).isoformat()


INPUT_FIELDS = ("batch_refs", "start_date", "end_date", "ready_check", "missing_resource_policy", "completed_policy")
# 提交时可省略的项：不带 material_strategy 按整批齐套（规范后的输入总带上它）；不带 hold_window 按交付设置推算不重排时段；
# 不带 search_depth_tier 按运行配置的搜索深度。
OPTIONAL_FIELDS = frozenset(("material_strategy", "hold_window", "search_depth_tier"))
# 排产记录存下的是规范后的输入：规范补上 material_strategy、排产检查补上 search_depth_tier，只有 hold_window 不设就不带。
STORED_OPTIONAL_FIELDS = frozenset(("hold_window",))
STORED_INPUT_FIELDS = frozenset(INPUT_FIELDS) | (OPTIONAL_FIELDS - STORED_OPTIONAL_FIELDS)
# 长期排产偏好只记排产范围与规则，不记当次搜索深度：保存时可省略 material_strategy（补整批齐套）与 hold_window；
# 存下的偏好总带 material_strategy，hold_window 照保存时的省略 / null / 区间原样保留。
PREFERENCE_OPTIONAL_FIELDS = frozenset(("material_strategy", "hold_window"))
STORED_PREFERENCE_FIELDS = frozenset(INPUT_FIELDS) | (PREFERENCE_OPTIONAL_FIELDS - STORED_OPTIONAL_FIELDS)
_HOLD_MESSAGE = "不重排时段要填完整的开始和结束时刻，开始要早于结束，并且在排产日期范围内。"
_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_SEARCH_DEPTH_TIERS = get_field_spec("search_depth_tier").choices


@dataclass(frozen=True)
class HoldWindowSpec:
    """本次不重排时段三态定型结构：default（按交付设置推算）/ disabled（显式 null）/ explicit（显式区间）。"""

    mode: str
    bounds: Optional[Tuple[datetime, datetime]]

    @classmethod
    def default(cls) -> "HoldWindowSpec":
        return cls("default", None)

    @classmethod
    def disabled(cls) -> "HoldWindowSpec":
        return cls("disabled", None)

    @classmethod
    def explicit(cls, start: datetime, end: datetime) -> "HoldWindowSpec":
        return cls("explicit", (start, end))


def default_hold_window(start: datetime, *, enabled: bool, days: int) -> Optional[Tuple[datetime, datetime]]:
    """交付设置推算的不重排时段：「锁定近期排程」开着且天数 N>0 时为 [排产起日 00:00, 起日后 N 天 00:00)，否则不设。

    排产受理（``hold_window``）与历史条件按当时保存的交付设置复原窗口都用这一条规则。"""
    if not enabled or days <= 0:
        return None
    return start, start + timedelta(days=days)


def hold_window(spec: HoldWindowSpec, *, start: datetime, snapshot) -> Tuple[Optional[Tuple[datetime, datetime]], str]:
    """本次不重排时段 ((开始, 结束) 或 None, 来源)。

    ``spec`` 是入口准入好的三态 ``HoldWindowSpec``：显式区间或显式 null 均取 ``explicit``；``default`` 按交付设置
    推算（``default_hold_window``），来源 ``default``。
    """
    if spec.mode != "default":
        return spec.bounds, "explicit"
    return default_hold_window(
        start, enabled=snapshot.freeze_window_enabled, days=snapshot.freeze_window_days
    ), "default"


def _point_label(value: datetime) -> str:
    if value.second == 0 and value.microsecond == 0:
        return f"{value:%Y-%m-%d %H:%M}"
    return value.isoformat(sep=" ")


def window_label(window: Tuple[datetime, datetime]) -> str:
    """不重排时段的提示写法：整分显示到分，含秒或微秒时完整显示。"""
    return f"{_point_label(window[0])} 至 {_point_label(window[1])}"


def window_text(window):
    """(开始, 结束) 的页面写法：完整本地 ISO 时间文本。"""
    return {"start": window[0].isoformat(), "end": window[1].isoformat()} if window else None


@dataclass(frozen=True)
class RunDates:
    """排产日期范围：start 是起日 00:00，end_date 是止日（含当天），end_exclusive 是止日次日 00:00。"""

    start: datetime
    end_date: date

    @property
    def end_exclusive(self) -> datetime:
        return datetime.combine(self.end_date + timedelta(days=1), datetime.min.time())


@dataclass(frozen=True)
class AdmittedRunInput:
    """准入后的排产输入。settings 是规范字典（落库、指纹、公开 DTO、按键读取都用它）；
    dates、hold_spec 是同一次准入交出的定型产物，下游不得再从 settings 解析一遍。"""

    settings: Dict[str, Any]
    dates: RunDates
    hold_spec: HoldWindowSpec


def reject(message, *, fields: Sequence[str] = ()) -> NoReturn:
    raise WorkbenchCommandRejected("invalid_input", message, 422, fields=fields)


def local_date(value, path):
    if not isinstance(value, str) or _DATE_RE.fullmatch(value) is None:
        reject("排产日期范围必须填完整日期。", fields=(path,))
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise WorkbenchCommandRejected("invalid_input", "排产日期范围里的日期不存在。", 422, fields=(path,)) from exc
    if parsed.year < 1900:
        reject("排产日期范围超出支持的年份。", fields=(path,))
    return parsed


def admit_preflight_input(value) -> AdmittedRunInput:
    """准入并规范化排产检查输入（提交侧），交出规范字典与同一次准入定型的 ``RunDates``、三态 ``HoldWindowSpec``。"""
    return AdmittedRunInput(*_admit(value, OPTIONAL_FIELDS, "排产检查的条件不完整或有多余项，请刷新页面后重新选择。"))


def admit_scheduling_preferences(value) -> Dict[str, Any]:
    """准入并规范化要记住的长期排产偏好（提交侧）：键集只认 ``INPUT_FIELDS`` 与可省略的 material_strategy、hold_window，
    带当次搜索深度等其他键按多余项拒绝；规范化与字段值、日期窗口的核对和排产检查同一套。"""
    return _admit(value, PREFERENCE_OPTIONAL_FIELDS, "要记住的排产范围与规则不完整或有多余项，请刷新页面后重新选择。")[
        0
    ]


def _admit(value, optional, message) -> Tuple[Dict[str, Any], RunDates, HoldWindowSpec]:
    if not keys_conform(value, INPUT_FIELDS, optional):
        reject(message)
    strategy = value.get("material_strategy", "strict")
    dates, hold_spec = _checked_values(value, strategy)
    return {**value, "material_strategy": strategy, "batch_refs": sorted(value["batch_refs"])}, dates, hold_spec


def check_stored_preferences(value) -> Dict[str, Any]:
    """已存的长期排产偏好（已解码的对象，存储侧）：键集与值域按保存时同一套规则核对，不剔除、不补任何项；
    不合格抛 WorkbenchCommandRejected。"""
    if not keys_conform(value, STORED_PREFERENCE_FIELDS, STORED_OPTIONAL_FIELDS):
        reject("记住的排产范围与规则不完整或有多余项。")
    _checked_values(value, value["material_strategy"])
    return value


def check_stored_input(value) -> AdmittedRunInput:
    """排产记录存下的规范输入（已解码的对象，存储侧）：键集与值域按受理时同一套规则核对，不补任何默认值；
    不合格抛 WorkbenchCommandRejected。"""
    if not keys_conform(value, STORED_INPUT_FIELDS, STORED_OPTIONAL_FIELDS):
        reject("排产记录存下的排产条件不完整或有多余项。")
    dates, hold_spec = _checked_values(value, value["material_strategy"])
    return AdmittedRunInput(value, dates, hold_spec)


def admit_run_window(value) -> Tuple[RunDates, HoldWindowSpec]:
    """起止日（``start_date``/``end_date``）与可选的不重排时段（``hold_window``）的唯一准入：运行输入的提交侧、
    存储侧与正式计划记下的物料策略（``material_policy``）都经这里，交出日期范围与三态不重排时段。"""
    dates = RunDates(
        datetime.combine(local_date(value["start_date"], "start_date"), datetime.min.time()),
        local_date(value["end_date"], "end_date"),
    )
    if dates.end_date < dates.start.date():
        reject("结束日期不能早于开始日期。", fields=("end_date",))
    hold_spec = _hold_window(value["hold_window"], dates) if "hold_window" in value else HoldWindowSpec.default()
    return dates, hold_spec


def _checked_values(value, strategy) -> Tuple[RunDates, HoldWindowSpec]:
    _batch_refs(value["batch_refs"])
    dates, hold_spec = admit_run_window(value)
    if type(value["ready_check"]) is not bool or value["missing_resource_policy"] not in ("auto_assign", "exclude"):
        reject("齐套检查或缺设备人员时的规则不正确，请重新选择。")
    if value["completed_policy"] != "preserve_actuals":
        reject("已开工和已完工的记录必须保留，不能取消保护。")
    if strategy not in ("strict", "stage"):
        reject("请选择整批齐套或按工序齐套。")
    if strategy == "stage" and not value["ready_check"]:
        reject("按工序齐套需要开启齐套检查。")
    if "search_depth_tier" in value and value["search_depth_tier"] not in _SEARCH_DEPTH_TIERS:
        reject("搜索深度请选择快速、常规或深入。")
    return dates, hold_spec


def _batch_refs(refs):
    if not isinstance(refs, list):
        reject("请从批次列表里勾选批次。", fields=("batch_refs",))
    if len(refs) > MAX_WINDOW_BATCHES:
        reject(too_many_batches(MAX_WINDOW_BATCHES), fields=("batch_refs",))
    if not all(is_ref(ref) for ref in refs):
        reject("请从批次列表里勾选批次。", fields=("batch_refs",))
    if len(set(refs)) != len(refs):
        reject("批次选择里有重复，请重新核对范围。")


def _hold_window(value, dates: RunDates) -> HoldWindowSpec:
    """本次不重排时段：null 表示不设；对象两端按本地时刻准入，落在排产日期范围 [起日 00:00, 止日次日 00:00] 内。"""
    if value is None:
        return HoldWindowSpec.disabled()
    if not keys_conform(value, ("start", "end")):
        reject(_HOLD_MESSAGE)
    start = parse_local_time(
        value["start"],
        status=422,
        format_message=_HOLD_MESSAGE,
        nonexistent_message=_HOLD_MESSAGE,
    )
    end = parse_local_time(
        value["end"],
        status=422,
        format_message=_HOLD_MESSAGE,
        nonexistent_message=_HOLD_MESSAGE,
    )
    if not dates.start <= start < end or end > dates.end_exclusive:
        reject(_HOLD_MESSAGE)
    return HoldWindowSpec.explicit(start, end)


def preflight_window(dates: RunDates):
    """排产日期范围两端 [起日 00:00, 止日次日 00:00) 的本地时刻文本。"""
    return dates.start.isoformat(), dates.end_exclusive.isoformat()


def issue(code, message, **context):
    return {"code": code, "message": message, **context}
