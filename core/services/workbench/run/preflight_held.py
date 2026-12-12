"""排产检查保留安排与在制续占冲突入口：从存活底盘先选保留集合、复核现场兑现，并统一核对历史段、续占尾段与停机冲突。"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from heapq import heappop, heappush
from typing import AbstractSet, Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from core.models.workbench_preflight import issue, window_label
from core.services.scheduler.run.baseline_retention_seeds import BATCH_PINNED_SEED_SOURCE
from core.services.scheduler.run.freeze_window import DISABLED_BY_CONFIG
from core.services.workbench.facts.archived_calendar import planned_machine_span
from core.services.workbench.facts.stored_algo_inputs import stored_batch_operation

from .input_runtime import RetainedArrangements, retained_arrangements, runtime_resource_inputs
from .retained_seed_validation import (
    KEEP_MESSAGE,
    HeldSeedLabel,
    format_held_time,
    validate_retained_seeds,
)
from .schedule_occupancy_constraints import ResourceOverlapConflict


def _skipped_freeze(held, batches):
    if not held.skipped_batch_ids:
        return []
    refs = {row["batch_id"]: row["ref"] for row in batches}
    message = (
        f"这批后面工序的原安排在不重排时段（{window_label(held.hold_window)}）内，但前面还有没报工的工序原安排"
        "排在排产起日之前，或者还没排过，整批前后顺序保不住，这次这批不保留原安排，会和其它工序一起重排。"
        "如前道其实已经开工或做完，请先到现场记录登记报工再排产，就能保留后道的原安排。"
    )
    return [
        issue("freeze_window_skipped", message, batch_ref=refs[batch_id], batch_id=batch_id)
        for batch_id in sorted(held.skipped_batch_ids)
    ]


def _marks(seeds, cycles):
    """{工序: 保留标记}：排产检查结果里每道工序 held 字段的来源，与候选任务行的保留原因同一口径（``facts/retention``）。

    合并外协组按实际周期派生的成员（``cycles``）由组推导保留、不算钉死或不重排时段保留，不标 held；
    它们照常参与周期冲突核对。"""
    return {
        seed["op_id"]: {
            "basis": "batch_pinned" if seed["seed_source"] == BATCH_PINNED_SEED_SOURCE else "hold_window",
            "start": seed["start_time"].isoformat(),
            "end": seed["end_time"].isoformat(),
        }
        for seed in seeds
        if seed["op_id"] not in cycles
    }


def held_arrangement_reasons(
    facts,
    checks,
    settings,
    version,
    batches,
    operations,
    rows,
    cycles,
    *,
    start,
    hold_window_bounds,
    execution_projections,
    closed_out_op_ids,
    pinned_batch_ids,
    ledger_changes_by_op,
):
    """返回 (阻断原因, 提醒, {工序: 保留标记}, 保留安排结果)。

    先从存活底盘原排程行扣减已结案与已报工（由执行处置接管）工序，选出钉死批次与不重排时段必须保留的原预约集合，
    再逐一复核齐套、物料、停机、资源资格、点事件与前后道；纯底盘无冲突全落入不重排时段合法放行。
    """
    if not pinned_batch_ids and hold_window_bounds is None:
        return [], [], {}, RetainedArrangements(freeze=DISABLED_BY_CONFIG)
    by_id = {op["id"]: op for op in operations}
    retained = retained_arrangements(
        facts=facts,
        prev_version=version,
        start_dt=start,
        operations=[stored_batch_operation(op) for op in operations],
        execution_projections=execution_projections,
        closed_out_op_ids=closed_out_op_ids,
        pinned_batch_ids=pinned_batch_ids,
        hold_window=hold_window_bounds,
    )
    seeds = retained.seed_results
    if not seeds:
        return [], _skipped_freeze(retained.freeze, batches), {}, retained
    seed_issues = validate_retained_seeds(
        facts,
        checks,
        settings,
        batches,
        operations,
        seeds,
        start=start,
        hold_window_bounds=retained.freeze.hold_window,
        cycles=cycles,
        ledger_changes_by_op=ledger_changes_by_op,
    )
    blocked_op_ids = {item.op_id for item in seed_issues}
    blockers = [facts.public_issue(item.issue, by_id[item.op_id]) for item in seed_issues]
    rows_by_op = {row["op_id"]: row for row in rows}
    for seed in seeds:
        op_id = seed["op_id"]
        if op_id in cycles:
            continue
        if rows_by_op[op_id]["status"] == "skipped" and op_id not in blocked_op_ids:
            held = HeldSeedLabel(seed, retained.freeze.hold_window)
            problem = issue(
                "locked_operation_excluded",
                f"{held.text}，但这道工序按当前齐套、资源或前道条件本次被跳过，无法保留原安排。"
                + KEEP_MESSAGE
                + held.action("核对该批次齐套、资源设置和前道状态"),
            )
            blockers.append(facts.public_issue(problem, by_id[op_id]))
    return blockers, _skipped_freeze(retained.freeze, batches), _marks(seeds, cycles), retained


def _continuation_downtime_blockers(facts, by_id, continuations):
    """续占只按正时长尾段核停机（``planned_machine_span``）：尾段为零的续占不读停机。"""
    downtimes = runtime_resource_inputs(facts)
    blockers = []
    for op_id, changes in continuations:
        tail = planned_machine_span(by_id[op_id]["source"], changes["actual_machine_id"],
                                    changes["continuation_tail_start"], changes["continuation_eta"], completed=False)
        if tail is None:
            continue
        machine_id, tail_start, eta = tail
        overlap = downtimes.downtime_index(machine_id).between(tail_start, eta)
        if not overlap:
            continue
        span = f"{format_held_time(tail_start)} 至 {format_held_time(eta)}"
        dt_span = f"{format_held_time(overlap[0][0])} 至 {format_held_time(overlap[0][1])}"
        problem = issue(
            "locked_downtime_conflict",
            f"这道工序正在连续占机（{span}，设备 {machine_id}），但这台设备在 {dt_span} 有停机。"
            "请到工作日历核对这条停机，或到现场记录调整预计完工时间或登记暂停。",
        )
        op = by_id[op_id]
        blockers.append(facts.public_issue(problem, op, disposition_op=op))
    return blockers


def _build_preflight_resource_timelines(
    active_seeds,
    continuations,
    ledger_changes_by_op: Mapping[int, Mapping[str, Any]],
    outside_occupancies,
) -> Dict[Tuple[str, str], Tuple[Tuple[datetime, datetime, int, bool], ...]]:
    """构建预检共用资源时间轴：本工序历史段入历史轴一次，续占尾段与保留预约入计划轴一次，绝不重复塞入自撞。"""
    timelines: Dict[Tuple[str, str], List[Tuple[datetime, datetime, int, bool]]] = defaultdict(list)
    for op_id, changes in sorted(ledger_changes_by_op.items()):
        for seg_start, seg_end, machine_id, operator_id, _ in changes["execution_frozen_segments"]:
            timelines["machine_id", machine_id].append((seg_start, seg_end, op_id, True))
            timelines["operator_id", operator_id].append((seg_start, seg_end, op_id, True))
    for occupancy in outside_occupancies:
        span = (occupancy.start_time, occupancy.end_time, occupancy.op_id, True)
        timelines["machine_id", occupancy.machine_id].append(span)
        timelines["operator_id", occupancy.operator_id].append(span)
    for op_id, changes in continuations:
        tail_start, eta = changes["continuation_tail_start"], changes["continuation_eta"]
        machine_id, operator_id = changes["actual_machine_id"], changes["actual_operator_id"]
        timelines["machine_id", machine_id].append((tail_start, eta, op_id, False))
        timelines["operator_id", operator_id].append((tail_start, eta, op_id, False))
    for seed in active_seeds:
        if seed["source"] != "internal" or seed["start_time"] >= seed["end_time"]:
            continue
        op_id, s_start, s_end = seed["op_id"], seed["start_time"], seed["end_time"]
        if seed["machine_id"] is not None:
            timelines["machine_id", seed["machine_id"]].append((s_start, s_end, op_id, False))
        if seed["operator_id"] is not None:
            timelines["operator_id", seed["operator_id"]].append((s_start, s_end, op_id, False))
    return {key: tuple(sorted(intervals)) for key, intervals in timelines.items()}


def _overlap_blocker(conflict, *, held_by_op, cont_by_op, window):
    resource_label = (
        f"设备 {conflict.resource_id}"
        if conflict.resource_kind == "machine_id"
        else f"人员 {conflict.resource_id}"
    )
    blamed_op = conflict.op_id
    other_op = conflict.other_op_id
    other_start, other_end = conflict.other_start, conflict.other_end
    if not conflict.other_is_history and conflict.other_op_id in held_by_op and conflict.op_id in cont_by_op:
        blamed_op, other_op = conflict.other_op_id, conflict.op_id
        other_changes = cont_by_op[other_op]
        other_start, other_end = other_changes["continuation_tail_start"], other_changes["continuation_eta"]
    other_span = f"{format_held_time(other_start)} 至 {format_held_time(other_end)}"
    if blamed_op in held_by_op:
        held = HeldSeedLabel(held_by_op[blamed_op], window)
        cause = "实际生产占用" if conflict.other_is_history else "在制续占占用"
        disposition_op_id = None if conflict.other_is_history or other_op not in cont_by_op else other_op
        return blamed_op, disposition_op_id, issue(
            "locked_execution_resource_overlap",
            f"{held.text}，但{resource_label}在 {other_span} 已有{cause}。"
            + KEEP_MESSAGE
            + held.action("核对现场记录"),
        )
    changes = cont_by_op[blamed_op]
    own_span = f"{format_held_time(changes['continuation_tail_start'])} 至 {format_held_time(changes['continuation_eta'])}"
    if conflict.other_is_history:
        message = (
            f"这道工序正在连续占机（{own_span}），但{resource_label}在 {other_span} 已有实际生产占用。"
            "请到现场记录核对报工时间，或调整预计完工时间或登记暂停。"
        )
    else:
        message = (
            f"这道工序正在连续占机（{own_span}），但{resource_label}在 {other_span} 已有另一道在制工序连续占机。"
            "请到现场记录核对预计完工时间或登记暂停。"
        )
    return blamed_op, blamed_op, issue("locked_execution_resource_overlap", message)


def _first_preflight_overlap_conflicts(
    resource_segments: Mapping[Tuple[str, str], Sequence[Tuple[datetime, datetime, int, bool]]],
    *,
    held_op_ids: AbstractSet[int],
) -> List[ResourceOverlapConflict]:
    """按预检归责工序各取首条冲突证据（保留安排优先于续占归责），已取证预约在结束前仍留作后续工序对照。"""
    conflicts: List[ResourceOverlapConflict] = []
    blamed: Set[int] = set()
    for kind, resource_id in sorted(resource_segments):
        history_latest: Optional[Tuple[datetime, datetime, int]] = None
        active_planned: Dict[int, Tuple[datetime, datetime, int]] = {}
        active_cont: Dict[int, Tuple[datetime, datetime, int]] = {}
        unblamed_planned: Dict[int, int] = {}
        unblamed_held: Dict[int, Tuple[datetime, datetime, int]] = {}
        planned_expiry: List[Tuple[datetime, int]] = []
        for idx, (start, end, op_id, is_history) in enumerate(resource_segments[kind, resource_id]):
            while planned_expiry and planned_expiry[0][0] <= start:
                expired = heappop(planned_expiry)[1]
                active_planned.pop(expired, None)
                active_cont.pop(expired, None)
                unblamed_planned.pop(expired, None)
                unblamed_held.pop(expired, None)
            if is_history:
                for p_idx, p_op_id in list(unblamed_planned.items()):
                    conflicts.append(ResourceOverlapConflict(p_op_id, kind, resource_id, start, end, op_id, True))
                    blamed.add(p_op_id)
                    unblamed_planned.pop(p_idx, None)
                    unblamed_held.pop(p_idx, None)
                if history_latest is None or end > history_latest[0]:
                    history_latest = (end, start, op_id)
                continue
            is_held = op_id in held_op_ids
            if not is_held and held_op_ids:
                for p_idx, (p_start, p_end, p_op_id) in list(unblamed_held.items()):
                    conflicts.append(ResourceOverlapConflict(op_id, kind, resource_id, p_start, p_end, p_op_id, False))
                    blamed.add(p_op_id)
                    unblamed_held.pop(p_idx, None)
                    unblamed_planned.pop(p_idx, None)
                if op_id not in blamed and active_cont:
                    p_start, p_end, p_op_id = next(iter(active_cont.values()))
                    conflicts.append(ResourceOverlapConflict(op_id, kind, resource_id, p_start, p_end, p_op_id, False))
                    blamed.add(op_id)
            elif op_id not in blamed and active_planned:
                p_start, p_end, p_op_id = next(iter(active_planned.values()))
                conflicts.append(ResourceOverlapConflict(op_id, kind, resource_id, p_start, p_end, p_op_id, False))
                blamed.add(op_id)
            if op_id not in blamed and history_latest is not None and history_latest[0] > start:
                conflicts.append(
                    ResourceOverlapConflict(op_id, kind, resource_id, history_latest[1], history_latest[0], history_latest[2], True)
                )
                blamed.add(op_id)
            active_planned[idx] = (start, end, op_id)
            if not is_held:
                active_cont[idx] = (start, end, op_id)
            if op_id not in blamed:
                unblamed_planned[idx] = op_id
                if is_held:
                    unblamed_held[idx] = (start, end, op_id)
            heappush(planned_expiry, (end, idx))
    return conflicts


def held_execution_overlap_reasons(
    facts,
    operations,
    active_seeds,
    outside_occupancies,
    *,
    hold_window,
    ledger_changes_by_op: Mapping[int, Mapping[str, Any]],
):
    """统一核对预检侧在制续占尾段停机冲突，以及续占尾段、保留安排与历史实占的资源重叠。"""
    continuations = [
        (op_id, changes)
        for op_id, changes in sorted(ledger_changes_by_op.items())
        if changes["disposition_kind"] == "continuation"
    ]
    if not active_seeds and not continuations:
        return []
    by_id = {op["id"]: op for op in operations}
    blockers = _continuation_downtime_blockers(facts, by_id, continuations)
    timelines = _build_preflight_resource_timelines(
        active_seeds, continuations, ledger_changes_by_op, outside_occupancies
    )
    held_by_op = {seed["op_id"]: seed for seed in active_seeds}
    conflicts = _first_preflight_overlap_conflicts(timelines, held_op_ids=held_by_op.keys())
    if not conflicts:
        return blockers
    cont_by_op = dict(continuations)
    return blockers + [
        facts.public_issue(
            problem,
            by_id[blamed_op],
            disposition_op=None if disposition_op_id is None else by_id[disposition_op_id],
        )
        for conflict in conflicts
        for blamed_op, disposition_op_id, problem in (
            _overlap_blocker(conflict, held_by_op=held_by_op, cont_by_op=cont_by_op, window=hold_window),
        )
    ]
