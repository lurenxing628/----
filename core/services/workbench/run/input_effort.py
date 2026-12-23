"""一次排产的工时账本：唯一的标准工时公式与排槽件数、每道工序的运行需求项（``OperationEffort``），以及保留安排沿用的
上一版正式计算来源。候选出卡后的工时账（``ResultEfforts``）在硬底账上只为各卡保留的底盘工序换一次保留项。"""

from __future__ import annotations

from typing import (
    TYPE_CHECKING,
    AbstractSet,
    Any,
    Dict,
    FrozenSet,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    cast,
)

from core.models.batch import Batch
from core.models.batch_operation import BatchOperation
from core.models.duration import external_cycle_us, standard_demand_us
from core.models.enums import (
    OperationQuantityBasis,
    OperationRequirementRole,
    OperationSetupState,
    SourceType,
)
from core.models.target_quantity import target_quantity
from core.models.workbench_execution import ExecutionProjection
from core.models.workbench_run_effort import OperationEffort
from core.services.scheduler.execution.execution_fact_provider import ExecutionFact
from core.services.workbench.facts.retention import RetentionSource

if TYPE_CHECKING:
    from .input import PreparedBusinessInput


def _standard_work_us(setup_us: int, unit_us: int, quantity: int) -> Tuple[int, int, int]:
    """The one standard-work formula: (setup, processing, required) standard microseconds.

    Every input is an admitted integer (stored ``*_us`` columns and a slot quantity within the target quantity). The
    full-order total is bounded by ``DEMAND_US_MAX`` where it is written (the batch entries) and where stored rows
    enter a run (``PreflightChecks.fields``), so a slot's total, never above it, needs no check here.
    """
    required = standard_demand_us(setup_us, unit_us, quantity)
    return setup_us, required - setup_us, required


def _paused_slot_quantity(op: BatchOperation, execution_facts: Mapping[int, ExecutionFact]) -> Optional[int]:
    """暂停让机余段这次排槽的剩余件数（剩余数量未知时台账守卫不给“暂停”处置）；不是暂停余段为 None。"""
    fact = execution_facts.get(op.id)
    if fact is not None and fact.disposition_kind == "paused":
        return cast(int, fact.slot_quantity)
    return None


def slot_quantity(op: BatchOperation, batch: Batch, execution_facts: Mapping[int, ExecutionFact]) -> int:
    """一道工序这次排槽的件数：暂停让机的余段是它的剩余件数，其余是整单目标数量。"""
    paused = _paused_slot_quantity(op, execution_facts)
    return target_quantity(op.piece_id, batch.quantity)[1] if paused is None else paused


def slot_standard_us(op: BatchOperation, batch: Batch, execution_facts: Mapping[int, ExecutionFact]) -> int:
    """自制工序这次排槽的标准工时微秒（``slot_quantity`` 件）：求解请求的待排工时与采用复核的时长推算共用这一个。
    自制工时的空值由读取边界 ``run_input_rows.operation_model`` 拦截，``cast`` 只做静态收窄。"""
    return standard_demand_us(cast(int, op.setup_us), cast(int, op.unit_us), slot_quantity(op, batch, execution_facts))


def internal_operation_effort(
    op: BatchOperation,
    *,
    target_quantity: int,
    quantity_basis: str,
    remaining_quantity: Optional[int],
    slot_quantity: Optional[int],
    execution_target_quantity: Optional[int],
    execution_quantity_basis: str,
) -> OperationEffort:
    """Compute standard microseconds over ``slot_quantity`` pieces: a paused remainder's remaining quantity, or None
    for the full ``target_quantity``. ``target_quantity`` / ``quantity_basis`` are the operation's own target the caller
    settled once (``target_quantity``). Internal hours are admitted non-null before (``operation_model`` or the trial
    check); ``cast`` only narrows them."""
    slot = target_quantity if slot_quantity is None else slot_quantity
    setup, processing, required = _standard_work_us(cast(int, op.setup_us), cast(int, op.unit_us), slot)
    return OperationEffort(
        op_id=op.id,
        batch_id=op.batch_id,
        piece_id=op.piece_id,
        source=SourceType.INTERNAL.value,
        target_quantity=target_quantity,
        remaining_quantity=remaining_quantity,
        slot_quantity=slot,
        setup_standard_us=setup,
        processing_standard_us=processing,
        required_standard_us=required,
        setup_state=OperationSetupState.PENDING.value,
        quantity_basis=quantity_basis,
        execution_target_quantity=execution_target_quantity,
        execution_quantity_basis=execution_quantity_basis,
    )


