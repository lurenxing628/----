"""Regression tests for trial point events and positive-work duration contracts via public interfaces."""

from datetime import datetime

import pytest

from core.infrastructure.transaction import TransactionManager
from core.models.duration import HOUR_US
from core.models.workbench_command import WorkbenchCommandRejected
from core.services.workbench.resource.calendars import WorkbenchCalendarService
from tests.workbench.wb_catalog_support import insert_schedule_rows
from tests.workbench.wb_trial_support import official, read_draft, trial_case
from tests.workbench.wb_trial_support import trial_change as change
from tests.workbench.wb_trial_support import trial_changed as changed
from tests.workbench.wb_trial_support import trial_create as create

__all__ = ["trial_case"]


def _task(data, row_ref):
    (task,) = [row for row in data["tasks"] if row["row_ref"] == row_ref]
    return task, {
        item["code"]
        for item in data["validation"]["issues"]
        if item.get("task_ref") == task["task_ref"] and item["severity"] == "blocker"
    }


def test_point_event_keeps_point_contract_across_public_create_and_edit(trial_case):
    """真零工时点事件经公开创建、读取、班内移动始终保持点事件；缺资源或班外移动由公开编辑入口拒绝。"""
    case = trial_case
    point = case.operation(seq=2, setup_us=0, unit_us=0)
    intent = official(case)
    insert_schedule_rows(
        case.conn,
        1,
        [
            {
                "op_id": point,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T11:00:00",
                "end_time": "2026-09-09T11:00:00",
            }
        ],
    )
    case.conn.commit()

    draft = create(case, intent, key="trial-point-create-0001")
    (point_idx,) = [idx for idx, row in enumerate(draft["tasks"]) if row["start"] == row["end"]]
    row_ref = draft["tasks"][point_idx]["row_ref"]
    task, blockers = _task(read_draft(case.conn, draft["draft_ref"]), row_ref)
    assert (task["event_kind"], task["occupies_resources"]) == ("point", False)
    assert blockers == set()

    moved = changed(
        case,
        draft,
        task=point_idx,
        start="2026-09-09T13:00:00",
        machine="M1",
        operator="O1",
        key="trial-point-move-0001",
    )
    moved_task, moved_blockers = _task(read_draft(case.conn, draft["draft_ref"]), row_ref)
    assert (moved_task["start"], moved_task["end"]) == ("2026-09-09T13:00:00", "2026-09-09T13:00:00")
    assert (moved_task["event_kind"], moved_task["occupies_resources"]) == ("point", False)
    assert moved_blockers == set()

    with pytest.raises(WorkbenchCommandRejected) as missing_resource:
        change(
            case,
            moved,
            task=point_idx,
            start="2026-09-09T13:00:00",
            machine=None,
            operator="O1",
            key="trial-point-no-machine",
        )
    assert (missing_resource.value.code, missing_resource.value.status) == ("resource_required", 422)

    with pytest.raises(WorkbenchCommandRejected) as off_shift:
        change(
            case,
            moved,
            task=point_idx,
            start="2026-09-09T23:00:00",
            machine="M1",
            operator="O1",
            key="trial-point-off-shift",
        )
    assert (off_shift.value.code, off_shift.value.status) == ("point_calendar_conflict", 422)


