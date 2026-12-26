"""Deterministic target selection over formal plans, unified blueprint capability index and cached shift calendar."""

from collections import defaultdict
from datetime import date, datetime, timedelta
from datetime import time as day_time
from itertools import islice
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Set, Tuple

from web.sample_suite.sample_constraint_checks import require
from web.sample_suite.sample_http import BASE, SampleClient

from .invariants import MergedGroupKey, row_spans

Row = Mapping[str, Any]
#: 在制续占选排产起日两天后才开工的首道工序，让此前已有足够多的过去任务承接其余报工。
_WIP_EARLIEST_DAY = 2
_WIP_MIN_SPAN = timedelta(hours=1)
_COLLIDING_DOWNTIME_SPAN = timedelta(minutes=10)


def _at(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _order(row: Row) -> Tuple[str, str]:
    return row["start"], row["batch_id"]


def _ceil_minute(moment: datetime) -> datetime:
    if moment.second == 0 and moment.microsecond == 0:
        return moment
    return moment.replace(second=0, microsecond=0) + timedelta(minutes=1)


class ShiftCalendar:
    """Caches ``/calendar/month`` responses across stages so each month is fetched once."""

    def __init__(self, client: SampleClient) -> None:
        self._client = client
        self._months: Dict[Tuple[int, int], Dict[str, Row]] = {}

    def windows(self, first: date, last: date) -> List[Tuple[datetime, datetime]]:
        windows: List[Tuple[datetime, datetime]] = []
        day = first
        while day <= last:
            key = (day.year, day.month)
            if key not in self._months:
                month = self._client.get(BASE + f"/calendar/month?year={day.year}&month={day.month}")
                self._months[key] = {row["date"]: row["effective"] for row in month["days"]}
            effective = self._months[key][day.isoformat()]
            if effective["is_working"]:
                windows.extend((_at(window["start"]), _at(window["end"])) for window in effective["windows"])
            day += timedelta(days=1)
        return windows


class SiteIndex:
    """Single source of blueprint machines, skills, permissions, downtimes, quantities and merged external groups."""

    def __init__(self, seed: Mapping[str, Any]) -> None:
        self.seed = seed
        blueprint = seed["blueprint"]
        refs = seed["refs"]
        op_type_refs = refs["op_type"]
        machine_refs = refs["machine"]
        operator_refs = refs["operator"]
        self.machine_codes: Dict[str, str] = {
            machine_refs[row["business_code"]]: row["business_code"] for row in blueprint["resources"]["machines"]
        }
        self.machine_op_types: Dict[str, Set[str]] = {
            machine_refs[row["business_code"]]: {op_type_refs[code] for code in row["relationships"]["op_type_codes"]}
            for row in blueprint["resources"]["machines"]
        }
        self.operator_skills: Dict[str, Set[str]] = {
            operator_refs[row["business_code"]]: {op_type_refs[code] for code in row["relationships"]["skill_codes"]}
            for row in blueprint["resources"]["operators"]
        }
        self.permissions: Set[Tuple[str, str]] = {
            (operator_refs[row["operator_code"]], machine_refs[code])
            for row in blueprint["operator_machine_permissions"]
            for code in row["machine_codes"]
        }
        self.blueprint_downtimes: Dict[str, List[Tuple[datetime, datetime]]] = defaultdict(list)
        for item in blueprint["machine_downtimes"]:
            m_ref = machine_refs[item["machine_code"]]
            self.blueprint_downtimes[m_ref].append((_at(item["fields"]["start_time"]), _at(item["fields"]["end_time"])))
        self.parts_by_code: Dict[str, Mapping[str, Any]] = {part["business_code"]: part for part in blueprint["parts"]}
        self.batch_part_code: Dict[str, str] = {
            batch["business_code"]: batch["part_code"] for batch in blueprint["batches"]
        }
        self.batch_refs: Dict[str, str] = dict(refs["batch"])

    def batch_quantities(self, urgent: Optional[Mapping[str, Any]] = None) -> Dict[str, int]:
        quantities = {row["business_code"]: row["fields"]["quantity"] for row in self.seed["blueprint"]["batches"]}
        if urgent is not None:
            quantities[urgent["business_code"]] = urgent["quantity"]
        return quantities

    def operation_refs(self, urgent: Optional[Mapping[str, Any]] = None) -> Set[str]:
        refs = {ref for ops in self.seed["operation_refs"].values() for ref in ops.values()}
        if urgent is not None:
            refs.update(urgent["operation_refs"])
        return refs

    def merged_external_groups(self, urgent: Optional[Mapping[str, Any]] = None) -> Dict[MergedGroupKey, str]:
        mapping: Dict[MergedGroupKey, str] = {}
        for batch in self.seed["blueprint"]["batches"]:
            code = batch["business_code"]
            part = self.parts_by_code[batch["part_code"]]
            op_refs = self.seed["operation_refs"][code]
            for index, group in enumerate(part["groups"]):
                group_key = f"{code}::G{index}"
                for seq in group["sequences"]:
                    mapping[(code, None, op_refs[str(seq)])] = group_key
        if urgent is not None:
            code = urgent["business_code"]
            part = self.parts_by_code[urgent["part_code"]]
            op_refs = urgent["operation_refs_by_seq"]
            for index, group in enumerate(part["groups"]):
                group_key = f"{code}::G{index}"
                for seq in group["sequences"]:
                    mapping[(code, None, op_refs[seq])] = group_key
        return mapping

    def alternate_machine(
        self,
        *,
        op_type_ref: str,
        operator_ref: str,
        orig_machine_ref: str,
        begin: datetime,
        end: datetime,
        busy_by_machine: Mapping[str, Sequence[Tuple[datetime, datetime]]],
    ) -> Optional[str]:
        """First authorized & qualified alternate machine (by business code) free across ``[begin, end)``."""
        if op_type_ref not in self.operator_skills[operator_ref]:
            return None
        for machine_ref in sorted(self.machine_codes, key=lambda ref: self.machine_codes[ref]):
            if (
                machine_ref == orig_machine_ref
                or op_type_ref not in self.machine_op_types[machine_ref]
                or (operator_ref, machine_ref) not in self.permissions
            ):
                continue
            if any(low < end and begin < high for low, high in busy_by_machine.get(machine_ref, ())):
                continue
            return machine_ref
        return None


def first_internal_rows(rows: Sequence[Row]) -> List[Row]:
    """Each batch's first operation when it is made in house, in plan order (start, batch code)."""
    first: Dict[str, Row] = {}
    for row in rows:
        if row["batch_id"] not in first or row["sequence"] < first[row["batch_id"]]["sequence"]:
            first[row["batch_id"]] = row
    return sorted((row for row in first.values() if row["source"] == "internal"), key=_order)


def straddled_target(first: Sequence[Row], start: date) -> Tuple[Row, datetime]:
    """The WIP continuation task and the field instant: the earliest multi-piece first operation starting at least
    ``_WIP_EARLIEST_DAY`` days into the window and lasting ``_WIP_MIN_SPAN``; the instant is its midpoint's minute."""
    earliest = datetime.combine(start + timedelta(days=_WIP_EARLIEST_DAY), day_time(0))
    for row in first:
        begin, end = _at(row["start"]), _at(row["end"])
        if row["quantity"] > 1 and begin >= earliest and end - begin >= _WIP_MIN_SPAN:
            return row, (begin + (end - begin) / 2).replace(second=0, microsecond=0)
    raise RuntimeError(
        f"v1 没有排产起日 {_WIP_EARLIEST_DAY} 天后开工、至少 {_WIP_MIN_SPAN} 的多件首道自制任务，无法形成在制续占。"
    )


def _shift_time(windows: Sequence[Tuple[datetime, datetime]], begin: datetime, end: datetime) -> timedelta:
    return sum((min(end, high) - max(begin, low) for low, high in windows if low < end and begin < high), timedelta())


def _resume_slots(
    windows: Sequence[Tuple[datetime, datetime]],
    busy: Sequence[Tuple[datetime, datetime]],
    now: datetime,
    until: datetime,
    need: timedelta,
) -> Iterator[datetime]:
    """Each stretch of ``[now, until)`` that no busy interval touches and that holds at least ``need`` shift time, in
    time order and given by its first shift instant."""
    cursor = now
    for low, high in sorted(busy) + [(until, until)]:
        if high <= cursor:
            continue
        end = min(low, until)
        if end > cursor and _shift_time(windows, cursor, end) >= need:
            yield min(max(cursor, begin) for begin, close in windows if close > cursor and begin < end)
        cursor = max(cursor, high)
        if cursor >= until:
            return


def paused_target(
    calendar: ShiftCalendar,
    site_index: SiteIndex,
    first: Sequence[Row],
    rows: Sequence[Row],
    by_batch: Mapping[str, Sequence[Row]],
    now: datetime,
    used: Sequence[str],
) -> Tuple[Row, datetime]:
    """The paused-remainder task and where it resumes: reuses cached shift windows and blueprint downtimes."""
    horizon = max(_at(row["end"]) for row in rows)
    windows = calendar.windows(min(_at(row["start"]) for row in first).date(), horizon.date())
    options: List[Tuple[datetime, int, Row]] = []
    for order, row in enumerate(first):
        if row["batch_id"] in used or row["quantity"] < 2 or _at(row["end"]) > now:
            continue
        until = min(
            (_at(other["start"]) for other in by_batch[row["batch_id"]] if other["sequence"] > row["sequence"]),
            default=horizon + timedelta(days=7),
        )
        if until <= now:
            continue
        busy = [
            (_at(other["start"]), _at(other["end"]))
            for other in rows
            if other is not row
            and (other["machine_ref"] == row["machine_ref"] or other["operator_ref"] == row["operator_ref"])
        ]
        busy.extend(site_index.blueprint_downtimes.get(row["machine_ref"], ()))
        need = _shift_time(windows, _at(row["start"]), _at(row["end"]))
        options.extend((slot, order, row) for slot in islice(_resume_slots(windows, busy, now, until, need), 1))
    require(bool(options), f"v1 在 {now} 前结束的多件首道自制任务都找不到暂停后可续做、且不碰别的安排与后道的空档。")
    slot, _, row = min(options, key=lambda item: item[:2])
    return row, slot


def cascade_target(
    calendar: ShiftCalendar, rows: Sequence[Row], by_batch: Mapping[str, Sequence[Row]], used: Sequence[str]
) -> Tuple[Row, datetime]:
    """The row to drag later with its successors pushed along, and where to."""
    last: Dict[str, datetime] = defaultdict(lambda: datetime.min)
    for row in rows:
        for ref in (row["machine_ref"], row["operator_ref"]):
            if ref is not None:
                last[ref] = max(last[ref], _at(row["start"]))
    horizon = max(_at(row["end"]) for row in rows)
    windows = calendar.windows(min(_at(row["end"]) for row in rows).date(), horizon.date() + timedelta(days=14))
    for row in sorted(rows, key=_order):
        if row["source"] != "internal" or row["batch_id"] in used:
            continue
        chain = sorted(
            (other for other in by_batch[row["batch_id"]] if other["sequence"] >= row["sequence"]),
            key=lambda other: other["sequence"],
        )
        if len(chain) < 2 or any(
            _at(other["start"]) < last[ref]
            for other in chain
            for ref in (other["machine_ref"], other["operator_ref"])
            if ref is not None
        ):
            continue
        target = min(begin for begin, _ in windows if begin.date() > _at(row["end"]).date())
        if _at(chain[1]["start"]) < target + (_at(row["end"]) - _at(row["start"])):
            return row, target
    raise RuntimeError("v1 没有本身与后道都是所在设备、人员最后一道安排的自制行，无法安全演示拖动顺延。")


def _machine_busy_map(
    rows: Sequence[Row],
    downtimes_by_machine: Mapping[str, Sequence[Tuple[datetime, datetime]]],
) -> Dict[str, List[Tuple[datetime, datetime]]]:
    busy: Dict[str, List[Tuple[datetime, datetime]]] = defaultdict(list)
    for machine_ref, spans in downtimes_by_machine.items():
        busy[machine_ref].extend(spans)
    for row in rows:
        for span in row_spans(row):
            if span.machine_ref is not None and span.end > span.start:
                busy[span.machine_ref].append((span.start, span.end))
    return busy


def other_machine_target(
    site_index: SiteIndex, past: Sequence[Row], rows: Sequence[Row], op_types: Mapping[str, str]
) -> Tuple[Row, str]:
    """The first past task (plan order) with an authorized, qualified alternate machine free over its v1 interval."""
    busy = _machine_busy_map(rows, site_index.blueprint_downtimes)
    for row in past:
        alt = site_index.alternate_machine(
            op_type_ref=op_types[row["operation_ref"]],
            operator_ref=row["operator_ref"],
            orig_machine_ref=row["machine_ref"],
            begin=_at(row["start"]),
            end=_at(row["end"]),
            busy_by_machine=busy,
        )
        if alt is not None:
            return row, alt
    raise RuntimeError("v1 过去的首道自制任务都找不到同工种、当时空闲且原操作员已授权的另一台设备。")


def _in_shift_downtime_slot(
    windows: Sequence[Tuple[datetime, datetime]],
    span_start: datetime,
    span_end: datetime,
    now: datetime,
    *,
    blocked: Sequence[Tuple[datetime, datetime]],
) -> Optional[Tuple[datetime, datetime]]:
    """Earliest whole-minute ``_COLLIDING_DOWNTIME_SPAN`` interval inside ``[max(span_start, now), span_end]`` and a
    single shift window."""
    usable_start = max(span_start, now)
    if span_end - usable_start < _COLLIDING_DOWNTIME_SPAN:
        return None
    for w_start, w_end in windows:
        low = max(usable_start, w_start)
        high = min(span_end, w_end)
        if high - low < _COLLIDING_DOWNTIME_SPAN:
            continue
        candidate = _ceil_minute(low)
        if candidate == span_start and high - candidate >= _COLLIDING_DOWNTIME_SPAN + timedelta(minutes=2):
            candidate = candidate + timedelta(minutes=1)
        end = candidate + _COLLIDING_DOWNTIME_SPAN
        if end <= high and not any(b_low < end and candidate < b_high for b_low, b_high in blocked):
            return candidate, end
    return None


def colliding_downtime_target(
    calendar: ShiftCalendar,
    site_index: SiteIndex,
    rows: Sequence[Row],
    now: datetime,
    excluded_batches: Set[str],
    op_types: Mapping[str, str],
) -> Dict[str, Any]:
    """Deterministic Downtime #1 target on v2: an unstarted internal planned task (outside reported batches and frozen
    rows) that fits a 10-minute in-shift downtime after ``now`` and has an idle, authorized alternate machine for the
    same operator over its full interval."""
    horizon = max(_at(row["end"]) for row in rows)
    windows = calendar.windows(now.date(), horizon.date())
    busy = _machine_busy_map(rows, site_index.blueprint_downtimes)
    candidates: List[Tuple[datetime, str, int, Row, Any]] = []
    for row in rows:
        if (
            row["source"] != "internal"
            or row["batch_id"] in excluded_batches
            or row["occupied_segments"]
            or row["retention_reason"] != "none"
        ):
            continue
        for span in row_spans(row):
            if (
                span.role == "planned"
                and span.end > span.start
                and span.end > now
                and span.machine_ref is not None
                and span.operator_ref is not None
            ):
                candidates.append((span.start, row["batch_id"], row["sequence"], row, span))
    candidates.sort(key=lambda item: item[:3])
    for _start, _batch, _seq, row, span in candidates:
        slot = _in_shift_downtime_slot(
            windows,
            span.start,
            span.end,
            now,
            blocked=site_index.blueprint_downtimes.get(span.machine_ref, ()),
        )
        if slot is None:
            continue
        alt = site_index.alternate_machine(
            op_type_ref=op_types[row["operation_ref"]],
            operator_ref=span.operator_ref,
            orig_machine_ref=span.machine_ref,
            begin=span.start,
            end=span.end,
            busy_by_machine=busy,
        )
        if alt is not None:
            return {
                "machine_ref": span.machine_ref,
                "start": slot[0],
                "end": slot[1],
                "operation_ref": row["operation_ref"],
                "batch_id": row["batch_id"],
                "sequence": row["sequence"],
            }
    raise RuntimeError("v2 找不到满足同人同窗存在合法空闲备用机的 10 分钟必撞停机靶点。")


def withdraw_downtime_target(
    calendar: ShiftCalendar,
    site_index: SiteIndex,
    rows: Sequence[Row],
    now: datetime,
    excluded_batches: Set[str],
    extra_downtimes: Sequence[Mapping[str, Any]],
) -> Dict[str, Any]:
    """Deterministic Downtime #2 + withdrawal target on v3: an in-use batch with no reports and no outsourcing receipts,
    plus a second active control batch for actual-Gantt comparison."""
    horizon = max(_at(row["end"]) for row in rows)
    windows = calendar.windows(now.date(), horizon.date())
    downtimes: Dict[str, List[Tuple[datetime, datetime]]] = defaultdict(list)
    for m_ref, spans in site_index.blueprint_downtimes.items():
        downtimes[m_ref].extend(spans)
    for dt in extra_downtimes:
        downtimes[dt["machine_ref"]].append((dt["start"], dt["end"]))

    by_batch: Dict[str, List[Row]] = defaultdict(list)
    for row in rows:
        by_batch[row["batch_id"]].append(row)

    eligible_batches = [
        batch_id
        for batch_id in sorted(by_batch)
        if batch_id not in excluded_batches
        and all(
            not r["occupied_segments"] and r["retention_reason"] not in ("report_protected", "wip_continuation")
            for r in by_batch[batch_id]
        )
    ]
    require(len(eligible_batches) >= 2, f"v3 找不到足够的可撤出批次与对照批次：{len(eligible_batches)}")
    for batch_id in eligible_batches:
        internal = sorted(
            (r for r in by_batch[batch_id] if r["source"] == "internal"),
            key=lambda r: (r["start"], r["sequence"]),
        )
        for row in internal:
            for span in row_spans(row):
                if span.role != "planned" or span.end <= span.start or span.machine_ref is None:
                    continue
                slot = _in_shift_downtime_slot(
                    windows, span.start, span.end, now, blocked=downtimes.get(span.machine_ref, ())
                )
                if slot is not None:
                    control = next(other for other in eligible_batches if other != batch_id)
                    return {
                        "batch_id": batch_id,
                        "control_batch_id": control,
                        "machine_ref": span.machine_ref,
                        "operation_ref": row["operation_ref"],
                        "sequence": row["sequence"],
                        "start": slot[0],
                        "end": slot[1],
                    }
    raise RuntimeError("v3 找不到可放 10 分钟停机的无报工、无外协在用批次。")
