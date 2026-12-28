"""时长、外协周期与日历效率的唯一准入与公开换算（``core.models.duration``）。

准入按十进制字面值精确换成有理数，乘单位微秒后四舍六入五成双；公开出口换回小时、天、百分数后再准入，
必须回到同一个整数。属性测试用真实录入形态（十进制小数）与整数微秒两种来源，各自先证命中非空。限定小数位的展示
出口从精确有理数舍入一次；产品代码里 ``round(us_to_*(...))`` 的二次舍入由 AST 守护拦截。
"""

import ast
import json
import random
from decimal import Decimal
from fractions import Fraction

import pytest

from core.errors import ValidationError
from core.models.duration import (
    DAY_US,
    DECIMAL_TEXT_RE,
    HOUR_US,
    admit_duration_us,
    admit_efficiency_bp,
    admit_external_cycle_us,
    admit_work_us,
    bp_to_percent,
    bp_to_ratio,
    rounded_days,
    rounded_hours,
    rounded_scaled_hours,
    total_internal_demand_us,
    us_to_days,
    us_to_hours,
)
from core.models.enums import DEMAND_US_MAX, EFFICIENCY_BP_MAX, EXTERNAL_CYCLE_US_MAX
from tests._support.paths import REPO_ROOT

_CYCLE_MESSAGE = "外协周期必须大于 0 天且不超过 36500 天（100 年）。"


def _work(raw):
    return admit_work_us(raw, field="fields.unit_hours", label="单件工时")


@pytest.mark.parametrize("raw", [Fraction(1, 3), 1 / 3, "0.3333333333333333"])
def test_one_third_hour_is_exactly_twenty_minutes(raw):
    assert _work(raw) == 1_200_000_000 == 20 * 60 * 1_000_000


def test_decimal_literal_of_a_float_is_admitted_not_its_binary_tail():
    # 1.25e-09 小时的十进制字面值恰是 4.5µs，五成双得 4；它的 float 二进制尾数略大于字面值，按尾数准入会得 5。
    assert _work(1.25e-09) == _work("0.00000000125") == 4
    assert _work(Decimal("2.5")) == _work("2.5") == _work(2.5) == 9_000_000_000


@pytest.mark.parametrize(
    "half_us, expected",
    [(3, 2), (5, 2), (7, 4), (9, 4), (2 * DEMAND_US_MAX - 1, DEMAND_US_MAX)],
)
def test_half_microsecond_rounds_half_to_even(half_us, expected):
    # half_us / 2 微秒恰在两个整数中间：1.5→2、2.5→2、3.5→4、4.5→4。
    assert _work(Fraction(half_us, 2 * HOUR_US)) == expected


@pytest.mark.parametrize("raw", [Fraction(1, 2 * HOUR_US), Fraction(1, 3 * HOUR_US), 1e-10, "0.0000000001"])
def test_positive_work_below_half_microsecond_is_refused_not_stored_as_point_event(raw):
    with pytest.raises(ValidationError) as caught:
        _work(raw)
    assert caught.value.field == "fields.unit_hours"
    assert caught.value.message == "单件工时不足 1 微秒，请填 0 或更大的数值。"


def test_zero_work_stays_a_legal_point_event():
    assert _work(0) == _work(0.0) == _work("0") == 0


@pytest.mark.parametrize(
    "raw, message",
    [
        (None, "单件工时不能留空。"),
        ("  ", "单件工时不能留空。"),
        (True, "单件工时必须填数字。"),
        ("1小时", "单件工时必须填数字。"),
        ([1], "单件工时必须填数字。"),
        (float("nan"), "单件工时必须是有限数字。"),
        (float("inf"), "单件工时必须是有限数字。"),
        (Decimal("NaN"), "单件工时必须是有限数字。"),
        (Decimal("-inf"), "单件工时必须是有限数字。"),
        ("-inf", "单件工时必须填数字。"),
        (-1, "单件工时必须在 0 到 250000 小时之间。"),
        (Fraction(-1, 2 * HOUR_US), "单件工时必须在 0 到 250000 小时之间。"),
        (Fraction(DEMAND_US_MAX + 1, HOUR_US), "单件工时必须在 0 到 250000 小时之间。"),
    ],
)
def test_work_refusals_name_the_field(raw, message):
    with pytest.raises(ValidationError) as caught:
        _work(raw)
    assert (caught.value.field, caught.value.message) == ("fields.unit_hours", message)


