"""现场执行作用域与时间解析边界：身份与时间按存储契约严格校验。"""

import itertools
import sqlite3
from datetime import datetime

import pytest

from core.models.operation_execution_scope import (
    OperationExecutionScope,
    parse_operation_event_time,
)
from core.services.execution.projection import classify_execution_state
from data.repositories.sqlite_rows import sql_execution_state_expr


def _scope_values(**overrides):
    values = {
        "schedule_version": 1,
        "schedule_id": 100,
        "op_id": 10,
        "batch_id": "B1",
    }
    values.update(overrides)
    return values


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("schedule_version", "1", "schedule_version must be a positive integer"),
        ("schedule_version", 0, "schedule_version must be a positive integer"),
        ("schedule_id", True, "schedule_id must be a positive integer"),
        ("op_id", 10.0, "op_id must be a positive integer"),
        ("batch_id", "  ", "batch_id is required"),
    ],
)
def test_scope_boundary_rejects_values_outside_stored_contract(field, value, message):
    with pytest.raises(ValueError, match=message):
        OperationExecutionScope.from_values(**_scope_values(**{field: value}))


def test_scope_and_event_time_parsing_preserve_stored_contract():
    scope = OperationExecutionScope.from_values(**_scope_values(batch_id=" B1 "))
    assert scope.batch_id == " B1 "
    assert parse_operation_event_time("2026/05/01T08:00:00") == datetime(2026, 5, 1, 8, 0, 0)
    assert parse_operation_event_time("2026-05-01 08:30") == datetime(2026, 5, 1, 8, 30, 0)
    with pytest.raises(ValueError, match="event_time is required"):
        parse_operation_event_time("   ")


def test_classify_execution_state_matches_sql_expression_across_all_legal_combinations():
    """Python 四态归约与 SQL 下推表达式在全部合法组合下逐行等价。"""
    cases = []
    # 无有效报工：已知完成数、未知数、完工标记均为 0，仅目标数量与空聚合的 records_complete 标志变化。
    for target_qty, records_complete in itertools.product((None, 1, 10), (False, True)):
        cases.append((0, target_qty, 0, 0, records_complete, False))
    # 存在有效报工：覆盖 target 为空/等于/大于/小于已知完成数、未知数 0/非 0、records_complete 与 any_actual_end 全组合。
    for rep_cnt, target_qty, known_qty, unk_qty, records_complete, any_end in itertools.product(
        (1, 2), (None, 1, 5), (0, 1, 5, 6), (0, 1), (False, True), (False, True)
    ):
        cases.append((rep_cnt, target_qty, known_qty, unk_qty, records_complete, any_end))

    expr = sql_execution_state_expr(
        target_sql="target_qty",
        rep_cnt_sql="rep_cnt",
        known_qty_sql="known_qty",
        unk_qty_sql="unk_qty",
        records_complete_sql="records_complete",
        any_end_sql="any_end",
    )
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute(
            "CREATE TABLE Cases ("
            "idx INTEGER PRIMARY KEY, rep_cnt INTEGER NOT NULL, target_qty INTEGER, "
            "known_qty INTEGER NOT NULL, unk_qty INTEGER NOT NULL, "
            "records_complete INTEGER NOT NULL, any_end INTEGER NOT NULL)"
        )
        conn.executemany(
            "INSERT INTO Cases VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (idx, rep_cnt, target_qty, known_qty, unk_qty, int(records_complete), int(any_end))
                for idx, (rep_cnt, target_qty, known_qty, unk_qty, records_complete, any_end) in enumerate(cases)
            ],
        )
        sql_results = {
            row[0]: row[1]
            for row in conn.execute(f"SELECT idx, {expr} FROM Cases ORDER BY idx").fetchall()
        }
    finally:
        conn.close()

    seen_states = set()
    for idx, (rep_cnt, target_qty, known_qty, unk_qty, records_complete, any_end) in enumerate(cases):
        py_state = classify_execution_state(
            has_reports=rep_cnt > 0,
            target_quantity=target_qty,
            known_completed_quantity=known_qty,
            unknown_record_count=unk_qty,
            records_complete=records_complete,
            any_actual_end=any_end,
        )
        assert sql_results[idx] == py_state, (rep_cnt, target_qty, known_qty, unk_qty, records_complete, any_end)
        seen_states.add(py_state)
    assert seen_states == {"unreported", "started", "partial", "complete"}
