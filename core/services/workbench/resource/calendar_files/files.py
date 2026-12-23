"""全局工作日历的文件预检与确认。只改文件里列出的日期，没列出的日期完全不动。

文件不做删除：把某一天恢复成默认规则要用日历页的范围清除。这样文件里少写一天永远是安全的，
不会因为漏抄一行就把配置抹掉。

取值校验在这里做，领域一致性交给 `WorkbenchCalendarService.proposed_row`，与日历页走同一条校验链，
所以界面拒绝的组合文件也拒绝。唯一的例外是假期带工时：界面的输入模型禁止，文件放行，见 4.5 的裁决。
"""

from dataclasses import dataclass
from datetime import date
from operator import attrgetter
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, cast

from core.errors import ValidationError
from core.infrastructure.transaction import TransactionManager
from core.models.calendar_period_columns import admit_period_columns, export_period_columns
from core.models.calendar_periods import PeriodFacts, PeriodFactsCache, empty_period_facts
from core.models.duration import admit_efficiency_bp, bp_to_percent
from core.models.workbench_action_values import AtomicActionPreview
from core.models.workbench_calendar import operator_clock
from core.models.workbench_calendar_file import (
    CLOCK_FIELDS,
    DATE_FIELDS,
    EFFICIENCY_BLANK_RULE,
    ENUMS,
    FILE_SPAN_TEXT,
    LABELS,
    MAX_RANGE_DAYS,
    NULL_ONLY_FOR_REMARK,
    NULLABLE,
    NUMERIC,
    PERMISSION_REMEDY,
    READONLY,
    REQUIRED,
    UI_FIELDS,
    WEEKEND_DEFAULT_RULE,
    file_columns,
    import_request,
    row_identity,
)
from core.models.workbench_command import (
    WorkbenchCommandOutcome,
    WorkbenchCommandRejected,
)
from core.models.workbench_resource_action import (
    action_row,
    reject_action_row,
)
from core.models.workbench_resource_file_source import PreparedImportSource
from core.models.workbench_table_descriptor import WHITESPACE_ONLY_CELL_MESSAGE
from core.services.workbench.command_prefetch import write_stamp
from core.shared.stored_dates import stored_day

from ..calendar_reading import is_working_row
from ..calendars import CalendarDayFacts, CalendarReading, WorkbenchCalendarService, builds_from_default
from .file_codec import read_calendar_file, read_clock, read_date
from .file_writer import number_text, percent_text

DAY_TYPE_TEXT = {"workday": "工作日", "holiday": "假期"}
YES_NO_TEXT = {"yes": "是", "no": "否"}


def row_blocked(row) -> bool:
    """这一行是不是已经出错。预检行的初始状态就是 rejected，判据只能是错误列表。"""
    return bool(row["errors"])


def zero_hour_workday_note(after: Dict[str, Any], periods, subject: str) -> Optional[str]:
    """工作日却没有可排工时时的预检提醒；全局与个人日历文件共用这句事实和补救办法，subject 写明排不进来的是谁。

    只有把工作时段数明确填成 0 才会走到这里：假期改成工作日却没填时段，在保存规则里就被拒绝了。
    补上时段还不够：两项许可都是否时这一天照样排不了产，所以补救办法连许可一起说。
    """
    if after["day_type"] != "workday" or periods:
        return None
    return (
        "这一天是工作日，但可排工时是 0，排产时" + subject + "一道工序也排不进来。"
        "要上班请填班次起止或工作时段，并把要排的那一类（允许普通件或允许急件）填「是」；要休息请把类型填成「假期」。"
    )


def schedulable_hours(row: Dict[str, Any], facts: PeriodFacts) -> float:
    """「可排工时」列的取值，全局与个人日历文件共用：这一天能排产（is_working_row）才是工作时段的工时，排不了就是 0。

    登记的时段照常在时段列导出；这一列导入时不看，所以旧文件照样能回导。
    """
    return facts.hours if is_working_row(row, facts.periods) else 0


#: 保存规则里补丁字段名对应的文件列。
_RULE_COLUMNS = {"allowNormal": "allow_normal", "allowUrgent": "allow_urgent"}


def file_error_field(field: str, values: Dict[str, Any]) -> str:
    """校验报错的字段落到文件里该改的那一列；全局和个人日历文件都只在这里映射一次。

    时段规则与日历服务的补丁规则都报领域的中立字段 periods，落到这一行该填的时段列：
    填了段数归段数，否则归班次开始。文件列自己报的错原样保留，其余归日期列。
    """
    if field == "periods":
        return "period_count" if "period_count" in values else "shift_start"
    if field in _RULE_COLUMNS:
        return _RULE_COLUMNS[field]
    return field if field in LABELS else "date"