def test_work_upper_bound_is_inclusive():
    assert _work(250000) == DEMAND_US_MAX
    # 上限 + 半微秒按五成双舍回上限本身（偶数），不是越界。
    assert _work(Fraction(2 * DEMAND_US_MAX + 1, 2 * HOUR_US)) == DEMAND_US_MAX


@pytest.mark.parametrize("raw", [0, -1, Fraction(1, 2 * DAY_US), 36500.0000001, "36501"])
def test_external_cycle_refusals_keep_the_century_message(raw):
    with pytest.raises(ValidationError) as caught:
        admit_external_cycle_us(raw, field="fields.external_days")
    assert (caught.value.field, caught.value.message) == ("fields.external_days", _CYCLE_MESSAGE)


def test_external_cycle_bounds_and_supplier_label():
    assert admit_external_cycle_us(Fraction(1, DAY_US), field="f") == 1
    assert admit_external_cycle_us(36500, field="f") == EXTERNAL_CYCLE_US_MAX
    assert admit_external_cycle_us(0.5, field="f") == DAY_US // 2
    with pytest.raises(ValidationError) as caught:
        admit_external_cycle_us(0, field="fields.default_days", label="默认周期")
    assert caught.value.message == "默认周期必须大于 0 天且不超过 36500 天（100 年）。"


def _decimal_inputs(rng, *, top, digits, count):
    scale = 10**digits
    return [Decimal(rng.randint(0, top * scale)) / scale for _ in range(count)]


def test_hours_round_trip_has_zero_drift_for_typed_decimals_and_every_integer_microsecond():
    rng = random.Random(20261213)
    typed = _decimal_inputs(rng, top=250000, digits=6, count=20000)
    integers = [rng.randint(0, DEMAND_US_MAX) for _ in range(20000)]
    checked = 0
    for value in typed:
        us = _work(value)
        assert _work(us_to_hours(us)) == us
        # 公开值经 JSON 文本往返（浏览器、导出读回）仍是同一个微秒数。
        assert _work(json.loads(json.dumps(us_to_hours(us)))) == us
        checked += 1
    for us in integers:
        assert _work(us_to_hours(us)) == us
        checked += 1
    assert checked == 40000


def test_days_round_trip_has_zero_drift_for_typed_decimals():
    rng = random.Random(54)
    typed = [value for value in _decimal_inputs(rng, top=36500, digits=6, count=20000) if value > 0]
    # 32768 天以内 double 的一个最小刻度小于 0.5 微秒，任意整数微秒都能往返。
    integers = [rng.randint(1, 32768 * DAY_US - 1) for _ in range(20000)]
    assert len(typed) > 19000
    for value in typed:
        us = admit_external_cycle_us(value, field="f")
        assert admit_external_cycle_us(us_to_days(us), field="f") == us
    for us in integers:
        assert admit_external_cycle_us(us_to_days(us), field="f") == us


@pytest.mark.parametrize(
    "rounded, us, ndigits, expected",
    [
        # 精确值恰在两档中间：0.475 天、0.025 / 1.015 / 1.00005 / 1.0000005 小时按五成双落到偶数档。它们的 float 分别略小
        # 或略大于精确值，先换 float 再 round 会得 0.47、0.03、1.01、1.0001、1.000001。
        (rounded_days, 41_040_000_000, 2, 0.48),
        (rounded_hours, 90_000_000, 2, 0.02),
        (rounded_hours, 3_654_000_000, 2, 1.02),
        (rounded_hours, 3_600_180_000, 4, 1.0),
        (rounded_hours, 3_600_001_800, 6, 1.0),
        # 名义产能口径（标准工时微秒 × 效率万分比）：0.025 小时满效率、2.14 小时按 125% 效率合 2.675 名义小时，同样五成双。
        (rounded_scaled_hours, 90_000_000 * 10_000, 2, 0.02),
        (rounded_scaled_hours, 7_704_000_000 * 12_500, 2, 2.68),
    ],
)
def test_rounded_exits_round_the_exact_rational_once_at_half_values(rounded, us, ndigits, expected):
    assert rounded(us, ndigits=ndigits) == expected