def test_positive_work_zero_span_never_becomes_point_event_and_duration_mismatch_reports_conflict(trial_case):
    """正定额工序起止相同（零时长实绩锚）绝不标成点事件；正定额工时与安排时长不符时公开核对报 calendar_duration_conflict。"""
    case = trial_case
    case.batch("B2")
    b2_op = case.operation("B2", seq=1, setup_us=0, unit_us=HOUR_US)
    case.conn.commit()
    # v1 起点 09-10 含 B1（正常正时长）与 B2（正定额）；B2 在 09-09 以零时长报齐结案成为零时长实绩锚。
    case.plan(1, [case.op_id], start="2026-09-10T08:00:00", end="2026-09-10T11:00:00")
    insert_schedule_rows(
        case.conn,
        1,
        [
            {
                "op_id": b2_op,
                "machine_id": "M2",
                "operator_id": "O2",
                "start_time": "2026-09-10T08:00:00",
                "end_time": "2026-09-10T11:00:00",
            }
        ],
    )
    case.conn.commit()
    case.command(
        "create",
        case.task(1, b2_op),
        case.values(
            3,
            actual_start="2026-09-09T10:00:00",
            actual_end="2026-09-09T10:00:00",
            effective_processing_hours=0,
            actual_machine_ref=case.ref("machine", "M2"),
            actual_operator_ref=case.ref("operator", "O2"),
        ),
    )
    # 通过公开日历维护服务在 09-10 插入 09:00-10:00 班间休息，使原 08:00-11:00 跨度仅含 2 小时可用工时（少于 B1 的 3 小时定额）。
    calendar_service = WorkbenchCalendarService(case.conn)
    now = datetime(2026, 9, 10, 8, 0, 0)
    cal_preview = calendar_service.preview(
        {
            "start_date": "2026-09-10",
            "end_date": "2026-09-10",
            "scope": "all",
            "operation": "upsert",
            "fields": {
                "periods": [
                    {"start": "08:00", "end": "09:00", "day_offset": 0},
                    {"start": "10:00", "end": "17:00", "day_offset": 0},
                ],
            },
        },
        now=now,
    )
    changes, _stamp = calendar_service.prepare_range_confirm(cal_preview)
    with TransactionManager(case.conn).transaction(begin_immediate=True):
        calendar_service.write_range(changes)

    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="trial-positive-conflict-0001")
    reread = read_draft(case.conn, draft["draft_ref"])
    by_batch = {row["batch_id"]: row for row in reread["tasks"]}

    b2_task, _ = _task(reread, by_batch["B2"]["row_ref"])
    assert (b2_task["start"], b2_task["end"]) == ("2026-09-09T10:00:00", "2026-09-09T10:00:00")
    assert b2_task["execution_anchor"]["basis"] == "completed_actuals"
    assert "event_kind" not in b2_task

    b1_task, b1_blockers = _task(reread, by_batch["B1"]["row_ref"])
    assert "event_kind" not in b1_task
    assert "calendar_duration_conflict" in b1_blockers

    # 公开编辑按真实日历重算时长后，calendar_duration_conflict 消除且依旧不是点事件。
    b1_idx = next(idx for idx, row in enumerate(draft["tasks"]) if row["batch_id"] == "B1")
    fixed = changed(
        case,
        draft,
        task=b1_idx,
        start="2026-09-10T08:00:00",
        machine="M1",
        operator="O1",
        key="trial-positive-fix-0001",
    )
    fixed_task, fixed_blockers = _task(read_draft(case.conn, draft["draft_ref"]), by_batch["B1"]["row_ref"])
    assert "event_kind" not in fixed_task
    assert (fixed_task["start"], fixed_task["end"]) == ("2026-09-10T08:00:00", "2026-09-10T12:00:00")
    assert "calendar_duration_conflict" not in fixed_blockers
    assert fixed["tasks"][b1_idx]["row_ref"] == by_batch["B1"]["row_ref"]


def test_official_point_event_preserves_original_point_dto_and_t1_remaining_quantity(trial_case):
    """M3-4.2 & M3-4.4：正式计划原零工时点事件在报工转为正时长实绩锚后，task['original'] 保持完整点事件三键且不覆盖 T1 remaining_quantity。"""
    case = trial_case
    point = case.operation(seq=2, setup_us=0, unit_us=0)
    intent = official(case)
    insert_schedule_rows(
        case.conn,
        1,
        [
            {
                "op_id": point,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T11:00:00",
                "end_time": "2026-09-09T11:00:00",
                "remaining_quantity": 3,
            }
        ],
    )
    case.conn.commit()

    # T1：零工时工序按正时长 11:00-12:00 报齐完工（剩余量变为 0）。
    case.command(
        "create",
        case.task(1, point),
        case.values(
            3,
            actual_start="2026-09-09T11:00:00",
            actual_end="2026-09-09T12:00:00",
            effective_processing_hours=1.0,
        ),
    )

    draft = create(case, intent, key="trial-point-actual-span-01")
    point_task = next(row for row in draft["tasks"] if row["sequence"] == 2)
    # 当前已按正时长实绩锚固定（非点事件），原基线仍完整保留点事件 DTO 三键。
    assert (point_task["start"], point_task["end"]) == ("2026-09-09T11:00:00", "2026-09-09T12:00:00")
    assert "event_kind" not in point_task
    assert point_task["original"]["event_kind"] == "point"
    assert point_task["original"]["duration_seconds"] == 0
    assert point_task["original"]["occupies_resources"] is False
    assert point_task["original"]["start"] == point_task["original"]["end"] == "2026-09-09T11:00:00"
    # T1 的 remaining_quantity=0 不被 Schedule.remaining_quantity=3 覆盖。
    assert point_task["execution_at_creation"]["remaining_quantity"] == 0
    assert point_task["execution"]["remaining_quantity"] == 0


