"""一次求解的推荐、方向赢家与策略卡说明，以及被拒卡的业务拒绝与 A 卡底盘原安排可行性冲突。

推荐卡、方向赢家与赢家原因都是 Go 选出的（``SolveOutcome.selected_card_index`` 与 ``SolveDirection``），这里只按候选
身份写成保存的选择结果，并按内核同一个方向序定下主方向赢家与推荐卡的关系；B 卡换设备工序数要和影响账单同源，由结果准备
在读模型里算出后再写入（``result_preparation``）。
"""

from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

from core.models.enums import RunCandidateStrategyRole
from core.models.objective import OBJECTIVE_SPECS
from core.models.workbench_preflight import issue
from core.models.workbench_run_compute import CandidateRunInputError, ComputedCandidate
from core.models.workbench_terms import STRATEGY_CARD_REUSE_LABELS
from core.services.workbench.facts.zero_duration import POINT_DURATION_NONZERO, POINT_DURATION_NONZERO_MESSAGE
from core.shared.local_datetime import us_to_datetime

from .candidate_payload_checks import empty_candidate_rejection, predecessor_blocked_by_fixed_successor
from .card_business import prepare_baseline_fill_seeds
from .input_execution import UNPROVEN_RESOURCE_MESSAGE
from .retained_seed_validation import HeldSeedLabel, format_held_time, held_problem
from .solve_candidates import exact_components, failure_details
from .solve_outcome_types import SolveCard, SolveDirection, SolveHeldConflict, SolveSeedIssue

_INSERT_ONLY = RunCandidateStrategyRole.INSERT_ONLY.value
_RUSH = RunCandidateStrategyRole.RUSH_MINIMAL_SHIFT.value
_GLOBAL = RunCandidateStrategyRole.GLOBAL_REOPTIMIZE.value
_A_INFEASIBLE = "原计划不动方案不可行：部分原正式计划工序的原安排在当前条件下已不成立。"


# ---------------------------------------------------------------------------------------------------------------------
# 业务拒绝


def rejection_error(card: SolveCard, *, business) -> CandidateRunInputError:
    """被拒卡 ``card`` 的业务拒绝。被拒卡没有底盘（协议上零保留），拒绝在硬底业务准备 ``business`` 上：零工时定额非零与
    前道受固定后继阻断按原发布复核的码与文案（后者与正式采用共用 ``predecessor_blocked_by_fixed_successor``）；空方案按
    本卡失败明细给出公开主因（``empty_candidate_rejection``）。"""
    rejection = card.rejection
    assert rejection is not None
    if rejection.code == POINT_DURATION_NONZERO:
        return CandidateRunInputError(
            POINT_DURATION_NONZERO,
            POINT_DURATION_NONZERO_MESSAGE,
            issues=[issue(POINT_DURATION_NONZERO, POINT_DURATION_NONZERO_MESSAGE)],
        )
    if rejection.code == "candidate_predecessor_blocked_by_fixed_successor":
        assert rejection.successor_start is not None and rejection.successor_basis is not None
        ops = {op.id: op for op in business.operations}
        return predecessor_blocked_by_fixed_successor(
            ops[rejection.op_id],
            ops[rejection.successor_op_id],
            successor_basis=rejection.successor_basis,
            successor_start=rejection.successor_start,
        )
    return empty_candidate_rejection(
        business, failure_details=failure_details(card, business=business, card_business=business)
    )


# ---------------------------------------------------------------------------------------------------------------------
# A 卡底盘原安排可行性冲突


