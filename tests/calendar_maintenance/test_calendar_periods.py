"""生产日历保留午休与跨午夜分段：日历维护按所填时段存储，日历内核读回同样的班次窗。"""

import json
import logging
from datetime import datetime

import pytest

from core.infrastructure.transaction import TransactionManager
from core.models.calendar_periods import PeriodFactsCache, admit_periods
from core.services.workbench.facts.calendar_days import CalendarDayQueries, WindowProjection
from core.services.workbench.facts.calendar_inputs import facts_calendar_encoder
from core.services.workbench.facts.project_frame import ProjectFrame
from core.services.workbench.resource.calendar_admin import CalendarAdmin
from core.services.workbench.resource.calendar_defaults import WorkbenchCalendarDefaultsService
from core.services.workbench.resource.calendars import WorkbenchCalendarService
from core.shared.local_datetime import datetime_to_us

DAY = "2026-10-05"
NOW = datetime(2026, 10, 12, 9)
LUNCH = [{"start": "08:00", "end": "12:00", "day_offset": 0}, {"start": "13:00", "end": "17:00", "day_offset": 0}]
_LOGGER = logging.getLogger(__name__)


def dt(clock, day=DAY):
    return datetime.fromisoformat(day + "T" + clock)


def _stored_work_day(conn, day=DAY):
    """这一天库里的全局日历行（没有就是 None）。"""
    return conn.execute("SELECT * FROM WorkCalendar WHERE date = ?", (day,)).fetchone()


def _stored_operator_day(conn, operator_id="O1", day=DAY):
    """这个人这一天库里的个人日历行（没有就是 None）。"""
    return conn.execute(
        "SELECT * FROM OperatorCalendar WHERE operator_id = ? AND date = ?", (operator_id, day)
    ).fetchone()


def _upsert_work_calendar(conn, date_value: str, periods, **fields):
    """经日历管理侧的领域行装配直接存一天全局日历（默认工作日）：时段先按入口同一规则准入，其余字段是日历领域列。"""
    admin = CalendarAdmin(conn, _LOGGER)
    model = admin.build_work_calendar_from_payload(
        {"date": date_value, "day_type": "workday", "periods_json": admit_periods(periods).periods_json, **fields},
        default_periods=WorkbenchCalendarDefaultsService(conn).snapshot().facts,
    )
    admin.repo.upsert_many([model])
    conn.commit()
    return model


def _projected(conn, start, end, operator_id=None) -> WindowProjection:
    """库里的日历行经日历内核投影到 [start, end)：与日历页、资源页同一个日历上下文编码器（``facts_calendar_encoder``）；
    给了 ``operator_id`` 时投影这个人（个人日历盖过全局日历），否则投影全局日历。"""

    def rows(sql, *params):
        return [dict(row) for row in conn.execute(sql, params)]

    frame = ProjectFrame((), () if operator_id is None else (operator_id,))
    frame.calendar(
        facts_calendar_encoder(
            {
                "defaults": rows("SELECT * FROM WorkbenchCalendarDefaults"),
                "global": rows("SELECT * FROM WorkCalendar"),
                "personal": rows("SELECT * FROM OperatorCalendar"),
                "profiles": [],
                "shift_profiles": [],
                "patterns": [],
                "machines": [],
                "operators": rows("SELECT * FROM Operators"),
                "downtimes": [],
            }
        )
    )
    days = CalendarDayQueries(frame)
    handle = days.projection(
        "global" if operator_id is None else "operator", operator_id, datetime_to_us(start), datetime_to_us(end)
    )
    days.submit(need_pieces=True, need_owned=False)
    return days.decode(frame.run()).projection(handle)


def _effective(conn, day=DAY):
    """这一天的全局日历按日历页同一条读取（读事务里读事实，日历内核取策略日）得到的生效投影。"""
    domain = WorkbenchCalendarService(conn)
    facts, _stamp = domain.read_facts(day, day)
    return domain.day_state(facts, day)["effective"]


def _confirm_range(domain, conn, preview):
    """按生产三段确认全局日历范围预览：读事务外核对并准备写入，写锁内只写。"""
    from core.infrastructure.transaction import TransactionManager

    changes, _stamp = domain.prepare_range_confirm(preview)
    with TransactionManager(conn).transaction(begin_immediate=True):
        return domain.write_range(changes)


