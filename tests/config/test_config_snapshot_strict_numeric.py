"""配置快照的代表性非法数值与空白选项处理。"""

from __future__ import annotations

from core.models.schedule_config_runtime_snapshot import (
    build_schedule_config_snapshot,
    default_schedule_config_archive,
)
from core.services.common.excel_validators import get_batch_row_validate_and_normalize
from core.shared.strict_parse import JS_SAFE_INT_MAX, parse_required_int


def _expect_validation(label, func, field, message_contains=None, forbidden_message_text=None):
    from core.errors import ValidationError

    try:
        func()
    except ValidationError as exc:
        assert exc.field == field, f"{label} 字段异常：{exc.field!r}"
        if message_contains:
            assert message_contains in exc.message, f"{label} 提示未包含 {message_contains!r}：{exc.message!r}"
        if forbidden_message_text:
            assert forbidden_message_text not in exc.message, f"{label} 提示泄露内部字段：{exc.message!r}"
        return
    raise AssertionError(f"{label} 应抛出 ValidationError(field={field!r})")


def test_config_snapshot_strict_numeric() -> None:
    defaults = default_schedule_config_archive()

    _expect_validation(
        "strict.priority_weight",
        lambda: build_schedule_config_snapshot({**defaults, "priority_weight": "abc"}),
        "priority_weight",
        message_contains="优先级权重",
        forbidden_message_text="priority_weight",
    )
    # A single out-of-range weight belongs to its config key; the message keeps the page label.
    _expect_validation(
        "strict.priority_weight.over_one",
        lambda: build_schedule_config_snapshot({**defaults, "priority_weight": "150"}),
        "priority_weight",
        message_contains="优先级权重",
        forbidden_message_text="priority_weight",
    )
    _expect_validation(
        "strict.weights.sum_not_one",
        lambda: build_schedule_config_snapshot(
            {**defaults, "priority_weight": "0.5", "due_weight": "0.5", "ready_weight": "0.5"}
        ),
        "权重",
        message_contains="总和应为 1",
    )
    _expect_validation(
        "strict.yes_no.reject_loose",
        lambda: build_schedule_config_snapshot({**defaults, "auto_assign_enabled": "on"}),
        "auto_assign_enabled",
    )
    _expect_validation(
        "strict.dispatch_mode.blank",
        lambda: build_schedule_config_snapshot({**defaults, "dispatch_mode": "   "}),
        "dispatch_mode",
    )


def test_strict_integer_parse_keeps_integers_beyond_float_precision_exact() -> None:
    # 2**53 + 1 is the first integer a float round-trip silently turns into 2**53.
    exact = 2**53 + 1
    assert parse_required_int(exact, field="工序编号") == exact
    assert parse_required_int(str(exact), field="工序编号") == exact
    assert parse_required_int(f"{exact}.0", field="工序编号") == exact
    _expect_validation(
        "fractional.near_integer",
        lambda: parse_required_int("1.0000000001", field="工序编号"),
        "工序编号",
        message_contains="必须是整数",
    )
    validator = get_batch_row_validate_and_normalize(parts_cache={"P001": {"part_name": "零件"}})
    fractional_row = {"批次号": "B1", "图号": "P001", "数量": "1.0000000001", "优先级": "普通", "维护齐套标记": "齐套"}
    assert validator(fractional_row) == "“数量”必须是整数"
    max_safe_row = {
        "批次号": "B1",
        "图号": "P001",
        "数量": str(JS_SAFE_INT_MAX),
        "优先级": "普通",
        "维护齐套标记": "齐套",
    }
    assert validator(max_safe_row) is None and max_safe_row["数量"] == JS_SAFE_INT_MAX
    over_limit_row = {"批次号": "B1", "图号": "P001", "数量": str(exact), "优先级": "普通", "维护齐套标记": "齐套"}
    assert validator(over_limit_row) == f"“数量”不能超过 {JS_SAFE_INT_MAX}"

    # Float-shaped input keeps the float route and its integer-float rejection.
    assert parse_required_int("1.0", field="工序编号") == 1
    _expect_validation(
        "reject_integer_float.text",
        lambda: parse_required_int("1.0", field="工序编号", reject_integer_float=True),
        "工序编号",
        message_contains="必须是整数",
    )
    _expect_validation(
        "reject_integer_float.float",
        lambda: parse_required_int(1.0, field="工序编号", reject_integer_float=True),
        "工序编号",
        message_contains="必须是整数",
    )
    _expect_validation(
        "bool", lambda: parse_required_int(True, field="工序编号"), "工序编号", message_contains="必须是整数"
    )
