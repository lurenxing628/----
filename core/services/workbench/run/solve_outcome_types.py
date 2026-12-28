"""排产求解响应（CMD_SOLVE 终帧）解码后的宿主强类型：全部是永久键、宿主时刻与宽整数还原后的值，下游只读这些类型
（解码见 ``solve_outcome``）。"""

from __future__ import annotations

from datetime import datetime
from typing import NamedTuple, Optional, Tuple, Union


class SolveResult(NamedTuple):
    """本卡新排出的一道待排工序（不含种子与底盘保留）；外协行没有设备人员。"""

    op_id: int
    machine_id: Optional[str]
    operator_id: Optional[str]
    start: datetime
    end: datetime


class SolveFailure(NamedTuple):
    """一条解码失败：``source_op_id`` 是触发本条连带失败的失败工序。"""

    op_id: int
    code: str
    estimated_end: Optional[datetime]
    source_op_id: Optional[int]


class SolvePreExclusion(NamedTuple):
    """求解前日历可达证明隔离的一道工序：``deadline`` 是可达固定后道的闭截止，``root_op_id`` 是首个被隔离的前道。"""

    op_id: int
    code: str
    estimated_end: Optional[datetime]
    deadline: Optional[datetime]
    root_op_id: Optional[int]


class SolveRejection(NamedTuple):
    """发布拒绝：零工时拒绝的 ``op_id`` 是排成零时长点却有原定额的工序；前道受固定后继阻断时 ``op_id`` 是未排入的待排前道，
    ``successor_*`` 是它可达的固定后继及其有效开工与依据；空方案其余字段都是 None。"""

    code: str
    op_id: Optional[int]
    successor_op_id: Optional[int]
    successor_start: Optional[datetime]
    successor_basis: Optional[str]


class SolveRushBatch(NamedTuple):
    """B 卡急单交付未达标的批次；``unknown`` 是本批交付无从判定（含待料未排工序）。"""

    batch_id: str
    unknown: bool


class SolveOrigin(NamedTuple):
    """产出本卡安排的那一次解码的来源：目标名、阶段码、排序策略选择值、派工方式与派工规则令牌（批次序为 None）。"""

    search_objective: str
    phase: str
    strategy: str
    dispatch_mode: str
    dispatch_rule: Optional[str]


class SolveMetrics(NamedTuple):
    """6 项精确比较标量：时长与拖期是整数微秒（加权拖期按优先级权重 3/2/1 计）。"""

    failed_ops: int
    overdue_count: int
    total_tardiness_us: int
    weighted_tardiness_us: int
    makespan_us: int
    changeover_count: int


class SolveResourceFacts(NamedTuple):
    """7 项内部资源事实：只计本卡新排的正长自制结果、自制种子正长实际分段与本卡结果工序的范围外历史段。"""

    makespan_internal_us: int
    machine_used_count: int
    operator_used_count: int
    operator_used_capacity_total: int
    machine_busy_us_total: int
    operator_busy_us_total: int
    operator_effective_busy_us_total: int


class SolvePlan(NamedTuple):
    """有效卡的安排（复用卡共享同一份）。``fill_op_ids`` 是本卡相对硬底新增保留的底盘原安排工序（按协议顺序），
    ``scope_index`` 是 ``SolveOutcome.scopes`` 的下标。"""

    first_found_seq: int
    origin: SolveOrigin
    metrics: SolveMetrics
    resources: SolveResourceFacts
    scope_index: int
    fill_op_ids: Tuple[int, ...]
    results: Tuple[SolveResult, ...]
    failures: Tuple[SolveFailure, ...]
    pre_exclusions: Tuple[SolvePreExclusion, ...]


class SolveCard(NamedTuple):
    """一张卡：``plan`` 为 None 即发布被拒（没有拒绝行的被拒卡是本卡不可用），``rush_batches`` 是本卡专属急单未达标批次，
    三类诊断照带（有效卡共享 ``plan`` 的失败与预隔离诊断）。``reused_from`` 是本卡直接复用其安排的卡角色。"""

    role: Optional[str]
    reused_from: Optional[str]
    cut_status: Optional[str]
    plan: Optional[SolvePlan]
    rush_batches: Tuple[SolveRushBatch, ...]
    failures: Tuple[SolveFailure, ...]
    pre_exclusions: Tuple[SolvePreExclusion, ...]
    rejection: Optional[SolveRejection]


