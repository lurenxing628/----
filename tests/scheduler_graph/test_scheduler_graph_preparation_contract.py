"""守护排产前的工序图准备：普通工序与分件工序只在建边上不同，计时、分析、投影和 networkx 不可用处理共用一条路；
on 模式图不可用在排产前停止，未知异常不被吞掉；关键路径与按分件各自成链保持原口径。"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from time import monotonic
from types import SimpleNamespace
from typing import Any, Dict, List, Tuple

import pytest

from core.algorithm_contracts.resource_pool import DISABLED_RESOURCE_POOL
from core.algorithm_contracts.types import ScheduleResult, ScheduleSummary
from core.algorithms.greedy.scheduler import GreedyScheduler
from core.errors import ValidationError
from core.models.batch import Batch
from core.models.enums import SortStrategy
from core.models.schedule_config_runtime_snapshot import ScheduleConfigSnapshot
from core.services.scheduler.calendar.engine import CalendarEngine
from core.services.scheduler.graph.nx_runtime import NetworkXUnavailable
from core.services.scheduler.run import schedule_candidate_runner, schedule_graph_report
from core.services.scheduler.run.freeze_window import FreezeWindowOutcome
from core.services.scheduler.run.schedule_candidate_runner import run_candidate_comparison
from core.services.scheduler.run.schedule_graph_report import prepare_schedule_graph_for_dispatch
from core.services.scheduler.run.schedule_input_contracts import (
    SeedPreparation,
    SolverInput,
    SolverResources,
)
from core.services.workbench.facts.piece_scope import build_piece_adoption_scope
from core.services.workbench.facts.retention import RetentionSource
from tests._support.algo_operations import make_algo_op
from tests._support.schedule_decode import NO_END_DATE, required_hours_by_op_id


def _make_dt(hours: int) -> datetime:
    return datetime(2026, 1, 1, 8, 0, 0) + timedelta(hours=hours)


def _config(mode: str) -> ScheduleConfigSnapshot:
    return ScheduleConfigSnapshot(
        sort_strategy=SortStrategy.PRIORITY_FIRST,
        priority_weight=0.4,
        due_weight=0.5,
        dispatch_mode="batch_order",
        dispatch_rule="slack",
        auto_assign_enabled=False,
        algo_mode="greedy",
        time_budget_seconds=5,
        objective="min_overdue",
        freeze_window_enabled=False,
        freeze_window_days=0,
        graph_analysis_mode=mode,
    )


def _solver_input(algo_ops: List[Any], batches: Dict[str, Batch], config: ScheduleConfigSnapshot,
                  predecessors: Dict[int, Tuple[int, ...]]) -> SolverInput:
    seeds = SeedPreparation(
        frozen_op_ids=set(),
        seed_results=[],
        freeze=FreezeWindowOutcome(disabled_reason="config_disabled"),
        to_schedule=list(algo_ops),
        historical_occupancies=(), unscheduled_external_seed_by_op={},
        retention_source_by_op_id={op.id: RetentionSource.NONE for op in algo_ops},
    )
    return SolverInput(
        batches=batches,
        algo_ops=algo_ops,
        to_schedule=list(algo_ops),
        config=config,
        start=datetime(2026, 1, 1, 8, 0, 0),
        end_date=NO_END_DATE,
        readiness_gate_enabled=True,
        seeds=seeds,
        required_hours_by_op_id=required_hours_by_op_id(algo_ops, batches),
        predecessors=predecessors,
    )


def _schedule_input(mode: str) -> SolverInput:
    algo_ops = [make_algo_op(id=1, op_code="OP-B001-010", batch_id="B001", seq=10, op_type_name="车削")]
    batches = {"B001": Batch(batch_id="B001", part_no="P001", quantity=1, due_date="2026-01-02")}
    return _solver_input(algo_ops, batches, _config(mode), {})


def _piece_schedule_input() -> SolverInput:
    """共同工序 → 两个分件各一道 → 汇合工序；前道边经真实分件准入构造。配置关闭图分析也照样按 on 启用。"""
    algo_ops = [
        make_algo_op(id=1, op_code="CUT", batch_id="B001", seq=10),
        make_algo_op(id=2, op_code="MILL-A", batch_id="B001", piece_id="P1", seq=20),
        make_algo_op(id=3, op_code="MILL-B", batch_id="B001", piece_id="P2", seq=20),
        make_algo_op(id=4, op_code="JOIN", batch_id="B001", seq=30),
    ]
    batches = {"B001": Batch(batch_id="B001", part_no="P001", quantity=2, due_date="2026-01-03")}
    scope = build_piece_adoption_scope(
        [{"id": op.id, "batch_id": op.batch_id, "piece_id": op.piece_id, "seq": op.seq} for op in algo_ops],
        {"B001": 2},
    )
    predecessors = {work.op_id: tuple(work.predecessor_op_ids) for work in scope.operations}
    return _solver_input(algo_ops, batches, replace(_config("off"), dispatch_mode="sgs"), predecessors)


def _solver_resources() -> SolverResources:
    return SolverResources(
        calendar_engine=CalendarEngine(),
        downtime_map={},
        resource_pool=DISABLED_RESOURCE_POOL,
        optimizer_seed_version=6,
        clock=monotonic,
    )


def _optimizer_outcome() -> Tuple[List[ScheduleResult], ScheduleSummary, Dict[str, int]]:
    result = ScheduleResult(
        op_id=1,
        op_code="OP-B001-010",
        batch_id="B001",
        seq=10,
        machine_id="MC001",
        operator_id="OP001",
        start_time=_make_dt(0),
        end_time=_make_dt(1),
        source="internal",
        op_type_name="车削",
    )
    summary = ScheduleSummary(
        success=True, total_ops=1, scheduled_ops=1, failed_ops=0, warnings=[], errors=[], duration_seconds=0.0,
    )
    return [result], summary, {}


def _run_orchestrator(schedule_input: SolverInput) -> Any:
    class ContractScheduler(GreedyScheduler):
        def schedule_prepared(self, prepared_inputs, **changes):
            return _optimizer_outcome()

    with pytest.MonkeyPatch.context() as runner_patch:
        runner_patch.setattr(schedule_candidate_runner, "GreedyScheduler", ContractScheduler)
        candidate_comparison = run_candidate_comparison(schedule_input, _solver_resources())
    plan = candidate_comparison.selection.selected_plan
    return SimpleNamespace(graph_analysis=plan.graph_analysis_public, selected_plan=plan)


class _SteppedClock:
    """Reads 10.0 s at the analysis start and 10.25 s at every later reading."""

    def __init__(self) -> None:
        self.readings = 0

    def monotonic(self) -> float:
        self.readings += 1
        return 10.0 if self.readings == 1 else 10.25


def test_piece_and_ordinary_graphs_share_one_timed_analysis_and_projection(monkeypatch: Any) -> None:
    preparations = {}
    for kind, schedule_input in (("ordinary", _schedule_input("on")), ("piece", _piece_schedule_input())):
        monkeypatch.setattr(schedule_graph_report, "time", _SteppedClock())
        preparations[kind] = prepare_schedule_graph_for_dispatch(schedule_input, resource_pool=DISABLED_RESOURCE_POOL)
    ordinary, piece = preparations["ordinary"], preparations["piece"]

    assert ordinary.graph_analysis_public["time_cost_ms"] == piece.graph_analysis_public["time_cost_ms"] == 250
    assert set(ordinary.graph_analysis_public) == {
        "mode", "status", "node_count", "edge_count", "critical_path_minutes", "critical_path_node_count",
        "warning_count", "time_cost_ms", "input_scope", "total_algo_op_count", "reschedulable_unfrozen_op_count",
        "frozen_node_count", "seed_result_count", "resource_matching",
    }
    # 分件图不跑普通图的二分图资源匹配，其余公开字段与诊断字段同一套投影。
    assert set(piece.graph_analysis_public) == set(ordinary.graph_analysis_public) - {"resource_matching"}
    assert set(piece.graph_analysis_diagnostics) == set(ordinary.graph_analysis_diagnostics) - {"resource_matching"}
    assert piece.graph_analysis_public["mode"] == "on"
    assert (piece.graph_analysis_public["node_count"], piece.graph_analysis_public["edge_count"]) == (4, 4)
    assert piece.graph_analysis_diagnostics["node_metrics_status"] == "available"
    assert piece.graph_ready_context["piece_scope"] is True
    assert piece.graph_ready_context["predecessor_op_ids_by_op_id"][4] == {2, 3}
    assert "piece_scope" not in ordinary.graph_ready_context
    # on 把本次待排工序的完整节点指标按工序编号交给精细计算的图特征；派工评分由每次解码请求自带。
    for preparation in (ordinary, piece):
        context = preparation.graph_ready_context
        assert set(context["node_metrics_by_op_id"]) == context["schedulable_op_ids"]
        assert all("downstream_critical_minutes" in metric for metric in context["node_metrics_by_op_id"].values())
        assert not {"score_enabled", "graph_priority_key_by_op_id"} & set(context)


@pytest.mark.parametrize("kind", ["ordinary", "piece"])
def test_on_mode_networkx_unavailable_stops_before_scheduling(monkeypatch: Any, kind: str) -> None:
    class FailingGraphService:
        def analyze_precedence(self, _nodes: Any, _edges: Any, *, metrics_mode: str) -> object:
            raise NetworkXUnavailable("图分析不可用")

    monkeypatch.setattr(schedule_graph_report, "ScheduleGraphAnalysisService", FailingGraphService)
    schedule_input = _schedule_input("on") if kind == "ordinary" else _piece_schedule_input()

    with pytest.raises(ValidationError) as exc_info:
        _run_orchestrator(schedule_input)

    reason = "networkx_unavailable"
    assert exc_info.value.field == reason
    assert exc_info.value.details == {"reason": reason, "status": "unavailable", "field": reason}
    assert exc_info.value.message == "工序图增强无法启用：图分析不可用"


def test_report_mode_networkx_unavailable_is_reported_and_scheduling_continues(monkeypatch: Any) -> None:
    class FailingGraphService:
        def analyze_precedence(self, _nodes: Any, _edges: Any, *, metrics_mode: str) -> object:
            raise NetworkXUnavailable("缺少可选依赖 networkx==3.1")

    monkeypatch.setattr(schedule_graph_report, "ScheduleGraphAnalysisService", FailingGraphService)

    outcome = _run_orchestrator(_schedule_input("report"))

    assert outcome.graph_analysis["status"] == "unavailable"
    assert outcome.graph_analysis["reason"] == "networkx_unavailable"
    assert outcome.graph_analysis["message"] == "缺少可选依赖 networkx==3.1"
    assert outcome.selected_plan.dispatch_mode == "batch_order"


def test_unknown_graph_error_is_not_swallowed_before_scheduling(monkeypatch: Any) -> None:
    class FailingGraphService:
        def analyze_precedence(self, _nodes: Any, _edges: Any, *, metrics_mode: str) -> object:
            raise RuntimeError("boom")

    monkeypatch.setattr(schedule_graph_report, "ScheduleGraphAnalysisService", FailingGraphService)

    with pytest.raises(RuntimeError, match="boom"):
        _run_orchestrator(_schedule_input("on"))


def _analysis_graph(durations: List[Tuple[str, int]], edges: List[Tuple[str, str]]) -> Any:
    from core.services.scheduler.graph.nx_runtime import import_networkx

    graph = import_networkx().DiGraph()
    for node_id, duration in durations:
        graph.add_node(node_id, batch_id="B", seq=0, op_code=node_id, duration_minutes=duration,
                       machine_id=None, candidate_machine_ids=(), external_group_key=None)
    graph.add_edges_from(edges)
    return graph


def _build_duration_weighted_graph(graph: Any) -> Any:
    from core.services.scheduler.graph.nx_runtime import import_networkx

    weighted = import_networkx().DiGraph()
    source_node_id = "__GRAPH_METRICS_SOURCE__"
    weighted.add_node(source_node_id)
    for node_id, data in graph.nodes(data=True):
        weighted.add_node(node_id, **data)
    for node_id in graph.nodes:
        if graph.in_degree(node_id) == 0:
            weighted.add_edge(source_node_id, node_id, weight=int(graph.nodes[node_id]["duration_minutes"]))
    for parent, child in graph.edges:
        weighted.add_edge(parent, child, weight=int(graph.nodes[child]["duration_minutes"]))
    return weighted


@pytest.mark.parametrize(
    ("durations", "edges", "expected"),
    [
        ([("b", 1), ("a", 1), ("c", 1)], [("a", "c"), ("b", "c")], (["b", "c"], 2)),
        ([("z", 1), ("a", 1)], [], (["a"], 1)),
        ([("a", 0), ("b", 0)], [("a", "b")], ([], 0)),
        ([("a", 3), ("b", 2), ("c", 4)], [("b", "c"), ("a", "c")], (["a", "c"], 7)),
    ],
)
def test_critical_path_keeps_original_networkx_order_and_zero_semantics(
    durations: List[Tuple[str, int]], edges: List[Tuple[str, str]], expected: Tuple[List[str], int],
) -> None:
    from core.services.scheduler.graph import metrics
    from core.services.scheduler.graph.nx_runtime import import_networkx

    graph = _analysis_graph(durations, edges)
    weighted = _build_duration_weighted_graph(graph)

    def _node_sort_key(node_id: str) -> Tuple[str, int, str, str]:
        if node_id == "__GRAPH_METRICS_SOURCE__":
            return "", -1, "", node_id
        data = weighted.nodes[node_id]
        return str(data["batch_id"]), int(data["seq"]), str(data["op_code"]), node_id

    nx = import_networkx()
    weighted_order = [
        node_id
        for group in nx.topological_generations(weighted)
        for node_id in sorted(group, key=_node_sort_key)
    ]
    raw_path = nx.dag_longest_path(weighted, weight="weight", topo_order=weighted_order)
    oracle = (
        [node_id for node_id in raw_path if node_id != "__GRAPH_METRICS_SOURCE__"],
        sum(weighted.edges[parent, child]["weight"] for parent, child in zip(raw_path, raw_path[1:])),
    )
    assert oracle == expected
    order = [node_id for group in metrics.get_topological_generations(graph) for node_id in group]
    assert metrics.get_critical_path(graph, topological_order=order) == oracle


@pytest.mark.parametrize("metrics_mode", ["basic", "full"])
def test_graph_analysis_reuses_one_topology(monkeypatch: Any, metrics_mode: str) -> None:
    from unittest.mock import Mock

    from core.services.scheduler.graph import analysis_service
    from core.services.scheduler.graph.nx_runtime import import_networkx

    graph = _analysis_graph([("a", 3), ("b", 4)], [("a", "b")])
    nx = import_networkx()
    topology = Mock(wraps=nx.topological_generations)
    monkeypatch.setattr(nx, "topological_generations", topology)

    summary = analysis_service.ScheduleGraphAnalysisService()._analyze_graph(graph, metrics_mode=metrics_mode)
    assert (summary.critical_path, summary.critical_path_minutes) == (["a", "b"], 7)
    assert bool(summary.node_metrics) is (metrics_mode == "full")
    assert topology.call_count == 1


def test_ig_features_and_insertion_screen_isolate_point_events() -> None:
    """回归 MINOR-9：零时长点事件不计入 IG 设备负荷分组，且插入筛选不让其等待设备/人员忙碌线。"""
    from core.services.scheduler.run.optimizer.graph.iterated_greedy_features import entry_features
    from core.services.scheduler.run.optimizer.graph.iterated_greedy_screen import InsertionScreen

    start = _make_dt(0)
    results = [
        ScheduleResult(
            op_id=1, op_code="OP1", batch_id="B1", seq=10,
            machine_id="M1", operator_id="O1", start_time=start, end_time=_make_dt(5), op_type_id="T1",
        ),
        ScheduleResult(
            op_id=2, op_code="OP2", batch_id="B2", seq=10,
            machine_id="M1", operator_id="O1", start_time=start, end_time=start, op_type_id="T2",
        ),
    ]
    search = SimpleNamespace(
        start_dt=start,
        parent=SimpleNamespace(order=(1, 2), predecessors={1: (), 2: ()}),
        metrics={
            1: {"due_deadline_hours": 10.0, "is_on_critical_path": False, "priority_weight": 1.0},
            2: {"due_deadline_hours": 10.0, "is_on_critical_path": False, "priority_weight": 1.0},
        },
        report={"objective_name": "min_makespan"},
    )
    entry = SimpleNamespace(order=(1, 2), candidate={"results": results}, features=None)

    features = entry_features(search, entry)
    assert features["machines"] == {1: "M1", 2: ""}
    assert features["by_machine"] == {"M1": (1,)}
    assert features["machine_candidates"] == ()

    screen = InsertionScreen(search, entry, features=features)
    ends: Dict[int, float] = {}
    machines = {"M1": 5.0}
    operators = {"O1": 5.0}
    batches: Dict[str, float] = {}
    families = {"M1": "T1"}
    switches = screen._advance_state([2], ends, machines, operators, batches, families, 0)
    assert ends == {2: 0.0}
    assert batches == {"B2": 0.0}
    assert machines == {"M1": 5.0}
    assert operators == {"O1": 5.0}
    assert families == {"M1": "T1"}
    assert switches == 0
