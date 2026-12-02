"""生产日历保留午休与跨午夜分段。"""

import json
from datetime import date, datetime

import pytest

from core.models.calendar import OperatorCalendar, WorkCalendar
from core.models.calendar_periods import admit_periods
from core.services.capacity.plan_calendar_windows import available_intervals, policy_projection
from core.services.scheduler.calendar.admin import CalendarAdmin
from core.services.scheduler.calendar.engine import CalendarEngine
from core.services.workbench.facts.calendar_inputs import (
    calendar_inputs_from_capture,
    calendar_inputs_from_facts,
)
from core.services.workbench.facts.production_capture import ProductionFactsCapture
from tests._support.calendar_normalization import work_calendar_normalization_context

DAY = "2026-10-05"
NOW = datetime(2026, 10, 12, 9)
LUNCH = [{"start": "08:00", "end": "12:00", "day_offset": 0},
         {"start": "13:00", "end": "17:00", "day_offset": 0}]


def dt(clock, day=DAY):
    return datetime.fromisoformat(day + "T" + clock)


def _stored_work_day(conn, day=DAY):
    row = conn.execute(
        "SELECT date, day_type, efficiency, allow_normal, allow_urgent, remark, periods_json "
        "FROM WorkCalendar WHERE date = ?",
        (day,),
    ).fetchone()
    return WorkCalendar.from_row(row) if row else None


def _stored_operator_day(conn, operator_id="O1", day=DAY):
    row = conn.execute(
        "SELECT operator_id, date, day_type, efficiency, allow_normal, allow_urgent, remark, periods_json "
        "FROM OperatorCalendar WHERE operator_id = ? AND date = ?",
        (operator_id, day),
    ).fetchone()
    return OperatorCalendar.from_row(row) if row else None


def _upsert_work_calendar(admin: CalendarAdmin, date_value: str, **kwargs):
    context = kwargs.pop("context", None) or work_calendar_normalization_context(admin.conn)
    model = admin.build_work_calendar_from_payload({"date": date_value, **kwargs}, context=context)
    admin.repo.upsert_many([model])
    admin.conn.commit()
    return model


def test_lunch_is_neither_processing_nor_capacity_and_native_slot_stops_at_noon(schema_conn):
    admin = CalendarAdmin(schema_conn)
    _upsert_work_calendar(admin, DAY, periods=LUNCH, efficiency=.8)
    cal = CalendarEngine(calendar_inputs_from_capture(ProductionFactsCapture(schema_conn), operator_ids=()))
    factory = {"priority": "normal", "operator_id": None}
    assert cal.add_effective_hours(dt("11:00"), 1.6, **factory) == dt("14:00")
    assert cal.adjust_to_working_time(dt("12:15"), **factory) == dt("13:00")
    assert cal.working_hours_between(dt("08:00"), dt("17:00"), **factory) == 8
    assert cal.certified_slot_window(dt("11:00"), **factory) == (dt("08:00"), dt("12:00"))
    assert cal.certified_slot_window(dt("12:30"), **factory) is None
    row = _stored_work_day(schema_conn, DAY)
    assert row is not None
    engine = CalendarEngine(
        calendar_inputs_from_facts(
            {
                "defaults": [],
                "global": [row.to_dict()],
                "personal": [],
                "profiles": [],
                "shift_profiles": [],
                "patterns": [],
            }
        )
    )
    projected = policy_projection(engine, date.fromisoformat(DAY), date.fromisoformat(DAY), dt("00:00"), dt("23:59"))
    assert projected["available_hours"] == 8 and projected["effective_hours"] == 6.4
    assert len(projected["windows"]) == 2
    assert available_intervals(projected) == [(dt("08:00"), dt("12:00")), (dt("13:00"), dt("17:00"))]


def test_split_night_uses_explicit_next_day_without_filling_the_break(schema_conn):
    admin = CalendarAdmin(schema_conn)
    periods = [{"start": "22:00", "end": "01:00", "day_offset": 0},
               {"start": "02:00", "end": "06:00", "day_offset": 1}]
    _upsert_work_calendar(admin, DAY, periods=periods)
    cal = CalendarEngine(calendar_inputs_from_capture(ProductionFactsCapture(schema_conn), operator_ids=()))
    start, end = dt("23:00"), dt("04:00", "2026-10-06")
    factory = {"priority": "normal", "operator_id": None}
    assert cal.add_effective_hours(start, 4, **factory) == end
    assert cal.working_hours_between(start, end, **factory) == 4
    assert cal.adjust_to_working_time(dt("01:30", "2026-10-06"), **factory) == dt("02:00", "2026-10-06")


