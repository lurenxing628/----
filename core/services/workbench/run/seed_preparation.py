"""一次排产的保留种子定型：执行种子（已完工、在制续占）与保留原安排（钉死批次、不重排时段）合成一份种子集合，
推出合并外协组的组实际推导成员，复核保留种子与同批前后道、合并外协组的先后关系，再定出待排工序与每道工序的
保留来源（``SeedPreparation``）。业务准备、受理与采用复核都读这一份。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from itertools import groupby
from typing import AbstractSet, Any, Dict, List, Mapping, Sequence, Set, Tuple

from core.errors import AppError, ErrorCode
from core.models.batch_operation import BatchOperation
from core.models.workbench_run_compute import fail
from core.services.workbench.facts.retention import RetentionSource

from .fixed_topology import select_other_group, topology_bounds, topology_pair_problem, update_top_two_by_group
from .input_external import GroupIdentity, with_merged_actual_group_seeds
from .input_piece import validate_piece_seed_precedence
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
    piece_scope,
    retained: RetainedArrangements,
) -> SeedPreparation:
    """``reschedulable_ops`` 是这次参排与执行保护的工序（原始工序模型），``groups`` 是所选工序的合并外协组身份
    （``execution_groups``，稀疏：不在其中即不属于合并外协组）。保留原安排只取未报工、未结案的工序
    （``retained_from_plan_rows``），执行种子只取已报工的，两份种子不会落在同一道工序上。"""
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
        actual_op_ids=completed_ids,
        actual_group_intervals=actual_group_intervals,
    )
    if piece_scope is not None:
        validate_piece_seed_precedence(scope=piece_scope, groups=groups, seed_results=seed_results)
    else:
        _validate_completed_downstream_seed_constraints(
            seed_results=seed_results,
            operations=operations,
            groups=groups,
            execution_completed_op_ids=completed_ids,
            execution_continuation_op_ids=continuation_ids,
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
            "在制续占的前道工序有预计完工时间，后续工序不能早于预计完工开工。本次没有写入新排程。请到现场记录核对前道预计完工时间或报工后重新排。",
            details={
                "reason": "execution_continuation_downstream_before_eta",
                "op_id": int(op_id),
                "completed_op_id": int(completed_op_id),
            },
        )
    if is_execution:
        raise AppError(
            ErrorCode.SCHEDULE_CONFLICT,
            "已完工的前道工序有真实完工时间，后续工序不能排在它之前。本次没有写入新排程。请刷新后重新排。",
            details={
                "reason": "execution_completed_downstream_before_actual_finish",
                "op_id": int(op_id),
                "completed_op_id": int(completed_op_id),
            },
        )
    raise AppError(
        ErrorCode.SCHEDULE_CONFLICT,
        "要原样保留的前道原安排晚于同批后道的开工时间，本次没有写入新排程。请刷新后核对前后道安排与报工。",
        details={
            "reason": "locked_predecessor_finish_conflict",
            "op_id": int(op_id),
            "completed_op_id": int(completed_op_id),
        },
    )


def _raise_merged_seed_conflict(*, op_id: int, completed_op_id: int) -> None:
    raise AppError(
        ErrorCode.SCHEDULE_CONFLICT,
        "同一个合并外协组的原安排起止不一致，本次没有写入新排程。请核对现场记录和原安排。",
        details={"reason": "execution_merged_group_split", "op_id": op_id, "completed_op_id": completed_op_id},
    )


def _later_completed_slot(cand, existing) -> bool:
    return (cand[0], -cand[1]) > (existing[0], -existing[1])


def _completed_slot_group(entry):
    return entry[3]


def _validate_completed_downstream_intervals(
    *,
    operations_in_scope: Any,
    groups: Mapping[int, GroupIdentity],
    completed_intervals: Dict[int, Dict[str, Any]],
    validate_pair_fn: Any,
) -> None:
    by_batch, by_group = {}, {}
    for batch_id, seq, op_id in operations_in_scope:
        by_batch.setdefault(batch_id, []).append((seq, op_id))
        group = groups.get(op_id)
        if group is not None:
            by_group.setdefault(group, []).append(op_id)
    for group_op_ids in by_group.values():
        completed_in_group = [oid for oid in group_op_ids if oid in completed_intervals]
        if not completed_in_group:
            continue
        anchor_op_id = min(completed_in_group)
        anchor_interval = completed_intervals[anchor_op_id]
        for op_id in group_op_ids:
            if op_id != anchor_op_id:
                validate_pair_fn(anchor_interval, op_id, completed_op_id=anchor_op_id)
    for pairs in by_batch.values():
        pairs.sort()
        best, second = None, None
        for _, same_seq_pairs in groupby(pairs, key=lambda item: item[0]):
            seq_op_ids = [op_id for _, op_id in same_seq_pairs]
            if best is not None:
                for op_id in seq_op_ids:
                    chosen = select_other_group((best, second), groups.get(op_id), group_fn=_completed_slot_group)
                    if chosen is not None:
                        validate_pair_fn(chosen[2], op_id, completed_op_id=chosen[1])
            for op_id in seq_op_ids:
                interval = completed_intervals.get(op_id)
                if interval is not None:
                    best, second = update_top_two_by_group(
                        best,
                        second,
                        (interval["end_time"], op_id, interval, groups.get(op_id)),
                        is_better=_later_completed_slot,
                        group_fn=_completed_slot_group,
                    )


def _validate_completed_downstream_seed_constraints(
    *,
    seed_results: List[Dict[str, Any]],
    operations: List[BatchOperation],
    groups: Mapping[int, GroupIdentity],
    execution_completed_op_ids: Set[int],
    execution_continuation_op_ids: AbstractSet[int],
    execution_topology_starts: Mapping[int, datetime],
) -> None:
    if not seed_results:
        return
    seed_by_op_id = {seed["op_id"]: seed for seed in seed_results}

    def _check_pair(completed_seed, op_id, *, completed_op_id):
        seed = seed_by_op_id.get(op_id)
        pred_bounds = topology_bounds(
            first_actual_start=None,
            interval=(completed_seed["start_time"], completed_seed["end_time"]),
        )
        curr_bounds = topology_bounds(
            first_actual_start=execution_topology_starts.get(op_id),
            interval=None if seed is None else (seed["start_time"], seed["end_time"]),
        )
        problem = topology_pair_problem(
            pred_bounds,
            curr_bounds,
            previous_group=groups.get(completed_op_id),
            current_group=groups.get(op_id),
        )
        if problem == "merged_group_split":
            _raise_merged_seed_conflict(op_id=op_id, completed_op_id=completed_op_id)
        if problem == "precedence_violation":
            _raise_downstream_seed_conflict(
                op_id=op_id,
                completed_op_id=completed_op_id,
                is_continuation=completed_op_id in execution_continuation_op_ids,
                is_execution=completed_op_id in execution_completed_op_ids,
            )

    _validate_completed_downstream_intervals(
        operations_in_scope=(
            (op.batch_id, op.seq, op.id)
            for op in operations
            if op.id in seed_by_op_id or op.id in execution_topology_starts
        ),
        groups=groups,
        completed_intervals=seed_by_op_id,
        validate_pair_fn=_check_pair,
    )
