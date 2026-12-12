"""Saved calendar facts projected through the existing factory-local rules.

``tables`` names the rows of each of ``CALENDAR_TABLES``: a run or trial archive's own copy
(``archived_calendar_tables``) or this transaction's current reads, whose public source metadata
names the window they were read for (``coverage``). Nothing is read from a connection or
filled from a current resource/calendar directory.
"""

from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta
from typing import Optional, Tuple

from core.models.workbench_command import WorkbenchCommandRejected
from core.services.capacity.plan_calendar_intervals import union
from core.services.capacity.plan_calendar_limits import MAX_CALENDAR_DATES
from core.services.capacity.plan_calendar_windows import (
    apply_resource,
    policy_projection,
    resource_record_unavailable,
    unavailable,
)
from core.services.scheduler.calendar.engine import CalendarEngine
from core.shared.local_datetime import row_interval

from .calendar_inputs import calendar_inputs_from_archive_tables
from .production_capture import table_rows
from .resource_calendar import ResourceCalendar, natural_days

CALENDAR_TABLES = ("SchemaVersion", "WorkbenchEntityRefs", "Machines", "Operators", "MachineDowntimes", "WorkCalendar",
                   "OperatorCalendar", "WorkbenchOperatorProfiles", "WorkbenchShiftProfiles", "WorkbenchShiftPatternDays",
                   "WorkbenchCalendarDefaults")
_MEASURES = ("available_hours", "effective_hours", "normal_available_hours", "normal_effective_hours",
             "urgent_available_hours", "urgent_effective_hours")


def archived_calendar_tables(archive):
    """The calendar tables of an admitted archive, or of its saved calendar part, with named rows."""
    return {name: table_rows(archive, name) for name in CALENDAR_TABLES}


def _bounds(low: datetime, high: datetime):
    """The window ``[low, high]`` a calendar is projected over; a point window (``low == high``) keeps its day."""
    if low > high:
        raise WorkbenchCommandRejected("invalid_input", "资源比较窗口的结束不能早于开始。", 422)
    last = (high - timedelta(microseconds=1)).date() if low < high else low.date()
    if (last - low.date()).days + 1 > MAX_CALENDAR_DATES:
        raise WorkbenchCommandRejected("invalid_input", "资源比较窗口超过 3660 天，请缩小时间范围。", 422)
    return low, high


class DowntimeIndex:
    """One machine's downtime rows read once: ``intervals`` is the sorted, disjoint union of its active windows.

    Cancelled rows are not downtime.
    """

    def __init__(self, rows):
        self.intervals = union(row_interval(row) for row in rows if row["status"] == "active")
        self.starts = [start for start, _end in self.intervals]
        self.ends = [end for _start, end in self.intervals]

    def overlaps(self, low, high):
        return bisect_right(self.ends, low) < bisect_left(self.starts, high)

    def between(self, low, high):
        """The union's windows intersecting ``[low, high)``."""
        return self.intervals[bisect_right(self.ends, low):bisect_left(self.starts, high)]


class DowntimeIndexes:
    """One read source's ``MachineDowntimes`` rows grouped by machine once; each machine's ``DowntimeIndex`` is built
    on its first query and shared by every later one (``O(D + Σ dₘ log dₘ)`` for ``D`` rows, ``dₘ`` per machine)."""

    def __init__(self, rows):
        self.rows_by_machine = {}
        for row in rows:
            # 停机的设备号是 NOT NULL 外键，按库里原值分组。
            self.rows_by_machine.setdefault(row["machine_id"], []).append(row)
        self._indexes = {}

    def __call__(self, machine_id) -> DowntimeIndex:
        if machine_id not in self._indexes:
            self._indexes[machine_id] = DowntimeIndex(self.rows_by_machine.get(machine_id, ()))
        return self._indexes[machine_id]


def planned_machine_span(
    source: str, machine_id: Optional[str], start: datetime, end: datetime, *, completed: bool
) -> Optional[Tuple[str, datetime, datetime]]:
    """The machine span ``(machine_id, start, end)`` an arrangement plans and every check proves against downtime, or
    None: only a positive-length internal arrangement on a machine that is not a completed actual (history, not a
    plan) has one; external work and point events occupy no machine time, a point still checks its shift."""
    if completed or source != "internal" or machine_id is None or start >= end:
        return None
    return machine_id, start, end


def _aggregate(days, basis, source):
    known = [day for day in days if day["state"] == "available"]
    complete = len(known) == len(days)
    known_windows = [window for day in known for window in day["windows"]]
    result = {"state": "available" if complete else "partial" if known else "unavailable", "basis": basis,
              "windows": known_windows if complete else None,
              "known_windows": known_windows,
              "days": days, "known_days": len(known), "unknown_days": len(days) - len(known), "source": source}
    result.update({key: sum(day[key] for day in known) if complete else None for key in _MEASURES})
    issues, seen = [], set()
    for day in days:
        for item in day["issues"]:
            key = (item["code"], item.get("policy_date"), item.get("missing_fact"))
            if key not in seen:
                issues.append(item)
                seen.add(key)
    result["issues"] = issues
    return result


