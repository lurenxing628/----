"""工作台实际计算保留 report/on 图分析、冻结种子及排程结果；图特征的容量阻塞与求解时间线共用同一份范围外实占。"""

import json
import os
import subprocess
import sys
from contextlib import nullcontext
from dataclasses import asdict
from datetime import datetime

import pytest

from core.algorithm_contracts.resource_occupancy import ResourceOccupancy
from core.algorithms.greedy.auto_assign import fixed_resource_inputs, prepare_resource_candidates
from core.algorithms.greedy.scheduler import GreedyScheduler
from core.services.scheduler.run.optimizer.graph.ready import prepare_shared_graph_features
from core.services.scheduler.run.schedule_graph_report import prepare_schedule_graph_for_dispatch
from core.services.scheduler.run.schedule_seed_contracts import coerce_seed_results
from core.services.scheduler.run.schedule_shared_search import open_shared_search
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.run.input import prepare_solver_input
from core.services.workbench.run.input_runtime import prepare_solver_resources
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests._support.paths import REPO_ROOT_STR
from tests._support.schedule_decode import shared_process_ledger
from tests.workbench.run_candidate_adoption_support import INTENT
from tests.workbench.run_candidate_adoption_support import service as candidate_adoption
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_compute_support import compute_run, prepare_run_input, unchanged
from tests.workbench.run_compute_support import run_case as _run_case  # noqa: F401


def _signature(outcome):
    summary = outcome.result_summary_obj
    algo = summary["algo"]
    selected_key = outcome.candidate_comparison.selection.selected_candidate_key
    selected_payload = outcome.candidate_outcomes[selected_key].validated_payload
    return {
        "rows": [asdict(row) for row in selected_payload.schedule_rows],
        "counts": summary["counts"],
        "selected_batch_ids": summary["selected_batch_ids"],
        "freeze_window": algo["freeze_window"],
        "resource_pool": algo["resource_pool"],
    }


@pytest.mark.parametrize("frozen", [False, True])
def test_graph_modes_preserve_current_candidate_contract(run_case, frozen):
    case = run_case
    case.batch("B2")
    case.operation("B2")
    settings = case.settings("B1", "B2")
    if frozen:
        case.plan(1, [case.op_id])
        settings["hold_window"] = {"start": "2026-09-09T08:00:00", "end": "2026-09-09T09:00:00"}
    case.conn.commit()
    outcomes = {}
    for mode in ("off", "report", "on"):
        case.config(graph_analysis_mode=mode)
        outcomes[mode] = unchanged(case, lambda: compute_run(case.conn, settings, case.projections()))

    assert _signature(outcomes["report"]) == _signature(outcomes["off"])
    assert _signature(outcomes["on"]) == _signature(outcomes["off"])
    assert "graph_analysis" not in outcomes["off"].result_summary_obj["algo"]
    for mode in ("report", "on"):
        summary = outcomes[mode].result_summary_obj
        graph = summary["algo"]["graph_analysis"]
        assert graph["status"] == "available"
        assert graph["mode"] == mode
        assert graph["input_scope"] == "all_algo_ops_with_frozen_markers"
        assert graph["total_algo_op_count"] == 2
        assert graph["reschedulable_unfrozen_op_count"] == 2 - int(frozen)
        assert graph["frozen_node_count"] == int(frozen)
        assert graph["seed_result_count"] == int(frozen)
    diagnostics = outcomes["report"].result_summary_obj["diagnostics"]["graph_analysis"]
    assert diagnostics["node_metrics_sample"] == []
    assert diagnostics["node_metrics_count"] == 0
    assert diagnostics["node_metrics_status"] == "skipped_basic_report"


