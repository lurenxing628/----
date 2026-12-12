"""回归测试：交期判定的“排他下界”口径在三处统计中一致——共享的 due_exclusive() 把交期次日 0 点作为边界，使得完工时间正好落在该边界时，evaluation.compute_metrics、schedule_summary.build_result_summary 与 common.compute_overdue_items 都判为逾期 1 单且边界拖期为 0。"""

import time
from datetime import date, datetime

from core.algorithm_contracts.resource_pool import DISABLED_RESOURCE_POOL
from tests._support.algo_operations import make_algo_op, make_batch
from tests._support.schedule_decode import NO_END_DATE, required_hours_by_op_id


def overdue_base_row(batch_id, due_date, finish_dt):
    """``list_overdue_base_rows`` 产出的批次行形状；有完工时刻的按计划完工。"""
    return {"batch_id": batch_id, "part_no": "P1", "part_name": "零件", "quantity": 1,
            "due_date": due_date, "finish_dt": finish_dt, "finish_basis": None if finish_dt is None else "planned"}


def test_due_exclusive_consistency() -> None:

    from core.algorithm_contracts.date_parsers import due_exclusive
    from core.algorithm_contracts.types import ScheduleResult, ScheduleSummary
    from core.algorithms.evaluation import compute_metrics
    from core.algorithms.evaluation_completion import prepare_evaluation_context
    from core.models.batch import Batch
    from core.models.enums import SortStrategy
    from core.models.schedule_config_runtime_fields import default_snapshot_values
    from core.models.schedule_config_runtime_snapshot import snapshot_from_values
    from core.services.common.overdue_calculations import compute_overdue_items
    from core.services.scheduler.contracts.schedule_summary_types import SummaryBuildContext
    from core.services.scheduler.run.freeze_window import FreezeWindowOutcome
    from core.services.scheduler.summary.schedule_summary import build_result_summary

    due_d = date(2026, 2, 1)
    finish_dt = datetime(2026, 2, 2, 0, 0, 0)
    expected_due_exclusive = datetime(2026, 2, 2, 0, 0, 0)

    assert due_exclusive(due_d) == expected_due_exclusive, "共享 due_exclusive 不一致"

    batch = Batch(batch_id="B001", part_no="P001", due_date="2026-02-01", priority="normal", quantity=1)
    result = ScheduleResult(
        op_id=1,
        op_code="OP001",
        batch_id="B001",
        seq=10,
        machine_id="MC1",
        operator_id="OP1",
        start_time=datetime(2026, 2, 1, 8, 0, 0),
        end_time=finish_dt,
        source="internal",
        op_type_name="A工种",
    )

    operations = [make_algo_op(id=1, batch_id="B001")]
    prepared = prepare_evaluation_context(batches={"B001": batch}, expected_operations=operations, seed_results=())
    metrics = compute_metrics(
        [result], prepared=prepared, seed_occupancies_by_op_id={}, historical_occupancies=(), failure_details=[]
    )
    assert metrics.overdue_count == 1, f"evaluation overdue_count 应为 1，实际={metrics.overdue_count}"
    assert abs(metrics.total_tardiness_hours - 0.0) < 1e-9, f"边界拖期应为 0，实际={metrics.total_tardiness_hours}"

    cfg = snapshot_from_values(
        dict(
            default_snapshot_values(),
            freeze_window_enabled="no",
            auto_assign_enabled="no",
            freeze_window_days=0,
            objective="min_overdue",
        )
    )
    summary = ScheduleSummary(
        success=True,
        total_ops=1,
        scheduled_ops=1,
        failed_ops=0,
        warnings=[],
        errors=[],
        duration_seconds=0.0,
    )
    summary_ctx = SummaryBuildContext(
        cfg=cfg,
        version=1,
        normalized_batch_ids=["B001"],
        start_dt=datetime(2026, 2, 1, 8, 0, 0),
        end_date=NO_END_DATE,
        batches={"B001": batch},
        operations=[],
        results=[result],
        summary=summary,
        used_strategy=SortStrategy.PRIORITY_FIRST,
        used_params={},
        algo_mode="greedy",
        objective_name="min_overdue",
        time_budget_seconds=5,
        best_metrics=metrics,
        scheduled_op_ids={1},
        freeze=FreezeWindowOutcome(disabled_reason="config_disabled"),
        missing_internal_resource_op_ids=set(),
        readiness_gate_enabled=False,
        fallback_counts={},
        graph_analysis_public=None,
        graph_analysis_diagnostics=None,
        candidate_comparison_public={
            "primary_objective": "min_overdue",
            "target_objectives": ["min_overdue"],
            "selection": {"selected_score": [0.0]},
        },
        execution_snapshot_op_ids=[],
        execution_snapshot_op_count=0,
        t0=time.monotonic(),
    )
    result_summary_obj = build_result_summary(
        ctx=summary_ctx,
    )
    overdue_batches = result_summary_obj.get("overdue_batches") or {}
    assert int(overdue_batches.get("count") or 0) == 1, f"schedule_summary overdue_count 应为 1，实际={overdue_batches}"

    items = compute_overdue_items(
        [
            overdue_base_row("B001", "2026-02-01", finish_dt),
            overdue_base_row("B_SPACE", " 2026-02-01 ", finish_dt),
            overdue_base_row("B_TS", "2026-02-01 08:00:00", finish_dt),
        ],
        now_dt=finish_dt,
    )
    # 完工正好落在交期次日 0 点：预计超期 1 单、边界拖期为 0；交期写法不对的两批单列。
    assert [(row["batch_id"], row["bucket_label"], row["delay_hours"]) for row in items] == [
        ("B001", "预计超期", 0.0),
        ("B_SPACE", "交期写法异常", None),
        ("B_TS", "交期写法异常", None),
    ]