def check_range(start_date: str, end_date: str) -> None:
    """导出请求体 ``range`` 的两端日期；拒绝指向请求体里的 ``range.start_date`` / ``range.end_date``。"""
    start, end = stored_day(start_date), stored_day(end_date)
    if start is None or end is None:
        raise WorkbenchCommandRejected(
            "invalid_input",
            "日期范围必须填成 2026-10-01 这样的年月日，没有开始下载。",
            400,
            fields=tuple("range." + key for key, day in (("start_date", start), ("end_date", end)) if day is None),
        )
    if end < start:
        raise WorkbenchCommandRejected(
            "invalid_input", "结束日期不能早于开始日期，没有开始下载。请重新选择范围。", 400, fields=("range.end_date",)
        )
    if (end - start).days + 1 > MAX_RANGE_DAYS:
        raise WorkbenchCommandRejected(
            "invalid_input",
            "一次最多处理 " + str(MAX_RANGE_DAYS) + " 天，没有开始下载。请把范围缩小后重试。",
            400,
            fields=("range.end_date",),
        )


def check_calendar_file_span(start_day: date, end_day: date) -> None:
    """导入文件里未阻断行的最早与最晚日期跨度准入；全局与个人日历文件共用。"""
    if (end_day - start_day).days + 1 > MAX_RANGE_DAYS:
        raise ValidationError(
            FILE_SPAN_TEXT + "超过 " + str(MAX_RANGE_DAYS) + " 天，一行都没有导入。请拆成几个文件分次上传。",
            field="date",
        )


@dataclass(frozen=True)
class PreparedImportConfirm:
    """日历文件确认在读事务外算好的结果：``writes`` 是要保存的日历行（文件不删日子），交给本服务写锁内的
    ``apply_confirm`` 写库；``outcome`` 是写完回的回执。"""

    writes: List[Any]
    outcome: WorkbenchCommandOutcome


def import_outcome(body: Dict[str, Any]) -> WorkbenchCommandOutcome:
    """日历文件确认的回执：逐行是否写入（预检判为不变的行 unchanged，其余 committed）与预检汇总；全局与个人日历文件共用。"""
    results = [
        {
            "row": row["row"],
            "business_code": row["business_code"],
            "result": "unchanged" if row["result"] == "unchanged" else "committed",
        }
        for row in body["rows"]
    ]
    changed = any(item["result"] == "committed" for item in results)
    return WorkbenchCommandOutcome(
        "committed" if changed else "unchanged", {"rows": results, "summary": body["summary"]}
    )


@dataclass(frozen=True)
class PreparedCalendarRow:
    """单次文件静态准入产物：日期、时刻、效率、枚举、重复键与时段事实均在 _prepare_source 完成。

    ``values`` 是预检逐行回显的取值，效率按百分数（``80.25``）；``ui_fields`` 是交给保存规则的界面字段，
    效率是准入后的万分比（``8025``）。"""

    row: int
    reference_fields: Tuple[str, ...]
    business_code: Optional[str]
    values: Dict[str, Any]
    ui_fields: Dict[str, Any]
    parsed_day: Optional[date]
    errors: Tuple[Dict[str, Any], ...]
    period_facts: Optional[PeriodFacts]
    period_error: Optional[Tuple[str, str]]


def materialize_prepared_row(spec: PreparedCalendarRow) -> Dict[str, Any]:
    row = action_row(spec.row)
    row["errors"] = [dict(err) for err in spec.errors]
    row["reference_fields"] = list(spec.reference_fields)
    row["business_code"] = spec.business_code
    row["values"] = dict(spec.values)
    return row