def fill_issue_conflicts(
    issues: Sequence[Union[SolveSeedIssue, SolveHeldConflict]], *, business, plan_rows
) -> List[Dict[str, Any]]:
    """A 卡底盘原安排可行性问题按 S0、S1、S2～S5 原序写成公开冲突：S0 与预检种子判定同码同文（``held_problem``），S1～S5
    （含集合容量超限 ``locked_capacity_exceeded``）与底盘可行性复核同码同文。底盘候选都是过了业务准备分类的待排工序（资料无缺口、
    齐套无阻断），S0 的物料到齐日取本次处置行，齐套日取批次。"""
    if not issues:
        return []
    facts = business.facts
    raw_ops = facts.capture.index("BatchOperations", "id")
    seeds = {
        seed["op_id"]: seed
        for seed in prepare_baseline_fill_seeds(business, frozenset(item.op_id for item in issues), plan_rows=plan_rows)
    }
    seed_issue_ids = {item.op_id for item in issues if isinstance(item, SolveSeedIssue)}
    material_days = {
        row["op_id"]: row["material_ready_date"] for row in business.dispositions if row["op_id"] in seed_issue_ids
    }
    operators = facts.capture.resource_facts().operators
    conflicts = []
    for item in issues:
        op = raw_ops[item.op_id]
        if isinstance(item, SolveSeedIssue):
            problem = held_problem(
                HeldSeedLabel(seeds[item.op_id], None),
                item,
                start=business.start,
                pred=None if item.related_op_id is None else raw_ops[item.related_op_id],
                material_day=material_days[item.op_id],
                ready_day=business.batches[op["batch_id"]].ready_date,
                field_messages=(),
            )
        elif item.code == "execution_resource_interval_unknown":
            problem = issue(item.code, UNPROVEN_RESOURCE_MESSAGE)
        else:
            problem = issue(
                item.code,
                _held_conflict_message(item, HeldSeedLabel(seeds[item.op_id], None).text, operators=operators),
            )
        conflicts.append(facts.public_issue(problem, op))
    return conflicts


def _held_conflict_message(item: SolveHeldConflict, held: str, *, operators: Mapping[str, Mapping[str, Any]]) -> str:
    """S1 执行实占重叠、S3 硬底占用冲突、S4 硬底端点冲突与 S5 集合容量超限的原文案。"""
    if item.code == "locked_execution_resource_overlap":
        assert item.resource is not None and item.at_us is not None and item.until_us is not None
        is_operator, key = item.resource
        label = f"人员 {key}" if is_operator else f"设备 {key}"
        span = f"{format_held_time(us_to_datetime(item.at_us))} 至 {format_held_time(us_to_datetime(item.until_us))}"
        return f"{held}，与{label}在 {span} 的实际占用重叠。"
    if item.code == "locked_capacity_exceeded":
        assert item.resource is not None and item.at_us is not None and item.until_us is not None
        is_operator, key = item.resource
        span = f"{format_held_time(us_to_datetime(item.at_us))} 至 {format_held_time(us_to_datetime(item.until_us))}"
        if is_operator:
            cap = operators[key]["max_concurrent_machines"]
            return f"{held}，但人员 {key} 在 {span} 超出同时看管 {cap} 台设备的上限。"
        return f"{held}，但设备 {key} 在 {span} 已有其他保留安排冲突。"
    if item.code == "locked_resource_overlap":
        return f"{held}，与已开工或已锁定工序占用冲突。"
    assert item.code == "locked_predecessor_finish_conflict", item.code
    return f"{held}，与同批已开工或已锁定工序的前后顺序冲突。"


# ---------------------------------------------------------------------------------------------------------------------
# 选择结果


def _coverage_tier(candidate: ComputedCandidate, primary: str) -> Tuple[bool, int, int]:
    """候选在主方向上的覆盖层（本卡已算的评分范围：是否完整、已排工序数、排齐批次数）。"""
    scope = candidate.artifact["evaluations"][primary]["scoring_scope"]
    return scope["is_complete"], scope["scheduled_operation_count"], scope["complete_batch_count"]


def _primary_score(card: SolveCard, primary: str) -> Tuple[int, ...]:
    """有效卡在主方向评分分量的精确整数（未安排工序数在前，再按主目标指标序）。"""
    assert card.plan is not None
    exact = exact_components(card.plan.metrics)
    return tuple(exact[name] for name in ("failed_ops", *OBJECTIVE_SPECS[primary].metric_keys))


def _primary_winner_relation(
    cards: Sequence[SolveCard],
    candidates: Mapping[int, ComputedCandidate],
    *,
    selected: int,
    winner: Optional[int],
    primary: str,
) -> str:
    """主方向赢家卡 ``winner`` 与推荐卡 ``selected`` 的关系，按内核的方向序分层判定：没有赢家是 ``unavailable``，同一张卡
    是 ``same_candidate``；内核只在覆盖层最高的卡里比评分，赢家覆盖层更高是 ``broader_coverage``（不比评分），同层时
    精确评分相同是 ``tied``（内核按卡序取前者），更小是 ``strictly_better``。"""
    if winner is None:
        return "unavailable"
    if winner == selected:
        return "same_candidate"
    winner_tier, selected_tier = (
        _coverage_tier(candidates[winner], primary),
        _coverage_tier(candidates[selected], primary),
    )
    if winner_tier > selected_tier:
        return "broader_coverage"
    if winner_tier == selected_tier:
        winner_score, selected_score = _primary_score(cards[winner], primary), _primary_score(cards[selected], primary)
        if winner_score == selected_score:
            return "tied"
        if winner_score < selected_score:
            return "strictly_better"
    raise RuntimeError(f"Solve direction winner {winner} does not rank ahead of the recommended card {selected}")