def test_calendar_range_builds_once_per_day_and_only_reads_new_receipt_refs(schema_conn, monkeypatch):
    from core.infrastructure.transaction import TransactionManager
    from core.models.calendar import WorkCalendar
    from core.services.workbench.resource.calendars import WorkbenchCalendarService

    _upsert_work_calendar(
        CalendarAdmin(schema_conn),
        "2026-10-12",
        periods=[{"start": "08:00", "end": "16:00", "day_offset": 0}],
    )
    domain = WorkbenchCalendarService(schema_conn)
    built, persisted, ref_reads = [], [], []
    build = domain._admin.build_work_calendar_from_payload
    save = domain._admin.repo.upsert_many
    refs = domain._query.created_refs

    def counted_build(*args, **kwargs):
        model = build(*args, **kwargs)
        built.append(model)
        return model

    def save_models(models):
        models = list(models)
        assert all(isinstance(model, WorkCalendar) for model in models)
        persisted.extend(models)
        return save(models)

    def read_refs(kind, keys):
        keys = list(keys)
        ref_reads.append((kind, keys))
        return refs(kind, keys)

    def no_snapshot(*args):
        raise AssertionError("Prepared batch writes must not re-read day snapshots")

    monkeypatch.setattr(domain._admin, "build_work_calendar_from_payload", counted_build)
    monkeypatch.setattr(domain._admin.repo, "upsert_many", save_models)
    monkeypatch.setattr(domain._query, "created_refs", read_refs)
    monkeypatch.setattr(domain, "snapshot", no_snapshot)
    request = {"start_date": "2026-10-12", "end_date": "2026-10-14", "scope": "all",
               "operation": "upsert", "fields": {"note": "一起调整"}}
    preview = domain.preview(request, now=NOW)
    assert len(built) == 3
    with TransactionManager(schema_conn).transaction(begin_immediate=True):
        outcome = domain.confirm(preview)
    assert len(built) == 6 and all(left is right for left, right in zip(persisted, built[3:]))
    assert ref_reads == [("calendar", ["2026-10-13", "2026-10-14"])]
    assert outcome.result == "committed" and all(item["calendar_ref"] for item in outcome.data["dates"])
    preview = domain.preview({**request, "fields": {"note": "再次调整"}}, now=NOW)
    with TransactionManager(schema_conn).transaction(begin_immediate=True):
        domain.confirm(preview)
    assert len(ref_reads) == 1


def test_calendar_range_preserves_lock_time_facts_and_minute_conflicts(schema_conn):
    import pytest

    from core.errors import ValidationError
    from core.infrastructure.transaction import TransactionManager
    from core.models.calendar_periods import decode_periods
    from core.models.workbench_command import WorkbenchCommandRejected
    from core.services.workbench.resource.calendars import WorkbenchCalendarService

    domain = WorkbenchCalendarService(schema_conn)
    eight_hours = [{"start": "08:00", "end": "16:00", "day_offset": 0}]
    request = {"start_date": DAY, "end_date": DAY, "fields": {"periods": eight_hours}, "scope": "all", "operation": "upsert"}
    preview = domain.preview(request, now=NOW)
    _upsert_work_calendar(
        CalendarAdmin(schema_conn),
        DAY,
        periods=[{"start": "08:00", "end": "15:00", "day_offset": 0}],
    )
    with TransactionManager(schema_conn).transaction(begin_immediate=True):
        with pytest.raises(WorkbenchCommandRejected, match="范围里的日历已经变了"):
            domain.confirm(preview)
    for fields in (
        {"periods": None},
        {"periods": [{"start": "08:00", "end": "12:00", "day_offset": 0},
                     {"start": "11:00", "end": "15:00", "day_offset": 0}]},
        {"periods": [{"start": "08:00", "end": "08:00", "day_offset": 0},
                     {"start": "09:00", "end": "10:00", "day_offset": 1}]},
    ):
        with pytest.raises(ValidationError) as error:
            domain.preview({**request, "fields": fields}, now=NOW)
        assert error.value.field == "fields.periods"
    saved_day = _stored_work_day(schema_conn, DAY)
    assert saved_day is not None and decode_periods(saved_day.periods_json) == [{"start": "08:00", "end": "15:00", "day_offset": 0}]


