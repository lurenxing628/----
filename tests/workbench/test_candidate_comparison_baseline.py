"""Current comparison consumers share the assembled admission official source."""

import csv
import io
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timedelta

import pytest
from flask import Blueprint
from openpyxl import load_workbook

from core.models.duration import HOUR_US
from core.models.workbench_run_baseline import RunCandidateBaselineScope, baseline_reason
from core.models.workbench_run_candidate import RunCandidateReadScope, local_time
from core.services.workbench.facts.candidate_read_source import read_candidate_source
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.run.candidate_analysis import read_candidate_analysis
from core.services.workbench.run.candidate_baseline import WorkbenchRunCandidateBaselineQueryService
from core.services.workbench.run.candidate_comparison import read_candidate_comparison
from core.services.workbench.run.decision_queries import (
    admit_detail_filters,
    decision_details,
    normalize_filters,
    read_detail_page,
)
from core.services.workbench.run.decision_source import DecisionSource, admit_decision_query
from core.services.workbench.run.worker import WorkbenchRunWorker
from tests._support.solve_host_support import SHARED_SOLVE_HOST
from tests.workbench.dashboard_support import api as dashboard_api
from tests.workbench.dashboard_support import connect as dashboard_connect
from tests.workbench.run_candidate_adoption_support import INTENT, service
from tests.workbench.run_candidate_support import BASE, api, compute_two_objectives, traced_api
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_decision_support import FIRST_READ, add_pair, operation_ref
from tests.workbench.test_run_decision_api import decision, decision_summary
from tests.workbench.test_run_decision_impact_api import detail
from web.read_cache import get_read_cache
from web.routes.workbench.run_candidate_baseline import register_run_candidate_baseline_routes


def run(case, key, *batch_ids, **settings):
    accepted = case.accept(key="shared-formal-run-" + key, settings=case.settings(*(batch_ids or ("B1", "B2")), **settings))
    result = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert result["state"] == "complete", result
    return result["run_ref"], result["candidates"][0]["candidate_ref"]


