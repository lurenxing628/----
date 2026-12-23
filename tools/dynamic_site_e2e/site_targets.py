"""Which v1 tasks and which machine slot the field changes aim at: fixed orderings over the public plan rows, so the same
plan always yields the same targets. A target that cannot be found stops the probe with its reason."""

from collections import defaultdict
from datetime import date, datetime, timedelta
from datetime import time as day_time
from itertools import islice
from typing import Any, Dict, Iterator, List, Mapping, Sequence, Tuple

from web.bootstrap.sample_constraint_checks import require
from web.bootstrap.sample_http import BASE, SampleClient

from .facts import FieldFact

Row = Mapping[str, Any]
#: 在制续占选排产起日两天后才开工的首道工序，让此前已有足够多的过去任务承接其余报工。
_WIP_EARLIEST_DAY = 2
_WIP_MIN_SPAN = timedelta(hours=1)
_DOWNTIME_SPAN = timedelta(hours=2)


def _at(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _order(row: Row) -> Tuple[str, str]:
    return row["start"], row["batch_id"]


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


def shift_windows(client: SampleClient, first: date, last: date) -> List[Tuple[datetime, datetime]]:
    """The factory shift windows of the working days from ``first`` through ``last``, in time order."""
    months: Dict[Tuple[int, int], Dict[str, Row]] = {}
    windows: List[Tuple[datetime, datetime]] = []
    day = first
    while day <= last:
        if (day.year, day.month) not in months:
            month = client.get(BASE + f"/calendar/month?year={day.year}&month={day.month}")
            months[day.year, day.month] = {row["date"]: row["effective"] for row in month["days"]}
        effective = months[day.year, day.month][day.isoformat()]
        if effective["is_working"]:
            windows.extend((_at(window["start"]), _at(window["end"])) for window in effective["windows"])
        day += timedelta(days=1)
    return windows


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
    client: SampleClient,
    first: Sequence[Row],
    rows: Sequence[Row],
    by_batch: Mapping[str, Sequence[Row]],
    now: datetime,
    used: Sequence[str],
) -> Tuple[Row, datetime]:
    """The paused-remainder task and where it resumes: among the multi-piece first operations already over by ``now``,
    the one whose machine and operator share the earliest free stretch after ``now`` -- clear of their other v1 rows
    and of the machine's downtimes, ending before the batch's next operation -- that holds the task's whole planned
    shift time (the remainder plus its fresh setup never needs more); ties by plan order."""
    horizon = max(_at(row["end"]) for row in rows)
    windows = shift_windows(client, min(_at(row["start"]) for row in first).date(), horizon.date())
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
        downtimes = client.get(BASE + "/entities/machine/" + row["machine_ref"] + "/downtimes")["rows"]
        busy.extend(
            (_at(item["start_time"]), _at(item["end_time"])) for item in downtimes if item["status"] == "active"
        )
        need = _shift_time(windows, _at(row["start"]), _at(row["end"]))
        options.extend((slot, order, row) for slot in islice(_resume_slots(windows, busy, now, until, need), 1))
    require(bool(options), f"v1 在 {now} 前结束的多件首道自制任务都找不到暂停后可续做、且不碰别的安排与后道的空档。")
    slot, _, row = min(options, key=lambda item: item[:2])
    return row, slot


def cascade_target(
    client: SampleClient, rows: Sequence[Row], by_batch: Mapping[str, Sequence[Row]], used: Sequence[str]
) -> Tuple[Row, datetime]:
    """The row to drag later with its successors pushed along, and where to: the first internal row (plan order) of an
    untouched batch whose own and later operations are each the last v1 row on their machine and operator, so that
    pushing them meets nothing; it moves to the first shift of the next working day after it ends, late enough to
    push its immediate successor."""
    last: Dict[str, datetime] = defaultdict(lambda: datetime.min)
    for row in rows:
        for ref in (row["machine_ref"], row["operator_ref"]):
            if ref is not None:
                last[ref] = max(last[ref], _at(row["start"]))
    horizon = max(_at(row["end"]) for row in rows)
    windows = shift_windows(client, min(_at(row["end"]) for row in rows).date(), horizon.date() + timedelta(days=14))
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


def other_machine_target(
    client: SampleClient, past: Sequence[Row], rows: Sequence[Row], op_types: Mapping[str, str], machines: Sequence[Row]
) -> Tuple[Row, str]:
    """The first past task (plan order) with another machine of its process type that was idle over the task in v1
    and that its planned operator is authorized and qualified to run; machines are tried by business code."""
    busy: Dict[str, List[Tuple[datetime, datetime]]] = defaultdict(list)
    for row in rows:
        if row["machine_ref"] is not None:
            busy[row["machine_ref"]].append((_at(row["start"]), _at(row["end"])))
    for row in past:
        begin, end = _at(row["start"]), _at(row["end"])
        for entity in sorted(machines, key=lambda entity: entity["business_code"]):
            ref = entity["ref"]
            if (
                ref == row["machine_ref"]
                or op_types[row["operation_ref"]] not in entity["relationships"]["op_type_refs"]
                or any(low < end and begin < high for low, high in busy[ref])
            ):
                continue
            operators = client.get(BASE + "/entities/machine/" + ref + "/operator-permissions")["operators"]
            if any(
                person["operator_ref"] == row["operator_ref"]
                and person["authorization"] is not None
                and person["qualified"] is True
                for person in operators
            ):
                return row, ref
    raise RuntimeError("v1 过去的首道自制任务都找不到同工种、当时空闲且原操作员已授权的另一台设备。")


def _next_work_window(client: SampleClient, now: datetime) -> Tuple[datetime, datetime]:
    """The first factory shift window of at least ``_DOWNTIME_SPAN`` on a working day after ``now``'s day."""
    day = now.date() + timedelta(days=1)
    for begin, end in shift_windows(client, day, day + timedelta(days=31)):
        if end - begin >= _DOWNTIME_SPAN:
            return begin, begin + _DOWNTIME_SPAN
    raise RuntimeError(f"{now.date()} 之后一个月内没有可放 {_DOWNTIME_SPAN} 停机的工作班次。")


def downtime_target(
    client: SampleClient, rows: Sequence[Row], now: datetime, facts: Sequence[FieldFact]
) -> Dict[str, Any]:
    """A future in-shift downtime on the machine with the most later unstarted tasks whose v1 plan leaves that shift
    window free; machines carrying a reported task are left alone (ties by machine ref)."""
    begin, end = _next_work_window(client, now)
    reported = {fact.machine_ref for fact in facts}
    later: Dict[str, int] = defaultdict(int)
    blocked = set()
    for row in rows:
        machine = row["machine_ref"]
        if machine is None or machine in reported:
            continue
        if _at(row["start"]) < end and begin < _at(row["end"]):
            blocked.add(machine)
        elif _at(row["start"]) >= end:
            later[machine] += 1
    choices = sorted((-count, machine) for machine, count in later.items() if machine not in blocked)
    require(bool(choices), f"没有在 {begin}~{end} 空闲且之后还有未开工任务的设备可放停机。")
    return {"machine_ref": choices[0][1], "start": begin, "end": end}
