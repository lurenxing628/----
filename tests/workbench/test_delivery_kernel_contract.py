"""交期判定位（``BIT_DELIVERY_VERDICT``）宿主侧契约：DTO 组装、交期解析矩阵、Coverage 与已保存行往返一致、
空汇总与内核一致、前后对比、超期报表的 ±1µs 与查询时刻边界。"""

import itertools
from datetime import datetime, timedelta
from typing import Any, Optional

import pytest

from core.models.batch import parse_stored_due_date
from core.models.duration import us_to_hours
from core.services.workbench.facts.delivery_projection import (
    DeliveryBatch,
    DeliveryRequest,
    DeliveryTask,
    delivery_summaries,
    delivery_summary,
    empty_delivery_summary,
    known_delivery_batch_refs,
    project_overdue_entries,
)
from core.shared.local_datetime import datetime_to_us

_HEAD = {"batch_id": "B1", "part_no": "P1", "quantity": 3, "priority": "urgent"}


def delivery_item(due: Any = "2026-10-13", *, finish: Optional[str] = "2026-10-13T12:00:00", ref="batch-ref",
                  missing=False, part_name: Optional[str] = "零件", actual=False, closed_out=False, issues=()):
    """一个批次：工序 op-1 有任务（``finish`` 为 None 时没有），``missing`` 时另有未安排的 op-2。"""
    batch = {**_HEAD, "part_name": part_name, "due_date": due}
    tasks = () if finish is None else (DeliveryTask("op-1", datetime_to_us(datetime.fromisoformat(finish))),)
    one = frozenset({"op-1"})
    return DeliveryBatch(batch, parse_stored_due_date(due), ref, one | ({"op-2"} if missing else set()), tasks, False,
                         tuple(issues), closed_out_operation_refs=one if closed_out else frozenset(),
                         actual_operation_refs=one if actual else frozenset())


def delivery_rows(*items, deferred=False):
    request = DeliveryRequest()
    indices = [request.batch(item, deferred_operation_refs=frozenset({"op-2"} if deferred else ())) for item in items]
    return request.project().rows(indices)


def delivery_row(*args, deferred=False, **kwargs):
    return delivery_rows(delivery_item(*args, **kwargs), deferred=deferred)[0]


def tardiness_keys(summary):
    """拖期四键 (total_us, known_us)；整数微秒键与小时键同条件为空、同来源换算。"""
    for kind in ("total", "known"):
        us, hours = summary[kind + "_tardiness_us"], summary[kind + "_tardiness_hours"]
        assert (us is None) == (hours is None) and (us is None or (type(us) is int and us_to_hours(us) == hours))
    return summary["total_tardiness_us"], summary["known_tardiness_us"]


def compared(before, after):
    """两侧覆盖行的对比，以及同一对行保存后再读回的对比（``DeliveryRequest.saved``）。"""
    request = DeliveryRequest()
    b, a = (request.batch(item, deferred_operation_refs=frozenset()) for item in (before, after))
    pair = request.pair(b, a)
    projected = request.project()
    covered = projected.impact(a, pair)
    replay = DeliveryRequest()
    sb, sa = replay.saved(projected.row(b)), replay.saved(projected.row(a))
    saved_pair = replay.pair(sb, sa)
    assert replay.project().impact(sa, saved_pair) == covered
    return covered["comparison"]


@pytest.mark.parametrize("due,state,risk,issue", [
    ("2026-10-13", "specified", "on_time", None),
    ("9999-12-31", "unspecified", "not_applicable", None),
    (None, "invalid", "unknown", "due_date_missing"),
    ("", "invalid", "unknown", "due_date_missing"),
    ("   ", "invalid", "unknown", "due_date_invalid"),
    ("2026-10-13 12:30:00", "invalid", "unknown", "due_date_invalid"),
    ("2026-02-30", "invalid", "unknown", "due_date_invalid"),
    (b"2026-10-13", "invalid", "unknown", "due_date_invalid"),
    (b"\xff\xfe", "invalid", "unknown", "due_date_invalid"),
])
def test_due_state_is_independent_of_whole_chain_completion(due, state, risk, issue):
    row = delivery_row(due, part_name=None)
    assert row["due_state"] == state and row["risk"] == risk and row["due_issue"] == issue
    assert row["schedule_complete"] and row["completion_state"] == row["completeness"] == "complete"
    assert row["planned_finish"] == "2026-10-13T12:00:00"
    assert row["delay_hours"] == (0 if state == "specified" else None)
    assert row["delivery_deadline_exclusive"] == ("2026-10-14T00:00:00" if state == "specified" else None)
    assert "part_label_missing" in row["issues"]
    if issue:
        assert issue in row["issues"]


