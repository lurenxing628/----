"""Shared archived-resource occupancy, demand, daily pressure and detail facts.

A ``ResourceTaskIndex`` selects one compared object's occupancy rows on its window once (external work and point
events occupy nothing) and reads one resource at a time against that resource's natural-day calendar
(``ResourceCalendar``, or the ``UnreadCalendar`` of sources that were not read). The kernel owns every interval
measure (``resource_frames``); this module folds its integer cells into the public facts (``resource_values``).
Calendar capacity and workload availability remain independent; unknown days never become outside calendar time or
zero capacity, and a cell that reaches proven coverage (such as a night shift's tail on an unknown day) still gives
its known subtotals. Every hour measure is exact integer microseconds, carried as ``*_us`` beside the ``*_hours`` it
publishes, so sums, differences and ratios stay exact.

Cells are measured in frames over the index's calendar context: ``prepare_measures`` measures many indexes'
resources in as few kernel calls as the frame budget allows (batch readers stream them through
``resource_streaming.measure_streamed``); a read whose cells were not prepared measures its own in one call. The
indexes of one read scope share an ``OccupancyBudget``: together they keep at most one frame budget of cells.
"""

import weakref
from collections import defaultdict
from datetime import datetime, timedelta
from fractions import Fraction
from typing import (
    AbstractSet,
    Any,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    Union,
)

from core.infrastructure.wire_codec import OCC_PERIOD_REST, OCC_PERIOD_UNKNOWN, OCC_PERIOD_WORK
from core.models.duration import DAY_US, us_to_hours
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_load_limits import MAX_CALENDAR_DATES, MAX_OCCUPANCY_FRAME_CELLS
from core.shared.local_datetime import datetime_to_us, us_to_datetime

from .calendar_days import epoch_date
from .resource_calendar import CalendarDay, ResourceCalendar, resource_period_bounds
from .resource_frames import (
    CompactOccupancyRow,
    FrameCalendar,
    Measured,
    Need,
    ReadCells,
    ResourceKey,
    UnreadCalendar,
    frame_cost,
    horizon_extension,
    measure_frame,
    natural_day_count,
    read_cells,
)
from .resource_intervals import (
    KINDS,
    OccupancyKey,
    format_conflict_spans,
    identity_issue,
    occupancy_key,
    occupying_tasks,
)
from .resource_pressure import DEFAULT_PRESSURE_THRESHOLD, pressure_signal, pressure_threshold
from .resource_summary import put_hours, us_key
from .resource_values import (
    CellValues,
    DayCell,
    DaySpan,
    PeriodBound,
    cell_measures,
    cell_signals,
    cell_values,
    period_identity,
    ratio_float,
    unique_issues,
    window_cohort_statistics,
    window_statistics,
)

RESOURCE_METRIC_VERSION = "decision-resource-v5"
_HORIZON_DAYS = MAX_CALENDAR_DATES + 1

_INSIDE_FIELDS = ("occupied_hours", "summed_load_hours", "outside_calendar_hours", "overlap_hours")
_SPAN_FIELDS = ("span_occupied_hours", "span_summed_hours", "span_overlap_hours", "overlap_span_hours")
_DETAIL_TASK_FIELDS = ("row_ref", "segment_index", "operation_ref", "batch_ref", "batch_label", "process_label",
                       "start", "end", "retention_reason")
# 班次桶的三种占位：班次并集没有占位，已证休息段与 K 外余段整段占位。
_PLACEHOLDERS = {OCC_PERIOD_WORK: None, OCC_PERIOD_REST: "rest", OCC_PERIOD_UNKNOWN: "unknown"}


#: The natural days one resource is read against.
DayCalendar = Union[ResourceCalendar, UnreadCalendar]


def _issue(code, message):
    return {"code": code, "message": message}