def prepare_static_calendar_rows(
    kind: str,
    source_rows: Sequence[Dict[str, Any]],
    value_parser: Callable[[str, Any], Any],
    *,
    duplicate_subject: str,
) -> List[PreparedCalendarRow]:
    staged: List[Tuple[Dict[str, Any], Tuple[str, ...], Optional[date], Dict[str, int], Dict[str, Any]]] = []
    seen: Dict[str, List[Dict[str, Any]]] = {}
    for source in source_rows:
        row = action_row(source["row"])
        row["errors"] = list(source["errors"])
        values = source["values"]
        ref_fields = tuple(key for key in READONLY[kind] if key in values)
        parsed: Dict[str, Any] = {}
        clock_minutes: Dict[str, int] = {}
        parsed_day: Optional[date] = None
        for key in file_columns(kind):
            if key in READONLY[kind] or key not in values:
                continue
            try:
                value = value_parser(key, values[key])
                if key in DATE_FIELDS[kind]:
                    parsed_day = value
                    parsed[key] = value.isoformat()
                elif key in CLOCK_FIELDS[kind]:
                    clock_text, minutes = value
                    parsed[key] = clock_text
                    clock_minutes[key] = minutes
                else:
                    parsed[key] = value
            except ValidationError as exc:
                reject_action_row(row, exc.message, field=key)
        for key in REQUIRED[kind]:
            if key not in parsed and not any(item["field"] == key for item in row["errors"]):
                reject_action_row(row, "这一项必须填写。", field=key)
        code = row_identity(kind, parsed)
        row["business_code"] = code
        # 效率列准入成万分比交给保存规则，回显按百分数，与文件里填的同一口径。
        row["values"] = {key: bp_to_percent(value) if key in NUMERIC[kind] else value for key, value in parsed.items()}
        if code is not None:
            seen.setdefault(code, []).append(row)
        staged.append((row, ref_fields, parsed_day, clock_minutes, parsed))

    for repeated in seen.values():
        if len(repeated) > 1:
            numbers = ", ".join(str(item["row"]) for item in repeated)
            for item in repeated:
                reject_action_row(
                    item,
                    duplicate_subject + "在文件里出现了多次，这些行都没有导入：第 " + numbers + " 行。请只保留一行。",
                    field="date",
                    code="duplicate_entry",
                )

    prepared: List[PreparedCalendarRow] = []
    ui_map = UI_FIELDS[kind]
    for row, ref_fields, parsed_day, clock_minutes, parsed in staged:
        errors = tuple(dict(err) for err in row["errors"])
        ui_fields = {ui_map[key]: value for key, value in parsed.items() if key in ui_map}
        period_facts: Optional[PeriodFacts] = None
        period_error: Optional[Tuple[str, str]] = None
        if not errors:
            try:
                period_facts = admit_period_columns(parsed, clock_minutes)
            except ValidationError as exc:
                period_error = (exc.message, file_error_field(exc.field, parsed))
        prepared.append(
            PreparedCalendarRow(
                row=row["row"],
                reference_fields=ref_fields,
                business_code=row["business_code"],
                values=row["values"],
                ui_fields=ui_fields,
                parsed_day=parsed_day,
                errors=errors,
                period_facts=period_facts,
                period_error=period_error,
            )
        )
    return prepared


