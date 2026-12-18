"""整批结案：批次的全部有效工序都按台账完工，且最晚确认完工不晚于排产窗口起点，就退出后续正式计划。

这是结案的唯一规则：排产准备、预检、候选与试调采用、正式落库、候选对比读模型都从这里判定。正式范围只认
最新正式版本的在用底盘（``ProductionFactsCapture.active_chassis_scope``），退出过的批次不再回到后续范围。
"""

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import (
    AbstractSet,
    Any,
    Dict,
    FrozenSet,
    Iterable,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
    cast,
)

from core.models.workbench_execution import ExecutionProjection
from core.models.workbench_run_compute import fail
from core.services.workbench.facts.version_archive import ActiveChassis

from .export_cells import local_time_text
from .preflight_checks import ExternalContextVerdicts

#: 已整批结案、退出当前正式计划的批次又被勾进排产时的阻断。
EXITED_BATCH_CODE = "batch_already_closed_out"
EXITED_BATCH_MESSAGE = "这批已完工结案并退出当前正式计划，无需再排入新计划。请取消勾选这批后重试。"
#: 合并外协组内成员实际周期不一致时的统一阻断码。
MERGED_CYCLE_SPLIT_CODE = "external_cycle_actuals_differ"


@dataclass(frozen=True)
class MergedExternalCycleSplit:
    """一个已报成员起止不一致的合并外协组：``(batch_id, group_ref, piece_id)`` 是它的周期身份。"""

    batch_id: str
    group_ref: str
    piece_id: Optional[str]
    # (op_id, seq, first_actual_start, confirmed_finish_if_complete_else_None), sorted by seq
    members: Tuple[Tuple[int, int, Optional[str], Optional[str]], ...]

    @property
    def group_identity(self) -> Tuple[str, str, Optional[str]]:
        return self.batch_id, self.group_ref, self.piece_id


@dataclass(frozen=True)
class OfficialScopeResult:
    closed_out_batch_ids: FrozenSet[str]
    active_official_op_ids: FrozenSet[int]
    split_merged_cycles: Tuple[MergedExternalCycleSplit, ...]
    already_exited_batch_ids: FrozenSet[str]


def format_split_merged_cycle_message(split: MergedExternalCycleSplit) -> str:
    parts = []
    for _op_id, seq, start, finish in split.members:
        if start is not None and finish is not None:
            parts.append(f"第 {seq} 道 {local_time_text(start)} 至 {local_time_text(finish)}")
        elif start is not None:
            parts.append(f"第 {seq} 道 实际开工 {local_time_text(start)}（未完工）")
        elif finish is not None:
            parts.append(f"第 {seq} 道 实际完工 {local_time_text(finish)}")
    detail = "；".join(parts)
    return (
        "合并外协组各道工序已登记的实际时间不一致（"
        + detail
        + "），排产会被拦下。同组工序是一起送出、一起回厂的，请到现场记录把同组报工更正成同一实际开工、完工时间。"
    )


def _projection_endpoints(projection: Any) -> Optional[Tuple[Optional[str], Optional[str]]]:
    if isinstance(projection, Mapping):
        state = projection["execution_state"]
        quality = projection["data_quality"]
        start = projection["first_actual_start"]
        finish = projection["confirmed_finish"]
    else:
        state = projection.execution_state
        quality = projection.data_quality
        start = projection.first_actual_start
        finish = projection.confirmed_finish
    if state == "unreported" or quality == "invalid":
        return None
    confirmed = finish if state == "complete" else None
    if start is None and confirmed is None:
        return None
    return start, confirmed


def multi_external_batch_ids(operations: Iterable[Mapping[str, Any]], *, batch_ids: AbstractSet[str]) -> FrozenSet[str]:
    """``batch_ids`` 里有至少两道外协工序的批次：只有它们可能有至少两名成员的合并外协组（``merged_group_batch_ids``），
    只读工序行。"""
    counts = Counter(op["batch_id"] for op in operations if op["source"] == "external" and op["batch_id"] in batch_ids)
    return frozenset(batch_id for batch_id, count in counts.items() if count >= 2)


