"""Real archived candidates keep comparison identity, scope and exports aligned."""

import csv
import io
import json
from contextlib import nullcontext
from copy import deepcopy
from datetime import date, datetime
from typing import Any, Dict

import pytest
from openpyxl import load_workbook

from core.models.workbench_terms import (
    ACTUAL_DELIVERY_COMPLETION_LABELS,
    BASELINE_KIND_LABELS,
    CANDIDATE_STATUS_LABELS,
    DECISION_DIRECTION_LABELS,
    DELIVERY_COMPLETION_STATE_LABELS,
    DELIVERY_RISK_LABELS,
    METRIC_SCOPE_LABELS,
    METRIC_SOURCE_LABELS,
    RECOMMENDATION_STATE_LABELS,
)
from core.services.workbench.facts.candidate_read_source import read_candidate_source
from core.services.workbench.facts.candidate_store import CandidateStore
from core.services.workbench.facts.decision_read_models import ALL_RESOURCE_METRIC_KEYS
from core.services.workbench.run.decision import CORE_COVERAGE, CORE_METRIC_KEYS
from core.services.workbench.run.decision_export import write_run_decision_export
from core.services.workbench.run.decision_queries import normalize_filters
from core.services.workbench.run.worker import WorkbenchRunWorker
from data.repositories.workbench_run_repo import WorkbenchRunRepository
from tests.workbench.dashboard_support import api as dashboard_api
from tests.workbench.decision_export_oracle_support import check_overview_export_rows
from tests.workbench.run_candidate_support import BASE, api, compute, compute_two_objectives
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
from tests.workbench.run_decision_support import FIRST_READ
from tests.workbench.test_material_stage_release import add_requirement
from web.routes.workbench.navigation_boot import WorkbenchNavigationInvalid, read_navigation


def decision(client, run_ref, **query):
    response = client.get(BASE + "/runs/" + run_ref + "/decision", query_string=query)
    assert response.status_code == 200, response.get_json()
    assert response.headers["Cache-Control"] == "no-store"
    return response.get_json()


def decision_summary(client, run_ref, **query):
    response = client.get(BASE + "/runs/" + run_ref + "/decision/summary", query_string=query)
    assert response.status_code == 200, response.get_json()
    assert response.headers["Cache-Control"] == "no-store"
    return response.get_json()


def _assert_summary_matches_full(summary, full):
    shared = ("run", "scope", "capture_ref", "catalog_complete", "metric_definitions", "selection_basis",
              "reference_attributions", "recommendation", "difference_summary", "resource_cohort", "replan_input")
    assert set(summary) == set(shared) | {"candidates", "baseline"}
    assert "completion_groups" not in full
    assert "selection_basis" not in summary["recommendation"]
    for key in shared:
        assert summary[key] == full[key], key
    assert len(summary["candidates"]) == len(full["candidates"])
    for core, complete in zip(summary["candidates"], full["candidates"]):
        assert "evaluations" not in core and "evaluations" in complete
        expected = {**{key: value for key, value in complete.items() if key != "evaluations"},
                    "metrics": {key: complete["metrics"][key] for key in CORE_METRIC_KEYS},
                    "deltas": {key: complete["deltas"][key] for key in CORE_METRIC_KEYS},
                    "coverage": {key: complete["coverage"][key] for key in CORE_COVERAGE}}
        assert core == expected
    baseline = full["baseline"]
    if baseline["state"] == "selection_required":
        metrics, coverage = {}, {"schedulable": baseline["coverage"]["schedulable"]}
    else:
        metrics = {key: baseline["metrics"][key] for key in CORE_METRIC_KEYS}
        coverage = {key: baseline["coverage"][key] for key in CORE_COVERAGE}
    assert summary["baseline"] == {**baseline, "metrics": metrics, "coverage": coverage}


def test_all_real_candidates_share_reference_and_preserve_saved_selection(candidate_case):
    case = candidate_case
    case.batch("B2", due_date="2026-09-09", priority="urgent")
    case.operation("B2", unit_hours=2)
    case.conn.commit()
    run_ref, refs = compute(case, case.settings("B1", "B2"))
    client, _ = api(case)
    initial = decision(client, run_ref)["data"]
    compared = decision(client, run_ref, reference_candidate_ref=refs[-1], selected_candidate_ref=refs[0])["data"]
    summary = decision_summary(client, run_ref, reference_candidate_ref=refs[-1], selected_candidate_ref=refs[0])["data"]
    _assert_summary_matches_full(summary, compared)
    recommended_ref = compared["recommendation"]["candidate_ref"]
    same_reference = decision(client, run_ref,
        reference_candidate_ref=recommended_ref, selected_candidate_ref=refs[0])["data"]
    _assert_summary_matches_full(decision_summary(client, run_ref,
        reference_candidate_ref=recommended_ref, selected_candidate_ref=refs[0])["data"], same_reference)
    assert {row["candidate_ref"] for row in compared["candidates"]} == set(refs)
    assert 1 <= len(compared["candidates"]) <= 3
    assert compared["scope"]["reference"]["candidate_ref"] == refs[-1]
    assert compared["scope"]["selected_candidate_ref"] == refs[0]
    assert compared["scope"]["batch_count"] == initial["scope"]["batch_count"] == 2
    assert compared["scope"]["operation_count"] == initial["scope"]["operation_count"] == 2
    assert not {"batch_refs", "operation_refs"}.intersection(compared["scope"])
    assert compared["selection_basis"] == initial["selection_basis"]
    assert compared["recommendation"]["candidate_ref"] == initial["recommendation"]["candidate_ref"]
    basis = compared["selection_basis"]
    assert basis["target_objectives"] == ["min_overdue", "min_tardiness", "min_changeover"]
    assert set(basis["objective_winners"]) == set(basis["target_objectives"])
    assert all(winner in refs for winner in basis["objective_winners"].values())
    assert basis["objective_winners"][basis["primary_objective"]] == basis["selected_candidate_ref"]
    for row in compared["candidates"]:
        assert "algorithm_baseline" not in row["selection_role"]
    for entry in basis["explanation"]["entries"]:
        assert set(entry) == {"key", "label", "text", "state", "unit", "selected_value", "source", "scope"}
        assert entry["selected_value"] is None or type(entry["selected_value"]) in (int, float)
    recommendation = compared["recommendation"]
    assert recommendation["recommendation_version"] == "decision-recommendation-v1"
    assert recommendation["recommendation_type"] == "complete"
    assert recommendation["viewed_candidate_ref"] == refs[0]
    assert recommendation["candidate_ref"] == basis["selected_candidate_ref"]
    comparison = recommendation["current_comparison"]
    assert comparison["candidate_ref"] == recommendation["candidate_ref"]
    assert comparison["viewed_candidate_ref"] == refs[0]
    assert comparison["reference"]["candidate_ref"] == refs[-1]
    assert comparison["state"] == "available"
    assert len(comparison["all_differences"]) == len(compared["metric_definitions"]) == 54
    assert len(comparison["benefits"]) <= 3 and len(comparison["costs"]) <= 3
    assert recommendation["axes"]["preflight"] == {"state": "not_checked", "source": "existing_adoption_preview"}
    saved_recommended = next(row for row in compared["candidates"] if row["candidate_ref"] == recommendation["candidate_ref"])
    definitions = {row["key"]: row for row in compared["metric_definitions"]}
    for item in comparison["all_differences"]:
        assert item["metric_version"] == definitions[item["metric_key"]]["metric_version"]
        assert len(item["sample_compared_batch_refs"]) <= 3 and len(item["supporting_refs"]) <= 3
        if item["metric_key"] not in ("overdue_count", "total_tardiness_hours"):
            expected = saved_recommended["deltas"][item["metric_key"]]
            fields = ("value", "reference_value", "selected_value", "state", "direction")
            assert {key: item[key] for key in fields} == {key: expected[key] for key in fields}
        for support in item["supporting_refs"]:
            assert support["candidate_ref"] == recommendation["candidate_ref"]
            target = (comparison["reference"]["candidate_ref"] if support.get("side", "selected") == "reference"
                      and compared["scope"]["comparison_mode"] == "candidates" else recommendation["candidate_ref"])
            assert support["drill"]["candidate_ref"] == target
            assert support["drill"]["run_ref"] == run_ref
            if support["kind"] in ("operation", "changeover"):
                assert "selected_candidate_ref" not in support["drill"]
                assert "comparison_tab" not in support["drill"] and "detail_query" not in support["drill"]
                if support["kind"] == "operation":
                    assert support["drill"]["operation_ref"] == support["ref"]
            else:
                assert support["drill"]["selected_candidate_ref"] == recommendation["candidate_ref"]
    reference = next(row for row in compared["candidates"] if row["candidate_ref"] == refs[-1])
    assert all(value["value"] == 0 for value in reference["deltas"].values() if value["state"] == "comparable")
    for row in compared["candidates"]:
        delta = row["deltas"]["makespan_hours"]
        assert delta["value"] == row["metrics"]["makespan_hours"]["value"] - reference["metrics"]["makespan_hours"]["value"]
        assert row["coverage"]["schedulable"]["missing_count"] == 0


def test_candidate_scope_and_window_errors_are_rejected_before_comparison(candidate_case):
    case = candidate_case
    first_ref, first_candidates = compute(case)
    accepted = case.accept(key="decision-second-run-0001")
    client, _ = api(case)
    pending = decision(client, accepted["run_ref"])["data"]
    pending_document = decision_summary(client, accepted["run_ref"])
    pending_summary = pending_document["data"]
    pending_snapshot = pending_document["meta"]["snapshot_ref"]
    _assert_summary_matches_full(pending_summary, pending)
    assert pending_summary["recommendation"]["state"] == "unavailable"
    assert pending_summary["baseline"]["state"] == "selection_required"
    assert pending_summary["baseline"]["metrics"] == {} and pending_summary["candidates"] == []
    explanation = pending_summary["selection_basis"]["explanation"]
    assert explanation["headline"] == "本次排产尚未保存推荐方案。"
    assert explanation["issues"] == []
    second = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    second_candidate = second["candidates"][0]["candidate_ref"]
    completed_path = BASE + "/runs/" + second["run_ref"] + "/decision"
    stale = client.get(completed_path, query_string={"snapshot_ref": pending_snapshot})
    assert stale.status_code == 409 and stale.get_json()["error"]["code"] == "snapshot_stale"
    refreshed = decision_summary(client, second["run_ref"])
    refreshed_snapshot = refreshed["meta"]["snapshot_ref"]
    full = decision(client, second["run_ref"], snapshot_ref=refreshed_snapshot)
    assert full["meta"]["snapshot_ref"] == refreshed_snapshot
    assert full["meta"]["as_of"] == refreshed["meta"]["as_of"]
    _assert_summary_matches_full(refreshed["data"], full["data"])
    path = BASE + "/runs/" + first_ref + "/decision"
    for query in ({"reference_candidate_ref": second_candidate}, {"selected_candidate_ref": second_candidate},
                  {"range_start": "2026-09-09T08:00:00"},
                  {"range_start": "2026-09-10T08:00:00", "range_end": "2026-09-09T08:00:00"}):
        for endpoint in (path, path + "/summary"):
            response = client.get(endpoint, query_string=query)
            assert response.status_code == 422, response.get_json()
            assert response.get_json()["ok"] is False
    valid = decision(client, first_ref, reference_candidate_ref=first_candidates[0],
                     range_start="2026-09-09T00:00:00", range_end="2026-09-12T00:00:00")["data"]
    assert valid["scope"]["range_start"] == "2026-09-09T00:00:00"
    assert valid["scope"]["range_end"] == "2026-09-12T00:00:00"


def _check_overview_words(data, rows):
    """方案总览的代号写页面同一格的词：候选状态、指标范围与来源、差值状态与变化方向（两侧都不适用写“本范围不适用”，其余没有差值写“完整差值待确认”）。"""
    definitions = {item["label"]: item for item in data["metric_definitions"]}
    candidates = {item["candidate_ref"]: item for item in data["candidates"]}
    for row in rows:
        candidate, definition = candidates[row["候选编号"]], definitions[row["指标"]]
        metric, delta = candidate["metrics"][definition["key"]], candidate["deltas"][definition["key"]]
        assert (row["搜索状态"], row["指标范围"], row["指标计算方式"], row["差值状态"], row["变化方向"]) == (
            CANDIDATE_STATUS_LABELS[candidate["status"]], METRIC_SCOPE_LABELS[metric["scope"]],
            METRIC_SOURCE_LABELS[definition["source"]], RECOMMENDATION_STATE_LABELS[delta["state"]],
            RECOMMENDATION_STATE_LABELS["not_applicable"] if delta["state"] == "not_applicable" else "完整差值待确认" if delta["value"] is None else DECISION_DIRECTION_LABELS[delta["direction"]])
    # 完整班表下正常跨午休/跨夜计划预约的双信号均为确定 False，所有指标均有完整差值。
    assert {"持平", "改善", "增加代价"} <= {row["变化方向"] for row in rows}


def test_overview_exports_require_the_screen_reference_snapshot(candidate_case):
    # Two real representatives keep the viewer and the screen reference distinct.
    run_ref, refs = compute_two_objectives(candidate_case)
    client, _ = api(candidate_case)

    document = decision(client, run_ref, reference_candidate_ref=refs[-1], selected_candidate_ref=refs[0])
    summary = decision_summary(client, run_ref, reference_candidate_ref=refs[-1], selected_candidate_ref=refs[0])
    data, snapshot = document["data"], summary["meta"]["snapshot_ref"]
    _assert_summary_matches_full(summary["data"], data)
    query = {"reference_candidate_ref": refs[-1], "selected_candidate_ref": refs[0], "snapshot_ref": snapshot}
    path = BASE + "/runs/" + run_ref + "/decision/export"
    count = len(data["candidates"]) * len(data["metric_definitions"])
    for fmt in ("csv", "xlsx"):
        response = client.get(path, query_string=dict(query, format=fmt, section="overview"))
        assert response.status_code == 200, response.get_data(as_text=True) if fmt == "csv" else response.status_code
        assert response.headers["X-Workbench-Run-Ref"] == run_ref
        assert response.headers["X-Workbench-Snapshot-Ref"] == snapshot
        assert int(response.headers["X-Workbench-Row-Count"]) == count
        if fmt == "csv":
            rows = list(csv.DictReader(io.StringIO(response.data.decode("utf-8-sig"))))
            assert len(rows) == count
            check_overview_export_rows(data, rows, fmt)
            _check_overview_words(data, rows)
            assert all(ref in response.data.decode("utf-8-sig") for ref in refs)
        else:
            book = load_workbook(io.BytesIO(response.data), read_only=True, data_only=True)
            try:
                assert book.sheetnames == ["方案总览", "指标计算方式", "比较范围"]
                sheet = book["方案总览"]
                headers = next(sheet.iter_rows(max_row=1, values_only=True))
                # Read-only rows stop at their last filled cell; read every row at the header width.
                rows = [dict(zip(headers, row)) for row in sheet.iter_rows(min_row=2, max_col=len(headers), values_only=True)]
                assert len(rows) == count
                check_overview_export_rows(data, rows, fmt)
            finally:
                book.close()
    from core.services.workbench.run.decision_export import read_decision_export

    exported_overview, _ = read_decision_export(
        candidate_case.conn, run_ref, "overview", **FIRST_READ, reference_candidate_ref=refs[-1], selected_candidate_ref=refs[0])
    boundaries = deepcopy(exported_overview)
    numeric_ref = "0" * 47 + "1"
    boundaries["candidates"][0].update(candidate_ref=numeric_ref, label="=1+1")
    boundaries["candidates"][1]["label"] = r"方案'甲\N"
    for fmt in ("csv", "xlsx"):
        download = write_run_decision_export(boundaries, document["meta"], fmt)
        if fmt == "csv":
            rows = list(csv.DictReader(io.StringIO(download.content.decode("utf-8-sig"))))
            assert rows[0]["候选编号"] == "'" + numeric_ref and rows[0]["候选名称"] == "'=1+1"
            assert rows[len(data["metric_definitions"])]["候选名称"] == r"方案'甲\N"
        else:
            book = load_workbook(io.BytesIO(download.content), read_only=True, data_only=False)
            try:
                rows = list(book["方案总览"].iter_rows())
                identity, label, number = rows[1][8], rows[1][9], rows[1][19]
                assert identity.value == numeric_ref and identity.data_type == "s"
                assert label.value == "=1+1" and label.data_type == "s"
                assert type(number.value) in (int, float) and number.data_type == "n"
                assert rows[1 + len(data["metric_definitions"])][9].value == r"方案'甲\N"
            finally:
                book.close()
    # 推荐说明的百分数差值与总览同一写法：比例乘 100 后按十位小数取整（本例占用率 0.11538461538461539 写 11.5384615385）。
    recommendation_csv = client.get(path, query_string=dict(query, format="csv", section="recommendation"))
    assert recommendation_csv.status_code == 200, recommendation_csv.get_data(as_text=True)
    percent_rows = {row["指标标识"]: row for row in csv.DictReader(io.StringIO(recommendation_csv.data.decode("utf-8-sig")))
                    if row["record_kind"] == "difference" and row["单位"] == "%"}
    percent_entries = [entry for entry in data["recommendation"]["current_comparison"]["all_differences"] if entry["unit"] == "%"]
    assert percent_entries and percent_rows.keys() == {entry["metric_key"] for entry in percent_entries}
    for entry in percent_entries:
        row = percent_rows[entry["metric_key"]]
        for field, key in (("基准值", "reference_value"), ("比较对象值", "selected_value"), ("差值", "value")):
            if entry[key] is None:
                assert row[field] == ""
            else:
                assert float(row[field]) == round(entry[key] * 100, 10), (entry["metric_key"], field)
    stale = client.get(path, query_string=dict(query, reference_candidate_ref=refs[0], format="csv"))
    assert stale.status_code == 409 and stale.get_json()["error"]["code"] == "snapshot_stale"


