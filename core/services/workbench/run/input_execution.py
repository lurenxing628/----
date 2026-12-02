"""Select exact permanent identities for AQ; never interpret ledger protection."""

from collections import defaultdict
from datetime import datetime
from typing import AbstractSet, Dict, FrozenSet, List, Mapping, Optional, Set, Tuple, cast

from core.algorithm_contracts.resource_occupancy import ResourceOccupancy
from core.algorithm_contracts.schedule_point_evidence import is_point_work
from core.models.enums import OperatorStatus
from core.models.resource_capabilities import has_work_type_qualification
from core.models.target_quantity import target_quantity
from core.models.workbench_execution import ExecutionProjection, ProductionReport
from core.services.execution.ledger_reader import AdmittedExecutionProjections
from core.services.execution.projection import occupied_segments, report_segments
from core.services.scheduler.run.schedule_execution_guardrails import build_execution_guardrails_from_projections
from core.services.scheduler.run.schedule_input_contracts import ExecutionGuardState
from core.services.workbench.facts.piece_scope import block
from core.services.workbench.facts.run_input_rows import fail

from .reported_execution import require_protection_window

UNPROVEN_RESOURCE_MESSAGE = "同一设备或人员在排产起日之后有起止时间不完整的历史报工，无法证明资源何时可用。"


def _validate_execution_target(op, batches, projection):
    basis, quantity = target_quantity(op.piece_id, batches[op.batch_id].quantity)
    if projection.target_quantity != quantity or projection.target_basis != basis:
        fail("execution_target_changed", "这道工序的报工目标数量和当前批次数量对不上，这次排产没有开始。请到现场记录核对后重试。", op_id=op.id)


def verify_piece_quantities(scope, refs, projections):
    """已知完工量与剩余量互相对得上：``project_execution`` 已将无效质量、缺数量与超量统一归约为
    ``remaining_quantity is None``。"""
    for work in scope.operations:
        if projections[refs[work.op_id]].remaining_quantity is None:
            block("piece_execution_quantity_unproven", "报工数量缺失、互相矛盾或超过目标量，本次没有采用。请到现场记录核对后重新排产。")


def scan_outside_execution(
    facts,
    projections: Mapping[str, ExecutionProjection],
    seeded_refs: AbstractSet[str],
    start: datetime,
) -> Tuple[Tuple[ResourceOccupancy, ...], FrozenSet[str], FrozenSet[str]]:
    """本次执行种子之外、在 ``start`` 之后还占着本厂设备人员的已完工实际。

    调用方已将整批结案范围与 ``reported_since(start)`` 一次性装入 ``projections``，这里直接从内存筛选；范围外报工的
    工序不在捕获的活跃闭包里，它的工序行按编号从台账快照读（装载投影时已缓存，排产计算时一次主键点查）。
    规则对预检、受理、求解与采用同源统一：
    - 真零工时点事件（``is_point_work`` 且 ``begin == end`` 且 ``effective_processing_hours == 0``）占 0 时段、不污染资源；
    - ``begin < end`` 产出确定的 ``ResourceOccupancy``；
    - 非点事件却 ``end <= begin`` 仅将该报工所用设备与人员记入 ``(unproven_machines, unproven_operators)``，不拦无关资源；
    - 报工设备或人员编号缺失时整次阻断（``execution_resource_unknown``）；外协报工不占本厂资源。
    """
    since = start.isoformat()
    finished = {
        ref: projection
        for ref, projection in projections.items()
        if ref not in seeded_refs
        and projection.execution_state == "complete"
        and cast(str, projection.confirmed_finish) > since
    }
    op_ids = {ref: op_id for op_id, ref in facts.operation_refs.items()}
    captured = facts.capture.index("BatchOperations", "id")
    outside = facts.ledger.reader.operation_rows(facts.ledger, [ref for ref in finished if ref not in op_ids])
    operations = {ref: captured[op_ids[ref]] if ref in op_ids else outside[ref] for ref in finished}
    matched = [(ref, operations[ref], projection) for ref, projection in finished.items()
               if operations[ref]["source"] != "external"]
    if not matched:
        return (), frozenset(), frozenset()
    require_protection_window(len(matched), "排产")
    resources = {(kind, ref): key for (kind, key), ref in facts.refs.items()}
    occupied: List[ResourceOccupancy] = []
    unproven_machines: Set[str] = set()
    unproven_operators: Set[str] = set()
    for ref, op, projection in matched:
        point = is_point_work(op["source"], op["setup_hours"], op["unit_hours"], projection.target_quantity)
        # 台账完工的报工必填项齐全，起止都在。
        for begin, end, report in cast(Tuple[Tuple[datetime, datetime, ProductionReport], ...], report_segments(projection)):
            if end <= start or (point and begin == end and report.effective_processing_hours == 0):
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
            occupied.append(ResourceOccupancy(op["id"], op["op_type_id"], op["op_type_name"], begin, end, machine, operator))
    return (
        tuple(sorted(occupied, key=lambda occ: (occ.start_time, occ.end_time, occ.op_id))),
        frozenset(unproven_machines),
        frozenset(unproven_operators),
    )


