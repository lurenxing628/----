"""跨午夜重叠班段只计算一次，当前班段优先。"""

from dataclasses import replace
from datetime import date, datetime, time, timedelta
from types import SimpleNamespace

import pytest

from core.infrastructure.database import get_connection
from core.models import calendar_periods
from core.models.calendar_periods import DEFAULT_WORK_PERIODS, admit_periods, decode_period_facts
from core.services.scheduler.calendar.admin import CalendarAdmin
from core.services.scheduler.calendar.day_policy import DayPolicy
from core.services.scheduler.calendar.engine import CalendarEngine
from core.services.scheduler.calendar.working_hours import WorkingHoursPrefix
from core.services.workbench.facts.calendar_inputs import calendar_inputs_from_capture
from core.services.workbench.facts.production_capture import ProductionFactsCapture
from tests._support.calendar_normalization import work_calendar_normalization_context

# A normal-priority batch on the factory calendar (no person).
FACTORY_NORMAL = {"priority": "normal", "operator_id": None}


def dt(text):
    return datetime.fromisoformat('2026-10-' + text)


def engine(today_normal='yes', previous_normal='yes', *, start='05:00', end='13:00', efficiency=1):
    result = CalendarEngine()

    def resolve(date_str, op_id=None):
        night = date_str == '2026-10-05'
        s = '22:00' if night else start
        e = '06:00' if night else end
        return SimpleNamespace(date=date_str, day_type='workday', efficiency=efficiency,
                               allow_normal=previous_normal if night else today_normal, allow_urgent='yes',
                               periods_json=f'[{{"start":"{s}","end":"{e}","day_offset":0}}]')
    result._resolve_calendar_row = resolve
    return result


@pytest.mark.parametrize('priority', ["normal"])
@pytest.mark.parametrize('efficiency', [1])
def test_overlap_is_counted_once_and_calendar_hours_are_not_efficiency_weighted(priority, efficiency):
    cal = engine(efficiency=efficiency)
    start = dt('06T04:00')
    factory = {"priority": priority, "operator_id": None}
    assert cal.working_hours_between(start, dt('06T06:00'), **factory) == 2
    for hours in (.25, 2, 9, 15):
        end = cal.add_effective_hours(start, hours, **factory)
        assert cal.working_hours_between(start, end, **factory) == pytest.approx(hours)
        assert cal.working_hours_between(end, start, **factory) == pytest.approx(-hours)


def test_current_window_priority_wins_and_tail_resumes_after_short_current_window():
    cal = engine(today_normal='no', start='05:00', end='05:30')
    assert cal.add_effective_hours(dt('06T04:00'), 1.5, priority='normal', operator_id=None) == dt('06T06:00')
    assert cal.adjust_to_working_time(dt('06T05:00'), priority='normal', operator_id=None) == dt('06T05:30')
    assert cal.working_hours_between(dt('06T04:00'), dt('06T06:00'), priority='normal', operator_id=None) == 1.5
    assert cal.working_hours_between(dt('06T04:00'), dt('06T06:00'), priority='urgent', operator_id=None) == 2


