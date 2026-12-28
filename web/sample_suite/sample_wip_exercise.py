"""In-progress partial reporting and WIP continuation/pause replanning checks for the isolated sample."""

from datetime import datetime, timedelta
from functools import partial

from .sample_constraint_checks import require
from .sample_http import BASE


def partial_report(client, task, quantity, *, recent_window=False):
    path = BASE + "/execution/tasks/" + task["task_ref"]
    document = client.post(path, {})
    current = document["data"]["task"]
    start = datetime.fromisoformat(current["planned_start"])
    if start.microsecond:
        start = start.replace(microsecond=0) + timedelta(seconds=1)
    planned_end = datetime.fromisoformat(current["planned_end"])
    server_now = datetime.fromisoformat(document["meta"]["as_of"])
    require(planned_end <= server_now, "实际报工只选择已采用计划里真正过去的任务，不把未来计划写成过去执行。")
    require(0 < quantity < current["quantity"], "所选工序无法形成有真实时间和剩余数量的分次报工。")
    if recent_window:
        recent_end = (server_now - timedelta(minutes=30)).replace(microsecond=0)
        recent_start = (recent_end - timedelta(hours=1)).replace(microsecond=0)
        if recent_start >= start:
            start, end = recent_start, recent_end
        else:
            elapsed = (planned_end - start).total_seconds()
            require(elapsed >= 2, "所选工序无法形成有真实时间和剩余数量的分次报工。")
            end = (start + timedelta(seconds=max(1, int(elapsed / 2)))).replace(microsecond=0)
    else:
        elapsed = (planned_end - start).total_seconds()
        require(elapsed >= 2, "所选工序无法形成有真实时间和剩余数量的分次报工。")
        end = (start + timedelta(seconds=max(1, int(elapsed / 2)))).replace(microsecond=0)
    value = {
        "actual_start": start.isoformat(timespec="seconds"),
        "actual_end": end.isoformat(timespec="seconds"),
        "completed_quantity": quantity,
        "effective_processing_hours": (end - start).total_seconds() / 3600,
        "actual_machine_ref": current["planned_machine_ref"],
        "actual_operator_ref": current["planned_operator_ref"],
        "remark": "[复杂样例] 按已采用计划的过去时段保存分次报工，保留剩余数量并核对在制续占与暂停重排",
    }
    execution = current["execution"]
    expected_summary = {
        "task_ref": current["task_ref"],
        "execution_state": execution["execution_state"],
        "active_report_count": len(execution["reports"]),
        "known_completed_quantity": execution["known_completed_quantity"],
        "unknown_quantity_count": execution["unknown_record_count"],
        "open_pause_ref": None if execution["open_pause"] is None else execution["open_pause"]["pause_ref"],
    }
    receipt = client.command_changes(
        path + "/reports",
        {**value, "report_ref": client.new_ref(), "expected_summary": expected_summary},
    )
    fresh = client.post(path, {})["data"]["task"]["execution"]
    require(
        fresh["known_completed_quantity"] == quantity and fresh["remaining_quantity"] == current["quantity"] - quantity,
        "分次报工保存后的数量/剩余数量不一致。",
    )
    require(fresh["execution_state"] == "partial", "分次报工被误读为完全完成或未开工。")
    return {
        "task_ref": current["task_ref"],
        "operation_ref": current["operation_ref"],
        "receipt_ref": receipt["receipt_ref"],
        "known_completed_quantity": quantity,
        "remaining_quantity": fresh["remaining_quantity"],
        "input": value,
        "execution_state": fresh["execution_state"],
        "report_count": len(fresh["reports"]),
        "original_report_ref": fresh["reports"][0]["report_ref"],
        "batch_id": current["batch_id"],
        "time_basis": "sample_recent_in_progress_window" if recent_window else "sample_planned_interval_in_past",
        "server_as_of": document["meta"]["as_of"],
        "planned_start": current["planned_start"],
        "planned_end": current["planned_end"],
    }


def _check_partial_report_unchanged(client, report):
    fresh = client.post(BASE + "/execution/tasks/" + report["task_ref"], {})["data"]["task"]["execution"]
    original = next(row for row in fresh["reports"] if row["report_ref"] == report["original_report_ref"])
    require(
        fresh["known_completed_quantity"] == report["known_completed_quantity"]
        and fresh["remaining_quantity"] == report["remaining_quantity"]
        and fresh["execution_state"] == "partial"
        and len(fresh["reports"]) == report["report_count"]
        and all(original[key] == value for key, value in report["input"].items()),
        "在制重排改动了原分次报工。",
    )


