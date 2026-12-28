"""排产求解响应（CMD_SOLVE 终帧）的宿主解码：在解码边界一次定型为宿主强类型。

线上下标按编码交出的身份目录（``SolveDirectory``）换成永久键（工序编号、批次号、设备号、人员号），线上时刻换成本地时刻，
拖期等 Hi·2^64 + Lo 的宽整数还原成整数微秒，线上枚举按本模块的码表（线上枚举 ↔ 宿主码的唯一一份）换成宿主码；下游只读
这些类型，不再碰线上下标、Hi/Lo 与线上枚举。各卡子表按卡头计数顺序连续切开（协议由 Go 侧与 wiregen 保证，这里不复核）。

卡的形态：有效卡指向去重后的安排（``SolvePlan``：首次发现序号、来源、6 项比较标量、7 项内部资源事实、
共享评分范围下标、底盘保留、结果行、失败与预隔离诊断），复用卡直接共享源 ``SolvePlan``；急单未达标批次归属各自
``SolveCard``。被拒卡没有安排（协议上它零底盘、零急单、零结果行、零资源事实），只带失败、预隔离与发布拒绝三类诊断；
协议流中失败与预隔离先按全部 ``SolvePlans`` 顺序铺满，再按全部 ``SolveCardRejections`` 顺序铺满。类型定义在
``solve_outcome_types``。
"""

from __future__ import annotations

from datetime import datetime
from itertools import islice
from typing import Iterator, Optional, Sequence, Tuple

from core.infrastructure import wire_codec
from core.infrastructure.solve_host import SOLVE_STAGE_CODES
from core.models.enums import ObjectiveScope, RunCandidateStrategyRole
from core.models.scheduler_public_errors import (
    CALENDAR_NO_WORKING_TIME,
    FIXED_SUCCESSOR_DEADLINE_EXCEEDED,
    SCHEDULE_WINDOW_EXCEEDED,
)
from core.services.workbench.facts.zero_duration import POINT_DURATION_NONZERO
from core.services.workbench.run.baseline_retention_seeds import BASELINE_FILL_SEED_SOURCE
from core.shared.local_datetime import us_to_datetime

from .solve_outcome_types import (
    SolveCard,
    SolveDirection,
    SolveFailure,
    SolveHeldConflict,
    SolveMetrics,
    SolveOrigin,
    SolveOutcome,
    SolvePlan,
    SolvePreExclusion,
    SolveProcessPoint,
    SolveRejection,
    SolveResourceFacts,
    SolveResult,
    SolveRushBatch,
    SolveScope,
    SolveSeedIssue,
    SolveStageSpan,
)
from .solve_wire import DISPATCH_MODE_CODES, DISPATCH_RULE_CODES, OBJECTIVE_CODES, SORT_STRATEGY_CODES, SolveDirectory

# ---------------------------------------------------------------------------------------------------------------------
# 线上枚举 → 宿主码