def cached_outside_execution(
    facts,
    projections: Mapping[str, ExecutionProjection],
    seeded_refs: AbstractSet[str],
    start: datetime,
) -> Tuple[Tuple[ResourceOccupancy, ...], FrozenSet[str], FrozenSet[str]]:
    """同快照内复用范围外已完工实际扫描结果，避免预检与受理重复扫报工与丢弃正时长占用。"""
    cache_key = (start.isoformat(), frozenset(seeded_refs))
    cached = facts.outside_execution.get(cache_key)
    if cached is not None:
        return cached
    result = scan_outside_execution(facts, projections, seeded_refs, start)
    facts.outside_execution[cache_key] = result
    return result


class ProvenAutoPairChecker:
    """基于单次捕捉的 ``CapturedResourceFacts`` 预建各工种有效人机对并缓存查询结果。"""

    def __init__(self, resource_facts, *, required_op_type_ids: AbstractSet[str]):
        active_machines = {}
        for machine in resource_facts.machines:
            matched = tuple(op_type_id for op_type_id in machine.op_type_ids if op_type_id in required_op_type_ids)
            if matched:
                active_machines[machine.machine_id] = matched
        active_operators = {
            oid
            for oid, row in resource_facts.operators.items()
            if row["status"] == OperatorStatus.ACTIVE.value
        }
        links = [
            row
            for row in resource_facts.links
            if row["machine_id"] in active_machines and row["operator_id"] in active_operators
        ]
        by_op_type: Dict[str, List[Tuple[str, str]]] = defaultdict(list)
        if links:
            qualifications = resource_facts.qualifications_for({row["operator_id"] for row in links})
            for row in links:
                mid, oid = row["machine_id"], row["operator_id"]
                skills = qualifications[oid]
                for op_type_id in active_machines[mid]:
                    if has_work_type_qualification(skills, op_type_id):
                        by_op_type[op_type_id].append((mid, oid))
        self._pairs_by_op_type: Dict[str, Tuple[Tuple[str, str], ...]] = {
            op_type_id: tuple(pairs) for op_type_id, pairs in by_op_type.items()
        }
        self._cache: Dict[
            Tuple[str, Optional[str], Optional[str], FrozenSet[str], FrozenSet[str]], bool
        ] = {}

    def has_pair(
        self,
        op_type_id: str,
        *,
        machine_id: Optional[str],
        operator_id: Optional[str],
        excluded_machines: FrozenSet[str] = frozenset(),
        excluded_operators: FrozenSet[str] = frozenset(),
    ) -> bool:
        key = (op_type_id, machine_id, operator_id, excluded_machines, excluded_operators)
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        pairs = self._pairs_by_op_type.get(op_type_id)
        found = bool(pairs) and any(
            mid not in excluded_machines
            and oid not in excluded_operators
            and (machine_id is None or mid == machine_id)
            and (operator_id is None or oid == operator_id)
            for mid, oid in pairs
        )
        self._cache[key] = found
        return found


