"""Actual registered downtime versus the exact current formal task intervals.

Only the current official plan's in-use tasks are assessed: a task whose operation was deleted or whose batch was
withdrawn (``DashboardFacts.exited_tasks``) stays in the plan's archive but has no downtime impact to report.

The overlaps come from one aps-solver ``project`` task-intersection scan per snapshot (``DashboardFacts`` keeps it):
the stored integer microseconds go in; each task's overlap with the union of its machine's downtimes and the downtimes
it strictly intersects, ordered by downtime id, come back. Hours and ISO texts are derived once at the public item."""

import hashlib
from typing import Any, Dict, List, NamedTuple, Tuple

from core.infrastructure.kernel_session import default_kernel_session
from core.infrastructure.wire_codec import (
    BIT_DOWNTIME_OVERLAP,
    PROJECT_MODE_TASK_INTERSECTION_SCAN,
    DowntimeInputRow,
    ProjectRequest,
    ProjectResponse,
    TaskDowntimeHitRow,
    TaskDowntimeOverlapRow,
    TaskInputRow,
)
from core.models.duration import us_to_hours
from core.models.workbench_dashboard import MAX_FACT_ROWS, reject_query_too_large
from core.services.workbench import messages
from core.shared.local_datetime import us_to_iso

from .projection import category, observation

_EMPTY_DOWNTIME_REVISION = hashlib.blake2b(digest_size=16).hexdigest()
_NO_OVERLAP = TaskDowntimeOverlapRow(0, 0, 0)


def stored_time(value):
    """数据库 created_at 由 SQLite 按 UTC 写入；发给界面前统一走 messages.stored_utc_text 换算，外发格式仍是接口约定的 ISO。"""
    return messages.stored_utc_text(value).replace(" ", "T")


class DowntimeHits(NamedTuple):
    """在用本厂计划任务（任务投影与原始行成对）与内核逐条给出的停机重叠，``response.task_overlaps`` 与 ``tasks`` 同序。"""

    tasks: List[Tuple[Dict[str, Any], Dict[str, Any]]]
    response: ProjectResponse


def is_downtime_assessed(raw_task, exited) -> bool:
    """停机评估的资格：本厂计划任务、仍在用（未退出当前正式计划）。"""
    return (
        raw_task["source"] == "internal" and raw_task["basis_kind"] == "planned" and raw_task["task_ref"] not in exited
    )


def _scan(facts, raw_tasks, *, need_hit_details) -> ProjectResponse:
    """一次内核任务相交扫描；没有要评估的任务或没有有效停机时不组帧，结果即全零。累计相交对数超过上限即拒绝。"""
    if not raw_tasks or not facts.raw["MachineDowntimes"]:
        empty = ProjectResponse._make([False, 0] + [[] for _field in ProjectResponse._fields[2:]])
        return empty._replace(task_overlaps=[_NO_OVERLAP] * len(raw_tasks) if need_hit_details else [])
    downtimes = facts.raw["MachineDowntimes"]
    machine_index: Dict[str, int] = {}
    for row in downtimes:
        machine_index.setdefault(row["machine_id"], len(machine_index))
    for raw_task in raw_tasks:
        if raw_task["machine_id"] is not None:
            machine_index.setdefault(raw_task["machine_id"], len(machine_index))
    response = default_kernel_session().project(
        ProjectRequest(
            output_mask=BIT_DOWNTIME_OVERLAP,
            mode=PROJECT_MODE_TASK_INTERSECTION_SCAN,
            need_hit_details=need_hit_details,
            max_intersections=MAX_FACT_ROWS,
            machine_count=len(machine_index),
            operator_count=0,
            window_start_us=0,
            window_end_excl_us=0,
            downtimes=[
                DowntimeInputRow(machine_index[row["machine_id"]], row["start_us"], row["end_us"], row["id"])
                for row in downtimes
            ],
            tasks=[
                TaskInputRow(False, 0, raw_task["start_us"], raw_task["end_us"])
                if raw_task["machine_id"] is None
                else TaskInputRow(True, machine_index[raw_task["machine_id"]], raw_task["start_us"], raw_task["end_us"])
                for raw_task in raw_tasks
            ],
            gantt_tasks=[],
            gantt_predecessors=[],
            gantt_segments=[],
        )
    )
    if response.limit_exceeded:
        reject_query_too_large()
    return response


def scan_downtime_hits(facts) -> DowntimeHits:
    exited = facts.exited_tasks
    tasks = [
        (task, raw_task)
        for task, raw_task in zip(facts.tasks, facts.task_rows)
        if is_downtime_assessed(raw_task, exited)
    ]
    return DowntimeHits(tasks, _scan(facts, [raw_task for _, raw_task in tasks], need_hit_details=True))


def count_downtime_overlaps(facts) -> int:
    """只数与停机有重叠的在用本厂计划任务，不要明细，也不配对任务投影。"""
    exited = facts.exited_tasks
    raw_tasks = [raw_task for raw_task in facts.task_rows if is_downtime_assessed(raw_task, exited)]
    return _scan(facts, raw_tasks, need_hit_details=False).overlapped_task_count


def _hit_row(row, hit: TaskDowntimeHitRow, recorded_at: str):
    return {
        "downtime_ref": row["ref"],
        "start": us_to_iso(row["start_us"]),
        "end": us_to_iso(row["end_us"]),
        "overlap_start": us_to_iso(hit.overlap_start_us),
        "overlap_end": us_to_iso(hit.overlap_end_us),
        "reason_code": row["reason_code"],
        "reason": row["reason_detail"],
        "recorded_at": recorded_at,
    }


def build_downtime_observation(
    task,
    raw_task,
    resource_rows,
    downtimes,
    task_hits,
    overlap: TaskDowntimeOverlapRow,
    machine_downtime_revisions,
    recorded_time,
):
    details = [
        _hit_row(
            downtimes[task_hits[idx].downtime_idx],
            task_hits[idx],
            recorded_time(downtimes[task_hits[idx].downtime_idx]),
        )
        for idx in range(overlap.hit_offset, overlap.hit_offset + overlap.hit_count)
    ]
    key = raw_task["machine_id"]
    resource = resource_rows.get(key)
    bad = resource is None
    amount = us_to_hours(overlap.union_overlap_us)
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
        "downtime_revisions": machine_downtime_revisions.get(key, _EMPTY_DOWNTIME_REVISION),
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
    return result, bad


def downtime(facts):
    hits = facts.downtime_hits()
    result, unknown = [], 0
    if hits.tasks:
        resource_rows = {row["machine_id"]: row for row in facts.raw["Machines"]}
        downtimes = facts.raw["MachineDowntimes"]
        task_hits = hits.response.task_hits
        revisions = facts.raw["machine_downtime_revisions"]
        for (task, raw_task), overlap in zip(hits.tasks, hits.response.task_overlaps):
            item, bad = build_downtime_observation(
                task,
                raw_task,
                resource_rows,
                downtimes,
                task_hits,
                overlap,
                revisions,
                facts.recorded_downtime_time,
            )
            result.append(item)
            unknown += bad
    if facts.plan_state != "loaded":
        return result, category(facts.plan_state, issues=facts.plan_issues)
    return result, category("loaded" if result else "no_data", assessed=len(result) - unknown, unknown=unknown)