def test_delivery_row_assembles_heads_counts_and_reasons():
    deferred, omitted = delivery_row(missing=True, deferred=True), delivery_row(missing=True)
    assert deferred["completion_state"] == "deferred" and deferred["completeness"] == "incomplete"
    assert (deferred["deferred_operation_count"], deferred["ordinary_unscheduled_operation_count"]) == (1, 0)
    assert omitted["completion_state"] == "incomplete"
    assert (omitted["deferred_operation_count"], omitted["ordinary_unscheduled_operation_count"]) == (0, 1)
    assert "operations_unscheduled" in omitted["issues"] and "material_deferred" in deferred["issues"]
    for row in (deferred, omitted):
        assert not row["schedule_complete"] and row["planned_finish"] is row["delay_hours"] is None
        assert row["partial_planned_finish"] == "2026-10-13T12:00:00"
        assert row["risk"] == "unknown" and row["is_overdue"] is None
        assert (row["operation_count"], row["scheduled_operation_count"], row["unscheduled_operation_count"]) == (2, 1, 1)
    blocked = delivery_row(issues=("trial_constraints_blocked",))
    assert blocked["completion_state"] == "unknown" and blocked["planned_finish"] is blocked["partial_planned_finish"] is None
    assert "trial_constraints_blocked" in blocked["issues"]
    exact = delivery_row(finish="2026-10-14T00:00:00.000001")
    assert exact["planned_finish"] == "2026-10-14T00:00:00.000001"
    assert exact["is_overdue"] is True and exact["delay_hours"] == 1 / 3_600_000_000


def test_unbased_rows_keep_arrangement_counts_unknown():
    request = DeliveryRequest()
    head = {**_HEAD, "part_name": "零件", "due_date": "2026-10-13"}
    index = request.unbased(head, parse_stored_due_date("2026-10-13"), "batch-ref", frozenset({"op-1", "op-2"}))
    row = request.project().row(index)
    assert row["completion_state"] == "unknown" and row["risk"] == "unknown" and row["operation_count"] == 2
    assert row["scheduled_operation_count"] is row["unscheduled_operation_count"] is row["deferred_operation_count"] is None
    assert row["issues"] == ["no_admission_baseline"]


def test_saved_rows_judge_again_as_their_coverage():
    items = [delivery_item(ref="0"), delivery_item(finish="2026-10-14T00:00:00.000001", ref="1"),
             delivery_item(missing=True, ref="2"), delivery_item(None, ref="3"), delivery_item("9999-12-31", ref="4"),
             delivery_item(ref="5", actual=True), delivery_item(ref="6", closed_out=True), delivery_item(finish=None, ref="7")]
    request = DeliveryRequest()
    indices = [request.batch(item, deferred_operation_refs=frozenset()) for item in items]
    group = request.summary(indices)
    projected = request.project()
    rows = projected.rows(indices)
    assert delivery_summary(rows) == projected.summary(group)
    replay = DeliveryRequest()
    saved = [replay.saved(row) for row in rows]
    again = replay.project()
    assert [again.impact(index) for index in saved] == [projected.impact(index) for index in indices]


def test_due_coverage_excludes_unspecified_and_keeps_invalid_in_unknown():
    rows = delivery_rows(delivery_item(ref="0"), delivery_item(finish="2026-10-14T00:00:00.000001", ref="1"),
                         delivery_item(missing=True, ref="2"), delivery_item(None, ref="3"),
                         delivery_item("9999-12-31", ref="4"), deferred=True)
    summary = delivery_summary(rows)
    assert summary["state"] == "partial"
    assert (summary["due_eligible_count"], summary["excluded_due_count"], summary["invalid_due_count"]) == (3, 1, 1)
    assert (summary["due_evaluation_count"], summary["known_due_count"], summary["unknown_due_count"]) == (4, 2, 2)
    assert summary["overdue_count"] is summary["total_tardiness_hours"] is None
    assert summary["known_overdue_count"] == 1 and summary["known_tardiness_hours"] == 1 / 3_600_000_000
    assert summary["deferred_batch_count"] == 1
    assert tardiness_keys(summary) == (None, 1)
    assert not {"complete_batch_refs", "deferred_batch_refs", "known_batch_refs", "unknown_batch_refs"}.intersection(summary)
    assert known_delivery_batch_refs(rows) == ["0", "1"]
    not_applicable, unavailable = delivery_summaries([rows[-1]], [rows[3]])
    assert not_applicable["state"] == "not_applicable"
    assert not_applicable["overdue_count"] is not_applicable["total_tardiness_hours"] is not_applicable["known_tardiness_hours"] is None
    assert tardiness_keys(not_applicable) == (None, None)
    assert unavailable["state"] == "unavailable" and tardiness_keys(unavailable) == (None, 0)
    complete = delivery_summary(rows[:2])
    assert complete["state"] == "complete" and tardiness_keys(complete) == (1, 1)


