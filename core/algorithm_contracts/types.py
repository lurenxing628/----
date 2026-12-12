from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional

from .value_domains import INTERNAL


@dataclass
class OpForScheduleAlgo:
    """算法输入工序：排产输入构建一次生成规范值，算法与优化器直接读字段。"""

    id: int
    op_code: str
    batch_id: str
    piece_id: Optional[str]
    seq: int
    op_type_id: str
    op_type_name: str
    source: str
    machine_id: Optional[str]
    operator_id: Optional[str]
    supplier_id: Optional[str]
    setup_hours: float
    unit_hours: float
    ext_days: Optional[float]
    # 外部组信息（来自 PartOperations + ExternalGroups）
    ext_group_id: Optional[str]
    ext_merge_mode: Optional[str]
    ext_group_total_days: Optional[float]

    # 物料到齐当天 0 点；排产输入构建时由规范日期解析一次（workbench/run/input.py）。
    material_ready_date: Optional[datetime] = None
    # 暂停让机工序的最早可重排时刻（max(暂停时刻, 最后历史段结束)）；其余工序为 None。
    execution_release_at: Optional[datetime] = None
    # 沿工艺关系（普通链、分件图或混排）可达的异组固定前道的最晚有效完工；None 表示无固定前道放行下界。
    fixed_release_at: Optional[datetime] = None
    # 沿工艺关系可达的异组固定后道（保留种子，或已开工未入种子工序的首次实际开工）的最早有效首开
    # （合法排程须满足 end_time <= fixed_finish_by）；None 表示无上限。
    fixed_finish_by: Optional[datetime] = None


@dataclass
class ScheduleResult:
    """单道工序排程结果（供落库与追溯使用）。"""

    op_id: int  # BatchOperations.id
    op_code: str
    batch_id: str
    seq: int
    machine_id: Optional[str]
    operator_id: Optional[str]
    start_time: datetime
    end_time: datetime
    source: str = INTERNAL  # internal/external
    op_type_name: Optional[str] = None
    seed_source: Optional[str] = None
    state_revision: Optional[str] = None
    op_type_id: Optional[str] = None


@dataclass
class ScheduleSummary:
    """排程摘要（供留痕与页面提示使用）。"""

    success: bool
    total_ops: int
    scheduled_ops: int
    failed_ops: int
    warnings: List[str]
    errors: List[str]
    duration_seconds: float
    failure_details: List[Dict[str, Any]] = field(default_factory=list)
