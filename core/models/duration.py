"""工时、外协周期与日历效率的唯一准入与公开换算。

存储、模型、持久归档与排产计算一律用整数：工时与周期是微秒（``*_us``），日历效率是万分比（``efficiency_bp``，
``10000`` 即 100%）。外部输入（表单、导入文件、配置文本）只在这里准入一次：按十进制字面值精确换成有理数，乘单位
微秒后四舍六入五成双取整；负数、正数被舍成 0、超出值域都按字段拒收。公开 HTTP DTO 与导出文件仍用小时、天、百分数
或比值，只在出口经这里换算一次：小时出口在全部合法值上、天数出口对十进制录入的周期，再准入都回到同一个微秒数。
限定小数位的展示出口用 ``rounded_hours`` / ``rounded_days`` 从精确有理数舍入一次，不对已换成 ``float`` 的值再舍入。
"""

import math
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Any, Mapping, Optional, Union

from core.errors import ValidationError
from core.models.enums import DEMAND_US_MAX, EFFICIENCY_BP_MAX, EXTERNAL_CYCLE_US_MAX, MergeMode

SECOND_US = 1_000_000
MINUTE_US = 60 * SECOND_US
HOUR_US = 60 * MINUTE_US
DAY_US = 24 * HOUR_US
EFFICIENCY_BP_SCALE = 10000

_UNIT_NAMES = {HOUR_US: "小时", DAY_US: "天"}
_YEAR_DAYS = 365
# 一个百分点、一个比值单位各是多少万分比。
_BP_PER_UNIT = {"percent": 100, "ratio": EFFICIENCY_BP_SCALE}


def _exact_number(raw: Any, *, field: str, label: str) -> Fraction:
    """外部数值的精确有理数：``float`` 取其十进制字面值（``repr``），文本与 ``Decimal`` 按十进制原值。"""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        raise ValidationError(label + "不能留空。", field=field)
    if isinstance(raw, bool):
        raise ValidationError(label + "必须填数字。", field=field)
    if isinstance(raw, (int, Fraction)):
        return Fraction(raw)
    if isinstance(raw, float):
        if not math.isfinite(raw):
            raise ValidationError(label + "必须是有限数字。", field=field)
        return Fraction(Decimal(repr(raw)))
    if isinstance(raw, str):
        try:
            raw = Decimal(raw.strip())
        except InvalidOperation:
            raise ValidationError(label + "必须填数字。", field=field) from None
    if isinstance(raw, Decimal):
        if not raw.is_finite():
            raise ValidationError(label + "必须是有限数字。", field=field)
        return Fraction(raw)
    raise ValidationError(label + "必须填数字。", field=field)