def _progress_basis(client, task_ref):
    document = client.post(BASE + "/execution/tasks/" + task_ref, {})
    task = document["data"]["task"]
    execution = task["execution"]
    return document["meta"]["as_of"], {
        "task_ref": task["task_ref"],
        "execution_state": execution["execution_state"],
        "previous_estimated_finish_at": execution["finish_estimate"],
    }


def _wip_continuation_replan(client, seed, progress, primary, others, *, run_schedule, summary_run):
    for extra in others:
        _, extra_basis = _progress_basis(client, extra["task_ref"])
        client.post(
            BASE + "/execution/operations/" + extra["operation_ref"] + "/pause",
            {
                "request_key": client.request_key(),
                "input": {
                    **extra_basis,
                    "reason": "复杂样例暂停其余在制工序以独立验收代表续占",
                    "declared_operator": "复杂样例验收",
                },
            },
        )
    as_of, primary_basis = _progress_basis(client, primary["task_ref"])
    eta = (datetime.fromisoformat(as_of) + timedelta(hours=2)).replace(microsecond=0).isoformat(timespec="seconds")
    client.post(
        BASE + "/execution/operations/" + primary["operation_ref"] + "/finish-estimate",
        {
            "request_key": client.request_key(),
            "input": {**primary_basis, "estimated_finish_at": eta, "declared_operator": "复杂样例验收"},
        },
    )
    rerun = run_schedule(client, seed, progress, "wip-continuation-replan")
    preview = client.post(BASE + "/scheduling/candidates/" + rerun["candidate_ref"] + "/adopt-preview", {})["data"]
    require(
        preview["validation"]["can_adopt"] is True and preview["task_count"] == seed["counts"]["operations"],
        "设置有效预计完工后的在制续占重排未通过采用复核：{}".format(preview["validation"]),
    )
    task = next(row for row in rerun["workspace"]["data"]["tasks"] if row["operation_ref"] == primary["operation_ref"])
    require(task["retention_reason"] == "wip_continuation", "在制续占重排未保留 wip_continuation 处置标记。")
    require(
        task["start"] == primary["input"]["actual_end"] and task["end"] == eta, "在制续占尾段未按有效预计完工占用。"
    )
    actual_segs = [seg for seg in task["occupied_segments"] if seg["role"] == "actual"]
    planned_segs = [seg for seg in task["occupied_segments"] if seg["role"] == "planned"]
    require(
        len(actual_segs) == 1
        and actual_segs[0]["start"] == primary["input"]["actual_start"]
        and actual_segs[0]["end"] == primary["input"]["actual_end"],
        "在制续占重排未保留历史实绩段。",
    )
    require(
        len(planned_segs) == 1
        and planned_segs[0]["start"] == primary["input"]["actual_end"]
        and planned_segs[0]["end"] == eta,
        "在制续占重排未保留按 ETA 占用的计划尾段。",
    )
    _check_partial_report_unchanged(client, primary)
    return dict(
        summary_run(rerun),
        operation_ref=primary["operation_ref"],
        estimated_finish_at=eta,
        retention_reason=task["retention_reason"],
        actual_segment=actual_segs[0],
        planned_segment=planned_segs[0],
        adoption_validation=preview["validation"],
        partial_actuals_unchanged=True,
    )


