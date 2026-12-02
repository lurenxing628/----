"""Private global calendar adapter. No HTTP routes, personal calendars or shift profiles."""

from __future__ import annotations

import calendar
import uuid
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from core.errors import ValidationError
from core.infrastructure.transaction import TransactionManager, in_transaction_context
from core.models.calendar_periods import PeriodFacts
from core.models.enums import CalendarDayType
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
from core.services.scheduler.calendar.admin import CalendarAdmin, WorkCalendarNormalizationContext
from core.services.scheduler.calendar.engine import CalendarEngine
from core.services.workbench.facts.calendar_inputs import calendar_inputs_from_connection
from data.repositories.workbench_calendar_query_repo import WorkbenchCalendarQueryRepository

from .calendar_reading import (
    CalendarRow,
    effective_calendar_day,
    month_stats,
)


def _date_key(value: Any) -> str:
    # get_connection enables SQLite DATE conversion. datetime is deliberately not a date key.
    if type(value) is date:
        return value.isoformat()
    try:
        return calendar_date(value)
    except ValidationError as exc:
        raise WorkbenchCommandRejected("constraint_conflict", "存储日历的日期无效，不能当作本地日期读取。") from exc


class WorkbenchCalendarService:
    def __init__(self, conn, logger=None):
        self.conn = conn
        self.logger = logger
        self._admin = CalendarAdmin(conn, logger=logger)
        self._engine: Optional[CalendarEngine] = None
        self._query = WorkbenchCalendarQueryRepository(conn, logger=logger)
        self._tx = TransactionManager(conn)

    def _base_engine(self) -> CalendarEngine:
        if self._engine is None:
            self._engine = CalendarEngine(calendar_inputs_from_connection(self.conn, public_days=()))
        return self._engine

    def _normalization_context(self) -> WorkCalendarNormalizationContext:
        return WorkCalendarNormalizationContext(
            self.conn,
            logger=self.logger,
            periods_json_reader=lambda: self._base_engine().default_period_entry().periods_json,
        )

    @staticmethod
    def normalize(action: str, payload: Any) -> Dict[str, Any]:
        """Private pure input API; see normalize_calendar_input for the complete shapes."""
        return normalize_calendar_input(action, payload)

    def readonly_row_count(self, start_date: str, end_date: str) -> int:
        """只读导出预检：直接按范围数 WorkCalendar 行数，不读永久编号与退役历史。"""
        return self._query.calendar_row_count(start_date, end_date)

    def readonly_rows(self, start_date: str, end_date: str) -> List[Dict[str, Any]]:
        """只读导出下载：直接读取范围内 WorkCalendar 原始行并规范日期键，不读永久编号与退役历史。"""
        rows = self._query.calendar_rows(start_date, end_date)
        for row in rows:
            row["date"] = _date_key(row["date"])
        return rows

    def range_states(self, start_date: str, end_date: str) -> Dict[str, Dict[str, Any]]:
        """Merge raw rows with lifetime refs per date; caller owns one transaction for both reads.

        Tombstones detect absent -> created -> deleted ABA. An absent date has row=None
        and identity=None; a GET never invents a ref. A stored date that is not a real
        local date, or a row whose active refs are not exactly one, is a data conflict.
        """
        self._engine = None
        rows: Dict[str, Dict[str, Any]] = {}
        for row in self._query.calendar_rows(start_date, end_date):
            row["date"] = _date_key(row["date"])
            rows[row["date"]] = row
        histories: Dict[str, List[Dict[str, Any]]] = {}
        for identity in self._query.identity_rows(start_date, end_date):
            identity["entity_key"] = _date_key(identity["entity_key"])
            histories.setdefault(identity["entity_key"], []).append(identity)
        result = {}
        for day in sorted(rows.keys() | histories.keys()):
            row, history = rows.get(day), histories.get(day, [])
            active = [item for item in history if item["active"] == 1]
            if len(active) != (1 if row is not None else 0):
                raise WorkbenchCommandRejected("constraint_conflict", "工作日历记录与编号不一致，请联系维护人员核对。")
            result[day] = {"row": row, "identity": active[0] if active else None, "history": history}
        return result

    @staticmethod
    def stored_day(day: str, states: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
        """某一天存储里的事实：原行、当前永久编号与修订、日期墓碑；states 必须来自同一次 range_states。

        日历文件逐日核对和写入只用这一份；页面与范围预览另在 ``_snapshot`` 里补默认时段和生效投影。"""
        state = states.get(day, {"row": None, "identity": None, "history": []})
        identity = state["identity"]
        return {"date": day, "explicit": state["row"] is not None,
                "calendar_ref": identity["ref"] if identity else None,
                "revision": identity["revision"] if identity else None, **state}

    @classmethod
    def _snapshot(cls, day: str, states: Dict[str, Dict[str, Any]], *, projection: CalendarEngine) -> Dict[str, Any]:
        stored = cls.stored_day(day, states)
        return {**stored, "default_periods": projection.default_periods(),
                "effective": effective_calendar_day(day, stored["row"], projection=projection)}

    def snapshot(self, day: str) -> Dict[str, Any]:
        """Private full guard state, not public DTO: raw row, ref/revision and tombstones.

        ``day`` is the date ``normalize()`` already admitted at the route boundary.
        No record differs from a stored row, even when both compute the same policy.
        Absent rows have no current ref/revision; historical refs remain in history.
        The HTTP owner binds this state to its short-lived write context and passes it to ``apply_checked``.
        """
        if not self.conn.in_transaction:
            raise RuntimeError("日历读取必须在快照事务中执行。")
        states = self.range_states(day, day)
        projection = self.projection(states)
        return self._snapshot(day, states, projection=projection)

    def month(self, year: int, month: int, *, as_of: datetime) -> Dict[str, Any]:
        """Private monthly read: one-based month, one entry per real date, each with its Monday-first weekday.

        Counts/policies use actual domain results, not weekday guesses. No statutory
        holiday feed exists: unconfigured weekdays remain normal domain defaults.
        Rows carry internal revisions for HTTP context assembly, never for public URLs.
        Year and month arrive admitted by the route boundary (``_month_input``).
        """
        first = date(year, month, 1)
        count = calendar.monthrange(year, month)[1]
        last = first.replace(day=count)
        if not self.conn.in_transaction:
            raise RuntimeError("日历读取必须在快照事务中执行。")
        states = self.range_states(first.isoformat(), last.isoformat())
        rows = {day: state["row"] for day, state in states.items() if state["row"] is not None}
        projection = self._base_engine().with_global_rows(rows)
        periods = projection.default_periods()
        days = []
        for offset in range(count):
            day = first + timedelta(days=offset)
            snapshot = self._snapshot(day.isoformat(), states, projection=projection)
            days.append({**snapshot, "day": day.day, "weekday": day.weekday(),
                         "is_weekend": day.weekday() >= 5, "is_today": day == as_of.date()})
        following = self._following_row(last, days[-1])
        if following:
            projection = projection.with_global_rows({**rows, **following})
        return {"year": year, "month": month, "as_of": as_of.isoformat(timespec="seconds"),
                "time_basis": "factory_local", "days": days,
                "previous_month": self._adjacent(year, month, -1), "next_month": self._adjacent(year, month, 1),
                "default_periods": periods, "stats": month_stats(days, projection)}

    def _following_row(self, last: date, tail: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
        """月末班次跨过零点时，才补读次月 1 日那一行：重叠段归它，月合计要扣掉。

        这一行只用于月合计，不进本月的日期状态，也不核对永久引用；读坏了只让合计未知，不牵连本月。
        """
        following = (last + timedelta(days=1)).isoformat()
        if tail["effective"]["window_end"] <= following + "T00:00:00":
            return {}
        # 日期是主键，按这一天查最多一行。
        rows = self._query.calendar_rows(following, following)
        return {following: {**rows[0], "date": following}} if rows else {}

    @staticmethod
    def _adjacent(year: int, month: int, delta: int) -> Dict[str, int]:
        shifted_year, shifted_month = divmod(year * 12 + month - 1 + delta, 12)
        return {"year": shifted_year, "month": shifted_month + 1}

    # ---------- 供日历文件家族使用的公开入口 ----------
    # 文件导入要一次处理上千天，逐日调 snapshot() 会开上千次事务、查上万次库（见 roadmap 4.7），
    # 所以把"一次读回整段（range_states）/ 取一天的存储事实（stored_day）/ 算一天 / 写一天"拆开，由调用方持有一个事务。

    def projection(self, states: Dict[str, Dict[str, Any]]) -> CalendarEngine:
        rows = {day: state["row"] for day, state in states.items() if state["row"] is not None}
        return self._base_engine().with_global_rows(rows)

    def _build_work_row(
        self,
        fields: Dict[str, Any],
        before: Dict[str, Any],
        *,
        context: WorkCalendarNormalizationContext,
    ) -> Tuple[Optional[CalendarRow], Optional[Dict[str, Any]], Optional[PeriodFacts]]:
        row = before["row"]
        if not fields:
            return row, row, None
        if row is not None:
            payload = dict(row)
        else:
            payload = {"date": before["date"]}
            if "type" not in fields:
                default = self._base_engine()._default_for_date(before["date"])
                payload.update(default.to_dict())
                payload["remark"] = None
                # 引擎把没配置的周末推成 weekend；存储只有工作日和假期，周末按假期存。
                if default.day_type == CalendarDayType.WEEKEND.value:
                    payload["day_type"] = CalendarDayType.HOLIDAY.value
        patch = calendar_domain_fields(fields)
        require_periods_when_rest_turns_work(before["date"], row, patch)
        facts: Optional[PeriodFacts] = None
        if "periods" in patch:
            admitted_facts: PeriodFacts = patch.pop("periods")
            payload["periods_json"] = admitted_facts.periods_json
            facts = admitted_facts
        payload.update(patch)
        proposed = self._admin.build_work_calendar_from_payload(payload, context=context)
        return proposed, proposed.to_dict(), facts

    def proposed_row(
        self,
        fields: Dict[str, Any],
        before: Dict[str, Any],
        *,
        context: WorkCalendarNormalizationContext,
        projection: CalendarEngine,
    ) -> Tuple[Optional[CalendarRow], Optional[Dict[str, Any]]]:
        """按领域规则算出这一天保存后的行，并将新时段登记到 ``projection`` 缓存免后续二次解码。

        fields 用的是界面字段名（type/periods/eff/allowNormal/allowUrgent/note），不经过界面的
        输入模型，所以文件可以表达界面表达不了的组合（例如假期带工时），取值合法性由调用方自己校验。
        """
        proposed, row_dict, facts = self._build_work_row(fields, before, context=context)
        if facts is not None:
            projection.register_period_facts(facts)
        return proposed, row_dict

    def _require_write_transaction(self) -> None:
        if not self.conn.in_transaction or not in_transaction_context(self.conn):
            raise RuntimeError("日历写入必须由外层 WorkbenchCommandService 持有写事务。")

    def apply_checked(self, action, normalized_input, before: Dict[str, Any]):
        """Consume the guard's current facts in its same outer command transaction.

        ``action`` is a registered single-day route action (upsert/delete) whose input ``normalize()`` admitted."""
        if action != "upsert":
            return self._write(before, None, None)
        context = self._normalization_context()
        try:
            after, row, _ = self._build_work_row(normalized_input["fields"], before, context=context)
        except ValidationError as exc:
            raise form_field_error(exc) from exc
        return self._write(before, after, row)

    def _write(self, before, after, row) -> WorkbenchCommandOutcome:
        return self.write_days([(before, after, row)])[0]

    def write_days(self, changes, *, include_refs=True):
        """Apply this prepared batch; only returned new refs need a post-write read."""
        self._require_write_transaction()
        results, calendars, deleted, created = [], [], [], []
        for before, after, row in changes:
            day, ref = before["date"], before["calendar_ref"]
            changed = row != before["row"]
            results.append(WorkbenchCommandOutcome("committed" if changed else "unchanged",
                                                   {"date": day, "calendar_ref": ref}))
            if not changed:
                continue
            if after is None:
                deleted.append(day)
            else:
                calendars.append(after)
                if ref is None and include_refs:
                    created.append(day)
        repo = self._admin.repo
        if calendars:
            repo.upsert_many(calendars)
        if deleted:
            repo.delete_many(deleted)
        if calendars or deleted:
            self._engine = None
        refs = self._query.created_refs("calendar", created) if created else {}
        for outcome in results:
            if include_refs and outcome.result == "committed" and outcome.data["calendar_ref"] is None:
                outcome.data["calendar_ref"] = refs[outcome.data["date"]]
        return results

    def _preview_days(
        self,
        request: Dict[str, Any],
        *,
        proposed_fields: Dict[str, Any],
        expected: Optional[CalendarRangePreview] = None,
        context: WorkCalendarNormalizationContext,
    ) -> Dict[str, Any]:
        dates = expected.dates if expected is not None else calendar_range_dates(request)
        states = self.range_states(request["start_date"], request["end_date"])
        projection = self.projection(states)
        days, calendars = [], []
        for index, day in enumerate(dates):
            before = self._snapshot(day, states, projection=projection)
            if expected is not None and before != expected.days[index]["before"]:
                raise WorkbenchCommandRejected("snapshot_stale", "范围里的日历已经变了，请重新点「预览变更」。")
            if request["operation"] == "upsert":
                try:
                    model, row = self.proposed_row(
                        proposed_fields, before, context=context, projection=projection
                    )
                except ValidationError as exc:
                    raise form_field_error(exc) from exc
                after_effective = (
                    before["effective"]
                    if row == before["row"]
                    else effective_calendar_day(day, model, projection=projection)
                )
            else:
                model = row = None
                after_effective = (
                    before["effective"]
                    if before["row"] is None
                    else effective_calendar_day(day, None, projection=projection)
                )
            after = {
                "explicit": row is not None,
                "row": row,
                "default_periods": projection.default_periods(),
                "effective": after_effective,
            }
            if expected is not None and after != expected.days[index]["after"]:
                raise WorkbenchCommandRejected("snapshot_stale", "范围里的日历或命中的日期已经变了，请重新点「预览变更」。")
            calendars.append(model)
            days.append({"date": day, "before": before, "after": after})
        return {"request": request, "dates": dates, "days": days, "calendars": calendars}

    def preview(self, payload: Dict[str, Any], *, now: datetime) -> CalendarRangePreview:
        """Read-only bounded preview. No placeholder rows, business writes or long lock.

        Weekday/weekend means Gregorian Mon-Fri/Sat-Sun, including configured holidays
        and overtime, exactly as the prototype. Conflicting hidden shift windows reject
        the preview instead of advertising hours that the domain would not save.
        """
        admitted = self.normalize("preview", payload)
        public_request = calendar_command_json(admitted)
        proposed_fields = admitted["fields"]
        with self._tx.transaction():
            context = self._normalization_context()
            facts = self._preview_days(
                public_request, proposed_fields=proposed_fields, context=context
            )
        return CalendarRangePreview(
            preview_ref=uuid.uuid4().hex,
            created_at=now.isoformat(timespec="seconds"),
            expires_at=(now + timedelta(seconds=CALENDAR_PREVIEW_TTL_SECONDS)).isoformat(timespec="seconds"),
            request=facts["request"],
            proposed_fields=proposed_fields,
            dates=facts["dates"],
            days=facts["days"],
        )

    def confirm(self, preview: CalendarRangePreview) -> WorkbenchCommandOutcome:
        """Private confirm callback, inside the same outer write transaction and receipt.

        Revalidate current calendar facts before any writes; TTL liveness is owned by the preview registry guard.
        Any later failure propagates to the owner for whole-batch rollback.
        A stale preview never silently selects fresh dates or substitutes another ref.
        """
        self._require_write_transaction()
        context = self._normalization_context()
        current = self._preview_days(
            preview.request,
            proposed_fields=preview.proposed_fields,
            expected=preview,
            context=context,
        )
        results = self.write_days(
            [(item["before"], model, item["after"]["row"]) for item, model in zip(current["days"], current["calendars"])]
        )
        return WorkbenchCommandOutcome("committed" if any(item.result == "committed" for item in results) else "unchanged",
                                       {"dates": [{**item.data, "result": item.result} for item in results]})
