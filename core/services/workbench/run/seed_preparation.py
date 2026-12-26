"""一次排产的保留种子定型：执行种子（已完工、在制续占）与保留原安排（钉死批次、不重排时段）合成一份种子集合，
推出合并外协组的组实际推导成员，复核保留种子与同批前后道、合并外协组的先后关系，再定出待排工序与每道工序的
保留来源（``SeedPreparation``）。业务准备、受理与采用复核都读这一份。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import AbstractSet, Any, Dict, List, Mapping, Sequence, Set, Tuple

from core.errors import AppError, ErrorCode
from core.models.batch_operation import BatchOperation
from core.models.workbench_run_compute import fail
from core.services.workbench.facts.retention import RetentionSource

from .fixed_topology import (
    RetentionTopology,
    reachable_top_two,
    select_other_group,
    topology_bounds,
    topology_pair_problem,
)
from .input_external import GroupIdentity, with_merged_actual_group_seeds
from .input_runtime import RetainedArrangements


@dataclass(frozen=True)
class SeedPreparation:
    seed_results: List[Dict[str, Any]]
    to_schedule: List[BatchOperation]
    #: 种子准备为每道工序定型的保留来源（供 ``facts/retention.retention_reason`` 与工时账唯一消费）。
    retention_source_by_op_id: Mapping[int, RetentionSource]


def prepare_seed_preparation(
    *,
    operations: List[BatchOperation],
    reschedulable_ops: List[BatchOperation],
    groups: Mapping[int, GroupIdentity],
    completed_ids: Set[int],
    continuation_ids: AbstractSet[int],
    execution_seeds: Sequence[Dict[str, Any]],
    execution_facts,
    actual_group_intervals: Mapping[GroupIdentity, Tuple[datetime, datetime]],
    topology: RetentionTopology,
    retained: RetainedArrangements,
) -> SeedPreparation:
    """``reschedulable_ops`` 是这次参排与执行保护的工序（原始工序模型），``groups`` 是所选工序的合并外协组身份
    （``execution_groups``，稀疏：不在其中即不属于合并外协组），``topology`` 是整份范围（普通链与分件图统一）
    已定型的真实工艺关系。保留原安排只取未报工、未结案的工序（``retained_from_plan_rows``），执行种子只取已报工的，
    两份种子不会落在同一道工序上。"""
    reschedulable_ids = {op.id for op in reschedulable_ops}
    missing_from_scope = retained.retained_op_ids - reschedulable_ids
    if missing_from_scope:
        missing_op_id = min(missing_from_scope)
        if missing_op_id in retained.pinned_op_ids:
            fail(
                "locked_operation_excluded",
                "已钉死批次的保留原安排按当前条件无法进入排产，排产没有开始。请核对该批次齐套、物料和资料，或先解除钉死。",
                op_id=missing_op_id,
            )
        fail(
            "locked_operation_excluded",
            "不重排时段保留的原安排按当前条件无法进入排产，排产没有开始。请核对齐套、物料和资料，或到排产检查把不重排时段改短或不设。",
            op_id=missing_op_id,
        )
    seed_results = with_merged_actual_group_seeds(
        sorted((*execution_seeds, *retained.seed_results), key=lambda seed: seed["op_id"]),
        reschedulable_ops=reschedulable_ops,
        groups=groups,
        actual_group_intervals=actual_group_intervals,
    )
    _validate_seed_topology(
        seed_results=seed_results,
        topology=topology,
        execution_completed_op_ids=completed_ids,
        execution_continuation_op_ids=continuation_ids,
        actual_group_intervals=actual_group_intervals,
        execution_topology_starts={
            op_id: fact.first_actual_start
            for op_id, fact in execution_facts.items()
            if fact.first_actual_start is not None
        },
    )
    fixed_seed_op_ids = {seed["op_id"] for seed in seed_results}
    retention_source_by_op_id = {
        op.id: (
            RetentionSource.WIP_CONTINUATION
            if op.id in continuation_ids
            else RetentionSource.BATCH_PINNED
            if op.id in retained.pinned_op_ids
            else RetentionSource.HOLD_WINDOW
            if op.id in retained.freeze.frozen_op_ids
            else RetentionSource.NONE
        )
        for op in operations
    }
    return SeedPreparation(
        seed_results=seed_results,
        to_schedule=[op for op in reschedulable_ops if op.id not in fixed_seed_op_ids],
        retention_source_by_op_id=retention_source_by_op_id,
    )


def _raise_downstream_seed_conflict(
    *,
    op_id: int,
    completed_op_id: int,
    is_continuation: bool,
    is_execution: bool,
) -> None:
    if is_continuation:
        raise AppError(
            ErrorCode.SCHEDULE_CONFLICT,
            "正在加工工序（继续占机）的前道有预计完工时间，后续工序不能早于预计完工开工。请到现场记录核对前道预计完工时间或报工后重新排产。",
            details={
                "reason": "execution_continuation_downstream_before_eta",
                "op_id": int(op_id),
                "completed_op_id": int(completed_op_id),
            },
        )
    if is_execution:
        raise AppError(
            ErrorCode.SCHEDULE_CONFLICT,
            "已完工的前道工序有真实完工时间，后续工序不能排在它之前。请刷新后重新排产。",
            details={
                "reason": "execution_completed_downstream_before_actual_finish",
                "op_id": int(op_id),
                "completed_op_id": int(completed_op_id),
            },
        )
    raise AppError(
        ErrorCode.SCHEDULE_CONFLICT,
        "要原样保留的前道原安排晚于同批后道的开工时间。请刷新后核对前后道安排与报工。",
        details={
            "reason": "locked_predecessor_finish_conflict",
            "op_id": int(op_id),
            "completed_op_id": int(completed_op_id),
        },
    )


def _raise_merged_seed_conflict(*, op_id: int, completed_op_id: int) -> None:
    raise AppError(
        ErrorCode.SCHEDULE_CONFLICT,
        "同一个合并外协组的原安排起止不一致，请核对现场记录和原安排。",
        details={"reason": "execution_merged_group_split", "op_id": op_id, "completed_op_id": completed_op_id},
    )


def _later_completed_slot(cand, existing) -> bool:
    return (cand[0], -cand[1]) > (existing[0], -existing[1])


def _completed_slot_group(entry):
    return entry[3]


def _validate_seed_topology(
    *,
    seed_results: List[Dict[str, Any]],
    topology: RetentionTopology,
    execution_completed_op_ids: Set[int],
    execution_continuation_op_ids: AbstractSet[int],
    actual_group_intervals: Mapping[GroupIdentity, Tuple[datetime, datetime]],
    execution_topology_starts: Mapping[int, datetime],
) -> None:
    """在完整工艺关系 ``topology``（普通链与分件图单轨）上核验合并外协组周期一致与前道完工不晚于后道开工。"""
    if not seed_results:
        return
    seed_by_op_id = {seed["op_id"]: seed for seed in seed_results}
    for group_op_ids in sorted(topology.ops_by_group.values(), key=min):
        seeded_in_group = sorted(op_id for op_id in group_op_ids if op_id in seed_by_op_id)
        if len(seeded_in_group) < 2:
            continue
        anchor_op_id = seeded_in_group[0]
        anchor_seed = seed_by_op_id[anchor_op_id]
        anchor_span = (anchor_seed["start_time"], anchor_seed["end_time"])
        for op_id in seeded_in_group[1:]:
            member_seed = seed_by_op_id[op_id]
            if (member_seed["start_time"], member_seed["end_time"]) != anchor_span:
                _raise_merged_seed_conflict(op_id=op_id, completed_op_id=anchor_op_id)

    own_finishes = {
        op_id: (seed["end_time"], op_id, seed, topology.group_by_op_id.get(op_id))
        for op_id, seed in seed_by_op_id.items()
    }
    reachable = reachable_top_two(
        topology.order,
        topology.predecessor_ids_by_op_id,
        own_finishes,
        is_better=_later_completed_slot,
        group_fn=_completed_slot_group,
    )
    for op_id in topology.order:
        seed = seed_by_op_id.get(op_id)
        first_start = execution_topology_starts.get(op_id)
        if seed is None and first_start is None:
            continue
        current_group = topology.group_by_op_id.get(op_id)
        chosen = select_other_group(reachable[op_id], current_group, group_fn=_completed_slot_group)
        if chosen is None:
            continue
        _end_time, completed_op_id, completed_seed, completed_group = chosen
        pred_bounds = topology_bounds(
            first_actual_start=None,
            interval=(completed_seed["start_time"], completed_seed["end_time"]),
        )
        curr_bounds = topology_bounds(
            first_actual_start=first_start,
            interval=None if seed is None else (seed["start_time"], seed["end_time"]),
        )
        if (
            topology_pair_problem(
                pred_bounds,
                curr_bounds,
                previous_group=completed_group,
                current_group=current_group,
            )
            == "precedence_violation"
        ):
            _raise_downstream_seed_conflict(
                op_id=op_id,
                completed_op_id=completed_op_id,
                is_continuation=completed_op_id in execution_continuation_op_ids,
                is_execution=(
                    completed_op_id in execution_completed_op_ids
                    or (completed_group is not None and completed_group in actual_group_intervals)
                ),
            )
