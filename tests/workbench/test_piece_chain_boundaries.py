"""Real admission freshness, missing work, protected points and transactional failure."""

from contextlib import nullcontext
from dataclasses import replace
from datetime import date, datetime, timedelta

import pytest

from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_piece_adoption import PieceAdoptionBlocked
from core.models.workbench_run_compute import CandidateRunInputError
from core.services.workbench.facts.official_scope_coverage import OfficialScopeGaps, official_scope_gaps
from core.services.workbench.facts.preflight_dependencies import material_deferred_reasons
from core.services.workbench.facts.run_input_readonly import candidate_read_snapshot
from core.services.workbench.run import piece_adoption
from core.services.workbench.run.compute_validation import prepare_candidate_validation_context, validate_candidate
from core.services.workbench.run.input import prepare_solver_input
from core.services.workbench.run.input_runtime import prepare_solver_resources
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests.workbench.piece_adoption_support import START, checked_read_only, lower_input, slot_payload, split
from tests.workbench.piece_chain_support import piece_candidate, piece_layout
from tests.workbench.piece_chain_support import trial_case as trial_case  # noqa: F401
from tests.workbench.run_candidate_adoption_support import INTENT
from tests.workbench.run_candidate_adoption_support import service as candidate_adoption
from tests.workbench.run_compute_support import prepare_run_input
from tests.workbench.trial_support import connect, snapshot


def test_other_connection_drift_saves_archived_candidate_and_rejects_adoption(trial_case):
    case = trial_case
    piece_layout(case)
    accepted = case.accept()
    other = connect(case.path)
    try:
        other.execute("UPDATE BatchOperations SET unit_hours=0.5 WHERE piece_id='item-A'")
        other.commit()
    finally:
        other.close()
    before_schedule = case.conn.execute("SELECT * FROM Schedule ORDER BY rowid").fetchall()
    before_history = case.conn.execute("SELECT * FROM ScheduleHistory ORDER BY rowid").fetchall()
    outcome = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    assert outcome["state"] == "complete" and outcome["candidates"]
    assert not case.conn.in_transaction
    candidate_ref = outcome["candidates"][0]["candidate_ref"]
    with pytest.raises(WorkbenchCommandRejected) as stale:
        candidate_adoption(case.conn).preview(candidate_ref)
    assert stale.value.code == "snapshot_stale"
    assert case.conn.execute("SELECT * FROM Schedule ORDER BY rowid").fetchall() == before_schedule
    assert case.conn.execute("SELECT * FROM ScheduleHistory ORDER BY rowid").fetchall() == before_history


def test_actual_insert_failure_rolls_back_whole_piece_adoption(trial_case):
    case = trial_case
    case.conn.execute(
        'CREATE TRIGGER ef_piece_failure BEFORE INSERT ON "WorkbenchCommandReceipts" '
        "WHEN NEW.action='scheduling.candidate.adopt' "
        "BEGIN SELECT RAISE(ABORT,'EF partial-write failure'); END"
    )
    case.conn.commit()
    _, _, refs = piece_candidate(case)
    ref, svc = refs[0], candidate_adoption(case.conn)
    preview = svc.preview(ref)
    assert preview["validation"]["can_adopt"], preview
    before = snapshot(case.conn)
    with pytest.raises(WorkbenchCommandRejected) as not_saved:
        svc.adopt(ref, preview["write_context"]["write_token"], "ef-piece-rollback-0001", INTENT)
    assert not_saved.value.code == "storage_failure"
    assert snapshot(case.conn) == before
    assert not case.conn.in_transaction
    assert svc.commands.repo.get("ef-piece-rollback-0001") is None


