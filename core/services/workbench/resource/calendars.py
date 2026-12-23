"""Private global calendar adapter. No HTTP routes, personal calendars or shift profiles.

读写都分三段：一个短读事务读出要用的日历事实（``read_range`` / ``read_facts`` / ``month_reading``），
读事务外由日历日位一次取回要用的日子的全局策略日（``global_days``），据此投影与准备写入，写锁内只由 ``write_days`` 写库。
"""

from __future__ import annotations

import calendar
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Collection, Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple

from core.errors import ValidationError
from core.infrastructure.transaction import TransactionManager, in_transaction_context
from core.models.calendar import WorkCalendar
from core.models.calendar_periods import PeriodFacts, PeriodFactsCache
from core.models.workbench_calendar import (
    CALENDAR_PREVIEW_TTL_SECONDS,
    CalendarRangePreview,
    calendar_command_json,
    calendar_date,
    calendar_domain_fields,
    calendar_range_dates,
    form_field_error,
    normalize_calendar_input,
    require_periods_when_rest_turns_work,
)
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.services.workbench.command_prefetch import write_stamp
from data.repositories.workbench_calendar_query_repo import WorkbenchCalendarQueryRepository

from .calendar_admin import CalendarAdmin, WorkCalendarNormalizationContext, read_holiday_efficiency_value
from .calendar_defaults import CalendarDefaultsSnapshot, WorkbenchCalendarDefaultsService
from .calendar_reading import GlobalDay, effective_day, global_days, month_stats, work_row_template

#: 一天的写入：(写入前状态, 这一天要保存时构造的领域行或 None, 写入后的行字典或 None)，由 ``_plan_days`` 定型成
#: ``PreparedDays``。
DayChange = Tuple[Dict[str, Any], Optional[WorkCalendar], Optional[Dict[str, Any]]]


@dataclass(frozen=True)
class PreparedDays:
    """单日与范围命令在读事务外定型的写入与回执，写锁内（``write_day`` / ``write_range``）只落库、回取新建编号。

    ``upserts`` 是要保存的行，``deletes`` 是要删除的日期；``days`` 按日期顺序是逐日回执
    ``{"date", "calendar_ref", "result"}``。``created`` 是这次新建日历行的日期：它们的永久编号由写入时的
    ``AFTER INSERT`` 触发器生成，回执里先是 None，写入后回取补上。"""

    upserts: Tuple[WorkCalendar, ...]
    deletes: Tuple[str, ...]
    created: FrozenSet[str]
    days: Tuple[Dict[str, Any], ...]


def _plan_days(changes: Sequence[DayChange]) -> PreparedDays:
    """逐日比对写入前后的行，定出要保存、删除与新建编号的日子和逐日回执；原行没变的日子不写。"""
    upserts: List[WorkCalendar] = []
    deletes: List[str] = []
    created: Set[str] = set()
    days: List[Dict[str, Any]] = []
    for before, after, row in changes:
        day, ref = before["date"], before["calendar_ref"]
        changed = row != before["row"]
        days.append({"date": day, "calendar_ref": ref, "result": "committed" if changed else "unchanged"})
        if not changed:
            continue
        if after is None:
            deletes.append(day)
        else:
            upserts.append(after)
            if ref is None:
                created.add(day)
    return PreparedDays(tuple(upserts), tuple(deletes), frozenset(created), tuple(days))


def _date_key(value: Any) -> str:
    """存储日历行的日期原文须是日历日期规则认可的 ISO 日期，原样返回；读不出是存储冲突，不当作输入错误。"""
    try:
        return calendar_date(value)
    except ValidationError as exc:
        raise WorkbenchCommandRejected("constraint_conflict", "存储日历的日期无效，不能当作本地日期读取。") from exc


