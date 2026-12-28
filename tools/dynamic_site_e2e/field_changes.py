"""Stage C field changes, each through its public write route and aimed at v1 tasks chosen by a fixed ordering.

The probe advances the factory clock into one first-operation task of v1 so that the past/future split is the same on
every run: tasks that ended before that instant can be reported, the straddled one becomes the WIP continuation."""

from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Dict, List, Mapping, Sequence, Tuple

from web.sample_suite.sample_constraint_checks import require
from web.sample_suite.sample_http import BASE, SampleClient

from .facts import ClosedFieldFact, FieldChanges, OpenTailFieldFact
from .report import Summary
from .site import FactoryClock
from .site_targets import (
    ShiftCalendar,
    SiteIndex,
    first_internal_rows,
    other_machine_target,
    paused_target,
    straddled_target,
)

Row = Mapping[str, Any]
DECLARED = "动态现场闭环验收"


def _second(value: str, *, up: bool) -> datetime:
    """A plan instant on a whole second inside its interval: starts round up, ends round down."""
    moment = datetime.fromisoformat(value)
    if moment.microsecond == 0:
        return moment
    return moment.replace(microsecond=0) + timedelta(seconds=1 if up else 0)


def _decimal_hours(start: datetime, end: datetime, *, require_hundredths: bool) -> Decimal:
    """Valid positive hours <= actual duration, expressed in hundredths; when ``require_hundredths`` is set, pick a
    non-tenths two-decimal value (e.g. 2.00h -> 1.99, 1.20h -> 1.19) to exercise decimal precision end-to-end."""
    max_centis = int((end - start).total_seconds()) // 36
    require(max_centis > 0, f"报工时长不足 0.01 小时：{start}~{end}")
    centis = max_centis - 1 if require_hundredths and max_centis % 10 == 0 else max_centis
    return Decimal(centis) / Decimal(100)


def _field_task(client: SampleClient, task_ref: str) -> Dict[str, Any]:
    return client.post(BASE + "/execution/tasks/" + task_ref, {})["data"]["task"]


def _submit_report(
    client: SampleClient,
    row: Row,
    task: Mapping[str, Any],
    label: str,
    value: Dict[str, Any],
) -> Tuple[str, Dict[str, Any]]:
    execution = task["execution"]
    expected_summary = {
        "task_ref": task["task_ref"],
        "execution_state": execution["execution_state"],
        "active_report_count": len(execution["reports"]),
        "known_completed_quantity": execution["known_completed_quantity"],
        "unknown_quantity_count": execution["unknown_record_count"],
        "open_pause_ref": None if execution["open_pause"] is None else execution["open_pause"]["pause_ref"],
    }
    receipt = client.command_changes(
        BASE + "/execution/tasks/" + row["task_ref"] + "/reports",
        {**value, "report_ref": client.new_ref(), "expected_summary": expected_summary},
    )
    report_rows = receipt["data"]["rows"]
    require(len(report_rows) == 1 and bool(report_rows[0]["report_ref"]), f"{label} 报工回执缺少 report_ref：{receipt}")
    return report_rows[0]["report_ref"], _field_task(client, row["task_ref"])


def _report_closed(
    client: SampleClient,
    kind: str,
    label: str,
    row: Row,
    start: datetime,
    end: datetime,
    quantity: int,
    machine_ref: str,
    *,
    require_hundredths: bool = False,
) -> Tuple[ClosedFieldFact, Dict[str, Any]]:
    """Submit one closed production report on v1 task ``row``, capture its ``report_ref``, and read back task detail."""
    task = _field_task(client, row["task_ref"])
    operator_ref = task["planned_operator_ref"]
    effective_hours = _decimal_hours(start, end, require_hundredths=require_hundredths)
    report_ref, after = _submit_report(
        client,
        row,
        task,
        label,
        {
            "actual_start": start.isoformat(),
            "actual_end": end.isoformat(),
            "completed_quantity": quantity,
            "effective_processing_hours": float(effective_hours),
            "actual_machine_ref": machine_ref,
            "actual_operator_ref": operator_ref,
            "remark": "[动态现场闭环] " + label,
        },
    )
    execution = after["execution"]
    state = "complete" if quantity == task["quantity"] else "partial"
    require(
        execution["execution_state"] == state
        and execution["known_completed_quantity"] == quantity
        and execution["remaining_quantity"] == task["quantity"] - quantity,
        "{} 报工后执行状态不符：{}".format(
            label,
            {key: execution[key] for key in ("execution_state", "known_completed_quantity", "remaining_quantity")},
        ),
    )
    return (
        ClosedFieldFact(
            kind=kind,
            label=label,
            task_ref=row["task_ref"],
            operation_ref=row["operation_ref"],
            batch_id=row["batch_id"],
            report_ref=report_ref,
            actual_start=start,
            actual_end=end,
            quantity=quantity,
            effective_hours=effective_hours,
            machine_ref=machine_ref,
            operator_ref=operator_ref,
        ),
        after,
    )


