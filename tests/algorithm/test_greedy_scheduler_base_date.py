"""回归测试：生产解码入口把 start_dt 的 date() 作为 base_date 传给排序器（用于 ready/due 等相对日期计算），且 WEIGHTED 策略下用该 base_date 排序——due_weight=1.0 时交期更早的批次（B_early）排在更晚的（A_late）之前。"""

from __future__ import annotations

import sys
from datetime import date, datetime

from tests._support.paths import REPO_ROOT_STR as REPO_ROOT

if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

import core.algorithms.greedy.dispatch.route as greedy_route_module
import core.algorithms.greedy.scheduler as greedy_scheduler_module
from core.algorithm_contracts.sort_strategies import WeightedParams
from core.algorithms.greedy.scheduler import GreedyScheduler
from core.models.enums import SortStrategy
from tests._support.algo_operations import make_algo_op, make_batch
from tests._support.optimizer_graph_ready_benchmark import ContinuousCalendar
from tests._support.schedule_decode import config_snapshot, production_decode


class _SpySorter:
    def __init__(self, captured):
        self._captured = captured

    def sort(self, batches, *, base_date=None):
        self._captured["base_date"] = base_date
        return list(batches)

    def get_name(self) -> str:
        return "spy_sorter"


def test_greedy_scheduler_passes_start_dt_date_to_sorter(monkeypatch):
    captured = {}

    def _fake_create(cls, strategy, weights):
        captured["strategy"] = strategy
        captured["weights"] = weights
        return _SpySorter(captured)

    monkeypatch.setattr(greedy_scheduler_module.StrategyFactory, "create", classmethod(_fake_create))

    scheduler = GreedyScheduler(calendar_service=ContinuousCalendar(), config_service=config_snapshot())
    start_dt = datetime(2032, 1, 2, 8, 30, 0)

    production_decode(
        scheduler,
        operations=[],
        batches={},
        strategy=SortStrategy.WEIGHTED,
        strategy_params=WeightedParams(priority_weight=0.4, due_weight=0.5),
        start_dt=start_dt,
    )

    assert captured["strategy"] == SortStrategy.WEIGHTED
    assert captured["weights"] == WeightedParams(priority_weight=0.4, due_weight=0.5)
    assert captured["base_date"] == start_dt.date()


def test_greedy_scheduler_weighted_order_uses_start_dt_base_date(monkeypatch):
    captured = {}

    def _fake_dispatch_batch_order(*args, **kwargs):
        captured["sorted_batch_ids"] = [op.batch_id for op in kwargs["sorted_ops"]]

    monkeypatch.setattr(greedy_route_module, "dispatch_batch_order", _fake_dispatch_batch_order)

    scheduler = GreedyScheduler(calendar_service=ContinuousCalendar(), config_service=config_snapshot())
    start_dt = datetime(2032, 1, 4, 8, 0, 0)

    batches = {
        "A_late": make_batch(batch_id="A_late", due_date=date(2032, 1, 6)),
        "B_early": make_batch(batch_id="B_early", due_date=date(2032, 1, 5)),
    }

    operations = [make_algo_op(id=1, batch_id="A_late"), make_algo_op(id=2, batch_id="B_early")]

    production_decode(
        scheduler,
        operations=operations,
        batches=batches,
        strategy=SortStrategy.WEIGHTED,
        strategy_params=WeightedParams(priority_weight=0.0, due_weight=1.0),
        start_dt=start_dt,
    )

    assert captured["sorted_batch_ids"][:2] == ["B_early", "A_late"]
