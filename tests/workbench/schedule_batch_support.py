"""四个批次的正式计划；实际甘特与现场记录的批次与计划完工日测试共用。"""

import re

from tests.workbench.execution_ledger_support import publish_official_plan

_VERSION_INDEX_SEARCH = re.compile(r"SEARCH (TABLE Schedule AS )?s USING (COVERING )?INDEX idx_schedule_version_\w+ \(version=")
_SCHEDULE_SCAN = re.compile(r"SCAN (TABLE Schedule AS s|s)\b")


def publish_batch_plan(case):
    """B1 在 9 日 23:59:59 完工，B2 在 10 日完工，B4 在 11 日完工，B3 在 12 日零点完工（算 12 日）。"""
    for batch in ("B2", "B3", "B4"):
        case.conn.execute("INSERT INTO Batches(batch_id,part_no,quantity) VALUES (?,'P1',10)", (batch,))
    b2_op, b4_op, b3_op = case.op("OP2", batch="B2"), case.op("OP4", batch="B4"), case.op("OP3", batch="B3")
    times = {case.op_id: ("2026-09-09T22:00:00", "2026-09-09T23:59:59"),
             b2_op: ("2026-09-10T08:00:00", "2026-09-10T10:00:00"),
             b4_op: ("2026-09-11T08:00:00", "2026-09-11T10:00:00"),
             b3_op: ("2026-09-11T22:00:00", "2026-09-12T00:00:00")}
    publish_official_plan(case.conn, 2, [{"op_id": op_id, "machine_id": "M1", "operator_id": "O1",
                                          "start_time": start, "end_time": end} for op_id, (start, end) in times.items()])
    case.conn.commit()
    ids = {batch: schedule_id for schedule_id, batch in case.conn.execute("SELECT id, batch_id FROM Schedule WHERE version=2")}
    return case.plan_ref(2), ids


def capture_statements(monkeypatch, repo):
    """The (sql, params) each call on ``repo`` executes."""
    statements, execute = [], repo.execute
    monkeypatch.setattr(repo, "execute", lambda sql, params=None: (statements.append((sql, params)), execute(sql, params))[1])
    return statements


def assert_schedule_read_by_version_index(conn, sql, params):
    """The plan reaches Schedule through a version-prefixed index and never scans the whole table."""
    details = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql, params)]
    assert any(_VERSION_INDEX_SEARCH.match(detail) for detail in details), details
    assert not any(_SCHEDULE_SCAN.match(detail) for detail in details), details
