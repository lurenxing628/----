from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping, Sequence, Tuple

from core.shared.local_datetime import datetime_to_us, us_to_iso

from .base_repo import BaseRepository

# Schedule's instant columns; Schedule also keeps their
# display text (``STORED_INSTANT_COLUMNS``).
INSTANT_US_COLUMNS = ("start_us", "end_us", "is_point_event")
STORED_INSTANT_COLUMNS = ("start_time", "end_time") + INSTANT_US_COLUMNS


def instant_us(start: datetime, end: datetime) -> Tuple[int, int, int]:
    """One arrangement's instants in ``INSTANT_US_COLUMNS`` order; a point event is one whose start and end coincide."""
    start_us, end_us = datetime_to_us(start), datetime_to_us(end)
    return start_us, end_us, int(start_us == end_us)


def stored_instants(start: datetime, end: datetime) -> Tuple[str, str, int, int, int]:
    """The time columns of one Schedule arrangement, in ``STORED_INSTANT_COLUMNS`` order: its instants
    (``instant_us``) and the display text ``us_to_iso`` generates from them."""
    start_us, end_us, point = instant_us(start, end)
    return us_to_iso(start_us), us_to_iso(end_us), start_us, end_us, point


#: 一条排程行除版本号外的列；版本号在写锁里分配后随整版写入单独给出。
_ROW_COLUMNS = (
    "task_ref",
    "op_id",
    "op_code",
    "operation_ref",
    "batch_id",
    "batch_priority",
    "piece_id",
    "seq",
    "op_type_name",
    "op_type_ref",
    "op_type_label",
    "source",
    "setup_us",
    "unit_us",
    "quantity",
    "remaining_quantity",
    "batch_quantity",
    "quantity_basis",
    "quantity_reason",
    "machine_id",
    "machine_ref",
    "machine_label",
    "operator_id",
    "operator_ref",
    "operator_label",
    "supplier_id",
    "supplier_ref",
    "supplier_label",
    "retention_reason",
    "basis_kind",
    "entry_report_ref",
    "exit_report_ref",
    "pause_ref",
    "continuation_report_ref",
    "first_actual_start_us",
)

_INSERT_COLUMNS = ("version",) + _ROW_COLUMNS + STORED_INSTANT_COLUMNS

_INSERT_SQL = (
    "INSERT INTO Schedule (" + ", ".join(_INSERT_COLUMNS) + ") VALUES (" + ", ".join("?" for _ in _INSERT_COLUMNS) + ")"
)


def encode_schedule_rows(schedules: Sequence[Mapping[str, Any]]) -> Tuple[Tuple[Any, ...], ...]:
    """排程行除版本号外的插入参数（``_ROW_COLUMNS`` 与 ``STORED_INSTANT_COLUMNS``），在写锁之外编码：每条安排的
    ``start_time``/``end_time`` 是 datetime，时间列由 ``stored_instants`` 一处生成。"""
    return tuple(
        (*(item[col] for col in _ROW_COLUMNS), *stored_instants(item["start_time"], item["end_time"]))
        for item in schedules
    )


class ScheduleRepository(BaseRepository):
    """排程结果仓库（Schedule）。"""

    def bulk_create(self, version: int, rows: Sequence[Tuple[Any, ...]]) -> int:
        """写入正式版 ``version`` 的排程行：``rows`` 是 ``encode_schedule_rows`` 编好的参数，这里只补版本号。"""
        return self.executemany(_INSERT_SQL, ((version, *row) for row in rows)).rowcount
