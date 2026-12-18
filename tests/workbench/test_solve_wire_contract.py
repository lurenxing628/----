"""CMD_SOLVE 端到端契约：五分厂 93 批 858 工序样板库上的真实业务准备，经生产编码（``solve_wire``）、真实 aps-solver 子进程
与生产解码（``solve_outcome``）。

- 贪心：无底盘默认起排（``free``）与紧窗口压力起排（``free_stress``），以及先发布 89 批正式计划、再带 4 批新单重排的有底盘两种
  起排（``chassis`` / ``chassis_stress``，A/B/C 三卡、底盘候选冲突、急单未满足），连同批次序加权排序的两组权重，冻结为可读黄金
  快照（``fixtures/solve_wire_wufenchang_greedy.json``；这批输出曾由 P7-B1 的 Python/Go 差分逐字段证明与旧 Python 求解一致）。
  结果行不进快照，按业务不变量校验：同一设备/人员正长区间不重叠、前道完工不晚于后道开工且整链排入、保留安排（硬底种子与本卡
  底盘保留）不被重排、新排结果都在排产窗口内、每道待排工序恰有一个去向。
- 改进：三档 × {无底盘, 有底盘}，``GOMAXPROCS`` 1/2/8/16 终帧确定性体逐字节相同、进度帧序列相同且单调不减不超预算，主方向
  最终评分（与赢家卡头的比较标量逐项对账）不劣于本次首个有效点。
- 工艺图搜索开启：贪心仍是单趟构造，改进跨并行度逐字节确定并确实在 GraphReady 阶段解码。

有底盘的正式计划由同一条生产编码 + aps-solver + 生产解码在 89 批上贪心排出，再按候选采用的落库形状发布（不经任何计算服务链）。
改了求解行为需要刷新黄金快照时，设 ``APS_SOLVE_GOLDEN_WRITE=1`` 跑一次本模块，再逐项核对快照差异。
"""

from __future__ import annotations

import json
import os
import random
import shutil
from collections import Counter
from datetime import date, datetime
from fractions import Fraction
from pathlib import Path
from typing import Any, Dict, Iterable, List, NamedTuple, Optional, Sequence, Tuple

import pytest

from core.infrastructure import wire_codec
from core.models.duration import DAY_US
from core.models.enums import SortStrategy
from core.models.objective import OBJECTIVE_SPECS
from core.models.workbench_load_limits import MAX_CALENDAR_DATES
from core.services.workbench.batch.pinning import WorkbenchBatchPinService
from core.services.workbench.facts.calendar_days import epoch_day
from core.services.workbench.run.solve_outcome import decode_solve_outcome
from core.services.workbench.run.solve_outcome_types import SolveCard, SolveOutcome, SolveSeedIssue
from core.services.workbench.run.solve_wire import (
    EncodedSolve,
    encode_solve_request,
    quantize_weights,
    solve_calendar_horizon,
)
from core.shared.local_datetime import datetime_to_us, us_to_datetime
from tests._support.solve_runner import SolveRun, run_solve
from tests._support.wufenchang_business import (
    WUFENCHANG_DEMO_AVAILABLE,
    WUFENCHANG_STRESS_START,
    build_wufenchang_database,
    business_input,
    open_database,
    stored_settings,
)
from tests.workbench.execution_ledger_support import publish_official_plan

_OPERATIONS, _BATCHES = 858, 93
#: 有底盘变体：先发布这 4 批以外 89 批的正式计划，再带上这 4 批新单重排。
_NEW_BATCHES = ("D261201-1", "D261211-1", "D261221-1", "D261231-1")
_CHASSIS_NOW = datetime(2026, 12, 21, 7)
_GREEDY: Dict[str, Any] = dict(algo_mode="greedy", graph_analysis_mode="off")
#: 改进模式的主目标：五分厂默认起排贪心已无超期，换型数 100 以上留有改进空间。
_IMPROVE: Dict[str, Any] = dict(algo_mode="improve", graph_analysis_mode="off", objective="min_changeover")
_WEIGHTED = {"weighted_default": (0.4, 0.5), "weighted_due_heavy": (0.1, 0.9)}
_GOLDEN = Path(__file__).with_name("fixtures") / "solve_wire_wufenchang_greedy.json"
_GOMAXPROCS = (1, 2, 8, 16)
#: 评分指标 → 卡头比较标量（时长与拖期是整数微秒）。
_CARD_METRICS = {
    "overdue_count": lambda metrics: metrics.overdue_count,
    "total_tardiness_hours": lambda metrics: metrics.total_tardiness_us,
    "weighted_tardiness_hours": lambda metrics: metrics.weighted_tardiness_us,
    "makespan_hours": lambda metrics: metrics.makespan_us,
    "changeover_count": lambda metrics: metrics.changeover_count,
}


