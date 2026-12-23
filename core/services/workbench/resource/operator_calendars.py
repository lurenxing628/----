"""个人工作日历的工作台适配层。只改一个人的日历，不碰全局日历和班次档案。

个人日历会整体盖过班次轮换：排产读到某人某天的个人日历行时，就不再叠加他的班次档案。所以这一层
必须把"哪些天有个人行"如实报给界面，绝不凭空补行，也绝不把默认规则固化成数据。

范围维护是这一层存在的另一半理由：一段请假或加班不用逐日填，导错一年也不用逐日改或者删人。设置按所选范围
逐日展开（含还没有个人行的日期），每天与单日保存同一构造；清除只删命中日期里已有的个人行。
"""

from __future__ import annotations

import calendar as calendar_module
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from core.errors import ValidationError
from core.infrastructure.transaction import in_transaction_context
from core.infrastructure.workbench_metadata_schema import entity_key
from core.models.calendar import OperatorCalendar
from core.models.calendar_periods import PeriodFacts, PeriodFactsCache, decode_period_facts
from core.models.duration import bp_to_ratio
from core.models.workbench_calendar import (
    calendar_date,
    calendar_domain_fields,
    calendar_range_dates,
    form_field_error,
    require_periods_when_rest_turns_work,
)
from core.models.workbench_command import WorkbenchCommandOutcome, WorkbenchCommandRejected
from core.models.workbench_operator_calendar import normalize_operator_calendar_input
from data.repositories.workbench_calendar_query_repo import WorkbenchCalendarQueryRepository

from .calendar_admin import CalendarAdmin, CalendarNormalizationContext, read_holiday_efficiency_value
from .calendar_defaults import WorkbenchCalendarDefaultsService
from .calendar_reading import is_working_row

#: 对外照原样给出的行字段；效率另按比值给出（``public_day``）。
_PUBLIC_FIELDS = ("day_type", "allow_normal", "allow_urgent", "remark")


def date_key(value: Any) -> str:
    """存储个人日历行的日期原文须是日历日期规则认可的 ISO 日期，原样返回；读不出是存储冲突，不当作输入错误。"""
    try:
        return calendar_date(value)
    except ValidationError as exc:
        raise WorkbenchCommandRejected("constraint_conflict", "存储的个人日历日期无效，不能当作本地日期读取。") from exc