def external_operation_effort(
    op: BatchOperation,
    *,
    target_quantity: int,
    quantity_basis: str,
    remaining_quantity: Optional[int],
    external_context: Optional[Mapping[str, Any]],
    execution_target_quantity: Optional[int],
    execution_quantity_basis: str,
) -> OperationEffort:
    """External calendar cycles remain separate from internal standard work. ``target_quantity`` / ``quantity_basis``
    are the operation's own target the caller settled once (``target_quantity``); ``external_context`` is the
    operation's verified frozen cycle record (``verified_external_contexts``), None when the caller has none; an
    ungrouped record has every group column empty."""
    return OperationEffort(
        op_id=op.id,
        batch_id=op.batch_id,
        piece_id=op.piece_id,
        source=SourceType.EXTERNAL.value,
        target_quantity=target_quantity,
        remaining_quantity=remaining_quantity,
        setup_standard_us=0,
        processing_standard_us=0,
        required_standard_us=0,
        setup_state=OperationSetupState.EXTERNAL.value,
        quantity_basis=quantity_basis,
        execution_target_quantity=execution_target_quantity,
        execution_quantity_basis=execution_quantity_basis,
        external_cycle_us=external_cycle_us(op.ext_us, external_context),
        external_group_id=None if external_context is None else external_context["group_ref"],
        external_merge_mode=None if external_context is None else external_context["merge_mode"],
    )


def continuation_operation_effort(
    op: BatchOperation,
    *,
    target_quantity: Optional[int],
    quantity_basis: str,
    remaining_quantity: Optional[int],
) -> OperationEffort:
    """在制续占按预计完工连续占机，本次排槽件数与标准工时需求均为空（全单定额独立展示；图按尾段时长计）。"""
    return OperationEffort(
        op_id=op.id,
        batch_id=op.batch_id,
        piece_id=op.piece_id,
        source=op.source,
        target_quantity=target_quantity,
        remaining_quantity=remaining_quantity,
        quantity_basis=quantity_basis,
        execution_target_quantity=target_quantity,
        execution_quantity_basis=quantity_basis,
        setup_standard_us=None,
        processing_standard_us=None,
        required_standard_us=None,
        setup_state=OperationSetupState.RETAINED_IN_EXECUTION.value,
        requirement_role=OperationRequirementRole.RETAINED.value,
        data_gaps=(),
        slot_quantity=None,
    )


_SOURCE_MISSING = "runtime_requirement_source_missing"


def _gap(field: str, code: str, message: str) -> Dict[str, str]:
    return {"field": field, "code": code, "message": message}