def test_lunch_is_neither_capacity_nor_a_work_window(schema_conn):
    _upsert_work_calendar(schema_conn, DAY, LUNCH, efficiency_bp=8000)
    projected = _projected(schema_conn, dt("00:00"), dt("23:59"))
    measures = projected.totals().hours()
    assert measures["available_hours"] == 8 and measures["effective_hours"] == 6.4
    assert [(piece.start_us, piece.end_us) for piece in projected.merged_pieces()] == [
        (datetime_to_us(dt("08:00")), datetime_to_us(dt("12:00"))),
        (datetime_to_us(dt("13:00")), datetime_to_us(dt("17:00"))),
    ]


def test_split_night_uses_explicit_next_day_without_filling_the_break(schema_conn):
    periods = [{"start": "22:00", "end": "01:00", "day_offset": 0}, {"start": "02:00", "end": "06:00", "day_offset": 1}]
    _upsert_work_calendar(schema_conn, DAY, periods)
    next_day = "2026-10-06"
    effective = _effective(schema_conn)
    assert effective["hours"] == 7
    assert effective["windows"] == [
        {"start": DAY + "T22:00:00", "end": next_day + "T01:00:00"},
        {"start": next_day + "T02:00:00", "end": next_day + "T06:00:00"},
    ]
    projected = _projected(schema_conn, dt("20:00"), dt("07:00", next_day))
    assert projected.totals().hours()["available_hours"] == 7
    assert [(piece.start_us, piece.end_us) for piece in projected.merged_pieces()] == [
        (datetime_to_us(dt("22:00")), datetime_to_us(dt("01:00", next_day))),
        (datetime_to_us(dt("02:00", next_day)), datetime_to_us(dt("06:00", next_day))),
    ]


def test_calendar_range_commits_dates_refs_and_follow_up_updates(schema_conn):
    _upsert_work_calendar(schema_conn, "2026-10-12", [{"start": "08:00", "end": "16:00", "day_offset": 0}])
    domain = WorkbenchCalendarService(schema_conn)
    request = {
        "start_date": "2026-10-12",
        "end_date": "2026-10-14",
        "scope": "all",
        "operation": "upsert",
        "fields": {"note": "一起调整"},
    }
    preview = domain.preview(request, now=NOW)
    outcome = _confirm_range(domain, schema_conn, preview)
    assert outcome.result == "committed"
    assert [item["date"] for item in outcome.data["dates"]] == ["2026-10-12", "2026-10-13", "2026-10-14"]
    first_refs = [item["calendar_ref"] for item in outcome.data["dates"]]
    assert all(first_refs) and len(set(first_refs)) == 3
    assert first_refs[0] == preview.days[0]["before"]["calendar_ref"]
    follow_up = _confirm_range(
        domain, schema_conn, domain.preview({**request, "fields": {"note": "再次调整"}}, now=NOW)
    )
    assert follow_up.result == "committed"
    assert follow_up.data["dates"] == outcome.data["dates"]


def test_calendar_range_preserves_confirm_time_facts_and_minute_conflicts(schema_conn):
    import pytest

    from core.errors import ValidationError
    from core.models.calendar_periods import decode_periods
    from core.models.workbench_command import WorkbenchCommandRejected
    from core.services.workbench.resource.calendars import WorkbenchCalendarService

    domain = WorkbenchCalendarService(schema_conn)
    eight_hours = [{"start": "08:00", "end": "16:00", "day_offset": 0}]
    request = {
        "start_date": DAY,
        "end_date": DAY,
        "fields": {"periods": eight_hours},
        "scope": "all",
        "operation": "upsert",
    }
    preview = domain.preview(request, now=NOW)
    _upsert_work_calendar(schema_conn, DAY, [{"start": "08:00", "end": "15:00", "day_offset": 0}])
    with pytest.raises(WorkbenchCommandRejected, match="范围里的日历已经变了"):
        domain.prepare_range_confirm(preview)
    for fields in (
        {"periods": None},
        {
            "periods": [
                {"start": "08:00", "end": "12:00", "day_offset": 0},
                {"start": "11:00", "end": "15:00", "day_offset": 0},
            ]
        },
        {
            "periods": [
                {"start": "08:00", "end": "08:00", "day_offset": 0},
                {"start": "09:00", "end": "10:00", "day_offset": 1},
            ]
        },
    ):
        with pytest.raises(ValidationError) as error:
            domain.preview({**request, "fields": fields}, now=NOW)
        assert error.value.field == "fields.periods"
    saved_day = _stored_work_day(schema_conn, DAY)
    assert saved_day is not None and decode_periods(saved_day["periods_json"]) == [
        {"start": "08:00", "end": "15:00", "day_offset": 0}
    ]