class Solved(NamedTuple):
    encoded: EncodedSolve
    run: SolveRun
    outcome: SolveOutcome


def solve(business: Any, *, stderr_path: Path, gomaxprocs: Optional[int] = None) -> Solved:
    encoded = encode_solve_request(business)
    run = run_solve(encoded.request, stderr_path=stderr_path, gomaxprocs=gomaxprocs)
    return Solved(encoded, run, decode_solve_outcome(run.response, encoded.directory, elapsed_us=run.elapsed_us))


def publish_solved_official_plan(database: Path, *, now: datetime, batch_codes: Sequence[str], stderr_path: Path) -> None:
    """``batch_codes`` 这些批次在 ``now`` 起排的贪心单趟安排（生产编码 + aps-solver + 生产解码），按候选采用的落库形状发布为
    第 1 版正式计划。"""
    with open_database(database) as conn:
        with business_input(conn, stored_settings(conn, batch_codes), evaluated_at=now, **_GREEDY) as business:
            solved = solve(business, stderr_path=stderr_path)
        (card,) = solved.outcome.cards
        assert card.plan is not None and len(card.plan.results) == len(solved.encoded.directory.op_ids)
        publish_official_plan(conn, 1, [
            {"op_id": row.op_id, "machine_id": row.machine_id, "operator_id": row.operator_id,
             "start_time": row.start.isoformat(), "end_time": row.end.isoformat()} for row in card.plan.results
        ], adopted_at=now.isoformat())
        conn.commit()


# ---------------------------------------------------------------------------------------------------------------------
# 量化器与日历视界（不需要 Go）

_PRIORITY_DELTAS = (0, 40, -40, 80, -80)
_DUE_DELTAS = range(-100, 101)


def _sign(value: Any) -> int:
    return (value > 0) - (value < 0)


def test_weight_quantizer_preserves_every_pairwise_comparison():
    """批次得分 p·PS + d·DS 的全部两两差（ΔPS ∈ 40·{0, ±1, ±2}，DS 是 [0, 100] 的整数）在量化后同号。"""
    rng = random.Random(20261216)
    cases = [(0.4, 0.5), (0.0, 0.0), (0.7, 0.0), (0.0, 0.7), (1e-9, 1.0), (1.0, 1e-9), (0.1, 0.2), (1.0, 3.0)]
    cases += [(float(n), 80.0) for n in range(0, 202)]           # x = 80p/d 恰为整数 n
    cases += [(n + 0.5, 80.0) for n in range(0, 201)]            # x 落在两个整数之间
    cases += [(rng.uniform(0, 2), rng.uniform(0, 2)) for _ in range(400)]
    quantized = {}
    for p, d in cases:
        t, scale = quantized[(p, d)] = quantize_weights(p, d)
        for delta_priority in _PRIORITY_DELTAS:
            for delta_due in _DUE_DELTAS:
                exact = Fraction(p) * delta_priority + Fraction(d) * delta_due
                assert _sign(t * delta_priority + scale * delta_due) == _sign(exact), (p, d, delta_priority, delta_due)
    values = {t for t, _scale in quantized.values()}
    assert quantized[(0.4, 0.5)] == (129, 160)
    assert {0, 1, 2, 129, 400, 401} <= values
    assert quantized[(0.0, 0.0)] == (0, 0) and quantized[(0.7, 0.0)] == (1, 0)