def test_formal_versions_current_analysis_dashboard_and_decision_share_whole_batches(candidate_case):
    case = candidate_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Milling')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T2')")
    case.batch("B2", due_date="2026-09-20")
    second_id = case.operation("B2", op_type_id="T2", op_type_name="Milling")
    case.conn.commit()
    case.config(sort_strategy="due_date_first")
    first_run, original = run(case, "original")
    initial, _ = read_candidate_analysis(case.conn, original, **FIRST_READ)
    assert all(row["change_kinds"] == ["unknown"] and row["machine_change_count"] is None for row in initial["batches"])
    # 首次排产没有正式计划：看板换设备摘要与差值读同一个未知指标，与候选分析同态同因。
    first_dashboard, _ = read_candidate_comparison(case.conn, RunCandidateReadScope(
        original, "2026-09-09T00:00:00", "2026-09-26T00:00:00"), **FIRST_READ)
    assert all(row["machine_change_count"] is None for row in first_dashboard["batches"])
    unknown = initial["metrics"]["machine_change_count"]
    summary = first_dashboard["machine_changes"]
    entry = next(row for row in first_dashboard["tradeoffs"]["all_differences"] if row["metric_key"] == "machine_change_count")
    assert (summary["count"], summary["known_count"], summary["unknown_count"]) == (None, 0, unknown["total_count"])
    assert summary["unknown_count"] == unknown["unknown_count"] == 2
    assert entry["state"] == unknown["state"] == "unavailable"
    assert entry["reason"] == unknown["reason"] == baseline_reason("no_admission_baseline")
    assert entry["reference_value"] is entry["selected_value"] is None
    # 没有正式计划就没有两份安排都已排齐工序的批次：值班台与推荐两条比较链的交付差值读共同结果里同一个原因，
    # 正文已是“指标名：原因”。
    empty = {"code": "common_completed_set_empty", "message": "没有两份安排都已排齐工序的批次。"}
    client = api(case)
    recommended = decision_summary(client, first_run, comparison_mode="admission_official",
                                   selected_candidate_ref=original)["data"]["recommendation"]["current_comparison"]
    for differences in (first_dashboard["tradeoffs"]["all_differences"], recommended["all_differences"]):
        delivery = [row for row in differences if row["scope"] == "common_completed_batches"]
        assert [row["metric_key"] for row in delivery] == ["overdue_count", "total_tardiness_hours"]
        for row in delivery:
            assert (row["state"], row["value"], row["direction"], row["reason"]) == ("unavailable", None, "neutral", empty)
            assert row["text"] == row["label"] + "：" + empty["message"] and row["compared_batch_count"] == 0
            # 空集合的两侧汇总默认是“不适用”；没有可对照的批次，两侧各自的状态随差值一并改成缺少资料。
            assert (row["reference_state"], row["selected_state"]) == ("unavailable", "unavailable")
    adopter = service(case.conn)
    preview = adopter.preview(original)
    adopter.adopt(original, preview["write_context"]["write_token"], "shared-formal-adoption", INTENT)
    from tests.workbench.batch_support import withdraw_batch

    withdraw_batch(case.conn, "B2")
    accepted = case.accept(key="shared-formal-run-selected", settings=case.settings("B1"))
    selected_run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    assert selected_run["state"] == "complete"
    selected_ref = selected_run["candidates"][0]["candidate_ref"]
    changes = detail(client, accepted["run_ref"], "changeovers", selected_candidate_ref=selected_ref,
        comparison_mode="admission_official", range_start="2026-09-09T00:00:00", range_end="2026-09-26T00:00:00")["data"]
    for side, value in (("before", 1), ("after", 0)):
        metric = changes["summary"][side]["type_changeover_count"]
        assert metric["value"] == value and metric["total_count"] == 1
    difference = changes["summary"]["deltas"]["type_changeover_count"]
    assert difference["reference_value"] == 1 and difference["selected_value"] == 0
    assert difference["value"] == -1 and difference["state"] == "comparable" and difference["direction"] == "better"
    assert len(changes["items"]) == 1
    predecessor = changes["items"][0]
    first_ref, second_ref = (operation_ref(case, key) for key in (case.op_id, second_id))
    assert predecessor["event_side"] == "reference"
    assert predecessor["previous_operation_ref"] == second_ref and predecessor["next_operation_ref"] == first_ref
    selected_dashboard, _ = read_candidate_comparison(case.conn, RunCandidateReadScope(
        selected_ref, "2026-09-09T00:00:00", "2026-09-26T00:00:00"), **FIRST_READ)
    assert all(row["machine_change_count"] == 0 for row in selected_dashboard["batches"])
    entry = next(row for row in selected_dashboard["tradeoffs"]["all_differences"] if row["metric_key"] == "type_changeover_count")
    assert entry["reference_value"] == 1 and entry["selected_value"] == 0
    assert entry["value"] == -1 and entry["state"] == "comparable" and entry["direction"] == "better"
    # R18-A2：切换减少的依据落在正式计划一侧：值班台与推荐都指向正式计划里 B2 后接 B1 的那次切换，甘特打开只读正式计划，
    # 与切换明细页同一事件的定位逐字段相同（推荐依据换成推荐方案的编号）；有切换设备数少的那台设备打开切换明细的基准侧。
    window = {"range_start": "2026-09-09T00:00:00", "range_end": "2026-09-26T00:00:00"}
    removed = {key: value for key, value in predecessor["drill"]["next"].items() if key != "comparison_tab"}
    assert removed["reference_view"] is True and removed["candidate_ref"] == selected_ref
    public = dashboard_api(case).get("/api/workbench/v1/dashboard/candidates/" + selected_ref + "/comparison", query_string=window)
    assert public.status_code == 200, public.get_json()
    shown = next(row for row in public.get_json()["data"]["tradeoffs"]["all_differences"] if row["metric_key"] == "type_changeover_count")
    recommendation = decision_summary(client, accepted["run_ref"], selected_candidate_ref=selected_ref,
                                      comparison_mode="admission_official", **window)["data"]["recommendation"]
    recommended_ref, recommended = recommendation["candidate_ref"], {
        row["metric_key"]: row for row in recommendation["current_comparison"]["all_differences"]}
    for owner, supports in ((selected_ref, shown["supporting_refs"]),
                            (recommended_ref, recommended["type_changeover_count"]["supporting_refs"])):
        assert supports == [{"kind": "changeover", "ref": predecessor["event_ref"], "candidate_ref": owner,
                             "side": "reference", "drill": {**removed, "candidate_ref": owner}}]
    machine = recommended["changed_machine_count"]
    assert (machine["state"], machine["value"]) == ("comparable", -1)
    [support] = machine["supporting_refs"]
    assert (support["kind"], support["ref"], support["side"]) == ("resource", predecessor["machine_ref"], "selected")
    assert support["drill"]["detail_query"] == {"machine_ref": predecessor["machine_ref"], "event_side": "reference"}
    # 候选把 B1 工序挪到比较窗之后：两侧同批工序相同，但窗内后序成员不同，看板差值保持中性，不误判改善。
    store = CandidateStore(case.conn)
    with store.snapshot():
        official = DecisionSource(
            store,
            accepted["run_ref"],
            admitted_query=admit_decision_query(
                comparison_mode="admission_official",
                selected_candidate_ref=selected_ref,
            ),
        )
        window_start = local_time(official.operation_arrangements("reference")[first_ref]["start"])
    window_end = window_start + timedelta(minutes=30)
    later_day = (window_end.date() + timedelta(days=1)).isoformat()
    moved_accepted = case.accept(
        key="shared-formal-run-moved-after-window",
        settings=case.settings("B1", start_date=later_day),
    )
    moved_run = WorkbenchRunWorker(case.conn, clock=datetime.now, solve_host=SHARED_SOLVE_HOST).execute(
        moved_accepted["run_ref"], admit_claim=nullcontext(True)
    )
    assert moved_run is not None and moved_run["state"] == "complete", moved_run
    moved_ref = moved_run["candidates"][0]["candidate_ref"]
    moved_dashboard, _ = read_candidate_comparison(
        case.conn, RunCandidateReadScope(moved_ref, window_start.isoformat(), window_end.isoformat()), **FIRST_READ
    )
    summary = moved_dashboard["summary"]
    assert (summary["before"]["changeovers"]["value"], summary["after"]["changeovers"]["value"]) == (1, 0)
    entry = next(row for row in moved_dashboard["tradeoffs"]["all_differences"] if row["metric_key"] == "type_changeover_count")
    assert (entry["state"], entry["direction"], entry["value"]) == ("different_coverage", "neutral", None)
    # 第二次采用覆盖 B1、B2（每次采用都覆盖已有正式安排的完整工序范围）。
    _, second = run(case, "second-adoption")
    preview = adopter.preview(second)
    assert preview["validation"]["can_adopt"], preview
    adopter.adopt(second, preview["write_context"]["write_token"], "shared-formal-adoption-2", INTENT)
    run_ref, candidate = run(case, "comparison")
    source = read_candidate_source(CandidateStore(case.conn), candidate)
    captured = deepcopy(source.capture)
    baseline_view, _ = WorkbenchRunCandidateBaselineQueryService(case.conn).baseline(
        RunCandidateBaselineScope(candidate), bind_snapshot=lambda scope, state: state, continuation=False
    )
    assert baseline_view["baseline"]["captured_task_count"] == 2
    assert all(row["baseline_segment"] is not None for row in baseline_view["comparisons"])
    analysis, _ = read_candidate_analysis(case.conn, candidate, **FIRST_READ)
    dashboard, _ = read_candidate_comparison(case.conn, RunCandidateReadScope(
        candidate, "2026-09-09T00:00:00", "2026-09-26T00:00:00"), **FIRST_READ)
    store = CandidateStore(case.conn)
    with store.snapshot():
        decision = DecisionSource(
            store,
            run_ref,
            admitted_query=admit_decision_query(
                comparison_mode="admission_official",
                selected_candidate_ref=candidate,
            ),
        )
        batches = decision_details(decision, read_detail_page(
            decision, admit_detail_filters(decision, "batches", normalize_filters("batches"))))
    rows, summary = batches["items"], batches["summary"]
    expected = {row["batch_ref"]: row["before"] for row in rows}
    for data in (analysis, dashboard):
        assert {row["batch_ref"]: row["before"] for row in data["batches"]} == expected
        assert data["baseline"]["captured_task_count"] == 2
        assert data["baseline"]["version"] == baseline_view["baseline"]["version"] == 2
    assert all(row["schedule_complete"] and row["risk"] == "on_time" for row in expected.values())
    assert dashboard["summary"]["before"]["known_due_count"] == 2
    assert dashboard["summary"]["before"]["unknown_due_count"] == 0
    assert dashboard["summary"]["before"]["total_tardiness_hours"] == summary["before"]["total_tardiness_hours"] == 0
    assert dashboard["machine_changes"]["count"] == analysis["metrics"]["machine_change_count"]["value"] == 0
    # 有正式计划时已知工序数就是所选批次仍在计划的工序数，不会出现负数。
    assert dashboard["machine_changes"]["known_count"] == analysis["metrics"]["machine_change_count"]["total_count"] == 2
    assert dashboard["machine_changes"]["unknown_count"] == 0
    entry = next(row for row in dashboard["tradeoffs"]["all_differences"] if row["metric_key"] == "machine_change_count")
    assert (entry["state"], entry["reference_value"], entry["selected_value"], entry["value"]) == ("comparable", 0, 0, 0)
    assert read_candidate_source(CandidateStore(case.conn), candidate).capture == captured