def test_zero_and_full_day_hours_keep_their_windows_through_confirmation(schema_conn):
    from core.models.calendar_periods import decode_period_facts
    from core.services.workbench.resource.calendars import WorkbenchCalendarService

    domain = WorkbenchCalendarService(schema_conn)
    for hours, periods in ((24, [{"start": "08:00", "end": "08:00", "day_offset": 0}]), (0, [])):
        preview = domain.preview(
            {"start_date": DAY, "end_date": DAY, "scope": "all", "operation": "upsert", "fields": {"periods": periods}},
            now=NOW,
        )
        assert preview.days[0]["after"]["effective"]["hours"] == hours
        assert _confirm_range(domain, schema_conn, preview).result == "committed"
        row = _stored_work_day(schema_conn, DAY)
        assert row is not None
        assert decode_period_facts(row["periods_json"]).hours == hours
        effective = _effective(schema_conn)
        assert effective["hours"] == hours and bool(effective["windows"]) == bool(hours)


@pytest.mark.parametrize("personal", [False, True], ids=["global", "personal"])
def test_explicit_periods_replace_stored_periods_and_omitted_periods_keep_them(schema_conn, personal):
    from core.errors import ValidationError
    from core.infrastructure.transaction import TransactionManager
    from core.models.calendar_period_columns import admit_period_columns
    from core.models.calendar_periods import decode_period_facts, decode_periods
    from core.services.workbench.resource.calendars import WorkbenchCalendarService
    from core.services.workbench.resource.operator_calendars import WorkbenchOperatorCalendarService

    initial_periods = '[{"start":"08:00","end":"09:15","day_offset":0}]'
    if personal:
        schema_conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O1','Operator')")
        schema_conn.execute(
            "INSERT INTO OperatorCalendar(operator_id,date,day_type,efficiency_bp,allow_normal,allow_urgent,periods_json) "
            "VALUES ('O1',?,'workday',10000,'yes','yes',?)",
            (DAY, initial_periods),
        )
        schema_conn.commit()
        op_domain = WorkbenchOperatorCalendarService(schema_conn, "O1")
        before = op_domain.day_state(DAY, op_domain.range_states(DAY, DAY))
        proposed = op_domain.proposed_row(
            {"periods": admit_periods(LUNCH)},
            before,
            periods=PeriodFactsCache(),
        )
        assert decode_period_facts(proposed.periods_json).hours == 8
        with TransactionManager(schema_conn).transaction(begin_immediate=True):
            normalized = op_domain.normalize("upsert", {"date": DAY, "fields": {"type": "work", "periods": LUNCH}})
            result = op_domain.apply_checked(
                "upsert", normalized, op_domain.day_state(DAY, op_domain.range_states(DAY, DAY))
            )
    else:
        schema_conn.execute(
            "INSERT INTO WorkCalendar(date,day_type,efficiency_bp,allow_normal,allow_urgent,periods_json) "
            "VALUES (?,'workday',10000,'yes','yes',?)",
            (DAY, initial_periods),
        )
        schema_conn.commit()
        cal_domain = WorkbenchCalendarService(schema_conn)
        preview = cal_domain.preview(
            {"start_date": DAY, "end_date": DAY, "scope": "all", "operation": "upsert", "fields": {"periods": LUNCH}},
            now=NOW,
        )
        assert preview.days[0]["after"]["effective"]["hours"] == 8
        result = _confirm_range(cal_domain, schema_conn, preview)
    assert result.result == "committed"
    row = _stored_operator_day(schema_conn, "O1", DAY) if personal else _stored_work_day(schema_conn, DAY)
    assert row is not None
    assert decode_periods(row["periods_json"]) == LUNCH
    projected = _projected(schema_conn, dt("00:00"), dt("00:00", "2026-10-06"), "O1" if personal else None)
    assert projected.totals().hours()["available_hours"] == 8

    if personal:
        op_domain = WorkbenchOperatorCalendarService(schema_conn, "O1")
        with pytest.raises(ValidationError) as exc_info:
            op_domain.normalize("upsert", {"date": DAY, "fields": {"type": "work", "periods": None}})
        assert exc_info.value.field == "fields.periods"
        with TransactionManager(schema_conn).transaction(begin_immediate=True):
            normalized = op_domain.normalize("upsert", {"date": DAY, "fields": {"type": "work", "note": "仅改备注"}})
            note_only = op_domain.apply_checked(
                "upsert", normalized, op_domain.day_state(DAY, op_domain.range_states(DAY, DAY))
            )
    else:
        cal_domain = WorkbenchCalendarService(schema_conn)
        with pytest.raises(ValidationError) as exc_info:
            cal_domain.preview(
                {
                    "start_date": DAY,
                    "end_date": DAY,
                    "scope": "all",
                    "operation": "upsert",
                    "fields": {"periods": None},
                },
                now=NOW,
            )
        assert exc_info.value.field == "fields.periods"
        preview = cal_domain.preview(
            {"start_date": DAY, "end_date": DAY, "scope": "all", "operation": "upsert", "fields": {"note": "仅改备注"}},
            now=NOW,
        )
        note_only = _confirm_range(cal_domain, schema_conn, preview)
    assert note_only.result == "committed"
    updated = _stored_operator_day(schema_conn, "O1", DAY) if personal else _stored_work_day(schema_conn, DAY)
    assert updated is not None and updated["remark"] == "仅改备注"
    assert decode_periods(updated["periods_json"]) == LUNCH

    with pytest.raises(ValidationError):
        admit_period_columns({"period_count": "²"}, {})
    with pytest.raises(ValidationError) as missing_col:
        admit_period_columns(
            {"period_count": "2", "shift_start": "08:00", "shift_end": "12:00", "period_2_start": "13:00"},
            {"shift_start": 480, "shift_end": 720, "period_2_start": 780},
        )
    assert missing_col.value.field == "period_2_end"