def _merged_external_members(
    operations: Iterable[Mapping[str, Any]],
    context_verdicts: ExternalContextVerdicts,
    batches_by_id: Mapping[str, Mapping[str, Any]],
    *,
    batch_ids: AbstractSet[str],
) -> Iterator[Tuple[Tuple[str, str, Optional[str]], Mapping[str, Any]]]:
    """``batch_ids`` 里合并外协组的成员与它的周期身份 ``(batch_id, group_ref, piece_id)``：外协工序的冻结周期记录成立
    （``context_verdicts``）且是合并组的才算成员。合并外协周期分裂（``split_merged_external_cycles``）与可能分裂的批次
    （``merged_group_batch_ids``）按这一份成员口径分组。"""
    for op in operations:
        if op["source"] != "external":
            continue
        batch_id = op["batch_id"]
        if batch_id not in batch_ids:
            continue
        context, _problem = context_verdicts.verdict(
            op["id"], part_no=batches_by_id[batch_id]["part_no"], sequence=op["seq"]
        )
        if context is None or context["merge_mode"] != "merged":
            continue
        yield (batch_id, context["group_ref"], op["piece_id"]), op


def merged_group_batch_ids(
    operations: Iterable[Mapping[str, Any]],
    context_verdicts: ExternalContextVerdicts,
    batches_by_id: Mapping[str, Mapping[str, Any]],
    *,
    batch_ids: AbstractSet[str],
) -> FrozenSet[str]:
    """``batch_ids`` 里有至少两名成员的合并外协组的批次：合并外协周期分裂（``split_merged_external_cycles``）只可能
    落在它们上面，它比较的成员是这里成员中有报工端点的那些。"""
    sizes = Counter(identity for identity, _op in _merged_external_members(
        operations, context_verdicts, batches_by_id, batch_ids=batch_ids
    ))
    return frozenset(batch_id for (batch_id, _group_ref, _piece_id), size in sizes.items() if size >= 2)


def split_merged_external_cycles(
    operations: Iterable[Mapping[str, Any]],
    context_verdicts: ExternalContextVerdicts,
    batches_by_id: Mapping[str, Mapping[str, Any]],
    operation_refs: Mapping[int, str],
    projections: Mapping[str, Any],
    *,
    batch_ids: AbstractSet[str],
) -> Tuple[MergedExternalCycleSplit, ...]:
    """按完整工序闭包检出合并外协组内已报成员起止端点不一致的冲突组：``batches_by_id`` 含 ``batch_ids`` 的批次行，
    ``projections`` 覆盖它们的全部工序（``closeout_exited_and_splits`` 已按结案闭包核过）。

    ``context_verdicts`` 是调用方事实快照的外协记录结论（``PreflightFactsView`` / ``GenerationFacts`` 的
    ``context_verdicts``），记录不成立的工序不进组（``_merged_external_members``）。同组仅一道完工而其余未报工时不判
    冲突；部分报工（started/partial）的已知 ``first_actual_start`` 参与比较，但单笔结束时间不视为整道工序
    ``confirmed_finish``。
    """
    grouped: Dict[Tuple[str, str, Optional[str]], List[Tuple[int, int, Optional[str], Optional[str]]]] = defaultdict(list)
    for identity, op in _merged_external_members(operations, context_verdicts, batches_by_id, batch_ids=batch_ids):
        endpoints = _projection_endpoints(projections[operation_refs[op["id"]]])
        if endpoints is None:
            continue
        grouped[identity].append((op["id"], op["seq"], endpoints[0], endpoints[1]))
    splits: List[MergedExternalCycleSplit] = []
    for (batch_id, group_ref, piece_id), members in grouped.items():
        if len(members) < 2:
            continue
        starts = {start for _, _, start, _ in members if start is not None}
        finishes = {finish for _, _, _, finish in members if finish is not None}
        if len(starts) > 1 or len(finishes) > 1:
            ordered = tuple(sorted(members, key=lambda item: (item[1], item[0])))
            splits.append(
                MergedExternalCycleSplit(batch_id=batch_id, group_ref=group_ref, piece_id=piece_id, members=ordered)
            )
    splits.sort(key=lambda item: (item.batch_id, item.members[0][1], item.members[0][0]))
    return tuple(splits)


def _record_complete(state: str, data_quality: str) -> bool:
    return state == "complete" and data_quality != "invalid"


def is_valid_completed_execution(record: Mapping[str, Any]) -> bool:
    """工序台账记录是否构成有效完工：状态 complete、有确认完工时刻且数据质量非无效。"""
    return (
        record["execution_state"] == "complete"
        and record["confirmed_finish"] is not None
        and record["data_quality"] != "invalid"
    )


def _execution_records_complete(records: Sequence[Tuple[str, str, Optional[str]]]) -> bool:
    """批次至少有一道工序，且每道工序的记录均为台账完工、数据质量不是无效。"""
    return bool(records) and all(_record_complete(state, quality) for state, quality, _ in records)


def execution_records_closed_out(
    records: Sequence[Tuple[str, str, Optional[str]]],
    window_start: datetime,
) -> bool:
    """台账完工且质量有效的一批工序，最晚确认完工时刻不晚于 ``window_start``。"""
    if not _execution_records_complete(records):
        return False
    latest_finish = max(cast(str, finish) for _, _, finish in records)
    return datetime.fromisoformat(latest_finish) <= window_start


