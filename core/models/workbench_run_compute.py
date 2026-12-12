"""Internal candidate computation artifacts, never a persisted RunResult.

模型层声明计算与持久化结果所需的结构性契约（Protocol）与具名结果数据类：
服务层的 PreparedBusinessInput 满足该协议。
"""

from dataclasses import dataclass
from typing import Any, Collection, Dict, FrozenSet, List, Mapping, Optional, Protocol, Tuple, Union

from core.models.workbench_run_receipt import FailedReceipt, PersistedReceipt


class _FrozenSeeds(Protocol):
    @property
    def retention_source_by_op_id(self) -> Mapping[int, Any]: ...

    @property
    def seed_results(self) -> Collection[Mapping[str, Any]]: ...


class FrozenScopeInput(Protocol):
    """持久化候选任务和分析依据所需的冻结范围、区间来源与运行工时事实。"""

    @property
    def settings(self) -> Mapping[str, Any]: ...

    @property
    def facts(self) -> Any: ...

    @property
    def batches(self) -> Mapping[str, Any]: ...

    @property
    def operations(self) -> Collection[Any]: ...

    @property
    def dispositions(self) -> Collection[Mapping[str, Any]]: ...

    @property
    def topology(self) -> Any: ...

    @property
    def execution_guard(self) -> Any: ...

    @property
    def start(self) -> Any: ...

    @property
    def end_date(self) -> Any: ...

    @property
    def closed_out_op_ids(self) -> FrozenSet[int]: ...

    @property
    def seeds(self) -> _FrozenSeeds: ...

    @property
    def basis_kind_by_op_id(self) -> Mapping[int, str]: ...

    @property
    def operation_efforts(self) -> Collection[Any]: ...


@dataclass(frozen=True)
class CandidateRunComputation:
    candidate_comparison: Any
    result_summary_obj: Dict[str, Any]
    candidate_outcomes: Dict[str, Any]
    state: str
    candidate_inputs: Mapping[str, FrozenScopeInput]
    original_infeasible_batch_refs: FrozenSet[str]


@dataclass(frozen=True)
class PreparedRunResult:
    """The computation's identities, serializable result, immutable read models and history digests.

    ``result`` is the receipt as stored; ``result_body`` is that same receipt before encoding, for readers in
    the completion transaction.
    """

    candidates: List[Dict[str, Any]]
    result: Dict[str, Any]
    result_body: PersistedReceipt
    read_models: Dict[str, Any]
    entry_digests: Tuple[Dict[str, Any], Optional[str], Optional[str]]


@dataclass(frozen=True)
class RejectedRunResult:
    """确定性业务拒绝结果：求解流程正常结束但无可用候选，经 FailedReceipt 持久化 failed 并记 INFO。"""

    result_body: FailedReceipt
    entry_digests: Tuple[Dict[str, Any], Optional[str], Optional[str]]


ArchivedRunOutcome = Union[PreparedRunResult, RejectedRunResult]


class CandidateRunInputError(ValueError):
    def __init__(self, reason: str, message: str, *, issues):
        super().__init__(message)
        self.code = reason
        self.reason = reason
        self.issues = list(issues)