def test_stage_material_wait_has_complete_schedulable_scope_and_deferred_delivery(candidate_case):
    case = candidate_case
    second = case.operation(seq=2)
    add_requirement(case, second, [])
    run_ref, _ = compute(case, case.settings(material_strategy="stage"))
    client, _ = api(case)
    data = decision(client, run_ref)["data"]
    summary = decision_summary(client, run_ref)
    _assert_summary_matches_full(summary["data"], data)
    catalog = client.get(BASE + "/runs/" + run_ref + "/candidates").get_json()["data"]["candidates"]
    assert {row["candidate_ref"]: (row["status"], row["completeness"]) for row in catalog} == {
        row["candidate_ref"]: (row["status"], row["completeness"]) for row in data["candidates"]}
    for row in data["candidates"]:
        # 只有阶段待料、其余应排全齐：整份候选的工序没排齐，总览与目录同一个状态；本次应排范围仍完整。
        assert (row["status"], row["completeness"]) == ("partial", "partial")
        coverage = row["coverage"]
        assert coverage["schedulable"]["state"] == "complete"
        assert coverage["schedulable"]["scheduled_count"] == coverage["schedulable"]["expected_count"] == 1
        assert coverage["schedulable"]["missing_count"] == 0 and coverage["schedulable"]["deferred_count"] == 1
        assert coverage["delivery"]["state"] == "partial" and coverage["delivery"]["deferred_batch_count"] == 1
        assert row["metrics"]["unplanned_operation_count"]["value"] == 0
        assert row["metrics"]["deferred_operation_count"]["value"] == 1
    recommendation = data["recommendation"]
    assert recommendation["recommendation_type"] == "schedulable_scope"
    scope = recommendation["completion_scope"]
    assert scope["state"] == "partial" and scope["deferred_batch_count"] == 1
    assert scope["ordinary_incomplete_batch_count"] == scope["unplanned_operation_count"] == 0
    assert scope["deferred_operation_count"] == 1
    assert scope["remaining_work"]["operation_count"] == scope["remaining_work"]["deferred_operation_count"] == 1
    assert scope["drill"]["candidate_ref"] == recommendation["candidate_ref"]
    assert scope["drill"]["detail_query"]["work_scope"] == "remaining"
    overview = client.get(BASE + "/runs/" + run_ref + "/decision/export", query_string={
        "snapshot_ref": summary["meta"]["snapshot_ref"], "section": "overview", "format": "csv"})
    assert overview.status_code == 200, overview.get_data(as_text=True)
    assert {(row["搜索状态"], row["应排范围状态"]) for row in csv.DictReader(io.StringIO(overview.data.decode("utf-8-sig")))} == {
        ("工序未排齐", "完整")}
    path = BASE + "/runs/" + run_ref + "/decision/preparation"
    query = {"selected_candidate_ref": recommendation["candidate_ref"]}
    full = client.get(path, query_string=query).get_json()["data"]
    response = client.get(path, query_string=dict(query, work_scope="remaining"))
    assert response.status_code == 200, response.get_json()
    remaining = response.get_json()["data"]
    assert len(full["items"]) == 2 and remaining["page"]["total"] == len(remaining["items"]) == 1
    assert remaining["summary"] == full["summary"]
    row = remaining["items"][0]
    assert row["operation_ref"] == case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1", (str(second),),
    ).fetchone()[0]
    candidate_ref = recommendation["candidate_ref"]
    source = read_candidate_source(CandidateStore(case.conn), candidate_ref)
    stored = source.disposition[row["operation_ref"]]
    assert stored["status"] == "skipped" and {issue["code"] for issue in stored["issues"]} == {"material_not_ready"}
    workspace_response = client.get(BASE + "/candidates/" + candidate_ref)
    assert workspace_response.status_code == 200, workspace_response.get_json()
    unplanned = workspace_response.get_json()["data"]["unplanned_operations"]
    assert len(unplanned) == 1 and unplanned[0]["operation_ref"] == row["operation_ref"]
    assert unplanned[0]["status"] == "skipped" and unplanned[0]["reason"]["code"] == "input_operation_skipped"
    assert unplanned[0]["operation_effort"]["allocation_state"] == "deferred"
    assert unplanned[0]["reason"]["message"].startswith("缺料未安排")
    assert all(issue["message"] in unplanned[0]["reason"]["message"] for issue in stored["issues"])
    assert row["after"]["allocation_state"] == "deferred" and row["after"]["required_standard_hours"] is None
    assert row["after"]["standard"]["standard_total_hours"] == 0.75
    for allocation, count in (("deferred", 1), ("unplanned", 0), ("new_schedule", 0)):
        filtered = client.get(path, query_string=dict(query, work_scope="remaining", allocation_state=allocation,
                                                      batch_ref=case.ref("batch", "B1"), machine_ref=case.ref("machine", "M1")))
        assert filtered.status_code == 200, filtered.get_json()
        assert filtered.get_json()["data"]["page"]["total"] == len(filtered.get_json()["data"]["items"]) == count


def test_explicit_comparison_navigation_preserves_identity_and_complete_window():
    from werkzeug.datastructures import MultiDict

    context = {"run_ref": "a" * 48, "candidate_ref": "b" * 48, "reference_candidate_ref": "c" * 48,
               "comparison_mode": "candidates", "range_start": "2026-09-09T00:00:00", "range_end": "2026-09-12T00:00:00"}
    for view in ("analysis", "gantt"):
        navigation = {"version": 1, "view": view, "context": context}
        assert read_navigation(view, MultiDict({"nav": json.dumps(navigation)})) == navigation
    formal: Dict[str, Any] = {key: value for key, value in context.items() if key != "reference_candidate_ref"}
    formal.update(comparison_mode="admission_official", reference_view=True, plan_ref="d" * 48,
                  operation_ref="e" * 48, comparison_tab="differences")
    navigation = {"version": 1, "view": "gantt", "context": formal}
    assert read_navigation("gantt", MultiDict({"nav": json.dumps(navigation)})) == navigation
    resources = dict(formal, comparison_tab="resources", resource_view="full_candidate", resource_kind="operator", resource_ref="f" * 48)
    for view in ("analysis", "gantt"):
        navigation = {"version": 1, "view": view, "context": resources}
        assert read_navigation(view, MultiDict({"nav": json.dumps(navigation)})) == navigation
        for tab in ("preparation", "changeovers"):
            scoped = {"version": 1, "view": view, "context": dict(resources, comparison_tab=tab, resource_kind="machine")}
            assert read_navigation(view, MultiDict({"nav": json.dumps(scoped)})) == scoped
    # 多段实绩工序逐段定位：实占段序号跟着所选安排行，取值为非负整数。
    segment = dict(formal, selected_row_ref="1" * 48, selected_segment_index=1)
    for view in ("analysis", "gantt"):
        navigation = {"version": 1, "view": view, "context": segment}
        assert read_navigation(view, MultiDict({"nav": json.dumps(navigation)})) == navigation
    reading = dict(context, selected_batch_ref="1" * 48, range_start="2026-09-09T00:00:00.123456")
    for tab in ("delivery", "differences", "process", "metrics", "completion"):
        navigation = {"version": 1, "view": "analysis", "context": dict(reading, comparison_tab=tab)}
        assert read_navigation("analysis", MultiDict({"nav": json.dumps(navigation)})) == navigation
    mixed = dict(context, plan_ref="d" * 48)
    incomplete = {key: value for key, value in context.items() if key != "range_end"}
    for invalid in (mixed, incomplete, dict(formal, reference_candidate_ref="c" * 48),
                    {key: value for key, value in formal.items() if key != "plan_ref"},
                    {key: value for key, value in formal.items() if key != "candidate_ref"},
                    dict(formal, reference_view="true"), dict(formal, comparison_tab="invalid"),
                    # 页签白名单与前端实际页签一致；已不存在的旧页签按无效导航拒绝。
                    dict(formal, comparison_tab="overview"), dict(formal, comparison_tab="batches"),
                    dict(formal, comparison_tab="operations"),
                    # 白名单外的键整体拒绝，不按旧字段逐个适配。
                    dict(formal, unsupported_key="x"), dict(formal, operation_ref="invalid"), dict(reading, selected_batch_ref="invalid"),
                    dict(resources, resource_view="invalid"), dict(resources, resource_kind="invalid"), dict(resources, resource_ref="invalid"),
                    dict(formal, selected_segment_index=0), dict(segment, selected_segment_index=-1),
                    dict(segment, selected_segment_index=True), dict(segment, selected_segment_index=1.0),
                    dict(segment, selected_segment_index="1")):
        with pytest.raises(WorkbenchNavigationInvalid):
            read_navigation("analysis", MultiDict({"nav": json.dumps({"version": 1, "view": "analysis", "context": invalid})}))
    history_state = {"query": {"timeline": "official", "comparison": "same_conditions", "reference_run_ref": "a" * 48,
        "metric_keys": ["overdue_count", "makespan_hours"], "date_from": "2026-09-09", "date_to": "2026-09-12",
        "range_start": "2026-09-09T08:00:00.123456", "range_end": "2026-09-12T16:00:00.654321",
        "resource_window_days": 3, "state": "committed", "sort": "occurred_at", "order": "asc", "page": 2, "size": 50,
        "condition_page": 2, "condition_size": 50, "selected_entry_ref": "adoption:" + "9" * 32},
        "selected_entry_ref": "adoption:" + "9" * 32, "reference_entry_ref": "run:" + "a" * 48,
        "metric_key": "makespan_hours", "detail_queries": {"conditions": {"state": "different", "family": "calendar"}}}
    target = {"source": "run_history", "history_topic": "decision_history", "decision_history_context": history_state,
              "history_query": {"state": "complete", "page": 3, "size": 50}}
    for view in ("analysis", "gantt"):
        navigation = {"version": 1, "view": view, "context": target}
        assert read_navigation(view, MultiDict({"nav": json.dumps(navigation)})) == navigation
    # 返回上下文只有 return_to 一种：历史走势页状态整份作为返回链接；旧返回键按不支持的定位拒绝（400）。
    for view, source in (("analysis", context), ("gantt", {"plan_ref": "d" * 48}),
                         ("run", {"run_ref": "a" * 48}), ("trial", {"scenario_ref": "b" * 48})):
        navigation = {"version": 1, "view": view, "context": dict(source, return_to={"view": "analysis", "context": target})}
        assert read_navigation(view, MultiDict({"nav": json.dumps(navigation)})) == navigation
        legacy = {"version": 1, "view": view, "context": dict(source, return_decision_history_context=history_state)}
        with pytest.raises(WorkbenchNavigationInvalid):
            read_navigation(view, MultiDict({"nav": json.dumps(legacy)}))
    for patch in ({"timeline": "invalid"}, {"comparison": "invalid"}, {"reference_run_ref": "invalid"},
                  {"metric_keys": ["overdue_count", "overdue_count"]}, {"range_end": None}, {"state": "invalid"},
                  {"sort": "invalid"}, {"order": "invalid"}, {"page": 0}, {"size": 25},
                  {"page": "2"}, {"size": "20"}, {"condition_page": "2"}, {"condition_size": "20"},
                  {"resource_window_days": "7"}):
        invalid_state = dict(history_state, query=dict(history_state["query"], **patch))
        invalid = dict(target, decision_history_context=invalid_state)
        with pytest.raises(WorkbenchNavigationInvalid):
            read_navigation("analysis", MultiDict({"nav": json.dumps({"version": 1, "view": "analysis", "context": invalid})}))
    for patch in ({"selected_entry_ref": "invalid"}, {"reference_entry_ref": "invalid"},
                  {"metric_key": "elapsed_seconds"}, {"detail_queries": []}):
        invalid = dict(target, decision_history_context=dict(history_state, **patch))
        with pytest.raises(WorkbenchNavigationInvalid):
            read_navigation("analysis", MultiDict({"nav": json.dumps({"version": 1, "view": "analysis", "context": invalid})}))


def test_explicit_navigation_return_to_admits_target_restore_state():
    from werkzeug.datastructures import MultiDict

    def read(view, context):
        navigation = {"version": 1, "view": view, "context": context}
        assert read_navigation(view, MultiDict({"nav": json.dumps(navigation)})) == navigation

    def rejected(view, context):
        with pytest.raises(WorkbenchNavigationInvalid):
            read_navigation(view, MultiDict({"nav": json.dumps({"version": 1, "view": view, "context": context})}))

    plan = {"plan_ref": "d" * 48}
    # 嵌套 context 按目标页可恢复状态准入：值班台不接受地址定位，但它记住的页面状态可以作为返回链接。
    dashboard = {"view": "dashboard", "context": {"scope": {"category": "all"}, "tab": "records", "item_ref": "e" * 48, "history_page": 2}}
    read("gantt", dict(plan, return_to=dashboard))
    rejected("dashboard", {"return_to": {"view": "gantt", "context": plan}})
    # 不带 context 的返回链接原样保留，表示回去恢复目标页自己记住的状态，不补成 {}。
    read("batches", {"focus": "gaps", "batchIds": ["B1"], "return_to": {"view": "run"}})
    # 返回链可以多层：候选甘特 → 方案对比 → 排产记录列表，每一层按各自目标页准入。
    catalog = {"source": "run_history", "history_topic": "run_catalog", "history_query": {"state": "complete", "page": 2}}
    comparison = {"run_ref": "a" * 48, "candidate_ref": "b" * 48, "comparison_tab": "resources", "detail_queries": {},
                  "return_to": {"view": "analysis", "context": catalog}}
    read("gantt", {"run_ref": "a" * 48, "candidate_ref": "b" * 48, "return_to": {"view": "analysis", "context": comparison}})
    # 返回链里的候选甘特状态同样只在带着所选安排行时记住实占段序号。
    segment_gantt = {"run_ref": "a" * 48, "candidate_ref": "b" * 48, "selected_row_ref": "c" * 48, "selected_segment_index": 2}
    read("gantt", dict(segment_gantt, return_to={"view": "analysis", "context": comparison}))
    read("gantt", dict(plan, return_to={"view": "gantt", "context": segment_gantt}))
    rejected("gantt", dict(plan, return_to={"view": "gantt", "context": {
        key: value for key, value in segment_gantt.items() if key != "selected_row_ref"}}))
    for back in ({"view": "analysis", "context": dict(catalog, unknown_key=1)},
                 {"view": "analysis", "context": dict(comparison, return_decision_context=catalog)},
                 {"view": "analysis", "context": dict(comparison, return_to={"view": "analysis", "context": dict(catalog, return_history_context={})})},
                 {"view": "missing", "context": {}}, {"view": "analysis", "context": []}, {"context": catalog},
                 {"view": "analysis", "context": catalog, "label": "返回"},
                 # 目标页状态里的互斥同样生效：恢复浏览位置不能再带单条定位。
                 {"view": "process", "context": {"source": "production", "kind": "part", "read_view": {}, "entity_ref": "c" * 48}},
                 {"view": "analysis", "context": {"plan_ref": "d" * 48, "selected_task_side": "before"}}):
        rejected("gantt", dict(plan, return_to=back))

    # R4-MIN-3：内层 return_to（任意深度）与顶层共用同一领域值校验，禁止嵌套绕过字符串整数、显式 null 或空串指标。
    valid_hist = {
        "source": "run_history",
        "history_topic": "decision_history",
        "decision_history_context": {
            "query": {
                "date_from": None, "date_to": None, "range_start": None, "range_end": None,
                "reference_run_ref": None, "selected_entry_ref": None, "snapshot_ref": None,
            },
            "metric_key": None,
        },
    }
    read("gantt", dict(plan, return_to={"view": "analysis", "context": valid_hist}))
    read(
        "gantt",
        dict(
            plan,
            return_to={
                "view": "run",
                "context": {
                    "batch_refs": ["a" * 48],
                    "start_date": "2026-09-09",
                    "end_date": "2026-09-15",
                    "ready_check": True,
                    "material_strategy": "strict",
                    "missing_resource_policy": "auto_assign",
                    "completed_policy": "preserve_actuals",
                    "hold_window": None,
                    "return_to": {"view": "analysis", "context": valid_hist},
                },
            },
        ),
    )
    for bad_query in (
        {"page": "2"},
        {"size": "20"},
        {"condition_page": "2"},
        {"condition_size": "20"},
        {"resource_window_days": "7"},
        *(
            {field_name: None}
            for field_name in (
                "page", "size", "condition_page", "condition_size", "resource_window_days",
                "metric_keys", "timeline", "comparison", "state", "sort", "order",
            )
        ),
    ):
        nested_bad_hist = {
            "source": "run_history",
            "history_topic": "decision_history",
            "decision_history_context": {"query": bad_query},
        }
        rejected("gantt", dict(plan, return_to={"view": "analysis", "context": nested_bad_hist}))
        rejected(
            "trial",
            {
                "scenario_ref": "c" * 48,
                "return_to": {
                    "view": "gantt",
                    "context": dict(plan, return_to={"view": "analysis", "context": nested_bad_hist}),
                },
            },
        )
    rejected(
        "gantt",
        dict(
            plan,
            return_to={
                "view": "analysis",
                "context": {
                    "source": "run_history",
                    "history_topic": "decision_history",
                    "decision_history_context": {"query": {}, "metric_key": ""},
                },
            },
        ),
    )
    for bad_nested in (
        {"view": "analysis", "context": {"source": "run_history", "history_topic": "run_catalog", "history_query": {"page": "2"}}},
        {"view": "analysis", "context": {"source": "run_history", "history_topic": "run_catalog", "history_query": {"page": None}}},
        {"view": "analysis", "context": {"plan_ref": "d" * 48, "gantt_mode": "supplier"}},
        {"view": "analysis", "context": {"plan_ref": "d" * 48, "projection_page": "1"}},
        {"view": "analysis", "context": {"follow_latest": False}},
        {"view": "analysis", "context": {"follow_latest": 1}},
        {"view": "analysis", "context": {"follow_latest": "true"}},
        {"view": "analysis", "context": {"follow_latest": True, "plan_ref": "d" * 48}},
        {"view": "analysis", "context": {"follow_latest": True, "selected_task_ref": "a" * 48}},
        {"view": "analysis", "context": {"follow_latest": True, "resource_kind": "machine", "resource_ref": "a" * 48, "selected_task_ref": "b" * 48}},
        {"view": "run", "context": {"start_date": "2026-09-15", "end_date": "2026-09-09"}},
        {"view": "run", "context": {"entity_ref": "bad-ref"}},
        {"view": "process", "context": {"source": "production", "kind": "part", "entity_ref": "bad-ref"}},
        {"view": "batches", "context": {"read_view": {"scope": {"page": "2"}}}},
        {"view": "reports", "context": {"table": {"page": "2"}}},
        {"view": "trial", "context": {"kind": "scenario", "draft_ref": "c" * 48}},
        {"view": "dashboard", "context": {"history_page": "2"}},
        {"view": "calib", "context": {"table": {"page": "2"}}},
        {"view": "system", "context": {"page_size": 99}},
        {"view": "basedata", "context": {"domain": "part", "entity_ref": "bad-ref"}},
        {"view": "field", "context": {"table": {"page": "2"}}},
        {"view": "field", "context": {"scope": {"unknown_key": 1}}},
        {"view": "fieldgantt", "context": {"scope": {"range_start": "2026-09-09T08:00:00", "range_end": None}}},
        {"view": "fieldgantt", "context": {"scope": {"plan_finish_date_from": "2026-09-10", "plan_finish_date_to": "2026-09-09"}}},
        {"view": "fieldgantt", "context": {"scope": {"resource_type": "machine"}}},
        {"view": "fieldgantt", "context": {"scope": {"batch_ids": ["B1", "B1"]}}},
        {"view": "fieldgantt", "context": {"scope": {"task_ref": "e" * 48}}},
        {"view": "fieldgantt", "context": {"task_ref": "e" * 48}},
        {"view": "fieldgantt", "context": {"plan_ref": "d" * 48, "scope": {"plan_ref": "d" * 48, "baseline_ref": "e" * 48}}},
        {"view": "fieldgantt", "context": {"actual_view": {"late_filter": "invalid"}}},
        {"view": "fieldgantt", "context": {"actual_view": {"local_query": "", "late_filter": "all", "selected_task_ref": None}}},
        {"view": "fieldgantt", "context": {"actual_view": {
            "view": {"mode": "machine", "query": "", "late": "all",
                     "collapsed": {}, "onlySelected": False, "details": False, "chain": False},
            "zoom": 1,
            "position": {"top": 0, "windowSpan": 0, "centerAt": 1000},
        }}},
        # 查看状态不存所选工序与报工（它们是顶层 entry 键 task_ref / report_ref）。
        {"view": "fieldgantt", "context": {"actual_view": {
            "view": {"mode": "machine", "query": "", "selected": None, "report": None, "late": "all",
                     "collapsed": {}, "onlySelected": False, "details": False, "chain": False},
            "zoom": 1,
            "position": {"top": 0, "windowSpan": 3600000, "centerAt": 1000},
        }}},
    ):
        rejected("gantt", dict(plan, return_to=bad_nested))

    for late_value in ("finishLate", "forecastLate"):
        valid_fieldgantt_return = {
            "view": "fieldgantt",
            "context": {
                "plan_ref": "d" * 48,
                "task_ref": "e" * 48,
                "scope": {"plan_ref": "d" * 48, "source": "production", "query": "B1", "baseline_ref": "d" * 48},
                "actual_view": {
                    "view": {
                        "mode": "machine",
                        "query": "B1",
                        "late": late_value,
                        "collapsed": {"unbound": True},
                        "onlySelected": False,
                        "details": True,
                        "chain": False,
                    },
                    "zoom": 2.5,
                    "position": {"top": 48, "windowSpan": 3600000, "centerAt": 1789000000000},
                },
            },
        }
        round_trip_nav = {"version": 1, "view": "gantt", "context": dict(plan, return_to=valid_fieldgantt_return)}
        assert read_navigation("gantt", MultiDict({"nav": json.dumps(round_trip_nav)})) == round_trip_nav
    for follow_scope in (
        {"source": "production", "query": ""},
        {"range_start": "2026-09-09T08:00:00", "range_end": "2026-09-10T08:00:00"},
        {"plan_finish_date_from": "2026-09-09", "plan_finish_date_to": "2026-09-10"},
        {"batch_ids": []},
        {"batch_ids": ["B1"], "resource_type": "machine", "resource_ref": "c" * 48, "query": "B1"},
    ):
        unscoped_fieldgantt_nav = {
            "version": 1,
            "view": "gantt",
            "context": dict(plan, return_to={"view": "fieldgantt", "context": {"scope": follow_scope}}),
        }
        assert read_navigation("gantt", MultiDict({"nav": json.dumps(unscoped_fieldgantt_nav)})) == unscoped_fieldgantt_nav

    read("gantt", dict(plan, return_to={"view": "analysis", "context": {"follow_latest": True}}))
    read("gantt", dict(plan, return_to={"view": "analysis", "context": {"follow_latest": True, "return_to": dashboard}}))

    incomplete_msg = "页面地址里的定位内容不完整或有不支持的项，页面没有打开，也没有丢掉任何条件。请从侧栏重新进入。"
    for top_view, top_only_restore in (
        ("run", {"start_date": "bad"}),
        ("process", {"source": "production", "kind": "part", "read_view": {}}),
        ("process", {"source": "production", "kind": "part", "read_view": {"scope": 123, "selected_refs": [], "entity_ref": None}}),
        ("batches", {"read_view": {"scope": {"page": "2"}}}),
        ("batches", {"batch_ref": "bad-ref"}),
        ("reports", {"scope": {"plan_ref": "d" * 48}, "table": {"page": "2"}}),
        ("reports", {"scope": None}),
        ("trial", {"kind": "scenario", "draft_ref": "c" * 48}),
        ("analysis", {"run_ref": "a" * 48, "candidate_ref": "b" * 48, "query": 123}),
        ("analysis", {"follow_latest": True}),
        ("gantt", {"plan_ref": "d" * 48, "projection_page": "1"}),
        ("analysis", {"source": "run_history", "history_topic": "run_catalog", "history_query": {"page": "2"}}),
    ):
        with pytest.raises(WorkbenchNavigationInvalid) as top_rejected:
            read_navigation(top_view, MultiDict({"nav": json.dumps({"version": 1, "view": top_view, "context": top_only_restore})}))
        assert str(top_rejected.value) == incomplete_msg