class WorkbenchOperatorCalendarService:
    def __init__(self, conn, operator_code: str, logger=None, *, calendar_admin: Optional[CalendarAdmin] = None):
        self.conn = conn
        self.operator_code = operator_code
        self.logger = logger
        self._admin = CalendarAdmin(conn, logger=logger) if calendar_admin is None else calendar_admin
        self._periods = PeriodFactsCache()
        self._query = WorkbenchCalendarQueryRepository(conn, logger=logger)

    def _normalization_context(self) -> CalendarNormalizationContext:
        return CalendarNormalizationContext(read_holiday_efficiency_value(self.conn, self.logger))

    @staticmethod
    def normalize(action: str, payload: Any) -> Dict[str, Any]:
        return normalize_operator_calendar_input(action, payload)

    # ---------- 读 ----------

    def range_states(self, start_date: str, end_date: str) -> Dict[str, Dict[str, Any]]:
        """这段日期里这个人已经单独设过的天；没设过的日期不出现在结果里。"""
        return self.states_from_rows(
            self._query.operator_calendar_rows(self.operator_code, start_date, end_date),
            self._query.operator_identity_rows(self.operator_code, start_date, end_date),
        )

    @staticmethod
    def states_from_rows(calendar_rows, identities) -> Dict[str, Dict[str, Any]]:
        """单人读取和文件批读共用同一条日期、永久编号与历史状态规则。"""
        rows: Dict[str, Dict[str, Any]] = {}
        for row in calendar_rows:
            rows[date_key(row["date"])] = row
        histories: Dict[str, List[Dict[str, Any]]] = {}
        for identity in identities:
            day = date_key(identity["entity_key"].split(":", 1)[1])
            histories.setdefault(day, []).append(identity)
        result: Dict[str, Dict[str, Any]] = {}
        for day in sorted(rows.keys() | histories.keys()):
            row, history = rows.get(day), histories.get(day, [])
            active = [item for item in history if item["active"] == 1]
            if len(active) != (1 if row is not None else 0):
                raise WorkbenchCommandRejected("constraint_conflict", "个人日历与永久编号不一致，请检查数据后重试。")
            result[day] = {"row": row, "identity": active[0] if active else None, "history": history}
        return result

    @staticmethod
    def _raw_day(day: str, states: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
        """这一天的原始日历事实：个人行、有效永久编号和全部编号历史；没单独设过也没有历史的日子三项都空。"""
        state = states.get(day)
        return {"date": day, "row": None, "identity": None, "history": []} if state is None else {"date": day, **state}

    @staticmethod
    def _identified(raw: Dict[str, Any]) -> Dict[str, Any]:
        """原始事实加上写入要用的派生项：是否单独设过与永久编号。"""
        identity = raw["identity"]
        return {**raw, "explicit": raw["row"] is not None, "calendar_ref": identity["ref"] if identity else None}

    def _listed_state(self, raw: Dict[str, Any]) -> Dict[str, Any]:
        """月历和范围预检列出的一天：单独设置过的行经时段缓存解码一次时段，月合计和 public_day 共用这一份。"""
        row = raw["row"]
        return {
            **self._identified(raw),
            "periods": None if row is None else self._periods.get(row["periods_json"]).period_dicts(),
        }

    def _require_read_transaction(self) -> None:
        if not self.conn.in_transaction:
            raise RuntimeError("个人日历读取必须在快照事务中执行。")

    def _month_raw(self, year: int, month: int) -> Tuple[List[date], Dict[str, Any]]:
        self._require_read_transaction()
        first = date(year, month, 1)
        dates = [first + timedelta(days=offset) for offset in range(calendar_module.monthrange(year, month)[1])]
        iso_dates = [day.isoformat() for day in dates]
        states = self.range_states(iso_dates[0], iso_dates[-1])
        return dates, {"year": year, "month": month, "days": [self._raw_day(day, states) for day in iso_dates]}

    def month_facts(self, year: int, month: int) -> Dict[str, Any]:
        """一个月的原始日历事实：年月和这个月每天的原始事实，不读默认时段、不解码时段、不做展示。

        月读的展示和写票、单日写保护核对的写票都从这一份算。年月由调用方边界准入：月读路由 ``_month_input``，
        单日写保护取 ``calendar_date`` 准入后的日期。"""
        return self._month_raw(year, month)[1]

    def month(self, year: int, month: int, *, as_of: datetime) -> Dict[str, Any]:
        """一个月的个人日历。没有单独设置的日期只回 explicit=False，不替排产猜它当天怎么上班。

        ``facts`` 是展示所依据的 ``month_facts``，月读按它签写票。"""
        dates, facts = self._month_raw(year, month)
        default_periods = WorkbenchCalendarDefaultsService(self.conn).snapshot().facts.period_dicts()
        today = as_of.date()
        days = []
        for day, raw in zip(dates, facts["days"]):
            days.append(
                {
                    **self._listed_state(raw),
                    "day": day.day,
                    "weekday": day.weekday(),
                    "is_weekend": day.weekday() >= 5,
                    "is_today": day == today,
                }
            )
        return {
            "operator_code": self.operator_code,
            "year": year,
            "month": month,
            "as_of": as_of.isoformat(timespec="seconds"),
            "time_basis": "factory_local",
            "days": days,
            "default_periods": default_periods,
            "facts": facts,
            "previous_month": self._adjacent(year, month, -1),
            "next_month": self._adjacent(year, month, 1),
            "stats": {
                "configured": sum(day["explicit"] for day in days),
                "work_days": sum(is_working_row(day["row"], day["periods"]) for day in days if day["explicit"]),
            },
        }

    def checked_day(self, facts: Dict[str, Any], day: str) -> Dict[str, Any]:
        """单日写保护核对过 ``facts``（``month_facts``）之后，这一天写入前的状态。"""
        return self._identified(next(raw for raw in facts["days"] if raw["date"] == day))

    @staticmethod
    def _adjacent(year: int, month: int, delta: int) -> Optional[Dict[str, int]]:
        shifted_year, shifted_month = divmod(year * 12 + month - 1 + delta, 12)
        return {"year": shifted_year, "month": shifted_month + 1} if 1 <= shifted_year <= 9999 else None

    # ---------- 供日历文件家族使用的公开入口 ----------
    # 文件导入要一次处理很多人很多天，逐日调 snapshot() 会开上千次事务、查上万次库，
    # 所以这三个入口把"一次读回整段 / 算一天 / 写一天"拆开，由调用方持有一个事务。

    def day_state(self, day: str, states: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
        """这个人某一天的完整状态。states 必须来自同一次 range_states。"""
        return self._identified(self._raw_day(day, states))

    def _prepare_operator_payload(
        self, patch: Dict[str, Any], before: Dict[str, Any]
    ) -> Tuple[Dict[str, Any], Optional[PeriodFacts]]:
        """``patch`` 是这次修改映射成日历领域列后的结果（``calendar_domain_fields``），这里只读不改：范围设置逐日共用同一份。"""
        row = before["row"]
        payload: Dict[str, Any] = {"operator_id": self.operator_code, "date": before["date"]}
        if row is not None:
            payload.update(
                {key: row[key] for key in ("day_type", "efficiency_bp", "allow_normal", "allow_urgent", "remark")}
            )
        if row is None and patch["day_type"] == "workday" and "periods" not in patch:
            raise ValidationError("上班的日子必须填写工作时段。", field="periods")
        require_periods_when_rest_turns_work(before["date"], row, patch)
        payload.update(patch)
        facts: Optional[PeriodFacts] = None
        if "periods" in patch:
            admitted_facts: PeriodFacts = payload.pop("periods")
            payload["periods_json"] = admitted_facts.periods_json
            facts = admitted_facts
        elif row is not None:
            payload["periods_json"] = row["periods_json"]
        return payload, facts

    def proposed_row(
        self,
        fields: Dict[str, Any],
        before: Dict[str, Any],
        *,
        context: CalendarNormalizationContext,
        periods: PeriodFactsCache,
    ) -> OperatorCalendar:
        """以这一天的原行为基底再打补丁，没给的项保持原样，并复用和登记 ``periods`` 时段缓存。

        新增上班的一天必须填工作时段（没有个人行的日子按班次或全局日历走，不替它套默认时段）；
        原来是假期的一天改成上班同样必须填。显式空数组表示明确零工时。
        """
        payload, facts = self._prepare_operator_payload(calendar_domain_fields(fields), before)
        if facts is not None:
            periods.register(facts)
        elif before["row"] is not None:
            periods.get(payload["periods_json"])
        return self._admin.build_operator_calendar_from_payload(payload, context=context)

    # ---------- 写 ----------

    def _require_write_transaction(self) -> None:
        if not self.conn.in_transaction or not in_transaction_context(self.conn):
            raise RuntimeError("个人日历写入必须由外层 WorkbenchCommandService 持有写事务。")

    def apply_checked(self, action, normalized_input, before):
        """The guard has already read and bound this day's facts under this command lock.

        ``action`` 是路由注册的单日动作（upsert/delete），入参已经 ``normalize()`` 准入。"""
        if action != "upsert":
            return self._write(before, None)
        context = self._normalization_context()
        try:
            row_payload, facts = self._prepare_operator_payload(
                calendar_domain_fields(normalized_input["fields"]), before
            )
            if facts is None and before["row"] is not None:
                decode_period_facts(row_payload["periods_json"])
            after = self._admin.build_operator_calendar_from_payload(row_payload, context=context)
        except ValidationError as exc:
            # 表单入口：领域规则报的中立字段名在这里映射成界面路径。
            raise form_field_error(exc) from exc
        return self._write(before, after)

    def _write(self, before, after) -> WorkbenchCommandOutcome:
        return self.write_days([(before, after)])[0]

    def write_days(self, changes):
        self._require_write_transaction()
        results, calendars, deleted, created = [], [], [], []
        for before, after in changes:
            day, ref = before["date"], before["calendar_ref"]
            row = None if after is None else after.to_dict()
            changed = row != before["row"]
            results.append(
                WorkbenchCommandOutcome("committed" if changed else "unchanged", {"date": day, "calendar_ref": ref})
            )
            if not changed:
                continue
            if after is None:
                deleted.append((self.operator_code, day))
            else:
                calendars.append(after)
                if ref is None:
                    created.append(entity_key(self.operator_code, day))
        repo = self._admin.operator_calendar_repo
        if calendars:
            repo.upsert_many(calendars)
        if deleted:
            repo.delete_many(deleted)
        refs = self._query.created_refs("operator_calendar", created) if created else {}
        for outcome in results:
            if outcome.result == "committed" and outcome.data["calendar_ref"] is None:
                outcome.data["calendar_ref"] = refs[entity_key(self.operator_code, outcome.data["date"])]
        return results

    def range_plan(
        self, request: Dict[str, Any]
    ) -> Tuple[List[Tuple[Dict[str, Any], Optional[OperatorCalendar]]], List[Dict[str, Any]]]:
        """范围设置或清除逐日的写入前状态与写入后的行，以及写票要绑定的逐日事实。预检与写锁内确认各算一次。

        ``request`` 是路由边界 ``normalize("range", ...)`` 交出的范围操作。按「应用到」展开日期（``calendar_range_dates``）：
        设置覆盖每一个选中日期，含还没有个人行的日子，每天以原行为基底套同一份已准入字段，与单日保存同一构造；
        清除只取其中已有个人行的日子，写入后为 None。逐日事实是原始状态加写入后的行：新增的休息日效率取当时的
        假期默认效率，默认效率变了，写入后的行跟着变，写票随之作废。"""
        self._require_read_transaction()
        states = self.range_states(request["start_date"], request["end_date"])
        dates = calendar_range_dates(request)
        changes: List[Tuple[Dict[str, Any], Optional[OperatorCalendar]]]
        if request["operation"] == "delete":
            # 只从这段日期读到的个人行里挑选中的日子，没有个人行的日子不构造状态。
            selected = set(dates)
            changes = [
                (self._identified(self._raw_day(day, states)), None)
                for day, state in states.items()
                if state["row"] is not None and day in selected
            ]
        else:
            patch = calendar_domain_fields(request["fields"])
            context = self._normalization_context()
            changes = []
            for day in dates:
                before = self._identified(self._raw_day(day, states))
                payload, _facts = self._prepare_operator_payload(patch, before)
                changes.append((before, self._admin.build_operator_calendar_from_payload(payload, context=context)))
        facts = [{**before, "after": None if after is None else after.to_dict()} for before, after in changes]
        return changes, facts

    def preview_range(self, request: Dict[str, Any]) -> Dict[str, Any]:
        """只读：这次范围设置或清除逐日会写成什么样。每天给出结果（new/update/unchanged/delete）与前后两份对外投影；
        ``facts`` 是预检所依据的 ``range_plan`` 逐日事实，预检按它签写票。"""
        _changes, facts = self.range_plan(request)
        days = [self._preview_day(day) for day in facts]
        return {
            "days": days,
            "facts": facts,
            "counts": {"selected": len(days), "changed": sum(day["result"] != "unchanged" for day in days)},
        }

    def _preview_day(self, day: Dict[str, Any]) -> Dict[str, Any]:
        before, after = self.public_day(self._listed_state(day)), day["after"]
        if after is None:
            return {"date": day["date"], "result": "delete", "before": before, "after": None}
        result = "new" if day["row"] is None else "unchanged" if after == day["row"] else "update"
        return {
            "date": day["date"],
            "result": result,
            "before": before,
            "after": self.public_day(self._listed_state({**day, "row": after})),
        }

    def apply_range(self, changes) -> WorkbenchCommandOutcome:
        """写锁内 ``range_plan`` 核对过写票后的逐日结果，一次批量写入。"""
        results = self.write_days(changes)
        return WorkbenchCommandOutcome(
            "committed" if any(item.result == "committed" for item in results) else "unchanged",
            {"dates": [{**item.data, "result": item.result} for item in results]},
        )

    @staticmethod
    def public_day(state: Dict[str, Any]) -> Dict[str, Any]:
        """对外投影：只暴露这一天的业务字段与是否单独设置，不暴露内部修订号以外的元数据；效率是比值（0.8 即 80%）。"""
        row = state["row"]
        fields: Dict[str, Any] = (
            {key: row[key] for key in _PUBLIC_FIELDS} if row is not None else dict.fromkeys(_PUBLIC_FIELDS)
        )
        fields["efficiency"] = bp_to_ratio(row["efficiency_bp"]) if row is not None else None
        return {
            "date": state["date"],
            "explicit": state["explicit"],
            "calendar_ref": state["calendar_ref"],
            "periods": state["periods"],
            **fields,
        }
