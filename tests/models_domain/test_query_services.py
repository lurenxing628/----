"""工作日历持久层效率万分比约束：边界值原样存取，越界与非整数由表约束拒绝。"""

from __future__ import annotations

import sqlite3

import pytest

from core.models.enums import EFFICIENCY_BP_MAX, EFFICIENCY_BP_MIN

_PERIODS = '[{"start":"08:00","end":"16:00","day_offset":0}]'
_WORK_INSERT = (
    "INSERT INTO WorkCalendar(date, day_type, efficiency_bp, allow_normal, allow_urgent, periods_json) "
    "VALUES (?, 'workday', ?, 'yes', 'yes', ?)"
)
_OPERATOR_INSERT = (
    "INSERT INTO OperatorCalendar(operator_id, date, day_type, efficiency_bp, allow_normal, allow_urgent, periods_json) "
    "VALUES ('O1', ?, 'workday', ?, 'yes', 'yes', ?)"
)


@pytest.mark.parametrize("stored", [EFFICIENCY_BP_MIN, 7500, 10000, EFFICIENCY_BP_MAX])
def test_calendar_tables_store_in_range_efficiency_bp_as_integers(schema_conn, stored) -> None:
    schema_conn.execute("INSERT OR IGNORE INTO Operators(operator_id, name) VALUES ('O1', 'Operator')")
    schema_conn.execute(_WORK_INSERT, ("2026-05-01", stored, _PERIODS))
    schema_conn.execute(_OPERATOR_INSERT, ("2026-05-01", stored, _PERIODS))
    for table in ("WorkCalendar", "OperatorCalendar"):
        row = schema_conn.execute(f"SELECT date, efficiency_bp FROM {table} WHERE date = '2026-05-01'").fetchone()
        assert row is not None and row["date"] == "2026-05-01"
        assert type(row["efficiency_bp"]) is int and row["efficiency_bp"] == stored


def test_calendar_ddl_rejects_out_of_range_or_non_integer_bp(schema_conn) -> None:
    schema_conn.execute("INSERT OR IGNORE INTO Operators(operator_id, name) VALUES ('O1', 'Operator')")
    rejected = (None, "", "  ", 0, -1, EFFICIENCY_BP_MAX + 1, 1.5, 0.8, "abc")
    for bad in rejected:
        with pytest.raises(sqlite3.IntegrityError):
            schema_conn.execute(_WORK_INSERT, ("2026-05-02", bad, _PERIODS))
        with pytest.raises(sqlite3.IntegrityError):
            schema_conn.execute(_OPERATOR_INSERT, ("2026-05-02", bad, _PERIODS))