def _stored_rows(states: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    return {day: state["row"] for day, state in states.items() if state["row"] is not None}


def _day_keys(first: date, count: int) -> List[str]:
    return [(first + timedelta(days=offset)).isoformat() for offset in range(count)]


def _policy_days(
    defaults: CalendarDefaultsSnapshot,
    rows: Mapping[str, Mapping[str, Any]],
    dates: Collection[str],
    *,
    periods: PeriodFactsCache,
) -> Dict[str, GlobalDay]:
    """``dates`` 首末日之间逐日的全局策略日（按 ISO 日期，``rows`` 是这时的全局日历行，一次日历日查询）；
    没有日期就不调内核。"""
    if not dates:
        return {}
    first, last = date.fromisoformat(min(dates)), date.fromisoformat(max(dates))
    count = (last - first).days + 1
    entries, _owned = global_days(defaults, rows, first, count, periods=periods, need_owned=False)
    return dict(zip(_day_keys(first, count), entries))


def builds_from_default(fields: Dict[str, Any], row: Optional[Dict[str, Any]]) -> bool:
    """保存这一天要按它的领域默认配置新建行（``work_row_template``）：有要改的字段、库里没有这一天的行、也没提交类型。"""
    return bool(fields) and row is None and "type" not in fields


@dataclass(frozen=True)
class CalendarDayFacts:
    """读事务外据 ``CalendarReading`` 定型的日历事实：逐日存储状态、默认时段、这次读取共用的时段缓存、要用的日子的
    全局策略日（按 ISO 日期，同一次日历日查询）与新建行要用的归一化上下文。"""

    states: Dict[str, Dict[str, Any]]
    defaults: CalendarDefaultsSnapshot
    periods: PeriodFactsCache
    days: Dict[str, GlobalDay]
    context: WorkCalendarNormalizationContext


@dataclass(frozen=True)
class CalendarReading:
    """一段日期（``first`` 起 ``count`` 天）在同一个读事务里读出的原始事实：``range_states`` 的逐日状态、默认时段与
    假期默认效率存储原值。"""

    first: date
    count: int
    states: Dict[str, Dict[str, Any]]
    defaults: CalendarDefaultsSnapshot
    holiday_efficiency_value: Optional[str]

    @property
    def dates(self) -> List[str]:
        """读取范围逐日的 ISO 日期。"""
        return _day_keys(self.first, self.count)

    def facts(self, policy_dates: Collection[str]) -> CalendarDayFacts:
        """读事务外一次取回 ``policy_dates`` 的全局策略日并备好归一化上下文（默认时段用读取时已解码的那份）；之后的投影、
        预览与准备写入都不再查库。页面与范围预览要读取范围的每一天，日历文件只要按领域默认新建的日子
        （``builds_from_default``），一天都不要就不调内核。"""
        periods = PeriodFactsCache()
        days = _policy_days(self.defaults, _stored_rows(self.states), policy_dates, periods=periods)
        context = WorkCalendarNormalizationContext(self.holiday_efficiency_value, self.defaults.facts)
        return CalendarDayFacts(self.states, self.defaults, periods, days, context)


@dataclass(frozen=True)
class CalendarMonthReading:
    """月视图在调用方读事务里读出的事实：当月逐日状态、默认时段，以及次月 1 日那一行（没存就是 None）。"""

    year: int
    month: int
    states: Dict[str, Dict[str, Any]]
    defaults: CalendarDefaultsSnapshot
    following_row: Optional[Dict[str, Any]]


class WorkbenchCalendarService:
    def __init__(self, conn, logger=None):
        self.conn = conn
        self.logger = logger
        self._admin = CalendarAdmin(conn, logger=logger)
        self._query = WorkbenchCalendarQueryRepository(conn, logger=logger)
        self._tx = TransactionManager(conn)

    @staticmethod
    def normalize(action: str, payload: Any) -> Dict[str, Any]:
        """Private pure input API; see normalize_calendar_input for the complete shapes."""
        return normalize_calendar_input(action, payload)

    def readonly_row_count(self, start_date: str, end_date: str) -> int:
        """只读导出预检：直接按范围数 WorkCalendar 行数，不读永久编号与退役历史。"""
        return self._query.calendar_row_count(start_date, end_date)

    def readonly_rows(self, start_date: str, end_date: str) -> List[Dict[str, Any]]:
        """只读导出下载：直接读取范围内 WorkCalendar 原始行并核对日期原文，不读永久编号与退役历史。"""
        rows = self._query.calendar_rows(start_date, end_date)
        for row in rows:
            _date_key(row["date"])
        return rows

    def range_states(self, start_date: str, end_date: str) -> Dict[str, Dict[str, Any]]:
        """Merge raw rows with lifetime refs per date; caller owns one transaction for both reads.

        Tombstones detect absent -> created -> deleted ABA. An absent date has row=None
        and identity=None; a GET never invents a ref. A stored date that is not a real
        local date, or a row whose active refs are not exactly one, is a data conflict.
        """
        rows: Dict[str, Dict[str, Any]] = {}
        for row in self._query.calendar_rows(start_date, end_date):
            rows[_date_key(row["date"])] = row
        histories: Dict[str, List[Dict[str, Any]]] = {}
        for identity in self._query.identity_rows(start_date, end_date):
            histories.setdefault(_date_key(identity["entity_key"]), []).append(identity)
        result = {}
        for day in sorted(rows.keys() | histories.keys()):
            row, history = rows.get(day), histories.get(day, [])
            active = [item for item in history if item["active"] == 1]
            if len(active) != (1 if row is not None else 0):
                raise WorkbenchCommandRejected("constraint_conflict", "工作日历记录与编号不一致，请联系维护人员核对。")
            result[day] = {"row": row, "identity": active[0] if active else None, "history": history}
        return result

    def read_range(self, start_date: str, end_date: str) -> CalendarReading:
        """在调用方的读事务里读出 [start_date, end_date] 的原始日历事实，读事务内不做计算。"""
        first = date.fromisoformat(start_date)
        return CalendarReading(
            first,
            (date.fromisoformat(end_date) - first).days + 1,
            self.range_states(start_date, end_date),
            WorkbenchCalendarDefaultsService(self.conn).snapshot(),
            read_holiday_efficiency_value(self.conn, self.logger),
        )

    def read_facts(self, start_date: str, end_date: str) -> Tuple[CalendarDayFacts, Any]:
        """写命令第一阶段：一个短读事务读出这段日期的事实并取写入标记，退出即释放读锁；事实在读事务外构造。"""
        with self._tx.transaction():
            reading = self.read_range(start_date, end_date)
            stamp = write_stamp(self.conn)
        return reading.facts(reading.dates), stamp

    @staticmethod
    def stored_day(day: str, states: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
        """某一天存储里的事实：原行、当前永久编号与修订、日期墓碑；states 必须来自同一次 range_states。

        日历文件逐日核对和写入只用这一份；页面与范围预览另在 ``_snapshot`` 里补默认时段和生效投影。"""
        state = states.get(day, {"row": None, "identity": None, "history": []})
        identity = state["identity"]
        return {
            "date": day,
            "explicit": state["row"] is not None,
            "calendar_ref": identity["ref"] if identity else None,
            "revision": identity["revision"] if identity else None,
            **state,
        }

    @classmethod
    def _snapshot(
        cls, day: str, states: Dict[str, Dict[str, Any]], *, defaults: CalendarDefaultsSnapshot, entry: GlobalDay
    ) -> Dict[str, Any]:
        """``entry`` 是这一天按 ``states`` 的行（或领域默认）取回的全局策略日。"""
        return {
            **cls.stored_day(day, states),
            "default_periods": defaults.facts.period_dicts(),
            "effective": effective_day(entry),
        }

    def day_state(self, facts: CalendarDayFacts, day: str) -> Dict[str, Any]:
        """Private full guard state, not public DTO: raw row, ref/revision, tombstones and effective projection.

        ``day`` is the date ``normalize()`` already admitted at the route boundary. The month read signs its
        single-day write context over this same state; the day command compares it before preparing the write.
        Absent rows have no current ref/revision; historical refs remain in history.
        """
        return self._snapshot(day, facts.states, defaults=facts.defaults, entry=facts.days[day])

    def prepare_day(
        self, action: str, normalized_input: Dict[str, Any], facts: CalendarDayFacts, before: Dict[str, Any]
    ) -> PreparedDays:
        """单日保存或清除在读事务外定型的写入与回执；``action`` 是路由注册的单日动作（upsert/delete），入参已经 ``normalize()`` 准入。"""
        if action != "upsert":
            return _plan_days([(before, None, None)])
        try:
            after, row, _ = self._build_work_row(normalized_input["fields"], before, facts)
        except ValidationError as exc:
            raise form_field_error(exc) from exc
        return _plan_days([(before, after, row)])

    def write_day(self, prepared: PreparedDays) -> WorkbenchCommandOutcome:
        """单日命令第三阶段：写锁内写入这一天，回执带这一天的永久编号。"""
        (day,) = self._write_receipts(prepared)
        return WorkbenchCommandOutcome(day["result"], {"date": day["date"], "calendar_ref": day["calendar_ref"]})

    def month_reading(self, year: int, month: int) -> CalendarMonthReading:
        """月视图的读集，由调用方读事务持有：当月逐日状态、默认时段，以及次月 1 日那一行。

        次月 1 日只用于月合计（月末班次跨过零点时重叠段归它，月合计要扣掉），不进本月的日期状态，也不核对永久引用。
        日期是主键，按这一天查最多一行。
        Year and month arrive admitted by the route boundary (``_month_input``).
        """
        if not self.conn.in_transaction:
            raise RuntimeError("日历读取必须在快照事务中执行。")
        first = date(year, month, 1)
        last = first.replace(day=calendar.monthrange(year, month)[1])
        following = (last + timedelta(days=1)).isoformat()
        rows = self._query.calendar_rows(following, following)
        return CalendarMonthReading(
            year,
            month,
            self.range_states(first.isoformat(), last.isoformat()),
            WorkbenchCalendarDefaultsService(self.conn).snapshot(),
            rows[0] if rows else None,
        )

    def month(self, reading: CalendarMonthReading, *, as_of: datetime) -> Dict[str, Any]:
        """Private monthly projection outside the read transaction: one entry per real date with its Monday-first weekday.

        Counts/policies use actual domain results, not weekday guesses. No statutory
        holiday feed exists: unconfigured weekdays remain normal domain defaults.
        Rows carry internal revisions for HTTP context assembly, never for public URLs.
        """
        year, month = reading.year, reading.month
        first = date(year, month, 1)
        count = calendar.monthrange(year, month)[1]
        rows = _stored_rows(reading.states)
        if reading.following_row is not None:
            rows[reading.following_row["date"]] = reading.following_row
        entries, owned = global_days(reading.defaults, rows, first, count, periods=PeriodFactsCache(), need_owned=True)
        days = []
        for offset, entry in enumerate(entries):
            day = first + timedelta(days=offset)
            snapshot = self._snapshot(day.isoformat(), reading.states, defaults=reading.defaults, entry=entry)
            days.append(
                {
                    **snapshot,
                    "day": day.day,
                    "weekday": day.weekday(),
                    "is_weekend": day.weekday() >= 5,
                    "is_today": day == as_of.date(),
                }
            )
        return {
            "year": year,
            "month": month,
            "as_of": as_of.isoformat(timespec="seconds"),
            "time_basis": "factory_local",
            "days": days,
            "previous_month": self._adjacent(year, month, -1),
            "next_month": self._adjacent(year, month, 1),
            "default_periods": reading.defaults.facts.period_dicts(),
            "stats": month_stats(days, entries, owned),
        }

    @staticmethod
    def _adjacent(year: int, month: int, delta: int) -> Dict[str, int]:
        shifted_year, shifted_month = divmod(year * 12 + month - 1 + delta, 12)
        return {"year": shifted_year, "month": shifted_month + 1}

    # ---------- 供日历文件家族使用的公开入口 ----------
    # 文件导入要一次处理上千天，逐日读库会开上千次事务、查上万次库（见 roadmap 4.7），
    # 所以把"一次读回整段（read_range）/ 取一天的存储事实（stored_day）/ 算一天 / 写一天"拆开，由调用方持有读事务。

    def _build_work_row(
        self,
        fields: Dict[str, Any],
        before: Dict[str, Any],
        facts: CalendarDayFacts,
    ) -> Tuple[Optional[WorkCalendar], Optional[Dict[str, Any]], Optional[PeriodFacts]]:
        row = before["row"]
        if not fields:
            return None, row, None
        if builds_from_default(fields, row):
            payload = work_row_template(before["date"], facts.days[before["date"]])
        elif row is not None:
            payload = dict(row)
        else:
            payload = {"date": before["date"]}
        patch = calendar_domain_fields(fields)
        require_periods_when_rest_turns_work(before["date"], row, patch)
        period_facts: Optional[PeriodFacts] = None
        if "periods" in patch:
            admitted_facts: PeriodFacts = patch.pop("periods")
            payload["periods_json"] = admitted_facts.periods_json
            period_facts = admitted_facts
        payload.update(patch)
        proposed = self._admin.build_work_calendar_from_payload(payload, context=facts.context)
        return proposed, proposed.to_dict(), period_facts

    def proposed_row(
        self,
        fields: Dict[str, Any],
        before: Dict[str, Any],
        facts: CalendarDayFacts,
    ) -> Tuple[Optional[WorkCalendar], Optional[Dict[str, Any]]]:
        """按领域规则算出这一天保存后的行，并将新时段登记到 ``facts.periods`` 缓存免后续二次解码。
        没填要改的字段时这一天原样不变：不构造领域行（None），保存后的行就是原行。

        fields 用的是界面字段名（type/periods/eff/allowNormal/allowUrgent/note），不经过界面的
        输入模型，所以文件可以表达界面表达不了的组合（例如假期带工时），取值合法性由调用方自己校验。
        """
        proposed, row_dict, period_facts = self._build_work_row(fields, before, facts)
        if period_facts is not None:
            facts.periods.register(period_facts)
        return proposed, row_dict

    def _require_write_transaction(self) -> None:
        if not self.conn.in_transaction or not in_transaction_context(self.conn):
            raise RuntimeError("日历写入必须由外层 WorkbenchCommandService 持有写事务。")

    def write_days(self, upserts: Sequence[WorkCalendar], deletes: Sequence[str]) -> None:
        """写锁内只批量落库读事务外已定型的写入：保存 ``upserts`` 的行、删除 ``deletes`` 的日期。"""
        self._require_write_transaction()
        repo = self._admin.repo
        if upserts:
            repo.upsert_many(upserts)
        if deletes:
            repo.delete_many(deletes)

    def _write_receipts(self, prepared: PreparedDays) -> List[Dict[str, Any]]:
        """写锁内落库，只为这次新建的日子点查一次触发器生成的永久编号，补进逐日回执。"""
        self.write_days(prepared.upserts, prepared.deletes)
        refs = self._query.created_refs("calendar", prepared.created) if prepared.created else {}
        return [
            {**day, "calendar_ref": refs[day["date"]]} if day["date"] in prepared.created else day
            for day in prepared.days
        ]

    def _preview_days(
        self,
        request: Dict[str, Any],
        *,
        proposed_fields: Dict[str, Any],
        facts: CalendarDayFacts,
        expected: Optional[CalendarRangePreview] = None,
    ) -> Dict[str, Any]:
        """逐日写入前后的状态。写入前取 ``facts`` 的策略日；行有变化的日子按写入后的行（清除即回到领域默认）再取一次
        策略日，覆盖从第一个到最后一个有变化的日子。"""
        dates = expected.dates if expected is not None else calendar_range_dates(request)
        planned = []
        for index, day in enumerate(dates):
            before = self.day_state(facts, day)
            if expected is not None and before != expected.days[index]["before"]:
                raise WorkbenchCommandRejected("snapshot_stale", "范围里的日历已经变了，请重新点「预览变更」。")
            if request["operation"] == "upsert":
                try:
                    model, row = self.proposed_row(proposed_fields, before, facts)
                except ValidationError as exc:
                    raise form_field_error(exc) from exc
            else:
                model = row = None
            planned.append((day, before, model, row))
        rows = _stored_rows(facts.states)
        changed = [(day, row) for day, before, _model, row in planned if row != before["row"]]
        for day, row in changed:
            # 有变化的清除日原来必有行。
            if row is None:
                del rows[day]
            else:
                rows[day] = row
        after_days = _policy_days(facts.defaults, rows, [day for day, _row in changed], periods=facts.periods)
        days, calendars = [], []
        for index, (day, before, model, row) in enumerate(planned):
            after = {
                "explicit": row is not None,
                "row": row,
                "default_periods": before["default_periods"],
                "effective": before["effective"] if row == before["row"] else effective_day(after_days[day]),
            }
            if expected is not None and after != expected.days[index]["after"]:
                raise WorkbenchCommandRejected(
                    "snapshot_stale", "范围里的日历或命中的日期已经变了，请重新点「预览变更」。"
                )
            calendars.append(model)
            days.append({"date": day, "before": before, "after": after})
        return {"dates": dates, "days": days, "calendars": calendars}

    def preview(self, payload: Dict[str, Any], *, now: datetime) -> CalendarRangePreview:
        """Read-only bounded preview. No placeholder rows, business writes or long lock.

        The range facts are read in one short read transaction; the preview is computed after it closes.
        Weekday/weekend means Gregorian Mon-Fri/Sat-Sun, including configured holidays
        and overtime, exactly as the prototype. Conflicting hidden shift windows reject
        the preview instead of advertising hours that the domain would not save.
        """
        admitted = self.normalize("preview", payload)
        request = calendar_command_json(admitted)
        proposed_fields = admitted["fields"]
        with self._tx.transaction():
            reading = self.read_range(request["start_date"], request["end_date"])
        planned = self._preview_days(request, proposed_fields=proposed_fields, facts=reading.facts(reading.dates))
        return CalendarRangePreview(
            preview_ref=uuid.uuid4().hex,
            created_at=now.isoformat(timespec="seconds"),
            expires_at=(now + timedelta(seconds=CALENDAR_PREVIEW_TTL_SECONDS)).isoformat(timespec="seconds"),
            request=request,
            proposed_fields=proposed_fields,
            dates=planned["dates"],
            days=planned["days"],
        )

    def prepare_range_confirm(self, preview: CalendarRangePreview) -> Tuple[PreparedDays, Any]:
        """范围确认的第一、二阶段：短读事务读出这段日期的事实与写入标记，读事务外按同一保存规则重算、逐日核对预览，
        并定型写入与逐日回执。

        TTL liveness is owned by the preview registry check under the write lock. A stale preview never silently
        selects fresh dates or substitutes another ref. Returns the prepared days and the stamp.
        """
        facts, stamp = self.read_facts(preview.request["start_date"], preview.request["end_date"])
        current = self._preview_days(
            preview.request, proposed_fields=preview.proposed_fields, facts=facts, expected=preview
        )
        changes = [
            (item["before"], model, item["after"]["row"]) for item, model in zip(current["days"], current["calendars"])
        ]
        return _plan_days(changes), stamp

    def write_range(self, prepared: PreparedDays) -> WorkbenchCommandOutcome:
        """范围确认第三阶段：写锁内一次批量写入已核对的逐日结果；任何失败交给外层整批回滚。"""
        days = self._write_receipts(prepared)
        changed = bool(prepared.upserts or prepared.deletes)
        return WorkbenchCommandOutcome("committed" if changed else "unchanged", {"dates": days})
