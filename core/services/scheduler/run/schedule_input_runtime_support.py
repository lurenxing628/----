from __future__ import annotations

from datetime import datetime
from itertools import groupby
from typing import AbstractSet, Any, Callable, Dict, List, Mapping, NoReturn, Sequence, Set, Tuple

from core.algorithm_contracts.fixed_topology import (
    select_other_group,
    topology_bounds,
    topology_pair_problem,
    update_top_two_by_group,
)
from core.algorithm_contracts.ordering import clean_resource_id
from core.errors import AppError, ErrorCode
from core.models.batch_operation import BatchOperation

from .schedule_input_seed_metadata import (
    merged_external_group_identity,
    with_external_seed_metadata,
    with_merged_actual_group_seeds,
)


def _resolve_algo_ops_to_schedule(
    *,
    algo_ops: List[Any],
    frozen_op_ids: Set[int],
    execution_completed_op_ids: Set[int],
    execution_continuation_op_ids: AbstractSet[int],
    raise_schedule_empty_result_fn: Callable[..., NoReturn],
    derived_group_op_ids: Set[int],
    allow_all_seeded: bool,
) -> List[Any]:
    fixed_seed_op_ids = frozen_op_ids | execution_completed_op_ids
    algo_ops_to_schedule = [op for op in algo_ops if op.id not in fixed_seed_op_ids]
    if algo_ops_to_schedule:
        return algo_ops_to_schedule
    if derived_group_op_ids or execution_continuation_op_ids or (allow_all_seeded and algo_ops):
        # Unreported derived members, WIP continuation tails, or active-chassis all-seeded plans
        # (e.g. pinned / A-card baseline_fill) still produce a valid schedule without remaining free operations.
        return []
    algo_op_ids = {op.id for op in algo_ops}
    if algo_op_ids and algo_op_ids <= execution_completed_op_ids:
        raise_schedule_empty_result_fn(
            "所选工序都已经完工，不能自动移动，本次未执行排产计算。请先按现场情况处理。",
            reason="all_operations_fixed_by_execution_facts",
        )
    raise_schedule_empty_result_fn(
        "冻结窗口内无可调整工序，本次未执行排产计算。",
        reason="all_operations_frozen",
    )


def prepare_runtime_seeds(
    *,
    operations: List[BatchOperation],
    algo_ops: List[Any],
    frozen_op_ids: AbstractSet[int],
    freeze_seed_results: Sequence[Dict[str, Any]],
    execution_completed_op_ids: Set[int],
    execution_continuation_op_ids: AbstractSet[int],
    execution_seed_results: Sequence[Dict[str, Any]],
    actual_group_intervals: Mapping[Any, Tuple[datetime, datetime]],
    raise_schedule_empty_result_fn: Callable[..., NoReturn],
    validate_fixed_operator_qualifications_fn: Any,
    allow_all_seeded: bool,
    execution_topology_starts: Mapping[int, datetime],
    validate_completed_seed_constraints_fn: Any = None,
) -> Tuple[Set[int], List[Dict[str, Any]], List[Any], Dict[int, Tuple[datetime, datetime]]]:
    seed_results = _merge_execution_and_freeze_seed_results(
        execution_seed_results=execution_seed_results,
        freeze_seed_results=freeze_seed_results,
    )
    # 合并外协组身份按本次 algo_ops 算一次，组内派生原安排和完工下游校验（含分件校验）共用。
    groups = {op.id: merged_external_group_identity(op) for op in algo_ops}
    seed_results, derived_group_ids, external_intervals = with_merged_actual_group_seeds(
        seed_results,
        algo_ops=algo_ops,
        groups=groups,
        actual_op_ids=execution_completed_op_ids,
        actual_group_intervals=actual_group_intervals,
    )
    fixed_frozen_op_ids = derived_group_ids | frozen_op_ids | set(execution_continuation_op_ids)
    fixed_execution_op_ids = execution_completed_op_ids | set(execution_continuation_op_ids)
    seed_results = with_external_seed_metadata(seed_results, groups=groups)
    if validate_completed_seed_constraints_fn is not None:
        validate_completed_seed_constraints_fn(
            seed_results=seed_results,
            groups=groups,
        )
    else:
        _validate_completed_downstream_seed_constraints(
            seed_results=seed_results,
            operations=operations,
            groups=groups,
            execution_completed_op_ids=fixed_execution_op_ids,
            execution_continuation_op_ids=execution_continuation_op_ids,
            execution_topology_starts=execution_topology_starts,
        )
    algo_ops_to_schedule = _resolve_algo_ops_to_schedule(
        algo_ops=algo_ops,
        frozen_op_ids=fixed_frozen_op_ids,
        execution_completed_op_ids=execution_completed_op_ids,
        execution_continuation_op_ids=execution_continuation_op_ids,
        raise_schedule_empty_result_fn=raise_schedule_empty_result_fn,
        derived_group_op_ids=derived_group_ids,
        allow_all_seeded=allow_all_seeded,
    )
    validate_fixed_operator_qualifications_fn(algo_ops_to_schedule)
    return fixed_frozen_op_ids, seed_results, algo_ops_to_schedule, external_intervals