REST_TO_WORK = DAY + " 原来是假期或休息日，改成工作日时请填写工作时段。"


def _holiday_row(conn, personal):
    table_columns = "date,day_type,efficiency_bp,allow_normal,allow_urgent,periods_json"
    if personal:
        conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O1','Operator')")
        conn.execute(
            f"INSERT INTO OperatorCalendar(operator_id,{table_columns}) VALUES ('O1',?,'holiday',10000,'no','no','[]')",
            (DAY,),
        )
    else:
        conn.execute(f"INSERT INTO WorkCalendar({table_columns}) VALUES (?,'holiday',10000,'no','no','[]')", (DAY,))
    conn.commit()


def _apply_upsert(domain, conn, fields, personal):
    from core.infrastructure.transaction import TransactionManager

    normalized = domain.normalize("upsert", {"date": DAY, "fields": fields})
    if personal:
        with TransactionManager(conn).transaction(begin_immediate=True):
            return domain.apply_checked("upsert", normalized, domain.day_state(DAY, domain.range_states(DAY, DAY)))
    facts, _stamp = domain.read_facts(DAY, DAY)
    change = domain.prepare_day("upsert", normalized, facts, domain.day_state(facts, DAY))
    with TransactionManager(conn).transaction(begin_immediate=True):
        return domain.write_day(change)


@pytest.mark.parametrize("personal", [False, True], ids=["global", "personal"])
def test_holiday_switched_to_work_without_periods_is_rejected(schema_conn, personal):
    from core.errors import ValidationError
    from core.models.calendar_periods import encode_periods
    from core.services.workbench.resource.calendars import WorkbenchCalendarService
    from core.services.workbench.resource.operator_calendars import WorkbenchOperatorCalendarService

    _holiday_row(schema_conn, personal)
    domain = WorkbenchOperatorCalendarService(schema_conn, "O1") if personal else WorkbenchCalendarService(schema_conn)
    stored = (
        (lambda: _stored_operator_day(schema_conn, "O1", DAY))
        if personal
        else (lambda: _stored_work_day(schema_conn, DAY))
    )

    with pytest.raises(ValidationError) as rejected:
        _apply_upsert(domain, schema_conn, {"type": "work"}, personal)
    assert rejected.value.field == "fields.periods" and rejected.value.message == REST_TO_WORK
    assert stored()["day_type"] == "holiday"

    # 显式空数组是明确的零工时工作日，不算没填。
    assert _apply_upsert(domain, schema_conn, {"type": "work", "periods": []}, personal).result == "committed"
    zero = stored()
    assert zero["day_type"] == "workday" and zero["periods_json"] == "[]"

    # 已是工作日的行省略时段表示不改。
    assert _apply_upsert(domain, schema_conn, {"type": "work", "note": "只改备注"}, personal).result == "committed"
    assert stored()["periods_json"] == "[]" and stored()["remark"] == "只改备注"

    # 给了时段就按所填保存。
    assert _apply_upsert(domain, schema_conn, {"type": "work", "periods": LUNCH}, personal).result == "committed"
    assert stored()["periods_json"] == encode_periods(LUNCH)


