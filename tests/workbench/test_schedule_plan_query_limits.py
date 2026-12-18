"""按时间范围读计划明细时仓储最多多读一行，超没超上限由调用方判断。"""

from datetime import datetime

import pytest

from data.repositories.schedule_plan_query_repo import SchedulePlanQueryRepository
from data.repositories.schedule_planned_basis_repo import SchedulePlannedBasisRepository
from tests.workbench.execution_ledger_support import ledger_case as ledger_fixture  # noqa: F401
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.schedule_batch_support import publish_batch_plan


@pytest.mark.parametrize(("limit", "expected"), [(1, 2), (3, 4), (4, 4), (10, 4)])
def test_detail_rows_between_read_at_most_one_row_beyond_the_limit(ledger_case, limit, expected):
    case = ledger_case
    publish_batch_plan(case)
    window = {"start": datetime(2026, 9, 9), "end": datetime(2026, 9, 13), "limit": limit}
    machine_spans = SchedulePlanQueryRepository(case.conn).list_planned_machine_spans_between(
        version=2, machine_ids=["M1"], **window
    )
    basis_rows = SchedulePlannedBasisRepository(case.conn).list_detail_rows_between(version=2, **window)
    assert len(machine_spans) == len(basis_rows) == expected
    assert [row["start_us"] for row in basis_rows] == sorted(row["start_us"] for row in basis_rows)
    # 只读给定设备上的计划行。
    assert SchedulePlanQueryRepository(case.conn).list_planned_machine_spans_between(
        version=2, machine_ids=["M2"], **window
    ) == []


@pytest.mark.parametrize(("limit", "expected"), [(1, 2), (2, 2)])
def test_machine_spans_and_utilization_basis_leave_point_events_and_external_out_of_the_read_budget(
    ledger_case, limit, expected
):
    """停机对照与利用率查询都只读占资源时长的正时长本厂段：窗口里的零时长点工序与外协工序不读出，也不占 ``limit``。"""
    case = ledger_case
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name,default_ext_us) VALUES ('S1','Supplier 1',172800000000)")
    spans = {case.op("SPAN1", seq=11): ("2026-09-10T08:00:00", "2026-09-10T10:00:00"),
             case.op("SPAN2", seq=12): ("2026-09-11T08:00:00", "2026-09-11T10:00:00")}
    points = {case.op("POINT" + str(index), seq=20 + index): ("2026-09-10T09:00:00",) * 2 for index in range(3)}
    ext_op = case.conn.execute(
        "INSERT INTO BatchOperations(op_code,batch_id,seq,op_type_id,op_type_name,source,supplier_id,ext_us) "
        "VALUES ('EXT1','B1',30,'T1','Turning','external','S1',172800000000)"
    ).lastrowid
    plan_rows = [{"op_id": op_id, "machine_id": "M1", "operator_id": "O1", "start_time": start, "end_time": end}
                 for op_id, (start, end) in {**points, **spans}.items()]
    plan_rows.append({"op_id": ext_op, "machine_id": None, "operator_id": None, "supplier_id": "S1",
                      "start_time": "2026-09-10T08:00:00", "end_time": "2026-09-12T08:00:00"})
    publish_official_plan(case.conn, 2, plan_rows)
    case.conn.commit()
    window = {"start": datetime(2026, 9, 9), "end": datetime(2026, 9, 13), "limit": limit}
    rows = SchedulePlanQueryRepository(case.conn).list_planned_machine_spans_between(
        version=2, machine_ids=["M1"], **window
    )
    basis_rows = SchedulePlannedBasisRepository(case.conn).list_detail_rows_between(version=2, **window)
    assert len(rows) == len(basis_rows) == expected
    assert all(row["start_us"] < row["end_us"] and "source" not in row for row in rows)
    assert all(
        row["start_us"] < row["end_us"] and "source" not in row and "is_point_event" not in row
        for row in basis_rows
    )


def test_planned_machine_spans_query_uses_covering_partial_index(ledger_case):
    """停机报表设备区间查询由真实仓储发出，命中部分覆盖索引 idx_schedule_planned_machine_spans 且零回表。"""
    case = ledger_case
    publish_batch_plan(case)
    traced = []
    case.conn.set_trace_callback(traced.append)
    try:
        rows = SchedulePlanQueryRepository(case.conn).list_planned_machine_spans_between(
            version=2,
            machine_ids=["M1", "M2"],
            start=datetime(2026, 9, 9),
            end=datetime(2026, 9, 13),
            limit=100,
        )
    finally:
        case.conn.set_trace_callback(None)
    assert len(rows) == 4
    assert all(row["machine_id"] == "M1" for row in rows)
    select_statements = [stmt for stmt in traced if "Schedule" in stmt and "json_each" in stmt]
    assert len(select_statements) == 1, traced
    actual_sql = select_statements[0]
    details = [row[-1] for row in case.conn.execute("EXPLAIN QUERY PLAN " + actual_sql).fetchall()]
    assert any(
        "idx_schedule_planned_machine_spans (version=? AND machine_id=? AND end_us>?)" in detail
        for detail in details
    ), details
    rootpages = dict(
        case.conn.execute(
            "SELECT name, rootpage FROM sqlite_master "
            "WHERE (type = 'table' AND name = 'Schedule') "
            "OR (type = 'index' AND name = 'idx_schedule_planned_machine_spans')"
        ).fetchall()
    )
    schedule_rootpage = rootpages["Schedule"]
    index_rootpage = rootpages["idx_schedule_planned_machine_spans"]
    bytecode = case.conn.execute("EXPLAIN " + actual_sql).fetchall()
    # OpenRead 的 p1（row[2]）是游标号、p2（row[3]）是 rootpage；SQLite 3.35.5 对部分索引会保留懒惰
    # DeferredSeek 表游标，但覆盖查询的所有 Column 必须全部来自索引游标、对主表游标零读取（零回表）。
    table_cursors = {row[2] for row in bytecode if row[1] == "OpenRead" and row[3] == schedule_rootpage}
    index_cursors = {row[2] for row in bytecode if row[1] == "OpenRead" and row[3] == index_rootpage}
    assert index_cursors, bytecode
    table_reads = [
        row
        for row in bytecode
        if row[1] in ("Column", "Rowid", "SeekRowid", "IdxRowid") and row[2] in table_cursors
    ]
    assert table_reads == [], table_reads
    column_cursors = {row[2] for row in bytecode if row[1] == "Column"}
    assert column_cursors and column_cursors <= index_cursors, bytecode
    opcodes = [row[1] for row in bytecode]
    assert "SeekRowid" not in opcodes and "IdxRowid" not in opcodes, opcodes