def test_empty_summary_is_the_kernels_empty_group():
    request = DeliveryRequest()
    request.batch(delivery_item(), deferred_operation_refs=frozenset())
    group = request.summary(())
    assert request.project().summary(group) == empty_delivery_summary() == delivery_summary([])
    assert empty_delivery_summary()["state"] == "not_applicable" and empty_delivery_summary()["batch_count"] == 0
    assert tardiness_keys(empty_delivery_summary()) == (None, None)


def test_delivery_difference_uses_only_whole_batch_finishes_and_unrounded_tardiness():
    comparable, change = compared(delivery_item(finish="2026-10-14T00:00:00.000001"), delivery_item())
    assert comparable is True
    assert change["delay_delta_us"] == -1 and change["finish_delta_us"] == -43_200_000_001
    assert change["change_kinds"] == ["earlier", "relieved_overdue"]
    comparable_partial, partial = compared(delivery_item(), delivery_item(missing=True))
    assert comparable_partial is True
    assert partial["finish_delta_us"] is partial["delay_delta_us"] is None
    assert partial["change_kinds"] == ["completion_worsened"]
    assert compared(delivery_item(), delivery_item()) == (
        True, {"finish_delta_us": 0, "delay_delta_us": 0, "change_kinds": ["unchanged"]})


def test_delivery_source_tri_state_comparability():
    planned = delivery_item(finish="2026-10-14T10:00:00", ref="b1")
    completed = delivery_item(finish="2026-10-14T10:00:00", ref="b1", actual=True)
    completed_changed = delivery_item(finish="2026-10-14T12:00:00", ref="b1", actual=True)
    closed_out = delivery_item(finish="2026-10-14T10:00:00", ref="b2", closed_out=True)
    rows = delivery_rows(planned, completed, closed_out)
    assert [row["delivery_source"] for row in rows] == ["planned", "completed_actual", "closed_out_actual"]
    summary = delivery_summary(rows)
    assert summary["complete_batch_count"] == 2
    assert summary["completed_actual_batch_count"] == 1
    assert summary["closed_out_batch_count"] == 1
    assert compared(planned, completed) == (
        False, {"finish_delta_us": None, "delay_delta_us": None, "change_kinds": ["unknown"]})
    assert compared(completed, completed)[0] is True
    assert compared(completed, completed_changed)[0] is False


def test_impact_gives_delay_and_slack_only_for_a_known_verdict():
    request = DeliveryRequest()
    late, partial, unspecified = (request.batch(item, deferred_operation_refs=frozenset()) for item in (
        delivery_item(finish="2026-10-14T03:00:00", ref="late"), delivery_item(missing=True, ref="partial"),
        delivery_item("9999-12-31", ref="unspecified")))
    projected = request.project()
    hour = 3_600_000_000
    assert projected.impact(late) == {"comparison": None, "target_delay_us": 3 * hour, "slack_us": -3 * hour}
    for index in (partial, unspecified):
        assert projected.impact(index) == {"comparison": None, "target_delay_us": None, "slack_us": None}


def test_tardiness_sum_is_exact_in_any_order():
    rows = delivery_rows(*(delivery_item("2026-09-09", finish=finish, ref=finish) for finish in (
        "2026-09-10T08:06:00", "2026-09-10T08:12:00", "2026-09-10T08:18:00")))
    for perm in itertools.permutations(rows):
        summary = delivery_summary(list(perm))
        assert summary["total_tardiness_hours"] == 24.6
        assert summary["known_tardiness_hours"] == 24.6
        assert tardiness_keys(summary) == (88_560_000_000, 88_560_000_000)


def _report_row(batch_id, due_date, finish=None, basis=None):
    return {"batch_id": batch_id, "part_no": "P-" + batch_id, "part_name": "零件" + batch_id, "quantity": 2,
            "due_date": due_date, "finish_us": None if finish is None else datetime_to_us(finish), "finish_basis": basis}