def test_dashboard_selected_batches_follow_admitted_operations_like_the_decision_page(candidate_case):
    """正式版 v1 排了 B1、B3 与独占 M2/O2 的 B2；本次只排 B1、B3。看板候选比较按受理工序取 selected_batches 视图：
    整轮与单批查询都不列只有范围外 B2 用的 M2/O2，资源占用、换型与换设备与决策页 selected_batches 同一口径；
    单批查询沿用整轮受选范围的固定资源目录。"""
    case = candidate_case
    add_pair(case, "M2", "O2", "Outside lathe")
    case.batch("B2")
    case.operation("B2", machine_id="M2", operator_id="O2")
    case.batch("B3")
    case.operation("B3")
    case.conn.commit()
    _, original = run(case, "selected-view-v1", "B1", "B2", "B3")
    adopter = service(case.conn)
    preview = adopter.preview(original)
    adopter.adopt(original, preview["write_context"]["write_token"], "selected-view-adoption", INTENT)
    from tests.workbench.batch_support import withdraw_batch

    withdraw_batch(case.conn, "B2")
    run_ref, candidate = run(case, "selected-view-again", "B1", "B3")
    window = {"range_start": "2026-09-09T00:00:00", "range_end": "2026-09-26T00:00:00"}
    client = api(case)
    query = dict(window, selected_candidate_ref=candidate, comparison_mode="admission_official")
    full_view = decision_summary(client, run_ref, resource_view="full_candidate", **query)["data"]["resource_cohort"]
    assert {case.ref("machine", "M2"), case.ref("operator", "O2")} <= {row["ref"] for row in full_view["resources"]}
    overview = decision(client, run_ref, **query)["data"]
    cohort = overview["resource_cohort"]["resources"]
    assert {row["ref"] for row in cohort} == {case.ref("machine", "M1"), case.ref("operator", "O1")}
    decided = {kind: {row["resource_ref"]: row for row in detail(client, run_ref, "resources", resource_kind=kind, **query)["data"]["items"]}
               for kind in ("machine", "operator")}
    changeovers = detail(client, run_ref, "changeovers", **query)["data"]["summary"]
    machine_changes = next(row for row in overview["candidates"] if row["candidate_ref"] == candidate)["metrics"]["machine_change_count"]

    path = "/api/workbench/v1/dashboard/candidates/" + candidate + "/comparison"
    dashboard = dashboard_api(case)
    whole = dashboard.get(path, query_string=window)
    assert whole.status_code == 200, whole.get_json()
    data = whole.get_json()["data"]
    assert data["resource_common"]["resource_view"] == "selected_batches"
    assert data["resource_common"]["cohort"] == cohort
    peaks = {row["resource_ref"]: (row["before"]["peak_utilization"], row["after"]["peak_utilization"]) for row in data["resources"]}
    assert peaks == {ref: (row["before"]["peak_utilization"], row["after"]["peak_utilization"])
                     for rows in decided.values() for ref, row in rows.items()}
    for side in ("before", "after"):
        for kind, rows in decided.items():
            assert data["resource_common"][side][kind]["occupied_hours"] == sum(row[side]["occupied_hours"] for row in rows.values())
        assert data["summary"][side]["changeovers"]["value"] == changeovers[side]["type_changeover_count"]["value"]
    summary = data["machine_changes"]
    assert (summary["count"], summary["known_count"], summary["unknown_count"]) == (
        machine_changes["value"], machine_changes["known_count"], machine_changes["unknown_count"])

    b3_ref = case.ref("batch", "B3")
    single = dashboard.get(path, query_string=dict(window, batch_ref=b3_ref))
    assert single.status_code == 200, single.get_json()
    one = single.get_json()["data"]
    assert one["resource_common"]["batch_refs"] == [b3_ref]
    assert one["resource_common"]["cohort"] == cohort
    assert [row["resource_ref"] for row in one["resources"]] == [row["resource_ref"] for row in data["resources"]]
    for side in ("before", "after"):
        assert one["resource_common"][side]["machine"]["operation_count"] == 1
    assert (one["machine_changes"]["count"], one["machine_changes"]["known_count"]) == (0, 1)


