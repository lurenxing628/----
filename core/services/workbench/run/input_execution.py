"""Select exact permanent identities for AQ; never interpret ledger protection."""

from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import AbstractSet, Any, Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple, cast

from core.models.resource_occupancy import ResourceOccupancy
from core.models.schedule_arrangement import is_point_work
from core.models.target_quantity import target_quantity
from core.models.workbench_changeover import (
    EMPTY_CHANGEOVER_BACKGROUND,
    ChangeoverSegment,
    MachineChangeoverBackground,
)
from core.models.workbench_execution import ExecutionProjection, ProductionReport
from core.models.workbench_piece_adoption import PieceAdoptionScope
from core.models.workbench_run_compute import fail
from core.services.execution.ledger_reader import AdmittedExecutionProjections
from core.services.execution.projection import execution_report_timeline, report_segments
from core.services.scheduler.execution.execution_fact_provider import ExecutionFact
from core.services.workbench.facts.piece_scope import block

from .execution_guardrails import build_execution_guardrails_from_projections
from .jobs_facts import internal_reservation_starts, occupancy_since
from .reported_execution import require_protection_window

UNPROVEN_RESOURCE_MESSAGE = "同一设备或人员在排产起日之后有起止时间不完整的历史报工，无法证明资源何时可用。"


@dataclass(frozen=True)
class ExecutionGuardState:
    """一次排产输入准备的台账执行守卫结论（``execution_guards``）。"""

    execution_facts: Mapping[int, ExecutionFact]
    execution_completed_op_ids: Set[int]
    execution_continuation_op_ids: Set[int]
    execution_paused_op_ids: Set[int]
    execution_seed_results: Sequence[Dict[str, Any]]
    #: 求解器预先占住、但不推进批次进度也不出排程行的历史实占：范围外已完工实际 + 暂停让机工序的历史段；不装载占用时
    #: （``include_outside_occupancies=False``，试调采用已按试调核对过占用）为空。
    historical_occupancies: Tuple[ResourceOccupancy, ...]
    #: 范围外已完工非点事件在排产起日之后存在起止时间不成区间的报工，无法证明何时可用的设备与人员编号。
    unproven_machine_ids: FrozenSet[str]
    unproven_operator_ids: FrozenSet[str]


def _validate_execution_target(op, batches, projection):
    basis, quantity = target_quantity(op.piece_id, batches[op.batch_id].quantity)
    if projection.target_quantity != quantity or projection.target_basis != basis:
        fail(
            "execution_target_changed",
            "这道工序的报工目标数量和当前批次数量对不上，这次排产没有开始。请到现场记录核对后重试。",
            op_id=op.id,
        )


def verify_piece_quantities(scope, refs, projections):
    """已知完工量与剩余量互相对得上：``project_execution`` 已将无效质量、缺数量与超量统一归约为
    ``remaining_quantity is None``。"""
    for work in scope.operations:
        if projections[refs[work.op_id]].remaining_quantity is None:
            block(
                "piece_execution_quantity_unproven",
                "报工数量缺失、互相矛盾或超过目标量，本次没有采用。请到现场记录核对后重新排产。",
            )


def _operations_by_ref(facts, refs: Sequence[str]) -> Dict[str, Mapping[str, Any]]:
    op_ids = facts.operation_ids_by_ref
    captured = facts.capture.index("BatchOperations", "id")
    missing_refs = [ref for ref in refs if ref not in op_ids]
    outside = facts.ledger.reader.operation_rows(facts.ledger, missing_refs) if missing_refs else {}
    return {ref: captured[op_ids[ref]] if ref in op_ids else outside[ref] for ref in refs}