def test_zero_and_full_day_hours_keep_their_windows_through_confirmation(schema_conn):
    from core.infrastructure.transaction import TransactionManager
    from core.models.calendar_periods import decode_period_facts
    from core.services.workbench.resource.calendars import WorkbenchCalendarService

    domain = WorkbenchCalendarService(schema_conn)
    for hours, periods in ((24, [{"start": "08:00", "end": "08:00", "day_offset": 0}]), (0, [])):
        preview = domain.preview({"start_date": DAY, "end_date": DAY, "scope": "all",
                                  "operation": "upsert", "fields": {"periods": periods}}, now=NOW)
        assert preview.days[0]["after"]["effective"]["hours"] == hours
        with TransactionManager(schema_conn).transaction(begin_immediate=True):
            result = domain.confirm(preview)
        assert result.result == "committed"
        row = _stored_work_day(schema_conn, DAY)
        assert row is not None
        assert decode_period_facts(row.periods_json).hours == hours
        policy = CalendarEngine(calendar_inputs_from_capture(ProductionFactsCapture(schema_conn), operator_ids=()))._policy_for_date(DAY)
        assert policy.hours == hours and bool(policy.work_windows()) == bool(hours)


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
            "INSERT INTO OperatorCalendar(operator_id,date,day_type,efficiency,allow_normal,allow_urgent,periods_json) "
            "VALUES ('O1',?,'workday',1,'yes','yes',?)",
            (DAY, initial_periods),
        )
        schema_conn.commit()
        op_domain = WorkbenchOperatorCalendarService(schema_conn, "O1")
        before = op_domain.day_state(DAY, op_domain.range_states(DAY, DAY))
        proposed = op_domain.proposed_row(
            {"periods": admit_periods(LUNCH)},
            before,
            context=op_domain._normalization_context(),
            projection=op_domain._base_engine(),
        )
        assert decode_period_facts(proposed.periods_json).hours == 8
        with TransactionManager(schema_conn).transaction(begin_immediate=True):
            normalized = op_domain.normalize("upsert", {"date": DAY, "fields": {"type": "work", "periods": LUNCH}})
            result = op_domain.apply_checked("upsert", normalized, op_domain.day_state(DAY, op_domain.range_states(DAY, DAY)))
    else:
        schema_conn.execute(
            "INSERT INTO WorkCalendar(date,day_type,efficiency,allow_normal,allow_urgent,periods_json) "
            "VALUES (?,'workday',1,'yes','yes',?)",
            (DAY, initial_periods),
        )
        schema_conn.commit()
        cal_domain = WorkbenchCalendarService(schema_conn)
        preview = cal_domain.preview({"start_date": DAY, "end_date": DAY, "scope": "all",
                                      "operation": "upsert", "fields": {"periods": LUNCH}}, now=NOW)
        assert preview.days[0]["after"]["effective"]["hours"] == 8
        with TransactionManager(schema_conn).transaction(begin_immediate=True):
            result = cal_domain.confirm(preview)
    assert result.result == "committed"
    row = _stored_operator_day(schema_conn, "O1", DAY) if personal else _stored_work_day(schema_conn, DAY)
    assert row is not None
    assert decode_periods(row.periods_json) == LUNCH
    assert CalendarEngine(
        calendar_inputs_from_capture(ProductionFactsCapture(schema_conn), operator_ids=("O1",) if personal else ())
    )._policy_for_date(DAY, "O1" if personal else None).hours == 8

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
            cal_domain.preview({"start_date": DAY, "end_date": DAY, "scope": "all",
                                "operation": "upsert", "fields": {"periods": None}}, now=NOW)
        assert exc_info.value.field == "fields.periods"
        preview = cal_domain.preview({"start_date": DAY, "end_date": DAY, "scope": "all",
                                      "operation": "upsert", "fields": {"note": "仅改备注"}}, now=NOW)
        with TransactionManager(schema_conn).transaction(begin_immediate=True):
            note_only = cal_domain.confirm(preview)
    assert note_only.result == "committed"
    updated = _stored_operator_day(schema_conn, "O1", DAY) if personal else _stored_work_day(schema_conn, DAY)
    assert updated is not None and updated.remark == "仅改备注"
    assert decode_periods(updated.periods_json) == LUNCH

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
    table_columns = "date,day_type,efficiency,allow_normal,allow_urgent,periods_json"
    if personal:
        conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O1','Operator')")
        conn.execute(f"INSERT INTO OperatorCalendar(operator_id,{table_columns}) VALUES ('O1',?,'holiday',1,'no','no','[]')", (DAY,))
    else:
        conn.execute(f"INSERT INTO WorkCalendar({table_columns}) VALUES (?,'holiday',1,'no','no','[]')", (DAY,))
    conn.commit()


