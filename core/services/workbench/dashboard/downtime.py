"""Actual registered downtime versus the exact current formal task intervals.

Only the current official plan's in-use tasks are assessed: a task whose operation was deleted or whose batch was
withdrawn (``DashboardFacts.exited_tasks``) stays in the plan's archive but has no downtime impact to report."""

import hashlib
from bisect import bisect_left, bisect_right
from collections import defaultdict
from typing import Mapping

from core.models.workbench_dashboard import MAX_FACT_ROWS, bounded
from core.services.capacity.plan_calendar_intervals import IntervalIndex, union_sorted
from core.services.workbench import messages
from core.shared.local_datetime import row_interval

from .projection import category, observation

_EMPTY_DOWNTIME_REVISION = hashlib.blake2b(digest_size=16).hexdigest()


def stored_time(value):
    """数据库 created_at 由 SQLite 按 UTC 写入；发给界面前统一走 messages.stored_utc_text 换算，外发格式仍是接口约定的 ISO。"""
    return messages.stored_utc_text(value).replace(" ", "T")


def recorded_time(index, row):
    cache = index["recorded_at"]
    key = row["id"]
    if key not in cache:
        cache[key] = stored_time(row["created_at"])
    return cache[key]


def _build_interval_tree(ordered_items):
    if not ordered_items:
        return None
    center = ordered_items[len(ordered_items) // 2][0]
    left_items, right_items, by_start = [], [], []
    for item in ordered_items:
        if item[1] <= center:
            left_items.append(item)
        elif item[0] > center:
            right_items.append(item)
        else:
            by_start.append(item)
    span_starts = [item[0] for item in by_start]
    by_end = sorted(by_start, key=lambda item: (item[1], item[2]))
    span_ends = [item[1] for item in by_end]
    return (
        center,
        span_starts,
        by_start,
        span_ends,
        by_end,
        _build_interval_tree(left_items),
        _build_interval_tree(right_items),
    )


def downtime_index(raw, machine_revisions: Mapping[str, str]):
    """Read each active downtime's stored window once."""
    by_machine, recorded_at = defaultdict(list), {}
    for row in raw:
        low, high = row_interval(row)
        by_machine[row["machine_id"]].append((low, high, row))
    indexes = {}
    search = {}
    for key, values in by_machine.items():
        ordered = sorted((low, high, row["id"], row) for low, high, row in values)
        indexes[key] = IntervalIndex.from_normalized(union_sorted((low, high) for low, high, _, _ in ordered))
        starts = [low for low, _, _, _ in ordered]
        sorted_ends = sorted(high for _, high, _, _ in ordered)
        search[key] = (starts, sorted_ends, _build_interval_tree(ordered))
    return {
        "recorded_at": recorded_at,
        "indexes": indexes,
        "search": search,
        "machine_revisions": machine_revisions,
    }


def _overlaps(search_entry, index, low, high):
    _, _, tree = search_entry
    matched = []
    stack = [tree]
    while stack:
        center, span_starts, by_start, span_ends, by_end, left, right = stack.pop()
        if high <= center:
            cut = bisect_left(span_starts, high)
            matched.extend(by_start[:cut])
            if left is not None:
                stack.append(left)
        elif low > center:
            cut = bisect_right(span_ends, low)
            matched.extend(by_end[cut:])
            if right is not None:
                stack.append(right)
        else:
            matched.extend(by_start)
            if left is not None:
                stack.append(left)
            if right is not None:
                stack.append(right)
    matched.sort(key=lambda item: item[2])
    return [
        {
            "downtime_ref": row["ref"],
            "start": start.isoformat(),
            "end": end.isoformat(),
            "overlap_start": max(start, low).isoformat(),
            "overlap_end": min(end, high).isoformat(),
            "reason_code": row["reason_code"],
            "reason": row["reason_detail"],
            "recorded_at": recorded_time(index, row),
        }
        for start, end, _, row in matched
    ]


def _task(task, raw_task, resource_rows, index, *, interval):
    key = raw_task["machine_id"]
    low, high = interval
    resource = resource_rows.get(key)
    bad = resource is None
    amount = index["indexes"][key].hours_between(low, high) if key in index["indexes"] else 0.0
    details = _overlaps(index["search"][key], index, low, high) if amount else []
    source = {
        "kind": "registered_downtime_overlap",
        "plan_ref": task["plan_ref"],
        "task_ref": task["task_ref"],
        "operation_ref": task["operation_ref"],
        "machine_ref": task["machine_ref"],
        "planned_start": task["start"],
        "planned_end": task["end"],
        "downtimes": details,
        "overlap_hours": amount if not bad else None,
        "known_overlap_hours": amount,
        "delay_after_reschedule_hours": None,
        "basis": "union_of_registered_downtime_intersections",
    }
    active = True if amount else None if bad else False
    code, message = {
        True: ("downtime_overlap", "计划安排与停机时段重叠。"),
        None: ("downtime_unknown", "停机记录或设备资料填得不对，还判断不了。"),
        False: ("no_overlap", "正式安排与已登记有效停机无重叠。"),
    }[active]
    source_revision = {
        "machine_id": key,
        "has_resource": resource is not None,
        "task_source": raw_task["source"],
        "downtime_revisions": index["machine_revisions"].get(key, _EMPTY_DOWNTIME_REVISION),
    }
    result = observation(
        "downtime",
        task["task_ref"],
        task["batch_id"] + " · " + task["process_label"],
        source,
        active,
        code,
        message,
        source_revision,
    )
    return result, bad, len(details)


def downtime_overlap_count(facts):
    if "downtime" in facts._observations:
        return sum(1 for item in facts._observations["downtime"][0] if item["source"]["known_overlap_hours"])
    index = facts.downtime_index()
    overlaps, intersections = 0, 0
    exited = facts.exited_tasks
    for raw_task in facts.task_rows:
        if raw_task["source"] != "internal" or raw_task["basis_kind"] != "planned" or raw_task["task_ref"] in exited:
            continue
        key = raw_task["machine_id"]
        if key not in index["indexes"]:
            continue
        low, high = row_interval(raw_task)
        if index["indexes"][key].hours_between(low, high):
            overlaps += 1
            starts, sorted_ends, _ = index["search"][key]
            intersections += bisect_left(starts, high) - bisect_right(sorted_ends, low)
            bounded(range(intersections), MAX_FACT_ROWS)
    return overlaps


def downtime(facts):
    result, unknown, intersections = [], 0, 0
    if facts.tasks:
        index, resource_rows = facts.downtime_index(), {row["machine_id"]: row for row in facts.raw["Machines"]}
        exited = facts.exited_tasks
        for task, raw_task in zip(facts.tasks, facts.task_rows):
            if raw_task["source"] != "internal" or raw_task["basis_kind"] != "planned" or raw_task["task_ref"] in exited:
                continue
            item, bad, count = _task(
                task,
                raw_task,
                resource_rows,
                index,
                interval=row_interval(raw_task),
            )
            result.append(item)
            unknown += bad
            intersections += count
            bounded(range(intersections), MAX_FACT_ROWS)
    if facts.plan_state != "loaded":
        return result, category(facts.plan_state, issues=facts.plan_issues)
    return result, category("loaded" if result else "no_data", assessed=len(result) - unknown, unknown=unknown)