def inherited_runtime_data_gaps(
    *,
    source: str,
    role: str,
    required_standard_us: Optional[int],
    external_cycle_us: Optional[int],
    saved: Optional[Mapping[str, Any]],
) -> Tuple[Dict[str, str], ...]:
    """一条沿用已有工时分解的账项在本轮的缺项：Run 硬底账沿用上一版正式计算来源的项（``_seed_effort``）与 Trial 按现场
    执行结算的账项（``trial.effort._apply_execution``）共用这一条归约。``saved`` 是这一项沿用的来源账项（读不到为 None），
    ``required_standard_us`` / ``external_cycle_us`` 是这一项本轮的实际标准需求与外协周期。

    未排工序（``NOT_SCHEDULED``）没有进入本次需求构造，只报这一条，不报来源缺口。其余角色至多两条：来源缺口——来源账项
    读不到，或来源账项自己记着来源缺失；当前派生缺口——自制实际标准需求未知，或外协周期未知（外协标准工时恒为 0，不代表
    有周期；合法的 0 工时不是缺项）。来源账项里上一轮派生的缺项不继承，跨版本反复沿用也不累加。"""
    external = source == SourceType.EXTERNAL.value
    if role == OperationRequirementRole.NOT_SCHEDULED.value:
        if external:
            return (
                _gap(
                    "external_cycle_us",
                    "external_cycle_not_constructed",
                    "工序未进入本次外协排槽需求构造，实际外协周期未知。",
                ),
            )
        return (
            _gap(
                "runtime_requirement",
                "runtime_requirement_not_constructed",
                "工序未进入本次排槽需求构造，实际标准需求未知。",
            ),
        )
    if saved is None:
        source_gap = _gap(
            "saved_runtime_requirement",
            _SOURCE_MISSING,
            "原样保留安排的实际需求账缺失；保留原安排，准备和加工分解列为缺项。",
        )
    else:
        source_gap = next((gap for gap in saved["data_gaps"] if gap["code"] == _SOURCE_MISSING), None)
    gaps: Tuple[Dict[str, str], ...] = () if source_gap is None else (source_gap,)
    if external and external_cycle_us is None:
        gaps += (_gap("external_cycle_us", "external_cycle_missing", "原安排未保存外协周期依据。"),)
    elif not external and required_standard_us is None:
        gaps += (
            _gap(
                "runtime_requirement",
                "runtime_requirement_missing",
                "原安排未保存实际标准需求分解，准备和加工工时未知。",
            ),
        )
    return gaps


def _role(
    op: BatchOperation, slots: AbstractSet[int], seed_op_ids: AbstractSet[int], projection: ExecutionProjection
) -> str:
    """完工记 COMPLETED；进入排槽（含暂停余段）记 NEW_SCHEDULE；硬底种子（钉死、不重排时段、在制续占与合并外协组实绩
    派生成员）记 RETAINED；其余记 NOT_SCHEDULED。"""
    if projection.execution_state == "complete":
        return OperationRequirementRole.COMPLETED.value
    if op.id in slots:
        return OperationRequirementRole.NEW_SCHEDULE.value
    if op.id in seed_op_ids:
        return OperationRequirementRole.RETAINED.value
    return OperationRequirementRole.NOT_SCHEDULED.value


def _seed_effort(
    op: BatchOperation, role: str, saved: Optional[Mapping[str, Any]], projection: ExecutionProjection
) -> OperationEffort:
    """不在本次排槽里新算需求的工序的账项：工时分解原样沿用上一版正式计算来源 ``saved``（已准入的完整账项；读不到为
    None，分解全空），执行侧取本次执行投影，缺项按本轮角色归约一次（``inherited_runtime_data_gaps``）。"""
    source: str = op.source
    if saved is None:
        target = setup = processing = required = cycle = group = merge = slot = None
        basis, saved_state = OperationQuantityBasis.UNKNOWN.value, OperationSetupState.UNKNOWN.value
    else:
        target, basis, slot = saved["target_quantity"], saved["quantity_basis"], saved["slot_quantity"]
        setup, processing, required = (
            saved["setup_standard_us"],
            saved["processing_standard_us"],
            saved["required_standard_us"],
        )
        cycle, group, merge = saved["external_cycle_us"], saved["external_group_id"], saved["external_merge_mode"]
        saved_state = OperationSetupState.UNKNOWN.value if required is None else saved["setup_state"]
    state = (
        OperationSetupState.EXTERNAL.value
        if source == SourceType.EXTERNAL.value
        else OperationSetupState.ALREADY_COMPLETED.value
        if role == OperationRequirementRole.COMPLETED.value
        else saved_state
    )
    return OperationEffort(
        op_id=op.id,
        batch_id=op.batch_id,
        piece_id=op.piece_id,
        source=source,
        target_quantity=target,
        remaining_quantity=projection.remaining_quantity,
        quantity_basis=basis,
        execution_target_quantity=projection.target_quantity,
        execution_quantity_basis=projection.target_basis,
        setup_standard_us=setup,
        processing_standard_us=processing,
        required_standard_us=required,
        setup_state=state,
        requirement_role=role,
        external_cycle_us=cycle,
        external_group_id=group,
        external_merge_mode=merge,
        data_gaps=inherited_runtime_data_gaps(
            source=source, role=role, required_standard_us=required, external_cycle_us=cycle, saved=saved
        ),
        slot_quantity=slot,
    )