def batch_execution_complete(batch_projections: Sequence[ExecutionProjection]) -> bool:
    """批次至少有一道工序，且每道工序台账完工、数据质量不是无效。"""
    return bool(batch_projections) and all(
        _record_complete(projection.execution_state, projection.data_quality)
        for projection in batch_projections
    )


def is_batch_closed_out_at(batch_projections: Sequence[ExecutionProjection], window_start: datetime) -> bool:
    """``batch_projections`` 是批次全部有效工序的台账投影；台账完工的工序必有确认完工时刻。"""
    return execution_records_closed_out(
        [(p.execution_state, p.data_quality, p.confirmed_finish) for p in batch_projections],
        window_start,
    )


def closeout_scope(
    operations: Iterable[Mapping], selected_batch_ids: Iterable[str], chassis_batch_ids: AbstractSet[str]
) -> Dict[str, List[int]]:
    """按整批判定结案的工序范围，按批次分组：所选批次与上一版正式计划在用底盘批次（``ActiveChassis.batch_ids``，
    运行归档上是 ``GenerationFacts.baseline_chassis_batch_ids``）的全部工序编号；``operations`` 是 ``BatchOperations``
    行。准入投影执行（``run_execution_projections``）、结案判定（``official_scope``）和候选对照基准核对存档投影范围都
    按它扫一次。"""
    batch_ids = frozenset(selected_batch_ids) | chassis_batch_ids
    scope: Dict[str, List[int]] = defaultdict(list)
    for row in operations:
        if row["batch_id"] in batch_ids:
            scope[row["batch_id"]].append(row["id"])
    return scope


def closeout_operation_refs(
    closeout_by_batch: Mapping[str, Sequence[int]],
    operation_refs: Mapping[int, str],
) -> Set[str]:
    """结案闭包内全部工序的永久引用集合。"""
    return {
        operation_refs[op_id]
        for op_ids in closeout_by_batch.values()
        for op_id in op_ids
    }


def exited_plan_batch_ids(
    projections_by_batch: Mapping[str, Sequence[ExecutionProjection]],
    *,
    baseline_version: int,
    chassis_batch_ids: AbstractSet[str],
) -> FrozenSet[str]:
    """已在先前正式版本合法结案退出当前正式计划（``baseline_version``，0 表示还没有正式版）的批次：整批台账完工，却不在
    这一版的在用底盘批次 ``chassis_batch_ids`` 里。"""
    if baseline_version <= 0:
        return frozenset()
    return frozenset(
        batch_id
        for batch_id, projections in projections_by_batch.items()
        if batch_id not in chassis_batch_ids and batch_execution_complete(projections)
    )


def closed_out_disposition_ids(
    rows: Iterable[Mapping[str, Any]],
    window_start: datetime,
    *,
    operations: Iterable[Mapping[str, Any]],
    context_verdicts: ExternalContextVerdicts,
    batches_by_id: Mapping[str, Mapping[str, Any]],
) -> Tuple[FrozenSet[str], FrozenSet[int]]:
    """``rows`` 是排产准入/回执保存的工序处置行（每行含 ``op_id``、``batch_id``、``operation_ref``、``execution``），
    ``window_start`` 是这次排产已准入的起日 00:00（``AdmittedRunInput.dates.start``），``context_verdicts`` 是这份存档的
    外协记录结论（``GenerationFacts.context_verdicts``）；返回在 ``window_start`` 已整批结案且无合并外协周期分裂的
    ``(closed_out_batch_ids, closed_out_op_ids)``。"""
    by_batch: Dict[str, List[Mapping[str, Any]]] = defaultdict(list)
    for row in rows:
        by_batch[row["batch_id"]].append(row)
    candidate_batches = frozenset(
        batch_id
        for batch_id, batch_rows in by_batch.items()
        if execution_records_closed_out(
            [
                (
                    row["execution"]["execution_state"],
                    row["execution"]["data_quality"],
                    row["execution"]["confirmed_finish"],
                )
                for row in batch_rows
            ],
            window_start,
        )
    )
    if not candidate_batches:
        return frozenset(), frozenset()
    operation_refs = {
        row["op_id"]: row["operation_ref"]
        for batch_id in candidate_batches
        for row in by_batch[batch_id]
    }
    projections = {
        row["operation_ref"]: row["execution"]
        for batch_id in candidate_batches
        for row in by_batch[batch_id]
    }
    split_batches = {
        split.batch_id
        for split in split_merged_external_cycles(
            operations,
            context_verdicts,
            batches_by_id,
            operation_refs,
            projections,
            batch_ids=candidate_batches,
        )
    }
    closed_batches = candidate_batches - split_batches
    closed_ops = frozenset(
        row["op_id"]
        for batch_id in closed_batches
        for row in by_batch[batch_id]
    )
    return closed_batches, closed_ops


