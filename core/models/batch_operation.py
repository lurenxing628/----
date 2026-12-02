from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass
class BatchOperation:
    """批次工序存储行模型（对齐 v52 BatchOperations 表约束）；候选排产入口经 run_input_rows.operation_model 拦截缺自制工时后构造，已落库行复核经 stored_algo_inputs.stored_batch_operation 按原值构造。"""

    id: int
    op_code: str
    batch_id: str
    piece_id: Optional[str]
    seq: int
    op_type_id: Optional[str]
    op_type_name: str
    source: str  # internal/external
    machine_id: Optional[str]
    operator_id: Optional[str]
    supplier_id: Optional[str]
    setup_hours: Optional[float]
    unit_hours: Optional[float]
    ext_days: Optional[float]
    created_at: Optional[str]