def _report_open_tail(
    client: SampleClient,
    label: str,
    row: Row,
    start: datetime,
    machine_ref: str,
) -> Tuple[OpenTailFieldFact, Dict[str, Any]]:
    """Submit the open continuation-tail report on v1 task ``row``, capture ``report_ref``, and verify partial state."""
    task = _field_task(client, row["task_ref"])
    operator_ref = task["planned_operator_ref"]
    prev_known = task["execution"]["known_completed_quantity"]
    report_ref, after = _submit_report(
        client,
        row,
        task,
        label,
        {
            "actual_start": start.isoformat(),
            "actual_end": None,
            "completed_quantity": None,
            "effective_processing_hours": None,
            "actual_machine_ref": machine_ref,
            "actual_operator_ref": operator_ref,
            "remark": "[动态现场闭环] " + label,
        },
    )
    execution = after["execution"]
    require(
        execution["execution_state"] == "partial"
        and execution["known_completed_quantity"] == prev_known
        and execution["remaining_quantity"] is None,
        "{} 开放尾单报工后执行状态不符：{}".format(
            label,
            {key: execution[key] for key in ("execution_state", "known_completed_quantity", "remaining_quantity")},
        ),
    )
    return (
        OpenTailFieldFact(
            kind="continuation_open_tail",
            label=label,
            task_ref=row["task_ref"],
            operation_ref=row["operation_ref"],
            batch_id=row["batch_id"],
            report_ref=report_ref,
            actual_start=start,
            machine_ref=machine_ref,
            operator_ref=operator_ref,
        ),
        after,
    )


def _progress(client: SampleClient, task: Mapping[str, Any], action: str, value: Dict[str, Any]) -> Dict[str, Any]:
    execution = task["execution"]
    basis = {
        "task_ref": task["task_ref"],
        "execution_state": execution["execution_state"],
        "previous_estimated_finish_at": execution["finish_estimate"],
    }
    receipt = client.post(
        BASE + "/execution/operations/" + task["operation_ref"] + "/" + action,
        {"request_key": client.request_key(), "input": {**basis, **value, "declared_operator": DECLARED}},
    )
    require(receipt["result"] == "committed", f"现场进度 {action} 没有提交：{receipt}")
    return receipt["data"]


def batches(rows: Sequence[Row]) -> Dict[str, List[Row]]:
    by_batch: Dict[str, List[Row]] = defaultdict(list)
    for row in rows:
        by_batch[row["batch_id"]].append(row)
    return by_batch


def _report_changes(
    client: SampleClient,
    site_index: SiteIndex,
    calendar: ShiftCalendar,
    first: Sequence[Row],
    rows: Sequence[Row],
    now: datetime,
    wip: Row,
    op_types: Mapping[str, str],
) -> Tuple[Tuple[ClosedFieldFact, ...], OpenTailFieldFact, datetime, str, datetime, datetime]:
    used = {wip["batch_id"]}
    paused, resume_at = paused_target(calendar, site_index, first, rows, batches(rows), now, [wip["batch_id"]])
    used.add(paused["batch_id"])
    past = [row for row in first if row["batch_id"] not in used and datetime.fromisoformat(row["end"]) <= now]
    complete = past[0]
    used.add(complete["batch_id"])
    other, other_machine = other_machine_target(
        site_index, [row for row in past if row["batch_id"] not in used], rows, op_types
    )
    complete_fact, _ = _report_closed(
        client,
        "complete",
        "①完工报工",
        complete,
        _second(complete["start"], up=True),
        _second(complete["end"], up=False),
        complete["quantity"],
        complete["machine_ref"],
        require_hundredths=True,
    )
    start = _second(wip["start"], up=True)
    wip_fact, _ = _report_closed(
        client, "continuation", "②在制续占", wip, start, now, wip["quantity"] // 2, wip["machine_ref"]
    )
    open_tail_fact, wip_task = _report_open_tail(client, "②在制续占开放尾单", wip, now, wip["machine_ref"])
    estimate = _second(wip["end"], up=False)
    _progress(client, wip_task, "finish-estimate", {"estimated_finish_at": estimate.isoformat()})
    start, end = _second(paused["start"], up=True), _second(paused["end"], up=False)
    paused_fact, paused_task = _report_closed(
        client,
        "paused",
        "③暂停余段",
        paused,
        start,
        (start + (end - start) / 2).replace(microsecond=0),
        paused["quantity"] // 2,
        paused["machine_ref"],
    )
    pause_data = _progress(client, paused_task, "pause", {"reason": "现场暂停让机，余件稍后重排"})
    pause_ref = pause_data["pause_ref"]
    paused_at = datetime.fromisoformat(pause_data["paused_at"])
    other_fact, _ = _report_closed(
        client,
        "other_machine",
        "④改用他机报工",
        other,
        _second(other["start"], up=True),
        _second(other["end"], up=False),
        other["quantity"],
        other_machine,
        require_hundredths=True,
    )
    closed_facts = (complete_fact, wip_fact, paused_fact, other_fact)
    return closed_facts, open_tail_fact, estimate, pause_ref, paused_at, resume_at


