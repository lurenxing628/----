"""个人工作日历的文件预检与确认。只改文件里列出的"那个人那一天"，别人和别的日期完全不动。

和全局日历文件一样不做删除：要取消某几天的特殊安排，用人员详情里的按日期范围清除。

取值校验在这里做，领域一致性交给 `WorkbenchOperatorCalendarService`，与人员详情的面板走同一条链路，
所以界面存不了的组合文件也存不了。工时不是可填列：它由工作时段算出来，导出时作为只读列带出。
"""

from dataclasses import dataclass
from datetime import date
from operator import attrgetter
from typing import Any, Dict, List, Optional, Sequence, Tuple, cast

from core.errors import ValidationError
from core.infrastructure.transaction import TransactionManager
from core.models.calendar import OperatorCalendar
from core.models.calendar_period_columns import export_period_columns
from core.models.calendar_periods import PeriodFactsCache, apply_rest_day_rules
from core.models.duration import admit_efficiency_bp
from core.models.workbench_action_values import AtomicActionPreview
from core.models.workbench_calendar import operator_clock
from core.models.workbench_calendar_file import (
    CLOCK_FIELDS,
    CODE_FIELDS,
    DATE_FIELDS,
    ENUMS,
    NULL_ONLY_FOR_REMARK,
    NULLABLE,
    NUMERIC,
    READONLY,
    file_columns,
    import_request,
)
from core.models.workbench_command import (
    WorkbenchCommandOutcome,
    WorkbenchCommandRejected,
)
from core.models.workbench_resource_action import reject_action_row
from core.models.workbench_resource_file_source import PreparedImportSource
from core.models.workbench_resource_input import (
    PYTHON38_ISSPACE_CHARS,
    has_surrounding_py_space,
    resource_text,
)
from core.models.workbench_resource_query import ResourcePageRequest
from core.models.workbench_table_descriptor import WHITESPACE_ONLY_CELL_MESSAGE
from core.models.workbench_terms import MAINTENANCE_ENTRY_PATHS
from core.services.workbench.command_prefetch import write_stamp
from data.repositories.workbench_calendar_query_repo import WorkbenchCalendarQueryRepository
from data.repositories.workbench_resource_file_repo import WorkbenchResourceFileRepository

from ..calendar_admin import CalendarAdmin, CalendarNormalizationContext, read_holiday_efficiency_value
from ..operator_calendars import WorkbenchOperatorCalendarService, date_key
from ..queries import WorkbenchResourceQueryService
from .file_codec import read_calendar_file, read_clock, read_date
from .file_writer import number_text, percent_text
from .files import (
    DAY_TYPE_TEXT,
    YES_NO_TEXT,
    PreparedCalendarRow,
    PreparedImportConfirm,
    check_calendar_file_span,
    file_error_field,
    import_outcome,
    materialize_prepared_row,
    prepare_static_calendar_rows,
    row_blocked,
    schedulable_hours,
    zero_hour_workday_note,
)

KIND = "operator_calendar"


@dataclass(frozen=True)
class OperatorCalendarFileReading:
    """一个读事务里读回的个人日历文件事实：文件涉及工号的人员原行与永久编号历史、
    能对上人员的未阻断行按精确 (工号, 日期) 读回的日历状态，以及假期默认效率。"""

    operators: Dict[str, Dict[str, Any]]
    histories: Dict[str, List[Dict[str, Any]]]
    states: Dict[str, Dict[str, Dict[str, Any]]]
    context: CalendarNormalizationContext


