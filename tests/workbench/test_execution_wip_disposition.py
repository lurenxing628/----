"""Batch 5 Wave 0 exec regressions: WIP continuation, pause release, slot effort, retention source, calibration exclusion."""

import json
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime

import pytest

from core.models.duration import HOUR_US
from core.models.enums import RetentionReason, ScheduleBasisKind
from core.models.schedule_arrangement import ValidatedScheduleRow
from core.models.workbench_calibration import CalibrationQuery
from core.models.workbench_run_adoption import CandidateAdoptionBlocked
from core.services.workbench.calibration.facts import evaluate_calibration
from core.services.workbench.calibration.service import WorkbenchCalibrationService, suggestion_detail
from core.services.workbench.execution.progress import WorkbenchExecutionProgressService
from core.services.workbench.facts.retention import RetentionSource, retention_reason
from core.services.workbench.run.candidate_adoption_constraints import validate_adoption_constraints
from core.services.workbench.run.input_effort import prepare_result_efforts, slot_standard_us
from core.services.workbench.run.preflight import PreflightService
from core.services.workbench.run.preflight_result import project_preflight_public_data
from core.services.workbench.run.worker import WorkbenchRunWorker
from core.shared.local_datetime import us_to_iso
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.execution_ledger_support import NOW
from tests.workbench.run_candidate_adoption_support import INTENT, adopt_public, preview
from tests.workbench.run_candidate_adoption_support import service as adoption_service
from tests.workbench.run_candidate_support import candidate_case as candidate_fixture  # noqa: F401
from tests.workbench.run_candidate_support import compute
from tests.workbench.run_compute_support import prepare_run_input
from tests.workbench.run_jobs_support import service as run_service
from tests.workbench.template_lineage_support import create as create_lineage_batch
from tests.workbench.template_lineage_support import instance_for
from tests.workbench.template_lineage_support import ledger_fixture as _ledger_fixture  # noqa: F401
from tests.workbench.template_lineage_support import lineage_case as _lineage_case  # noqa: F401
from web.routes.workbench.preflight import admit_preflight_input_token, issue_preflight_input_token


def _op_ref(conn, op_id: int) -> str:
    row = conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE active=1 AND source_key=?",
        (str(op_id),),
    ).fetchone()
    assert row is not None
    return str(row["ref"])


def _set_finish_estimate(conn, operation_ref: str, estimated_finish_at: str, *, at: datetime, key: str) -> None:
    result = WorkbenchExecutionProgressService(
        conn, clock=lambda: at, actor_provider=lambda: "local-os-user"
    ).set_finish_estimate(
        operation_ref,
        {"estimated_finish_at": estimated_finish_at, "declared_operator": "班长"},
        request_key=key,
    )
    assert result["result"] == "committed", result


def _register_pause(conn, operation_ref: str, *, at: datetime, key: str, reason: str = "让急单") -> str:
    result = WorkbenchExecutionProgressService(
        conn, clock=lambda: at, actor_provider=lambda: "local-os-user"
    ).register_pause(
        operation_ref,
        {"reason": reason, "declared_operator": "调度员"},
        request_key=key,
    )
    assert result["result"] == "committed", result
    return result["data"]["pause_ref"]


def _cancel_pause(conn, operation_ref: str, pause_ref: str, *, at: datetime, key: str) -> None:
    result = WorkbenchExecutionProgressService(
        conn, clock=lambda: at, actor_provider=lambda: "local-os-user"
    ).cancel_pause(operation_ref, {"pause_ref": pause_ref}, request_key=key)
    assert result["result"] == "committed", result


def _accept_and_compute(case, settings, *, now: datetime, key: str):
    prepared = PreflightService(case.conn).evaluate_input(
        settings, material_day=now.date().isoformat(), evaluated_at=now
    )
    assert not prepared.blockers, prepared.blockers
    input_ref = issue_preflight_input_token(prepared)[0]
    svc = run_service(case.conn, clock=lambda: now)
    prev = svc.preview(admit_preflight_input_token(input_ref), now=now)
    assert prev["write_context"]["capabilities"]["scheduling.run"] is True, prev["write_context"]
    accepted = svc.accept(input_ref, prev["write_context"]["write_token"], key)
    result = WorkbenchRunWorker(case.conn, clock=lambda: now, solve_host=SHARED_SOLVE_HOST).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    assert result is not None and result["state"] == "complete" and result["candidates"], result
    return accepted["run_ref"], result["candidates"][0]["candidate_ref"]


def test_wip_continuation_seeds_history_and_tail_frees_lunch_gap_and_advances_successor(candidate_case):
    """T1-1/T1-2: 上午 08-12 报工 50 件 + 13:00 开放段 + ETA 17:00，午休 12-13 空隙排得进他单，后道按 ETA 放行。"""
    case = candidate_case
    case.conn.execute(
        "UPDATE WorkbenchCalendarDefaults SET periods_json=? WHERE singleton=1",
        ('[{"start":"08:00","end":"18:00","day_offset":0}]',),
    )
    case.conn.execute("UPDATE Batches SET quantity=100 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=7200000000, unit_us=1800000000 WHERE id=?", (case.op_id,))
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','Lathe 2')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')")
    case.conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O2','Operator 2')")
    case.conn.execute("INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2')")
    op2 = case.operation("B1", seq=2, machine_id="M2", operator_id="O2", unit_us=36_000_000)
    case.batch("B2", quantity=1)
    b2_op = case.operation("B2", seq=1, machine_id="M1", operator_id="O1", unit_us=3_600_000_000)
    case.conn.commit()

    _, refs = compute(case, case.settings("B1", start_date="2026-09-09", end_date="2026-09-20"))
    adopted = adoption_service(case.conn).adopt(refs[0], preview(case, refs[0]), "wip-cont-adopt-v1-0001", INTENT)
    version = adopted["data"]["official_plan"]["version"]
    task_ref = case.task(version, case.op_id)
    op1_ref = _op_ref(case.conn, case.op_id)

    # Morning closed report 08:00-12:00 (50 pcs, 4h) + afternoon open segment 13:00-None
    case.command(
        "create",
        task_ref,
        {
            "actual_start": "2026-09-09T08:00:00",
            "actual_end": "2026-09-09T12:00:00",
            "completed_quantity": 50,
            "effective_processing_hours": 4.0,
            "actual_machine_ref": case.ref("machine", "M1"),
            "actual_operator_ref": case.ref("operator", "O1"),
        },
    )
    case.command(
        "create",
        task_ref,
        {
            "actual_start": "2026-09-09T13:00:00",
            "actual_machine_ref": case.ref("machine", "M1"),
            "actual_operator_ref": case.ref("operator", "O1"),
        },
    )
    _set_finish_estimate(
        case.conn, op1_ref, "2026-09-09T17:00:00", at=datetime(2026, 9, 9, 13, 10), key="eta-cont-key-00001"
    )

    now = datetime(2026, 9, 9, 13, 30)
    settings = case.settings("B1", "B2", start_date="2026-09-09", end_date="2026-09-20")
    pf = project_preflight_public_data(PreflightService(case.conn).evaluate_input(settings, material_day="2026-09-09", evaluated_at=now))
    assert pf["blockers"] == [], pf["blockers"]
    by_op = {row["operation_ref"]: row for row in pf["tasks"]}
    assert by_op[op1_ref]["status"] == "protected"
    assert any(item["code"] == "actuals_preserved" and "连续占机" in item["message"] for item in by_op[op1_ref]["issues"])
    assert by_op[_op_ref(case.conn, op2)]["status"] == "eligible"

    # Real run + publication validation
    _, cand_ref = _accept_and_compute(case, settings, now=now, key="wip-cont-run-key-0001")
    rows = {
        row["op_id"]: dict(row)
        for row in case.conn.execute(
            "SELECT op_id, machine_id, operator_id, start_us, end_us, retention_reason "
            "FROM WorkbenchRunCandidateTasks WHERE candidate_ref=?",
            (cand_ref,),
        )
    }
    assert (us_to_iso(rows[case.op_id]["start_us"]), us_to_iso(rows[case.op_id]["end_us"])) == (
        "2026-09-09T13:00:00",
        "2026-09-09T17:00:00",
    )
    assert rows[case.op_id]["retention_reason"] == RetentionReason.WIP_CONTINUATION.value
    # Lunch gap 12:00-13:00 is free so B2 (1h on M1/O1) fits directly inside 12:00-13:00!
    assert (us_to_iso(rows[b2_op]["start_us"]), us_to_iso(rows[b2_op]["end_us"])) == (
        "2026-09-09T12:00:00",
        "2026-09-09T13:00:00",
    )
    # Successor op2 starts at or after ETA 17:00
    assert us_to_iso(rows[op2]["start_us"]) >= "2026-09-09T17:00:00"