def test_overdue_report_buckets_boundaries_and_order():
    deadline = datetime(2026, 10, 14)
    tick = timedelta(microseconds=1)
    rows = [
        _report_row("ON", "2026-10-13", deadline - tick, "planned"),
        _report_row("EXACT", "2026-10-13", deadline, "planned"),
        _report_row("LATE", "2026-10-13", deadline + timedelta(hours=30), "actual"),
        _report_row("BAD", "2026-13-01", deadline, "planned"),
        _report_row("BAD-OPEN", "bad"),
        _report_row("BAD-SPACE", " 2026-10-13 ", deadline, "planned"),
        _report_row("BAD-TIME", "2026-10-13 08:00:00", deadline, "planned"),
        _report_row("NONE", "9999-12-31", deadline + timedelta(days=9), "planned"),
        _report_row("NONE-OPEN", "9999-12-31"),
        _report_row("OPEN", "2026-10-13"),
        _report_row("OPEN-LATER", "2026-10-14"),
    ]
    items = [entry for entry, _b, _d in project_overdue_entries(rows, as_of=deadline)]
    assert [(item["batch_id"], item["bucket_label"]) for item in items] == [
        ("EXACT", "预计超期"), ("LATE", "实际超期"), ("BAD", "交期写法异常"), ("BAD-OPEN", "交期写法异常"),
        ("BAD-SPACE", "交期写法异常"), ("BAD-TIME", "交期写法异常"), ("OPEN", "未排程超期")]
    by_id = {item["batch_id"]: item for item in items}
    assert by_id["EXACT"] == {"bucket_label": "预计超期", "as_of_time": "2026-10-14 00:00:00", "batch_id": "EXACT",
                              "part_no": "P-EXACT", "part_name": "零件EXACT", "quantity": 2, "due_date": "2026-10-13",
                              "finish_time": "2026-10-14 00:00:00", "delay_hours": 0.0, "delay_days": 0.0}
    assert (by_id["LATE"]["delay_hours"], by_id["LATE"]["delay_days"]) == (30.0, 1.25)
    assert by_id["BAD"]["as_of_time"] == "2026-10-14 00:00:00" and by_id["BAD"]["finish_time"] == "2026-10-14 00:00:00"
    assert by_id["BAD"]["delay_hours"] is by_id["BAD"]["delay_days"] is None
    assert by_id["BAD-OPEN"]["finish_time"] is None
    assert by_id["OPEN"]["as_of_time"] == "2026-10-14 00:00:00" and by_id["OPEN"]["finish_time"] is None
    assert by_id["OPEN"]["delay_hours"] == 0.0
    assert [item["batch_id"] for item, _b, _d in project_overdue_entries(rows, as_of=deadline - tick)
            if item["bucket_label"] == "未排程超期"] == []
    later = [entry for entry, _b, _d in project_overdue_entries(rows, as_of=datetime(2026, 10, 16, 6, 30, 15))]
    unscheduled = {item["batch_id"]: item for item in later if item["bucket_label"] == "未排程超期"}
    assert set(unscheduled) == {"OPEN", "OPEN-LATER"} and "NONE-OPEN" not in {item["batch_id"] for item in later}
    assert unscheduled["OPEN"]["as_of_time"] == "2026-10-16 06:30:15"
    assert (unscheduled["OPEN"]["delay_hours"], unscheduled["OPEN-LATER"]["delay_hours"]) == (54.5, 30.5)
    assert project_overdue_entries([], as_of=deadline) == []


def test_overdue_report_rounds_delays_once_from_exact_microseconds():
    # 超期 11 小时 24 分 = 41 040 000 000 微秒，精确 0.475 天，五成双舍成 0.48；超期 90 秒，精确 0.025 小时，舍成 0.02。
    # 先换 float 再 round 会得 0.47 与 0.03。
    deadline = datetime(2026, 10, 14)
    rows = [_report_row("HALF-DAY", "2026-10-13", deadline + timedelta(hours=11, minutes=24), "planned"),
            _report_row("HALF-HOUR", "2026-10-13", deadline + timedelta(seconds=90), "actual")]
    by_id = {item["batch_id"]: item for item, _b, _d in project_overdue_entries(rows, as_of=deadline)}
    assert (by_id["HALF-DAY"]["delay_hours"], by_id["HALF-DAY"]["delay_days"]) == (11.4, 0.48)
    assert (by_id["HALF-HOUR"]["delay_hours"], by_id["HALF-HOUR"]["delay_days"]) == (0.02, 0.0)