def _called_name(node):
    """``f(...)`` / ``mod.f(...)`` 调用的函数名，不是这两种调用时为 None。"""
    if not isinstance(node, ast.Call):
        return None
    func = node.func
    return func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None


def _double_rounded_lines(tree):
    """``round(us_to_hours(...), ...)`` / ``round(us_to_days(...), ...)`` 直接嵌套调用所在的行号。"""
    return sorted(
        node.lineno
        for node in ast.walk(tree)
        if _called_name(node) == "round" and node.args and _called_name(node.args[0]) in ("us_to_hours", "us_to_days")
    )


def test_product_code_never_rounds_an_already_float_hours_or_days():
    assert _double_rounded_lines(
        ast.parse("round(us_to_hours(us), 2)\nround(duration.us_to_days(us), 2)\nround(Fraction(us, 3), 2)\n")
    ) == [1, 2]
    hits, scanned = [], 0
    for root in ("core", "web", "data"):
        for path in sorted((REPO_ROOT / root).rglob("*.py")):
            rel = path.relative_to(REPO_ROOT).as_posix()
            scanned += 1
            hits += [f"{rel}:{line}" for line in _double_rounded_lines(ast.parse(path.read_text(encoding="utf-8")))]
    assert scanned > 100
    assert not hits, (
        "这些位置先把整数微秒换成 float 再 round，半值会二次舍入（0.475 天得 0.47）："
        + "、".join(hits)
        + "。改用 core.models.duration.rounded_hours / rounded_days 一次精确舍入，禁止 round(us_to_*(...))。"
    )


