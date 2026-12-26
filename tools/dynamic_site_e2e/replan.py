"""Stage C2: register colliding Downtime #1 on v2 (positive hit 1 -> 0 proof), then re-check and re-schedule on the v2
chassis with every field change and the urgent batch, and adopt v3."""

from datetime import datetime
from typing import Any, Dict, List, Mapping, Sequence, Tuple
from urllib.parse import urlencode

from web.sample_suite.sample_constraint_checks import require
from web.sample_suite.sample_http import BASE, SampleClient

from .facts import FieldChanges
from .field_changes import create_downtime
from .invariants import (
    check_batch_scope_and_quantities,
    check_candidate_external_groups,
    plan_invariants,
    protected_facts,
    row_spans,
)
from .report import Summary
from .scheduling import adopt_candidate, formal_plan, preflight, recommended, solve
from .site_targets import ShiftCalendar, SiteIndex, colliding_downtime_target


def fetch_report_rows(client: SampleClient, kind: str) -> List[Dict[str, Any]]:
    """Read all pages of ``/reports/<kind>`` with one bound snapshot."""
    first = client.document(BASE + "/reports/" + kind + "?" + urlencode({"page": 1, "size": 50}))
    token = first["meta"]["snapshot_ref"]
    data = first["data"]
    rows = list(data["rows"])
    page_info = data["page"]
    page = 1
    while page < page_info["pages"]:
        page += 1
        nxt = client.document(
            BASE + "/reports/" + kind + "?" + urlencode({"page": page, "size": 50, "snapshot_ref": token})
        )
        require(nxt["meta"]["snapshot_ref"] == token, f"/reports/{kind} 第 {page} 页返回了不同 snapshot_ref")
        rows.extend(nxt["data"]["rows"])
    require(
        len(rows) == page_info["total"], f"/reports/{kind} 总行数与 page.total 不符：{len(rows)} / {page_info['total']}"
    )
    return rows


