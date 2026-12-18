"""Calendar files batch their reads while retaining day identities and stale checks."""

from datetime import date

import pytest

from core.infrastructure.transaction import TransactionManager
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.resource.calendar_files.operator_files import WorkbenchOperatorCalendarFileService
from core.services.workbench.resource.operator_calendars import WorkbenchOperatorCalendarService
from tests.workbench.calendar_file_support import file_bytes

DAY = "2026-10-05"


def _add_people_working_on_day(conn, codes):
    conn.executemany("INSERT INTO Operators(operator_id,name) VALUES (?,?)", [(code, "姓名" + code) for code in codes])
    conn.executemany(
        "INSERT INTO OperatorCalendar(operator_id,date,day_type,efficiency_bp,allow_normal,allow_urgent,periods_json) "
        "VALUES (?,?,'workday',10000,'yes','yes','[{\"start\":\"09:00\",\"end\":\"17:00\",\"day_offset\":0}]')",
        [(code, DAY) for code in codes],
    )
    conn.commit()


def _preview_reading(conn, codes):
    """预览这些人在 DAY 上班的导入文件，并记下其间发出的 SELECT。"""
    content = file_bytes([(code, DAY, "工作日", "09:00", "17:00", "100") for code in codes],
                         headers=("工号", "日期", "类型", "班次开始", "班次结束", "效率（%）"))
    trace = []
    conn.set_trace_callback(trace.append)
    try:
        preview = WorkbenchOperatorCalendarFileService(conn).preview_import(content, file_format="csv", mode="upsert")
    finally:
        conn.set_trace_callback(None)
    return preview, [sql for sql in trace if sql.lstrip().upper().startswith("SELECT")]