def test_calendar_horizon_reaches_past_due_dates_and_long_downtime():
    """首日、锚日从单趟迭代器读出（编码侧流式传入各表已编码的行）。"""
    start, end = datetime(2027, 3, 1), datetime(2027, 3, 13)
    first, last, _rows = solve_calendar_horizon(
        window_start=start, window_end_exclusive=end,
        due_days=iter([epoch_day(date.max), epoch_day(date(2027, 2, 10)), epoch_day(date(2027, 4, 1))]),
        days=iter([epoch_day(date(2027, 3, 20)), epoch_day(date(2027, 1, 5))]), downtimes=iter([]))
    assert first == epoch_day(date(2027, 1, 5)) - 1
    assert last == epoch_day(date(2027, 3, 20)) + MAX_CALENDAR_DATES - 1
    early, _last, _rows = solve_calendar_horizon(window_start=start, window_end_exclusive=end,
                                                 due_days=[epoch_day(date(2027, 2, 10))], days=[], downtimes=[])
    assert early == epoch_day(date(2027, 2, 11)) - 1
    far = datetime.combine(date.fromordinal(date(2027, 3, 20).toordinal() + 3000), datetime.min.time())
    long_downtime = (0, datetime_to_us(datetime(2027, 3, 25)), datetime_to_us(far))
    _first, extended, rows = solve_calendar_horizon(
        window_start=start, window_end_exclusive=end, due_days=[], days=[epoch_day(date(2027, 3, 20))],
        downtimes=[long_downtime, (0, datetime_to_us(datetime(2020, 1, 1)), datetime_to_us(datetime(2020, 1, 2)))])
    assert extended == epoch_day(far.date()) + MAX_CALENDAR_DATES - 1
    assert rows == [wire_codec.DowntimeInputRow(*long_downtime, 0)]


def test_calendar_horizon_chains_downtime_across_machines():
    """停机按起点全局升序连锁扩展视界：机台 1 的长停机把锚日推到 ``pushed``；机台 2 一段起点在原视界之外、``pushed``
    扩展后的视界之内，终点更远，把锚日继续推到 ``chained``；机台 0 一段起点只落在第二次扩展后的视界里，也入选。起点在最终
    视界之后与终点早于首日的段不入选。停机行的先后不是契约（内核按机台分桶排序合并），只比入选行的多重集。"""
    start, end = datetime(2027, 3, 1), datetime(2027, 3, 13)
    anchor = epoch_day(end.date())
    pushed = anchor + MAX_CALENDAR_DATES + 500
    chained = pushed + MAX_CALENDAR_DATES + 200
    first_push = (1, (anchor + 10) * DAY_US, pushed * DAY_US + 1)
    second_push = (2, (anchor + MAX_CALENDAR_DATES + 100) * DAY_US, chained * DAY_US)
    after_chain = (0, (pushed + MAX_CALENDAR_DATES + 50) * DAY_US, (pushed + MAX_CALENDAR_DATES + 51) * DAY_US)
    beyond = (0, (chained + MAX_CALENDAR_DATES) * DAY_US, (chained + MAX_CALENDAR_DATES + 1) * DAY_US)
    before = (3, datetime_to_us(datetime(2020, 1, 1)), datetime_to_us(datetime(2020, 1, 2)))
    first, last, rows = solve_calendar_horizon(window_start=start, window_end_exclusive=end, due_days=[], days=[],
                                               downtimes=[beyond, after_chain, second_push, before, first_push])
    assert first == epoch_day(start.date()) - 1
    assert last == chained + MAX_CALENDAR_DATES - 1
    assert sorted(rows) == [wire_codec.DowntimeInputRow(*segment, 0) for segment in (after_chain, first_push, second_push)]


# ---------------------------------------------------------------------------------------------------------------------
# 样板库与贪心场景


