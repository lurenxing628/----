"""Shared candidate proof remains local to its read snapshot."""

import re
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import datetime

import pytest
from flask import Blueprint, Flask, g

from core.infrastructure.kernel_session import KernelSession
from core.infrastructure.wire_codec import EVAL_MODE_VALIDATE_ONLY, EvalAdoptSegmentRow
from core.models.duration import DAY_US, HOUR_US
from core.models.workbench_command import WorkbenchCommandRejected
from core.models.workbench_piece_adoption import PieceAdoptionBlocked
from core.models.workbench_run_adoption import CandidateAdoptionBlocked
from core.services.workbench.run import candidate_adoption_storage, input_execution, piece_adoption
from core.services.workbench.run.adoption_evaluate import AdoptionVerdicts
from core.services.workbench.run.candidate_adoption_constraints import validate_adoption_constraints
from core.services.workbench.run.preflight_facts import LivePreflightFacts
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.shared.local_datetime import datetime_to_us, us_to_datetime
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.execution_ledger_support import publish_official_plan
from tests.workbench.piece_adoption_support import checked_read_only, lower_input, slot_payload, split
from tests.workbench.piece_chain_support import piece_candidate
from tests.workbench.piece_chain_support import trial_case as trial_case  # noqa: F401
from tests.workbench.run_candidate_adoption_support import BASE, INTENT, KEY, api, snapshot
from tests.workbench.run_candidate_adoption_support import service as candidate_service
from tests.workbench.run_candidate_support import compute
from tests.workbench.run_compute_support import prepare_run_input
from tests.workbench.run_decision_support import operation_ref
from tests.workbench.trial_adoption_support import external_operation
from web.routes.workbench.batches import register_batch_routes
from web.runtime_host import install_wall_clock


def test_piece_candidates_reuse_proof_but_adoption_rechecks_current_quantities(trial_case, monkeypatch):
    case = trial_case
    split(case)
    quantity_checks = []
    original = input_execution.verify_piece_quantities

    def count_quantities(scope, refs, projections):
        quantity_checks.append(scope)
        return original(scope, refs, projections)

    monkeypatch.setattr(input_execution, "verify_piece_quantities", count_quantities)
    prepared = lower_input(case)
    payload = slot_payload(prepared)
    for _ in range(2):
        piece_adoption.validate_piece_adoption(prepared=prepared, payload=payload)
    assert quantity_checks == [prepared.piece_scope]

    publish_official_plan(
        case.conn,
        1,
        [
            {
                "op_id": row.op_id,
                "machine_id": row.machine_id,
                "operator_id": row.operator_id,
                "start_time": row.start_time.isoformat(),
                "end_time": row.end_time.isoformat(),
            }
            for row in payload
        ],
    )
    case.conn.commit()
    outcome = case.command("create", case.task(1, case.op_id), case.values(None))
    assert outcome["result"] == "committed", outcome
    with pytest.raises(PieceAdoptionBlocked) as caught:
        prepare_run_input(case.conn, case.settings("B1"), case.projections("B1"))
    assert caught.value.code == "piece_execution_quantity_unproven"
    assert quantity_checks == [prepared.piece_scope, prepared.piece_scope]


def _maintain_operation(case, op_id, fields):
    """经公开批次维护（``batch.operation_update``）改 B1 的一道工序：先读批次详情取写令牌再提交。"""
    app = Flask("piece-adoption-batch")
    install_wall_clock(app, datetime.now)
    app.config["WORKBENCH_SYSTEM_JOURNAL_DIR"] = case.app.config["WORKBENCH_SYSTEM_JOURNAL_DIR"]
    blueprint = Blueprint("workbench", __name__)
    register_batch_routes(blueprint)
    app.register_blueprint(blueprint)

    @app.before_request
    def bind():
        g.db = case.conn

    client = app.test_client()
    path = "/api/workbench/v1/entities/batch/" + case.ref("batch", "B1")
    token = client.get(path).get_json()["data"]["write_context"]["write_token"]
    response = client.post(path + "/operation_update", json={
        "request_key": "piece-adoption-operation-update", "write_token": token,
        "input": {"operation_ref": operation_ref(case, op_id), "fields": fields}})
    assert response.status_code == 200 and response.get_json()["result"] == "committed", response.get_json()