def _apply_upsert(domain, conn, fields, personal):
    from core.infrastructure.transaction import TransactionManager

    with TransactionManager(conn).transaction(begin_immediate=True):
        normalized = domain.normalize("upsert", {"date": DAY, "fields": fields})
        before = domain.day_state(DAY, domain.range_states(DAY, DAY)) if personal else domain.snapshot(DAY)
        return domain.apply_checked("upsert", normalized, before)


@pytest.mark.parametrize("personal", [False, True], ids=["global", "personal"])
def test_holiday_switched_to_work_without_periods_is_rejected(schema_conn, personal):
    from core.errors import ValidationError
    from core.models.calendar_periods import encode_periods
    from core.services.workbench.resource.calendars import WorkbenchCalendarService
    from core.services.workbench.resource.operator_calendars import WorkbenchOperatorCalendarService

    _holiday_row(schema_conn, personal)
    domain = WorkbenchOperatorCalendarService(schema_conn, "O1") if personal else WorkbenchCalendarService(schema_conn)
    stored = (lambda: _stored_operator_day(schema_conn, "O1", DAY)) if personal else (
        lambda: _stored_work_day(schema_conn, DAY))

    with pytest.raises(ValidationError) as rejected:
        _apply_upsert(domain, schema_conn, {"type": "work"}, personal)
    assert rejected.value.field == "fields.periods" and rejected.value.message == REST_TO_WORK
    assert stored().day_type == "holiday"

    # 显式空数组是明确的零工时工作日，不算没填。
    assert _apply_upsert(domain, schema_conn, {"type": "work", "periods": []}, personal).result == "committed"
    zero = stored()
    assert zero.day_type == "workday" and zero.periods_json == "[]"

    # 已是工作日的行省略时段表示不改。
    assert _apply_upsert(domain, schema_conn, {"type": "work", "note": "只改备注"}, personal).result == "committed"
    assert stored().periods_json == "[]" and stored().remark == "只改备注"

    # 给了时段就按所填保存。
    assert _apply_upsert(domain, schema_conn, {"type": "work", "periods": LUNCH}, personal).result == "committed"
    assert stored().periods_json == encode_periods(LUNCH)


OVERLAPPING = [{"start": "08:00", "end": "12:00", "day_offset": 0}, {"start": "11:00", "end": "15:00", "day_offset": 0}]


@pytest.mark.parametrize("raw", ["broken-periods-json", "null", '{"start":"08:00","end":"12:00","day_offset":0}',
                                 b"[]", json.dumps(OVERLAPPING)],
                         ids=["not_json", "null", "not_list", "blob", "overlapping"])