def check_downtime_surfaces(
    client: SampleClient,
    downtime: Mapping[str, Any],
    *,
    expect_hit: bool,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Verify both ``/reports/downtime`` and ``/dashboard?category=downtime`` reflect ``downtime`` conflict state."""
    report_rows = fetch_report_rows(client, "downtime")
    by_machine = {row["resource_ref"]: row for row in report_rows}
    require(downtime["machine_ref"] in by_machine, f"停机报表缺少目标设备：{downtime['machine_ref']}")
    machine_row = by_machine[downtime["machine_ref"]]
    require(
        machine_row["downtime_count"] >= 1 and machine_row["downtime_hours"] > 0,
        f"停机报表未记录目标停机：{machine_row}",
    )
    dashboard = client.get(BASE + "/dashboard?" + urlencode({"category": "downtime", "size": 100}))
    cat = dashboard["categories"]["downtime"]
    require(
        cat["state"] == "loaded" and cat["assessed_count"] > 0 and cat["unknown_count"] == 0,
        f"值班台停机分类未完成有效评估：{cat}",
    )
    if expect_hit:
        require(
            machine_row["schedule_overlap_count"] >= 1 and machine_row["schedule_overlap_hours"] > 0,
            f"登记必撞停机后停机报表未命中冲突：{machine_row}",
        )
        require(cat["known_risk_count"] >= 1, f"登记必撞停机后值班台未命中停机冲突：{cat}")
        matched = [
            item
            for item in dashboard["items"]
            if item["source"]["operation_ref"] == downtime["operation_ref"]
            and item["source"]["machine_ref"] == downtime["machine_ref"]
            and any(dt["downtime_ref"] == downtime["downtime_ref"] for dt in item["source"]["downtimes"])
        ]
        require(bool(matched), f"值班台停机清单未定位到目标冲突工序 {downtime['operation_ref']}：{dashboard['items']}")
    else:
        overlaps = [
            row for row in report_rows if row["schedule_overlap_count"] > 0 or row["schedule_overlap_hours"] > 0
        ]
        require(not overlaps, f"冲突应已清零但停机报表仍有重叠：{overlaps}")
        require(cat["known_risk_count"] == 0, f"冲突应已清零但值班台仍有停机风险：{cat}")
    return machine_row, cat


def _all_downtimes_clear(
    tasks: Sequence[Mapping[str, Any]],
    site_index: SiteIndex,
    downtime: Mapping[str, Any],
) -> int:
    """Verify zero overlap against all 5 active downtimes (4 blueprint + Downtime #1) and verify target op left
    Downtime #1's (machine, interval) while staying positively scheduled (same-time alternate machine allowed!)."""
    all_dts: List[Tuple[str, datetime, datetime]] = [
        (m_ref, begin, end) for m_ref, spans in site_index.blueprint_downtimes.items() for begin, end in spans
    ]
    all_dts.append((downtime["machine_ref"], downtime["start"], downtime["end"]))
    checked = 0
    target_spans = []
    for row in tasks:
        for span in row_spans(row):
            if span.start >= span.end:
                continue
            if row["operation_ref"] == downtime["operation_ref"] and span.role == "planned":
                target_spans.append(span)
            for dt_machine, dt_start, dt_end in all_dts:
                if span.machine_ref != dt_machine:
                    continue
                checked += 1
                require(
                    span.end <= dt_start or span.start >= dt_end,
                    "有效停机 {}~{} 内仍有自制安排：{}#{} {}~{}".format(
                        dt_start, dt_end, row["batch_id"], row["sequence"], span.start, span.end
                    ),
                )
    require(bool(target_spans), f"v3 中停机 #1 原目标工序 {downtime['operation_ref']} 缺少正时长计划段。")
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


def register_colliding_downtime(
    client: SampleClient,
    summary: Summary,
    v1: Mapping[str, Any],
    v2: Mapping[str, Any],
    changes: FieldChanges,
    now: datetime,
    site_index: SiteIndex,
    calendar: ShiftCalendar,
) -> Dict[str, Any]:
    """C2-pre: create Downtime #1 hitting an unstarted v2 task with a legal alternate machine and prove 1+ hit."""
    op_types = {row["operation_ref"]: row["process_type_ref"] for row in v1["candidate"]["workspace"]["data"]["tasks"]}
    excluded = {fact.batch_id for fact in changes.facts}
    with summary.step("C2前", "登记必撞停机 #1 + 核验冲突命中") as facts:
        target = colliding_downtime_target(
            calendar, site_index, v2["document"]["data"]["tasks"], now, excluded, op_types
        )
        downtime = create_downtime(client, target, reason_detail="[动态现场闭环] 必撞停机1：验证重排避让")
        report_row, dash_cat = check_downtime_surfaces(client, downtime, expect_hit=True)
        facts.append(
            "{}#{} {:%m-%d %H:%M}~{:%H:%M}".format(
                downtime["batch_id"], downtime["sequence"], downtime["start"], downtime["end"]
            )
        )
        facts.append(
            "冲突命中 报表{} / 值班台{}".format(report_row["schedule_overlap_count"], dash_cat["known_risk_count"])
        )
    return downtime


def replan_with_chassis(
    client: SampleClient,
    summary: Summary,
    v2: Dict[str, Any],
    changes: FieldChanges,
    downtime_1: Dict[str, Any],
    tier: str,
    operator_capacities: Mapping[str, int],
    site_index: SiteIndex,
) -> Dict[str, Any]:
    urgent = changes.urgent
    merged_groups = site_index.merged_external_groups(urgent)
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
        check_candidate_external_groups(chosen["workspace"]["data"]["tasks"], merged_groups)
        facts.append(
            "纳入批次{} 底盘{} 实绩工序{} 整道保护{}".format(
                checked["counts"]["selected_batches"],
                len(checked["chassis_batch_refs"]),
                checked["counts"]["actual_fact_tasks"],
                checked["counts"]["protected_tasks"],
            )
        )
        facts.append("运行{} 候选{}".format(run["state"], chosen["candidate_count"]))
    with summary.step("C2", "推荐候选采用发布 v3 + 停机冲突 1→0") as facts:
        plan = adopt_candidate(client, chosen["candidate_ref"], "动态现场闭环：现场变化后二次排产正式采用")
        require(plan["version"] == 3, f"二次排产采用的正式版本不是 v3：{plan}")
        document = formal_plan(client, plan["plan_ref"], chosen["workspace"]["data"]["tasks"])
        tasks = document["data"]["tasks"]
        pieces = check_batch_scope_and_quantities(
            tasks, site_index.operation_refs(urgent), site_index.batch_quantities(urgent)
        )
        cleared = _all_downtimes_clear(tasks, site_index, downtime_1)
        check_downtime_surfaces(client, downtime_1, expect_hit=False)
        protected = protected_facts(tasks, changes)
        verdict = plan_invariants(tasks, operator_capacities=operator_capacities, merged_external_groups=merged_groups)
        by_operation = {row["operation_ref"]: row for row in tasks}
        urgent_end = max(datetime.fromisoformat(by_operation[ref]["end"]) for ref in urgent["operation_refs"])
        facts.append(
            "v3 工序{} 批次94({}件) 急件{}道完工 {:%m-%d %H:%M}".format(
                len(tasks), pieces, len(urgent["operation_refs"]), urgent_end
            )
        )
        facts.append(f"5停机冲突 1→0（核{cleared}段）实绩保护{protected}道 资源超容0")
        facts.append("前后道{}对".format(verdict["precedence_pairs"]))
    return {"run": run, "candidate": chosen, "plan": plan, "document": document}
