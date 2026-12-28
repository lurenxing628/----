"""Internal candidate computation dataclasses, typed directly against ``PreparedBusinessInput``."""

from dataclasses import dataclass
from typing import Any, Dict, FrozenSet, Optional, Tuple

from core.models.schedule_arrangement import ValidatedSchedulePayload
from core.models.workbench_run_effort import OperationEffort

from .input import PreparedBusinessInput


@dataclass(frozen=True)
class ComputedCandidate:
    """一张有效卡发布成的候选：``key`` 是本轮候选身份（候选表 ``candidate_key`` 列，选择结果按它指向候选），``artifact`` 是
    除安排行之外的全部存储工件，``payload`` 是本卡已核验的安排（标准序：本卡固定安排在前，求解新排的按派工序在后），
    ``business`` 是本卡的业务准备（底盘保留派生出的种子与保留来源），``operation_efforts`` 是本卡的工时账（每道所选工序
    一项，保留同一组底盘工序的卡共用同一份，``input_effort.ResultEfforts``）。"""

    key: str
    sequence: int
    strategy_role: Optional[str]
    label: str
    artifact: Dict[str, Any]
    payload: ValidatedSchedulePayload
    business: PreparedBusinessInput
    operation_efforts: Tuple[OperationEffort, ...]


@dataclass(frozen=True)
class CandidateRunComputation:
    """一次排产计算的定型结果：有效候选按出卡序；``selection`` 按候选 ``key`` 指向候选（落库时换成永久编号）；
    ``process`` 是保存的共同优化过程，评分范围成员仍是工序编号与批次号（落库时换成永久编号）。"""

    candidates: Tuple[ComputedCandidate, ...]
    selection: Dict[str, Any]
    process: Dict[str, Any]
    state: str
    original_infeasible_batch_refs: FrozenSet[str]