#: 采用核对按需才读的日历班次表（人员班次绑定随预检表读，不在其中）与停机表。
_CALENDAR_TABLES = frozenset({
    "WorkbenchCalendarDefaults", "WorkCalendar", "OperatorCalendar", "WorkbenchShiftProfiles", "WorkbenchShiftPatternDays",
})
_CALENDAR_AND_DOWNTIME = _CALENDAR_TABLES | {"MachineDowntimes"}
_READ_TABLE = re.compile(r'\b(?:FROM|JOIN)\s+"?(\w+)')


def _tables_read(statements):
    """一条真连接执行的 SELECT 读过的表名。"""
    return {name for sql in statements if sql.lstrip().upper().startswith("SELECT") for name in _READ_TABLE.findall(sql)}


@contextmanager
def _traced(conn):
    """这段时间里 ``conn`` 执行的全部 SQL。"""
    statements = []
    conn.set_trace_callback(statements.append)
    try:
        yield statements
    finally:
        conn.set_trace_callback(None)


def test_reused_piece_scope_refuses_adoption_after_a_public_route_change(trial_case):
    """分件候选按受理归档排出后，经公开批次维护改汇合工序的单件工时：采用在任何分件核对之前按现场工作范围重新取证，
    预检与提交都拒绝为 ``snapshot_stale``，零写入。新鲜时这份正时长自制候选读齐日历班次表与停机表；过期的预检与提交
    只读分裂诊断要读的，日历班次表与停机表一次都不读。"""
    case = trial_case
    ids, _, refs = piece_candidate(case)
    with _traced(case.conn) as fresh:
        checked = candidate_service(case.conn).preview(refs[0])
    assert checked["validation"]["can_adopt"] is True, checked
    assert _CALENDAR_AND_DOWNTIME <= _tables_read(fresh), _tables_read(fresh)
    _maintain_operation(case, ids[None, 40], {"unit_hours": 0.5})
    before = snapshot(case.conn)
    with _traced(case.conn) as previewed, pytest.raises(WorkbenchCommandRejected) as stale:
        candidate_service(case.conn).preview(refs[0])
    assert stale.value.code == "snapshot_stale"
    with _traced(case.conn) as adopted, pytest.raises(WorkbenchCommandRejected) as rejected:
        candidate_service(case.conn).adopt(refs[0], checked["write_context"]["write_token"], KEY, INTENT)
    assert rejected.value.code == "snapshot_stale"
    for statements in (previewed, adopted):
        read = _tables_read(statements)
        assert "BatchOperations" in read and not read & _CALENDAR_AND_DOWNTIME, read
    assert snapshot(case.conn) == before


def _adopts(case, ref):
    """这个候选经公开路由（每个请求新开真连接）的采用预检与持票采用照常成功。"""
    client = api(case)
    checked = client.post(BASE + ref + "/adopt-preview", json={})
    assert checked.status_code == 200 and checked.get_json()["data"]["validation"]["can_adopt"] is True, checked.get_json()
    adopted = client.post(BASE + ref + "/adopt", json={
        "write_token": checked.get_json()["data"]["write_context"]["write_token"], "request_key": KEY, "input": INTENT})
    assert adopted.status_code == 200 and adopted.get_json()["result"] == "committed", adopted.get_json()


def test_external_piece_candidate_adopts(trial_case):
    """B2 两件、只有第 2 道外协（每件一道，供应商 S1）：纯外协分件候选的采用预检与持票提交都照常成功。"""
    case = trial_case
    external_operation(case)
    case.batch("B2", quantity=2)
    for piece in ("item-A", "item-B"):
        case.operation("B2", seq=2, piece_id=piece, op_code="B2-2-" + piece, op_type_id="EXT",
                       op_type_name="Heat treatment", source="external", supplier_id="S1", machine_id=None,
                       operator_id=None, setup_us=None, unit_us=None, ext_us=2 * DAY_US)
    case.conn.commit()
    _, refs = compute(case, case.settings("B2"))
    _adopts(case, refs[0])


def test_point_candidate_adopts(trial_case):
    """B2 只有一道真零工时自制工序：合法零工时点候选的采用预检与持票提交都照常成功。"""
    case = trial_case
    case.batch("B2")
    case.operation("B2", setup_us=0, unit_us=0)
    case.conn.commit()
    _, refs = compute(case, case.settings("B2"))
    _adopts(case, refs[0])