def test_outsourcing_view_and_batch_create_part_navigation_restore_contract():
    from werkzeug.datastructures import MultiDict

    def nav(view, context):
        return MultiDict({"nav": json.dumps({"version": 1, "view": view, "context": context})})

    def read(view, context):
        assert read_navigation(view, nav(view, context)) == {"version": 1, "view": view, "context": context}

    def rejected(view, context, message=None):
        with pytest.raises(WorkbenchNavigationInvalid) as error:
            read_navigation(view, nav(view, context))
        if message is not None:
            assert str(error.value) == message

    from web.routes.workbench.navigation_metadata import navigation_groups

    # 侧栏“现场”组有独立的“外协收发”入口。
    field_group = next(group for group in navigation_groups() if group["title"] == "现场")
    assert {"id": "outsourcing", "label": "外协收发", "icon": "truck"} in field_group["items"]
    plan = {"plan_ref": "d" * 48}
    dashboard = {"view": "dashboard", "context": {"scope": {"category": "external"}, "tab": "items", "item_ref": "e" * 48}}
    # 外协收发：定位登记带 outsourcing_ref，回值班台条目带 return_to；不接受地址定位，只能作为页面记忆或返回链。
    read("gantt", dict(plan, return_to={"view": "outsourcing", "context": {"outsourcing_ref": "a" * 48, "return_to": dashboard}}))
    read("gantt", dict(plan, return_to={"view": "outsourcing", "context": {}}))
    rejected("gantt", dict(plan, return_to={"view": "outsourcing", "context": {"outsourcing_ref": "bad-ref"}}))
    rejected("gantt", dict(plan, return_to={"view": "outsourcing", "context": {"item_ref": "e" * 48}}))
    rejected("outsourcing", {"outsourcing_ref": "a" * 48},
             "这个页面还不支持用网址定位，页面没有打开，也没有丢掉传入的条件。请从侧栏重新进入。")
    # 用零件新建批次：create_part_ref 只作页面状态，与打开批次、恢复查看互斥；地址不能直接带它。
    read("gantt", dict(plan, return_to={"view": "batches", "context": {"create_part_ref": "c" * 48}}))
    for bad in ({"create_part_ref": "bad-ref"}, {"create_part_ref": "c" * 48, "entity_ref": "b" * 48},
                {"create_part_ref": "c" * 48, "batch_ref": "b" * 48},
                {"create_part_ref": "c" * 48, "read_view": {"scope": {}, "selected_refs": [], "entity_ref": None}}):
        rejected("gantt", dict(plan, return_to={"view": "batches", "context": bad}))
    rejected("batches", {"create_part_ref": "c" * 48})


def test_report_navigation_scope_admits_request_keys_and_rejects_derived_finish_days():
    from werkzeug.datastructures import MultiDict

    scope = {"kind": "execution_analysis", "source": "production",
             "plan_finish_date_from": "2026-09-09", "plan_finish_date_to": "2026-09-12", "batch_ref": "e" * 48,
             "resource_type": "machine", "resource_ref": "f" * 48, "query": "A", "focus": "unreported"}
    for view in ("reports", "review"):
        navigation = {"version": 1, "view": view, "context": {"scope": scope}}
        assert read_navigation(view, MultiDict({"nav": json.dumps(navigation)})) == navigation
        # 计划完工起止日是准入时派生的字段，不是地址可带的范围键：在白名单这一层按不支持的项拒绝。
        derived = {"version": 1, "view": view, "context": {"scope": dict(scope, finish_days=["2026-09-09", "2026-09-12"])}}
        with pytest.raises(WorkbenchNavigationInvalid) as rejected:
            read_navigation(view, MultiDict({"nav": json.dumps(derived)}))
        assert str(rejected.value) == "页面地址里的定位内容不完整或有不支持的项，页面没有打开，也没有丢掉任何条件。请从侧栏重新进入。"
        # 报表与复盘只读当前正式计划：地址里的计划版本同样按不支持的项明确拒绝，不悄悄丢掉。
        pinned = {"version": 1, "view": view, "context": {"scope": dict(scope, plan_ref="d" * 48)}}
        with pytest.raises(WorkbenchNavigationInvalid) as rejected:
            read_navigation(view, MultiDict({"nav": json.dumps(pinned)}))
        assert str(rejected.value) == "页面地址里的定位内容不完整或有不支持的项，页面没有打开，也没有丢掉任何条件。请从侧栏重新进入。"
    # 不带计划版本的报表与复盘冷链接跟随最新正式计划（后端 plan_ref=None 即读最新正式版），照常打开。
    for view, context in (("reports", {"scope": {"source": "production", "query": "A"}, "topic": "records"}),
                          ("reports", {"catalogOpen": True}), ("review", {"scope": {"focus": "unreported"}})):
        navigation = {"version": 1, "view": view, "context": context}
        assert read_navigation(view, MultiDict({"nav": json.dumps(navigation)})) == navigation


def test_pinned_plan_navigation_admits_plan_pinned_only_as_true_with_its_plan_ref():
    from werkzeug.datastructures import MultiDict

    # 经计划甘特的返回链准入：现场记录与计划中心的 plan_pinned 是用户在页内主动固定版本的标记，只能是 true、跟着具体 plan_ref；
    # 现场实际甘特没有页内固定版本的操作，不收这个键。
    def nav(target):
        context = {"plan_ref": "d" * 48, "return_to": target}
        return MultiDict({"nav": json.dumps({"version": 1, "view": "gantt", "context": context})})

    for view in ("field", "analysis", "gantt", "delay"):
        pinned = {"view": view, "context": {"plan_ref": "a" * 48, "plan_pinned": True}}
        assert read_navigation("gantt", nav(pinned))["context"]["return_to"] == pinned
        for bad in ({"plan_ref": "a" * 48, "plan_pinned": False}, {"plan_ref": "a" * 48, "plan_pinned": 1},
                    {"plan_pinned": True}, {"plan_ref": None, "plan_pinned": True}):
            with pytest.raises(WorkbenchNavigationInvalid):
                read_navigation("gantt", nav({"view": view, "context": bad}))
    with pytest.raises(WorkbenchNavigationInvalid):
        read_navigation("gantt", nav({"view": "analysis", "context": {"follow_latest": True, "plan_pinned": True}}))
    with pytest.raises(WorkbenchNavigationInvalid):
        read_navigation("gantt", nav({"view": "fieldgantt", "context": {"plan_ref": "a" * 48, "plan_pinned": True}}))


def test_unsaved_recommendation_does_not_invent_missing_saved_selection_evidence():
    from core.services.workbench.facts.decision_selection import selection_basis

    # 排队、计算中、失败的运行没有候选，也没有保存推荐。
    basis = selection_basis(None, [])
    assert basis["selected_candidate_ref"] is None and basis["evidence_state"] == "unavailable"
    assert basis["explanation"]["headline"] == "本次排产尚未保存推荐方案。"
    assert basis["explanation"]["issues"] == []


def test_decision_queries_preparation_pagination_and_recommendation_export_truth(candidate_case):
    from core.infrastructure.transaction import TransactionManager
    from core.models.workbench_batch_material import normalize_material_changes
    from core.services.workbench.batch.facts import BatchFacts
    from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
    from core.services.workbench.batch.scope import BatchFactScope
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from core.shared.strict_parse import JS_SAFE_INT_MAX

    case = candidate_case
    case.conn.execute("UPDATE Batches SET quantity=1,due_date='2026-09-09' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET seq=2, unit_hours=2 WHERE id=?", (case.op_id,))
    case.operation("B1", seq=100, unit_hours=2)

    case.batch("B2", quantity=1, due_date="2026-09-10")
    op_b2_1 = case.operation("B2", seq=5, unit_hours=1)
    op_b2_2 = case.operation("B2", seq=20, unit_hours=1)
    op_b2_3 = case.operation("B2", seq=JS_SAFE_INT_MAX, unit_hours=1)
    b2_material_rows = []
    for idx, deferred_op in enumerate((op_b2_1, op_b2_2, op_b2_3), start=1):
        mat_code = f"MAT_B2_{idx}"
        case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES (?,?,'件')", (mat_code, mat_code))
        op_ref = case.conn.execute(
            "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1",
            (str(deferred_op),),
        ).fetchone()[0]
        b2_material_rows.append(
            {
                "row_key": None,
                "material_ref": case.ref("material", mat_code),
                "required_quantity": 2,
                "available_quantity": 0,
                "operation_ref": op_ref,
                "arrivals": [],
            }
        )
    case.conn.commit()
    with TransactionManager(case.conn).transaction():
        batch_ref = case.ref("batch", "B2")
        scope = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat()), command=True, mode="single_instance", target_ref=batch_ref)
        WorkbenchBatchMaterialService(case.conn).apply_normalized(
            scope,
            batch_ref,
            normalize_material_changes({"removed_keys": [], "rows": b2_material_rows}),
        )

    case.batch("B3", quantity=1, due_date="2026-09-10")
    case.operation("B3", seq=10, unit_hours=6)

    case.config(dispatch_mode="batch_order", sort_strategy="due_date_first")
    accepted = case.accept(settings=case.settings("B1", "B2", "B3", end_date="2026-09-09", material_strategy="stage"))
    run_ref = accepted["run_ref"]
    executed = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(run_ref, admit_claim=nullcontext(True))
    cand_ref = executed["candidates"][0]["candidate_ref"]
    client, _ = api(case)

    expected_asc = [2, 5, 10, 20, 100, JS_SAFE_INT_MAX]
    expected_desc = [JS_SAFE_INT_MAX, 100, 20, 10, 5, 2]
    for endpoint in ("operations", "preparation"):
        asc_resp = client.get(
            f"{BASE}/runs/{run_ref}/decision/{endpoint}",
            query_string={"selected_candidate_ref": cand_ref, "sort": "sequence", "order": "asc"},
        )
        assert asc_resp.status_code == 200, asc_resp.get_json()
        assert [row["sequence"] for row in asc_resp.get_json()["data"]["items"]] == expected_asc

        desc_resp = client.get(
            f"{BASE}/runs/{run_ref}/decision/{endpoint}",
            query_string={"selected_candidate_ref": cand_ref, "sort": "sequence", "order": "desc"},
        )
        assert desc_resp.status_code == 200, desc_resp.get_json()
        assert [row["sequence"] for row in desc_resp.get_json()["data"]["items"]] == expected_desc

    summary_doc = decision_summary(
        client, run_ref, selected_candidate_ref=cand_ref, comparison_mode="admission_official"
    )
    export_resp = client.get(
        f"{BASE}/runs/{run_ref}/decision/export",
        query_string={
            "selected_candidate_ref": cand_ref,
            "comparison_mode": "admission_official",
            "snapshot_ref": summary_doc["meta"]["snapshot_ref"],
            "section": "recommendation",
            "format": "csv",
        },
    )
    assert export_resp.status_code == 200, export_resp.get_data(as_text=True)
    csv_rows = list(csv.DictReader(io.StringIO(export_resp.data.decode("utf-8-sig"))))
    completion_rows = [row for row in csv_rows if row["record_kind"] == "completion_set"]
    cand_categories = {
        row["批次编号"]: row["安排分类"] for row in completion_rows if row["安排来源类型"] == BASELINE_KIND_LABELS["candidate"]
    }
    ref_categories = {
        row["批次编号"]: row["安排分类"] for row in completion_rows
        if row["安排来源类型"] == BASELINE_KIND_LABELS["admission_official"]
    }
    assert cand_categories == {batch: DELIVERY_COMPLETION_STATE_LABELS[state]
                               for batch, state in (("B1", "complete"), ("B2", "deferred"), ("B3", "incomplete"))}
    # 排产时没有正式计划，比较基准这一侧没有保存的安排：来源可用写“否”，三批都写“比较基准缺失”，不当成工序安排待确认。
    assert ref_categories == dict.fromkeys(("B1", "B2", "B3"), "比较基准缺失")
    assert {row["来源可用"] for row in completion_rows if row["安排来源类型"] == BASELINE_KIND_LABELS["admission_official"]} == {"否"}
    # 交付状态同样写“比较基准缺失”（页面 BatchDelivery 缺基准整块写这句）。
    assert {row["交付状态"] for row in completion_rows
            if row["安排来源类型"] == BASELINE_KIND_LABELS["admission_official"]} == {"比较基准缺失"}
    # 这一侧只写知道的缺项：没有正式计划，加上三批真实没填的零件名；不推断“尚有工序未安排”“工序因缺料暂未安排”。
    unbased_issues = "排产时没有正式计划可供对比；图号或零件名称未填写"
    assert {row["安排缺少资料"] for row in completion_rows
            if row["安排来源类型"] == BASELINE_KIND_LABELS["admission_official"]} == {unbased_issues}
    # 批次影响的同一侧同一个词；所选一侧仍按各批自己的工序安排与交付风险写。
    batches_doc = client.get(
        f"{BASE}/runs/{run_ref}/decision/batches",
        query_string={"selected_candidate_ref": cand_ref, "comparison_mode": "admission_official"},
    ).get_json()
    selected_risks = {row["batch_id"]: DELIVERY_RISK_LABELS[row["after"]["risk"]] for row in batches_doc["data"]["items"]}
    batch_export = client.get(
        f"{BASE}/runs/{run_ref}/decision/export",
        query_string={"selected_candidate_ref": cand_ref, "comparison_mode": "admission_official",
                      "snapshot_ref": batches_doc["meta"]["snapshot_ref"], "section": "batches", "format": "csv"},
    )
    assert batch_export.status_code == 200, batch_export.get_data(as_text=True)
    batch_rows = list(csv.DictReader(io.StringIO(batch_export.data.decode("utf-8-sig"))))
    batch_sides = {row["批次编号"]: (row["基准工序安排"], row["所选工序安排"], row["基准交付状态"], row["所选交付状态"])
                   for row in batch_rows}
    assert batch_sides == {batch: ("比较基准缺失", category, "比较基准缺失", selected_risks[batch])
                           for batch, category in cand_categories.items()}
    assert {row["基准缺项"] for row in batch_rows} == {unbased_issues}

    ops_path = f"{BASE}/runs/{run_ref}/decision/operations"
    for bad_query in (
        {"page": "0"},
        {"page": "01"},
        {"page": "１"},
        {"page": "-1"},
        {"page": str(1 << 53)},
        {"page": "9" * 6000},
        {"size": "7"},
        {"size": "020"},
        {"size": "２０"},
        {"size": "9" * 6000},
    ):
        bad_resp = client.get(ops_path, query_string={"selected_candidate_ref": cand_ref, **bad_query})
        assert bad_resp.status_code == 422 and bad_resp.get_json()["error"]["code"] == "invalid_input"

    beyond_resp = client.get(
        ops_path,
        query_string={"selected_candidate_ref": cand_ref, "page": str((1 << 53) - 1)},
    )
    assert beyond_resp.status_code == 200, beyond_resp.get_json()
    beyond_data = beyond_resp.get_json()["data"]
    assert beyond_data["items"] == [] and beyond_data["page"]["has_more"] is False

    res_path = f"{BASE}/runs/{run_ref}/decision/resources"
    for valid_heatmap_size in (7, 14, 31):
        ok_res = client.get(
            res_path,
            query_string={"selected_candidate_ref": cand_ref, "heatmap_size": str(valid_heatmap_size)},
        )
        assert ok_res.status_code == 200, ok_res.get_json()
    for bad_heatmap in ("07", "７", "15", "9" * 6000):
        bad_res = client.get(
            res_path,
            query_string={"selected_candidate_ref": cand_ref, "heatmap_size": bad_heatmap},
        )
        assert bad_res.status_code == 422 and bad_res.get_json()["error"]["code"] == "invalid_input"


def test_unchosen_candidate_reference_is_projected_on_demand_from_the_admitted_work(candidate_case):
    """排队运行按同次候选比较还没有可比的候选：参照侧在读取时由受理的工作现算一次、不进存档，与同样没有任何安排的
    正式侧（受理时没有正式计划）读出相同的交付与准备。"""
    from core.services.workbench.run.decision_session import decision_read
    from core.services.workbench.run.decision_source import admit_decision_query

    case = candidate_case
    run_ref = case.accept(key="decision-unchosen-reference")["run_ref"]
    context = json.loads(case.conn.execute("SELECT context_json FROM WorkbenchRunDecisionReadModels WHERE run_ref=?",
                                           (run_ref,)).fetchone()[0])
    assert "missing_candidate_reference" not in context
    with decision_read(case.conn, run_ref, admitted_query=admit_decision_query()) as source:
        assert (source.comparison_mode, source.reference_ref, source.baseline["state"]) == ("candidates", None, "selection_required")
        official = source.memberships.expand(source.official)
        assert official["identity"]["state"] == "absent" and not source.deferred_refs
        reference = source.missing_reference
        assert source.missing_reference is reference
        assert source.delivery("reference") == reference["delivery"] == official["delivery"]
        assert [row["batch_ref"] for row in reference["delivery"]] == source.batch_refs
        assert all(row["completion_state"] == "unknown" and "no_admission_baseline" in row["issues"] for row in reference["delivery"])
        assert source.saved_projection("reference", "preparation") == official["preparation"]
        completion = source.saved_projection("reference", "completion")
        assert completion["state"] == "unavailable" and completion == {key: official["completion"][key] for key in completion}
        # 没有安排的参照不预存资源摘要；换型按无安排读出未知。
        assert source.precomputed_resource_cohort("reference", metric_keys=ALL_RESOURCE_METRIC_KEYS) is None
        assert all(item["state"] == "unavailable" for item in source.changeovers.metrics("reference").values())