def machine_changeover_background(
    facts,
    projections: Mapping[str, ExecutionProjection],
) -> MachineChangeoverBackground:
    """从本次已准入的同一份执行投影按设备收集全部有效内制正时长实占（含暂停截断段）。

    每台设备按 ``(start_time, end_time, op_id)`` 去重并排好序，仅作为换型计数的左邻背景，
    不改变防重占下界、不触发窗后 unproven，也不计入设备或人员忙时。
    """
    reported = []
    for ref, projection in projections.items():
        if not projection.reports or projection.data_quality == "invalid":
            continue
        segs = execution_report_timeline(projection).history_segments
        if segs:
            reported.append((ref, segs))
    if not reported:
        return EMPTY_CHANGEOVER_BACKGROUND
    operations = _operations_by_ref(facts, [ref for ref, _ in reported])
    resources = facts.entity_keys_by_ref
    by_machine: Dict[str, Dict[Tuple[datetime, datetime, int], ChangeoverSegment]] = {}
    for ref, segs in reported:
        op = operations[ref]
        if op["source"] != "internal":
            continue
        op_id, op_type_id = op["id"], op["op_type_id"]
        for seg in segs:
            if seg.actual_machine_ref is None:
                continue
            machine = resources.get(("machine", seg.actual_machine_ref))
            if machine is None:
                continue
            key = (seg.start, seg.end, op_id)
            bucket = by_machine.setdefault(machine, {})
            if key not in bucket:
                bucket[key] = ChangeoverSegment(seg.start, seg.end, op_id, op_type_id)
    if not by_machine:
        return EMPTY_CHANGEOVER_BACKGROUND
    return MappingProxyType(
        {machine: tuple(bucket[key] for key in sorted(bucket)) for machine, bucket in by_machine.items()}
    )


def scan_outside_execution(
    facts,
    projections: Mapping[str, ExecutionProjection],
    seeded_refs: AbstractSet[str],
    since: datetime,
) -> Tuple[Tuple[ResourceOccupancy, ...], FrozenSet[str], FrozenSet[str]]:
    """本次执行种子之外、在 ``since`` 之后还占着本厂设备人员的已完工实际。

    调用方已将整批结案范围与 ``reported_since(since)`` 一次性装入 ``projections``，这里直接从内存筛选；范围外报工的
    工序不在在线捕获的活跃闭包里，它的工序行按编号从台账快照读（归档计算时已全量归档，不触发补读）。
    规则对预检、受理、求解与采用同源统一：
    - 真零工时点事件（``is_point_work`` 且 ``begin == end`` 且 ``effective_processing_hours == 0``）占 0 时段、不污染资源；
    - ``begin < end`` 产出确定的 ``ResourceOccupancy``；
    - 非点事件却 ``end <= begin`` 仅将该报工所用设备与人员记入 ``(unproven_machines, unproven_operators)``，不拦无关资源；
    - 报工设备或人员编号缺失时整次阻断（``execution_resource_unknown``）；外协报工不占本厂资源。
    """
    since_iso = since.isoformat()
    finished = {
        ref: projection
        for ref, projection in projections.items()
        if ref not in seeded_refs
        and projection.execution_state == "complete"
        and cast(str, projection.confirmed_finish) > since_iso
    }
    operations = _operations_by_ref(facts, list(finished))
    matched = [
        (ref, operations[ref], projection)
        for ref, projection in finished.items()
        if operations[ref]["source"] != "external"
    ]
    if not matched:
        return (), frozenset(), frozenset()
    require_protection_window(len(matched), "排产")
    resources = facts.entity_keys_by_ref
    occupied: List[ResourceOccupancy] = []
    unproven_machines: Set[str] = set()
    unproven_operators: Set[str] = set()
    for ref, op, projection in matched:
        point = is_point_work(op["source"], op["setup_us"], op["unit_us"], projection.target_quantity)
        # 台账完工的报工必填项齐全，起止都在。
        for begin, end, report in cast(
            Tuple[Tuple[datetime, datetime, ProductionReport], ...], report_segments(projection)
        ):
            if end <= since or (point and begin == end and report.effective_processing_hours == 0):
                continue
            machine = resources.get(("machine", report.actual_machine_ref))
            operator = resources.get(("operator", report.actual_operator_ref))
            if machine is None or operator is None:
                fail(
                    "execution_resource_unknown",
                    "范围外工序在排产起日之后的报工没有可用的设备人员编号，占用情况无法判断，这次排产没有开始。"
                    "请到现场记录核对这条报工的实际设备和人员。",
                    operation_ref=ref,
                    operation_code=op["op_code"],
                    batch_id=op["batch_id"],
                    batch_ref=facts.refs.get(("batch", op["batch_id"])),
                )
            if begin == end:
                unproven_machines.add(machine)
                unproven_operators.add(operator)
                continue
            occupied.append(ResourceOccupancy(op["id"], op["op_type_id"], begin, end, machine, operator))
    return (
        tuple(sorted(occupied, key=lambda occ: (occ.start_time, occ.end_time, occ.op_id))),
        frozenset(unproven_machines),
        frozenset(unproven_operators),
    )