@pytest.fixture(scope="module", name="wufenchang_databases")
def wufenchang_databases_fixture(tmp_path_factory) -> Dict[str, Path]:
    """仓外的三份样板库：``free`` 没有正式计划；``chassis`` 是它的副本，已发布除 ``_NEW_BATCHES`` 外 89 批的正式计划；
    ``pinned`` 是 ``chassis`` 的副本，再钉死一批老底盘批次（它的工序成为硬底种子）。"""
    if not WUFENCHANG_DEMO_AVAILABLE:
        pytest.skip("local-only wufenchang demo dataset is absent")
    free = build_wufenchang_database(tmp_path_factory.mktemp("wufenchang"))
    chassis = tmp_path_factory.mktemp("wufenchang-chassis") / "aps.db"
    shutil.copyfile(free, chassis)
    with open_database(free) as conn:
        codes = [row[0] for row in conn.execute("SELECT batch_id FROM Batches ORDER BY batch_id")]
    publish_solved_official_plan(chassis, now=_CHASSIS_NOW, batch_codes=[code for code in codes if code not in _NEW_BATCHES],
                                 stderr_path=chassis.with_name("aps-solver.stderr"))
    pinned = tmp_path_factory.mktemp("wufenchang-pinned") / "aps.db"
    shutil.copyfile(chassis, pinned)
    with open_database(pinned) as conn:
        old = next(code for code in codes if code not in _NEW_BATCHES)
        ref = conn.execute("SELECT ref FROM WorkbenchEntityRefs WHERE kind = 'batch' AND active = 1 AND entity_key = ?",
                           (old,)).fetchone()[0]
        outcome = WorkbenchBatchPinService(conn).set_pin(ref, {"pinned": True}, request_key="solve-wire-pin-000001")
        assert outcome["result"] == "committed", outcome
    return {"free": free, "chassis": chassis, "pinned": pinned}


@pytest.fixture(scope="module")
def greedy(wufenchang_databases, tmp_path_factory) -> Dict[str, Solved]:
    stderr = tmp_path_factory.mktemp("aps-solver") / "aps-solver.stderr"
    scenarios: Dict[str, Tuple[str, Dict[str, Any], Dict[str, Any]]] = {
        "free": ("free", {}, {}), "free_stress": ("free", {"start_date": WUFENCHANG_STRESS_START}, {}),
        "chassis": ("chassis", {}, {}), "chassis_stress": ("chassis", {"start_date": WUFENCHANG_STRESS_START}, {}),
        "chassis_pinned": ("pinned", {}, {}),
    }
    for name, (priority_weight, due_weight) in _WEIGHTED.items():
        scenarios["free_" + name] = ("free", {}, {"dispatch_mode": "batch_order", "sort_strategy": SortStrategy.WEIGHTED,
                                                  "priority_weight": priority_weight, "due_weight": due_weight})
    solved = {}
    for name, (database, settings, config) in scenarios.items():
        with open_database(wufenchang_databases[database]) as conn, business_input(
                conn, dict(stored_settings(conn), **settings), **dict(_GREEDY, **config)) as business:
            solved[name] = solve(business, stderr_path=stderr)
    return solved


def test_wufenchang_requests_cover_every_operation_resource_and_chassis_fill(greedy):
    request, directory = greedy["free"].encoded
    assert len(directory.op_ids) == _OPERATIONS and len(directory.batch_ids) == _BATCHES
    assert list(directory.op_ids) == sorted(directory.op_ids) and len(request.solve_ext_groups) == 132
    assert {row.role for row in request.solve_ops} == {wire_codec.SOLVE_OP_PENDING}
    assert sum(row.external for row in request.solve_ops) == 147 and not request.solve_seeds
    assert len(request.solve_preds) == sum(row.pred_count for row in request.solve_ops) > 700
    assert request.cal_first_day < epoch_day(date(2026, 12, 21)) and request.cal_last_day > epoch_day(date(2027, 2, 14))
    assert (request.machine_count, request.operator_count) == (len(directory.machines), len(directory.operators))
    assert len(request.qual_operators) == request.operator_count == 28 and request.qual_machine_types
    assert len(request.solve_authorizations) == 182 and request.downtimes
    assert not request.solve_fills and not any(row.in_chassis for row in request.solve_batches)

    request, directory = greedy["chassis"].encoded
    batches = dict(zip(directory.batch_ids, request.solve_batches))
    assert sorted(code for code, row in batches.items() if not row.in_chassis) == sorted(_NEW_BATCHES)
    assert all(row.has_baseline_finish == row.in_chassis for row in batches.values())
    fills = [(row.start_us, row.op_idx) for row in request.solve_fills]
    assert len(fills) > 800 and fills == sorted(fills) and len(directory.fill_op_ids) == len(fills)
    assert all(request.solve_ops[row.op_idx].role == wire_codec.SOLVE_OP_PENDING for row in request.solve_fills)
    internal = [row for row in request.solve_fills if not request.solve_ops[row.op_idx].external]
    assert internal and all(row.has_machine and row.has_operator for row in internal)

    request, _directory = greedy["chassis_pinned"].encoded
    assert request.solve_seeds and {row.kind for row in request.solve_seeds} == {wire_codec.SOLVE_SEED_PINNED}


