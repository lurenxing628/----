"""Stage C field changes, each through its public write route and aimed at v1 tasks chosen by a fixed ordering.

The probe advances the factory clock into one first-operation task of v1 so that the past/future split is the same on
every run: tasks that ended before that instant can be reported, the straddled one becomes the WIP continuation."""

from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Mapping, Sequence, Tuple

from web.bootstrap.sample_constraint_checks import require
from web.bootstrap.sample_http import BASE, SampleClient

from .facts import FieldChanges, FieldFact
from .report import Summary
from .scheduling import entity_rows
from .site import FactoryClock, request_key
from .site_targets import (
    downtime_target,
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


def _field_task(client: SampleClient, task_ref: str) -> Dict[str, Any]:
    return client.post(BASE + "/execution/tasks/" + task_ref, {})["data"]["task"]


def _report(
    client: SampleClient,
    kind: str,
    label: str,
    row: Row,
    start: datetime,
    end: datetime,
    quantity: int,
    machine_ref: str,
) -> FieldFact:
    """Submit one production report on v1 task ``row`` and read back its execution state."""
    task = _field_task(client, row["task_ref"])
    operator_ref = task["planned_operator_ref"]
    value = {
        "actual_start": start.isoformat(),
        "actual_end": end.isoformat(),
        "completed_quantity": quantity,
        "effective_processing_hours": (end - start).total_seconds() / 3600,
        "actual_machine_ref": machine_ref,
        "actual_operator_ref": operator_ref,
        "remark": "[动态现场闭环] " + label,
    }
    client.command(BASE + "/execution/tasks/" + row["task_ref"] + "/reports", task["execution"]["write_context"], value)
    execution = _field_task(client, row["task_ref"])["execution"]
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
    return FieldFact(
        kind,
        label,
        row["task_ref"],
        row["operation_ref"],
        row["batch_id"],
        start,
        end,
        quantity,
        machine_ref,
        operator_ref,
    )


def _progress(client: SampleClient, operation_ref: str, action: str, value: Dict[str, str]) -> Dict[str, Any]:
    receipt = client.post(
        BASE + "/execution/operations/" + operation_ref + "/" + action,
        {"request_key": request_key(client), "input": dict(value, declared_operator=DECLARED)},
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
    first: Sequence[Row],
    rows: Sequence[Row],
    now: datetime,
    wip: Row,
    op_types: Mapping[str, str],
) -> Tuple[List[FieldFact], datetime, datetime, datetime]:
    used = {wip["batch_id"]}
    paused, resume_at = paused_target(client, first, rows, batches(rows), now, [wip["batch_id"]])
    used.add(paused["batch_id"])
    past = [row for row in first if row["batch_id"] not in used and datetime.fromisoformat(row["end"]) <= now]
    complete = past[0]
    used.add(complete["batch_id"])
    other, other_machine = other_machine_target(
        client, [row for row in past if row["batch_id"] not in used], rows, op_types, entity_rows(client, "machine")
    )
    facts = [
        _report(
            client,
            "complete",
            "①完工报工",
            complete,
            _second(complete["start"], up=True),
            _second(complete["end"], up=False),
            complete["quantity"],
            complete["machine_ref"],
        )
    ]
    start = _second(wip["start"], up=True)
    facts.append(
        _report(client, "continuation", "②在制续占", wip, start, now, wip["quantity"] // 2, wip["machine_ref"])
    )
    estimate = _second(wip["end"], up=False)
    _progress(client, wip["operation_ref"], "finish-estimate", {"estimated_finish_at": estimate.isoformat()})
    start, end = _second(paused["start"], up=True), _second(paused["end"], up=False)
    facts.append(
        _report(
            client,
            "paused",
            "③暂停余段",
            paused,
            start,
            (start + (end - start) / 2).replace(microsecond=0),
            paused["quantity"] // 2,
            paused["machine_ref"],
        )
    )
    paused_at = datetime.fromisoformat(
        _progress(client, paused["operation_ref"], "pause", {"reason": "现场暂停让机，余件稍后重排"})["paused_at"]
    )
    facts.append(
        _report(
            client,
            "other_machine",
            "④改用他机报工",
            other,
            _second(other["start"], up=True),
            _second(other["end"], up=False),
            other["quantity"],
            other_machine,
        )
    )
    return facts, estimate, paused_at, resume_at


def _create_downtime(client: SampleClient, target: Dict[str, Any]) -> Dict[str, Any]:
    """The new downtime with the permanent ref its creation receipt returns."""
    path = BASE + "/entities/machine/" + target["machine_ref"] + "/downtimes"
    context = client.get(path)["write_context"]
    fields = {
        "start_time": target["start"].isoformat(),
        "end_time": target["end"].isoformat(),
        "reason_code": "breakdown",
        "reason_detail": "[动态现场闭环] 班内突发故障停机",
    }
    receipt = client.command(path + "/create", context, fields)
    return dict(target, downtime_ref=receipt["data"]["downtime_ref"])


def _create_urgent(client: SampleClient, start: date, now: datetime, part_batch_ref: str) -> Dict[str, Any]:
    """A critical batch of an existing ready part; creation generates its operations from the part route."""
    part_ref = client.get(BASE + "/entities/batch/" + part_batch_ref)["relationships"]["part_ref"]
    route = [op for op in client.get(BASE + "/entities/part/" + part_ref)["operations"] if op["status"] == "active"]
    code = f"JJ{start:%y%m%d}-01"
    context = client.get(BASE + "/entities/batch")["create_context"]
    fields = {
        "quantity": 2,
        "due_date": (now.date() + timedelta(days=7)).isoformat(),
        "priority": "critical",
        "ready_status": "yes",
        "ready_date": now.date().isoformat(),
        "remark": "[动态现场闭环] 现场急件插单",
    }
    created = client.command(
        BASE + "/entities/batch/create", context, {"business_code": code, "part_ref": part_ref, "fields": fields}
    )["data"]
    batch_ref = created["entity_ref"]
    detail = client.get(BASE + "/entities/batch/" + batch_ref)
    operations = [op["ref"] for op in detail["operations"]]
    require(
        created["operation_count"] == len(operations) == len(route) > 0,
        "急件建批没有按零件工艺生成全部工序：{} / {} / {}".format(
            created["operation_count"], len(operations), len(route)
        ),
    )
    remembered = client.get(BASE + "/scheduling/preferences")
    value = dict(remembered["input"], batch_refs=sorted(remembered["input"]["batch_refs"] + [batch_ref]))
    client.command(BASE + "/scheduling/preferences", remembered["write_context"], value)
    return {"batch_ref": batch_ref, "business_code": code, "operation_refs": operations, "part_ref": part_ref}


def apply_field_changes(
    client: SampleClient, summary: Summary, clock: FactoryClock, start: date, v1: Dict[str, Any]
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
        reports, estimate, paused_at, resume_at = _report_changes(client, first, rows, now, wip, op_types)
        facts.append(f"现场时刻 {now:%m-%d %H:%M}")
        facts.append("完工1 在制续占1 暂停1 改机1")
    with summary.step("C", "⑤设备停机 + ⑥急件建批纳入偏好") as facts:
        downtime = _create_downtime(client, downtime_target(client, rows, now, reports))
        urgent = _create_urgent(client, start, now, batch_refs[wip["batch_id"]])
        facts.append("停机 {:%m-%d %H:%M}~{:%H:%M}".format(downtime["start"], downtime["end"]))
        facts.append("批次 93→94 急件工序{}".format(len(urgent["operation_refs"])))
    return FieldChanges(reports, estimate, paused_at, resume_at, downtime, urgent)
