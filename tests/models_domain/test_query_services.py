"""工作日历行解析与持久层效率约束。"""

from __future__ import annotations

import sqlite3

import pytest


@pytest.mark.parametrize(("raw", "expected"), [(1, 1.0), (0.75, 0.75)])
def test_calendar_row_parses_stored_efficiency(schema_conn, raw, expected) -> None:
    from core.models.calendar import OperatorCalendar, WorkCalendar

    periods = '[{"start":"08:00","end":"16:00","day_offset":0}]'
    schema_conn.execute("INSERT OR IGNORE INTO Operators(operator_id, name) VALUES ('O1', 'Operator')")
    schema_conn.execute(
        "INSERT INTO WorkCalendar(date, day_type, efficiency, allow_normal, allow_urgent, periods_json) "
        "VALUES ('2026-05-01', 'workday', ?, 'yes', 'yes', ?)",
        (raw, periods),
    )
    schema_conn.execute(
        "INSERT INTO OperatorCalendar(operator_id, date, day_type, efficiency, allow_normal, allow_urgent, periods_json) "
        "VALUES ('O1', '2026-05-01', 'workday', ?, 'yes', 'yes', ?)",
        (raw, periods),
    )
    work_row = schema_conn.execute("SELECT * FROM WorkCalendar WHERE date = '2026-05-01'").fetchone()
    op_row = schema_conn.execute(
        "SELECT * FROM OperatorCalendar WHERE operator_id = 'O1' AND date = '2026-05-01'"
    ).fetchone()

    work_cal = WorkCalendar.from_row(work_row)
    op_cal = OperatorCalendar.from_row(op_row)
    assert type(work_cal.efficiency) is float and work_cal.efficiency == expected
    assert type(op_cal.efficiency) is float and op_cal.efficiency == expected
    assert op_cal.operator_id == "O1"


def test_calendar_from_row_rejects_invalid_date_and_ddl_rejects_nonpositive_or_nonfinite(schema_conn) -> None:
    from core.errors import ValidationError
    from core.models.calendar import WorkCalendar

    periods = '[{"start":"08:00","end":"16:00","day_offset":0}]'
    with pytest.raises(ValidationError, match="日期填得不对") as error:
        WorkCalendar.from_row(
            {
                "date": "2026-02-30",
                "day_type": "workday",
                "efficiency": 1.0,
                "allow_normal": "yes",
                "allow_urgent": "yes",
                "remark": None,
                "periods_json": periods,
            }
        )
    assert error.value.field == "date"

    schema_conn.execute("INSERT OR IGNORE INTO Operators(operator_id, name) VALUES ('O1', 'Operator')")
    for bad in (None, "", "  ", 0, -1, float("nan"), float("inf"), float("-inf"), "abc", "0.75x", "1e999", b"2"):
        with pytest.raises(sqlite3.IntegrityError):
            schema_conn.execute(
                "INSERT INTO WorkCalendar(date, day_type, efficiency, allow_normal, allow_urgent, periods_json) "
                "VALUES ('2026-05-02', 'workday', ?, 'yes', 'yes', ?)",
                (bad, periods),
            )
        with pytest.raises(sqlite3.IntegrityError):
            schema_conn.execute(
                "INSERT INTO OperatorCalendar(operator_id, date, day_type, efficiency, allow_normal, allow_urgent, periods_json) "
                "VALUES ('O1', '2026-05-02', 'workday', ?, 'yes', 'yes', ?)",
                (bad, periods),
            )