class WorkbenchOperatorCalendarFileService:
    def __init__(self, conn, logger=None):
        self.conn, self.kind = conn, KIND
        self.logger = logger
        self.repo = WorkbenchResourceFileRepository(conn, logger)
        self._query = WorkbenchCalendarQueryRepository(conn, logger)
        self.tx = TransactionManager(conn)
        self._calendars: Dict[str, WorkbenchOperatorCalendarService] = {}
        self._calendar_admin = CalendarAdmin(conn, logger=logger)
        self._periods = PeriodFactsCache()

    def _calendar(self, operator_code: str) -> WorkbenchOperatorCalendarService:
        if operator_code not in self._calendars:
            self._calendars[operator_code] = WorkbenchOperatorCalendarService(
                self.conn,
                operator_code,
                self.logger,
                calendar_admin=self._calendar_admin,
            )
        return self._calendars[operator_code]

    def _reader(self):
        return WorkbenchResourceQueryService(self.conn, "operator", self.logger)

    # ---------- 导入 ----------

    def _prepare_source(self, content, *, file_format, mode):
        request = import_request(self.kind, file_format, mode)
        source, notices = read_calendar_file(self.kind, content, file_format)
        prepared_rows = prepare_static_calendar_rows(
            self.kind, source, self._value, duplicate_subject="同一个人的同一个日期"
        )
        return PreparedImportSource.build(request, prepared_rows, notices, row_number=attrgetter("row"))

    def preview_import(self, content, *, file_format, mode):
        return self.preview_source(self._prepare_source(content, file_format=file_format, mode=mode))

    def preview_source(self, prepared: PreparedImportSource):
        """按保留源重跑导入预检：文件不再读一遍，库里的现状在一个短读事务里读回、读事务外重新核对（剔错重检走这里）。"""
        with self.tx.transaction():
            reading = self._read(prepared.parsed()[0])
        return self._preview_import(prepared, reading)[0]

    def prepare_confirm(self, preview) -> Tuple[PreparedImportConfirm, Any]:
        """确认的第一、二阶段：短读事务读回文件涉及的人员与日历事实并取写入标记，读事务外按保留源重算预检、与原预检整批核对。"""
        with self.tx.transaction():
            reading = self._read(preview.source.parsed()[0])
            stamp = write_stamp(self.conn)
        current, models = self._preview_import(preview.source, reading)
        body = preview.check_current(current)
        calendars = [models[row["row"]] for row in body["rows"] if row["result"] != "unchanged"]
        return PreparedImportConfirm(calendars, import_outcome(body)), stamp

    def apply_confirm(self, prepared: PreparedImportConfirm) -> WorkbenchCommandOutcome:
        """确认第三阶段：写锁内只写已核对的个人日历行。"""
        if not self.conn.in_transaction:
            raise RuntimeError("个人日历文件导入确认必须在外层工作台写事务中执行。")
        if prepared.writes:
            self._calendar_admin.operator_calendar_repo.upsert_many(prepared.writes)
        return prepared.outcome

    def _preview_import(self, prepared: PreparedImportSource, reading: OperatorCalendarFileReading):
        request = prepared.request()
        specs, notices = prepared.parsed()
        rows = [materialize_prepared_row(spec) for spec in specs]
        self._resolve_operators(rows, reading)
        for row, spec in zip(rows, specs):
            if not row_blocked(row):
                self._classify(row, spec, reading.states, context=reading.context)
        calendars = {row["row"]: row.pop("calendar") for row in rows if "calendar" in row}
        return AtomicActionPreview.build(self.kind + ".import", request, rows, notices, source=prepared), calendars

    def _read(self, specs: Sequence[PreparedCalendarRow]) -> OperatorCalendarFileReading:
        """在调用方读事务里按文件里的工号分块读人员原行与编号历史，再只为能对上人员的未阻断行读日历状态。"""
        codes = sorted({spec.values["operator_code"] for spec in specs if not spec.errors})
        operators = self.repo.raw_many("operator", codes)
        histories = self.repo.identity_histories("operator", codes)
        resolved = [spec for spec in specs if not spec.errors and spec.values["operator_code"] in operators]
        return OperatorCalendarFileReading(
            operators,
            histories,
            self._load_states(resolved),
            CalendarNormalizationContext(read_holiday_efficiency_value(self.conn, self.logger)),
        )

    def _value(self, key: str, raw: Any) -> Any:
        if raw is None:
            if key not in NULLABLE[self.kind]:
                raise ValidationError(
                    NULL_ONLY_FOR_REMARK + "。要取消这一天的安排请到人员详情里按日期范围清除。", field=key
                )
            return None
        if key in CODE_FIELDS[self.kind]:
            return self._code(raw, key)
        if key in DATE_FIELDS[self.kind]:
            return read_date(raw, key)
        if key in CLOCK_FIELDS[self.kind]:
            return operator_clock(read_clock(raw, key), key)
        if key in NUMERIC[self.kind]:
            return admit_efficiency_bp(raw, field=key, scale="percent")
        if key in ENUMS:
            return self._choice(raw, key)
        text = str(raw).strip(PYTHON38_ISSPACE_CHARS) if not isinstance(raw, str) else raw.strip(PYTHON38_ISSPACE_CHARS)
        if not text:
            # 与全局日历同一口径：空格子是"保持原样"，纯空格原来被当成"清除"，
            # 两者在文件里看不出区别。
            raise ValidationError(WHITESPACE_ONLY_CELL_MESSAGE, field=key)
        return text

    @staticmethod
    def _code(raw: Any, key: str) -> str:
        resource_text(raw, key)
        return cast(str, raw)

    @staticmethod
    def _choice(raw: Any, key: str) -> str:
        text = raw.strip() if type(raw) is str else raw
        if text not in ENUMS[key]:
            raise ValidationError("只能填：" + " / ".join(ENUMS[key]) + "。", field=key)
        return ENUMS[key][text]

    @staticmethod
    def _resolve_operators(rows, reading: OperatorCalendarFileReading) -> None:
        """未阻断行对上读回的人员原行；对不上的工号这一行就不导入。"""
        for row in rows:
            if row_blocked(row):
                continue
            code = row["values"]["operator_code"]
            raw = reading.operators.get(code)
            if raw is None:
                message = (
                    "工号不能有首尾空格，请修正后重新导入。"
                    if has_surrounding_py_space(code)
                    else "系统里找不到这个工号，这一行没有导入。请先在「"
                    + MAINTENANCE_ENTRY_PATHS["operator"]
                    + "」维护好再导入。"
                )
                reject_action_row(row, message, field="operator_code")
                continue
            row["expected"] = {"operator": raw, "operator_history": reading.histories[code]}
            row["values"]["operator_label"] = raw["name"]

    def _load_states(self, specs: Sequence[PreparedCalendarRow]) -> Dict[str, Dict[str, Dict[str, Any]]]:
        """按精确 (工号, 日期) 成对分块读回日历和永久编号历史（含墓碑）。"""
        if not specs:
            return {}
        active_days = [cast(date, spec.parsed_day) for spec in specs]
        check_calendar_file_span(min(active_days), max(active_days))
        return self._states_for_pairs([(spec.values["operator_code"], spec.values["date"]) for spec in specs])

    def _states_for_pairs(self, pairs: Sequence[Tuple[str, str]]) -> Dict[str, Dict[str, Dict[str, Any]]]:
        # 同一个人同一天的重复行已在静态准入时全部标错，未阻断行的 (工号, 日期) 两两不同。
        rows = self._query.operator_calendar_rows_for_pairs(pairs)
        histories = self._query.operator_identity_rows_for_pairs(pairs)
        return {code: WorkbenchOperatorCalendarService.states_from_rows(rows[code], histories[code]) for code in rows}

    def _classify(self, row, spec: PreparedCalendarRow, states, *, context) -> None:
        code, day = row["values"]["operator_code"], row["values"]["date"]
        calendar = self._calendar(code)
        before = calendar.day_state(day, states[code])
        fields = self._fields_for(row, spec, before)
        if fields is None:
            return
        after = self._after_row(row, calendar, fields, before, context=context)
        if after is None:
            return
        row["expected"] = {**row["expected"], "state": before}
        row["calendar"] = after
        row["input"] = after.to_dict()
        self._describe(row, before, row["input"])

    def _fields_for(self, row, spec: PreparedCalendarRow, before) -> Optional[Dict[str, Any]]:
        """把这一行的取值翻成人员详情用的字段名；人员详情存不了的组合在这里就挡住，返回 None。"""
        if spec.period_error is not None:
            reject_action_row(row, spec.period_error[0], field=spec.period_error[1])
            return None
        fields = dict(spec.ui_fields)
        try:
            if spec.period_facts is not None:
                fields["periods"] = spec.period_facts
            fields.setdefault("type", "rest" if (before["row"] or {}).get("day_type") == "holiday" else "work")
            if fields["type"] == "rest":
                apply_rest_day_rules(fields)
        except ValidationError as exc:
            reject_action_row(row, exc.message, field=file_error_field(exc.field, row["values"]))
            return None
        return fields

    def _after_row(
        self,
        row,
        calendar,
        fields,
        before,
        *,
        context,
    ) -> Optional[OperatorCalendar]:
        """交给人员详情那条链算出保存后的行；它不认的组合按原因标红这一行。"""
        try:
            return calendar.proposed_row(fields, before, context=context, periods=self._periods)
        except WorkbenchCommandRejected as exc:
            reject_action_row(row, str(exc), code=exc.code, field="date")
        except ValidationError as exc:
            reject_action_row(row, exc.message, field=file_error_field(exc.field, row["values"]))
        return None

    def _describe(self, row, before, after) -> None:
        label = row["values"]["operator_label"]
        row["before"] = self._public(before["row"], label)
        row["after"] = self._public(after, label)
        row["action"] = "create" if before["row"] is None else "update"
        if before["row"] is None:
            row["result"] = "new"
        else:
            writable = [
                key
                for key in file_columns(self.kind)
                if key not in READONLY[self.kind] and key not in ("operator_code", "date")
            ]
            row["changes"] = {
                key: {"before": row["before"][key], "after": row["after"][key]}
                for key in writable
                if row["before"][key] != row["after"][key]
            }
            row["result"] = "update" if row["changes"] else "unchanged"
        self._add_notes(row, after)

    def _add_notes(self, row, after) -> None:
        # 不写入的行不提醒、也不要求确认，与全局日历文件和关系文件同一口径。
        if row["result"] == "unchanged":
            return
        # 要写入的每一行都要说明它会盖过班次轮换，不然用户看不出导进去的代价。
        row["notes"].append("这一天这个人整天按这里的安排排产，不再套用他的班次轮换，也不看全局工作日历。")
        # 工作时段数填 0 又把类型填成工作日，会存成 0 工时的工作日；与全局日历文件同样在预检里说清楚。
        periods = self._periods.get(after["periods_json"]).periods
        zero_hours = zero_hour_workday_note(after, periods, "这个人")
        if zero_hours is not None:
            row["notes"].append(zero_hours)
        row["requires_confirmation"] = True

    def _public(self, row: Optional[Dict[str, Any]], label: Optional[str]) -> Optional[Dict[str, Any]]:
        """把领域行翻成文件列口径，导出、预检对比、回导用的是同一份翻译。"""
        if row is None:
            return None
        facts = self._periods.get(row["periods_json"])
        return {
            "operator_code": row["operator_id"],
            "date": row["date"],
            "day_type": DAY_TYPE_TEXT[row["day_type"]],
            "efficiency": percent_text(row["efficiency_bp"]),
            "allow_normal": YES_NO_TEXT[row["allow_normal"]],
            "allow_urgent": YES_NO_TEXT[row["allow_urgent"]],
            "remark": row["remark"],
            "operator_label": label,
            "shift_hours": number_text(schedulable_hours(row, facts)),
            **export_period_columns(facts.periods),
        }

    # ---------- 导出 ----------

    def export_codes(self, selected_refs) -> List[str]:
        """本次读事务里导出的人员工号：给了已准入的 refs 就逐个核对仍在，None 表示当前全部人员（无序唯一工号）。"""
        reader = self._reader()
        if selected_refs is not None:
            return [identity.entity_key for identity in reader.resolve_refs(selected_refs)]
        return reader.repo.toolbar_keys(ResourcePageRequest(kind="operator"))

    def _rows_for(self, start_date: str, end_date: str, codes: Sequence[str]):
        """只导出这段时间里单独设置过的日期；直接消费只读行与人员名称，不搭建永久编号与退役历史闭包。"""
        ordered_codes = sorted(codes)
        if not ordered_codes:
            return []
        operators = self.repo.raw_many("operator", ordered_codes)
        rows_by_code = self._query.operator_calendar_rows_many(ordered_codes, start_date, end_date)
        result = []
        for code in ordered_codes:
            label = operators[code]["name"]
            for row in rows_by_code[code]:
                date_key(row["date"])
                result.append(self._public(row, label))
        return result

    def preview_export(self, *, start_date: str, end_date: str, codes: Sequence[str]) -> int:
        if not self.conn.in_transaction:
            raise RuntimeError("个人日历范围读取必须在快照事务中执行。")
        return self._query.operator_calendar_row_count(codes, start_date, end_date)

    def export_rows(self, start_date: str, end_date: str, *, codes: Sequence[str]):
        if not self.conn.in_transaction:
            raise RuntimeError("个人日历范围读取必须在快照事务中执行。")
        return self._rows_for(start_date, end_date, codes)