OVERLAPPING = [{"start": "08:00", "end": "12:00", "day_offset": 0}, {"start": "11:00", "end": "15:00", "day_offset": 0}]


@pytest.mark.parametrize(
    "raw",
    ["broken-periods-json", "null", '{"start":"08:00","end":"12:00","day_offset":0}', b"[]", json.dumps(OVERLAPPING)],
    ids=["not_json", "null", "not_list", "blob", "overlapping"],
)
def test_damaged_stored_periods_are_storage_failures_while_the_same_input_stays_an_input_error(schema_conn, raw):
    from core.errors import ValidationError
    from core.models.calendar_periods import decode_periods
    from core.models.content import StoredJsonCorrupt
    from core.services.workbench.resource.calendars import WorkbenchCalendarService

    with pytest.raises(StoredJsonCorrupt) as stored:
        decode_periods(raw)
    assert (stored.value.code, stored.value.status) == ("storage_failure", 500)
    schema_conn.execute(
        "INSERT INTO WorkCalendar(date,day_type,efficiency_bp,allow_normal,allow_urgent,periods_json) "
        "VALUES (?,'workday',10000,'yes','yes',?)",
        (DAY, raw),
    )
    schema_conn.commit()
    domain = WorkbenchCalendarService(schema_conn)
    request = {"start_date": DAY, "end_date": DAY, "scope": "all", "operation": "upsert"}
    with pytest.raises(StoredJsonCorrupt):
        domain.preview({**request, "fields": {"note": "只改备注"}}, now=NOW)
    with pytest.raises(ValidationError) as typed:
        domain.preview({**request, "fields": {"periods": OVERLAPPING}}, now=NOW)
    assert typed.value.field == "fields.periods"


def test_global_range_rejects_holiday_turned_work_but_fresh_dates_take_defaults(schema_conn):
    from core.errors import ValidationError
    from core.services.workbench.resource.calendars import WorkbenchCalendarService

    _holiday_row(schema_conn, False)
    domain = WorkbenchCalendarService(schema_conn)
    work_only = {"scope": "all", "operation": "upsert", "fields": {"type": "work"}}
    with pytest.raises(ValidationError) as rejected:
        domain.preview({**work_only, "start_date": DAY, "end_date": "2026-10-06"}, now=NOW)
    assert rejected.value.field == "fields.periods" and rejected.value.message == REST_TO_WORK

    # 从未存过的日期只改类型：取当前默认时段。
    preview = domain.preview({**work_only, "start_date": "2026-10-06", "end_date": "2026-10-06"}, now=NOW)
    default_entry = WorkbenchCalendarDefaultsService(schema_conn).snapshot().facts
    assert preview.days[0]["after"]["row"]["periods_json"] == default_entry.periods_json
    assert preview.days[0]["after"]["effective"]["hours"] == default_entry.hours
    assert _confirm_range(domain, schema_conn, preview).result == "committed"

    # 范围里显式给空数组：假期也可明确改成零工时工作日。
    explicit = domain.preview(
        {
            "scope": "all",
            "operation": "upsert",
            "start_date": DAY,
            "end_date": DAY,
            "fields": {"type": "work", "periods": []},
        },
        now=NOW,
    )
    assert explicit.days[0]["after"]["row"]["day_type"] == "workday"
    assert (
        explicit.days[0]["after"]["row"]["periods_json"] == "[]"
        and explicit.days[0]["after"]["effective"]["hours"] == 0.0
    )


