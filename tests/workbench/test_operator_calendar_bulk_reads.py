"""Calendar files batch their reads while retaining day identities and stale checks."""

from datetime import date

import pytest

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.resource.calendar_files.operator_files import WorkbenchOperatorCalendarFileService
from core.services.workbench.resource.operator_calendars import WorkbenchOperatorCalendarService
from tests.workbench.calendar_file_support import file_bytes

DAY = "2026-10-05"


def test_operator_calendar_bulk_reads_cross_chunks_and_preserve_histories(schema_conn, record_property):
    conn = schema_conn
    codes = ["OP" + str(index).zfill(4) for index in range(400)] + ["工:号%"]
    conn.executemany("INSERT INTO Operators(operator_id,name) VALUES (?,?)", [(code, "姓名" + code) for code in codes])
    conn.executemany(
        "INSERT INTO OperatorCalendar(operator_id,date,day_type,efficiency,allow_normal,allow_urgent,periods_json) "
        "VALUES (?,?,'workday',1,'yes','yes','[{\"start\":\"09:00\",\"end\":\"17:00\",\"day_offset\":0}]')",
        [(code, DAY) for code in codes],
    )
    conn.execute("DELETE FROM OperatorCalendar WHERE operator_id=? AND date=?", (codes[0], DAY))
    conn.commit()
    rows = [{"errors": [], "values": {"operator_code": code, "date": DAY}} for code in codes]
    planned = [(row, date.fromisoformat(DAY)) for row in rows]
    service, trace = WorkbenchOperatorCalendarFileService(conn), []
    conn.set_trace_callback(trace.append)
    try:
        service._resolve_operators(rows)
        states = service._load_states(planned)
    finally:
        conn.set_trace_callback(None)
    reads = [sql for sql in trace if sql.lstrip().upper().startswith("SELECT")]
    # 401 人：_resolve_operators 2 条 SELECT + _load_states 按 400 对分块查主表与身份历史各 2 块（共 6 条）。
    assert len(reads) == 6
    for code in (codes[0], codes[1], codes[-1]):
        assert states[code] == WorkbenchOperatorCalendarService(conn, code).range_states(DAY, DAY)
    assert states[codes[0]][DAY]["row"] is None and states[codes[0]][DAY]["history"]
    assert rows[-1]["values"]["operator_label"] == "姓名工:号%"
    trace.clear()
    with TransactionManager(conn).transaction():
        conn.set_trace_callback(trace.append)
        try:
            codes = service.export_codes(None)
            count = service.preview_export(start_date=DAY, end_date=DAY, codes=codes)
        finally:
            conn.set_trace_callback(None)
    assert count == 400 and len(trace) == 2
    assert not any("WorkbenchEntityRefs" in sql for sql in trace)
    assert not any("ORDER BY" in sql.upper() or "APS_TEXT_SORT_KEY" in sql.upper() for sql in trace)
    trace.clear()
    with TransactionManager(conn).transaction():
        conn.set_trace_callback(trace.append)
        try:
            codes = service.export_codes(None)
            exported = service.export_rows(DAY, DAY, codes=codes)
        finally:
            conn.set_trace_callback(None)
    assert len(exported) == 400 and len(trace) == 3
    assert not any("WorkbenchEntityRefs" in sql for sql in trace)
    assert not any("APS_TEXT_SORT_KEY" in sql.upper() for sql in trace)
    assert next(row for row in exported if row["operator_code"] == codes[-1])["operator_label"] == "姓名工:号%"
    record_property("operator_calendar_read_queries_401_people", len(reads))


def test_operator_calendar_confirmation_reloads_current_operator_rows(schema_conn):
    conn = schema_conn
    conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('OP','旧姓名')")
    conn.commit()
    content = file_bytes([("OP", DAY, "工作日", "09:00", "17:00", "100")],
                         headers=("工号", "日期", "类型", "班次开始", "班次结束", "效率（%）"))
    service = WorkbenchOperatorCalendarFileService(conn)
    preview = service.preview_import(content, file_format="csv", mode="upsert")
    assert all(not row["errors"] for row in preview.as_dict()["rows"])
    conn.execute("UPDATE Operators SET name='新姓名' WHERE operator_id='OP'")
    conn.commit()
    with pytest.raises(WorkbenchCommandRejected) as rejected:
        with TransactionManager(conn).transaction(begin_immediate=True):
            service.confirm_import(preview)
    assert rejected.value.code == "stale_write"
    assert conn.execute("SELECT COUNT(*) FROM OperatorCalendar").fetchone()[0] == 0


def test_operator_calendar_rest_day_rejects_allow_flags_and_periods(schema_conn):
    conn = schema_conn
    conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('OP','姓名')")
    conn.commit()
    content = file_bytes(
        [
            ("OP", "2026-10-05", "假期", "", "", "", "是", "否", ""),
            ("OP", "2026-10-06", "假期", "09:00", "17:00", "", "否", "否", "1"),
        ],
        headers=(
            "工号", "日期", "类型", "班次开始", "班次结束",
            "效率（%）", "允许普通件", "允许急件", "工作时段数",
        ),
    )
    preview = WorkbenchOperatorCalendarFileService(conn).preview_import(content, file_format="csv", mode="upsert").as_dict()
    assert preview["summary"]["rejected"] == 2
    assert [row["result"] for row in preview["rows"]] == ["rejected", "rejected"]
    assert preview["rows"][0]["errors"] == [
        {"row": 2, "field": "allow_normal", "code": "invalid_input", "message": "休息日的普通件和急件都不可排产。"}
    ]
    assert preview["rows"][1]["errors"] == [
        {"row": 3, "field": "period_count", "code": "invalid_input", "message": "休息日不能填写工作时段。"}
    ]