def test_people_share_public_dates_and_shift_facts_then_maintenance_reloads(schema_conn, monkeypatch):
    conn = schema_conn
    conn.executemany("INSERT INTO Operators(operator_id,name) VALUES (?,?)", [("O1", "甲"), ("O2", "乙")])
    conn.execute("INSERT INTO WorkbenchShiftProfiles(profile_id,name,anchor_date,cycle_days) VALUES ('S','班次','2026-10-12',1)")
    conn.execute(
        "INSERT INTO WorkbenchShiftPatternDays(profile_id,day_offset,is_rest,periods_json) "
        "VALUES ('S',0,0,?)",
        ('[{"start":"09:00","end":"12:00","day_offset":0},{"start":"13:00","end":"17:00","day_offset":0}]',),
    )
    conn.executemany("INSERT INTO WorkbenchOperatorProfiles(operator_id,shift_profile_id) VALUES (?,'S')", [("O1",), ("O2",)])
    admin = CalendarAdmin(conn)
    admin.repo.upsert_many([
        admin.build_work_calendar_from_payload(
            {"date": "2026-10-12", "periods": [{"start": "08:00", "end": "16:00", "day_offset": 0}]},
            context=work_calendar_normalization_context(conn),
        )
    ])
    conn.commit()
    built, parsed, counts = [], [], {}
    decode = calendar_periods.decode_periods_with_bounds

    def parse(raw):
        parsed.append(raw)
        return decode(raw)

    monkeypatch.setattr(calendar_periods, "decode_periods_with_bounds", parse)

    def bind_engine():
        engine_inst = CalendarEngine(calendar_inputs_from_capture(ProductionFactsCapture(conn), operator_ids=("O1", "O2")))
        original_build = engine_inst._policy_from_calendar

        def build_policy(row):
            built.append((row.date, type(row)))
            return original_build(row)

        monkeypatch.setattr(engine_inst, "_policy_from_calendar", build_policy)
        for name, method in (("profile", "_resolve_profile"), ("pattern", "_pattern")):
            original = getattr(engine_inst.operator_shift_calendar, method)

            def count(*args, _name=name, _original=original):
                counts[_name] = counts.get(_name, 0) + 1
                return _original(*args)

            monkeypatch.setattr(engine_inst.operator_shift_calendar, method, count)
        return engine_inst

    cal = bind_engine()
    days = ("2026-10-12", "2026-10-13", "2026-10-14")
    for who in ("O1", "O2"):
        assert [cal._policy_for_date(day, who).hours for day in days] == [7, 7, 7]
    assert len(built) == 3
    assert counts == {"profile": 2, "pattern": 1}
    assert parsed == [
        '[{"start":"08:00","end":"16:00","day_offset":0}]',
        '[{"start":"09:00","end":"12:00","day_offset":0},{"start":"13:00","end":"17:00","day_offset":0}]',
    ]
    default_entry = cal.default_period_entry()
    assert cal.default_period_entry() is default_entry
    assert cal.default_periods() == DEFAULT_WORK_PERIODS
    assert cal._public_policy_cache[days[0]].hours == 8

    conn.execute("INSERT INTO WorkbenchCalendarDefaults(singleton,periods_json) VALUES (1,?)",
                 ('[{"start":"09:00","end":"15:00","day_offset":0}]',))
    conn.execute("UPDATE WorkbenchShiftProfiles SET anchor_date='2026-10-13' WHERE profile_id='S'")
    conn.execute(
        "UPDATE WorkbenchShiftPatternDays SET periods_json=? WHERE profile_id='S'",
        ('[{"start":"10:00","end":"12:00","day_offset":0},{"start":"13:00","end":"16:00","day_offset":0}]',),
    )
    admin.repo.upsert_many([
        admin.build_work_calendar_from_payload(
            {"date": "2026-10-12", "periods": [{"start": "08:00", "end": "12:00", "day_offset": 0}]},
            context=work_calendar_normalization_context(conn),
        )
    ])
    conn.commit()
    cal = bind_engine()
    assert not cal._policy_operator_keys
    for who in ("O1", "O2"):
        policies = [cal._policy_for_date(day, who) for day in days]
        assert [policy.hours for policy in policies] == [4, 5, 5]
        assert all(policy.work_window()[0].hour == 10 for policy in policies)
    assert len(built) == 6
    assert counts == {"profile": 4, "pattern": 2}
    assert len(parsed) == 5
    assert cal.default_periods() == [{"start": "09:00", "end": "15:00", "day_offset": 0}]
    assert cal.default_period_entry() is not default_entry
    admin.operator_calendar_repo.upsert_many(
        [admin.build_operator_calendar_from_payload(
            {
                "operator_id": "O2",
                "date": "2026-10-13",
                "periods": [{"start": "11:00", "end": "13:00", "day_offset": 0}],
            },
            context=work_calendar_normalization_context(conn),
        )]
    )
    conn.commit()
    cal = bind_engine()
    assert cal._policy_for_date("2026-10-13", "O2").hours == 2
    assert len(built) == 7


def test_independent_day_policy_keeps_legacy_stop_and_night():
    common = {"date_str": "2026-10-12", "day_type": "workday",
              "efficiency": 1, "allow_normal": "no", "allow_urgent": "yes"}
    stopped = DayPolicy(**common, work_minutes=0, periods_json="[]", _period_offsets=admit_periods([]).offsets)
    assert stopped._period_offsets == () and stopped.work_windows() == ()
    raw = '[{"start":"22:00","end":"01:00","day_offset":0},{"start":"02:00","end":"06:00","day_offset":1}]'
    night = DayPolicy(
        **common,
        work_minutes=240,
        periods_json=raw,
        _period_offsets=decode_period_facts(raw).offsets,
    )
    assert night._period_offsets == ((1320, 1500), (1560, 1800))
    for day in (12, 13, 14):
        policy = replace(night, date_str="2026-10-" + str(day))
        expected = ((datetime(2026, 10, day, 22), datetime(2026, 10, day + 1, 1)),
                    (datetime(2026, 10, day + 1, 2), datetime(2026, 10, day + 1, 3)))
        assert policy.work_windows() == expected and policy.work_windows() == expected
        assert not policy.is_priority_allowed("normal") and policy.is_priority_allowed("urgent")


