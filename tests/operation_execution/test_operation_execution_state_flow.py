"""现场执行读取边界与时间解析：计划行身份原样保真、跨源失配拒绝及四态归约 SQL 等价。"""

import itertools
import sqlite3
from datetime import datetime

import pytest

from core.errors import AppError
from core.models.operation_execution_scope import parse_operation_event_time
from core.services.execution.projection import classify_execution_state
from core.services.scheduler.execution.execution_fact_provider import ExecutionFactProvider
from core.services.scheduler.execution.execution_ledger_adapter import ledger_read_snapshot
from data.repositories.sqlite_rows import sql_execution_state_expr
from tests.workbench.execution_ledger_support import ledger_case as _ledger_case  # noqa: F401
from tests.workbench.scheduler_execution_ledger_support import operation_rows, plan_rows


def test_event_time_parsing_preserves_stored_contract():
    assert parse_operation_event_time("2026/05/01T08:00:00") == datetime(2026, 5, 1, 8, 0, 0)
    assert parse_operation_event_time("2026-05-01 08:30") == datetime(2026, 5, 1, 8, 30, 0)
    with pytest.raises(ValueError, match="event_time is required"):
        parse_operation_event_time("   ")


def test_execution_fact_provider_preserves_plan_row_identity_and_rejects_cross_source_mismatch(ledger_case):
    """直接按计划行适配台账：批次与计划身份原样保真，跨源任务编号/投影失配仍明确拒绝。"""
    case = ledger_case
    rows = plan_rows(case.conn, 1)
    operations = operation_rows(case.conn)
    op_ref = rows[case.op_id]["operation_ref"]
    with ledger_read_snapshot(case.conn) as ledger_scope:
        projected = ledger_scope.reader.project_operation_map(ledger_scope, [op_ref])
        preserved = ExecutionFactProvider(ledger=ledger_scope).facts_by_op_id_for_plan_rows(
            {case.op_id: {**rows[case.op_id], "batch_id": " B1 "}},
            operations=operations,
            execution_projections=projected,
            evaluated_at=datetime(2026, 9, 10, 12),
        )
        assert preserved[case.op_id].batch_id == " B1 "
        assert preserved[case.op_id].schedule_version == rows[case.op_id]["version"]
        assert preserved[case.op_id].schedule_id == rows[case.op_id]["schedule_id"]

        with pytest.raises(AppError) as mismatch:
            ExecutionFactProvider(ledger=ledger_scope).facts_by_op_id_for_plan_rows(
                {case.op_id: {**rows[case.op_id], "task_ref": "t" * 48}},
                operations=operations,
                execution_projections=projected,
                evaluated_at=datetime(2026, 9, 10, 12),
            )
        assert mismatch.value.details == {
            "reason": "execution_ledger_current_task_mismatch",
            "op_id": case.op_id,
        }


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