def test_operator_calendar_import_queries_exact_pairs_without_cartesian_range_expansion(schema_conn, monkeypatch):
    """R4-OD-8：多人各自导入 1 天时只查精确 (operator_code, date) 对，不拉跨人跨日的整段日期，且保留命中日多次删建的全部墓碑。"""
    from data.repositories.workbench_calendar_query_repo import WorkbenchCalendarQueryRepository

    conn = schema_conn
    conn.executemany(
        "INSERT INTO Operators(operator_id,name) VALUES (?,?)",
        [("OP-A", "甲"), ("OP-B", "乙"), ("工:号%", "特")],
    )
    all_days = [f"2026-10-{day:02d}" for day in range(1, 31)] + [f"2026-11-{day:02d}" for day in range(1, 23)]
    conn.executemany(
        "INSERT INTO OperatorCalendar(operator_id,date,day_type,efficiency,allow_normal,allow_urgent,periods_json) "
        "VALUES (?,?,'workday',1,'yes','yes','[{\"start\":\"09:00\",\"end\":\"17:00\",\"day_offset\":0}]')",
        [(code, day) for code in ("OP-A", "OP-B", "工:号%") for day in all_days],
    )
    # 在命中日造两轮墓碑历史，并在非命中日也造墓碑，核对仅命中日被精确拉回且两条墓碑不丢。
    conn.execute("DELETE FROM OperatorCalendar WHERE operator_id='工:号%' AND date='2026-11-22'")
    conn.execute(
        "INSERT INTO OperatorCalendar(operator_id,date,day_type,efficiency,allow_normal,allow_urgent,periods_json) "
        "VALUES ('工:号%','2026-11-22','holiday',1,'no','no','[]')"
    )
    conn.execute("DELETE FROM OperatorCalendar WHERE operator_id='工:号%' AND date='2026-11-22'")
    conn.execute("DELETE FROM OperatorCalendar WHERE operator_id='OP-A' AND date='2026-10-15'")
    conn.commit()

    fetched_counts = []
    seen_pair_inputs = []
    isoformat_calls = []
    real_fetchall = WorkbenchCalendarQueryRepository.fetchall
    real_cal_pairs = WorkbenchCalendarQueryRepository.operator_calendar_rows_for_pairs
    real_id_pairs = WorkbenchCalendarQueryRepository.operator_identity_rows_for_pairs

    def spy_fetchall(repo, sql, params=()):
        result = real_fetchall(repo, sql, params)
        if "OperatorCalendar" in sql or "operator_calendar" in sql:
            fetched_counts.append((sql, len(result)))
        return result

    def spy_cal_pairs(repo, ordered_pairs):
        seen_pair_inputs.append(ordered_pairs)
        return real_cal_pairs(repo, ordered_pairs)

    def spy_id_pairs(repo, ordered_pairs):
        seen_pair_inputs.append(ordered_pairs)
        return real_id_pairs(repo, ordered_pairs)

    from core.services.workbench.resource.calendar_files import operator_files as op_files_mod

    real_read_date = op_files_mod.read_date

    class _OnceIsoDate(date):
        def isoformat(self):
            isoformat_calls.append(super().isoformat())
            return super().isoformat()

    def spy_read_date(raw, key):
        d = real_read_date(raw, key)
        return _OnceIsoDate(d.year, d.month, d.day)

    monkeypatch.setattr(WorkbenchCalendarQueryRepository, "fetchall", spy_fetchall)
    monkeypatch.setattr(WorkbenchCalendarQueryRepository, "operator_calendar_rows_for_pairs", spy_cal_pairs)
    monkeypatch.setattr(WorkbenchCalendarQueryRepository, "operator_identity_rows_for_pairs", spy_id_pairs)
    monkeypatch.setattr(op_files_mod, "read_date", spy_read_date)
    content = file_bytes(
        [
            ("OP-A", "2026-10-01", "工作日", "08:00", "16:00", "100"),
            ("OP-B", "2026-10-20", "假期", "", "", ""),
            ("工:号%", "2026-11-22", "工作日", "09:00", "17:00", "100"),
        ],
        headers=("工号", "日期", "类型", "班次开始", "班次结束", "效率（%）"),
    )
    service = WorkbenchOperatorCalendarFileService(conn)
    preview = service.preview_import(content, file_format="csv", mode="upsert")
    body = preview.as_dict()
    assert body["summary"]["rejected"] == 0
    assert [row["result"] for row in body["rows"]] == ["update", "update", "new"]
    # 主表仅命中 OP-A(10-01) 与 OP-B(10-20) 共 2 行；身份表仅命中 OP-A(1活跃)+OP-B(1活跃)+工:号%(2墓碑) 共 4 行（绝非 3×52=156 行）。
    assert [count for _sql, count in fetched_counts] == [2, 4]
    # R5-OD-6：每个有效日期仅在 _parse_row 调一次 isoformat()，两个仓储方法共享同一份已排序去重的列表引用。
    assert isoformat_calls == ["2026-10-01", "2026-10-20", "2026-11-22"]
    assert len(seen_pair_inputs) == 2 and seen_pair_inputs[0] is seen_pair_inputs[1]