def test_wip_continuation_handover_uses_last_segment_resources_and_future_start_does_not_invert(candidate_case):
    """T1-1/T1-9: 上午 M1/O1 报工、下午 M2/O2（临时顶班）开工未结束，尾段人机取 M2/O2；起排日选下周不倒置。"""
    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=10 WHERE batch_id='B1'")
    case.conn.execute("INSERT INTO Machines(machine_id,name) VALUES ('M2','Lathe 2')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1')")
    case.conn.execute("INSERT INTO Operators(operator_id,name) VALUES ('O2','Cover Operator')")
    # O2 has skill T1 (temporary cover) but NO OperatorMachine authorization on M2 (T1-9)!
    case.conn.execute("INSERT INTO OperatorSkill(operator_id,op_type_id,skill_level) VALUES ('O2','T1','normal')")
    op2 = case.operation("B1", seq=2, machine_id="M1", operator_id="O1", unit_us=720_000_000)
    case.conn.commit()

    _, refs = compute(case, case.settings("B1", start_date="2026-09-09", end_date="2026-09-20"))
    adopted = adoption_service(case.conn).adopt(refs[0], preview(case, refs[0]), "handover-adopt-v1-0001", INTENT)
    version = adopted["data"]["official_plan"]["version"]
    task_ref = case.task(version, case.op_id)
    op1_ref = _op_ref(case.conn, case.op_id)

    case.command(
        "create",
        task_ref,
        {
            "actual_start": "2026-09-09T08:00:00",
            "actual_end": "2026-09-09T12:00:00",
            "completed_quantity": 4,
            "effective_processing_hours": 4.0,
            "actual_machine_ref": case.ref("machine", "M1"),
            "actual_operator_ref": case.ref("operator", "O1"),
        },
    )
    case.command(
        "create",
        task_ref,
        {
            "actual_start": "2026-09-09T13:00:00",
            "actual_machine_ref": case.ref("machine", "M2"),
            "actual_operator_ref": case.ref("operator", "O2"),
            "temporary_cover": True,
        },
    )
    _set_finish_estimate(
        case.conn, op1_ref, "2026-09-09T17:00:00", at=datetime(2026, 9, 9, 13, 10), key="eta-handover-key-001"
    )

    now = datetime(2026, 9, 9, 13, 30)
    settings = case.settings("B1", start_date="2026-09-16", end_date="2026-09-25")
    _, cand_ref = _accept_and_compute(case, settings, now=now, key="handover-run-key-0001")
    rows = {
        row["op_id"]: dict(row)
        for row in case.conn.execute(
            "SELECT op_id, machine_id, operator_id, start_us, end_us "
            "FROM WorkbenchRunCandidateTasks WHERE candidate_ref=?",
            (cand_ref,),
        )
    }
    assert rows[case.op_id]["machine_id"] == "M2"
    assert rows[case.op_id]["operator_id"] == "O2"
    assert (us_to_iso(rows[case.op_id]["start_us"]), us_to_iso(rows[case.op_id]["end_us"])) == (
        "2026-09-09T13:00:00",
        "2026-09-09T17:00:00",
    )
    assert us_to_iso(rows[op2]["start_us"]) >= "2026-09-16T08:00:00"


def _adopted_effort_items(conn, version: int):
    """正式版本 ``version`` 落库的实际需求账，按工序主键。"""
    raw = conn.execute("SELECT operation_effort_json FROM ScheduleHistory WHERE version=?", (version,)).fetchone()[0]
    return {item["op_id"]: item for item in json.loads(raw)["items"]}