# ---------------------------------------------------------------------------------------------------------------------
# 黄金快照


def _iso(value: Optional[datetime]) -> Optional[str]:
    return None if value is None else value.isoformat(sep=" ")


def _counts(codes: Iterable[str]) -> Dict[str, int]:
    return dict(sorted(Counter(codes).items()))


def _fill_issue_key(row: Any) -> str:
    """A 卡底盘问题的快照写法：S0 问题记种子判定码（``PF_SEED_*``），S1～S4 问题记公开问题码。"""
    return f"seed_code={row.code}" if isinstance(row, SolveSeedIssue) else row.code


def card_snapshot(card: SolveCard) -> Dict[str, Any]:
    rejection = card.rejection
    snapshot: Dict[str, Any] = {
        "role": card.role, "valid": card.plan is not None, "reused_from": card.reused_from, "cut_status": card.cut_status,
        "failure_codes": _counts(row.code for row in card.failures),
        "pre_exclusion_codes": _counts(row.code for row in card.pre_exclusions),
        "rejection": None if rejection is None else {
            "code": rejection.code, "op_id": rejection.op_id, "successor_op_id": rejection.successor_op_id,
            "successor_start": _iso(rejection.successor_start), "successor_basis": rejection.successor_basis},
    }
    plan = card.plan
    if plan is not None:
        snapshot.update(
            first_found_seq=plan.first_found_seq, origin=dict(plan.origin._asdict()),
            metrics=dict(plan.metrics._asdict()), resources=dict(plan.resources._asdict()),
            fill_op_ids=list(plan.fill_op_ids), rush_batches=[[row.batch_id, row.unknown] for row in plan.rush_batches],
            result_count=len(plan.results),
        )
    return snapshot


def outcome_snapshot(outcome: SolveOutcome) -> Dict[str, Any]:
    """一次求解除结果行与用时外的全部定型事实（可读、可逐项比对）。"""
    return {
        "selected_card_index": outcome.selected_card_index, "budget_decodes": outcome.budget_decodes,
        "consumed_decodes": outcome.consumed_decodes, "reused_decodes": outcome.reused_decodes,
        "stop_reason": outcome.stop_reason, "first_complete_seq": outcome.first_complete_seq,
        "fill_issue_codes": _counts(_fill_issue_key(row) for row in outcome.fill_issues),
        "directions": [
            {"objective": row.objective, "status": row.status, "allotted_decodes": row.allotted_decodes,
             "consumed_decodes": row.consumed_decodes, "first_improvement_seq": row.first_improvement_seq,
             "last_improvement_seq": row.last_improvement_seq, "winner_card_index": row.winner_card_index,
             "winner_reason_code": row.winner_reason_code, "event_total_count": row.event_total_count}
            for row in outcome.directions
        ],
        "cards": [card_snapshot(card) for card in outcome.cards],
    }


def batch_dispatch_order(solved: Solved) -> List[str]:
    """无底盘单卡的结果行按派工顺序排列：各批次首次出现的顺序就是批次序派工的批次顺序。"""
    request, directory = solved.encoded
    batch_of = {op_id: directory.batch_ids[row.batch_idx] for op_id, row in zip(directory.op_ids, request.solve_ops)}
    (card,) = solved.outcome.cards
    assert card.plan is not None
    order: List[str] = []
    for row in card.plan.results:
        if batch_of[row.op_id] not in order:
            order.append(batch_of[row.op_id])
    return order


def greedy_snapshot(greedy: Dict[str, Solved]) -> Dict[str, Any]:
    snapshot = {name: outcome_snapshot(greedy[name].outcome) for name in ("free", "free_stress", "chassis",
                                                                          "chassis_stress")}
    for name in _WEIGHTED:
        solved = greedy["free_" + name]
        snapshot["free_" + name] = dict(outcome_snapshot(solved.outcome), batch_dispatch_order=batch_dispatch_order(solved))
    return snapshot