def _wip_paused_replan(client, seed, artifacts, progress, primary, *, run_schedule, summary_run, check_formal):
    _, primary_basis = _progress_basis(client, primary["task_ref"])
    paused_receipt = client.post(
        BASE + "/execution/operations/" + primary["operation_ref"] + "/pause",
        {
            "request_key": client.request_key(),
            "input": {**primary_basis, "reason": "复杂样例现场暂停让机验收", "declared_operator": "复杂样例验收"},
        },
    )
    paused_at = paused_receipt["data"]["paused_at"]
    rerun = run_schedule(client, seed, progress, "wip-paused-replan")
    preview = client.post(BASE + "/scheduling/candidates/" + rerun["candidate_ref"] + "/adopt-preview", {})["data"]
    require(
        preview["validation"]["can_adopt"] is True and preview["task_count"] == seed["counts"]["operations"],
        "登记暂停让机后的重排未通过采用复核：{}".format(preview["validation"]),
    )
    task = next(row for row in rerun["workspace"]["data"]["tasks"] if row["operation_ref"] == primary["operation_ref"])
    require(task["retention_reason"] == "none", "暂停让机后的剩余工序不应继续标为在制续占或原计划保留。")
    require(
        datetime.fromisoformat(task["start"]) >= datetime.fromisoformat(paused_at),
        "暂停让机后的剩余工序安排早于暂停释放时刻。",
    )
    actual_segs = [seg for seg in task["occupied_segments"] if seg["role"] == "actual"]
    planned_segs = [seg for seg in task["occupied_segments"] if seg["role"] == "planned"]
    require(
        len(actual_segs) == 1
        and actual_segs[0]["start"] == primary["input"]["actual_start"]
        and actual_segs[0]["end"] == primary["input"]["actual_end"],
        "暂停让机重排未保留历史实绩段。",
    )
    require(
        len(planned_segs) == 1 and planned_segs[0]["start"] == task["start"] and planned_segs[0]["end"] == task["end"],
        "暂停让机重排未独立安排剩余件计划段。",
    )
    effort = task["operation_effort"]
    require(
        effort["allocation_state"] == "new_schedule" and effort["remaining_quantity"] == primary["remaining_quantity"],
        "暂停让机重排未按剩余数量进入新安排工时账。",
    )
    _check_partial_report_unchanged(client, primary)
    check_formal(client, artifacts["plan_ref"], artifacts["baseline"]["workspace"]["data"]["tasks"])
    return dict(
        summary_run(rerun),
        operation_ref=primary["operation_ref"],
        paused_at=paused_at,
        retention_reason=task["retention_reason"],
        remaining_quantity=primary["remaining_quantity"],
        allocation_state=effort["allocation_state"],
        actual_segment=actual_segs[0],
        planned_segment=planned_segs[0],
        adoption_validation=preview["validation"],
        partial_actuals_unchanged=True,
        original_formal_plan_unchanged=True,
    )


def _available_partial_report_tasks(client, artifacts):
    formal = {row["operation_ref"]: row for row in artifacts["formal"]["data"]["tasks"]}
    baseline = {row["operation_ref"]: row for row in artifacts["baseline"]["workspace"]["data"]["tasks"]}
    now = client.post(BASE + "/execution/tasks", {"plan_ref": artifacts["plan_ref"], "size": 1})["meta"]["as_of"]
    server_now = datetime.fromisoformat(now)
    available = [
        row
        for row in formal.values()
        if row["sequence"] == 1
        and row["quantity"] > 1
        and baseline[row["operation_ref"]]["source"] == "internal"
        and datetime.fromisoformat(row["end"]) <= server_now
    ]
    available.sort(key=lambda row: (row["start"], row["batch_id"]))
    return formal, available, now


def select_partial_report_tasks(client, seed, artifacts, progress):
    formal, available, now = _available_partial_report_tasks(client, artifacts)
    wanted, skipped = [], []
    for request in seed["blueprint"]["actual_report_requests"]:
        refs = seed["operation_refs"][request["batch_code"]]
        ref = refs[str(request["operation_seq"])]
        if formal[ref] in available:
            wanted.append(formal[ref])
        else:
            skipped.append(
                {
                    "batch_code": request["batch_code"],
                    "operation_ref": ref,
                    "reason": "此选择的正式任务还在未来，改选已采用计划中真正过去的首道自制任务。",
                    "planned_end": formal[ref]["end"],
                }
            )
    selected = wanted + [row for row in available if row not in wanted]
    report_limit = min(len(seed["blueprint"]["actual_report_requests"]), len(seed["refs"]["batch"]) - 1)
    selected = selected[:report_limit]
    require(selected, "当前正式计划没有已过去的首道自制任务，尚不能完成真实分次报工验收。")
    selection = {
        "server_as_of": now,
        "selected_operation_refs": [row["operation_ref"] for row in selected],
        "skipped_original_selectors": skipped,
    }
    progress.report["actual_report_selection"] = selection
    artifacts["partial_report_tasks"] = selected
    return selection


def verify_wip_replan_flows(client, seed, artifacts, progress, reports, *, run_schedule, summary_run, check_formal):
    primary, others = reports[0], reports[1:]
    progress.step(
        "exercise:wip-continuation-replan",
        partial(
            _wip_continuation_replan,
            client,
            seed,
            progress,
            primary,
            others,
            run_schedule=run_schedule,
            summary_run=summary_run,
        ),
    )
    progress.step(
        "exercise:wip-paused-replan",
        partial(
            _wip_paused_replan,
            client,
            seed,
            artifacts,
            progress,
            primary,
            run_schedule=run_schedule,
            summary_run=summary_run,
            check_formal=check_formal,
        ),
    )
