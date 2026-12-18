"""EC lower-layer fixtures, not candidate/trial entrypoint or worker bypasses.

All inputs come from a fresh current-schema SQLite database and the production
prepared input. slot_payload places each operation on the real operator calendar
(the evaluate kernel's ``EVAL_MODE_REBASE_REPLAY`` estimate) with explicit per-operation work.
"""

from datetime import datetime

from core.infrastructure.wire_codec import ADJUST_APPLIED, EVAL_MODE_REBASE_REPLAY, EvalAdjustmentRow
from core.models.batch import RUSH_BATCH_PRIORITIES
from core.models.duration import HOUR_US
from core.models.schedule_arrangement import ValidatedScheduleRow, arrangement_row
from core.services.workbench.facts.calendar_inputs import CAPTURE_CALENDAR_TABLES
from core.services.workbench.facts.eval_frame import EvalCalendar, EvalFrame
from core.services.workbench.facts.piece_scope import build_piece_adoption_scope
from core.shared.local_datetime import datetime_to_us, us_to_datetime
from tests.workbench.run_candidate_adoption_support import snapshot
from tests.workbench.run_candidate_support import candidate_case as candidate_case  # noqa: F401
from tests.workbench.run_compute_support import prepare_run_input

START = datetime(2026, 9, 9, 8)


def split(case):
    """Use explicit split stages, with two stages per piece and common ends."""
    unit = HOUR_US // 4
    quantity = 3
    case.conn.execute("UPDATE Batches SET quantity=? WHERE batch_id='B1'", (quantity,))
    case.conn.execute("UPDATE BatchOperations SET seq=10,unit_us=? WHERE id=?", (unit, case.op_id))
    ops = {(None, 10): case.op_id}
    for piece in ("item-A", "item-B", "item-C"):
        for seq in (20, 30):
            ops[piece, seq] = case.operation(seq=seq, piece_id=piece, op_code=piece + "-" + str(seq), unit_us=unit)
    ops[None, 40] = case.operation(seq=40, unit_us=unit)
    case.conn.commit()
    return ops


def lower_input(case, *batch_ids):
    """The production prepared input for the selected batches, read in its own snapshot."""
    ids = batch_ids or ("B1",)
    return prepare_run_input(case.conn, case.settings(*ids), case.projections(*ids))


def _calendar_slot(prepared, op, operator_id, start, work_us):
    """``op`` 从 ``start`` 起按人员 ``operator_id`` 的日历推 ``work_us`` 有效工时的起止（复核内核的估时，与采用复核同一份
    日历）。"""
    frame = EvalFrame(EVAL_MODE_REBASE_REPLAY, (), (operator_id,))
    start_us = datetime_to_us(start)
    frame.forward_from(start_us)
    urgent = prepared.batches[op.batch_id].priority in RUSH_BATCH_PRIORITIES
    tables = prepared.facts.captured_tables(CAPTURE_CALENDAR_TABLES)
    (result,) = frame.run(
        EvalCalendar(tables.__getitem__, prepared.facts.checks().catalogs),
        adjustments=[EvalAdjustmentRow(start_us, False, urgent, frame.operator_ref(operator_id)[1], work_us)],
    ).adjust_results
    assert result.outcome == ADJUST_APPLIED, result
    return us_to_datetime(result.est_start_us), us_to_datetime(result.end_us)


def slot_payload(prepared, *, placements=None):
    """Real calendar placements, never a claim of a completed production run: protected seeds as they are, then every
    other operation in sequence order from its placement (default the run start), after its predecessors and clear of
    the rows already placed on its machine or operator."""
    placements = placements or {}
    scope = build_piece_adoption_scope(
        [{"id": op.id, "batch_id": op.batch_id, "piece_id": op.piece_id, "seq": op.seq} for op in prepared.operations],
        {key: batch.quantity for key, batch in prepared.batches.items()},
    )
    work = {row.op_id: row for row in scope.operations}
    result = {seed["op_id"]: arrangement_row(seed) for seed in prepared.seeds.seed_results}
    reschedulable = (op for op in prepared.operations if op.id in prepared.allowed_op_ids)
    for op in sorted(reschedulable, key=lambda item: (item.seq, item.id)):
        if op.id in result:
            continue
        assert op.source == "internal", op
        machine_id, operator_id = prepared.presets[op.id]
        target = work[op.id]
        start = max([placements.get(op.id, prepared.start), *(result[key].end_time for key in target.predecessor_op_ids)])
        work_us = op.setup_us + op.unit_us * target.target_quantity
        while True:
            begin, end = _calendar_slot(prepared, op, operator_id, start, work_us)
            blocking = [
                row.end_time for row in result.values()
                if (row.machine_id == machine_id or row.operator_id == operator_id)
                and row.start_time < end and begin < row.end_time
            ]
            if not blocking:
                break
            start = max(blocking)
        result[op.id] = ValidatedScheduleRow(
            op_id=op.id, machine_id=machine_id, operator_id=operator_id,
            start_time=begin, end_time=end, source=op.source,
        )
    return list(result.values())


def checked_read_only(case, function):
    before, changes = snapshot(case.conn), case.conn.total_changes
    try:
        return function()
    finally:
        assert snapshot(case.conn) == before
        assert case.conn.total_changes == changes