def test_captured_rows_keep_live_null_override_cycle_defaults_and_source_errors(db_path, request):
    conn = get_connection(db_path)
    request.addfinalizer(conn.close)
    conn.executemany("INSERT INTO Operators(operator_id,name) VALUES (?,?)", [("O1", "甲"), ("O2", "乙"), ("O3", "丙")])
    conn.execute(
        "INSERT INTO WorkCalendar(date,day_type,efficiency,allow_normal,allow_urgent,periods_json) "
        "VALUES ('2026-10-12','workday',1,'yes','yes','[{\"start\":\"08:00\",\"end\":\"16:00\",\"day_offset\":0}]')"
    )
    conn.execute("INSERT INTO WorkbenchCalendarDefaults(singleton,periods_json) VALUES (1,?)",
                 ('[{"start":"09:00","end":"12:00","day_offset":0},{"start":"13:00","end":"18:00","day_offset":0}]',))
    conn.execute("INSERT INTO WorkbenchShiftProfiles(profile_id,name,anchor_date,cycle_days) VALUES ('S','班次','2026-10-12',12)")
    conn.executemany(
        "INSERT INTO WorkbenchShiftPatternDays(profile_id,day_offset,is_rest,periods_json) "
        "VALUES ('S',?,?,?)",
        [(day, int(day == 11), "[]" if day == 11 else '[{"start":"22:00","end":"06:00","day_offset":0}]') for day in range(12)],
    )
    conn.executemany("INSERT INTO WorkbenchOperatorProfiles(operator_id,shift_profile_id) VALUES (?,'S')", [("O1",), ("O2",)])
    conn.execute(
        "INSERT INTO OperatorCalendar(operator_id,date,day_type,efficiency,allow_normal,allow_urgent,periods_json) "
        "VALUES ('O2','2026-10-13','workday',0.75,'yes','yes','[{\"start\":\"11:00\",\"end\":\"13:00\",\"day_offset\":0}]')"
    )
    conn.commit()

    captured = CalendarEngine(calendar_inputs_from_capture(ProductionFactsCapture(conn), operator_ids=("O1", "O2", "O3")))
    assert captured._policy_for_date("2026-10-12", "O3").work_window()[0].hour == 8
    assert captured._policy_for_date("2026-10-13", "O2").hours == 2
    assert captured._policy_for_date("2026-10-23", "O1").hours == 0
    checkpoint = captured.certified_decode_checkpoint_snapshot()
    assert isinstance(checkpoint, tuple) and len(checkpoint) > 0

    capture = ProductionFactsCapture(conn)
    scoped_o3 = calendar_inputs_from_capture(capture, operator_ids=["O3"])
    assert scoped_o3.personal_days == ()
    assert scoped_o3.operator_profiles == ()
    assert scoped_o3.shift_profiles == ()
    assert scoped_o3.shift_patterns == ()
    scoped_o2 = calendar_inputs_from_capture(capture, operator_ids=["O2"])
    assert [row["operator_id"] for row in scoped_o2.personal_days] == ["O2"]
    assert [row["operator_id"] for row in scoped_o2.operator_profiles] == ["O2"]
    assert [row["profile_id"] for row in scoped_o2.shift_profiles] == ["S"]
    assert len(scoped_o2.shift_patterns) == 12