#: 卡角色：有底盘时三张策略卡各是 ``RunCandidateStrategyRole`` 的值，无底盘的业务代表卡没有角色。
_CARD_ROLES = {
    wire_codec.SOLVE_CARD_BUSINESS_REPRESENTATIVE: None,
    wire_codec.SOLVE_CARD_INSERT_ONLY: RunCandidateStrategyRole.INSERT_ONLY.value,
    wire_codec.SOLVE_CARD_RUSH_MINIMAL_SHIFT: RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value,
    wire_codec.SOLVE_CARD_GLOBAL_REOPTIMIZE: RunCandidateStrategyRole.GLOBAL_REOPTIMIZE.value,
}
#: B 卡的切点状态（7 态）；其余卡没有切点状态。
_CUT_STATUSES = {
    wire_codec.SOLVE_CUT_NONE: None,
    wire_codec.SOLVE_CUT_UNAVAILABLE: "unavailable",
    wire_codec.SOLVE_CUT_NO_RUSH_REUSED_INSERT_ONLY: "no_rush_reused_insert_only",
    wire_codec.SOLVE_CUT_REUSED_INSERT_ONLY: "reused_insert_only",
    wire_codec.SOLVE_CUT_ALL_RELEASED_UNMET: "all_released_unmet",
    wire_codec.SOLVE_CUT_NO_RUSH_RECOMPUTED: "no_rush_recomputed",
    wire_codec.SOLVE_CUT_RELAXED_FEASIBLE: "relaxed_feasible",
    wire_codec.SOLVE_CUT_LATEST_FEASIBLE: "latest_feasible",
}
#: 评分覆盖的范围。
_OBJECTIVE_SCOPES = {
    wire_codec.SOLVE_COMPLETE: ObjectiveScope.ALL.value,
    wire_codec.SOLVE_PARTIAL_KNOWN: ObjectiveScope.COMPLETED.value,
    wire_codec.SOLVE_PARTIAL_UNKNOWN: ObjectiveScope.UNKNOWN.value,
}
#: 解码失败码。
_FAILURE_CODES = {
    wire_codec.SOLVE_FAIL_SCHEDULE_WINDOW_EXCEEDED: SCHEDULE_WINDOW_EXCEEDED,
    wire_codec.SOLVE_FAIL_FIXED_SUCCESSOR_DEADLINE: FIXED_SUCCESSOR_DEADLINE_EXCEEDED,
    wire_codec.SOLVE_FAIL_CALENDAR_NO_WORKING_TIME: CALENDAR_NO_WORKING_TIME,
    wire_codec.SOLVE_FAIL_AUTO_ASSIGN_WINDOW_BLOCKED: "auto_assign_window_blocked",
    wire_codec.SOLVE_FAIL_SKIPPED_AFTER_BATCH_FAILURE: "skipped_after_batch_failure",
    wire_codec.SOLVE_FAIL_GRAPH_BLOCKED_AFTER_FAILURE: "graph_blocked_after_failure",
    wire_codec.SOLVE_FAIL_GRAPH_FIXED_SUCCESSOR_ORDER_CONFLICT: "graph_fixed_successor_order_conflict",
}
#: 求解前日历可达证明的隔离码。
_PRE_EXCLUSION_CODES = {
    wire_codec.SOLVE_PRE_EXCLUDE_CALENDAR_NO_WORKING_TIME: CALENDAR_NO_WORKING_TIME,
    wire_codec.SOLVE_PRE_EXCLUDE_FIXED_SUCCESSOR_DEADLINE: FIXED_SUCCESSOR_DEADLINE_EXCEEDED,
    wire_codec.SOLVE_PRE_EXCLUDE_PREDECESSOR_EXCLUDED: "predecessor_excluded",
}
#: 发布拒绝码。空方案取空方案拒绝的基础码，公开主因由宿主按本卡失败明细再分（``no_actionable_schedule_rejection``）。
_REJECTION_CODES = {
    wire_codec.SOLVE_REJECT_EMPTY_PLAN: "no_actionable_schedule_rows",
    wire_codec.SOLVE_REJECT_POINT_DURATION_NONZERO: POINT_DURATION_NONZERO,
    wire_codec.SOLVE_REJECT_PRED_BLOCKED_BY_FIXED: "candidate_predecessor_blocked_by_fixed_successor",
}
#: 固定后继的开工依据（同固定拓扑的 basis：实际开工或保留种子来源）；求解响应里不出现暂停依据。
_FIXED_BASES = {
    wire_codec.FIXED_BASIS_ACTUAL: "actual",
    wire_codec.FIXED_BASIS_MERGED_EXTERNAL_GROUP: "merged_execution_group",
    wire_codec.FIXED_BASIS_BATCH_PINNED: "batch_pinned",
    wire_codec.FIXED_BASIS_HOLD_WINDOW: "freeze_window",
    wire_codec.FIXED_BASIS_BASELINE_FILL: BASELINE_FILL_SEED_SOURCE,
}
#: A 卡 S1～S5 问题码 → 公开问题码；S4 的前后顺序冲突与 S0 的前道完工冲突同一个公开码。
_HELD_CONFLICT_CODES = {
    wire_codec.SOLVE_FILL_EXECUTION_OVERLAP: "locked_execution_resource_overlap",
    wire_codec.SOLVE_FILL_RESOURCE_INTERVAL_UNKNOWN: "execution_resource_interval_unknown",
    wire_codec.SOLVE_FILL_HARD_SEED_OVERLAP: "locked_resource_overlap",
    wire_codec.SOLVE_FILL_PREDECESSOR_ORDER: "locked_predecessor_finish_conflict",
    wire_codec.SOLVE_FILL_CAPACITY_EXCEEDED: "locked_capacity_exceeded",
}
_WINNER_REASONS = {
    wire_codec.SOLVE_WINNER_CHOSEN: None,
    wire_codec.SOLVE_WINNER_SCORE_COMPONENTS_UNAVAILABLE: "score_components_unavailable",
    wire_codec.SOLVE_WINNER_PARTIAL_SCOPES_INCOMPARABLE: "partial_scopes_incomparable",
}
_DIRECTION_STATUSES = {
    wire_codec.SOLVE_DIR_SEARCHED: "searched",
    wire_codec.SOLVE_DIR_PAUSED_NO_GAIN: "paused_no_gain",
    wire_codec.SOLVE_DIR_NOT_APPLICABLE: "not_applicable",
}
_STOP_REASONS = {
    wire_codec.SOLVE_STOP_GREEDY_SINGLE_CONSTRUCTION: "greedy_single_construction",
    wire_codec.SOLVE_STOP_BUDGET_EXHAUSTED: "budget_exhausted",
    wire_codec.SOLVE_STOP_STAGNATED: "stagnated",
    wire_codec.SOLVE_STOP_SEARCH_EXHAUSTED: "search_exhausted",
}
#: 过程点标志位 → 标志名，按这个顺序列出。
_POINT_FLAGS = (
    (wire_codec.PROC_POINT_FIRST_VALID, "first_valid"),
    (wire_codec.PROC_POINT_FIRST_COMPLETE, "first_complete"),
    (wire_codec.PROC_POINT_STRICT_IMPROVEMENT, "strict_improvement"),
    (wire_codec.PROC_POINT_FINAL, "final"),
)
_OBJECTIVES = {code: name for name, code in OBJECTIVE_CODES.items()}
_STRATEGIES = {code: strategy.value for strategy, code in SORT_STRATEGY_CODES.items()}
_DISPATCH_MODES = {code: name for name, code in DISPATCH_MODE_CODES.items()}
_RULES = {code: name for name, code in DISPATCH_RULE_CODES.items()}