def test_operator_calendar_bulk_reads_cross_chunks_and_preserve_histories(schema_conn):
    conn = schema_conn
    codes = ["OP" + str(index).zfill(4) for index in range(400)] + ["工:号%"]
    _add_people_working_on_day(conn, codes[:10])
    conn.execute("DELETE FROM OperatorCalendar WHERE operator_id=? AND date=?", (codes[0], DAY))
    conn.commit()
    _, one_chunk_reads = _preview_reading(conn, codes[:10])
    _add_people_working_on_day(conn, codes[10:])
    preview, two_chunk_reads = _preview_reading(conn, codes)
    # 10 人到 401 人只多出主表与身份历史各一个 400 对分块，读取条数不随人数增长。
    assert one_chunk_reads and len(two_chunk_reads) - len(one_chunk_reads) <= 2
    rows = preview.as_dict()["rows"]
    assert [row["result"] for row in rows] == ["new"] + ["unchanged"] * 400
    for index in (0, 1, -1):
        person = WorkbenchOperatorCalendarService(conn, codes[index])
        assert rows[index]["expected"]["state"] == person.day_state(DAY, person.range_states(DAY, DAY))
    assert rows[0]["expected"]["state"]["row"] is None and rows[0]["expected"]["state"]["history"]
    assert rows[-1]["values"]["operator_label"] == "姓名工:号%"
    service = WorkbenchOperatorCalendarFileService(conn)
    with TransactionManager(conn).transaction():
        codes = service.export_codes(None)
        count = service.preview_export(start_date=DAY, end_date=DAY, codes=codes)
    assert count == 400
    with TransactionManager(conn).transaction():
        codes = service.export_codes(None)
        exported = service.export_rows(DAY, DAY, codes=codes)
    assert len(exported) == 400
    assert next(row for row in exported if row["operator_code"] == codes[-1])["operator_label"] == "姓名工:号%"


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
        service.prepare_confirm(preview)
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
    """R4-OD-8：多人各自导入 1 天时只查精确 (operator_code, date) 对：补上这几人在彼此请求日期上的交叉错配行和区间内其余
    日期后，抓回的个人日历行数不变；命中日多次删建的墓碑全部保留。"""
    from data.repositories.workbench_calendar_query_repo import WorkbenchCalendarQueryRepository

    conn = schema_conn
    people = ("OP-A", "OP-B", "工:号%")
    conn.executemany(
        "INSERT INTO Operators(operator_id,name) VALUES (?,?)",
        [("OP-A", "甲"), ("OP-B", "乙"), ("工:号%", "特")],
    )

    def add_rows(pairs):
        conn.executemany(
            "INSERT INTO OperatorCalendar(operator_id,date,day_type,efficiency_bp,allow_normal,allow_urgent,periods_json) "
            "VALUES (?,?,'workday',10000,'yes','yes','[{\"start\":\"09:00\",\"end\":\"17:00\",\"day_offset\":0}]')",
            pairs,
        )
        conn.commit()

    all_days = [f"2026-10-{day:02d}" for day in range(1, 31)] + [f"2026-11-{day:02d}" for day in range(1, 23)]
    requested = [("OP-A", "2026-10-01"), ("OP-B", "2026-10-20"), ("工:号%", "2026-11-22")]
    # 第一档只有导入文件请求的精确对，外加每人一条不落在任何请求日期上的 10-15。
    seeded = requested + [(code, "2026-10-15") for code in people]
    add_rows(seeded)
    # 在命中日造两轮墓碑历史，并在非命中日也造墓碑。
    conn.execute("DELETE FROM OperatorCalendar WHERE operator_id='工:号%' AND date='2026-11-22'")
    conn.execute(
        "INSERT INTO OperatorCalendar(operator_id,date,day_type,efficiency_bp,allow_normal,allow_urgent,periods_json) "
        "VALUES ('工:号%','2026-11-22','holiday',10000,'no','no','[]')"
    )
    conn.execute("DELETE FROM OperatorCalendar WHERE operator_id='工:号%' AND date='2026-11-22'")
    conn.execute("DELETE FROM OperatorCalendar WHERE operator_id='OP-A' AND date='2026-10-15'")
    conn.commit()

    isoformat_calls = []
    real_fetchall = WorkbenchCalendarQueryRepository.fetchall

    from core.services.workbench.resource.calendar_files import operator_files as op_files_mod

    real_read_date = op_files_mod.read_date

    class _OnceIsoDate(date):
        def isoformat(self):
            isoformat_calls.append(super().isoformat())
            return super().isoformat()

    def spy_read_date(raw, key):
        d = real_read_date(raw, key)
        return _OnceIsoDate(d.year, d.month, d.day)

    monkeypatch.setattr(op_files_mod, "read_date", spy_read_date)
    content = file_bytes(
        [
            ("OP-A", "2026-10-01", "工作日", "08:00", "16:00", "100"),
            ("OP-B", "2026-10-20", "假期", "", "", ""),
            ("工:号%", "2026-11-22", "工作日", "09:00", "17:00", "100"),
        ],
        headers=("工号", "日期", "类型", "班次开始", "班次结束", "效率（%）"),
    )

    def preview_fetching():
        """预览这份 3 行导入文件，返回预览结果与其间每条个人日历查询抓回的行数。"""
        fetched = []

        def spy_fetchall(repo, sql, params=()):
            result = real_fetchall(repo, sql, params)
            if "OperatorCalendar" in sql or "operator_calendar" in sql:
                fetched.append(len(result))
            return result

        with monkeypatch.context() as patch:
            patch.setattr(WorkbenchCalendarQueryRepository, "fetchall", spy_fetchall)
            body = WorkbenchOperatorCalendarFileService(conn).preview_import(
                content, file_format="csv", mode="upsert").as_dict()
        assert body["summary"]["rejected"] == 0
        assert [row["result"] for row in body["rows"]] == ["update", "update", "new"]
        return body, fetched

    _, fetched_few_days = preview_fetching()
    # 第二档每人补上彼此请求日期上的 2 条交叉错配行与区间内其余 48 天：只按精确对取回，主表与身份表抓回的行数都不变。
    add_rows([(code, day) for code in people for day in all_days if (code, day) not in seeded])
    body, fetched_all_days = preview_fetching()
    assert sum(fetched_few_days) and fetched_all_days == fetched_few_days
    assert [item["active"] for item in body["rows"][2]["expected"]["state"]["history"]] == [0, 0]
    # R5-OD-6：每个有效日期仅在 _parse_row 调一次 isoformat()。
    assert isoformat_calls == ["2026-10-01", "2026-10-20", "2026-11-22"] * 2
