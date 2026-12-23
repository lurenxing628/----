"""已核验的排程安排行、零工时点事件见证与排程载荷准入：排产写库守卫、候选与试调采用、工作台事实层共用这一份。

点事件见证（``SchedulePointEvidence``）是内部精确工时证明，刻意不作公开的“允许零时长”开关。
"""

from dataclasses import dataclass, fields
from datetime import datetime
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from core.errors import ValidationError
from core.models.enums import SourceType
from core.shared.strict_parse import is_stored_number


@dataclass(frozen=True)
class ValidatedScheduleRow:
    op_id: int
    machine_id: Optional[str]
    operator_id: Optional[str]
    start_time: datetime
    end_time: datetime
    source: str


def is_point_work(source, setup_us, unit_us, target_quantity):
    """Internal work with zero setup and zero unit microseconds over a stored target quantity: a point event."""
    return (
        source == SourceType.INTERNAL.value
        and setup_us == 0
        and unit_us == 0
        and is_stored_number(target_quantity, integer=True)
    )


@dataclass(frozen=True)
class SchedulePointEvidence:
    """一道零工时自制工序在一个时刻、一组设备人员上的点见证；签发方签发前已核定这道工序是零工时自制工作。"""

    op_id: int
    machine_id: str
    operator_id: str
    at: datetime

    def matches(self, row: ValidatedScheduleRow) -> bool:
        """见证与这条自制安排完全吻合：同一工序、同一设备人员，起止都落在见证时刻。"""
        return row.source == SourceType.INTERNAL.value and (
            row.op_id,
            row.start_time,
            row.end_time,
            row.machine_id,
            row.operator_id,
        ) == (self.op_id, self.at, self.at, self.machine_id, self.operator_id)


_ROW_FIELDS = tuple(item.name for item in fields(ValidatedScheduleRow))
# 零工时行交给 ``build_validated_schedule_payload`` 的见证来源：试调采用直接查这次试调核对签发的当前侧见证
# （workbench/trial/adoption_gates）。候选与分件正式采用在准入两步之间
# 调一次复核内核帧，按第一步的行下标读帧内点判定（workbench/run/adoption_evaluate.AdoptionVerdicts）。
PointValidator = Callable[[ValidatedScheduleRow], Optional[SchedulePointEvidence]]


def arrangement_row(values: Mapping[str, Any]) -> ValidatedScheduleRow:
    """一条种子或结果字典里的安排（工序、设备、人员、起止、来源），原值不校验，交给零工时见证和采用复核读取。"""
    return ValidatedScheduleRow(**{name: values[name] for name in _ROW_FIELDS})


@dataclass(frozen=True)
class ValidatedSchedulePayload:
    schedule_rows: List[ValidatedScheduleRow]
    scheduled_op_ids: Set[int]


def _raise_invalid_schedule_rows_error(validation_errors: List[str]) -> None:
    raise ValidationError(
        "优化结果里有填写不对的排程记录，已拒绝写入。",
        field="schedule_results",
        details={
            "reason": "invalid_schedule_rows",
            "validation_errors": list(validation_errors),
            "invalid_schedule_row_count": len(validation_errors),
        },
    )


def _raise_out_of_scope_schedule_rows_error(out_of_scope_op_ids: Sequence[int]) -> None:
    normalized_ids = sorted(set(out_of_scope_op_ids))
    raise ValidationError(
        "优化结果包含超出本次可重排范围的工序，已拒绝写入",
        field="schedule_results",
        details={
            "reason": "out_of_scope_schedule_rows",
            "count": len(normalized_ids),
            "sample_op_ids": normalized_ids[:10],
            "allowed_scope_kind": "reschedulable_op_ids",
        },
    )


def _raise_duplicate_schedule_rows_error(duplicate_op_ids: List[int]) -> None:
    normalized_ids = sorted(set(duplicate_op_ids))
    raise ValidationError(
        "优化结果包含重复工序排程，已拒绝写入",
        field="schedule_results",
        details={
            "reason": "duplicate_schedule_rows",
            "count": len(normalized_ids),
            "sample_op_ids": normalized_ids[:10],
        },
    )


def _result_identity(result: ValidatedScheduleRow, *, index: int) -> str:
    return f"index={index},op_id={result.op_id}"