# ---------------------------------------------------------------------------------------------------------------------
# 解码


def _wide(hi: int, lo: int) -> int:
    return (hi << 64) | lo


def _optional_at(present: bool, us: int) -> Optional[datetime]:
    return us_to_datetime(us) if present else None


def _origin(plan: wire_codec.SolvePlanRow) -> SolveOrigin:
    """派工规则令牌是规则名；ATC 的 k = AtcKNum / AtcKDen 不是默认的 2 时写成 ``atc:k=<k>``。"""
    rule = None
    if plan.dispatch_mode == wire_codec.SOLVE_DISPATCH_SGS:
        rule = _RULES[plan.dispatch_rule]
        if rule == "atc":
            assert plan.atc_k_num > 0 and plan.atc_k_den > 0, (plan.atc_k_num, plan.atc_k_den)
            if plan.atc_k_num != 2 * plan.atc_k_den:
                rule = f"atc:k={plan.atc_k_num / plan.atc_k_den!r}"
    return SolveOrigin(
        _OBJECTIVES[plan.origin_objective],
        SOLVE_STAGE_CODES[plan.origin_stage],
        _STRATEGIES[plan.sort_strategy],
        _DISPATCH_MODES[plan.dispatch_mode],
        rule,
    )


def _rejection(row: wire_codec.SolveCardRejectionRow, op_ids: Sequence[int]) -> SolveRejection:
    code = row.code
    if code == wire_codec.SOLVE_REJECT_PRED_BLOCKED_BY_FIXED:
        return SolveRejection(
            _REJECTION_CODES[code],
            op_ids[row.op_idx],
            op_ids[row.succ_op_idx],
            us_to_datetime(row.succ_start_us),
            _FIXED_BASES[row.succ_basis],
        )
    if code == wire_codec.SOLVE_REJECT_POINT_DURATION_NONZERO:
        return SolveRejection(_REJECTION_CODES[code], op_ids[row.op_idx], None, None, None)
    return SolveRejection(_REJECTION_CODES[code], None, None, None, None)


