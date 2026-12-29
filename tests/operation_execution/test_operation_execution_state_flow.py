"""现场执行读取边界：计划行身份原样保真及四态归约 SQL 等价。"""

import itertools
import sqlite3
from datetime import datetime

from core.services.execution.ledger_reader import project_loaded_fact_map
from core.services.execution.projection import classify_execution_state
from core.services.scheduler.execution.execution_fact_provider import execution_facts_for_plan_rows
from core.services.scheduler.execution.execution_ledger_adapter import ledger_read_snapshot
from data.repositories.sqlite_rows import sql_execution_state_expr
from tests.workbench.wb_catalog_support import ledger_case as _ledger_case  # noqa: F401
from tests.workbench.wb_catalog_support import operation_rows, plan_rows


def test_execution_facts_preserve_same_source_plan_rows(ledger_case):
    """直接按计划行适配台账：同源计划行逐道交出执行事实。"""
    case = ledger_case
    rows = plan_rows(case.conn, 1)
    operations = operation_rows(case.conn)
    op_ref = rows[case.op_id]["operation_ref"]

    def read_fact():
        with ledger_read_snapshot(case.conn) as ledger_scope:
            projected = project_loaded_fact_map(ledger_scope.reader.load(ledger_scope, [op_ref], include_history=False))
            preserved = execution_facts_for_plan_rows(
                ledger_scope,
                {case.op_id: rows[case.op_id]},
                operations=operations,
                execution_projections=projected,
                evaluated_at=datetime(2026, 9, 10, 12),
            )
        assert set(preserved) == {case.op_id}
        return preserved[case.op_id]

    initial = read_fact()
    assert initial.op_id == case.op_id and initial.entry_report_ref is None
    report = case.command("create", case.task(1, case.op_id), case.values(10))["data"]["rows"][0]
    fact = read_fact()
    assert (fact.op_id, fact.ledger_operation_ref) == (case.op_id, op_ref)
    assert (fact.entry_report_ref, fact.exit_report_ref) == (report["report_ref"], report["report_ref"])
    assert (fact.ledger_execution_state, fact.remaining_quantity) == ("complete", 0)
    assert (fact.actual_machine_id, fact.actual_operator_id) == ("M1", "O1")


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
        sql_results = {row[0]: row[1] for row in conn.execute(f"SELECT idx, {expr} FROM Cases ORDER BY idx").fetchall()}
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