def test_wip_continuation_completed_keeps_one_runtime_gap_across_replans_and_trial(candidate_case):
    """A-01：前道在制续占采用后（续占账项没有本次标准工时，也没有缺项），前道报齐完工、同批后道仍待排；之后连续三次重排
    采用，前道完工账项沿用上一版的工时分解（标准工时仍未知），缺项恰好一条“未保存实际标准需求分解”，不随版本累加；基于完工后
    第一版建的试调草稿里，同一道有安排的完工账项同样保留这一条缺项。"""
    from tests.workbench.trial_support import create

    case = candidate_case
    case.conn.execute(
        "UPDATE WorkbenchCalendarDefaults SET periods_json=? WHERE singleton=1",
        ('[{"start":"08:00","end":"18:00","day_offset":0}]',),
    )
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=? WHERE id=?", (HOUR_US, case.op_id))
    successor = case.operation("B1", seq=2, unit_us=HOUR_US)
    case.conn.commit()
    settings = case.settings("B1", start_date="2026-09-09", end_date="2026-09-20")
    op1_ref = _op_ref(case.conn, case.op_id)

    _, refs = compute(case, settings)
    v1 = adoption_service(case.conn).adopt(refs[0], preview(case, refs[0]), "gap-idem-adopt-v1-01", INTENT)
    v1 = v1["data"]["official_plan"]["version"]
    machine, operator = case.ref("machine", "M1"), case.ref("operator", "O1")
    case.command("create", case.task(v1, case.op_id), {
        "actual_start": "2026-09-09T08:00:00", "actual_end": "2026-09-09T09:00:00", "completed_quantity": 1,
        "effective_processing_hours": 1.0, "actual_machine_ref": machine, "actual_operator_ref": operator,
    })
    _set_finish_estimate(case.conn, op1_ref, "2026-09-09T12:00:00", at=datetime(2026, 9, 9, 9, 10), key="gap-idem-eta-0001")
    at = datetime(2026, 9, 9, 9, 30)
    _, cand = _accept_and_compute(case, settings, now=at, key="gap-idem-run-wip-01")
    continuation_version = adopt_public(case, cand, now=at, adopt_key="gap-idem-adopt-wip-01")["version"]
    continuation = _adopted_effort_items(case.conn, continuation_version)[case.op_id]
    assert (continuation["requirement_role"], continuation["setup_state"]) == ("retained", "retained_in_execution")
    assert continuation["required_standard_us"] is None and continuation["data_gaps"] == []

    case.command("create", case.task(continuation_version, case.op_id), {
        "actual_start": "2026-09-09T09:00:00", "actual_end": "2026-09-09T11:00:00", "completed_quantity": 2,
        "effective_processing_hours": 2.0, "actual_machine_ref": machine, "actual_operator_ref": operator,
    })
    at = datetime(2026, 9, 9, 11, 30)
    completed_versions = []
    for index in range(3):
        _, cand = _accept_and_compute(case, settings, now=at, key=f"gap-idem-run-done-{index}")
        completed_versions.append(adopt_public(case, cand, now=at, adopt_key=f"gap-idem-adopt-done-{index}")["version"])
    assert len(set(completed_versions)) == 3
    for version in completed_versions:
        items = _adopted_effort_items(case.conn, version)
        assert set(items) == {case.op_id, successor}, (version, items)
        done = items[case.op_id]
        assert (done["requirement_role"], done["setup_state"]) == ("completed", "already_completed"), (version, done)
        assert done["required_standard_us"] is None, (version, done)
        assert [gap["code"] for gap in done["data_gaps"]] == ["runtime_requirement_missing"], (version, done)

    draft = create(case, {"base": {"plan_ref": case.plan_ref(completed_versions[0])}}, key="gap-idem-trial-01")
    assert any(task["operation_ref"] == op1_ref for task in draft["tasks"]), draft["tasks"]
    trial_done = next(item for item in draft["operation_effort"]["items"] if item["operation_ref"] == op1_ref)
    assert trial_done["requirement_role"] == "completed" and trial_done["required_standard_hours"] is None
    assert [gap["code"] for gap in trial_done["data_gaps"]] == ["runtime_requirement_missing"], trial_done


def test_paused_operation_uses_22h_remaining_effort_in_slot_graph_and_validation(candidate_case):
    """T1-1/T1-2: 100 件完成 60 件后暂停（setup=2h, unit=0.5h）-> 排槽、图输入、工时账、校验均为 22 小时且不早于释放时刻。"""
    case = candidate_case
    case.conn.execute(
        "UPDATE WorkbenchCalendarDefaults SET periods_json=? WHERE singleton=1",
        ('[{"start":"08:00","end":"18:00","day_offset":0}]',),
    )
    case.conn.execute("UPDATE Batches SET quantity=100 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=7200000000, unit_us=1800000000 WHERE id=?", (case.op_id,))
    case.conn.commit()

    _, refs = compute(case, case.settings("B1", start_date="2026-09-09", end_date="2026-09-25"))
    adopted = adoption_service(case.conn).adopt(refs[0], preview(case, refs[0]), "pause-22h-adopt-v1-001", INTENT)
    version = adopted["data"]["official_plan"]["version"]
    task_ref = case.task(version, case.op_id)
    op1_ref = _op_ref(case.conn, case.op_id)

    case.command(
        "create",
        task_ref,
        {
            "actual_start": "2026-09-09T08:00:00",
            "actual_end": "2026-09-09T12:00:00",
            "completed_quantity": 60,
            "effective_processing_hours": 4.0,
            "actual_machine_ref": case.ref("machine", "M1"),
            "actual_operator_ref": case.ref("operator", "O1"),
        },
    )
    _register_pause(case.conn, op1_ref, at=datetime(2026, 9, 9, 14, 0), key="pause-22h-key-0001")

    now = datetime(2026, 9, 9, 14, 10)
    settings = case.settings("B1", start_date="2026-09-09", end_date="2026-09-25")
    pf = project_preflight_public_data(PreflightService(case.conn).evaluate_input(settings, material_day="2026-09-09", evaluated_at=now))
    assert pf["blockers"] == [], pf["blockers"]
    op_row = next(row for row in pf["tasks"] if row["operation_ref"] == op1_ref)
    assert op_row["status"] == "eligible"
    assert op_row["execution_release_at"] == "2026-09-09T14:00:00"
    assert op_row["slot_quantity"] == 40

    # 业务准备的硬底工时账按剩余 40 件构造排槽需求。
    business = prepare_run_input(
        case.conn, settings, case.projections("B1", start_date="2026-09-09"), evaluated_at=now
    )
    effort = next(item for item in prepare_result_efforts(business, fill_sets=()).base if item.op_id == case.op_id)
    assert effort.target_quantity == 100
    assert effort.remaining_quantity == 40
    assert effort.slot_quantity == 40
    assert effort.required_standard_us == 79_200_000_000

    # 求解请求的待排工时与采用复核的时长推算共用同一份排槽标准工时（按剩余 40 件）。
    paused_op = next(op for op in business.operations if op.id == case.op_id)
    assert slot_standard_us(
        paused_op, business.batches[paused_op.batch_id], business.execution_guard.execution_facts
    ) == 79_200_000_000

    # 采用复核按本序剩余 22h 从开工推算：09-11 16:00 完工成立，再多排一天就是时长对不上。复核读的是这份业务准备所在的
    # 库状态，在排产受理落库之前做。
    scheduled = ValidatedScheduleRow(
        op_id=case.op_id,
        machine_id="M1",
        operator_id="O1",
        start_time=datetime(2026, 9, 9, 14, 0),
        end_time=datetime(2026, 9, 11, 16, 0),
        source="internal",
    )
    payload = validate_adoption_constraints(business, [scheduled])
    assert payload.scheduled_op_ids == {case.op_id}
    with pytest.raises(CandidateAdoptionBlocked) as caught:
        validate_adoption_constraints(business, [replace(scheduled, end_time=datetime(2026, 9, 12, 16, 0))])
    assert caught.value.code == "candidate_calendar_duration_conflict"
    # 开工早于暂停后的最早可重排时刻（14:00）先于时长复核拦下。
    with pytest.raises(CandidateAdoptionBlocked) as early:
        validate_adoption_constraints(business, [replace(scheduled, start_time=datetime(2026, 9, 9, 13, 0))])
    assert early.value.code == "candidate_before_execution_release"

    # Real worker compute + candidate verification
    _, cand_ref = _accept_and_compute(case, settings, now=now, key="pause-22h-run-key-0001")
    row = dict(
        case.conn.execute(
            "SELECT op_id, machine_id, operator_id, start_us, end_us, retention_reason "
            "FROM WorkbenchRunCandidateTasks WHERE candidate_ref=? AND op_id=?",
            (cand_ref, case.op_id),
        ).fetchone()
    )
    assert row["retention_reason"] == RetentionReason.NONE.value
    # Starts at 2026-09-09 14:00 (not earlier than release!), runs 4h on 09-09 + 10h on 09-10 + 8h on 09-11 = 22h -> 09-11 16:00
    assert us_to_iso(row["start_us"]) == "2026-09-09T14:00:00"
    assert us_to_iso(row["end_us"]) == "2026-09-11T16:00:00"