class OccupancyBudget:
    """The measured cells one read scope keeps on every index it measures (each ``ResourceTaskIndex`` registers in
    its scope's budget; one built outside a scope keeps its own): at most ``limit`` cells, the frame budget when the
    scope starts. A measurement whose new cells would put more on them first releases every cell but the ones it reads
    (``make_room``); within the limit nothing is released, so every later read of the scope reuses its cells."""

    def __init__(self) -> None:
        self.limit = MAX_OCCUPANCY_FRAME_CELLS
        self._indexes: weakref.WeakSet[ResourceTaskIndex] = weakref.WeakSet()

    def register(self, index: "ResourceTaskIndex") -> None:
        self._indexes.add(index)

    def resident_cells(self) -> int:
        """How many measured cells the scope's live indexes keep."""
        return sum(index.resident_cells() for index in self._indexes)

    def make_room(self, reads: ReadCells) -> None:
        """Release every cell but those ``reads`` reads when keeping them all beside its new cells would exceed the
        limit."""
        if self.resident_cells() + reads.new_cells() > self.limit:
            for index in list(self._indexes):
                index.retain(reads)


class ResourceTaskIndex:
    """One compared object's occupancy rows over ``[start, end]`` on ``calendar``, the calendar context that measures
    them (an archive's, or the ``UnreadCalendar`` of sources that were not read). ``cross_window`` lets a whole planned
    reservation crossing the window be judged against the calendar outside it (zero-capacity evidence): the horizon
    that takes is fixed once from every planned row (``extension``), so a resource's facts never depend on the others
    sharing its frame. Each read takes the resource's ``DayCalendar`` over this index's window. Its measured cells
    count against ``budget``, its read scope's (its own when it is a scope alone)."""

    def __init__(self, tasks, start: datetime, end: datetime, *, calendar: FrameCalendar, cross_window: bool,
                 work_available=True, source="archived_resource_calendar", task_intervals,
                 actual_occupancy_refs: AbstractSet[OccupancyKey] = frozenset(),
                 budget: Optional[OccupancyBudget] = None):
        self.low, self.high = start, end
        if self.low > self.high:
            raise WorkbenchCommandRejected("invalid_input", "资源比较窗口的结束不能早于开始。", 422)
        last = (self.high - timedelta(microseconds=1)).date() if self.low < self.high else self.low.date()
        # 读了日历的窗口超过 3660 天是用户筛选越界；日历没读时内核不查视界，任何长度的窗口照常测占用。
        if (last - self.low.date()).days + 1 > MAX_CALENDAR_DATES and not isinstance(calendar, UnreadCalendar):
            raise WorkbenchCommandRejected("invalid_input", "资源比较窗口超过 3660 天，请缩小时间范围。", 422)
        self.bounds: Tuple[int, int] = (datetime_to_us(start), datetime_to_us(end))
        self.calendar = calendar
        self.cross_window: bool = cross_window
        self.work_available, self.source = work_available, source
        self.work_state = "complete" if self.work_available else "unavailable"
        self.work_issues = [] if work_available else [
            _issue("arrangements_unavailable", "比较对象的安排归档缺项，占用和负荷未知。")]
        self.identity_issues = []
        self.compact: bool = False
        # 每个资源的占用行：(行, 完整区间微秒, 是否实绩)。
        self.rows: Dict[Tuple[str, str], Any] = defaultdict(list)
        planned = []
        for task, interval in occupying_tasks(tasks, self.low, self.high, task_intervals=task_intervals):
            entry = task, (datetime_to_us(interval[0]), datetime_to_us(interval[1])), occupancy_key(task) in actual_occupancy_refs
            for kind in KINDS:
                value = task[kind]
                if value is None:
                    self.identity_issues.append(identity_issue(kind))
                else:
                    self.rows[kind, value["ref"]].append(entry)
            if not entry[2]:
                planned.append(entry[1])
        low_us, high_us = self.bounds
        base_horizon = (low_us // DAY_US - 1, max(high_us - 1, low_us) // DAY_US)
        self.extension: Optional[Tuple[int, int]] = horizon_extension(self.bounds, planned) if cross_window else None
        self._horizon: Tuple[int, int] = base_horizon if self.extension is None else self.extension
        self._horizon_truncated: bool = (
            self.extension is not None
            and not isinstance(calendar, UnreadCalendar)
            and any(
                (start_us < low_us and start_us // DAY_US - 1 < self.extension[0])
                or (end_us > high_us and (end_us - 1) // DAY_US > self.extension[1])
                for start_us, end_us in planned
            )
        )
        self.measured: Dict[Tuple[str, str], Measured] = defaultdict(Measured)
        self.budget = OccupancyBudget() if budget is None else budget
        self.budget.register(self)

    @classmethod
    def from_compact_rows(
        cls,
        rows_by_resource: Mapping[ResourceKey, Tuple[CompactOccupancyRow, ...]],
        start: datetime,
        end: datetime,
        *,
        calendar: FrameCalendar,
    ) -> "ResourceTaskIndex":
        """Build a request-local measurement index directly from pre-grouped compact occupancy rows."""
        self = cls.__new__(cls)
        self.low, self.high = start, end
        self.bounds = (datetime_to_us(start), datetime_to_us(end))
        self.calendar = calendar
        self.cross_window = False
        self.work_available, self.source = True, "current_transaction_snapshot"
        self.work_state = "complete"
        self.work_issues = []
        self.identity_issues = []
        self.compact = True
        self.rows = dict(rows_by_resource)
        low_us, high_us = self.bounds
        self.extension = None
        self._horizon = (low_us // DAY_US - 1, max(high_us - 1, low_us) // DAY_US)
        self._horizon_truncated = False
        self.measured = defaultdict(Measured)
        self.budget = OccupancyBudget()
        self.budget.register(self)
        return self

    # 测量 ---------------------------------------------------------------------------------------------------------

    def missing(self, resource, needs: Iterable[Need]) -> List[Need]:
        """``needs`` not measured yet, each once; a cell is left to a details need over the same span, which measures
        it too."""
        measured = self.measured[resource["kind"], resource["ref"]]
        wanted = dict.fromkeys(needs)
        detailed = {(need.low, need.high) for need in wanted if need.kind == "details"}
        return [need for need in wanted if not measured.has(need)
                and not (need.kind == "cell" and not need.whole and (need.low, need.high) in detailed)]

    def _ensure(self, resource, needs: List[Need]) -> None:
        """Measure what ``needs`` misses, every cell of ``needs`` kept while it is."""
        if self.missing(resource, needs):
            prepare_measures([(self, resource, needs)])

    def _cell(self, resource, low: datetime, high: datetime, whole=False):
        """The measures (``OccCellRow`` or ``OccDayCellRow``) of one measured cell."""
        return self.measured[resource["kind"], resource["ref"]].cells[datetime_to_us(low), datetime_to_us(high), whole]

    def _whole(self, low: datetime, high: datetime) -> bool:
        return low == self.low and high == self.high

    def _full_natural_window(self, low, high) -> bool:
        """Whether [low, high] is the whole non-point index window, whose calendar days are its natural days."""
        return low < high and self._whole(low, high)

    def _span(self, calendar: DayCalendar, low, high) -> DaySpan:
        """The calendar days of [low, high]; an unread calendar counts its days without listing them."""
        if isinstance(calendar, UnreadCalendar):
            return DaySpan(natural_day_count(datetime_to_us(low), datetime_to_us(high)), 0, calendar.issues)
        days = calendar.days_in(low, high)
        return DaySpan(len(days), sum(day.available for day in days), [item for day in days for item in day.issues])

    def _day_needs(self, calendar: DayCalendar, low, high) -> List[Need]:
        """The cells a fold over the calendar days of [low, high] reads: an unread calendar's one cell (its days are
        unknown alike), the window's day cells, or one cell per clipped day."""
        if isinstance(calendar, UnreadCalendar):
            return [Need("cell", datetime_to_us(low), datetime_to_us(high), self._whole(low, high))]
        if self._full_natural_window(low, high):
            return [Need("days")]
        return [Need("cell", datetime_to_us(day.low), datetime_to_us(day.high)) for day in calendar.days_in(low, high)]

    def window_needs(self, calendar: DayCalendar, start=None, end=None) -> List[Need]:
        """What ``window`` reads of a resource with ``calendar`` over ``start``..``end`` (the whole window by
        default)."""
        low, high = self.low if start is None else start, self.high if end is None else end
        return ([Need("cell", datetime_to_us(low), datetime_to_us(high), self._whole(low, high))]
                + self._day_needs(calendar, low, high))

    def period_needs(self, calendar: DayCalendar, bounds: Iterable[PeriodBound], *, grain, details=False) -> List[Need]:
        """What ``period_cell`` (and ``period_details`` when ``details``) read for ``bounds``."""
        needs = []
        for first, last, _group, _placeholder in bounds:
            low, high = datetime_to_us(first), datetime_to_us(last)
            needs.append(Need("cell", low, high, grain == "week" and self._whole(first, last)))
            if grain in ("week", "shift"):
                needs.extend(self._day_needs(calendar, first, last))
            if details:
                needs.append(Need("details", low, high))
        return needs

    def resident_cells(self) -> int:
        """How many measured cells (window, day and detail cells) this index keeps."""
        return sum(len(measured.cells) for measured in self.measured.values())

    def retain(self, reads: ReadCells) -> None:
        """Keep only the cells ``reads`` reads of each resource (and the shift buckets and segments, no cells)."""
        for key in list(self.measured):
            measured = self.measured[key]
            measured.retain(*reads.kept(self, key))
            if measured.empty:
                del self.measured[key]

    # 折叠 ---------------------------------------------------------------------------------------------------------

    def _cell_values(self, resource, low, high, days: DaySpan, *, whole=False) -> Tuple[Any, CellValues]:
        """One measured cell over [low, high] and its integer values on ``days``."""
        cell = self._cell(resource, low, high, whole)
        return cell, cell_values(cell, days, self.work_available,
                                 potential_work=cell.task_count > 0 or not self.work_available)

    def _base_cell_facts(self, resource, cell, days: DaySpan):
        """Shared core cell facts consumed by both default cohorts and full public cell projections."""
        measures = cell_measures(cell)
        complete = days.known == days.count
        known = bool(days.known) or cell.has_known_coverage
        work = self.work_available
        full_work = complete and work
        known_work = known and work
        signal_unknown, off_shift, zero_capacity, conflict = cell_signals(
            cell, complete, work, potential_work=cell.task_count > 0 or not work
        )
        result: Dict[str, Any] = {
            "resource_kind": resource["kind"],
            "state": "complete" if full_work else "partial" if known or work else "unavailable",
            "work_available": work,
            "unknown_days": days.count - days.known,
            "task_count": cell.task_count if work else None,
            "operation_count": cell.operation_count if work else None,
            "known_task_count": cell.task_count if work else None,
            "known_operation_count": cell.operation_count if work else None,
            "off_shift_actual_work": off_shift,
            "zero_capacity_reservation": zero_capacity,
            "conflict": conflict,
            "issues": unique_issues(days.issues + self.work_issues),
        }
        put_hours(result, "available_hours", cell.cap_us if complete else None)
        result["known_available_us"] = cell.cap_us if known else None
        for field in _INSIDE_FIELDS:
            put_hours(result, field, measures[field] if full_work else None)
            result[us_key("known_" + field)] = measures[field] if known_work else None
        for field in _SPAN_FIELDS:
            val = measures[field] if work else None
            result[us_key(field)] = result[us_key("known_" + field)] = val
        return result, measures, complete, known, signal_unknown, off_shift, zero_capacity, conflict

    def _cell_facts(self, resource, low, high, days: DaySpan, *, whole=False):
        """One measured cell's public facts, with its values."""
        cell = self._cell(resource, low, high, whole)
        result, measures, complete, known, signal_unknown, off_shift, zero_capacity, conflict = self._base_cell_facts(
            resource, cell, days
        )
        work = self.work_available
        cap_us = cell.cap_us
        known_ratio, known_demand = (
            (Fraction(cell.occupied_us, cap_us), Fraction(cell.load_us, cap_us))
            if known and work and cap_us > 0 else (None, None)
        )
        ratio, demand = (known_ratio, known_demand) if complete else (None, None)
        demand_overload = (
            True if complete and work and cap_us > 0 and cell.load_us > cap_us else None if signal_unknown else False
        )
        actual_work_state = "recorded" if work and cell.actual_us > 0 else "not_recorded"
        values = CellValues(
            measures, complete, known, ratio, demand, known_ratio, known_demand, signal_unknown,
            off_shift, zero_capacity, conflict, demand_overload, actual_work_state,
        )
        result["known_available_hours"] = None if not known else us_to_hours(cap_us)
        for field in _INSIDE_FIELDS:
            result["known_" + field] = None if not (known and work) else us_to_hours(measures[field])
        for field in _SPAN_FIELDS:
            hours = None if not work else us_to_hours(measures[field])
            result[field] = result["known_" + field] = hours
        put_hours(result, "numerator_hours", measures["occupied_hours"] if complete and work else None)
        put_hours(result, "denominator_hours", values.capacity_us)
        ratio_val, known_ratio_val = ratio_float(ratio), ratio_float(known_ratio)
        result.update({
            "resource_ref": resource["ref"],
            "utilization_ratio": ratio_val,
            "demand_ratio": ratio_float(demand),
            "known_utilization_ratio": known_ratio_val,
            "known_demand_ratio": ratio_float(known_demand),
            "peak_utilization": ratio_val,
            "known_peak_utilization": known_ratio_val,
            "demand_overload": demand_overload,
            "calendar_state": "complete" if complete else "partial" if known else "unavailable",
            "outside_calendar_basis": "reservation_span_outside_work_calendar",
            "conflict_basis": "work_calendar_reservation_overlap",
            "actual_work_state": actual_work_state,
            "zero_capacity_days": 0 if whole else int(complete and values.capacity_us == 0),
            "work_state": self.work_state,
            "metric_version": RESOURCE_METRIC_VERSION,
            "source": self.source,
        })
        return result, values

    def _daily_cells(self, resource, calendar: DayCalendar, low, high) -> List[DayCell]:
        """Each calendar day of [low, high] with its measured kernel cell and how many days it stands for: an unread
        calendar's days are unknown alike, so its one cell over [low, high] stands for every one of them."""
        if isinstance(calendar, UnreadCalendar):
            cell = self._cell(resource, low, high, self._whole(low, high))
            days = self._span(calendar, low, high)
            return [(CalendarDay(low.date().isoformat(), low, high, False, days.issues), cell, days.count)]
        cells = self.measured[resource["kind"], resource["ref"]].cells
        return [(day, cells[datetime_to_us(day.low), datetime_to_us(day.high), False], 1)
                for day in calendar.days_in(low, high)]

    def window_facts(self, resource, calendar: DayCalendar, *, threshold=DEFAULT_PRESSURE_THRESHOLD,
                     start: Optional[datetime] = None, end: Optional[datetime] = None):
        """The fold of the whole window, or of the sub-window ``start``..``end`` inside it, and the full natural-day
        filtering facts at the same threshold from the same pass over its days (None unless it is the whole non-point
        window)."""
        low, high = self.low if start is None else start, self.high if end is None else end
        self._ensure(resource, self.window_needs(calendar, low, high))
        result, _ = self._cell_facts(resource, low, high, self._span(calendar, low, high), whole=self._whole(low, high))
        statistics, summary = window_statistics(self._daily_cells(resource, calendar, low, high), self.work_available,
                                                threshold)
        result.update(statistics)
        return result, summary if self._full_natural_window(low, high) else None

    def window(self, resource, calendar: DayCalendar, *, threshold=DEFAULT_PRESSURE_THRESHOLD,
               start: Optional[datetime] = None, end: Optional[datetime] = None):
        """The whole window's fold, or the fold of the sub-window ``start``..``end`` inside it."""
        return self.window_facts(resource, calendar, threshold=threshold, start=start, end=end)[0]

    def cohort_window(self, resource, calendar: DayCalendar, *, threshold=DEFAULT_PRESSURE_THRESHOLD) -> Dict[str, Any]:
        """Reduced whole-window fold for default-cohort summaries and metrics: keeps every field read by
        ``resource_summary`` and ``build_resource_metrics_from_summaries`` while skipping per-day period dicts and
        unused whole-window ratios."""
        low, high = self.low, self.high
        self._ensure(resource, self.window_needs(calendar, low, high))
        result = self._base_cell_facts(resource, self._cell(resource, low, high, True), self._span(calendar, low, high))[0]
        high_pressure, known_peak, peak = window_cohort_statistics(
            self._daily_cells(resource, calendar, low, high), self.work_available, threshold
        )
        result["high_pressure"] = high_pressure
        result["known_peak_utilization"] = known_peak
        result["peak_utilization"] = peak
        return result

    def segments_needs(self) -> List[Need]:
        """What ``segments`` reads."""
        return [Need("segments")]

    def segments(self, resource):
        """The window's concurrency segments: each span where the same number of operations occupy the resource."""
        self._ensure(resource, self.segments_needs())
        return self.measured[resource["kind"], resource["ref"]].segments

    def _clip(self, start: Optional[datetime], end: Optional[datetime]) -> Tuple[datetime, datetime]:
        return (max(self.low, start) if start is not None else self.low,
                min(self.high, end) if end is not None else self.high)

    def bounds_needs(self, *, grain, start: Optional[datetime] = None, end: Optional[datetime] = None) -> List[Need]:
        """What ``period_bounds`` reads: the calendar's shift buckets; natural periods read nothing."""
        low, high = self._clip(start, end)
        if grain != "shift" or low > high:
            return []
        return [Need("shift", datetime_to_us(low), datetime_to_us(high))]

    def period_bounds(self, resource, *, grain, start: Optional[datetime] = None,
                      end: Optional[datetime] = None) -> List[PeriodBound]:
        """The periods ``(start, end, group, placeholder)`` of ``[start, end]`` inside the index window: natural hours,
        days or Monday-based weeks, or the calendar's shift buckets (shifts grouped by policy date; a proven rest
        stretch and the stretch outside the proven coverage whole)."""
        low, high = self._clip(start, end)
        if low > high:
            return []
        if grain != "shift":
            return [(first, last, first.date().isoformat(), None) for first, last in resource_period_bounds(low, high, grain)]
        [need] = self.bounds_needs(grain=grain, start=start, end=end)
        self._ensure(resource, [need])
        return [(us_to_datetime(first), us_to_datetime(last), epoch_date(group).isoformat(), _PLACEHOLDERS[placeholder])
                for first, last, group, placeholder in self.measured[resource["kind"], resource["ref"]].shifts[need.low, need.high]]

    def _period_statistics(self, resource, calendar: DayCalendar, bound: PeriodBound, grain, threshold,
                           values: CellValues):
        first, last, group, _placeholder = bound
        complete = values.calendar_complete and self.work_available
        pressure = pressure_signal(values.ratio, values.signal_unknown, pressure_threshold(threshold))
        result = {"state": "complete" if complete else "partial" if values.known_coverage or self.work_available
                  else "unavailable",
                  "utilization_ratio": ratio_float(values.ratio), "demand_ratio": ratio_float(values.demand),
                  "high_pressure": pressure, "demand_overload": values.demand_overload,
                  "off_shift_actual_work": values.off_shift_actual_work,
                  "zero_capacity_reservation": values.zero_capacity_reservation,
                  "conflict": values.conflict, "pressure_threshold": threshold}
        put_hours(result, "available_hours", values.capacity_us)
        put_hours(result, "occupied_hours", values.measures["occupied_hours"] if complete else None)
        put_hours(result, "summed_load_hours", values.measures["summed_load_hours"] if complete else None)
        if grain in ("week", "shift"):
            statistics = window_statistics(self._daily_cells(resource, calendar, first, last), self.work_available, threshold)[0]
            if grain == "week":
                result.update(statistics)
                return result
            daily_peak = statistics["daily_peak_utilization"]
        else:
            daily_peak = result["utilization_ratio"]
        signal = {"date": group, "start": first.isoformat(), "end": last.isoformat(),
                  **{field: result[field] for field in (
                      "available_hours", "occupied_hours", "summed_load_hours", "utilization_ratio", "demand_ratio")},
                  **{us_key(field): result[us_key(field)] for field in (
                      "available_hours", "occupied_hours", "summed_load_hours")}}
        result.update(daily_peak_utilization=daily_peak,
                      high_pressure_period_count=None if pressure is None else int(pressure),
                      known_high_pressure_period_count=int(pressure is True),
                      high_pressure_periods=[signal] if pressure is True else [],
                      demand_overload_period_count=None if values.demand_overload is None else int(values.demand_overload),
                      conflict_period_count=None if values.conflict is None else int(values.conflict))
        return result

    def period_cell(self, resource, calendar: DayCalendar, bound: PeriodBound, *, grain, threshold):
        """One period's value cell (``bound`` from ``period_bounds``): its measure, light statistics and identity,
        without arrangements."""
        self._ensure(resource, self.period_needs(calendar, [bound], grain=grain))
        first, last, _group, _placeholder = bound
        cell, values = self._cell_facts(resource, first, last, self._span(calendar, first, last),
                                        whole=grain == "week" and self._whole(first, last))
        cell.update(self._period_statistics(resource, calendar, bound, grain, threshold, values),
                    **period_identity(*bound, grain))
        return cell

    def period_facts(self, resource, calendar: DayCalendar, *, bounds: Sequence[PeriodBound], threshold, grain):
        """Every period's light statistics over ``bounds`` (from ``period_bounds``), for full-scope filtering: each
        period's integer values, without its public cell."""
        self._ensure(resource, self.period_needs(calendar, bounds, grain=grain))
        facts = []
        for bound in bounds:
            first, last, _group, _placeholder = bound
            _cell, values = self._cell_values(resource, first, last, self._span(calendar, first, last),
                                              whole=grain == "week" and self._whole(first, last))
            facts.append({**period_identity(*bound, grain),
                          **self._period_statistics(resource, calendar, bound, grain, threshold, values)})
        return facts

    def day_cells_needs(self, resource, calendar: DayCalendar, *, start: Optional[datetime] = None,
                        end: Optional[datetime] = None) -> List[Need]:
        """What ``day_cells`` reads over ``start``..``end``."""
        return self.period_needs(calendar, self.period_bounds(resource, grain="day", start=start, end=end), grain="day")

    def day_cells(self, resource, calendar: DayCalendar, *, start: Optional[datetime] = None,
                  end: Optional[datetime] = None):
        """The natural-day value cells of ``start``..``end`` inside the window (the whole window by default) at the
        default attention line; only those days are measured."""
        self._ensure(resource, self.day_cells_needs(resource, calendar, start=start, end=end))
        return [self.period_cell(resource, calendar, bound, grain="day", threshold=DEFAULT_PRESSURE_THRESHOLD)
                for bound in self.period_bounds(resource, grain="day", start=start, end=end)]

    def period_details(self, resource, calendar: DayCalendar, bound: PeriodBound):
        """One period's arrangements for a detail read: its tasks, conflicts and reservations, and the conflict spans
        its ``conflicts`` list, in order, as ``(start, end, operation indexes, row ranks)``. Rows and conflicts name the
        saved row; a report-segment row also keeps its 0-based ``segment_index``, and each reservation says whether it
        is a saved actual fragment (``is_actual``). Unknown arrangements list none and count no contribution."""
        if not self.work_available:
            return {"conflicts": [], "tasks": [], "reservation_overlaps": [], "reservations": [],
                    "contribution_operation_count": None, "known_contribution_operation_count": None,
                    "reservation_overlap_basis": "reservation_span_overlap"}, []
        first, last, _group, _placeholder = bound
        need = Need("details", datetime_to_us(first), datetime_to_us(last))
        self._ensure(resource, [need])
        details = self.measured[resource["kind"], resource["ref"]].details[need.low, need.high]
        days = self._span(calendar, first, last)
        complete = days.known == days.count
        known_calendar = bool(days.known) or details.cell.measures.has_known_coverage
        tasks, reservations = [], []
        for row, (task, actual) in zip(details.cell.details, details.tasks):
            occupied = us_to_hours(row.inside_us)
            item = {**{key: task[key] for key in _DETAIL_TASK_FIELDS}, "span_hours": us_to_hours(row.end_us - row.start_us),
                    "occupied_hours": occupied if complete else None,
                    "known_occupied_hours": occupied if known_calendar else None,
                    "is_actual": actual}
            reservations.append(item)
            if row.inside_us > 0 or not complete:
                tasks.append(item)
        known_contributors = {task["operation_ref"] for task in tasks
                              if task["known_occupied_hours"] is not None and task["known_occupied_hours"] > 0}
        spans = details.cell.calendar_conflicts
        return (
            {
                "conflicts": format_conflict_spans(spans, details.operation_refs, details.row_refs),
                "tasks": tasks,
                "reservation_overlaps": format_conflict_spans(details.cell.reservation_overlaps,
                                                              details.operation_refs, details.row_refs),
                "reservations": reservations,
                "contribution_operation_count": len(known_contributors) if complete else None,
                "known_contribution_operation_count": len(known_contributors) if known_calendar else None,
                "reservation_overlap_basis": "reservation_span_overlap",
            },
            [(us_to_datetime(span.start_us), us_to_datetime(span.end_us), span.ops, span.ranks) for span in spans],
        )


#: One ``(index, resource)`` a batch measures, with every need its reads name.
MeasureRequest = Tuple[ResourceTaskIndex, Mapping[str, Any], List[Need]]


def prepare_measures(requests: Iterable[Tuple[ResourceTaskIndex, Mapping[str, Any], Iterable[Need]]]) -> None:
    """Measure each ``(index, resource, needs)`` not measured yet, every cell they read kept while they are
    (``prepare_batch_measures``)."""
    wanted: Dict[Tuple[int, str, str], MeasureRequest] = {}
    for index, resource, needs in requests:
        wanted.setdefault((id(index), resource["kind"], resource["ref"]), (index, resource, []))[2].extend(needs)
    rooms: Dict[int, Tuple[OccupancyBudget, ReadCells]] = {}
    for index, resource, needs in wanted.values():
        rooms.setdefault(id(index.budget), (index.budget, ReadCells()))[1].add(
            index, (resource["kind"], resource["ref"]), *read_cells(index.bounds, needs))
    prepare_batch_measures(wanted, rooms)


def prepare_batch_measures(wanted: Mapping[Tuple[int, str, str], MeasureRequest],
                           rooms: Mapping[int, Tuple[OccupancyBudget, ReadCells]]) -> None:
    """Measure what ``wanted`` (each ``(index, resource)`` once, by ``(id(index), kind, ref)``) misses, the cells it
    reads named once per budget in ``rooms`` (by ``id(budget)``): each budget makes room for them first
    (``OccupancyBudget.make_room``), and what is missing is found after. Requests on one calendar context share
    frames; a frame holds at most ``MAX_OCCUPANCY_FRAME_CELLS`` cells and day cells."""
    for budget, reads in rooms.values():
        budget.make_room(reads)
    groups: Dict[Tuple[int, bool, int, int], List[Tuple[ResourceTaskIndex, Mapping[str, Any], Need]]] = defaultdict(list)
    calendars: Dict[Tuple[int, bool, int, int], FrameCalendar] = {}
    for index, resource, needs in wanted.values():
        group_key = (
            (id(index.calendar), True, index._horizon[0], index._horizon[1])
            if index._horizon_truncated
            else (id(index.calendar), False, 0, 0)
        )
        for need in index.missing(resource, needs):
            groups[group_key].append((index, resource, need))
            calendars[group_key] = index.calendar
    for key, items in groups.items():
        calendar = calendars[key]
        check_horizon = not isinstance(calendar, UnreadCalendar)
        batch: List[Tuple[ResourceTaskIndex, Mapping[str, Any], Need]] = []
        used = 0
        batch_first = batch_last = 0
        for item in items:
            cost = frame_cost(item[0].bounds, item[2])
            item_first, item_last = item[0]._horizon
            next_first = item_first if not batch else min(batch_first, item_first)
            next_last = item_last if not batch else max(batch_last, item_last)
            if batch and (
                used + cost > MAX_OCCUPANCY_FRAME_CELLS
                or (check_horizon and next_last - next_first >= _HORIZON_DAYS)
            ):
                measure_frame(calendar, batch)
                batch, used = [], 0
                next_first, next_last = item_first, item_last
            batch.append(item)
            used += cost
            batch_first, batch_last = next_first, next_last
        measure_frame(calendar, batch)