def active_official_op_ids(chassis: ActiveChassis, closed_out: AbstractSet[str]) -> FrozenSet[int]:
    """上一版正式计划在用底盘里仍然活跃的工序：剔除整批已结案批次的工序。"""
    return frozenset(op_id for op_id, row in chassis.plan_rows.items() if row["batch_id"] not in closed_out)


def closeout_exited_and_splits(
    operations: Iterable[Mapping],
    operation_refs: Mapping[int, str],
    projections: Mapping[str, ExecutionProjection],
    *,
    baseline_version: int,
    chassis_batch_ids: AbstractSet[str],
    context_verdicts: ExternalContextVerdicts,
    batches_by_id: Mapping[str, Mapping[str, Any]],
    closeout_by_batch: Mapping[str, Sequence[int]],
) -> Tuple[
    Dict[str, List[ExecutionProjection]],
    FrozenSet[str],
    Set[str],
    Tuple[MergedExternalCycleSplit, ...],
]:
    """整理结案闭包内各批的台账投影、先前已合法退出正式计划（``baseline_version`` 的在用底盘批次
    ``chassis_batch_ids``，``exited_plan_batch_ids``）的批次、待检查批次与合并外协周期分裂。"""
    projections_by_batch: Dict[str, List[ExecutionProjection]] = {}
    for batch_id, op_ids in closeout_by_batch.items():
        batch_projections: List[ExecutionProjection] = []
        for op_id in op_ids:
            ref = operation_refs[op_id]
            projection = projections.get(ref)
            if projection is None:
                fail(
                    "execution_projection_scope_mismatch",
                    "已选批次与上一版正式计划工序的报工记录范围不完整，请刷新后重试。",
                )
            batch_projections.append(projection)
        projections_by_batch[batch_id] = batch_projections
    already_exited = exited_plan_batch_ids(
        projections_by_batch, baseline_version=baseline_version, chassis_batch_ids=chassis_batch_ids
    )
    candidate_batch_ids = set(closeout_by_batch) - already_exited
    splits = (
        split_merged_external_cycles(
            operations,
            context_verdicts,
            batches_by_id,
            operation_refs,
            projections,
            batch_ids=candidate_batch_ids,
        )
        if candidate_batch_ids
        else ()
    )
    return projections_by_batch, already_exited, candidate_batch_ids, splits


def official_scope(
    operations: Iterable[Mapping],
    operation_refs: Mapping[int, str],
    chassis: ActiveChassis,
    projections: Mapping[str, ExecutionProjection],
    window_start: datetime,
    *,
    context_verdicts: ExternalContextVerdicts,
    batches_by_id: Mapping[str, Mapping[str, Any]],
    closeout_by_batch: Mapping[str, Sequence[int]],
) -> OfficialScopeResult:
    """按整批台账在 ``window_start`` 判定结案、合并外协周期分裂与上一版正式计划活跃范围。

    ``chassis`` 是上一版正式计划的在用底盘（``active_chassis_scope``），``closeout_by_batch`` 由调用方经
    ``closeout_scope(operations, selected_batch_ids, chassis.batch_ids)``
    一次性算出传入，``projections`` 必须覆盖其全部工序；``context_verdicts`` 是调用方事实快照的外协记录结论
    （``PreflightFactsView.context_verdicts`` / ``GenerationFacts.context_verdicts``）。
    """
    projections_by_batch, already_exited, candidate_batch_ids, splits = closeout_exited_and_splits(
        operations,
        operation_refs,
        projections,
        baseline_version=chassis.version,
        chassis_batch_ids=chassis.batch_ids,
        context_verdicts=context_verdicts,
        batches_by_id=batches_by_id,
        closeout_by_batch=closeout_by_batch,
    )
    split_batch_ids = frozenset(split.batch_id for split in splits)
    closed_out = already_exited | frozenset(
        batch_id
        for batch_id in candidate_batch_ids
        if batch_id not in split_batch_ids
        and is_batch_closed_out_at(projections_by_batch[batch_id], window_start)
    )
    return OfficialScopeResult(
        closed_out_batch_ids=closed_out,
        active_official_op_ids=active_official_op_ids(chassis, closed_out),
        split_merged_cycles=splits,
        already_exited_batch_ids=already_exited,
    )