def test_merged_external_deduplicates_duration_and_external_never_consumes_internal_capacity():
    from core.algorithm_contracts.resource_pool import ResourcePool
    from core.algorithm_contracts.types import OpForScheduleAlgo
    from core.models.batch import Batch
    from core.services.scheduler.graph.analysis_service import ScheduleGraphAnalysisService
    from core.services.scheduler.graph.input_adapter import build_operation_nodes_from_rows
    from core.services.scheduler.graph.precedence_builder import build_linear_edges_by_batch
    from core.services.scheduler.graph.resource_matching import summarize_operation_machine_matching
    from core.services.scheduler.run.optimizer.graph.v2_capacity import (
        FixedResourceBlockingFacts,
        residual_capacity_for_operation,
    )

    rows = [
        OpForScheduleAlgo(
            id=1,
            op_code="EXT-1",
            batch_id="B1",
            piece_id=None,
            seq=10,
            source="external",
            op_type_id="T1",
            op_type_name="Outsource",
            machine_id="M1",
            operator_id=None,
            supplier_id="S1",
            setup_hours=0.0,
            unit_hours=0.0,
            ext_merge_mode="merged",
            ext_group_id="G1",
            ext_group_total_days=2.0,
            ext_days=2.0,
        ),
        OpForScheduleAlgo(
            id=2,
            op_code="EXT-2",
            batch_id="B1",
            piece_id=None,
            seq=20,
            source="external",
            op_type_id="T1",
            op_type_name="Outsource",
            machine_id="M1",
            operator_id=None,
            supplier_id="S1",
            setup_hours=0.0,
            unit_hours=0.0,
            ext_merge_mode="merged",
            ext_group_id="G1",
            ext_group_total_days=2.0,
            ext_days=2.0,
        ),
        OpForScheduleAlgo(
            id=3,
            op_code="INT-3",
            batch_id="B1",
            piece_id=None,
            seq=30,
            source="internal",
            op_type_id="T1",
            op_type_name="Turning",
            machine_id="M1",
            operator_id="O1",
            supplier_id=None,
            setup_hours=0.0,
            unit_hours=1.0,
            ext_days=None,
            ext_group_id=None,
            ext_merge_mode=None,
            ext_group_total_days=None,
        ),
    ]
    batch = Batch(batch_id="B1", part_no="P1", quantity=1, due_date="2026-09-20")
    pool = ResourcePool(
        enabled=True,
        machines_by_op_type={"T1": ("M1",)},
        operators_by_machine={"M1": ("O1",)},
        machines_by_operator={"O1": ("M1",)},
        pair_rank={},
        operator_skills=None,
    )
    nodes = build_operation_nodes_from_rows(
        rows,
        required_hours_by_op_id={3: 1.0},
        resource_pool=pool,
        frozen_op_ids=frozenset(),
    )
    by_id = {n.node_id: n for n in nodes}
    assert by_id["op:1"].machine_id is None and by_id["op:1"].candidate_machine_ids == ()
    assert by_id["op:1"].external_group_key == ("B1", "G1")
    assert by_id["op:2"].external_group_key == ("B1", "G1")
    matching = summarize_operation_machine_matching(nodes)
    assert matching.ready_operation_count == 1
    assert matching.matched_operation_count == 1

    edges = build_linear_edges_by_batch(nodes)
    analysis = ScheduleGraphAnalysisService().analyze_precedence(nodes, edges, metrics_mode="full")
    assert analysis.critical_path == ["op:1", "op:2", "op:3"]
    # 2 days merged external (2880 min once, not 5760) + 60 min internal = 2940 min
    assert analysis.critical_path_minutes == 2940
    assert analysis.node_metrics["op:1"]["downstream_critical_minutes"] == 2940

    prepared = FixedResourceBlockingFacts(
        downtime_map={},
        occupancies=(),
        resource_candidates_for=lambda op: prepare_resource_candidates(fixed_resource_inputs(op), pool),
    )
    cap = residual_capacity_for_operation(
        rows[0],
        batch=batch,
        start_dt=datetime(2026, 9, 9, 8),
        window_end=datetime(2026, 9, 20),
        calendar_service=None,
        prepared=prepared,
        resource_candidates=None,
        machine_operators=None,
    )
    assert cap["residual_capacity_pressure"] == 0.0 and cap["candidate_machine_count"] == 0