def test_dashboard_tradeoffs_count_the_viewed_batch_and_keep_idle_days_not_applicable(candidate_case):
    """A9 + A10：正式版 v1 在 9 日排了 B1、B2，采用后两批工序都改派到备用设备，从 10 日起再排。值班台取舍表的换设备工序按该次查询的工序成员计：
    整轮查询 2 道、标本次受理范围（full_admission），只看 B2 时 1 道、标当前查看批次（selected_batch）；整轮决策总览仍按整轮计 2 道。
    再查两侧工序都已排完后的正常工作日（班表 8 小时可排、0 小时已占）：值班台取舍与整轮方案的设备、人员占用分布差异都是两侧不适用
    （no_occupied_resources），占用比例两侧同为 0 照常可比，取舍表不再提示缺少可比较的保存数值；资源明细与联合资源工作台汇总的
    占用分布差异读同一份两侧不适用差值，正式计划没保存的计算指标在推荐全部差值、推荐导出与总览导出里保留原因。"""
    case = candidate_case
    add_pair(case)
    case.batch("B2")
    b2_op = case.operation("B2")
    case.conn.commit()
    _, original = run(case, "tradeoff-scope-v1", "B1", "B2")
    adopter = service(case.conn)
    preview = adopter.preview(original)
    adopter.adopt(original, preview["write_context"]["write_token"], "tradeoff-scope-adoption", INTENT)
    case.conn.execute("UPDATE BatchOperations SET machine_id='M2', operator_id='O2' WHERE id IN (?, ?)", (case.op_id, b2_op))
    case.conn.commit()
    run_ref, candidate = run(case, "tradeoff-scope-again", "B1", "B2", start_date="2026-09-10")
    path = "/api/workbench/v1/dashboard/candidates/" + candidate + "/comparison"
    dashboard = dashboard_api(case)

    def comparison(**query):
        response = dashboard.get(path, query_string=query)
        assert response.status_code == 200, response.get_json()
        data = response.get_json()["data"]
        return data, {row["metric_key"]: row for row in data["tradeoffs"]["all_differences"]}

    window = {"range_start": "2026-09-09T00:00:00", "range_end": "2026-09-26T00:00:00"}
    whole, whole_entries = comparison(**window)
    one, one_entries = comparison(batch_ref=case.ref("batch", "B2"), **window)
    for data, entries, count, scope in ((whole, whole_entries, 2, "full_admission"), (one, one_entries, 1, "selected_batch")):
        entry = entries["machine_change_count"]
        assert data["machine_changes"]["count"] == data["machine_changes"]["known_count"] == count
        assert (entry["scope"], entry["state"], entry["reference_value"], entry["selected_value"], entry["value"]) == (
            scope, "comparable", 0, count, count)
        assert all(row["machine_change_count"] == 1 for row in data["batches"])
    assert one["machine_changes"]["operation_refs"] == [operation_ref(case, b2_op)]
    client = api(case)
    query = {"selected_candidate_ref": candidate, "comparison_mode": "admission_official"}
    overview = decision(client, run_ref, **query, **window)["data"]
    whole_run = next(row for row in overview["candidates"] if row["candidate_ref"] == candidate)
    assert (whole_run["metrics"]["machine_change_count"]["scope"], whole_run["metrics"]["machine_change_count"]["value"]) == (
        "full_admission", 2)
    # R17-A2：换设备工序的依据与推荐同一构造，直达甘特上候选侧那条安排（批次、工序、安排行与扩窗），不借明细筛选。
    recommended = {row["metric_key"]: row for row in overview["recommendation"]["current_comparison"]["all_differences"]}
    supports = whole_entries["machine_change_count"]["supporting_refs"]
    assert [row["ref"] for row in supports] == whole["machine_changes"]["operation_refs"]
    assert supports == recommended["machine_change_count"]["supporting_refs"]
    assert one_entries["machine_change_count"]["supporting_refs"] == [row for row in supports if row["ref"] == operation_ref(case, b2_op)]
    for support in supports:
        drill = support["drill"]
        assert (support["kind"], support["side"], drill["operation_ref"]) == ("operation", "selected", support["ref"])
        assert drill["batch_ref"] == case.ref("batch", "B2" if support["ref"] == operation_ref(case, b2_op) else "B1")
        assert "selected_row_ref" in drill and "detail_query" not in drill and "comparison_tab" not in drill
    # R17-A4：两批从 M1/O1 整体挪到 M2/O2，班内已占两侧持平：一台减、一台增的局部波动不是依据，两条比较链都只挂按资源类型的集合。
    for kind in ("machine", "operator"):
        for entries in (whole_entries, recommended):
            entry = entries[kind + "_occupied_hours"]
            assert (entry["state"], entry["value"]) == ("comparable", 0)
            [collection] = entry["supporting_refs"]
            assert (collection["kind"], collection["drill"]["detail_query"]) == ("collection", {"resource_kind": kind})

    idle = {"range_start": "2026-09-15T00:00:00", "range_end": "2026-09-16T00:00:00"}
    idle_data, idle_entries = comparison(**idle)
    idle_run = next(row for row in decision(client, run_ref, **query, **idle)["data"]["candidates"]
                    if row["candidate_ref"] == candidate)
    for kind in ("machine", "operator"):
        for side in ("before", "after"):
            summary = idle_data["resource_common"][side][kind]
            assert (summary["resource_count"], summary["available_hours"], summary["occupied_hours"]) == (2, 16, 0)
            assert (summary["balance_state"], summary["balance_reason"]["code"]) == ("not_applicable", "no_occupied_resources")
        for difference in (idle_entries[kind + "_balance_cv"], idle_run["deltas"][kind + "_balance_cv"]):
            assert (difference["state"], difference["value"], difference["direction"]) == ("not_applicable", None, "neutral")
            assert difference["reason"]["code"] == "no_occupied_resources"
        ratio = idle_entries[kind + "_utilization_ratio"]
        assert (ratio["state"], ratio["reference_value"], ratio["selected_value"], ratio["value"]) == ("comparable", 0, 0, 0)
        # 资源指标的集合依据按资源类型打开资源明细，人员指标不落到默认的设备视角。
        [collection] = idle_entries[kind + "_balance_cv"]["supporting_refs"]
        assert (collection["kind"], collection["ref"], collection["drill"]["comparison_tab"]) == ("collection", None, "resources")
        assert collection["drill"]["detail_query"] == {"resource_kind": kind}
    assert not any("缺少可比较的保存数值" in row["text"] for row in idle_entries.values())
    assert all(support["side"] == "selected" for entries in (whole_entries, one_entries, idle_entries)
               for row in entries.values() for support in row["supporting_refs"])
    # 资源明细与联合资源工作台的汇总读同一份占用分布差异差值：两侧不适用，原因照写，数值差为空。
    idle_query = dict(query, **idle)
    for kind in ("machine", "operator"):
        details = client.get(BASE + "/runs/" + run_ref + "/decision/resources", query_string=dict(idle_query, resource_kind=kind))
        workspace = client.get(BASE + "/runs/" + run_ref + "/decision/resource-workspace", query_string=dict(idle_query, resource_kind=kind))
        assert details.status_code == workspace.status_code == 200
        for summary in (details.get_json()["data"]["summary"], workspace.get_json()["data"]["resource_result"]["data"]["summary"]):
            balance = summary["metric_deltas"]["balance_cv"]
            assert (balance["state"], balance["value"], balance["reason"]["code"]) == ("not_applicable", None, "no_occupied_resources")
            assert summary["deltas"]["balance_cv"] is None
    # 首轮采用后的第二轮按排产时正式计划比较：正式计划没保存的计算指标，推荐全部差值、推荐导出与总览导出都写这条原因；
    # 两侧不适用的差值在推荐导出的说明里写具体原因，总览缺项说明把指标与差值的原因去重连写。
    document = decision_summary(client, run_ref, **idle_query)
    labels = {row["key"]: row["label"] for row in document["data"]["metric_definitions"]}
    entries = {row["metric_key"]: row for row in document["data"]["recommendation"]["current_comparison"]["all_differences"]}
    missing = {"code": "official_algorithm_metric_missing", "message": "排产时的正式计划未保存这项计算指标。"}
    occupied = "共同窗口内没有资源占用，均衡度不适用。"
    assert entries["machine_used_count"]["state"] == "unavailable" and entries["machine_used_count"]["reason"] == missing
    path = BASE + "/runs/" + run_ref + "/decision/export"

    def exported(section, fmt, sheet):
        response = client.get(path, query_string=dict(idle_query, snapshot_ref=document["meta"]["snapshot_ref"],
                                                      section=section, format=fmt))
        assert response.status_code == 200, response.status_code
        if fmt == "csv":
            return list(csv.DictReader(io.StringIO(response.data.decode("utf-8-sig"))))
        book = load_workbook(io.BytesIO(response.data), read_only=True, data_only=True)
        try:
            headers = next(book[sheet].iter_rows(max_row=1, values_only=True))
            return [dict(zip(headers, row)) for row in book[sheet].iter_rows(min_row=2, max_col=len(headers), values_only=True)]
        finally:
            book.close()

    for fmt, sheet in (("csv", None), ("xlsx", "推荐说明")):
        differences = {row["指标标识"]: row for row in exported("recommendation", fmt, sheet) if row["record_kind"] == "difference"}
        assert differences["machine_used_count"]["说明"] == labels["machine_used_count"] + "：" + missing["message"]
        for kind in ("machine", "operator"):
            assert differences[kind + "_balance_cv"]["说明"] == labels[kind + "_balance_cv"] + "：" + occupied
    for fmt, sheet in (("csv", None), ("xlsx", "方案总览")):
        overview = {row["指标"]: row for row in exported("overview", fmt, sheet) if row["候选编号"] == candidate}
        assert overview[labels["machine_used_count"]]["缺项说明"] == missing["message"]
        assert overview[labels["elapsed_seconds"]]["缺项说明"] == "计算用时属于本轮共同优化。；" + missing["message"]
        assert overview[labels["machine_balance_cv"]]["缺项说明"] == occupied