def _dump(value: Any, depth: int = 0) -> str:
    """快照的可读写法：字典与含字典的列表逐项换行，其余列表写在一行。"""
    pad = "  " * depth
    if isinstance(value, dict) and value:
        items = [f"{pad}  {json.dumps(key, ensure_ascii=False)}: {_dump(item, depth + 1)}" for key, item in value.items()]
        return "{\n" + ",\n".join(items) + "\n" + pad + "}"
    if isinstance(value, list) and any(isinstance(item, dict) for item in value):
        return "[\n" + ",\n".join(f"{pad}  {_dump(item, depth + 1)}" for item in value) + "\n" + pad + "]"
    return json.dumps(value, ensure_ascii=False)


def test_wufenchang_greedy_outcomes_match_the_golden_snapshot(greedy):
    snapshot = greedy_snapshot(greedy)
    if os.environ.get("APS_SOLVE_GOLDEN_WRITE") == "1":
        _GOLDEN.write_text(_dump(snapshot) + "\n", encoding="utf-8")
    if not _GOLDEN.is_file():
        pytest.skip("local-only wufenchang greedy golden snapshot is absent")
    assert snapshot == json.loads(_GOLDEN.read_text(encoding="utf-8"))


def test_wufenchang_greedy_outcomes_hit_their_branches(greedy):
    """快照锁住的各场景确实命中目标分支（非空有效命中）。"""
    (free,) = greedy["free"].outcome.cards
    assert free.plan is not None and len(free.plan.results) == _OPERATIONS and not free.failures
    assert free.role is None and free.plan.metrics.objective_scope == "all_batches"
    assert free.plan.metrics.changeover_count > 100 and free.plan.origin.phase == "construct"
    (stress,) = greedy["free_stress"].outcome.cards
    assert stress.plan is not None and stress.failures and stress.plan.metrics.overdue_count > 0
    assert len(stress.plan.results) + len(stress.failures) == _OPERATIONS

    chassis = greedy["chassis"].outcome
    insert_only, rush, reopt = chassis.cards
    assert [card.role for card in chassis.cards] == ["insert_only", "rush_minimal_shift", "global_reoptimize"]
    assert insert_only.plan is not None and insert_only.plan.fill_op_ids and insert_only.plan.origin.phase == "insert_only"
    assert rush.plan is not None and rush.cut_status == "latest_feasible"
    assert len(rush.plan.fill_op_ids) < len(insert_only.plan.fill_op_ids)
    assert reopt.reused_from == "rush_minimal_shift" and chassis.selected_card_index == 1
    assert len(insert_only.plan.results) + len(insert_only.plan.fill_op_ids) == _OPERATIONS

    stressed = greedy["chassis_stress"].outcome
    assert stressed.fill_issues and {(type(row), row.code) for row in stressed.fill_issues} == {
        (SolveSeedIssue, wire_codec.PF_SEED_BEFORE_RUN_START)}
    assert stressed.cards[0].plan is None
    late = stressed.cards[1]
    assert late.plan is not None and late.cut_status == "all_released_unmet" and late.plan.rush_batches and late.failures

    orders = {name: batch_dispatch_order(greedy["free_" + name]) for name in _WEIGHTED}
    assert all(len(order) == _BATCHES for order in orders.values()) and len(set(map(tuple, orders.values()))) == 2


# ---------------------------------------------------------------------------------------------------------------------
# 业务不变量


def _plan_intervals(encoded: EncodedSolve) -> Tuple[Dict[int, Tuple[datetime, datetime, Optional[str], Optional[str]]],
                                                    Dict[int, Tuple[datetime, datetime, Optional[str], Optional[str]]]]:
    """请求里的硬底种子与底盘候选原安排：工序编号 → (开工, 完工, 设备, 人员)。"""
    request, directory = encoded

    def key(has: bool, idx: int, names: Sequence[str]) -> Optional[str]:
        return names[idx] if has else None

    seeds = {directory.op_ids[row.op_idx]: (us_to_datetime(row.start_us), us_to_datetime(row.end_us),
                                            key(row.has_machine, row.machine_idx, directory.machines),
                                            key(row.has_operator, row.operator_idx, directory.operators))
             for row in request.solve_seeds}
    fills = {directory.op_ids[row.op_idx]: (us_to_datetime(row.start_us), us_to_datetime(row.end_us),
                                            key(row.has_machine, row.machine_idx, directory.machines),
                                            key(row.has_operator, row.operator_idx, directory.operators))
             for row in request.solve_fills}
    return seeds, fills


