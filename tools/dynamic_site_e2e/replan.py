"""Stage C2: re-check and re-schedule on the v2 chassis with every field change and the urgent batch, then adopt v3."""

from datetime import datetime
from typing import Any, Dict, Mapping

from web.bootstrap.sample_constraint_checks import require
from web.bootstrap.sample_http import BASE, SampleClient

from .facts import FieldChanges
from .invariants import plan_invariants, protected_facts, row_spans
from .report import Summary
from .scheduling import adopt_candidate, formal_plan, preflight, recommended, solve


def _downtime_clear(tasks, downtime: Dict[str, Any]) -> int:
    """No positive-length internal span on the downtime machine overlaps the downtime; returns the spans checked."""
    begin, end = downtime["start"], downtime["end"]
    checked = 0
    for row in tasks:
        for span in row_spans(row):
            if span.machine_ref != downtime["machine_ref"] or span.start >= span.end:
                continue
            checked += 1
            require(
                span.end <= begin or span.start >= end,
                "新增停机 {}~{} 内仍有自制安排：{}#{} {}~{}".format(
                    begin, end, row["batch_id"], row["sequence"], span.start, span.end
                ),
            )
    return checked


def _check_field_facts(checked: Dict[str, Any], changes: FieldChanges) -> None:
    """The re-check carries exactly the four reported operations as actuals, keeps the three not paused whole, and
    releases the paused remainder at the later of the pause and its reported end."""
    counts, tasks = checked["counts"], checked["tasks"]
    reported = {fact.operation_ref for fact in changes.facts}
    require(
        counts["actual_fact_tasks"] == len(changes.facts) == 4
        and counts["protected_tasks"] == 3
        and {task["operation_ref"] for task in tasks if task["has_execution_facts"]} == reported
        and {task["operation_ref"] for task in tasks if task["status"] == "protected"}
        == {fact.operation_ref for fact in changes.facts if fact.kind != "paused"},
        f"二次预检的实绩或整道保护工序与现场 4 笔报工对不上：{counts}",
    )
    paused = next(task for task in tasks if task["operation_ref"] == changes.fact("paused").operation_ref)
    require(
        paused["execution_disposition"] == "paused"
        and datetime.fromisoformat(paused["execution_release_at"]) == changes.pause_release_at,
        "二次预检的暂停余段处置或释放时刻不符：{} {} / {}".format(
            paused["execution_disposition"], paused["execution_release_at"], changes.pause_release_at
        ),
    )


def replan_with_chassis(
    client: SampleClient,
    summary: Summary,
    v2: Dict[str, Any],
    changes: FieldChanges,
    tier: str,
    operator_capacities: Mapping[str, int],
) -> Dict[str, Any]:
    urgent = changes.urgent
    with summary.step("C2", "带在用底盘再预检 + 二次排产 CMD_SOLVE") as facts:
        remembered = client.get(BASE + "/scheduling/preferences")["input"]
        require(urgent["batch_ref"] in remembered["batch_refs"], "排产偏好没有纳入急件批次。")
        checked = preflight(client, dict(remembered, search_depth_tier=tier))
        require(
            set(checked["chassis_batch_refs"]) == v2["batch_refs"],
            "二次预检带入的在用底盘不是 v2 的全部批次：{} / {}".format(
                len(checked["chassis_batch_refs"]), len(v2["batch_refs"])
            ),
        )
        _check_field_facts(checked, changes)
        run = solve(client, checked["input_ref"])
        chosen = recommended(client, run["run_ref"])
        facts.append(
            "纳入批次{} 底盘{} 实绩工序{} 整道保护{}".format(
                checked["counts"]["selected_batches"],
                len(checked["chassis_batch_refs"]),
                checked["counts"]["actual_fact_tasks"],
                checked["counts"]["protected_tasks"],
            )
        )
        facts.append("运行{} 候选{}".format(run["state"], chosen["candidate_count"]))
    with summary.step("C2", "推荐候选采用发布 v3") as facts:
        plan = adopt_candidate(client, chosen["candidate_ref"], "动态现场闭环：现场变化后二次排产正式采用")
        require(plan["version"] == 3, f"二次排产采用的正式版本不是 v3：{plan}")
        document = formal_plan(client, plan["plan_ref"], chosen["workspace"]["data"]["tasks"])
        tasks = document["data"]["tasks"]
        by_operation = {row["operation_ref"]: row for row in tasks}
        expected = {row["operation_ref"] for row in v2["document"]["data"]["tasks"]} | set(urgent["operation_refs"])
        require(
            set(by_operation) == expected, f"v3 的工序不是 v2 全部工序加急件工序：{len(by_operation)} / {len(expected)}"
        )
        cleared = _downtime_clear(tasks, changes.downtime)
        protected = protected_facts(tasks, changes)
        verdict = plan_invariants(tasks, operator_capacities=operator_capacities)
        urgent_end = max(datetime.fromisoformat(by_operation[ref]["end"]) for ref in urgent["operation_refs"])
        facts.append(
            "v3 工序{} 急件{}道完工 {:%m-%d %H:%M}".format(len(tasks), len(urgent["operation_refs"]), urgent_end)
        )
        facts.append(f"停机段内自制安排0（{cleared}段）实绩保护{protected}道 资源超容0")
        facts.append("前后道{}对".format(verdict["precedence_pairs"]))
    return {"run": run, "candidate": chosen, "plan": plan, "document": document, "preflight": checked}