def test_piece_adoption_downtime_conflict_still_blocks(trial_case):
    """正时长自制分件候选的采用预检先通过；在它首道自制安排的时段登记真实停机后，预检 200 不签票、持原票提交 409。"""
    case = trial_case
    _, _, refs = piece_candidate(case)
    ref = refs[0]
    client = api(case)
    checked = client.post(BASE + ref + "/adopt-preview", json={}).get_json()["data"]
    assert checked["validation"]["can_adopt"] is True, checked
    adopt = {"write_token": checked["write_context"]["write_token"], "request_key": KEY, "input": INTENT}
    machine, start_us, end_us = case.conn.execute(
        "SELECT machine_id,start_us,end_us FROM WorkbenchRunCandidateTasks WHERE candidate_ref=? AND source='internal'"
        " ORDER BY ordinal LIMIT 1", (ref,)).fetchone()
    case.conn.execute(
        "INSERT INTO MachineDowntimes(machine_id,scope_type,scope_value,start_time,end_time,start_us,end_us,"
        "reason_code,status) VALUES (?,'machine',?,?,?,?,?,'maintenance','active')",
        (machine, machine, str(us_to_datetime(start_us)), str(us_to_datetime(end_us)), start_us, end_us))
    case.conn.commit()
    blocked = client.post(BASE + ref + "/adopt-preview", json={})
    data = blocked.get_json()["data"]
    assert blocked.status_code == 200 and data["write_context"]["write_token"] is None, data
    assert [item["code"] for item in data["validation"]["issues"]] == ["piece_calendar_duration_conflict"]
    rejected = client.post(BASE + ref + "/adopt", json=adopt)
    assert (rejected.status_code, rejected.get_json()["error"]["code"]) == (409, "piece_calendar_duration_conflict")