def _held_issue(row: wire_codec.HeldIssueRow, directory: SolveDirectory) -> SolveSeedIssue:
    """A 卡 S0 问题：种子判定码原样交预检同一个复原函数；前道完工冲突的前道换成工序编号。"""
    related = directory.op_ids[row.related_op_idx] if row.code == wire_codec.PF_SEED_PREDECESSOR_FINISH else None
    return SolveSeedIssue(
        directory.fill_op_ids[row.held_idx], row.code, row.gaps, related, row.pred_basis, row.at_us, row.until_us
    )


def _fill_issue(row: wire_codec.SolveFillIssueRow, directory: SolveDirectory) -> SolveHeldConflict:
    code, op_id = row.code, directory.fill_op_ids[row.fill_idx]
    if code in (wire_codec.SOLVE_FILL_EXECUTION_OVERLAP, wire_codec.SOLVE_FILL_CAPACITY_EXCEEDED):
        resources = directory.operators if row.is_operator else directory.machines
        return SolveHeldConflict(
            op_id, _HELD_CONFLICT_CODES[code], (row.is_operator, resources[row.resource_idx]), row.at_us, row.until_us
        )
    return SolveHeldConflict(op_id, _HELD_CONFLICT_CODES[code], None, None, None)


def _decode_failures(
    failures: Iterator[wire_codec.SolveFailureRow], count: int, op_ids: Sequence[int]
) -> Tuple[SolveFailure, ...]:
    return tuple(
        SolveFailure(
            op_ids[row.op_idx],
            _FAILURE_CODES[row.code],
            _optional_at(row.has_estimated_end, row.estimated_end_us),
            op_ids[row.source_op_idx] if row.has_source_op else None,
        )
        for row in islice(failures, count)
    )


def _decode_pre_exclusions(
    pre_rows: Iterator[wire_codec.SolveCardPreExclusionRow], count: int, op_ids: Sequence[int]
) -> Tuple[SolvePreExclusion, ...]:
    return tuple(
        SolvePreExclusion(
            op_ids[row.op_idx],
            _PRE_EXCLUSION_CODES[row.code],
            _optional_at(row.has_estimated_end, row.estimated_end_us),
            _optional_at(row.has_deadline, row.deadline_us),
            op_ids[row.root_op_idx] if row.has_root_op else None,
        )
        for row in islice(pre_rows, count)
    )


def _plans(
    response: wire_codec.SolveResponse,
    directory: SolveDirectory,
    failures: Iterator[wire_codec.SolveFailureRow],
    pre_rows: Iterator[wire_codec.SolveCardPreExclusionRow],
) -> Tuple[SolvePlan, ...]:
    op_ids, machines, operators = directory.op_ids, directory.machines, directory.operators
    fills, results = iter(response.solve_card_fills), iter(response.solve_results)
    return tuple(
        SolvePlan(
            row.first_found_seq,
            _origin(row),
            SolveMetrics(
                row.failed_ops,
                row.overdue_count,
                _wide(row.total_tardiness_hi, row.total_tardiness_lo),
                _wide(row.weighted_tardiness_hi, row.weighted_tardiness_lo),
                row.makespan_us,
                row.changeover_count,
            ),
            SolveResourceFacts(
                row.makespan_internal_us,
                row.machine_used_count,
                row.operator_used_count,
                row.operator_used_capacity_total,
                row.machine_busy_us_total,
                row.operator_busy_us_total,
                row.operator_effective_busy_us_total,
            ),
            row.scope_idx,
            tuple(directory.fill_op_ids[item.fill_idx] for item in islice(fills, row.fill_count)),
            tuple(
                SolveResult(
                    op_ids[item.op_idx],
                    machines[item.machine_idx] if item.has_machine else None,
                    operators[item.operator_idx] if item.has_operator else None,
                    us_to_datetime(item.start_us),
                    us_to_datetime(item.end_us),
                )
                for item in islice(results, row.result_count)
            ),
            _decode_failures(failures, row.failure_count, op_ids),
            _decode_pre_exclusions(pre_rows, row.pre_excluded_count, op_ids),
        )
        for row in response.solve_plans
    )