def test_zero_period_day_window_is_midnight_whatever_day_type_wrote_it(schema_conn):
    domain = WorkbenchCalendarService(schema_conn)
    for day, day_type in ((DAY, "workday"), ("2026-10-06", "holiday")):
        _upsert_work_calendar(schema_conn, day, [], day_type=day_type, efficiency_bp=10000)
        expected = day + "T00:00:00"
        facts, _stamp = domain.read_facts(day, day)
        effective = domain.day_state(facts, day)["effective"]
        assert (effective["window_start"], effective["window_end"], effective["windows"]) == (expected, expected, [])


def test_month_total_gives_a_month_end_night_tail_to_the_next_month_first_shift(schema_conn):
    """月末夜班跨进次月 1 日、与次月 1 日的班次重叠的部分归次月，月合计只算归属本月的工时；逐日时长仍按当日配置。"""
    _upsert_work_calendar(schema_conn, "2026-10-31", [{"start": "20:00", "end": "02:00", "day_offset": 0}])
    _upsert_work_calendar(schema_conn, "2026-11-01", [{"start": "01:00", "end": "09:00", "day_offset": 0}])
    domain = WorkbenchCalendarService(schema_conn)
    with TransactionManager(schema_conn).transaction():
        reading = domain.month_reading(2026, 10)
    month = domain.month(reading, as_of=NOW)
    last = month["days"][-1]
    assert last["date"] == "2026-10-31" and last["effective"]["hours"] == 6
    assert (last["effective"]["window_start"], last["effective"]["window_end"]) == (
        "2026-10-31T20:00:00",
        "2026-11-01T02:00:00",
    )
    # 十月 22 个周一至周五按默认 440 分钟；10-31（周六）20:00 起归本月到次月 1 日 01:00，共 5 小时。
    assert month["stats"]["effective_hours"] == (22 * 440 + 300) / 60
    assert month["stats"]["work_days"] == 23


def test_month_total_reads_the_next_month_first_row_loudly(schema_conn):
    from core.models.content import StoredJsonCorrupt

    schema_conn.execute(
        "INSERT INTO WorkCalendar(date,day_type,efficiency_bp,allow_normal,allow_urgent,periods_json) "
        "VALUES ('2026-11-01','workday',10000,'yes','yes','broken-periods-json')"
    )
    schema_conn.commit()
    domain = WorkbenchCalendarService(schema_conn)
    with TransactionManager(schema_conn).transaction():
        reading = domain.month_reading(2026, 10)
    with pytest.raises(StoredJsonCorrupt):
        domain.month(reading, as_of=NOW)


def test_range_preview_after_matches_confirmation_and_delete_returns_to_the_domain_default(schema_conn):
    _upsert_work_calendar(schema_conn, DAY, LUNCH, efficiency_bp=8000)
    _upsert_work_calendar(schema_conn, "2026-10-10", LUNCH)
    domain = WorkbenchCalendarService(schema_conn)
    request = {"start_date": DAY, "end_date": "2026-10-11", "scope": "all", "operation": "delete", "fields": {}}
    preview = domain.preview(request, now=NOW)
    days = {item["date"]: item for item in preview.days}
    workday, weekend, untouched = days[DAY], days["2026-10-10"], days["2026-10-06"]
    assert workday["before"]["effective"]["effective_hours"] == 6.4
    assert workday["after"]["row"] is None and workday["after"]["effective"]["hours"] == 440 / 60
    assert workday["after"]["effective"]["efficiency"] == 1.0
    assert weekend["before"]["effective"]["is_working"] is True
    assert weekend["after"]["effective"]["day_type"] == "weekend" and weekend["after"]["effective"]["is_rest"] is True
    assert untouched["after"]["effective"] == untouched["before"]["effective"]
    assert _confirm_range(domain, schema_conn, preview).result == "committed"
    assert _stored_work_day(schema_conn, DAY) is None and _stored_work_day(schema_conn, "2026-10-10") is None


