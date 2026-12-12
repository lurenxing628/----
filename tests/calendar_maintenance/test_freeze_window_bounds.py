"""冻结窗口的当前计算下界、上界和分件前缀。"""

from datetime import datetime

from core.shared.local_datetime import datetime_to_us
from tests.workbench.plan_catalog_support import update_schedule_rows
from tests.workbench.run_compute_support import compute_run, unchanged
from tests.workbench.run_compute_support import run_case as _run_case  # noqa: F401


def test_freeze_window_bounds(run_case):
    case = run_case
    ids = {"before": case.op_id}
    for batch in ("inside", "after"):
        case.batch(batch)
        ids[batch] = case.operation(batch)
    case.plan(1, list(ids.values()))
    for batch, start, end in (
        ("before", "2026-09-09 07:00:00", "2026-09-09 08:00:00"),
        ("inside", "2026-09-09 10:00:00", "2026-09-09 11:00:00"),
        ("after", "2026-09-10 08:00:00", "2026-09-10 09:00:00"),
    ):
        update_schedule_rows(case.conn, 1, where="op_id = ?", params=(ids[batch],), start_time=start, end_time=end)
    case.conn.commit()
    settings = case.settings("B1", "inside", "after", hold_window={"start": "2026-09-09T08:00:00", "end": "2026-09-10T08:00:00"})
    result = unchanged(case, lambda: compute_run(case.conn, settings, case.projections()))
    selected_input = result.candidate_inputs[result.candidate_comparison.selection.selected_candidate_key]
    assert selected_input.seeds.frozen_op_ids == {ids["inside"]}
    for outcome in result.candidate_outcomes.values():
        held = next(row for row in outcome.validated_payload.schedule_rows if row.op_id == ids["inside"])
        assert (held.start_time, held.end_time) == (datetime(2026, 9, 9, 10), datetime(2026, 9, 9, 11))


def test_build_freeze_window_seed_selects_by_stored_instants():
    """不重排时段直接按已保存的微秒筛选基准排程行：与时段重叠的、开工即完工且正落在起点
    的保留，窗口外贴边的不取；只取候选工序与基准排程行的交集，缺槽工序（5）与非候选行（6）都不取。"""
    from types import SimpleNamespace as Op

    from core.services.scheduler.run.freeze_window import build_freeze_window_seed

    def row(op_id, start, end):
        return {
            "op_id": op_id,
            "machine_id": "M1",
            "operator_id": "O1",
            "start_us": datetime_to_us(start),
            "end_us": datetime_to_us(end),
            "is_point_event": int(start == end),
            "setup_hours": 0,
            "unit_hours": 0 if start == end else 1.0,
            "quantity": 1,
        }

    at = datetime(2026, 9, 9, 8)
    plan_rows = {
        1: row(1, datetime(2026, 9, 9, 7), at),
        2: row(2, at, at),
        3: row(3, datetime(2026, 9, 9, 9), datetime(2026, 9, 9, 10)),
        4: row(4, datetime(2026, 9, 9, 12), datetime(2026, 9, 9, 13)),
        6: row(6, at, datetime(2026, 9, 9, 9)),
    }
    ops = [
        Op(id=oid, op_code=f"B{oid}-10", batch_id=f"B{oid}", seq=10, piece_id=None, source="internal",
           op_type_name="Turning", op_type_id="T1")
        for oid in (1, 2, 3, 4, 5)
    ]
    outcome = build_freeze_window_seed(
        start_dt=at,
        reschedulable_operations=ops,
        plan_rows=plan_rows,
        hold_window=(at, datetime(2026, 9, 9, 12)),
    )
    assert outcome.frozen_op_ids == frozenset({2, 3})
    assert [(item["op_id"], item["start_time"], item["end_time"]) for item in outcome.seed_results] == [
        (2, at, at),
        (3, datetime(2026, 9, 9, 9), datetime(2026, 9, 9, 10)),
    ]