def _raise_downstream_seed_conflict(
    *, op_id: int, completed_op_id: int, is_continuation: bool, is_execution: bool,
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
    raise AppError(ErrorCode.SCHEDULE_CONFLICT,
        "同一个合并外协组的原安排起止不一致，本次没有写入新排程。请核对现场记录和原安排。",
        details={"reason": "execution_merged_group_split", "op_id": op_id, "completed_op_id": completed_op_id})


def _later_completed_slot(cand, existing) -> bool:
    return (cand[0], -cand[1]) > (existing[0], -existing[1])


def _completed_slot_group(entry):
    return entry[3]


def validate_completed_downstream_intervals(
    *,
    operations_in_scope: Any,
    groups: Dict[int, Any],
    completed_intervals: Dict[int, Dict[str, Any]],
    validate_pair_fn: Any,
) -> None:
    if not completed_intervals:
        return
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
    groups: Dict[int, Any],
    execution_completed_op_ids: Set[int],
    execution_continuation_op_ids: AbstractSet[int],
    execution_topology_starts: Mapping[int, datetime],
) -> None:
    if not seed_results:
        return
    seed_by_op_id = {int(seed["op_id"]): seed for seed in seed_results}

    def _check_pair(completed_seed, op_id, *, completed_op_id):
        seed = seed_by_op_id.get(op_id)
        pred_bounds = topology_bounds(
            first_actual_start=None,
            interval=(completed_seed["start_time"], completed_seed["end_time"]),
            finish_basis="continuation" if completed_op_id in execution_continuation_op_ids else "completed",
        )
        curr_bounds = topology_bounds(
            first_actual_start=execution_topology_starts.get(op_id),
            interval=None if seed is None else (seed["start_time"], seed["end_time"]),
            finish_basis="paused" if seed is None else seed.get("seed_source", "retained"),
        )
        problem = topology_pair_problem(
            pred_bounds,
            curr_bounds,
            previous_group=groups.get(completed_op_id),
            current_group=groups.get(op_id),
        )
        if problem == "merged_group_split":
            _raise_merged_seed_conflict(op_id=int(op_id), completed_op_id=int(completed_op_id))
        if problem == "precedence_violation":
            _raise_downstream_seed_conflict(
                op_id=int(op_id),
                completed_op_id=int(completed_op_id),
                is_continuation=completed_op_id in execution_continuation_op_ids,
                is_execution=completed_op_id in execution_completed_op_ids,
            )

    validate_completed_downstream_intervals(
        operations_in_scope=(
            (op.batch_id, op.seq, op.id)
            for op in operations
            if op.id in seed_by_op_id or op.id in execution_topology_starts
        ),
        groups=groups,
        completed_intervals=seed_by_op_id,
        validate_pair_fn=_check_pair,
    )


def _seed_conflicts(execution_seed: Dict[str, Any], freeze_seed: Dict[str, Any]) -> bool:
    return (
        execution_seed["start_time"] != freeze_seed["start_time"]
        or execution_seed["end_time"] != freeze_seed["end_time"]
        or clean_resource_id(execution_seed["machine_id"]) != clean_resource_id(freeze_seed["machine_id"])
        or clean_resource_id(execution_seed["operator_id"]) != clean_resource_id(freeze_seed["operator_id"])
    )


def _raise_seed_conflict(op_id: int) -> None:
    raise AppError(
        ErrorCode.SCHEDULE_CONFLICT,
        "现场反馈和冻结窗口里的排程记录对不上，本次没有写入新排程。请刷新后重新排。",
        details={"reason": "execution_seed_conflict", "op_id": int(op_id)},
    )


def _merge_execution_and_freeze_seed_results(
    *,
    execution_seed_results: Sequence[Dict[str, Any]],
    freeze_seed_results: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    execution_by_op_id = {
        int(seed["op_id"]): seed
        for seed in execution_seed_results
    }
    merged: Dict[int, Dict[str, Any]] = {}
    for freeze_seed in freeze_seed_results:
        op_id = int(freeze_seed["op_id"])
        execution_seed = execution_by_op_id.get(op_id)
        if execution_seed is not None:
            if _seed_conflicts(execution_seed, freeze_seed):
                _raise_seed_conflict(op_id)
            merged[op_id] = execution_seed
            continue
        merged[op_id] = freeze_seed
    for op_id, seed in execution_by_op_id.items():
        merged[op_id] = seed
    return [merged[op_id] for op_id in sorted(merged)]