def test_closed_partial_piece_publication_keeps_adoption_and_protection_boundaries(trial_case):
    case = trial_case
    from tests.workbench.execution_ledger_support import publish_official_plan

    ids: dict = split(case)
    common = ids[None, 10]
    case.batch("B2")
    outside = case.operation(batch="B2")
    publish_official_plan(
        case.conn,
        1,
        [
            {"op_id": common, "machine_id": "M1", "operator_id": "O1",
             "start_time": START.isoformat(), "end_time": (START + timedelta(minutes=45)).isoformat()},
            {"op_id": outside, "machine_id": "M2", "operator_id": "O2",
             "start_time": (START + timedelta(hours=1)).isoformat(),
             "end_time": (START + timedelta(hours=1, minutes=45)).isoformat()},
        ],
    )
    case.conn.commit()
    case.config(freeze_window_enabled="yes", freeze_window_days=1)
    prepared = lower_input(case)
    assert prepared.seeds.frozen_op_ids == {common}
    full = slot_payload(prepared)
    keep = {common, ids["item-A", 20], ids["item-A", 30], ids["item-B", 20]}
    rows = [row for row in full if row.op_id in keep]
    assert {row.op_id for row in rows} < prepared.allowed_op_ids

    with candidate_read_snapshot(case.conn):
        calendar = prepare_solver_resources(prepared, prepare_solver_input(prepared)).calendar_engine

    def published(value):
        # Publication form: compute prepares the shared proof once, then checks each candidate.
        return lambda: piece_adoption.validate_piece_candidate(
            prepared=prepared,
            calendar=calendar,
            payload=value,
            context=piece_adoption.prepare_piece_validation_context(
                prepared, validation_context=prepare_candidate_validation_context(prepared)),
            failure_details=(),
        )

    def publish(candidate_rows):
        return checked_read_only(case, published(candidate_rows))

    def reject(candidate_rows, reason):
        with pytest.raises(PieceAdoptionBlocked) as caught:
            publish(candidate_rows)
        assert caught.value.code == reason

    checked_read_only(case, published(rows))
    with pytest.raises(PieceAdoptionBlocked) as caught:
        checked_read_only(case, lambda: piece_adoption.validate_piece_adoption(prepared=prepared, payload=rows))
    assert caught.value.code == "piece_scope_incomplete"
    checked_read_only(case, published(full))
    # 上一版正式计划的两道工序都没结案，都在活跃正式范围里；分件候选所选批次不含 B2，不能采用。
    assert prepared.active_official_op_ids == {common, outside}
    deferred_reasons = material_deferred_reasons(prepared.dispositions, prepared.settings)
    assert official_scope_gaps(prepared.active_official_op_ids, {op.id for op in prepared.operations},
                               deferred_reasons) == OfficialScopeGaps(deferred={}, unselected=frozenset({outside}))

    val_ctx = prepare_candidate_validation_context(prepared)
    with pytest.raises(CandidateRunInputError) as caught:
        validate_candidate(
            prepared,
            [row for row in rows if row.op_id != ids["item-A", 20]],
            failure_details=(),
            context=val_ctx,
        )
    assert caught.value.code == "candidate_predecessor_missing"
    with pytest.raises(CandidateRunInputError) as caught:
        validate_candidate(
            prepared,
            [row for row in rows if row.op_id != common],
            failure_details=(),
            context=val_ctx,
        )
    assert caught.value.code == "protected_seed_changed"
    late = [replace(row, start_time=row.start_time + timedelta(days=30),
                    end_time=row.end_time + timedelta(days=30)) if row.op_id == ids["item-A", 30] else row
            for row in rows]
    with pytest.raises(CandidateRunInputError) as caught:
        validate_candidate(prepared, late, failure_details=(), context=val_ctx)
    assert caught.value.code == "candidate_outside_window"
    reject([replace(row, operator_id="O2") if row.op_id == ids["item-A", 20] else row
            for row in rows], "piece_resource_invalid")
    first = next(row for row in rows if row.op_id == ids["item-A", 20])
    reject([replace(row, start_time=first.start_time, end_time=first.end_time)
            if row.op_id == ids["item-B", 20] else row for row in rows], "candidate_resource_overlap")


def test_mixed_piece_route_joins_and_fans_out_with_exact_edges():
    """连续共同工序之间只连一条边；进入分件阶段逐件接前沿，分件连续推进，汇合时一道共同工序接全部分件末道。"""
    from core.services.workbench.facts.piece_scope import build_piece_adoption_scope

    route = [
        (1, 10, None), (2, 20, None),                     # 两道连续共同工序
        (3, 30, "A"), (4, 30, "B"), (5, 30, "C"),         # 分件
        (6, 40, "A"), (7, 40, "B"), (8, 40, "C"),         # 连续分件
        (9, 50, None), (10, 60, None), (11, 70, None),    # 汇合后三道连续共同工序
        (12, 80, "C"), (13, 80, "A"), (14, 80, "B"),      # 再分件（行序与分件号无关）
        (15, 90, None),                                   # 再汇合
    ]
    ops = [{"id": op_id, "batch_id": "B", "piece_id": piece, "seq": seq} for op_id, seq, piece in route]
    scope = build_piece_adoption_scope(list(reversed(ops)), {"B": 3})
    assert [(item.op_id, item.piece_id, item.target_quantity, item.predecessor_op_ids) for item in scope.operations] == [
        (1, None, 3, ()), (2, None, 3, (1,)),
        (3, "A", 1, (2,)), (4, "B", 1, (2,)), (5, "C", 1, (2,)),
        (6, "A", 1, (3,)), (7, "B", 1, (4,)), (8, "C", 1, (5,)),
        (9, None, 3, (6, 7, 8)), (10, None, 3, (9,)), (11, None, 3, (10,)),
        (12, "C", 1, (11,)), (13, "A", 1, (11,)), (14, "B", 1, (11,)),
        (15, None, 3, (12, 13, 14)),
    ]
    # 分件开头的路线：首个分件阶段没有前道，汇合工序接全部分件。
    leading = build_piece_adoption_scope(
        [{"id": 1, "batch_id": "L", "piece_id": "A", "seq": 10}, {"id": 2, "batch_id": "L", "piece_id": "B", "seq": 10},
         {"id": 3, "batch_id": "L", "piece_id": None, "seq": 20}],
        {"L": 2},
    )
    assert [(item.op_id, item.predecessor_op_ids) for item in leading.operations] == [(1, ()), (2, ()), (3, (1, 2))]
    # 连续共同阶段之后的分件阶段漏了一件，照旧按分件缺漏拦下。
    with pytest.raises(PieceAdoptionBlocked) as exc_info:
        build_piece_adoption_scope([op for op in ops if op["id"] != 7], {"B": 3})
    assert exc_info.value.code == "piece_stage_incomplete"


