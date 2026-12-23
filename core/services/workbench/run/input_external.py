"""Bind scheduling to the batch contexts used by preflight and batch detail, and to the merged external groups' cycle
identities and actual periods."""

from datetime import datetime
from typing import AbstractSet, Any, Dict, List, Mapping, Optional, Sequence, Tuple, cast

from core.errors import ValidationError
from core.models.batch_operation import BatchOperation
from core.models.enums import MergeMode
from core.models.workbench_run_compute import fail

#: 合并外协组按已报实绩周期派生的未报工成员种子来源（``with_merged_actual_group_seeds``）。
MERGED_EXECUTION_GROUP_SOURCE = "merged_execution_group"
#: 一个合并外协周期的身份：(批次, 外协组, 分件)。
GroupIdentity = Tuple[str, str, Optional[str]]


def merged_group_identity(
    batch_id: str,
    piece_id: Optional[str],
    *,
    merge_mode: Optional[str],
    group_id: Optional[str],
) -> Optional[GroupIdentity]:
    """One cycle identity for enriched inputs and verified frozen-group projections.

    合并方式只在已核对的外协冻结周期记录上出现，且合并时组身份必有；调用方传入的就是这份记录。
    """
    if merge_mode != MergeMode.MERGED.value:
        return None
    return batch_id, cast(str, group_id), piece_id


def _actual_group_conflict(op_id):
    return ValidationError(
        "同一个合并外协组的实际记录和保持安排起止不一致，系统已停止排产，没有写入新结果。",
        field="seed_results",
        details={"reason": "execution_merged_group_split", "op_id": op_id},
    )


def merged_actual_group_intervals(group_identities, execution_seed_results):
    """Index exact cycles only from seeds proven by the execution guard."""
    intervals = {}
    for seed in execution_seed_results:
        op_id = seed["op_id"]
        identity = group_identities.get(op_id)
        if identity is None:
            continue
        intervals[identity] = seed["start_time"], seed["end_time"]
    return intervals


def with_merged_actual_group_seeds(
    seed_results: List[Dict[str, Any]],
    *,
    reschedulable_ops: Sequence[BatchOperation],
    groups: Mapping[int, GroupIdentity],
    actual_op_ids,
    actual_group_intervals,
) -> List[Dict[str, Any]]:
    """Fix unreported cycle members without inventing reports for those operations.

    ``seed_results`` is the seed list ``prepare_seed_preparation`` built for this run; the derived members are appended
    to it and the same list is returned. Existing locked/frozen members must already agree, in either sequence order.
    ``groups`` is the selected operations' merged external group identities (``execution_groups``); an operation
    without one is not in a merged group.
    """
    intervals = actual_group_intervals
    if not intervals:
        return seed_results
    by_id = {seed["op_id"]: seed for seed in seed_results}
    for op_id, seed in by_id.items():
        identity = groups.get(op_id)
        if (
            op_id not in actual_op_ids
            and identity in intervals
            and (seed["start_time"], seed["end_time"]) != intervals[identity]
        ):
            raise _actual_group_conflict(op_id)
    for op in reschedulable_ops:
        identity = groups.get(op.id)
        if identity not in intervals or op.id in by_id:
            continue
        start, end = intervals[identity]
        seed_results.append(
            {
                "op_id": op.id,
                "source": op.source,
                "machine_id": None,
                "operator_id": None,
                "start_time": start,
                "end_time": end,
                "seed_source": MERGED_EXECUTION_GROUP_SOURCE,
            }
        )
    return seed_results


def verified_external_contexts(checks, batches, operations) -> Dict[int, Mapping[str, Any]]:
    """本次排产外协工序的冻结周期记录，按工序编号交给排产输入构建；核对不过即拒绝这次排产。

    ``checks`` 是这份快照的 ``PreflightChecks``：每道工序的核对结论在那里只算一次（``PreflightChecks.external_context``），
    同一快照的排产检查已核对过的工序直接拿它交出的冻结记录。"""
    verified = {}
    for op in operations:
        if op.source != "external":
            continue
        context, problem = checks.external_context(
            op.id,
            part_no=batches[op.batch_id].part_no,
            sequence=op.seq,
            supplier_id=op.supplier_id,
            batch_id=op.batch_id,
            piece_id=op.piece_id,
        )
        if context is None:
            fail("external_context_invalid", problem, op_id=op.id)
        verified[op.id] = context
    return verified