class WorkbenchCalendarFileService:
    def __init__(self, conn, kind, logger=None):
        self.conn, self.kind = conn, kind
        self.logger = logger
        self.calendar = WorkbenchCalendarService(conn, logger)
        self.tx = TransactionManager(conn)

    # ---------- 导入 ----------

    def _prepare_source(self, content, *, file_format, mode):
        request = import_request(self.kind, file_format, mode)
        source, notices = read_calendar_file(self.kind, content, file_format)
        prepared_rows = prepare_static_calendar_rows(self.kind, source, self._value, duplicate_subject="同一个日期")
        return PreparedImportSource.build(request, prepared_rows, notices, row_number=attrgetter("row"))

    def preview_import(self, content, *, file_format, mode):
        return self.preview_source(self._prepare_source(content, file_format=file_format, mode=mode))

    def preview_source(self, prepared: PreparedImportSource):
        """按保留源重跑导入预检：文件不再读一遍，库里的现状在一个短读事务里读回、读事务外重新核对（剔错重检走这里）。"""
        with self.tx.transaction():
            reading = self._read(prepared.parsed()[0])
        return self._preview_import(prepared, reading)[0]

    def prepare_confirm(self, preview) -> Tuple[PreparedImportConfirm, Any]:
        """确认的第一、二阶段：短读事务读回文件涉及日期的事实并取写入标记，读事务外按保留源重算预检、与原预检整批核对。"""
        with self.tx.transaction():
            reading = self._read(preview.source.parsed()[0])
            stamp = write_stamp(self.conn)
        current, calendars = self._preview_import(preview.source, reading)
        body = preview.check_current(current)
        writes = [calendars[row["row"]] for row in body["rows"] if row["result"] != "unchanged"]
        return PreparedImportConfirm(writes, import_outcome(body)), stamp

    def apply_confirm(self, prepared: PreparedImportConfirm) -> WorkbenchCommandOutcome:
        """确认第三阶段：写锁内只写已核对的日历行（文件不删日子）；文件回执不回永久编号，不点查新编号。"""
        self.calendar.write_days(prepared.writes, ())
        return prepared.outcome

    def _preview_import(self, prepared: PreparedImportSource, reading: Optional[CalendarReading]):
        request = prepared.request()
        specs, notices = prepared.parsed()
        rows = [materialize_prepared_row(spec) for spec in specs]
        if reading is not None:
            checked = []
            for row, spec in zip(rows, specs):
                if row_blocked(row):
                    continue
                if spec.period_error is not None:
                    reject_action_row(row, spec.period_error[0], field=spec.period_error[1])
                    continue
                # 预检只签这一天存储里的事实（原行、永久编号、墓碑），不算页面用的生效投影：
                # 借用默认时段的新建行由保存规则算出的 after 体现默认时段的变化。
                before = self.calendar.stored_day(row["values"]["date"], reading.states)
                checked.append((row, self._fields(spec), before))
            # 只有按领域默认新建的日子要取全局策略日；一天都没有就不调内核。
            facts = reading.facts(
                [before["date"] for _row, fields, before in checked if builds_from_default(fields, before["row"])]
            )
            for row, fields, before in checked:
                self._classify(row, fields, before, facts)
        calendars = {row["row"]: row.pop("calendar") for row in rows if "calendar" in row}
        return AtomicActionPreview.build(self.kind + ".import", request, rows, notices, source=prepared), calendars

    def _value(self, key: str, raw: Any) -> Any:
        if raw is None:
            if key not in NULLABLE[self.kind]:
                raise ValidationError(
                    NULL_ONLY_FOR_REMARK + "。要把整天恢复成默认规则请到日历页用范围清除。", field=key
                )
            return None
        if key in CLOCK_FIELDS[self.kind]:
            return operator_clock(read_clock(raw, key), key)
        if key in DATE_FIELDS[self.kind]:
            return read_date(raw, key)
        if key in NUMERIC[self.kind]:
            return admit_efficiency_bp(raw, field=key, scale="percent")
        if key in ENUMS:
            text = raw.strip() if type(raw) is str else raw
            if text not in ENUMS[key]:
                raise ValidationError("只能填：" + " / ".join(ENUMS[key]) + "。", field=key)
            return ENUMS[key][text]
        text = str(raw).strip() if not isinstance(raw, str) else raw.strip()
        if not text:
            # 只填了空格的格子，和真正的空格子在文件里长得一模一样，含义却相反：
            # 空格子是"保持原样"（根本走不到这里），纯空格原来被 strip 成 None 当作"清除"。
            # 与其替用户猜，不如让他明确表达。
            raise ValidationError(WHITESPACE_ONLY_CELL_MESSAGE, field=key)
        return text

    def _read(self, specs: Sequence[PreparedCalendarRow]) -> Optional[CalendarReading]:
        """在调用方读事务里一次读回文件里未阻断行整段日期的事实，不逐行查库（roadmap 4.7）；没有未阻断的行就不读。"""
        dated = [(cast(date, spec.parsed_day), spec.values["date"]) for spec in specs if not spec.errors]
        if not dated:
            return None
        start_day, start_iso = min(dated, key=lambda item: item[0])
        end_day, end_iso = max(dated, key=lambda item: item[0])
        check_calendar_file_span(start_day, end_day)
        return self.calendar.read_range(start_iso, end_iso)

    @staticmethod
    def _fields(spec: PreparedCalendarRow) -> Dict[str, Any]:
        """一行交给保存规则的界面字段：文件填的各项，加上准入后的工作时段。"""
        fields = dict(spec.ui_fields)
        if spec.period_facts is not None:
            fields["periods"] = spec.period_facts
        elif fields.get("type") == "rest":
            # 假期留空工作时段按零工时，不沿用这一天原来的时段；填了时段就是 4.5 裁决保留的假期加班。
            fields["periods"] = empty_period_facts()
        return fields

    def _classify(self, row, fields: Dict[str, Any], before: Dict[str, Any], facts: CalendarDayFacts) -> None:
        """未阻断的一行按保存规则算出保存后的行并分类；``before`` 是这一天存储里的事实（``stored_day``）。"""
        try:
            model, after = self.calendar.proposed_row(fields, before, facts)
        except WorkbenchCommandRejected as exc:
            reject_action_row(row, str(exc), code=exc.code, field="date")
            return
        except ValidationError as exc:
            reject_action_row(row, exc.message, field=file_error_field(exc.field, row["values"]))
            return
        row["expected"] = before
        row["input"], row["calendar"] = after, model
        row["before"] = self._public(before["row"], periods=facts.periods)
        row["after"] = row["before"] if after == before["row"] else self._public(after, periods=facts.periods)
        row["action"] = "create" if before["row"] is None else "update"
        if before["row"] is None:
            # 只填日期、其余全空的行，对没配置过的天什么都不写（这天继续走默认规则）。
            # 原来一律判 new，回执跟着报 committed 且 summary 里 new 计 1，而库里一行没落——
            # 用户被告知"导入了 1 天"，实际什么都没发生。
            row["result"] = "new" if after is not None else "unchanged"
        else:
            writable = [key for key in file_columns(self.kind) if key not in READONLY[self.kind] and key != "date"]
            row["changes"] = {
                key: {"before": row["before"][key], "after": row["after"][key]}
                for key in writable
                if row["before"][key] != row["after"][key]
            }
            row["result"] = "update" if row["changes"] else "unchanged"
        self._add_notes(row, after, periods=facts.periods, defaulted_type=builds_from_default(fields, before["row"]))

    def _add_notes(self, row, after, *, periods: PeriodFactsCache, defaulted_type: bool) -> None:
        # 不写入的行不提醒、也不要求确认：原样再导一次已确认过的天，不必每次再勾一遍（与关系文件同一口径）。
        if after is None or row["result"] == "unchanged":
            return
        facts = periods.get(after["periods_json"])
        schedulable = is_working_row(after, facts.periods)
        if after["day_type"] == "holiday" and schedulable:
            row["notes"].append(
                "这一天是假期但安排了工时，能排产，日历页上这一天显示为可排产；" + EFFICIENCY_BLANK_RULE + "。"
            )
            row["requires_confirmation"] = True
        if facts.periods and not schedulable:
            # 有工时却两项许可都是否，排产时一道工序也排不进来（roadmap 4.5 要求预检说清楚）。
            # 没登记过、类型留空而存成假期的只有按默认规则的周末，它两项默认为否，附上填写说明里那条周末规则；
            # 其余情况的否都是文件或原记录给的，只说补救办法。
            weekend_default = defaulted_type and after["day_type"] == "holiday"
            row["notes"].append(
                "这一天安排了工时，但普通件和急件都不允许，实际一道工序也排不进来。"
                + (WEEKEND_DEFAULT_RULE if weekend_default else PERMISSION_REMEDY)
            )
            row["requires_confirmation"] = True
        zero_hours = zero_hour_workday_note(after, facts.periods, "")
        if zero_hours is not None:
            row["notes"].append(zero_hours)
            row["requires_confirmation"] = True

    @staticmethod
    def _public_row(row: Dict[str, Any], *, periods: PeriodFactsCache) -> Dict[str, Any]:
        """把非空领域行翻成文件列口径，导出、预检对比、回导用的是同一份翻译。"""
        facts = periods.get(row["periods_json"])
        return {
            "date": row["date"],
            "day_type": DAY_TYPE_TEXT[row["day_type"]],
            "shift_hours": number_text(schedulable_hours(row, facts)),
            "efficiency": percent_text(row["efficiency_bp"]),
            "allow_normal": YES_NO_TEXT[row["allow_normal"]],
            "allow_urgent": YES_NO_TEXT[row["allow_urgent"]],
            "remark": row["remark"],
            **export_period_columns(facts.periods),
        }

    @classmethod
    def _public(cls, row: Optional[Dict[str, Any]], *, periods: PeriodFactsCache) -> Optional[Dict[str, Any]]:
        return None if row is None else cls._public_row(row, periods=periods)

    # ---------- 导出 ----------

    def preview_export(self, *, start_date: str, end_date: str) -> int:
        if not self.conn.in_transaction:
            raise RuntimeError("日历范围读取必须在快照事务中执行。")
        return self.calendar.readonly_row_count(start_date, end_date)

    def export_rows(self, *, start_date: str, end_date: str) -> List[Dict[str, Any]]:
        if not self.conn.in_transaction:
            raise RuntimeError("日历范围读取必须在快照事务中执行。")
        # 导出只解析行上已存 periods_json，同一份时段文本只解码一次，不读默认时段表。
        periods = PeriodFactsCache()
        return [self._public_row(row, periods=periods) for row in self.calendar.readonly_rows(start_date, end_date)]