def assert_business_invariants(solved: Solved) -> Counter:
    """每张有效卡的整份安排（硬底种子 + 本卡底盘保留 + 新排结果）的业务不变量；返回各项实际核过的次数。"""
    request, directory = solved.encoded
    op_ids = directory.op_ids
    rows = dict(zip(op_ids, request.solve_ops))
    pending = {op_id for op_id, row in rows.items() if row.role == wire_codec.SOLVE_OP_PENDING}
    preds: Dict[int, Tuple[int, ...]] = {}
    cursor = 0
    for op_id, row in rows.items():
        preds[op_id] = tuple(op_ids[item.pred_op_idx] for item in request.solve_preds[cursor:cursor + row.pred_count])
        cursor += row.pred_count
    seeds, fill_candidates = _plan_intervals(solved.encoded)
    window_start, window_end = us_to_datetime(request.window_start_us), us_to_datetime(request.window_end_excl_us)
    checked: Counter = Counter()
    for card in solved.outcome.cards:
        plan = card.plan
        if plan is None:
            continue
        results = {row.op_id: (row.start, row.end, row.machine_id, row.operator_id) for row in plan.results}
        fills = {op_id: fill_candidates[op_id] for op_id in plan.fill_op_ids}
        # 保留安排不被重排；每道待排工序恰有一个去向（新排、底盘保留、失败或求解前隔离）。
        assert len(results) == len(plan.results) and not results.keys() & fills.keys()
        assert results.keys() <= pending and fills.keys() <= pending
        failed = {row.op_id for row in card.failures} | {row.op_id for row in card.pre_exclusions}
        assert not failed & (results.keys() | fills.keys())
        assert results.keys() | fills.keys() | failed == pending
        checked["retained"] += len(seeds) + len(fills)
        for op_id, (start, end, _machine, _operator) in results.items():
            assert window_start <= start < window_end and end <= window_end
            checked["window"] += 1
            # 有原定额的自制工序排成正长区间（零时长点只给零工时工序）。
            if not rows[op_id].external and not rows[op_id].point_eligible:
                assert start < end, op_id
                checked["positive"] += 1
        arranged = {**seeds, **fills, **results}
        lanes: Dict[Tuple[str, str], List[Tuple[datetime, datetime]]] = {}
        for start, end, machine, operator in arranged.values():
            if start < end:
                if machine is not None:
                    lanes.setdefault(("machine", machine), []).append((start, end))
                if operator is not None:
                    lanes.setdefault(("operator", operator), []).append((start, end))
        for spans in lanes.values():
            spans.sort()
            assert all(left[1] <= right[0] for left, right in zip(spans, spans[1:]))
            checked["resource"] += len(spans)
        for op_id, (start, _end, _machine, _operator) in arranged.items():
            for pred in preds[op_id]:
                assert pred in arranged, (op_id, pred)
                same_group = rows[pred].has_ext_group and rows[op_id].has_ext_group and (
                    rows[pred].ext_group_idx == rows[op_id].ext_group_idx)
                if not same_group:
                    assert arranged[pred][1] <= start, (pred, op_id)
                    checked["precedence"] += 1
    return checked


@pytest.mark.parametrize("name", ("free", "free_stress", "chassis", "chassis_stress", "chassis_pinned"))
def test_wufenchang_greedy_results_keep_business_invariants(greedy, name):
    checked = assert_business_invariants(greedy[name])
    assert checked["window"] > 0 and checked["positive"] > 0 and checked["resource"] > 0
    assert checked["precedence"] > 700
    if name in ("chassis", "chassis_pinned"):
        assert checked["retained"] > 0


def test_pinned_chassis_batch_is_retained_as_hard_seeds_on_every_card(greedy):
    solved = greedy["chassis_pinned"]
    seeds, _fills = _plan_intervals(solved.encoded)
    valid = [card for card in solved.outcome.cards if card.plan is not None]
    assert seeds and valid
    for card in valid:
        assert card.plan is not None and not {row.op_id for row in card.plan.results} & seeds.keys()


# ---------------------------------------------------------------------------------------------------------------------
# 改进与工艺图搜索