def test_piece_batches_hold_only_the_covered_piece_and_common_work():
    """分件批次里，时段盖住 A 件的工序时，前道只算 A 件和共同工序；B 件排在后面的工序不算，整批不会因此被跳过。
    有窗口但无匹配预约时保留 hold_window 与明确 disabled_reason。"""
    from types import SimpleNamespace as Op

    from core.services.scheduler.run.freeze_window import build_freeze_window_seed
    from core.services.scheduler.run.freeze_window_prefixes import prefix_op_ids_for_anchors

    def row(op_id, start, end):
        return {
            "op_id": op_id,
            "machine_id": "M1",
            "operator_id": "O1",
            "start_us": datetime_to_us(start),
            "end_us": datetime_to_us(end),
            "is_point_event": 0,
            "setup_hours": 0,
            "unit_hours": 1.0,
            "quantity": 1,
        }

    ops = [
        Op(id=1, op_code="B1-10", batch_id="B1", seq=10, piece_id=None, source="internal", op_type_name="Turning", op_type_id="T1"),
        Op(id=2, op_code="B1-A-20", batch_id="B1", seq=20, piece_id="A", source="internal", op_type_name="Turning", op_type_id="T1"),
        Op(id=3, op_code="B1-A-30", batch_id="B1", seq=30, piece_id="A", source="internal", op_type_name="Turning", op_type_id="T1"),
        Op(id=4, op_code="B1-B-20", batch_id="B1", seq=20, piece_id="B", source="internal", op_type_name="Turning", op_type_id="T1"),
        Op(id=5, op_code="B1-B-30", batch_id="B1", seq=30, piece_id="B", source="internal", op_type_name="Turning", op_type_id="T1"),
        Op(id=6, op_code="B1-40", batch_id="B1", seq=40, piece_id=None, source="internal", op_type_name="Turning", op_type_id="T1"),
    ]
    plan_rows = {
        1: row(1, datetime(2026, 9, 9, 8), datetime(2026, 9, 9, 9)),
        2: row(2, datetime(2026, 9, 9, 9), datetime(2026, 9, 9, 10)),
        3: row(3, datetime(2026, 9, 9, 10), datetime(2026, 9, 9, 11)),
        4: row(4, datetime(2026, 9, 10, 8), datetime(2026, 9, 10, 9)),
        5: row(5, datetime(2026, 9, 10, 9), datetime(2026, 9, 10, 10)),
        6: row(6, datetime(2026, 9, 10, 10), datetime(2026, 9, 10, 11)),
    }
    outcome = build_freeze_window_seed(
        start_dt=datetime(2026, 9, 9, 8),
        reschedulable_operations=ops,
        plan_rows=plan_rows,
        hold_window=(datetime(2026, 9, 9, 10), datetime(2026, 9, 9, 12)),
    )
    assert outcome.frozen_op_ids == frozenset({1, 2, 3})
    assert outcome.skipped_batch_ids == ()
    assert [item["op_id"] for item in outcome.seed_results] == [1, 2, 3]

    # 窗口有效但没有任何重叠预约（仅有窗口前的历史可读行 / 或基准无行）：不冻任何工序并保留 hold_window 与原因。
    no_window_match = build_freeze_window_seed(
        start_dt=datetime(2026, 9, 9, 8),
        reschedulable_operations=ops,
        plan_rows={1: plan_rows[1]},
        hold_window=(datetime(2026, 9, 9, 10), datetime(2026, 9, 9, 12)),
    )
    assert no_window_match.hold_window == (datetime(2026, 9, 9, 10), datetime(2026, 9, 9, 12))
    assert no_window_match.frozen_op_ids == frozenset()
    assert no_window_match.disabled_reason == "no_freezable_prefix"

    no_rows_outcome = build_freeze_window_seed(
        start_dt=datetime(2026, 9, 9, 8),
        reschedulable_operations=ops,
        plan_rows={},
        hold_window=(datetime(2026, 9, 9, 10), datetime(2026, 9, 9, 12)),
    )
    assert no_rows_outcome.hold_window == (datetime(2026, 9, 9, 10), datetime(2026, 9, 9, 12))
    assert no_rows_outcome.frozen_op_ids == frozenset()
    assert no_rows_outcome.disabled_reason == "no_previous_schedule_rows"

    assert prefix_op_ids_for_anchors(ops, {None: 40}) == [1, 2, 3, 4, 5, 6]
    plain = [Op(id=index, batch_id="B2", seq=index * 10, piece_id=None) for index in (1, 2, 3)]
    assert prefix_op_ids_for_anchors(plain, {None: 20}) == [1, 2]