def test_closed_out_anchor_reuses_projection_bounds_and_report_timeline_resources(trial_case, monkeypatch):
    """结案实绩锚直接复用 ExecutionProjection 的起止字符串；自制按工序取报工时间线的主报工资源（首段正时长实占，真零时长
    完工取首条报工），外协不解析报工时间线。"""
    from core.services.workbench.trial import execution_anchors
    from tests.workbench.wb_trial_support import external_operation

    case = trial_case
    ext_op = external_operation(case)
    case.batch("B_INT")
    int_op = case.operation("B_INT", seq=1, setup_us=0, unit_us=HOUR_US)
    case.batch("B_PT")
    pt_op = case.operation("B_PT", seq=1, setup_us=0, unit_us=0)
    case.batch("B_OPEN")
    open_op = case.operation("B_OPEN", seq=1, setup_us=0, unit_us=HOUR_US)
    case.plan(1, [open_op], start="2026-09-10T08:00:00", end="2026-09-10T11:00:00")
    insert_schedule_rows(
        case.conn,
        1,
        [
            {
                "op_id": case.op_id,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T09:00:00",
            },
            {
                "op_id": ext_op,
                "source": "external",
                "supplier_id": "S1",
                "machine_id": None,
                "operator_id": None,
                "start_time": "2026-09-09T09:00:00",
                "end_time": "2026-09-10T00:00:00",
            },
            {
                "op_id": int_op,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-10T11:00:00",
                "end_time": "2026-09-10T14:00:00",
            },
            {
                "op_id": pt_op,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-10T14:00:00",
                "end_time": "2026-09-10T14:00:00",
            },
        ],
    )
    case.conn.commit()
    for task_ref, payload in (
        (
            case.task(1, case.op_id),
            case.values(
                3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T09:00:00", effective_processing_hours=1.0
            ),
        ),
        (
            case.task(1, ext_op),
            case.external_values(3, actual_start="2026-09-09T09:00:00", actual_end="2026-09-09T18:00:00"),
        ),
        (
            case.task(1, int_op),
            case.values(
                1,
                actual_start="2026-09-09T08:00:00",
                actual_end="2026-09-09T08:00:00",
                effective_processing_hours=0,
                actual_machine_ref=case.ref("machine", "M1"),
                actual_operator_ref=case.ref("operator", "O1"),
            ),
        ),
        (
            case.task(1, int_op),
            case.values(
                2,
                actual_start="2026-09-09T08:00:00",
                actual_end="2026-09-09T09:30:00",
                effective_processing_hours=1.5,
                actual_machine_ref=case.ref("machine", "M2"),
                actual_operator_ref=case.ref("operator", "O2"),
            ),
        ),
        (
            case.task(1, pt_op),
            case.values(
                3,
                actual_start="2026-09-09T08:30:00",
                actual_end="2026-09-09T08:30:00",
                effective_processing_hours=0,
                actual_machine_ref=case.ref("machine", "M3"),
                actual_operator_ref=case.ref("operator", "O3"),
            ),
        ),
    ):
        assert case.command("create", task_ref, payload)["ok"] is True
    refs_by_op = dict(case.conn.execute("SELECT op_id, operation_ref FROM Schedule WHERE version=1"))

    timeline_calls = []
    orig_timeline = execution_anchors.execution_report_timeline
    monkeypatch.setattr(
        execution_anchors,
        "execution_report_timeline",
        lambda proj: timeline_calls.append(proj.operation_ref) or orig_timeline(proj),
    )

    draft = create(case, {"base": {"plan_ref": case.plan_ref(1)}}, key="trial-closed-anchor-reuse-01")
    int_row = next(row for row in draft["tasks"] if row["batch_id"] == "B_INT")
    pt_row = next(row for row in draft["tasks"] if row["batch_id"] == "B_PT")
    ext_row = next(row for row in draft["tasks"] if row["batch_id"] == "B1" and row["sequence"] == 2)
    closed_msg = "已整批结案，按实际开完工时间和资源固定，正式采用时退出新计划。"
    assert int_row["execution_anchor"] == {
        "start": "2026-09-09T08:00:00",
        "end": "2026-09-09T09:30:00",
        "machine_ref": case.ref("machine", "M2"),
        "operator_ref": case.ref("operator", "O2"),
        "basis": "completed_actuals",
        "message": closed_msg,
    }
    assert pt_row["execution_anchor"] == {
        "start": "2026-09-09T08:30:00",
        "end": "2026-09-09T08:30:00",
        "machine_ref": case.ref("machine", "M3"),
        "operator_ref": case.ref("operator", "O3"),
        "basis": "completed_actuals",
        "message": closed_msg,
    }
    assert ext_row["execution_anchor"] == {
        "start": "2026-09-09T09:00:00",
        "end": "2026-09-09T18:00:00",
        "machine_ref": None,
        "operator_ref": None,
        "basis": "completed_actuals",
        "message": closed_msg,
    }
    assert set(timeline_calls) == {refs_by_op[case.op_id], refs_by_op[int_op], refs_by_op[pt_op]}