def test_due_exclusive_max_due_sentinel_end_to_end_not_overdue() -> None:
    """端到端回归：交期填 9999-12-31（ERP 常用"无交期"哨兵）时，排产评估与逾期报表
    都不得抛 OverflowError，且口径与 None→datetime.max 一致——永远判为不逾期。"""

    from core.algorithm_contracts.types import ScheduleResult
    from core.algorithms.evaluation import compute_metrics
    from core.algorithms.evaluation_completion import prepare_evaluation_context
    from core.services.common.overdue_calculations import compute_overdue_items

    finish_dt = datetime(2026, 2, 2, 0, 0, 0)
    batch = make_batch(batch_id="B900", due_date="9999-12-31")
    result = ScheduleResult(
        op_id=1,
        op_code="OP001",
        batch_id="B900",
        seq=10,
        machine_id="MC1",
        operator_id="OP1",
        start_time=datetime(2026, 2, 1, 8, 0, 0),
        end_time=finish_dt,
        source="internal",
        op_type_name="A工种",
    )

    operations = [make_algo_op(id=1, batch_id="B900")]
    prepared = prepare_evaluation_context(batches={"B900": batch}, expected_operations=operations, seed_results=())
    metrics = compute_metrics(
        [result], prepared=prepared, seed_occupancies_by_op_id={}, historical_occupancies=(), failure_details=[]
    )
    assert metrics.overdue_count == 0, f"9999-12-31 哨兵交期不应判逾期，实际 overdue_count={metrics.overdue_count}"
    assert abs(metrics.total_tardiness_hours - 0.0) < 1e-9, f"9999-12-31 哨兵交期拖期应为 0，实际={metrics.total_tardiness_hours}"

    items = compute_overdue_items(
        [overdue_base_row("B900", "9999-12-31", finish_dt), overdue_base_row("B901", "9999-12-31", None)],
        now_dt=finish_dt,
    )
    assert items == [], f"9999-12-31 是合法哨兵交期，有无完工时刻都不进超期清单，实际={items}"

    from unittest.mock import patch

    from core.algorithms import evaluation_completion
    from core.algorithms.greedy.scheduler import GreedyScheduler
    from core.models.schedule_config_runtime_fields import default_snapshot_values
    from core.models.schedule_config_runtime_snapshot import snapshot_from_values
    from core.services.scheduler.run.optimizer.search_budget import SearchBudget
    from core.services.scheduler.run.schedule_graph_report import ScheduleGraphDispatchPreparation
    from core.services.scheduler.run.schedule_shared_optimizer import optimize_shared_schedule
    from tests._support.optimizer_graph_ready_benchmark import (
        START_DT,
        ContinuousCalendar,
        graph_ready_benchmark_batches,
        graph_ready_benchmark_context,
        graph_ready_benchmark_operations,
    )

    graph_ops = graph_ready_benchmark_operations()
    graph_batches = graph_ready_benchmark_batches()
    for b in graph_batches.values():
        b.due_date = "9999-12-31"
    graph_context = graph_ready_benchmark_context()
    improve_cfg = snapshot_from_values(
        dict(
            default_snapshot_values(),
            algo_mode="improve",
            graph_analysis_mode="on",
            objective="min_overdue",
            time_budget_seconds=1,
            freeze_window_enabled="no",
            auto_assign_enabled="no",
        )
    )
    # The run's evaluation context parses each batch due date once; local-search moves reuse that mapping.
    with patch.object(
        evaluation_completion,
        "_parse_due_date_state",
        wraps=evaluation_completion._parse_due_date_state,
    ) as due_spy:
        shared = optimize_shared_schedule(
            scheduler=GreedyScheduler(calendar_service=ContinuousCalendar(), config_service=improve_cfg),
            algo_ops_to_schedule=graph_ops,
            batches=graph_batches,
            required_hours_by_op_id=required_hours_by_op_id(graph_ops, graph_batches),
            start_dt=START_DT,
            end_date=NO_END_DATE,
            downtime_map={},
            historical_occupancies=(), seed_results=[],
            resource_pool=DISABLED_RESOURCE_POOL,
            version=0,
            readiness_gate_enabled=False,
            graph_prepare=lambda: ScheduleGraphDispatchPreparation(None, None, graph_context),
            search_budget=SearchBudget(clock=lambda: 0.0, deadline=1.0, assigned_seconds=1.0),
        )
    assert len(shared.target_objectives) == 3
    assert due_spy.call_count == len(graph_batches)
    assert shared.process_facts["feature_preparation_calls"] == 1
    primary = shared.target_objectives[0]
    best_candidate = shared.archive.materialize(shared.archive.selected_entry(primary))
    assert best_candidate["metrics"].overdue_count == 0
    assert best_candidate["metrics"].total_tardiness_hours == 0.0