def _execution_resource_segments(execution_facts, execution_seeds, outside):
    """归约已准入执行种子（单段与多段自制正时长段）及范围外实占，按资源排序输出时间轴。"""
    timelines = defaultdict(list)
    for seed in execution_seeds:
        if seed["source"] != "internal":
            continue
        op_id = seed["op_id"]
        segments = execution_facts[op_id].execution_resource_segments
        if segments:
            for start, end, machine, operator in segments:
                timelines["machine_id", machine].append((start, end, op_id))
                timelines["operator_id", operator].append((start, end, op_id))
        elif seed["start_time"] < seed["end_time"] and seed["machine_id"] is not None and seed["operator_id"] is not None:
            span = (seed["start_time"], seed["end_time"], op_id)
            timelines["machine_id", seed["machine_id"]].append(span)
            timelines["operator_id", seed["operator_id"]].append(span)
    for occupancy in outside:
        span = (occupancy.start_time, occupancy.end_time, occupancy.op_id)
        timelines["machine_id", occupancy.machine_id].append(span)
        timelines["operator_id", occupancy.operator_id].append(span)
    return {key: tuple(sorted(intervals)) for key, intervals in timelines.items()}


def proven_actual_resource_timelines(
    facts,
    operations,
    closed_selected: AbstractSet[str],
    outside_occupancies: Tuple[ResourceOccupancy, ...],
) -> Dict[Tuple[str, str], Tuple[Tuple[datetime, datetime, int], ...]]:
    """预检侧同源轻构已知实占时间轴：所选未结案已完工自制工序的各正时长报工段 + 范围外实占。"""
    resources = {(kind, ref): key for (kind, key), ref in facts.refs.items()}
    timelines: Dict[Tuple[str, str], List[Tuple[datetime, datetime, int]]] = defaultdict(list)
    for op in operations:
        if op["source"] != "internal" or op["batch_id"] in closed_selected:
            continue
        ref = facts.operation_refs.get(op["id"])
        if ref is None:
            continue
        projection = facts.execution_projections[ref]
        if projection.execution_state != "complete" or projection.data_quality == "invalid":
            continue
        op_id = op["id"]
        for begin, end, report in occupied_segments(projection):
            machine = resources.get(("machine", report.actual_machine_ref))
            operator = resources.get(("operator", report.actual_operator_ref))
            if machine is not None:
                timelines["machine_id", machine].append((begin, end, op_id))
            if operator is not None:
                timelines["operator_id", operator].append((begin, end, op_id))
    for occupancy in outside_occupancies:
        span = (occupancy.start_time, occupancy.end_time, occupancy.op_id)
        timelines["machine_id", occupancy.machine_id].append(span)
        timelines["operator_id", occupancy.operator_id].append(span)
    return {key: tuple(sorted(intervals)) for key, intervals in timelines.items()}


def execution_guards(
    facts,
    operations,
    batches,
    execution_projections: AdmittedExecutionProjections,
    prev_version,
    *,
    active_official_op_ids: AbstractSet[int],
    start: datetime,
    include_outside_occupancies: bool,
    piece_scope=None,
) -> ExecutionGuardState:
    """``execution_projections`` 已按整批结案范围核对过（``plan_closeout.official_scope``）；``active_official_op_ids`` 是这次之后
    仍留在正式计划里的上一版工序，只有它们的台账执行必须能沿用成排程种子。"""
    projections = execution_projections.by_ref
    if piece_scope is not None:
        verify_piece_quantities(piece_scope, {op.id: facts.operation_refs[op.id] for op in operations}, projections)
    for op in operations:
        _validate_execution_target(op, batches, projections[facts.operation_refs[op.id]])
    execution_facts, completed, execution_seeds, snapshot = build_execution_guardrails_from_projections(
        operations,
        prev_version=prev_version,
        execution_projections=execution_projections,
        facts=facts,
        guarded_op_ids=active_official_op_ids,
    )
    outside, unproven_machines, unproven_operators = (
        cached_outside_execution(facts, projections, {facts.operation_refs[op_id] for op_id in completed}, start)
        if include_outside_occupancies
        else ((), frozenset(), frozenset())
    )
    return ExecutionGuardState(
        execution_facts=execution_facts,
        execution_resource_segments=_execution_resource_segments(execution_facts, execution_seeds, outside),
        execution_completed_op_ids=completed,
        execution_seed_results=execution_seeds,
        outside_occupancies=outside,
        unproven_machine_ids=unproven_machines,
        unproven_operator_ids=unproven_operators,
        execution_snapshot_op_ids=tuple(snapshot.op_ids),
        execution_snapshot_op_count=snapshot.op_count,
    )