def test_range_preview_longer_than_one_frame_reads_every_day_in_bounded_frames(schema_conn, monkeypatch):
    """预览范围可以超过一个日历帧的视界：写入前与写入后的策略日都按不超过 3660 天一帧取回，帧与帧相接处不丢日、不错日。"""
    from datetime import timedelta

    from core.models.workbench_load_limits import MAX_CALENDAR_DATES

    first = datetime(2026, 1, 5).date()
    last = first + timedelta(days=MAX_CALENDAR_DATES + 9)
    frame_end, frame_start = first + timedelta(days=MAX_CALENDAR_DATES - 1), first + timedelta(days=MAX_CALENDAR_DATES)
    stored = (first, frame_end, frame_start, last)
    for day in stored:
        _upsert_work_calendar(schema_conn, day.isoformat(), LUNCH, efficiency_bp=8000)
    frames = []
    run = ProjectFrame.run
    monkeypatch.setattr(ProjectFrame, "run", lambda frame: frames.append(frame) or run(frame))
    domain = WorkbenchCalendarService(schema_conn)
    preview = domain.preview(
        {
            "start_date": first.isoformat(),
            "end_date": last.isoformat(),
            "scope": "all",
            "operation": "delete",
            "fields": {},
        },
        now=NOW,
    )
    assert len(frames) == 4
    days = {item["date"]: item for item in preview.days}
    assert len(days) == MAX_CALENDAR_DATES + 10
    for day in stored:
        before, after = days[day.isoformat()]["before"], days[day.isoformat()]["after"]
        assert before["effective"]["effective_hours"] == 6.4 and before["effective"]["day_type"] == "workday"
        assert after["row"] is None
        assert after["effective"]["day_type"] == ("weekend" if day.weekday() >= 5 else "workday")
        assert after["effective"]["hours"] == (0 if day.weekday() >= 5 else 440 / 60)
    for day in (frame_end - timedelta(days=1), frame_start + timedelta(days=1)):
        item = days[day.isoformat()]
        assert item["before"]["effective"] == item["after"]["effective"]
        assert item["before"]["effective"]["window_start"].startswith(day.isoformat())
        assert item["before"]["effective"]["day_type"] == ("weekend" if day.weekday() >= 5 else "workday")


def test_calendar_preview_projection_isolates_retained_preview_and_defaults_compare_facts(schema_conn):
    from copy import deepcopy

    from core.infrastructure.transaction import TransactionManager
    from core.services.workbench.resource.calendar_defaults import WorkbenchCalendarDefaultsService
    from core.services.workbench.resource.calendars import WorkbenchCalendarService
    from web.routes.workbench.calendars_projection import calendar_preview

    _upsert_work_calendar(schema_conn, DAY, LUNCH, remark="初始备注")
    domain = WorkbenchCalendarService(schema_conn)

    # 1) 带 periods 的范围预览：原地篡改公开返回字典的全部嵌套容器，绝不污染内存保留的 CalendarRangePreview。
    preview_with_periods = domain.preview(
        {
            "start_date": DAY,
            "end_date": DAY,
            "scope": "all",
            "operation": "upsert",
            "fields": {"periods": [{"start": "09:00", "end": "17:00", "day_offset": 0}], "note": "新备注"},
        },
        now=NOW,
    )
    first_public = calendar_preview(preview_with_periods)
    expected_public = deepcopy(first_public)

    first_public["request"]["start_date"] = "1999-01-01"
    first_public["request"]["fields"]["note"] = "篡改请求备注"
    first_public["request"]["fields"]["periods"][0]["start"] = "00:00"
    first_public["dates"].append("2099-12-31")
    for side in ("before", "after"):
        day_side = first_public["days"][0][side]
        day_side["fields"]["periods"][0]["start"] = "01:00"
        day_side["effective"]["periods"][0]["start"] = "02:00"
        day_side["effective"]["windows"][0]["start"] = "1999-01-01T00:00:00"
        day_side["default_periods"][0]["start"] = "03:00"

    assert calendar_preview(preview_with_periods) == expected_public
    assert _confirm_range(domain, schema_conn, preview_with_periods).result == "committed"

    # 2) 无 periods 的范围预览：公开返回字典与保留的 request/prepared 独立隔离，篡改公开返回不污染确认写库值。
    note_preview = domain.preview(
        {"start_date": DAY, "end_date": DAY, "scope": "all", "operation": "upsert", "fields": {"note": "仅改备注"}},
        now=NOW,
    )
    assert note_preview.prepared.upserts[0].remark == "仅改备注"
    note_public = calendar_preview(note_preview)
    note_public["request"]["fields"]["note"] = "外部篡改备注"
    assert note_preview.request["fields"]["note"] == "仅改备注"
    assert note_preview.prepared.upserts[0].remark == "仅改备注"
    assert _confirm_range(domain, schema_conn, note_preview).result == "committed"
    saved = _stored_work_day(schema_conn, DAY)
    assert saved is not None and saved["remark"] == "仅改备注"

    # 3) 默认工作时间：snapshot() 交出定型 PeriodFacts，apply_checked 直接比对 PeriodFacts.periods。
    defaults_svc = WorkbenchCalendarDefaultsService(schema_conn)
    with TransactionManager(schema_conn).transaction(begin_immediate=True):
        snap0 = defaults_svc.snapshot()
        same_admitted = defaults_svc.normalize({"periods": snap0.facts.period_dicts()})
        same_admitted.command_input["periods"].clear()
        assert defaults_svc.apply_checked(same_admitted, snap0).result == "unchanged"
        changed_admitted = defaults_svc.normalize({"periods": LUNCH})
        assert defaults_svc.apply_checked(changed_admitted, snap0).result == "committed"
        snap1 = defaults_svc.snapshot()
        assert snap1.facts.periods == changed_admitted.facts.periods


