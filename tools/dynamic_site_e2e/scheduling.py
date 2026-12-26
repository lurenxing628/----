"""Scheduling through the public contracts: preflight, one run of the Go solver, the decision and the adoption."""

import json
import time
from typing import Any, Dict, List

from core.models.enums import RUN_RESULT_STATE_VALUES, RUN_TERMINAL_STATES
from web.sample_suite.sample_constraint_checks import require
from web.sample_suite.sample_formal_read import read_formal
from web.sample_suite.sample_http import BASE, SampleClient

from .invariants import normalized_occupancy, normalized_role_occupancy

_RUN_DEADLINE_SECONDS = 1800
_POLL_SECONDS = 0.5


def preflight(client: SampleClient, value: Dict[str, Any]) -> Dict[str, Any]:
    """The scheduling check of ``value`` (``CMD_PREFLIGHT``): it must take in the selected batches plus the batches of
    the in-use plan (the chassis) and schedule each of their tasks -- or keep it whole when its actuals are protected --
    without a blocker."""
    data = client.post(BASE + "/scheduling/preflight", value)["data"]
    counts = data["counts"]
    require(
        data["blockers"] == [] and data["ready_to_schedule"] is True,
        "排产检查有阻断：{}".format(json.dumps(data["blockers"], ensure_ascii=False)),
    )
    batches = set(value["batch_refs"]) | set(data["chassis_batch_refs"])
    require(
        counts["selected_batches"] == len(data["included_batches"]) == len(batches)
        and {row["batch_ref"] for row in data["included_batches"]} == set(data["effective_batch_refs"]) == batches,
        f"排产检查纳入的批次与所选批次加在用底盘对不上：{counts}",
    )
    require(
        counts["selected_tasks"]
        == len(data["tasks"])
        == len({row["operation_ref"] for row in data["tasks"]})
        == counts["eligible_tasks"] + counts["protected_tasks"]
        and counts["blocked_tasks"] == counts["skipped_tasks"] == 0,
        f"排产检查的工序计数不自洽：{counts}",
    )
    return data


def solve(client: SampleClient, input_ref: str) -> Dict[str, Any]:
    """Accept one run of the checked ``input_ref`` and poll it to its end; the worker solves it with ``CMD_SOLVE``."""
    preview = client.post(BASE + "/scheduling/runs/preview", {"input_ref": input_ref})["data"]
    context = preview["write_context"]
    require(
        context["capabilities"]["scheduling.run"] is True,
        "排产受理预览不允许开始：{}".format(json.dumps(context["blocked_reasons"], ensure_ascii=False)),
    )
    accepted = client.post(
        BASE + "/scheduling/runs",
        {"input_ref": input_ref, "write_token": context["write_token"], "request_key": client.request_key()},
        status=202,
    )
    path = BASE + "/scheduling/runs/" + accepted["run_ref"]
    deadline = time.monotonic() + _RUN_DEADLINE_SECONDS
    run = client.get(path)
    while run["state"] not in RUN_TERMINAL_STATES:
        require(time.monotonic() < deadline, f"排产运行 {_RUN_DEADLINE_SECONDS} 秒仍未结束：{run}")
        time.sleep(_POLL_SECONDS)
        run = client.get(path)
    require(run["state"] in RUN_RESULT_STATE_VALUES, f"排产运行没有可读结果：{json.dumps(run, ensure_ascii=False)}")
    return run


def recommended(client: SampleClient, run_ref: str) -> Dict[str, Any]:
    """The decision workspace of ``run_ref`` and the complete workspace of its recommended candidate."""
    decision = client.document(BASE + "/scheduling/runs/" + run_ref + "/decision")
    recommendation = decision["data"]["recommendation"]
    require(recommendation["state"] == "available", f"决策工作区没有推荐方案：{recommendation}")
    candidate_ref = recommendation["candidate_ref"]
    card = next(row for row in decision["data"]["candidates"] if row["candidate_ref"] == candidate_ref)
    require(card["status"] == "completed" and card["completeness"] == "complete", f"推荐方案不是完整可行候选：{card}")
    workspace = client.document(BASE + "/scheduling/candidates/" + candidate_ref + "/workspace")
    data = workspace["data"]
    require(
        data["tasks_complete"] is True
        and data["unplanned_operation_count"] == 0
        and len(data["tasks"]) == data["task_count"] == card["task_count"],
        "推荐方案工作区没有返回完整工序：{} / {}".format(data["task_count"], card["task_count"]),
    )
    return {
        "decision": decision,
        "candidate_ref": candidate_ref,
        "workspace": workspace,
        "candidate_count": len(decision["data"]["candidates"]),
    }


def adopt_candidate(client: SampleClient, candidate_ref: str, reason: str) -> Dict[str, Any]:
    """Adoption preview (``CMD_EVALUATE`` ValidateOnly) then the formal adoption of ``candidate_ref``."""
    path = BASE + "/scheduling/candidates/" + candidate_ref
    preview = client.post(path + "/adopt-preview", {})["data"]
    require(preview["validation"]["can_adopt"] is True, "候选采用复核没有通过：{}".format(preview["validation"]))
    receipt = client.command(
        path + "/adopt", preview["write_context"], {"reason": reason, "declared_operator": "动态现场闭环验收"}
    )
    require(receipt["result"] == "committed", f"候选采用没有提交：{receipt}")
    return receipt["data"]["official_plan"]


def _signatures(rows: List[Dict[str, Any]], *, with_role: bool) -> Dict[str, Any]:
    if with_role:
        return {row["operation_ref"]: (row["start"], row["end"], normalized_role_occupancy(row)) for row in rows}
    return {row["operation_ref"]: (row["start"], row["end"], normalized_occupancy(row)) for row in rows}


def formal_plan(client: SampleClient, plan_ref: str, expected: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The complete workspace document of formal plan ``plan_ref``: the current official plan, holding exactly the
    adopted rows ``expected`` with the same interval and normalized occupied segments for every unique operation."""
    document = read_formal(client, plan_ref, expected)
    data = document["data"]
    tasks = data["tasks"]
    require(
        data["plan"]["plan_ref"] == plan_ref
        and data["plan"]["is_current_official"] is True
        and data["tasks_complete"] is True,
        "正式计划 {} 不是完整的当前正式计划：{}".format(plan_ref, data["plan"]),
    )
    with_role = bool(expected) and "occupancy" not in expected[0]
    expected_sigs = _signatures(expected, with_role=with_role)
    actual_sigs = _signatures(tasks, with_role=with_role)
    require(
        len(expected) == len(tasks) == data["task_count"] == len(expected_sigs) == len(actual_sigs)
        and actual_sigs == expected_sigs,
        "正式计划 {} 的工序、起止或实占段与采用的方案不一致：{} / {} / {} (唯一 {}/{})".format(
            plan_ref, len(expected), len(tasks), data["task_count"], len(expected_sigs), len(actual_sigs)
        ),
    )
    return document