def _cards(response: wire_codec.SolveResponse, directory: SolveDirectory) -> Tuple[SolveCard, ...]:
    op_ids = directory.op_ids
    failures, pre_rows = iter(response.solve_failures), iter(response.solve_card_pre_exclusions)
    plans = _plans(response, directory, failures, pre_rows)
    rushes, rejections = iter(response.solve_card_rush_batches), iter(response.solve_card_rejections)
    cards = []
    for card in response.solve_cards:
        card_rushes = tuple(
            SolveRushBatch(directory.batch_ids[row.batch_idx], row.unknown) for row in islice(rushes, card.rush_count)
        )
        if card.has_plan:
            plan: Optional[SolvePlan] = plans[card.plan_idx]
            card_failures, card_pre, rejection = plan.failures, plan.pre_exclusions, None
        elif card.has_rejection:
            plan = None
            rej_row = next(rejections)
            rejection = _rejection(rej_row, op_ids)
            card_failures = _decode_failures(failures, rej_row.failure_count, op_ids)
            card_pre = _decode_pre_exclusions(pre_rows, rej_row.pre_excluded_count, op_ids)
        else:
            plan, card_failures, card_pre, rejection = None, (), (), None
        cards.append(
            SolveCard(
                _CARD_ROLES[card.role],
                _CARD_ROLES[card.reused_from] if card.has_reused_from else None,
                _CUT_STATUSES[card.cut_status],
                plan,
                card_rushes,
                card_failures,
                card_pre,
                rejection,
            )
        )
    return tuple(cards)


def _directions(response: wire_codec.SolveResponse) -> Tuple[SolveDirection, ...]:
    stages, points, scores = iter(response.proc_stages), iter(response.proc_points), iter(response.proc_point_scores)
    directions = []
    for row in response.proc_directions:
        directions.append(
            SolveDirection(
                _OBJECTIVES[row.objective],
                _DIRECTION_STATUSES[row.status],
                row.allotted_decodes,
                row.consumed_decodes,
                row.first_improvement_seq if row.has_improvement else None,
                row.last_improvement_seq if row.has_improvement else None,
                row.winner_card_idx if row.has_winner else None,
                _WINNER_REASONS[row.winner_reason],
                row.event_total_count,
                tuple(
                    SolveStageSpan(
                        SOLVE_STAGE_CODES[stage.stage],
                        stage.first_seq,
                        stage.last_seq,
                        stage.decodes,
                        stage.improvements,
                    )
                    for stage in islice(stages, row.stage_count)
                ),
                tuple(
                    SolveProcessPoint(
                        point.seq,
                        SOLVE_STAGE_CODES[point.stage],
                        _OBJECTIVES[point.origin_objective],
                        point.scope_idx,
                        tuple(name for bit, name in _POINT_FLAGS if point.flags & bit),
                        tuple(_wide(score.hi, score.lo) for score in islice(scores, point.score_count)),
                    )
                    for point in islice(points, row.point_count)
                ),
            )
        )
    return tuple(directions)


def _scopes(response: wire_codec.SolveResponse, directory: SolveDirectory) -> Tuple[SolveScope, ...]:
    ops, batches = iter(response.proc_scope_ops), iter(response.proc_scope_batches)
    return tuple(
        SolveScope(
            _OBJECTIVE_SCOPES[row.objective_scope],
            row.components_known,
            row.is_complete,
            tuple(directory.op_ids[item.op_idx] for item in islice(ops, row.op_count)),
            tuple(directory.batch_ids[item.batch_idx] for item in islice(batches, row.batch_count)),
        )
        for row in response.proc_scopes
    )


def decode_solve_outcome(
    response: wire_codec.SolveResponse, directory: SolveDirectory, *, elapsed_us: int
) -> SolveOutcome:
    """终帧 ``response`` 按编码时的身份目录 ``directory`` 一次定型；``elapsed_us`` 是终帧观测的整次用时。"""
    return SolveOutcome(
        cards=_cards(response, directory),
        selected_card_index=response.selected_card_idx if response.has_selected_card else None,
        directions=_directions(response),
        scopes=_scopes(response, directory),
        fill_issues=(
            *(_held_issue(row, directory) for row in response.held_issues),
            *(_fill_issue(row, directory) for row in response.solve_fill_issues),
        ),
        budget_decodes=response.proc_budget_decodes,
        consumed_decodes=response.proc_consumed_decodes,
        reused_decodes=response.proc_reused_decodes,
        stop_reason=_STOP_REASONS[response.proc_stop_reason],
        first_complete_seq=response.proc_first_complete_seq if response.proc_has_first_complete else None,
        elapsed_us=elapsed_us,
    )
