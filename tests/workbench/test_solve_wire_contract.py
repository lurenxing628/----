"""CMD_SOLVE 端到端契约：五分厂 93 批 858 工序样板库上的真实业务准备，经生产编码（``solve_wire``）、真实 aps-solver 子进程
与生产解码（``solve_outcome``）。

- 贪心：无底盘默认起排（``free``）与紧窗口压力起排（``free_stress``），以及先发布 89 批正式计划、再带 4 批新单重排的有底盘两种
  起排（``chassis`` / ``chassis_stress``，A/B/C 三卡、底盘候选冲突、急单未满足），连同批次序加权排序的两组权重，冻结为可读黄金
  快照（``fixtures/solve_wire_wufenchang_greedy.json``；这批输出曾由 P7-B1 的 Python/Go 差分逐字段证明与旧 Python 求解一致）。
  结果行不进快照，按业务不变量校验：设备互斥与人员并发不超过看机容量、前道完工不晚于后道开工且整链排入、保留安排（硬底种子与本卡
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
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, NamedTuple, Optional, Sequence, Tuple

import pytest

from core.infrastructure import wire_codec
from core.models.duration import DAY_US, HOUR_US
from core.models.enums import SortStrategy
from core.models.objective import OBJECTIVE_SPECS
from core.models.workbench_load_limits import MAX_CALENDAR_DATES
from core.services.execution.ledger_reader import project_loaded_operation
from core.services.workbench.batch.pinning import WorkbenchBatchPinService
from core.services.workbench.execution.production_report import WorkbenchProductionReportService
from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
from core.services.workbench.facts.calendar_days import epoch_day
from core.services.workbench.run.solve_outcome import decode_solve_outcome
from core.services.workbench.run.solve_outcome_types import SolveCard, SolveOutcome, SolveScope, SolveSeedIssue
from core.services.workbench.run.solve_wire import (
    EncodedSolve,
    SolveDirectory,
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
from tests.workbench.wb_catalog_support import publish_official_plan
from web.sample_suite.sample_constraint_checks import CapacitySpan, check_positive_interval_capacity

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


def publish_solved_official_plan(
    database: Path, *, now: datetime, batch_codes: Sequence[str], stderr_path: Path
) -> None:
    """``batch_codes`` 这些批次在 ``now`` 起排的贪心单趟安排（生产编码 + aps-solver + 生产解码），按候选采用的落库形状发布为
    第 1 版正式计划。"""
    with open_database(database) as conn:
        with business_input(conn, stored_settings(conn, batch_codes), evaluated_at=now, **_GREEDY) as business:
            solved = solve(business, stderr_path=stderr_path)
        (card,) = solved.outcome.cards
        assert card.plan is not None and len(card.plan.results) == len(solved.encoded.directory.op_ids)
        publish_official_plan(
            conn,
            1,
            [
                {
                    "op_id": row.op_id,
                    "machine_id": row.machine_id,
                    "operator_id": row.operator_id,
                    "start_time": row.start.isoformat(),
                    "end_time": row.end.isoformat(),
                }
                for row in card.plan.results
            ],
            adopted_at=now.isoformat(),
        )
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
    cases += [(float(n), 80.0) for n in range(0, 202)]  # x = 80p/d 恰为整数 n
    cases += [(n + 0.5, 80.0) for n in range(0, 201)]  # x 落在两个整数之间
    cases += [(rng.uniform(0, 2), rng.uniform(0, 2)) for _ in range(400)]
    quantized = {}
    for p, d in cases:
        t, scale = quantized[(p, d)] = quantize_weights(p, d)
        # 每组权重只通分一次。分母恒正，比较分子即可保留精确符号。
        pn, pd = p.as_integer_ratio()
        dn, dd = d.as_integer_ratio()
        priority, due = pn * dd, dn * pd
        for delta_priority in _PRIORITY_DELTAS:
            for delta_due in _DUE_DELTAS:
                exact = priority * delta_priority + due * delta_due
                assert _sign(t * delta_priority + scale * delta_due) == _sign(exact), (p, d, delta_priority, delta_due)
    values = {t for t, _scale in quantized.values()}
    assert quantized[(0.4, 0.5)] == (129, 160)
    assert {0, 1, 2, 129, 400, 401} <= values
    assert quantized[(0.0, 0.0)] == (0, 0) and quantized[(0.7, 0.0)] == (1, 0)


def test_calendar_horizon_reaches_past_due_dates_and_long_downtime():
    """首日、锚日从单趟迭代器读出（编码侧流式传入各表已编码的行）。"""
    start, end = datetime(2027, 3, 1), datetime(2027, 3, 13)
    first, last, _rows = solve_calendar_horizon(
        window_start=start,
        window_end_exclusive=end,
        due_days=iter([epoch_day(date.max), epoch_day(date(2027, 2, 10)), epoch_day(date(2027, 4, 1))]),
        days=iter([epoch_day(date(2027, 3, 20)), epoch_day(date(2027, 1, 5))]),
        downtimes=iter([]),
    )
    assert first == epoch_day(date(2027, 1, 5)) - 1
    assert last == epoch_day(date(2027, 3, 20)) + MAX_CALENDAR_DATES - 1
    early, _last, _rows = solve_calendar_horizon(
        window_start=start, window_end_exclusive=end, due_days=[epoch_day(date(2027, 2, 10))], days=[], downtimes=[]
    )
    assert early == epoch_day(date(2027, 2, 11)) - 1
    far = datetime.combine(date.fromordinal(date(2027, 3, 20).toordinal() + 3000), datetime.min.time())
    long_downtime = (0, datetime_to_us(datetime(2027, 3, 25)), datetime_to_us(far))
    _first, extended, rows = solve_calendar_horizon(
        window_start=start,
        window_end_exclusive=end,
        due_days=[],
        days=[epoch_day(date(2027, 3, 20))],
        downtimes=[long_downtime, (0, datetime_to_us(datetime(2020, 1, 1)), datetime_to_us(datetime(2020, 1, 2)))],
    )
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
    first, last, rows = solve_calendar_horizon(
        window_start=start,
        window_end_exclusive=end,
        due_days=[],
        days=[],
        downtimes=[beyond, after_chain, second_push, before, first_push],
    )
    assert first == epoch_day(start.date()) - 1
    assert last == chained + MAX_CALENDAR_DATES - 1
    assert sorted(rows) == [
        wire_codec.DowntimeInputRow(*segment, 0) for segment in (after_chain, first_push, second_push)
    ]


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
    publish_solved_official_plan(
        chassis,
        now=_CHASSIS_NOW,
        batch_codes=[code for code in codes if code not in _NEW_BATCHES],
        stderr_path=chassis.with_name("aps-solver.stderr"),
    )
    pinned = tmp_path_factory.mktemp("wufenchang-pinned") / "aps.db"
    shutil.copyfile(chassis, pinned)
    with open_database(pinned) as conn:
        old = next(code for code in codes if code not in _NEW_BATCHES)
        ref = conn.execute(
            "SELECT ref FROM WorkbenchEntityRefs WHERE kind = 'batch' AND active = 1 AND entity_key = ?", (old,)
        ).fetchone()[0]
        outcome = WorkbenchBatchPinService(conn).set_pin(ref, {"pinned": True}, request_key="solve-wire-pin-000001")
        assert outcome["result"] == "committed", outcome
    return {"free": free, "chassis": chassis, "pinned": pinned}


@pytest.fixture(scope="module")
def greedy(wufenchang_databases, tmp_path_factory) -> Dict[str, Solved]:
    stderr = tmp_path_factory.mktemp("aps-solver") / "aps-solver.stderr"
    scenarios: Dict[str, Tuple[str, Dict[str, Any], Dict[str, Any]]] = {
        "free": ("free", {}, {}),
        "free_stress": ("free", {"start_date": WUFENCHANG_STRESS_START}, {}),
        "chassis": ("chassis", {}, {}),
        "chassis_stress": ("chassis", {"start_date": WUFENCHANG_STRESS_START}, {}),
        "chassis_pinned": ("pinned", {}, {}),
    }
    for name, (priority_weight, due_weight) in _WEIGHTED.items():
        scenarios["free_" + name] = (
            "free",
            {},
            {
                "dispatch_mode": "batch_order",
                "sort_strategy": SortStrategy.WEIGHTED,
                "priority_weight": priority_weight,
                "due_weight": due_weight,
            },
        )
    solved = {}
    for name, (database, settings, config) in scenarios.items():
        with open_database(wufenchang_databases[database]) as conn, business_input(
            conn, dict(stored_settings(conn), **settings), **dict(_GREEDY, **config)
        ) as business:
            solved[name] = solve(business, stderr_path=stderr)
    return solved


def test_wufenchang_requests_cover_every_operation_resource_and_chassis_fill(greedy):
    request, directory = greedy["free"].encoded
    assert len(directory.op_ids) == _OPERATIONS and len(directory.batch_ids) == _BATCHES
    assert list(directory.op_ids) == sorted(directory.op_ids) and len(request.solve_ext_groups) == 12
    assert {row.role for row in request.solve_ops} == {wire_codec.SOLVE_OP_PENDING}
    assert sum(row.external for row in request.solve_ops) == 147 and not request.solve_seeds
    ext_group_sizes = Counter(row.ext_group_idx for row in request.solve_ops if row.has_ext_group)
    assert len(ext_group_sizes) == 12 and sum(ext_group_sizes.values()) == 27 and min(ext_group_sizes.values()) >= 2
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


def card_snapshot(card: SolveCard, scopes: Sequence[SolveScope]) -> Dict[str, Any]:
    rejection = card.rejection
    snapshot: Dict[str, Any] = {
        "role": card.role,
        "valid": card.plan is not None,
        "reused_from": card.reused_from,
        "cut_status": card.cut_status,
        "failure_codes": _counts(row.code for row in card.failures),
        "pre_exclusion_codes": _counts(row.code for row in card.pre_exclusions),
        "rejection": None
        if rejection is None
        else {
            "code": rejection.code,
            "op_id": rejection.op_id,
            "successor_op_id": rejection.successor_op_id,
            "successor_start": _iso(rejection.successor_start),
            "successor_basis": rejection.successor_basis,
        },
    }
    plan = card.plan
    if plan is not None:
        snapshot.update(
            first_found_seq=plan.first_found_seq,
            origin=dict(plan.origin._asdict()),
            metrics={"objective_scope": scopes[plan.scope_index].objective_scope, **plan.metrics._asdict()},
            resources=dict(plan.resources._asdict()),
            fill_op_ids=list(plan.fill_op_ids),
            rush_batches=[[row.batch_id, row.unknown] for row in card.rush_batches],
            result_count=len(plan.results),
        )
    return snapshot


def outcome_snapshot(outcome: SolveOutcome) -> Dict[str, Any]:
    """一次求解除结果行与用时外的全部定型事实（可读、可逐项比对）。"""
    return {
        "selected_card_index": outcome.selected_card_index,
        "budget_decodes": outcome.budget_decodes,
        "consumed_decodes": outcome.consumed_decodes,
        "reused_decodes": outcome.reused_decodes,
        "stop_reason": outcome.stop_reason,
        "first_complete_seq": outcome.first_complete_seq,
        "fill_issue_codes": _counts(_fill_issue_key(row) for row in outcome.fill_issues),
        "directions": [
            {
                "objective": row.objective,
                "status": row.status,
                "allotted_decodes": row.allotted_decodes,
                "consumed_decodes": row.consumed_decodes,
                "first_improvement_seq": row.first_improvement_seq,
                "last_improvement_seq": row.last_improvement_seq,
                "winner_card_index": row.winner_card_index,
                "winner_reason_code": row.winner_reason_code,
                "event_total_count": row.event_total_count,
            }
            for row in outcome.directions
        ],
        "cards": [card_snapshot(card, outcome.scopes) for card in outcome.cards],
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
    snapshot = {
        name: outcome_snapshot(greedy[name].outcome) for name in ("free", "free_stress", "chassis", "chassis_stress")
    }
    for name in _WEIGHTED:
        solved = greedy["free_" + name]
        snapshot["free_" + name] = dict(
            outcome_snapshot(solved.outcome), batch_dispatch_order=batch_dispatch_order(solved)
        )
    return snapshot


def _dump(value: Any, depth: int = 0) -> str:
    """快照的可读写法：字典与含字典的列表逐项换行，其余列表写在一行。"""
    pad = "  " * depth
    if isinstance(value, dict) and value:
        items = [
            f"{pad}  {json.dumps(key, ensure_ascii=False)}: {_dump(item, depth + 1)}" for key, item in value.items()
        ]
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
    free_outcome = greedy["free"].outcome
    (free,) = free_outcome.cards
    assert free.plan is not None and len(free.plan.results) == _OPERATIONS and not free.failures
    free_scope = free_outcome.scopes[free.plan.scope_index]
    assert free.role is None and free_scope.objective_scope == "all_batches"
    assert free_scope.components_known and free_scope.is_complete and len(free_scope.op_ids) == _OPERATIONS
    assert free.plan.metrics.changeover_count > 100 and free.plan.origin.phase == "construct"
    (stress,) = greedy["free_stress"].outcome.cards
    assert stress.plan is not None and stress.failures and stress.plan.metrics.overdue_count > 0
    assert len(stress.plan.results) + len(stress.failures) == _OPERATIONS

    chassis_solved = greedy["chassis"]
    chassis = chassis_solved.outcome
    insert_only, rush, reopt = chassis.cards
    assert [card.role for card in chassis.cards] == ["insert_only", "rush_minimal_shift", "global_reoptimize"]
    assert (
        insert_only.plan is not None and insert_only.plan.fill_op_ids and insert_only.plan.origin.phase == "insert_only"
    )
    assert rush.plan is not None and rush.cut_status == "latest_feasible"
    assert len(rush.plan.fill_op_ids) < len(insert_only.plan.fill_op_ids)
    assert reopt.reused_from == "rush_minimal_shift" and chassis.selected_card_index == 1
    assert reopt.plan is rush.plan
    assert len(chassis_solved.run.response.solve_plans) < len(chassis_solved.run.response.solve_cards)
    for card in chassis.cards:
        assert card.plan is not None
        scope = chassis.scopes[card.plan.scope_index]
        assert scope.objective_scope == "all_batches" and scope.components_known and scope.is_complete
        assert len(scope.op_ids) == _OPERATIONS and len(scope.batch_ids) == _BATCHES
    assert len(insert_only.plan.results) + len(insert_only.plan.fill_op_ids) == _OPERATIONS

    stressed = greedy["chassis_stress"].outcome
    assert stressed.fill_issues and {(type(row), row.code) for row in stressed.fill_issues} == {
        (SolveSeedIssue, wire_codec.PF_SEED_BEFORE_RUN_START)
    }
    assert stressed.cards[0].plan is None
    late = stressed.cards[1]
    assert late.plan is not None and late.cut_status == "all_released_unmet" and late.rush_batches and late.failures

    orders = {name: batch_dispatch_order(greedy["free_" + name]) for name in _WEIGHTED}
    assert all(len(order) == _BATCHES for order in orders.values()) and len(set(map(tuple, orders.values()))) == 2


# ---------------------------------------------------------------------------------------------------------------------
# 业务不变量


def _plan_intervals(
    encoded: EncodedSolve,
) -> Tuple[
    Dict[int, Tuple[datetime, datetime, Optional[str], Optional[str]]],
    Dict[int, Tuple[datetime, datetime, Optional[str], Optional[str]]],
]:
    """请求里的硬底种子与底盘候选原安排：工序编号 → (开工, 完工, 设备, 人员)。"""
    request, directory = encoded

    def key(has: bool, idx: int, names: Sequence[str]) -> Optional[str]:
        return names[idx] if has else None

    seeds = {
        directory.op_ids[row.op_idx]: (
            us_to_datetime(row.start_us),
            us_to_datetime(row.end_us),
            key(row.has_machine, row.machine_idx, directory.machines),
            key(row.has_operator, row.operator_idx, directory.operators),
        )
        for row in request.solve_seeds
    }
    fills = {
        directory.op_ids[row.op_idx]: (
            us_to_datetime(row.start_us),
            us_to_datetime(row.end_us),
            key(row.has_machine, row.machine_idx, directory.machines),
            key(row.has_operator, row.operator_idx, directory.operators),
        )
        for row in request.solve_fills
    }
    return seeds, fills


def _base_occupancy_lanes(encoded: EncodedSolve) -> Dict[Tuple[str, str], List[CapacitySpan]]:
    """按请求独立展开与卡片无关的资源占用闭包（硬底种子分段、范围外历史实占、机台停机）。"""
    request, directory = encoded
    lanes: Dict[Tuple[str, str], List[CapacitySpan]] = {}

    def add_span(
        start_us: int, end_us: int, machine: str, operator: Optional[str], op_key: Any, is_planned: bool
    ) -> None:
        if start_us >= end_us:
            return
        start, end = us_to_datetime(start_us), us_to_datetime(end_us)
        lanes.setdefault(("machine", machine), []).append((start, end, op_key, is_planned))
        if operator is not None:
            lanes.setdefault(("operator", operator), []).append((start, end, op_key, is_planned))

    seg_cursor = 0
    for seed in request.solve_seeds:
        segs = request.solve_seed_segs[seg_cursor : seg_cursor + seed.seg_count]
        seg_cursor += seed.seg_count
        op_row = request.solve_ops[seed.op_idx]
        op_id = directory.op_ids[seed.op_idx]
        if seed.kind == wire_codec.SOLVE_SEED_GROUP_DERIVED or op_row.external:
            assert not segs
            continue
        if seed.kind == wire_codec.SOLVE_SEED_COMPLETED:
            for seg in segs:
                add_span(
                    seg.start_us,
                    seg.end_us,
                    directory.machines[seg.machine_idx],
                    directory.operators[seg.operator_idx],
                    op_id,
                    False,
                )
        elif seed.kind == wire_codec.SOLVE_SEED_CONTINUATION:
            for seg_idx, seg in enumerate(segs):
                add_span(
                    seg.start_us,
                    seg.end_us,
                    directory.machines[seg.machine_idx],
                    directory.operators[seg.operator_idx],
                    op_id,
                    seg_idx == len(segs) - 1,
                )
        elif seed.kind in (wire_codec.SOLVE_SEED_PINNED, wire_codec.SOLVE_SEED_HOLD_WINDOW):
            assert not segs
            assert seed.has_machine and seed.has_operator
            add_span(
                seed.start_us,
                seed.end_us,
                directory.machines[seed.machine_idx],
                directory.operators[seed.operator_idx],
                op_id,
                True,
            )
        else:
            raise AssertionError(f"unexpected solve seed kind: {seed.kind}")
    assert seg_cursor == len(request.solve_seed_segs)

    for row in request.solve_outside:
        add_span(
            row.start_us,
            row.end_us,
            directory.machines[row.machine_idx],
            directory.operators[row.operator_idx],
            row.op_id,
            False,
        )

    for idx, dt in enumerate(request.downtimes):
        add_span(dt.start_us, dt.end_us, directory.machines[dt.machine_idx], None, f"downtime:{idx}", False)

    return lanes


def assert_business_invariants(solved: Solved) -> Counter:
    """每张有效卡的整份安排（硬底种子 + 本卡底盘保留 + 新排结果）的业务不变量；返回各项实际核过的次数。"""
    request, directory = solved.encoded
    op_ids = directory.op_ids
    rows = dict(zip(op_ids, request.solve_ops))
    pending = {op_id for op_id, row in rows.items() if row.role == wire_codec.SOLVE_OP_PENDING}
    preds: Dict[int, Tuple[int, ...]] = {}
    cursor = 0
    for op_id, row in rows.items():
        preds[op_id] = tuple(op_ids[item.pred_op_idx] for item in request.solve_preds[cursor : cursor + row.pred_count])
        cursor += row.pred_count
    seeds, fill_candidates = _plan_intervals(solved.encoded)
    base_lanes = _base_occupancy_lanes(solved.encoded)
    assert len(request.cal_operators) == len(directory.operators)
    operator_caps = {op_key: cal_op.max_machines for op_key, cal_op in zip(directory.operators, request.cal_operators)}
    window_start, window_end = us_to_datetime(request.window_start_us), us_to_datetime(request.window_end_excl_us)
    checked: Counter = Counter()
    peak_operator = 0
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
        lanes: Dict[Tuple[str, str], List[CapacitySpan]] = {key: list(spans) for key, spans in base_lanes.items()}
        for op_id, (start, end, machine, operator) in (*fills.items(), *results.items()):
            if rows[op_id].external:
                assert machine is None and operator is None, (op_id, machine, operator)
            else:
                assert machine is not None and operator is not None, (op_id, machine, operator)
                if start < end:
                    lanes.setdefault(("machine", machine), []).append((start, end, op_id, True))
                    lanes.setdefault(("operator", operator), []).append((start, end, op_id, True))
        for (kind, resource_id), spans in lanes.items():
            capacity = 1 if kind == "machine" else operator_caps[resource_id]
            peak = check_positive_interval_capacity(spans, capacity, resource_label=f"{kind}:{resource_id}")
            checked["resource"] += sum(1 for _start, _end, _op_key, is_planned in spans if is_planned)
            if kind == "operator":
                peak_operator = max(peak_operator, peak)
        arranged = {**seeds, **fills, **results}
        for op_id, (start, _end, _machine, _operator) in arranged.items():
            for pred in preds[op_id]:
                assert pred in arranged, (op_id, pred)
                same_group = (
                    rows[pred].has_ext_group
                    and rows[op_id].has_ext_group
                    and (rows[pred].ext_group_idx == rows[op_id].ext_group_idx)
                )
                if not same_group:
                    assert arranged[pred][1] <= start, (pred, op_id)
                    checked["precedence"] += 1
    checked["peak_operator_concurrency"] = peak_operator
    return checked


@pytest.mark.parametrize("name", ("free", "free_stress", "chassis", "chassis_stress", "chassis_pinned"))
def test_wufenchang_greedy_results_keep_business_invariants(greedy, name):
    checked = assert_business_invariants(greedy[name])
    assert checked["window"] > 0 and checked["positive"] > 0 and checked["resource"] > 0
    assert checked["precedence"] > 700
    if name in ("chassis", "chassis_pinned"):
        assert checked["retained"] > 0


def test_wufenchang_parallel_operator_capacity(wufenchang_databases, tmp_path):
    """五分厂全活跃人员设 K=2 真实求解：93 批 858 工序零失败全排完，不变量全过且实证人员并发峰值 >= 2。"""
    database = tmp_path / "aps.db"
    shutil.copyfile(wufenchang_databases["free"], database)
    with open_database(database) as conn:
        updated = conn.execute("UPDATE Operators SET max_concurrent_machines = 2 WHERE status = 'active'").rowcount
        assert updated > 0
        conn.commit()
        with business_input(conn, stored_settings(conn), **_GREEDY) as business:
            solved = solve(business, stderr_path=tmp_path / "aps-solver.stderr")
    request, directory = solved.encoded
    assert len(directory.batch_ids) == _BATCHES and len(directory.op_ids) == _OPERATIONS
    assert any(op.max_machines == 2 for op in request.cal_operators)
    (card,) = solved.outcome.cards
    assert card.plan is not None and not card.failures and not card.pre_exclusions
    assert len(card.plan.results) == _OPERATIONS
    checked = assert_business_invariants(solved)
    assert checked["window"] == _OPERATIONS and checked["resource"] > 0 and checked["precedence"] > 700
    assert checked["peak_operator_concurrency"] >= 2


def _pick_k2_execution_targets(conn: Any) -> Tuple[str, Tuple[str, str, str], Any, Any, Any]:
    """选一位拥有至少 3 台同工种在用授权设备的活跃人员，以及 3 批首道工序同属该工种的底盘批次。"""
    op_type_rows = conn.execute(
        """
        SELECT om.operator_id, mot.op_type_id, om.machine_id
        FROM OperatorMachine om
        JOIN MachineOpTypes mot ON mot.machine_id = om.machine_id
        JOIN Operators op ON op.operator_id = om.operator_id
        JOIN Machines m ON m.machine_id = om.machine_id
        WHERE op.status = 'active' AND m.status = 'active'
        ORDER BY om.operator_id, mot.op_type_id, om.machine_id
        """
    ).fetchall()
    machines_by_pair: Dict[Tuple[str, str], List[str]] = {}
    for row in op_type_rows:
        machines_by_pair.setdefault((row["operator_id"], row["op_type_id"]), []).append(row["machine_id"])
    first_ops = conn.execute(
        """
        SELECT s.op_id, s.task_ref, o.batch_id, o.op_type_id, b.quantity,
               (SELECT COUNT(*) FROM BatchOperations bo WHERE bo.batch_id = o.batch_id) AS op_count
        FROM Schedule s
        JOIN BatchOperations o ON o.id = s.op_id
        JOIN Batches b ON b.batch_id = o.batch_id
        WHERE s.version = 1 AND o.source = 'internal'
          AND o.seq = (SELECT MIN(bo.seq) FROM BatchOperations bo WHERE bo.batch_id = o.batch_id)
        ORDER BY op_count, o.batch_id
        """
    ).fetchall()
    first_ops_by_type: Dict[str, List[Any]] = {}
    for row in first_ops:
        if row["op_count"] >= 2:
            first_ops_by_type.setdefault(row["op_type_id"], []).append(row)
    for (actor_id, op_type_id), machine_ids in machines_by_pair.items():
        batch_rows = first_ops_by_type.get(op_type_id, [])
        if len(machine_ids) >= 3 and len(batch_rows) >= 3 and any(row["quantity"] >= 2 for row in batch_rows):
            cont_row = next(row for row in batch_rows if row["quantity"] >= 2)
            others = [row for row in batch_rows if row["batch_id"] != cont_row["batch_id"]]
            return actor_id, (machine_ids[0], machine_ids[1], machine_ids[2]), others[1], cont_row, others[0]
    raise AssertionError("no operator with 3 authorized machines and 3 eligible batches")


def test_wufenchang_k2_completed_continuation_and_outside_occupancies(wufenchang_databases, tmp_path):
    """五分厂 K=2 现场实占契约：通过真实生产报工与进度入口注入已完工分段（Completed）、在制续占（Continuation）
    与整批结案范围外历史实占（unbound solve_outside），让同一 K=2 人员 08:00-10:00 出现 3 段纯历史重叠，
    经真实生产编码 + aps-solver 求解，在 assert_business_invariants 中真实走通历史豁免与占槽校验。"""
    database = tmp_path / "aps.db"
    shutil.copyfile(wufenchang_databases["chassis"], database)
    report_now = datetime(2026, 12, 22, 11, 0)
    with open_database(database) as conn:
        assert conn.execute("UPDATE Operators SET max_concurrent_machines = 2 WHERE status = 'active'").rowcount > 0
        conn.commit()
        actor_id, (m_done, m_cont, m_out), done_row, cont_row, out_row = _pick_k2_execution_targets(conn)
        refs = {
            (row[0], row[1]): str(row[2])
            for row in conn.execute("SELECT kind, entity_key, ref FROM WorkbenchEntityRefs WHERE active = 1")
        }
        cont_op_ref = str(
            conn.execute(
                "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active = 1 AND source_key = ?", (str(cont_row["op_id"]),)
            ).fetchone()[0]
        )
        writer = WorkbenchProductionReportService(
            conn, clock=lambda: report_now, actor_provider=lambda: "local-os-user"
        )
        progress = WorkbenchExecutionProgressService(
            conn, clock=lambda: report_now, actor_provider=lambda: "local-os-user"
        )
        req_seq = 0

        def report_create(task_ref: str, payload: Dict[str, Any]) -> None:
            nonlocal req_seq
            req_seq += 1
            with writer.ledger.read_snapshot() as scope:
                op_ref = writer.ledger.repo.task_headers({task_ref})[task_ref]["operation_ref"]
                proj = project_loaded_operation(writer.ledger.load(scope, (op_ref,), include_history=False), op_ref)
            expected_summary = {
                "task_ref": task_ref,
                "execution_state": proj.execution_state,
                "active_report_count": len(proj.reports),
                "known_completed_quantity": proj.known_completed_quantity,
                "unknown_quantity_count": proj.unknown_record_count,
                "open_pause_ref": None if proj.open_pause is None else proj.open_pause.pause_ref,
            }
            res = writer.execute(
                "create",
                task_ref,
                {**payload, "expected_summary": expected_summary},
                request_key=f"solve-wire-k2-exec-{req_seq:04d}",
            )
            assert res["result"] == "committed", res

        actor_ref = refs["operator", actor_id]
        # 1) Completed 分段：batch_done 首道自制 08:00-10:00 完工（后道仍待排，留在求解范围内）。
        report_create(
            done_row["task_ref"],
            {
                "actual_start": "2026-12-21T08:00:00",
                "actual_end": "2026-12-21T10:00:00",
                "completed_quantity": done_row["quantity"],
                "effective_processing_hours": 2.0,
                "actual_machine_ref": refs["machine", m_done],
                "actual_operator_ref": actor_ref,
                "remark": "",
            },
        )
        # 2) Continuation 续占分段：batch_cont 首道自制 08:00-10:00 闭合历史 + 10:30 开工在制 + ETA 14:00 尾段。
        cont_machine_ref = refs["machine", m_cont]
        report_create(
            cont_row["task_ref"],
            {
                "actual_start": "2026-12-21T08:00:00",
                "actual_end": "2026-12-21T10:00:00",
                "completed_quantity": 1,
                "effective_processing_hours": 2.0,
                "actual_machine_ref": cont_machine_ref,
                "actual_operator_ref": actor_ref,
                "remark": "",
            },
        )
        report_create(
            cont_row["task_ref"],
            {
                "actual_start": "2026-12-21T10:30:00",
                "actual_machine_ref": cont_machine_ref,
                "actual_operator_ref": actor_ref,
                "remark": "",
            },
        )
        est = progress.set_finish_estimate(
            cont_op_ref,
            {
                "task_ref": cont_row["task_ref"],
                "execution_state": "partial",
                "previous_estimated_finish_at": None,
                "estimated_finish_at": "2026-12-22T14:00:00",
                "declared_operator": "班长",
            },
            request_key="solve-wire-k2-eta-0001",
        )
        assert est["result"] == "committed", est

        # 3) 未绑定 solve_outside：将 batch_out 整批报完结案（首道 08:00-10:45：08:00-10:00 与前两段叠加形成
        #    K=2 下 3 段纯历史重叠，10:30-10:45 跨过续占尾段起点进入 solve_outside 并与续占尾段合法并存）。
        out_ops = conn.execute(
            """
            SELECT s.op_id, s.task_ref, s.machine_id, s.operator_id, o.source
            FROM Schedule s JOIN BatchOperations o ON o.id = s.op_id
            WHERE s.version = 1 AND o.batch_id = ? ORDER BY o.seq
            """,
            (out_row["batch_id"],),
        ).fetchall()
        assert len(out_ops) >= 2
        tail_cursor = datetime(2026, 12, 21, 10, 45)
        for row in out_ops:
            if row["op_id"] == out_row["op_id"]:
                seg_start, seg_end = datetime(2026, 12, 21, 8, 0), datetime(2026, 12, 21, 10, 45)
                machine_id, operator_id, hours = m_out, actor_id, 2.0
            else:
                seg_start, seg_end = tail_cursor, tail_cursor + timedelta(seconds=30)
                tail_cursor = seg_end
                machine_id, operator_id, hours = row["machine_id"], row["operator_id"], 0.005
            payload: Dict[str, Any] = {
                "actual_start": seg_start.isoformat(),
                "actual_end": seg_end.isoformat(),
                "completed_quantity": out_row["quantity"],
                "remark": "",
            }
            if row["source"] == "internal":
                payload.update(
                    effective_processing_hours=hours,
                    actual_machine_ref=refs["machine", machine_id],
                    actual_operator_ref=refs["operator", operator_id],
                )
            report_create(row["task_ref"], payload)
        conn.commit()

        settings = dict(stored_settings(conn), start_date="2026-12-22")
        with business_input(conn, settings, evaluated_at=report_now, **_GREEDY) as business:
            solved = solve(business, stderr_path=tmp_path / "aps-solver.stderr")

    request, directory = solved.encoded
    seed_kinds = {seed.kind for seed in request.solve_seeds}
    assert {wire_codec.SOLVE_SEED_COMPLETED, wire_codec.SOLVE_SEED_CONTINUATION} <= seed_kinds
    assert len(request.solve_seed_segs) >= 3
    assert request.solve_outside
    assert out_row["op_id"] not in set(directory.op_ids)
    assert any(occ.op_id == out_row["op_id"] for occ in request.solve_outside)
    base = _base_occupancy_lanes(solved.encoded)
    actor_spans = base[("operator", actor_id)]
    t_hist = datetime(2026, 12, 21, 9, 0)
    assert {(op_key, is_planned) for start, end, op_key, is_planned in actor_spans if start <= t_hist < end} == {
        (done_row["op_id"], False),
        (cont_row["op_id"], False),
        (out_row["op_id"], False),
    }
    t_tail = datetime(2026, 12, 21, 10, 35)
    assert {(op_key, is_planned) for start, end, op_key, is_planned in actor_spans if start <= t_tail < end} == {
        (cont_row["op_id"], True),
        (out_row["op_id"], False),
    }
    assert check_positive_interval_capacity(actor_spans, 2, resource_label=f"operator:{actor_id}") == 1
    with pytest.raises(RuntimeError, match="并发占用超出容量 2（并发 4）"):
        check_positive_interval_capacity(
            [*actor_spans, (t_hist, datetime(2026, 12, 21, 9, 30), "probe_planned", True)],
            2,
            resource_label=f"operator:{actor_id}",
        )
    assert any(card.plan is not None for card in solved.outcome.cards)
    checked = assert_business_invariants(solved)
    assert checked["retained"] > 0 and checked["resource"] > 0 and checked["precedence"] > 600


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
    expected = (
        metrics.failed_ops,
        *(_CARD_METRICS[key](metrics) for key in OBJECTIVE_SPECS[direction.objective].metric_keys),
    )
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
def test_improve_tier_is_deterministic_across_gomaxprocs_and_never_worse(
    wufenchang_databases, database, tier, tmp_path
):
    with open_database(wufenchang_databases[database]) as conn, business_input(
        conn, stored_settings(conn), search_depth_tier=tier, **_IMPROVE
    ) as business:
        runs = [solve(business, stderr_path=tmp_path / "aps-solver.stderr", gomaxprocs=procs) for procs in _GOMAXPROCS]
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
            runs = [solve(business, stderr_path=stderr, gomaxprocs=procs) for procs in _GOMAXPROCS]
    request = greedy_run.encoded.request
    assert request.graph_search_enabled
    (only,) = greedy_run.outcome.cards
    assert only.plan is not None and len(only.plan.results) == _OPERATIONS
    assert greedy_run.outcome.stop_reason == "greedy_single_construction" and greedy_run.outcome.consumed_decodes == 1
    assert runs[0].encoded.request.graph_search_enabled
    assert_improve_holds(runs)
    graph_ready = [
        stage.decodes
        for direction in runs[0].outcome.directions
        for stage in direction.stages
        if stage.phase == "graph_ready"
    ]
    assert graph_ready and sum(graph_ready) > 0


# ---------------------------------------------------------------------------------------------------------------------
# 跨语言诊断流（独立于可跳过的本地大型黄金夹具）：核对混合不可用卡 / 被拒卡 / 有效方案卡下的逐卡永久工序编号、
# 原因码、截止时间与隔离根，锁定 Go 响应与 Python 解码两端的方案段优先 + 拒绝段后缀流顺序契约。

_DIAG_DAY0 = epoch_day(date(2026, 9, 9))
_DIAG_DAY_BASE_US = _DIAG_DAY0 * DAY_US


def _diag_op(
    batch_idx: int,
    op_id: int,
    seq: int,
    rank: int,
    *,
    role: int = wire_codec.SOLVE_OP_PENDING,
    work_us: int = HOUR_US,
    has_operator: bool = False,
    operator_idx: int = 0,
    has_first_start: bool = False,
    first_start_us: int = 0,
    pred_count: int = 0,
) -> wire_codec.SolveOpRow:
    return wire_codec.SolveOpRow(
        batch_idx=batch_idx,
        op_id=op_id,
        seq=seq,
        ref_rank=rank,
        order_rank=rank,
        role=role,
        external=False,
        point_eligible=False,
        has_work_type=True,
        work_type_idx=0,
        has_ext_group=False,
        ext_group_idx=0,
        has_machine=False,
        machine_idx=0,
        has_operator=has_operator,
        operator_idx=operator_idx,
        work_us=work_us,
        has_material_day=False,
        material_day=0,
        has_exec_release=False,
        exec_release_us=0,
        has_first_start=has_first_start,
        first_start_us=first_start_us,
        pred_count=pred_count,
    )


def test_chassis_failure_stream_preserves_per_card_op_ids_and_codes(tmp_path):
    """混合不可用 A 卡 + 被拒 B 卡 + 有效 C 卡：经真实 aps-solver 求解与 decode_solve_outcome 核对每张卡的失败永久
    工序编号与原因码（A 无诊断，B=[10, 40]，C=[40]），防止方案段与拒绝段诊断流错位串卡。"""
    window_start = _DIAG_DAY_BASE_US + 8 * HOUR_US
    request = wire_codec.SolveRequest(
        algo_mode=wire_codec.SOLVE_ALGO_GREEDY,
        search_depth_tier=wire_codec.SOLVE_DEPTH_FAST,
        objective=wire_codec.SOLVE_OBJ_MIN_OVERDUE,
        dispatch_mode=wire_codec.SOLVE_DISPATCH_SGS,
        sort_strategy=wire_codec.SOLVE_SORT_DUE,
        dispatch_rule=wire_codec.SOLVE_RULE_SLACK,
        auto_assign=True,
        priority_weight=160,
        due_weight=160,
        machine_count=2,
        operator_count=1,
        cal_first_day=_DIAG_DAY0 - 1,
        cal_last_day=_DIAG_DAY0 + 2,
        window_start_us=window_start,
        window_end_excl_us=_DIAG_DAY_BASE_US + DAY_US,
        cal_period_sets=[wire_codec.CalPeriodSetRow(1)],
        cal_periods=[wire_codec.CalPeriodRow(480, 1020)],
        cal_machines=[
            wire_codec.CalMachineRow(wire_codec.CAL_RESOURCE_ACTIVE),
            wire_codec.CalMachineRow(wire_codec.CAL_RESOURCE_ACTIVE),
        ],
        cal_operators=[wire_codec.CalOperatorRow(wire_codec.CAL_RESOURCE_ACTIVE, wire_codec.CAL_SHIFT_NONE, 0, 1)],
        qual_machine_types=[wire_codec.RcMachineTypeInputRow(0, 0), wire_codec.RcMachineTypeInputRow(1, 1)],
        solve_authorizations=[
            wire_codec.SolveAuthorizationRow(0, 0, True, wire_codec.SOLVE_SKILL_EXPERT),
            wire_codec.SolveAuthorizationRow(1, 0, False, wire_codec.SOLVE_SKILL_NORMAL),
        ],
        qual_operators=[wire_codec.RcOperatorInputRow(False)],
        solve_batches=[
            wire_codec.SolveBatchRow(
                wire_codec.SOLVE_PRIORITY_NORMAL, True, _DIAG_DAY0, False, 0, window_start, True, False, 0
            ),
            wire_codec.SolveBatchRow(
                wire_codec.SOLVE_PRIORITY_NORMAL, True, _DIAG_DAY0, False, 0, window_start, True, False, 0
            ),
            wire_codec.SolveBatchRow(
                wire_codec.SOLVE_PRIORITY_NORMAL, True, _DIAG_DAY0, False, 0, window_start, False, False, 0
            ),
        ],
        solve_ops=[
            _diag_op(0, 10, 1, 0, work_us=HOUR_US),
            _diag_op(
                0,
                20,
                2,
                1,
                role=wire_codec.SOLVE_OP_HARD_SEED,
                work_us=0,
                has_first_start=True,
                first_start_us=_DIAG_DAY_BASE_US + 10 * HOUR_US,
                pred_count=1,
            ),
            _diag_op(1, 30, 1, 2, work_us=2 * HOUR_US),
            _diag_op(2, 40, 1, 3, work_us=12 * HOUR_US),
        ],
        solve_preds=[wire_codec.SolvePredRow(0)],
        solve_seeds=[
            wire_codec.SolveSeedRow(
                op_idx=1,
                kind=wire_codec.SOLVE_SEED_COMPLETED,
                has_machine=True,
                machine_idx=0,
                has_operator=True,
                operator_idx=0,
                start_us=_DIAG_DAY_BASE_US + 10 * HOUR_US,
                end_us=_DIAG_DAY_BASE_US + 11 * HOUR_US,
                seg_count=1,
            )
        ],
        solve_seed_segs=[
            wire_codec.SolveSeedSegRow(
                machine_idx=0,
                operator_idx=0,
                start_us=_DIAG_DAY_BASE_US + 10 * HOUR_US,
                end_us=_DIAG_DAY_BASE_US + 11 * HOUR_US,
            )
        ],
        # op 10 原底盘落在只做工种 1 的 M1 上使 A 卡不可用；op 30 原底盘占满 M0 08:00-10:00 使 B 卡上 op 10 无法赶上 op 20。
        solve_fills=[
            wire_codec.SolveFillRow(
                op_idx=0,
                start_us=_DIAG_DAY_BASE_US + 8 * HOUR_US,
                end_us=_DIAG_DAY_BASE_US + 9 * HOUR_US,
                has_machine=True,
                machine_idx=1,
                has_operator=True,
                operator_idx=0,
            ),
            wire_codec.SolveFillRow(
                op_idx=2,
                start_us=_DIAG_DAY_BASE_US + 8 * HOUR_US,
                end_us=_DIAG_DAY_BASE_US + 10 * HOUR_US,
                has_machine=True,
                machine_idx=0,
                has_operator=True,
                operator_idx=0,
            ),
        ],
    )
    directory = SolveDirectory(
        op_ids=(10, 20, 30, 40),
        batch_ids=("B1", "B2", "B3"),
        machines=("M0", "M1"),
        operators=("O0",),
        fill_op_ids=(10, 30),
    )
    run = run_solve(request, stderr_path=tmp_path / "aps-solver.stderr")
    outcome = decode_solve_outcome(run.response, directory, elapsed_us=run.elapsed_us)

    assert len(run.response.solve_plans) == 1 and len(run.response.solve_card_rejections) == 1
    assert len(run.response.solve_failures) == 3
    assert outcome.selected_card_index == 2
    card_a, card_b, card_c = outcome.cards
    assert (card_a.role, card_a.plan, card_a.rejection, card_a.failures, card_a.pre_exclusions) == (
        "insert_only",
        None,
        None,
        (),
        (),
    )
    assert card_b.role == "rush_minimal_shift" and card_b.plan is None and card_b.rejection is not None
    assert (
        card_b.rejection.code,
        card_b.rejection.op_id,
        card_b.rejection.successor_op_id,
        card_b.rejection.successor_start,
        card_b.rejection.successor_basis,
    ) == (
        "candidate_predecessor_blocked_by_fixed_successor",
        10,
        20,
        datetime(2026, 9, 9, 10, 0),
        "actual",
    )
    assert [(row.op_id, row.code) for row in card_b.failures] == [
        (10, "fixed_successor_deadline_exceeded"),
        (40, "auto_assign_window_blocked"),
    ]
    assert card_c.role == "global_reoptimize" and card_c.plan is not None and card_c.rejection is None
    assert sorted(row.op_id for row in card_c.plan.results) == [10, 30]
    assert [(row.op_id, row.code) for row in card_c.failures] == [(40, "auto_assign_window_blocked")]


def test_chassis_pre_exclusion_stream_preserves_per_card_op_ids_deadlines_and_roots(tmp_path):
    """混合被拒 A/B 卡 + 有效 C 卡：经真实 aps-solver 求解与 decode_solve_outcome 核对每张卡的求解前预隔离永久工序编号、
    原因码、固定后道截止时间与 40 → 30 隔离根（A/B=[10, 30, 40]，C=[30, 40]）。"""
    window_start = _DIAG_DAY_BASE_US + 8 * HOUR_US
    request = wire_codec.SolveRequest(
        algo_mode=wire_codec.SOLVE_ALGO_GREEDY,
        search_depth_tier=wire_codec.SOLVE_DEPTH_FAST,
        objective=wire_codec.SOLVE_OBJ_MIN_OVERDUE,
        dispatch_mode=wire_codec.SOLVE_DISPATCH_SGS,
        sort_strategy=wire_codec.SOLVE_SORT_PRIORITY,
        dispatch_rule=wire_codec.SOLVE_RULE_SLACK,
        auto_assign=True,
        priority_weight=160,
        due_weight=160,
        machine_count=1,
        operator_count=2,
        cal_first_day=_DIAG_DAY0 - 1,
        cal_last_day=_DIAG_DAY0 + 3,
        window_start_us=window_start,
        window_end_excl_us=_DIAG_DAY_BASE_US + 2 * DAY_US,
        # 时段集 0 为日班 08:00-17:00，时段集 1 为空班次（给视界内全休人员 O1）。
        cal_period_sets=[wire_codec.CalPeriodSetRow(1), wire_codec.CalPeriodSetRow(0)],
        cal_periods=[wire_codec.CalPeriodRow(480, 1020)],
        cal_shift_profiles=[wire_codec.CalShiftProfileRow(_DIAG_DAY0 - 1, 1)],
        cal_shift_days=[wire_codec.CalShiftDayRow(1)],
        cal_machines=[wire_codec.CalMachineRow(wire_codec.CAL_RESOURCE_ACTIVE)],
        cal_operators=[
            wire_codec.CalOperatorRow(wire_codec.CAL_RESOURCE_ACTIVE, wire_codec.CAL_SHIFT_NONE, 0, 1),
            wire_codec.CalOperatorRow(wire_codec.CAL_RESOURCE_ACTIVE, wire_codec.CAL_SHIFT_PROFILE, 0, 1),
        ],
        qual_machine_types=[wire_codec.RcMachineTypeInputRow(0, 0)],
        solve_authorizations=[
            wire_codec.SolveAuthorizationRow(0, 0, True, wire_codec.SOLVE_SKILL_EXPERT),
            wire_codec.SolveAuthorizationRow(0, 1, False, wire_codec.SOLVE_SKILL_NORMAL),
        ],
        qual_operators=[wire_codec.RcOperatorInputRow(False), wire_codec.RcOperatorInputRow(False)],
        solve_batches=[
            wire_codec.SolveBatchRow(
                wire_codec.SOLVE_PRIORITY_NORMAL, True, _DIAG_DAY0 + 2, False, 0, window_start, True, False, 0
            ),
            wire_codec.SolveBatchRow(
                wire_codec.SOLVE_PRIORITY_NORMAL, True, _DIAG_DAY0 + 2, False, 0, window_start, False, False, 0
            ),
        ],
        solve_ops=[
            _diag_op(0, 10, 1, 0, work_us=HOUR_US, has_operator=True, operator_idx=0),
            _diag_op(0, 20, 2, 1, work_us=HOUR_US, has_operator=True, operator_idx=0, pred_count=1),
            _diag_op(1, 30, 1, 2, work_us=HOUR_US, has_operator=True, operator_idx=1),
            _diag_op(1, 40, 2, 3, work_us=HOUR_US, has_operator=True, operator_idx=0, pred_count=1),
        ],
        solve_preds=[wire_codec.SolvePredRow(0), wire_codec.SolvePredRow(2)],
        # op 20 保留原安排 08:00-09:00，使前道 op 10 在 A/B 卡上求解前即被固定后道截止隔离。
        solve_fills=[
            wire_codec.SolveFillRow(
                op_idx=1,
                start_us=_DIAG_DAY_BASE_US + 8 * HOUR_US,
                end_us=_DIAG_DAY_BASE_US + 9 * HOUR_US,
                has_machine=True,
                machine_idx=0,
                has_operator=True,
                operator_idx=0,
            )
        ],
    )
    directory = SolveDirectory(
        op_ids=(10, 20, 30, 40),
        batch_ids=("B1", "B2"),
        machines=("M0",),
        operators=("O0", "O1"),
        fill_op_ids=(20,),
    )
    run = run_solve(request, stderr_path=tmp_path / "aps-solver.stderr")
    outcome = decode_solve_outcome(run.response, directory, elapsed_us=run.elapsed_us)

    assert len(run.response.solve_plans) == 1 and len(run.response.solve_card_rejections) == 2
    assert len(run.response.solve_card_pre_exclusions) == 8
    assert outcome.selected_card_index == 2
    card_a, card_b, card_c = outcome.cards
    expected_rejected_pre = [
        (10, "fixed_successor_deadline_exceeded", datetime(2026, 9, 9, 8, 0), None),
        (30, "calendar_no_working_time", None, None),
        (40, "predecessor_excluded", None, 30),
    ]
    for card, role in ((card_a, "insert_only"), (card_b, "rush_minimal_shift")):
        assert card.role == role and card.plan is None and card.rejection is not None
        assert (
            card.rejection.code,
            card.rejection.op_id,
            card.rejection.successor_op_id,
            card.rejection.successor_start,
            card.rejection.successor_basis,
        ) == (
            "candidate_predecessor_blocked_by_fixed_successor",
            10,
            20,
            datetime(2026, 9, 9, 8, 0),
            "baseline_fill",
        )
        assert [(row.op_id, row.code, row.deadline, row.root_op_id) for row in card.pre_exclusions] == (
            expected_rejected_pre
        )
    assert card_c.role == "global_reoptimize" and card_c.plan is not None and card_c.rejection is None
    assert sorted(row.op_id for row in card_c.plan.results) == [10, 20]
    assert [(row.op_id, row.code, row.deadline, row.root_op_id) for row in card_c.pre_exclusions] == [
        (30, "calendar_no_working_time", None, None),
        (40, "predecessor_excluded", None, 30),
    ]