class ArchivedCalendar:
    """One calendar table set/index/engine for streaming resource projections in one read.

    ``resources`` contain ``kind``, permanent ``ref`` and the archive's ``saved_id``.
    Every day is available (including true zero) or unavailable. A partial whole
    window retains its known days/windows; its total capacity remains unknown.
    """

    def __init__(self, tables, *, source_ref=None, coverage: Optional[Tuple[datetime, datetime]] = None,
                 metadata_basis="saved_archive"):
        coverage = _bounds(*coverage) if coverage is not None else None
        self.source = {
            "source_ref": source_ref,
            "schema_version": tables["SchemaVersion"][0]["version"],
            "time_basis": "factory_local",
            "metadata_basis": metadata_basis,
            "coverage": {"start": coverage[0].isoformat(), "end": coverage[1].isoformat()}
            if coverage is not None
            else None,
        }
        # 身份表只有有效身份：归档与当前事务读取都出自已绑定活跃闭包的捕获（``bind_scope``），看板适配器只列它读到的有效身份。
        self.bindings = {(row["kind"], row["ref"]): row["entity_key"] for row in tables["WorkbenchEntityRefs"]}
        self.records = {kind: {row[kind + "_id"]: row for row in tables[name]}
                        for kind, name in (("machine", "Machines"), ("operator", "Operators"))}
        # 设备停机按设备分组一次，资源逐日投影与任务停机核对共用（``DowntimeIndexes``）。
        self.downtime_index = DowntimeIndexes(tables["MachineDowntimes"])
        # 坏日期等日历内容错误由引擎留到读取那天再报，逐日投影为 calendar_invalid。归档准入
        # （production_capture.validate_production_archive）负责结构、列集、行宽与修订，班次轮换日偏移等字段值域由表 CHECK
        # 约束在写侧保证、原值在读快照捕获；决策读模型存的日历是自派生副本，坏了照原样报错。
        self.engine = CalendarEngine(calendar_inputs_from_archive_tables(tables))
        self._global_days = {}
        self._shift_days = {}

    def _policy_day(self, low, high, operator_id=None):
        engine, key = self.engine, (low, high)
        if operator_id is None and key in self._global_days:
            return self._global_days[key]
        first = low.date() - timedelta(days=1)
        shift_key = None
        if operator_id is not None:
            profile = engine.shift_profiles.get(operator_id)
            if all(
                (operator_id, day) not in engine.personal_rows
                for day in (first.isoformat(), low.date().isoformat())
            ):
                profile_id = profile["shift_profile_id"] if profile is not None else None
                if profile_id is None:
                    return self._policy_day(low, high)
                shift_key = (low, high, profile_id)
                if shift_key in self._shift_days:
                    return self._shift_days[shift_key]
        base = policy_projection(engine, first, low.date(), low, high, operator_id)
        if operator_id is None:
            self._global_days[key] = base
        elif shift_key is not None:
            self._shift_days[shift_key] = base
        return base

    def _resource_day(self, resource, low, high):
        kind, ref, saved_id = resource["kind"], resource["ref"], resource["saved_id"]
        basis = "global_calendar_machine_availability" if kind == "machine" else "personal_or_operator_shift_calendar"
        if saved_id is None or self.bindings.get((kind, ref)) != saved_id:
            result = unavailable(basis, "resource_missing")
            result["issues"][0].update(missing_fact="WorkbenchEntityRefs." + kind, resource_ref=ref)
        else:
            raw_record = self.records[kind].get(saved_id)
            rejected = resource_record_unavailable(raw_record, basis)
            if rejected is not None:
                result = rejected
            else:
                base = self._policy_day(low, high, saved_id if kind == "operator" else None)
                result = apply_resource(
                    base,
                    raw_record,
                    kind,
                    self.downtime_index(saved_id).between(low, high) if kind == "machine" else [],
                    low,
                    high,
                )
        return {**result, "date": low.date().isoformat(), "start": low, "end": high,
                "source": self.source}

    def global_summary(self, start, end):
        """The global calendar over a window by natural day, aggregated like a resource's window.

        A machine's day is this same global day with its downtime applied, so the days resources
        already streamed are reused; a broken policy leaves only its own days unknown.
        """
        low, high = _bounds(start, end)
        days = [self._policy_day(first, last) for first, last in natural_days(low, high)]
        return _aggregate(days, "global_calendar", self.source)

    def resource_coverage_and_windows(self, resource, start: datetime, end: datetime):
        """在归档冻结班表上按自然日查询单资源在 [start, end) 内的已知覆盖区间与可排工作窗口，供跨窗边界预约判定。"""
        last = (end - timedelta(microseconds=1)).date()
        if (last - start.date()).days + 1 > MAX_CALENDAR_DATES:
            return [], []
        known_spans = []
        windows = []
        for first, last_dt in natural_days(start, end):
            day = self._resource_day(resource, first, last_dt)
            if day["state"] == "available":
                known_spans.append((day["start"], day["end"]))
                for window in day["windows"]:
                    if window["allow_normal"] or window["allow_urgent"]:
                        windows.append((window["start"], window["end"]))
        if resource["kind"] == "operator":
            self.engine.discard_operator_policy(resource["saved_id"])
        return union(known_spans), union(windows)

    def iter_resource_calendars(self, resources, start, end):
        """Stream ``(resource_ref, ResourceCalendar)`` with archived cross-window lookup bound to each resource."""
        for resource, (ref, calendar) in zip(resources, self.iter_resources(resources, start, end)):
            yield ref, ResourceCalendar(
                calendar["days"],
                extra_calendar=lambda lo, hi, target=resource: self.resource_coverage_and_windows(target, lo, hi),
            )

    def iter_resources(self, resources, start, end):
        """Stream complete resources; callers may consume summaries and discard days."""
        low, high = _bounds(start, end)
        for resource in resources:
            days = [self._resource_day(resource, first, last) for first, last in natural_days(low, high)]
            basis = "global_calendar_machine_availability" if resource["kind"] == "machine" else "personal_or_operator_shift_calendar"
            yield resource["ref"], {**_aggregate(days, basis, self.source), "resource_ref": resource["ref"],
                                    "resource_type": resource["kind"]}
            # Global policies remain reusable; personnel policy cells do not
            # accumulate across a complete streaming cohort.
            if resource["kind"] == "operator":
                self.engine.discard_operator_policy(resource["saved_id"])