def test_point_prefix_carries_its_witness():
    """零工时点事件的见证在保留种子物化时直接由原排程行构造，随 seed 带出，排产种子合同直接接受。"""
    from types import SimpleNamespace as Op

    from core.algorithm_contracts.schedule_point_evidence import PointSeedResult, SchedulePointEvidence
    from core.services.scheduler.run.freeze_window import build_freeze_window_seed
    from core.services.scheduler.run.schedule_seed_contracts import coerce_seed_result_item

    ops = [Op(id=oid, op_code="B1-" + str(oid), batch_id="B1", seq=oid, piece_id=None, source="internal",
              op_type_name="Turning", op_type_id="T1") for oid in (1, 2)]
    plan_rows = {
        1: {
            "op_id": 1,
            "machine_id": "M1",
            "operator_id": "O1",
            "start_us": datetime_to_us(datetime(2026, 9, 9, 8)),
            "end_us": datetime_to_us(datetime(2026, 9, 9, 10)),
            "is_point_event": 0,
            "setup_hours": 0,
            "unit_hours": 0.5,
            "quantity": 3,
        },
        2: {
            "op_id": 2,
            "machine_id": "M1",
            "operator_id": "O1",
            "start_us": datetime_to_us(datetime(2026, 9, 9, 10)),
            "end_us": datetime_to_us(datetime(2026, 9, 9, 10)),
            "is_point_event": 1,
            "setup_hours": 0,
            "unit_hours": 0,
            "quantity": 3,
        },
    }

    outcome = build_freeze_window_seed(
        start_dt=datetime(2026, 9, 9),
        reschedulable_operations=ops,
        plan_rows=plan_rows,
        hold_window=(datetime(2026, 9, 9, 9), datetime(2026, 9, 9, 11)),
    )
    assert outcome.frozen_op_ids == frozenset({1, 2}) and outcome.applied is True
    interval, point = outcome.seed_results
    assert "_point_evidence" not in interval
    assert point["_point_evidence"] == SchedulePointEvidence(
        op_id=2,
        machine_id="M1",
        operator_id="O1",
        at=datetime(2026, 9, 9, 10),
        setup_hours=0,
        unit_hours=0,
        quantity=3,
    )
    assert type(coerce_seed_result_item(point)) is PointSeedResult