def test_dashboard_resource_supports_name_only_resources_whose_own_change_moves_the_metric(candidate_case):
    """R17-A4：正式版 v1 在 9 日排 B1（M1/O1 两小时，日峰 25%）与 B2（M2/O2 四小时，50%），采用后工时改为 3 小时与
    7.5 小时再排。高负荷设备与人员的依据只有跨过 90% 关注线的 M2、O2；日峰从 25% 升到 37.5% 的 M1、O1 不算。
    同一窗口的推荐给出同一份依据。"""
    case = candidate_case
    add_pair(case)
    case.conn.execute("UPDATE Batches SET quantity=1 WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET unit_us=7200000000 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=1)
    b2_op = case.operation("B2", unit_us=4 * HOUR_US, machine_id="M2", operator_id="O2")
    case.conn.commit()
    _, original = run(case, "resource-support-v1", "B1", "B2")
    adopter = service(case.conn)
    preview = adopter.preview(original)
    adopter.adopt(original, preview["write_context"]["write_token"], "resource-support-adoption", INTENT)
    for op_id, unit_us in ((case.op_id, 3 * HOUR_US), (b2_op, 15 * HOUR_US // 2)):
        case.conn.execute("UPDATE BatchOperations SET unit_us=? WHERE id=?", (unit_us, op_id))
    case.conn.commit()
    run_ref, candidate = run(case, "resource-support-again", "B1", "B2")
    window = {"range_start": "2026-09-09T00:00:00", "range_end": "2026-09-26T00:00:00"}
    response = dashboard_api(case).get("/api/workbench/v1/dashboard/candidates/" + candidate + "/comparison", query_string=window)
    assert response.status_code == 200, response.get_json()
    data = response.get_json()["data"]
    m1, m2, o1, o2 = (case.ref(kind, code) for kind, code in (("machine", "M1"), ("machine", "M2"), ("operator", "O1"), ("operator", "O2")))
    peaks = {row["resource_ref"]: (row["before"]["peak_utilization"], row["after"]["peak_utilization"]) for row in data["resources"]}
    assert peaks == {m1: (0.25, 0.375), m2: (0.5, 0.9375), o1: (0.25, 0.375), o2: (0.5, 0.9375)}
    dashboard = {row["metric_key"]: row for row in data["tradeoffs"]["all_differences"]}
    client = api(case)
    recommended = {row["metric_key"]: row for row in decision_summary(
        client, run_ref, comparison_mode="admission_official", selected_candidate_ref=candidate, **window,
    )["data"]["recommendation"]["current_comparison"]["all_differences"]}
    for kind, crossed in (("machine", m2), ("operator", o2)):
        entry = dashboard[kind + "_high_pressure_count"]
        assert (entry["state"], entry["reference_value"], entry["selected_value"]) == ("comparable", 0, 1)
        [support] = entry["supporting_refs"]
        assert (support["kind"], support["ref"], support["side"]) == ("resource", crossed, "selected")
        assert support["drill"]["detail_query"] == {"resource_kind": kind, "resource_ref": crossed}
        assert recommended[kind + "_high_pressure_count"]["supporting_refs"] == entry["supporting_refs"]


def test_candidate_family_first_reads_issue_no_token_on_413_and_known_scope_rejects_before_archives(
    candidate_case, monkeypatch
):
    """R6-MIN-1b + R6-OD-23 + R6-OD-24：候选列表、工作区、身份、分析、采用记录与基准对照全部无票首读在 413 时零登记读票，
    临界精确字节预算下返回 200；候选工作区直接构造 AdmittedDecisionQuery 不二次重验 candidate_ref。
    A10：同一读法换候选或另一读法的有效票送进候选全家族、值班台对比和整轮决策读，查到永久对象后即 409 snapshot_stale，
    不读回执、受理归档、决策读模型、候选摘要与工件；同票翻页与无窗、显式同默认窗续读保留原票。"""
    from core.services.workbench.run import decision_source as decision_source_mod
    from web.public_token_registry import _EXTENSION_KEY
    from web.routes.workbench import run_candidates as run_candidates_route

    case = candidate_case
    run_ref, refs = compute_two_objectives(case)
    cand_ref, sibling_ref = refs[0], refs[1]
    bp_base = Blueprint("bu_baseline_r6", __name__)
    register_run_candidate_baseline_routes(bp_base)
    case.app.register_blueprint(bp_base)
    client, statements = traced_api(case)

    paths = (
        f"{BASE}/runs/{run_ref}/candidates",
        f"{BASE}/candidates/{cand_ref}",
        f"{BASE}/candidates/{cand_ref}/workspace",
        f"{BASE}/candidates/{cand_ref}/identity",
        f"{BASE}/candidates/{cand_ref}/analysis",
        f"{BASE}/candidates/{cand_ref}/adoptions",
        f"{BASE}/candidates/{cand_ref}/baseline",
    )
    for path in paths:
        baseline_resp = client.get(path)
        assert baseline_resp.status_code == 200, (path, baseline_resp.get_json())
        exact_len = len(baseline_resp.data)

        client.application.extensions.pop(_EXTENSION_KEY, None)
        with monkeypatch.context() as mp_over:
            mp_over.setattr(run_candidates_route, "MAX_RESPONSE_BYTES", exact_len - 1)
            over_resp = client.get(path)
        assert over_resp.status_code == 413, (path, over_resp.get_json())
        assert "workbench-read-v1" not in client.application.extensions.get(_EXTENSION_KEY, {}), path

        with monkeypatch.context() as mp_exact:
            mp_exact.setattr(run_candidates_route, "MAX_RESPONSE_BYTES", exact_len)
            ok_resp = client.get(path)
        assert ok_resp.status_code == 200 and len(ok_resp.data) == exact_len, path
        tokens = client.application.extensions[_EXTENSION_KEY]["workbench-read-v1"]["tokens"]
        assert len(tokens) == 1, path

    get_read_cache(client.application).clear()
    with monkeypatch.context() as mp_admit:
        mp_admit.setattr(
            decision_source_mod,
            "admit_decision_query",
            lambda *_a, **_kw: pytest.fail("候选工作区已通过 RunCandidateReadScope 校验，不应重调 admit_decision_query"),
        )
        ws_resp = client.get(f"{BASE}/candidates/{cand_ref}/workspace")
    assert ws_resp.status_code == 200
    ws_token = ws_resp.get_json()["meta"]["snapshot_ref"]

    sibling_base_token = client.get(f"{BASE}/candidates/{sibling_ref}/baseline").get_json()["meta"]["snapshot_ref"]
    for wrong_token in (ws_token, sibling_base_token):
        get_read_cache(client.application).clear()
        statements.clear()
        wrong_resp = client.get(
            f"{BASE}/candidates/{cand_ref}/baseline",
            query_string={"snapshot_ref": wrong_token},
        )
        assert wrong_resp.status_code == 409
        assert wrong_resp.get_json()["error"]["code"] == "snapshot_stale"
        assert not any("artifact_json" in s for s in statements)
        assert not any("WorkbenchRunCandidateTasks" in s for s in statements)

    get_read_cache(client.application).clear()
    base_resp = client.get(f"{BASE}/candidates/{cand_ref}/baseline")
    assert base_resp.status_code == 200

    heavy = ("result_json", "conditions_archive_json", "summary_json", "artifact_json", "header_json", "context_json",
             "WorkbenchRunCandidateTasks", "WorkbenchRunReceipts")

    def rejected_early(read, path, token, **query):
        get_read_cache(client.application).clear()
        statements.clear()
        resp = read.get(path, query_string={**query, "snapshot_ref": token})
        assert (resp.status_code, resp.get_json()["error"]["code"]) == (409, "snapshot_stale"), (path, resp.get_json())
        assert not any(name in sql for sql in statements for name in heavy), (path, statements)

    for suffix in ("", "/workspace", "/identity", "/analysis", "/adoptions", "/baseline"):
        sibling_token = client.get(f"{BASE}/candidates/{sibling_ref}{suffix}").get_json()["meta"]["snapshot_ref"]
        rejected_early(client, f"{BASE}/candidates/{cand_ref}{suffix}", sibling_token)
        if suffix not in ("", "/workspace"):
            rejected_early(client, f"{BASE}/candidates/{cand_ref}{suffix}", ws_token)
    rejected_early(client, f"{BASE}/candidates/{cand_ref}/export", sibling_base_token, format="csv")
    # 候选列表在运行头后核票，只绑定 size/status/sort/order：同票翻页保留原票，换每页数量即过期。
    catalog = f"{BASE}/runs/{run_ref}/candidates"
    page_token = client.get(catalog, query_string={"size": 1}).get_json()["meta"]["snapshot_ref"]
    second_page = client.get(catalog, query_string={"size": 1, "page": 2, "snapshot_ref": page_token})
    assert second_page.status_code == 200 and second_page.get_json()["meta"]["snapshot_ref"] == page_token
    rejected_early(client, catalog, page_token, size=2)
    # 整轮决策普通读、资源工作区与导出冷路径：显式选另一候选在运行版本探针后即拒，不装配决策来源。
    summary = client.get(f"{BASE}/runs/{run_ref}/decision/summary").get_json()
    other = next(ref for ref in refs if ref != summary["data"]["scope"]["selected_candidate_ref"])
    decision_base = f"{BASE}/runs/{run_ref}/decision"
    for suffix, query in (("/summary", {}), ("", {}), ("/resource-workspace", {}),
                          ("/export", {"format": "csv", "section": "overview"})):
        rejected_early(client, decision_base + suffix, summary["meta"]["snapshot_ref"], selected_candidate_ref=other, **query)
    rejected_early(client, decision_base + "/summary", ws_token)
    # 值班台对比：明示的批次与窗先验；无窗票与显式同默认窗续读都保留原票。
    traced = []

    def traced_connect(path):
        conn = dashboard_connect(path)
        conn.set_trace_callback(traced.append)
        return conn

    dashboard = dashboard_api(case, connect_factory=traced_connect)
    comparison = f"/api/workbench/v1/dashboard/candidates/{cand_ref}/comparison"
    default = dashboard.get(comparison).get_json()
    window = {key: default["data"]["time_scope"][key] for key in ("range_start", "range_end")}
    kept = dashboard.get(comparison, query_string={**window, "snapshot_ref": default["meta"]["snapshot_ref"]})
    assert kept.status_code == 200 and kept.get_json()["meta"]["snapshot_ref"] == default["meta"]["snapshot_ref"]
    sibling_cmp = dashboard.get(f"/api/workbench/v1/dashboard/candidates/{sibling_ref}/comparison").get_json()
    for token, query in ((default["meta"]["snapshot_ref"], {"batch_ref": case.ref("batch", "B1")}),
                         (default["meta"]["snapshot_ref"], {**window, "range_end": "2026-09-30T00:00:00"}),
                         (sibling_cmp["meta"]["snapshot_ref"], {})):
        traced.clear()
        resp = dashboard.get(comparison, query_string={**query, "snapshot_ref": token})
        assert (resp.status_code, resp.get_json()["error"]["code"]) == (409, "snapshot_stale"), query
        assert not any(name in sql for sql in traced for name in heavy), (query, traced)


def test_decision_export_continuation_reports_missing_run_first(candidate_case):
    """导出续读的早门先认运行：运行不存在先报 404（不先拿票核范围），存在则按票导出。"""
    run_ref, _ = compute_two_objectives(candidate_case)
    client = api(candidate_case)
    token = client.get(f"{BASE}/runs/{run_ref}/decision/summary").get_json()["meta"]["snapshot_ref"]
    query = {"format": "csv", "section": "overview", "snapshot_ref": token}
    missing = client.get(f"{BASE}/runs/{'e' * 48}/decision/export", query_string=query)
    assert (missing.status_code, missing.get_json()["error"]["code"]) == (404, "entity_not_found")
    exported = client.get(f"{BASE}/runs/{run_ref}/decision/export", query_string=query)
    assert exported.status_code == 200, exported.get_data(as_text=True)


def test_comparison_and_decision_export_project_after_their_read_snapshot_closes(candidate_case, monkeypatch):
    """候选对比与决策导出的读快照只做有界读取：读取步骤在快照事务里，资源与交期对比、总览、推荐、过程、资源与覆盖工序投影
    都在快照关闭之后。"""
    from core.services.workbench.run import candidate_comparison, decision_export

    case = candidate_case
    run_ref, candidate = run(case, "snapshot-scope", "B1")
    seen = set()

    def probe(module, name):
        original = vars(module)[name]

        def recorded(*args, **kwargs):
            seen.add((name, case.conn.in_transaction))
            return original(*args, **kwargs)

        monkeypatch.setattr(module, name, recorded)

    reads = {candidate_comparison: ("read_comparison",), decision_export: ("decision_export_items",)}
    projections = {
        candidate_comparison: ("resource_comparison", "candidate_tradeoffs"),
        decision_export: ("decision_overview", "recommendation_export_records", "process_export_records",
                          "resource_export_document", "coverage_operation_rows"),
    }
    for module, names in (*reads.items(), *projections.items()):
        for name in names:
            probe(module, name)
    read_candidate_comparison(case.conn, RunCandidateReadScope(
        candidate, "2026-09-09T00:00:00", "2026-09-26T00:00:00"), **FIRST_READ)
    decision_export.read_decision_export(case.conn, run_ref, "all", fmt="xlsx", **FIRST_READ)
    assert seen == {(name, True) for names in reads.values() for name in names} | {
        (name, False) for names in projections.values() for name in names}
