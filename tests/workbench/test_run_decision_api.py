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
from core.services.workbench.run.decision import CORE_COVERAGE, CORE_METRIC_KEYS
from core.services.workbench.run.decision_export import write_run_decision_export
from core.services.workbench.run.decision_queries import normalize_filters
from core.services.workbench.run.worker import WorkbenchRunWorker
from data.repositories.workbench_run_repo import WorkbenchRunRepository
from tests.workbench.decision_export_oracle_support import check_overview_export_rows
from tests.workbench.run_candidate_support import BASE, api, compute, compute_two_objectives
from tests.workbench.run_candidate_support import candidate_case as _candidate_case  # noqa: F401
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
              "recommendation", "difference_summary", "resource_cohort")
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
    assert len(comparison["all_differences"]) == len(compared["metric_definitions"]) == 52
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
    """方案总览的代号写页面同一格的词：候选状态、指标范围与来源、差值状态与变化方向（没有差值写“完整差值待确认”）。"""
    definitions = {item["label"]: item for item in data["metric_definitions"]}
    candidates = {item["candidate_ref"]: item for item in data["candidates"]}
    for row in rows:
        candidate, definition = candidates[row["候选编号"]], definitions[row["指标"]]
        metric, delta = candidate["metrics"][definition["key"]], candidate["deltas"][definition["key"]]
        assert (row["搜索状态"], row["指标范围"], row["指标计算方式"], row["差值状态"], row["变化方向"]) == (
            CANDIDATE_STATUS_LABELS[candidate["status"]], METRIC_SCOPE_LABELS[metric["scope"]],
            METRIC_SOURCE_LABELS[definition["source"]], RECOMMENDATION_STATE_LABELS[delta["state"]],
            "完整差值待确认" if delta["value"] is None else DECISION_DIRECTION_LABELS[delta["direction"]])
    assert {"持平", "完整差值待确认"} <= {row["变化方向"] for row in rows}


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
        candidate_case.conn,
        run_ref,
        "overview",
        bind_snapshot=lambda scope, state: state,
        reference_candidate_ref=refs[-1],
        selected_candidate_ref=refs[0],
    )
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
        {"view": "fieldgantt", "context": {"scope": {"range_start": "2026-09-09T08:00:00", "range_end": "2026-09-10T08:00:00"}}},
        {"view": "fieldgantt", "context": {"scope": {"plan_finish_date_from": "2026-09-09", "plan_finish_date_to": "2026-09-10"}}},
        {"view": "fieldgantt", "context": {"scope": {"batch_ids": []}}},
        {"view": "fieldgantt", "context": {"task_ref": "e" * 48}},
        {"view": "fieldgantt", "context": {"plan_ref": "d" * 48, "scope": {"plan_ref": "d" * 48, "baseline_ref": "e" * 48}}},
        {"view": "fieldgantt", "context": {"actual_view": {"late_filter": "invalid"}}},
        {"view": "fieldgantt", "context": {"actual_view": {"local_query": "", "late_filter": "all", "selected_task_ref": None}}},
        {"view": "fieldgantt", "context": {"actual_view": {
            "view": {"mode": "machine", "query": "", "selected": None, "report": None, "late": "all",
                     "collapsed": {}, "onlySelected": False, "details": False, "chain": False},
            "zoom": 1,
            "position": {"top": 0, "windowSpan": 0, "centerAt": 1000},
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
                        "selected": "e" * 48,
                        "report": "f" * 48,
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
    unscoped_fieldgantt_nav = {
        "version": 1,
        "view": "gantt",
        "context": dict(plan, return_to={"view": "fieldgantt", "context": {"scope": {"source": "production", "query": ""}}}),
    }
    assert read_navigation("gantt", MultiDict({"nav": json.dumps(unscoped_fieldgantt_nav)})) == unscoped_fieldgantt_nav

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
        ("gantt", {"plan_ref": "d" * 48, "projection_page": "1"}),
        ("analysis", {"source": "run_history", "history_topic": "run_catalog", "history_query": {"page": "2"}}),
    ):
        with pytest.raises(WorkbenchNavigationInvalid) as top_rejected:
            read_navigation(top_view, MultiDict({"nav": json.dumps({"version": 1, "view": top_view, "context": top_only_restore})}))
        assert str(top_rejected.value) == incomplete_msg


def test_report_navigation_scope_admits_request_keys_and_rejects_derived_finish_days():
    from werkzeug.datastructures import MultiDict

    scope = {"kind": "execution_analysis", "source": "production", "plan_ref": "d" * 48,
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
        # 没有安排的参照不预存换型；按当前窗口现算，与无安排的结果一致。
        assert source.precomputed_changeovers("reference") is None and source.precomputed_resource_cohort("reference") is None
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

    comparison_data, *_ = read_candidate_comparison(
        case.conn, RunCandidateReadScope(cands[0])
    )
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

    analysis = client.get(f"{BASE}/candidates/{cands[0]}/analysis").get_json()["data"]
    assert analysis["metrics"]["overdue_count"]["completed_actual_batch_count"] == 1
    assert analysis["delivery_deltas"] == {"overdue_count": None, "total_tardiness_hours": None}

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


def test_admit_generation_facts_rejects_execution_ref_outside_archived_operations(candidate_case):
    """归档准入边界验证每条 execution.operation_ref 属于已归档工序，下游直接下标访问。"""
    from core.models.workbench_command import WorkbenchCommandRejected
    from core.models.workbench_execution import ExecutionProjection
    from core.services.workbench.facts.candidate_facts import admit_generation_facts
    from core.services.workbench.facts.production_capture import ProductionFactsCapture, resolve_active_scope

    batch_refs = [candidate_case.ref("batch", "B1")]
    capture = ProductionFactsCapture(candidate_case.conn)
    capture.bind_scope(resolve_active_scope(candidate_case.conn, batch_refs=batch_refs))
    archive = capture.scoped_archive(batch_refs)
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
    ).to_dict()
    with pytest.raises(WorkbenchCommandRejected) as exc:
        admit_generation_facts({"facts": archive, "execution": [outside_row]})
    assert exc.value.code == "candidate_artifact_invalid"


def test_default_window_changeover_summary_skips_arrangements_json_read(candidate_case):
    """OD-20：默认窗口仅消费换型计数/摘要时零读取 arrangements_json，延迟到事件明细消费时才按需读取。"""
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
            assert not any("arrangements_json" in sql for sql in sql_log)

            # 进入事件明细消费时才按需读取 arrangements_json 并产出完整事件行。
            events, total = source.changeovers.paged_impacts(
                {"event_side": "selected", "machine_ref": None, "sort": "next_start", "order": "asc"},
                offset=0,
                size=10,
            )
            assert total == 1 and len(events) == 1
            assert events[0]["event_ref"].startswith("selected:")
            assert any("arrangements_json" in sql for sql in sql_log)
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
    """R4-OD-9：单批筛选下 page_side_batches / side_batch_rows / page_side_operations / side_operation_rows
    均在聚合前按 (run_ref, batch_ref) 与 (run_ref, side_key, batch_ref) 索引收窄，且结果与整轮切片完全一致。"""
    case = candidate_case
    case.batch("B2")
    case.operation("B2", seq=1, unit_hours=1.0, machine_id="M1", operator_id="O1")
    case.conn.commit()
    run_ref, refs = compute(case, case.settings("B1", "B2"))
    b1_ref = case.ref("batch", "B1")
    repo = WorkbenchRunRepository(case.conn)

    all_batch_filters = normalize_filters("batches")
    one_batch_filters = normalize_filters("batches", batch_ref=b1_ref)
    all_batches, all_batch_total = repo.page_side_batches(
        run_ref, "official", refs[0], ref_avail=False, filters=all_batch_filters, offset=0, limit=20
    )
    assert all_batch_total == 2
    paged_b1, b1_total = repo.page_side_batches(
        run_ref, "official", refs[0], ref_avail=False, filters=one_batch_filters, offset=0, limit=20
    )
    exported_b1 = repo.side_batch_rows(run_ref, "official", refs[0], ref_avail=False, filters=one_batch_filters)
    assert b1_total == 1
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

    captured_sql = []
    case.conn.set_trace_callback(captured_sql.append)
    try:
        repo.page_side_batches(
            run_ref, "official", refs[0], ref_avail=False, filters=one_batch_filters, offset=0, limit=20
        )
        repo.side_batch_rows(run_ref, "official", refs[0], ref_avail=False, filters=one_batch_filters)
        repo.page_side_operations(
            run_ref, "official", refs[0], ref_avail=False, filters=one_op_filters, offset=0, limit=20
        )
        repo.side_operation_rows(run_ref, "official", refs[0], ref_avail=False, filters=one_op_filters)
    finally:
        case.conn.set_trace_callback(None)

    assert len(captured_sql) == 6
    for sql in captured_sql:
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
                read_decision_export(
                    case.conn, run_ref, section, bind_snapshot=lambda scope, state: state, **kwargs
                )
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