def test_closed_out_batch_operations_show_closed_out_status_in_decision_details(candidate_case):
    """同选排产起日前已结案批次时，决策工序明细将退出新计划的工序标为 closed_out 而非 missing。"""
    from tests.workbench.run_candidate_adoption_support import INTENT, service

    case = candidate_case
    case.batch("B2", due_date="2026-09-20")
    op_b2 = case.operation("B2", unit_hours=1.0)
    case.conn.commit()

    adopter = service(case.conn)
    _, v1_cands = compute(case, case.settings("B1", "B2", start_date="2026-09-09"))
    prev_v1 = adopter.preview(v1_cands[0])
    assert prev_v1["validation"]["can_adopt"] is True, prev_v1
    v1 = adopter.adopt(v1_cands[0], prev_v1["write_context"]["write_token"], "decision-closeout-v1", INTENT)["data"]["official_plan"]
    case.command(
        "create",
        case.task(v1["version"], case.op_id),
        case.values(3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T10:00:00", effective_processing_hours=2.0),
    )

    accepted = case.accept(key="decision-closeout-run-02", settings=case.settings("B1", "B2", start_date="2026-09-10"))
    result = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    run_ref, cands = result["run_ref"], [row["candidate_ref"] for row in result["candidates"]]
    client, _ = api(case)
    op_refs = {
        int(source_key): ref
        for source_key, ref in case.conn.execute(
            "SELECT source_key, ref FROM WorkbenchPlanSourceRefs WHERE active=1"
        ).fetchall()
    }
    b1_op_ref = op_refs[case.op_id]
    b2_op_ref = op_refs[op_b2]

    official_ops = client.get(
        f"{BASE}/runs/{run_ref}/decision/operations",
        query_string={"selected_candidate_ref": cands[0], "comparison_mode": "admission_official"},
    )
    assert official_ops.status_code == 200, official_ops.get_json()
    by_op = {row["operation_ref"]: row for row in official_ops.get_json()["data"]["items"]}
    assert by_op[b1_op_ref]["before_state"]["status"] == "arranged"
    assert by_op[b1_op_ref]["after"] is None
    assert by_op[b1_op_ref]["after_state"] == {
        "status": "closed_out",
        "reason": {
            "code": "closed_out_batch",
            "message": "整批已在排产起日前完工结案，采用后退出新正式计划。",
        },
    }
    assert by_op[b1_op_ref]["change_kinds"] == ["removed", "status_changed"]
    assert by_op[b2_op_ref]["after_state"]["status"] == "arranged"

    cand_ops = client.get(
        f"{BASE}/runs/{run_ref}/decision/operations",
        query_string={"selected_candidate_ref": cands[0], "reference_candidate_ref": cands[-1], "comparison_mode": "candidates"},
    )
    assert cand_ops.status_code == 200, cand_ops.get_json()
    cand_by_op = {row["operation_ref"]: row for row in cand_ops.get_json()["data"]["items"]}
    assert cand_by_op[b1_op_ref]["before_state"]["status"] == "closed_out"
    assert cand_by_op[b1_op_ref]["after_state"]["status"] == "closed_out"
    assert cand_by_op[b1_op_ref]["status_changed"] is False
    assert cand_by_op[b1_op_ref]["change_kinds"] == ["unchanged"]


def test_unarranged_status_change_is_shown_but_not_counted_as_adjusted_operation(candidate_case):
    """两侧都未安排的缺料批次 B2（正式侧 missing → 候选侧 deferred）：工序明细保留 status_changed 并可按它筛出，
    但候选分析、决策总览、批次调整计数与 operation_changed 筛选、推荐支撑工序都不把它算作调整工序。"""
    from core.infrastructure.transaction import TransactionManager
    from core.models.workbench_batch_material import normalize_material_changes
    from core.services.workbench.batch.facts import BatchFacts
    from core.services.workbench.batch.materials import WorkbenchBatchMaterialService
    from core.services.workbench.batch.scope import BatchFactScope
    from tests.workbench.run_candidate_adoption_support import INTENT, service

    case = candidate_case
    adopter = service(case.conn)
    _, v1_cands = compute(case, case.settings("B1", start_date="2026-09-09"))
    checked = adopter.preview(v1_cands[0])
    assert checked["validation"]["can_adopt"] is True, checked
    adopter.adopt(v1_cands[0], checked["write_context"]["write_token"], "decision-unarranged-status-v1", INTENT)

    case.batch("B2", due_date="2026-09-20")
    op_b2 = case.operation("B2", unit_hours=1.0)
    case.conn.execute("INSERT INTO Materials(material_id,name,unit) VALUES ('MAT_B2','MAT_B2','件')")
    b2_op_ref = case.conn.execute("SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1",
                                  (str(op_b2),)).fetchone()[0]
    case.conn.commit()
    b2_ref = case.ref("batch", "B2")
    with TransactionManager(case.conn).transaction():
        scope = BatchFactScope(BatchFacts(case.conn, material_day=date.today().isoformat()), command=True,
                               mode="single_instance", target_ref=b2_ref)
        WorkbenchBatchMaterialService(case.conn).apply_normalized(scope, b2_ref, normalize_material_changes({
            "removed_keys": [], "rows": [{"row_key": None, "material_ref": case.ref("material", "MAT_B2"),
                                          "required_quantity": 3, "available_quantity": 0,
                                          "operation_ref": b2_op_ref, "arrivals": []}]}))

    accepted = case.accept(key="decision-unarranged-status-run-02",
                           settings=case.settings("B1", "B2", start_date="2026-09-09", material_strategy="stage"))
    result = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    run_ref, cands = result["run_ref"], [row["candidate_ref"] for row in result["candidates"]]
    client, _ = api(case)
    query = {"selected_candidate_ref": cands[0], "comparison_mode": "admission_official"}

    def items(section, **extra):
        response = client.get(f"{BASE}/runs/{run_ref}/decision/{section}", query_string={**query, **extra})
        assert response.status_code == 200, response.get_json()
        return response.get_json()["data"]["items"]

    b2_op = next(row for row in items("operations") if row["operation_ref"] == b2_op_ref)
    assert (b2_op["before_state"]["status"], b2_op["after_state"]["status"]) == ("missing", "deferred")
    assert b2_op["status_changed"] is True and "status_changed" in b2_op["change_kinds"]
    assert [row["operation_ref"] for row in items("operations", change_kind="status_changed")] == [b2_op_ref]
    assert all(row["operation_ref"] != b2_op_ref for row in items("operations", change_kind="changed"))

    overview = decision(client, run_ref, **query)["data"]
    selected = next(row for row in overview["candidates"] if row["candidate_ref"] == cands[0])
    analysis = client.get(f"{BASE}/candidates/{cands[0]}/analysis").get_json()["data"]
    for metrics in (selected["metrics"], analysis["metrics"]):
        assert metrics["changed_operation_count"]["value"] == 0, metrics["changed_operation_count"]
        assert metrics["changed_operation_count"]["unknown_count"] == 0
    b2_batch = next(row for row in items("batches") if row["batch_ref"] == b2_ref)
    assert (b2_batch["operation_change_count"], b2_batch["operation_unknown_count"]) == (0, 0)
    assert b2_batch["operation_changes_state"] == "complete"
    assert all(row["batch_ref"] != b2_ref for row in items("batches", change_kind="operation_changed"))
    adjusted_supports = [support for entry in overview["recommendation"]["current_comparison"]["all_differences"]
                         if entry["metric_key"] in ("changed_operation_count", "machine_change_count")
                         for support in entry["supporting_refs"]]
    assert adjusted_supports and all(support["ref"] != b2_op_ref for support in adjusted_supports)


def test_closed_out_late_batch_excluded_from_common_delivery_costs_and_exports_cleanly(candidate_case):
    """已结案晚交批次不进入共同排齐交付恶化代价，候选自身对比无假未知，CSV 不将其塞入未排工序且标签一致。"""
    from tests.workbench.run_candidate_adoption_support import INTENT, service

    case = candidate_case
    case.conn.execute("UPDATE Batches SET due_date='2026-09-08' WHERE batch_id='B1'")
    case.batch("B2", due_date="2026-09-20")
    case.operation("B2", unit_hours=1.0)
    case.conn.commit()

    adopter = service(case.conn)
    _, v1_cands = compute(case, case.settings("B1", "B2", start_date="2026-09-09"))
    prev_v1 = adopter.preview(v1_cands[0])
    assert prev_v1["validation"]["can_adopt"] is True, prev_v1
    v1 = adopter.adopt(v1_cands[0], prev_v1["write_context"]["write_token"], "decision-closeout-late-v1", INTENT)["data"]["official_plan"]
    # B1 交期 09-08，实际于 09-09T14:00 结案（晚于原计划 09-09T11:00，属既成实绩拖期），且早于新起日 09-10。
    case.command(
        "create",
        case.task(v1["version"], case.op_id),
        case.values(3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T14:00:00", effective_processing_hours=2.0),
    )

    accepted = case.accept(key="decision-closeout-late-run-02", settings=case.settings("B1", "B2", start_date="2026-09-10"))
    result = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    run_ref, cands = result["run_ref"], [row["candidate_ref"] for row in result["candidates"]]
    client, _ = api(case)
    b1_ref, b2_ref = case.ref("batch", "B1"), case.ref("batch", "B2")

    # 1. 相对正式基准：共同排齐交付仅含活跃 B2，不把 B1 既成实绩拖期计为候选恶化代价；推荐 headline 明确区分结案退出。
    official_overview = decision(client, run_ref, selected_candidate_ref=cands[0], comparison_mode="admission_official")["data"]
    rec = official_overview["recommendation"]
    assert "1 批工序已排齐" in rec["headline"] and "1 批已结案退出" in rec["headline"]
    # 结案退出让两侧计入的工序不同：工时差值保持中性，推荐候选没有剩余工序时只给集合入口，说明只写实际增减、不给未排指引。
    effort = {entry["metric_key"]: entry for entry in rec["current_comparison"]["all_differences"]}
    processing = effort["pending_processing_hours"]
    assert (processing["state"], processing["direction"], processing["value"]) == ("different_coverage", "neutral", -0.75)
    assert [support["kind"] for support in processing["supporting_refs"]] == ["collection"]
    assert processing["text"] == "两侧计入的工序不同，本次加工标准工时需求减少 0.75 小时。"
    assert processing["reason"] == {"code": "preparation_allocation_changed", "message": "两侧计入的工序不同，工时按各自范围汇总。"}
    assert effort["pending_setup_hours"]["text"] == "两侧计入的工序不同，本次准备标准工时需求的工时合计相同。"
    common = rec["current_comparison"]["common_completed_delivery"]
    assert common["batch_count"] == 1
    assert not any(entry["metric_key"] in ("overdue_count", "total_tardiness_hours") for entry in rec["costs"])
    official_batches = client.get(
        f"{BASE}/runs/{run_ref}/decision/batches",
        query_string={"selected_candidate_ref": cands[0], "comparison_mode": "admission_official"},
    ).get_json()["data"]
    by_batch = {row["batch_ref"]: row for row in official_batches["items"]}
    assert by_batch[b1_ref]["finish_delta_hours"] is None
    assert by_batch[b1_ref]["delay_delta_hours"] is None
    assert by_batch[b1_ref]["change_kinds"] == ["unknown"]
    assert by_batch[b1_ref]["operation_change_count"] == 0
    assert by_batch[b1_ref]["operation_unknown_count"] == 0
    assert by_batch[b1_ref]["operation_changes_state"] == "complete"
    assert official_batches["summary"]["common_completed_batch_count"] == 1
    changed_batches = client.get(
        f"{BASE}/runs/{run_ref}/decision/batches",
        query_string={"selected_candidate_ref": cands[0], "comparison_mode": "admission_official", "change_kind": "changed"},
    ).get_json()["data"]
    assert all(row["batch_ref"] != b1_ref for row in changed_batches["items"])

    # 2. 候选自身对比：changed_operation_count == 0，B1 批次与工序均为 unchanged。
    self_overview = decision(
        client, run_ref, selected_candidate_ref=cands[0], reference_candidate_ref=cands[0], comparison_mode="candidates"
    )["data"]
    sel_cand = next(row for row in self_overview["candidates"] if row["candidate_ref"] == cands[0])
    assert sel_cand["metrics"]["changed_operation_count"]["value"] == 0
    assert sel_cand["metrics"]["changed_operation_count"]["unknown_count"] == 0
    self_batches = client.get(
        f"{BASE}/runs/{run_ref}/decision/batches",
        query_string={"selected_candidate_ref": cands[0], "reference_candidate_ref": cands[0], "comparison_mode": "candidates"},
    ).get_json()["data"]
    self_by_batch = {row["batch_ref"]: row for row in self_batches["items"]}
    assert self_by_batch[b1_ref]["change_kinds"] == ["unchanged"]
    assert self_by_batch[b1_ref]["operation_change_count"] == 0
    assert self_by_batch[b1_ref]["operation_unknown_count"] == 0
    assert self_by_batch[b1_ref]["operation_changes_state"] == "complete"
    assert self_by_batch[b1_ref]["delay_delta_hours"] == 0.0
    assert self_by_batch[b1_ref]["finish_delta_hours"] == 0.0
    assert self_by_batch[b2_ref]["change_kinds"] == ["unchanged"]

    # 3. 批次与工序 CSV 导出：B1 不进「所选其他未安排工序编号」，安排与风险列映射为结案实绩口径，且逐批调整计数排除结案退出工序。
    batches_meta = client.get(
        f"{BASE}/runs/{run_ref}/decision/batches",
        query_string={"selected_candidate_ref": cands[0], "comparison_mode": "admission_official"},
    ).get_json()["meta"]
    batch_csv_resp = client.get(
        f"{BASE}/runs/{run_ref}/decision/export",
        query_string={
            "selected_candidate_ref": cands[0],
            "comparison_mode": "admission_official",
            "section": "batches",
            "format": "csv",
            "snapshot_ref": batches_meta["snapshot_ref"],
        },
    )
    assert batch_csv_resp.status_code == 200, batch_csv_resp.get_json()
    batch_rows = {row["批次编号"]: row for row in csv.DictReader(io.StringIO(batch_csv_resp.data.decode("utf-8-sig")))}
    assert batch_rows["B1"]["所选工序安排"] == "已结案退出"
    assert batch_rows["B1"]["所选交付状态"] == "实际超期"
    assert batch_rows["B1"]["所选预计完工"] == "报工确认完工：2026-09-09 14:00:00"
    assert batch_rows["B1"]["所选其他未安排工序编号"] == ""
    assert batch_rows["B1"]["已确认变化工序数"] == "0"
    assert batch_rows["B1"]["变化待确认工序数"] == "0"
    assert batch_rows["B1"]["工序变化覆盖状态"] == "完整"
    assert "工序安排变化" not in batch_rows["B1"]["变化类型"]
    assert batch_rows["B2"]["所选工序安排"] == "工序已排齐"
    assert batch_rows["B2"]["所选交付状态"] == "预计按期"
    assert not batch_rows["B2"]["所选预计完工"].startswith("报工确认完工：")

    # 4. 推荐 CSV 导出：已结案批次安排分类与批次工序安排状态均为“已结案退出”、双方排齐为“否”、交付状态使用统一中文三态词表、预计完工标明报工确认完工。
    rec_meta = decision_summary(
        client, run_ref, selected_candidate_ref=cands[0], comparison_mode="admission_official"
    )["meta"]
    rec_csv_resp = client.get(
        f"{BASE}/runs/{run_ref}/decision/export",
        query_string={
            "selected_candidate_ref": cands[0],
            "comparison_mode": "admission_official",
            "section": "recommendation",
            "format": "csv",
            "snapshot_ref": rec_meta["snapshot_ref"],
        },
    )
    assert rec_csv_resp.status_code == 200, rec_csv_resp.get_data(as_text=True)
    rec_completion = {
        row["批次编号"]: row
        for row in csv.DictReader(io.StringIO(rec_csv_resp.data.decode("utf-8-sig")))
        if row["record_kind"] == "completion_set" and row["安排来源类型"] == BASELINE_KIND_LABELS["candidate"]
    }
    assert rec_completion["B1"]["安排分类"] == ACTUAL_DELIVERY_COMPLETION_LABELS["closed_out_actual"]
    assert rec_completion["B1"]["批次工序安排状态"] == ACTUAL_DELIVERY_COMPLETION_LABELS["closed_out_actual"]
    assert rec_completion["B1"]["双方工序都已排齐"] == "否"
    assert rec_completion["B1"]["交付状态"] == "实际超期"
    assert rec_completion["B1"]["预计完工"] == "报工确认完工：2026-09-09 14:00:00"
    assert rec_completion["B2"]["安排分类"] == DELIVERY_COMPLETION_STATE_LABELS["complete"]
    assert rec_completion["B2"]["批次工序安排状态"] == DELIVERY_COMPLETION_STATE_LABELS["complete"]
    assert rec_completion["B2"]["双方工序都已排齐"] == "是"
    assert rec_completion["B2"]["交付状态"] == "预计按期"

    # 5. 归档读模型 BATCH_MEMBERS 紧凑编码：closed_out_batch_refs 走 membership_index 索引编码而非重复平铺 UUID。
    raw_summary_json, raw_completion_json = case.conn.execute(
        "SELECT summary_json, completion_json FROM WorkbenchRunCandidateReadModels WHERE candidate_ref=?",
        (cands[0],),
    ).fetchone()
    raw_summary = json.loads(raw_summary_json)
    raw_completion = json.loads(raw_completion_json)
    assert raw_completion["closed_out_batch_refs"]["membership_kind"] == "batch"
    assert isinstance(raw_completion["closed_out_batch_refs"]["membership_index"], int)
    for metric_key in ("overdue_count", "total_tardiness_hours"):
        encoded_closed = raw_summary["metrics"][metric_key]["closed_out_batch_refs"]
        assert encoded_closed["membership_kind"] == "batch"
        assert isinstance(encoded_closed["membership_index"], int)

    # 6. 批次与推荐导出共用统一中文三态词表与实绩完工标签。
    from core.services.workbench.facts.export_cells import batch_finish_label, batch_risk_label

    completed_side = {
        "delivery_source": "completed_actual",
        "completion_state": "complete",
        "risk": "overdue",
        "planned_finish": "2026-09-09T14:00:00",
    }
    assert batch_risk_label(completed_side, True) == "实际超期"
    assert batch_risk_label({**completed_side, "risk": "on_time"}, True) == "实际按期"
    assert batch_risk_label({**completed_side, "delivery_source": "planned", "risk": "overdue"}, True) == "预计超期"
    assert batch_risk_label({**completed_side, "delivery_source": "planned", "risk": "on_time"}, True) == "预计按期"
    assert batch_risk_label({**completed_side, "delivery_source": "planned", "risk": "unknown"}, True) == "交付待确认"
    assert batch_risk_label({**completed_side, "delivery_source": "planned", "risk": "not_applicable"}, True) == "未指定交期"
    assert batch_finish_label(completed_side) == "报工确认完工：2026-09-09 14:00:00"

    ops_meta = client.get(
        f"{BASE}/runs/{run_ref}/decision/operations",
        query_string={"selected_candidate_ref": cands[0], "comparison_mode": "admission_official"},
    ).get_json()["meta"]
    op_csv_resp = client.get(
        f"{BASE}/runs/{run_ref}/decision/export",
        query_string={
            "selected_candidate_ref": cands[0],
            "comparison_mode": "admission_official",
            "section": "operations",
            "format": "csv",
            "snapshot_ref": ops_meta["snapshot_ref"],
        },
    )
    assert op_csv_resp.status_code == 200, op_csv_resp.get_json()
    op_rows = {row["批次编号"]: row for row in csv.DictReader(io.StringIO(op_csv_resp.data.decode("utf-8-sig")))}
    assert op_rows["B1"]["所选排产状态"] == "已结案退出"

    # 7. 已知结案退出工序从决策调整汇总、推荐支持证据、候选分析 operation_metrics 与 machine_changes 中排除，
    # 但决策工序明细表本身仍保留 removed/status_changed 记录物理行退出。
    official_cand = next(row for row in official_overview["candidates"] if row["candidate_ref"] == cands[0])
    assert official_cand["metrics"]["changed_operation_count"]["total_count"] == 1
    assert official_cand["metrics"]["changed_operation_count"]["unknown_count"] == 0
    b1_op_ref = case.conn.execute(
        "SELECT ref FROM WorkbenchPlanSourceRefs WHERE source_key=? AND active=1",
        (str(case.op_id),),
    ).fetchone()[0]
    for entry in rec["current_comparison"]["all_differences"]:
        if entry["metric_key"] in ("changed_operation_count", "machine_change_count"):
            assert all(support["ref"] != b1_op_ref for support in entry["supporting_refs"])
    ops_detail = client.get(
        f"{BASE}/runs/{run_ref}/decision/operations",
        query_string={"selected_candidate_ref": cands[0], "comparison_mode": "admission_official"},
    ).get_json()["data"]
    b1_op_detail = next(row for row in ops_detail["items"] if row["operation_ref"] == b1_op_ref)
    assert set(b1_op_detail["change_kinds"]) == {"removed", "status_changed"}
    analysis_data = client.get(f"{BASE}/candidates/{cands[0]}/analysis").get_json()["data"]
    assert analysis_data["metrics"]["overdue_count"]["closed_out_batch_count"] == 1
    assert analysis_data["metrics"]["overdue_count"]["completed_actual_batch_count"] == 0
    assert analysis_data["before_metrics"]["overdue_count"]["closed_out_batch_count"] == 0
    assert analysis_data["operations"]["operation_count"] == 1
    assert b1_op_ref not in analysis_data["operations"]["changed_operation_refs"]
    from core.models.workbench_run_candidate import RunCandidateReadScope
    from core.services.workbench.run.candidate_comparison import read_candidate_comparison

    comparison_data, _ = read_candidate_comparison(case.conn, RunCandidateReadScope(cands[0]), **FIRST_READ)
    assert comparison_data["machine_changes"]["unknown_count"] == 0
    assert b1_op_ref not in comparison_data["machine_changes"]["operation_refs"]


def test_completed_actual_batch_gates_cross_source_delivery_comparison_end_to_end(candidate_case):
    """窗口内已完工固定批次（completed_actual）跨源对比正式计划（planned）在全链路阻断差值，且保留推荐排齐标记。"""
    from core.services.workbench.run.worker import WorkbenchRunWorker
    from tests.workbench.run_candidate_adoption_support import INTENT, preview, service

    case = candidate_case
    case.conn.execute("UPDATE Batches SET due_date='2026-09-08' WHERE batch_id='B1'")
    case.batch("B2", due_date="2026-09-20")
    case.operation("B2", unit_hours=1.0)
    case.conn.commit()

    adopter = service(case.conn)
    _, v1_cands = compute(case, case.settings("B1", "B2", start_date="2026-09-09"))
    v1 = adopter.adopt(v1_cands[0], preview(case, v1_cands[0]), "decision-actual-v1", INTENT)["data"]["official_plan"]
    # B1 在窗口内（09-09 14:00）完工，保留为 execution_seed -> completed_actual（非结案退出）。
    case.command(
        "create",
        case.task(v1["version"], case.op_id),
        case.values(3, actual_start="2026-09-09T08:00:00", actual_end="2026-09-09T14:00:00", effective_processing_hours=6.0),
    )

    accepted = case.accept(key="decision-actual-run-02", settings=case.settings("B1", "B2", start_date="2026-09-09"))
    result = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    run_ref = result["run_ref"]
    cands = [row["candidate_ref"] for row in result["candidates"]]
    b1_ref, b2_ref = case.ref("batch", "B1"), case.ref("batch", "B2")
    client, _ = api(case)

    overview = decision(client, run_ref, selected_candidate_ref=cands[0], comparison_mode="admission_official")["data"]
    cand = next(row for row in overview["candidates"] if row["candidate_ref"] == cands[0])
    assert cand["coverage"]["delivery"]["completed_actual_batch_count"] == 1
    assert cand["coverage"]["delivery"]["closed_out_batch_count"] == 0
    assert cand["coverage"]["delivery"]["complete_batch_count"] == 2
    for key in ("overdue_count", "total_tardiness_hours"):
        assert cand["deltas"][key]["state"] == "different_coverage"
        assert cand["deltas"][key]["value"] is None
        assert cand["deltas"][key]["direction"] == "neutral"
        assert cand["deltas"][key]["reason"] == {
            "code": "delivery_basis_changed",
            "message": "交付依据或实绩时间不同",
        }

    rec = overview["recommendation"]
    common = rec["current_comparison"]["common_completed_delivery"]
    assert common["batch_count"] == 2
    assert common["delay_delta_hours"] is None
    assert common["overdue_delta_count"] is None
    assert common["reason"] == {"code": "delivery_basis_changed", "message": "交付依据或实绩时间不同"}
    for entry in rec["current_comparison"]["all_differences"]:
        if entry["metric_key"] in ("overdue_count", "total_tardiness_hours"):
            assert entry["state"] == "different_coverage"
            assert entry["value"] is None
            assert entry["reason"] == {
                "code": "delivery_basis_changed",
                "message": "交付依据或实绩时间不同",
            }
            assert all(support["ref"] != b1_ref for support in entry["supporting_refs"])

    batches = client.get(
        f"{BASE}/runs/{run_ref}/decision/batches",
        query_string={"selected_candidate_ref": cands[0], "comparison_mode": "admission_official"},
    ).get_json()["data"]
    by_batch = {row["batch_ref"]: row for row in batches["items"]}
    assert by_batch[b1_ref]["before"]["delivery_source"] == "planned"
    assert by_batch[b1_ref]["after"]["delivery_source"] == "completed_actual"
    assert by_batch[b1_ref]["finish_delta_hours"] is None
    assert by_batch[b1_ref]["delay_delta_hours"] is None
    assert not (
        {"earlier", "later", "new_overdue", "relieved_overdue", "completion_improved", "completion_worsened"}
        & set(by_batch[b1_ref]["change_kinds"])
    )
    assert by_batch[b2_ref]["after"]["delivery_source"] == "planned"
    # 逐批交付是否可比较由影响账单交出：B1 报工完工换了交付依据，B2 两侧同为计划。
    assert (by_batch[b1_ref]["delivery_comparable"], by_batch[b2_ref]["delivery_comparable"]) == (False, True)
    # 交付不可比不吞掉已知的工序变化：B1 的工序按报工实绩移动，账单照记“工序安排变化”，两种变化筛选及同筛选 CSV 都含 B1。
    assert by_batch[b1_ref]["operation_change_count"] > 0
    assert by_batch[b1_ref]["change_kinds"] == ["operation_changed"]
    batch_query = {"selected_candidate_ref": cands[0], "comparison_mode": "admission_official"}
    for change_kind in ("changed", "operation_changed"):
        filtered = client.get(f"{BASE}/runs/{run_ref}/decision/batches",
                              query_string={**batch_query, "change_kind": change_kind}).get_json()
        assert b1_ref in {row["batch_ref"] for row in filtered["data"]["items"]}, change_kind
        filtered_csv = client.get(f"{BASE}/runs/{run_ref}/decision/export", query_string={
            **batch_query, "change_kind": change_kind, "section": "batches", "format": "csv",
            "snapshot_ref": filtered["meta"]["snapshot_ref"]})
        assert filtered_csv.status_code == 200, filtered_csv.get_data(as_text=True)
        exported = {row["批次编号"]: row for row in csv.DictReader(io.StringIO(filtered_csv.data.decode("utf-8-sig")))}
        assert exported["B1"]["变化类型"] == "工序安排变化", change_kind
        assert exported["B1"]["拖期变化（小时）"] == ""
    basis_changed = {"code": "delivery_basis_changed", "message": "交付依据或实绩时间不同"}

    analysis = client.get(f"{BASE}/candidates/{cands[0]}/analysis").get_json()["data"]
    assert analysis["metrics"]["overdue_count"]["completed_actual_batch_count"] == 1
    for key in ("overdue_count", "total_tardiness_hours"):
        delta = analysis["delivery_metric_deltas"][key]
        assert (delta["state"], delta["value"], delta["direction"], delta["reason"]) == (
            "different_coverage", None, "neutral", basis_changed)
    rows = {row["batch_ref"]: row for row in analysis["batches"]}
    assert (rows[b1_ref]["delivery_comparable"], rows[b1_ref]["delay_delta_hours"]) == (False, None)
    assert rows[b2_ref]["delivery_comparable"] is True
    dashboard = dashboard_api(case).get(f"/api/workbench/v1/dashboard/candidates/{cands[0]}/comparison").get_json()["data"]
    rows = {row["batch_ref"]: row for row in dashboard["batches"]}
    assert (rows[b1_ref]["delivery_comparable"], rows[b2_ref]["delivery_comparable"]) == (False, True)

    rec_meta = decision_summary(client, run_ref, selected_candidate_ref=cands[0], comparison_mode="admission_official")["meta"]
    rec_csv = client.get(
        f"{BASE}/runs/{run_ref}/decision/export",
        query_string={
            "selected_candidate_ref": cands[0],
            "comparison_mode": "admission_official",
            "section": "recommendation",
            "format": "csv",
            "snapshot_ref": rec_meta["snapshot_ref"],
        },
    )
    assert rec_csv.status_code == 200, rec_csv.get_data(as_text=True)
    rec_rows = {
        row["批次编号"]: row
        for row in csv.DictReader(io.StringIO(rec_csv.data.decode("utf-8-sig")))
        if row["record_kind"] == "completion_set" and row["安排来源类型"] == BASELINE_KIND_LABELS["candidate"]
    }
    assert rec_rows["B1"]["安排分类"] == ACTUAL_DELIVERY_COMPLETION_LABELS["completed_actual"]
    assert rec_rows["B1"]["双方工序都已排齐"] == "是"
    assert rec_rows["B1"]["交付状态"] == "实际超期"
    assert rec_rows["B1"]["预计完工"] == "报工确认完工：2026-09-09 14:00:00"
    assert rec_rows["B2"]["安排分类"] == DELIVERY_COMPLETION_STATE_LABELS["complete"]
    assert rec_rows["B2"]["双方工序都已排齐"] == "是"
    assert rec_rows["B2"]["交付状态"] == "预计按期"


def test_cleared_due_after_adoption_compares_the_same_common_batch_but_not_its_due(candidate_case):
    """正式采用后清空交期再排产：推荐与值班台的交付差值都比较双方工序都已排齐的同 1 批，说明无法比较交期。"""
    from tests.workbench.run_candidate_adoption_support import INTENT, preview, service

    case = candidate_case
    _, first = compute(case, case.settings("B1"))
    service(case.conn).adopt(first[0], preview(case, first[0]), "decision-due-cleared-v1", INTENT)
    case.conn.execute("UPDATE Batches SET due_date=NULL WHERE batch_id='B1'")
    case.conn.commit()
    accepted = case.accept(key="decision-due-cleared-run-02", settings=case.settings("B1"))
    result = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    run_ref, cands = result["run_ref"], [row["candidate_ref"] for row in result["candidates"]]
    client, _ = api(case)
    invalid = {"code": "common_due_invalid", "message": "两份安排都已排齐工序的批次里有未记录交期的，无法比较交期。"}
    overview = decision(client, run_ref, selected_candidate_ref=cands[0], comparison_mode="admission_official")["data"]
    comparison = overview["recommendation"]["current_comparison"]
    common = comparison["common_completed_delivery"]
    assert (common["batch_count"], common["reason"]) == (1, invalid)
    dashboard = dashboard_api(case).get(f"/api/workbench/v1/dashboard/candidates/{cands[0]}/comparison").get_json()["data"]
    for differences in (comparison["all_differences"], dashboard["tradeoffs"]["all_differences"]):
        entries = [row for row in differences if row["metric_key"] in ("overdue_count", "total_tardiness_hours")]
        assert len(entries) == 2
        for entry in entries:
            assert (entry["compared_batch_count"], entry["state"], entry["value"], entry["reason"]) == (
                1, "unavailable", None, invalid)
            assert entry["sample_compared_batch_refs"] == [case.ref("batch", "B1")]


def equal_tardiness_regrouped_run(case):
    """总拖期相同、拆分不同的真实重排：B1 交期 09-07、B2 交期 09-08（次日零点起超期），各一道 24 分钟工序同在 M1，
    09-09 08:00 开工。正式采用的首次排产 B1→B2 拖期 32.4 + 8.8；B2 经批次服务改为急件后重排，原计划不动的候选仍是
    B1→B2，推荐的急单候选换成 B2→B1，拖期 8.4 + 32.8。两种拆分的总拖期同为 41.2 小时，逐批相加的浮点尾差不同。
    返回 ``(run_ref, kept_ref, rushed_ref)``。"""
    from tests.workbench.run_candidate_adoption_support import INTENT, preview, service
    from tests.workbench.trial_support import batch_command

    case.conn.execute("UPDATE Batches SET quantity=1,due_date='2026-09-07' WHERE batch_id='B1'")
    case.conn.execute("UPDATE BatchOperations SET unit_hours=0.4 WHERE id=?", (case.op_id,))
    case.batch("B2", quantity=1, due_date="2026-09-08")
    case.operation("B2", unit_hours=0.4)
    case.conn.commit()
    _, first = compute(case, case.settings("B1", "B2"))
    service(case.conn).adopt(first[0], preview(case, first[0]), "equal-tardiness-official-v1", INTENT)
    batch_command(case, "B2", priority="urgent")
    accepted = case.accept(key="equal-tardiness-rush-run-02", settings=case.settings("B1", "B2"))
    result = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    by_role = {row["strategy_role"]: row for row in result["candidates"]}
    kept, rushed = by_role["insert_only"]["candidate_ref"], by_role["rush_minimal_shift"]["candidate_ref"]
    assert by_role["rush_minimal_shift"]["selected"] is True
    dashboard = dashboard_api(case)

    def delays(ref):
        rows = dashboard.get(f"/api/workbench/v1/dashboard/candidates/{ref}/comparison").get_json()["data"]["batches"]
        return {row["batch_id"]: (row["before"]["delay_hours"], row["after"]["delay_hours"]) for row in rows}

    assert delays(kept) == {"B1": (32.4, 32.4), "B2": (8.8, 8.8)}
    assert delays(rushed) == {"B1": (32.4, 32.8), "B2": (8.8, 8.4)}
    return result["run_ref"], kept, rushed


def test_equal_total_tardiness_split_differently_compares_exactly_equal_everywhere(candidate_case):
    """正式计划 B1→B2（拖期 32.4 + 8.8）对照急件重排的推荐候选 B2→B1（8.4 + 32.8）：两侧总拖期都是 41.2 小时，方案总览、
    共同排齐、推荐、值班台与候选分析的总拖期差值严格为 0、方向为相同，不进推荐的主要收益或代价；逐批拖期差值是整 0.4 小时。"""
    case = candidate_case
    run_ref, _, rushed = equal_tardiness_regrouped_run(case)
    client, _ = api(case)
    query = {"selected_candidate_ref": rushed, "comparison_mode": "admission_official"}
    batches = client.get(f"{BASE}/runs/{run_ref}/decision/batches", query_string=query).get_json()["data"]["items"]
    assert {row["batch_ref"]: row["delay_delta_hours"] for row in batches} == {
        case.ref("batch", "B1"): 0.4, case.ref("batch", "B2"): -0.4}

    overview = decision(client, run_ref, **query)["data"]
    (row,) = [row for row in overview["candidates"] if row["candidate_ref"] == rushed]
    rec = overview["recommendation"]
    comparison = rec["current_comparison"]
    common = comparison["common_completed_delivery"]
    assert rec["candidate_ref"] == rushed
    assert (common["batch_count"], common["before"]["total_tardiness_hours"], common["after"]["total_tardiness_hours"],
            common["delay_delta_hours"]) == (2, 41.2, 41.2, 0.0)
    analysis = client.get(f"{BASE}/candidates/{rushed}/analysis").get_json()["data"]
    tradeoffs = dashboard_api(case).get(f"/api/workbench/v1/dashboard/candidates/{rushed}/comparison").get_json()["data"]["tradeoffs"]
    recommended = [entry for entry in comparison["all_differences"] if entry["metric_key"] == "total_tardiness_hours"]
    on_duty = [entry for entry in tradeoffs["all_differences"] if entry["metric_key"] == "total_tardiness_hours"]
    assert len(recommended) == len(on_duty) == 1
    for delta in (row["deltas"]["total_tardiness_hours"], recommended[0], on_duty[0],
                  analysis["delivery_metric_deltas"]["total_tardiness_hours"]):
        assert (delta["reference_value"], delta["selected_value"]) == (41.2, 41.2)
        assert (delta["state"], delta["direction"], delta["value"]) == ("comparable", "equal", 0.0)
    for listing in (rec["costs"], rec["benefits"], comparison["costs"], comparison["benefits"],
                    tradeoffs["costs"], tradeoffs["benefits"]):
        assert "total_tardiness_hours" not in {entry["metric_key"] for entry in listing}


def test_admit_generation_facts_rejects_execution_ref_outside_archived_operations(candidate_case):
    """归档准入边界验证每条 execution.operation_ref 属于已归档工序，下游直接下标访问。"""
    from core.models.workbench_command import WorkbenchCommandRejected
    from core.models.workbench_execution import ExecutionProjection
    from core.services.workbench.facts.candidate_facts import admit_generation_facts
    from core.services.workbench.facts.production_capture import ProductionFactsCapture, resolve_active_scope

    batch_refs = [candidate_case.ref("batch", "B1")]
    capture = ProductionFactsCapture(candidate_case.conn)
    capture.bind_scope(resolve_active_scope(candidate_case.conn, batch_refs=batch_refs))
    archive = capture.scoped_archive(batch_refs, baseline_version=None, busy_operation_refs=())
    facts = admit_generation_facts({"facts": archive, "execution": []})
    assert facts.operations
    outside_row = ExecutionProjection(
        operation_ref="f" * 48,
        current_task_ref=None,
        comparison_task_ref=None,
        plan_identity=None,
        target_quantity=3,
        target_basis="batch",
        known_completed_quantity=0,
        quantity_complete=True,
        unknown_record_count=0,
        records_complete=True,
        first_actual_start=None,
        confirmed_finish=None,
        execution_state="unreported",
        completion_basis=None,
        data_quality="complete",
        remaining_quantity=3,
        open_pause=None,
        finish_estimate=None,
        has_effective_pause=False,
    ).to_dict()
    with pytest.raises(WorkbenchCommandRejected) as exc:
        admit_generation_facts({"facts": archive, "execution": [outside_row]})
    assert exc.value.code == "candidate_artifact_invalid"


def test_default_window_changeover_summary_and_events_read_only_the_saved_occupancy(candidate_case):
    """OD-20：默认窗口的换型计数、摘要与事件明细都只切候选保存的紧凑占用，全程零读取 arrangements_json。"""
    from core.services.workbench.run.decision_source import DecisionSource, admit_decision_query

    case = candidate_case
    case.conn.execute("INSERT INTO OpTypes(op_type_id,name) VALUES ('T2','Drilling')")
    case.conn.execute("INSERT INTO MachineOpTypes(machine_id,op_type_id) VALUES ('M1','T2')")
    case.operation("B1", seq=2, op_type_id="T2", op_type_name="Drilling", machine_id="M1", operator_id="O1")
    case.conn.commit()
    run_ref, cands = compute(case, settings=case.settings("B1"))

    sql_log = []
    store = CandidateStore(case.conn)
    with store.snapshot():
        source = DecisionSource(
            store,
            run_ref,
            admitted_query=admit_decision_query(
                comparison_mode="candidates",
                reference_candidate_ref=cands[0],
                selected_candidate_ref=cands[0],
            ),
        )
        case.conn.set_trace_callback(sql_log.append)
        try:
            metrics = source.changeovers.metrics(cands[0])
            summary = source.changeovers.public_summary()
            assert metrics["type_changeover_count"]["value"] == 1
            assert summary["after"]["type_changeover_count"]["value"] == 1
            assert any("occupancy_json" in sql for sql in sql_log)

            # 事件明细与钻取同样读保存占用里每道安排的标签与边界。
            events, total = source.changeovers.paged_impacts(
                {"event_side": "selected", "machine_ref": None, "sort": "next_start", "order": "asc"},
                offset=0,
                size=10,
            )
            assert total == 1 and len(events) == 1
            assert events[0]["event_ref"].startswith("selected:") and events[0]["drill"]["next"] is not None
            assert not any("arrangements_json" in sql for sql in sql_log)
        finally:
            case.conn.set_trace_callback(None)


def test_no_candidate_run_exports_admission_official_recommendation_without_500(candidate_case):
    """M6：无候选（queued/failed）运行在 admission_official 模式下导出推荐说明正常读取受理正式基线，不报 500。"""
    import csv
    import io

    from tests.workbench.execution_ledger_support import publish_official_plan

    case = candidate_case
    publish_official_plan(
        case.conn,
        1,
        [
            {
                "op_id": case.op_id,
                "machine_id": "M1",
                "operator_id": "O1",
                "start_time": "2026-09-09T08:00:00",
                "end_time": "2026-09-09T11:00:00",
            }
        ],
    )
    case.conn.commit()
    run_ref = case.accept(key="m6-no-candidate-rec-export-01")["run_ref"]
    client, _ = api(case)
    summary = decision_summary(client, run_ref, comparison_mode="admission_official")
    resp = client.get(
        f"{BASE}/runs/{run_ref}/decision/export",
        query_string={
            "comparison_mode": "admission_official",
            "section": "recommendation",
            "format": "csv",
            "snapshot_ref": summary["meta"]["snapshot_ref"],
        },
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)
    rows = list(csv.DictReader(io.StringIO(resp.data.decode("utf-8-sig"))))
    official_rows = [
        row for row in rows
        if row["record_kind"] == "completion_set" and row["安排来源类型"] == BASELINE_KIND_LABELS["admission_official"]
    ]
    assert len(official_rows) == 1 and official_rows[0]["批次编号"] == "B1"


def test_cached_decision_read_rejects_invalid_run_ref_before_stale_snapshot_check(candidate_case):
    """R5-MIN07：_cached_decision_read 先校验 run_ref，再解析/核验 snapshot_ref。"""
    client, _ = api(candidate_case)
    stale_token = "0" * 32
    for suffix in ("/decision", "/decision/summary", "/decision/batches", "/decision/reference-workspace"):
        resp = client.get(
            f"{BASE}/runs/not-a-valid-ref{suffix}",
            query_string={"snapshot_ref": stale_token},
        )
        assert resp.status_code == 400, (suffix, resp.get_json())
        assert resp.get_json()["error"]["code"] == "invalid_input"


def test_run_candidate_and_decision_reject_noncanonical_fractional_local_times(candidate_case):
    """R6-MIN03：候选与决策时间窗复用 parse_local_time，拒绝 .1 / .000000 与空格分隔，报错示例使用合法 T 分隔。"""
    from core.models.workbench_command import WorkbenchCommandRejected
    from core.models.workbench_run_candidate import RunCandidateReadScope

    run_ref, refs = compute(candidate_case)
    client, _ = api(candidate_case)
    candidate_ref = refs[0]

    for bad_start in ("2026-09-09T08:00:00.1", "2026-09-09T08:00:00.000000", "2026-09-09 08:00:00"):
        with pytest.raises(WorkbenchCommandRejected) as exc_info:
            RunCandidateReadScope(candidate_ref, range_start=bad_start, range_end="2026-09-10T08:00:00")
        assert exc_info.value.status == 400
        assert exc_info.value.code == "invalid_input"
        assert "2026-09-13T08:30:00" in str(exc_info.value)

        resp = client.get(
            f"{BASE}/runs/{run_ref}/decision",
            query_string={"range_start": bad_start, "range_end": "2026-09-10T08:00:00"},
        )
        assert resp.status_code == 422, (bad_start, resp.get_json())
        assert resp.get_json()["error"]["code"] == "invalid_input"


def test_decision_query_admission_short_circuits_before_db_and_xlsx_export_guards_cell_limits(
    candidate_case, monkeypatch
):
    from core.services.workbench.run import decision_export as decision_export_mod

    run_ref, refs = compute_two_objectives(candidate_case)
    client, statements = api(candidate_case)

    # 1. 纯输入比较条件/显式窗口/分页排序准入先于 read_run_version 与 store.run（0 条业务 SQL），但非法 run_ref 仍优先返 400。
    statements.clear()
    for suffix, bad_query in (
        ("/decision", {"comparison_mode": "candidates", "plan_ref": "d" * 48}),
        ("/decision/summary", {"range_start": "2026-09-09T08:00:00"}),
        ("/decision/batches", {"sort": "not-a-sort-key"}),
        ("/decision/resource-workspace", {"resource_kind": "supplier"}),
    ):
        bad_ref = client.get(f"{BASE}/runs/not-a-ref{suffix}", query_string=bad_query)
        assert bad_ref.status_code == 400
        statements.clear()
        resp = client.get(f"{BASE}/runs/{run_ref}{suffix}", query_string=bad_query)
        assert resp.status_code == 422
        assert not [s for s in statements if "WorkbenchRunJobs" in s], (suffix, statements)

    # 2. resource-workspace 缺失合法 run_ref 且带过期 snapshot_ref 时仍返 404 entity_not_found。
    missing_run = "f" * 48
    missing_resp = client.get(
        f"{BASE}/runs/{missing_run}/decision/resource-workspace",
        query_string={"snapshot_ref": "0" * 32},
    )
    assert missing_resp.status_code == 404
    assert missing_resp.get_json()["error"]["code"] == "entity_not_found"

    # 3. R2-OD-4：资源逐日筛选下导出全部比较表（all + filter_section=resource-days），check_resource_window_bounds 仅校验 1 次。
    m1_ref = candidate_case.ref("machine", "M1")
    days_query = {
        "selected_candidate_ref": refs[0],
        "reference_candidate_ref": refs[-1],
        "resource_kind": "machine",
        "resource_ref": m1_ref,
        "grain": "hour",
        "bucket_start": "2026-09-09T08:00:00",
        "bucket_end": "2026-09-09T09:00:00",
    }
    days_doc = client.get(f"{BASE}/runs/{run_ref}/decision/resource-days", query_string=days_query)
    assert days_doc.status_code == 200
    days_snap = days_doc.get_json()["meta"]["snapshot_ref"]
    bounds_calls = []
    orig_check = decision_export_mod.check_resource_window_bounds

    def spy_check(window_bounds, admitted):
        bounds_calls.append(window_bounds)
        return orig_check(window_bounds, admitted)

    with monkeypatch.context() as patch:
        patch.setattr(decision_export_mod, "check_resource_window_bounds", spy_check)
        all_xlsx = client.get(
            f"{BASE}/runs/{run_ref}/decision/export",
            query_string={
                **days_query,
                "range_start": "2026-09-09T00:00:00",
                "range_end": "2026-09-12T00:00:00",
                "section": "all",
                "filter_section": "resource-days",
                "format": "xlsx",
                "snapshot_ref": days_snap,
            },
        )
    # 换了显式 range_start/range_end 时先重取匹配的 resource-days 快照，并验证导出仅 1 次 check_resource_window_bounds。
    assert all_xlsx.status_code == 409
    assert len(bounds_calls) == 1
    bounds_calls.clear()
    with monkeypatch.context() as patch:
        patch.setattr(decision_export_mod, "check_resource_window_bounds", spy_check)
        ok_all_xlsx = client.get(
            f"{BASE}/runs/{run_ref}/decision/export",
            query_string={
                **days_query,
                "section": "all",
                "filter_section": "resource-days",
                "format": "xlsx",
                "snapshot_ref": days_snap,
            },
        )
    assert ok_all_xlsx.status_code == 200
    assert len(bounds_calls) == 1

    # 4. R2-OD-12：真实生产可达导出列验证 XLSX 32,767 字上限（413 export_too_large）与非法 XML 控制字符（422 invalid_export_character）。
    def _compute_next(key: str, settings: Dict[str, Any]):
        accepted = candidate_case.accept(key=key, settings=settings)
        out = WorkbenchRunWorker(candidate_case.conn, clock=datetime.now).execute(
            accepted["run_ref"], admit_claim=nullcontext(True)
        )
        return out["run_ref"], [row["candidate_ref"] for row in out["candidates"]]

    conn = candidate_case.conn
    conn.execute("INSERT INTO Parts(part_no, part_name) VALUES ('P-CTRL', ?)", ("阀体\x01A",))
    candidate_case.batch("B-CTRL")
    conn.execute("UPDATE Batches SET part_no = 'P-CTRL', part_name = ? WHERE batch_id = 'B-CTRL'", ("阀体\x01A",))
    candidate_case.operation("B-CTRL", seq=1, setup_hours=0.0, unit_hours=0.5, machine_id="M1", operator_id="O1")
    conn.commit()
    ctrl_run, ctrl_refs = _compute_next("run-request-00000002", candidate_case.settings("B-CTRL"))
    ctrl_batches = client.get(
        f"{BASE}/runs/{ctrl_run}/decision/batches",
        query_string={"selected_candidate_ref": ctrl_refs[0]},
    ).get_json()
    xml_resp = client.get(
        f"{BASE}/runs/{ctrl_run}/decision/export",
        query_string={
            "format": "xlsx",
            "section": "batches",
            "selected_candidate_ref": ctrl_refs[0],
            "snapshot_ref": ctrl_batches["meta"]["snapshot_ref"],
        },
    )
    assert xml_resp.status_code == 422
    assert xml_resp.get_json()["error"]["code"] == "invalid_export_character"

    conn.execute("INSERT INTO Materials(material_id, name, unit) VALUES ('MAT-XLSX', '板材', '件')")
    candidate_case.batch("B-DEFER-670", quantity=1)
    for seq in range(1, 671):
        op_id = candidate_case.operation(
            "B-DEFER-670", seq=seq, setup_hours=0.0, unit_hours=0.1, machine_id="M1", operator_id="O1"
        )
        req_id = conn.execute(
            "INSERT INTO BatchMaterials(batch_id, material_id, required_qty, available_qty, ready_status, "
            "reviewed_batch_quantity, quantity_review_required) VALUES ('B-DEFER-670', 'MAT-XLSX', 1, 0, 'no', 1, 0)"
        ).lastrowid
        conn.execute(
            "INSERT INTO BatchMaterialStages(requirement_id, operation_id) VALUES (?, ?)",
            (req_id, op_id),
        )
    conn.commit()
    big_run, big_refs = _compute_next(
        "run-request-00000003",
        candidate_case.settings("B1", "B-DEFER-670", material_strategy="stage", ready_check=True),
    )
    big_batches = client.get(
        f"{BASE}/runs/{big_run}/decision/batches",
        query_string={"selected_candidate_ref": big_refs[0]},
    ).get_json()
    over_resp = client.get(
        f"{BASE}/runs/{big_run}/decision/export",
        query_string={
            "format": "xlsx",
            "section": "batches",
            "selected_candidate_ref": big_refs[0],
            "snapshot_ref": big_batches["meta"]["snapshot_ref"],
        },
    )
    assert over_resp.status_code == 413
    assert over_resp.get_json()["error"]["code"] == "export_too_large"


def test_reference_workspace_rejects_malformed_batch_ref_with_zero_sql(candidate_case):
    """R3-MIN-6：reference-workspace 在 parse_extra 前置核验 batch_ref 引用格式，非法 batch_ref 零 SQL 返 400；
    合法 48 位十六进制但不在归档内的外批仍返 404 entity_not_found。"""
    from tests.workbench.run_candidate_adoption_support import INTENT, preview, service

    case = candidate_case
    _, first_refs = compute(case)
    service(case.conn).adopt(first_refs[0], preview(case, first_refs[0]), "ref-ws-batch-fmt-adopt", INTENT)
    accepted = case.accept(key="ref-ws-batch-fmt-run")
    out = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    run_ref, refs = out["run_ref"], [row["candidate_ref"] for row in out["candidates"]]
    client, statements = api(case)

    statements.clear()
    bad_batch = client.get(
        f"{BASE}/runs/{run_ref}/decision/reference-workspace",
        query_string={
            "selected_candidate_ref": refs[0],
            "comparison_mode": "admission_official",
            "batch_ref": "B1",
        },
    )
    business_sql = [s for s in statements if not s.lstrip().upper().startswith("PRAGMA ")]
    assert bad_batch.status_code == 400
    assert bad_batch.get_json()["error"]["code"] == "invalid_input"
    assert business_sql == []

    missing_batch = client.get(
        f"{BASE}/runs/{run_ref}/decision/reference-workspace",
        query_string={
            "selected_candidate_ref": refs[0],
            "comparison_mode": "admission_official",
            "batch_ref": "f" * 48,
        },
    )
    assert missing_batch.status_code == 404
    assert missing_batch.get_json()["error"]["code"] == "entity_not_found"


def test_single_batch_decision_comparison_pushes_batch_scope_into_cte_before_aggregation(candidate_case):
    """R4-OD-9 + T4-3：单批筛选下，批次影响由 WorkbenchPlanImpacts 主键点查、工序变化在聚合前按
    idx_wb_run_op_cat_batch 索引收窄，且结果与整轮切片完全一致。"""
    from core.models.enums import PlanImpactReferenceKind, PlanImpactTargetKind
    from data.repositories.workbench_plan_impacts_repo import WorkbenchPlanImpactsRepository

    case = candidate_case
    case.batch("B2")
    case.operation("B2", seq=1, unit_hours=1.0, machine_id="M1", operator_id="O1")
    case.conn.commit()
    run_ref, refs = compute(case, case.settings("B1", "B2"))
    b1_ref = case.ref("batch", "B1")
    repo = WorkbenchRunRepository(case.conn)
    impacts_repo = WorkbenchPlanImpactsRepository(case.conn)

    all_batch_filters = normalize_filters("batches")
    one_batch_filters = normalize_filters("batches", batch_ref=b1_ref)
    all_batches, all_batch_total, all_impact_summary = impacts_repo.page_impacts(
        target_kind=PlanImpactTargetKind.RUN_CANDIDATE.value,
        target_ref=refs[0],
        reference_kind=PlanImpactReferenceKind.NONE.value,
        reference_ref="",
        filters=all_batch_filters,
        offset=0,
        limit=20,
        exclude_reference_only=True,
    )
    assert all_batch_total == 2
    assert all_impact_summary == {"red": 0, "orange": 0, "yellow": 0, "green": 0, "neutral": 2}
    paged_b1, b1_total, b1_impact_summary = impacts_repo.page_impacts(
        target_kind=PlanImpactTargetKind.RUN_CANDIDATE.value,
        target_ref=refs[0],
        reference_kind=PlanImpactReferenceKind.NONE.value,
        reference_ref="",
        filters=one_batch_filters,
        offset=0,
        limit=20,
        exclude_reference_only=True,
    )
    exported_b1 = impacts_repo.list_impacts(
        target_kind=PlanImpactTargetKind.RUN_CANDIDATE.value,
        target_ref=refs[0],
        reference_kind=PlanImpactReferenceKind.NONE.value,
        reference_ref="",
        filters=one_batch_filters,
        exclude_reference_only=True,
    )
    assert b1_total == 1
    assert b1_impact_summary == {"red": 0, "orange": 0, "yellow": 0, "green": 0, "neutral": 1}
    assert paged_b1 == exported_b1 == [row for row in all_batches if row["batch_ref"] == b1_ref]

    all_op_filters = normalize_filters("operations")
    one_op_filters = normalize_filters("operations", batch_ref=b1_ref)
    all_ops, all_op_total = repo.page_side_operations(
        run_ref, "official", refs[0], ref_avail=False, filters=all_op_filters, offset=0, limit=20
    )
    assert all_op_total == 2
    paged_ops, b1_op_total = repo.page_side_operations(
        run_ref, "official", refs[0], ref_avail=False, filters=one_op_filters, offset=0, limit=20
    )
    exported_ops = repo.side_operation_rows(run_ref, "official", refs[0], ref_avail=False, filters=one_op_filters)
    assert b1_op_total == 1
    assert paged_ops == exported_ops == [row for row in all_ops if row["batch_ref"] == b1_ref]

    batch_sql, op_sql = [], []
    case.conn.set_trace_callback(batch_sql.append)
    try:
        impacts_repo.page_impacts(
            target_kind=PlanImpactTargetKind.RUN_CANDIDATE.value,
            target_ref=refs[0],
            reference_kind=PlanImpactReferenceKind.NONE.value,
            reference_ref="",
            filters=one_batch_filters,
            offset=0,
            limit=20,
            exclude_reference_only=True,
        )
        impacts_repo.list_impacts(
            target_kind=PlanImpactTargetKind.RUN_CANDIDATE.value,
            target_ref=refs[0],
            reference_kind=PlanImpactReferenceKind.NONE.value,
            reference_ref="",
            filters=one_batch_filters,
            exclude_reference_only=True,
        )
    finally:
        case.conn.set_trace_callback(None)

    assert len(batch_sql) == 3
    for sql in batch_sql:
        plan_details = [row[3] for row in case.conn.execute("EXPLAIN QUERY PLAN " + sql)]
        assert any("WorkbenchPlanImpacts" in detail and "batch_ref=?" in detail for detail in plan_details), plan_details

    case.conn.set_trace_callback(op_sql.append)
    try:
        repo.page_side_operations(
            run_ref, "official", refs[0], ref_avail=False, filters=one_op_filters, offset=0, limit=20
        )
        repo.side_operation_rows(run_ref, "official", refs[0], ref_avail=False, filters=one_op_filters)
    finally:
        case.conn.set_trace_callback(None)

    assert len(op_sql) == 3
    for sql in op_sql:
        plan_details = [row[3] for row in case.conn.execute("EXPLAIN QUERY PLAN " + sql)]
        assert any("idx_wb_run_op_cat_batch" in detail and "batch_ref=?" in detail for detail in plan_details), plan_details


def test_admit_decision_query_and_export_reject_malformed_candidate_refs_with_zero_sql(candidate_case):
    """R5-MIN-3：公共准入 admit_decision_query 与导出服务 read_decision_export 在开库前统一校验候选引用格式，
    非法引用 "C1" 零 SQL 抛 400 invalid_input。"""
    from core.models.workbench_command import WorkbenchCommandRejected
    from core.services.workbench.run.decision_export import read_decision_export
    from core.services.workbench.run.decision_source import admit_decision_query

    case = candidate_case
    run_ref, refs = compute(case)
    client, http_statements = api(case)

    for kwargs in (
        {"selected_candidate_ref": "C1"},
        {"reference_candidate_ref": "C1"},
        {"comparison_mode": "admission_official", "reference_candidate_ref": "C1"},
    ):
        with pytest.raises(WorkbenchCommandRejected) as exc_info:
            admit_decision_query(**kwargs)
        assert exc_info.value.status == 400
        assert exc_info.value.code == "invalid_input"

    traced_sql = []
    case.conn.set_trace_callback(traced_sql.append)
    try:
        for section, kwargs in (
            ("overview", {"selected_candidate_ref": "C1"}),
            ("batches", {"selected_candidate_ref": "C1"}),
            ("batches", {"reference_candidate_ref": "C1"}),
        ):
            with pytest.raises(WorkbenchCommandRejected) as exc_info:
                read_decision_export(case.conn, run_ref, section, **FIRST_READ, **kwargs)
            assert exc_info.value.status == 400
            assert exc_info.value.code == "invalid_input"
    finally:
        case.conn.set_trace_callback(None)
    assert traced_sql == []

    snap = decision_summary(client, run_ref, selected_candidate_ref=refs[0])["meta"]["snapshot_ref"]
    http_statements.clear()
    bad_export = client.get(
        f"{BASE}/runs/{run_ref}/decision/export",
        query_string={"format": "csv", "section": "overview", "snapshot_ref": snap, "selected_candidate_ref": "C1"},
    )
    assert bad_export.status_code == 400
    assert bad_export.get_json()["error"]["code"] == "invalid_input"
    assert [s for s in http_statements if not s.lstrip().upper().startswith("PRAGMA ")] == []


def test_decision_first_reads_413_zero_tokens_out_of_range_pages_skip_order_by_and_bucket_bounds_reuse_datetimes(
    candidate_case, monkeypatch
):
    """R6-MIN-1c + R6-OD-25 + R6-OD-26：决策缓存读（终态与非终态）及资源工作区双票首读 413 零登记读票；
    批次/工序/准备越界空页在 COUNT(*) 后直接短路零 ORDER BY；资源时段与导出按已准入的时刻读取。"""
    from web.public_token_registry import _EXTENSION_KEY
    from web.read_cache import get_read_cache
    from web.routes.workbench import run_decision as run_decision_route

    case = candidate_case
    run_ref, refs = compute_two_objectives(case)
    queued_ref = case.accept(key="r6-min-1c-queued-run-01")["run_ref"]
    client, statements = api(case)
    m1_ref = case.ref("machine", "M1")

    # 1. R6-MIN-1c：_cached_decision_read（终态与非终态）及 resource-workspace 双票在 413 时均零登记读票，临界精确字节返 200。
    for path, query, expected_tokens in (
        (f"{BASE}/runs/{run_ref}/decision/summary", {"selected_candidate_ref": refs[0]}, 1),
        (f"{BASE}/runs/{queued_ref}/decision/summary", {}, 1),
        (f"{BASE}/runs/{run_ref}/decision/resource-workspace", {"selected_candidate_ref": refs[0]}, 2),
    ):
        get_read_cache(client.application).clear()
        ok_base = client.get(path, query_string=query)
        assert ok_base.status_code == 200, (path, ok_base.get_json())
        exact_len = len(ok_base.data)

        get_read_cache(client.application).clear()
        client.application.extensions.pop(_EXTENSION_KEY, None)
        with monkeypatch.context() as mp_413:
            mp_413.setattr(run_decision_route, "MAX_RESPONSE_BYTES", exact_len - 1)
            over = client.get(path, query_string=query)
        assert over.status_code == 413, (path, over.get_json())
        assert "workbench-read-v1" not in client.application.extensions.get(_EXTENSION_KEY, {}), path

        get_read_cache(client.application).clear()
        client.application.extensions.pop(_EXTENSION_KEY, None)
        with monkeypatch.context() as mp_ok:
            mp_ok.setattr(run_decision_route, "MAX_RESPONSE_BYTES", exact_len)
            exact_ok = client.get(path, query_string=query)
        assert exact_ok.status_code == 200 and len(exact_ok.data) == exact_len, path
        issued = client.application.extensions[_EXTENSION_KEY]["workbench-read-v1"]["tokens"]
        assert len(issued) == expected_tokens, (path, len(issued))

    # 2. R6-OD-25：越界页（page=99）在 COUNT(*) 后直接返回 ([], total)，不执行带 ORDER BY 的分页明细 SQL。
    for section in ("batches", "operations", "preparation"):
        get_read_cache(client.application).clear()
        statements.clear()
        over_page = client.get(
            f"{BASE}/runs/{run_ref}/decision/{section}",
            query_string={"selected_candidate_ref": refs[0], "page": 99, "size": 20},
        )
        assert over_page.status_code == 200, (section, over_page.get_json())
        body = over_page.get_json()["data"]
        assert body["items"] == [] and body["page"]["total"] >= 1, (section, body["page"])
        if section == "batches":
            impact_sql = [s for s in statements if "WorkbenchPlanImpacts" in s]
            assert impact_sql and all("ORDER BY" not in s.upper() for s in impact_sql), (section, impact_sql)
            assert not any("WorkbenchRunOperationCatalog" in s for s in statements), (section, statements)
        else:
            hit_sql = [s for s in statements if "WorkbenchRunOperationCatalog" in s]
            assert hit_sql and all("ORDER BY" not in s.upper() for s in hit_sql), (section, hit_sql)

    # 3. R6-OD-26：bucket_window 与窗口端点以准入时刻直传资源引擎与投影（引擎与投影只收时刻）。
    bucket_q = {
        "selected_candidate_ref": refs[0],
        "reference_candidate_ref": refs[-1],
        "resource_kind": "machine",
        "resource_ref": m1_ref,
        "grain": "hour",
        "bucket_start": "2026-09-09T08:00:00",
        "bucket_end": "2026-09-09T09:00:00",
    }
    get_read_cache(client.application).clear()
    days_resp = client.get(f"{BASE}/runs/{run_ref}/decision/resource-days", query_string=bucket_q)
    assert days_resp.status_code == 200, days_resp.get_json()
    days_snap = days_resp.get_json()["meta"]["snapshot_ref"]
    exp_resp = client.get(
        f"{BASE}/runs/{run_ref}/decision/export",
        query_string={**bucket_q, "section": "resource-days", "format": "csv", "snapshot_ref": days_snap},
    )
    assert exp_resp.status_code == 200, exp_resp.get_data(as_text=True)


def test_frozen_occupancies_excludes_planned_tail_segments_and_overview_exposes_reference_attributions(candidate_case):
    """B5-C7/C10：_frozen_occupancies 只收 role='actual' 历史段不重复计入计划尾段；概览输出真实 reference_attributions。"""
    from core.services.workbench.facts.decision_read_model import _frozen_occupancies
    from core.services.workbench.facts.decision_read_models import build_segments_by_row, expand_resource_tasks
    from tests.workbench.run_candidate_adoption_support import INTENT, preview, service

    m1 = {"ref": "1" * 48, "label": "M1"}
    o1 = {"ref": "2" * 48, "label": "O1"}
    wip_row = {
        "row_ref": "a" * 48,
        "operation_ref": "b" * 48,
        "source": "internal",
        "basis_kind": "planned",
        "retention_reason": "wip_continuation",
        "machine": m1,
        "operator": o1,
        "start": "2026-09-09T13:00:00",
        "end": "2026-09-09T17:00:00",
        "occupied_segments": [
            {"role": "actual", "start": "2026-09-09T08:00:00", "end": "2026-09-09T12:00:00", "machine": m1, "operator": o1},
            {"role": "planned", "start": "2026-09-09T13:00:00", "end": "2026-09-09T17:00:00", "machine": m1, "operator": o1},
        ],
    }
    actual_occ = _frozen_occupancies([wip_row])
    assert actual_occ == {
        wip_row["row_ref"]: (
            (datetime(2026, 9, 9, 8, 0), datetime(2026, 9, 9, 12, 0), m1, o1),
        )
    }
    occ_tasks, occ_intervals, actual_refs = expand_resource_tasks(
        [wip_row],
        build_segments_by_row(
            [wip_row],
            {wip_row["row_ref"]: (datetime(2026, 9, 9, 13, 0), datetime(2026, 9, 9, 17, 0))},
            actual_occ,
        ),
    )
    assert len(occ_tasks) == 2
    assert actual_refs == frozenset({(wip_row["row_ref"], 0)})
    assert occ_intervals[(wip_row["row_ref"], 0)] == (datetime(2026, 9, 9, 8, 0), datetime(2026, 9, 9, 12, 0))
    assert occ_intervals[(wip_row["row_ref"], None)] == (datetime(2026, 9, 9, 13, 0), datetime(2026, 9, 9, 17, 0))

    # 策略卡概览返回真实 reference_attributions：A 对正式为 site_deviation，B/C 对正式及卡间互比为 plan_difference。
    case = candidate_case
    _, v1_refs = compute(case, case.settings("B1"))
    service(case.conn).adopt(v1_refs[0], preview(case, v1_refs[0]), "ref-attr-v1-adopt", INTENT)
    case.batch("R1", priority="critical", due_date="2026-09-09")
    case.operation("R1", unit_hours=1.0)
    case.conn.commit()
    accepted = case.accept(key="ref-attr-v2-run-001", settings=case.settings("B1", "R1"))
    out = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted["run_ref"], admit_claim=nullcontext(True))
    run_ref = out["run_ref"]
    client, _ = api(case)
    ov_b = decision(client, run_ref)["data"]
    by_role = {row["strategy_role"]: row["candidate_ref"] for row in ov_b["candidates"]}
    b_ref, a_ref, c_ref = by_role["rush_minimal_shift"], by_role["insert_only"], by_role["global_reoptimize"]
    assert ov_b["reference_attributions"] == {
        "admission_official": "plan_difference",
        a_ref: "plan_difference",
        b_ref: None,
        c_ref: "plan_difference",
    }
    ov_a = decision(client, run_ref, selected_candidate_ref=a_ref, comparison_mode="admission_official")["data"]
    assert ov_a["reference_attributions"] == {
        "admission_official": "site_deviation",
        a_ref: None,
        b_ref: "plan_difference",
        c_ref: "plan_difference",
    }


def test_cross_run_candidate_rejects_before_candidate_models_and_export_shares_anchor_free_snapshot(
    candidate_case, monkeypatch
):
    """跨轮 candidate_ref 在解码候选读模型前即 422 拒绝；导出带 selected_batch_ref 复用纯筛选快照，非法锚在总览组装前即 404。"""
    import core.services.workbench.run.decision_export as decision_export_mod
    from web.read_cache import get_read_cache

    case = candidate_case
    case.batch("B2", due_date="2026-09-25")
    case.operation("B2", unit_hours=1.0)
    case.conn.commit()
    run1, refs1 = compute(case, case.settings("B1", "B2"))
    accepted2 = case.accept(key="cross-run-second-001", settings=case.settings("B1", "B2"))
    out2 = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(accepted2["run_ref"], admit_claim=nullcontext(True))
    refs2 = [row["candidate_ref"] for row in out2["candidates"]]
    b1_ref, b2_ref = case.ref("batch", "B1"), case.ref("batch", "B2")
    client, statements = api(case)

    # 1. 跨轮 candidate_ref 在读取 context_json / memberships_json 与 WorkbenchRunCandidateReadModels 之前即 422 拒绝
    get_read_cache(client.application).clear()
    statements.clear()
    cross = client.get(
        f"{BASE}/runs/{run1}/decision",
        query_string={"selected_candidate_ref": refs2[0]},
    )
    assert cross.status_code == 422, cross.get_json()
    assert any("WorkbenchRunCandidates" in s for s in statements), statements
    assert not any("context_json" in s or "memberships_json" in s for s in statements), statements
    assert not any("WorkbenchRunCandidateReadModels" in s for s in statements), statements

    # 2. /decision/batches 与导出共享去锚快照票据，带不同 selected_batch_ref 导出不报 snapshot_stale
    batches_resp = client.get(
        f"{BASE}/runs/{run1}/decision/batches",
        query_string={
            "selected_candidate_ref": refs1[0],
            "reference_candidate_ref": refs1[-1],
            "selected_batch_ref": b1_ref,
        },
    )
    assert batches_resp.status_code == 200, batches_resp.get_json()
    snap_ref = batches_resp.get_json()["meta"]["snapshot_ref"]
    for section in ("batches", "all"):
        q = {
            "selected_candidate_ref": refs1[0],
            "reference_candidate_ref": refs1[-1],
            "section": section,
            "format": "csv" if section == "batches" else "xlsx",
            "selected_batch_ref": b2_ref,
            "snapshot_ref": snap_ref,
        }
        if section == "all":
            q["filter_section"] = "batches"
        exp = client.get(f"{BASE}/runs/{run1}/decision/export", query_string=q)
        assert exp.status_code == 200, (section, exp.get_json())

    # 3. 整份导出遇到不在归档范围的 selected_batch_ref，在进入 bind_snapshot/source.state()/decision_overview 之前即 404 拒绝且 0 正式归档读取
    official_batches = client.get(
        f"{BASE}/runs/{run1}/decision/batches",
        query_string={
            "selected_candidate_ref": refs1[0],
            "comparison_mode": "admission_official",
        },
    )
    assert official_batches.status_code == 200, official_batches.get_json()
    official_snap_ref = official_batches.get_json()["meta"]["snapshot_ref"]
    called_overview = []

    def _fail_overview(*args, **kwargs):
        called_overview.append(True)
        raise AssertionError("decision_overview should not run for invalid selected_batch_ref")

    monkeypatch.setattr(decision_export_mod, "decision_overview", _fail_overview)
    get_read_cache(client.application).clear()
    statements.clear()
    bad_anchor = client.get(
        f"{BASE}/runs/{run1}/decision/export",
        query_string={
            "selected_candidate_ref": refs1[0],
            "comparison_mode": "admission_official",
            "section": "all",
            "filter_section": "batches",
            "format": "xlsx",
            "selected_batch_ref": "a" * 48,
            "snapshot_ref": official_snap_ref,
        },
    )
    assert bad_anchor.status_code == 404, bad_anchor.get_json()
    assert bad_anchor.get_json()["error"]["code"] == "entity_not_found"
    assert called_overview == []
    assert not any("official_json" in s for s in statements), statements


def test_rush_insert_25_to_26_cold_reads_skip_full_official_and_unused_batch_details(
    candidate_case, monkeypatch
):
    """25->26 插单运行下：/decision/operations 0 次解码整段 official_json 且 0 次解码含 task_bounds_us 的整行 detail_json；
    /decision/batches 仅对当页批次与有效页外锚解码整行 detail_json，且 0 次解码整段 official_json。"""
    import json

    from core.services.workbench.run import decision_queries, decision_source
    from tests.workbench.run_candidate_adoption_support import INTENT, preview, service
    from web.read_cache import get_read_cache

    case = candidate_case
    # B1 已由 candidate_case 创建，再补 B02..B25 共 25 批采用为正式计划 v1
    batch_codes = ["B1"]
    for idx in range(2, 26):
        code = f"B{idx:02d}"
        case.batch(code, due_date="2026-09-25")
        case.operation(code, unit_hours=0.25)
        batch_codes.append(code)
    case.conn.commit()
    _, v1_refs = compute(case, case.settings(*batch_codes))
    service(case.conn).adopt(v1_refs[0], preview(case, v1_refs[0]), "rush-25-26-v1-adopt", INTENT)

    # 插单新增第 26 批 B26，再排 26 批形成 25->26 插单运行
    case.batch("B26", due_date="2026-09-25", priority="urgent")
    case.operation("B26", unit_hours=0.25)
    case.conn.commit()
    all_codes = [*batch_codes, "B26"]
    accepted2 = case.accept(key="rush-25-26-run-002", settings=case.settings(*all_codes))
    out2 = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(
        accepted2["run_ref"], admit_claim=nullcontext(True)
    )
    assert out2 is not None and out2["state"] == "complete", out2
    run_ref = out2["run_ref"]
    cand_ref = out2["candidates"][0]["candidate_ref"]
    client, statements = api(case)

    decoded_full_batches = []
    for mod in (decision_source, decision_queries):
        orig_read = mod.read_stored_json

        def _counting(raw, expected, _orig=orig_read):
            if isinstance(raw, str) and '"task_bounds_us"' in raw:
                decoded_full_batches.append(json.loads(raw)["delivery"]["batch_ref"])
            return _orig(raw, expected)

        monkeypatch.setattr(mod, "read_stored_json", _counting)

    def _has_full_official_select(sql_list):
        return any("SELECT run_ref,official_json" in s for s in sql_list)

    # 1. /decision/operations：保留 summary 与 filter_options.batches，0 次整段 official_json 解码，0 次 task_bounds_us 整行解码
    b1_ref = case.ref("batch", "B1")
    get_read_cache(client.application).clear()
    statements.clear()
    decoded_full_batches.clear()
    ops_resp = client.get(
        f"{BASE}/runs/{run_ref}/decision/operations",
        query_string={
            "selected_candidate_ref": cand_ref,
            "comparison_mode": "admission_official",
            "batch_ref": b1_ref,
        },
    )
    assert ops_resp.status_code == 200, ops_resp.get_json()
    ops_data = ops_resp.get_json()["data"]
    assert ops_data["summary"]["common_completed_batch_count"] == 25
    assert len(ops_data["filter_options"]["batches"]) == 26
    assert decoded_full_batches == [], decoded_full_batches
    assert not _has_full_official_select(statements), statements

    # 2. /decision/batches（第 1 页 20 条 + 页外锚）：0 次整段 official_json 解码，仅对当页与有效页外锚解码完整 detail_json
    page1_probe = client.get(
        f"{BASE}/runs/{run_ref}/decision/batches",
        query_string={
            "selected_candidate_ref": cand_ref,
            "comparison_mode": "admission_official",
            "page": 1,
            "size": 20,
            "sort": "batch_id",
            "order": "asc",
        },
    )
    assert page1_probe.status_code == 200, page1_probe.get_json()
    page1_refs = {row["batch_ref"] for row in page1_probe.get_json()["data"]["items"]}
    assert len(page1_refs) == 20
    all_batch_refs = {case.ref("batch", code) for code in all_codes}
    off_page_anchor = sorted(all_batch_refs - page1_refs)[0]

    get_read_cache(client.application).clear()
    statements.clear()
    decoded_full_batches.clear()
    batches_resp = client.get(
        f"{BASE}/runs/{run_ref}/decision/batches",
        query_string={
            "selected_candidate_ref": cand_ref,
            "comparison_mode": "admission_official",
            "page": 1,
            "size": 20,
            "sort": "batch_id",
            "order": "asc",
            "selected_batch_ref": off_page_anchor,
        },
    )
    assert batches_resp.status_code == 200, batches_resp.get_json()
    batches_data = batches_resp.get_json()["data"]
    assert batches_data["selected_batch"]["batch_ref"] == off_page_anchor
    assert batches_data["summary"]["common_completed_batch_count"] == 25
    expected_full_refs = page1_refs | {off_page_anchor}
    assert set(decoded_full_batches) == expected_full_refs
    assert not _has_full_official_select(statements), statements


def test_r2_b2_single_official_read_and_upfront_detail_admission(candidate_case, monkeypatch):
    """R2-B2：正式参照总览/摘要/全量对比全程最多 1 次读取 official_json（0 次窄读+整读双查）；
    official_summary 不再读取零读者 identity；GET /decision/batches 未知 batch_ref/selected_batch_ref
    在 bind_snapshot 之前 404 且 0 次查询 official_summary/official；export section='all' 兄弟表不重验。"""
    from core.models.workbench_run_candidate import RunCandidateReadScope, WorkbenchCommandRejected
    from core.services.workbench.run import decision_export as export_mod
    from core.services.workbench.run.candidate_analysis import read_candidate_analysis
    from core.services.workbench.run.candidate_comparison import read_candidate_comparison
    from core.services.workbench.run.decision import read_run_decision, read_run_decision_summary
    from core.services.workbench.run.decision_export import read_decision_export
    from core.services.workbench.run.decision_queries import normalize_filters, read_decision_details
    from core.services.workbench.run.decision_source import DecisionSource, admit_decision_query
    from data.repositories.workbench_run_repo import _OFFICIAL_SUMMARY_FIELDS, WorkbenchRunRepository

    assert "identity" not in _OFFICIAL_SUMMARY_FIELDS

    case = candidate_case
    run_ref, refs = compute(case)
    b1_ref = case.ref("batch", "B1")
    cand_ref = refs[0]

    def _trace_official_queries(fn):
        sqls = []
        case.conn.set_trace_callback(sqls.append)
        try:
            result = fn()
        finally:
            case.conn.set_trace_callback(None)
        full_reads = [s for s in sqls if "official_json" in s and "json_extract(official_json" not in s]
        summary_reads = [s for s in sqls if "json_extract(official_json" in s]
        return result, full_reads, summary_reads

    official_query = admit_decision_query(comparison_mode="admission_official", selected_candidate_ref=cand_ref)

    # 1. /decision 与 /decision/summary（正式参照）全程最多 1 次整读 official_json、0 次窄读 official_summary
    _, ov_full, ov_summary = _trace_official_queries(
        lambda: read_run_decision(case.conn, run_ref, bind_snapshot=FIRST_READ["bind_snapshot"], admitted_query=official_query)
    )
    assert len(ov_full) == 1 and ov_summary == [], (ov_full, ov_summary)

    _, sum_full, sum_summary = _trace_official_queries(
        lambda: read_run_decision_summary(case.conn, run_ref, bind_snapshot=FIRST_READ["bind_snapshot"], admitted_query=official_query)
    )
    assert len(sum_full) == 1 and sum_summary == [], (sum_full, sum_summary)

    # 2. read_candidate_comparison：全范围 1 次整读 + 0 次窄读；单批仅 1 次窄读 + 0 次整读；bind_snapshot 前不触发 resource_catalog
    _, cmp_all_full, cmp_all_summary = _trace_official_queries(
        lambda: read_candidate_comparison(case.conn, RunCandidateReadScope(cand_ref), **FIRST_READ)
    )
    assert len(cmp_all_full) == 1 and cmp_all_summary == [], (cmp_all_full, cmp_all_summary)

    _, cmp_one_full, cmp_one_summary = _trace_official_queries(
        lambda: read_candidate_comparison(case.conn, RunCandidateReadScope(cand_ref, batch_ref=b1_ref), **FIRST_READ)
    )
    assert cmp_one_full == [] and len(cmp_one_summary) == 1, (cmp_one_full, cmp_one_summary)

    # C4-2：read_candidate_analysis 正式参照 1 次整读 + 0 次窄读；read_candidate_comparison 无票查外批前置 404 且 0 整 + 0 窄
    _, ana_full, ana_summary = _trace_official_queries(
        lambda: read_candidate_analysis(case.conn, cand_ref, **FIRST_READ)
    )
    assert len(ana_full) == 1 and ana_summary == [], (ana_full, ana_summary)

    unknown_cmp_ref = "f" * 48
    cmp_bind_called = []

    def _run_cmp_foreign():
        with pytest.raises(WorkbenchCommandRejected) as exc:
            read_candidate_comparison(
                case.conn,
                RunCandidateReadScope(cand_ref, batch_ref=unknown_cmp_ref),
                require_scope=FIRST_READ["require_scope"],
                bind_snapshot=lambda scope, state: cmp_bind_called.append((scope, state)),
            )
        return exc.value

    foreign_err, foreign_full, foreign_summary = _trace_official_queries(_run_cmp_foreign)
    assert (foreign_err.status, foreign_err.code, str(foreign_err)) == (
        404,
        "entity_not_found",
        "所选批次不在本次排产范围。",
    )
    assert foreign_full == [] and foreign_summary == [] and cmp_bind_called == [], (
        foreign_full,
        foreign_summary,
        cmp_bind_called,
    )

    catalog_before_bind = []
    orig_catalog = DecisionSource.resource_catalog.func

    def _forbid_catalog_before_bind(self):
        catalog_before_bind.append(True)
        return orig_catalog(self)

    def _reject_at_bind(_scope, _state):
        raise WorkbenchCommandRejected("snapshot_stale", "已过期", 409)

    with monkeypatch.context() as mp:
        mp.setattr(DecisionSource.resource_catalog, "func", _forbid_catalog_before_bind)
        with pytest.raises(WorkbenchCommandRejected) as stale_exc:
            read_candidate_comparison(
                case.conn,
                RunCandidateReadScope(cand_ref, batch_ref=b1_ref),
                require_scope=FIRST_READ["require_scope"],
                bind_snapshot=_reject_at_bind,
            )
    assert stale_exc.value.code == "snapshot_stale" and catalog_before_bind == []

    # 3. GET /decision/batches 未知 batch_ref 或 selected_batch_ref：在 bind_snapshot 前 404，0 次查询 official_summary/official
    unknown_ref = "e" * 48
    bind_called = []
    for bad_kwargs in ({"batch_ref": unknown_ref}, {"selected_batch_ref": unknown_ref}):
        def _run_bad(kwargs=bad_kwargs):
            with pytest.raises(WorkbenchCommandRejected) as exc:
                read_decision_details(
                    case.conn,
                    run_ref,
                    "batches",
                    bind_snapshot=lambda scope, state: bind_called.append((scope, state)),
                    filters=normalize_filters("batches", **kwargs),
                    admitted_query=official_query,
                )
            return exc.value

        err, bad_full, bad_summary = _trace_official_queries(_run_bad)
        assert (err.status, err.code) == (404, "entity_not_found")
        assert bad_full == [] and bad_summary == [] and bind_called == []

    # 4. read_decision_export(section='all', filter_section='batches', batch_ref=b1_ref)：admit_detail_filters 仅调用 1 次且 official 仅读 1 次
    admit_calls = []
    orig_admit = export_mod.admit_detail_filters

    def _counted_admit(source, section, filters, **kwargs):
        admit_calls.append(section)
        return orig_admit(source, section, filters, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(export_mod, "admit_detail_filters", _counted_admit)
        _, exp_full, exp_summary = _trace_official_queries(
            lambda: read_decision_export(
                case.conn,
                run_ref,
                "all",
                **FIRST_READ,
                filter_section="batches",
                comparison_mode="admission_official",
                selected_candidate_ref=cand_ref,
                batch_ref=b1_ref,
            )
        )
    assert admit_calls == ["batches"]
    assert len(exp_full) == 1 and exp_summary == []
    # repo.official_summary 返回字典不含 identity 键
    summary_row = WorkbenchRunRepository(case.conn).official_summary(run_ref)
    assert summary_row is not None and "identity" not in summary_row


def test_r3_b2_official_single_read_upfront_admission_and_operations_reuse(candidate_case, monkeypatch):
    """R3-B2：正式参照下各需整列入口最多 1 次读取 WorkbenchRunDecisionReadModels（0 次 official_summary 双读）；
    未知 batch_ref 前置 404 且 0 次查询 official；未知 resource_ref/machine_ref 前置 404 且 Python 零解码 official_json；
    工序页带 resource_ref 查询仅调用 1 次 source.arranged_resources。"""
    from core.models.workbench_run_candidate import WorkbenchCommandRejected
    from core.services.workbench.run import decision_source as source_mod
    from core.services.workbench.run.decision_export import read_decision_export
    from core.services.workbench.run.decision_preparation_queries import (
        normalize_preparation_filters,
        read_preparation_details,
    )
    from core.services.workbench.run.decision_queries import normalize_filters, read_decision_details
    from core.services.workbench.run.decision_resource_workspace import (
        parse_resource_workspace_query,
        read_resource_workspace,
    )
    from core.services.workbench.run.decision_resources import admit_resource_filters, read_resource_details
    from core.services.workbench.run.decision_source import DecisionSource, admit_decision_query
    from core.services.workbench.run.decision_workspace import read_reference_workspace
    from tests.workbench.run_candidate_adoption_support import INTENT
    from tests.workbench.run_candidate_adoption_support import service as adoption_service
    from tests.workbench.run_decision_support import add_pair

    case = candidate_case
    add_pair(case, "M2", "O2")
    case.conn.execute("UPDATE BatchOperations SET machine_id='M2', operator_id='O2' WHERE id=?", (case.op_id,))
    case.conn.commit()
    _, first_refs = compute(case)
    adopter = adoption_service(case.conn)
    checked = adopter.preview(first_refs[0])
    assert checked["validation"]["can_adopt"], checked
    adopted = adopter.adopt(
        first_refs[0],
        checked["write_context"]["write_token"],
        "r3-b2-adopt-official-v1",
        INTENT,
    )
    assert adopted["result"] == "committed", adopted

    case.conn.execute("DELETE FROM MachineOpTypes WHERE machine_id='M2'")
    case.conn.execute("UPDATE BatchOperations SET machine_id='M1', operator_id='O1' WHERE id=?", (case.op_id,))
    case.conn.commit()
    accepted = case.accept(key="r3-b2-official-cmp-run-01", settings=case.settings("B1"))
    finished = WorkbenchRunWorker(case.conn, clock=datetime.now).execute(
        accepted["run_ref"], admit_claim=nullcontext(True)
    )
    assert finished is not None and finished["state"] == "complete", finished
    run_ref = finished["run_ref"]
    refs = [row["candidate_ref"] for row in finished["candidates"]]
    cand_ref = refs[0]
    b1_ref = case.ref("batch", "B1")
    m1_ref = case.ref("machine", "M1")
    m2_ref = case.ref("machine", "M2")
    unknown_ref = "e" * 48

    def _trace(fn):
        sqls = []
        official_decodes = []
        orig_decode = source_mod.decode_model

        def _tracked_decode(row, fields):
            if "official" in fields:
                official_decodes.append(fields)
            return orig_decode(row, fields)

        case.conn.set_trace_callback(sqls.append)
        try:
            with monkeypatch.context() as mp:
                mp.setattr(source_mod, "decode_model", _tracked_decode)
                result = fn()
        finally:
            case.conn.set_trace_callback(None)
        full_reads = [s for s in sqls if "official_json" in s and "json_extract(official_json" not in s]
        summary_reads = [s for s in sqls if "json_extract(official_json" in s]
        return result, full_reads, summary_reads, official_decodes

    official_query = admit_decision_query(comparison_mode="admission_official", selected_candidate_ref=cand_ref)
    official_full_query = admit_decision_query(
        comparison_mode="admission_official",
        selected_candidate_ref=cand_ref,
        resource_view="full_candidate",
    )

    # 1. 合法请求单读验证（正式参照下全需整列入口最多 1 次整读、0 次 official_summary 双读）
    for label, call in (
        (
            "export-all-ops-m1",
            lambda: read_decision_export(
                case.conn, run_ref, "all", **FIRST_READ, filter_section="operations",
                comparison_mode="admission_official", selected_candidate_ref=cand_ref, resource_ref=m1_ref,
            ),
        ),
        (
            "export-all-process",
            lambda: read_decision_export(
                case.conn, run_ref, "all", **FIRST_READ, filter_section="process",
                comparison_mode="admission_official", selected_candidate_ref=cand_ref,
            ),
        ),
        (
            "export-all-resources-m1",
            lambda: read_decision_export(
                case.conn, run_ref, "all", **FIRST_READ, filter_section="resources",
                comparison_mode="admission_official", selected_candidate_ref=cand_ref,
                resource_kind="machine", resource_ref=m1_ref,
            ),
        ),
        (
            "export-resources-xlsx-m1",
            lambda: read_decision_export(
                case.conn, run_ref, "resources", **FIRST_READ, fmt="xlsx",
                comparison_mode="admission_official", selected_candidate_ref=cand_ref,
                resource_kind="machine", resource_ref=m1_ref,
            ),
        ),
        (
            "export-all-prep-m1",
            lambda: read_decision_export(
                case.conn, run_ref, "all", **FIRST_READ, filter_section="preparation",
                comparison_mode="admission_official", selected_candidate_ref=cand_ref, machine_ref=m1_ref,
            ),
        ),
        (
            "resource-details-all",
            lambda: read_resource_details(
                case.conn, run_ref, bind_snapshot=FIRST_READ["bind_snapshot"],
                admitted_filters=admit_resource_filters("resources", resource_kind="machine"),
                admitted_query=official_query, focus_window=None,
            ),
        ),
        (
            "resource-details-m1",
            lambda: read_resource_details(
                case.conn, run_ref, bind_snapshot=FIRST_READ["bind_snapshot"],
                admitted_filters=admit_resource_filters("resources", resource_kind="machine", resource_ref=m1_ref),
                admitted_query=official_query, focus_window=None,
            ),
        ),
        (
            "resource-details-official-only-m2",
            lambda: read_resource_details(
                case.conn, run_ref, bind_snapshot=FIRST_READ["bind_snapshot"],
                admitted_filters=admit_resource_filters("resources", resource_kind="machine", resource_ref=m2_ref),
                admitted_query=official_query, focus_window=None,
            ),
        ),
        (
            "export-all-ops-official-only-m2",
            lambda: read_decision_export(
                case.conn, run_ref, "all", **FIRST_READ, filter_section="operations",
                comparison_mode="admission_official", selected_candidate_ref=cand_ref, resource_ref=m2_ref,
            ),
        ),
        (
            "resource-days-m1",
            lambda: read_resource_details(
                case.conn, run_ref, bind_snapshot=FIRST_READ["bind_snapshot"],
                admitted_filters=admit_resource_filters("resource-days", resource_kind="machine", resource_ref=m1_ref),
                admitted_query=official_query, focus_window=None,
            ),
        ),
        (
            "resource-workspace",
            lambda: read_resource_workspace(
                case.conn, run_ref,
                saved_view=parse_resource_workspace_query({"resource_kind": "machine"})[0],
                admitted_filters=parse_resource_workspace_query({"resource_kind": "machine"})[1],
                admitted_query=official_query,
                resource_token=None,
                bind_snapshot=lambda scope, state, resource: (scope, None, None, resource is not None),
            ),
        ),
        (
            "reference-workspace-selected-all",
            lambda: read_reference_workspace(
                case.conn, run_ref, bind_snapshot=FIRST_READ["bind_snapshot"], admitted_query=official_query,
            ),
        ),
        (
            "preparation-details-all",
            lambda: read_preparation_details(
                case.conn, run_ref, bind_snapshot=FIRST_READ["bind_snapshot"],
                filters=normalize_preparation_filters("preparation"), admitted_query=official_query,
            ),
        ),
        (
            "preparation-details-m1",
            lambda: read_preparation_details(
                case.conn, run_ref, bind_snapshot=FIRST_READ["bind_snapshot"],
                filters=normalize_preparation_filters("preparation", machine_ref=m1_ref),
                admitted_query=official_query,
            ),
        ),
    ):
        _, full_reads, summary_reads, decodes = _trace(call)
        assert len(full_reads) == 1 and summary_reads == [] and len(decodes) == 1, (
            label, full_reads, summary_reads, decodes
        )

    # 无需整列的正式参照入口保持只走 official_summary（0 次整读）
    for label, call in (
        (
            "reference-workspace-selected-one-batch",
            lambda: read_reference_workspace(
                case.conn, run_ref, bind_snapshot=FIRST_READ["bind_snapshot"],
                admitted_query=official_query, batch_ref=b1_ref,
            ),
        ),
        (
            "reference-workspace-full-all",
            lambda: read_reference_workspace(
                case.conn, run_ref, bind_snapshot=FIRST_READ["bind_snapshot"], admitted_query=official_full_query,
            ),
        ),
        (
            "changeovers-details",
            lambda: read_preparation_details(
                case.conn, run_ref, bind_snapshot=FIRST_READ["bind_snapshot"],
                filters=normalize_preparation_filters("changeovers"), admitted_query=official_query,
            ),
        ),
        (
            "export-resources-csv-m1",
            lambda: read_decision_export(
                case.conn, run_ref, "resources", **FIRST_READ, fmt="csv",
                comparison_mode="admission_official", selected_candidate_ref=cand_ref,
                resource_kind="machine", resource_ref=m1_ref,
            ),
        ),
    ):
        _, full_reads, summary_reads, decodes = _trace(call)
        assert full_reads == [] and len(summary_reads) == 1 and decodes == [], (
            label, full_reads, summary_reads, decodes
        )

    # 2. 未知 batch_ref：read_preparation_details 与 read_reference_workspace 前置 404 且 0 次 official 查询
    bind_called = []
    for label, call in (
        (
            "prep-unknown-batch",
            lambda: read_preparation_details(
                case.conn, run_ref, bind_snapshot=lambda scope, state: bind_called.append(scope),
                filters=normalize_preparation_filters("preparation", batch_ref=unknown_ref),
                admitted_query=official_query,
            ),
        ),
        (
            "ref-ws-selected-unknown-batch",
            lambda: read_reference_workspace(
                case.conn, run_ref, bind_snapshot=lambda scope, state: bind_called.append(scope),
                admitted_query=official_query, batch_ref=unknown_ref,
            ),
        ),
        (
            "ref-ws-full-unknown-batch",
            lambda: read_reference_workspace(
                case.conn, run_ref, bind_snapshot=lambda scope, state: bind_called.append(scope),
                admitted_query=official_full_query, batch_ref=unknown_ref,
            ),
        ),
    ):
        def _expect_404(fn=call):
            with pytest.raises(WorkbenchCommandRejected) as exc:
                fn()
            return exc.value

        err, full_reads, summary_reads, decodes = _trace(_expect_404)
        assert (err.status, err.code) == (404, "entity_not_found"), label
        assert full_reads == [] and summary_reads == [] and decodes == [] and bind_called == [], (
            label, full_reads, summary_reads, decodes, bind_called
        )

    # 3. 未知 resource_ref / machine_ref：整列入口返回 404 且 Python 零解码 official_json、0 次 official_summary
    for label, call in (
        (
            "resource-details-unknown",
            lambda: read_resource_details(
                case.conn, run_ref, bind_snapshot=lambda scope, state: bind_called.append(scope),
                admitted_filters=admit_resource_filters("resources", resource_kind="machine", resource_ref=unknown_ref),
                admitted_query=official_query, focus_window=None,
            ),
        ),
        (
            "resource-days-unknown",
            lambda: read_resource_details(
                case.conn, run_ref, bind_snapshot=lambda scope, state: bind_called.append(scope),
                admitted_filters=admit_resource_filters("resource-days", resource_kind="machine", resource_ref=unknown_ref),
                admitted_query=official_query, focus_window=None,
            ),
        ),
        (
            "prep-unknown-machine",
            lambda: read_preparation_details(
                case.conn, run_ref, bind_snapshot=lambda scope, state: bind_called.append(scope),
                filters=normalize_preparation_filters("preparation", machine_ref=unknown_ref),
                admitted_query=official_query,
            ),
        ),
        (
            "export-all-ops-unknown-res",
            lambda: read_decision_export(
                case.conn, run_ref, "all", require_scope=FIRST_READ["require_scope"],
                bind_snapshot=lambda scope, state: bind_called.append(scope),
                filter_section="operations", comparison_mode="admission_official",
                selected_candidate_ref=cand_ref, resource_ref=unknown_ref,
            ),
        ),
        (
            "export-all-resources-unknown-res",
            lambda: read_decision_export(
                case.conn, run_ref, "all", require_scope=FIRST_READ["require_scope"],
                bind_snapshot=lambda scope, state: bind_called.append(scope),
                filter_section="resources", comparison_mode="admission_official",
                selected_candidate_ref=cand_ref, resource_kind="machine", resource_ref=unknown_ref,
            ),
        ),
        (
            "export-all-prep-unknown-machine",
            lambda: read_decision_export(
                case.conn, run_ref, "all", require_scope=FIRST_READ["require_scope"],
                bind_snapshot=lambda scope, state: bind_called.append(scope),
                filter_section="preparation", comparison_mode="admission_official",
                selected_candidate_ref=cand_ref, machine_ref=unknown_ref,
            ),
        ),
    ):
        def _expect_404_zero_decode(fn=call):
            with pytest.raises(WorkbenchCommandRejected) as exc:
                fn()
            return exc.value

        err, full_reads, summary_reads, decodes = _trace(_expect_404_zero_decode)
        assert (err.status, err.code) == (404, "entity_not_found"), label
        assert len(full_reads) == 1 and summary_reads == [] and decodes == [] and bind_called == [], (
            label, full_reads, summary_reads, decodes, bind_called
        )

    # 4. 工序页带 resource_ref 查询：全程仅调用 1 次 source.arranged_resources
    arranged_calls = []
    orig_arranged = DecisionSource.arranged_resources

    def _tracked_arranged(self, view, kinds):
        arranged_calls.append((view, kinds))
        return orig_arranged(self, view, kinds)

    with monkeypatch.context() as mp:
        mp.setattr(DecisionSource, "arranged_resources", _tracked_arranged)
        ops_doc, _ = read_decision_details(
            case.conn,
            run_ref,
            "operations",
            bind_snapshot=FIRST_READ["bind_snapshot"],
            filters=normalize_filters("operations", resource_ref=m1_ref),
            admitted_query=official_query,
        )
    assert arranged_calls == [("selected_batches", ("machine", "operator"))]
    assert any(row["ref"] == m1_ref for row in ops_doc["filter_options"]["resources"])

    # 5. 无候选运行在 admission_official 下导出 section="all"：前置 404 且 official_json / official_summary / process_json 均 0 次读取；
    #    同一无候选运行导出 section="recommendation" 照常成功。
    queued_ref = case.accept(key="r3-b2-queued-no-cand-01", settings=case.settings("B1"))["run_ref"]
    queued_sqls = []
    case.conn.set_trace_callback(queued_sqls.append)
    try:
        with pytest.raises(WorkbenchCommandRejected) as no_cand_err:
            read_decision_export(
                case.conn, queued_ref, "all", **FIRST_READ, comparison_mode="admission_official"
            )
    finally:
        case.conn.set_trace_callback(None)
    assert (no_cand_err.value.status, no_cand_err.value.code) == (404, "entity_not_found")
    assert not any("OFFICIAL_JSON" in s.upper() for s in queued_sqls), queued_sqls
    assert not any("PROCESS_JSON" in s.upper() for s in queued_sqls), queued_sqls
    rec_data, _ = read_decision_export(
        case.conn, queued_ref, "recommendation", **FIRST_READ, comparison_mode="admission_official"
    )
    assert rec_data["recommendation"]["state"] == "unavailable"