def build_operation_efforts(
    *,
    operations: Sequence[BatchOperation],
    batches: Mapping[str, Batch],
    operations_to_schedule: Sequence[BatchOperation],
    seed_op_ids: AbstractSet[int],
    retention_source_by_op_id: Mapping[int, RetentionSource],
    execution_projections: Mapping[int, ExecutionProjection],
    saved_efforts: Mapping[int, Optional[Mapping[str, Any]]],
    external_contexts: Mapping[int, Mapping[str, Any]],
    execution_facts: Mapping[int, ExecutionFact],
) -> List[OperationEffort]:
    """One item per input operation; saved seed decomposition stays immutable.

    ``seed_op_ids`` are the run's hard-floor seeds (``SeedPreparation.seed_results``) and ``retention_source_by_op_id``
    its typed retention source map (``SeedPreparation.retention_source_by_op_id``): ordinary retained seeds and completed
    operations keep their saved decomposition (``saved_efforts``, the previous official version's items
    ``saved_seed_efforts`` read for every one of them; a not-scheduled operation has none); WIP continuations record
    ``RETAINED / retained_in_execution`` with ``None`` slot quantity and ``None`` run standard work so full-order
    standards stay separate and graph durations fall back to the continuation tail; paused remainders enter
    ``operations_to_schedule`` as ``NEW_SCHEDULE`` with their remaining quantity (``slot_quantity``).
    """
    slots = {op.id for op in operations_to_schedule}
    result = []
    for op in operations:
        projection = execution_projections[op.id]
        role = _role(op, slots, seed_op_ids, projection)
        if (
            role == OperationRequirementRole.RETAINED.value
            and retention_source_by_op_id[op.id] == RetentionSource.WIP_CONTINUATION
        ):
            result.append(
                continuation_operation_effort(
                    op,
                    target_quantity=projection.target_quantity,
                    quantity_basis=projection.target_basis,
                    remaining_quantity=projection.remaining_quantity,
                )
            )
            continue
        if role != OperationRequirementRole.NEW_SCHEDULE.value:
            saved = None if role == OperationRequirementRole.NOT_SCHEDULED.value else saved_efforts[op.id]
            result.append(_seed_effort(op, role, saved, projection))
            continue
        # 排槽工序来自本次输入构建：所属批次必在本次批次里，来源只会是自制或外协。
        basis, quantity = target_quantity(op.piece_id, batches[op.batch_id].quantity)
        remaining = projection.remaining_quantity
        if op.source == SourceType.INTERNAL.value:
            effort = internal_operation_effort(
                op,
                target_quantity=quantity,
                quantity_basis=basis,
                remaining_quantity=remaining,
                slot_quantity=_paused_slot_quantity(op, execution_facts),
                execution_target_quantity=projection.target_quantity,
                execution_quantity_basis=projection.target_basis,
            )
        else:
            effort = external_operation_effort(
                op,
                target_quantity=quantity,
                quantity_basis=basis,
                remaining_quantity=remaining,
                external_context=external_contexts[op.id],
                execution_target_quantity=projection.target_quantity,
                execution_quantity_basis=projection.target_basis,
            )
        result.append(effort)
    return result