class SolveStageSpan(NamedTuple):
    """方向内一个搜索阶段：[first_seq, last_seq] 是解码序号范围。"""

    phase: str
    first_seq: int
    last_seq: int
    decodes: int
    improvements: int


class SolveProcessPoint(NamedTuple):
    """方向内一个在任最优变化点：``scope_index`` 是 ``SolveOutcome.scopes`` 的下标；``score`` 是本方向评分分量的精确整数
    （未安排工序数在前，再按主目标指标序；时长类是微秒），分量未知时只有未安排工序数。"""

    seq: int
    phase: str
    search_objective: str
    scope_index: int
    flags: Tuple[str, ...]
    score: Tuple[int, ...]


class SolveDirection(NamedTuple):
    """一个搜索方向：``winner_card_index`` 是 ``SolveOutcome.cards`` 的下标，没有赢家时 ``winner_reason_code`` 说明原因。"""

    objective: str
    status: str
    allotted_decodes: int
    consumed_decodes: int
    first_improvement_seq: Optional[int]
    last_improvement_seq: Optional[int]
    winner_card_index: Optional[int]
    winner_reason_code: Optional[str]
    event_total_count: int
    stages: Tuple[SolveStageSpan, ...]
    points: Tuple[SolveProcessPoint, ...]


class SolveScope(NamedTuple):
    """一个评分范围：已排工序与已排齐批次（各升序）。"""

    objective_scope: str
    components_known: bool
    is_complete: bool
    op_ids: Tuple[int, ...]
    batch_ids: Tuple[str, ...]


class SolveSeedIssue(NamedTuple):
    """A 卡一条 S0（种子判定）问题（``SolveResponse.held_issues`` 的一行）：底盘候选 ``op_id`` 的原安排按与预检种子判定
    同一条判定链判出的种子判定码 ``code``（``PF_SEED_*``）与判定事实，原样交与预检共用的复原函数
    （``retained_seed_validation.held_problem``）写成公开问题：``gaps``（资质缺口位集）、``pred_basis``（``PfFinishBasis``）、
    ``at_us`` 与 ``until_us``（本地时刻微秒）是协议原值，各判定码读哪几项由复原函数定（停机冲突读停机起止，零工时冲突读
    可开工时刻，前道完工冲突读前道完工下界与依据）；``related_op_id`` 是前道完工冲突的前道，其余判定码为 None。"""

    op_id: int
    code: int
    gaps: int
    related_op_id: Optional[int]
    pred_basis: int
    at_us: int
    until_us: int


class SolveHeldConflict(NamedTuple):
    """A 卡一条 S1～S5 问题（执行实占重叠、资源可用时刻不明、硬底占用冲突、硬底端点冲突与集合容量超限）：``code`` 是
    公开问题码；执行实占重叠与集合容量超限另带冲突的 ``resource``（是否人员, 永久键）与区间 [``at_us``, ``until_us``)
    （本地时刻微秒，写文案时才换成时刻），其余问题这三项为 None。"""

    op_id: int
    code: str
    resource: Optional[Tuple[bool, str]]
    at_us: Optional[int]
    until_us: Optional[int]


class SolveOutcome(NamedTuple):
    """一次求解的宿主定型结果：``selected_card_index`` 是推荐卡（``cards`` 的下标）；``fill_issues`` 是 A 卡底盘原安排可行性
    问题，按协议先 S0、再 S1、最后 S2～S5（含集合容量超限 ``locked_capacity_exceeded``）；预算、消耗与复用都是逻辑解码数；
    ``first_complete_seq`` 是首个完整解的解码序号；``elapsed_us`` 是终帧观测的整次用时。"""

    cards: Tuple[SolveCard, ...]
    selected_card_index: Optional[int]
    directions: Tuple[SolveDirection, ...]
    scopes: Tuple[SolveScope, ...]
    fill_issues: Tuple[Union[SolveSeedIssue, SolveHeldConflict], ...]
    budget_decodes: int
    consumed_decodes: int
    reused_decodes: int
    stop_reason: str
    first_complete_seq: Optional[int]
    elapsed_us: int
