"""Real resource, readiness, calendar and external-precedence integration."""

from datetime import datetime

import pytest

from core.models.duration import DAY_US, HOUR_US
from core.shared.local_datetime import datetime_to_us
from tests.workbench.identity_metadata_support import insert_row
from tests.workbench.run_compute_support import (
    admitted_dispositions,
    compute_admitted,
    compute_run,
    selected_candidate,
    unchanged,
)
from tests.workbench.run_compute_support import run_case as _run_case  # noqa: F401


@pytest.mark.parametrize("hold", ["recorded_retention", "window"])
def test_only_the_hold_window_keeps_an_original_arrangement(run_case, hold):
    """本次显式填的不重排时段照样保持原安排（08:00-10:00 原样留下）；
    正式计划行上记下的保留原因（上次按不重排时段保留）不延续到这次，这道工序照常按现在的工时重排（3 件 × 0.25 小时）。"""
    case = run_case
    successor = case.operation(seq=2)
    case.plan(1, [case.op_id])
    settings = case.settings(hold_window={"start": "2026-09-09T09:00:00", "end": "2026-09-09T09:01:00"})
    if hold == "recorded_retention":
        case.conn.execute("UPDATE Schedule SET retention_reason='hold_window'")
        settings = case.settings()
    case.conn.commit()
    result = unchanged(case, lambda: compute_run(case.conn, settings, case.projections()))
    held = hold == "window"
    selected_input = selected_candidate(result).business
    assert {seed["op_id"] for seed in selected_input.seeds.seed_results} == ({case.op_id} if held else set())
    expected = (datetime(2026, 9, 9, 8), datetime(2026, 9, 9, 10) if held else datetime(2026, 9, 9, 8, 45))
    assert result.candidates
    for candidate in result.candidates:
        payload = candidate.payload
        rows = {row.op_id: row for row in payload.schedule_rows}
        assert (rows[case.op_id].start_time, rows[case.op_id].end_time) == expected
        assert rows[successor].start_time >= rows[case.op_id].end_time


@pytest.mark.parametrize("quantity,finish", [(3, datetime(2026, 9, 10, 1, 30)), (36, datetime(2026, 9, 10, 13, 30))])
def test_night_operator_calendar_efficiency_and_downtime_are_real(run_case, quantity, finish):
    case = run_case
    case.conn.execute("UPDATE Batches SET quantity=? WHERE batch_id='B1'", (quantity,))
    insert_row(case.conn, "WorkCalendar", dict(date="2026-09-09", day_type="workday", efficiency_bp=10000, allow_normal="yes", allow_urgent="yes",
               periods_json='[{"start":"22:30","end":"06:30","day_offset":0}]'))
    insert_row(case.conn, "OperatorCalendar", dict(operator_id="O1", date="2026-09-09", day_type="workday",
               efficiency_bp=5000, allow_normal="yes", allow_urgent="yes",
               periods_json='[{"start":"23:00","end":"07:00","day_offset":0}]'))
    insert_row(case.conn, "MachineDowntimes", dict(machine_id="M1", scope_type="machine", scope_value="M1",
               start_time="2026-09-09 22:00:00", end_time="2026-09-10 00:00:00",
               start_us=datetime_to_us(datetime(2026, 9, 9, 22)), end_us=datetime_to_us(datetime(2026, 9, 10)),
               reason_code="maintenance", status="active"))
    case.conn.commit()
    result = unchanged(case, lambda: compute_run(case.conn, case.settings(end_date="2026-09-10"), case.projections()))
    assert result.candidates
    for candidate in result.candidates:
        payload = candidate.payload
        row = payload.schedule_rows[0]
        assert row.start_time == datetime(2026, 9, 10)
        assert row.end_time == finish