def saved_seed_efforts(
    facts,
    op_ids: Sequence[int],
    *,
    baseline_version: int,
    execution_facts: Mapping[int, ExecutionFact],
) -> Dict[int, Optional[Mapping[str, Any]]]:
    """``op_ids`` 各道在上一版正式计算来源里的账项，原样不做换算：上一版是这次排产的正式基准 ``baseline_version``，它的
    在用底盘就是 ``execution_facts`` 的范围（``execution_facts_for_plan_rows``），所以只读这一版的需求账一次，底盘里没有
    这道工序时不读。这版没有需求账、账里没有这道或这道不在底盘里时为 None。"""
    result: Dict[int, Optional[Mapping[str, Any]]] = dict.fromkeys(op_ids)
    eligible = [op_id for op_id in op_ids if op_id in execution_facts]
    if eligible:
        documents = facts.saved_history_documents(baseline_version)
        source = None if documents is None else documents.operation_effort
        if source is not None:
            refs = facts.operation_refs
            for op_id in eligible:
                result[op_id] = source.get(refs[op_id])
    return result


class ResultEfforts:
    """一次排产出卡后的工时账：``base`` 是硬底账（每道所选工序一项，按 ``operations`` 原序）；保留某组底盘工序的卡
    （``for_fills``）只把这些工序换成保留项（``RETAINED``，读上一版正式计算来源），其余项与硬底账同一份。同一组底盘
    工序的卡共用同一份账，不保留底盘的卡就是硬底账本身。"""

    def __init__(self, base: Tuple[OperationEffort, ...], retained: Mapping[int, OperationEffort]) -> None:
        self.base = base
        self._retained = retained
        self._by_fills: Dict[FrozenSet[int], Tuple[OperationEffort, ...]] = {}

    def for_fills(self, fills: FrozenSet[int]) -> Tuple[OperationEffort, ...]:
        if not fills:
            return self.base
        efforts = self._by_fills.get(fills)
        if efforts is None:
            retained = self._retained
            efforts = self._by_fills[fills] = tuple(
                retained[effort.op_id] if effort.op_id in fills else effort for effort in self.base
            )
        return efforts


def prepare_result_efforts(business: PreparedBusinessInput, *, fill_sets: Iterable[FrozenSet[int]]) -> ResultEfforts:
    """``business`` 的硬底账与 ``fill_sets``（各张有效卡保留的底盘工序集合）里每道工序的保留项，各建一次。上一版正式
    计算来源（``business.baseline_version`` 这一版）只读一次：硬底种子（在制续占除外）、各卡底盘工序与已结案工序。底盘
    工序是硬底待排里非暂停的老工序（``select_baseline_fill_op_ids``），保留它们只换它们自己的项。"""
    facts, seeds, guard = business.facts, business.seeds, business.execution_guard
    fills: FrozenSet[int] = frozenset().union(*fill_sets)
    projections = {op.id: business.execution_projections[facts.operation_refs[op.id]] for op in business.operations}
    saved = saved_seed_efforts(
        facts,
        (
            *(
                seed["op_id"]
                for seed in seeds.seed_results
                if seeds.retention_source_by_op_id[seed["op_id"]] != RetentionSource.WIP_CONTINUATION
            ),
            *fills,
            *business.closed_out_op_ids,
        ),
        baseline_version=business.baseline_version,
        execution_facts=guard.execution_facts,
    )
    base = tuple(
        build_operation_efforts(
            operations=business.operations,
            batches=business.batches,
            operations_to_schedule=seeds.to_schedule,
            seed_op_ids=frozenset(seed["op_id"] for seed in seeds.seed_results),
            retention_source_by_op_id=seeds.retention_source_by_op_id,
            execution_projections=projections,
            saved_efforts=saved,
            external_contexts=business.external_contexts,
            execution_facts=guard.execution_facts,
        )
    )
    retained_role = OperationRequirementRole.RETAINED.value
    retained = {
        op.id: _seed_effort(op, retained_role, saved[op.id], projections[op.id])
        for op in business.operations
        if op.id in fills
    }
    return ResultEfforts(base, retained)