def _adopted_candidate(case, key, *batches, start_date):
    accepted = case.accept(key="graph-outside-run-" + key, settings=case.settings(*batches, start_date=start_date))
    run = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert run["state"] == "complete", run
    ref = run["candidates"][0]["candidate_ref"]
    adoption = candidate_adoption(case.conn)
    checked = adoption.preview(ref)
    assert checked["validation"]["can_adopt"], checked
    outcome = adoption.adopt(ref, checked["write_context"]["write_token"], "graph-outside-adopt-" + key, INTENT)
    assert outcome["result"] == "committed", outcome
    return outcome["data"]["official_plan"]["version"]


def _graph_features(solver_input, resources, historical_occupancies):
    """The improve run's own feature preparation (run_candidate_comparison → optimize_shared_schedule)."""
    context = prepare_schedule_graph_for_dispatch(
        solver_input, resource_pool=resources.resource_pool).graph_ready_context
    seeds = coerce_seed_results(solver_input.seeds.seed_results)
    search = open_shared_search(
        objective_name=solver_input.config.objective,
        scheduler=GreedyScheduler(calendar_service=resources.calendar_engine, config_service=solver_input.config),
        operations=solver_input.to_schedule, batches=solver_input.batches,
        required_hours_by_op_id=solver_input.required_hours_by_op_id, seed_results=seeds,
        historical_occupancies=historical_occupancies, downtime_map=resources.downtime_map,
        resource_pool=resources.resource_pool, graph_ready_context=context, start_dt=solver_input.start,
        end_date=solver_input.end_date, readiness_gate_enabled=solver_input.readiness_gate_enabled,
        ledger=shared_process_ledger(solver_input.config.objective, deadline=60.0))
    features = prepare_shared_graph_features(
        decode_session=search.decode_session, graph_ready_context=context, batches=solver_input.batches,
        downtime_map=resources.downtime_map, seed_results=seeds)
    assert features is not None
    return features.views


