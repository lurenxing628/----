from __future__ import annotations

from typing import Any, List, Mapping, Optional, cast

from core.algorithm_contracts.types import OpForScheduleAlgo
from core.algorithm_contracts.value_domains import INTERNAL, MERGED
from core.models.batch_operation import BatchOperation


def algo_operation(op: BatchOperation, group: Optional[Mapping[str, Any]]) -> OpForScheduleAlgo:
    """一道批次工序作为算法工序：排产输入与工作台复核（试调估算、保留安排预检）共用这一个投影。

    ``group`` 是外协工序已核对过的冻结分组事实（批次外协周期记录的分组列：永久 ``group_ref``、``merge_mode``、
    ``total_days``），自制工序与未分组外协传 ``None``。合并外协只用整组周期，其余外协只用本序周期；外协没有本厂工时。
    自制工时原值透传，``cast`` 只做静态收窄：排产输入的空值由读取边界 ``run_input_rows.operation_model`` 拦截，工作台复核
    在调用前自行核对。BatchOperations 表约束已保证编号、非空白名称与 internal/external 来源值域；未绑工种外协行的
    op_type_id 在表中可为 NULL，转 "" 以满足 OpForScheduleAlgo.op_type_id: str 契约（待排自制行已由预检证非空）。
    """
    internal = op.source == INTERNAL
    group_ref, merge_mode, total_days = (
        (None, None, None) if group is None else (group["group_ref"], group["merge_mode"], group["total_days"])
    )
    merged = merge_mode == MERGED
    return OpForScheduleAlgo(
        id=op.id,
        op_code=op.op_code,
        batch_id=op.batch_id,
        piece_id=op.piece_id,
        seq=op.seq,
        op_type_id="" if op.op_type_id is None else op.op_type_id,
        op_type_name=op.op_type_name,
        source=op.source,
        machine_id=op.machine_id,
        operator_id=op.operator_id,
        supplier_id=op.supplier_id,
        setup_hours=cast(float, op.setup_hours) if internal else 0.0,
        unit_hours=cast(float, op.unit_hours) if internal else 0.0,
        ext_days=None if internal or merged else op.ext_days,
        ext_group_id=group_ref,
        ext_merge_mode=merge_mode,
        ext_group_total_days=total_days if merged else None,
    )


def build_algo_operations(
    reschedulable_operations: List[BatchOperation],
    *,
    external_contexts: Mapping[int, Mapping[str, Any]],
) -> List[OpForScheduleAlgo]:
    """
    把已收口的可重排工序（BatchOperation）转换为算法输入。

    约定：
    - 可重排范围由工作台输入准备的处置记录统一确定；
    - 本层只消费调用方传入的 `reschedulable_operations`，不再自行扩散状态语义；
    - 外协工序的冻结周期记录由输入准备阶段一次核对后经 `external_contexts` 传入，本层不回库；
    - 外协周期已在上游定下：可重排工序没设周期由排产检查拦下（`external_days_missing`），已开工保留的工序所在批次
      进正式计划后不能再改工序，周期就是当时核对过的值；合并组的整组周期由模板外协组表约束保证已填，冻结时原样复制。
    """
    algo_ops: List[OpForScheduleAlgo] = []
    for op in reschedulable_operations:
        group = None
        if op.source != INTERNAL:
            context = external_contexts[op.id]
            # 未分组的冻结记录分组列全为空（冻结时一并置空）。
            group = None if context["group_id"] is None else context
        algo_ops.append(algo_operation(op, group))
    return algo_ops