def test_damaged_stored_periods_are_storage_failures_while_the_same_input_stays_an_input_error(schema_conn, raw):
    from core.errors import ValidationError
    from core.models.calendar_periods import decode_periods
    from core.models.content import StoredJsonCorrupt
    from core.services.workbench.resource.calendars import WorkbenchCalendarService

    with pytest.raises(StoredJsonCorrupt) as stored:
        decode_periods(raw)
    assert (stored.value.code, stored.value.status) == ("storage_failure", 500)
    schema_conn.execute("INSERT INTO WorkCalendar(date,day_type,efficiency,allow_normal,allow_urgent,periods_json) "
                        "VALUES (?,'workday',1,'yes','yes',?)", (DAY, raw))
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
    from core.infrastructure.transaction import TransactionManager
    from core.services.workbench.resource.calendars import WorkbenchCalendarService

    _holiday_row(schema_conn, False)
    domain = WorkbenchCalendarService(schema_conn)
    work_only = {"scope": "all", "operation": "upsert", "fields": {"type": "work"}}
    with pytest.raises(ValidationError) as rejected:
        domain.preview({**work_only, "start_date": DAY, "end_date": "2026-10-06"}, now=NOW)
    assert rejected.value.field == "fields.periods" and rejected.value.message == REST_TO_WORK

    # 从未存过的日期只改类型：取当前默认时段。
    preview = domain.preview({**work_only, "start_date": "2026-10-06", "end_date": "2026-10-06"}, now=NOW)
    default_entry = domain._base_engine().default_period_entry()
    assert preview.days[0]["after"]["row"]["periods_json"] == default_entry.periods_json
    assert preview.days[0]["after"]["effective"]["hours"] == default_entry.hours
    with TransactionManager(schema_conn).transaction(begin_immediate=True):
        assert domain.confirm(preview).result == "committed"

    # 范围里显式给空数组：假期也可明确改成零工时工作日。
    explicit = domain.preview({"scope": "all", "operation": "upsert", "start_date": DAY, "end_date": DAY,
                               "fields": {"type": "work", "periods": []}}, now=NOW)
    assert explicit.days[0]["after"]["row"]["day_type"] == "workday"
    assert explicit.days[0]["after"]["row"]["periods_json"] == "[]" and explicit.days[0]["after"]["effective"]["hours"] == 0.0


def test_zero_period_day_window_is_midnight_whatever_path_wrote_it(schema_conn):
    from core.services.workbench.resource.calendar_reading import effective_calendar_day

    admin = CalendarAdmin(schema_conn)
    context = work_calendar_normalization_context(schema_conn)
    for day, day_type in ((DAY, "workday"), ("2026-10-06", "holiday")):
        _upsert_work_calendar(admin, day, day_type=day_type, periods=[], efficiency=1, context=context)
        expected = day + "T00:00:00"
        cal = CalendarEngine(calendar_inputs_from_capture(ProductionFactsCapture(schema_conn), operator_ids=()))
        policy = cal._policy_for_date(day)
        assert policy.work_windows() == () and policy.work_window() == (dt("00:00:00", day), dt("00:00:00", day))
        effective = effective_calendar_day(day, _stored_work_day(schema_conn, day),
                                           projection=cal.with_global_rows({}))
        assert (effective["window_start"], effective["window_end"], effective["windows"]) == (expected, expected, [])