def create_downtime(
    client: SampleClient,
    target: Mapping[str, Any],
    *,
    reason_detail: str,
) -> Dict[str, Any]:
    """Create one breakdown downtime and attach the permanent ``downtime_ref`` its creation receipt returns."""
    path = BASE + "/entities/machine/" + target["machine_ref"] + "/downtimes"
    fields = {
        "start_time": target["start"].isoformat(),
        "end_time": target["end"].isoformat(),
        "reason_code": "breakdown",
        "reason_detail": reason_detail,
    }
    receipt = client.command_plain(path + "/create", fields)
    return dict(target, downtime_ref=receipt["data"]["downtime_ref"])


def _create_urgent(
    client: SampleClient,
    start: date,
    now: datetime,
    part_batch_ref: str,
    part_code: str,
) -> Dict[str, Any]:
    """A critical batch of an existing ready part; creation generates its operations from the part route."""
    part_ref = client.get(BASE + "/entities/batch/" + part_batch_ref)["relationships"]["part_ref"]
    route = [op for op in client.get(BASE + "/entities/part/" + part_ref)["operations"] if op["status"] == "active"]
    code = f"JJ{start:%y%m%d}-01"
    due_date = (now.date() + timedelta(days=7)).isoformat()
    fields = {
        "quantity": 2,
        "due_date": due_date,
        "priority": "critical",
        "ready_status": "yes",
        "ready_date": now.date().isoformat(),
        "remark": "[动态现场闭环] 现场急件插单",
    }
    created = client.command_plain(
        BASE + "/entities/batch/create", {"business_code": code, "part_ref": part_ref, "fields": fields}
    )["data"]
    batch_ref = created["entity_ref"]
    detail = client.get(BASE + "/entities/batch/" + batch_ref)
    operations = [op["ref"] for op in detail["operations"]]
    op_refs_by_seq = {op["sequence"]: op["ref"] for op in detail["operations"]}
    require(
        created["operation_count"] == len(operations) == len(route) > 0,
        "急件建批没有按零件工艺生成全部工序：{} / {} / {}".format(
            created["operation_count"], len(operations), len(route)
        ),
    )
    remembered = client.get(BASE + "/scheduling/preferences")
    value = dict(
        remembered["input"],
        batch_refs=sorted(remembered["input"]["batch_refs"] + [batch_ref]),
        expected_config_digest=remembered["config_digest"],
    )
    client.command_plain(BASE + "/scheduling/preferences", value)
    return {
        "batch_ref": batch_ref,
        "business_code": code,
        "part_code": part_code,
        "quantity": 2,
        "due_date": due_date,
        "operation_refs": operations,
        "operation_refs_by_seq": op_refs_by_seq,
    }


def apply_field_changes(
    client: SampleClient,
    summary: Summary,
    clock: FactoryClock,
    start: date,
    v1: Dict[str, Any],
    site_index: SiteIndex,
    calendar: ShiftCalendar,
) -> FieldChanges:
    """``start`` is the schedule window's first day as built, which the targets and the urgent batch code count from."""
    rows = v1["document"]["data"]["tasks"]
    candidate_rows = v1["candidate"]["workspace"]["data"]["tasks"]
    op_types = {row["operation_ref"]: row["process_type_ref"] for row in candidate_rows}
    batch_refs = {row["batch_label"]: row["batch_ref"] for row in candidate_rows}
    with summary.step("C", "现场时钟推进 + 4 类报工/进度") as facts:
        first = first_internal_rows(rows)
        wip, now = straddled_target(first, start)
        clock.advance_to(now)
        closed_facts, open_tail_fact, estimate, pause_ref, paused_at, resume_at = _report_changes(
            client, site_index, calendar, first, rows, now, wip, op_types
        )
        facts.append(f"现场时刻 {now:%m-%d %H:%M}")
        facts.append(
            f"完工{closed_facts[0].effective_hours}h 在制续占1(含开放尾单) 暂停1 改机{closed_facts[3].effective_hours}h"
        )
    with summary.step("C", "⑤急件建批纳入偏好") as facts:
        wip_batch_code = wip["batch_id"]
        urgent = _create_urgent(
            client, start, now, batch_refs[wip_batch_code], site_index.batch_part_code[wip_batch_code]
        )
        facts.append("批次 93→94 急件{} 工序{}".format(urgent["business_code"], len(urgent["operation_refs"])))
    return FieldChanges(closed_facts, open_tail_fact, estimate, pause_ref, paused_at, resume_at, urgent)
