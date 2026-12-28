"""排产候选计算：直接消费 Phase 1 交接的零连接业务准备，编成一帧 CMD_SOLVE 交 Go 内核求解，再把终帧按卡组装成候选、
选择结果与保存的共同优化过程。

搜索、发布复核、推荐与方向赢家都在内核里；宿主只做业务准备、编码、解码，并按每张有效卡保留的底盘派生它的业务准备
（``card_business``）来核验安排、写候选工件（``solve_candidates``）。被拒卡按拒绝行定型成业务拒绝；整轮没有推荐卡时按最后
一张带拒绝行的卡结束这次运行。
"""

from typing import Any, Dict, FrozenSet, Mapping

from core.infrastructure.solve_host import SolveHost
from core.models.workbench_run_compute import CandidateRunInputError

from .card_business import derive_card_business_input, prepare_baseline_fill_seeds
from .compute_types import CandidateRunComputation, ComputedCandidate
from .input import PreparedBusinessInput
from .input_effort import prepare_result_efforts
from .solve_candidates import card_candidate
from .solve_outcome import decode_solve_outcome
from .solve_outcome_types import SolveOutcome
from .solve_process import saved_process
from .solve_selection import build_selection, fill_issue_conflicts, rejection_error, representatives, strategy_cards
from .solve_wire import encode_solve_request


def compute_prepared_run(
    business: PreparedBusinessInput,
    *,
    run_ref: str,
    solve_host: SolveHost,
) -> CandidateRunComputation:
    """直接从 Phase 1 交接的零连接 ``business`` 编码并交 Go 内核求解，零重跑业务准备、零碰 SQLite。"""
    encoded = encode_solve_request(business)
    response, elapsed_us = solve_host.run(run_ref, encoded.request)
    return _computation(business, decode_solve_outcome(response, encoded.directory, elapsed_us=elapsed_us))


class _CardInputs:
    """各张有效卡的业务准备：按卡保留的底盘工序集合派生一次（同一集合的卡共用一份），不保留底盘的卡就是硬底。"""

    def __init__(self, business, plan_rows: Mapping[int, Mapping[str, Any]]):
        self._business = business
        self._plan_rows = plan_rows
        self._by_fills: Dict[FrozenSet[int], Any] = {frozenset(): business}

    def of(self, fills: FrozenSet[int]):
        if fills not in self._by_fills:
            seeds = prepare_baseline_fill_seeds(self._business, fills, plan_rows=self._plan_rows)
            self._by_fills[fills] = derive_card_business_input(self._business, baseline_fill_seeds=seeds)
        return self._by_fills[fills]


def _computation(business, outcome: SolveOutcome) -> CandidateRunComputation:
    cards = outcome.cards
    has_chassis = cards[0].role is not None
    plan_rows = business.facts.active_chassis_scope(business.baseline_version).plan_rows if has_chassis else {}
    rejections: Dict[int, CandidateRunInputError] = {
        index: rejection_error(card, business=business)
        for index, card in enumerate(cards)
        if card.rejection is not None
    }
    if outcome.selected_card_index is None:
        raise rejections[max(rejections)]
    inputs = _CardInputs(business, plan_rows)
    fills_by_index: Dict[int, FrozenSet[int]] = {
        index: frozenset(card.plan.fill_op_ids) for index, card in enumerate(cards) if card.plan is not None
    }
    result_efforts = prepare_result_efforts(business, fill_sets=fills_by_index.values())
    by_index: Dict[int, ComputedCandidate] = {}
    for index, card in enumerate(cards):
        if card.plan is None:
            continue
        sequence = len(by_index)
        fills = fills_by_index[index]
        by_index[index] = card_candidate(
            card,
            card.plan,
            key=f"business_{sequence + 1}" if card.role is None else card.role,
            sequence=sequence,
            representatives=representatives(index, outcome.directions),
            business=business,
            solve_scope=outcome.scopes[card.plan.scope_index],
            reused=None
            if card.reused_from is None
            else next(c for c in by_index.values() if c.strategy_role == card.reused_from),
            card_business=inputs.of(fills),
            operation_efforts=result_efforts.for_fills(fills),
        )
    winners = {
        direction.objective: None if direction.winner_card_index is None else by_index[direction.winner_card_index].key
        for direction in outcome.directions
    }
    primary = business.config.objective
    conflicts = fill_issue_conflicts(outcome.fill_issues, business=business, plan_rows=plan_rows)
    cards_meta = None
    if has_chassis:
        winner = next(direction.winner_card_index for direction in outcome.directions if direction.objective == primary)
        cards_meta = strategy_cards(
            cards,
            by_index,
            selected=outcome.selected_card_index,
            winner=winner,
            primary=primary,
            conflicts=conflicts,
            rejections=rejections,
        )
    selected = by_index[outcome.selected_card_index]
    selected_input = selected.business
    is_partial = selected.payload.scheduled_op_ids != selected_input.allowed_op_ids or any(
        row["status"] == "skipped" for row in selected_input.dispositions
    )
    return CandidateRunComputation(
        candidates=tuple(by_index.values()),
        selection=build_selection(
            selected, outcome.directions, winners=winners, primary=primary, cards_meta=cards_meta
        ),
        process=saved_process(outcome, business.config),
        state="partial" if is_partial else "complete",
        original_infeasible_batch_refs=frozenset(
            conflict["batch_ref"] for conflict in conflicts if conflict["batch_ref"] is not None
        ),
    )