def test_projection_family_shares_period_memo_and_isolates_child_date_overrides(monkeypatch):
    from core.models import calendar_periods
    from core.models.calendar_periods import encode_periods
    from core.services.scheduler.calendar.engine import CalendarEngine
    from core.services.workbench.resource.calendar_reading import (
        effective_calendar_day,
        month_stats,
    )

    decoded_calls = []
    real_decode = calendar_periods.decode_periods_with_bounds

    def counted_decode(raw: str):
        decoded_calls.append(raw)
        return real_decode(raw)

    monkeypatch.setattr(calendar_periods, "decode_periods_with_bounds", counted_decode)

    lunch_json = encode_periods(LUNCH)
    late_periods = [{"start": "10:00", "end": "18:00", "day_offset": 0}]
    late_json = encode_periods(late_periods)
    night_tail_periods = [{"start": "20:00", "end": "02:00", "day_offset": 0}]
    night_tail_json = encode_periods(night_tail_periods)

    base_rows = {
        DAY: {
            "date": DAY,
            "day_type": "workday",
            "periods_json": lunch_json,
            "efficiency": 1.0,
            "allow_normal": "yes",
            "allow_urgent": "yes",
            "remark": None,
        },
        "2026-10-31": {
            "date": "2026-10-31",
            "day_type": "workday",
            "periods_json": night_tail_json,
            "efficiency": 1.0,
            "allow_normal": "yes",
            "allow_urgent": "yes",
            "remark": None,
        },
        "2026-11-01": {
            "date": "2026-11-01",
            "day_type": "workday",
            "periods_json": "broken-periods-json",
            "efficiency": 1.0,
            "allow_normal": "yes",
            "allow_urgent": "yes",
            "remark": None,
        },
    }
    parent = CalendarEngine().with_global_rows(base_rows)
    assert decoded_calls == []
    assert parent.provenance(DAY, None) == "work_calendar"
    assert parent.provenance("2026-10-06", None) == "domain_default"

    parent_day = effective_calendar_day(DAY, base_rows[DAY], projection=parent)
    assert parent_day["efficiency"] == 1.0 and parent_day["allowNormal"] == "yes" and parent_day["day_type"] == "workday"
    assert decoded_calls == [lunch_json]

    oct_days = [
        {"date": DAY, "explicit": True, "is_weekend": False, "effective": parent_day},
        {
            "date": "2026-10-31",
            "explicit": True,
            "is_weekend": True,
            "effective": effective_calendar_day("2026-10-31", base_rows["2026-10-31"], projection=parent),
        },
    ]
    assert month_stats(oct_days, parent)["effective_hours"] is None

    # 子投影首次解析 late_json 后，同投影族后续子投影与父投影均复用该解析产物。
    first_child_row = {
        **base_rows[DAY],
        "efficiency": 0.5,
        "allow_normal": "no",
        "periods_json": late_json,
    }
    child_eff = effective_calendar_day(DAY, first_child_row, projection=parent)
    assert child_eff["efficiency"] == 0.5 and child_eff["allowNormal"] == "no" and child_eff["effective_hours"] == 4.0

    second_child_row = {**first_child_row, "date": "2026-10-06"}
    second_eff = effective_calendar_day("2026-10-06", second_child_row, projection=parent)
    assert second_eff["hours"] == 8.0 and decoded_calls.count(late_json) == 1
    assert decoded_calls.count(lunch_json) == 1

    holiday_child_row = {
        **base_rows[DAY],
        "day_type": "holiday",
        "allow_normal": "no",
        "allow_urgent": "no",
        "periods_json": "[]",
    }
    holiday_eff = effective_calendar_day(DAY, holiday_child_row, projection=parent)
    assert holiday_eff["day_type"] == "holiday" and holiday_eff["is_rest"] is True and holiday_eff["hours"] == 0.0

    # 子投影修改同一天的效率、许可、类型及修复次月 1 日，绝不污染父投影的当日策略和未知容量 None。
    repaired_nov_child = parent.with_global_rows({**base_rows, "2026-11-01": {**base_rows["2026-11-01"], "periods_json": late_json}})
    assert month_stats(oct_days, repaired_nov_child)["effective_hours"] == 14.0
    assert decoded_calls.count(late_json) == 1

    parent_again = effective_calendar_day(DAY, base_rows[DAY], projection=parent)
    assert parent_again == parent_day
    assert parent_again["periods"] is not parent_day["periods"]
    parent_again["periods"][0]["start"] = "99:99"
    assert effective_calendar_day(DAY, base_rows[DAY], projection=parent)["periods"] == LUNCH
    with pytest.raises(TypeError):
        parent.period_entry_for_json(lunch_json).periods[0]["start"] = "99:99"
    assert month_stats(oct_days, parent)["effective_hours"] is None


def test_calendar_preview_projection_isolates_retained_preview_and_defaults_compare_facts(schema_conn):
    from copy import deepcopy

    from core.infrastructure.transaction import TransactionManager
    from core.services.workbench.resource.calendar_defaults import WorkbenchCalendarDefaultsService
    from core.services.workbench.resource.calendars import WorkbenchCalendarService
    from web.routes.workbench.calendars_projection import calendar_preview

    _upsert_work_calendar(CalendarAdmin(schema_conn), DAY, periods=LUNCH, remark="初始备注")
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
    with TransactionManager(schema_conn).transaction(begin_immediate=True):
        assert domain.confirm(preview_with_periods).result == "committed"

    # 2) 无 periods 的范围预览：request.fields 与 proposed_fields 独立隔离，篡改公开返回不污染确认写库值。
    note_preview = domain.preview(
        {"start_date": DAY, "end_date": DAY, "scope": "all", "operation": "upsert", "fields": {"note": "仅改备注"}},
        now=NOW,
    )
    assert note_preview.request["fields"] is not note_preview.proposed_fields
    note_public = calendar_preview(note_preview)
    note_public["request"]["fields"]["note"] = "外部篡改备注"
    assert note_preview.request["fields"]["note"] == "仅改备注"
    assert note_preview.proposed_fields["note"] == "仅改备注"
    with TransactionManager(schema_conn).transaction(begin_immediate=True):
        assert domain.confirm(note_preview).result == "committed"
    saved = _stored_work_day(schema_conn, DAY)
    assert saved is not None and saved.remark == "仅改备注"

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