def primary_scores(outcome: SolveOutcome) -> Tuple[Tuple[int, ...], Tuple[int, ...]]:
    """主方向（第一个方向）首个有效点与最终点的精确评分分量。最终点恰有一个，评分范围完整、分量逐项等于赢家卡头按目标
    规格（未安排工序数在前，再按 ``OBJECTIVE_SPECS`` 的指标序）拼出的比较标量；首个有效点恰有一个，分量已知且同长。"""
    direction = outcome.directions[0]
    assert direction.winner_card_index is not None
    winner = outcome.cards[direction.winner_card_index]
    assert winner.plan is not None
    metrics = winner.plan.metrics
    expected = (metrics.failed_ops,
                *(_CARD_METRICS[key](metrics) for key in OBJECTIVE_SPECS[direction.objective].metric_keys))
    (first,) = [point for point in direction.points if "first_valid" in point.flags]
    (final,) = [point for point in direction.points if "final" in point.flags]
    assert outcome.scopes[first.scope_index].components_known and len(first.score) == len(expected)
    assert outcome.scopes[final.scope_index].is_complete and final.score == expected
    return first.score, final.score


def assert_improve_holds(runs: Sequence[Solved]) -> None:
    """各并行度终帧确定性体逐字节相同、进度帧序列（含阶段）相同且非空、单调不减且不超过预算；主方向确有严格改进，
    最终评分不劣于首个有效点。"""
    assert len({item.run.det for item in runs}) == 1 and runs[0].run.det
    assert len({item.run.progress for item in runs}) == 1 and runs[0].run.progress
    outcome = runs[0].outcome
    assert outcome.consumed_decodes > 1 and outcome.stop_reason != "greedy_single_construction"
    marks = [frame.completed_decodes for frame in runs[0].run.progress]
    assert marks == sorted(marks) and marks[-1] <= outcome.consumed_decodes <= outcome.budget_decodes
    assert {frame.total_budget_decodes for frame in runs[0].run.progress} == {outcome.budget_decodes}
    assert outcome.directions[0].objective == "min_changeover" and outcome.directions[0].first_improvement_seq
    first, final = primary_scores(outcome)
    assert final <= first


@pytest.mark.parametrize("tier", ("fast", "standard", "deep"))
@pytest.mark.parametrize("database", ("free", "chassis"))
def test_improve_tier_is_deterministic_across_gomaxprocs_and_never_worse(wufenchang_databases, database, tier,
                                                                        tmp_path):
    with open_database(wufenchang_databases[database]) as conn, business_input(
            conn, stored_settings(conn), search_depth_tier=tier, **_IMPROVE) as business:
        runs = [solve(business, stderr_path=tmp_path / "aps-solver.stderr", gomaxprocs=procs)
                for procs in _GOMAXPROCS]
    assert runs[0].encoded.request.search_depth_tier == {"fast": 1, "standard": 2, "deep": 3}[tier]
    assert_improve_holds(runs)


def test_graph_search_enabled_greedy_and_improve_run_graph_ready_deterministically(wufenchang_databases, tmp_path):
    """五分厂样板（不分件）开启工艺图搜索：贪心仍是配置的单趟构造、全部排入；改进模式在 GOMAXPROCS 1/2/8/16 下确定性体
    逐字节相同，并确实在 GraphReady 阶段解码。"""
    stderr = tmp_path / "aps-solver.stderr"
    with open_database(wufenchang_databases["free"]) as conn:
        settings = stored_settings(conn)
        with business_input(conn, settings, **dict(_GREEDY, graph_analysis_mode="on")) as business:
            greedy_run = solve(business, stderr_path=stderr)
        with business_input(conn, settings, **dict(_IMPROVE, graph_analysis_mode="on")) as business:
            runs = [solve(business, stderr_path=stderr, gomaxprocs=procs)
                    for procs in _GOMAXPROCS]
    request = greedy_run.encoded.request
    assert request.graph_search_enabled and not any(row.has_piece for row in request.solve_ops)
    (only,) = greedy_run.outcome.cards
    assert only.plan is not None and len(only.plan.results) == _OPERATIONS
    assert greedy_run.outcome.stop_reason == "greedy_single_construction" and greedy_run.outcome.consumed_decodes == 1
    assert runs[0].encoded.request.graph_search_enabled
    assert_improve_holds(runs)
    graph_ready = [stage.decodes for direction in runs[0].outcome.directions for stage in direction.stages
                   if stage.phase == "graph_ready"]
    assert graph_ready and sum(graph_ready) > 0