def test_total_internal_demand_bound_is_inclusive():
    assert total_internal_demand_us(0, DEMAND_US_MAX // 4, 4, field="q", subject="第 10 道（车削）") == DEMAND_US_MAX
    with pytest.raises(ValidationError) as caught:
        total_internal_demand_us(1, DEMAND_US_MAX // 4, 4, field="q", subject="第 10 道（车削）")
    assert (caught.value.field, caught.value.message) == (
        "q",
        "第 10 道（车削）的总工时（换型工时 + 单件工时 × 数量）超过 250000 小时，请核对工时或数量。",
    )


def test_efficiency_every_basis_point_round_trips_through_percent():
    for bp in range(1, EFFICIENCY_BP_MAX + 1):
        percent = bp_to_percent(bp)
        assert admit_efficiency_bp(percent, field="eff") == bp
        assert admit_efficiency_bp(json.loads(json.dumps(percent)), field="eff") == bp
    assert bp == EFFICIENCY_BP_MAX


def test_efficiency_public_shapes():
    assert (bp_to_percent(8000), type(bp_to_percent(8000))) == (80, int)
    assert bp_to_percent(8025) == 80.25 and bp_to_percent(1) == 0.01 and bp_to_percent(20000) == 200
    # 十进制换算不留 0.805 × 100 = 80.50000000000001 一类二进制尾渣。
    assert bp_to_ratio(8050) == 0.805 and bp_to_ratio(8000) == 0.8 and bp_to_ratio(1) == 0.0001


@pytest.mark.parametrize(
    "raw, message",
    [
        (0.001, "效率最多填到两位小数。"),
        (80.125, "效率最多填到两位小数。"),
        (0, "效率须大于 0 且不超过 200%。"),
        (-5, "效率须大于 0 且不超过 200%。"),
        (200.01, "效率须大于 0 且不超过 200%。"),
        (True, "效率必须填数字。"),
    ],
)
def test_efficiency_refusals_are_precise_not_truncated(raw, message):
    with pytest.raises(ValidationError) as caught:
        admit_efficiency_bp(raw, field="fields.eff")
    assert (caught.value.field, caught.value.message) == ("fields.eff", message)


@pytest.mark.parametrize(
    "raw",
    ["8__0.2_5", "1_000", "1_0", "1e2", "1E2", "1.25e-09", "1e-10", "NaN", "Infinity", "１００"],
)
def test_string_admission_rejects_underscores_scientific_notation_and_non_ascii_digits(raw):
    assert DECIMAL_TEXT_RE.fullmatch(raw) is None
    with pytest.raises(ValidationError) as eff_err:
        admit_efficiency_bp(raw, field="eff")
    assert (eff_err.value.field, eff_err.value.message) == ("eff", "效率必须填数字。")
    with pytest.raises(ValidationError) as dur_err:
        admit_duration_us(raw, unit_us=HOUR_US, field="fields.unit_hours", label="单件工时")
    assert (dur_err.value.field, dur_err.value.message) == ("fields.unit_hours", "单件工时必须填数字。")


def test_string_admission_accepts_plain_decimal_literals_and_keeps_float_branch():
    for text in ("80.25", ".5", "0.5", "+0.5", "5.", "5", "-1"):
        assert DECIMAL_TEXT_RE.fullmatch(text) is not None
    assert admit_efficiency_bp("80.25", field="eff") == admit_efficiency_bp(80.25, field="eff") == 8025
    assert _work(".5") == _work("0.5") == _work("+0.5") == HOUR_US // 2
    assert _work("5.") == _work("5") == 5 * HOUR_US
    assert _work(1e2) == 100 * HOUR_US
    assert _work(1.25e-09) == 4
    with pytest.raises(ValidationError) as neg_err:
        _work("-1")
    assert (neg_err.value.field, neg_err.value.message) == (
        "fields.unit_hours",
        "单件工时必须在 0 到 250000 小时之间。",
    )


def _calibration_suggestion(old_unit_us, sample_unit_hours, *, operation_ref="t"):
    from core.models.workbench_calibration import CalibrationTemplate
    from core.services.workbench.calibration.method import SampleAccumulator, build_suggestion_record
    from core.services.workbench.calibration.samples import EligibleSample

    acc = SampleAccumulator()
    for index, hours in enumerate(sample_unit_hours):
        acc.add(EligibleSample(f"s{index}", f"2026-12-{index + 1:02d}", hours))
    template = CalibrationTemplate(
        operation_ref=operation_ref,
        revision=1,
        part_ref="p",
        part_no="P1",
        part_name="零件",
        sequence=10,
        operation_label="车削",
        source="internal",
        old_unit_us=old_unit_us,
    )
    return build_suggestion_record(template, acc.summarize())


def test_calibration_twenty_minutes_to_twenty_four_is_exactly_twenty_percent_not_over():
    from core.models.workbench_calibration import CalibrationQuery
    from core.services.workbench.calibration.service import _sort_suggestions

    twenty_minutes = 20 * 60 * 1_000_000
    exactly = _calibration_suggestion(twenty_minutes, [Fraction(24, 60)] * 5)
    # 浮点算 (0.4 - 1/3) / (1/3) × 100 得 20.000000000000004，曾把恰好 20% 误报成超过 20%。
    assert (exactly.deviation_percent, exactly.over_20_percent) == (20.0, False)
    assert exactly.exact_deviation == Fraction(20)
    assert exactly.suggested_unit_us == 24 * 60 * 1_000_000
    one_more = _calibration_suggestion(twenty_minutes, [Fraction(24 * 60 * 1_000_000 + 1, HOUR_US)] * 5)
    assert one_more.over_20_percent is True
    assert one_more.suggested_unit_us == 24 * 60 * 1_000_000

    # P03：3 位小数舍入后同为 20.0 的两条建议，按绝对偏差降序须按精确 Fraction 排序且不进公开字典。
    smaller = _calibration_suggestion(HOUR_US, [Fraction(1200001, 1_000_000)] * 5, operation_ref="0" * 47 + "a")
    larger = _calibration_suggestion(HOUR_US, [Fraction(1200004, 1_000_000)] * 5, operation_ref="0" * 47 + "b")
    assert smaller.absolute_deviation_percent == larger.absolute_deviation_percent == 20.0
    assert smaller.over_20_percent is True and larger.over_20_percent is True
    assert smaller.exact_deviation is not None and larger.exact_deviation is not None
    assert larger.exact_deviation > smaller.exact_deviation
    assert "exact_deviation" not in larger.to_list_item(generated_at="2026-12-01T00:00:00")
    ordered = _sort_suggestions(
        [smaller, larger],
        CalibrationQuery(sort="absolute_deviation_percent", direction="desc"),
    )
    assert [row.template_operation_ref for row in ordered] == [
        larger.template_operation_ref,
        smaller.template_operation_ref,
    ]