def test_add_hours_preserves_microsecond_remainders_exact_shift_fit_and_min_positive_step():
    # 1. 微秒级余量不被 1e-9 小时（3.6 µs）容差吞没，低效率班段同样精确跨午休
    cal = CalendarEngine()
    cal._resolve_calendar_row = lambda date_str, op_id=None: SimpleNamespace(
        date=date_str,
        day_type="workday",
        efficiency=1.0,
        allow_normal="yes",
        allow_urgent="yes",
        periods_json='[{"start":"08:00","end":"12:00","day_offset":0},{"start":"13:00","end":"17:00","day_offset":0}]',
    )
    morning_start = datetime(2026, 10, 12, 8, 0)
    for extra_us in (1, 2, 3):
        hours = (4 * 3_600_000_000 + extra_us) / 3_600_000_000.0
        end = cal.add_effective_hours(morning_start, hours, **FACTORY_NORMAL)
        assert end == datetime(2026, 10, 12, 13, 0, 0, extra_us)
        assert cal.working_hours_between(morning_start, end, **FACTORY_NORMAL) == hours

    low_eff_cal = CalendarEngine()
    low_eff_cal._resolve_calendar_row = lambda date_str, op_id=None: SimpleNamespace(
        date=date_str,
        day_type="workday",
        efficiency=0.3,
        allow_normal="yes",
        allow_urgent="yes",
        periods_json='[{"start":"08:00","end":"09:00","day_offset":0},{"start":"13:00","end":"17:00","day_offset":0}]',
    )
    eff_hours = ((1 * 3_600_000_000 + 10) * 0.3) / 3_600_000_000.0
    assert low_eff_cal.add_effective_hours(morning_start, eff_hours, **FACTORY_NORMAL) == datetime(2026, 10, 12, 13, 0, 0, 10)

    # 2. 200 / 60.0 与 0.1 + 0.2 等二进制尾数微超整分钟的工时刚好装入早班，不误跨午休
    split_cal = CalendarEngine()
    split_cal._resolve_calendar_row = lambda date_str, op_id=None: SimpleNamespace(
        date=date_str,
        day_type="workday",
        efficiency=1.0,
        allow_normal="yes",
        allow_urgent="yes",
        periods_json='[{"start":"08:30","end":"11:50","day_offset":0},{"start":"13:00","end":"17:20","day_offset":0}]',
    )
    assert split_cal.add_effective_hours(datetime(2026, 10, 12, 8, 30), 200 / 60.0, **FACTORY_NORMAL) == datetime(2026, 10, 12, 11, 50)

    short_cal = CalendarEngine()
    short_cal._resolve_calendar_row = lambda date_str, op_id=None: SimpleNamespace(
        date=date_str,
        day_type="workday",
        efficiency=1.0,
        allow_normal="yes",
        allow_urgent="yes",
        periods_json='[{"start":"08:00","end":"08:18","day_offset":0},{"start":"13:00","end":"17:00","day_offset":0}]',
    )
    assert short_cal.add_effective_hours(morning_start, 0.1 + 0.2, **FACTORY_NORMAL) == datetime(2026, 10, 12, 8, 18)

    # 3. 正剩余跨入高效率班次至少占 1 µs，不退化为零长点事件
    jump_cal = CalendarEngine()
    jump_cal._resolve_calendar_row = lambda date_str, op_id=None: SimpleNamespace(
        date=date_str,
        day_type="workday",
        efficiency=0.5 if date_str == "2026-10-12" else 1.0,
        allow_normal="yes",
        allow_urgent="yes",
        periods_json='[{"start":"08:00","end":"09:00","day_offset":0}]',
    )
    near_end = datetime(2026, 10, 12, 8, 59, 59, 999900)  # 早班剩 100 µs 墙钟 = 50 µs 有效工时
    jumped_end = jump_cal.add_effective_hours(near_end, 50.3 / 3_600_000_000.0, **FACTORY_NORMAL)
    assert jumped_end == datetime(2026, 10, 13, 8, 0, 0, 1)


def test_capacity_hours_between_accumulates_microseconds_without_piecewise_drift():
    cal = CalendarEngine()
    cal._resolve_calendar_row = lambda date_str, op_id=None: SimpleNamespace(
        date=date_str,
        day_type="workday",
        efficiency=0.85 if date_str < "2026-11-01" else 0.75,
        allow_normal="yes",
        allow_urgent="yes",
        periods_json='[{"start":"08:30","end":"11:50","day_offset":0},{"start":"13:00","end":"17:20","day_offset":0}]',
    )
    # 30 天 × 460 分钟/天 × 0.85 = 195.5 小时整，消除逐段 / 3600 累加产生的 1e-13 漂移
    oct_start = datetime(2026, 10, 1, 0, 0)
    oct_end = datetime(2026, 10, 31, 0, 0)
    assert float(cal.capacity_fraction_between(oct_start, oct_end, **FACTORY_NORMAL)) == 195.5

    # 30 天 × 460 分钟/天 × 0.75 = 172.5 小时整，整段与逐日求和 0 误差
    nov_start = datetime(2026, 11, 1, 0, 0)
    nov_end = datetime(2026, 12, 1, 0, 0)
    daily_sum = sum(
        float(cal.capacity_fraction_between(nov_start + timedelta(days=i), nov_start + timedelta(days=i + 1),
                                            **FACTORY_NORMAL))
        for i in range(30)
    )
    assert float(cal.capacity_fraction_between(nov_start, nov_end, **FACTORY_NORMAL)) == 172.5
    assert daily_sum == 172.5