def test_complex_merged_external_chain_and_shared_resource_competition(run_case):
    case = run_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('EXT','Heat treatment','external')")
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Supplier')")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','EXT')")
    insert_row(case.conn, "ExternalGroups", dict(group_id="EG", part_no="P1", start_seq=2, end_seq=3,
               merge_mode="merged", total_us=DAY_US // 4, supplier_id="S1"))
    external_ids = []
    for seq in (2, 3):
        insert_row(case.conn, "PartOperations", dict(part_no="P1", seq=seq, op_type_id="EXT", op_type_name="Heat treatment",
                   source="external", supplier_id="S1", ext_group_id="EG", setup_us=None, unit_us=None, status="active"))
        external_ids.append(case.operation(seq=seq, op_type_id="EXT", source="external", supplier_id="S1",
                                          machine_id=None, operator_id=None, setup_us=None, unit_us=None, ext_us=None))
    last = case.operation(seq=4)
    case.batch("B2", priority="urgent")
    competing = case.operation("B2", unit_us=HOUR_US)
    case.conn.commit()
    result = unchanged(case, lambda: compute_run(case.conn, case.settings("B1", "B2"), case.projections()))
    expected = {case.op_id, last, competing} | set(external_ids)
    assert result.candidates
    for candidate in result.candidates:
        payload = candidate.payload
        assert payload.scheduled_op_ids == expected
        rows = {row.op_id: row for row in payload.schedule_rows}
        first, second = (rows[op_id] for op_id in external_ids)
        assert first.start_time >= rows[case.op_id].end_time
        assert first.end_time == second.end_time
        assert first.start_time == second.start_time
        assert (first.end_time - first.start_time).total_seconds() == 6 * 3600
        assert rows[last].start_time >= second.end_time
        internal = sorted((row for row in rows.values() if row.source == "internal"), key=lambda row: row.start_time)
        assert all(left.end_time <= right.start_time for left, right in zip(internal, internal[1:]))


def test_compute_reads_shift_calendar_without_writes_and_next_run_sees_changes(run_case):
    case = run_case
    conn = case.conn
    conn.execute("INSERT INTO WorkCalendar(date,day_type,efficiency_bp,allow_normal,allow_urgent,periods_json) "
                 "VALUES ('2026-09-09','workday',10000,'yes','yes',?)",
                 ('[{"start":"08:00","end":"16:00","day_offset":0}]',))
    conn.execute("INSERT INTO WorkbenchShiftProfiles(profile_id,name,anchor_date,cycle_days) "
                 "VALUES ('S','Shift','2026-09-09',1)")
    conn.execute("INSERT INTO WorkbenchShiftPatternDays(profile_id,day_offset,is_rest,periods_json) "
                 "VALUES ('S',0,0,?)",
                 ('[{"start":"09:00","end":"17:00","day_offset":0}]',))
    conn.execute("INSERT INTO WorkbenchOperatorProfiles(operator_id,shift_profile_id) VALUES ('O1','S')")
    conn.commit()

    def run():
        from typing import Any

        projections = case.projections()
        dispositions = admitted_dispositions(conn, case.settings(), projections)
        result: Any = compute_admitted(conn, case.settings(), projections, dispositions)
        return result

    original = unchanged(case, run)
    assert selected_candidate(original).payload.schedule_rows[0].start_time == datetime(2026, 9, 9, 9)
    conn.execute("UPDATE WorkbenchShiftPatternDays SET periods_json=? WHERE profile_id='S'",
                 ('[{"start":"11:00","end":"17:00","day_offset":0}]',))
    conn.commit()
    changed = unchanged(case, run)
    assert selected_candidate(changed).payload.schedule_rows[0].start_time == datetime(2026, 9, 9, 11)


def test_zero_work_operation_is_published_as_a_point_after_its_predecessor(run_case):
    """零工时工序发布成紧接前道完工的点（开工即完工）。"""
    case = run_case
    zero_op = case.operation(seq=2, unit_us=0)
    case.conn.commit()
    result = unchanged(case, lambda: compute_run(case.conn, case.settings(), case.projections()))
    assert result.candidates
    for candidate in result.candidates:
        rows = {row.op_id: row for row in candidate.payload.schedule_rows}
        assert rows[zero_op].start_time == rows[zero_op].end_time == rows[case.op_id].end_time