def strategy_cards(
    cards: Sequence[SolveCard],
    candidates: Mapping[int, ComputedCandidate],
    *,
    selected: int,
    winner: Optional[int],
    primary: str,
    conflicts: List[Dict[str, Any]],
    rejections: Mapping[int, CandidateRunInputError],
) -> Dict[str, Any]:
    """A/B/C 三张策略卡（出卡序）的说明：A、B 卡的可用性与原因，B 卡的切点结论与急单交付，B、C 卡的复用来源，以及主方向
    赢家卡 ``winner`` 与推荐卡 ``selected`` 的关系（赢家的候选身份只写在选择结果顶层的 ``objective_winners``）；
    ``candidates`` 是有效卡发布的候选，``rejections`` 是带拒绝行的卡的业务拒绝。内核按 B→C 推荐，有推荐卡才出卡：C 卡总是
    有效（B 卡无效时 C 卡是推荐卡，B 卡有效时 C 卡独立出卡或复用 B 卡），只记复用来源；B 卡无效时一定带拒绝行。B 卡换设备
    工序数由结果准备写入。"""
    card_a, card_b, card_c = cards
    a_available = card_a.plan is not None
    if a_available:
        a_reason = None
    else:
        a_reason = _A_INFEASIBLE if conflicts else str(rejections[0])
    rush = () if card_b.plan is None else card_b.plan.rush_batches
    return {
        _INSERT_ONLY: {"available": a_available, "reason": a_reason, "conflicts": conflicts},
        _RUSH: {
            "available": card_b.plan is not None,
            "cut_status": card_b.cut_status,
            "unmet_rush_batch_ids": [row.batch_id for row in rush],
            "unknown_rush_batch_ids": sorted(row.batch_id for row in rush if row.unknown),
            "reused_from_role": card_b.reused_from,
            "failure_reason": None if card_b.plan is not None else str(rejections[1]),
        },
        _GLOBAL: {
            "reused_from_role": card_c.reused_from,
            "reused_label": None if card_c.reused_from is None else STRATEGY_CARD_REUSE_LABELS[card_c.reused_from],
        },
        "default_comparison": {
            "comparison_mode": "candidates" if a_available else "admission_official",
            "reference_candidate_key": candidates[0].key if a_available else None,
        },
        "primary_winner_relation": _primary_winner_relation(
            cards, candidates, selected=selected, winner=winner, primary=primary
        ),
    }


def representatives(index: int, directions: Iterable[SolveDirection]) -> List[str]:
    """卡 ``index`` 赢下的搜索方向（目标序）。"""
    return [direction.objective for direction in directions if direction.winner_card_index == index]


def build_selection(
    selected: ComputedCandidate,
    directions: Sequence[SolveDirection],
    *,
    winners: Dict[str, Optional[str]],
    primary: str,
    cards_meta: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """保存的选择结果：推荐候选、各方向赢家（``winners`` 是方向赢家的候选身份）与原因、主目标评分与评分范围；有底盘时带
    策略卡说明，推荐原因是策略卡推荐。"""
    evaluations = selected.artifact["evaluations"]
    scope = evaluations[primary]["scoring_scope"]
    complete, known = scope["is_complete"], scope["components_known"]
    if cards_meta is not None:
        reason = "strategy_card_recommended"
    elif complete:
        reason = "primary_objective_best_found"
    else:
        reason = "primary_objective_best_in_completed_scope" if known else "partial_scope_score_unavailable"
    targets = [direction.objective for direction in directions]
    return {
        "primary_objective": primary,
        "target_objectives": targets,
        "selected_candidate_key": selected.key,
        "objective_winners": winners,
        "objective_winner_reasons": {direction.objective: direction.winner_reason_code for direction in directions},
        "objective_field_order": {target: evaluations[target]["field_order"] for target in targets},
        "selected_score": evaluations[primary]["score"],
        "reason_code": reason,
        "scoring_scope": scope,
        "evidence_state": "complete" if complete and known else "partial",
        "strategy_cards": cards_meta,
    }