def test_paused_open_segment_truncates_at_paused_at_and_blocks_other_jobs(candidate_case):
    """T1-1/T1-2: 10:00 开工未结束，12:00 暂停让机 -> 10:00-12:00 历史占用保住，他单不得重叠 10:00-12:00。"""
    case = candidate_case
    case.conn.execute(
        "UPDATE WorkbenchCalendarDefaults SET periods_json=? WHERE singleton=1",
        ('[{"start":"08:00","end":"18:00","day_offset":0}]',),
    )
    case.conn.execute("UPDATE Batches SET quantity=10 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET setup_us=0, unit_us=1800000000 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=1)
    b2_op = case.operation("B2", seq=1, machine_id="M1", operator_id="O1", unit_us=10_800_000_000)
    case.conn.commit()

    _, refs = compute(case, case.settings("B1", start_date="2026-09-09", end_date="2026-09-20"))
    adopted = adoption_service(case.conn).adopt(refs[0], preview(case, refs[0]), "pause-open-adopt-v1-01", INTENT)
    version = adopted["data"]["official_plan"]["version"]
    task_ref = case.task(version, case.op_id)
    op1_ref = _op_ref(case.conn, case.op_id)

    # Open segment started 10:00 with known completed_quantity=4, no actual_end
    case.command(
        "create",
        task_ref,
        {
            "actual_start": "2026-09-09T10:00:00",
            "completed_quantity": 4,
            "actual_machine_ref": case.ref("machine", "M1"),
            "actual_operator_ref": case.ref("operator", "O1"),
        },
    )
    _register_pause(case.conn, op1_ref, at=datetime(2026, 9, 9, 12, 0), key="pause-open-key-0001")

    now = datetime(2026, 9, 9, 12, 5)
    settings = case.settings("B1", "B2", start_date="2026-09-09", end_date="2026-09-20")
    _, cand_ref = _accept_and_compute(case, settings, now=now, key="pause-open-run-key-001")
    rows = {
        row["op_id"]: dict(row)
        for row in case.conn.execute(
            "SELECT op_id, start_us, end_us FROM WorkbenchRunCandidateTasks WHERE candidate_ref=?",
            (cand_ref,),
        )
    }
    b2_start = datetime.fromisoformat(us_to_iso(rows[b2_op]["start_us"]))
    b2_end = datetime.fromisoformat(us_to_iso(rows[b2_op]["end_us"]))
    # B2 (3h on M1/O1) cannot fit in 08:00-10:00 (only 2h) and MUST NOT overlap 10:00-12:00 -> must start >= 12:00!
    assert b2_start >= datetime(2026, 9, 9, 12, 0), (b2_start, b2_end)
    assert us_to_iso(rows[case.op_id]["start_us"]) >= "2026-09-09T12:00:00"


def test_wip_blockers_expired_eta_and_unknown_paused_remaining_quantity(candidate_case):
    """T1-1: 原计划完工已过且无预计完工 -> wip_eta_expired 阻断（填预计完工后通过）；暂停余量未知 -> paused_remaining_quantity_unknown 阻断。"""
    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=10 WHERE batch_id='B1'")
    case.conn.commit()
    _, refs = compute(case, case.settings("B1", start_date="2026-09-09", end_date="2026-09-20"))
    adopted = adoption_service(case.conn).adopt(refs[0], preview(case, refs[0]), "blockers-adopt-v1-0001", INTENT)
    version = adopted["data"]["official_plan"]["version"]
    task_ref = case.task(version, case.op_id)
    op1_ref = _op_ref(case.conn, case.op_id)

    # 1. Partial report with open segment (no completed_quantity) and expired planned_end
    case.command(
        "create",
        task_ref,
        {
            "actual_start": "2026-09-09T08:00:00",
            "actual_machine_ref": case.ref("machine", "M1"),
            "actual_operator_ref": case.ref("operator", "O1"),
        },
    )
    late_now = datetime(2026, 9, 12, 10, 0)
    settings = case.settings("B1", start_date="2026-09-09", end_date="2026-09-20")
    pf_expired = PreflightService(case.conn).evaluate_input(
        settings, material_day="2026-09-12", evaluated_at=late_now
    )
    expired_blockers = [
        item for item in pf_expired.blockers
        if item["code"] == "wip_eta_expired" and "预计完工已过，请到现场填预计完工或登记暂停" in item["message"]
    ]
    assert len(expired_blockers) == 1, pf_expired.blockers
    assert expired_blockers[0]["disposition_target"] == {
        "operation_ref": op1_ref,
        "operation_code": expired_blockers[0]["operation_code"],
        "batch_ref": case.ref("batch", "B1"),
        "batch_id": "B1",
    }

    # Fill future ETA -> preflight passes!
    _set_finish_estimate(case.conn, op1_ref, "2026-09-12T16:00:00", at=late_now, key="eta-fix-key-000001")
    pf_ok = PreflightService(case.conn).evaluate_input(
        settings, material_day="2026-09-12", evaluated_at=late_now
    )
    assert not pf_ok.blockers, pf_ok.blockers

    # 2. Pause while open segment still has unknown completed_quantity -> paused_remaining_quantity_unknown!
    _register_pause(case.conn, op1_ref, at=datetime(2026, 9, 12, 11, 0), key="pause-unknown-qty-001")
    pf_unknown = PreflightService(case.conn).evaluate_input(
        settings, material_day="2026-09-12", evaluated_at=datetime(2026, 9, 12, 11, 5)
    )
    unknown_blockers = [
        item for item in pf_unknown.blockers
        if item["code"] == "paused_remaining_quantity_unknown"
        and "暂停的工序剩余数量未知，请先补齐报工数量" in item["message"]
    ]
    assert len(unknown_blockers) == 1, pf_unknown.blockers
    assert unknown_blockers[0]["disposition_target"] == {
        "operation_ref": op1_ref,
        "operation_code": unknown_blockers[0]["operation_code"],
        "batch_ref": case.ref("batch", "B1"),
        "batch_id": "B1",
    }


def test_retention_reason_priority_contract():
    """T2-4: 保留原因唯一判定覆盖七值与严格优先级。"""
    assert (
        retention_reason(ScheduleBasisKind.EXECUTION_SEED.value, retention_source=RetentionSource.WIP_CONTINUATION)
        == RetentionReason.REPORT_PROTECTED.value
    )
    assert (
        retention_reason(ScheduleBasisKind.GROUP_ACTUAL_DERIVED.value, retention_source=RetentionSource.BATCH_PINNED)
        == RetentionReason.GROUP_DERIVED.value
    )
    assert (
        retention_reason(ScheduleBasisKind.PLANNED.value, retention_source=RetentionSource.WIP_CONTINUATION)
        == RetentionReason.WIP_CONTINUATION.value
    )
    assert (
        retention_reason(ScheduleBasisKind.PLANNED.value, retention_source=RetentionSource.BATCH_PINNED)
        == RetentionReason.BATCH_PINNED.value
    )
    assert (
        retention_reason(ScheduleBasisKind.PLANNED.value, retention_source=RetentionSource.HOLD_WINDOW)
        == RetentionReason.HOLD_WINDOW.value
    )
    assert (
        retention_reason(ScheduleBasisKind.PLANNED.value, retention_source=RetentionSource.BASELINE_FILL)
        == RetentionReason.BASELINE_FILL.value
    )
    assert (
        retention_reason(ScheduleBasisKind.PLANNED.value, retention_source=RetentionSource.NONE)
        == RetentionReason.NONE.value
    )


def test_invalid_open_segments_and_external_in_progress_block_replan(candidate_case):
    """T1-1: 两条开放段、开放段早于已结束段、以及外协在制未完工均以 execution_review_required 阻断。"""
    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=10 WHERE batch_id='B1'")
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name,category) VALUES ('T-EXT','Heat Treat','external')")
    case.conn.execute("INSERT INTO Suppliers(supplier_id,name) VALUES ('S1','Vendor')")
    case.conn.execute("INSERT INTO WorkbenchSupplierOpTypes(supplier_id,op_type_id) VALUES ('S1','T-EXT')")
    case.conn.execute("INSERT INTO Parts(part_no,part_name) VALUES ('P-EXT','External Part')")
    case.conn.execute(
        "INSERT INTO ExternalGroups(group_id,part_no,start_seq,end_seq,merge_mode,total_us,supplier_id) "
        "VALUES ('G-EXT','P-EXT',1,1,'separate',172800000000,'S1')"
    )
    case.conn.execute(
        "INSERT INTO PartOperations(part_no,seq,op_type_id,op_type_name,source,supplier_id,ext_us,ext_group_id) "
        "VALUES ('P-EXT',1,'T-EXT','Heat Treat','external','S1',172800000000,'G-EXT')"
    )
    case.batch("B2", part_no="P-EXT", quantity=10)
    ext_op = case.operation(
        "B2",
        seq=1,
        op_type_id="T-EXT",
        op_type_name="Heat Treat",
        source="external",
        machine_id=None,
        operator_id=None,
        supplier_id="S1",
        setup_us=None,
        unit_us=None,
        ext_us=172_800_000_000,
    )
    case.conn.commit()
    _, refs = compute(case, case.settings("B1", "B2", start_date="2026-09-09", end_date="2026-09-20"))
    adopted = adoption_service(case.conn).adopt(refs[0], preview(case, refs[0]), "invalid-open-adopt-001", INTENT)
    version = adopted["data"]["official_plan"]["version"]
    task1 = case.task(version, case.op_id)
    task2 = case.task(version, ext_op)
    op1_ref = _op_ref(case.conn, case.op_id)

    # 1. Two open segments -> blocked with execution_review_required
    case.command(
        "create",
        task1,
        {
            "actual_start": "2026-09-09T08:00:00",
            "actual_machine_ref": case.ref("machine", "M1"),
            "actual_operator_ref": case.ref("operator", "O1"),
        },
    )
    _set_finish_estimate(
        case.conn, op1_ref, "2026-09-12T17:00:00", at=datetime(2026, 9, 9, 9, 0), key="eta-invalid-open-001"
    )
    r2 = case.command(
        "create",
        task1,
        {
            "actual_start": "2026-09-09T13:00:00",
            "actual_machine_ref": case.ref("machine", "M1"),
            "actual_operator_ref": case.ref("operator", "O1"),
        },
    )["data"]["rows"][0]
    now = datetime(2026, 9, 9, 14, 0)
    pf_two_open = PreflightService(case.conn).evaluate_input(
        case.settings("B1", start_date="2026-09-09", end_date="2026-09-20"),
        material_day="2026-09-09",
        evaluated_at=now,
    )
    assert any(item["code"] == "execution_review_required" for item in pf_two_open.blockers), pf_two_open.blockers

    # 2. Close the SECOND report so the FIRST open segment (08:00) is earlier than the closed segment (13:00-14:00)
    # -> still blocked (open segment must be last)!
    case.command(
        "correct",
        r2["report_ref"],
        {
            "original_revision_ref": r2["revision_ref"],
            "actual_end": "2026-09-09T14:00:00",
            "completed_quantity": 2,
            "effective_processing_hours": 1.0,
            "reason": "补齐第二段结束",
        },
    )
    pf_open_before_closed = PreflightService(case.conn).evaluate_input(
        case.settings("B1", start_date="2026-09-09", end_date="2026-09-20"),
        material_day="2026-09-09",
        evaluated_at=now,
    )
    assert any(
        item["code"] == "execution_review_required" for item in pf_open_before_closed.blockers
    ), pf_open_before_closed.blockers

    # 3. External in-progress -> blocked (external_execution_incomplete -> execution_review_required)
    case.command(
        "create",
        task2,
        {
            "actual_start": "2026-09-09T08:00:00",
            "actual_end": "2026-09-09T12:00:00",
            "completed_quantity": 4,
        },
    )
    pf_ext = PreflightService(case.conn).evaluate_input(
        case.settings("B2", start_date="2026-09-09", end_date="2026-09-20"),
        material_day="2026-09-09",
        evaluated_at=now,
    )
    assert any(
        item["code"] == "execution_review_required" and "外协工序已有报工但还未报齐完工" in item["message"]
        for item in pf_ext.blockers
    ), pf_ext.blockers