def _merged_groups(facts, op_ids, members):
    """工序编号为 ``op_ids`` 的这组工序里外协工序的外协组身份（按工序编号）。同一组工序在这份快照里只分组一次
    （``PreflightFactsView.external_groups``，按排好的工序编号查），未分组时才展开 ``members``：这组工序各自的
    ``(工序编号, 来源, 批次号, 分件, 工序号)``。分组取这份快照里每道工序只核对一次的周期记录结论
    （``PreflightFactsView.context_verdicts``），零件号只给外协工序从捕获的批次索引取；记录不成立的工序不进组。"""
    key = tuple(sorted(op_ids))
    groups = facts.external_groups.get(key)
    if groups is None:
        batches = facts.capture.index("Batches", "batch_id")
        groups = {}
        for op_id, source, batch_id, piece_id, seq in members:
            if source != "external":
                continue
            context, _problem = facts.context_verdicts.verdict(
                op_id, part_no=batches[batch_id]["part_no"], sequence=seq
            )
            if context is None:
                continue
            identity = merged_group_identity(
                batch_id, piece_id, merge_mode=context["merge_mode"], group_id=context["group_ref"]
            )
            if identity is not None:
                groups[op_id] = identity
        facts.external_groups[key] = groups
    return groups


def execution_groups(facts, operations):
    """工序模型 ``operations`` 的外协组身份（``_merged_groups``）。"""
    return _merged_groups(
        facts, (op.id for op in operations), ((op.id, op.source, op.batch_id, op.piece_id, op.seq) for op in operations)
    )


def execution_row_groups(facts, operations):
    """BatchOperations 行 ``operations`` 的外协组身份（``_merged_groups``）：预检推导合并外协周期与试调结案锚取组周期
    共用。"""
    return _merged_groups(
        facts,
        (op["id"] for op in operations),
        ((op["id"], op["source"], op["batch_id"], op["piece_id"], op["seq"]) for op in operations),
    )


def cycle_wire(span):
    """一个固定外协周期 ``(开始, 结束)`` 在工序处置里的存储形状。"""
    return {"start": span[0].isoformat(), "end": span[1].isoformat()}


def _cycle_spans(groups, periods, actual_ids):
    return {op_id: periods[group] for op_id, group in groups.items() if op_id not in actual_ids and group in periods}


def external_execution_cycles(groups, actual_group_intervals, actual_ids):
    """Use proven actual periods with valid immutable batch/group/piece bindings."""
    spans = _cycle_spans(groups, actual_group_intervals, actual_ids)
    return {op_id: cycle_wire(span) for op_id, span in spans.items()}


def preflight_external_cycles(
    groups: Mapping[int, GroupIdentity],
    ledger_changes_by_op: Mapping[int, Mapping[str, Any]],
    *,
    active_official_op_ids: AbstractSet[int],
    split_groups: AbstractSet[GroupIdentity],
) -> Dict[int, Tuple[datetime, datetime]]:
    """排产检查给合并外协组未报工成员推导的固定周期 ``(开始, 结束)``，按工序编号。

    ``groups`` 是所选工序的合并外协组身份（``execution_row_groups``），``ledger_changes_by_op`` 是所选未结案已报工工序逐道
    归约好的执行处置（``preflight_reasons.reported_dispositions``，已结案批次的工序不在其中，所以结案批次的组没有周期）。
    一个组的实际周期只取上一版正式计划仍活跃、组未分裂（``split_groups``，``plan_closeout.official_scope`` 已统一检出并
    阻断）的已证完工成员；同组已报工但还没证成完工的成员不进周期、按自己的处置受阻，不连坐同组其他成员，也不连坐同批
    其他组或其他批次。同组未报工成员按不重排时段保留的安排是否与实际周期一致，由 retained_seed_validation 按排产同一保留
    范围编帧、内核 ``CMD_PREFLIGHT`` 核对。
    """
    periods: Dict[GroupIdentity, Tuple[datetime, datetime]] = {}
    for op_id, group in groups.items():
        if op_id not in active_official_op_ids or group in split_groups:
            continue
        changes = ledger_changes_by_op.get(op_id)
        if changes is not None and changes["disposition_kind"] == "completed":
            periods[group] = changes["actual_start_time"], changes["actual_end_time"]
    return _cycle_spans(groups, periods, ledger_changes_by_op)