def test_prepare_run_input_links_piece_zero_duration_and_predecessor_edges(trial_case):
    from core.services.workbench.execution.ledger import ExecutionLedgerService
    from core.services.workbench.execution.production_report_dependencies import ReportDependencies
    from core.services.workbench.run.preflight import PreflightService

    case = trial_case
    case.conn.execute("UPDATE Batches SET quantity=2 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET seq=10,unit_hours=0.25 WHERE id=?", (case.op_id,))
    point_op_id = case.operation(
        seq=20,
        piece_id="item-A",
        op_code="B1-item-A-point",
        setup_hours=0,
        unit_hours=0,
    )
    sibling_op_id = case.operation(
        seq=20,
        piece_id="item-B",
        op_code="B1-item-B-work",
        setup_hours=0,
        unit_hours=0.25,
    )
    case.conn.commit()

    prepared = prepare_run_input(case.conn, case.settings(), case.projections())
    assert prepared.piece_scope is not None
    assert [(item.op_id, item.sequence, item.target_quantity, item.predecessor_op_ids)
            for item in prepared.piece_scope.operations] == [
        (case.op_id, 10, 2, ()),
        (point_op_id, 20, 1, (case.op_id,)),
        (sibling_op_id, 20, 1, (case.op_id,)),
    ]

    payload = slot_payload(prepared)
    point_row = next(row for row in payload if row.op_id == point_op_id)
    assert point_row.start_time == point_row.end_time
    checked_read_only(
        case,
        lambda: piece_adoption.validate_piece_adoption(prepared=prepared, payload=payload),
    )

    case.batch("B2", quantity=1)
    first_single = case.operation(batch="B2", seq=10, op_code="B2-10")
    second_single = case.operation(batch="B2", seq=20)
    case.conn.commit()

    single_prepared = prepare_run_input(case.conn, case.settings("B2"), case.projections("B2"))
    assert single_prepared.piece_scope is None
    by_op = {row["op_id"]: row for row in single_prepared.dispositions}
    assert by_op[second_single]["sequence"] == 20
    assert by_op[second_single]["predecessor_refs"] == [by_op[first_single]["operation_ref"]]

    preflight_data = PreflightService(case.conn).evaluate_input(
        case.settings("B1", "B2"), material_day=date.today().isoformat(), evaluated_at=datetime(2026, 9, 10, 12)
    ).data
    assert preflight_data["counts"]["blocked_tasks"] == 0
    assert preflight_data["counts"]["ready_tasks"] == 5
    tasks_by_ref = {row["operation_ref"]: row for row in preflight_data["tasks"]}
    tasks_by_piece = {(row["batch_id"], row["piece_id"]): row for row in preflight_data["tasks"] if row["batch_id"] == "B1"}
    assert tasks_by_piece[("B1", None)]["sequence"] == 10 and type(tasks_by_piece[("B1", None)]["sequence"]) is int
    assert tasks_by_piece[("B1", "item-A")]["sequence"] == 20
    assert tasks_by_piece[("B1", "item-B")]["sequence"] == 20
    assert tasks_by_ref[by_op[first_single]["operation_ref"]]["sequence"] == 10
    assert tasks_by_ref[by_op[second_single]["operation_ref"]]["sequence"] == 20

    ledger = ExecutionLedgerService(case.conn)
    with ledger.read_snapshot() as scope:
        deps = ReportDependencies(scope, case.projections("B2").by_ref)
        assert deps.relatives(
            {"batch_id": "B2", "operation_ref": by_op[first_single]["operation_ref"]}
        ) == [by_op[second_single]["operation_ref"]]

    case.batch("B3", quantity=1)
    case.operation(batch="B3", seq=20, machine_id=None)
    case.operation(batch="B3", seq=30)
    case.conn.commit()
    skipped_preflight = PreflightService(case.conn).evaluate_input(
        case.settings("B3", missing_resource_policy="exclude"),
        material_day=date.today().isoformat(),
        evaluated_at=datetime(2026, 9, 10, 12),
    ).data
    assert [row["sequence"] for row in skipped_preflight["tasks"]] == [20, 30]
    pred_issues = [item for item in skipped_preflight["tasks"][1]["issues"] if item["code"] == "predecessor_excluded"]
    assert len(pred_issues) == 1 and pred_issues[0]["predecessor_sequence"] == 20