def test_prepared_due_sources_keep_order_and_a_new_preparation_reads_current_inputs() -> None:
    from core.algorithm_contracts.types import ScheduleResult
    from core.algorithms.evaluation import compute_metrics
    from core.algorithms.evaluation_completion import collect_batch_completion, prepare_evaluation_context

    # Batch keys are database primary keys (workbench/run/input.py), already trimmed and unique.
    batches = {
        "B1": make_batch(batch_id="B1", due_date="2026-01-01", priority="critical"),
        "B3": make_batch(batch_id="B3", due_date="bad-due", priority="urgent"),
        "B2": make_batch(batch_id="B2", due_date=None, priority="normal"),
    }
    operation = make_algo_op(id=1, batch_id="B1")
    result = ScheduleResult(op_id=1, op_code="OP1", batch_id="B1", seq=1, machine_id="M1", operator_id="O1",
                            start_time=datetime(2026, 1, 1, 8), end_time=datetime(2026, 1, 3, 1), source="internal")
    prepared = prepare_evaluation_context(batches=batches, expected_operations=[operation], seed_results=())
    metrics = compute_metrics(
        [result], prepared=prepared, seed_occupancies_by_op_id={}, historical_occupancies=(), failure_details=[]
    )
    assert (metrics.overdue_count, metrics.total_tardiness_hours, metrics.weighted_tardiness_hours) == (1, 25.0, 75.0)
    assert metrics.unscheduled_batch_ids_sample == ["B3(bad-due)", "B2"]
    assert metrics.invalid_due_batch_ids_sample == ["B3"]
    absent = collect_batch_completion([], failure_details=[{"op_id": 1, "batch_id": "B1"}], prepared=prepared)
    assert absent.incomplete_work_weight == 6.0  # critical 3 + urgent 2 + normal 1.
    empty = compute_metrics(
        [], prepared=prepared, seed_occupancies_by_op_id={}, historical_occupancies=(), failure_details=[]
    )
    assert empty.unscheduled_batch_ids_sample == ["B1(2026-01-01)", "B3(bad-due)", "B2"]

    batches["B1"].priority = "normal"
    batches["B1"].due_date = "2026-01-02"
    reprepared = compute_metrics(
        [result], prepared=prepare_evaluation_context(batches=batches, expected_operations=[operation], seed_results=()),
        seed_occupancies_by_op_id={}, historical_occupancies=(), failure_details=[])
    assert (reprepared.overdue_count, reprepared.total_tardiness_hours, reprepared.weighted_tardiness_hours) == (1, 1.0, 1.0)
    operation.id = 2
    current = compute_metrics(
        [result], prepared=prepare_evaluation_context(batches=batches, expected_operations=[operation], seed_results=()),
        seed_occupancies_by_op_id={}, historical_occupancies=(), failure_details=[])
    assert current.completion.missing_operation_count == current.completion.unexpected_result_count == 1