def test_piece_point_moved_off_shift_refuses_adoption(trial_case):
    """分件里 item-A 的第 20 道是真零工时点：按实际班次排出的原时刻照常通过分件采用复核；同一点挪到凌晨 3 点（班外），
    复核拒为 ``point_calendar_conflict``，两次都零写入。"""
    case = trial_case
    case.conn.execute("UPDATE Batches SET quantity=2 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET seq=10,unit_us=? WHERE id=?", (HOUR_US // 4, case.op_id))
    point = case.operation(seq=20, piece_id="item-A", op_code="B1-item-A-point", setup_us=0, unit_us=0)
    case.operation(seq=20, piece_id="item-B", op_code="B1-item-B-work", unit_us=HOUR_US // 4)
    case.conn.commit()
    prepared = lower_input(case)
    payload = slot_payload(prepared)
    row = next(item for item in payload if item.op_id == point)
    assert row.start_time == row.end_time
    checked_read_only(case, lambda: piece_adoption.validate_piece_adoption(prepared=prepared, payload=payload))
    night = row.start_time.replace(hour=3)
    moved = [replace(item, start_time=night, end_time=night) if item.op_id == point else item for item in payload]
    with pytest.raises(PieceAdoptionBlocked) as caught:
        checked_read_only(case, lambda: piece_adoption.validate_piece_adoption(prepared=prepared, payload=moved))
    assert caught.value.code == "point_calendar_conflict"


def test_piece_point_refusals_come_in_row_order_before_payload_errors(trial_case):
    """同一分件载荷里，班外的真零工时点（内核判冲突）与压成零时长的正工时工序（Python 判有工时）谁的行在前就报谁，两者都
    先于重复行这类载荷汇总错误；没有点问题时重复行照常报 ``duplicate_schedule_rows``。每次都零写入。"""
    case = trial_case
    case.conn.execute("UPDATE Batches SET quantity=2 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET seq=10,unit_us=? WHERE id=?", (HOUR_US // 4, case.op_id))
    point = case.operation(seq=20, piece_id="item-A", op_code="B1-item-A-point", setup_us=0, unit_us=0)
    work = case.operation(seq=20, piece_id="item-B", op_code="B1-item-B-work", unit_us=HOUR_US // 4)
    case.conn.commit()
    prepared = lower_input(case)
    payload = slot_payload(prepared)
    rows = {item.op_id: item for item in payload}
    night = rows[point].start_time.replace(hour=3)
    off_shift = replace(rows[point], start_time=night, end_time=night)
    squeezed = replace(rows[work], end_time=rows[work].start_time)
    others = [item for item in payload if item.op_id not in (point, work)]
    assert others

    def refused(candidate_rows):
        with pytest.raises(PieceAdoptionBlocked) as caught:
            checked_read_only(case, lambda: piece_adoption.validate_piece_adoption(prepared=prepared, payload=candidate_rows))
        return caught.value.code

    assert refused([off_shift, squeezed, *others, others[0]]) == "point_calendar_conflict"
    assert refused([squeezed, off_shift, *others, others[0]]) == "point_duration_nonzero"
    assert refused([*payload, others[0]]) == "duplicate_schedule_rows"


def test_candidate_point_moved_off_shift_by_a_shift_change_is_refused_not_a_server_error(trial_case):
    """B2 只有一道真零工时自制工序：按 08:00 开班排出的普通点候选照常预检签票；之后默认班次正常改成 09:00 开班，这一点
    落到班外：预检 200 不签票、报 ``candidate_constraint_unproven``，持原票提交 409 同码，零写入，绝不 500。"""
    case = trial_case
    case.batch("B2")
    point = case.operation("B2", setup_us=0, unit_us=0)
    case.conn.commit()
    _, refs = compute(case, case.settings("B2"))
    ref = refs[0]
    start_us, end_us = case.conn.execute(
        "SELECT start_us,end_us FROM WorkbenchRunCandidateTasks WHERE candidate_ref=? AND op_id=?", (ref, point)).fetchone()
    assert start_us == end_us and us_to_datetime(start_us).hour == 8
    client = api(case)
    checked = client.post(BASE + ref + "/adopt-preview", json={})
    assert checked.status_code == 200 and checked.get_json()["data"]["validation"]["can_adopt"] is True, checked.get_json()
    adopt = {"write_token": checked.get_json()["data"]["write_context"]["write_token"], "request_key": KEY,
             "input": INTENT}
    case.conn.execute("UPDATE WorkbenchCalendarDefaults SET periods_json=? WHERE singleton=1",
                      ('[{"start":"09:00","end":"17:00","day_offset":0}]',))
    case.conn.commit()
    blocked = client.post(BASE + ref + "/adopt-preview", json={})
    data = blocked.get_json()["data"]
    assert blocked.status_code == 200 and data["write_context"]["write_token"] is None, blocked.get_json()
    assert data["validation"]["can_adopt"] is False
    assert [item["code"] for item in data["validation"]["issues"]] == ["candidate_constraint_unproven"]
    before = snapshot(case.conn)
    rejected = client.post(BASE + ref + "/adopt", json=adopt)
    assert (rejected.status_code, rejected.get_json()["error"]["code"]) == (409, "candidate_constraint_unproven")
    assert snapshot(case.conn) == before


def _candidate(case, key, settings):
    accepted = case.accept(key=key, settings=settings)
    run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert run["state"] == "complete", run
    return run["candidates"][0]["candidate_ref"]


def test_exact_completed_point_adopts_without_a_shift_query(trial_case, monkeypatch):
    """B2 两道自制工序在 M2/O2：第 1 道真零工时，正式采用后在 09-09 10:00 零时长报齐；再排出的候选把它原样当完工实绩
    点、第 2 道照常排。采用预检那一帧只为第 2 道问按日历的工时，完工实绩点不问内核班次（不发零工时的点查询）。"""
    case = trial_case
    case.batch("B2")
    point = case.operation("B2", seq=1, setup_us=0, unit_us=0, machine_id="M2", operator_id="O2")
    case.operation("B2", seq=2, machine_id="M2", operator_id="O2")
    case.conn.commit()
    settings = case.settings("B2", start_date="2026-09-10")
    first = _candidate(case, "exact-point-first-run", settings)
    checked = candidate_service(case.conn).preview(first)
    version = candidate_service(case.conn).adopt(
        first, checked["write_context"]["write_token"], "exact-point-adopt-0001", INTENT)["data"]["official_plan"]["version"]
    done = "2026-09-09T10:00:00"
    reported = case.command("create", case.task(version, point), case.values(
        3, actual_start=done, actual_end=done, effective_processing_hours=0,
        actual_machine_ref=case.ref("machine", "M2"), actual_operator_ref=case.ref("operator", "O2")))
    assert reported["result"] == "committed", reported
    ref = _candidate(case, "exact-point-second-run", settings)
    done_us = datetime_to_us(datetime.fromisoformat(done))
    assert tuple(case.conn.execute(
        "SELECT start_us,end_us,machine_id,operator_id FROM WorkbenchRunCandidateTasks WHERE candidate_ref=? AND op_id=?",
        (ref, point)).fetchone()) == (done_us, done_us, "M2", "O2")

    frames = []
    evaluate = KernelSession.evaluate

    def observed(session, request):
        if request.mode == EVAL_MODE_VALIDATE_ONLY:
            frames.append(request)
        return evaluate(session, request)

    monkeypatch.setattr(KernelSession, "evaluate", observed)
    assert candidate_service(case.conn).preview(ref)["validation"]["can_adopt"] is True
    (frame,) = frames
    assert [query.work_us for query in frame.dur_queries] == [3 * HOUR_US // 4]


def test_corrected_completed_point_adopts_with_no_read_after_the_adoption_read(trial_case, monkeypatch):
    """B2 第 1 道真零工时自制（M2/O2）、第 2 道外协：正式采用后第 1 道在 09-09 10:00 零时长报齐，再排出的候选把它原样当
    完工实绩点、外协照常排。之后先只改这条报工的备注：修订已变走慢路，实绩没变，这一点照旧原样重放，采用预检通过；
    再把完工时刻更正到 11:00：现场处置与排产时的对不上，按 ``candidate_disposition_mismatch`` 拒绝。两次读事务结束后
    都不再按写入标记补读任何事实。"""
    case = trial_case
    external_operation(case)
    case.batch("B2")
    point = case.operation("B2", seq=1, setup_us=0, unit_us=0, machine_id="M2", operator_id="O2")
    case.operation("B2", seq=2, op_code="B2-2", op_type_id="EXT", op_type_name="Heat treatment", source="external",
                   supplier_id="S1", machine_id=None, operator_id=None, setup_us=None, unit_us=None, ext_us=2 * DAY_US)
    case.conn.commit()
    settings = case.settings("B2", start_date="2026-09-10")
    first = _candidate(case, "corrected-point-first-run", settings)
    checked = candidate_service(case.conn).preview(first)
    version = candidate_service(case.conn).adopt(
        first, checked["write_context"]["write_token"], "corrected-point-adopt-0001", INTENT)["data"]["official_plan"]["version"]
    done = "2026-09-09T10:00:00"
    reported = case.command("create", case.task(version, point), case.values(
        3, actual_start=done, actual_end=done, effective_processing_hours=0,
        actual_machine_ref=case.ref("machine", "M2"), actual_operator_ref=case.ref("operator", "O2")))
    assert reported["result"] == "committed", reported
    ref = _candidate(case, "corrected-point-second-run", settings)
    resumed, slow = [], []
    read_at_stamp = LivePreflightFacts.read_at_stamp
    same_work_scope = candidate_adoption_storage.same_work_scope

    def observed(facts, reader):
        if facts.stamp is not None:
            resumed.append(reader)
        return read_at_stamp(facts, reader)

    def compared(*args, **kwargs):
        slow.append(args)
        return same_work_scope(*args, **kwargs)

    monkeypatch.setattr(LivePreflightFacts, "read_at_stamp", observed)
    monkeypatch.setattr(candidate_adoption_storage, "same_work_scope", compared)
    report = [reported["data"]["rows"][0]]

    def previewed(change):
        corrected = case.command("correct", report[0]["report_ref"], {
            "original_revision_ref": report[0]["revision_ref"], "reason": "核对报工", **change})
        assert corrected["result"] == "committed", corrected
        report[0] = corrected["data"]["rows"][0]
        del slow[:]
        validation = candidate_service(case.conn).preview(ref)["validation"]
        assert len(slow) == 1 and resumed == []
        return validation

    assert previewed({"remark": "复核过"}) == {"status": "valid", "can_adopt": True, "issues": []}
    moved = previewed({"actual_start": "2026-09-09T11:00:00", "actual_end": "2026-09-09T11:00:00"})
    assert [item["code"] for item in moved["issues"]] == ["candidate_disposition_mismatch"], moved


def test_formal_adoption_checks_planned_rows_against_completed_actuals(trial_case):
    """B1 第 1 道已在 M1/O1 报完 09-09 08:00–10:00（第 2 道未做），同场 B2 一道自制工序排在实绩之后，照常通过正式采用
    复核。把 B2 挪到 M1 上 09:00 开工、改由没有 M1 授权的 O2 做：这行资源资格有问题仍参与占用重叠，复核按重叠拒绝
    （重叠先于逐行问题），零写入。"""
    case = trial_case
    case.operation("B1", seq=2)
    case.batch("B2")
    other = case.operation("B2")
    case.conn.commit()
    case.plan(1, [case.op_id])
    reported = case.command("create", case.task(1, case.op_id), case.values(3))
    assert reported["result"] == "committed", reported
    prepared = lower_input(case, "B1", "B2")
    assert prepared.execution_guard.execution_completed_op_ids == {case.op_id}
    payload = slot_payload(prepared)
    row = next(item for item in payload if item.op_id == other)
    assert (row.machine_id, row.operator_id) == ("M1", "O1") and row.start_time >= datetime(2026, 9, 9, 10)
    checked_read_only(case, lambda: validate_adoption_constraints(prepared, payload))
    moved = replace(row, operator_id="O2", start_time=datetime(2026, 9, 9, 9),
                    end_time=datetime(2026, 9, 9, 9) + (row.end_time - row.start_time))
    with pytest.raises(CandidateAdoptionBlocked) as caught:
        checked_read_only(case, lambda: validate_adoption_constraints(
            prepared, [moved if item.op_id == other else item for item in payload]))
    assert caught.value.code == "candidate_resource_overlap"


def test_adoption_overlap_encodes_only_history_on_a_planned_resource(trial_case, monkeypatch):
    """B1（M1/O1）与 B3（M3/O3）都在 09-09 08:00–10:00 报完整批结案，成为只排 B2 时的范围外实占；B2 一道工序在 M1/O2
    （O2 获 M1 授权）。
    采用帧只编与计划段同资源的历史：B1 那段只留共享的 M1、人员一侧置空，B3 整段不编，O1、M3、O3 都不进帧目录。B2 挪到
    09:00 与 B1 的实绩在 M1 上重叠、挪到 10:00 首尾相接不重叠，两种判定与不裁剪时相同。"""
    case = trial_case
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M1')")
    case.batch("B2")
    other = case.operation("B2", operator_id="O2")
    case.batch("B3")
    outside = case.operation("B3", machine_id="M3", operator_id="O3")
    case.conn.commit()
    publish_official_plan(case.conn, 1, [
        {"op_id": op_id, "machine_id": machine, "operator_id": operator,
         "start_time": "2026-09-09T08:00:00", "end_time": "2026-09-09T10:00:00"}
        for op_id, machine, operator in ((case.op_id, "M1", "O1"), (outside, "M3", "O3"))
    ])
    case.conn.commit()
    for op_id, machine, operator in ((case.op_id, "M1", "O1"), (outside, "M3", "O3")):
        reported = case.command("create", case.task(1, op_id), case.values(
            3, actual_machine_ref=case.ref("machine", machine), actual_operator_ref=case.ref("operator", operator)))
        assert reported["result"] == "committed", reported
    prepared = lower_input(case, "B2")
    eight, nine, ten = (datetime(2026, 9, 9, hour) for hour in (8, 9, 10))
    assert {(occ.start_time, occ.end_time, occ.machine_id, occ.operator_id)
            for occ in prepared.execution_guard.historical_occupancies} == {
        (eight, ten, "M1", "O1"), (eight, ten, "M3", "O3")}
    (row,) = slot_payload(prepared)
    assert (row.op_id, row.machine_id, row.operator_id) == (other, "M1", "O2")
    length = row.end_time - row.start_time

    frames = []
    evaluate = KernelSession.evaluate

    def observed(session, request):
        if request.mode == EVAL_MODE_VALIDATE_ONLY:
            frames.append(request)
        return evaluate(session, request)

    monkeypatch.setattr(KernelSession, "evaluate", observed)
    history = EvalAdoptSegmentRow(datetime_to_us(eight), datetime_to_us(ten), True, True, 0, False, 0)
    for start, overlap in ((nine, True), (ten, False)):
        moved = replace(row, start_time=start, end_time=start + length)
        verdicts = AdoptionVerdicts(prepared, [moved])
        assert verdicts.resource_overlap is overlap
        frame = frames.pop()
        assert (frame.machine_count, frame.operator_count, len(frame.cal_operators)) == (1, 1, 1)
        assert list(frame.adopt_segments) == [EvalAdoptSegmentRow(
            datetime_to_us(start), datetime_to_us(start + length), False, True, 0, True, 0), history]