def test_backdated_closed_out_actuals_block_graph_capacity_only_on_their_resources(candidate_case):
    """B1 于 09-09 08:00–10:00 在 M1/O1 报完工，随 v2（09-10 起排 B2、B3）整批结案退出正式计划。起日回拨到 09-09 时，
    准入交给求解器的范围外实占同样进入图特征的固定阻塞：M1/O1 上 B2 的剩余容量被占掉 2 小时，M2/O2 上 B3 的特征逐位不变。"""
    case = candidate_case
    case.conn.executescript("""
        INSERT INTO Machines(machine_id,name) VALUES ('M2','Lathe M2');
        INSERT INTO Operators(operator_id,name) VALUES ('O2','Operator O2');
        INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1');
        INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2');
    """)
    case.batch("B2")
    case.batch("B3")
    b2 = case.operation("B2")
    b3 = case.operation("B3", machine_id="M2", operator_id="O2")
    case.conn.commit()
    v1 = _adopted_candidate(case, "v1", "B1", "B2", "B3", start_date="2026-09-09")
    reported = case.command("create", case.task(v1, case.op_id), case.values(
        3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T10:00:00", effective_processing_hours=2))
    assert reported["result"] == "committed", reported
    _adopted_candidate(case, "v2", "B2", "B3", start_date="2026-09-10")

    business = prepare_run_input(case.conn, case.settings("B2", "B3", start_date="2026-09-09"),
                                 case.projections("B2", "B3", start_date="2026-09-09"))
    solver_input = prepare_solver_input(business)
    outside = solver_input.seeds.historical_occupancies
    assert outside == (ResourceOccupancy(case.op_id, "T1", "Turning", datetime(2026, 9, 9, 8),
                                         datetime(2026, 9, 9, 10), "M1", "O1"),)
    with candidate_read_snapshot(case.conn):
        resources = prepare_solver_resources(business, solver_input)
    blocked = _graph_features(solver_input, resources, outside)
    # The same admitted input without the outside occupancy: what the features were before it counted.
    free = _graph_features(solver_input, resources, ())

    for blocked_rows, free_rows in ((blocked.successor, free.successor), (blocked.baseline, free.baseline)):
        assert blocked_rows[b3] == free_rows[b3]
        row, free_row = blocked_rows[b2], free_rows[b2]
        assert {key: value for key, value in row.items() if key != "bottleneck_due_gate"} == {
            key: value for key, value in free_row.items() if key != "bottleneck_due_gate"}
        # The gate is (bottleneck score + residual-capacity pressure) x due pressure x saveability, on one machine.
        assert free_row["bottleneck_due_gate"] == (
            row["bottleneck_machine_score"] * row["due_pressure"] * row["saveability"])
        # B1's 2 hours take that share of B2's capacity window (the due budget on its one machine).
        pressure = row["bottleneck_due_gate"] / (row["due_pressure"] * row["saveability"]) - row["bottleneck_machine_score"]
        assert pressure == pytest.approx(2.0 / row["due_budget_hours"])


_RESOURCE_MATCHING_DIAGNOSTICS_SCRIPT = """
import json

from core.models.batch import Batch
from core.services.scheduler.graph.input_adapter import build_operation_nodes_from_rows
from core.services.scheduler.graph.precedence_builder import build_linear_edges_by_batch
from core.services.scheduler.run.schedule_graph_resource_matching_context import (
    build_graph_resource_matching_projection,
)
from tests._support.optimizer_business_cases import algo_operation_from_fixture, fixture_data
from tests._support.schedule_decode import required_hours_by_op_id

data = fixture_data("shift_pool")
operations = [algo_operation_from_fixture(row) for row in data["operations"]]
batches = {row["batch_id"]: Batch(part_no=row["batch_id"], **row) for row in data["batches"]}
nodes = build_operation_nodes_from_rows(
    operations, required_hours_by_op_id=required_hours_by_op_id(operations, batches),
    resource_pool=data["resource_pool"], frozen_op_ids=frozenset(),
)
_public, diagnostics = build_graph_resource_matching_projection(
    nodes=nodes,
    edges=build_linear_edges_by_batch(nodes),
    graph_ready_context=None,
    op_id_sets=({op.id for op in operations}, set()),
)
print(json.dumps(diagnostics))
"""


def test_resource_matching_diagnostics_do_not_depend_on_hash_seed():
    # 首波 12 道工序：6 道争 M0/M1/M2，6 道只能上 M0，最大匹配不唯一；换字符串哈希种子也必须选中同一组匹配。
    outputs = [
        subprocess.run(
            [sys.executable, "-c", _RESOURCE_MATCHING_DIAGNOSTICS_SCRIPT],
            cwd=REPO_ROOT_STR,
            env=dict(os.environ, PYTHONHASHSEED=seed),
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        ).stdout
        for seed in ("0", "1")
    ]
    assert outputs[0] == outputs[1]
    diagnostics = json.loads(outputs[0])
    assert diagnostics["matches_count"] == 3
    assert diagnostics["unmatched_operation_count"] == 9


def test_piece_merged_external_groups_preserve_piece_identity_and_prune_completed_groups():
    from core.algorithm_contracts.resource_pool import DISABLED_RESOURCE_POOL
    from core.algorithm_contracts.types import OpForScheduleAlgo
    from core.models.batch import Batch
    from core.services.scheduler.graph.analysis_service import ScheduleGraphAnalysisService
    from core.services.scheduler.graph.input_adapter import build_operation_nodes_from_rows
    from core.services.scheduler.graph.types import OperationGraphEdge

    batch = Batch(batch_id="B1", part_no="P1", quantity=2, due_date="2026-09-20")
    rows = []
    edges = []
    next_id = 1
    prev_join = None
    # 16 sequential split-join stages: 16 * 7 = 112 nodes, 32 merged external groups.
    # Each stage forks from the previous common join to parallel pieces P1 and P2 sharing the same
    # ext_group_id with one consistent group cycle (1d, ext_days=None), followed by piece-specific
    # internal work (P1: 1h, P2: 3h) before converging into the stage join.
    for stage in range(16):
        branch_tails = []
        for piece, internal_hours in (("P1", 1.0), ("P2", 3.0)):
            ext1_id = next_id
            ext2_id = next_id + 1
            int_id = next_id + 2
            next_id += 3
            for op_id, seq_offset in ((ext1_id, 1), (ext2_id, 2)):
                rows.append(
                    OpForScheduleAlgo(
                        id=op_id,
                        op_code=f"EXT-{stage}-{piece}-{seq_offset}",
                        batch_id="B1",
                        piece_id=piece,
                        seq=stage * 10 + seq_offset,
                        source="external",
                        op_type_id="T1",
                        op_type_name="Outsource",
                        machine_id=None,
                        operator_id=None,
                        supplier_id="S1",
                        setup_hours=0.0,
                        unit_hours=0.0,
                        ext_merge_mode="merged",
                        ext_group_id=f"G{stage}",
                        ext_group_total_days=1.0,
                        ext_days=None,
                    )
                )
            rows.append(
                OpForScheduleAlgo(
                    id=int_id,
                    op_code=f"INT-{stage}-{piece}",
                    batch_id="B1",
                    piece_id=piece,
                    seq=stage * 10 + 3,
                    source="internal",
                    op_type_id="T1",
                    op_type_name="Machining",
                    machine_id="M1",
                    operator_id="O1",
                    supplier_id=None,
                    setup_hours=0.0,
                    unit_hours=internal_hours,
                    ext_days=None,
                    ext_group_id=None,
                    ext_merge_mode=None,
                    ext_group_total_days=None,
                )
            )
            if prev_join is not None:
                edges.append(OperationGraphEdge(f"op:{prev_join}", f"op:{ext1_id}"))
            edges.append(OperationGraphEdge(f"op:{ext1_id}", f"op:{ext2_id}"))
            edges.append(OperationGraphEdge(f"op:{ext2_id}", f"op:{int_id}"))
            branch_tails.append(int_id)
        join_id = next_id
        next_id += 1
        rows.append(
            OpForScheduleAlgo(
                id=join_id,
                op_code=f"JOIN-{stage}",
                batch_id="B1",
                piece_id=None,
                seq=stage * 10 + 5,
                source="internal",
                op_type_id="T1",
                op_type_name="Assembly",
                machine_id="M1",
                operator_id="O1",
                supplier_id=None,
                setup_hours=0.0,
                unit_hours=0.5,
                ext_days=None,
                ext_group_id=None,
                ext_merge_mode=None,
                ext_group_total_days=None,
            )
        )
        for tail_id in branch_tails:
            edges.append(OperationGraphEdge(f"op:{tail_id}", f"op:{join_id}"))
        prev_join = join_id

    from tests._support.schedule_decode import required_hours_by_op_id

    nodes = build_operation_nodes_from_rows(
        rows, required_hours_by_op_id=required_hours_by_op_id(rows, {"B1": batch}),
        resource_pool=DISABLED_RESOURCE_POOL, frozen_op_ids=frozenset(),
    )
    assert len(nodes) == 112
    assert nodes[0].external_group_key == ("B1", "G0", "P1")
    assert nodes[3].external_group_key == ("B1", "G0", "P2")
    # Common join operation uses full batch quantity (2 * 0.5h = 60 min).
    assert nodes[6].duration_minutes == 60

    analysis = ScheduleGraphAnalysisService().analyze_precedence(nodes, edges, metrics_mode="full")
    # Per stage: longer parallel branch P2 merged group (1440m once) + P2 internal (180m) + join (60m) = 1680m.
    assert analysis.critical_path_minutes == 16 * 1680
    assert analysis.node_metrics["op:4"]["downstream_critical_minutes"] == 16 * 1680
    # P1 branch keeps its own 1440m merged group + 60m internal duration before joining the remaining 15 stages.
    assert analysis.node_metrics["op:1"]["downstream_critical_minutes"] == 1440 + 60 + 60 + 15 * 1680
    assert len(analysis.critical_path) == 16 * 4