def _range_text(unit_us: int, positive: bool, maximum: int) -> str:
    """值域文案：两档上限 ``DEMAND_US_MAX``（250000 小时）与 ``EXTERNAL_CYCLE_US_MAX``（36500 天，100 年）都是单位的整数倍。"""
    unit = _UNIT_NAMES[unit_us]
    top = maximum // unit_us
    years = "（" + str(top // _YEAR_DAYS) + " 年）" if unit_us == DAY_US else ""
    if positive:
        return "必须大于 0 " + unit + "且不超过 " + str(top) + " " + unit + years
    return "必须在 0 到 " + str(top) + " " + unit + "之间" + years


def admit_duration_us(
    raw: Any,
    *,
    unit_us: int,
    field: str,
    label: str,
    positive: bool = False,
    maximum: int = DEMAND_US_MAX,
) -> int:
    """外部录入的一个时长（``unit_us`` 为 ``HOUR_US`` 或 ``DAY_US``）准入成整数微秒。

    拒收空值、布尔、非数字与非有限数；负数、超过 ``maximum``、``positive`` 时取整后不大于 0 都按值域拒收；
    非 ``positive`` 时正数取整成 0（不足半微秒）单独拒收，不把录入的正工时静默存成点事件。
    """
    exact = _exact_number(raw, field=field, label=label)
    us = round(exact * unit_us)
    if exact < 0 or us > maximum or (positive and us <= 0):
        raise ValidationError(label + _range_text(unit_us, positive, maximum) + "。", field=field)
    if exact > 0 and us == 0:
        raise ValidationError(label + "不足 1 微秒，请填 0 或更大的数值。", field=field)
    return us


def admit_work_us(raw: Any, *, field: str, label: str) -> int:
    """换型工时、单件工时这类标准工时（小时）准入成 ``0..DEMAND_US_MAX`` 微秒。"""
    return admit_duration_us(raw, unit_us=HOUR_US, field=field, label=label)


def admit_external_cycle_us(raw: Any, *, field: str, label: str = "外协周期") -> int:
    """外协周期、合并周期与供应商默认周期（天）准入成 ``1..EXTERNAL_CYCLE_US_MAX`` 微秒。"""
    return admit_duration_us(
        raw, unit_us=DAY_US, field=field, label=label, positive=True, maximum=EXTERNAL_CYCLE_US_MAX
    )


def standard_demand_us(setup_us: int, unit_us: int, quantity: int) -> int:
    """一道自制工序做 ``quantity`` 件的总标准工时 ``setup_us + unit_us × quantity``（整数微秒）。"""
    return setup_us + unit_us * quantity


def external_cycle_us(ext_us: Optional[int], context: Optional[Mapping[str, Any]]) -> Optional[int]:
    """外协工序的有效自然周期（微秒）：合并外协组取冻结组周期 ``total_us``，其余取本序 ``ext_us``；未填为 None。"""
    return context["total_us"] if context is not None and context["merge_mode"] == MergeMode.MERGED.value else ext_us


def total_internal_demand_us(setup_us: int, unit_us: int, quantity: int, *, field: str, subject: str) -> int:
    """``standard_demand_us`` 的上限准入：超过 ``DEMAND_US_MAX`` 按 ``field`` 拒收，文案点名 ``subject``（哪一道工序）。
    批次各写入口在落库前过这一道，进入日历推进的 ``W_us × 10000`` 因此恒在 int64 内。"""
    total = standard_demand_us(setup_us, unit_us, quantity)
    if total > DEMAND_US_MAX:
        raise ValidationError(
            subject
            + "的总工时（换型工时 + 单件工时 × 数量）超过 "
            + str(DEMAND_US_MAX // HOUR_US)
            + " 小时，请核对工时或数量。",
            field=field,
        )
    return total


def admit_efficiency_bp(raw: Any, *, field: str, scale: str = "percent", label: str = "效率") -> int:
    """日历效率准入成万分比整数 ``1..20000``。

    ``scale="percent"`` 收百分数（``80``、``80.25``、``0.01``，最多两位小数）；``scale="ratio"`` 收比值
    （``0.8``，最多四位小数）。多出的小数位按字段拒收，不截断。
    """
    exact = _exact_number(raw, field=field, label=label)
    bp = exact * _BP_PER_UNIT[scale]
    if exact <= 0 or bp > EFFICIENCY_BP_MAX:
        raise ValidationError(
            label + "须大于 0 且不超过 " + ("200%" if scale == "percent" else "2") + "。", field=field
        )
    if bp.denominator != 1:
        raise ValidationError(label + "最多填到" + ("两" if scale == "percent" else "四") + "位小数。", field=field)
    return int(bp)


def us_to_hours(us: int) -> float:
    """整数微秒的公开小时数：最接近精确值的 ``float``。"""
    return float(Fraction(us, HOUR_US))


def us_to_days(us: int) -> float:
    """整数微秒的公开天数：最接近精确值的 ``float``。"""
    return float(Fraction(us, DAY_US))


def rounded_hours(us: int, *, ndigits: int) -> float:
    """整数微秒按精确有理数四舍六入五成双到 ``ndigits`` 位小数的公开小时数。"""
    return float(round(Fraction(us, HOUR_US), ndigits))


def rounded_scaled_hours(scaled: int, *, ndigits: int) -> float:
    """标准工时微秒 × 效率万分比（名义产能口径）按精确有理数四舍六入五成双到 ``ndigits`` 位小数的公开小时数。"""
    return float(round(Fraction(scaled, HOUR_US * EFFICIENCY_BP_SCALE), ndigits))


def rounded_days(us: int, *, ndigits: int) -> float:
    """整数微秒按精确有理数四舍六入五成双到 ``ndigits`` 位小数的公开天数。"""
    return float(round(Fraction(us, DAY_US), ndigits))


def bp_to_percent(bp: int) -> Union[int, float]:
    """万分比的公开百分数：整百分时是 ``int``（``8000 -> 80``），否则是两位小数的精确十进制 ``float``
    （``8025 -> 80.25``、``1 -> 0.01``）。"""
    whole, rest = divmod(bp, 100)
    return whole if rest == 0 else float(Decimal(bp) / 100)


def bp_to_ratio(bp: int) -> float:
    """万分比的公开比值：精确十进制换成 ``float``（``8000 -> 0.8``）。"""
    return float(Decimal(bp) / EFFICIENCY_BP_SCALE)