def _parse_schedule_row(
    result: ValidatedScheduleRow,
    *,
    index: int,
    allowed_op_ids: Set[int],
    op_source_by_id: Dict[int, str],
) -> Tuple[Optional[int], Optional[str]]:
    """一条安排的领域准入：返回 ``(越界工序, 错误)``，两者都为 None 即合格。安排行由各来源按已定型的值构造
    （种子、求解结果、候选任务账本与试调行），这里只核业务规则。"""
    op_id = result.op_id
    if op_id <= 0:
        return None, f"{_result_identity(result, index=index)}: 工序编号不合法"
    if op_id not in allowed_op_ids:
        return op_id, None
    # 两份表由同一批本次工序派生（workbench/run/input.prepare_business_input）：范围内的工序必有来源，
    # 来源值域由 BatchOperations.source 的 CHECK 约束。
    op_source = op_source_by_id[op_id]
    if result.start_time > result.end_time:
        return None, f"{_result_identity(result, index=index)}: start_time must be earlier than end_time"
    if result.source != op_source:
        return None, f"{_result_identity(result, index=index)}: source 与原工序不一致"
    if op_source == SourceType.INTERNAL.value and (not result.machine_id or not result.operator_id):
        return None, f"{_result_identity(result, index=index)}: internal 工序必须有设备和人员"
    return None, None


@dataclass(frozen=True)
class ParsedScheduleRows:
    """载荷准入第一步（``parse_schedule_rows``）：每条输入按严格口径解析一次。``rows`` 是结构合格且在本次范围内的行，按
    输入顺序，同一工序重复的行各自保留；``positions`` 是它们各自在输入里的下标。越界工序与结构错误各按输入下标记下，
    留给第二步（``admit_schedule_rows``）汇总报出。"""

    rows: Tuple[ValidatedScheduleRow, ...]
    positions: Tuple[int, ...]
    out_of_scope_op_ids: Tuple[int, ...]
    errors: Tuple[Tuple[int, str], ...]


def parse_schedule_rows(
    results: Sequence[ValidatedScheduleRow],
    *,
    operation_sources: Dict[int, str],
    allowed_op_ids: Set[int],
) -> ParsedScheduleRows:
    rows: List[ValidatedScheduleRow] = []
    positions: List[int] = []
    out_of_scope_op_ids: List[int] = []
    errors: List[Tuple[int, str]] = []
    for index, result in enumerate(results):
        out_of_scope_op_id, error = _parse_schedule_row(
            result,
            index=index,
            allowed_op_ids=allowed_op_ids,
            op_source_by_id=operation_sources,
        )
        if out_of_scope_op_id is not None:
            out_of_scope_op_ids.append(out_of_scope_op_id)
        elif error is not None:
            errors.append((index, error))
        else:
            rows.append(result)
            positions.append(index)
    return ParsedScheduleRows(tuple(rows), tuple(positions), tuple(out_of_scope_op_ids), tuple(errors))


def admit_schedule_rows(parsed: ParsedScheduleRows, point_proven: Callable[[int], bool]) -> ValidatedSchedulePayload:
    """载荷准入第二步：按输入顺序给 ``parsed.rows`` 里每条零时长行（下标 ``k``）取 ``point_proven(k)``，见证来源拒绝时
    在这里按行序先于一切汇总错误抛出；没有点见证的零时长行与结构错误同列为填写不对的行，同一工序再次出现的是重复行。
    越界先于重复、重复先于填写不对整次拒绝，否则交出已核验载荷。"""
    schedule_rows: List[ValidatedScheduleRow] = []
    scheduled_op_ids: Set[int] = set()
    errors: List[Tuple[int, str]] = list(parsed.errors)
    duplicate_op_ids: List[int] = []

    for k, row in enumerate(parsed.rows):
        if row.start_time == row.end_time and not point_proven(k):
            position = parsed.positions[k]
            identity = _result_identity(row, index=position)
            errors.append(
                (position, f"{identity}: start_time must be earlier than end_time without verified point evidence")
            )
            continue
        op_id = row.op_id
        if op_id in scheduled_op_ids:
            duplicate_op_ids.append(op_id)
            continue
        schedule_rows.append(row)
        scheduled_op_ids.add(op_id)

    if parsed.out_of_scope_op_ids:
        _raise_out_of_scope_schedule_rows_error(parsed.out_of_scope_op_ids)
    if duplicate_op_ids:
        _raise_duplicate_schedule_rows_error(duplicate_op_ids)
    if errors:
        _raise_invalid_schedule_rows_error([message for _position, message in sorted(errors)])

    return ValidatedSchedulePayload(schedule_rows=schedule_rows, scheduled_op_ids=scheduled_op_ids)


def build_validated_schedule_payload(
    results: Sequence[ValidatedScheduleRow],
    *,
    operation_sources: Dict[int, str],
    allowed_op_ids: Set[int],
    point_validator: PointValidator,
) -> ValidatedSchedulePayload:
    """一次准入两步走完：零时长行只认 ``point_validator`` 给出且与这行完全吻合的点见证。"""
    parsed = parse_schedule_rows(results, operation_sources=operation_sources, allowed_op_ids=allowed_op_ids)

    def point_proven(k: int) -> bool:
        row = parsed.rows[k]
        evidence = point_validator(row)
        return evidence is not None and evidence.matches(row)

    return admit_schedule_rows(parsed, point_proven)
