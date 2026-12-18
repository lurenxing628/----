"""Internal candidate computation artifacts, never a persisted RunResult.

模型层声明计算与持久化结果所需的结构性契约（Protocol）与具名结果数据类：
服务层的 PreparedBusinessInput 满足该协议。
"""

from dataclasses import dataclass
from datetime import datetime
from typing import (
    AbstractSet,
    Any,
    Collection,
    Dict,
    FrozenSet,
    List,
    Mapping,
    NamedTuple,
    NoReturn,
    Optional,
    Protocol,
    Tuple,
)

from core.models.schedule_arrangement import ValidatedSchedulePayload
from core.models.workbench_preflight import issue
from core.models.workbench_run_effort import OperationEffort
from core.models.workbench_run_receipt import PersistedReceipt


class _FixedBounds(Protocol):
    def fixed_window(self, op_id: int, *, group: Any) -> Tuple[Optional[datetime], Optional[datetime]]: ...


class _FrozenSeeds(Protocol):
    @property
    def retention_source_by_op_id(self) -> Mapping[int, Any]: ...

    @property
    def seed_results(self) -> Collection[Mapping[str, Any]]: ...


class FrozenScopeInput(Protocol):
    """持久化候选任务和分析依据所需的冻结范围与区间来源。"""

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
    def closed_out_op_ids(self) -> FrozenSet[int]: ...

    @property
    def allowed_op_ids(self) -> AbstractSet[int]: ...

    @property
    def seeds(self) -> _FrozenSeeds: ...

    @property
    def basis_kind_by_op_id(self) -> Mapping[int, str]: ...

    @property
    def fixed_bounds(self) -> _FixedBounds: ...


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
    business: FrozenScopeInput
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


class EntryDigests(NamedTuple):
    """A history entry's objective, already encoded (``canonical_json``), and its two condition digests, computed with
    no transaction open so the entry's write encodes nothing (``history_entries.writer``)."""

    objective_json: str
    static_digest: Optional[str]
    cal_7d_digest: Optional[str]


@dataclass(frozen=True)
class PreparedRunResult:
    """The computation's identities, serializable rows, immutable read models and history digests.

    ``result_body`` is the receipt, encoded with the run's finish time together with its history entry
    (``terminal.prepare_run_terminal``); ``encoded_impacts`` are the run's plan impact rows, encoded before the
    completion transaction (``workbench_plan_impacts_repo.encode_impact_rows``).
    """

    candidates: List[Dict[str, Any]]
    result_body: PersistedReceipt
    read_models: Dict[str, Any]
    entry_digests: EntryDigests
    encoded_impacts: Tuple[Tuple[Any, ...], ...]


class CandidateRunInputError(ValueError):
    def __init__(self, reason: str, message: str, *, issues):
        super().__init__(message)
        self.code = reason
        self.reason = reason
        self.issues = list(issues)


def fail(reason, message, **context) -> NoReturn:
    raise CandidateRunInputError(reason, message, issues=[issue(reason, message, **context)])