def test_merged_external_derived_seed_does_not_inflate_freeze_window_summary(schema_conn):
    """无不重排时段时，合并外协实际派生的兄弟工序种子由求解器固定，但不计入 algo.freeze_window 的冻结计数。
    时段由负责关闭它的保留安排入口（``retained_arrangements``）在有上一版、不设时段时关掉。"""
    import time
    from datetime import date
    from types import SimpleNamespace as Op

    from core.algorithm_contracts.types import ScheduleResult, ScheduleSummary
    from core.algorithms.evaluation import compute_metrics
    from core.algorithms.evaluation_completion import prepare_evaluation_context
    from core.models.batch import Batch
    from core.models.enums import SortStrategy
    from core.models.schedule_config_runtime_fields import default_snapshot_values
    from core.models.schedule_config_runtime_snapshot import snapshot_from_values
    from core.services.scheduler.contracts.schedule_summary_types import SummaryBuildContext
    from core.services.scheduler.run.schedule_input_runtime_support import prepare_runtime_seeds
    from core.services.scheduler.run.schedule_input_seed_metadata import merged_external_group_identity
    from core.services.scheduler.summary.schedule_summary import build_result_summary
    from core.services.workbench.run.input_runtime import retained_arrangements
    from core.services.workbench.run.preflight_facts import PreflightFacts

    completed_op = Op(
        id=10, op_code="B1-10", batch_id="B1", seq=10, piece_id=None, source="external",
        supplier_id="S1", op_type_id="T-EXT", op_type_name="外协", ext_merge_mode="merged", ext_group_id="G1",
        external_days=1.0, machine_id=None, operator_id=None,
    )
    sibling_op = Op(
        id=20, op_code="B1-20", batch_id="B1", seq=20, piece_id=None, source="external",
        supplier_id="S1", op_type_id="T-EXT", op_type_name="外协", ext_merge_mode="merged", ext_group_id="G1",
        external_days=1.0, machine_id=None, operator_id=None,
    )
    ops = [completed_op, sibling_op]
    start, end = datetime(2026, 9, 10, 8), datetime(2026, 9, 11, 8)
    with PreflightFacts.open(schema_conn) as facts:
        outcome = retained_arrangements(
            facts=facts, prev_version=1, start_dt=start, operations=[sibling_op], execution_projections={},
            closed_out_op_ids=frozenset(), pinned_batch_ids=frozenset(), hold_window=None,
        ).freeze
    assert outcome.enabled is False and outcome.frozen_op_ids == frozenset()
    assert outcome.disabled_reason == "config_disabled"

    exec_seed = {
        "op_id": 10, "batch_id": "B1", "seq": 10, "op_code": "B1-10", "source": "external",
        "start_time": start, "end_time": end, "machine_id": None, "operator_id": None,
        "supplier_id": "S1", "seed_source": "execution_fact",
    }
    group_key = merged_external_group_identity(completed_op)
    assert group_key is not None
    fixed_ids, seeds, to_schedule, _ = prepare_runtime_seeds(
        operations=ops,
        algo_ops=ops,
        frozen_op_ids=outcome.frozen_op_ids,
        freeze_seed_results=outcome.seed_results,
        execution_completed_op_ids={10},
        execution_continuation_op_ids=set(),
        execution_seed_results=[exec_seed],
        actual_group_intervals={group_key: (start, end)},
        raise_schedule_empty_result_fn=lambda msg, *, reason: (_ for _ in ()).throw(AssertionError(f"{reason}: {msg}")),
        validate_fixed_operator_qualifications_fn=lambda rows: None,
        allow_all_seeded=False,
        execution_topology_starts={10: start},
    )
    # 求解器仍固定派生的兄弟工序 20
    assert fixed_ids == {20}
    assert to_schedule == []
    assert any(row["op_id"] == 20 for row in seeds)
    # 经由真实 build_result_summary 端到端验证：algo.freeze_window 只统计不重排时段冻结的工序（0）
    batch = Batch(batch_id="B1", part_no="P1", due_date="2026-09-20", priority="normal", quantity=1)
    result_rows = [
        ScheduleResult(
            op_id=row["op_id"],
            op_code=row["op_code"],
            batch_id=row["batch_id"],
            seq=row["seq"],
            machine_id=row["machine_id"],
            operator_id=row["operator_id"],
            start_time=row["start_time"],
            end_time=row["end_time"],
            source=row["source"],
            op_type_name="外协",
        )
        for row in seeds
    ]
    prepared = prepare_evaluation_context(batches={"B1": batch}, expected_operations=[], seed_results=result_rows)
    metrics = compute_metrics(
        result_rows, prepared=prepared, seed_occupancies_by_op_id={}, historical_occupancies=(), failure_details=[]
    )
    cfg = snapshot_from_values(
        dict(default_snapshot_values(), freeze_window_enabled="no", auto_assign_enabled="no", freeze_window_days=0)
    )
    summary = ScheduleSummary(
        success=True,
        total_ops=len(result_rows),
        scheduled_ops=len(result_rows),
        failed_ops=0,
        warnings=[],
        errors=[],
        duration_seconds=0.0,
    )
    out = build_result_summary(
        ctx=SummaryBuildContext(
            cfg=cfg,
            version=1,
            normalized_batch_ids=["B1"],
            start_dt=start,
            end_date=date(2026, 9, 20),
            batches={"B1": batch},
            operations=ops,
            results=result_rows,
            summary=summary,
            used_strategy=SortStrategy.PRIORITY_FIRST,
            used_params={},
            algo_mode="greedy",
            objective_name="min_overdue",
            time_budget_seconds=5,
            best_metrics=metrics,
            scheduled_op_ids={row.op_id for row in result_rows},
            freeze=outcome,
            missing_internal_resource_op_ids=set(),
            t0=time.monotonic(),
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
        )
    )
    assert out["algo"]["freeze_window"] == {
        "enabled": "no",
        "days": 0,
        "frozen_op_count": 0,
        "frozen_batch_count": 0,
        "freeze_disabled_reason": "config_disabled",
    }
    assert "freeze_window" not in out["algo"]["hard_constraints"]