def test_calendar_range_confirm_reuses_prepared_days_without_calling_solver_and_rejects_default_drift(
    schema_conn, monkeypatch
):
    from core.models.workbench_command import WorkbenchCommandRejected

    _upsert_work_calendar(schema_conn, DAY, LUNCH, remark="原备注")
    domain = WorkbenchCalendarService(schema_conn)
    preview = domain.preview(
        {
            "start_date": DAY,
            "end_date": "2026-10-06",
            "scope": "all",
            "operation": "upsert",
            "fields": {"note": "确认复用"},
        },
        now=NOW,
    )
    retained = preview.for_retention()
    assert retained.days == [] and retained.dates == [DAY, "2026-10-06"]

    # 确认侧核对存储态与默认时段后直接复用预检 PreparedDays，不再调用 Go 日历内核。
    solver_calls = []
    monkeypatch.setattr(ProjectFrame, "run", lambda frame: solver_calls.append(frame))
    outcome = _confirm_range(domain, schema_conn, retained)
    assert solver_calls == []
    assert outcome.result == "committed"
    assert [item["date"] for item in outcome.data["dates"]] == [DAY, "2026-10-06"]
    assert _stored_work_day(schema_conn, DAY)["remark"] == "确认复用"
    assert _stored_work_day(schema_conn, "2026-10-06")["remark"] == "确认复用"

    # 预检后默认时段变动，确认必须报 snapshot_stale，不静默复用旧默认时段构造的行。
    monkeypatch.undo()
    default_preview = domain.preview(
        {
            "start_date": "2026-10-07",
            "end_date": "2026-10-07",
            "scope": "all",
            "operation": "upsert",
            "fields": {"note": "走默认时段"},
        },
        now=NOW,
    )
    defaults_svc = WorkbenchCalendarDefaultsService(schema_conn)
    with TransactionManager(schema_conn).transaction(begin_immediate=True):
        snap = defaults_svc.snapshot()
        defaults_svc.apply_checked(
            defaults_svc.normalize({"periods": [{"start": "09:00", "end": "17:00", "day_offset": 0}]}),
            snap,
        )
    with pytest.raises(WorkbenchCommandRejected) as stale:
        domain.prepare_range_confirm(default_preview.for_retention())
    assert stale.value.code == "snapshot_stale"


def test_calendar_range_empty_dates_skips_db_and_solver(schema_conn, monkeypatch):
    domain = WorkbenchCalendarService(schema_conn)
    db_calls = []
    solver_calls = []
    monkeypatch.setattr(domain, "read_range", lambda *args, **kwargs: db_calls.append((args, kwargs)))
    monkeypatch.setattr(ProjectFrame, "run", lambda frame: solver_calls.append(frame))
    # 2026-10-07（周三）至 2026-10-09（周五）选仅周末，命中 0 天。
    preview = domain.preview(
        {
            "start_date": "2026-10-07",
            "end_date": "2026-10-09",
            "scope": "weekend",
            "operation": "upsert",
            "fields": {"note": "空选区"},
        },
        now=NOW,
    )
    assert preview.dates == [] and preview.days == []
    assert db_calls == [] and solver_calls == []
    outcome = _confirm_range(domain, schema_conn, preview.for_retention())
    assert outcome.result == "unchanged" and outcome.data == {"dates": []}
    assert db_calls == [] and solver_calls == []