def test_calibration_excludes_effective_pause_and_keeps_cancelled_pause_in_both_entries(lineage_case):
    """T1-6: 有效暂停（resumed）在 SQL 列表与投影详情两入口均排除（operation_paused），cancelled 暂停不排除。"""
    case = lineage_case
    paused_op = create_lineage_batch(case, "PAUSECAL-000")
    cancelled_op = create_lineage_batch(case, "PAUSECAL-001")
    case.plan(2, [paused_op, cancelled_op])
    paused_ref = instance_for(case, paused_op)["operation_ref"]
    cancelled_ref = instance_for(case, cancelled_op)["operation_ref"]
    paused_task = case.task(2, paused_op)
    cancelled_task = case.task(2, cancelled_op)

    # 1. 有效暂停：报工 4 件(08-12, 4h) -> 12:30 公开暂停 -> 13-16 复工报 3 件(3h)结算为 resumed -> 16-19 报齐余下 3 件(3h)。
    case.command(
        "create",
        paused_task,
        case.values(4, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T12:00:00", effective_processing_hours=4.0),
    )
    _register_pause(case.conn, paused_ref, at=datetime(2026, 9, 9, 12, 30), key="cal-pause-resumed-001")
    case.command(
        "create",
        paused_task,
        case.values(3, actual_start="2026-09-09T13:00:00", actual_end="2026-09-09T16:00:00", effective_processing_hours=3.0),
    )
    case.command(
        "create",
        paused_task,
        case.values(3, actual_start="2026-09-09T16:00:00", actual_end="2026-09-09T19:00:00", effective_processing_hours=3.0),
    )

    # 2. 已取消暂停：报工 4 件(08-12, 4h) -> 12:30 公开暂停 -> 12:35 持回执 pause_ref 公开取消 -> 13-19 报齐余下 6 件(6h)。
    case.command(
        "create",
        cancelled_task,
        case.values(4, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T12:00:00", effective_processing_hours=4.0),
    )
    cancelled_pause_ref = _register_pause(
        case.conn, cancelled_ref, at=datetime(2026, 9, 9, 12, 30), key="cal-pause-cancelled-001"
    )
    _cancel_pause(
        case.conn, cancelled_ref, cancelled_pause_ref, at=datetime(2026, 9, 9, 12, 35), key="cal-pause-cancelled-002"
    )
    case.command(
        "create",
        cancelled_task,
        case.values(6, actual_start="2026-09-09T13:00:00", actual_end="2026-09-09T19:00:00", effective_processing_hours=6.0),
    )

    svc = WorkbenchCalibrationService(case.conn)
    query = CalibrationQuery()

    # 1. SQL state entry (review_state_sample)
    with svc.read_snapshot():
        loaded = svc.read(query)
    evaluated = evaluate_calibration(loaded, as_of=NOW)
    row = evaluated["rows"][0]
    # cancelled_op is eligible (1 sample), paused_op + fixture unreported op are excluded (2 excluded)
    assert row["eligible_sample_count"] == 1, row
    assert row["excluded_count"] == 2, row

    # 2. Projection detail entry (review_sample)
    template_ref = row["template_operation_ref"]
    with svc.ledger.read_snapshot() as ledger_scope:
        detail = svc.read_detail(
            ledger_scope,
            query,
            template_ref,
            bind_snapshot=lambda _state: {"snapshot_ref": "t"},
        )
    projected = suggestion_detail(detail, query, as_of=NOW)
    detail_by_ref = {item["sample_ref"]: item for item in projected["samples"]}
    assert detail_by_ref[paused_ref]["eligible"] is False
    assert any(
        item["code"] == "operation_paused"
        and item["message"] == "这道工序发生过暂停让机，不计入单件工时校准。"
        for item in detail_by_ref[paused_ref]["exclusion_reasons"]
    ), detail_by_ref[paused_ref]["exclusion_reasons"]
    assert detail_by_ref[cancelled_ref]["eligible"] is True, detail_by_ref[cancelled_ref]["exclusion_reasons"]


def test_preflight_blocks_continuation_tail_downtime_dual_continuation_and_pinned_overlap(candidate_case):
    """Cluster 3 预检回归：无任何钉死/不重排时段时，续占尾段撞停机与双续占同机重叠均在预检阻断；续占尾段撞钉死原预约也在预检阻断。"""
    from core.shared.local_datetime import datetime_to_us

    case = candidate_case
    case.conn.execute(
        "UPDATE WorkbenchCalendarDefaults SET periods_json=? WHERE singleton=1",
        ('[{"start":"08:00","end":"18:00","day_offset":0}]',),
    )
    case.conn.execute("UPDATE Batches SET quantity=10 WHERE batch_id='B1'")
    case.batch("B2", quantity=10)
    b2_op = case.operation("B2", seq=1, machine_id="M1", operator_id="O1", unit_us=900_000_000)
    case.conn.commit()

    _, refs = compute(case, case.settings("B1", "B2", start_date="2026-09-09", end_date="2026-09-20"))
    adopted = adoption_service(case.conn).adopt(refs[0], preview(case, refs[0]), "wip-pf-tail-v1-0001", INTENT)
    v1 = adopted["data"]["official_plan"]["version"]
    op1_ref, op2_ref = _op_ref(case.conn, case.op_id), _op_ref(case.conn, b2_op)

    # B1 续占 08:00-16:00（M1/O1）
    case.command(
        "create",
        case.task(v1, case.op_id),
        {
            "actual_start": "2026-09-09T08:00:00",
            "actual_machine_ref": case.ref("machine", "M1"),
            "actual_operator_ref": case.ref("operator", "O1"),
        },
    )
    _set_finish_estimate(
        case.conn, op1_ref, "2026-09-09T16:00:00", at=datetime(2026, 9, 9, 8, 30), key="wip-pf-eta-b1-0001"
    )
    now = datetime(2026, 9, 9, 9, 0)
    settings = case.settings("B1", "B2", start_date="2026-09-09", end_date="2026-09-20", hold_window=None)

    # 1) B2 钉死在同机同时段（v1 原安排落在 08:00-16:00 之内）→ 预检即报 locked_execution_resource_overlap
    #    归责工序保持 B2（标红 B2 行），现场可处置目标精确指向正在连续占机的 B1。
    case.conn.execute("UPDATE Batches SET pinned=1 WHERE batch_id='B2'")
    case.conn.commit()
    pf_pinned = project_preflight_public_data(PreflightService(case.conn).evaluate_input(settings, material_day="2026-09-09", evaluated_at=now))
    pinned_overlaps = [
        item for item in pf_pinned["blockers"]
        if item["code"] == "locked_execution_resource_overlap" and item["operation_ref"] == op2_ref
    ]
    assert len(pinned_overlaps) == 1, pf_pinned["blockers"]
    assert pinned_overlaps[0]["batch_id"] == "B2"
    assert pinned_overlaps[0]["disposition_target"] == {
        "operation_ref": op1_ref,
        "operation_code": case.conn.execute("SELECT op_code FROM BatchOperations WHERE id=?", (case.op_id,)).fetchone()[0],
        "batch_ref": case.ref("batch", "B1"),
        "batch_id": "B1",
    }
    by_op = {row["operation_ref"]: row for row in pf_pinned["tasks"]}
    assert by_op[op2_ref]["blocked"] is True and by_op[op1_ref]["blocked"] is False
    assert any(
        item["code"] == "locked_execution_resource_overlap"
        and item.get("disposition_target", {}).get("operation_ref") == op1_ref
        for item in pf_pinned["run_blocked_reasons"]
    )
    case.conn.execute("UPDATE Batches SET pinned=0 WHERE batch_id='B2'")
    case.conn.commit()

    # 2) 无任何钉死/不重排时段：M1 登记 14:00-15:00 停机 → 预检即报 locked_downtime_conflict，并附 B1 可处置目标
    case.conn.execute(
        """INSERT INTO MachineDowntimes(
               machine_id, scope_type, start_time, end_time, start_us, end_us, reason_code, status
           ) VALUES ('M1', 'machine', '2026-09-09T14:00:00', '2026-09-09T15:00:00', ?, ?, 'breakdown', 'active')""",
        (datetime_to_us(datetime(2026, 9, 9, 14, 0)), datetime_to_us(datetime(2026, 9, 9, 15, 0))),
    )
    case.conn.commit()
    pf_dt = PreflightService(case.conn).evaluate_input(settings, material_day="2026-09-09", evaluated_at=now)
    dt_blockers = [
        item for item in pf_dt.blockers
        if item["code"] == "locked_downtime_conflict" and item["operation_ref"] == op1_ref
    ]
    assert len(dt_blockers) == 1, pf_dt.blockers
    assert dt_blockers[0]["disposition_target"]["operation_ref"] == op1_ref
    assert dt_blockers[0]["disposition_target"]["batch_id"] == "B1"
    case.conn.execute("DELETE FROM MachineDowntimes")
    case.conn.commit()

    # 3) 无任何钉死/不重排时段：B2 也在 M1/O1 续占至 15:00（双续占重叠）→ 预检即报 locked_execution_resource_overlap，并附在制可处置目标
    case.command(
        "create",
        case.task(v1, b2_op),
        {
            "actual_start": "2026-09-09T09:00:00",
            "actual_machine_ref": case.ref("machine", "M1"),
            "actual_operator_ref": case.ref("operator", "O1"),
        },
    )
    _set_finish_estimate(
        case.conn, op2_ref, "2026-09-09T15:00:00", at=datetime(2026, 9, 9, 9, 10), key="wip-pf-eta-b2-0001"
    )
    pf_dual = PreflightService(case.conn).evaluate_input(settings, material_day="2026-09-09", evaluated_at=now)
    dual_overlaps = [
        item for item in pf_dual.blockers if item["code"] == "locked_execution_resource_overlap"
    ]
    assert len(dual_overlaps) == 1, pf_dual.blockers
    assert dual_overlaps[0]["disposition_target"]["operation_ref"] == dual_overlaps[0]["operation_ref"]
    assert dual_overlaps[0]["disposition_target"]["operation_ref"] in {op1_ref, op2_ref}


def test_a2_unproven_outside_resource_blocks_protected_continuation_at_preflight_and_adoption(candidate_case):
    """A2-①：范围外非点事件零时长报工污染 M1/O1 时，protected 续占在预检与试调核对（``TrialValidator``）
    均报 execution_resource_interval_unknown；M2/O2 无关工序与 M1/O1 已完工历史继续豁免。"""
    from contextlib import nullcontext

    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_jobs_support import service as run_service
    from tests.workbench.trial_support import changed, create
    from web.routes.workbench.preflight import admit_preflight_input_token, issue_preflight_input_token

    case = candidate_case
    case.conn.executescript(
        """
        UPDATE WorkbenchCalendarDefaults SET periods_json='[{"start":"08:00","end":"18:00","day_offset":0}]' WHERE singleton=1;
        INSERT INTO Machines(machine_id,name) VALUES ('M2','Mill M2');
        INSERT INTO Operators(operator_id,name) VALUES ('O2','Op O2');
        INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1');
        INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O2','T1');
        INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2');
        """
    )
    case.conn.execute("UPDATE Batches SET quantity=10 WHERE batch_id='B1'")
    case.batch("B2", quantity=10)
    b2_op = case.operation("B2", seq=1, machine_id="M2", operator_id="O2", unit_us=900_000_000)
    case.batch("B3", quantity=3)
    b3_op = case.operation("B3", seq=1, machine_id="M1", operator_id="O1", unit_us=900_000_000)
    case.batch("B4", quantity=3)
    b4_op1 = case.operation("B4", seq=1, machine_id="M1", operator_id="O1", unit_us=900_000_000)
    case.operation("B4", seq=2, machine_id="M2", operator_id="O2", unit_us=900_000_000)
    case.conn.commit()

    # v1 含 B1/B2/B3/B4；B3 在 2026-09-09T09:00 登记起止同刻的非点事件完工报工后整批结案，留在 09-10 正式版 v2 范围外。
    _, v1_refs = compute(case, case.settings("B1", "B2", "B3", "B4", start_date="2026-09-09", end_date="2026-09-20"))
    v1 = adoption_service(case.conn).adopt(v1_refs[0], preview(case, v1_refs[0]), "a2-unproven-v1-0001", INTENT)["data"]["official_plan"]["version"]
    assert case.command("create", case.task(v1, b3_op), {
        "actual_start": "2026-09-09T09:00:00", "actual_end": "2026-09-09T09:00:00",
        "completed_quantity": 3, "effective_processing_hours": 0.0,
        "actual_machine_ref": case.ref("machine", "M1"), "actual_operator_ref": case.ref("operator", "O1"),
    })["result"] == "committed"

    # v2 从 2026-09-10 开始排 B1/B2/B4（此时 B3 已于 09-09 结案、位于范围外且在 occupancy_since=09-10 之前）。
    t_v2 = datetime(2026, 9, 10, 8, 0)
    v2_settings = case.settings("B1", "B2", "B4", start_date="2026-09-10", end_date="2026-09-20", hold_window=None)
    pf_v2 = PreflightService(case.conn).evaluate_input(v2_settings, material_day="2026-09-10", evaluated_at=t_v2)
    assert not pf_v2.blockers, pf_v2.blockers
    v2_in = issue_preflight_input_token(pf_v2)[0]
    rsvc_v2 = run_service(case.conn, clock=lambda: t_v2)
    v2_prev = rsvc_v2.preview(admit_preflight_input_token(v2_in), now=t_v2)
    v2_acc = rsvc_v2.accept(v2_in, v2_prev["write_context"]["write_token"], "a2-unproven-run-v2-0001")
    v2_comp = WorkbenchRunWorker(case.conn, clock=lambda: t_v2, solve_host=SHARED_SOLVE_HOST).execute(v2_acc["run_ref"], admit_claim=nullcontext(True))
    assert v2_comp is not None and v2_comp["state"] == "complete", v2_comp
    v2_cand = v2_comp["candidates"][0]["candidate_ref"]
    v2 = adoption_service(case.conn, clock=lambda: t_v2).adopt(
        v2_cand, preview(case, v2_cand, clock=lambda: t_v2), "a2-unproven-v2-0001", INTENT
    )["data"]["official_plan"]["version"]

    # B1 设为 M1/O1 续占（09-10 10:00-15:00），B4-1 在 M1/O1 已实际完工（09-10 08:00-09:00，作为已完工历史豁免对照），B2 在 M2/O2 未开工。
    b1_ref, b2_ref, b4_1_ref = _op_ref(case.conn, case.op_id), _op_ref(case.conn, b2_op), _op_ref(case.conn, b4_op1)
    assert case.command("create", case.task(v2, case.op_id), {
        "actual_start": "2026-09-10T10:00:00",
        "actual_machine_ref": case.ref("machine", "M1"), "actual_operator_ref": case.ref("operator", "O1"),
    })["result"] == "committed"
    _set_finish_estimate(
        case.conn, b1_ref, "2026-09-10T15:00:00", at=datetime(2026, 9, 10, 10, 10), key="a2-unp-eta-b1-0001"
    )
    assert case.command("create", case.task(v2, b4_op1), {
        "actual_start": "2026-09-10T08:00:00", "actual_end": "2026-09-10T09:00:00",
        "completed_quantity": 3, "effective_processing_hours": 1.0,
        "actual_machine_ref": case.ref("machine", "M1"), "actual_operator_ref": case.ref("operator", "O1"),
    })["result"] == "committed"

    # 1) 回拨排产起日至 2026-09-09（覆盖范围外 B3 的 09-09T09:00 零时长报工）：
    #    预检立即拦截 protected 续占 B1（绝不漏放到 worker），M2/O2 的 B2 与 M1/O1 已完工历史 B4-1 均不受影响。
    now = datetime(2026, 9, 10, 11, 0)
    pf_blocked = PreflightService(case.conn).evaluate_input(
        case.settings("B1", "B2", "B4", start_date="2026-09-09", end_date="2026-09-20", hold_window=None),
        material_day="2026-09-10",
        evaluated_at=now,
    )
    assert any(
        item["code"] == "execution_resource_interval_unknown" and item["operation_ref"] == b1_ref
        for item in pf_blocked.blockers
    ), pf_blocked.blockers
    assert not any(item.get("operation_ref") in (b2_ref, b4_1_ref) for item in pf_blocked.blockers), pf_blocked.blockers

    # 2) 基于 v2 开试调并把 B2 拖到 2026-09-09T08:00，使约束核验窗回溯覆盖范围外 B3 的零时长报工：
    #    续占行 B1 命中 execution_resource_interval_unknown，已完工历史 B4-1 与 M2/O2 的 B2 均豁免。
    draft = create(case, {"base": {"plan_ref": case.plan_ref(v2)}}, key="a2-unp-trial-create-01")
    b1_task_ref = next(row["task_ref"] for row in draft["tasks"] if row["operation_ref"] == b1_ref)
    b4_1_task_ref = next(row["task_ref"] for row in draft["tasks"] if row["operation_ref"] == b4_1_ref)
    b2_idx = next(idx for idx, row in enumerate(draft["tasks"]) if row["operation_ref"] == b2_ref)
    moved = changed(case, draft, task=b2_idx, start="2026-09-09T08:00:00", machine="M2", operator="O2", key="a2-unp-trial-move-01")
    unproven_tasks = {
        item.get("task_ref")
        for item in moved["validation"]["issues"]
        if item["code"] == "execution_resource_interval_unknown"
    }
    assert b1_task_ref in unproven_tasks and b4_1_task_ref not in unproven_tasks, moved["validation"]


def test_a2_preflight_and_runtime_block_fixed_predecessor_continuation_vs_started_successor(candidate_case):
    """A2-②：前道续占至 15:00、后道（使用不同资源 M2/O2）已在 10:00 开工（续占/暂停/完工均按 first_actual_start 核验），
    预检当场产出明确阻断且文案准确区分「预计完工」而非误称「已实际完工」。"""
    case = candidate_case
    case.conn.executescript(
        """
        UPDATE WorkbenchCalendarDefaults SET periods_json='[{"start":"08:00","end":"18:00","day_offset":0}]' WHERE singleton=1;
        INSERT INTO Machines(machine_id,name) VALUES ('M2','Mill M2');
        INSERT INTO Operators(operator_id,name) VALUES ('O2','Op O2');
        INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M2','T1');
        INSERT INTO OperatorSkill(operator_id,op_type_id) VALUES ('O2','T1');
        INSERT INTO OperatorMachine(operator_id,machine_id) VALUES ('O2','M2');
        """
    )
    case.conn.execute("UPDATE Batches SET quantity=10 WHERE batch_id='B1'")
    op2 = case.operation("B1", seq=2, machine_id="M2", operator_id="O2", unit_us=900_000_000)
    case.conn.commit()

    _, refs = compute(case, case.settings("B1", start_date="2026-09-09", end_date="2026-09-20"))
    v1 = adoption_service(case.conn).adopt(refs[0], preview(case, refs[0]), "a2-topology-v1-0001", INTENT)["data"]["official_plan"]["version"]
    op1_ref, op2_ref = _op_ref(case.conn, case.op_id), _op_ref(case.conn, op2)

    # 1. 前道第 1 道在 M1/O1 08:00 续占至 15:00；后道第 2 道 10:00-11:00 报首段、11:30 续占至 17:00（全顺时钟）。
    case.command("create", case.task(v1, case.op_id), {
        "actual_start": "2026-09-09T08:00:00",
        "actual_machine_ref": case.ref("machine", "M1"), "actual_operator_ref": case.ref("operator", "O1"),
    })
    _set_finish_estimate(
        case.conn, op1_ref, "2026-09-09T15:00:00", at=datetime(2026, 9, 9, 8, 30), key="a2-topo-eta-op1-0001"
    )

    case.command("create", case.task(v1, op2), {
        "actual_start": "2026-09-09T10:00:00", "actual_end": "2026-09-09T11:00:00",
        "completed_quantity": 2, "effective_processing_hours": 1.0,
        "actual_machine_ref": case.ref("machine", "M2"), "actual_operator_ref": case.ref("operator", "O2"),
    })
    open_op2 = case.command("create", case.task(v1, op2), {
        "actual_start": "2026-09-09T11:30:00",
        "completed_quantity": 0,
        "actual_machine_ref": case.ref("machine", "M2"), "actual_operator_ref": case.ref("operator", "O2"),
    })
    assert open_op2["result"] == "committed", open_op2
    _set_finish_estimate(
        case.conn, op2_ref, "2026-09-09T17:00:00", at=datetime(2026, 9, 9, 11, 40), key="a2-topo-eta-op2-0001"
    )

    settings = case.settings("B1", start_date="2026-09-09", end_date="2026-09-20", hold_window=None)
    pf = PreflightService(case.conn).evaluate_input(
        settings, material_day="2026-09-09", evaluated_at=datetime(2026, 9, 9, 12, 0)
    )
    topo_blockers = [item for item in pf.blockers if item["code"] == "execution_continuation_downstream_before_eta"]
    assert len(topo_blockers) == 1, pf.blockers
    assert topo_blockers[0]["operation_ref"] == op2_ref
    assert "预计" in topo_blockers[0]["message"] and "已实际完工" not in topo_blockers[0]["message"]
    # 文案按首实开 10:00（而非续占尾段起点 11:30）与前道 ETA 15:00 对照。
    assert "2026-09-09 10:00:00" in topo_blockers[0]["message"] and "2026-09-09 15:00:00" in topo_blockers[0]["message"]

    # 2. 12:05 公开暂停后道（原子清 ETA，余段可排在 15:00 之后，但 first_actual_start 仍是 10:00 < 15:00）同样阻断。
    _register_pause(case.conn, op2_ref, at=datetime(2026, 9, 9, 12, 5), key="a2-topo-pause-op2-0001")
    pf_paused = PreflightService(case.conn).evaluate_input(
        settings, material_day="2026-09-09", evaluated_at=datetime(2026, 9, 9, 12, 10)
    )
    paused_blockers = [item for item in pf_paused.blockers if item["code"] == "execution_continuation_downstream_before_eta"]
    assert len(paused_blockers) == 1, pf_paused.blockers
    assert paused_blockers[0]["operation_ref"] == op2_ref
    assert "2026-09-09 10:00:00" in paused_blockers[0]["message"] and "2026-09-09 15:00:00" in paused_blockers[0]["message"]