def test_capacity_up_to_a_midnight_never_reads_that_midnight_day():
    resolved = []

    def night_shift(date_str, op_id=None):
        resolved.append(date_str)
        return SimpleNamespace(date=date_str, day_type="workday", efficiency=1.0, allow_normal="yes",
                               allow_urgent="yes", periods_json='[{"start":"22:00","end":"06:00","day_offset":0}]')

    cal = CalendarEngine()
    cal._resolve_calendar_row = night_shift
    # 10-06's night shift runs on until 06:00 on 10-07; 10-07's own starts at 22:00 and leaves the span at midnight.
    assert cal.capacity_fraction_between(dt('07 00:00'), dt('08 00:00'), **FACTORY_NORMAL) == 8
    assert cal.capacity_fraction_between(dt('08 00:00'), dt('08 00:00'), **FACTORY_NORMAL) == 0
    assert '2026-10-08' not in resolved


def test_working_hours_up_to_a_midnight_count_the_same_without_reading_that_day():
    resolved = []

    def day_shift(day):
        resolved.append(day)
        midnight = datetime.combine(day, time.min)
        return ((midnight + timedelta(hours=8), midnight + timedelta(hours=12)),
                (midnight + timedelta(hours=13), midnight + timedelta(hours=17)))

    prefix = WorkingHoursPrefix(day_shift)
    start = datetime(2026, 1, 5, 10)
    # 2h + 4h on the first day, 8h on the second; the third day adds 1h up to 09:00 and nothing up to its midnight.
    assert prefix.between(start, datetime(2026, 1, 7, 9)) == 15.0
    assert prefix.between(start, datetime(2026, 1, 7)) == 14.0
    assert prefix.between(datetime(2026, 1, 7), start) == -14.0

    resolved.clear()
    assert WorkingHoursPrefix(day_shift).between(start, datetime(2026, 1, 8)) == 22.0
    assert max(resolved) == date(2026, 1, 7)


def test_day_policy_windows_cap_hours_without_float_residue_zero_length_window():
    # 3 段班次 08:00-11:40 (220m) + 13:00-17:20 (260m) + 18:00-20:00 按 480 分钟（8h）封顶时，
    # 全程使用整数分钟裁剪，不产生任何零长窗口或包络终点漂移。
    periods = [
        {"start": "08:00", "end": "11:40", "day_offset": 0},
        {"start": "13:00", "end": "17:20", "day_offset": 0},
        {"start": "18:00", "end": "20:00", "day_offset": 0},
    ]
    facts = admit_periods(periods)
    periods_json, offsets = facts.periods_json, facts.offsets
    policy = DayPolicy(
        date_str="2026-10-01",
        day_type="workday",
        work_minutes=480,
        efficiency=1.0,
        allow_normal="yes",
        allow_urgent="yes",
        periods_json=periods_json,
        _period_offsets=offsets,
    )
    assert policy.hours == 8.0
    assert policy.work_windows() == (
        (datetime(2026, 10, 1, 8, 0), datetime(2026, 10, 1, 11, 40)),
        (datetime(2026, 10, 1, 13, 0), datetime(2026, 10, 1, 17, 20)),
    )
    assert policy.work_window() == (datetime(2026, 10, 1, 8, 0), datetime(2026, 10, 1, 17, 20))

    # 44 分钟跨夜截断与公共日停排（人员仍有班次、封顶 0 分钟）保持精确
    night_periods = [{"start": "23:30", "end": "01:00", "day_offset": 0}]
    night_facts = admit_periods(night_periods)
    night_json, night_offsets = night_facts.periods_json, night_facts.offsets
    short_night = DayPolicy(
        date_str="2026-10-01",
        day_type="workday",
        work_minutes=44,
        efficiency=1.0,
        allow_normal="yes",
        allow_urgent="yes",
        periods_json=night_json,
        _period_offsets=night_offsets,
    )
    assert short_night.work_windows() == (
        (datetime(2026, 10, 1, 23, 30), datetime(2026, 10, 2, 0, 14)),
    )
    public_holiday = DayPolicy(
        date_str="2026-10-01",
        day_type="holiday",
        work_minutes=0,
        efficiency=1.0,
        allow_normal="no",
        allow_urgent="no",
        periods_json="[]",
        _period_offsets=(),
    )
    zero_day = replace(public_holiday, work_minutes=0, periods_json=periods_json, _period_offsets=offsets)
    assert zero_day.work_windows() == ()
    assert zero_day.work_window() == (datetime(2026, 10, 1, 0, 0), datetime(2026, 10, 1, 0, 0))