def cached_outside_execution(
    facts,
    projections: Mapping[str, ExecutionProjection],
    seeded_refs: AbstractSet[str],
    since: datetime,
) -> Tuple[Tuple[ResourceOccupancy, ...], FrozenSet[str], FrozenSet[str]]:
    """同快照内复用范围外已完工实际扫描结果，避免预检与受理重复扫报工与丢弃正时长占用。"""
    cache_key = (since.isoformat(), frozenset(seeded_refs))
    cached = facts.outside_execution.get(cache_key)
    if cached is not None:
        return cached
    result = scan_outside_execution(facts, projections, seeded_refs, since)
    facts.outside_execution[cache_key] = result
    return result


AUTO_ASSIGN_MISSING_MACHINE_POOL = "auto_assign_missing_machine_pool"
AUTO_ASSIGN_NO_OPERATOR_COMBINATION = "auto_assign_no_operator_combination"


def execution_guards(
    facts,
    operations,
    batches,
    execution_projections: AdmittedExecutionProjections,
    prev_version,
    *,
    active_official_op_ids: AbstractSet[int],
    merged_external_op_ids: AbstractSet[int],
    start: datetime,
    evaluated_at: datetime,
    include_outside_occupancies: bool,
    retained_seeds: Sequence[Mapping[str, Any]],
    piece_scope: Optional[PieceAdoptionScope],
) -> ExecutionGuardState:
    """``execution_projections`` 已按整批结案范围核对过（``plan_closeout.official_scope``）；``active_official_op_ids`` 是这次之后
    仍留在正式计划里的上一版工序，只有它们的台账执行必须能沿用成排程处置；``merged_external_op_ids`` 是 ``operations`` 里
    合并外协组成员的工序编号，受阻时与排产检查同码。"""
    projections = execution_projections.by_ref
    if piece_scope is not None:
        verify_piece_quantities(piece_scope, {op.id: facts.operation_refs[op.id] for op in operations}, projections)
    for op in operations:
        _validate_execution_target(op, batches, projections[facts.operation_refs[op.id]])
    guardrail = build_execution_guardrails_from_projections(
        operations,
        prev_version=prev_version,
        execution_projections=execution_projections,
        facts=facts,
        guarded_op_ids=active_official_op_ids,
        merged_external_op_ids=merged_external_op_ids,
        evaluated_at=evaluated_at,
    )
    execution_facts = guardrail.execution_facts
    completed = guardrail.completed_op_ids
    continuations = guardrail.continuation_op_ids
    paused = guardrail.paused_op_ids
    execution_seeds = guardrail.execution_seed_results
    if include_outside_occupancies:
        since = occupancy_since(
            start,
            internal_reservation_starts(
                held_seeds=retained_seeds,
                continuation_starts=(
                    cast(datetime, execution_facts[op_id].continuation_tail_start) for op_id in continuations
                ),
            ),
        )
        outside, unproven_machines, unproven_operators = cached_outside_execution(
            facts, projections, {facts.operation_refs[op_id] for op_id in completed}, since
        )
        if paused:
            op_by_id = {op.id: op for op in operations}
            paused_occupancies = [
                ResourceOccupancy(op_id, op_by_id[op_id].op_type_id, seg_start, seg_end, machine, operator)
                for op_id in sorted(paused)
                for seg_start, seg_end, machine, operator in execution_facts[op_id].execution_resource_segments
            ]
            historical_occupancies = tuple(
                sorted((*outside, *paused_occupancies), key=lambda occ: (occ.start_time, occ.end_time, occ.op_id))
            )
        else:
            historical_occupancies = outside
    else:
        unproven_machines, unproven_operators, historical_occupancies = frozenset(), frozenset(), ()
    return ExecutionGuardState(
        execution_facts=execution_facts,
        execution_completed_op_ids=completed,
        execution_continuation_op_ids=continuations,
        execution_paused_op_ids=paused,
        execution_seed_results=execution_seeds,
        historical_occupancies=historical_occupancies,
        unproven_machine_ids=unproven_machines,
        unproven_operator_ids=unproven_operators,
    )
